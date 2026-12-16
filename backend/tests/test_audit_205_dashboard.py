"""영상 자막 대시보드(video_dashboard.html) 정적 검사.

템플릿 문자열을 읽어 접근성, 색 토큰, 상태 문구가 빠지지 않았는지 고정한다.
"""
import re
from pathlib import Path

from app.models.schemas import ProcessingStatus

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "video_dashboard.html"
HTML = TEMPLATE.read_text(encoding="utf-8")


def _style() -> str:
    return re.search(r"<style>(.*?)</style>", HTML, re.S).group(1)


def _rule(selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", _style())
    assert match, selector
    return match.group(1)


def test_진행_칩과_배지는_모드별_색_토큰을_쓴다():
    # 어두운 모드용 연한 색을 직접 박으면 밝은 모드에서 대비가 1.2~1.6:1 로 떨어진다
    for selector in (".sub-chip.done", ".sub-chip.error", ".sub-chip.pending",
                     ".status-badge.error", ".status-badge.warn", ".detail-message.warn"):
        color = re.search(r"(?<![-\w])color:\s*([^;]+);", _rule(selector)).group(1).strip()
        assert color.startswith("var(--"), (selector, color)
    for token in ("--ok-text", "--err-text", "--warn-text", "--info-text", "--on-primary"):
        assert re.search(token + r":\s*light-dark\(", _style()), token


def test_저장_버튼은_인라인_흰색_글자를_쓰지_않는다():
    button = re.search(r'<button[^>]*id="btn-save-preset"[^>]*>', HTML).group(0)
    assert "color: #fff" not in button and 'class="btn-preset save"' in button


def test_주_버튼_글자는_토큰이다():
    assert "color: var(--on-primary)" in _rule(".btn-submit")
    assert "color: var(--on-primary)" in _rule(".logo-icon")


def test_진행_카드_접근성_속성():
    assert re.search(r'id="status-panel"[^>]*role="status"[^>]*aria-live="polite"', HTML)
    assert re.search(r'role="progressbar"[^>]*aria-valuemin="0"[^>]*aria-valuemax="100"', HTML)
    assert "setAttribute('role', 'alert')" in HTML
    assert 'aria-label="동시 자막 켜기"' in HTML


def test_키보드_포커스와_움직임_줄이기():
    style = _style()
    assert "button:focus-visible" in style and "a:focus-visible" in style
    assert ".switch input:focus-visible + .slider" in style
    assert "@media (prefers-reduced-motion: reduce)" in style


def test_좁은_화면_버튼은_글자_단위로_꺾이지_않는다():
    assert "word-break: keep-all" in _rule(".btn-resume-session")


def test_폴링_연속_실패시_연결_끊김을_알린다():
    assert "POLL_FAILURE_LIMIT = 3" in HTML
    assert "서버 연결 끊김" in HTML
    assert "서버에 연결할 수 없습니다" in HTML
    assert 'id="server-status-text"' in HTML
    # 성공하면 되돌린다
    assert "noteServerSuccess()" in HTML and "'서버 연결됨'" in HTML


def test_작업을_시작하거나_복원하면_진행_카드로_스크롤한다():
    assert "function revealStatusPanel()" in HTML
    assert "prefers-reduced-motion: reduce)').matches" in HTML
    assert HTML.count("revealStatusPanel();") >= 2


def test_오류_상태는_진행률_숫자를_숨긴다():
    assert "ABORTED_STATUSES" in HTML
    assert "Math.max(20" not in HTML and "Math.min(95" not in HTML
    assert "setProgressView(null, abortedLabel)" in HTML


def test_모든_처리_상태가_한국어_배지를_가진다():
    block = re.search(r"const STATUS_BADGE_LABELS = \{(.*?)\};", HTML, re.S).group(1)
    for status in ProcessingStatus:
        assert f"'{status.value}'" in block, status.value
    assert "'canceled'" in block


def test_죽은_분기와_죽은_CSS가_없다():
    assert "fallback_occurred" not in HTML
    assert ".lang-checkbox-grid" not in HTML and ".lang-checkbox-label" not in HTML


def test_이모지가_없다():
    emoji = re.compile("[\U0001F300-\U0001FAFF☀-⛿✀-➿️]")
    # 체크·엑스 기호(✓ ✕)는 색에 기대지 않는 표시라 허용한다
    found = [c for c in emoji.findall(HTML) if c not in "✓✕"]
    assert not found, found


def test_고정된_id와_경로가_남아_있다():
    for needle in ("local-video-path-input", "local-path-status", "placed-subtitles-banner",
                   "/api/video/locate", "/api/video/from-path", 'id="btn-save-preset"'):
        assert needle in HTML, needle
