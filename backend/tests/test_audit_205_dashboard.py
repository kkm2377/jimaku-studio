"""Static accessibility, deployment and style contracts for the v3 Studio."""
from html.parser import HTMLParser
from pathlib import Path
import re


APP = Path(__file__).resolve().parents[1] / "app"
SCRIPT = APP / "static/studio.js"


class Dashboard(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.assets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            assert attrs["id"] not in self.ids
            self.ids[attrs["id"]] = attrs
        if tag in {"script", "link"}:
            self.assets.append(attrs.get("src") or attrs.get("href"))


def test_studio_assets_controls_and_accessibility():
    document = Dashboard()
    document.feed((APP / "templates/video_dashboard.html").read_text("utf-8"))
    assert set(document.assets) == {"/static/studio.css", "/static/studio.js"}
    ids = document.ids
    source = SCRIPT.read_text("utf-8")
    assert not set(re.findall(r"\$\('([\w-]+)'\)", source)) - ids.keys()
    assert "checked" in ids["media"] and "checked" not in ids["srt"]
    assert "multiple" in ids["files"] and "webkitdirectory" in ids["directory"]
    assert ids["track"]["role"] == "progressbar"
    assert ids["failure"]["role"] == "alert"
    assert ids["guidance"]["role"] == "status"
    assert "disabled" in ids["start"]
    for control in ("demucs", "vad", "review"):
        assert ids[control]["type"] == "checkbox" and "checked" not in ids[control]
    assert all("open" not in ids[panel] for panel in ("advanced", "logs"))
    assert "innerHTML" not in source
    css = (APP / "static/studio.css").read_text("utf-8")
    assert ":focus-visible" in css and "prefers-reduced-motion: reduce" in css
    assert "light-dark(" in css


def test_status_states_have_distinct_theme_tokens_and_keyboard_support():
    css = (APP / "static/studio.css").read_text("utf-8")
    for token in ("--err", "--ok", "--warn", "--accent", "--muted"):
        assert re.search(re.escape(token) + r":\s*light-dark\(", css)
    html = (APP / "templates/video_dashboard.html").read_text("utf-8")
    assert 'aria-label="엔진 상태 다시 확인"' in html
    assert 'aria-label="화면 테마"' in html
    assert 'type="radio" name="kind"' in html
    assert 'role="status"' in html
    assert 'tabindex="-1"' in html
    assert 'role="progressbar"' in html
    for theme in ("dark", "light"):
        assert '[data-theme="' + theme + '"]' in css
    assert 'word-break: keep-all' in css


def test_studio_paths_and_status_actions_are_wired():
    source = SCRIPT.read_text("utf-8")
    for route in ("/api/studio", "/jobs", "/retry", "/download/"):
        assert route in source
    for control in ("retry", "history", "downloads", "start", "files", "directory", "preset", "review"):
        assert control in source
    assert "scrollIntoView" in source
    assert "prefers-reduced-motion: reduce" in source
    assert "innerHTML" not in source
