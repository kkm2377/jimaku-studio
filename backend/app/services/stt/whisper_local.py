"""faster-whisper 로컬 STT 엔진"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

import srt

from ...config import settings
from .base import DetectedTranscription, STTEngine

logger = logging.getLogger(__name__)


class WhisperLocalEngine(STTEngine):
    """faster-whisper 기반 로컬 STT 엔진 (Apple Silicon Metal 가속 지원)"""

    DEFAULT_MODEL = "large-v3-turbo"
    _KNOWN_MODELS = {"tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"}

    def __init__(self, model_size: str = "large-v3-turbo"):
        self.model_size = model_size
        self._model = None

    def _get_model(self):
        """모델 lazy loading (첫 사용 시 로드)"""
        if self._model is None:
            from faster_whisper import WhisperModel

            model_size = self.model_size
            if model_size not in self._KNOWN_MODELS:
                logger.warning(
                    "알 수 없는 STT 모델 %r 이므로 기본값 %r 을 사용합니다",
                    model_size, self.DEFAULT_MODEL,
                )
                model_size = self.DEFAULT_MODEL
            logger.info(f"faster-whisper 모델 로딩: {model_size}")
            local_only = not settings.ai_model_downloads_enabled
            # Apple Silicon: device="auto"로 Metal 가속 시도
            # CPU 전용: device="cpu", compute_type="int8"
            try:
                self._model = WhisperModel(
                    model_size,
                    device="auto",
                    compute_type="auto",
                    local_files_only=local_only,
                )
            except FileNotFoundError as exc:
                # 모델 캐시가 없는 것은 GPU 문제가 아니므로 CPU 로 다시 시도하지 않습니다.
                raise RuntimeError(
                    f"Whisper 모델이 로컬 캐시에 없습니다: {model_size}. "
                    "AI_MODEL_DOWNLOADS_ENABLED=false이면 자동 다운로드하지 않습니다."
                ) from exc
            except Exception as exc:
                logger.warning("GPU 사용 불가, CPU 모드로 전환 (원인: %r)", exc)
                self._model = WhisperModel(
                    model_size,
                    device="cpu",
                    compute_type="int8",
                    local_files_only=local_only,
                )
            logger.info("faster-whisper 모델 로딩 완료")

        return self._model

    async def transcribe(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        """
        로컬 faster-whisper로 음성을 텍스트로 변환.

        Args:
            audio_path: WAV 파일 경로
            context_hint: 유저가 제공한 컨텍스트 힌트 (출연자 이름, 프로그램명 등)
            language: 오디오 원본 언어

        Returns:
            srt.Subtitle 리스트
        """
        import asyncio

        logger.info(f"로컬 STT 시작: {audio_path.name} (언어: {language})")

        # faster-whisper는 동기 API이므로 executor에서 실행
        loop = asyncio.get_event_loop()
        subtitles = await loop.run_in_executor(None, self._transcribe_sync, audio_path, context_hint, language)

        logger.info(f"로컬 STT 완료: {audio_path.name} → {len(subtitles)}개 자막")
        return subtitles

    async def transcribe_with_language_detection(
        self,
        audio_path: Path,
        context_hint: str = "",
    ) -> DetectedTranscription:
        import asyncio

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            self._transcribe_sync,
            audio_path,
            context_hint,
            "auto",
            True,
        )

    def _transcribe_sync(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
        include_detection: bool = False,
    ) -> list[srt.Subtitle] | DetectedTranscription:
        """동기 STT 처리"""
        model = self._get_model()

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
        else:
            prompt = base_prompt

        stt_lang = None if language in ("auto", None) else language

        segments, info = model.transcribe(
            str(audio_path),
            language=stt_lang,
            beam_size=5,
            initial_prompt=prompt,
            vad_filter=True,       # 음성 구간만 처리 (무음 구간 스킵)
            vad_parameters=dict(
                min_silence_duration_ms=500,
            ),
        )

        logger.info(
            f"감지 언어: {info.language} (확률: {info.language_probability:.2f})"
        )

        subtitles: list[srt.Subtitle] = []
        for i, segment in enumerate(segments, 1):
            subtitles.append(srt.Subtitle(
                index=i,
                start=timedelta(seconds=segment.start),
                end=timedelta(seconds=segment.end),
                content=segment.text.strip(),
            ))

        if include_detection:
            return DetectedTranscription(
                subtitles=subtitles,
                detected_language=str(info.language or "").lower() or None,
                language_probability=float(info.language_probability),
            )
        return subtitles
