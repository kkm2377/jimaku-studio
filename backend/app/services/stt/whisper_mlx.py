"""mlx-whisper STT 엔진 (Apple Silicon 최적화)

Apple Silicon(M1/M2/M3/M4)의 MLX 프레임워크를 활용하여
faster-whisper보다 더 빠른 음성 인식을 제공합니다.

참고: https://github.com/borinomi/mlx-whisper
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from datetime import timedelta
from pathlib import Path

import srt

from ...config import settings
from .base import DetectedTranscription, STTEngine

logger = logging.getLogger(__name__)


def _ensure_ffmpeg_available() -> None:
    """mlx-whisper가 필요로 하는 ffmpeg 바이너리를 PATH에서 보장합니다."""
    if shutil.which("ffmpeg"):
        return

    try:
        import imageio_ffmpeg
        ffmpeg_bin = Path(imageio_ffmpeg.get_ffmpeg_exe())

        # imageio-ffmpeg는 바이너리 이름이 "ffmpeg"가 아닐 수 있어
        # mlx-whisper(subprocess 'ffmpeg')가 찾을 수 있도록 별칭을 만듭니다.
        shim_dir = Path(__file__).resolve().parents[3] / "data" / ".bin"
        shim_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_shim = shim_dir / "ffmpeg"

        if not ffmpeg_shim.exists():
            ffmpeg_shim.symlink_to(ffmpeg_bin)

        os.environ["PATH"] = f"{shim_dir}:{os.environ.get('PATH', '')}"
        logger.info(f"mlx-whisper ffmpeg shim 적용: {ffmpeg_shim} -> {ffmpeg_bin}")
    except Exception as e:
        raise RuntimeError(
            "ffmpeg를 찾을 수 없습니다. STT를 위해 imageio-ffmpeg 설치가 필요합니다."
        ) from e


class WhisperMLXEngine(STTEngine):
    """mlx-whisper 기반 Apple Silicon 최적화 STT 엔진"""

    # 실제 제품 기본값입니다. ``docs/stt-model-benchmark-m5-24gb.md`` 에서
    # M5 24GB 로도 large-v3 가 더 정확하지 않음을 확인해 turbo 로 확정했습니다.
    DEFAULT_MODEL = "large-v3-turbo"

    def __init__(self, model_size: str | None = None):
        self.model_size = model_size or self.DEFAULT_MODEL
        self._diagnostic_buffer: list[dict] = []
        self._diagnostic_lock = threading.Lock()
        # mlx-whisper 모델 매핑
        self._model_map = {
            "tiny": "mlx-community/whisper-tiny-mlx",
            "base": "mlx-community/whisper-base-mlx",
            "small": "mlx-community/whisper-small-mlx",
            "medium": "mlx-community/whisper-medium-mlx",
            "large-v3": "mlx-community/whisper-large-v3-mlx",
            "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
        }

        # 한국어 파인튜닝 turbo 계열(ghost613, batisay)은 매핑에서 제거했습니다.
        # 읽기 음성 벤치마크 CER 는 excellent 였지만 실제 TV 방송에서 문장이
        # 깨졌습니다. 예: 180초 클립에서 "현악기 소리에 여러 가지 소리
        # 레이어드를 쌓으면 멋있을 수 있을 거라고 자신했거든요" 를
        # "카능팅 버튼 호가지로 소리 레이얼드를 쌓으면 역할 수 있을 수
        # facebook governo" 로 인식했습니다. 모델 가중치도 캐시에서 지웠습니다.
        # 예전 세션 스냅샷에 이름이 남아 있어도 아래 fallback 으로 안전하게
        # turbo 로 떨어집니다.

    def _get_model_path(self) -> str:
        """자동 다운로드 정책을 지키며 HuggingFace 모델 경로를 반환합니다."""
        # 이름을 못 알아보면 실제 기본값으로 떨어뜨립니다. 예전에는
        # large-v3 로 떨어졌는데, 그 모델은 캐시에서 지웠으므로 오타 하나로
        # "모델이 로컬 캐시에 없습니다" 라는 성질 다른 오류가 났습니다.
        # 조용히 바꾸지 않고 왜 바뀌는지 남깁니다. 낡은 세션 스냅샷이나
        # 철회된 모델 이름(ko-turbo-4bit 등)이 여기 걸립니다.
        if self.model_size not in self._model_map:
            logger.warning(
                "알 수 없는 STT 모델 %r 이므로 기본값 %r 을 사용합니다",
                self.model_size, self.DEFAULT_MODEL,
            )
        model_repo = self._model_map.get(
            self.model_size, self._model_map[self.DEFAULT_MODEL]
        )
        if settings.ai_model_downloads_enabled:
            return model_repo

        try:
            from huggingface_hub import snapshot_download

            return snapshot_download(repo_id=model_repo, local_files_only=True)
        except Exception as exc:
            raise RuntimeError(
                f"Whisper 모델이 로컬 캐시에 없습니다: {model_repo}. "
                "AI_MODEL_DOWNLOADS_ENABLED=false이므로 자동 다운로드하지 않습니다."
            ) from exc

    async def transcribe(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        """
        mlx-whisper로 음성을 텍스트로 변환.

        Args:
            audio_path: WAV 파일 경로
            context_hint: 유저가 제공한 컨텍스트 힌트 (출연자 이름, 프로그램명 등)
            language: 오디오 원본 언어

        Returns:
            srt.Subtitle 리스트
        """
        import asyncio

        logger.info(f"mlx-whisper STT 시작: {audio_path.name} (모델: {self.model_size}, 언어: {language})")

        loop = asyncio.get_event_loop()
        subtitles = await loop.run_in_executor(None, self._transcribe_sync, audio_path, context_hint, language)

        logger.info(f"mlx-whisper STT 완료: {audio_path.name} → {len(subtitles)}개 자막")
        return subtitles

    async def transcribe_rescue(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        """VAD로 확인된 짧은 공백을 완화된 필터 기준으로 재인식합니다."""
        import asyncio

        logger.info(f"mlx-whisper 공백 복구 시작: {audio_path.name}")
        loop = asyncio.get_event_loop()
        subtitles = await loop.run_in_executor(
            None,
            self._transcribe_sync,
            audio_path,
            context_hint,
            language,
            True,
        )
        logger.info(f"mlx-whisper 공백 복구 완료: {audio_path.name} → {len(subtitles)}개 자막")
        return subtitles

    async def transcribe_with_language_detection(
        self,
        audio_path: Path,
        context_hint: str = "",
    ) -> DetectedTranscription:
        """mlx-whisper가 실제로 자동 감지한 언어와 자막을 함께 반환합니다."""
        import asyncio

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            self._transcribe_sync,
            audio_path,
            context_hint,
            "auto",
            False,
            True,
        )

    def consume_filter_diagnostics(self) -> list[dict]:
        with self._diagnostic_lock:
            diagnostics = list(self._diagnostic_buffer)
            self._diagnostic_buffer.clear()
        return diagnostics

    def _transcribe_sync(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
        rescue_mode: bool = False,
        include_detection: bool = False,
    ) -> list[srt.Subtitle] | DetectedTranscription:
        """동기 STT 처리"""
        _ensure_ffmpeg_available()
        import mlx_whisper

        model_path = self._get_model_path()
        logger.info(f"mlx-whisper 모델: {model_path}")

        # 언어 코드에 따른 기본 프롬프트 분기
        lang_names = {
            "ko": "한국어 방송 프로그램의 대화",
            "en": "English conversation or broadcast",
            "ja": "日本語のテレビ番組の対話",
            "zh": "中文广播节目对话"
        }
        lang_name = lang_names.get(language, "conversation")
        base_prompt = f"This is a transcription of a {lang_name}."
        if context_hint:
            prompt = f"{base_prompt} {context_hint}"
            logger.info(f"컨텍스트 힌트 적용: {context_hint}")
        else:
            prompt = base_prompt

        stt_lang = None if language in ("auto", None) else language

        transcribe_args = {
            "audio": str(audio_path),
            "path_or_hf_repo": model_path,
            "word_timestamps": True,
            "verbose": False,
            # 장시간 오디오에서 자기 이전 출력을 조건으로 삼으면, 앞 문장의
            # 오류가 뒤로 전파되며 특정 구간을 통째로 건너뛰거나 같은 문장을
            # 되풀이합니다. 실제로 이 옵션 하나로 180초 클립의 구간 수가
            # 2 → 14개, 커버리지가 32초 → 174초로 바뀌었습니다. 긴 오디오는
            # Whisper 도 기본 권고대로 이 값을 끄는 편이 안전합니다.
            "condition_on_previous_text": False,
        }
        if not rescue_mode:
            transcribe_args["initial_prompt"] = prompt
        if rescue_mode:
            # 짧은 VAD 확인 구간에서는 Whisper 내부 디코더도 완화해야
            # 30초 창이 통째로 무음/실패 처리되는 현상을 다시 검토할 수 있습니다.
            transcribe_args.update({
                "no_speech_threshold": 0.85,
                "logprob_threshold": -1.5,
                "compression_ratio_threshold": 3.0,
                "condition_on_previous_text": False,
            })
        if stt_lang:
            transcribe_args["language"] = stt_lang

        import gc
        import mlx.core as mx

        memory_limit = int(settings.mlx_memory_limit_gb * 1024**3)
        cache_limit = int(settings.mlx_cache_limit_mb * 1024**2)
        mx.set_memory_limit(memory_limit)
        mx.set_cache_limit(cache_limit)
        mx.reset_peak_memory()
        logger.info(
            "MLX 메모리 보호 적용: limit=%.1fGiB, cache=%dMiB",
            settings.mlx_memory_limit_gb,
            settings.mlx_cache_limit_mb,
        )
        try:
            result = mlx_whisper.transcribe(**transcribe_args)
        finally:
            try:
                active_gb = mx.get_active_memory() / 1024**3
                cache_mb = mx.get_cache_memory() / 1024**2
                peak_gb = mx.get_peak_memory() / 1024**3
                logger.info(
                    "MLX 메모리 사용: active=%.2fGiB, cache=%.0fMiB, peak=%.2fGiB",
                    active_gb,
                    cache_mb,
                    peak_gb,
                )
                mx.clear_cache()
                mx.reset_peak_memory()
            finally:
                gc.collect()

        subtitles: list[srt.Subtitle] = []
        skipped = {"no_speech": 0, "low_confidence": 0, "repetitive": 0}
        diagnostics: list[dict] = []
        thresholds = {
            "no_speech": 0.85 if rescue_mode else 0.6,
            "avg_logprob": -1.5 if rescue_mode else -1.0,
            "compression_ratio": 3.0 if rescue_mode else 2.4,
        }

        def record_skip(reason: str) -> None:
            diagnostics.append({
                "audio": audio_path.name,
                "mode": "gap_rescue" if rescue_mode else "primary",
                "reason": reason,
                "start": round(float(start), 3),
                "end": round(float(end), 3),
                "text": text,
                "no_speech_prob": round(float(no_speech_prob), 5),
                "avg_logprob": round(float(avg_logprob), 5),
                "compression_ratio": round(float(compression_ratio), 5),
            })

        segments = result.get("segments", [])
        for i, segment in enumerate(segments, 1):
            start = segment.get("start", 0)
            end = segment.get("end", 0)
            text = segment.get("text", "").strip()

            if not text:
                continue

            # ── 음악/노이즈 구간 hallucination 필터링 ──
            no_speech_prob = segment.get("no_speech_prob", 0)
            avg_logprob = segment.get("avg_logprob", 0)
            compression_ratio = segment.get("compression_ratio", 0)

            # 비음성 확률이 높으면 스킵 (음악, 효과음 등)
            if no_speech_prob > thresholds["no_speech"]:
                skipped["no_speech"] += 1
                record_skip("no_speech")
                continue

            # 모델 신뢰도가 매우 낮으면 스킵
            if avg_logprob < thresholds["avg_logprob"]:
                skipped["low_confidence"] += 1
                record_skip("low_confidence")
                continue

            # 압축률이 높으면 반복 패턴 (hallucination 특징)
            if compression_ratio > thresholds["compression_ratio"]:
                skipped["repetitive"] += 1
                record_skip("repetitive")
                continue

            subtitles.append(srt.Subtitle(
                index=i,
                start=timedelta(seconds=start),
                end=timedelta(seconds=end),
                content=text,
            ))

        total_skipped = sum(skipped.values())
        if total_skipped > 0:
            logger.info(
                f"[mlx] hallucination 필터: {total_skipped}개 세그먼트 제거 "
                f"(비음성={skipped['no_speech']}, "
                f"저신뢰={skipped['low_confidence']}, "
                f"반복={skipped['repetitive']})"
            )

        if diagnostics:
            with self._diagnostic_lock:
                self._diagnostic_buffer.extend(diagnostics)

        if include_detection:
            detected = str(result.get("language") or "").strip().lower() or None
            return DetectedTranscription(
                subtitles=subtitles,
                detected_language=detected,
                # mlx-whisper의 고수준 API는 언어 확률을 반환하지 않습니다.
                language_probability=None,
            )
        return subtitles
