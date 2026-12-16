from __future__ import annotations

import unittest
from pathlib import Path

from app.main import app
from app.models.schemas import RecordingStartRequest


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class OcrRemovalTests(unittest.TestCase):
    def test_ocr_capture_and_display_are_gone(self) -> None:
        extension = PROJECT_ROOT / "extension"
        for name in ("background.js", "content.js", "popup.js", "popup.html"):
            source = (extension / name).read_text(encoding="utf-8").lower()
            self.assertNotIn("ocr", source, name)
        self.assertNotIn("captureVisibleTab", (extension / "background.js").read_text(encoding="utf-8"))

    def test_server_no_longer_exposes_ocr_api_or_recording_option(self) -> None:
        self.assertFalse(any(getattr(route, "path", "").startswith("/api/ocr") for route in app.routes))
        self.assertNotIn("ocr_capture_enabled", RecordingStartRequest.model_fields)
        self.assertNotIn("ocr_capture_interval_seconds", RecordingStartRequest.model_fields)


if __name__ == "__main__":
    unittest.main()
