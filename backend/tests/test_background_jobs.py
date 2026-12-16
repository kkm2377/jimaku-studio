from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import psutil

from app.models.schemas import ProcessingStatus
from app.routers.recording import _calc_progress as calc_recording_progress
from app.services.background_jobs import (
    _calc_progress as calc_background_progress,
    _job_sort_key,
    _resolve_live_state_process,
    list_background_jobs,
)


class BackgroundJobOrderingTests(unittest.TestCase):
    def test_running_pipeline_is_displayed_before_waiting_pipeline(self) -> None:
        jobs = [
            {
                "pid": None,
                "type": "pipeline",
                "status": "queued",
                "title": "대기 세션",
                "cpu_percent": None,
            },
            {
                "pid": None,
                "type": "pipeline",
                "status": "stt_processing",
                "title": "실행 세션",
                "cpu_percent": None,
            },
        ]

        jobs.sort(key=_job_sort_key)

        self.assertEqual(jobs[0]["title"], "실행 세션")

    def test_queued_is_a_first_class_zero_progress_status(self) -> None:
        self.assertEqual(ProcessingStatus.queued.value, "queued")
        self.assertEqual(calc_recording_progress("queued", "대기열 대기"), 0)
        self.assertEqual(calc_background_progress("queued", "대기열 대기"), 0)

    def test_cross_check_progress_is_reported(self) -> None:
        for calc_progress in (calc_recording_progress, calc_background_progress):
            self.assertEqual(calc_progress("stt_processing", "다국어 교차 검사 (1/10)"), 50)


