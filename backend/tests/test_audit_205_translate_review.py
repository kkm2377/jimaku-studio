"""2.0.5 번역·교정·클라우드 비용 관리 감사 회귀 테스트."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import srt

from app.services.review.ollama import OllamaReviewEngine
from app.services.translation.base import (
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
