"""컨텍스트 힌트 안의 `원문=번역` 항목을 작품별 고유명사 용어집으로 해석합니다.

예) `하준=ハジュン, 서연=ソヨン` 또는 `출연자: 하준→ハジュン`
프리셋·연속 회차·Drive 동기화는 기존 컨텍스트 힌트 경로를 그대로 따릅니다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_ITEM_SEPARATOR_RE = re.compile(r"[,、，]")
_ITEM_RE = re.compile(
    r"^\s*(?:(?P<label>[^:：=→]{1,20})[:：]\s*)?"
    r"(?P<source>[^:：=→]+?)\s*(?:=>|→|=)\s*(?P<target>[^=→]+?)\s*$"
)
_MAX_TERM_CHARS = 40
_MAX_ENTRIES = 200


@dataclass(frozen=True)
class GlossaryEntry:
    source: str
    target: str


def _match_item(item: str) -> re.Match[str] | None:
    match = _ITEM_RE.match(item)
    if not match:
        return None
    source = match.group("source").strip()
    target = match.group("target").strip()
    if not source or not target:
        return None
    if len(source) > _MAX_TERM_CHARS or len(target) > _MAX_TERM_CHARS:
        return None
    return match


def parse_glossary(context_hint: str) -> list[GlossaryEntry]:
    entries: list[GlossaryEntry] = []
    seen: set[str] = set()
    for line in (context_hint or "").splitlines():
        for item in _ITEM_SEPARATOR_RE.split(line):
            match = _match_item(item)
            if not match:
                continue
            source = match.group("source").strip()
            if source in seen:
                continue
            seen.add(source)
            entries.append(GlossaryEntry(source, match.group("target").strip()))
            if len(entries) >= _MAX_ENTRIES:
                return entries
    return entries


def strip_glossary_targets(context_hint: str) -> str:
    """STT 프롬프트에는 번역 표기 없이 원문 표기만 남깁니다."""
    lines: list[str] = []
    for line in (context_hint or "").splitlines():
        items = []
        for item in _ITEM_SEPARATOR_RE.split(line):
            match = _match_item(item)
            if not match:
                items.append(item.strip())
                continue
            label = (match.group("label") or "").strip()
            source = match.group("source").strip()
            items.append(f"{label}: {source}" if label else source)
        lines.append(", ".join(part for part in items if part))
    return "\n".join(lines)


def relevant_glossary(entries: list[GlossaryEntry], texts: list[str]) -> list[GlossaryEntry]:
    """배치에 실제로 나오는 항목만 골라 프롬프트를 짧게 유지합니다."""
    joined = "\n".join(texts)
    return [entry for entry in entries if entry.source in joined]


def format_translation_glossary(entries: list[GlossaryEntry], texts: list[str]) -> str:
    selected = relevant_glossary(entries, texts)
    if not selected:
        return ""
    pairs = "; ".join(f"{entry.source} → {entry.target}" for entry in selected)
    return (
        "Always translate these names and terms exactly as listed, keeping any honorific "
        f"or particle attached to them: {pairs}. "
    )


def format_review_glossary(entries: list[GlossaryEntry]) -> str:
    if not entries:
        return ""
    pairs = "、".join(f"{entry.source}→{entry.target}" for entry in entries)
    return f"固有名詞の表記（必ずこの表記に統一）: {pairs}"
