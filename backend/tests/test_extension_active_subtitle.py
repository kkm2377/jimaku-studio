from __future__ import annotations

import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionActiveSubtitleTests(unittest.TestCase):
    def test_manual_local_subtitle_uses_canonical_download_endpoint(self) -> None:
        source = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
        case_start = source.index('case "GET_SUBTITLES":')
        case_end = source.index('case "CHECK_AUTO_SUBTITLE":', case_start)
        handler = source[case_start:case_end]

        self.assertIn("/api/subtitles/download/", handler)
        self.assertIn("encodeURIComponent(message.language", handler)
        self.assertNotIn("/api/subtitles/${message.language}/", handler)

    def test_content_script_reports_and_clears_actual_active_subtitle(self) -> None:
        source = (PROJECT_ROOT / "extension" / "content.js").read_text(encoding="utf-8")

        self.assertIn('case "GET_ACTIVE_SUBTITLE_STATE":', source)
        self.assertIn("loaded: subtitles.length > 0 && Boolean(overlayEl)", source)
        self.assertGreaterEqual(source.count('activeSubtitleKey = "";'), 3)

    def test_popup_shows_tab_scoped_verified_active_subtitle(self) -> None:
        popup_source = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        popup_html = (PROJECT_ROOT / "extension" / "popup.html").read_text(encoding="utf-8")
        popup_css = (PROJECT_ROOT / "extension" / "popup.css").read_text(encoding="utf-8")

        self.assertIn("activeSubtitlesByTab", popup_source)
        self.assertIn('type: "GET_ACTIVE_SUBTITLE_STATE"', popup_source)
        self.assertIn("contentState.subtitleKey !== active.subtitleKey", popup_source)
        self.assertIn('id="activeSubtitlePanel"', popup_html)
        self.assertIn("현재 영상에 적용 중", popup_html)
        self.assertIn(".subtitle-item--active", popup_css)

    def test_background_records_auto_selection_only_after_successful_load(self) -> None:
        source = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
        handler_start = source.index("async function handleAutoSubtitle")
        handler_end = source.index("// ─── Service Worker keep-alive", handler_start)
        handler = source[handler_start:handler_end]

        response_check = handler.index('loadResult?.status !== "ok"')
        active_store = handler.index("_storeActiveSubtitleForTab")
        self.assertLess(response_check, active_store)
        self.assertIn('selectionMode: "auto"', handler)
        self.assertIn("tabId", handler)

    def test_popup_pipeline_activity_uses_reported_background_jobs(self) -> None:
        popup_source = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        popup_css = (PROJECT_ROOT / "extension" / "popup.css").read_text(encoding="utf-8")

        self.assertIn("let _latestBackgroundJobs = [];", popup_source)
        self.assertIn("function _getActiveBackgroundJob()", popup_source)
        self.assertIn("const active = _getActiveBackgroundJob();", popup_source)
        self.assertNotIn("function _buildFallbackBackgroundJobs()", popup_source)
        self.assertIn("!_isSessionReportedActive(item.session_id)", popup_source)
        self.assertIn('statusText: "중단됨"', popup_source)
        self.assertIn('item.status === "incomplete" || item.status === "ready" || isStaleProcessing', popup_source)
        self.assertIn(".item-status.stale", popup_css)

    def test_recording_history_keeps_polling_after_stale_status(self) -> None:
        popup_source = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        poll_start = popup_source.index("function _startBackgroundJobPolling()")
        poll_end = popup_source.index("// ─── 자막 관리", poll_start)
        poll_body = popup_source[poll_start:poll_end]

        self.assertIn("refreshSessionList().catch", poll_body)
        self.assertNotIn("setInterval(refreshBackgroundJobs", poll_body)
        self.assertNotIn("_stopSessionPolling", popup_source)


if __name__ == "__main__":
    unittest.main()
