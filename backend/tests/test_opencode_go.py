"""OpenCode Go 번역/교정/실시간 번역 opt-in 엔진 회귀 테스트."""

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
from app.services.pipeline_stages.translation_stage import (
    create_translation_engine,
    create_translation_fallback_engine,
)
from app.services.review.factory import create_review_engine, get_review_engine_label
from app.services.review.ollama import _batch_concurrency as review_batch_concurrency
from app.services.review.opencode_go import OpenCodeGoReviewEngine
from app.services.translation.base import (
    FatalTranslationError,
    _batch_concurrency as translation_batch_concurrency,
    translate_text_batch_with_recovery,
)
from app.services.translation.opencode_go import OpenCodeGoTranslationEngine

_FAKE_KEY = "oc_sk_test_secret_should_never_leak"
_FAKE_BASE = "https://opencode.ai/inference/go/openai/v1"


def test_opencode_go_translation_sends_session_header_and_tracks_usage():
    captured: list[tuple[dict[str, str], dict]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "0|こんにちは\n1|元気ですか"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12},
            },
        )

    engine = OpenCodeGoTranslationEngine(
        api_key=_FAKE_KEY,
        base_url=_FAKE_BASE,
        model="glm-5.3-flash",
        src_lang="ko",
        tgt_lang="ja",
        session_id="jimaku-test-session",
    )
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    out = asyncio.run(engine.translate_batch(["안녕하세요", "잘 지내나요"]))
    asyncio.run(engine.aclose())

    assert out == ["こんにちは", "元気ですか"]
    assert engine.usage == {"requests": 1, "prompt_tokens": 30, "output_tokens": 12}
    assert translation_batch_concurrency(engine) == max(1, min(4, int(settings.api_batch_concurrency)))

    headers, body = captured[0]
    assert headers["authorization"] == f"Bearer {_FAKE_KEY}"
    assert headers["x-opencode-session"] == "jimaku-test-session"
    assert body["model"] == "glm-5.3-flash"
    assert body["reasoning_effort"] == "low"


def test_opencode_go_auth_error_stops_without_leaking_key():
    async def _fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"invalid key {_FAKE_KEY}"}})

    fallback = MagicMock()
    fallback.translate_batch = AsyncMock(return_value=["우회되면안됨"])

    engine = OpenCodeGoTranslationEngine(api_key=_FAKE_KEY, base_url=_FAKE_BASE, src_lang="ko", tgt_lang="ja")
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_fail_handler))
    with pytest.raises(FatalTranslationError) as exc_info:
        asyncio.run(translate_text_batch_with_recovery(engine, ["안녕"], fallback_engine=fallback, target_language="ja"))
    asyncio.run(engine.aclose())

    assert "401" in str(exc_info.value)
    assert _FAKE_KEY not in str(exc_info.value)
    fallback.translate_batch.assert_not_called()


def test_opencode_go_review_engine_sends_session_header_and_is_parallel():
    captured_headers: list[dict[str, str]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "0|やあ"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 15, "completion_tokens": 5},
            },
        )

    engine = OpenCodeGoReviewEngine(
        api_key=_FAKE_KEY,
        base_url=_FAKE_BASE,
        model="glm-5.3-flash",
        session_id="jimaku-review-test",
    )
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    out = asyncio.run(engine._call_api_async("system", "0|speech|안녕|やあ"))
    asyncio.run(engine.aclose())

    assert out == "0|やあ"
    assert captured_headers[0]["x-opencode-session"] == "jimaku-review-test"
    assert review_batch_concurrency(engine) == max(1, int(settings.api_batch_concurrency))


