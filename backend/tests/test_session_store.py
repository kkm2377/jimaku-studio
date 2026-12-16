from __future__ import annotations

import json
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from app.routers import recording
from app.models.schemas import RecordingSyncAnchorRequest


class SessionStoreTests(unittest.TestCase):
    def test_recording_list_returns_saved_error_after_restart(self) -> None:
        sessions = {"failed": {"status": "error", "title": "방송", "detail": "품질 검사 실패"}}
        with (
            patch.object(recording, "_load_sessions"),
            patch.object(recording, "_sessions", sessions),
            patch("app.services.pipeline.get_session_status", return_value=None),
        ):
            items = asyncio.run(recording.list_recordings())
        self.assertEqual(items[0].detail, "품질 검사 실패")

    def test_save_replaces_file_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sessions_file = Path(tmp_dir) / "sessions.json"
            sessions = {
                "session-1": {
                    "title": "테스트 방송",
                    "status": "recording",
                    "updated_at": "2026-07-15T00:00:00+00:00",
                }
            }

            with (
                patch.object(recording, "_sessions_file", sessions_file),
                patch.object(recording, "_sessions", sessions),
            ):
                recording._save_sessions()

            payload = json.loads(sessions_file.read_text(encoding="utf-8"))
            self.assertIn("session-1", payload)
            self.assertFalse(sessions_file.with_suffix(".json.tmp").exists())

    def test_reviewed_file_is_not_done_until_complete_marker_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ko_dir = root / "ko"
            ja_dir = root / "ja"
            ko_dir.mkdir()
            ja_dir.mkdir()
            (ko_dir / "sample.srt").write_text("ko", encoding="utf-8")
            (ja_dir / "sample.srt").write_text("ja", encoding="utf-8")
            (ja_dir / "sample.srt.reviewed").touch()
            sessions = {
                "session-1": {
                    "filename": "sample.wav",
                    "status": "reviewing",
                }
            }

            with (
                patch.object(recording, "_sessions", sessions),
                patch.object(
                    type(recording.settings),
                    "subtitles_ko_dir",
                    new_callable=PropertyMock,
                    return_value=ko_dir,
                ),
                patch.object(
                    type(recording.settings),
                    "subtitles_ja_dir",
                    new_callable=PropertyMock,
                    return_value=ja_dir,
                ),
                patch.object(recording, "is_review_pipeline_enabled", return_value=True),
            ):
                self.assertFalse(recording.sync_session_status_from_artifacts("session-1"))
                self.assertEqual(sessions["session-1"]["status"], "reviewing")

                (ja_dir / "sample.srt.complete").touch()
                self.assertTrue(recording.sync_session_status_from_artifacts("session-1"))
                self.assertEqual(sessions["session-1"]["status"], "done")

    def test_hidden_complete_checkpoint_repairs_done_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ko_dir = root / "ko"
            ja_dir = root / "ja"
            ko_dir.mkdir()
            ja_dir.mkdir()
            (ja_dir / "sample.srt").write_text("ja", encoding="utf-8")
            (ja_dir / ".sample.srt.complete").touch()
            sessions = {
                "session-1": {
                    "filename": "sample.wav",
                    "status": "reviewing",
                }
            }

            with (
                patch.object(recording, "_sessions", sessions),
                patch.object(
                    type(recording.settings),
                    "subtitles_ko_dir",
                    new_callable=PropertyMock,
                    return_value=ko_dir,
                ),
                patch.object(
                    type(recording.settings),
                    "subtitles_ja_dir",
                    new_callable=PropertyMock,
                    return_value=ja_dir,
                ),
            ):
                self.assertTrue(recording.sync_session_status_from_artifacts("session-1"))
                self.assertEqual(sessions["session-1"]["status"], "done")

    def test_recording_video_sync_anchor_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sessions_file = Path(tmp_dir) / "sessions.json"
            sessions = {
                "session-1": {
                    "title": "테스트 방송",
                    "status": "recording",
                    "updated_at": "2026-08-11T00:00:00+00:00",
                }
            }
            request = RecordingSyncAnchorRequest(
                session_id="session-1",
                video_start_time_seconds=61.0,
                subtitle_sync_offset_seconds=-60.8,
                recorder_started_at_ms=1000,
                video_started_at_ms=1200,
                video_was_paused=True,
            )

            with (
                patch.object(recording, "_sessions_file", sessions_file),
                patch.object(recording, "_sessions", sessions),
            ):
                response = asyncio.run(recording.save_recording_sync_anchor(request))

            payload = json.loads(sessions_file.read_text(encoding="utf-8"))
            self.assertEqual(response.subtitle_sync_offset_seconds, -60.8)
            self.assertEqual(payload["session-1"]["recording_video_start_time_seconds"], 61.0)
            self.assertEqual(payload["session-1"]["subtitle_sync_offset_seconds"], -60.8)

    def test_mtime_caching_and_external_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sessions_file = Path(tmp_dir) / "sessions.json"
            initial_data = {"session-1": {"title": "최초 제목", "status": "done"}}
            sessions_file.write_text(json.dumps(initial_data), encoding="utf-8")

            with patch.object(recording, "_sessions_file", sessions_file):
                recording._last_loaded_mtime_ns = None
                recording._last_loaded_size = None
                recording._disk_sessions_cache = {}

                # 1차 읽기 -> 디스크 파싱
                d1 = recording._read_sessions_from_disk()
                self.assertEqual(d1["session-1"]["title"], "최초 제목")

                # 파일 수정 없이 2차 읽기 -> 캐시 반환
                d2 = recording._read_sessions_from_disk()
                self.assertEqual(d2["session-1"]["title"], "최초 제목")

                # 외부에서 파일 수정 -> 캐시 무효화 및 새 데이터 파싱
                updated_data = {"session-1": {"title": "수정된 제목", "status": "done"}}
                import time
                time.sleep(0.01)
                sessions_file.write_text(json.dumps(updated_data), encoding="utf-8")

                d3 = recording._read_sessions_from_disk()
                self.assertEqual(d3["session-1"]["title"], "수정된 제목")

    def test_corrupt_sessions_file_is_kept_aside_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sessions_file = Path(tmp_dir) / "sessions.json"
            original = "{not-json"
            sessions_file.write_text(original, encoding="utf-8")
            memory = {
                "session-1": {
                    "title": "메모리",
                    "updated_at": "2026-07-15T00:00:00+00:00",
                }
            }
            with (
                patch.object(recording, "_sessions_file", sessions_file),
                patch.object(recording, "_sessions", memory),
                patch.object(recording, "_disk_sessions_cache", {}),
                patch.object(recording, "_last_loaded_mtime_ns", None),
                patch.object(recording, "_last_loaded_size", None),
            ):
                recording._save_sessions()
            # 손상 원본은 다른 이름으로 남고, 새 파일에는 메모리의 세션이 기록됩니다.
            kept = list(Path(tmp_dir).glob("sessions.json.corrupt-*"))
            self.assertEqual([item.read_text(encoding="utf-8") for item in kept], [original])
            self.assertIn("session-1", json.loads(sessions_file.read_text(encoding="utf-8")))

    def test_unreadable_sessions_file_still_blocks_saving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            sessions_file = Path(tmp_dir) / "sessions.json"
            sessions_file.write_text("{}", encoding="utf-8")
            with (
                patch.object(recording, "_sessions_file", sessions_file),
                patch.object(recording, "_sessions", {}),
                patch.object(recording, "_disk_sessions_cache", {}),
                patch.object(recording, "_last_loaded_mtime_ns", None),
                patch.object(recording, "_last_loaded_size", None),
                patch.object(Path, "read_text", side_effect=PermissionError("denied")),
            ):
                with self.assertRaises(recording.SessionStoreReadError):
                    recording._save_sessions()


if __name__ == "__main__":
    unittest.main()