class BackgroundJobDetectionTests(unittest.TestCase):
    def _write_session(self, root: Path, session_id: str, status: str, updated_at: str | None = None) -> None:
        data_dir = root / "data"
        data_dir.mkdir(parents=True)
        (data_dir / "sessions.json").write_text(
            json.dumps({
                session_id: {
                    "title": "오래된 세션",
                    "status": status,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": updated_at or "2026-01-01T00:00:00+00:00",
                }
            }),
            encoding="utf-8",
        )

    def test_persisted_waiting_status_without_runtime_registration_is_not_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            self._write_session(root, "stale-session", "waiting_ko_correction")

            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[]),
                patch("app.services.background_jobs.list_job_state_entries", return_value=[]),
            ):
                jobs = list_background_jobs(root)

        self.assertEqual(jobs, [])

    def test_live_registered_pipeline_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            session_id = "active-session"
            now = datetime.now(timezone.utc).isoformat()
            self._write_session(root, session_id, "queued", now)
            process = psutil.Process(os.getpid())
            state = {
                "job_id": f"pipeline:{session_id}",
                "type": "pipeline",
                "session_id": session_id,
                "phase": "queued",
                "owner_pid": os.getpid(),
                "owner_process_started_at": process.create_time(),
                "started_at": now,
            }

            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[]),
                patch("app.services.background_jobs.list_job_state_entries", return_value=[state]),
            ):
                jobs = list_background_jobs(root)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["session_id"], session_id)
        self.assertEqual(jobs[0]["pid"], os.getpid())
        self.assertEqual(jobs[0]["status"], "queued")
        self.assertEqual(jobs[0]["detail"], "대기열 대기")
        self.assertEqual(jobs[0]["progress"], 0)
        self.assertEqual(jobs[0]["phase"], "queued")

    def test_reused_pid_with_different_start_time_is_not_active(self) -> None:
        process = psutil.Process(os.getpid())
        state = {
            "owner_pid": os.getpid(),
            "owner_process_started_at": process.create_time() - 60,
        }

        self.assertIsNone(_resolve_live_state_process(state))

    def test_idle_watch_script_is_not_reported_as_active_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            self._write_session(root, "done-session", "done")

            fake_proc = unittest.mock.MagicMock()
            fake_proc.info = {
                "pid": 9999,
                "name": "python",
            }
            fake_proc.cmdline.return_value = [
                "python",
                "scripts/watch_and_process_bloody_game_x.py",
            ]

            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[fake_proc]),
                patch("app.services.background_jobs.list_job_state_entries", return_value=[]),
            ):
                jobs = list_background_jobs(root)

            self.assertEqual(jobs, [])

    def test_background_jobs_caches_results_and_skips_non_python_processes(self) -> None:
        from app.services.background_jobs import clear_background_jobs_cache

        clear_background_jobs_cache()
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            self._write_session(root, "session-1", "done")

            non_python_proc = unittest.mock.MagicMock()
            non_python_proc.info = {"pid": 1111, "name": "finder"}
            python_proc = unittest.mock.MagicMock()
            python_proc.info = {"pid": 2222, "name": "python3"}
            python_proc.cmdline.return_value = [
                "python",
                "scripts/rerun_sessions_non_destructive.py",
                "--session-id",
                "session-1",
            ]
            python_proc.cpu_percent.return_value = 1.5
            python_proc.memory_percent.return_value = 2.0

            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[non_python_proc, python_proc]) as mock_iter,
                patch("app.services.background_jobs.list_job_state_entries", return_value=[]),
            ):
                jobs_first = list_background_jobs(root)
                self.assertEqual(len(jobs_first), 1)
                self.assertEqual(jobs_first[0]["type"], "regen_batch")
                self.assertEqual(mock_iter.call_count, 1)
                mock_iter.assert_called_with(["pid", "name"])
                non_python_proc.cmdline.assert_not_called()
                non_python_proc.cpu_percent.assert_not_called()

                # 3초 폴링보다 긴 캐시이므로 바로 이은 호출은 프로세스를 다시 훑지 않는다.
                jobs_cached = list_background_jobs(root)
                self.assertEqual(len(jobs_cached), 1)
                self.assertEqual(mock_iter.call_count, 1)

                list_background_jobs(root, force_refresh=True)
                self.assertEqual(mock_iter.call_count, 2)

        clear_background_jobs_cache()

    def test_retry_checks_live_background_jobs(self) -> None:
        recording_source = Path(__file__).resolve().parents[1].joinpath(
            "app", "routers", "recording.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "list_background_jobs, settings.base_dir, force_refresh=True",
            recording_source,
        )

    def test_stalled_pipeline_is_reported_instead_of_looking_busy(self) -> None:
        """멈춘 작업을 '진행 중'으로 보여주면 안 됩니다.

        실제 3분짜리 STT 가 화면에 몇 시간 동안 진행 중으로 남았고,
        사용자는 그만 두고 재시작을 눌렀습니다.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            session_id = "stalled-session"
            self._write_session(root, session_id, "stt_processing")
            process = psutil.Process(os.getpid())
            old = datetime.now(timezone.utc) - timedelta(hours=8)
            state = {
                "job_id": f"pipeline:{session_id}",
                "type": "pipeline",
                "session_id": session_id,
                "phase": "running",
                "owner_pid": os.getpid(),
                "owner_process_started_at": process.create_time(),
                "started_at": old.isoformat(),
                "updated_at": old.isoformat(),
            }
            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[]),
                patch("app.services.background_jobs.list_job_state_entries", return_value=[state]),
            ):
                jobs = list_background_jobs(root)

        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0]["stalled"], "8시간 갱신 없음은 멈춤입니다")
        self.assertEqual(jobs[0]["phase"], "stalled")
        self.assertIn("갱신 없음", jobs[0]["detail"])
        self.assertGreaterEqual(jobs[0]["idle_seconds"], 3600)

    def test_running_pipeline_is_not_flagged_stalled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            session_id = "busy-session"
            now = datetime.now(timezone.utc).isoformat()
            self._write_session(root, session_id, "stt_processing", now)
            process = psutil.Process(os.getpid())
            state = {
                "job_id": f"pipeline:{session_id}",
                "type": "pipeline",
                "session_id": session_id,
                "phase": "running",
                "owner_pid": os.getpid(),
                "owner_process_started_at": process.create_time(),
                "started_at": now,
                "updated_at": now,
            }
            with (
                patch("app.services.background_jobs.psutil.process_iter", return_value=[]),
                patch("app.services.background_jobs.list_job_state_entries", return_value=[state]),
            ):
                jobs = list_background_jobs(root)

        self.assertEqual(len(jobs), 1)
        self.assertFalse(jobs[0]["stalled"], "방금 갱신된 작업을 멈췄다고 하면 안 됩니다")
        self.assertEqual(jobs[0]["phase"], "running")

if __name__ == "__main__":
    unittest.main()
