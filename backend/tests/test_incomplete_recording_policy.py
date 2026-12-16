from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import PropertyMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.routers import recording
from app.services.maintenance import _delete_expired_incomplete_recordings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class _TempStore:
    """임시 data_dir과 sessions.json으로 녹음 저장소를 격리합니다."""

    def __init__(self, sessions: dict[str, dict]) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sessions_file = self.root / "sessions.json"
        self.sessions_file.write_text(json.dumps(sessions), encoding="utf-8")
        self._patches = [
            patch.object(
                type(recording.settings), "data_dir", new_callable=PropertyMock, return_value=self.root
            ),
            patch.object(recording, "_sessions_file", self.sessions_file),
            patch.object(recording, "_sessions", json.loads(json.dumps(sessions))),
            patch.object(recording, "_last_loaded_mtime_ns", None),
        ]

    def __enter__(self) -> "_TempStore":
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *_exc) -> None:
        for item in reversed(self._patches):
            item.stop()
        self._tmp.cleanup()

    def disk_sessions(self) -> dict:
        return json.loads(self.sessions_file.read_text(encoding="utf-8"))


class RecordingChunkRetryTests(unittest.TestCase):
    def test_retry_keeps_first_chunk_and_rejects_different_content(self) -> None:
        with _TempStore({"s1": {"status": "recording", "chunk_count": 0}}) as store:
            chunk_dir = store.root / "recordings" / "chunks" / "s1"
            chunk_dir.mkdir(parents=True)
            client = TestClient(app, client=("127.0.0.1", 50000))

            def upload(content: bytes):
                return client.post(
                    "/api/recording/chunk",
                    data={"session_id": "s1", "chunk_index": "0"},
                    files={"audio": ("chunk.webm", content, "audio/webm")},
                )

            self.assertEqual(upload(b"original").status_code, 200)
            self.assertEqual(upload(b"original").status_code, 200)
            self.assertEqual(upload(b"different").status_code, 409)
            self.assertEqual((chunk_dir / "chunk_000000.webm").read_bytes(), b"original")
            self.assertEqual(store.disk_sessions()["s1"]["chunk_count"], 1)


class DiscardOnManualStopTests(unittest.TestCase):
    def test_discard_deletes_chunks_ocr_samples_and_session(self) -> None:
        sessions = {
            "s1": {"status": "recording", "chunk_count": 3, "updated_at": "2026-09-24T00:00:00+00:00"},
            "s2": {"status": "done", "updated_at": "2026-09-24T00:00:00+00:00"},
        }
        with _TempStore(sessions) as store:
            chunk_dir = store.root / "recordings" / "chunks" / "s1"
            chunk_dir.mkdir(parents=True)
            (chunk_dir / "chunk_000000.webm").write_bytes(b"x")
            ocr_dir = store.root / "ocr_samples" / "s1"
            ocr_dir.mkdir(parents=True)
            (ocr_dir / "frame.jpg").write_bytes(b"x")

            client = TestClient(app, client=("127.0.0.1", 50000))
            response = client.post("/api/recording/abort", json={"session_id": "s1", "discard": True})

            self.assertEqual(response.status_code, 200)
            self.assertIn("삭제", response.json()["message"])
            self.assertFalse(chunk_dir.exists())
            self.assertFalse(ocr_dir.exists())
            self.assertNotIn("s1", recording.get_sessions())
            self.assertEqual(set(store.disk_sessions()), {"s2"})

            # 이후 저장이 디스크와 병합해도 지운 세션이 되살아나지 않아야 합니다.
            recording._save_sessions()
            self.assertEqual(set(store.disk_sessions()), {"s2"})

    def test_late_discard_cannot_delete_preserved_or_finalizing_chunks(self) -> None:
        for status in ("finalizing", "error", "incomplete"):
            with self.subTest(status=status), _TempStore({"s1": {"status": status}}) as store:
                path = store.root / "recordings" / "chunks" / "s1" / "chunk_000000.webm"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"audio")
                client = TestClient(app, client=("127.0.0.1", 50000))
                response = client.post("/api/recording/abort", json={"session_id": "s1", "discard": True})
                self.assertEqual(response.status_code, 409)
                self.assertTrue(path.exists())

    def test_abort_without_discard_still_keeps_incomplete(self) -> None:
        sessions = {"s1": {"status": "recording", "updated_at": "2026-09-24T00:00:00+00:00"}}
        with _TempStore(sessions) as store:
            client = TestClient(app, client=("127.0.0.1", 50000))
            response = client.post("/api/recording/abort", json={"session_id": "s1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(store.disk_sessions()["s1"]["status"], "incomplete")

    def test_abort_rejects_finished_session_instead_of_deleting_it(self) -> None:
        sessions = {"s1": {"status": "done", "updated_at": "2026-09-24T00:00:00+00:00"}}
        with _TempStore(sessions) as store:
            srt_path = store.root / "subtitles" / "ko" / "s1.srt"
            srt_path.parent.mkdir(parents=True)
            srt_path.write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n완성된 자막\n",
                encoding="utf-8",
            )
            client = TestClient(app, client=("127.0.0.1", 50000))
            response = client.post(
                "/api/recording/abort",
                json={"session_id": "s1", "discard": True},
            )
            self.assertEqual(response.status_code, 409)
            self.assertIn("s1", recording.get_sessions())
            self.assertTrue(srt_path.exists())


class AbortDuringFinalizeTests(unittest.TestCase):
    def test_rejected_abort_keeps_turbo_key_for_running_finalize(self) -> None:
        sessions = {"s1": {"status": "finalizing", "updated_at": "2026-09-24T00:00:00+00:00"}}
        with _TempStore(sessions):
            recording.set_session_runtime_secret("s1", "gemini_api_key", "secret-key")
            recording._acquire_session_operation("s1", "녹음 완료 처리")
            try:
                client = TestClient(app, client=("127.0.0.1", 50000))
                response = client.post("/api/recording/abort", json={"session_id": "s1"})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    recording.pop_session_runtime_secret("s1", "gemini_api_key"), "secret-key"
                )
            finally:
                recording._release_session_operation("s1")
                recording.clear_session_runtime_secrets("s1")


