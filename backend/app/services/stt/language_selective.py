"""혼합 언어 오디오에서 지정한 발화 언어만 보존하는 도우미."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

import srt

from .base import DetectedTranscription
from .postprocess import is_unambiguous_hallucination_text


SUPPORTED_SELECTIVE_LANGUAGES = {"ko", "ja", "en", "zh"}

_HANGUL_RE = re.compile(r"[가-힣]")
_KANA_RE = re.compile(r"[ぁ-ゖァ-ヺー]")
_CJK_RE = re.compile(r"[一-龯々〆ヵヶ]")
_LATIN_RE = re.compile(r"[A-Za-z]")


@dataclass(frozen=True)
class SpeechWindow:
    """원본 오디오 기준의 짧은 언어 판별 창."""

    start: float
    end: float


@dataclass(frozen=True)
class WindowTranscription:
    """판별 창과 해당 창의 자동 언어 감지 결과."""

    window: SpeechWindow
    result: DetectedTranscription


def group_speech_segments(
    segments: list[dict],
    *,
    total_duration: float,
    max_window_seconds: float = 8.0,
    max_join_gap_seconds: float = 0.5,
) -> list[SpeechWindow]:
    """VAD 발화 조각을 언어가 섞이기 어려운 짧은 창으로 묶습니다."""
    cleaned: list[SpeechWindow] = []
    for item in segments:
        start = max(0.0, float(item.get("start", 0.0)))
        end = min(total_duration, float(item.get("end", 0.0)))
        while end > start:
            part_end = min(start + max_window_seconds, end)
            cleaned.append(SpeechWindow(start=start, end=part_end))
            start = part_end
    cleaned.sort(key=lambda window: (window.start, window.end))
    if not cleaned:
        return []

    grouped: list[SpeechWindow] = []
    current_start = cleaned[0].start
    current_end = cleaned[0].end

    for segment in cleaned[1:]:
        joined_span = segment.end - current_start
        gap = segment.start - current_end
        if gap <= max_join_gap_seconds and joined_span <= max_window_seconds:
            current_end = max(current_end, segment.end)
            continue
        grouped.append(SpeechWindow(current_start, current_end))
        current_start, current_end = segment.start, segment.end

    grouped.append(SpeechWindow(current_start, current_end))
    return grouped


def fixed_fallback_windows(
    total_duration: float,
    *,
    window_seconds: float = 8.0,
) -> list[SpeechWindow]:
    """VAD를 쓸 수 없을 때 사용하는 겹치지 않는 보수적 판별 창."""
    windows: list[SpeechWindow] = []
    cursor = 0.0
    while cursor < total_duration:
        end = min(cursor + window_seconds, total_duration)
        windows.append(SpeechWindow(cursor, end))
        cursor = end
    return windows


def _script_counts(text: str) -> dict[str, int]:
    return {
        "ko": len(_HANGUL_RE.findall(text)),
        "kana": len(_KANA_RE.findall(text)),
        "cjk": len(_CJK_RE.findall(text)),
        "latin": len(_LATIN_RE.findall(text)),
    }


def _has_strong_target_text_evidence(text: str, language: str) -> bool:
    counts = _script_counts(text)
    if language == "ja":
        return counts["kana"] >= 2 and counts["ko"] == 0
    if language == "ko":
        return counts["ko"] >= 2 and counts["kana"] == 0
    if language == "zh":
        return counts["cjk"] >= 2 and counts["ko"] == 0 and counts["kana"] == 0
    if language == "en":
        return counts["latin"] >= 4 and counts["ko"] == 0 and counts["kana"] == 0
    return False


def _contradicts_target_language(text: str, language: str) -> bool:
    counts = _script_counts(text)
    visible = max(sum(counts.values()), 1)
    if language == "ja":
        return counts["ko"] >= 2 and counts["ko"] / visible >= 0.20
    if language == "ko":
        return counts["kana"] >= 2 and counts["kana"] / visible >= 0.20
    if language == "zh":
        return counts["ko"] > 0 or counts["kana"] > 0
    if language == "en":
        return counts["ko"] + counts["kana"] + counts["cjk"] >= 2
    return True


def select_target_language_windows(
    items: list[WindowTranscription],
    target_language: str,
) -> list[WindowTranscription]:
    """자동 언어 감지와 세그먼트 레벨 텍스트 검증을 결합하여 목표 언어 자막만 정밀 추출합니다."""
    if target_language not in SUPPORTED_SELECTIVE_LANGUAGES:
        raise ValueError(f"지원하지 않는 선택 언어입니다: {target_language}")

    accepted: list[WindowTranscription] = []

    for item in items:
        detected = item.result.detected_language
        valid_subs: list[srt.Subtitle] = []

        for sub in item.result.subtitles:
            content = sub.content.strip()
            if not content or is_unambiguous_hallucination_text(content):
                continue

            # 1. 윈도우 대표 언어가 목표 언어로 판정된 경우 (단, 해당 자막이 다른 언어와 모순되지 않아야 함)
            if detected == target_language and not _contradicts_target_language(content, target_language):
                valid_subs.append(sub)
            # 2. 윈도우 전체는 다른 언어로 감지되었더라도, 해당 세그먼트 텍스트가 확실한 목표 언어인 경우 (혼재 구간 구출)
            elif _has_strong_target_text_evidence(content, target_language) and not _contradicts_target_language(content, target_language):
                valid_subs.append(sub)

        if valid_subs:
            filtered_result = DetectedTranscription(
                subtitles=valid_subs,
                detected_language=detected or target_language,
                language_probability=item.result.language_probability,
            )
            accepted.append(WindowTranscription(window=item.window, result=filtered_result))

    return accepted


def merge_selected_windows(items: list[WindowTranscription]) -> list[srt.Subtitle]:
    """선택된 창의 자막을 원본 타임라인으로 복원하고 다시 번호를 매깁니다."""
    merged: list[srt.Subtitle] = []
    for item in items:
        offset = timedelta(seconds=item.window.start)
        for sub in item.result.subtitles:
            content = sub.content.strip()
            if not content:
                continue
            merged.append(srt.Subtitle(
                index=0,
                start=sub.start + offset,
                end=sub.end + offset,
                content=content,
            ))

    merged.sort(key=lambda sub: (sub.start, sub.end))
    return [
        srt.Subtitle(
            index=index,
            start=sub.start,
            end=sub.end,
            content=sub.content,
        )
        for index, sub in enumerate(merged, 1)
    ]
