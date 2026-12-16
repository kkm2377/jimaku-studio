from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi.testclient import TestClient

from app import main


class AppLifespanTests(unittest.IsolatedAsyncioTestCase):
    def test_app_context_owns_and_releases_the_actual_file_lock(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            with (
                patch.object(type(main.settings), "data_dir", new_callable=PropertyMock, return_value=Path(tmp_dir)),
                patch.object(main, "_instance_lock_handle", None),
                patch.object(main, "startup_event", new=AsyncMock()),
                patch.object(main, "shutdown_event", new=AsyncMock()),
            ):
                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/health").status_code, 200)
                    handle = main._instance_lock_handle
                    self.assertIsNotNone(handle)
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        main._acquire_server_instance_lock()
                    self.assertIs(main._instance_lock_handle, handle)
                self.assertIsNone(main._instance_lock_handle)
                main._acquire_server_instance_lock()
                main._release_server_instance_lock()

    async def test_failed_startup_cleans_up_partial_initialization(self):
        startup = AsyncMock(side_effect=RuntimeError("초기화 실패"))
        shutdown = AsyncMock()
        with (
            patch.object(main, "startup_event", startup),
            patch.object(main, "shutdown_event", shutdown),
            patch.object(main.app.router, "on_startup", [startup]),
            patch.object(main.app.router, "on_shutdown", [shutdown]),
            patch.object(main, "_acquire_server_instance_lock") as acquire,
            patch.object(main, "_release_server_instance_lock") as release,
        ):
            with self.assertRaisesRegex(RuntimeError, "초기화 실패"):
                async with main.app.router.lifespan_context(main.app):
                    self.fail("실패한 서버는 시작되면 안 됩니다")
        acquire.assert_called_once()
        shutdown.assert_awaited_once()
        release.assert_called_once()

    async def test_lock_is_released_even_when_shutdown_raises(self):
        startup = AsyncMock()
        shutdown = AsyncMock(side_effect=RuntimeError("정리 실패"))
        with (
            patch.object(main, "startup_event", startup),
            patch.object(main, "shutdown_event", shutdown),
            patch.object(main.app.router, "on_startup", [startup]),
            patch.object(main.app.router, "on_shutdown", [shutdown]),
            patch.object(main, "_acquire_server_instance_lock"),
            patch.object(main, "_release_server_instance_lock") as release,
        ):
            with self.assertRaisesRegex(RuntimeError, "정리 실패"):
                async with main.app.router.lifespan_context(main.app):
                    pass
        release.assert_called_once()

    async def test_second_instance_does_not_cleanup_the_running_instance(self):
        startup = AsyncMock()
        shutdown = AsyncMock()
        with (
            patch.object(main, "startup_event", startup),
            patch.object(main, "shutdown_event", shutdown),
            patch.object(main, "_acquire_server_instance_lock", side_effect=RuntimeError("잠금 사용 중")),
            patch.object(main, "_release_server_instance_lock") as release,
        ):
            with self.assertRaisesRegex(RuntimeError, "잠금 사용 중"):
                async with main.app.router.lifespan_context(main.app):
                    pass
        startup.assert_not_awaited()
        shutdown.assert_not_awaited()
        release.assert_not_called()

    async def test_one_cleanup_failure_does_not_skip_other_services(self):
        waiting = asyncio.create_task(asyncio.Event().wait())
        try:
            with (
                patch("app.services.discovery.unpublish", side_effect=RuntimeError("광고 종료 실패")),
                patch.object(main.watcher_service, "stop") as stop_watcher,
                patch("app.services.subtitle_conversion_jobs.stop_subtitle_conversion_jobs", new=AsyncMock()) as stop_conversions,
                patch("app.services.live_translation.stop_live_translations", new=AsyncMock()) as stop_live,
                patch("app.routers.recording.flush_sessions") as flush,
                patch.object(main, "_gdrive_sync_task", waiting),
                patch.object(main, "_maintenance_task", None),
                patch.object(main, "_release_server_instance_lock"),
            ):
                await main.shutdown_event()
            stop_watcher.assert_called_once()
            stop_conversions.assert_awaited_once()
            stop_live.assert_awaited_once()
            flush.assert_called_once()
            self.assertTrue(waiting.cancelled())
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
