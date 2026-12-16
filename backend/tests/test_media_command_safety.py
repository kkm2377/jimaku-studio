from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path


from app.services.audio import _run_media_command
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
