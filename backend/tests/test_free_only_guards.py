"""무료 전용 가드, 제거된 Gemini/Turbo 경로 차단 및 Cloud Translation NMT / Speech V2 회귀 테스트."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import live_translation
from app.services.pipeline_stages.stt_stage import _create_stt_engine
from app.services.pipeline_stages.translation_stage import create_translation_engine
from app.services.review.factory import create_review_engine
from app.services.translation.base import translate_text_batch_with_recovery
from app.services.translation.google_cloud_nmt import (
    CloudTranslationStoppedError,
    GoogleCloudNmtEngine,
)

_FAKE_PROJECT = "project-315ba820-5cae-400a-924"
_FAKE_SA_EMAIL = f"jimaku-nmt@{_FAKE_PROJECT}.iam.gserviceaccount.com"


def _fake_impersonated_creds(email: str = _FAKE_SA_EMAIL):
    from google.oauth2 import service_account

    creds = MagicMock(spec=service_account.Credentials)
    creds.service_account_email = email
    creds.with_quota_project.return_value = creds

    def _before_request(_req, _method, _url, headers):
        headers["Authorization"] = "Bearer SECRET_ACCESS_TOKEN_SHOULD_NOT_LEAK"

    creds.before_request.side_effect = _before_request
    return creds


@pytest.fixture()
def free_only_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "allow_gcp_free_trial_speech", False)
    monkeypatch.setattr(settings, "stt_engine", "mlx")
    monkeypatch.setattr(settings, "translation_engine", "google_cloud_nmt")
    monkeypatch.setattr(settings, "review_engine", "ollama")
    yield


def test_nmt_endpoint_model_resource_and_fail_closed_no_fallback(tmp_path: Path):
    from app.services.glossary import GlossaryEntry

    cred_file = tmp_path / "adc.json"
    cred_file.write_text("{}", encoding="utf-8")

    captured: list[tuple[str, dict]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((str(request.url), body))
        if str(request.url).endswith(":adaptiveMtTranslate"):
            return httpx.Response(
                200,
                json={"translations": [{"translatedText": f"AD:{c}"} for c in body["content"]]},
            )
        return httpx.Response(
            200,
            json={"translations": [{"translatedText": "안녕하세요, 세계."}]},
        )

    fake_creds = _fake_impersonated_creds()
    with patch("google.auth.load_credentials_from_file", return_value=(fake_creds, _FAKE_PROJECT)):
        # 1) 기본 Translation LLM (us-central1)
        engine = GoogleCloudNmtEngine(
            project=_FAKE_PROJECT,
            credentials_path=str(cred_file),
            src_lang="ja",
            tgt_lang="ko",
        )
        engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        out = asyncio.run(engine.translate_batch(["こんにちは、世界。"]))
        asyncio.run(engine.aclose())

        # 2) 명시적 general/nmt (global)
        nmt_engine = GoogleCloudNmtEngine(
            project=_FAKE_PROJECT,
            credentials_path=str(cred_file),
            src_lang="ja",
            tgt_lang="ko",
            model="general/nmt",
        )
        nmt_engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        nmt_out = asyncio.run(nmt_engine.translate_batch(["こんにちは、世界。"]))
        asyncio.run(nmt_engine.aclose())

        # 3) TLLM + Adaptive MT 인라인 용어집 (용어 매칭 시 adaptiveMtTranslate, 미매칭 시 translateText)
        ad_engine = GoogleCloudNmtEngine(
            project=_FAKE_PROJECT,
            credentials_path=str(cred_file),
            src_lang="ko",
            tgt_lang="ja",
            glossary=[GlossaryEntry("도윤", "ドユン")],
            adaptive_glossary_enabled=True,
        )
        ad_engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        ad_out_matched = asyncio.run(ad_engine.translate_batch(["도윤이 왔어", "반가워"]))
        ad_out_unmatched = asyncio.run(ad_engine.translate_batch(["오늘 날씨 좋다"]))
        asyncio.run(ad_engine.aclose())

    assert out == ["안녕하세요, 세계."]
    assert nmt_out == ["안녕하세요, 세계."]
    assert ad_out_matched == ["AD:도윤이 왔어", "AD:반가워"]
    assert ad_out_unmatched == ["안녕하세요, 세계."]
    assert len(captured) == 4

    url_tllm, body_tllm = captured[0]
    assert (
        url_tllm
        == f"https://translation.googleapis.com/v3/projects/{_FAKE_PROJECT}/locations/us-central1:translateText"
    )
    assert body_tllm["model"] == f"projects/{_FAKE_PROJECT}/locations/us-central1/models/general/translation-llm"

    url_nmt, body_nmt = captured[1]
    assert (
        url_nmt
        == f"https://translation.googleapis.com/v3/projects/{_FAKE_PROJECT}/locations/global:translateText"
    )
    assert body_nmt["model"] == f"projects/{_FAKE_PROJECT}/locations/global/models/general/nmt"

    url_ad, body_ad = captured[2]
    assert (
        url_ad
        == f"https://translation.googleapis.com/v3/projects/{_FAKE_PROJECT}/locations/us-central1:adaptiveMtTranslate"
    )
    pair_lists = body_ad["referenceSentenceConfig"]["referenceSentencePairLists"]
    assert len(pair_lists) == len(body_ad["content"]) == 2
    assert pair_lists[0]["referenceSentencePairs"] == [{"sourceSentence": "도윤", "targetSentence": "ドユン"}]

    url_plain, _ = captured[3]
    assert url_plain.endswith(":translateText")

    # 프로젝트-서비스 계정 불일치 거부
    mismatch_creds = _fake_impersonated_creds("other@wrong-project.iam.gserviceaccount.com")
    with patch("google.auth.load_credentials_from_file", return_value=(mismatch_creds, "wrong-project")):
        with pytest.raises(ValueError, match="프로젝트가 다릅니다"):
            GoogleCloudNmtEngine(
                project=_FAKE_PROJECT,
                credentials_path=str(cred_file),
                src_lang="ja",
                tgt_lang="ko",
            )


def test_speech_v2_impersonated_adc_and_free_trial_gate(
    free_only_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.services.stt.google_cloud_speech import CloudSpeechStoppedError, GoogleCloudSpeechEngine

    cred_file = tmp_path / "adc.json"
    cred_file.write_text("{}", encoding="utf-8")
    wav_file = tmp_path / "clip.wav"
    wav_file.write_bytes(b"RIFFfake")

    monkeypatch.setattr(settings, "google_cloud_speech_credentials", str(cred_file))
    monkeypatch.setattr(settings, "google_cloud_speech_project", _FAKE_PROJECT)

    with pytest.raises(ValueError):
        _create_stt_engine({"stt_engine": "google_cloud_speech"})

    monkeypatch.setattr(settings, "allow_gcp_free_trial_speech", True)
    engine = _create_stt_engine({"stt_engine": "google_cloud_speech"})
    assert isinstance(engine, GoogleCloudSpeechEngine)
    assert engine.project == _FAKE_PROJECT

    fake_creds = _fake_impersonated_creds()

    async def _fake_extract(_src, dst, *_args):
        Path(dst).write_bytes(b"RIFFfakewav")

    async def _speech_err(_url, **_kwargs):
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "message": "speech denied"}})

    with (
        patch("google.auth.load_credentials_from_file", return_value=(fake_creds, _FAKE_PROJECT)),
        patch("app.services.stt.google_cloud_speech.get_audio_duration", new=AsyncMock(return_value=1.5)),
        patch("app.services.stt.google_cloud_speech.extract_audio_segment", side_effect=_fake_extract),
        patch("httpx.AsyncClient.post", side_effect=_speech_err),
    ):
        with pytest.raises(CloudSpeechStoppedError) as exc_info:
            asyncio.run(engine.transcribe(wav_file, language="ko"))

    assert "PERMISSION_DENIED" in str(exc_info.value)
    assert "SECRET_ACCESS_TOKEN_SHOULD_NOT_LEAK" not in str(exc_info.value)


def test_nmt_error_stops_immediately_without_paid_or_fallback_bypass(tmp_path: Path):
    cred_file = tmp_path / "adc.json"
    cred_file.write_text("{}", encoding="utf-8")

    async def _fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"status": "PERMISSION_DENIED", "message": "Free Trial billing disabled"}},
        )

    fake_creds = _fake_impersonated_creds()
    fallback_engine = MagicMock()
    fallback_engine.translate_batch = AsyncMock(return_value=["우회되면안됨"])

    with patch("google.auth.load_credentials_from_file", return_value=(fake_creds, _FAKE_PROJECT)):
        engine = GoogleCloudNmtEngine(
            project=_FAKE_PROJECT,
            credentials_path=str(cred_file),
            src_lang="ja",
            tgt_lang="ko",
        )
        engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_fail_handler))
        with pytest.raises(CloudTranslationStoppedError) as exc_info:
            asyncio.run(
                translate_text_batch_with_recovery(
                    engine,
                    ["テスト"],
                    fallback_engine=fallback_engine,
                    target_language="ko",
                )
            )
        asyncio.run(engine.aclose())

    assert "PERMISSION_DENIED" in str(exc_info.value)
    assert "SECRET_ACCESS_TOKEN_SHOULD_NOT_LEAK" not in str(exc_info.value)
    fallback_engine.translate_batch.assert_not_called()


def test_removed_gemini_and_paid_paths_are_rejected(
    free_only_env, monkeypatch: pytest.MonkeyPatch
):
    client = TestClient(app, client=("127.0.0.1", 50000))
    origin = "chrome-extension://" + "a" * 32

    cfg = client.get("/api/config")
    assert cfg.status_code == 200
    assert not [key for key in cfg.json() if "turbo" in key]

    assert (
        client.post(
            "/api/gemini/service-account",
            json={"key": {"type": "service_account"}},
            headers={"origin": origin},
        ).status_code
        == 404
    )

    assert (
        client.put("/api/config", json={"translation_engine": "gemini"}, headers={"origin": origin}).status_code
        == 422
    )
    assert (
        client.put("/api/config", json={"review_mode": "gemini"}, headers={"origin": origin}).status_code
        == 422
    )
    for payload in (
        {"stt_engine": "api"},
        {"stt_engine": "google_cloud_speech"},
    ):
        resp = client.put("/api/config", json=payload, headers={"origin": origin})
        assert resp.status_code == 400, payload

    assert (
        client.post(
            "/api/recording/start",
            json={
                "url": "https://example.com/watch/1",
                "title": "ep1",
                "turbo_stt_enabled": True,
                "gemini_api_key": "AIzaCachedInExtension",
            },
            headers={"origin": origin},
        ).status_code
        == 400
    )

    assert (
        client.post(
            "/api/video/turbo-token",
            json={"gemini_api_key": "AIzaCachedInExtension"},
            headers={"origin": origin},
        ).status_code
        in (404, 405)
    )

    # 옛 클라이언트가 turbo_stt_enabled 를 보내도 요청은 실패하지 않고, 유료 경로 없이 처리됩니다.
    with patch.object(settings, "ai_enabled", True), patch(
        "app.routers.video._register_video_session_and_launch"
    ) as launcher, patch("app.routers.video.locate_local_video", return_value={}):
        resp = client.post(
            "/api/video/upload",
            files={"file": ("clip.mp4", b"fake", "video/mp4")},
            data={"src_lang": "ko", "tgt_langs": "ja", "turbo_stt_enabled": "true"},
            headers={"origin": origin},
        )
        assert resp.status_code == 200
        launcher.assert_called_once()
        # 업로드 임시 파일을 실제 녹음 폴더에 남기면 안 됩니다.
        saved = Path(launcher.call_args.kwargs["video_input_path"])
        assert not saved.is_relative_to(settings.base_dir / "data")

    assert create_translation_engine("ko", "ja", config={"translation_engine": "gemini"})
    assert create_review_engine({"review_engine": "gemini"})
    with pytest.raises(ValueError):
        _create_stt_engine({"stt_engine": "api"})
    with pytest.raises(ValueError):
        _create_stt_engine({"stt_engine": "google_cloud_speech"})

    with pytest.raises(ValueError):
        live_translation.create_translation_engines(
            live_translation.ENGINE_API,
            "ko",
            "ja",
        )


def test_cloud_speech_pipeline_skips_local_demucs(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock
    from app.services import pipeline
    from app.services.stt.google_cloud_speech import GoogleCloudSpeechEngine

    fake_audio = tmp_path / "ep1.wav"
    fake_audio.write_bytes(b"RIFF")
    sentinel_srt = tmp_path / "subtitles" / "ko" / "ep1.srt"

    fake_speech = GoogleCloudSpeechEngine(credentials_path="", project="demo")
    demucs_spy = AsyncMock(side_effect=AssertionError("Cloud Speech에서는 Demucs가 실행되면 안 됩니다"))
    selective_spy = AsyncMock(return_value=sentinel_srt)

    monkeypatch.setattr(type(pipeline.settings), "data_dir", property(lambda _self: tmp_path))
    monkeypatch.setattr(
        pipeline,
        "_get_session_pipeline_config",
        lambda _sid: {
            "demucs_enabled": True,
            "vad_enabled": False,
            "selective_language_enabled": True,
        },
    )
    monkeypatch.setattr(pipeline, "set_session_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(pipeline, "_create_stt_engine", lambda _cfg: fake_speech)
    monkeypatch.setattr(pipeline, "_session_context_hint", lambda _sid: "")
    monkeypatch.setattr(pipeline, "_sanitize_context_hint_for_stt", lambda hint: hint)
    monkeypatch.setattr(pipeline, "get_audio_duration", AsyncMock(return_value=12.0))
    monkeypatch.setattr(pipeline, "_run_selective_language_stt", selective_spy)
    monkeypatch.setattr("app.services.audio.separate_vocals", demucs_spy)

    result_srt = asyncio.run(pipeline.run_stt_pipeline("sess-cloud-speech", fake_audio, language="ko"))
    assert result_srt == sentinel_srt
    assert demucs_spy.call_count == 0
    assert selective_spy.await_count == 1
    assert selective_spy.call_args.kwargs["stt_audio_path"] == fake_audio
