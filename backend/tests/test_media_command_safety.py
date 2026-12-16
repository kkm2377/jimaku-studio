from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.services.audio import _run_media_command, merge_webm_chunks
from app.services.stt.base import save_srt


class MediaCommandSafetyTests(unittest.TestCase):
    def test_hung_command_is_killed_after_timeout(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "시간 초과"):
            asyncio.run(
                _run_media_command(["sleep", "30"], timeout_seconds=0.2, label="테스트")
            )

    def test_command_output_is_returned(self) -> None:
        returncode, stdout, _ = asyncio.run(
            _run_media_command(["echo", "ok"], timeout_seconds=5, label="테스트")
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout.strip(), b"ok")

    def test_merge_concatenates_chunks_in_index_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chunk_dir = Path(tmp)
            for index, payload in ((10, b"C"), (2, b"B"), (1, b"A")):
                (chunk_dir / f"chunk_{index:06d}.webm").write_bytes(payload)

            async def run() -> None:
                from unittest.mock import patch

                async def fake_run(cmd, **_kwargs):
                    # 임시 병합 파일은 동시 호출끼리 겹치지 않도록 고유한
                    # 이름을 쓰므로, ffmpeg 에 실제로 전달된 경로를 확인합니다.
                    merged = Path(cmd[cmd.index("-i") + 1])
                    self.assertEqual(merged.read_bytes(), b"ABC")
                    self.assertIn("-loglevel", cmd)
                    Path(cmd[-1]).write_bytes(b"wav")
                    return 0, b"", b""

                with patch("app.services.audio._run_media_command", side_effect=fake_run):
                    await merge_webm_chunks(chunk_dir, chunk_dir / "out.wav")

                # 성공 후 임시 파일이 남지 않아야 합니다.
                self.assertEqual(
                    [p.name for p in chunk_dir.glob(".merged-*")], []
                )

            asyncio.run(run())

    def test_merge_cleans_up_temporary_file_when_ffmpeg_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chunk_dir = Path(tmp)
            for index in (1, 2):
                (chunk_dir / f"chunk_{index:06d}.webm").write_bytes(b"x")

            async def run() -> None:
                from unittest.mock import patch

                async def fake_run(cmd, **_kwargs):
                    return 1, b"", b"boom"

                with patch("app.services.audio._run_media_command", side_effect=fake_run):
                    with self.assertRaises(RuntimeError):
                        await merge_webm_chunks(chunk_dir, chunk_dir / "out.wav")

                # 6시간 녹음은 수백 MB이므로 실패해도 남겨 두면 안 됩니다.
                self.assertEqual(
                    [p.name for p in chunk_dir.glob(".merged-*")], []
                )

            asyncio.run(run())


class MergeFailureCleanupTests(unittest.TestCase):
    def test_failed_conversion_removes_partial_wav(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            chunk_dir = Path(tmp)
            (chunk_dir / "chunk_000000.webm").write_bytes(b"A")
            output = chunk_dir / "out.wav"

            async def failing_run(cmd, **_kwargs):
                Path(cmd[-1]).write_bytes(b"partial")
                return 1, b"", b"boom"

            async def run() -> None:
                with patch("app.services.audio._run_media_command", side_effect=failing_run):
                    await merge_webm_chunks(chunk_dir, output)

            with self.assertRaises(RuntimeError):
                asyncio.run(run())
            # 다시 시도가 complete/ 의 WAV를 먼저 쓰므로 잘린 파일이 남으면 안 됩니다.
            self.assertFalse(output.exists())


class AtomicSrtTests(unittest.TestCase):
    def test_failed_write_keeps_previous_file(self) -> None:
        import srt
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.srt"
            path.write_text("previous", encoding="utf-8")
            subtitle = srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=1), "x")
            with patch("app.utils.files.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_srt([subtitle], path)
            self.assertEqual(path.read_text(encoding="utf-8"), "previous")
            self.assertEqual(list(Path(tmp).glob(".a.srt.*")), [])


class ChunkUploadValidationTests(unittest.TestCase):
    def test_negative_chunk_index_is_rejected(self) -> None:
        client = TestClient(app, client=("127.0.0.1", 50000))
        response = client.post(
            "/api/recording/chunk",
            data={"session_id": "missing", "chunk_index": "-1"},
            files={"audio": ("c.webm", b"x", "audio/webm")},
        )
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
