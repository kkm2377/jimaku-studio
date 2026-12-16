from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from unittest import IsolatedAsyncioTestCase, TestCase

from app.routers import recording
from app.routers.recording import (
    _is_transient_pipeline_error,
    _run_pipeline_safe,
    get_sessions,
)
from app.services.cloud_storage import (
    _drive_api_call,
    _drive_service_local,
    _reset_service,
)
from app.services.pipeline import SubtitleQualityError
from app.services.translation.base import RecoverableTranslationError


class TestTransientErrorClassification(TestCase):
    def test_broken_pipe_is_transient(self):
        self.assertTrue(_is_transient_pipeline_error(BrokenPipeError("[Errno 32] Broken pipe")))
        self.assertTrue(_is_transient_pipeline_error(OSError(32, "Broken pipe")))
        self.assertTrue(_is_transient_pipeline_error(RuntimeError("Subprocess failed: Broken pipe")))

    def test_connection_and_timeout_errors_are_transient(self):
        self.assertTrue(_is_transient_pipeline_error(ConnectionResetError("Connection reset by peer")))
        self.assertTrue(_is_transient_pipeline_error(ConnectionRefusedError("Connection refused")))
        self.assertTrue(_is_transient_pipeline_error(TimeoutError("Operation timed out")))
        self.assertTrue(_is_transient_pipeline_error(asyncio.TimeoutError()))
        self.assertTrue(_is_transient_pipeline_error(OSError(54, "Connection reset by peer")))
        self.assertTrue(_is_transient_pipeline_error(OSError(60, "Operation timed out")))
        self.assertTrue(
            _is_transient_pipeline_error(
                RecoverableTranslationError("번역 체크포인트에서 재시도")
            )
        )

    def test_unrecoverable_errors_are_not_transient(self):
        self.assertFalse(_is_transient_pipeline_error(FileNotFoundError("audio.wav not found")))
        self.assertFalse(_is_transient_pipeline_error(SubtitleQualityError("Quality score too low")))
        self.assertFalse(_is_transient_pipeline_error(PermissionError("Access denied")))
        self.assertFalse(_is_transient_pipeline_error(KeyError("missing_key")))
        self.assertFalse(_is_transient_pipeline_error(ValueError("Invalid argument")))