def test_factories_config_api_and_live_translation_wire_opencode_go_safely(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "opencode_go_api_key", _FAKE_KEY)
    monkeypatch.setattr(settings, "opencode_go_base_url", _FAKE_BASE)
    monkeypatch.setattr(settings, "opencode_go_translation_model", "glm-5.3-flash")
    monkeypatch.setattr(settings, "opencode_go_review_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "translation_engine", "opencode_go")
    monkeypatch.setattr(settings, "review_engine", "opencode_go")
    monkeypatch.setattr(settings, "review_enabled", True)
    monkeypatch.setattr(settings, "ai_enabled", False)

    trans_engine = create_translation_engine("ko", "ja")
    rev_engine = create_review_engine()
    fallback = create_translation_fallback_engine("ko", "ja")
    live_engine, live_fallback = live_translation.create_translation_engines(
        live_translation.ENGINE_LOCAL, "ko", "ja"
    )

    assert isinstance(trans_engine, OpenCodeGoTranslationEngine)
    assert isinstance(rev_engine, OpenCodeGoReviewEngine)
    assert rev_engine.model == "gpt-6-luna"
    assert fallback is not None and fallback.model == "gpt-6-luna"
    assert isinstance(live_engine, OpenCodeGoTranslationEngine)
    assert live_fallback is None
    assert "OpenCode Go" in get_review_engine_label()

    # ai_enabled=False 환경에서도 OpenCode Go 설정 시 실시간 번역은 허용됩니다.
    live_translation._check_engine_available(live_translation.ENGINE_LOCAL)

    client = TestClient(app, client=("127.0.0.1", 50000))
    origin = "chrome-extension://" + "a" * 32
    cfg_resp = client.get("/api/config")
    assert cfg_resp.status_code == 200
    payload = cfg_resp.json()
    assert payload["opencode_go_available"] is True
    assert payload["translation_engine"] == "opencode_go"
    assert payload["review_mode"] == "opencode_go"
    assert _FAKE_KEY not in json.dumps(payload)

    with patch("app.config.save_runtime_config"), patch("app.config.enforce_ai_safety"):
        put_resp = client.put(
            "/api/config",
            json={
                "translation_engine": "ollama",
                "review_mode": "ollama",
                "opencode_go_translation_model": "gpt-6-luna",
            },
            headers={"origin": origin},
        )
    assert put_resp.status_code == 200
    updated = put_resp.json()
    assert updated["translation_engine"] == "ollama"
    assert updated["review_mode"] == "ollama"
    assert updated["opencode_go_translation_model"] == "gpt-6-luna"


def test_opencode_go_review_engine_tiers_model_and_generates_unique_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "opencode_go_api_key", _FAKE_KEY)
    monkeypatch.setattr(settings, "opencode_go_base_url", _FAKE_BASE)
    monkeypatch.setattr(settings, "opencode_go_ko_review_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "opencode_go_review_model", "gemini-4-argon")
    monkeypatch.setattr(settings, "review_engine", "opencode_go")

    ko_engine_1 = create_review_engine(stage="ko_correction")
    ko_engine_2 = create_review_engine(stage="ko_correction")
    ja_engine = create_review_engine(stage="ja_review")
    assert ko_engine_1.model == "gpt-6-luna"
    assert ko_engine_1.session_id.startswith("jimaku-ko_correction-")
    assert ko_engine_1.session_id != ko_engine_2.session_id
    assert ja_engine.model == "gemini-4-argon"
    assert ja_engine.session_id.startswith("jimaku-ja_review-")

    monkeypatch.setattr(settings, "opencode_go_ko_review_model", "")
    fallback_ko_engine = create_review_engine(stage="ko_correction")
    assert fallback_ko_engine.model == "gemini-4-argon"


def test_load_opencode_go_env_reads_external_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.config import _load_opencode_go_env

    env_file = tmp_path / "opencode_go.env"
    env_file.write_text(
        f'OPENCODE_GO_API_KEY="{_FAKE_KEY}"\n'
        "OPENCODE_GO_BASE_URL=https://opencode.ai/inference/go/openai/v1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "opencode_go_api_key", "")
    monkeypatch.setattr(settings, "opencode_go_base_url", "https://example.invalid/v1")

    _load_opencode_go_env(env_file)
    assert settings.opencode_go_api_key == _FAKE_KEY
    assert settings.opencode_go_base_url == "https://opencode.ai/inference/go/openai/v1"


def test_opencode_go_review_reuses_unique_session_and_falls_back_on_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.services.pipeline_stages.review_stage import run_review_pipeline

    ko_srt = tmp_path / "sample_ko.srt"
    ja_srt = tmp_path / "sample_ja.srt"
    ko_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n안녕하세요\n\n", encoding="utf-8")
    original_ja = "1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n"

    # 1) 정상 2-Phase 호출: Phase 1과 Phase 2가 같은 고유 x-opencode-session 사용
    seen_sessions: list[str] = []

    async def _ok_handler(request: httpx.Request) -> httpx.Response:
        seen_sessions.append(request.headers["x-opencode-session"])
        if len(seen_sessions) == 1:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "【番組情報】テスト"}, "finish_reason": "stop"}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "1|やあ"}, "finish_reason": "stop"}]},
        )

    engine = OpenCodeGoReviewEngine(api_key=_FAKE_KEY, base_url=_FAKE_BASE, model="glm-5.3-flash")
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler))
    ja_srt.write_text(original_ja, encoding="utf-8")
    asyncio.run(engine.review_srt_file(ko_srt, ja_srt, ja_srt))
    asyncio.run(engine.aclose())

    assert len(seen_sessions) == 2
    assert seen_sessions[0] == seen_sessions[1]
    assert seen_sessions[0].startswith("jimaku-review-")
    assert "やあ" in ja_srt.read_text(encoding="utf-8")

    # 2) 키 누락 / 인증 실패(401) / 한도 초과(429) / 타임아웃 시 번역본 보존 및 교정 건너뜀
    monkeypatch.setattr(type(settings), "stt_diagnostics_dir", property(lambda _self: tmp_path / "diag"))
    for case in ("missing_key", "auth_401", "quota_429", "timeout"):
        ja_srt.write_text(original_ja, encoding="utf-8")
        if case == "missing_key":
            cfg = {"review_engine": "opencode_go", "opencode_go_api_key": ""}
            out = asyncio.run(
                run_review_pipeline("s1", ko_srt, ja_srt, lambda _: cfg, lambda *_: None, AsyncMock())
            )
        else:
            if case == "auth_401":
                handler = lambda _req: httpx.Response(401, json={"error": {"message": "bad key"}})
            elif case == "quota_429":
                handler = lambda _req: httpx.Response(429, json={"error": {"message": "rate limit"}})
            else:
                def handler(_req):
                    raise httpx.ReadTimeout("timed out")

            failing_engine = OpenCodeGoReviewEngine(api_key=_FAKE_KEY, base_url=_FAKE_BASE, model="glm-5.3-flash")
            failing_engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            with patch("app.services.pipeline_stages.review_stage.create_review_engine", return_value=failing_engine):
                with patch("app.services.opencode_go_client.asyncio.sleep", new=AsyncMock()):
                    out = asyncio.run(
                        run_review_pipeline(
                            "s1",
                            ko_srt,
                            ja_srt,
                            lambda _: {"review_engine": "opencode_go"},
                            lambda *_: None,
                            AsyncMock(),
                        )
                    )
        assert out == ja_srt
        assert ja_srt.read_text(encoding="utf-8") == original_ja


