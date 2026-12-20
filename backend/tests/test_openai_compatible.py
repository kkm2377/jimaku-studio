"""Offline Chat Completions contract tests; no provider or local inference server."""

import asyncio
import json

import httpx
import pytest
import srt

from app.config import Settings
from app.services.glossary import GlossaryEntry
from app.services.openai_client import OpenAIError, validate_config
from app.services.review.ollama import ReviewApiExhaustedError
from app.services.review.openai import OpenAIReviewEngine
from app.services.translation.base import FatalTranslationError, translate_srt_file
from app.services.translation.openai import OpenAITranslationEngine


def settings(**changes):
    fields = dict(
        jimaku_mode="api",
        translation_engine="openai",
        stt_engine="none",
        openai_model="example/chat",
        openai_api_base_url="https://gateway.invalid/api/v1/",
        openai_api_key="mock-only",
        openai_timeout_seconds=30,
    )
    return Settings(_env_file=None, **{**fields, **changes})


def answer(content, finish_reason="stop"):
    return httpx.Response(200, json={"choices": [{
        "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason,
    }]})


def run(engine, handler, task):
    async def invoke():
        # The adapter must disable redirects even with a redirect-following client.
        engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        try:
            return await task
        finally:
            await engine.aclose()

    return asyncio.run(invoke())


@pytest.mark.parametrize("engine", [OpenAITranslationEngine, OpenAIReviewEngine])
def test_local_mode_never_activates_chat_api(engine):
    with pytest.raises(OpenAIError, match="JIMAKU_MODE=api"):
        engine(settings(jimaku_mode="local"))


@pytest.mark.parametrize("changes", [
    {"openai_model": " "},
    {"openai_api_key": ""},
    {"openai_api_key": "mock-only\nInjected: invalid"},
    {"openai_api_base_url": "https://key:mock-only@gateway.invalid/v1"},
    {"openai_api_base_url": "https://gateway.invalid/v1?key=mock-only"},
    {"openai_api_base_url": "https://gateway.invalid/v1#mock-only"},
    {"openai_api_base_url": "http://localhost.bad.invalid/v1"},
    {"openai_api_base_url": "http://127.0.0.1:65536/v1"},
    {"openai_api_base_url": "http://127.0.0.1:invalid/v1"},
    {"openai_api_base_url": "https://gateway.invalid/v1/chat/completions"},
    {"openai_api_base_url": "file:///tmp/api"},
    {"openai_api_base_url": ""},
])
def test_invalid_settings_do_not_reflect_credentials(changes):
    with pytest.raises(OpenAIError) as err:
        validate_config(settings(**changes))
    assert "mock-only" not in str(err.value)


def test_translation_reuses_glossary_and_numbering_without_ollama_options():
    config = settings()
    assert config.openai_api_key not in repr(validate_config(config))
    engine = OpenAITranslationEngine(config, glossary=[GlossaryEntry("하준", "ハジュン")])
    requests = []

    def handler(request):
        requests.append(request)
        return answer("1|元気ですか\n0|ハジュン、こんにちは")

    translated = run(engine, handler, engine.translate_batch(["하준, 안녕", "잘 지내니?"]))
    assert translated == ["ハジュン、こんにちは", "元気ですか"]
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "https://gateway.invalid/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {config.openai_api_key}"
    assert config.openai_api_key.encode() not in request.content
    data = json.loads(request.content)
    assert set(data) == {"model", "messages", "max_tokens"}
    assert data["model"] == config.openai_model
    assert "ハジュン" in data["messages"][0]["content"]
    assert "0|하준, 안녕\n1|잘 지내니?" in data["messages"][-1]["content"]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_local_chat_server_can_be_keyless(host):
    base = f"http://{host}:1234/v1"
    engine = OpenAITranslationEngine(settings(openai_api_base_url=base, openai_api_key=""),
                                     src_lang="ja", tgt_lang="en")

    def handler(request):
        assert str(request.url) == base + "/chat/completions"
        assert "authorization" not in request.headers
        return answer([{"type": "text", "text": "0|Hi"}])

    assert run(engine, handler, engine.translate_batch(["こんにちは"])) == ["Hi"]


