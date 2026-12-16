from __future__ import annotations

import json
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXTENSION = PROJECT_ROOT / "extension"


def _read(name: str) -> str:
    return (EXTENSION / name).read_text(encoding="utf-8")


class ExtensionLiveTranslationTests(unittest.TestCase):
    def test_netflix_hook_runs_in_page_world_only_on_netflix_before_player(self) -> None:
        manifest = json.loads(_read("manifest.json"))
        hook = next(
            script for script in manifest["content_scripts"]
            if "netflix-subtitles.js" in script["js"]
        )

        self.assertEqual(hook["world"], "MAIN")
        self.assertEqual(hook["run_at"], "document_start")
        self.assertEqual(hook["matches"], ["https://www.netflix.com/*"])
        self.assertNotIn("all_frames", hook)

    def test_hook_collects_text_tracks_only_and_posts_to_same_origin(self) -> None:
        source = _read("netflix-subtitles.js")

        self.assertIn("timedtexttracks", source)
        self.assertIn("window.location.origin", source)
        self.assertNotIn('postMessage({ source: MESSAGE_SOURCE, type: "TRACKS", payload: entry }, "*")', source)
        self.assertNotIn("nflx-cmisc", source.split("const TEXT_PROFILES", 1)[1].split("\n", 1)[0])
        self.assertIn("Response.prototype.json", source)

    def test_background_validates_subtitle_host_and_uses_local_engine(self) -> None:
        source = _read("background.js")
        start = source.index("async function startLiveTranslation")
        end = source.index("async function _applyLiveTranslationPayload", start)
        handler = source[start:end]

        self.assertLess(handler.index("_isAllowedNetflixSubtitleUrl(download.url)"), handler.index("fetch(download.url"))
        self.assertIn('credentials: "omit"', handler)
        self.assertIn('const engineMode = "local";', handler)
        self.assertNotIn("gemini_api_key", handler)
        # 1.7.50부터 팝업이 힌트를 저장소에 쓰지 않으므로 남아 있는 옛 값을 쓰면 다른 작품 용어집이 적용됩니다.
        self.assertIn("context_hint: contextHint,", handler)
        self.assertNotIn("stored.contextHint", handler)
        popup = _read("popup.js")
        self.assertIn('contextHint: document.getElementById("contextHint")?.value?.trim() || ""', popup)
        self.assertIn("/api/live-translation/start", handler)

    def test_auto_load_does_not_replace_live_translation(self) -> None:
        source = _read("background.js")
        handler = source[source.index("async function handleAutoSubtitle"):]
        self.assertLess(
            handler.index("_hasLiveTranslationForUrl(tabId, url)"),
            handler.index("/api/subtitles/by-url"),
        )

    def test_content_stops_updates_after_user_replaces_subtitle(self) -> None:
        source = _read("content.js")
        apply_start = source.index("async function _applyLiveTranslation")
        apply_body = source[apply_start:source.index("if (_isNetflixTopFrame())", apply_start)]

        self.assertIn('return { status: "replaced" };', apply_body)
        self.assertIn("subtitles = parseSRT(message.content);", apply_body)
        self.assertIn('window.removeEventListener("message", _onNetflixTracksMessage);', source)
        self.assertIn("event.origin !== location.origin", source)

    def test_popup_starts_live_translation_with_local_engine(self) -> None:
        popup_html = _read("popup.html")
        popup_js = _read("popup.js")

        self.assertIn('id="liveTranslationCard"', popup_html)
        self.assertIn('id="liveTranslateAuto"', popup_html)
        self.assertNotIn('id="liveTranslateApiEnabled"', popup_html)
        self.assertIn('engine: "local"', popup_js)
        self.assertIn('type: "START_LIVE_TRANSLATION"', popup_js)

    def test_cloud_translation_settings_replace_removed_gemini_controls(self) -> None:
        popup_html = _read("popup.html")
        popup_js = _read("popup.js")

        self.assertIn('id="translationProvider"', popup_html)
        self.assertIn('id="cloudTranslationModel"', popup_html)
        self.assertIn('id="toggleAdaptiveGlossary"', popup_html)
        self.assertNotIn('id="serviceAccountFile"', popup_html)
        self.assertNotIn('id="geminiApiKey"', popup_html)
        self.assertNotIn('id="turboSttEnabled"', popup_html)
        self.assertIn("initEngineSettings", popup_js)


class ExtensionCloudControlsTests(unittest.TestCase):
    def test_background_removes_service_account_and_turbo_routes(self) -> None:
        background = _read("background.js")
        self.assertNotIn("/api/gemini/service-account", background)
        self.assertNotIn("turbo_stt_enabled", background)

    def test_popup_offers_translation_and_recording_modes_only(self) -> None:
        popup_html = _read("popup.html")
        self.assertIn('id="modeBtnNetflix"', popup_html)
        self.assertIn('id="modeBtnRecord"', popup_html)
        self.assertNotIn("modeBtnLive", popup_html)
        self.assertFalse((EXTENSION / "live-caption.js").exists())


if __name__ == "__main__":
    unittest.main()
