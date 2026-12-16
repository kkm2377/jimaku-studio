"""Cohere Transcribe 2로 한국어를 전사하고 실패 구간만 Whisper로 복구합니다."""

from __future__ import annotations

import asyncio
import logging
import math
import platform
import re
from dataclasses import dataclass
from datetime import timedelta
from importlib.util import find_spec
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

import srt

from ...config import settings
from ..audio import extract_audio_segment
from .base import DetectedTranscription, STTEngine
from .postprocess import compact_subtitle_text, is_syllable_loop_hallucination_text
from .whisper_mlx import WhisperMLXEngine
from .word_cues import _words_to_subtitles

logger = logging.getLogger(__name__)

MODEL_REPO = "mlx-community/cohere-transcribe-2.0-bf16"
MODEL_REVISION = "238024eb52ebbcdda2d2aa90dc5c6bc8f178106b"
CHECKPOINT_SIGNATURE = f"cohere-mlx-ko:{MODEL_REVISION}:window-rescue-v1"
_SAMPLE_RATE = 16000
_ALIGNMENT_ERRORS = {
    "Not enough audio frames for the transcript's CTC labels",
    "No feasible word boundary alignment for this transcript",
    "Tokenizer and word timestamp vocabulary do not match",
}
_EXTREME_REPEAT = re.compile(r"\b(\w+(?: \w+){1,5})(?: \1){5}\b")


def is_available() -> bool:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    if find_spec("mlx_audio") is None:
        return False
    if settings.ai_model_downloads_enabled:
        return True

    from huggingface_hub import try_to_load_from_cache

    weights = try_to_load_from_cache(MODEL_REPO, "model.safetensors", revision=MODEL_REVISION)
    return isinstance(weights, str) and Path(weights).is_file()


class _ModelUnavailable(RuntimeError):
    """현재 작업에서 Cohere 모델을 로드할 수 없습니다."""


@dataclass
class _Window:
    start: float
    end: float
    subtitles: list[srt.Subtitle]
    reason: str = ""


def _extreme_repeat(text: str) -> bool:
    if is_syllable_loop_hallucination_text(text):
        return True
    tokens = re.findall(r"[^\W_]+", text.casefold())
    if any(sum(1 for _ in run) >= 16 for _, run in groupby(tokens)):
        return True
    return bool(_EXTREME_REPEAT.search(" ".join(tokens)))


def _quiet_windows(waveform):
    import numpy as np

    # 모델과 같은 방식으로 30~35초 사이의 조용한 경계를 선택합니다.
    step = _SAMPLE_RATE // 10
    start = 0
    while start < len(waveform):
        end = min(start + 35 * _SAMPLE_RATE, len(waveform))
        if end < len(waveform):
            candidates = range(end - 5 * _SAMPLE_RATE, end - step, step)
            end = min(candidates, key=lambda i: np.mean(waveform[i:i + step] ** 2))
        yield start, end
        start = end


