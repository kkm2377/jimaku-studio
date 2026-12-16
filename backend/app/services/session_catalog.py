"""세션/자막 분류 메타데이터 유틸리티."""

from __future__ import annotations

import re
from typing import Iterable

from .glossary import parse_glossary

_PROGRAM_HINT_RE = re.compile(r"^\s*(?:프로그램|작품|show|series)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_LEADING_INDEX_RE = re.compile(r"^\s*\d+\.\s*")
_CHANNEL_SUFFIX_RE = re.compile(r"\s+\|\s+[^|]+$")
_JAPANESE_EPISODE = r"エ\s*ピ\s*ソ\s*[ーｰ-]\s*ド"
_EPISODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bEP\.?\s*(\d+)\b", re.IGNORECASE), "EP{num}"),
    (re.compile(r"\b제\s*(\d+)\s*(화|회)\b"), "제{num}{unit}"),
    (re.compile(r"\b(\d+)\s*(화|회)\b"), "{num}{unit}"),
)
_TRAILING_EPISODE_RE = re.compile(
    r"^(?P<program>.+?)\s+(?:(?:EP\.?\s*\d+)|(?:제?\s*\d+\s*(?:화|회)))(?:\s*[-:]\s*.*)?$",
    re.IGNORECASE,
)
_BRACKET_LABEL_RE = re.compile(r"\[([^\[\]]+)\]")
_EXPERIMENTAL_LABEL_KEYS = {
    "ocr 보강",
    "ocr보강",
    "타입 보정",
    "타입보정",
    "ocr assist",
    "ocr_assist",
    "ocr-assist",
}


def normalize_labels(raw: str | Iterable[str] | None) -> list[str]:
    """문자열/배열 형태의 라벨 입력을 정규화합니다."""
    if raw is None:
        return []

    values: list[str] = []
    if isinstance(raw, str):
        text = raw.replace("\n", ",").strip()
        if "#" in text and "," not in text:
            values.extend(re.findall(r"#([^\s#,]+)", text))
            residual = re.sub(r"#[^\s#,]+", "", text).strip(" ,")
            if residual:
                values.append(residual)
        else:
            values.extend(part.strip() for part in text.split(","))
    else:
        for item in raw:
            if item is None:
                continue
            if isinstance(item, str):
                values.extend(normalize_labels(item))
            else:
                values.append(str(item).strip())

    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        label = re.sub(r"\s+", " ", value.lstrip("#").strip())
        if not label:
            continue
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(label)
    return cleaned


def extract_program_name(title: str = "", context_hint: str = "") -> str:
    """제목/컨텍스트 힌트에서 프로그램명을 추출합니다."""
    for line in context_hint.splitlines():
        match = _PROGRAM_HINT_RE.match(line)
        if match:
            return _clean_program_name(match.group(1))

    # 명시적인 힌트 키워드(예: 프로그램:, 작품:)가 없더라도,
    # context_hint 전체가 단일 행이고 적당히 짧은 경우 프로그램명으로 간주합니다.
    cleaned_hint = context_hint.strip()
    if (
        cleaned_hint
        and "\n" not in cleaned_hint
        and len(cleaned_hint) <= 30
        and not parse_glossary(cleaned_hint)
    ):
        # 단일 힌트 텍스트 뒤에 회차 정보가 있으면 제거 후 프로그램명 추출
        ep_match = _TRAILING_EPISODE_RE.match(cleaned_hint)
        if ep_match:
            return _clean_program_name(ep_match.group("program"))
        return _clean_program_name(cleaned_hint)

    base_title = _clean_title(title)
    if not base_title:
        return ""

    match = _TRAILING_EPISODE_RE.match(base_title)
    if match:
        return _clean_program_name(match.group("program"))

    return _clean_program_name(base_title)


def extract_episode_label(title: str = "", context_hint: str = "") -> str:
    """제목이나 컨텍스트 힌트에서 회차 라벨을 추출합니다."""
    # 1. 제목에서 추출 시도
    base_title = _clean_title(title)
    for pattern, template in _EPISODE_PATTERNS:
        match = pattern.search(base_title)
        if match:
            num = match.group(1)
            unit = match.group(2) if match.lastindex and match.lastindex >= 2 else ""
            return template.format(num=num, unit=unit)

    # 2. 제목에 회차가 없으면 컨텍스트 힌트 라인들에서 추출 시도
    for line in context_hint.splitlines():
        for pattern, template in _EPISODE_PATTERNS:
            match = pattern.search(line)
            if match:
                num = match.group(1)
                unit = match.group(2) if match.lastindex and match.lastindex >= 2 else ""
                return template.format(num=num, unit=unit)
    return ""


