"""2.0.5 감사에서 찾은 API 계층 결함의 회귀 테스트."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.models.schemas import ConfigUpdateRequest
from app.routers import recording, subtitles, video
from app.utils.urls import normalize_media_url

from .test_incomplete_recording_policy import _TempStore

LOCAL = ("127.0.0.1", 50000)
OLD = "2026-09-24T00:00:00+00:00"


def _client() -> TestClient:
    return TestClient(app, client=LOCAL)


def _make_chunks(store: _TempStore, session_id: str, indexes: list[int]):
    chunk_dir = store.root / "recordings" / "chunks" / session_id
    chunk_dir.mkdir(parents=True, exist_ok=True)
    for index in indexes:
        (chunk_dir / f"chunk_{index:06d}.webm").write_bytes(b"x" * 100)
    return chunk_dir


class FinalizeFailureTests(unittest.TestCase):
    def test_finalize_failure_keeps_chunks_and_abort_can_preserve_them(self) -> None:
        sessions = {"s1": {"status": "recording", "chunk_count": 2, "updated_at": OLD}}
        with _TempStore(sessions) as store:
            chunk_dir = _make_chunks(store, "s1", [0, 1])
            failing = AsyncMock(side_effect=RuntimeError("ffmpeg 실패 /Users/secret/path"))
            with patch.object(recording, "merge_webm_chunks", failing):
                client = _client()
                response = client.post("/api/recording/finalize", json={"session_id": "s1"})
                self.assertEqual(response.status_code, 500)
                self.assertNotIn("/Users/secret", response.text)
                self.assertNotEqual(store.disk_sessions()["s1"]["status"], "error")

                abort = client.post("/api/recording/abort", json={"session_id": "s1"})
                self.assertEqual(abort.status_code, 200)
                self.assertNotIn("/Users/secret", abort.text)
            self.assertTrue(list(chunk_dir.glob("chunk_*.webm")))
            self.assertEqual(store.disk_sessions()["s1"]["status"], "incomplete")

    def test_finalize_failure_preserves_audio_in_incomplete_folder(self) -> None:
        sessions = {"s1": {"status": "recording", "chunk_count": 2, "updated_at": OLD}}
        with _TempStore(sessions) as store:
            chunk_dir = _make_chunks(store, "s1", [0, 1])
            calls = {"count": 0}

            async def flaky_merge(_session_dir, output_path):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise RuntimeError("디스크 오류")
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"wav")

            with (
                patch.object(recording, "merge_webm_chunks", flaky_merge),
                patch.object(recording, "get_audio_duration", AsyncMock(return_value=60.0)),
            ):
                response = _client().post("/api/recording/finalize", json={"session_id": "s1"})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(store.disk_sessions()["s1"]["status"], "incomplete")
            self.assertTrue((store.root / "recordings" / "incomplete" / "s1.wav").exists())
            self.assertFalse(chunk_dir.exists())

    def test_second_finalize_does_not_overwrite_first_reason(self) -> None:
        sessions = {
            "s1": {
                "status": "finalizing",
                "finalize_reason": "manual_stop",
                "updated_at": OLD,
            }
        }
        with _TempStore(sessions) as store:
            _make_chunks(store, "s1", [0])
            recording._acquire_session_operation("s1", "녹음 완료 처리")
            try:
                response = _client().post(
                    "/api/recording/finalize",
                    json={"session_id": "s1", "finalize_reason": "silence"},
                )
            finally:
                recording._release_session_operation("s1")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(recording.get_sessions()["s1"]["finalize_reason"], "manual_stop")
            self.assertEqual(store.disk_sessions()["s1"]["finalize_reason"], "manual_stop")

    def test_tab_close_and_episode_change_do_not_publish_partial_audio(self) -> None:
        for reason, recorded, expected in [
            ("tab_closed", 1809, "incomplete"),
            ("episode_changed", 1900, "incomplete"),
            ("video_end", 5900, "ready"),
        ]:
            with self.subTest(reason=reason), _TempStore({"s1": {"status": "recording", "chunk_count": 2}}) as store:
                _make_chunks(store, "s1", [0, 1])
                client = _client()
                anchor = client.post("/api/recording/sync-anchor", json={
                    "session_id": "s1", "video_start_time_seconds": 8.0,
                    "subtitle_sync_offset_seconds": -8.0, "video_duration_seconds": 6000,
                })
                self.assertEqual(anchor.status_code, 200)

                async def merge(_session_dir, output_path):
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"wav")

                with (
                    patch.object(recording, "merge_webm_chunks", merge),
                    patch.object(recording, "get_audio_duration", AsyncMock(return_value=recorded)),
                    patch.object(recording.settings, "auto_pipeline_enabled", False),
                ):
                    result = client.post("/api/recording/finalize", json={"session_id": "s1", "finalize_reason": reason})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(store.disk_sessions()["s1"]["status"], expected)
                folder = "incomplete" if expected == "incomplete" else "complete"
                self.assertTrue((store.root / "recordings" / folder / "s1.wav").exists())

    def test_finalize_records_missing_chunk_indexes(self) -> None:
        sessions = {"s1": {"status": "recording", "chunk_count": 4, "updated_at": OLD}}
        with _TempStore(sessions) as store:
            _make_chunks(store, "s1", [0, 1, 3])

            async def merge(_session_dir, output_path):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"wav")

            with (
                patch.object(recording, "merge_webm_chunks", merge),
                patch.object(recording, "get_audio_duration", AsyncMock(return_value=120.0)),
                patch.object(recording.settings, "auto_pipeline_enabled", False),
            ):
                response = _client().post("/api/recording/finalize", json={"session_id": "s1"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(store.disk_sessions()["s1"]["missing_chunks"], [2])
            self.assertEqual(store.disk_sessions()["s1"]["status"], "incomplete")


class AbortFinishedRecordingTests(unittest.TestCase):
    def _abort_ready(self, discard: bool) -> None:
        sessions = {
            "s1": {
                "status": "ready",
                "filename": "s1.wav",
                "updated_at": OLD,
            }
        }
        with _TempStore(sessions) as store:
            wav = store.root / "recordings" / "complete" / "s1.wav"
            wav.parent.mkdir(parents=True)
            wav.write_bytes(b"wav")
            response = _client().post(
                "/api/recording/abort", json={"session_id": "s1", "discard": discard}
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(store.disk_sessions()["s1"]["status"], "ready")
            self.assertTrue(wav.exists())
            self.assertIn("s1", recording.get_sessions())

    def test_abort_does_not_downgrade_ready_recording(self) -> None:
        self._abort_ready(discard=False)

    def test_discard_abort_does_not_orphan_ready_recording(self) -> None:
        self._abort_ready(discard=True)


class StalledRecordingTests(unittest.TestCase):
    @staticmethod
    def _iso(seconds_ago: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()

    def _run(self, sessions, *, process_started_ago: float, chunk_age: float | None):
        with _TempStore(sessions) as store:
            chunk_dir = _make_chunks(store, "s1", [0, 1])
            if chunk_age is not None:
                stamp = time.time() - chunk_age
                for path in chunk_dir.glob("chunk_*.webm"):
                    os.utime(path, (stamp, stamp))

            async def merge(_session_dir, output_path):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"wav")

            with (
                patch.object(recording, "_PROCESS_STARTED_AT", time.time() - process_started_ago),
                patch.object(recording, "merge_webm_chunks", merge),
                patch.object(recording, "get_audio_duration", AsyncMock(return_value=60.0)),
            ):
                recovered = asyncio.run(recording.recover_stalled_recordings())
            info = dict(store.disk_sessions()["s1"])
            info["_wav_exists"] = (store.root / "recordings" / "incomplete" / "s1.wav").exists()
            info["_chunks_left"] = len(list(chunk_dir.glob("chunk_*.webm")))
            return recovered, info

    def test_long_silent_recording_becomes_incomplete(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 2,
                "last_chunk_at": self._iso(7200),
                "updated_at": self._iso(7200),
            }
        }
        recovered, info = self._run(sessions, process_started_ago=86400, chunk_age=7200)
        self.assertEqual(recovered, ["s1"])
        self.assertEqual(info["status"], "incomplete")
        self.assertTrue(info["_wav_exists"])

    def test_stalled_finalizing_session_is_also_recovered(self) -> None:
        sessions = {
            "s1": {
                "status": "finalizing",
                "chunk_count": 2,
                "last_chunk_at": self._iso(7200),
                "updated_at": self._iso(7200),
            }
        }
        recovered, info = self._run(sessions, process_started_ago=86400, chunk_age=7200)
        self.assertEqual(recovered, ["s1"])
        self.assertEqual(info["status"], "incomplete")

    def test_recent_chunk_keeps_recording(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 2,
                "last_chunk_at": self._iso(20),
                "updated_at": self._iso(20),
            }
        }
        recovered, info = self._run(sessions, process_started_ago=86400, chunk_age=20)
        self.assertEqual(recovered, [])
        self.assertEqual(info["status"], "recording")
        self.assertEqual(info["_chunks_left"], 2)

    def test_just_restarted_server_waits_before_judging(self) -> None:
        sessions = {
            "s1": {
                "status": "recording",
                "chunk_count": 2,
                "last_chunk_at": self._iso(7200),
                "updated_at": self._iso(7200),
            }
        }
        recovered, info = self._run(sessions, process_started_ago=5, chunk_age=7200)
        self.assertEqual(recovered, [])
        self.assertEqual(info["status"], "recording")

    def test_session_with_running_operation_is_skipped(self) -> None:
        sessions = {
            "s1": {
                "status": "finalizing",
                "chunk_count": 2,
                "last_chunk_at": self._iso(7200),
                "updated_at": self._iso(7200),
            }
        }
        recording._acquire_session_operation("s1", "녹음 완료 처리")
        try:
            recovered, info = self._run(sessions, process_started_ago=86400, chunk_age=7200)
        finally:
            recording._release_session_operation("s1")
        self.assertEqual(recovered, [])
        self.assertEqual(info["status"], "finalizing")

    def test_chunk_upload_records_last_chunk_time(self) -> None:
        sessions = {"s1": {"status": "recording", "chunk_count": 0, "updated_at": OLD}}
        with _TempStore(sessions) as store:
            _make_chunks(store, "s1", [])
            response = _client().post(
                "/api/recording/chunk",
                data={"session_id": "s1", "chunk_index": "0"},
                files={"audio": ("chunk.webm", b"abc", "audio/webm")},
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn("last_chunk_at", store.disk_sessions()["s1"])


class TitleAndSessionStoreTests(unittest.TestCase):
    def test_non_string_title_is_rejected_and_store_keeps_working(self) -> None:
        sessions = {"s1": {"status": "recording", "title": "원래", "updated_at": OLD}}
        with _TempStore(sessions) as store:
            client = _client()
            response = client.patch("/api/recording/s1/title", json={"title": ["a"]})
            self.assertEqual(response.status_code, 422)
            recording._save_sessions()
            self.assertEqual(store.disk_sessions()["s1"]["title"], "원래")

            ok = client.patch("/api/recording/s1/title", json={"title": "새 제목"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(store.disk_sessions()["s1"]["title"], "새 제목")

    def test_one_bad_session_does_not_block_saving_others(self) -> None:
        sessions = {
            "bad": {"status": "recording", "title": ["x"], "updated_at": OLD},
            "good": {"status": "recording", "title": "정상", "updated_at": OLD},
        }
        with _TempStore(sessions) as store:
            recording._save_sessions()
            self.assertIn("good", store.disk_sessions())

    def test_corrupt_sessions_file_is_kept_aside_and_recording_can_start(self) -> None:
        with _TempStore({}) as store:
            store.sessions_file.write_text("{not-json", encoding="utf-8")
            with (
                patch.object(recording, "_disk_sessions_cache", {}),
                patch.object(recording, "_last_loaded_size", None),
            ):
                response = _client().post("/api/recording/start", json={"title": "방송"})
            self.assertEqual(response.status_code, 200)
            kept = list(store.root.glob("sessions.json.corrupt-*"))
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0].read_text(encoding="utf-8"), "{not-json")
            self.assertIn(response.json()["session_id"], store.disk_sessions())

    def test_start_rolls_back_when_store_cannot_be_saved(self) -> None:
        with _TempStore({}) as store:
            failing = MagicMock(side_effect=recording.SessionStoreReadError("읽기 실패"))
            with patch.object(recording, "_save_sessions", failing):
                response = _client().post("/api/recording/start", json={"title": "방송"})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(recording.get_sessions(), {})
            chunks_dir = store.root / "recordings" / "chunks"
            self.assertFalse(chunks_dir.exists() and any(chunks_dir.iterdir()))

    def test_write_syncs_file_to_disk(self) -> None:
        sessions = {"s1": {"status": "recording", "updated_at": OLD}}
        with _TempStore(sessions):
            with patch.object(recording.os, "fsync") as fsync:
                recording._save_sessions()
            fsync.assert_called()


class ByUrlSnapshotTests(unittest.TestCase):
    def test_by_url_does_not_iterate_the_live_dictionary(self) -> None:
        class _Hostile(dict):
            def items(self):  # 순회 중 변경을 흉내냅니다.
                raise RuntimeError("dictionary changed size during iteration")

        live = _Hostile({"s1": {"url": "https://example.com/a", "status": "done"}})
        with patch.object(recording, "_sessions", live):
            response = _client().get(
                "/api/subtitles/by-url", params={"url": "https://example.com/a", "language": "ja"}
            )
        self.assertEqual(response.status_code, 404)


class RetryWithoutSpeechTests(unittest.TestCase):
    def _retry(self, *, with_ko_srt: bool):
        sessions = {
            "s1": {
                "status": "error",
                "filename": "s1.wav",
                "pipeline_config": {"src_lang": "ko"},
                "updated_at": OLD,
            }
        }
        with _TempStore(sessions) as store:
            wav = store.root / "recordings" / "complete" / "s1.wav"
            wav.parent.mkdir(parents=True)
            wav.write_bytes(b"wav")
            if with_ko_srt:
                srt = store.root / "subtitles" / "ko" / "s1.srt"
                srt.parent.mkdir(parents=True)
                srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n안녕\n", encoding="utf-8")
            with (
                patch.object(recording.settings, "cloud_only", True),
                patch.object(recording.settings, "allow_gcp_free_trial_speech", False),
                patch.object(recording, "list_background_jobs", return_value=[]),
                patch.object(recording, "_run_pipeline_safe", AsyncMock()),
            ):
                return _client().post("/api/recording/retry", json={"session_id": "s1"})

    def test_translation_only_retry_runs_even_when_speech_is_disabled(self) -> None:
        response = self._retry(with_ko_srt=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("번역", response.json()["resume_stage"])

    def test_retry_that_needs_speech_is_still_refused(self) -> None:
        response = self._retry(with_ko_srt=False)
        self.assertEqual(response.status_code, 409)


class _ConfigSandbox(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = __import__("pathlib").Path(self._tmp.name) / "runtime_config.json"
        self.settings = config.Settings(_env_file=None, ai_enabled=False)
        for target, name, value in (
            (config, "settings", self.settings),
            (subtitles, "settings", self.settings),
            (config, "_RUNTIME_CONFIG_PATH", self.path),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class ConfigValidationTests(_ConfigSandbox):
    def test_out_of_range_values_are_rejected_and_nothing_is_saved(self) -> None:
        bad_payloads = [
            {"audio_chunk_minutes": 0},
            {"audio_chunk_minutes": -5},
            {"translation_batch_size": 0},
            {"translation_batch_size": -3},
            {"review_batch_size": 0},
            {"stt_max_workers": 0},
            {"min_auto_pipeline_seconds": -1},
            {"vad_threshold": 5},
            {"demucs_chunk_minutes": 0},
            {"demucs_timeout_seconds": 0},
            {"gcp_speech_min_days_remaining": -1},
            {"gcp_speech_min_credit_percent": 120},
            {"stt_gap_rescue_max_gaps": -1},
            {"stt_engine": "bogus"},
            {"whisper_model_size": "../etc/passwd"},
            {"demucs_device": "gpu"},
        ]
        client = _client()
        before = self.settings.model_dump()
        for payload in bad_payloads:
            response = client.put("/api/config", json=payload)
            self.assertEqual(response.status_code, 422, msg=str(payload))
        self.assertFalse(self.path.exists())
        self.assertEqual(self.settings.model_dump(), before)

    def test_values_sent_by_the_popup_are_accepted(self) -> None:
        client = _client()
        for payload in (
            {"vad_enabled": True},
            {"demucs_enabled": False},
            {"stt_gap_rescue_enabled": True},
            {"gcp_speech_min_credit_percent": 15},
            {"gcp_speech_min_credit_percent": 50},
            {"stt_engine": "mlx"},
            {"translation_engine": "google_cloud_nmt", "review_enabled": False},
            {"gdrive_enabled": False, "gdrive_folder_id": ""},
        ):
            with patch.object(config, "save_gdrive_config"):
                response = client.put("/api/config", json=payload)
            self.assertEqual(response.status_code, 200, msg=f"{payload}: {response.text}")

    def test_schema_limits_follow_the_shared_table(self) -> None:
        for name, (low, high) in config.RUNTIME_NUMERIC_LIMITS.items():
            if name == "api_batch_concurrency":
                continue
            ConfigUpdateRequest(**{name: low})
            ConfigUpdateRequest(**{name: high})
            with self.assertRaises(ValueError, msg=name):
                ConfigUpdateRequest(**{name: high + 1})

    def test_saved_out_of_range_values_fall_back_when_loaded(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "audio_chunk_minutes": 0,
                    "translation_batch_size": 0,
                    "stt_engine": "bogus",
                    "vad_threshold": 0.5,
                    "demucs_chunk_minutes": True,
                }
            ),
            encoding="utf-8",
        )
        config._load_runtime_config()
        self.assertEqual(self.settings.audio_chunk_minutes, 10)
        self.assertEqual(self.settings.translation_batch_size, 50)
        self.assertEqual(self.settings.stt_engine, "mlx")
        self.assertEqual(self.settings.demucs_chunk_minutes, 6)
        self.assertEqual(self.settings.vad_threshold, 0.5)
        rewritten = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["audio_chunk_minutes"], 10)

    def test_corrupt_runtime_file_does_not_block_later_changes(self) -> None:
        self.path.write_text("{broken", encoding="utf-8")
        response = _client().put("/api/config", json={"vad_enabled": True})
        self.assertEqual(response.status_code, 200)
        kept = list(self.path.parent.glob("runtime_config.json.corrupt-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(encoding="utf-8"), "{broken")
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["vad_enabled"])


class UrlNormalizationTests(unittest.TestCase):
    def test_trivial_variants_share_one_key(self) -> None:
        groups = [
            [
                "https://example.com/watch/1",
                "https://example.com/watch/1/",
                "https://example.com:443/watch/1",
                "http://example.com/watch/1",
                "https://www.example.com/watch/1?x=1#t",
            ],
            [
                "https://www.amazon.co.jp/gp/video/detail/B0ABC/ref=atv_hm_1",
                "https://www.amazon.co.jp/gp/video/detail/B0ABC/ref=atv_dp_2?x=1",
                "https://www.amazon.co.jp/gp/video/detail/B0ABC",
            ],
        ]
        for group in groups:
            keys = {normalize_media_url(url) for url in group}
            self.assertEqual(len(keys), 1, msg=str(sorted(keys)))

    def test_hosts_are_not_rewritten_in_the_middle(self) -> None:
        self.assertEqual(
            normalize_media_url("https://awww.example.com/a"), "https://awww.example.com/a"
        )

    def test_lookalike_host_is_not_youtube(self) -> None:
        self.assertNotEqual(
            normalize_media_url("https://notyoutube.com/watch?v=abc"), "youtube:abc"
        )
        self.assertEqual(normalize_media_url("https://m.youtube.com/watch?v=abc"), "youtube:abc")

    def test_different_pages_stay_different(self) -> None:
        self.assertNotEqual(
            normalize_media_url("https://example.com/watch/1"),
            normalize_media_url("https://example.com/watch/2"),
        )
        self.assertNotEqual(
            normalize_media_url("https://example.com:8080/watch/1"),
            normalize_media_url("https://example.com/watch/1"),
        )


class VideoRouteGuardTests(unittest.TestCase):
    def test_locate_is_refused_for_remote_clients(self) -> None:
        located = {"found": True, "path": "/Users/me/video.mp4"}
        with patch.object(video, "locate_local_video", return_value=located):
            remote = TestClient(app, client=("192.168.0.77", 50000)).get(
                "/api/video/locate", params={"filename": "video.mp4"}
            )
            local = _client().get("/api/video/locate", params={"filename": "video.mp4"})
        self.assertEqual(remote.status_code, 403)
        self.assertNotIn("/Users/me", remote.text)
        self.assertEqual(local.status_code, 200)
        self.assertTrue(local.json()["found"])

    def test_oversized_upload_is_rejected_before_the_body_is_handled(self) -> None:
        entered = MagicMock()
        with (
            patch.object(video, "_VIDEO_UPLOAD_MAX_BYTES", 10),
            patch.object(video, "_validate_video_request_inputs", entered),
        ):
            response = _client().post(
                "/api/video/upload",
                files={"file": ("big.mp4", b"x" * (2 * 1024 * 1024), "video/mp4")},
            )
        self.assertEqual(response.status_code, 413)
        entered.assert_not_called()


class StartupRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_failure_does_not_stop_the_server_from_starting(self) -> None:
        from app import main

        with (
            patch.object(main.settings, "cloud_only", False),
            patch.object(main.settings, "ai_enabled", True),
            patch.object(main.watcher_service, "start"),
            patch("app.services.discovery.publish_async", AsyncMock()),
            patch(
                "app.services.pipeline.recover_interrupted_pipelines",
                AsyncMock(side_effect=RuntimeError("세션 값 이상")),
            ),
            patch(
                "app.services.subtitle_conversion_jobs.recover_subtitle_conversion_jobs",
                side_effect=RuntimeError("변환 작업 이상"),
            ),
            patch.object(main, "_gdrive_sync_loop", AsyncMock()),
            patch.object(main, "_maintenance_loop", AsyncMock()),
            patch.object(main, "_stalled_recording_loop", AsyncMock()),
            patch("app.utils.srt_metadata.migrate_legacy_srt_metadata", return_value=0),
            patch.object(type(main.settings), "ensure_dirs"),
        ):
            try:
                await main.startup_event()
            finally:
                for task in (main._gdrive_sync_task, main._maintenance_task, main._stalled_task):
                    if task is not None:
                        task.cancel()


if __name__ == "__main__":
    unittest.main()
