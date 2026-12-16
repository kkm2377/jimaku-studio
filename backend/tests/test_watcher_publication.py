from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from watchdog.events import FileCreatedEvent

from app.services.watcher import SubtitleWatcher


class PublishedSubtitleWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_published_translation_is_not_a_manual_input(self):
        watcher = SubtitleWatcher(asyncio.get_running_loop())
        with (
            patch("app.routers.recording.get_sessions", return_value={
                "live_prime_1_ja_ko": {"status": "done", "source_kind": "prime_subtitles"},
            }),
            patch("app.services.watcher.asyncio.run_coroutine_threadsafe") as submit,
        ):
            watcher.on_created(FileCreatedEvent("/tmp/live_prime_1_ja_ko.srt"))
        submit.assert_not_called()

    async def test_publication_between_detection_and_processing_is_skipped(self):
        watcher = SubtitleWatcher(asyncio.get_running_loop())
        watcher._processing.add("live_tving_E1_ko_ja.srt")
        with (
            patch("app.routers.recording.get_sessions", return_value={
                "live_tving_E1_ko_ja": {"status": "done", "source_kind": "tving_subtitles"},
            }),
            patch("app.services.watcher.asyncio.sleep", new=AsyncMock()),
            patch("app.services.pipeline.run_full_pipeline", new=AsyncMock()) as run,
        ):
            await watcher._run_translation("live_tving_E1_ko_ja", Path("/tmp/live_tving_E1_ko_ja.srt"))
        run.assert_not_awaited()
        self.assertFalse(watcher._processing)

    async def test_manual_subtitle_keeps_normal_processing(self):
        watcher = SubtitleWatcher(asyncio.get_running_loop())
        with (
            patch("app.routers.recording.get_sessions", return_value={}),
            patch("app.services.watcher.asyncio.sleep", new=AsyncMock()),
            patch("app.services.pipeline.run_full_pipeline", new=AsyncMock()) as run,
        ):
            await watcher._run_translation("manual", Path("/tmp/manual.srt"))
        run.assert_awaited_once()

    async def test_completed_recording_session_is_not_reprocessed_by_watcher(self):
        watcher = SubtitleWatcher(asyncio.get_running_loop())
        with (
            patch("app.routers.recording.get_sessions", return_value={
                "20261024_000811_bc5b6d": {"status": "done"},
            }),
            patch("app.services.watcher.asyncio.run_coroutine_threadsafe") as submit,
        ):
            watcher.on_created(FileCreatedEvent("/tmp/20261024_000811_bc5b6d.srt"))
        submit.assert_not_called()
