import pytest
from fastapi import HTTPException

from app.config import enforce_ai_safety, settings
from app.routers import video
from app.services.pipeline import _refresh_machine_capability_config
from app.services.pipeline_stages.translation_stage import create_translation_fallback_engine
from app.services.subtitle_conversion_jobs import _engine_config


def test_cloud_profile_accepts_video_and_discards_saved_local_engines(monkeypatch):
    for key in ("stt_engine", "translation_engine", "ai_enabled", "ai_model_downloads_enabled",
                "stt_gap_rescue_enabled", "review_enabled", "vad_enabled", "demucs_enabled", "auto_pipeline_enabled"):
        monkeypatch.setattr(settings, key, getattr(settings, key))
    monkeypatch.setattr(settings, "cloud_only", True)
    monkeypatch.setattr(settings, "allow_gcp_free_trial_speech", True)
    settings.translation_engine = "ollama"
    settings.stt_engine = "mlx"
    enforce_ai_safety()
    video._validate_video_request_inputs(src_lang="ko", tgt_langs="ja")
    cfg = _refresh_machine_capability_config({"stt_engine": "mlx", "vad_enabled": True, "review_enabled": True})
    assert cfg["stt_engine"] == "google_cloud_speech"
    assert not cfg["vad_enabled"]
    assert not settings.ai_enabled
    assert _engine_config()["translation_engine"] == "google_cloud_nmt"
    assert create_translation_fallback_engine("ko", "ja", cfg) is None


def test_cloud_speech_requires_explicit_permission(monkeypatch):
    monkeypatch.setattr(settings, "cloud_only", True)
    monkeypatch.setattr(settings, "allow_gcp_free_trial_speech", False)
    with pytest.raises(HTTPException) as error:
        video._validate_video_request_inputs(src_lang="ko", tgt_langs="ja")
    assert error.value.status_code == 409


def test_cloud_only_gap_rescue_caps_min_gap_and_max_attempts(monkeypatch, tmp_path):
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock, patch
    import srt
    from app.services.pipeline_stages.rescue_stage import rescue_internal_gap_subtitles

    monkeypatch.setattr(settings, "cloud_only", True)
    monkeypatch.setattr(settings, "stt_gap_rescue_enabled", True)
    monkeypatch.setattr(settings, "stt_gap_rescue_min_gap_seconds", 2.0)
    monkeypatch.setattr(settings, "stt_gap_rescue_max_gaps", 0)
    monkeypatch.setattr(type(settings), "stt_diagnostics_dir", property(lambda _s: tmp_path / "diag"))

    # 20개의 5초 공백과 10개의 2.5초 공백 생성: cloud_only는 4초 미만 무시 + 최대 12개만 재인식해야 함
    subs = []
    t = 0.0
    for i in range(1, 22):
        subs.append(srt.Subtitle(index=len(subs) + 1, start=timedelta(seconds=t), end=timedelta(seconds=t + 1.0), content=f"대사 {i}"))
        t += 6.0  # 5초 공백 20개
    for i in range(1, 12):
        subs.append(srt.Subtitle(index=len(subs) + 1, start=timedelta(seconds=t), end=timedelta(seconds=t + 1.0), content=f"짧은 {i}"))
        t += 3.5  # 2.5초 공백 10개

    raw_audio = tmp_path / "sample.wav"
    raw_audio.write_bytes(b"RIFF")
    fake_engine = AsyncMock()
    fake_engine.transcribe_rescue = AsyncMock(return_value=[])
    fake_engine.consume_filter_diagnostics = lambda: []

    with patch("app.services.pipeline_stages.rescue_stage.extract_audio_segment", new=AsyncMock()):
        asyncio.run(
            rescue_internal_gap_subtitles(
                session_id="cloud_gap_cap",
                engine=fake_engine,
                raw_audio_path=raw_audio,
                primary_audio_path=raw_audio,
                subtitles=subs,
                context_hint="",
                language="ko",
                audio_duration=t + 5.0,
                session_cfg={},
            )
        )

    assert fake_engine.transcribe_rescue.await_count == 12
