"""넷플릭스 플레이어가 내려받는 텍스트 자막(WebVTT·TTML)을 SRT cue로 변환합니다."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import timedelta

import srt

MAX_SUBTITLE_DOCUMENT_CHARS = 8 * 1024 * 1024

_TTML_PARAMETER_NS = "http://www.w3.org/ns/ttml#parameter"
_VTT_TIME_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
_TTML_CLOCK_RE = re.compile(r"(\d+):(\d{2}):(\d{2})(?:([.:])(\d+))?")
_TTML_OFFSET_RE = re.compile(r"(\d+(?:\.\d+)?)(h|ms|m|s|f|t)")
_TAG_RE = re.compile(r"<[^>]+>")
_SOUND_TAG_RE = re.compile(r"\[[^\]]*\]")
_PAREN_ONLY_RE = re.compile(r"^(?:\([^)]*\)|（[^）]*）)$")
_MUSIC_RE = re.compile(r"[♪♫]")
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_SPACE_RE = re.compile(r"[ \t\u00a0]+")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def clean_cue_text(text: str) -> str:
    """청각장애인용 효과음 표기와 음악 기호를 빼고 대사만 남깁니다."""
    lines: list[str] = []
    for raw_line in _INVISIBLE_RE.sub("", text or "").splitlines():
        line = _MUSIC_RE.sub("", _SOUND_TAG_RE.sub("", raw_line))
        line = _SPACE_RE.sub(" ", line).strip()
        if not line or line in {"-", "–", "—"} or _PAREN_ONLY_RE.match(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def _vtt_seconds(value: str) -> float:
    match = _VTT_TIME_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"WebVTT 시각을 해석할 수 없습니다: {value!r}")
    hours, minutes, seconds, fraction = match.groups()
    return (
        int(hours or 0) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(fraction.ljust(3, "0")) / 1000
    )


def parse_webvtt(content: str) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    blocks = re.split(r"\n\s*\n", content.replace("\r\n", "\n").replace("\r", "\n"))
    for block in blocks:
        lines = [line for line in block.split("\n") if line.strip()]
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            continue
        start_raw, _, rest = lines[timing_index].partition("-->")
        end_raw = rest.strip().split()[0] if rest.strip() else ""
        try:
            start = _vtt_seconds(start_raw)
            end = _vtt_seconds(end_raw)
        except ValueError:
            continue
        text = html.unescape(_TAG_RE.sub("", "\n".join(lines[timing_index + 1:])))
        cues.append((start, end, text))
    return cues


def _ttml_seconds(value: str | None, tick_rate: float, frame_rate: float) -> float | None:
    if not value:
        return None
    value = value.strip()
    clock = _TTML_CLOCK_RE.fullmatch(value)
    if clock:
        hours, minutes, seconds, separator, fraction = clock.groups()
        total = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
        if fraction:
            total += int(fraction) / frame_rate if separator == ":" else float(f"0.{fraction}")
        return total
    offset = _TTML_OFFSET_RE.fullmatch(value)
    if not offset:
        raise ValueError(f"TTML 시각을 해석할 수 없습니다: {value!r}")
    amount, unit = float(offset.group(1)), offset.group(2)
    return {
        "h": amount * 3600,
        "m": amount * 60,
        "s": amount,
        "ms": amount / 1000,
        "f": amount / frame_rate,
        "t": amount / tick_rate,
    }[unit]


def _ttml_text(element: ET.Element) -> str:
    parts: list[str] = [element.text or ""]
    for child in element:
        if _local_name(child.tag) == "br":
            parts.append("\n")
        else:
            parts.append(_ttml_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def parse_ttml(content: str) -> list[tuple[float, float, str]]:
    # 넷플릭스 자막에는 DTD가 없습니다. 엔티티 확장 공격을 막기 위해 DOCTYPE 자체를 받지 않습니다.
    if re.search(r"<!DOCTYPE|<!ENTITY", content, flags=re.IGNORECASE):
        raise ValueError("DOCTYPE이 포함된 TTML 자막은 처리하지 않습니다.")
    try:
        root = ET.fromstring(content.lstrip("\ufeff").encode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError(f"TTML 자막을 해석할 수 없습니다: {exc}") from exc

    tick_rate = float(root.get(f"{{{_TTML_PARAMETER_NS}}}tickRate") or 10_000_000)
    frame_rate = float(root.get(f"{{{_TTML_PARAMETER_NS}}}frameRate") or 30)
    cues: list[tuple[float, float, str]] = []
    for element in root.iter():
        if _local_name(element.tag) != "p":
            continue
        start = _ttml_seconds(element.get("begin"), tick_rate, frame_rate)
        end = _ttml_seconds(element.get("end"), tick_rate, frame_rate)
        if end is None and start is not None:
            duration = _ttml_seconds(element.get("dur"), tick_rate, frame_rate)
            end = start + duration if duration is not None else None
        if start is None or end is None:
            continue
        cues.append((start, end, _ttml_text(element)))
    return cues


def detect_subtitle_format(content: str) -> str:
    head = content.lstrip("\ufeff \r\n\t")[:2048]
    if head.startswith("WEBVTT"):
        return "webvtt"
    if "<tt" in head:
        return "ttml"
    raise ValueError("지원하지 않는 자막 형식입니다. WebVTT 또는 TTML만 처리할 수 있습니다.")


def parse_subtitle_document(content: str, subtitle_format: str = "auto") -> list[srt.Subtitle]:
    """자막 문서를 시간순 SRT cue로 바꿉니다. 같은 시각에 나뉜 줄은 한 cue로 합칩니다."""
    if len(content) > MAX_SUBTITLE_DOCUMENT_CHARS:
        raise ValueError("자막 파일이 너무 큽니다.")
    resolved = detect_subtitle_format(content) if subtitle_format == "auto" else subtitle_format
    if resolved == "webvtt":
        raw_cues = parse_webvtt(content)
    elif resolved == "ttml":
        raw_cues = parse_ttml(content)
    else:
        raise ValueError(f"지원하지 않는 자막 형식입니다: {subtitle_format}")

    merged: dict[tuple[int, int], list[str]] = {}
    for start, end, text in raw_cues:
        cleaned = clean_cue_text(text)
        if not cleaned or end <= start:
            continue
        key = (round(start * 1000), round(end * 1000))
        lines = merged.setdefault(key, [])
        for line in cleaned.split("\n"):
            if line not in lines:
                lines.append(line)

    subtitles = [
        srt.Subtitle(
            index=index,
            start=timedelta(milliseconds=start_ms),
            end=timedelta(milliseconds=end_ms),
            content="\n".join(lines),
        )
        for index, ((start_ms, end_ms), lines) in enumerate(sorted(merged.items()), 1)
    ]
    if not subtitles:
        raise ValueError("자막 파일에서 대사를 찾지 못했습니다.")
    return subtitles
