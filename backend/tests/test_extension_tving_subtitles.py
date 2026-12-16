from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from datetime import timedelta
from pathlib import Path

from app.services.netflix_subtitles import parse_subtitle_document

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


class TvingSubtitleExtractionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node가 없으면 건너뜁니다")
    def test_text_track_cues_become_webvtt_the_backend_parses(self) -> None:
        content = _read("content.js")
        functions = "\n".join(
            _function_source(content, name)
            for name in ("_pickTvingTextTrack", "_formatVttTimestamp", "_getTvingSubtitles")
        )
        harness = f"""
const cues = [
  {{ startTime: 5.12, endTime: 8.45, text: "[음악: '로또 1등도 출근합니다' 주제곡]" }},
  {{ startTime: 12.3, endTime: 14.2, text: "카페 해야죠" }},
  {{ startTime: 15, endTime: 18.5, text: "진짜로\\n\\n그만둘 생각이에요?" }},
  {{ startTime: 3725.004, endTime: 3727, text: "A --> B 가자" }},
  {{ startTime: 20, endTime: 21, text: "   " }},
];
const metadata = {{ kind: "metadata", language: "", label: "id3", mode: "hidden", cues: [{{ startTime: 0, endTime: 1 }}] }};
const korean = {{ kind: "subtitles", language: "ko", label: "한국어", mode: "disabled", cues: null }};
Object.defineProperty(korean, "cues", {{ get() {{ return this.mode === "disabled" ? null : cues; }} }});
const video = {{ textTracks: [metadata, korean] }};
function pickPlaybackVideo() {{ return video; }}
function _currentLiveVideo() {{ return {{ service: "tving", videoId: "E004615360" }}; }}
function _extractPageVideoTitle() {{ return "로또 1등도 출근합니다 1화"; }}
function _currentPlaybackSeconds() {{ return 12; }}
{functions}
_getTvingSubtitles().then((result) => {{
  console.log(JSON.stringify({{ result, modeAfter: korean.mode }}));
}});
"""
        completed = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=30, check=True)
        output = json.loads(completed.stdout)
        result = output["result"]

        self.assertEqual(output["modeAfter"], "hidden")
        self.assertEqual(result["videoId"], "E004615360")
        self.assertEqual(result["subtitles"]["trackLabel"], "한국어")
        self.assertEqual(result["subtitles"]["cueCount"], 4)

        cues = parse_subtitle_document(result["subtitles"]["vttContent"], "webvtt")
        self.assertEqual(
            [cue.content for cue in cues],
            ["카페 해야죠", "진짜로\n그만둘 생각이에요?", "A → B 가자"],
        )
        self.assertEqual(cues[0].start, timedelta(seconds=12.3))
        self.assertEqual(cues[2].start, timedelta(seconds=3725.004))


class ExtensionTvingSourceTests(unittest.TestCase):
    def test_content_only_reads_subtitle_tracks_and_never_hides_shown_captions(self) -> None:
        content = _read("content.js")
        pick = _function_source(content, "_pickTvingTextTrack")
        self.assertIn('track.kind === "subtitles" || track.kind === "captions"', pick)
        read = _function_source(content, "_getTvingSubtitles")
        self.assertIn('if (track.mode === "disabled") track.mode = "hidden";', read)
        self.assertNotIn('mode = "disabled"', read)
        self.assertIn("if (message.allFrames && !_pickTvingTextTrack(pickPlaybackVideo())) return false;", content)

    def test_background_routes_tving_and_resends_when_cues_grow(self) -> None:
        background = _read("background.js")
        self.assertIn('return { service: "tving", videoId };', _function_source(background, "_liveVideoFromUrl"))
        start = _function_source(background, "startLiveTranslation")
        self.assertIn("service: target.service,", start)
        self.assertIn("video_id: target.videoId,", start)
        poll = _function_source(background, "_pollLiveTranslation")
        # 증가량별 동작은 extension/tests/live-translation-poll.test.cjs에서 실행 검증합니다.
        self.assertIn("_restartLiveTranslation(entry)", poll)
        self.assertIn('case "PREVIEW_LIVE_SUBTITLES":', background)

    def test_popup_enables_subtitle_translation_on_tving(self) -> None:
        popup_js = _read("popup.js")
        popup_html = _read("popup.html")
        self.assertIn("넷플릭스·티빙·프라임 · 즉시", popup_html)
        self.assertIn('return "tving";', _function_source(popup_js, "_subtitleServiceForUrl"))
        self.assertIn('type: "PREVIEW_LIVE_SUBTITLES"', popup_js)


if __name__ == "__main__":
    unittest.main()