class TestPipelineAutoRetry(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store_patchers = [
            patch.object(recording, "_sessions_file", Path(self.temp_dir.name) / "sessions.json"),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_last_loaded_mtime_ns", None),
            patch.object(recording, "_last_loaded_size", None),
            patch.object(recording, "_disk_sessions_cache", {}),
        ]
        for patcher in self.store_patchers:
            patcher.start()
        self.session_id = "test_resilience_session"
        sessions = get_sessions()
        sessions[self.session_id] = {
            "title": "테스트 방송",
            "status": "waiting_stt",
            "chunk_count": 10,
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def asyncTearDown(self):
        sessions = get_sessions()
        sessions.pop(self.session_id, None)
        for patcher in reversed(self.store_patchers):
            patcher.stop()
        self.temp_dir.cleanup()

    @patch("app.services.pipeline.run_full_pipeline")
    async def test_transient_error_retries_and_succeeds(self, mock_run_pipeline):
        # 1차 시도: BrokenPipeError, 2차 시도: 성공
        mock_run_pipeline.side_effect = [
            BrokenPipeError("[Errno 32] Broken pipe"),
            Path("subtitles/ja/test_resilience_session.srt"),
        ]

        await _run_pipeline_safe(
            self.session_id,
            Path("dummy.wav"),
            max_retries=3,
            initial_backoff_seconds=0.01,
        )

        self.assertEqual(mock_run_pipeline.call_count, 2)
        sessions = get_sessions()
        self.assertEqual(sessions[self.session_id]["status"], "done")

    @patch("app.services.pipeline.run_full_pipeline")
    async def test_non_transient_error_aborts_immediately(self, mock_run_pipeline):
        mock_run_pipeline.side_effect = SubtitleQualityError("자막 품질 기준 미달")

        await _run_pipeline_safe(
            self.session_id,
            Path("dummy.wav"),
            max_retries=3,
            initial_backoff_seconds=0.01,
        )

        # 재시도 없이 1회만에 즉시 종료
        self.assertEqual(mock_run_pipeline.call_count, 1)
        sessions = get_sessions()
        self.assertEqual(sessions[self.session_id]["status"], "error")
        self.assertIn("자막 품질 기준 미달", sessions[self.session_id]["detail"])

    @patch("app.services.pipeline.run_full_pipeline")
    async def test_max_retries_exceeded_sets_error_status(self, mock_run_pipeline):
        mock_run_pipeline.side_effect = BrokenPipeError("[Errno 32] Broken pipe")

        await _run_pipeline_safe(
            self.session_id,
            Path("dummy.wav"),
            max_retries=2,
            initial_backoff_seconds=0.01,
        )

        # 초기 1회 + 재시도 2회 = 총 3회 호출
        self.assertEqual(mock_run_pipeline.call_count, 3)
        sessions = get_sessions()
        self.assertEqual(sessions[self.session_id]["status"], "error")
        self.assertIn("Broken pipe", sessions[self.session_id]["detail"])


class TestGoogleDriveAutoReconnect(TestCase):
    def setUp(self):
        _reset_service()

    def tearDown(self):
        _reset_service()

    def test_reset_service_clears_cache(self):
        _drive_service_local.service = "mock_service"
        _reset_service()
        self.assertFalse(hasattr(_drive_service_local, "service"))

    @patch("app.services.cloud_storage._get_service")
    def test_drive_api_call_reconnects_on_broken_pipe(self, mock_get_service):
        mock_service_1 = MagicMock()
        mock_service_2 = MagicMock()
        mock_get_service.side_effect = [mock_service_1, mock_service_2]

        call_counts = {"count": 0}

        def mock_action(svc):
            call_counts["count"] += 1
            if call_counts["count"] == 1:
                raise BrokenPipeError("[Errno 32] Broken pipe")
            return {"status": "ok", "service": svc}

        result = _drive_api_call(mock_action)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(call_counts["count"], 2)
        self.assertEqual(mock_get_service.call_count, 2)


class TestRecordingRetryEndpoint(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.routers.recording import retry_recording_pipeline
        from app.models.schemas import RecordingRetryRequest
        self.retry_endpoint = retry_recording_pipeline
        self.RetryRequest = RecordingRetryRequest
        self.session_id = "test_retry_endpoint_session"
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store_patchers = [
            patch.object(recording, "_sessions_file", Path(self.temp_dir.name) / "sessions.json"),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_last_loaded_mtime_ns", None),
            patch.object(recording, "_last_loaded_size", None),
            patch.object(recording, "_disk_sessions_cache", {}),
        ]
        for patcher in self.store_patchers:
            patcher.start()

        sessions = get_sessions()
        sessions[self.session_id] = {
            "title": "테스트 재시작 세션",
            "status": "error",
            "chunk_count": 10,
            "filename": f"{self.session_id}.wav",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def asyncTearDown(self):
        sessions = get_sessions()
        sessions.pop(self.session_id, None)
        for patcher in reversed(self.store_patchers):
            patcher.stop()
        self.temp_dir.cleanup()

    async def test_retry_nonexistent_session_raises_404(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            await self.retry_endpoint(self.RetryRequest(session_id="nonexistent_sid"))
        self.assertEqual(cm.exception.status_code, 404)

    async def test_retry_rejects_completed_session(self):
        from fastapi import HTTPException

        get_sessions()[self.session_id]["status"] = "done"
        with self.assertRaises(HTTPException) as cm:
            await self.retry_endpoint(self.RetryRequest(session_id=self.session_id))

        self.assertEqual(cm.exception.status_code, 409)

    @patch("app.routers.recording.settings")
    async def test_retry_missing_audio_raises_400(self, mock_settings):
        from fastapi import HTTPException
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            mock_settings.recordings_complete_dir = tmppath / "complete"
            mock_settings.recordings_incomplete_dir = tmppath / "incomplete"
            mock_settings.data_dir = tmppath

            with self.assertRaises(HTTPException) as cm:
                await self.retry_endpoint(self.RetryRequest(session_id=self.session_id))
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("오디오 파일", cm.exception.detail)

    @patch("app.routers.recording._run_pipeline_safe")
    @patch("app.routers.recording.settings")
    async def test_retry_valid_session_triggers_pipeline(self, mock_settings, mock_run_safe):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            complete_dir = tmppath / "recordings" / "complete"
            complete_dir.mkdir(parents=True, exist_ok=True)
            mock_settings.recordings_complete_dir = complete_dir
            mock_settings.recordings_incomplete_dir = tmppath / "recordings" / "incomplete"
            mock_settings.data_dir = tmppath

            # 가짜 오디오 파일 생성
            audio_file = complete_dir / f"{self.session_id}.wav"
            audio_file.write_bytes(b"dummy wav data")

            res = await self.retry_endpoint(self.RetryRequest(session_id=self.session_id))
            self.assertTrue(res.ok)
            self.assertEqual(res.session_id, self.session_id)
            self.assertIn("STT 음성 인식", res.resume_stage)

            sessions = get_sessions()
            self.assertEqual(sessions[self.session_id]["status"], "waiting_stt")
