"""자막 공백 복구 (Initial gap & Internal speech gap rescue) 파이프라인 단계 모듈."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import srt

from ...config import settings
from ..audio import extract_audio_segment
from ..stt.base import STTEngine
from ..stt.gap_rescue import (
    SubtitleGap,
    find_internal_gaps,
    fit_recovered_subtitles_to_gap,
    measure_speech_gaps,
    merge_gap_recoveries,
    select_speech_gaps,
)
from ..stt.postprocess import (
    compact_subtitle_text,
    filter_junk_subtitles,
)

logger = logging.getLogger(__name__)

# 클라우드 전용에서 한 번의 실행이 공백 재인식에 쓸 수 있는 총 오디오 초입니다.
# 개수 상한(12개)만 있으면 공백 하나가 180초까지라 실행당 약 37분이 더 청구됩니다.
# 보수적으로 3분으로 둡니다. 로컬 경로에는 적용하지 않습니다.
CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS = 180.0


def _is_billed_cloud_engine(engine: STTEngine) -> bool:
    """재인식이 요청마다 과금되는 엔진인지 봅니다. 과금은 설정이 아니라 엔진이 정합니다."""
    if settings.cloud_only:
        return True
    from ..stt.google_cloud_speech import GoogleCloudSpeechEngine

    return isinstance(engine, GoogleCloudSpeechEngine)


async def rescue_initial_gap_subtitles(
    session_id: str,
    engine: STTEngine,
    stt_audio_path: Path,
    subtitles: list[srt.Subtitle],
    context_hint: str,
    language: str = "ko",
    session_cfg: dict | None = None,
    set_status_cb: callable = None,
) -> list[srt.Subtitle]:
    """초반 자막이 비는 경우 0~N초를 재인식해 헤드 자막을 보강합니다."""
    session_cfg = session_cfg or {}
    rescue_enabled = bool(session_cfg.get(
        "stt_rescue_initial_gap",
        settings.stt_rescue_initial_gap,
    ))
    rescue_gap_seconds = float(session_cfg.get(
        "stt_rescue_gap_seconds",
        settings.stt_rescue_gap_seconds,
    ))
    rescue_window_seconds = int(session_cfg.get(
        "stt_rescue_window_seconds",
        settings.stt_rescue_window_seconds,
    ))

    if not rescue_enabled:
        return subtitles

    first_start = subtitles[0].start.total_seconds() if subtitles else float("inf")
    if subtitles and first_start <= rescue_gap_seconds:
        return subtitles

    rescue_seconds = rescue_window_seconds
    if subtitles:
        rescue_seconds = max(rescue_seconds, int(first_start + 15))
    rescue_seconds = min(rescue_seconds, 180)

    if set_status_cb:
        set_status_cb(session_id, "stt_processing", "초반 구간 보정 중...")
    rescue_path = stt_audio_path.parent / f"{stt_audio_path.stem}_head_rescue.wav"

    try:
        await extract_audio_segment(
            audio_path=stt_audio_path,
            output_path=rescue_path,
            start_seconds=0,
            duration_seconds=rescue_seconds,
        )
        head_subs = await engine.transcribe(rescue_path, context_hint=context_hint, language=language)
        head_subs = filter_junk_subtitles(head_subs)

        cutoff = first_start - 0.2 if subtitles else rescue_seconds + 0.1
        head_subs = [s for s in head_subs if s.start.total_seconds() < cutoff]
        if not head_subs:
            return subtitles

        merged = head_subs + subtitles
        merged.sort(key=lambda s: (s.start.total_seconds(), s.end.total_seconds()))

        deduped: list[srt.Subtitle] = []
        for sub in merged:
            if deduped:
                prev = deduped[-1]
                dt = abs(sub.start.total_seconds() - prev.start.total_seconds())
                if dt < 0.35 and sub.content.strip() == prev.content.strip():
                    continue
            deduped.append(sub)

        result: list[srt.Subtitle] = []
        for i, sub in enumerate(deduped, 1):
            result.append(srt.Subtitle(
                index=i,
                start=sub.start,
                end=sub.end,
                content=sub.content,
            ))

        logger.info(
            f"[{session_id}] 초반 구간 보정: +{len(head_subs)}개 추가 "
            f"(첫 자막 {first_start if first_start != float('inf') else 0:.1f}s)"
        )
        return result
    except Exception as e:
        logger.warning(f"[{session_id}] 초반 구간 보정 실패(무시): {e}")
        return subtitles
    finally:
        try:
            rescue_path.unlink(missing_ok=True)
        except Exception:
            pass


def write_gap_rescue_report(session_id: str, report: dict) -> Path | None:
    """공백 진단 결과를 원자적으로 저장합니다. 실패해도 파이프라인은 계속됩니다."""
    try:
        output_dir = settings.stt_diagnostics_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{session_id}_gap_rescue.json"
        temp_path = output_path.with_suffix(".json.tmp")
        temp_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp_path.replace(output_path)
        return output_path
    except Exception as exc:
        logger.warning("[%s] 공백 복구 진단 저장 실패: %s", session_id, exc)
        return None


def _rescue_window(
    gap: SubtitleGap,
    padding: float,
    audio_duration: float | None,
) -> tuple[float, float, float]:
    """재인식 창의 (시작, 끝, 길이)를 돌려줍니다."""
    window_start = max(0.0, gap.start - padding)
    window_end = gap.end + padding
    if audio_duration:
        window_end = min(window_end, audio_duration)
    return window_start, window_end, max(0.0, window_end - window_start)


def _select_cloud_gaps_within_budget(
    gaps: list[SubtitleGap],
    *,
    max_gaps: int,
    padding: float,
    audio_duration: float | None,
) -> list[SubtitleGap]:
    """짧은 공백부터 개수 상한과 총 초 예산 안에 드는 공백만 고릅니다."""
    selected: list[SubtitleGap] = []
    used_seconds = 0.0
    for gap in sorted(gaps, key=lambda item: (item.duration, item.start)):
        if max_gaps > 0 and len(selected) >= max_gaps:
            break
        _, _, window_duration = _rescue_window(gap, padding, audio_duration)
        if used_seconds + window_duration > CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS:
            continue
        selected.append(gap)
        used_seconds += window_duration
    if len(selected) < len(gaps):
        logger.info(
            "클라우드 공백 재인식 예산: %d개 중 %d개, %.1f초 사용 (상한 %.0f초)",
            len(gaps), len(selected), used_seconds, CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS,
        )
    selected.sort(key=lambda item: item.start)
    return selected


async def rescue_internal_gap_subtitles(
    session_id: str,
    engine: STTEngine,
    raw_audio_path: Path,
    primary_audio_path: Path,
    subtitles: list[srt.Subtitle],
    context_hint: str,
    language: str,
    audio_duration: float | None,
    session_cfg: dict,
    primary_filter_diagnostics: list[dict] | None = None,
    set_status_cb: callable = None,
) -> list[srt.Subtitle]:
    """음성이 있는 내부 공백만 원본 오디오로 짧게 재인식해 보강합니다."""
    enabled = bool(session_cfg.get("stt_gap_rescue_enabled", settings.stt_gap_rescue_enabled))
    if not enabled or len(subtitles) < 2:
        return subtitles

    min_gap = float(session_cfg.get(
        "stt_gap_rescue_min_gap_seconds",
        settings.stt_gap_rescue_min_gap_seconds,
    ))
    max_gap = float(session_cfg.get(
        "stt_gap_rescue_max_gap_seconds",
        settings.stt_gap_rescue_max_gap_seconds,
    ))
    padding = float(session_cfg.get(
        "stt_gap_rescue_padding_seconds",
        settings.stt_gap_rescue_padding_seconds,
    ))
    min_speech_seconds = float(session_cfg.get(
        "stt_gap_rescue_min_speech_seconds",
        settings.stt_gap_rescue_min_speech_seconds,
    ))
    min_speech_ratio = float(session_cfg.get(
        "stt_gap_rescue_min_speech_ratio",
        settings.stt_gap_rescue_min_speech_ratio,
    ))
    max_gaps = int(session_cfg.get(
        "stt_gap_rescue_max_gaps",
        settings.stt_gap_rescue_max_gaps,
    ))

    billed_cloud = _is_billed_cloud_engine(engine)
    if billed_cloud:
        # Cloud Speech 는 요청마다 과금되므로 짧은 침묵마다 부르지 않도록
        # 최소 공백 길이와 최대 재인식 개수를 안전 상한으로 제한합니다.
        min_gap = max(min_gap, 4.0)
        if max_gaps <= 0:
            max_gaps = 12
    gaps = find_internal_gaps(subtitles, min_gap, max_gap)
    report: dict = {
        "session_id": session_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_audio": raw_audio_path.name,
        "primary_audio": primary_audio_path.name,
        "primary_used_demucs": primary_audio_path != raw_audio_path,
        "settings": {
            "min_gap_seconds": min_gap,
            "max_gap_seconds": max_gap,
            "padding_seconds": padding,
            "min_speech_seconds": min_speech_seconds,
            "min_speech_ratio": min_speech_ratio,
            "max_gaps": max_gaps,
        },
        "subtitle_count_before": len(subtitles),
        "detected_gap_count": len(gaps),
        "speech_gap_count": 0,
        "attempted_gap_count": 0,
        "rescued_gap_count": 0,
        "inserted_subtitle_count": 0,
        "primary_filtered_segments": primary_filter_diagnostics or [],
        "gaps": [],
    }

    if not gaps:
        report["subtitle_count_after"] = len(subtitles)
        write_gap_rescue_report(session_id, report)
        return subtitles

    if settings.cloud_only:
        # 라이트처럼 원본 타임라인의 빈 구간만 클라우드에서 재확인합니다.
        speech_segments = None
        speech_gaps = gaps
        report["detection"] = "subtitle_gaps"
    else:
        if set_status_cb:
            set_status_cb(session_id, "stt_processing", "중간 공백 음성 검사 중 (VAD)...")
        try:
            from ..stt.vad import get_speech_segments

            loop = asyncio.get_event_loop()
            vad_threshold = float(session_cfg.get("vad_threshold", settings.vad_threshold))
            speech_segments = await loop.run_in_executor(
                None,
                get_speech_segments,
                raw_audio_path,
                settings.vad_min_speech_duration_ms,
                settings.vad_min_silence_duration_ms,
                vad_threshold,
            )
        except Exception as exc:
            report["error"] = f"VAD failed: {exc}"
            report["subtitle_count_after"] = len(subtitles)
            write_gap_rescue_report(session_id, report)
            logger.warning("[%s] 중간 공백 VAD 실패, 기존 자막 유지: %s", session_id, exc)
            return subtitles

        speech_gaps = select_speech_gaps(
            gaps,
            speech_segments,
            min_speech_seconds=min_speech_seconds,
            min_speech_ratio=min_speech_ratio,
        )

    primary_speech_by_gap: dict[int, SubtitleGap] = {gap.index: gap for gap in speech_gaps}
    if not settings.cloud_only and primary_audio_path != raw_audio_path and primary_audio_path.exists():
        try:
            primary_speech_segments = await loop.run_in_executor(
                None,
                get_speech_segments,
                primary_audio_path,
                settings.vad_min_speech_duration_ms,
                settings.vad_min_silence_duration_ms,
                vad_threshold,
            )
            primary_speech_by_gap = {
                gap.index: gap
                for gap in measure_speech_gaps(speech_gaps, primary_speech_segments)
            }
        except Exception as exc:
            report["primary_audio_vad_error"] = str(exc)
            logger.warning("[%s] Demucs 음원 공백 VAD 비교 실패: %s", session_id, exc)

    if billed_cloud:
        # 클라우드 전용은 VAD 가 없어 speech_seconds 가 모두 0 입니다. 그래서 아래
        # 정렬은 "가장 긴 공백부터" 가 되는데, 긴 공백은 음악·광고일 가능성이 큽니다.
        # 짧은 공백부터 총 초 예산 안에서 고릅니다.
        speech_gaps = _select_cloud_gaps_within_budget(
            speech_gaps,
            max_gaps=max_gaps,
            padding=padding,
            audio_duration=audio_duration,
        )
        report["settings"]["max_total_seconds"] = CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS
    elif max_gaps > 0:
        speech_gaps = sorted(
            speech_gaps,
            key=lambda gap: (gap.speech_seconds, gap.duration),
            reverse=True,
        )[:max_gaps]
        speech_gaps.sort(key=lambda gap: gap.start)

    report["speech_gap_count"] = len(speech_gaps)
    recovered_candidates: list[srt.Subtitle] = []
    total = len(speech_gaps)

    for current, gap in enumerate(speech_gaps, 1):
        if set_status_cb:
            set_status_cb(
                session_id,
                "stt_processing",
                f"중간 공백 재인식 중 ({current}/{total})",
            )
        window_start, window_end, window_duration = _rescue_window(
            gap, padding, audio_duration,
        )
        gap_record: dict = {
            **gap.as_dict(),
            "window_start": round(window_start, 3),
            "window_end": round(window_end, 3),
            "status": "no_result",
            "inserted": [],
        }
        primary_measurement = primary_speech_by_gap.get(gap.index, gap)
        gap_record["primary_speech_seconds"] = round(primary_measurement.speech_seconds, 3)
        gap_record["primary_speech_ratio"] = round(primary_measurement.speech_ratio, 4)
        matching_filtered_segments = [
            item for item in (primary_filter_diagnostics or [])
            if min(float(item.get("global_end", 0.0)), gap.end)
            - max(float(item.get("global_start", 0.0)), gap.start) > 0.05
        ]
        gap_record["primary_filtered_segments"] = matching_filtered_segments
        if primary_audio_path != raw_audio_path and (
            primary_measurement.speech_seconds < min_speech_seconds
            or primary_measurement.speech_ratio < min_speech_ratio
        ):
            gap_record["suspected_cause"] = "demucs_speech_loss"
        elif matching_filtered_segments:
            gap_record["suspected_cause"] = "post_filter_removed"
        else:
            gap_record["suspected_cause"] = "whisper_window_miss"
        rescue_path = raw_audio_path.parent / f".{raw_audio_path.stem}_gap_{gap.index:04d}.wav"

        try:
            await extract_audio_segment(
                audio_path=raw_audio_path,
                output_path=rescue_path,
                start_seconds=window_start,
                duration_seconds=window_duration,
            )
            recovered = await engine.transcribe_rescue(
                rescue_path,
                context_hint="",
                language=language,
            )
            fitted = fit_recovered_subtitles_to_gap(
                recovered,
                gap,
                window_start=window_start,
                context_hint=context_hint,
                speech_segments=speech_segments,
            )
            if fitted:
                recovered_candidates.extend(fitted)
                gap_record["status"] = "candidate"
                gap_record["inserted"] = [
                    {
                        "start": round(sub.start.total_seconds(), 3),
                        "end": round(sub.end.total_seconds(), 3),
                        "text": sub.content,
                    }
                    for sub in fitted
                ]
            gap_record["filtered_segments"] = engine.consume_filter_diagnostics()
        except Exception as exc:
            gap_record["status"] = "error"
            gap_record["error"] = str(exc)
            logger.warning(
                "[%s] 공백 %.1f~%.1fs 재인식 실패, 건너뜀: %s",
                session_id,
                gap.start,
                gap.end,
                exc,
            )
        finally:
            try:
                rescue_path.unlink(missing_ok=True)
            except Exception:
                pass

        report["gaps"].append(gap_record)

    merged, accepted = merge_gap_recoveries(subtitles, recovered_candidates)
    accepted_keys = {
        (
            round(sub.start.total_seconds(), 3),
            round(sub.end.total_seconds(), 3),
            compact_subtitle_text(sub.content),
        )
        for sub in accepted
    }
    rescued_gap_count = 0
    for gap_record in report["gaps"]:
        accepted_for_gap = [
            item for item in gap_record.get("inserted", [])
            if (
                round(float(item["start"]), 3),
                round(float(item["end"]), 3),
                compact_subtitle_text(str(item["text"])),
            ) in accepted_keys
        ]
        gap_record["inserted"] = accepted_for_gap
        if accepted_for_gap:
            gap_record["status"] = "rescued"
            rescued_gap_count += 1
        elif gap_record.get("status") == "candidate":
            gap_record["status"] = "rejected_duplicate_or_overlap"

    report["attempted_gap_count"] = total
    report["rescued_gap_count"] = rescued_gap_count
    report["inserted_subtitle_count"] = len(accepted)
    report["subtitle_count_after"] = len(merged)
    report_path = write_gap_rescue_report(session_id, report)
    logger.info(
        "[%s] 중간 공백 복구 완료: 음성 공백 %d개 검사, %d개 구간/%d줄 보강%s",
        session_id,
        total,
        rescued_gap_count,
        len(accepted),
        f" ({report_path.name})" if report_path else "",
    )
    return merged
