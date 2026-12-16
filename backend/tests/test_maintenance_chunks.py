from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.services import maintenance


class StaleChunkDirectoriesCleanupTests(unittest.TestCase):
    def test_stale_orphan_chunk_dir_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            complete_dir = Path(tmp_dir) / "recordings" / "complete"
            recordings_dir = Path(tmp_dir) / "recordings"
            complete_dir.mkdir(parents=True)

            # 오래된 고아 청크 디렉터리 생성 (3시간 전 mtime)
            stale_dir = complete_dir / "video_old_123_chunks"
            stale_dir.mkdir()
            (stale_dir / "chunk_000.wav").write_bytes(b"dummy")
            past_time = time.time() - 3 * 3600
            os.utime(stale_dir, (past_time, past_time))

            # 최근 청크 디렉터리 (10분 전)
            fresh_dir = complete_dir / "video_recent_456_chunks"
            fresh_dir.mkdir()
            (fresh_dir / "chunk_000.wav").write_bytes(b"dummy")

            # 활성 세션에 속한 오래된 청크 디렉터리
            active_dir = complete_dir / "video_active_789_chunks"
            active_dir.mkdir()
            (active_dir / "chunk_000.wav").write_bytes(b"dummy")
            os.utime(active_dir, (past_time, past_time))

            with (
                patch.object(Settings, "data_dir", property(lambda _self: Path(tmp_dir))),
                patch(
                    "app.services.background_job_state.list_jobs",
                    return_value=[{"session_id": "video_active_789"}],
                ),
            ):
                deleted = maintenance._delete_stale_chunk_directories(retention_hours=2)

            self.assertEqual(deleted, 1)
            self.assertFalse(stale_dir.exists())
            self.assertTrue(fresh_dir.exists())
            self.assertTrue(active_dir.exists())


if __name__ == "__main__":
    unittest.main()
