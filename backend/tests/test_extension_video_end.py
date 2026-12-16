from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExtensionVideoEndRegressionTests(unittest.TestCase):
    def test_removed_video_sends_notification_before_marking_it_sent(self) -> None:
        source = (PROJECT_ROOT / "extension" / "content.js").read_text(encoding="utf-8")
        match = re.search(
            r"if \(_videoMissingCount >= 5\) \{(?P<body>.*?)\n\s*\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group("body")
        self.assertIn('_notifyVideoEnded(null, "video_element_removed")', body)
        self.assertNotIn("_videoEndNotified = true", body)

    def test_notification_function_owns_duplicate_guard(self) -> None:
        source = (PROJECT_ROOT / "extension" / "content.js").read_text(encoding="utf-8")
        match = re.search(
            r"function _notifyVideoEnded\(video, trigger\) \{(?P<body>.*?)\n\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        body = match.group("body")
        self.assertIn("if (_videoEndNotified) return", body)
        self.assertIn("_videoEndNotified = true", body)
        self.assertIn('type: "VIDEO_ENDED"', body)

    def test_non_playback_navigation_is_filtered_before_rollover(self) -> None:
        source = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
        self.assertIn('"/signup"', source)
        self.assertIn('"/offers"', source)
        filter_index = source.index("if (isNonPlaybackNavigationUrl(newUrl))")
        rollover_index = source.index("await requestOffscreenStop()", filter_index)
        self.assertLess(filter_index, rollover_index)

    def test_recording_preflight_refreshes_stale_content_script(self) -> None:
        background = (PROJECT_ROOT / "extension" / "background.js").read_text(encoding="utf-8")
        content = (PROJECT_ROOT / "extension" / "content.js").read_text(encoding="utf-8")
        self.assertIn('case "GET_CONTENT_SCRIPT_VERSION"', content)
        self.assertIn("window.__jimakuContentVersion", content)
        self.assertIn("window.__jimakuContentCleanup", content)
        start_index = background.index("async function startRecording(")
        preflight_index = background.index(
            "await _ensureCurrentContentScriptVersion(tabId)", start_index
        )
        backend_start_index = background.index('/api/recording/start', start_index)
        self.assertLess(preflight_index, backend_start_index)

    def test_sustained_silence_is_confirmed_against_video_state(self) -> None:
        background = (PROJECT_ROOT / "extension" / "background.js").read_text(
            encoding="utf-8"
        )
        offscreen = (PROJECT_ROOT / "extension" / "offscreen.js").read_text(
            encoding="utf-8"
        )
        self.assertIn('type: "RECORDING_SILENCE_TAIL"', offscreen)
        self.assertIn("SILENT_CHUNK_REQUIRED_CONSECUTIVE = 3", offscreen)
        self.assertIn("SILENCE_WATCHDOG_MIN_CHUNKS = 10", offscreen)
        self.assertIn("async function handleRecordingSilenceTail", background)
        self.assertIn("shouldFinalizeSustainedSilence(videoEndState)", background)
        self.assertIn('"sustained_silence_tail"', background)

    def test_video_visibility_decisions_execute_in_node(self) -> None:
        result = subprocess.run(
            ["node", "--test", str(PROJECT_ROOT / "extension/tests/video-state.test.cjs")],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
