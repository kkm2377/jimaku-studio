import os
import unittest
from unittest.mock import patch

from app.services.audio import _get_ffmpeg_bin


class AudioFFmpegTests(unittest.TestCase):
    def setUp(self):
        import app.services.audio as audio_module
        audio_module._ffmpeg_bin_cache = None

    def tearDown(self):
        import app.services.audio as audio_module
        audio_module._ffmpeg_bin_cache = None

    def test_get_ffmpeg_bin_returns_valid_executable(self):
        bin_path = _get_ffmpeg_bin()
        self.assertTrue(os.path.isfile(bin_path))
        self.assertTrue(os.access(bin_path, os.X_OK))

    def test_get_ffmpeg_bin_resolves_when_which_returns_none(self):
        import app.services.audio as audio_module
        audio_module._ffmpeg_bin_cache = None
        with patch("shutil.which", return_value=None):
            bin_path = _get_ffmpeg_bin()
            self.assertTrue(os.path.isfile(bin_path))
            self.assertTrue(os.access(bin_path, os.X_OK))


if __name__ == "__main__":
    unittest.main()
