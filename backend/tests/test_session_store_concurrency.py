from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi import HTTPException

from app.routers import recording
from app.services.maintenance import _delete_orphan_recordings


class _SizeTrackingDict(dict):
    """제자리 갱신 도중 다른 스레드가 볼 수 있는 크기를 기록합니다."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.observed_sizes: list[int] = []

    def clear(self) -> None:
        super().clear()
        self.observed_sizes.append(len(self))

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self.observed_sizes.append(len(self))

    def update(self, *args, **kwargs) -> None:
        super().update(*args, **kwargs)
        self.observed_sizes.append(len(self))


class InPlaceReplaceTests(unittest.TestCase):
    def test_store_is_never_observed_empty_while_replacing(self) -> None:
        store = _SizeTrackingDict({"a": {"status": "done"}, "b": {"status": "done"}})
        with patch.object(recording, "_sessions", store):
            recording._replace_sessions_in_place({"a": {"status": "done"}, "c": {"status": "done"}})
        self.assertEqual(set(store), {"a", "c"})
        self.assertNotIn(0, store.observed_sizes)


class FlushSessionsTests(unittest.TestCase):
    def test_failed_save_keeps_pending_changes_marked(self) -> None:
        with (
            patch.object(recording, "_sessions_dirty", True),
            patch.object(recording, "_save_sessions", side_effect=OSError("disk full")),
        ):
            with self.assertRaises(OSError):
                recording.flush_sessions()
            self.assertTrue(recording._sessions_dirty)


class OrphanRecordingSafetyTests(unittest.TestCase):
    def test_empty_session_store_does_not_delete_complete_wavs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            complete = root / "recordings" / "complete"
            complete.mkdir(parents=True)
            wav = complete / "20261020_000000_abc.wav"
            wav.write_bytes(b"x")
            stale = time.time() - 3 * 3600
            os.utime(wav, (stale, stale))
            with (
                patch.object(
                    type(recording.settings), "data_dir", new_callable=PropertyMock, return_value=root
                ),
                patch.object(recording, "_sessions", {}),
            ):
                self.assertEqual(_delete_orphan_recordings(retention_hours=1), 0)
            self.assertTrue(wav.exists())


class RecordingUploadRaceTests(unittest.TestCase):
    """본문을 읽는 사이에 진행 중이던 녹음이 바뀌어도 기존 청크를 지킵니다."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(
            patch.object(
                type(recording.settings), "data_dir", new_callable=PropertyMock, return_value=Path(tmp)
            )
        )
        self.info = {"status": "recording", "chunk_count": 1}
        stack.enter_context(patch.object(recording, "_sessions", {"s1": self.info}))
        stack.enter_context(patch.object(recording, "_session_operations", set()))
        self.save = stack.enter_context(patch.object(recording, "_save_sessions"))
        self.directory = recording.settings.recordings_chunks_dir / "s1"
        self.directory.mkdir(parents=True)
        self.original = self.directory / "chunk_000000.webm"
        self.original.write_bytes(b"original")

    def _assert_late_chunk_rejected(self, transition):
        async def read(_limit):
            transition()
            return b"late"

        with self.assertRaises(HTTPException) as error:
            asyncio.run(recording.upload_chunk("s1", 1, AsyncMock(read=read)))

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(list(self.directory.iterdir()), [self.original])
        self.assertEqual(self.original.read_bytes(), b"original")
        self.assertEqual(self.info["chunk_count"], 1)
        self.assertNotIn("last_chunk_at", self.info)
        self.save.assert_not_called()

    def test_finalize_wins_during_upload(self):
        self._assert_late_chunk_rejected(
            lambda: recording._acquire_session_operation("s1", "녹음 완료 처리")
        )
        # 다른 작업이 보유한 잠금은 업로드가 해제해서는 안 됩니다.
        with self.assertRaises(HTTPException):
            recording._acquire_session_operation("s1", "녹음 중단 처리")

    def test_incomplete_recording_rejects_late_chunk(self):
        self._assert_late_chunk_rejected(lambda: self.info.update(status="incomplete"))
        self.assertEqual(self.info["status"], "incomplete")
        self.assertNotIn("s1", recording._session_operations)

    def test_discarded_session_is_not_recreated(self):
        async def read(_limit):
            recording._sessions.pop("s1")
            return b"late"

        with self.assertRaises(HTTPException) as error:
            asyncio.run(recording.upload_chunk("s1", 1, AsyncMock(read=read)))

        self.assertEqual(error.exception.status_code, 404)
        self.assertNotIn("s1", recording._sessions)
        self.assertEqual(list(self.directory.iterdir()), [self.original])
        self.save.assert_not_called()

    def test_active_retry_preserves_original_and_releases_operation(self):
        async def upload(data):
            audio = AsyncMock()
            audio.read.return_value = data
            return await recording.upload_chunk("s1", 0, audio)

        self.assertEqual(asyncio.run(upload(b"original")), {"status": "ok", "chunk_index": 0})
        with self.assertRaises(HTTPException) as error:
            asyncio.run(upload(b"different"))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.original.read_bytes(), b"original")
        self.assertEqual(self.info["chunk_count"], 1)
        self.assertNotIn("s1", recording._session_operations)


if __name__ == "__main__":
    unittest.main()
