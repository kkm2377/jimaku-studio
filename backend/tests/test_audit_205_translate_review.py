"""2.0.5 번역·교정·클라우드 비용 관리 감사 회귀 테스트."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import srt

from app.services.review.ollama import OllamaReviewEngine
from app.services.translation.base import (
    FatalTranslationError,
    RecoverableTranslationError,
    TranslationEngine,
    _is_suspicious_translation,
    _safe_deterministic_translation,
    translate_srt_file,
)


def _write_srt(path: Path, rows: list[tuple[int, str]]) -> None:
    subs = [
        srt.Subtitle(
            index=index,
            start=timedelta(seconds=index),
            end=timedelta(seconds=index + 1),
            content=text,
        )
        for index, text in rows
    ]
    path.write_text(srt.compose(subs), encoding="utf-8")


class ReviewShiftedNumberTests(unittest.TestCase):
    """S1: 번호가 한 칸 밀린 교정 응답은 통째로 버립니다."""

    def _engine(self, response: str) -> OllamaReviewEngine:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._invoke_api = AsyncMock(return_value=response)
        return engine

    def test_zero_based_response_is_never_adopted(self) -> None:
        engine = self._engine("0|AAA\n1|BBB\n2|CCC")
        with (
            patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()),
            self.assertRaisesRegex(RuntimeError, "하나도 파싱하지 못했습니다"),
        ):
            asyncio.run(engine._call_and_parse_review(
                "system", "user",
                ["원문1", "원문2", "원문3"],
                ["訳1", "訳2", "訳3"],
                1,
            ))
        self.assertEqual(engine._invoke_api.await_count, 3)

    def test_later_valid_response_still_wins_after_shifted_one(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._invoke_api = AsyncMock(side_effect=["0|AAA\n1|BBB\n2|CCC", "1|甲\n2|乙\n3|丙"])
        with patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()):
            result = asyncio.run(engine._call_and_parse_review(
                "system", "user",
                ["원문1", "원문2", "원문3"],
                ["訳1", "訳2", "訳3"],
                1,
            ))
        self.assertEqual(result, ["甲", "乙", "丙"])


class EchoEngine(TranslationEngine):
    async def translate_batch(self, texts: list[str]) -> list[str]:
        return list(texts)


class SentenceTransliterationTests(unittest.TestCase):
    """S2: 번역이 끝내 실패한 문장은 가타카나 발음으로 바꿔 통과시키지 않습니다."""

    SENTENCE = "그래서 어제 집에 갔어요"

    def test_failed_sentence_is_not_turned_into_katakana(self) -> None:
        result = _safe_deterministic_translation(self.SENTENCE, self.SENTENCE, "ja")
        self.assertEqual(result, self.SENTENCE)
        self.assertTrue(_is_suspicious_translation(self.SENTENCE, result, "ja"))

    def test_short_proper_noun_is_still_transliterated(self) -> None:
        self.assertEqual(_safe_deterministic_translation("경심.", "경심.", "ja"), "キョンシム.")

    def test_failed_sentence_remains_visible_to_the_quality_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            output = Path(tmp) / "out.srt"
            _write_srt(source, [(1, self.SENTENCE), (2, "경심.")])
            asyncio.run(translate_srt_file(EchoEngine(), source, output, batch_size=2))
            translated = {s.index: s.content for s in srt.parse(output.read_text(encoding="utf-8"))}
        self.assertEqual(translated[1], self.SENTENCE)
        self.assertNotIn("チェ", translated[1])
        self.assertEqual(translated[2], "キョンシム.")


# ─── 원장·만료일 ───

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import gcp_lifecycle  # noqa: E402


def _ledger_path() -> Path:
    return settings.gcp_lifecycle_path


def test_corrupt_ledger_is_preserved_instead_of_overwritten() -> None:
    path = _ledger_path()
    path.write_text("{broken", encoding="utf-8")
    gcp_lifecycle.record_gcp_translation_usage(1000, 1000)
    preserved = list(path.parent.glob(f"{path.name}.corrupt-*"))
    assert len(preserved) == 1
    assert preserved[0].read_text(encoding="utf-8") == "{broken"
    assert json.loads(path.read_text(encoding="utf-8"))["tracked_translation_requests"] == 1


def test_non_utf8_ledger_does_not_break_status_and_is_preserved() -> None:
    path = _ledger_path()
    path.write_bytes(b"\xff\xfe\x00bad")
    status = gcp_lifecycle.compute_lifecycle_status()
    assert status["days_remaining"] is None
    assert len(list(path.parent.glob(f"{path.name}.corrupt-*"))) == 1


@pytest.mark.parametrize("bad", ["2026-13-01", "12/31", "2026-1-5", "내일", "20261231"])
def test_invalid_trial_end_date_is_rejected_with_korean_message(bad: str) -> None:
    client = TestClient(app, client=("127.0.0.1", 50000))
    response = client.put("/api/gcp/lifecycle", json={"trial_end_date": bad})
    assert response.status_code == 422
    assert "날짜 형식" in response.json()["detail"]
    assert not _ledger_path().exists()


def test_valid_trial_end_date_is_saved_and_empty_value_clears_it() -> None:
    client = TestClient(app, client=("127.0.0.1", 50000))
    saved = client.put("/api/gcp/lifecycle", json={"trial_end_date": "2030-01-31"})
    assert saved.status_code == 200
    assert saved.json()["lifecycle"]["trial_end_date"] == "2030-01-31"
    cleared = client.put("/api/gcp/lifecycle", json={"trial_end_date": ""})
    assert cleared.status_code == 200
    assert cleared.json()["lifecycle"]["days_remaining"] is None


def test_update_lifecycle_service_rejects_invalid_date() -> None:
    with pytest.raises(ValueError, match="날짜 형식"):
        gcp_lifecycle.update_lifecycle({"trial_end_date": "2026-02-30"})


# ─── Cloud Translation 사용량 기록 ───

_PROJECT = "project-315ba820-5cae-400a-924"


def _nmt_engine(tmp_path: Path, handler):
    from app.services.translation.google_cloud_nmt import GoogleCloudNmtEngine
    from google.oauth2 import service_account

    creds = MagicMock(spec=service_account.Credentials)
    creds.service_account_email = f"jimaku@{_PROJECT}.iam.gserviceaccount.com"
    creds.with_quota_project.return_value = creds
    cred_file = tmp_path / "adc.json"
    cred_file.write_text("{}", encoding="utf-8")
    with patch("google.auth.load_credentials_from_file", return_value=(creds, _PROJECT)):
        engine = GoogleCloudNmtEngine(
            project=_PROJECT, credentials_path=str(cred_file), src_lang="ko", tgt_lang="ja"
        )
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return engine


def test_nmt_records_billed_chars_even_when_response_count_mismatches(tmp_path: Path) -> None:
    from app.services.translation.google_cloud_nmt import CloudTranslationStoppedError

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"translations": [{"translatedText": "一"}]})

    engine = _nmt_engine(tmp_path, handler)
    with pytest.raises(CloudTranslationStoppedError):
        asyncio.run(engine.translate_batch(["가나다", "라마바"]))
    asyncio.run(engine.aclose())
    ledger = gcp_lifecycle.load_lifecycle()
    assert ledger["tracked_translation_input_chars"] == 6
    assert ledger["tracked_translation_requests"] == 1


def test_nmt_usage_record_failure_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"translations": [{"translatedText": "一"}]})

    engine = _nmt_engine(tmp_path, handler)
    with (
        patch.object(gcp_lifecycle, "record_gcp_translation_usage", side_effect=OSError("disk full")),
        caplog.at_level("WARNING"),
    ):
        assert asyncio.run(engine.translate_batch(["가나다"])) == ["一"]
    asyncio.run(engine.aclose())
    assert any("사용량 기록 실패" in record.getMessage() for record in caplog.records)


# ─── 치명 오류·병렬 배치 ───


class FatalEngine(TranslationEngine):
    def __init__(self) -> None:
        self.calls = 0

    async def translate_batch(self, texts: list[str]) -> list[str]:
        self.calls += 1
        raise FatalTranslationError("인증 실패")


class FatalWithFallback(FatalEngine):
    pass


class FatalErrorPropagationTests(unittest.TestCase):
    def test_fatal_error_is_not_wrapped_and_not_repeated(self) -> None:
        engine = FatalEngine()
        fallback = FatalEngine()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            output = Path(tmp) / "out.srt"
            _write_srt(source, [(1, "하나"), (2, "둘")])
            with self.assertRaises(FatalTranslationError) as ctx:
                asyncio.run(translate_srt_file(
                    engine, source, output, batch_size=2, fallback_engine=fallback
                ))
        self.assertNotIsInstance(ctx.exception, RecoverableTranslationError)
        self.assertEqual(engine.calls, 1)
        self.assertEqual(fallback.calls, 0)

    def test_fatal_error_during_suspicious_retry_stops_immediately(self) -> None:
        class EchoThenFatal(TranslationEngine):
            def __init__(self) -> None:
                self.calls = 0

            async def translate_batch(self, texts: list[str]) -> list[str]:
                self.calls += 1
                if self.calls == 1:
                    return list(texts)  # 번역 안 된 줄을 만들어 재시도 경로로 보낸다.
                raise FatalTranslationError("크레딧 소진")

        engine = EchoThenFatal()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            output = Path(tmp) / "out.srt"
            _write_srt(source, [(i, f"문장 번호 {i}") for i in range(1, 11)])
            with self.assertRaises(FatalTranslationError):
                asyncio.run(translate_srt_file(engine, source, output, batch_size=10))
        self.assertEqual(engine.calls, 2)

    def test_ollama_engine_does_not_repeat_fatal_chat_error(self) -> None:
        from app.services.translation.ollama import OllamaTranslationEngine

        engine = OllamaTranslationEngine(model="gemma", src_lang="ko", tgt_lang="ja")
        engine._chat = AsyncMock(side_effect=FatalTranslationError("401"))
        with self.assertRaises(FatalTranslationError):
            asyncio.run(engine._translate_batch_impl(["안녕"]))
        self.assertEqual(engine._chat.await_count, 1)


class ParallelWaveCheckpointTests(unittest.TestCase):
    def test_finished_sibling_batch_is_kept_in_checkpoint(self) -> None:
        class FirstOkSecondFails(TranslationEngine):
            async def translate_batch(self, texts: list[str]) -> list[str]:
                if texts == ["둘"]:
                    raise RuntimeError("temporary outage")
                return ["一" for _ in texts]

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            output = Path(tmp) / "out.srt"
            _write_srt(source, [(1, "하나"), (2, "둘")])
            with (
                patch("app.services.translation.base._batch_concurrency", return_value=2),
                self.assertRaises(RecoverableTranslationError),
            ):
                asyncio.run(translate_srt_file(FirstOkSecondFails(), source, output, batch_size=1))
            meta = json.loads(Path(str(output) + ".partial.json").read_text(encoding="utf-8"))
            partial = list(srt.parse(Path(str(output) + ".partial").read_text(encoding="utf-8")))
        self.assertEqual(meta["completed_count"], 1)
        self.assertEqual([(s.index, s.content) for s in partial], [(1, "一")])


def test_ttml_doctype_after_long_padding_is_rejected() -> None:
    from app.services.netflix_subtitles import parse_ttml

    body = '<?xml version="1.0"?>' + " " * 5000 + '<!DOCTYPE tt [<!ENTITY a "x">]><tt><p begin="1s" end="2s">&a;</p></tt>'
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_ttml(body)
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_ttml('<?xml version="1.0"?><!-- ' + "x" * 6000 + ' --><!DOCTYPE tt><tt/>')


# ─── OpenCode Go 429 ───


def _go_call(handler, **kwargs):
    from app.services.opencode_go_client import build_chat_payload, chat_completion_async

    async def scenario():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await chat_completion_async(
                client,
                base_url="https://opencode.ai/inference/go/openai/v1",
                api_key="oc_sk_test",
                session_id="s",
                payload=build_chat_payload(model="m", messages=[]),
                **kwargs,
            )
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def test_opencode_go_quota_exhausted_429_is_not_retried() -> None:
    from app.services.opencode_go_client import OpenCodeGoFatalError

    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "7200"}, text="quota")

    with patch("asyncio.sleep", new=AsyncMock()) as sleep:
        with pytest.raises(OpenCodeGoFatalError, match="사용 한도"):
            _go_call(handler)
    assert len(calls) == 1
    sleep.assert_not_awaited()


def test_opencode_go_short_retry_after_is_respected() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "12"}, text="slow down")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    with patch("asyncio.sleep", new=AsyncMock()) as sleep:
        content, _usage = _go_call(handler)
    assert content == "ok"
    assert sleep.await_args_list[0].args[0] >= 12


def test_zero_batch_size_does_not_crash_translation() -> None:
    class Upper(TranslationEngine):
        async def translate_batch(self, texts: list[str]) -> list[str]:
            return ["訳" for _ in texts]

    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source.srt"
        output = Path(tmp) / "out.srt"
        _write_srt(source, [(1, "하나"), (2, "둘")])
        asyncio.run(translate_srt_file(Upper(), source, output, batch_size=0))
        assert len(list(srt.parse(output.read_text(encoding="utf-8")))) == 2


def test_live_request_still_accepts_removed_gemini_key_field() -> None:
    from app.routers.live_translation import LiveTranslationStartRequest

    request = LiveTranslationStartRequest(
        video_id="81234567",
        source_language="ko",
        subtitle_content="WEBVTT",
        engine="api",
        gemini_api_key="old-client-value",
    )
    assert request.engine == "api"
    assert not hasattr(request, "gemini_api_key")
