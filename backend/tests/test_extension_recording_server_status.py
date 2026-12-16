from __future__ import annotations

import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionRecordingServerStatusTests(unittest.TestCase):
    def test_popup_checks_server_and_acquires_stream_immediately_before_recording(self) -> None:
        source = (PROJECT_ROOT / "extension" / "popup.js").read_text(encoding="utf-8")
        controls_start = source.index("function initRecordingControls()")
        preflight_index = source.index("await _ensureRecordingServerReady()", controls_start)
        prepare_index = source.index('type: "PREPARE_RECORDING_SESSION"', controls_start)
        capture_index = source.index("chrome.tabCapture.getMediaStreamId", controls_start)
        recording_message_index = source.index('type: "START_RECORDING"', controls_start)

        self.assertLess(preflight_index, prepare_index)
        self.assertLess(prepare_index, capture_index)
        self.assertLess(capture_index, recording_message_index)
        self.assertIn("title: resolvedTitle", source[capture_index:recording_message_index + 180])
        self.assertIn("sessionId: prepared.sessionId", source[capture_index:recording_message_index + 400])
        self.assertIn("const retryDelaysMs = [0, 750, 1500]", source)
        self.assertIn("signal: AbortSignal.timeout(7500)", source)
        self.assertIn("지마쿠 서버가 실행되지 않았습니다", source)
        self.assertIn("recording_server_timeout", source)
        self.assertIn("recording_server_unhealthy", source)

    def test_background_classifies_start_connection_failures(self) -> None:
        source = (PROJECT_ROOT / "extension" / "background.js").read_text(
            encoding="utf-8"
        )
        post_index = source.index("async function _postRecordingStart(")
        recording_start_index = source.index("/api/recording/start", post_index)
        self.assertIn("const RECORDING_CONTROL_TIMEOUT_MS = 30000;", source)
        timeout_index = source.index(
            "signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS)", post_index
        )
        start_index = source.index("async function startRecording(")

        self.assertLess(post_index, start_index)
        self.assertGreater(timeout_index, recording_start_index)
        self.assertLess(timeout_index, start_index)
        self.assertIn("return recordingServerConnectionError(error)", source)
        self.assertIn("recording_server_unavailable", source)
        self.assertIn("지마쿠 서버가 실행되지 않았습니다", source)
        self.assertIn("if (!existingSessionId)", source[start_index:])

    def test_recording_uses_page_media_title_before_starting_session(self) -> None:
        background = (PROJECT_ROOT / "extension" / "background.js").read_text(
            encoding="utf-8"
        )
        content = (PROJECT_ROOT / "extension" / "content.js").read_text(
            encoding="utf-8"
        )

        self.assertIn('case "GET_PAGE_MEDIA_METADATA"', content)
        self.assertIn("function _extractNetflixTrackingTitle()", content)
        self.assertIn('source: "netflix_tracking_context"', content)
        self.assertIn("function _extractNetflixPauseAnchorTitle()", content)
        self.assertIn('source: "netflix_pause_anchor"', content)
        self.assertIn("function _isGenericPageVideoTitle(value)", content)
        self.assertIn("function _isNetflixRecordingUrl(value)", background)
        self.assertNotIn("if (!_isNetflixRecordingUrl(tabUrl))", background)

        prepare_index = background.index("async function prepareRecordingSession(")
        resolve_index = background.index(
            "resolvedTitle = await _resolveRecordingTitle", prepare_index
        )
        backend_start_index = background.index("_postRecordingStart(", resolve_index)
        self.assertLess(resolve_index, backend_start_index)
        self.assertIn("title: resolvedTitle", background)
        self.assertIn("_title: resolvedTitle", background)
        self.assertIn('type: "GET_PAGE_MEDIA_METADATA"', background)

        self.assertIn("const prevSelectiveLanguageEnabled = state._selectiveLanguageEnabled === true;", background)
        self.assertNotIn("prevTurboSttEnabled", background)
        self.assertNotIn("turbo_stt_enabled", background)
        self.assertIn("_resolveRecordingTitle(tabId, tab.title, tab.title, newUrl)", background)
        self.assertIn("await _publishRecordingTitle", background)
        self.assertIn("state.recordingStartTime = Date.now();", background)
        self.assertNotIn(
            ", div, section",
            (PROJECT_ROOT / "extension" / "content.js").read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