def test_opencode_go_luna_uses_reasoning_effort_none():
    from app.services.opencode_go_client import build_chat_payload

    luna_payload = build_chat_payload(model="gpt-6-luna", messages=[{"role": "user", "content": "hi"}])
    flash_payload = build_chat_payload(model="glm-5.3-flash", messages=[{"role": "user", "content": "hi"}])
    assert luna_payload["reasoning_effort"] == "none"
    assert flash_payload["reasoning_effort"] == "low"


def test_config_response_skips_ollama_probe_when_hybrid_uses_cloud_translation_and_opencode_review(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.routers.subtitles import _build_config_response

    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "cloud_only", False)
    monkeypatch.setattr(settings, "translation_engine", "google_cloud_nmt")
    monkeypatch.setattr(settings, "review_enabled", True)
    monkeypatch.setattr(settings, "review_engine", "opencode_go")
    monkeypatch.setattr(settings, "opencode_go_ko_review_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "opencode_go_review_model", "gemini-4-argon")

    with patch(
        "app.services.translation.ollama.get_ollama_models_status",
        side_effect=AssertionError("Ollama probe should be skipped when unused"),
    ):
        resp = _build_config_response()

    assert resp.ollama_ready is True
    assert "불필요" in resp.ollama_status_message
    assert resp.review_engine == "KO:gpt-6-luna / JA:gemini-4-argon (OpenCode Go)"


def test_opencode_go_usage_endpoint_parses_and_caches_without_leaking_key(monkeypatch: pytest.MonkeyPatch):
    from app.services.opencode_go_client import clear_opencode_go_usage_cache, fetch_opencode_go_usage_async

    clear_opencode_go_usage_cache()
    calls = 0

    async def _usage_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["authorization"] == f"Bearer {_FAKE_KEY}"
        return httpx.Response(
            200,
            json={
                "usage": {
                    "rolling": {"status": "ok", "percent": 20, "resetsAt": "2026-11-29T05:05:29.000Z"},
                    "weekly": {"status": "ok", "percent": 13, "resetsAt": "2026-11-30T00:00:00.000Z"},
                    "monthly": {"status": "ok", "percent": 6, "resetsAt": "2026-12-26T11:00:18.000Z"},
                }
            },
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_usage_handler)) as mock_client:
            first = await fetch_opencode_go_usage_async(_FAKE_KEY, _FAKE_BASE, client=mock_client)
            second = await fetch_opencode_go_usage_async(_FAKE_KEY, _FAKE_BASE, client=mock_client)
            return first, second

    first, second = asyncio.run(_run())
    assert calls == 1
    assert first["available"] is True
    assert first["rolling"]["percent"] == 20
    assert first["weekly"]["percent"] == 13
    assert first["monthly"]["percent"] == 6
    assert second == first
    assert _FAKE_KEY not in json.dumps(first)

    monkeypatch.setattr(settings, "opencode_go_api_key", _FAKE_KEY)
    monkeypatch.setattr(settings, "opencode_go_base_url", _FAKE_BASE)
    client = TestClient(app, client=("127.0.0.1", 50000))
    api_resp = client.get("/api/opencode-go/usage")
    assert api_resp.status_code == 200
    assert api_resp.json()["rolling"]["percent"] == 20
    clear_opencode_go_usage_cache()


