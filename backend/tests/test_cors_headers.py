from __future__ import annotations

import unittest

from app.main import SUBTITLE_EXPOSE_HEADERS


class SubtitleCorsHeaderTests(unittest.TestCase):
    def test_extension_can_read_all_automatic_subtitle_headers(self) -> None:
        expected = {
            "X-Subtitle-Title",
            "X-Subtitle-Title-Encoded",
            "X-Subtitle-Session-Id",
            "X-Subtitle-Filename",
            "X-Subtitle-Sync-Offset",
            "X-Subtitle-Created-At",
            "X-Subtitle-Updated-At",
            "X-Subtitle-Artifact-Mtime",
        }

        self.assertTrue(expected.issubset(set(SUBTITLE_EXPOSE_HEADERS)))


if __name__ == "__main__":
    unittest.main()
