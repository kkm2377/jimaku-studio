"""2.0.5 감사 인계 항목 회귀 테스트.

실제 클라우드 API, 실제 backend/data, 개발 장비 .env 에 기대지 않습니다.
"""

from __future__ import annotations

import contextlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import srt
from datetime import timedelta
from fastapi.testclient import TestClient

from app.config import settings
from app.routers import recording
from app.services import gcp_lifecycle, pipeline
from app.services.pipeline_stages import stt_stage
from app.services.translation.base import RecoverableTranslationError


def _write_srt(path: Path, text: str = "안녕하세요") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sub = srt.Subtitle(index=1, start=timedelta(seconds=0), end=timedelta(seconds=1), content=text)
    path.write_text(srt.compose([sub]), encoding="utf-8")


# ─── B. routers/recording.py ───


class _SessionStoreMixin:
    def _patch_store(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patchers = [
            patch.object(recording, "_sessions_file", Path(self._tmp.name) / "sessions.json"),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_last_loaded_mtime_ns", None),
            patch.object(recording, "_last_loaded_size", None),
            patch.object(recording, "_disk_sessions_cache", {}),
        ]
        for patcher in self._patchers:
            patcher.start()

    def _unpatch_store(self) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._tmp.cleanup()


class RunPipelineSafeStatusTests(_SessionStoreMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._patch_store()
        recording.get_sessions()["sid"] = {
            "title": "t",
            "status": "waiting_translation",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def asyncTearDown(self) -> None:
        self._unpatch_store()

    async def test_translation_retry_keeps_waiting_translation(self) -> None:
        """번역 일시 오류를 재시도하는 동안 상태가 waiting_stt 로 되돌아가면 안 됩니다."""
        seen: list[str] = []
        pipeline_statuses: list[str] = []

        async def fake_sleep(_seconds):
            seen.append(recording.get_sessions()["sid"]["status"])

        with (
            patch.object(
                pipeline, "run_full_pipeline",
                AsyncMock(side_effect=[RecoverableTranslationError("일시 중단"), Path("x.srt")]),
            ),
            patch.object(
                pipeline, "set_session_status",
                side_effect=lambda _sid, status, detail="": pipeline_statuses.append(status),
            ),
            patch.object(recording.asyncio, "sleep", fake_sleep),
        ):
            await recording._run_pipeline_safe("sid", Path("a.wav"), initial_backoff_seconds=0.0)
        self.assertEqual(seen, ["waiting_translation"])
        self.assertEqual(pipeline_statuses, ["waiting_translation"])
        self.assertEqual(recording.get_sessions()["sid"]["status"], "done")

    async def test_other_transient_error_still_uses_waiting_stt(self) -> None:
        seen: list[str] = []

        async def fake_sleep(_seconds):
            seen.append(recording.get_sessions()["sid"]["status"])

        with (
            patch.object(
                pipeline, "run_full_pipeline",
                AsyncMock(side_effect=[BrokenPipeError("Broken pipe"), Path("x.srt")]),
            ),
            patch.object(pipeline, "set_session_status"),
            patch.object(recording.asyncio, "sleep", fake_sleep),
        ):
            await recording._run_pipeline_safe("sid", Path("a.wav"), initial_backoff_seconds=0.0)
        self.assertEqual(seen, ["waiting_stt"])


class TransientClassificationTests(unittest.TestCase):
    def test_credit_guard_error_is_not_transient_even_with_timeout_word(self) -> None:
        exc = stt_stage.GcpSpeechCreditGuardError("Cloud Speech 음성 인식을 멈췄습니다 (timeout 아님)")
        self.assertFalse(recording._is_transient_pipeline_error(exc))


class RetryEndpointCreditGuardTests(_SessionStoreMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._patch_store()
        recording.get_sessions()["sid"] = {
            "title": "가드 정지",
            "status": "error",
            "filename": "sid.wav",
            "auto_recovery_blocked": "credit_guard",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def asyncTearDown(self) -> None:
        self._unpatch_store()

    async def _retry(self, *, cloud_only: bool, allow_speech: bool):
        from app.models.schemas import RecordingRetryRequest

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            (root / "recordings" / "complete").mkdir(parents=True)
            (root / "recordings" / "complete" / "sid.wav").write_bytes(b"wav")
            stack.enter_context(patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
            ))
            stack.enter_context(patch.object(settings, "cloud_only", cloud_only))
            stack.enter_context(patch.object(settings, "allow_gcp_free_trial_speech", allow_speech))
            stack.enter_context(patch.object(settings, "ai_enabled", not cloud_only))
            stack.enter_context(patch.object(recording, "list_background_jobs", return_value=[]))
            stack.enter_context(patch.object(recording, "_run_pipeline_safe", AsyncMock()))
            return await recording.retry_recording_pipeline(RecordingRetryRequest(session_id="sid"))

    async def test_retry_is_not_blocked_by_credit_guard_flag(self) -> None:
        for cloud_only, allow in ((False, False), (True, True)):
            with self.subTest(cloud_only=cloud_only):
                recording.get_sessions()["sid"]["status"] = "error"
                response = await self._retry(cloud_only=cloud_only, allow_speech=allow)
                self.assertTrue(response.ok)
                self.assertIn("STT", response.resume_stage)
                await _drain_background_tasks()


async def _drain_background_tasks() -> None:
    import asyncio

    pending = list(recording._background_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class ListBackgroundJobsOffLoopTests(_SessionStoreMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._patch_store()

    async def asyncTearDown(self) -> None:
        self._unpatch_store()

    async def test_background_jobs_endpoint_runs_in_worker_thread(self) -> None:
        threads: list[int] = []

        def fake_list(*_args, **_kwargs):
            threads.append(threading.get_ident())
            return []

        with patch.object(recording, "list_background_jobs", fake_list):
            await recording.get_background_jobs()
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    async def test_retry_job_check_runs_in_worker_thread(self) -> None:
        from app.models.schemas import RecordingRetryRequest

        recording.get_sessions()["sid"] = {"title": "t", "status": "error", "filename": "sid.wav"}
        threads: list[int] = []

        def fake_list(*_args, **_kwargs):
            threads.append(threading.get_ident())
            return [{"session_id": "sid"}]  # 이미 실행 중이라 409 로 끝납니다.

        from fastapi import HTTPException

        with (
            patch.object(settings, "cloud_only", False),
            patch.object(settings, "ai_enabled", True),
            patch.object(recording, "list_background_jobs", fake_list),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await recording.retry_recording_pipeline(RecordingRetryRequest(session_id="sid"))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())


# ─── C. /api/config 크레딧 가드 ───


class ConfigGuardFieldTests(unittest.TestCase):
    def _config(self, *, cloud_only, ai_enabled, allow_speech, fallback=True, allowed=False) -> dict:
        from app.main import app

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(settings, "cloud_only", cloud_only))
            stack.enter_context(patch.object(settings, "ai_enabled", ai_enabled))
            stack.enter_context(patch.object(settings, "allow_gcp_free_trial_speech", allow_speech))
            stack.enter_context(patch.object(settings, "gcp_speech_auto_fallback_enabled", fallback))
            stack.enter_context(patch(
                "app.services.gcp_lifecycle.evaluate_gcp_speech_credit_guard",
                return_value=(allowed, "" if allowed else "GCP 잔여 크레딧(10.0%)이 안전선(15%) 이하"),
            ))
            client = TestClient(app, client=("127.0.0.1", 50000))
            response = client.get("/api/config")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_cloud_only_guard_is_active_and_stops(self) -> None:
        body = self._config(cloud_only=True, ai_enabled=False, allow_speech=True)
        self.assertTrue(body["gcp_speech_credit_guard_active"])
        self.assertEqual(body["gcp_speech_guard_action"], "stop")
        self.assertIn("안전선", body["gcp_speech_credit_guard_reason"])

    def test_local_capable_guard_switches_to_local(self) -> None:
        body = self._config(cloud_only=False, ai_enabled=True, allow_speech=False)
        self.assertTrue(body["gcp_speech_credit_guard_active"])
        self.assertEqual(body["gcp_speech_guard_action"], "switch_local")

    def test_no_local_engine_stops(self) -> None:
        body = self._config(cloud_only=False, ai_enabled=False, allow_speech=True)
        self.assertEqual(body["gcp_speech_guard_action"], "stop")

    def test_cloud_only_without_speech_permission_is_inactive(self) -> None:
        body = self._config(cloud_only=True, ai_enabled=False, allow_speech=False)
        self.assertFalse(body["gcp_speech_credit_guard_active"])

    def test_fallback_switch_off_is_inactive(self) -> None:
        body = self._config(cloud_only=True, ai_enabled=False, allow_speech=True, fallback=False)
        self.assertFalse(body["gcp_speech_credit_guard_active"])

    def test_translation_batch_size_cannot_be_zero(self) -> None:
        """0 나누기 방어는 설정 범위 검증(최소 1)이 이미 맡고 있습니다."""
        from app.config import RUNTIME_NUMERIC_LIMITS

        self.assertGreaterEqual(RUNTIME_NUMERIC_LIMITS["translation_batch_size"][0], 1)


# ─── D. 음성 인식이 막힌 설정의 시작 복구 ───


class StartupRecoveryWithoutSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_sessions_with_ko_srt_are_queued(self) -> None:
        sessions = {
            "has_ko": {"status": "translating", "filename": "has_ko.wav"},
            "wav_only": {"status": "stt_processing", "filename": "wav_only.wav"},
        }
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            (root / "recordings" / "complete").mkdir(parents=True)
            for sid in sessions:
                (root / "recordings" / "complete" / f"{sid}.wav").write_bytes(b"wav")
            _write_srt(root / "subtitles" / "ko" / "has_ko.srt")
            stack.enter_context(patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
            ))
            stack.enter_context(patch.object(settings, "cloud_only", True))
            stack.enter_context(patch.object(settings, "allow_gcp_free_trial_speech", False))
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(recording, "_save_sessions"))
            queue = stack.enter_context(patch.object(pipeline, "_run_recovery_queue", new=MagicMock()))
            stack.enter_context(patch.object(pipeline, "_track_background_task"))
            stack.enter_context(patch.object(pipeline.asyncio, "create_task"))
            await pipeline.recover_interrupted_pipelines()
        queue.assert_called_once()
        queued_ids = [item[0] for item in queue.call_args[0][0]]
        self.assertEqual(queued_ids, ["has_ko"])
        self.assertEqual(sessions["wav_only"]["status"], "stt_processing")

    async def test_wav_only_session_is_queued_when_speech_is_available(self) -> None:
        sessions = {"wav_only": {"status": "stt_processing", "filename": "wav_only.wav"}}
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            (root / "recordings" / "complete").mkdir(parents=True)
            (root / "recordings" / "complete" / "wav_only.wav").write_bytes(b"wav")
            stack.enter_context(patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
            ))
            stack.enter_context(patch.object(settings, "cloud_only", False))
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(recording, "_save_sessions"))
            queue = stack.enter_context(patch.object(pipeline, "_run_recovery_queue", new=MagicMock()))
            stack.enter_context(patch.object(pipeline, "_track_background_task"))
            stack.enter_context(patch.object(pipeline.asyncio, "create_task"))
            await pipeline.recover_interrupted_pipelines()
        self.assertEqual([item[0] for item in queue.call_args[0][0]], ["wav_only"])

    def test_main_no_longer_skips_recovery_by_itself(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("if not settings.cloud_only or settings.allow_gcp_free_trial_speech:", source)


# ─── E. 영상 옆 자막 재배치 ───


class PlacementPreviousFilesTests(unittest.TestCase):
    def test_pipeline_passes_previously_placed_files(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "app" / "services" / "pipeline.py").read_text(
            encoding="utf-8"
        )
        call = source.index("place_subtitles_alongside_video,")
        window = source[call: call + 400]
        self.assertIn('previously_placed=(sess_entry or {}).get("placed_subtitles")', window)


# ─── F. 가드 사유 문구 결합 ───


class GuardReasonCouplingTests(unittest.TestCase):
    def _real_reasons(self) -> list[str]:
        reasons: list[str] = []
        for days, percent in ((-1, 80.0), (2, 80.0), (30, 10.0)):
            status = {"days_remaining": days, "remaining_percent": percent}
            with patch.object(gcp_lifecycle, "compute_lifecycle_status", return_value=status):
                allow, reason = gcp_lifecycle.evaluate_gcp_speech_credit_guard(
                    min_credit_percent=15.0, min_days_remaining=3,
                )
            self.assertFalse(allow)
            reasons.append(reason)
        return reasons

    def test_every_real_reason_loses_its_tail(self) -> None:
        for reason in self._real_reasons():
            core = gcp_lifecycle.strip_local_switch_tail(reason)
            self.assertNotIn("로컬 MLX", core, reason)
            self.assertTrue(core, reason)

    def test_stop_message_uses_lifecycle_helper(self) -> None:
        reason = self._real_reasons()[2]
        message = stt_stage.cloud_speech_guard_stop_message(reason)
        self.assertNotIn("로컬 MLX", message)
        self.assertIn("안전선", message)
        self.assertFalse(hasattr(stt_stage, "_GUARD_FALLBACK_TAIL_RE"))

    def test_reason_text_still_announces_local_switch(self) -> None:
        for reason in self._real_reasons():
            self.assertIn("로컬 MLX로 자동 전환됩니다", reason)


if __name__ == "__main__":
    unittest.main()
