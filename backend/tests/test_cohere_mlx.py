from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import srt

from app.services import pipeline
from app.services.pipeline_stages import stt_stage
from app.services.stt import cohere_mlx
from app.services.stt.whisper_mlx import WhisperMLXEngine


def make_cue(start, end, text):
    return srt.Subtitle(1, timedelta(seconds=start), timedelta(seconds=end), text)


def test_local_mlx_uses_cohere_only_when_available(monkeypatch):
    monkeypatch.setattr(stt_stage.settings, "cloud_only", False)
    monkeypatch.setattr(cohere_mlx, "is_available", lambda: True)
    engine = stt_stage._create_stt_engine({"stt_engine": "mlx"})
    assert isinstance(engine, cohere_mlx.CohereMLXEngine)
    monkeypatch.setattr(cohere_mlx, "is_available", lambda: False)
    assert isinstance(stt_stage._create_stt_engine({"stt_engine": "mlx"}), WhisperMLXEngine)


@pytest.mark.asyncio
async def test_only_failed_windows_use_whisper_and_keep_timeline(monkeypatch, tmp_path):
    audio = tmp_path / "input.wav"
    engine = cohere_mlx.CohereMLXEngine("large-v3-turbo")
    healthy = cohere_mlx._Window(0, 30, [make_cue(1, 2, "앞 대사")])
    broken = cohere_mlx._Window(30, 59, [], "단어 시각 정렬 실패")
    next_window = cohere_mlx._Window(59, 65, [make_cue(0.1, 1.0, "다음 대사")])
    monkeypatch.setattr(engine, "_transcribe_windows", lambda _: [healthy, broken, next_window])
    extract = AsyncMock()
    monkeypatch.setattr(cohere_mlx, "extract_audio_segment", extract)
    whisper = AsyncMock(return_value=[make_cue(0.9, 1.8, "복구 대사"), make_cue(28.8, 30, "경계 대사")])
    monkeypatch.setattr(engine._whisper, "transcribe_rescue", whisper)
    diagnostics = Mock(return_value=[{"audio": "rescue.wav", "start": 1.5, "end": 2.5, "reason": "low_confidence"}])
    monkeypatch.setattr(engine._whisper, "consume_filter_diagnostics", diagnostics)

    result = await engine.transcribe(audio, context_hint="인물", language="ko")
    assert [cue.content for cue in result] == ["앞 대사", "복구 대사", "경계 대사", "다음 대사"]
    assert [cue.start.total_seconds() for cue in result] == [1, 30.9, 58.8, 59.1]
    assert result[2].end.total_seconds() == 59
    assert [cue.index for cue in result] == [1, 2, 3, 4]
    assert extract.await_args.args[0] == audio
    assert extract.await_args.args[2:] == (30, 29)
    assert whisper.await_count == 1
    assert whisper.await_args.kwargs == {"context_hint": "인물", "language": "ko"}
    assert not whisper.await_args.args[0].parent.exists()
    diagnostics.return_value = []
    assert engine.consume_filter_diagnostics() == [
        {"audio": "input.wav", "start": 31.5, "end": 32.5, "reason": "low_confidence"}
    ]
    assert engine.consume_filter_diagnostics() == []


def test_observed_alignment_failure_and_extreme_repeat_trigger_recovery():
    engine = cohere_mlx.CohereMLXEngine("large-v3-turbo")
    engine._model = Mock()
    engine._model.generate.side_effect = ValueError("Not enough audio frames for the transcript's CTC labels")
    out = engine._decode_window([0], 31, 62)
    assert out.reason and not out.subtitles

    engine._model.generate.side_effect = None
    engine._model.generate.return_value = SimpleNamespace(text="언니 " + "잠 " * 1018, segments=[])
    out = engine._decode_window([0], 31, 62)
    assert out.reason and not out.subtitles


def test_normal_repetition_is_kept_and_invalid_word_time_recovers():
    engine = cohere_mlx.CohereMLXEngine("large-v3-turbo")
    words = [{"start": at, "end": at + 0.2, "word": "아"} for at in (1.0, 1.8, 2.6)]
    engine._model = Mock()
    engine._model.generate.return_value = SimpleNamespace(
        text="아 아 아", segments=[{"text": "아 아 아", "words": words}]
    )
    out = engine._decode_window([0], 10, 13)
    assert not out.reason
    assert " ".join(cue.content for cue in out.subtitles) == "아 아 아"

    words[1]["end"] = float("nan")
    assert engine._decode_window([0], 10, 13).reason


@pytest.mark.asyncio
async def test_missing_model_and_other_languages_keep_whisper(monkeypatch):
    engine = cohere_mlx.CohereMLXEngine("large-v3-turbo")
    broken = Mock(side_effect=cohere_mlx._ModelUnavailable)
    whisper = AsyncMock(return_value=[make_cue(1, 2, "대사")])
    monkeypatch.setattr(engine, "_transcribe_windows", broken)
    monkeypatch.setattr(engine._whisper, "transcribe", whisper)
    audio = Path("input.wav")
    for language in ("ja", "ko", "ko"):
        assert await engine.transcribe(audio, language=language)
    assert broken.call_count == 1
    assert [call.kwargs["language"] for call in whisper.await_args_list] == ["ja", "ko", "ko"]


def test_hybrid_checkpoint_separates_korean_from_previous_whisper_result(tmp_path):
    audio = tmp_path / "input.wav"
    audio.write_bytes(b"wav")
    kwargs = dict(session_cfg={"stt_engine": "mlx"}, language="ko", context_hint="", chunk_minutes=10)
    whisper = WhisperMLXEngine()
    cohere = cohere_mlx.CohereMLXEngine("large-v3-turbo")
    assert pipeline._stt_checkpoint_fingerprint(audio, engine=whisper, **kwargs) != (
        pipeline._stt_checkpoint_fingerprint(audio, engine=cohere, **kwargs)
    )
    kwargs["language"] = "selective:ko"
    assert pipeline._stt_checkpoint_fingerprint(audio, engine=whisper, **kwargs) == (
        pipeline._stt_checkpoint_fingerprint(audio, engine=cohere, **kwargs)
    )
