from __future__ import annotations

import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionConverterTests(unittest.TestCase):
    def test_popup_html_contains_converter_ui(self) -> None:
        popup_html = (PROJECT_ROOT / "extension" / "popup.html").read_text(encoding="utf-8")
        self.assertIn('id="srtDropZone"', popup_html)
        self.assertIn('id="srtFileInput"', popup_html)
        self.assertIn('id="convertProgressBar"', popup_html)
        self.assertIn('id="btnDownloadDual"', popup_html)
        self.assertIn('id="btnApplyDualToTab"', popup_html)

    def test_popup_css_contains_converter_styles(self) -> None:
        popup_css = (PROJECT_ROOT / "extension" / "popup.css").read_text(encoding="utf-8")
        self.assertIn(".convert-subtitle-section", popup_css)
        self.assertIn(".drop-zone", popup_css)
        self.assertIn(".convert-result-card", popup_css)

    def test_popup_js_contains_converter_handlers(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        self.assertIn("function initSubtitleConverter()", popup_js)
        self.assertIn("/api/subtitles/convert-bilingual", popup_js)
        self.assertIn("/api/subtitle-conversions/", popup_js)
        self.assertIn('SUBTITLE_CONVERSION_STORAGE_KEY = "subtitleConversionJob"', popup_js)
        self.assertIn("restoreConversionJob()", popup_js)
        self.assertIn("initSubtitleConverter();", popup_js)

    def test_apply_uses_the_existing_content_script_message_contract(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        self.assertIn('type: "LOAD_SUBTITLE"', popup_js)
        self.assertIn("content: _convertedDualSubtitle.dual_content", popup_js)
        self.assertNotIn('type: "LOAD_SUBTITLES"', popup_js)
        self.assertNotIn("dualContent: _convertedDualSubtitle.ko_content", popup_js)

    def test_ready_recordings_explain_and_allow_manual_pipeline_start(self) -> None:
        popup_js = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        self.assertIn('ready: "자동 처리 꺼짐"', popup_js)
        self.assertIn('item.status === "ready"', popup_js)


if __name__ == "__main__":
    unittest.main()
