"""음성이 남아 있는 내부 자막 공백을 안전하게 보강하는 순수 유틸리티."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

import srt

from .postprocess import (
    REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    compact_subtitle_text,
    is_obvious_junk_subtitle_text,
)


@dataclass(frozen=True)
class SubtitleGap:
    """연속된 두 자막 사이의 비어 있는 시간 구간."""

    index: int
    start: float
    end: float
    speech_seconds: float = 0.0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def speech_ratio(self) -> float:
        return self.speech_seconds / self.duration if self.duration > 0 else 0.0

    def as_dict(self) -> dict[str, float | int]:
        return {
            "index": self.index,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "duration": round(self.duration, 3),
            "speech_seconds": round(self.speech_seconds, 3),
            "speech_ratio": round(self.speech_ratio, 4),
        }


def find_internal_gaps(
    subtitles: list[srt.Subtitle],
    min_gap_seconds: float,
    max_gap_seconds: float,
) -> list[SubtitleGap]:
    """자막 사이에서 설정 범위에 들어오는 내부 공백을 찾습니다."""
    if len(subtitles) < 2:
        return []

    ordered = sorted(subtitles, key=lambda sub: (sub.start, sub.end))
    gaps: list[SubtitleGap] = []
    prev_end = ordered[0].end.total_seconds()

    for sub in ordered[1:]:
        start = prev_end
        end = sub.start.total_seconds()
        duration = end - start
        if duration >= min_gap_seconds and (max_gap_seconds <= 0 or duration <= max_gap_seconds):
            gaps.append(SubtitleGap(index=len(gaps) + 1, start=start, end=end))
        prev_end = max(prev_end, sub.end.total_seconds())

    return gaps


def _speech_overlap_seconds(gap: SubtitleGap, speech_segments: list[dict]) -> float:
    overlap = 0.0
    for segment in speech_segments:
        segment_start = float(segment.get("start", 0.0))
        segment_end = float(segment.get("end", 0.0))
        overlap += max(0.0, min(gap.end, segment_end) - max(gap.start, segment_start))
    return min(overlap, gap.duration)


def select_speech_gaps(
    gaps: list[SubtitleGap],
    speech_segments: list[dict],
    min_speech_seconds: float,
    min_speech_ratio: float,
) -> list[SubtitleGap]:
    """실제 음성이 충분히 포함된 공백만 재인식 대상으로 선택합니다."""
    selected: list[SubtitleGap] = []
    for measured in measure_speech_gaps(gaps, speech_segments):
        speech_seconds = measured.speech_seconds
        if speech_seconds < min_speech_seconds:
            continue
        if measured.speech_ratio < min_speech_ratio:
            continue
        selected.append(measured)
    return selected


def measure_speech_gaps(
    gaps: list[SubtitleGap],
    speech_segments: list[dict],
) -> list[SubtitleGap]:
    """각 공백에 포함된 VAD 음성량을 계산합니다."""
    return [
        replace(gap, speech_seconds=_speech_overlap_seconds(gap, speech_segments))
        for gap in gaps
    ]


def fit_recovered_subtitles_to_gap(
    recovered: list[srt.Subtitle],
    gap: SubtitleGap,
    window_start: float,
    min_overlap_seconds: float = 0.18,
    context_hint: str = "",
    speech_segments: list[dict] | None = None,
) -> list[srt.Subtitle]:
    """짧은 재인식 결과를 전역 시간으로 옮기고 목표 공백 안으로 제한합니다."""
    fitted: list[srt.Subtitle] = []
    compact_context = compact_subtitle_text(context_hint)

    for sub in recovered:
        text = (sub.content or "").strip()
        if not text or is_obvious_junk_subtitle_text(text):
            continue
        compact_text = compact_subtitle_text(text)
        if compact_context and len(compact_text) >= 4 and compact_text in compact_context:
            continue

        global_start = window_start + sub.start.total_seconds()
        global_end = window_start + sub.end.total_seconds()
        overlap = max(0.0, min(global_end, gap.end) - max(global_start, gap.start))
        if overlap < min_overlap_seconds:
            continue
        segment_duration = max(global_end - global_start, 0.001)
        segment_center = (global_start + global_end) / 2
        if overlap / segment_duration < 0.35:
            continue
        if not (gap.start <= segment_center <= gap.end) and overlap / segment_duration < 0.80:
            continue

        start = max(global_start, gap.start)
        end = min(global_end, gap.end)
        if end <= start:
            continue
        if speech_segments is not None:
            speech_overlap = sum(
                max(
                    0.0,
                    min(end, float(segment.get("end", 0.0)))
                    - max(start, float(segment.get("start", 0.0))),
                )
                for segment in speech_segments
            )
            if speech_overlap < min_overlap_seconds:
                continue

        fitted.append(srt.Subtitle(
            index=len(fitted) + 1,
            start=timedelta(seconds=start),
            end=timedelta(seconds=end),
            content=text,
        ))

    return fitted


def merge_gap_recoveries(
    subtitles: list[srt.Subtitle],
    recovered: list[srt.Subtitle],
    duplicate_window_seconds: float = REPEAT_ARTIFACT_MAX_GAP_SECONDS,
) -> tuple[list[srt.Subtitle], list[srt.Subtitle]]:
    """기존 자막은 보존하면서 겹치지 않는 복구 자막만 병합합니다.

    같은 문구 재판정은 기계 산물 간격(0.15초 이하)에만 적용합니다.
    AGENTS.md 불변식: 인접 자막과 0.2초 이상 띄어진 같은 문구는 사람이
    되풀이한 실제 대사이므로 버리지 않습니다. 예전 1.5초 근접 기준은
    실제 반복 대사를 조용히 지웠습니다.
    """
    originals = sorted(subtitles, key=lambda sub: (sub.start, sub.end))
    accepted: list[srt.Subtitle] = []

    for candidate in sorted(recovered, key=lambda sub: (sub.start, sub.end)):
        candidate_start = candidate.start.total_seconds()
        candidate_end = candidate.end.total_seconds()
        candidate_text = compact_subtitle_text(candidate.content)
        if not candidate_text or candidate_end <= candidate_start:
            continue

        overlaps_original = any(
            min(candidate_end, original.end.total_seconds())
            - max(candidate_start, original.start.total_seconds()) > 0.05
            for original in originals
        )
        if overlaps_original:
            continue

        nearby = originals + accepted
        is_duplicate = any(
            compact_subtitle_text(other.content) == candidate_text
            and min(
                abs(candidate_start - other.end.total_seconds()),
                abs(candidate_end - other.start.total_seconds()),
            ) <= duplicate_window_seconds
            for other in nearby
        )
        if is_duplicate:
            continue

        accepted.append(candidate)

    merged = originals + accepted
    merged.sort(key=lambda sub: (sub.start, sub.end))
    normalized = [
        srt.Subtitle(
            index=index,
            start=sub.start,
            end=sub.end,
            content=sub.content.strip(),
        )
        for index, sub in enumerate(merged, 1)
    ]
    return normalized, accepted
