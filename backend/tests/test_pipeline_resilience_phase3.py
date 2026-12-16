"""파이프라인 안정성 회귀 테스트 (1.7.53 수정 사항).

여기 모은 항목은 각각 실제 사고로 이어졌거나, 발생하면 복구 불가인 결함입니다.

* 자원 대기가 타임아웃 없이 전역 락을 잡은 채로 끝나면 이후 모든 녹음이 영구 행걸림
* Demucs 실패/타임아웃이 파이프라인 전체를 죽임 (원본 오디오로 충분함)
* 세션 저장소가 객체 재바인딩으로 갱신되지 않아 변경 유실/유지보수 스킵
* finalize 와 abort 가 같은 임시 파일명을 공유
* 병합 실패 시 수백 MB 임시 파일 누수
"""

import asyncio
import contextlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

import srt

from app.config import settings
from app.services import pipeline as pipeline_module
from app.services.pipeline_runtime import (
    PipelineResourcePressureError,
    pipeline_process_lock,
    wait_for_pipeline_resources,
)



def isolated_data_dir(stack, tmp):
    """테스트가 실제 data/ 에 자막을 쓰지 않도록 data_dir 을 임시로 돌립니다.

    run_stt_pipeline 은 ``settings.data_dir / "subtitles" / lang`` 을 출력
    경로로 씁니다. temp audio 만 만들고 data_dir 을 바꾸지 않으면 테스트가
    실제 자막 목록에 ``s1.srt`` 을 심어 두고, 그 파일이 최신 자막으로
    사용자에게 노출됩니다. 실제로 그렇게 됐습니다.

    ``data_dir`` 은 읽기 전용 property 이므로 인스턴스가 아니라 클래스를
    바꿔야 합니다. 모든 모듈이 같은 settings 싱글턴을 보므로 한 번만
    바꾸면 전체에 적용됩니다.
    """
    from unittest.mock import PropertyMock

    from app.config import settings as app_settings

    root = Path(tmp)
    stack.enter_context(patch.object(
        type(app_settings), "data_dir", PropertyMock(return_value=root),
    ))
    for sub in ("subtitles/ko", "subtitles/ja", "runtime/stt_checkpoints",
                "stt_diagnostics", "recordings/chunks", "recordings/complete",
                "recordings/incomplete", "live_translations"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


class ResourceWaitTimeoutTests(unittest.TestCase):
    def test_wait_raises_instead_of_blocking_forever(self):
        """타임아웃이 없으면 락을 잡은 채 영원히 기다립니다."""
        from app.services import pipeline_runtime

        pressure = {
            "available_gb": 0.2,
            "memory_percent": 99.0,
            "swap_used_gb": 30.0,
            "swap_percent": 90.0,
        }
        with patch.object(
            pipeline_runtime, "get_resource_snapshot", return_value=pressure
        ), patch.object(
            pipeline_runtime.settings, "pipeline_resource_poll_seconds", 0.01
        ):
            with self.assertRaises(PipelineResourcePressureError):
                asyncio.run(
                    wait_for_pipeline_resources(
                        "s1", stage="Demucs", timeout_seconds=0.05
                    )
                )

    def test_default_timeout_is_bounded(self):
        value = settings.pipeline_resource_wait_timeout_seconds
        self.assertGreater(value, 0, "0(무한)이면 락 행걸림을 막지 못합니다")
        self.assertLessEqual(value, 3600, "영구 행걸림을 막으려면 합리적인 상한이 필요합니다")

    def test_process_lock_gives_up_eventually(self):
        self.assertGreater(settings.pipeline_lock_max_wait_seconds, 0)

    def test_process_lock_is_released_after_use(self):
        # 실제 서버가 락 파일을 잡고 있을 수 있으므로 임시 디렉토리를 씁니다.
        from unittest.mock import PropertyMock

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                type(settings), "data_dir", PropertyMock(return_value=Path(tmp))
            ):
                async def run():
                    async with pipeline_process_lock("s1"):
                        return True

                self.assertTrue(asyncio.run(run()))


