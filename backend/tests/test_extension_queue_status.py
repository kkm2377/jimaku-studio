from __future__ import annotations

import re
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionQueueStatusTests(unittest.TestCase):
    def test_popup_renders_queued_as_waiting_not_error(self) -> None:
        source = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        self.assertIn('queued: "순서를 기다리는 중"', source)

        processing = re.search(
            r"const PROCESSING_STATUSES = new Set\(\[(?P<body>.*?)\]\);",
            source,
            re.DOTALL,
        )
        waiting = re.search(
            r"const WAITING_PIPELINE_STATUSES = new Set\(\[(?P<body>.*?)\]\);",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(processing)
        self.assertIsNotNone(waiting)
        self.assertIn('"queued"', processing.group("body"))
        self.assertIn('"queued"', waiting.group("body"))
        self.assertIn('function _isQueuedSession(item)', source)
        self.assertIn('detail.includes("대기열")', source)
        queued_check = source.index("if (_isQueuedSession(item))")
        unknown_error = source.index('if (item.status === "error" || item.status === "unknown")')
        self.assertLess(queued_check, unknown_error)


if __name__ == "__main__":
    unittest.main()
