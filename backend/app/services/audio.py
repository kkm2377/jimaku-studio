"""오디오 파일 처리 서비스 - 청크 병합, 변환, 분할, 보컬 분리"""

from __future__ import annotations

import asyncio
import logging
import math
import operator
import os
import shutil
import sys
import threading
import uuid
import wave
from array import array
from pathlib import Path
from typing import Optional

from ..config import settings

logger = logging.getLogger(__name__)

_ffmpeg_bin_cache: Optional[str] = None
_duration_cache: dict[str, tuple[int, int, float]] = {}
_duration_cache_lock = threading.Lock()

# 멈춘 ffmpeg가 파이프라인 잠금을 영구히 쥐지 않도록 작업 규모별 상한을 둡니다.
FFMPEG_LONG_TIMEOUT_SECONDS = 60 * 60
FFMPEG_SEGMENT_TIMEOUT_SECONDS = 10 * 60
FFPROBE_TIMEOUT_SECONDS = 2 * 60
# 20분마다 재시작되는 MediaRecorder 청크를 이어붙이면 프레임마다 DTS 경고가 나와
# 장시간 녹음에서 stderr가 수십 MB로 불어나므로 오류만 받습니다.
_FFMPEG_QUIET_ARGS = ["-hide_banner", "-nostdin", "-loglevel", "error"]