class SessionStoreInPlaceUpdateTests(unittest.TestCase):
    def test_reload_keeps_existing_references_valid(self):
        """전역을 다시 바인딩하면 이전 참조에 쓴 변경이 사라집니다."""
        from app.routers import recording

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(recording, "_sessions_file", Path(tmp) / "sessions.json"), \
                 patch.object(type(recording.settings), "data_dir", PropertyMock(return_value=Path(tmp))):
                recording._sessions.clear()
                recording._sessions["a"] = {"status": "recording", "updated_at": "x"}
                reference = recording.get_sessions()

                recording._load_sessions()  # 디스크가 비어 있어 병합이 실행됨

                self.assertIs(
                    reference, recording._sessions,
                    "get_sessions() 로 받은 참조가 무효화되면 안 됩니다",
                )
                reference["a"]["title"] = "제목"
                self.assertEqual(recording._sessions["a"]["title"], "제목")

    def test_save_does_not_raise_during_iteration_from_another_thread(self):
        """유지보수 스레드가 세션을 순회 중 저장돼도 죽지 않아야 합니다."""
        import threading

        from app.routers import recording

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(recording, "_sessions_file", Path(tmp) / "sessions.json"), \
                 patch.object(type(recording.settings), "data_dir", PropertyMock(return_value=Path(tmp))):
                recording._sessions.clear()
                for i in range(50):
                    recording._sessions[f"s{i}"] = {
                        "status": "done",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }

                error = []

                def churn():
                    try:
                        for i in range(200):
                            recording._sessions[f"new{i}"] = {
                                "status": "recording",
                                "updated_at": datetime.now(timezone.utc).isoformat(),
                            }
                    except Exception as exc:  # noqa: BLE001
                        error.append(exc)

                threads = [threading.Thread(target=churn) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for _ in range(50):
                    recording._save_sessions()
                for thread in threads:
                    thread.join()

                self.assertEqual(error, [], f"저장 중 세션 순회 오류: {error}")
                recording._sessions.clear()


class StatusWriteCoalescingTests(unittest.TestCase):
    def test_progress_ticks_do_not_rewrite_the_store_every_time(self):
        """진행 틱마다 500KB 를 다시 쓰면 이벤트 루프가 멈춥니다."""
        from app.routers import recording

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(recording, "_sessions_file", Path(tmp) / "sessions.json"), \
                 patch.object(type(recording.settings), "data_dir", PropertyMock(return_value=Path(tmp))):
                recording._sessions.clear()
                recording._sessions["s1"] = {
                    "status": "recording",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }

                async def run():
                    saves = 0
                    original = recording._save_sessions

                    def counting_save():
                        nonlocal saves
                        saves += 1
                        return original()

                    with patch.object(recording, "_save_sessions", counting_save):
                        for index in range(20):
                            recording.update_session_status(
                                "s1", "stt_processing", f"진행 {index}"
                            )
                        # 진행 상태는 병합되고, 완료 상태는 즉시 기록됩니다.
                        self.assertEqual(saves, 0)
                        recording.update_session_status("s1", "done", "완료")
                        self.assertEqual(saves, 1)

                asyncio.run(run())
                recording._sessions.clear()

    def test_terminal_status_flushes_immediately(self):
        from app.routers import recording

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(recording, "_sessions_file", Path(tmp) / "sessions.json"), \
                 patch.object(type(recording.settings), "data_dir", PropertyMock(return_value=Path(tmp))):
                recording._sessions.clear()
                recording._sessions["s1"] = {
                    "status": "recording",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                recording.update_session_status("s1", "error", "실패")
                self.assertTrue(
                    (Path(tmp) / "sessions.json").exists(),
                    "실패 상태는 즉시 디스크에 남아야 합니다",
                )
                recording._sessions.clear()


class SessionOperationGuardTests(unittest.TestCase):
    def test_concurrent_finalize_is_rejected(self):
        from fastapi import HTTPException

        from app.routers import recording

        recording._acquire_session_operation("s1", "녹음 완료 처리")
        try:
            with self.assertRaises(HTTPException) as caught:
                recording._acquire_session_operation("s1", "녹음 중단 처리")
            self.assertEqual(caught.exception.status_code, 409)
        finally:
            recording._release_session_operation("s1")
        # 해제 후에는 다시 시도할 수 있습니다.
        recording._acquire_session_operation("s1", "녹음 완료 처리")
        recording._release_session_operation("s1")

    def test_release_of_unknown_session_is_safe(self):
        from app.routers import recording

        recording._release_session_operation("never-seen")


class MergeTempFileTests(unittest.TestCase):
    def test_temp_file_name_is_unique_per_call(self):
        from app.services.audio import merge_webm_chunks

        with tempfile.TemporaryDirectory() as tmp:
            chunk_dir = Path(tmp)
            for index in (1, 2):
                (chunk_dir / f"chunk_{index:06d}.webm").write_bytes(b"x")

            seen_inputs = []

            async def fake_run(cmd, **_kwargs):
                seen_inputs.append(cmd[cmd.index("-i") + 1])
                Path(cmd[-1]).write_bytes(b"wav")
                return 0, b"", b""

            async def run():
                with patch("app.services.audio._run_media_command", side_effect=fake_run):
                    await merge_webm_chunks(chunk_dir, chunk_dir / "a.wav")
                    await merge_webm_chunks(chunk_dir, chunk_dir / "b.wav")

            asyncio.run(run())
            self.assertEqual(len(set(seen_inputs)), 2, "임시 파일명이 충돌합니다")
            for name in seen_inputs:
                self.assertFalse(Path(name).exists(), "임시 파일이 남았습니다")


class DemucsResilienceTests(unittest.TestCase):
    """Demucs 실패/타임아웃이 파이프라인을 죽이지 않아야 합니다."""

    def _stt_patches(self, engine, audio, separate):
        return [
            patch.object(
                pipeline_module, "_get_session_pipeline_config",
                return_value={"demucs_enabled": True, "vad_enabled": False,
                              "stt_intro_guard_enabled": False},
            ),
            patch.object(pipeline_module, "_create_stt_engine", return_value=engine),
            patch.object(pipeline_module, "get_audio_duration", AsyncMock(return_value=600.0)),
            patch.object(pipeline_module, "set_session_status"),
            patch.object(pipeline_module, "wait_for_pipeline_resources", AsyncMock()),
            patch.object(pipeline_module, "split_audio", AsyncMock(return_value=[audio])),
            patch.object(pipeline_module, "cleanup_chunks", lambda *_a, **_k: None),
            patch("app.services.audio.separate_vocals", side_effect=separate),
        ]

    def _engine(self):
        engine = AsyncMock()
        engine.transcribe = AsyncMock(return_value=[
            srt.Subtitle(1, srt.timedelta(seconds=1),
                         srt.timedelta(seconds=2), "원본 오디오로 인식한 대사")
        ])
        engine.consume_filter_diagnostics = lambda: []
        engine.model = "test"
        engine.close = lambda: None
        return engine

    def _run_with_failure(self, separate, inspect_root=None):
        """임시 디렉토리가 사라지기 전에 결과를 확인해야 하므로 안에서 검사합니다."""
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            isolated_data_dir(stack, tmp)
            root = Path(tmp)
            audio = root / "s1.wav"
            audio.write_bytes(b"RIFF....WAVEfmt ....data....")
            for item in self._stt_patches(self._engine(), audio, separate):
                stack.enter_context(item)
            output = Path(asyncio.run(pipeline_module.run_stt_pipeline("s1", audio)))
            return {
                "output": output,
                "output_exists": output.exists(),
                "text": output.read_text(encoding="utf-8") if output.exists() else "",
                "partial_exists": (root / "s1_vocals.wav").exists(),
            }

    def test_timeout_falls_back_to_original_audio(self):
        result = self._run_with_failure(asyncio.TimeoutError("Demucs timed out"))
        self.assertTrue(
            result["output_exists"], "타임아웃 후 원본 오디오로 계속해야 합니다"
        )
        self.assertIn("원본 오디오로 인식한 대사", result["text"])

    def test_runtime_error_falls_back_to_original_audio(self):
        result = self._run_with_failure(RuntimeError("Demucs 실패"))
        self.assertTrue(
            result["output_exists"], "실패 후 원본 오디오로 계속해야 합니다"
        )
        self.assertIn("원본 오디오로 인식한 대사", result["text"])

    def test_partial_output_is_removed_on_failure(self):
        async def fail_with_partial(*_args, output_path=None, **_kwargs):
            Path(output_path).write_bytes(b"x" * 4096)
            raise RuntimeError("Demucs 실패")

        result = self._run_with_failure(fail_with_partial)
        self.assertFalse(
            result["partial_exists"],
            "부분 보컬 파일은 재사용 검사를 통과할 수 있어 반드시 지워야 합니다",
        )


if __name__ == "__main__":
    unittest.main()