class IncompleteRetentionTests(unittest.TestCase):
    def test_expired_incomplete_sessions_and_orphan_wavs_are_removed(self) -> None:
        old = "2026-09-01T00:00:00+00:00"
        recent = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        sessions = {
            "old": {"status": "incomplete", "filename": "old.wav", "updated_at": old},
            "fresh": {"status": "incomplete", "filename": "fresh.wav", "updated_at": recent},
            "retried": {"status": "stt_processing", "filename": "retried.wav", "updated_at": old},
        }
        with _TempStore(sessions) as store:
            incomplete_dir = store.root / "recordings" / "incomplete"
            incomplete_dir.mkdir(parents=True)
            stale = time.time() - 10 * 86400
            for name in ("old.wav", "fresh.wav", "retried.wav", "orphan.wav"):
                path = incomplete_dir / name
                path.write_bytes(b"x")
                os.utime(path, (stale, stale))

            deleted = _delete_expired_incomplete_recordings(3)

            self.assertEqual(deleted, 2)
            self.assertEqual(
                sorted(path.name for path in incomplete_dir.iterdir()),
                ["fresh.wav", "retried.wav"],
            )
            self.assertEqual(set(store.disk_sessions()), {"fresh", "retried"})

    def test_zero_retention_keeps_everything(self) -> None:
        self.assertEqual(_delete_expired_incomplete_recordings(0), 0)


class RecordingDiagnosticsTests(unittest.TestCase):
    def test_reference_cc_failure_is_saved_alongside_watchdog(self) -> None:
        session_id = "diagnostic-session"
        path = f"/api/recording/{session_id}/runtime-state"
        client = TestClient(app, client=("127.0.0.1", 50000))
        with _TempStore({session_id: {"status": "recording"}}) as store:
            response = client.patch(path, json={"reference_cc_failure": "download_failed"})
            self.assertEqual(response.status_code, 200)
            watchdog = {"decision": "keep_recording"}
            response = client.patch(path, json={"silence_watchdog": watchdog})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(store.disk_sessions()[session_id]["recording_runtime_state"], {
                "reference_cc_failure": "download_failed",
                "silence_watchdog": watchdog,
            })


class AudioSyncTests(unittest.TestCase):
    def test_only_provides_limited_volume_samples_for_original_timeline(self) -> None:
        sessions = {"s1": {"status": "done"}, "s2": {"status": "done", "cc_hybrid_merged": {"anchor_count": 7}}}
        with _TempStore(sessions) as store:
            root = store.root / "recordings" / "complete"
            root.mkdir(parents=True)
            with wave.open(str(root / "s1.wav"), "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", ""))
                output.writeframes(b"\x00\x00" * 16000 * 10 + b"\x00\x40" * 16000 * 120)
            client = TestClient(app, client=("127.0.0.1", 50000))
            url = "/api/recording/s1/sync-levels"
            response = client.get(url, params={"position": 50})
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(set(data), {"start", "levels"})
            self.assertEqual(data["start"], 5)
            self.assertEqual(len(data["levels"]), 5000)
            self.assertEqual(data["levels"][249:251], [-80, -6])
            self.assertEqual(client.get(url, params={"position": -1}).status_code, 422)
            self.assertEqual(client.get(url.replace("s1", "s2"), params={"position": 1}).status_code, 409)
            (root / "s1.wav").unlink()
            self.assertEqual(client.get(url, params={"position": 0}).status_code, 404)


class ExtensionManualStopContractTests(unittest.TestCase):
    def test_manual_stop_requires_matching_confirmation_for_discard(self) -> None:
        background = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
        popup = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")

        self.assertIn("const MANUAL_STOP_COMPLETE_RATIO = 0.985;", background)
        self.assertIn("const plan = await planManualStop(sessionId, tabId);", background)
        self.assertIn('discard: plan.action === "discard"', background)
        self.assertIn('action: plan.action', popup)
        self.assertIn('sessionId: plan.sessionId', popup)
        self.assertIn('되돌릴 수 없습니다', popup)
        self.assertIn('case "GET_MANUAL_STOP_PLAN":', background)
        self.assertIn('type: "GET_MANUAL_STOP_PLAN"', popup)
        self.assertIn("_manualStopConfirmMessage(plan, elapsedLabel)", popup)


if __name__ == "__main__":
    unittest.main()
