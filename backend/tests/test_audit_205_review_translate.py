"""번역 파도 취소 처리 회귀 테스트."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import srt

from app.services.translation.base import (
    RecoverableTranslationError,
    TranslationEngine,
    translate_srt_file,
)


class _CancelOnSecond(TranslationEngine):
    async def translate_batch(self, texts: list[str]) -> list[str]:
        if texts == ["둘"]:
            raise asyncio.CancelledError()
        return ["訳" for _ in texts]


class CancelledBatchTests(unittest.TestCase):
    def test_cancelled_batch_without_error_stops_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            output = Path(tmp) / "out.srt"
            source.write_text(srt.compose([
                srt.Subtitle(i, timedelta(seconds=i), timedelta(seconds=i + 1), t)
                for i, t in ((1, "하나"), (2, "둘"), (3, "셋"))
            ]), encoding="utf-8")
            with self.assertRaises(RecoverableTranslationError):
                asyncio.run(translate_srt_file(_CancelOnSecond(), source, output, batch_size=1))
            self.assertFalse(output.exists())

    def test_outer_cancellation_is_not_swallowed(self) -> None:
        class Slow(TranslationEngine):
            async def translate_batch(self, texts: list[str]) -> list[str]:
                await asyncio.sleep(10)
                return texts

        async def scenario(source: Path, output: Path) -> None:
            task = asyncio.create_task(translate_srt_file(Slow(), source, output, batch_size=1))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.srt"
            source.write_text(srt.compose([
                srt.Subtitle(1, timedelta(seconds=1), timedelta(seconds=2), "하나")
            ]), encoding="utf-8")
            asyncio.run(scenario(source, Path(tmp) / "out.srt"))
