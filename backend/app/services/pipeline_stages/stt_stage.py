"""STT (Speech-to-Text) 파이프라인 단계 처리 모듈.

Demucs 보컬 분리, VAD 오디오 분할, Whisper MLX STT, STT 품질 평가 및 자동 재시도를 담당합니다.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import srt

from ...config import settings
from ..stt.postprocess import (
    compact_subtitle_text as _compact_text,
    count_consecutive_duplicate_runs,
    find_stt_repeat_artifacts,
    count_sequential_numeric_runs,
)
from ...utils.srt_metadata import (
    strip_srt_metadata as _strip_srt_metadata_header,
)

logger = logging.getLogger(__name__)

# ─── STT 품질 평가용 상수 ───
_TITLE_ONLY_PATTERN = r"^(?:자막|字幕|subtitles?|captions?)[\s!！?？.,、。~～\-]*$"
_QUALITY_TITLE_ONLY_RE = re.compile(_TITLE_ONLY_PATTERN, re.IGNORECASE)
_QUALITY_JUNK_COMPACT_KEYWORDS = {
    "시청해주셔서감사합니다",
    "구독과좋아요부탁드립니다",
    "자막제공",
    "thankyouforwatching",
    "subscribe",
}


def _count_consecutive_duplicate_runs(
    subtitles: list[srt.Subtitle],
    threshold: int = 3,
) -> int:
    """연속 복제 문자열 블록(반복환각) 횟수를 측정합니다."""
    return count_consecutive_duplicate_runs(subtitles, threshold=threshold)


def _measure_subtitle_gaps(
    subtitles: list[srt.Subtitle],
    threshold_seconds: float = 30.0,
) -> tuple[float, int]:
    """자막 간 긴 공백 구간(최대 공백 초, 긴 공백 수)을 계산합니다."""
    if len(subtitles) < 2:
        return 0.0, 0

    sorted_subs = sorted(subtitles, key=lambda s: s.start)
    max_gap = 0.0
    long_gap_count = 0

    for i in range(len(sorted_subs) - 1):
        gap = (sorted_subs[i + 1].start - sorted_subs[i].end).total_seconds()
        if gap > max_gap:
            max_gap = gap
        if gap >= threshold_seconds:
            long_gap_count += 1

    return max_gap, long_gap_count


def _assess_ko_subtitle_quality(subtitles: list[srt.Subtitle]) -> dict[str, float]:
    """한국어 STT 품질 점수 산출."""
    total = len(subtitles)
    if total == 0:
        return {
            "total": 0,
            "title_only": 0,
            "junk_like": 0,
            "duplicate_runs": 0,
            "numeric_sequence_runs": 0,
            "coverage_seconds": 0.0,
            "max_gap_seconds": 0.0,
            "long_gap_count": 0.0,
            "junk_ratio": 1.0,
            "score": -9999.0,
            "duration_minutes": 0.0,
            "subtitles_per_minute": 0.0,
            "coverage_ratio": 0.0,
        }

    title_only = 0
    junk_like = 0
    coverage_seconds = 0.0

    for sub in subtitles:
        text = sub.content.strip()
        if _QUALITY_TITLE_ONLY_RE.match(text):
            title_only += 1

        compact = _compact_text(text)
        if compact in _QUALITY_JUNK_COMPACT_KEYWORDS:
            junk_like += 1

        coverage_seconds += max((sub.end - sub.start).total_seconds(), 0.0)

    duplicate_runs = _count_consecutive_duplicate_runs(subtitles, threshold=3)
    # 문장 2회 반복은 threshold=3 으로 잡히지 않습니다. 간격 0.15초 이하의
    # 동일 문구는 STT 반복 산물이므로 점수에 무조건 감점합니다.
    repeat_artifacts = len(find_stt_repeat_artifacts(subtitles))
    numeric_sequence_runs = count_sequential_numeric_runs(subtitles, threshold=4)
    max_gap_seconds, long_gap_count = _measure_subtitle_gaps(subtitles, threshold_seconds=30.0)
    junk_ratio = (title_only + junk_like) / max(total, 1)
    score = (
        1000.0
        - (title_only * 120.0)
        - (junk_like * 35.0)
        - (duplicate_runs * 25.0)
        - (repeat_artifacts * 60.0)
        - (numeric_sequence_runs * 45.0)
        - (long_gap_count * 18.0)
        - (min(max_gap_seconds, 180.0) * 0.9)
        + (min(total, 4000) * 0.15)
        + (min(coverage_seconds / 60.0, 180.0) * 0.25)
    )

    duration_minutes = (subtitles[-1].end.total_seconds() - subtitles[0].start.total_seconds()) / 60.0
    return {
        "total": float(total),
        "title_only": float(title_only),
        "junk_like": float(junk_like),
        "duplicate_runs": float(duplicate_runs),
        "numeric_sequence_runs": float(numeric_sequence_runs),
        "coverage_seconds": float(coverage_seconds),
        "max_gap_seconds": float(max_gap_seconds),
        "long_gap_count": float(long_gap_count),
        "junk_ratio": float(junk_ratio),
        "score": float(score),
        "duration_minutes": float(max(duration_minutes, 0.0)),
        "subtitles_per_minute": float(total / duration_minutes) if duration_minutes > 0 else 0.0,
        "coverage_ratio": float(coverage_seconds / (duration_minutes * 60.0)) if duration_minutes > 0 else 0.0,
    }


def _assess_ko_srt_quality_file(srt_path: Path) -> dict[str, float]:
    """SRT 파일에서 품질 지표를 계산합니다."""
    try:
        content = srt_path.read_text(encoding="utf-8")
        subtitles = list(srt.parse(_strip_srt_metadata_header(content)))
    except Exception:
        return {
            "total": 0.0,
            "title_only": 0.0,
            "junk_like": 0.0,
            "duplicate_runs": 0.0,
            "numeric_sequence_runs": 0.0,
            "coverage_seconds": 0.0,
            "max_gap_seconds": 0.0,
            "long_gap_count": 0.0,
            "junk_ratio": 1.0,
            "score": -9999.0,
            "duration_minutes": 0.0,
            "subtitles_per_minute": 0.0,
            "coverage_ratio": 0.0,
        }
    return _assess_ko_subtitle_quality(subtitles)


def _should_retry_stt_quality(metrics: dict[str, float]) -> bool:
    """STT 품질 기준 미달 시 재시도 여부를 판단합니다.

    자막 수가 "기준 미만이면 재시도하지 않는다" 는 조건은 의도와 정반대입니다.
    자막이 적을수록 그 자체가 인식 실패의 신호이기 때문입니다. 원래 의도는
    "아주 짧은 오디오은 자막이 적을 수밖에 없으니 재시도하지 않는다" 였지만,
    개수 기준이라 한 회차 분량도 exempt 에 포함됐고, 실제로 77분 오디오에
    자막 85개(분당 1.2개, 커버리지 23%)가 "완료" 로 통과했습니다.
    짧은 오디오 여부는 길이로 판단합니다.
    """
    if not settings.stt_auto_retry_enabled:
        return False

    duration_minutes = float(metrics.get("duration_minutes", 0.0) or 0.0)
    # 자막이 정상적으로는 분당 15~20개 나옵니다. 이보다 극단적으로 낮으면
    # 인식이 대부분 누락된 것이므로 실패로 봅니다. 단, 아주 짧은 오디오은
    # 분당 자막 수가 원래 낮으므로 길이 하한을 둡니다 — 30초 클립에 자막
    # 1개는 정상이므로 길이를 근거로 exempt 합니다.
    if duration_minutes >= settings.stt_retry_min_per_minute_applies_after_minutes:
        if metrics.get("subtitles_per_minute", 0.0) < settings.stt_retry_min_per_minute:
            return True

    if metrics["title_only"] >= settings.stt_retry_title_line_threshold:
        return True
    if metrics["junk_ratio"] >= settings.stt_retry_junk_ratio_threshold:
        return True
    if metrics.get("duplicate_runs", 0) >= 1:
        return True
    if metrics.get("numeric_sequence_runs", 0) >= 1:
        return True
    if metrics["long_gap_count"] >= settings.stt_retry_long_gap_count_threshold:
        return True
    if metrics["max_gap_seconds"] >= settings.stt_retry_max_gap_seconds_threshold:
        return True
    return False