def test_cloud_review_selection_preserves_google_translation(monkeypatch):
    monkeypatch.setattr(settings, "cloud_only", True)
    monkeypatch.setattr(settings, "translation_engine", "google_cloud_nmt")
    monkeypatch.setattr(settings, "review_engine", "ollama")
    monkeypatch.setattr(settings, "review_enabled", False)
    monkeypatch.setattr(settings, "opencode_go_api_key", _FAKE_KEY)
    monkeypatch.setattr(settings, "opencode_go_ko_review_model", "previous-ko")
    monkeypatch.setattr(settings, "opencode_go_review_model", "previous-ja")
    client = TestClient(app, client=("127.0.0.1", 50000))
    with patch("app.config.save_runtime_config"), patch("app.config.enforce_ai_safety"):
        response = client.put("/api/config", json={
            "review_mode": "opencode_go", "review_enabled": True,
            "opencode_go_ko_review_model": "gpt-6-luna", "opencode_go_review_model": "gpt-6-luna",
        })
        assert response.status_code == 200
        config = response.json()
        assert config["translation_engine"] == "google_cloud_nmt"
        assert config["review_enabled"] and config["review_mode"] == "opencode_go"
        assert config["opencode_go_ko_review_model"] == "gpt-6-luna"
        for stage in ("ko_correction", "ja_review"):
            assert create_review_engine(stage=stage).model == "gpt-6-luna"
        disabled = client.put("/api/config", json={"review_enabled": False}).json()
        assert disabled["translation_engine"] == "google_cloud_nmt"
        assert not disabled["review_enabled"]