def test_review_file_uses_same_provider_for_context_and_cues(tmp_path):
    engine = OpenAIReviewEngine(settings(openai_api_base_url="https://api.openai.com/v1"))
    ko, ja, output = [tmp_path / name for name in ("ko.srt", "ja.srt", "reviewed.srt")]
    timeline = "1\n00:00:00,500 --> 00:00:02,125\n"
    ko.write_text(timeline + "안녕하세요\n", encoding="utf-8")
    ja.write_text(timeline + "やあ\n", encoding="utf-8")
    requests = []

    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        return answer("丁寧な会話" if len(requests) == 1 else "1|こんにちは")

    assert run(engine, handler, engine.review_srt_file(ko, ja, output)) == output
    assert len(requests) == 2
    assert all(data["max_completion_tokens"] == 4096 for data in requests)
    assert "丁寧な会話" in requests[1]["messages"][0]["content"]
    [cue] = srt.parse(output.read_text(encoding="utf-8"))
    assert cue.content == "こんにちは"
    assert cue.start.total_seconds() == 0.5 and cue.end.total_seconds() == 2.125
    assert ja.read_text(encoding="utf-8") == timeline + "やあ\n"


@pytest.mark.parametrize("status", [307, 401, 403, 429, 503])
def test_translation_http_failure_is_redacted_and_never_redirected_or_retried(status):
    engine = OpenAITranslationEngine(settings())
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://other.invalid/"},
                              json={"error": {"message": "mock-only: 원본 대사"}})

    with pytest.raises(FatalTranslationError, match=str(status)) as err:
        run(engine, handler, engine.translate_batch(["원본 대사", "다음 대사"]))
    assert len(requests) == 1
    assert "mock-only" not in str(err.value) and "원본 대사" not in str(err.value)


@pytest.mark.parametrize("invalid", [
    httpx.Response(200, text="mock-only: not json"),
    httpx.Response(200, json={"choices": []}),
    answer(None),
    answer([{"type": "text", "text": "1|partial"}, {"type": "refusal"}]),
    answer("   "),
    answer("1|incomplete", finish_reason="length"),
    httpx.ReadTimeout("mock-only: private transport details"),
    httpx.ConnectError("mock-only: private transport details"),
    httpx.InvalidURL("mock-only: private redirect target"),
])
def test_review_errors_do_not_echo_provider_data_or_retry(invalid):
    engine = OpenAIReviewEngine(settings())
    requests = []

    def handler(request):
        requests.append(request)
        if isinstance(invalid, Exception):
            raise invalid
        return invalid

    with pytest.raises(ReviewApiExhaustedError) as err:
        run(engine, handler, engine.review_batch(["안녕하세요"], ["やあ"], ""))
    assert len(requests) == 1 and "mock-only" not in str(err.value)


def test_failed_api_job_resumes_from_saved_cue_without_rebilling_prior_batch(tmp_path, monkeypatch):
    from app.config import settings as server_settings

    monkeypatch.setattr(server_settings, "api_batch_concurrency", 1)
    source, output = tmp_path / "source.srt", tmp_path / "target.srt"
    original = (
        "1\n00:00:01,100 --> 00:00:01,900\n안녕하세요\n\n"
        "2\n00:00:02,025 --> 00:00:04,200\n감사합니다\n"
    )
    source.write_text(original, encoding="utf-8")
    prompts = []
    responses = iter([answer("0|こんにちは"), httpx.Response(429), answer("0|ありがとうございます")])

    def handler(request):
        prompts.append(json.loads(request.content)["messages"][-1]["content"])
        return next(responses)

    def translate():
        engine = OpenAITranslationEngine(settings())
        return run(engine, handler, translate_srt_file(engine, source, output, batch_size=1))

    with pytest.raises(FatalTranslationError, match="429"):
        translate()
    assert not output.exists()
    assert translate() == output
    assert len(prompts) == 3 and "감사합니다" in prompts[1] and prompts[1] == prompts[2]
    assert source.read_text(encoding="utf-8") == original
    cues = list(srt.parse(output.read_text(encoding="utf-8")))
    assert [cue.content for cue in cues] == ["こんにちは", "ありがとうございます"]
    for before, after in zip(srt.parse(original), cues, strict=True):
        assert (before.index, before.start, before.end) == (after.index, after.start, after.end)


