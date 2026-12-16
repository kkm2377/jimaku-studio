from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from app.config import settings
from app.services import pipeline
from app.services.pipeline_stages import review_stage
from app.services.pipeline_stages.translation_stage import validate_translation_artifacts

SRT = "1\n00:00:01,000 --> 00:00:02,000\n{text}\n"


class ReviewSkipCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ko = root / "s1.ko.srt"
        self.ja = root / "s1.srt"
        self.ko.write_text(SRT.format(text="안녕하세요"), encoding="utf-8")
        self.ja.write_text(SRT.format(text="こんにちは"), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_review(self, fake_review) -> None:
        with (
            patch.object(pipeline, "is_review_pipeline_enabled", return_value=True),
            patch.object(pipeline, "run_review_pipeline", new=fake_review),
            patch.object(pipeline, "set_session_status"),
        ):
            asyncio.run(pipeline._review_japanese_translation("s1", self.ko, self.ja))

    def test_failed_review_publishes_but_is_retried_later(self) -> None:
        async def failing_review(sid, source, target):
            review_stage._record_review_skip("quota exhausted")
            return target

        self._run_review(failing_review)
        self.assertFalse(pipeline._has_checkpoint(self.ja, "reviewed"))
        self.assertTrue(pipeline._has_checkpoint(self.ja, "review_skipped"))
        # 1.7.64: 교정이 실패해도 번역 결과는 게시 게이트를 통과해야 합니다.
        validate_translation_artifacts(
            self.ko, self.ja, target_lang="ja", require_reviewed=True,
            has_checkpoint_fn=pipeline._has_checkpoint,
        )

        self._run_review(AsyncMock(return_value=self.ja))
        self.assertTrue(pipeline._has_checkpoint(self.ja, "reviewed"))
        self.assertFalse(pipeline._has_checkpoint(self.ja, "review_skipped"))

    def test_stage_records_skip_when_engine_raises(self) -> None:
        engine = MagicMock()
        engine.review_srt_file = AsyncMock(side_effect=RuntimeError("Ollama down"))
        with (
            patch.object(review_stage, "create_review_engine", return_value=engine),
            patch.object(review_stage, "_close_review_engine", new=AsyncMock()),
            patch.object(review_stage, "_unload_session_ollama_review", new=AsyncMock()),
            patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=self.ko.parent
            ),
            review_stage.collect_review_skips() as skipped,
        ):
            asyncio.run(review_stage.run_review_pipeline(
                "s1", self.ko, self.ja,
                get_session_config_fn=lambda _sid: {},
                set_session_status_fn=lambda *_a: None,
                unload_ollama_fn=AsyncMock(),
            ))
        self.assertEqual(len(skipped), 1)
        self.assertIn("Ollama down", skipped[0])
        self.assertEqual(self.ja.read_text(encoding="utf-8"), SRT.format(text="こんにちは"))


if __name__ == "__main__":
    unittest.main()