async def _run_media_command(
    cmd: list[str],
    *,
    timeout_seconds: float,
    label: str,
) -> tuple[int, bytes, bytes]:
    """외부 미디어 명령을 실행하고 시간 초과·취소 시 자식 프로세스를 정리합니다."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout_seconds
        )
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"{label} 시간 초과 ({timeout_seconds:.0f}초)") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, stdout, stderr


def _get_ffmpeg_bin() -> str:
    """ffmpeg 실행 파일 경로를 찾습니다."""
    global _ffmpeg_bin_cache

    if _ffmpeg_bin_cache:
        return _ffmpeg_bin_cache

    candidates = [
        shutil.which("ffmpeg"),
        str(Path(sys.executable).parent / "ffmpeg"),
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        str(Path.home() / ".local/bin/ffmpeg"),
        "/usr/bin/ffmpeg",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            _ffmpeg_bin_cache = candidate
            return candidate

    # 시스템/가상환경 ffmpeg가 없으면 imageio-ffmpeg 번들 바이너리 사용 시도
    try:
        import imageio_ffmpeg
        ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        _ffmpeg_bin_cache = ffmpeg_bin
        logger.info(f"시스템 ffmpeg 없음, 번들 ffmpeg 사용: {ffmpeg_bin}")
        return ffmpeg_bin
    except Exception as e:
        raise RuntimeError(
            "ffmpeg 실행 파일을 찾을 수 없습니다. "
            "시스템 ffmpeg를 설치하거나 'pip install imageio-ffmpeg'를 실행하세요."
        ) from e


# ═══════════════════════════════════════════════════════════
# Demucs 보컬 분리
# ═══════════════════════════════════════════════════════════

async def separate_vocals(
    audio_path: Path,
    output_path: Optional[Path] = None,
    model_name: str = "htdemucs",
    chunk_minutes: int = 6,
    device_preference: str = "cpu",
    timeout_seconds: int = 0,
) -> Path:
    """
    Demucs를 사용하여 오디오에서 보컬 트랙을 분리합니다.

    배경 음악을 제거하고 음성만 추출하여 STT 정확도를 높입니다.

    Args:
        audio_path: 원본 WAV 파일 경로
        output_path: 보컬 WAV 출력 경로 (None이면 자동 생성)
        model_name: Demucs 모델명 (htdemucs 권장)

    Returns:
        보컬 WAV 파일 경로
    """
    logger.info(f"[Demucs] 보컬 분리 시작: {audio_path.name} (모델: {model_name})")

    if output_path is None:
        output_path = audio_path.parent / f"{audio_path.stem}_vocals.wav"
    working_output_path = output_path.with_name(
        f".{output_path.stem}.{os.getpid()}.tmp{output_path.suffix}"
    )
    working_output_path.unlink(missing_ok=True)

    import multiprocessing as mp

    ctx = mp.get_context("spawn")
    result_parent, result_child = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_separate_vocals_worker,
        args=(
            str(audio_path),
            str(working_output_path),
            model_name,
            chunk_minutes,
            device_preference,
            result_child,
        ),
        daemon=True,
    )
    proc.start()
    result_child.close()

    deadline = None
    if timeout_seconds and timeout_seconds > 0:
        deadline = asyncio.get_running_loop().time() + timeout_seconds

    async def _stop_process(grace: float) -> None:
        """프로세스를 이벤트 루프를 막지 않고 정리합니다.

        ``proc.join()`` 은 동기 블로킹이라 타임아웃 경로에서 최대 9초 동안
        모든 HTTP 요청(팝업의 1.5초 주기 폴링 포함)이 멈춥니다. 이 작업은
        전역 파이프라인 락을 잡은 상태이므로 응답 정지는 곧 전체 정지입니다.
        """
        if not proc.is_alive():
            return
        proc.terminate()
        try:
            await asyncio.to_thread(proc.join, grace)
        except Exception:
            pass
        if proc.is_alive():
            proc.kill()
            try:
                await asyncio.to_thread(proc.join, 2.0)
            except Exception:
                pass

    try:
        try:
            while proc.is_alive():
                if deadline is not None and asyncio.get_running_loop().time() > deadline:
                    logger.warning("[Demucs] 타임아웃 초과. 작업 프로세스를 종료합니다.")
                    await _stop_process(5.0)
                    raise asyncio.TimeoutError("Demucs timed out")
                await asyncio.sleep(1.0)
        finally:
            if proc.is_alive():
                logger.warning("[Demucs] 태스크 취소됨. 작업 프로세스를 정리합니다.")
                await _stop_process(2.0)

        await asyncio.to_thread(proc.join, 2.0)
        if proc.exitcode not in (0, None) and not result_parent.poll():
            raise RuntimeError(f"Demucs 프로세스 비정상 종료 (exit={proc.exitcode})")
        if not result_parent.poll():
            raise RuntimeError("Demucs 결과를 받지 못했습니다.")
        result = result_parent.recv()
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "Demucs 실패"))
        result_path = Path(result["path"])
        if result_path != working_output_path or not result_path.exists():
            raise RuntimeError("Demucs 임시 결과 파일이 유효하지 않습니다.")
        result_path.replace(output_path)
        result_path = output_path
    finally:
        result_parent.close()
        working_output_path.unlink(missing_ok=True)

    logger.info(f"[Demucs] 보컬 분리 완료: {result_path.name}")
    return result_path




def _separate_vocals_worker(
    audio_path: str,
    output_path: str,
    model_name: str,
    chunk_minutes: int,
    device_preference: str,
    result_conn,
) -> None:
    """Demucs 작업을 별도 프로세스로 실행해 타임아웃 시 안전하게 종료 가능하게 합니다."""
    try:
        result = _separate_vocals_sync(
            audio_path=Path(audio_path),
            output_path=Path(output_path),
            model_name=model_name,
            chunk_minutes=chunk_minutes,
            device_preference=device_preference,
        )
        try:
            result_conn.send({"ok": True, "path": str(result)})
        except (BrokenPipeError, OSError):
            pass
    except Exception as e:
        try:
            result_conn.send({"ok": False, "error": str(e)})
        except (BrokenPipeError, OSError):
            pass
    finally:
        try:
            result_conn.close()
        except Exception:
            pass


def _separate_vocals_sync(
    audio_path: Path,
    output_path: Path,
    model_name: str,
    chunk_minutes: int = 6,
    device_preference: str = "cpu",
) -> Path:
    """동기 보컬 분리 처리 (executor에서 실행)

    긴 오디오를 청크 단위로 나눠서 처리하여 메모리 사용량을 제한합니다.
    16GB RAM 환경에서도 안정적으로 동작합니다.

    Args:
        chunk_minutes: 한 번에 처리할 오디오 길이 (분). 기본 6분.
        device_preference: demucs 실행 디바이스 (cpu/mps/auto)
    """
    if not settings.ai_enabled:
        raise RuntimeError("AI 비활성 모드에서는 Demucs를 실행하지 않습니다.")

    import gc
    import soundfile as sf
    import torch
    import torchaudio
    from demucs.pretrained import get_model
    from demucs.apply import apply_model

    if not settings.ai_model_downloads_enabled:
        from demucs.pretrained import REMOTE_ROOT, _parse_remote_files
        import yaml

        bag_path = REMOTE_ROOT / f"{model_name}.yaml"
        if bag_path.exists():
            signatures = yaml.safe_load(bag_path.read_text(encoding="utf-8")).get("models", [])
        else:
            signatures = [model_name]
        remote_models = _parse_remote_files(REMOTE_ROOT / "files.txt")
        checkpoint_dir = Path(torch.hub.get_dir()) / "checkpoints"
        missing = [
            signature
            for signature in signatures
            if signature not in remote_models
            or not (checkpoint_dir / Path(remote_models[signature]).name).exists()
        ]
        if missing:
            raise RuntimeError(
                "Demucs 모델이 로컬 캐시에 없습니다: "
                + ", ".join(missing)
                + ". AI_MODEL_DOWNLOADS_ENABLED=false이므로 자동 다운로드하지 않습니다."
            )

    # 모델 로드 (다운로드 차단 모드에서는 위에서 캐시 존재를 먼저 검증)
    model = get_model(model_name)
    model.eval()

    # 디바이스 선택
    pref = (device_preference or "cpu").lower()
    device = "cpu"
    if pref == "mps":
        if torch.backends.mps.is_available():
            try:
                device = "mps"
                model = model.to(device)
                logger.info("[Demucs] MPS (Apple Silicon GPU) 사용")
            except Exception:
                device = "cpu"
                model = model.to(device)
                logger.info("[Demucs] CPU 사용 (MPS 실패)")
        else:
            model = model.to(device)
            logger.info("[Demucs] CPU 사용 (MPS 미지원)")
    elif pref == "auto" and torch.backends.mps.is_available():
        try:
            device = "mps"
            model = model.to(device)
            logger.info("[Demucs] MPS (Apple Silicon GPU) 사용")
        except Exception:
            device = "cpu"
            model = model.to(device)
            logger.info("[Demucs] CPU 사용 (MPS 실패)")
    else:
        model = model.to(device)
        logger.info("[Demucs] CPU 사용")

    target_sr = model.samplerate
    source_names = model.sources
    vocals_idx = source_names.index("vocals")

    # 오디오 메타정보만 먼저 확인 (soundfile 사용 — torchaudio 호환성 문제 회피)
    sf_info = sf.info(str(audio_path))
    total_frames = sf_info.frames
    file_sr = sf_info.samplerate
    total_seconds = total_frames / file_sr
    chunk_frames = int(chunk_minutes * 60 * file_sr)

    # 오버랩: 청크 경계에서 아티팩트 방지 (5초)
    overlap_frames = int(5 * file_sr)

    num_chunks = max(1, (total_frames + chunk_frames - 1) // chunk_frames)
    logger.info(
        f"[Demucs] 청크 분리 모드: {total_seconds:.0f}초 → "
        f"{num_chunks}개 청크 ({chunk_minutes}분 단위)"
    )

    # STT용 16kHz 리샘플러
    resampler_out = torchaudio.transforms.Resample(target_sr, 16000)
    # 원본→Demucs 리샘플러 (필요 시)
    resampler_in = None
    if file_sr != target_sr:
        resampler_in = torchaudio.transforms.Resample(file_sr, target_sr)

    all_vocals_16k = []

    for i in range(num_chunks):
        # 청크 범위 계산 (오버랩 포함)
        chunk_start = i * chunk_frames
        chunk_end = min(total_frames, (i + 1) * chunk_frames)
        start = max(0, chunk_start - overlap_frames)
        end = min(total_frames, chunk_end + overlap_frames)
        logger.info(
            f"[Demucs] 청크 {i + 1}/{num_chunks} 처리 중 "
            f"({start / file_sr:.0f}s ~ {end / file_sr:.0f}s)"
        )

        # 청크만 메모리에 로드 (soundfile 사용)
        data, sr = sf.read(
            str(audio_path),
            start=start,
            stop=end,
            dtype="float32",
        )
        # soundfile: (frames, channels) or (frames,) → torch: (channels, frames)
        waveform = torch.from_numpy(data)
        if waveform.dim() == 1:
            waveform = waveform.unsqueeze(0)  # (1, frames)
        else:
            waveform = waveform.T  # (channels, frames)

        # 리샘플링
        if resampler_in is not None:
            waveform = resampler_in(waveform)

        # 모노 → 스테레오
        if waveform.shape[0] == 1:
            waveform = waveform.repeat(2, 1)

        # 정규화 + 배치 차원
        ref = waveform.mean(0)
        ref_std = ref.std()
        if float(ref_std) < 1e-6:
            ref_std = torch.tensor(1.0)
        waveform = (waveform - ref.mean()) / ref_std
        waveform = waveform.unsqueeze(0).to(device)

        # 분리 수행
        with torch.no_grad():
            sources = apply_model(model, waveform, device=device, progress=False)

        vocals = sources[0, vocals_idx]
        vocals = vocals * ref_std + ref.mean()
        vocals_mono = vocals.mean(dim=0, keepdim=True).cpu()
        vocals_16k = resampler_out(vocals_mono)

        # 실제 읽은 좌·우 오버랩 길이를 16kHz 샘플 수로 환산해 정확히 잘라냅니다.
        # 마지막 청크 길이가 5초 미만일 때도 직전 청크의 실제 오디오를 잘라내지 않습니다.
        left_overlap_frames = chunk_start - start
        right_overlap_frames = end - chunk_end
        left_16k = round(left_overlap_frames * 16000 / file_sr)
        right_16k = round(right_overlap_frames * 16000 / file_sr)
        trim_end = vocals_16k.shape[1] - right_16k if right_16k > 0 else vocals_16k.shape[1]
        vocals_16k = vocals_16k[:, left_16k:max(left_16k, trim_end)]

        all_vocals_16k.append(vocals_16k)

        # 메모리 해제
        del waveform, sources, vocals, vocals_mono
        if device == "mps":
            torch.mps.empty_cache()
        gc.collect()

    # 모든 청크 결합 + soundfile로 저장
    final_vocals = torch.cat(all_vocals_16k, dim=1)
    sf.write(str(output_path), final_vocals.squeeze(0).numpy(), 16000)

    logger.info(
        f"[Demucs] 보컬 추출 완료: {output_path.name} "
        f"({total_seconds:.0f}초, {output_path.stat().st_size / 1024 / 1024:.1f}MB)"
    )

    return output_path


def _concatenate_files(sources: list[Path], destination: Path) -> None:
    with open(destination, "wb") as out:
        for source in sources:
            with open(source, "rb") as src:
                shutil.copyfileobj(src, out, length=1024 * 1024)


async def merge_webm_chunks(chunk_dir: Path, output_path: Path) -> Path:
    """
    WebM 오디오 청크들을 하나의 WAV 파일로 병합.

    MediaRecorder의 timeslice 청크는 첫 번째만 완전한 WebM 헤더를 갖고
    나머지는 연속 Cluster 데이터만 포함하므로 개별 디코딩이 불가능.
    → 모든 청크 바이너리를 하나의 WebM으로 이어붙인 뒤 ffmpeg로 WAV 변환.

    Args:
        chunk_dir: 청크 파일들이 있는 디렉토리
        output_path: 출력 WAV 파일 경로

    Returns:
        생성된 WAV 파일 경로
    """
    chunks = sorted(chunk_dir.glob("chunk_*.webm"), key=lambda p: int(p.stem.split("_")[1]))

    if not chunks:
        raise FileNotFoundError(f"청크 파일을 찾을 수 없습니다: {chunk_dir}")

    logger.info(f"병합 시작: {len(chunks)}개 청크 → {output_path.name}")

    # 1단계: 모든 WebM 청크를 바이너리로 이어붙여 하나의 WebM 파일 생성
    # 임시 파일을 고유한 이름으로 만들어 동시 호출이 같은 경로를 공유하지
    # 않게 하고, 어떤 경로로 실패해도 수백 MB가 남지 않게 합니다.
    merged_webm = chunk_dir / f".merged-{os.getpid()}-{uuid.uuid4().hex[:8]}.webm"
    # 6시간 녹음은 수백 MB라 이벤트 루프에서 이어붙이면 그동안 모든 API가 멈춥니다.
    # 확장자가 .wav 여야 ffmpeg 가 출력 형식을 WAV 로 고릅니다.
    working_output = output_path.with_name(
        f".{output_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.wav"
    )
    try:
        await asyncio.to_thread(_concatenate_files, chunks, merged_webm)

        merged_size = merged_webm.stat().st_size / 1024 / 1024
        logger.info(f"WebM 병합 완료: {merged_size:.1f}MB ({len(chunks)}개 청크)")

        # 2단계: 병합된 WebM을 WAV로 변환
        cmd = [
            _get_ffmpeg_bin(), *_FFMPEG_QUIET_ARGS, "-y",
            "-i", str(merged_webm),
            "-ac", "1",          # 모노
            "-ar", "16000",      # 16kHz (Whisper 최적)
            "-acodec", "pcm_s16le",
            str(working_output),
        ]

        returncode, _, stderr = await _run_media_command(
            cmd, timeout_seconds=FFMPEG_LONG_TIMEOUT_SECONDS, label="ffmpeg 녹음 병합"
        )

        if returncode != 0:
            raise RuntimeError(f"ffmpeg 변환 실패: {stderr.decode(errors='replace')}")
        # 서버가 도중에 죽어도 잘린 WAV 가 최종 경로에 남지 않게 마지막에 이름을 바꿉니다.
        os.replace(working_output, output_path)
    finally:
        merged_webm.unlink(missing_ok=True)
        working_output.unlink(missing_ok=True)

    logger.info(f"병합 완료: {output_path.name} ({output_path.stat().st_size / 1024 / 1024:.1f}MB)")
    return output_path


def read_sync_levels(path: Path, position: float) -> dict:
    """현재 구간 주변만 읽어 20ms 단위 음량을 반환합니다. 원음은 서버에 둡니다."""
    start = max(0, int(position) - 45)
    with wave.open(str(path), "rb") as stream:
        if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (1, 2, 16000):
            raise ValueError("지마쿠 녹음 형식이 아닙니다.")
        if stream.getnframes() <= start * 16000:
            raise ValueError("녹음 구간 밖입니다.")
        stream.setpos(start * 16000)
        samples = array("h", stream.readframes(100 * 16000))
    if sys.byteorder != "little":
        samples.byteswap()
    levels = []
    for index in range(0, len(samples) - 319, 320):
        block = samples[index:index + 320]
        power = sum(map(operator.mul, block, block)) / (320 * 32768 ** 2)
        levels.append(round(10 * math.log10(max(power, 1e-8))))
    return {"start": start, "levels": levels}


async def split_audio(audio_path: Path, chunk_minutes: int = 10) -> list[Path]:
    """
    긴 오디오 파일을 STT 처리를 위해 지정된 분 단위로 분할.

    1.5~2시간 오디오를 10분 청크로 나누어 병렬 STT 처리를 가능하게 함.
    각 청크에 30초 오버랩을 두어 경계에서 잘리는 자막 방지.

    Args:
        audio_path: 원본 오디오 파일 경로
        chunk_minutes: 청크 크기 (분)

    Returns:
        분할된 청크 파일 경로 리스트
    """
    # 전체 오디오 길이 확인
    duration = await get_audio_duration(audio_path)
    if duration is None:
        raise RuntimeError(f"오디오 길이를 확인할 수 없습니다: {audio_path}")

    chunk_seconds = chunk_minutes * 60
    overlap_seconds = 30  # 경계 오버랩 (Whisper는 청크 양쪽 끝에서 인식률 저하)

    chunks_dir = audio_path.parent / f"{audio_path.stem}_chunks"
    chunks_dir.mkdir(exist_ok=True)

    chunk_paths: list[Path] = []
    start = 0.0
    idx = 0

    while start < duration:
        chunk_path = chunks_dir / f"stt_chunk_{idx:03d}.wav"
        # 마지막 청크가 아닌 경우 오버랩 추가
        end = min(start + chunk_seconds + overlap_seconds, duration)
        actual_duration = end - start

        cmd = [
            _get_ffmpeg_bin(), *_FFMPEG_QUIET_ARGS, "-y",
            "-ss", str(start),
            "-t", str(actual_duration),
            "-i", str(audio_path),
            "-ac", "1",
            "-ar", "16000",
            "-acodec", "pcm_s16le",
            str(chunk_path),
        ]

        returncode, _, stderr = await _run_media_command(
            cmd, timeout_seconds=FFMPEG_SEGMENT_TIMEOUT_SECONDS, label=f"ffmpeg 분할 (chunk {idx})"
        )

        if returncode != 0:
            raise RuntimeError(f"ffmpeg 분할 실패 (chunk {idx}): {stderr.decode(errors='replace')}")

        chunk_paths.append(chunk_path)
        logger.info(
            f"청크 분할: {chunk_path.name} "
            f"({start:.0f}s ~ {end:.0f}s, {actual_duration:.0f}s)"
        )

        start += chunk_seconds  # 다음 청크 시작 (오버랩 제외)
        idx += 1

    logger.info(f"분할 완료: {len(chunk_paths)}개 청크 생성")
    return chunk_paths


async def extract_audio_segment(
    audio_path: Path,
    output_path: Path,
    start_seconds: float,
    duration_seconds: float,
) -> Path:
    """원본 오디오에서 특정 구간만 16kHz 모노 WAV로 추출합니다."""
    cmd = [
        _get_ffmpeg_bin(), *_FFMPEG_QUIET_ARGS, "-y",
        "-ss", str(max(start_seconds, 0)),
        "-t", str(max(duration_seconds, 0.1)),
        "-i", str(audio_path),
        "-ac", "1",
        "-ar", "16000",
        "-acodec", "pcm_s16le",
        str(output_path),
    ]

    returncode, _, stderr = await _run_media_command(
        cmd, timeout_seconds=FFMPEG_SEGMENT_TIMEOUT_SECONDS, label="ffmpeg 구간 추출"
    )

    if returncode != 0:
        raise RuntimeError(f"ffmpeg 구간 추출 실패: {stderr.decode(errors='replace')}")

    return output_path


async def split_audio_by_vad(
    audio_path: Path,
    vad_segments: list[dict],
    total_duration: float,
    target_chunk_minutes: int = 8,
    min_gap_ms: int = 300,
) -> Optional[list[tuple[Path, float]]]:
    """
    VAD 기반 지능형 오디오 분할.

    음성이 없는 침묵 구간(갭)에서만 분할하여 발화가 잘리는 것을 원천 방지합니다.
    고정 시간 분할과 달리 오버랩이 필요 없어 중복·누락 문제가 해소됩니다.

    Args:
        audio_path: 원본 오디오 파일 경로
        vad_segments: VAD 음성 구간 리스트 [{"start": float, "end": float}, ...]
        total_duration: 전체 오디오 길이 (초)
        target_chunk_minutes: 목표 청크 크기 (분)
        min_gap_ms: 분할 후보로 사용할 최소 침묵 갭 (ms)

    Returns:
        (청크 파일 경로, 원본 기준 시작 시간(초)) 튜플 리스트.
        None이면 분할 불가 → 기존 고정 분할로 폴백.
    """
    target_sec = target_chunk_minutes * 60

    # ── 1. 음성 구간 사이 침묵 갭에서 분할 후보 수집 ──
    candidates: list[float] = []
    for i in range(len(vad_segments) - 1):
        gap_start = vad_segments[i]["end"]
        gap_end = vad_segments[i + 1]["start"]
        gap_ms = (gap_end - gap_start) * 1000
        if gap_ms >= min_gap_ms:
            candidates.append((gap_start + gap_end) / 2)

    if not candidates:
        logger.warning("[VAD Split] 적절한 침묵 갭 없음, 고정 분할로 폴백")
        return None

    # ── 2. 탐욕적 분할: 목표 길이 도달 시 가장 가까운 갭에서 분할 ──
    split_points: list[float] = []
    last_split = 0.0

    for point in candidates:
        if point - last_split >= target_sec:
            split_points.append(point)
            last_split = point

    # 마지막 청크가 target 의 1.8배 이상이면 추가 분할 시도
    remaining = total_duration - last_split
    if remaining > target_sec * 1.8:
        best = None
        for point in candidates:
            if point <= last_split:
                continue
            time_from_last = point - last_split
            time_to_end = total_duration - point
            if time_from_last >= target_sec * 0.5 and time_to_end >= target_sec * 0.3:
                best = point
                if time_from_last >= target_sec:
                    break
        if best is not None:
            split_points.append(best)
            split_points.sort()

    if not split_points:
        # 전체 오디오가 target 보다 짧거나 적절한 분할 지점이 없음
        logger.warning("[VAD Split] 분할 지점 결정 불가, 고정 분할로 폴백")
        return None

    # ── 3. 청크 경계 결정 ──
    boundaries = [0.0] + split_points + [total_duration]

    # ── 4. ffmpeg 로 각 청크 추출 ──
    chunks_dir = audio_path.parent / f"{audio_path.stem}_chunks"
    chunks_dir.mkdir(exist_ok=True)

    chunk_info: list[tuple[Path, float]] = []

    for idx in range(len(boundaries) - 1):
        chunk_start = boundaries[idx]
        chunk_end = boundaries[idx + 1]
        chunk_duration = chunk_end - chunk_start

        chunk_path = chunks_dir / f"stt_chunk_{idx:03d}.wav"

        cmd = [
            _get_ffmpeg_bin(), *_FFMPEG_QUIET_ARGS, "-y",
            "-ss", str(chunk_start),
            "-t", str(chunk_duration),
            "-i", str(audio_path),
            "-ac", "1",
            "-ar", "16000",
            "-acodec", "pcm_s16le",
            str(chunk_path),
        ]

        returncode, _, stderr = await _run_media_command(
            cmd, timeout_seconds=FFMPEG_SEGMENT_TIMEOUT_SECONDS, label=f"ffmpeg VAD 분할 (chunk {idx})"
        )

        if returncode != 0:
            raise RuntimeError(
                f"ffmpeg VAD 분할 실패 (chunk {idx}): {stderr.decode(errors='replace')}"
            )

        chunk_info.append((chunk_path, chunk_start))

        logger.info(
            f"[VAD Split] 청크 {idx}: "
            f"{chunk_start:.1f}s ~ {chunk_end:.1f}s ({chunk_duration:.1f}s)"
        )

    logger.info(
        f"[VAD Split] 분할 완료: {len(chunk_info)}개 청크 "
        f"(목표 {target_chunk_minutes}분, 갭 ≥{min_gap_ms}ms)"
    )
    return chunk_info


async def get_audio_duration(audio_path: Path) -> Optional[float]:
    """오디오 파일 길이(초) 확인 (캐시 적용, WAV 우선, 필요 시 ffprobe)"""
    stat = None
    key = None
    try:
        if audio_path.exists():
            stat = audio_path.stat()
            key = str(audio_path.resolve())
            with _duration_cache_lock:
                cached = _duration_cache.get(key)
                if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                    return cached[2]
    except OSError:
        stat = None
        key = None

    duration: Optional[float] = None

    # WAV는 표준 라이브러리로 길이 계산 (ffprobe 의존 제거)
    if audio_path.suffix.lower() == ".wav":
        try:
            import wave
            with wave.open(str(audio_path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0:
                    duration = frames / rate
        except Exception:
            pass

    if duration is None:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            ffmpeg_bin = _get_ffmpeg_bin()
            candidate = Path(ffmpeg_bin).with_name("ffprobe")
            if candidate.exists():
                ffprobe_bin = str(candidate)
            else:
                return None

        cmd = [
            ffprobe_bin,
            "-v", "quiet",
            "-show_entries", "format=duration",
            "-of", "csv=p=0",
            str(audio_path),
        ]

        try:
            returncode, stdout, _ = await _run_media_command(
                cmd, timeout_seconds=FFPROBE_TIMEOUT_SECONDS, label="ffprobe 길이 확인"
            )
        except RuntimeError as exc:
            logger.warning("%s", exc)
            return None

        if returncode == 0:
            try:
                duration = float(stdout.decode().strip())
            except ValueError:
                duration = None

    if duration is not None and key and stat:
        with _duration_cache_lock:
            if len(_duration_cache) > 1000:
                _duration_cache.clear()
            _duration_cache[key] = (stat.st_mtime_ns, stat.st_size, duration)

    return duration


def cleanup_chunks(chunks_dir: Path) -> None:
    """STT 처리 완료 후 청크 파일 정리"""
    if chunks_dir.exists():
        for f in chunks_dir.iterdir():
            f.unlink(missing_ok=True)
        chunks_dir.rmdir()
        logger.info(f"청크 정리 완료: {chunks_dir}")


async def extract_audio_from_video(video_path: Path, output_path: Path) -> Path:
    """비디오 파일에서 오디오를 16kHz 무압축 WAV 포맷으로 추출합니다."""
    # 이미 추출된 유효한 오디오 파일이 있으면 즉시 재사용 (중복 추출 및 디스크 낭비 방지)
    if output_path.exists() and output_path.stat().st_size > 1024 * 1024:
        logger.info(
            "이미 추출된 오디오 파일이 존재하여 재사용합니다: %s (크기: %.1f MB)",
            output_path.name,
            output_path.stat().st_size / (1024 * 1024),
        )
        return output_path

    logger.info(f"비디오에서 오디오 추출 시작: {video_path.name} -> {output_path.name}")
    ffmpeg_bin = _get_ffmpeg_bin()
    # 확장자가 .wav 여야 ffmpeg 가 출력 형식을 WAV 로 고릅니다.
    working_output = output_path.with_name(
        f".{output_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.wav"
    )

    # 16kHz, mono, pcm_s16le (wav)
    cmd = [
        ffmpeg_bin,
        *_FFMPEG_QUIET_ARGS,
        "-y",
        "-i", str(video_path),
        "-vn",
        "-acodec", "pcm_s16le",
        "-ar", "16000",
        "-ac", "1",
        str(working_output),
    ]

    try:
        returncode, _, stderr = await _run_media_command(
            cmd, timeout_seconds=FFMPEG_LONG_TIMEOUT_SECONDS, label="ffmpeg 오디오 추출"
        )
    except BaseException:
        # 위의 재사용 검사가 잘린 WAV를 완성본으로 오인하지 않게 합니다.
        working_output.unlink(missing_ok=True)
        raise

    if returncode != 0:
        working_output.unlink(missing_ok=True)
        err_msg = stderr.decode(errors="replace").strip()
        logger.error(f"ffmpeg 오디오 추출 실패: {err_msg}")
        raise RuntimeError(f"FFmpeg 오디오 추출 오류 (code {returncode}): {err_msg}")

    # 서버가 도중에 죽어도 잘린 WAV 가 최종 경로에 남지 않게 마지막에 이름을 바꿉니다.
    os.replace(working_output, output_path)
    logger.info(f"비디오에서 오디오 추출 완료: {output_path}")
    return output_path