def derive_catalog_fields(
    title: str = "",
    context_hint: str = "",
    labels: str | Iterable[str] | None = None,
) -> dict[str, object]:
    """세션/자막 정렬용 메타데이터를 생성합니다."""
    normalized_labels = normalize_labels(labels)

    for bracket_label in _BRACKET_LABEL_RE.findall(title):
        normalized_labels = normalize_labels([*normalized_labels, bracket_label])

    return {
        "program_name": extract_program_name(title=title, context_hint=context_hint),
        "episode_label": extract_episode_label(title=title, context_hint=context_hint),
        "labels": normalized_labels,
    }


def is_experimental_session(
    title: str = "",
    labels: str | Iterable[str] | None = None,
) -> bool:
    """OCR 보강/타입 보정 같은 실험용 세션 여부를 반환합니다."""
    normalized_labels = normalize_labels(labels)
    label_keys = {label.casefold() for label in normalized_labels}
    if label_keys & _EXPERIMENTAL_LABEL_KEYS:
        return True

    lowered_title = (title or "").casefold()
    return (
        "[ocr 보강]" in lowered_title
        or "[타입 보정]" in lowered_title
        or "[ocr assist]" in lowered_title
    )


def extract_episode_number(text: str = "") -> int | None:
    """한/일/영 다양한 OTT 포맷의 텍스트에서 에피소드 정수 번호를 추출합니다.

    지원 패턴 예:
      - '1. ＃１ ビューティバトルロワイヤル' -> 1
      - '2. メイクに宿る それぞれの物語' -> 2
      - '피의 게임 X 7화' -> 7
      - 'Bloody.Game.X.S01E07.1080p' -> 7
      - '第2話', 'EP.03', '#4', '4회', '시즌1 5부'
    """
    raw = (text or "").strip()
    if not raw:
        return None

    # 전각 문자 및 공백 정규화
    normalized = (
        raw.replace("＃", "#")
        .replace("：", ":")
        .replace("　", " ")
    )
    # 전각 숫자 변환
    trans = str.maketrans("０１２３４５６７８９", "0123456789")
    normalized = normalized.translate(trans)

    # 1. 명시적 영문/일문/한글 에피소드 표기
    patterns = [
        rf"{_JAPANESE_EPISODE}\s*0*(\d+)",
        r"에\s*피\s*소\s*드\s*0*(\d+)",
        r"(?:\b|[\._-])(?:E|EP|Episode|S\d+E)\.?\s*0*(\d+)(?:\b|[\._-])",
        r"(?:제|第)\s*0*(\d+)\s*(?:화|회|話)",
        r"(?:\b|\s)0*(\d+)\s*(?:화|회|話)",
        r"#\s*0*(\d+)(?:\b|\s|[\.:])",
        r"^\s*0*(\d+)\s*[\.:\s-]",
        r"\b(?:시즌\s*\d+\s*)?0*(\d+)\s*부\b",
    ]
    for pat in patterns:
        m = re.search(pat, normalized, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue

    return None


def calculate_title_affinity(query_title: str, session_info: dict) -> float:
    """요청된 탭 제목/비디오명과 세션 메타데이터 간의 일치도 점수를 계산합니다.

    점수 체계:
      - 에피소드 번호 완전 일치: +10,000점
      - 에피소드 번호 불일치: -5,000점
      - 유효 단어/서브스트링 일치: 단어당 +100점
    """
    if not query_title:
        return 0.0

    session_title = session_info.get("title", "")
    session_ep_label = session_info.get("episode_label", "")
    session_program = session_info.get("program_name", "")

    score = 0.0

    # 1. 에피소드 번호 매칭
    query_ep = extract_episode_number(query_title)
    session_ep = extract_episode_number(session_title) or extract_episode_number(session_ep_label)

    if query_ep is not None and session_ep is not None:
        if query_ep == session_ep:
            score += 10000.0
        else:
            score -= 5000.0
    elif query_ep is not None and session_ep is None:
        # 쿼리에는 에피소드가 있는데 세션에 에피소드가 없으면 약한 감점
        score -= 500.0

    # 2. 텍스트 일치도 매칭
    q_norm = re.sub(r"[^\w\s]", " ", query_title.lower())
    s_norm = re.sub(r"[^\w\s]", " ", (session_title + " " + session_program).lower())

    q_tokens = [tok for tok in q_norm.split() if len(tok) >= 2]
    for tok in q_tokens:
        if tok in s_norm:
            score += 100.0

    return score


def _clean_title(title: str) -> str:
    cleaned = (title or "").strip()
    if not cleaned:
        return ""
    cleaned = _LEADING_INDEX_RE.sub("", cleaned)
    cleaned = _CHANNEL_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned


def _clean_program_name(program_name: str) -> str:
    cleaned = (program_name or "").strip()
    cleaned = _LEADING_INDEX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|")
    return cleaned