class CohereMLXEngine(STTEngine):
    checkpoint_signature = CHECKPOINT_SIGNATURE

    def __init__(self, model_size: str):
        self._whisper = WhisperMLXEngine(model_size=model_size)
        self._model = None
        self._unavailable = False
        self._diagnostics: list[dict] = []

    def _load_model(self):
        try:
            from huggingface_hub import snapshot_download
            from mlx_audio.stt import load

            path = snapshot_download(
                MODEL_REPO,
                revision=MODEL_REVISION,
                local_files_only=not settings.ai_model_downloads_enabled,
            )
            return load(path)
        except Exception as exc:
            raise _ModelUnavailable(str(exc)) from exc

    def _decode_window(self, samples, start: float, end: float) -> _Window:
        try:
            result = self._model.generate(
                samples, language="ko", transcript_mode="verbatim", word_timestamps=True
            )
        except ValueError as exc:
            if str(exc) not in _ALIGNMENT_ERRORS and not str(exc).startswith("Piece outside CTC vocabulary:"):
                raise
            return _Window(start, end, [], "단어 시각 정렬 실패")
        except RuntimeError as exc:
            logger.warning("Cohere 구간 %.3f–%.3f초 실행 실패: %s", start, end, exc)
            return _Window(start, end, [], "모델 실행 실패")

        text = result.text.strip()
        if not text:
            return _Window(start, end, [])
        if _extreme_repeat(text):
            return _Window(start, end, [], "긴 반복 출력")

        duration = end - start
        word_cues = []
        previous_start = 0.0
        for segment in result.segments:
            for word in segment.get("words", []):
                left, right = word.get("start"), word.get("end")
                token = str(word.get("word") or "").strip()
                if (
                    not token or not isinstance(left, (int, float)) or not isinstance(right, (int, float))
                    or not math.isfinite(left) or not math.isfinite(right)
                    or not previous_start <= left < min(right, duration) or right > duration + 0.08
                ):
                    return _Window(start, end, [], "유효하지 않은 단어 시각")
                word_cues.append({"text": token, "start_offset": left, "end_offset": min(right, duration)})
                previous_start = left

        # 정렬에서 일부 단어가 사라졌다면 텍스트를 잘라서 넘기지 않습니다.
        aligned_text = "".join(word["text"] for word in word_cues)
        if not word_cues or compact_subtitle_text(text) != compact_subtitle_text(aligned_text):
            return _Window(start, end, [], "단어 시각 일부 누락")
        return _Window(start, end, _words_to_subtitles(word_cues, language="ko"))

    def _transcribe_windows(self, audio_path: Path) -> list[_Window]:
        import mlx.core as mx
        import numpy as np
        from mlx_audio.stt.utils import load_audio

        mx.set_memory_limit(int(settings.mlx_memory_limit_gb * 1024**3))
        mx.set_cache_limit(int(settings.mlx_cache_limit_mb * 1024**2))
        try:
            if self._model is None:
                self._model = self._load_model()
            waveform = np.asarray(load_audio(str(audio_path), sr=_SAMPLE_RATE))
            return [
                self._decode_window(waveform[start:end], start / _SAMPLE_RATE, end / _SAMPLE_RATE)
                for start, end in _quiet_windows(waveform)
            ]
        finally:
            mx.clear_cache()

    async def transcribe(
        self, audio_path: Path, context_hint: str = "", language: str = "ko"
    ) -> list[srt.Subtitle]:
        if language != "ko" or self._unavailable:
            return await self._whisper.transcribe(audio_path, context_hint=context_hint, language=language)

        try:
            windows = await asyncio.to_thread(self._transcribe_windows, audio_path)
        except (ImportError, _ModelUnavailable) as exc:
            self._unavailable = True
            logger.warning("Cohere 모델 준비 실패로 현재 작업을 Whisper로 처리합니다: %s", exc)
            return await self._whisper.transcribe(audio_path, context_hint=context_hint, language=language)

        result = []
        for window in windows:
            cues = window.subtitles
            if window.reason:
                logger.warning(
                    "Cohere Whisper 구간 복구: %s %.3f–%.3f초 (%s)",
                    audio_path.name, window.start, window.end, window.reason,
                )
                with TemporaryDirectory(prefix="jimaku-cohere-") as tmp:
                    segment = Path(tmp) / "rescue.wav"
                    await extract_audio_segment(audio_path, segment, window.start, window.end - window.start)
                    cues = await self._whisper.transcribe_rescue(
                        segment, context_hint=context_hint, language=language
                    )
                    for diagnostic in self._whisper.consume_filter_diagnostics():
                        self._diagnostics.append({
                            **diagnostic,
                            "audio": audio_path.name,
                            "start": round(window.start + diagnostic["start"], 3),
                            "end": round(window.start + diagnostic["end"], 3),
                        })
                if not cues:
                    logger.info("Cohere 복구 구간에서 Whisper가 대사를 찾지 못했습니다: %.3f초", window.start)

            shift = timedelta(seconds=window.start)
            limit = timedelta(seconds=window.end)
            for cue in cues:
                start, end = max(shift, cue.start + shift), min(limit, cue.end + shift)
                if start < end:
                    result.append(srt.Subtitle(len(result) + 1, start, end, cue.content, cue.proprietary))
        return result

    async def transcribe_rescue(
        self, audio_path: Path, context_hint: str = "", language: str = "ko"
    ) -> list[srt.Subtitle]:
        return await self._whisper.transcribe_rescue(audio_path, context_hint=context_hint, language=language)

    async def transcribe_with_language_detection(
        self, audio_path: Path, context_hint: str = ""
    ) -> DetectedTranscription:
        return await self._whisper.transcribe_with_language_detection(audio_path, context_hint=context_hint)

    def consume_filter_diagnostics(self) -> list[dict]:
        diagnostics, self._diagnostics = self._diagnostics, []
        return diagnostics + self._whisper.consume_filter_diagnostics()
