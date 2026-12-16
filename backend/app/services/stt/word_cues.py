"""단어 타임코드를 읽을 수 있는 자막 단위로 묶습니다."""

import re
import unicodedata
from datetime import timedelta
from typing import Any

import srt

from .postprocess import REPEAT_ARTIFACT_MAX_GAP_SECONDS

_CUE_END_RE = re.compile(r"[.!?。！？][\"'」』）)]*$")
# 읽을 수 없이 짧은 자막만 늘린다. 더 늘리면 공백 복구가 찾는 실제 공백이 줄어든다.
_MIN_READABLE_CUE_SECONDS = 1.0
# 짧은 자막을 늘릴 때 다음 자막 앞에 남기는 간격. 실제 반복 대사가 0.15초 규칙에 지워지지 않게 한다.
_STRETCH_GAP_BEFORE_NEXT_SECONDS = REPEAT_ARTIFACT_MAX_GAP_SECONDS + 0.05



def _offset_seconds(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, timedelta):
        return max(0.0, value.total_seconds())
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return max(0.0, float(text))
    except ValueError as exc:
        raise ValueError(f"타임스탬프를 해석할 수 없습니다: {value!r}") from exc


def _display_units(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(char) in {"W", "F", "A"} else 1
        for char in text
    )


def _words_to_subtitles(words: list[dict[str, Any]], *, language: str) -> list[srt.Subtitle]:
    """단어 타임스탬프 목록을 가독성 있는 SRT 큐로 분할합니다."""
    subtitles: list[srt.Subtitle] = []
    cue_words: list[str] = []
    cue_start = 0.0
    cue_end = 0.0
    previous_end = 0.0
    compact_script = language in {"ja", "zh"}

    def joined_text(parts: list[str]) -> str:
        if compact_script:
            return "".join(part.strip() for part in parts).strip()
        result = ""
        for part in parts:
            token = part.strip()
            if not token:
                continue
            if not result or re.match(r"^[,.:;!?%。，、！？）」』]", token):
                result += token
            else:
                result += f" {token}"
        return result.strip()

    def flush() -> None:
        nonlocal cue_words, cue_start, cue_end
        content = joined_text(cue_words)
        if content:
            subtitles.append(
                srt.Subtitle(
                    index=len(subtitles) + 1,
                    start=timedelta(seconds=cue_start),
                    end=timedelta(seconds=max(cue_end, cue_start + 0.2)),
                    content=content,
                )
            )
        cue_words = []
        cue_start = 0.0
        cue_end = 0.0

    for word in words:
        text = str(word.get("text") or "").strip()
        if not text:
            continue
        start = _offset_seconds(word.get("start_offset"))
        end = max(start, _offset_seconds(word.get("end_offset")))
        candidate = joined_text([*cue_words, text])
        should_split_before = bool(cue_words) and (
            start - previous_end > 1.2
            or end - cue_start > 5.5
            or _display_units(candidate) > 84
        )
        if should_split_before:
            flush()
        if not cue_words:
            cue_start = start
        cue_words.append(text)
        cue_end = end
        previous_end = end
        if _CUE_END_RE.search(joined_text(cue_words)) and cue_end - cue_start >= 1.0:
            flush()

    flush()
    if not subtitles:
        raise ValueError("단어 타임스탬프에서 유효한 자막을 만들지 못했습니다.")
    _stretch_short_cues(subtitles)
    return subtitles


def _stretch_short_cues(subtitles: list[srt.Subtitle]) -> None:
    """짧은 자막의 끝 시간을 읽을 수 있는 길이까지 늘립니다.

    개수·순서·시작 시간은 그대로 두고, 다음 자막 앞에서 멈춥니다.
    """
    for idx, cue in enumerate(subtitles):
        if cue.end - cue.start >= timedelta(seconds=_MIN_READABLE_CUE_SECONDS):
            continue
        target = cue.start + timedelta(seconds=_MIN_READABLE_CUE_SECONDS)
        if idx + 1 < len(subtitles):
            limit = subtitles[idx + 1].start - timedelta(seconds=_STRETCH_GAP_BEFORE_NEXT_SECONDS)
            target = min(target, limit)
        if target > cue.end:
            cue.end = target
