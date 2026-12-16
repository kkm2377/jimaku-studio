"""2.0.5 후속: 서버 재시작 복구에서 명령줄 세션과 음성 인식 불가 세션 처리."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import srt

from app.config import settings
from app.routers import recording
from app.services import pipeline

OTHER_PID = os.getpid() + 100000


def _write_srt(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sub = srt.Subtitle(1, timedelta(seconds=0), timedelta(seconds=1), "안녕하세요")
    path.write_text(srt.compose([sub]), encoding="utf-8")


def _entry(session_id: str, pid: int) -> dict:
    return {
        "job_id": f"pipeline:{session_id}",
        "type": "pipeline",
        "session_id": session_id,
        "owner_pid": pid,
        "owner_process_started_at": 1.0,
        "source": "video_cli",
    }


class RecoveryHarness(unittest.TestCase):
    def _recover(
        self,
        sessions: dict,
        *,
        entries: list[dict] | None = None,
        live_pids: set[int] | None = None,
        speech_unavailable: bool = False,
        with_ko_srt: bool = False,
        resolve_raises: bool = False,
    ):
        live_pids = live_pids or set()

        def fake_resolve(entry: dict):
            if resolve_raises:
                raise RuntimeError("psutil 실패")
            return MagicMock() if entry.get("owner_pid") in live_pids else None

        queue_mock = AsyncMock()
        status_mock = MagicMock()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            audio = root / "audio.wav"
            audio.write_bytes(b"x")
            if with_ko_srt:
                for sid in sessions:
                    _write_srt(root / "subtitles" / "ko" / f"{sid}.srt")
            stack.enter_context(patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
            ))
            stack.enter_context(patch.object(settings, "cloud_only", speech_unavailable))
            stack.enter_context(patch.object(settings, "allow_gcp_free_trial_speech", False))
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(pipeline, "_resolve_session_audio_file", return_value=audio))
            stack.enter_context(patch.object(pipeline, "set_session_status", status_mock))
            stack.enter_context(patch.object(pipeline, "_run_recovery_queue", queue_mock))
            stack.enter_context(patch(
                "app.services.background_job_state.list_jobs", return_value=entries or [],
            ))
            stack.enter_context(patch(
                "app.services.background_jobs._resolve_live_state_process", side_effect=fake_resolve,
            ))

            async def run() -> None:
                await pipeline.recover_interrupted_pipelines()
                await asyncio.sleep(0)
                await asyncio.sleep(0)

            asyncio.run(run())
        queued: list[str] = []
        if queue_mock.await_args_list:
            queued = [item[0] for item in queue_mock.await_args_list[0].args[0]]
        return queued, status_mock


class CliOwnedSessionTests(RecoveryHarness):
    def test_live_other_process_owner_is_skipped(self) -> None:
        """살아 있는 다른 프로세스가 처리 중인 세션은 복구 큐에 넣지 않습니다."""
        sessions = {"video_cli_1": {"status": "stt_processing"}}
        queued, _ = self._recover(
            sessions, entries=[_entry("video_cli_1", OTHER_PID)], live_pids={OTHER_PID},
        )
        self.assertEqual(queued, [])

    def test_dead_owner_is_recovered(self) -> None:
        """주인 프로세스가 죽었으면 지금처럼 복구합니다."""
        sessions = {"video_cli_1": {"status": "stt_processing"}}
        queued, _ = self._recover(
            sessions, entries=[_entry("video_cli_1", OTHER_PID)], live_pids=set(),
        )
        self.assertEqual(queued, ["video_cli_1"])

    def test_self_owner_is_recovered(self) -> None:
        """주인이 이 서버 자신이면 복구합니다."""
        sessions = {"s1": {"status": "stt_processing"}}
        queued, _ = self._recover(
            sessions, entries=[_entry("s1", os.getpid())], live_pids={os.getpid()},
        )
        self.assertEqual(queued, ["s1"])

    def test_no_activity_record_is_recovered(self) -> None:
        """활동 기록이 없는 세션은 지금처럼 복구합니다."""
        sessions = {"s1": {"status": "stt_processing"}}
        queued, _ = self._recover(sessions, entries=[])
        self.assertEqual(queued, ["s1"])

    def test_owner_check_failure_falls_back_to_recovery(self) -> None:
        """주인 확인이 실패하면 복구를 빠뜨리지 않고 큐에 넣습니다."""
        sessions = {"s1": {"status": "stt_processing"}}
        queued, _ = self._recover(
            sessions, entries=[_entry("s1", OTHER_PID)], resolve_raises=True,
        )
        self.assertEqual(queued, ["s1"])


class SpeechUnavailableReasonTests(RecoveryHarness):
    def test_skipped_session_gets_waiting_stt_reason(self) -> None:
        sessions = {"s1": {"status": "stt_processing"}}
        queued, status = self._recover(sessions, speech_unavailable=True)
        self.assertEqual(queued, [])
        status.assert_called_once()
        args = status.call_args.args
        self.assertEqual(args[0], "s1")
        self.assertEqual(args[1], "waiting_stt")
        self.assertIn("Cloud Speech", args[2])

    def test_same_state_and_detail_is_not_rewritten(self) -> None:
        first = {"s1": {"status": "stt_processing"}}
        _, status = self._recover(first, speech_unavailable=True)
        detail = status.call_args.args[2]
        again = {"s1": {"status": "waiting_stt", "detail": detail}}
        queued, status2 = self._recover(again, speech_unavailable=True)
        self.assertEqual(queued, [])
        status2.assert_not_called()

    def test_recording_and_ready_are_left_alone(self) -> None:
        sessions = {"r1": {"status": "recording"}, "r2": {"status": "ready"}}
        queued, status = self._recover(sessions, speech_unavailable=True)
        self.assertEqual(queued, [])
        status.assert_not_called()

    def test_ko_srt_present_still_recovers(self) -> None:
        sessions = {"s1": {"status": "stt_processing"}}
        queued, status = self._recover(sessions, speech_unavailable=True, with_ko_srt=True)
        self.assertEqual(queued, ["s1"])
        status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
