"""독립 검토 후속: API 계층 회귀 테스트."""

from __future__ import annotations

import asyncio
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import ConfigUpdateRequest
from app.routers import recording

from .test_incomplete_recording_policy import _TempStore

OLD = "2026-09-24T00:00:00+00:00"


def _client() -> TestClient:
    return TestClient(app, client=("127.0.0.1", 50000))


def _iso(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


class BatchConcurrencyLimitTests(unittest.TestCase):
    def test_out_of_range_concurrency_is_rejected(self) -> None:
        for value in (0, -1, 17, 1000):
            with self.assertRaises(ValueError, msg=str(value)):
                ConfigUpdateRequest(api_batch_concurrency=value)
        self.assertEqual(ConfigUpdateRequest(api_batch_concurrency=1).api_batch_concurrency, 1)
        self.assertEqual(ConfigUpdateRequest(api_batch_concurrency=16).api_batch_concurrency, 16)


class HeartbeatTests(unittest.TestCase):
    def _beat(self, status: str):
        sessions = {"s1": {"status": status, "updated_at": OLD}}
        with _TempStore(sessions) as store:
            response = _client().patch(
                "/api/recording/s1/runtime-state", json={"heartbeat": True}
            )
            return response, dict(store.disk_sessions()["s1"])

    def test_heartbeat_refreshes_active_session(self) -> None:
        for status in ("recording", "finalizing"):
            response, info = self._beat(status)
            self.assertEqual(response.status_code, 200, msg=status)
            self.assertEqual(response.json(), {"status": "ok"})
            self.assertNotEqual(info["updated_at"], OLD, msg=status)
            self.assertEqual(info["status"], status)

    def test_heartbeat_ignores_other_states(self) -> None:
        for status in ("ready", "incomplete", "done"):
            response, info = self._beat(status)
            self.assertEqual(response.status_code, 200, msg=status)
            self.assertEqual(info["updated_at"], OLD, msg=status)

    def test_heartbeat_for_unknown_session_is_404(self) -> None:
        with _TempStore({}):
            response = _client().patch(
                "/api/recording/nope/runtime-state", json={"heartbeat": True}
            )
        self.assertEqual(response.status_code, 404)

    def test_heartbeat_keeps_long_paused_recording_alive(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 2,
                "last_chunk_at": _iso(7200),
                "updated_at": _iso(7200),
            }
        }
        with _TempStore(sessions):
            chunk_dir = recording.settings.recordings_chunks_dir / "s1"
            chunk_dir.mkdir(parents=True)
            (chunk_dir / "chunk_000000.webm").write_bytes(b"x")
            stamp = time.time() - 7200
            os.utime(chunk_dir / "chunk_000000.webm", (stamp, stamp))
            _client().patch("/api/recording/s1/runtime-state", json={"heartbeat": True})
            with patch.object(recording, "_PROCESS_STARTED_AT", time.time() - 86400):
                recovered = asyncio.run(recording.recover_stalled_recordings())
            self.assertEqual(recovered, [])
            self.assertEqual(recording.get_sessions()["s1"]["status"], "recording")


class SleepWakeTests(unittest.TestCase):
    def test_check_after_long_gap_gives_every_session_a_fresh_window(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 0,
                "last_chunk_at": _iso(7200),
                "updated_at": _iso(7200),
            }
        }
        with _TempStore(sessions):
            with (
                patch.object(recording, "_PROCESS_STARTED_AT", time.time() - 86400),
                patch.object(recording, "_last_stall_check_at", time.time() - 3600),
                patch.object(recording, "get_audio_duration", AsyncMock(return_value=60.0)),
            ):
                recovered = asyncio.run(recording.recover_stalled_recordings())
                self.assertEqual(recovered, [])
                self.assertEqual(recording.get_sessions()["s1"]["status"], "recording")
                self.assertGreater(recording._PROCESS_STARTED_AT, time.time() - 5)

    def test_regular_checks_still_recover_stalled_sessions(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 0,
                "last_chunk_at": _iso(7200),
                "updated_at": _iso(7200),
            }
        }
        with _TempStore(sessions):
            with (
                patch.object(recording, "_PROCESS_STARTED_AT", time.time() - 86400),
                patch.object(recording, "_last_stall_check_at", time.time() - 60),
            ):
                recovered = asyncio.run(recording.recover_stalled_recordings())
        self.assertEqual(recovered, ["s1"])


if __name__ == "__main__":
    unittest.main()
