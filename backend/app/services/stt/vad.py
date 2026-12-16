"""Silero VAD (Voice Activity Detection) 전처리 모듈

음성이 있는 구간만 감지하여 타임스탬프를 반환합니다.
음악만 있는 구간을 사전 제거함으로써 Whisper hallucination을 방지합니다.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from ...config import settings

if TYPE_CHECKING:
    import torch

logger = logging.getLogger(__name__)

# Silero VAD 모델 싱글턴 (최초 1회만 로드)
_vad_model = None
_vad_utils = None


def _import_audio_ml():
    """AI 없는 설치에서도 서버가 시작되도록 무거운 오디오 ML 패키지는 사용할 때 불러옵니다."""
    import soundfile as sf
    import torch
    import torchaudio

    return sf, torch, torchaudio


def _load_audio(audio_path: Path, target_sr: int = 16000) -> torch.Tensor:
    """오디오 파일을 로드하여 모노/target_sr로 변환한 1D Tensor를 반환"""
    sf, torch, torchaudio = _import_audio_ml()
    # soundfile 사용 (torchaudio 2.10+ 호환성 문제 회피)
    data, sr = sf.read(str(audio_path), dtype="float32")
    waveform = torch.from_numpy(data)

    # soundfile: (frames,) for mono, (frames, channels) for multi-channel
    if waveform.dim() == 1:
        waveform = waveform.unsqueeze(0)  # (1, frames)
    else:
        waveform = waveform.T  # (channels, frames)

    # 모노 변환
    if waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)

    # 리샘플링
    if sr != target_sr:
        resampler = torchaudio.transforms.Resample(sr, target_sr)
        waveform = resampler(waveform)

    return waveform.squeeze(0)  # (samples,) 1D


def _load_vad_model():
    """Silero VAD 모델을 로드 (싱글턴)"""
    global _vad_model, _vad_utils
    if _vad_model is None:
        _, torch, _ = _import_audio_ml()
        logger.info("[VAD] Silero VAD 모델 로딩...")
        if settings.ai_model_downloads_enabled:
            _vad_model, utils = torch.hub.load(
                repo_or_dir="snakers4/silero-vad",
                model="silero_vad",
                trust_repo=True,
            )
        else:
            cached_repos = sorted(
                Path(torch.hub.get_dir()).glob("snakers4_silero-vad*")
            )
            if not cached_repos:
                raise RuntimeError(
                    "Silero VAD 모델이 로컬 캐시에 없습니다. "
                    "AI_MODEL_DOWNLOADS_ENABLED=false이므로 자동 다운로드하지 않습니다."
                )
            _vad_model, utils = torch.hub.load(
                repo_or_dir=str(cached_repos[-1]),
                model="silero_vad",
                source="local",
                trust_repo=True,
            )
        _vad_utils = {
            "get_speech_timestamps": utils[0],
            "save_audio": utils[1],
            "read_audio": utils[2],
            "collect_chunks": utils[4],
        }
        logger.info("[VAD] Silero VAD 모델 로드 완료")
    return _vad_model, _vad_utils


def get_speech_segments(
    audio_path: Path,
    min_speech_duration_ms: int = 500,
    min_silence_duration_ms: int = 300,
    threshold: float = 0.5,
    sampling_rate: int = 16000,
) -> list[dict]:
    """
    오디오 파일에서 음성 구간을 감지합니다.

    Args:
        audio_path: WAV 파일 경로
        min_speech_duration_ms: 최소 음성 구간 길이 (ms)
        min_silence_duration_ms: 음성 구간 사이 최소 침묵 길이 (ms)
        threshold: 음성 감지 임계값 (0~1, 높을수록 엄격)
        sampling_rate: 목표 샘플레이트

    Returns:
        음성 구간 리스트: [{"start": float(초), "end": float(초)}, ...]
    """
    model, utils = _load_vad_model()
    get_speech_ts = utils["get_speech_timestamps"]

    logger.info(f"[VAD] 음성 구간 감지 시작: {audio_path.name}")

    # 오디오 로드 (16kHz 모노로 변환) — torchaudio 직접 사용 (sox 백엔드 불필요)
    wav = _load_audio(audio_path, sampling_rate)

    # 음성 타임스탬프 추출
    speech_timestamps = get_speech_ts(
        wav,
        model,
        sampling_rate=sampling_rate,
        min_speech_duration_ms=min_speech_duration_ms,
        min_silence_duration_ms=min_silence_duration_ms,
        threshold=threshold,
        return_seconds=False,  # 샘플 단위로 반환
    )

    # 샘플 → 초 변환
    segments = []
    for ts in speech_timestamps:
        start_sec = ts["start"] / sampling_rate
        end_sec = ts["end"] / sampling_rate
        segments.append({
            "start": round(start_sec, 3),
            "end": round(end_sec, 3),
        })

    total_audio_sec = len(wav) / sampling_rate
    total_speech_sec = sum(s["end"] - s["start"] for s in segments)
    speech_pct = (total_speech_sec / total_audio_sec * 100) if total_audio_sec > 0 else 0.0

    logger.info(
        f"[VAD] 감지 완료: {len(segments)}개 음성 구간, "
        f"음성 {total_speech_sec:.1f}s / 전체 {total_audio_sec:.1f}s "
        f"({speech_pct:.1f}%)"
    )

    return segments