def test_reasoning_effort_is_sent_only_when_explicitly_set():
    with pytest.raises(OpenAIError, match="OPENAI_REASONING_EFFORT"):
        validate_config(settings(openai_reasoning_effort="low\nInjected"))

    engine = OpenAITranslationEngine(settings(openai_reasoning_effort="low"))
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return answer("0|こんにちは")

    assert run(engine, handler, engine.translate_batch(["안녕하세요"])) == ["こんにちは"]
    assert captured["body"]["reasoning_effort"] == "low"


def test_transient_5xx_retries_once_within_budget_and_never_retries_429_or_401(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("app.services.openai_client.asyncio.sleep", AsyncMock())

    # Loopback retries HTTP 500 once and succeeds
    local_engine = OpenAITranslationEngine(
        settings(openai_api_base_url="http://127.0.0.1:8088/v1", openai_api_key="")
    )
    local_calls = []

    def local_handler(request):
        local_calls.append(request)
        if len(local_calls) == 1:
            return httpx.Response(500)
        return answer("0|OK")

    assert run(local_engine, local_handler, local_engine.translate_batch(["hi"])) == ["OK"]
    assert len(local_calls) == 2
    assert local_engine._retry_budget == 4

    # Loopback stops retrying when retry budget is 0
    budget_engine = OpenAITranslationEngine(
        settings(openai_api_base_url="http://127.0.0.1:8088/v1", openai_api_key="")
    )
    budget_engine._retry_budget = 0
    budget_calls = []

    def budget_handler(request):
        budget_calls.append(request)
        return httpx.Response(503)

    with pytest.raises(FatalTranslationError, match="503"):
        run(budget_engine, budget_handler, budget_engine.translate_batch(["hi"]))
    assert len(budget_calls) == 1

    # Remote/billable endpoints never retry (including 503/500/401/429)
    for code in (401, 429, 500, 503):
        eng = OpenAITranslationEngine(settings())
        seen = []

        def h(request, _code=code, _seen=seen):
            _seen.append(request)
            return httpx.Response(_code)

        with pytest.raises(FatalTranslationError, match=str(code)):
            run(eng, h, eng.translate_batch(["hi"]))
        assert len(seen) == 1


def test_probe_local_openai_models(monkeypatch):
    from unittest.mock import MagicMock
    from app.services.openai_client import probe_local_openai_models

    remote_cfg = validate_config(settings())
    assert probe_local_openai_models(remote_cfg) == ""

    local_cfg = validate_config(settings(openai_api_base_url="http://127.0.0.1:8088/v1", openai_api_key="", openai_model="glimmer_1_5"))
    ok_resp = httpx.Response(200, json={"data": [{"id": "glimmer_1_5"}]})
    miss_resp = httpx.Response(200, json={"data": [{"id": "other-model"}]})

    mock_client = MagicMock()
    mock_client.__enter__.return_value.get.return_value = ok_resp
    monkeypatch.setattr("app.services.openai_client.httpx.Client", lambda **kw: mock_client)
    assert probe_local_openai_models(local_cfg) == ""

    mock_client.__enter__.return_value.get.return_value = miss_resp
    assert "glimmer_1_5" in probe_local_openai_models(local_cfg)

    mock_client.__enter__.return_value.get.side_effect = httpx.ConnectError("down")
    assert "연결할 수 없습니다" in probe_local_openai_models(local_cfg)
