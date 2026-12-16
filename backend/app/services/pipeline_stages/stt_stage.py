"""STT (Speech-to-Text) 파이프라인 단계 처리 모듈.

Demucs 보컬 분리, VAD 오디오 분할, Whisper MLX STT, STT 품질 평가 및 자동 재시도를 담당합니다.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import srt

from ...config import settings
from ..stt.base import STTEngine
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
_TITLE_ONLY_PATTERN = r"^(?:환승연애\s*4|乗り換え恋愛\s*4|transit\s*love\s*4)[\s!！?？.,、。~～\-]*$"
_QUALITY_TITLE_ONLY_RE = re.compile(_TITLE_ONLY_PATTERN, re.IGNORECASE)
_QUALITY_JUNK_COMPACT_KEYWORDS = {
    "환승연애4",
    "乗り換え恋愛4",
    "시청해주셔서감사합니다",
    "구독과좋아요부탁드립니다",
    "자막제공",
    "thankyouforwatching",
    "subscribe",
}


class GcpSpeechCreditGuardError(RuntimeError):
    """크레딧 하한선·만료 임박 가드가 Cloud Speech 호출을 멈췄을 때 냅니다.

    로컬 엔진으로 물러날 수 없는 구성(클라우드 전용 등)에서만 씁니다.
    다시 돌려도 같은 결과가 나오므로 자동 재시도 대상이 아닙니다.
    """


def can_fallback_to_local_stt() -> bool:
    """이 장비가 Cloud Speech 대신 로컬 MLX 로 전사할 수 있는지 반환합니다."""
    return not settings.cloud_only and settings.ai_enabled


def check_gcp_speech_credit_guard() -> tuple[bool, str]:
    """크레딧 가드를 평가합니다. 가드 스위치가 꺼져 있으면 항상 허용합니다."""
    if not settings.gcp_speech_auto_fallback_enabled:
        return True, ""
    from .. import gcp_lifecycle

    return gcp_lifecycle.evaluate_gcp_speech_credit_guard(
        min_credit_percent=settings.gcp_speech_min_credit_percent,
        min_days_remaining=settings.gcp_speech_min_days_remaining,
    )


# 가드 사유 문구는 "로컬 MLX로 자동 전환" 을 전제로 쓰여 있습니다.
# 전환할 수 없는 구성에서는 그 꼬리를 떼어 내고 멈춘 이유만 보여 줍니다.
# 꼬리 문구는 gcp_lifecycle 이 한 곳에서 정의하고 떼는 함수도 거기에 있습니다.
def cloud_speech_guard_stop_message(reason: str) -> str:
    """가드가 Cloud Speech 를 멈췄을 때 세션에 남길 한국어 안내문입니다."""
    from .. import gcp_lifecycle

    core = gcp_lifecycle.strip_local_switch_tail(reason)
    if not core:
        core = "GCP 크레딧 안전선 또는 무료 체험 만료일 조건"
    return (
        f"Cloud Speech 음성 인식을 멈췄습니다: {core}. "
        "녹음 파일과 이미 끝난 인식 구간은 보존했습니다. "
        "설정 탭에서 크레딧 하한선이나 만료 기준을 조정한 뒤 다시 시도하면 이어서 진행합니다."
    )


def _create_stt_engine(config: dict | None = None) -> STTEngine:
    """설정에 따라 STT 엔진 생성.

    클라우드 STT 가 quota·인증 문제로 실패했을 때 로컬 엔진으로 물러나는
    경로입니다. 여기서 고른 모델이 실제로 얼마나 빠르고 정확한지가
    돌이킬 수 없게 중요합니다 — 클라우드가 막힌 상황에서 로컬이 실시간
    배속이면, 폴백이 오히려 시간을 늘립니다.
    """
    config = config or {}
    stt_engine = "google_cloud_speech" if settings.cloud_only else config.get("stt_engine", settings.stt_engine)
    if stt_engine == "google_cloud_speech":
        if not settings.allow_gcp_free_trial_speech:
            raise ValueError(
                "Google Cloud Speech-to-Text가 비활성화되어 있습니다. "
                "로컬 MLX 전사를 사용하거나 ALLOW_GCP_FREE_TRIAL_SPEECH=true를 설정하세요."
            )
        # 가드는 로컬 엔진이 있든 없든 평가합니다. 예전에는 로컬로 물러날 수
        # 있을 때만 평가해서, 클라우드 전용에서는 크레딧이 바닥나도 계속 청구됐습니다.
        allow_cloud, guard_reason = check_gcp_speech_credit_guard()
        if not allow_cloud:
            if can_fallback_to_local_stt():
                logger.warning("STT 엔진 자동 전환: %s", guard_reason)
                from ..stt.whisper_mlx import WhisperMLXEngine

                return WhisperMLXEngine(model_size=settings.whisper_model_size)
            logger.warning("Cloud Speech 크레딧 가드로 STT 를 멈춥니다: %s", guard_reason)
            raise GcpSpeechCreditGuardError(cloud_speech_guard_stop_message(guard_reason))
        from ..stt.google_cloud_speech import GoogleCloudSpeechEngine

        cred_path = (
            settings.google_cloud_speech_credentials or settings.google_cloud_translation_credentials
        )
        project = settings.google_cloud_speech_project or settings.google_cloud_translation_project
        return GoogleCloudSpeechEngine(cred_path, project=project)
    if stt_engine == "api":
        raise ValueError(
            "OpenAI Whisper API 엔진은 제거되었습니다. 로컬 MLX 전사를 사용하세요."
        )
    model_size = config.get("whisper_model_size", settings.whisper_model_size)
    session_model = str(model_size or "")
    if session_model and session_model != settings.whisper_model_size:
        # 세션 스냅샷은 녹음 시작 시점 값이라, 그 뒤 서버 설정을 바꿔도
        # 이전 값이 이깁니다. 조용히 다른 모델로 도는 것보다 로그로 남깁니다.
        logger.warning(
            "STT 모델: 세션 스냅샷은 %r이지만 서버 설정은 %r입니다. "
            "서버 설정을 사용합니다.",
            session_model, settings.whisper_model_size,
        )
    model_size = settings.whisper_model_size
    if stt_engine == "local":
        from ..stt.whisper_local import WhisperLocalEngine
        logger.info("STT 엔진: faster-whisper (%s)", model_size)
        return WhisperLocalEngine(model_size=model_size)
    if stt_engine == "mlx":
        from ..stt.cohere_mlx import CohereMLXEngine, is_available

        if is_available():
            logger.info("STT 엔진: 한국어 Cohere Transcribe 2 · Whisper MLX 구간 복구 (%s)", model_size)
            return CohereMLXEngine(model_size=model_size)
    from ..stt.whisper_mlx import WhisperMLXEngine
    engine = WhisperMLXEngine(model_size=model_size)
    logger.info("STT 엔진: mlx-whisper (%s)", model_size)
    return engine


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
    "아주 짧은 녹음은 자막이 적을 수밖에 없으니 재시도하지 않는다" 였지만,
    개수 기준이라 한 회차 분량도 exempt 에 포함됐고, 실제로 77분 오디오에
    자막 85개(분당 1.2개, 커버리지 23%)가 "완료" 로 통과했습니다.
    짧은 녹음 여부는 길이로 판단합니다.
    """
    if not settings.stt_auto_retry_enabled:
        return False

    duration_minutes = float(metrics.get("duration_minutes", 0.0) or 0.0)
    # 자막이 정상적으로는 분당 15~20개 나옵니다. 이보다 극단적으로 낮으면
    # 인식이 대부분 누락된 것이므로 실패로 봅니다. 단, 아주 짧은 녹음은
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


def _is_stt_quality_better(candidate: dict[str, float], baseline: dict[str, float]) -> bool:
    """candidate 품질이 baseline보다 나은지 판정합니다."""
    if candidate["title_only"] != baseline["title_only"]:
        return candidate["title_only"] < baseline["title_only"]
    if candidate["junk_like"] != baseline["junk_like"]:
        return candidate["junk_like"] < baseline["junk_like"]
    if candidate["duplicate_runs"] != baseline["duplicate_runs"]:
        return candidate["duplicate_runs"] < baseline["duplicate_runs"]
    if candidate.get("numeric_sequence_runs", 0) != baseline.get("numeric_sequence_runs", 0):
        return candidate.get("numeric_sequence_runs", 0) < baseline.get("numeric_sequence_runs", 0)
    if candidate["long_gap_count"] != baseline["long_gap_count"]:
        return candidate["long_gap_count"] < baseline["long_gap_count"]
    if candidate["max_gap_seconds"] != baseline["max_gap_seconds"]:
        return candidate["max_gap_seconds"] < baseline["max_gap_seconds"]

    if candidate["score"] != baseline["score"]:
        return candidate["score"] > baseline["score"]

    return candidate["total"] > baseline["total"]
