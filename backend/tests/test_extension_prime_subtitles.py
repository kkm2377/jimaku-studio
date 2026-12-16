from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXTENSION = PROJECT_ROOT / "extension"


def _read(name: str) -> str:
    return (EXTENSION / name).read_text(encoding="utf-8")


def _function_source(source: str, name: str) -> str:
    match = re.search(rf"(?:async )?function {name}\(", source)
    assert match, name
    depth = 0
    body_start = re.compile(r"\)\s*\{").search(source, match.end()).end() - 1
    for index in range(body_start, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[match.start():index + 1]
    raise AssertionError(name)


class PrimeExtensionWiringTests(unittest.TestCase):
    def test_prime_bridge_runs_in_main_world_at_document_start(self) -> None:
        manifest = json.loads(_read("manifest.json"))
        bridge = next(entry for entry in manifest["content_scripts"] if "prime-subtitles.js" in entry["js"])
        self.assertEqual(bridge["world"], "MAIN")
        self.assertEqual(bridge["run_at"], "document_start")

    def test_background_routes_prime_detail_pages(self) -> None:
        background = _read("background.js")
        self.assertIn('prime: { name: "프라임"', background)
        self.assertIn('return { service: "prime", videoId };', _function_source(background, "_liveVideoFromUrl"))
        self.assertIn("target_language: requestedTarget,", _function_source(background, "startLiveTranslation"))
        collect = _function_source(background, "_collectPrimeSource")
        self.assertIn('type: "FETCH_PRIME_SUBTITLE"', collect)
        self.assertIn("format: track.format", collect)

    def test_popup_routes_prime_and_labels_korean_target(self) -> None:
        popup = _read("popup.js")
        self.assertIn('return "prime";', _function_source(popup, "_subtitleServiceForUrl"))
        self.assertIn("_currentLiveChoice()", _function_source(popup, "_renderLiveTranslationPreview"))
        self.assertIn("_liveTargetLanguageLabel(live.targetLanguage)", popup)

    def test_content_keeps_dual_source_across_live_updates(self) -> None:
        content = _read("content.js")
        self.assertIn("message.dualContent ?? null", content)
        self.assertIn("if (dualContent !== null || isNewSubtitle) {", content)


class LiveLanguageOptionsTests(unittest.TestCase):
    """서비스별 번역 방향: preview가 선택지를 주고 START가 선택을 받습니다."""

    def test_preview_exposes_language_options(self) -> None:
        background = _read("background.js")
        preview = _function_source(background, "previewLiveSubtitles")
        for field in ("sourceOptions", "suggestedSource", "suggestedTarget", "targetOptions"):
            self.assertIn(field, preview)

    def test_start_accepts_language_overrides(self) -> None:
        background = _read("background.js")
        start = _function_source(background, "startLiveTranslation")
        self.assertIn("sourceLanguage = \"\"", start)
        self.assertIn("targetLanguage = \"\"", start)
        self.assertIn("requestedTarget", start)
        self.assertIn("preferredSource", start)
        self.assertIn("source_language: source.sourceLanguage,", start)
        self.assertIn("target_language: requestedTarget,", start)

    def test_pick_functions_honor_preferred_source(self) -> None:
        background = _read("background.js")
        netflix_pick = _function_source(background, "_pickNetflixSourceTrack")
        self.assertIn("preferredSource", netflix_pick)
        prime_pick = _function_source(background, "_pickPrimeSourceTrack")
        self.assertIn("preferredSource", prime_pick)
        tving_collect = _function_source(background, "_collectTvingSource")
        self.assertIn("preferredSource", tving_collect)

    def test_popup_sends_and_remembers_language_choice(self) -> None:
        popup = _read("popup.js")
        self.assertIn('id="liveSourceLang"', _read("popup.html"))
        self.assertIn('id="liveTargetLang"', _read("popup.html"))
        self.assertIn("function _resolveLiveLanguageChoice", popup)
        self.assertIn("sourceLanguage: choice.source,", popup)
        self.assertIn("targetLanguage: choice.target,", popup)
        self.assertIn("liveTranslatePrefs", popup)


if __name__ == "__main__":
    unittest.main()
