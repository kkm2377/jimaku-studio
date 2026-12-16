"""로컬 자막 품질 파이프라인 오케스트레이터.

녹음 → Demucs/VAD → Whisper STT → 공백 복구 → KO 교정 → 번역 → JA 교정 → 품질 검사

단계별 세부 처리 로직은 ``pipeline_stages`` 패키지 하위 모듈로 관리됩니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import srt

from ..config import require_generation_enabled, settings
from .audio import (
    cleanup_chunks,
    extract_audio_segment,
    get_audio_duration,
    split_audio,
    split_audio_by_vad,
)
from .stt.base import STTEngine, merge_chunk_subtitles, save_srt
from .stt.language_selective import (
    WindowTranscription,
    fixed_fallback_windows,
    group_speech_segments,
    merge_selected_windows,
    select_target_language_windows,
)
from .stt.vad import get_speech_segments
from .stt.postprocess import (
    REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    collapse_stt_repeat_artifacts,
    filter_intro_ghost_subtitles,
    filter_junk_subtitles,
    find_consecutive_duplicate_run_positions,
    find_sequential_numeric_run_positions,
    is_unambiguous_hallucination_text,
)
from .review.factory import is_review_pipeline_enabled
from .translation.base import (
    FatalTranslationError,
    RecoverableTranslationError,
    translate_srt_file,
)
from ..utils.srt_metadata import (
    SRT_META_PREFIX as _SRT_META_PREFIX,
    extract_srt_metadata_lines as _extract_srt_meta_lines,
    srt_metadata_sidecar_path as _srt_metadata_sidecar_path,
    strip_srt_metadata as _strip_srt_metadata_header,
)
from ..utils.files import atomic_write_text
from .glossary import parse_glossary, strip_glossary_targets
from .pipeline_runtime import (
    PipelineLockTimeoutError,
    PipelineResourcePressureError,
    cleanup_ml_memory,
    clear_pipeline_activity,
    pipeline_process_lock,
    register_pipeline_activity,
    wait_for_pipeline_resources,
)

# ─── 단계별 파이프라인 모듈 임포트 ───
from .pipeline_stages.stt_stage import (
    GcpSpeechCreditGuardError,
    _assess_ko_srt_quality_file,
    _create_stt_engine,
    _is_stt_quality_better,
    _should_retry_stt_quality,
    can_fallback_to_local_stt,
    check_gcp_speech_credit_guard,
    cloud_speech_guard_stop_message,
)
from .pipeline_stages.rescue_stage import (
    rescue_initial_gap_subtitles as _rescue_initial_gap_subtitles,
    rescue_internal_gap_subtitles as _rescue_internal_gap_subtitles,
)
from .pipeline_stages.translation_stage import (
    SubtitleQualityError,
    create_translation_engine as _create_translation_engine,
    create_translation_fallback_engine as _create_translation_fallback_engine,
    is_translation_stale as _is_translation_stale_stage,
    validate_translation_artifacts as _validate_translation_artifacts_stage,
)
from .pipeline_stages.review_stage import (
    run_ja_only_review_pipeline as _run_ja_only_review_pipeline_stage,
    run_ko_correction_pipeline as _run_ko_correction_pipeline_stage,
    run_review_pipeline as _run_review_pipeline_stage,
    collect_review_skips,
)

logger = logging.getLogger(__name__)

SPEECH_UNAVAILABLE_DETAIL = (
    "Cloud Speech 가 꺼져 있어 음성 인식을 시작하지 못했습니다. "
    "설정에서 허용한 뒤 서버를 다시 시작하거나 다시 시도하세요."
)

RECOVERABLE_PIPELINE_STATUSES = {
    "recording",
    "ready",
    "waiting_stt",
    "stt_processing",
    "waiting_ko_correction",
    "translating",
    "reviewing",
    # 교정/분석 단계가 실제로 쓰는 상태입니다. 여기에 없으면 서버를 껐다
    # 켤 때 세션이 이 상태로 영구히 멈춰 아무 작업도 하지 않습니다
    # (``reviewing_ko`` 로 멈춘 채 복구되지 않은 경우가 실제로 있었습니다).
    "reviewing_ko",
    "analyzing",
    "waiting_translation",
    "waiting_review",
    "processing",
    "queued",
}

# 전역 파이프라인 락 (세션 간 순차 실행 보장)
_pipeline_lock: asyncio.Lock | None = None


def get_pipeline_lock() -> asyncio.Lock:
    global _pipeline_lock
    if _pipeline_lock is None:
        _pipeline_lock = asyncio.Lock()
    return _pipeline_lock


async def unload_ollama_model(model_name: str, base_url: str = "http://127.0.0.1:11434"):
    """이벤트 루프를 막지 않고 Ollama 모델을 메모리에서 즉시 언로드합니다."""
    import httpx
    try:
        url = f"{base_url.rstrip('/')}/api/chat"
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                url,
                json={"model": model_name, "keep_alive": 0},
            )
        if response.status_code == 200:
            logger.info(f"Ollama 모델 언로드 성공: {model_name}")
        else:
            logger.warning(f"Ollama 모델 언로드 실패 (상태 코드 {response.status_code}): {model_name}")
    except Exception as e:
        logger.warning(f"Ollama 모델 언로드 중 오류 발생: {e}")


async def _close_engine_client(engine: object | None) -> None:
    """엔진이 소유한 비동기 HTTP 연결 풀을 예외 경로에서도 닫습니다."""
    if engine is None:
        return
    close = getattr(engine, "aclose", None)
    if callable(close):
        try:
            await close()
        except Exception as exc:
            logger.warning("엔진 HTTP 클라이언트 정리 실패: %s", exc)


def _sanitize_context_hint_for_stt(context_hint: str) -> str:
    """STT 프롬프트 편향을 줄이기 위해 컨텍스트 힌트를 정제합니다."""
    if not context_hint:
        return ""
    context_hint = strip_glossary_targets(context_hint)

    _STT_CONTEXT_DROP_KEYWORDS = (
        "프로그램",
        "출연진",
        "환승연애",
        "TVING",
        "티빙",
        "남성:",
        "여성:",
        "キャスト",
    )

    lines = [line.strip() for line in context_hint.splitlines() if line.strip()]
    kept: list[str] = []

    for line in lines:
        if line.startswith("(") and line.endswith(")"):
            continue

        if ":" in line:
            label, value = line.split(":", 1)
            if any(key in label for key in ("남성", "여성", "출연자", "キャスト")):
                names_only = re.sub(r"\([^)]*\)", "", value).strip()
                if names_only:
                    kept.append(names_only)
                continue

        if any(keyword in line for keyword in _STT_CONTEXT_DROP_KEYWORDS):
            continue
        cleaned = re.sub(r"\([^)]*\)", "", line).strip()
        if cleaned:
            kept.append(cleaned)

    result = ", ".join(dict.fromkeys(kept))
    max_len = settings.stt_context_hint_max_chars
    if len(result) > max_len:
        result = result[:max_len].rsplit(",", 1)[0]
    return result


def _with_global_diagnostic_times(
    filter_diagnostics: list[dict],
    offset: float,
) -> list[dict]:
    """청크 기준 상대 타임스탬프를 전체 오디오 기준 시간으로 변환합니다."""
    if not filter_diagnostics:
        return []
    enriched: list[dict] = []
    for item in filter_diagnostics:
        local_start = float(item.get("start", 0.0))
        local_end = float(item.get("end", 0.0))
        item = {
            **item,
            "global_start": round(offset + local_start, 3),
            "global_end": round(offset + local_end, 3),
        }
        enriched.append(item)
    return enriched


# ─── SRT 메타데이터 및 체크포인트 헬퍼 ───

def _build_srt_meta_header(session_id: str) -> str:
    """SRT 첫 줄에 기록할 안전한 메타데이터 헤더 문자열을 생성한다."""
    meta = {
        "v": 1,
        "sid": session_id,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    try:
        from ..routers.recording import get_sessions
        session = get_sessions().get(session_id, {})
        for key in (
            "title",
            "url",
            "duration_seconds",
            "program_name",
            "episode_label",
            "labels",
            "recording_video_start_time_seconds",
            "subtitle_sync_offset_seconds",
        ):
            value = session.get(key)
            if value not in (None, "", []):
                meta[key] = value
    except Exception:
        pass
    return f"{_SRT_META_PREFIX}{json.dumps(meta, ensure_ascii=False)}"


def _inject_srt_metadata(srt_path: Path, session_id: str) -> None:
    """메타데이터는 sidecar에 저장하고 SRT 본문은 표준 cue로 시작하게 유지한다."""
    if not srt_path.exists() or srt_path.stat().st_size <= 0:
        return
    try:
        content = srt_path.read_text(encoding="utf-8")
        header = _build_srt_meta_header(session_id)
        payload = json.loads(header[len(_SRT_META_PREFIX):])
        atomic_write_text(
            _srt_metadata_sidecar_path(srt_path),
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        clean_content = _strip_srt_metadata_header(content).lstrip("\ufeff\r\n ")
        if clean_content != content:
            atomic_write_text(srt_path, clean_content)
        logger.debug(f"[{session_id}] SRT sidecar 메타데이터 저장 완료: {srt_path.name}")
    except Exception as exc:
        logger.warning(f"[{session_id}] SRT 메타데이터 주입 실패 (무시): {exc}")


def _sanitize_subtitle_artifact(srt_path: Path, session_id: str = "") -> int:
    """저장된 SRT에서 반복·연속 숫자·명백한 크레딧 환각을 제거합니다."""
    if not srt_path.exists() or srt_path.stat().st_size <= 0:
        return 0

    content = srt_path.read_text(encoding="utf-8")
    meta_lines = _extract_srt_meta_lines(content)
    subtitles = list(srt.parse(_strip_srt_metadata_header(content)))
    sanitized = filter_junk_subtitles(
        subtitles,
        remove_consecutive_duplicates=3,
        remove_sequential_numbers=4,
    )
    removed = len(subtitles) - len(sanitized)
    if removed <= 0:
        return 0

    body = srt.compose(sanitized)
    if meta_lines:
        body = "\n".join(meta_lines) + "\n\n" + body
    atomic_write_text(srt_path, body)
    logger.warning(
        "[%s] 반복/연속 숫자/크레딧 STT 환각 %d개 제거: %s",
        session_id or srt_path.stem,
        removed,
        srt_path.name,
    )
    return removed


def _renumber_srt_subtitles(subtitles: list[srt.Subtitle]) -> list[srt.Subtitle]:
    """SRT 번호를 1부터 다시 부여합니다.

    콘텐츠·시간은 그대로 두고 번호만 정리합니다. 위치 기준 정렬은 이미
    끝난 뒤라 번호만 바꿔도 KO/JA 대응이 깨지지 않습니다.
    """
    for number, sub in enumerate(subtitles, 1):
        sub.index = number
    return subtitles


def _write_srt_preserving_metadata(
    path: Path, meta_lines: list[str], subtitles: list[srt.Subtitle]
) -> None:
    """기존 메타데이터 헤더를 유지하면서 번호가 정리된 SRT를 저장합니다."""
    body = srt.compose(subtitles, reindex=False)
    if meta_lines:
        body = "\n".join(meta_lines) + "\n\n" + body
    atomic_write_text(path, body)


def _drop_repeat_artifact_positions(
    src_srt: Path,
    translated_paths: list[Path],
    session_id: str,
) -> int:
    """STT 반복 산물 위치를 원본과 모든 번역본에서 함께 제거합니다.

    원본의 남은 자막과 번역본의 남은 자막을 위치 기준으로 같이 지운 뒤,
    양쪽의 번호를 1부터 다시 부여합니다. 번역 게이트가 인덱스와 시간을
    함께 보기 때문에, 한쪽만 다시 부여하면 불일치가 생깁니다.
    """
    if not src_srt.exists():
        return 0
    src_content = src_srt.read_text(encoding="utf-8")
    src_meta = _extract_srt_meta_lines(src_content)
    src_subs = list(srt.parse(_strip_srt_metadata_header(src_content)))
    kept, dropped = collapse_stt_repeat_artifacts(src_subs)
    if not dropped:
        return 0
    drop = set(dropped)
    parallel_subtitles = []
    for translated_path in dict.fromkeys(translated_paths):
        if translated_path == src_srt or not translated_path.exists():
            continue
        translated_content = translated_path.read_text(encoding="utf-8")
        translated_subs = list(srt.parse(_strip_srt_metadata_header(translated_content)))
        if len(translated_subs) != len(src_subs):
            logger.warning("[%s] 번역 자막 개수가 달라 반복 정리를 건너뜁니다", session_id)
            return 0
        parallel_subtitles.append((translated_path, translated_content, translated_subs))
    _write_srt_preserving_metadata(
        src_srt, src_meta, _renumber_srt_subtitles(kept)
    )
    for translated_path, translated_content, translated_subs in parallel_subtitles:
        translated_meta = _extract_srt_meta_lines(translated_content)
        filtered = [
            sub
            for position, sub in enumerate(translated_subs)
            if position not in drop
        ]
        _write_srt_preserving_metadata(
            translated_path,
            translated_meta,
            _renumber_srt_subtitles(filtered),
        )
    logger.warning(
        "[%s] STT 반복 산물 %d개를 정리했습니다 (자막 %d개 -> %d개)",
        session_id,
        len(dropped),
        len(src_subs),
        len(kept),
    )
    return len(dropped)


def _sanitize_parallel_translation_artifacts(
    source_path: Path,
    translated_paths: list[Path],
    session_id: str,
) -> int:
    """원본의 환각 위치만 모든 언어에서 함께 제거합니다."""
    paths = [source_path, *translated_paths]
    parsed: dict[Path, tuple[list[str], list[srt.Subtitle]]] = {}
    expected_count: int | None = None
    remove_positions: set[int] = set()

    for path in paths:
        if not path.exists() or path in parsed:
            continue
        content = path.read_text(encoding="utf-8")
        subtitles = list(srt.parse(_strip_srt_metadata_header(content)))
        if expected_count is None:
            expected_count = len(subtitles)
        if len(subtitles) != expected_count:
            # 구조 불일치는 아래 품질 게이트가 명확한 오류로 보고합니다.
            return 0
        parsed[path] = (_extract_srt_meta_lines(content), subtitles)
        if path == source_path:
            remove_positions.update(
                position
                for position, sub in enumerate(subtitles)
                if is_unambiguous_hallucination_text(sub.content)
            )
            for run in find_consecutive_duplicate_run_positions(
                subtitles,
                threshold=3,
                max_gap_seconds=REPEAT_ARTIFACT_MAX_GAP_SECONDS,
            ):
                remove_positions.update(sorted(run)[1:])
            for run in find_sequential_numeric_run_positions(subtitles, threshold=4):
                remove_positions.update(run)

    if not remove_positions:
        return 0

    for path, (meta_lines, subtitles) in parsed.items():
        kept = [
            sub
            for position, sub in enumerate(subtitles)
            if position not in remove_positions
        ]
        sanitized = [
            srt.Subtitle(
                index=new_index,
                start=sub.start,
                end=sub.end,
                content=sub.content.strip(),
            )
            for new_index, sub in enumerate(kept, 1)
        ]
        body = srt.compose(sanitized, reindex=False)
        if meta_lines:
            body = "\n".join(meta_lines) + "\n\n" + body
        atomic_write_text(path, body)

    logger.warning(
        "[%s] 최종 병렬 자막에서 반복/연속 숫자 위치 %d개를 모든 언어에서 제거",
        session_id,
        len(remove_positions),
    )
    return len(remove_positions)


def _refresh_machine_capability_config(
    session_cfg: dict, session_id: str = ""
) -> dict:
    """장비 capability 에 해당하는 설정만 서버 설정으로 갱신합니다.

    번역·교정 엔진과 STT 모델은 "이 장비가 무엇을 쓸 수 있는가"의 문제이지
    회차마다 달라지는 창작 선택이 아닙니다. 그런데 세션 ``pipeline_config``
    는 녹음 시작 시점의 스냅샷이라, 그 뒤 서버 설정을 바꿔도 이전 값이 이겨
    조용히 느린 경로로 도는 일이 실제로 있었습니다. 서버를 Gemini Flash 로
    바꿔 기동했는데도 세션 스냅샷의 ``ollama`` 때문에 로컬 12B 로 번역된
    경우가 그 예입니다.

    모델 이름·배치 크기·컨텍스트 같은 창작 선택은 스냅샷을 그대로 씁니다.
    """
    refreshed = dict(session_cfg or {})
    for key in ("translation_engine", "review_engine", "whisper_model_size"):
        current = refreshed.get(key)
        server_value = getattr(settings, key, None)
        if server_value is None:
            continue
        if current and current != server_value:
            logger.info(
                "[%s] %s: 세션 스냅샷 %r → 서버 설정 %r (장비 capability)",
                session_id, key, current, server_value,
            )
        refreshed[key] = server_value
    if settings.cloud_only:
        refreshed.update(
            stt_engine="google_cloud_speech", vad_enabled=False, demucs_enabled=False,
            demucs_locked=True, review_enabled=settings.review_enabled and refreshed.get("review_enabled", True),
        )
    return refreshed


def _get_session_pipeline_config(session_id: str) -> dict:
    """세션 파일에서 파이프라인 설정을 로드합니다.

    장비 capability 키(번역·교정 엔진, STT 모델)는 여기서 서버 설정으로
    갱신해 반환합니다. 예전에는 파이프라인 본문에서만 갱신했기 때문에,
    ``review_stage`` 처럼 세션 설정을 직접 읽는 경로는 낡은 스냅샷
    (``review_engine="ollama"``)을 그대로 써서 설정이 ``gemini`` 인데도
    로컬 12B 로 조용히 떨어졌습니다. 그 결과 2시간 회차의 교정이 직렬로
    돌아갔습니다. 접근자를 한 곳으로 모으면 두 경로가 어긋날 수 없습니다.
    """
    try:
        from ..routers.recording import get_sessions
        sessions = get_sessions()
        session = sessions.get(session_id)
        if session and "pipeline_config" in session:
            return _refresh_machine_capability_config(
                session["pipeline_config"], session_id
            )
    except Exception as exc:
        logger.warning("[%s] 세션 설정 로드 실패 (기본값 사용): %s", session_id, exc)
    return {}


def get_session_status(session_id: str) -> Optional[dict]:
    from ..routers.recording import get_sessions
    sessions = get_sessions()
    return sessions.get(session_id)


def set_session_status(session_id: str, status: str, detail: str = ""):
    from ..routers.recording import update_session_status
    update_session_status(session_id, status, detail)


# ─── Checkpoint 헬퍼 ───

def _checkpoint_path(base_path: Path, stage: str) -> Path:
    return base_path.parent / f".{base_path.name}.{stage}"


def _has_checkpoint(base_path: Path, stage: str) -> bool:
    return _checkpoint_path(base_path, stage).exists()


def _set_checkpoint(base_path: Path, stage: str):
    marker = _checkpoint_path(base_path, stage)
    try:
        marker.touch(exist_ok=True)
        logger.debug(f"체크포인트 생성: {marker.name}")
    except Exception as exc:
        logger.warning(f"체크포인트 생성 실패: {marker.name}: {exc}")


def _clear_checkpoint(base_path: Path, stage: str):
    marker = _checkpoint_path(base_path, stage)
    try:
        marker.unlink(missing_ok=True)
        logger.debug(f"체크포인트 삭제: {marker.name}")
    except Exception:
        pass


def _clear_all_checkpoints(base_path: Path):
    for stage in ("corrected", "cc_hybrid", "reviewed", "review_skipped", "complete"):
        _clear_checkpoint(base_path, stage)


def _mark_review_outcome(path: Path, session_id: str, skipped: list[str]) -> None:
    """교정이 실제로 반영됐을 때만 ``reviewed`` 를 찍습니다.

    실패해도 주 결과는 게시하지만(1.7.64), ``review_skipped`` 로 구분해 두어야
    다시 시도가 교정을 재실행하고 완료 화면이 교정된 것처럼 보이지 않습니다.
    """
    if skipped:
        _clear_checkpoint(path, "reviewed")
        _set_checkpoint(path, "review_skipped")
        logger.warning("[%s] AI 교정 없이 게시합니다: %s", session_id, "; ".join(skipped))
        return
    _clear_checkpoint(path, "review_skipped")
    _set_checkpoint(path, "reviewed")


def _stt_chunk_checkpoint_path(session_id: str, index: int) -> Path:
    return (
        settings.data_dir
        / "runtime"
        / "stt_checkpoints"
        / session_id
        / f"chunk_{index:03d}.json"
    )


def _stt_checkpoint_fingerprint(
    stt_audio_path: Path,
    *,
    session_cfg: dict,
    language: str,
    context_hint: str,
    chunk_minutes: int,
    engine: STTEngine | None = None,
) -> str:
    stat = stt_audio_path.stat()
    payload = {
        "audio_path": str(stt_audio_path.resolve()),
        "audio_size": stat.st_size,
        "audio_mtime_ns": stat.st_mtime_ns,
        "stt_engine": session_cfg.get("stt_engine", settings.stt_engine),
        "model": session_cfg.get("whisper_model_size", settings.whisper_model_size),
        "language": language,
        "context_hint": context_hint,
        "chunk_minutes": chunk_minutes,
        "selective_language_enabled": bool(
            session_cfg.get("selective_language_enabled", False)
        ),
        "selective_source_language": session_cfg.get("selective_source_language"),
        "selective_window_seconds": session_cfg.get("selective_window_seconds"),
    }
    signature = getattr(engine, "checkpoint_signature", None)
    if language == "ko" and isinstance(signature, str):
        payload["local_stt_signature"] = signature
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_stt_chunk_checkpoint(
    session_id: str,
    index: int,
    fingerprint: str,
) -> tuple[list[srt.Subtitle], list[dict]] | None:
    path = _stt_chunk_checkpoint_path(session_id, index)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("fingerprint") != fingerprint:
            return None
        subtitles = [
            srt.Subtitle(
                index=int(item["index"]),
                start=timedelta(seconds=float(item["start"])),
                end=timedelta(seconds=float(item["end"])),
                content=str(item["content"]),
            )
            for item in payload.get("subtitles", [])
        ]
        diagnostics = payload.get("diagnostics", [])
        if not isinstance(diagnostics, list):
            diagnostics = []
        return subtitles, diagnostics
    except Exception as exc:
        logger.warning("[%s] STT 청크 %d 체크포인트 무시: %s", session_id, index + 1, exc)
        return None


def _save_stt_chunk_checkpoint(
    session_id: str,
    index: int,
    fingerprint: str,
    subtitles: list[srt.Subtitle],
    diagnostics: list[dict],
) -> None:
    payload = {
        "fingerprint": fingerprint,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "subtitles": [
            {
                "index": sub.index,
                "start": sub.start.total_seconds(),
                "end": sub.end.total_seconds(),
                "content": sub.content,
            }
            for sub in subtitles
        ],
        "diagnostics": diagnostics,
    }
    atomic_write_text(
        _stt_chunk_checkpoint_path(session_id, index),
        json.dumps(payload, ensure_ascii=False),
    )


def _selective_window_checkpoint_path(session_id: str, index: int) -> Path:
    return (
        settings.data_dir
        / "runtime"
        / "stt_checkpoints"
        / session_id
        / f"selective_{index:04d}.json"
    )


def _load_selective_window_checkpoint(
    session_id: str,
    index: int,
    fingerprint: str,
    window_start: float,
    window_end: float,
) -> WindowTranscription | None:
    path = _selective_window_checkpoint_path(session_id, index)
    if not path.exists():
        return None
    try:
        from .stt.base import DetectedTranscription
        from .stt.language_selective import SpeechWindow

        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("fingerprint") != fingerprint:
            return None
        if abs(float(payload.get("window_start", -1)) - window_start) > 0.01:
            return None
        if abs(float(payload.get("window_end", -1)) - window_end) > 0.01:
            return None
        subtitles = [
            srt.Subtitle(
                index=int(item["index"]),
                start=timedelta(seconds=float(item["start"])),
                end=timedelta(seconds=float(item["end"])),
                content=str(item["content"]),
            )
            for item in payload.get("subtitles", [])
        ]
        return WindowTranscription(
            window=SpeechWindow(window_start, window_end),
            result=DetectedTranscription(
                subtitles=subtitles,
                detected_language=payload.get("detected_language"),
                language_probability=payload.get("language_probability"),
            ),
        )
    except Exception as exc:
        logger.warning(
            "[%s] 선택 언어 창 %d 체크포인트 무시: %s",
            session_id,
            index + 1,
            exc,
        )
        return None


def _save_selective_window_checkpoint(
    session_id: str,
    index: int,
    fingerprint: str,
    item: WindowTranscription,
) -> None:
    payload = {
        "fingerprint": fingerprint,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "window_start": item.window.start,
        "window_end": item.window.end,
        "detected_language": item.result.detected_language,
        "language_probability": item.result.language_probability,
        "subtitles": [
            {
                "index": sub.index,
                "start": sub.start.total_seconds(),
                "end": sub.end.total_seconds(),
                "content": sub.content,
            }
            for sub in item.result.subtitles
        ],
    }
    atomic_write_text(
        _selective_window_checkpoint_path(session_id, index),
        json.dumps(payload, ensure_ascii=False),
    )


async def _is_reusable_vocal_track(
    vocal_path: Path,
    source_duration: float | None,
) -> bool:
    if not vocal_path.exists() or vocal_path.stat().st_size < 1024 * 1024:
        return False
    vocal_duration = await get_audio_duration(vocal_path)
    if vocal_duration is None or vocal_duration <= 0:
        return False
    if source_duration is None:
        return True
    return abs(vocal_duration - source_duration) <= 5.0


async def _run_selective_language_stt(
    *,
    session_id: str,
    engine: STTEngine,
    stt_audio_path: Path,
    output_path: Path,
    source_language: str,
    context_hint: str,
    session_cfg: dict,
    audio_duration: float | None,
) -> Path:
    """짧은 발화창별 자동 언어 감지 후 지정 언어의 자막만 저장합니다."""
    duration = audio_duration or await get_audio_duration(stt_audio_path)
    if not duration or duration <= 0:
        raise RuntimeError("선택 언어 자막화를 위한 오디오 길이를 확인할 수 없습니다.")

    max_window_seconds = float(session_cfg.get("selective_window_seconds", 8.0))
    if settings.cloud_only:
        windows = fixed_fallback_windows(duration, window_seconds=min(max_window_seconds, 12.0))
    else:
        try:
            set_session_status(session_id, "stt_processing", "선택 언어 음성 구간 찾는 중...")
            vad_segments = await asyncio.to_thread(
                get_speech_segments,
                stt_audio_path,
                350,
                300,
                float(session_cfg.get("selective_vad_threshold", 0.38)),
                16000,
            )
            windows = group_speech_segments(
                vad_segments,
                total_duration=duration,
                max_window_seconds=max_window_seconds,
                max_join_gap_seconds=float(
                    session_cfg.get("selective_join_gap_seconds", 0.5)
                ),
            )
        except Exception as exc:
            # 모델 자동 다운로드는 하지 않습니다. 로컬 VAD가 없으면 짧은 고정 창으로 안전하게 폴백합니다.
            logger.warning(
                "[%s] 선택 언어 VAD를 사용할 수 없어 고정 창으로 폴백: %s",
                session_id,
                exc,
            )
            windows = fixed_fallback_windows(
                duration,
                window_seconds=min(max_window_seconds, 12.0),
            )

    if not windows:
        raise RuntimeError("음성이 감지되지 않아 선택 언어 자막을 만들 수 없습니다.")

    checkpoint_fingerprint = _stt_checkpoint_fingerprint(
        stt_audio_path,
        session_cfg=session_cfg,
        language=f"selective:{source_language}",
        context_hint=context_hint,
        chunk_minutes=0,
    )
    chunks_dir = stt_audio_path.parent / f"{stt_audio_path.stem}_selective_chunks"
    chunks_dir.mkdir(exist_ok=True)
    results: list[WindowTranscription] = []

    for index, window in enumerate(windows):
        checkpoint = _load_selective_window_checkpoint(
            session_id,
            index,
            checkpoint_fingerprint,
            window.start,
            window.end,
        )
        if checkpoint is not None:
            results.append(checkpoint)
            continue

        await wait_for_pipeline_resources(
            session_id,
            stage=f"선택 언어 판별 {index + 1}/{len(windows)}",
        )
        if index > 0:
            # 창 하나마다 Cloud 요청이 나가므로 일반 경로처럼 가드를 다시 봅니다.
            engine, guard_reason = await _recheck_cloud_speech_guard(engine, session_id)
            if guard_reason:
                _record_stt_engine_switch(
                    session_id,
                    at_chunk=index + 1,
                    total_chunks=len(windows),
                    reason=guard_reason,
                )
        set_session_status(
            session_id,
            "stt_processing",
            f"선택 언어 판별 중 ({index + 1}/{len(windows)})",
        )
        chunk_path = chunks_dir / f"language_window_{index:04d}.wav"
        await extract_audio_segment(
            stt_audio_path,
            chunk_path,
            window.start,
            window.end - window.start,
        )
        detected = await engine.transcribe_with_language_detection(
            chunk_path,
            context_hint=context_hint,
        )
        item = WindowTranscription(window=window, result=detected)
        _save_selective_window_checkpoint(
            session_id,
            index,
            checkpoint_fingerprint,
            item,
        )
        results.append(item)

    if results and all(item.result.detected_language is None for item in results):
        if not can_fallback_to_local_stt():
            # 클라우드 전용 장비는 로컬 엔진으로 바꿀 수 없으므로 따를 수 있는 안내만 합니다.
            raise RuntimeError(
                "음성 인식 결과에서 언어를 판별하지 못해 선택 언어 자막을 만들 수 없습니다. "
                "선택 언어 자막을 끄고 다시 시도해 주세요."
            )
        raise RuntimeError(
            "현재 STT 엔진은 선택 언어 자동 판별을 지원하지 않습니다. "
            "mlx-whisper 또는 faster-whisper 엔진을 사용해 주세요."
        )

    selected = select_target_language_windows(results, source_language)
    subtitles = merge_selected_windows(selected)
    subtitles = filter_junk_subtitles(
        subtitles,
        remove_hallucinations=True,
        remove_consecutive_duplicates=3,
        remove_sequential_numbers=4,
    )
    if bool(session_cfg.get("stt_intro_guard_enabled", settings.stt_intro_guard_enabled)):
        subtitles = filter_intro_ghost_subtitles(
            subtitles,
            intro_window_seconds=float(session_cfg.get(
                "stt_intro_guard_seconds",
                settings.stt_intro_guard_seconds,
            )),
            isolated_gap_seconds=float(session_cfg.get(
                "stt_intro_isolated_gap_seconds",
                settings.stt_intro_isolated_gap_seconds,
            )),
        )

    save_srt(subtitles, output_path)
    logger.info(
        "[%s] 선택 언어 STT 완료: %s 창 %d/%d개 채택, 자막 %d개",
        session_id,
        source_language,
        len(selected),
        len(results),
        len(subtitles),
    )
    try:
        cleanup_chunks(chunks_dir)
    except Exception as exc:
        logger.warning("[%s] 선택 언어 임시 파일 정리 실패: %s", session_id, exc)
    return output_path


def _is_cloud_speech_engine(engine: object) -> bool:
    return type(engine).__name__ == "GoogleCloudSpeechEngine"


def _record_stt_engine_switch(
    session_id: str,
    *,
    at_chunk: int,
    total_chunks: int,
    reason: str,
) -> str:
    """Cloud→MLX 전환을 세션에 남기고 진행 문구에 붙일 짧은 표시를 돌려줍니다.

    전환 사유를 상태 문구로만 남기면 다음 청크의 진행 문구가 바로 덮어씁니다.
    완료 뒤에도 결과가 두 엔진으로 섞였다는 사실을 알 수 있게 세션 필드로 둡니다.
    """
    try:
        from ..routers.recording import _save_sessions, get_sessions

        session = get_sessions().get(session_id)
        if session is not None:
            session["stt_engine_switch"] = {
                "from": "google_cloud_speech",
                "to": "mlx_whisper",
                "at_chunk": at_chunk,
                "total_chunks": total_chunks,
                "reason": reason,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            _save_sessions()
    except Exception as exc:
        logger.warning("[%s] STT 엔진 전환 기록 실패(계속 진행): %s", session_id, exc)
    return f"{at_chunk}번째 구간부터 로컬 MLX로 전환됨"


async def _recheck_cloud_speech_guard(
    engine: STTEngine,
    session_id: str,
) -> tuple[STTEngine, str]:
    """청크 사이에서 Cloud Speech 크레딧 가드를 다시 평가합니다.

    로컬 MLX 를 쓸 수 있으면 MLX 엔진과 전환 사유를 돌려줍니다.
    쓸 수 없으면(클라우드 전용 등) 닫힌 쪽으로 실패합니다. 이미 끝난
    청크 체크포인트는 남아 있으므로 설정을 바꾼 뒤 재시도하면 이어집니다.
    """
    if not _is_cloud_speech_engine(engine):
        return engine, ""
    allow_cloud, guard_reason = check_gcp_speech_credit_guard()
    if allow_cloud:
        return engine, ""
    if can_fallback_to_local_stt():
        logger.warning("[%s] %s", session_id, guard_reason)
        from .stt.whisper_mlx import WhisperMLXEngine

        await _close_engine_client(engine)
        return WhisperMLXEngine(model_size=settings.whisper_model_size), guard_reason
    logger.warning("[%s] Cloud Speech 크레딧 가드로 STT 를 멈춥니다: %s", session_id, guard_reason)
    raise GcpSpeechCreditGuardError(cloud_speech_guard_stop_message(guard_reason))


# ─── 파이프라인 단계별 메인 엔트리 포인트 ───

async def run_stt_pipeline(
    session_id: str,
    audio_path: Path,
    force_demucs_enabled: bool | None = None,
    language: str = "ko",
) -> Path:
    """STT (Speech-to-Text) 파이프라인 실행."""
    # _get_session_pipeline_config 이 장비 capability 키를 서버 설정으로
    # 갱신해 주므로 여기서 다시 갱신하면 같은 사실이 중복 로그로 남습니다.
    session_cfg = _get_session_pipeline_config(session_id)
    if force_demucs_enabled is not None:
        session_cfg = {**session_cfg, "demucs_enabled": force_demucs_enabled}

    set_session_status(session_id, "stt_processing", "음성 처리 준비 중...")

    engine = _create_stt_engine(session_cfg)
    requested_stt_engine = (
        "google_cloud_speech"
        if settings.cloud_only
        else session_cfg.get("stt_engine", settings.stt_engine)
    )
    if (
        requested_stt_engine == "google_cloud_speech"
        and type(engine).__name__ == "WhisperMLXEngine"
    ):
        # 엔진 생성 시점에 크레딧 가드가 MLX 로 바꾼 경우입니다.
        _record_stt_engine_switch(
            session_id,
            at_chunk=1,
            total_chunks=0,
            reason="Cloud Speech 크레딧 가드(하한선 또는 만료 임박)",
        )

    context_hint = _session_context_hint(session_id)
    sanitized_context_hint = _sanitize_context_hint_for_stt(context_hint)

    output_dir = settings.data_dir / "subtitles" / language
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{audio_path.stem}.srt"

    audio_duration = await get_audio_duration(audio_path)
    logger.info(
        f"[{session_id}] STT 파이프라인 시작: audio={audio_path.name}, "
        f"duration={(audio_duration or 0.0):.1f}s, engine={type(engine).__name__}, "
        f"demucs={session_cfg.get('demucs_enabled', settings.demucs_enabled)}, "
        f"vad={session_cfg.get('vad_enabled', settings.vad_enabled)}"
    )

    stt_audio_path = audio_path
    demucs_enabled = session_cfg.get("demucs_enabled", settings.demucs_enabled)
    is_cloud_speech = type(engine).__name__ == "GoogleCloudSpeechEngine"
    if is_cloud_speech and demucs_enabled:
        logger.info(
            "[%s] Cloud Speech V2(chirp_3) 사용 중 — 로컬 Demucs 보컬 분리를 건너뜁니다.",
            session_id,
        )
        demucs_enabled = False
    demucs_safe_mode = session_cfg.get("demucs_safe_mode", settings.demucs_safe_mode)
    max_audio_minutes = session_cfg.get("demucs_max_audio_minutes", settings.demucs_max_audio_minutes)
    hard_max_audio_minutes = settings.demucs_hard_max_audio_minutes
    effective_max_audio_minutes = min(max_audio_minutes, hard_max_audio_minutes)
    exceeds_safe_limit = (
        (demucs_safe_mode or (
            audio_duration is not None
            and audio_duration > (hard_max_audio_minutes * 60)
        ))
        and audio_duration is not None
        and audio_duration > (effective_max_audio_minutes * 60)
    )

    vocal_path = audio_path.parent / f"{audio_path.stem}_vocals.wav"
    reusable_vocals = (
        demucs_enabled
        and await _is_reusable_vocal_track(vocal_path, audio_duration)
    )

    if reusable_vocals:
        stt_audio_path = vocal_path
        logger.info(
            "[%s] 검증된 Demucs 보컬 트랙 재사용: %s",
            session_id,
            vocal_path.name,
        )
    elif demucs_enabled and not exceeds_safe_limit:
        # Demucs 는 "있으면 더 좋은" 선택지이지 전제조건이 아닙니다. 실패하거나
        # 타임아웃 나면 원본 오디오로 진행해야 합니다. 예외를 그대로 올리면
        # 2시간짜리 녹음 파이프라인 전체가 죽고, 일시 오류로 분류돼 25분짜리
        # Demucs 를 4회나 재시도하며 100분을 버립니다.
        try:
            await wait_for_pipeline_resources(session_id, stage="Demucs")
        except PipelineResourcePressureError as exc:
            logger.warning(
                "[%s] 메모리 부족으로 Demucs 를 건너뛰고 원본 오디오로 진행합니다: %s",
                session_id,
                exc,
            )
            set_session_status(
                session_id,
                "stt_processing",
                "메모리 부족으로 보컬 분리를 건너뛰고 원본 오디오로 인식합니다...",
            )
        else:
            set_session_status(session_id, "stt_processing", "보컬 분리 중 (Demucs)...")
            from .audio import separate_vocals
            vocal_chunk_minutes = session_cfg.get("demucs_chunk_minutes", settings.demucs_chunk_minutes)
            demucs_device = session_cfg.get("demucs_device", settings.demucs_device)
            demucs_model = session_cfg.get("demucs_model", settings.demucs_model)
            demucs_timeout = session_cfg.get("demucs_timeout_seconds", settings.demucs_timeout_seconds)

            try:
                separated = await separate_vocals(
                    audio_path=audio_path,
                    output_path=vocal_path,
                    chunk_minutes=vocal_chunk_minutes,
                    device_preference=demucs_device,
                    model_name=demucs_model,
                    timeout_seconds=demucs_timeout,
                )
            except Exception as exc:
                logger.warning(
                    "[%s] Demucs 보컬 분리 실패(%s), 원본 오디오로 계속 인식합니다.",
                    session_id,
                    exc,
                )
                # 부분 출력 파일은 재사용 검사를 통과할 수 있으므로 제거합니다.
                vocal_path.unlink(missing_ok=True)
                set_session_status(
                    session_id,
                    "stt_processing",
                    "보컬 분리 실패 — 원본 오디오로 계속 인식합니다...",
                )
            else:
                if separated and separated.exists():
                    stt_audio_path = separated
                    logger.info(f"[{session_id}] Demucs 보컬 분리 성공, STT 입력으로 사용: {separated.name}")
                else:
                    logger.warning(f"[{session_id}] Demucs 보컬 분리 실패, 원본 오디오 사용")
                    vocal_path.unlink(missing_ok=True)
    elif demucs_enabled and exceeds_safe_limit:
        logger.info(
            f"[{session_id}] Demucs safe mode 활성화: 오디오 길이({audio_duration / 60:.1f}분)가 "
            f"제한({effective_max_audio_minutes}분)을 초과하여 Demucs를 스킵합니다."
        )

    if bool(session_cfg.get("selective_language_enabled", False)):
        return await _run_selective_language_stt(
            session_id=session_id,
            engine=engine,
            stt_audio_path=stt_audio_path,
            output_path=srt_path,
            source_language=language,
            context_hint=sanitized_context_hint,
            session_cfg=session_cfg,
            audio_duration=await get_audio_duration(stt_audio_path),
        )

    use_vad = session_cfg.get("vad_enabled", settings.vad_enabled)
    requested_chunk_mins = session_cfg.get("audio_chunk_minutes", settings.audio_chunk_minutes)
    chunk_mins = min(requested_chunk_mins, settings.stt_safe_max_chunk_minutes)
    if chunk_mins != requested_chunk_mins:
        logger.warning(
            "[%s] STT 청크 크기를 안전 상한에 맞춰 %s분 → %s분으로 조정합니다.",
            session_id,
            requested_chunk_mins,
            chunk_mins,
        )

    if use_vad:
        vad_threshold = session_cfg.get("vad_threshold", settings.vad_threshold)
        vad_segments = await asyncio.to_thread(
            get_speech_segments,
            stt_audio_path,
            500,
            300,
            vad_threshold,
            16000,
        )
        chunk_paths_with_offsets = await split_audio_by_vad(
            stt_audio_path,
            vad_segments=vad_segments,
            total_duration=audio_duration or await get_audio_duration(stt_audio_path) or 0.0,
            target_chunk_minutes=chunk_mins,
        )
        if not chunk_paths_with_offsets:
            chunk_paths = await split_audio(stt_audio_path, chunk_minutes=chunk_mins)
            chunk_paths_with_offsets = [
                (path, i * chunk_mins * 60.0)
                for i, path in enumerate(chunk_paths)
            ]
            use_vad = False
    else:
        chunk_paths = await split_audio(stt_audio_path, chunk_minutes=chunk_mins)
        chunk_paths_with_offsets = [
            (path, i * chunk_mins * 60.0)
            for i, path in enumerate(chunk_paths)
        ]

    total_chunks = len(chunk_paths_with_offsets)
    logger.info(f"[{session_id}] 오디오 분할 완료: {total_chunks}개 청크 (use_vad={use_vad})")

    chunk_subtitles: list[tuple[int, list[srt.Subtitle]]] = []
    primary_filter_diagnostics: list[dict] = []
    checkpoint_fingerprint = _stt_checkpoint_fingerprint(
        stt_audio_path,
        session_cfg=session_cfg,
        language=language,
        context_hint=sanitized_context_hint,
        chunk_minutes=chunk_mins,
        engine=engine,
    )

    engine_switch_note = ""
    for idx, (chunk_path, offset) in enumerate(chunk_paths_with_offsets):
        checkpoint = _load_stt_chunk_checkpoint(
            session_id,
            idx,
            checkpoint_fingerprint,
        )
        if checkpoint is not None:
            subs, diagnostics = checkpoint
            chunk_subtitles.append((idx, subs))
            if diagnostics:
                primary_filter_diagnostics.extend(
                    _with_global_diagnostic_times(diagnostics, offset)
                )
            logger.info(
                "[%s] STT 청크 체크포인트 재사용 (%d/%d)",
                session_id,
                idx + 1,
                total_chunks,
            )
            continue

        await wait_for_pipeline_resources(
            session_id,
            stage=f"STT 청크 {idx + 1}/{total_chunks}",
        )
        can_auto_fallback_to_mlx = (
            _is_cloud_speech_engine(engine)
            and can_fallback_to_local_stt()
            and settings.gcp_speech_auto_fallback_enabled
        )
        if idx > 0:
            # 클라우드 전용이면 여기서 멈춥니다. 끝난 청크 체크포인트는 남습니다.
            engine, guard_reason = await _recheck_cloud_speech_guard(engine, session_id)
            if guard_reason:
                engine_switch_note = _record_stt_engine_switch(
                    session_id,
                    at_chunk=idx + 1,
                    total_chunks=total_chunks,
                    reason=guard_reason,
                )
                can_auto_fallback_to_mlx = False

        progress_detail = f"STT 인식 중 ({idx + 1}/{total_chunks})"
        if engine_switch_note:
            progress_detail += f" — {engine_switch_note}"
        set_session_status(session_id, "stt_processing", progress_detail)
        try:
            subs = await engine.transcribe(
                chunk_path,
                context_hint=sanitized_context_hint,
                language=language,
            )
        except Exception as exc:
            from .stt.google_cloud_speech import CloudSpeechStoppedError

            if can_auto_fallback_to_mlx and isinstance(exc, CloudSpeechStoppedError):
                logger.warning(
                    "[%s] Cloud Speech 실패로 로컬 MLX(%s)로 자동 전환합니다: %s",
                    session_id,
                    settings.whisper_model_size,
                    exc,
                )
                set_session_status(
                    session_id,
                    "stt_processing",
                    f"Cloud Speech 오류 — 로컬 MLX로 자동 전환 중 ({idx + 1}/{total_chunks})",
                )
                from .stt.whisper_mlx import WhisperMLXEngine

                engine_switch_note = _record_stt_engine_switch(
                    session_id,
                    at_chunk=idx + 1,
                    total_chunks=total_chunks,
                    reason=f"Cloud Speech 실패: {exc}",
                )
                await _close_engine_client(engine)
                engine = WhisperMLXEngine(model_size=settings.whisper_model_size)
                can_auto_fallback_to_mlx = False
                subs = await engine.transcribe(
                    chunk_path,
                    context_hint=sanitized_context_hint,
                    language=language,
                )
            else:
                raise
        diagnostics = engine.consume_filter_diagnostics()
        if diagnostics:
            primary_filter_diagnostics.extend(
                _with_global_diagnostic_times(diagnostics, offset)
            )
        _save_stt_chunk_checkpoint(
            session_id,
            idx,
            checkpoint_fingerprint,
            subs,
            diagnostics,
        )
        chunk_subtitles.append((idx, subs))

    set_session_status(session_id, "stt_processing", "STT 청크 결과 병합 중...")
    chunk_subtitles.sort(key=lambda item: item[0])
    chunk_offsets = {
        idx: offset
        for idx, (_, offset) in enumerate(chunk_paths_with_offsets)
    }
    merge_inputs = [
        (idx, chunk_offsets[idx], subs)
        for idx, subs in chunk_subtitles
    ]
    all_subtitles = merge_chunk_subtitles(
        merge_inputs,
        overlap_seconds=0.0 if use_vad else 30.0,
    )

    # 공백 재인식도 Cloud Speech 를 부르므로 가드를 다시 봅니다. 재인식은
    # 보조 단계라서 막히면 건너뛰기만 하고 주 전사 결과는 그대로 씁니다.
    rescue_guard_reason = ""
    if _is_cloud_speech_engine(engine):
        allow_rescue, rescue_guard_reason = check_gcp_speech_credit_guard()
        if allow_rescue:
            rescue_guard_reason = ""
    if rescue_guard_reason:
        logger.warning(
            "[%s] 크레딧 가드로 공백 재인식을 건너뜁니다(주 전사 결과 유지): %s",
            session_id,
            rescue_guard_reason,
        )
    else:
        all_subtitles = await _rescue_initial_gap_subtitles(
            session_id=session_id,
            engine=engine,
            stt_audio_path=stt_audio_path,
            subtitles=all_subtitles,
            context_hint=sanitized_context_hint,
            language=language,
            session_cfg=session_cfg,
            set_status_cb=set_session_status,
        )

        all_subtitles = await _rescue_internal_gap_subtitles(
            session_id=session_id,
            engine=engine,
            raw_audio_path=audio_path,
            primary_audio_path=stt_audio_path,
            subtitles=all_subtitles,
            context_hint=sanitized_context_hint,
            language=language,
            audio_duration=audio_duration,
            session_cfg=session_cfg,
            primary_filter_diagnostics=primary_filter_diagnostics,
            set_status_cb=set_session_status,
        )

    if bool(session_cfg.get(
        "stt_intro_guard_enabled",
        settings.stt_intro_guard_enabled,
    )):
        all_subtitles = filter_intro_ghost_subtitles(
            all_subtitles,
            intro_window_seconds=float(session_cfg.get(
                "stt_intro_guard_seconds",
                settings.stt_intro_guard_seconds,
            )),
            isolated_gap_seconds=float(session_cfg.get(
                "stt_intro_isolated_gap_seconds",
                settings.stt_intro_isolated_gap_seconds,
            )),
        )

    all_subtitles = filter_junk_subtitles(
        all_subtitles,
        remove_consecutive_duplicates=3,
        remove_sequential_numbers=4,
    )

    save_srt(all_subtitles, srt_path)
    logger.info(f"[{session_id}] STT 완료: {srt_path.name} ({len(all_subtitles)}개 자막)")

    try:
        chunk_files = [path for path, _ in chunk_paths_with_offsets]
        if chunk_files:
            cleanup_chunks(chunk_files[0].parent)
    except Exception as e:
        logger.warning(f"[{session_id}] STT 청크 정리 실패: {e}")

    if settings.cloud_only:
        return srt_path

    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        elif hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
            torch.mps.empty_cache()
        logger.info(f"[{session_id}] Metal 캐시 메모리 초기화 완료 (STT 완료 후 OOM 방지)")
    except Exception as e:
        logger.debug(f"Metal cache clear skipped: {e}")

    return srt_path


def _session_context_hint(session_id: str) -> str:
    try:
        from ..routers.recording import get_sessions
        return str(get_sessions().get(session_id, {}).get("context_hint") or "")
    except Exception:
        return ""


async def run_translation_pipeline(
    session_id: str,
    input_srt_path: Path,
    src_lang: str = "ko",
    tgt_lang: str = "ja",
) -> Path:
    """번역 파이프라인 실행."""
    from .translation.ollama import LANG_NAME_MAP
    src_name = LANG_NAME_MAP.get(src_lang, src_lang)
    tgt_name = LANG_NAME_MAP.get(tgt_lang, tgt_lang)

    set_session_status(session_id, "translating", f"{src_name} -> {tgt_name} 번역 시작...")

    session_cfg = _refresh_machine_capability_config(
        _get_session_pipeline_config(session_id), session_id
    )
    glossary = parse_glossary(_session_context_hint(session_id))
    if glossary:
        logger.info(f"[{session_id}] 작품 용어집 {len(glossary)}개 항목을 번역에 적용합니다.")
    engine = _create_translation_engine(
        src_lang=src_lang,
        tgt_lang=tgt_lang,
        ko_srt_path=input_srt_path,
        config=session_cfg,
        glossary=glossary,
    )
    fallback_engine = _create_translation_fallback_engine(
        src_lang=src_lang,
        tgt_lang=tgt_lang,
        config=session_cfg,
        glossary=glossary,
    )

    output_dir = settings.data_dir / "subtitles" / tgt_lang
    output_dir.mkdir(parents=True, exist_ok=True)
    output_srt_path = output_dir / input_srt_path.name

    # 번역 직전에 STT 반복 산물을 원본에서 걷어냅니다. STT 가 뱉었든
    # KO 교정이 그대로 복제했든 여기가 유일한 공통 지점입니다. 여기서
    # 개수를 줄여야 번역본이 같은 개수로 따라와 KO/JA 정렬이 유지됩니다.
    # 같은 문구를 0.15초 이내에 두 번 연속 보여주는 건 대화일 수 없습니다.
    try:
        _drop_repeat_artifact_positions(input_srt_path, [], session_id)
    except Exception as exc:
        logger.warning("반복 산물 제거 실패(그대로 진행): %s", exc)

    def on_translation_progress(current: int, total: int):
        set_session_status(
            session_id, "translating", f"{tgt_name} 번역 중 ({current}/{total})"
        )

    normalized_engine = session_cfg.get("translation_engine", settings.translation_engine)
    ollama_base_url = session_cfg.get("ollama_base_url", settings.ollama_base_url)
    try:
        await translate_srt_file(
            engine=engine,
            fallback_engine=fallback_engine,
            input_path=input_srt_path,
            output_path=output_srt_path,
            batch_size=int(session_cfg.get("translation_batch_size", settings.translation_batch_size)),
            on_progress=on_translation_progress,
            target_language=tgt_lang,
        )
        set_session_status(session_id, "translating", f"{tgt_name} 번역 완료")
        return output_srt_path
    except RecoverableTranslationError as exc:
        set_session_status(
            session_id,
            "waiting_translation",
            f"번역 일시 중단 — 체크포인트 보존됨. 파이프라인 재시도 대기: {exc}",
        )
        raise
    finally:
        await _close_engine_client(engine)
        if fallback_engine is not engine:
            await _close_engine_client(fallback_engine)
        if normalized_engine == "ollama":
            await unload_ollama_model(
                session_cfg.get("ollama_translation_model", settings.ollama_translation_model),
                ollama_base_url,
            )
        # 로컬 교정 엔진은 실제로 문맥 재번역이 일어났을 때만 만들어집니다.
        # 만들어졌다면 번역용 모델과 같은 이유로 내려야 합니다. 안 내리면
        # 다음 STT 를 위해 메모리를 비워 둔 목적이 무너집니다.
        if not settings.cloud_only and getattr(fallback_engine, "is_created", False):
            await unload_ollama_model(
                getattr(fallback_engine, "model", ""), ollama_base_url,
            )


async def run_ko_correction_pipeline(session_id: str, ko_srt_path: Path) -> Path:
    """한국어 STT 보정 파이프라인."""
    return await _run_ko_correction_pipeline_stage(
        session_id=session_id,
        ko_srt_path=ko_srt_path,
        get_session_config_fn=_get_session_pipeline_config,
        set_session_status_fn=set_session_status,
        unload_ollama_fn=unload_ollama_model,
    )


async def run_review_pipeline(
    session_id: str,
    ko_srt_path: Path,
    ja_srt_path: Path,
    line_hints: list[dict[str, str]] | None = None,
) -> Path:
    """AI 교정 파이프라인 실행 (2-Phase)."""
    return await _run_review_pipeline_stage(
        session_id=session_id,
        ko_srt_path=ko_srt_path,
        ja_srt_path=ja_srt_path,
        get_session_config_fn=_get_session_pipeline_config,
        set_session_status_fn=set_session_status,
        unload_ollama_fn=unload_ollama_model,
        line_hints=line_hints,
    )


async def run_ja_only_review_pipeline(
    session_id: str,
    ja_srt_path: Path,
) -> Path:
    return await _run_ja_only_review_pipeline_stage(
        session_id=session_id,
        ja_srt_path=ja_srt_path,
        get_session_config_fn=_get_session_pipeline_config,
        set_session_status_fn=set_session_status,
        unload_ollama_fn=unload_ollama_model,
    )


async def _review_japanese_translation(
    session_id: str,
    ko_srt_path: Path,
    ja_srt_path: Path,
) -> Path:
    """설정과 체크포인트를 존중해 일본어 번역본을 AI로 최종 교정합니다."""
    session_cfg = _refresh_machine_capability_config(
        _get_session_pipeline_config(session_id), session_id
    )
    if not is_review_pipeline_enabled(session_cfg):
        return ja_srt_path

    if _has_checkpoint(ja_srt_path, "reviewed"):
        logger.info(f"[{session_id}] ✓ 일본어 교정 이미 완료, 건너뜀")
        return ja_srt_path

    set_session_status(session_id, "waiting_review", "일본어 AI 교정 대기...")
    with collect_review_skips() as skipped:
        reviewed_path = await run_review_pipeline(session_id, ko_srt_path, ja_srt_path)
    _mark_review_outcome(ja_srt_path, session_id, skipped)
    return reviewed_path


async def _review_japanese_only(
    session_id: str,
    ja_srt_path: Path,
) -> Path:
    """일본어 원음 STT 또는 비한국어→일본어 결과를 일본어 단독으로 교정합니다."""
    session_cfg = _refresh_machine_capability_config(
        _get_session_pipeline_config(session_id), session_id
    )
    if not is_review_pipeline_enabled(session_cfg):
        return ja_srt_path
    try:
        subtitles = list(srt.parse(_strip_srt_metadata_header(
            ja_srt_path.read_text(encoding="utf-8")
        )))
    except Exception:
        subtitles = []
    if not subtitles:
        logger.info("[%s] 일본어 자막이 비어 있어 단독 교정을 건너뜁니다.", session_id)
        _set_checkpoint(ja_srt_path, "reviewed")
        return ja_srt_path
    if _has_checkpoint(ja_srt_path, "reviewed"):
        logger.info("[%s] ✓ 일본어 단독 교정 이미 완료, 건너뜀", session_id)
        return ja_srt_path
    set_session_status(session_id, "waiting_review", "일본어 단독 AI 교정 대기...")
    with collect_review_skips() as skipped:
        reviewed_path = await run_ja_only_review_pipeline(session_id, ja_srt_path)
    _mark_review_outcome(ja_srt_path, session_id, skipped)
    return reviewed_path


def _invalidate_translation_artifact(path: Path) -> None:
    """품질 게이트를 통과하지 못한 번역본을 재사용하지 않도록 무효화합니다.

    번역본은 지우지 않고 숨김 파일 ``.{name}.rejected`` 로 옮깁니다. 유료 번역
    결과라서 무엇이 게이트에 걸렸는지 나중에 확인할 수 있어야 합니다.
    재시도는 원래 경로만 보므로 이 파일을 재사용하지 않습니다.
    """
    for stage in ("complete", "reviewed", "review_skipped"):
        _clear_checkpoint(path, stage)
        Path(f"{path}.{stage}").unlink(missing_ok=True)
    try:
        if path.exists():
            path.replace(_checkpoint_path(path, "rejected"))
    except OSError as exc:
        logger.warning("[자막] 실패한 번역본 보관 실패(%s): %s", path, exc)
        try:
            path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.warning("[자막] 실패한 번역본 삭제 실패(%s): %s", path, unlink_exc)


def _is_translation_stale(ko_srt_path: Path, ja_srt_path: Path) -> bool:
    return _is_translation_stale_stage(ko_srt_path, ja_srt_path, _has_checkpoint)


def validate_translation_artifacts(
    source_path: Path,
    translated_path: Path,
    *,
    target_lang: str,
    require_reviewed: bool = False,
) -> dict[str, int | float]:
    # 자체 복구는 stage 안에서 수행됩니다. 모든 호출자가 같은 복구를 거치게
    # 하려면 게이트에 붙어 있어야 합니다.
    return _validate_translation_artifacts_stage(
        source_path,
        translated_path,
        target_lang=target_lang,
        require_reviewed=require_reviewed,
        has_checkpoint_fn=_has_checkpoint,
    )


_RECOVERABLE_TRANSLATION_ERROR_HINTS = (
    "번역되지 않은 자막",
    "번역 일시 중단",
    "번역 자동 재시도",
    "후처리 일시 실패",
    "translation",
    "translate",
)

# 서버를 다시 켤 때 오류 세션을 자동으로 다시 돌리는 최대 횟수입니다.
# 횟수 제한이 없으면 같은 결과로 실패하는 세션이 재시작마다 유료 번역을 다시 부릅니다.
AUTO_RECOVERY_MAX_ATTEMPTS = 2

# 다시 돌려도 같은 결과가 나오는 실패입니다. 자동 복구 대상에서 뺍니다.
# 라우터가 detail 을 예외 문구로 덮어쓸 수 있어서, 문구보다 세션 필드를 먼저 봅니다.
_DETERMINISTIC_FAILURE_FIELD = "auto_recovery_blocked"
_DETERMINISTIC_FAILURE_MARKERS = (
    "최종 품질 검사 실패",
    "Cloud Speech 음성 인식을 멈췄습니다",
)


def _update_session_fields(session_id: str, **fields) -> None:
    """세션 레코드의 보조 필드를 고칩니다. 값이 None 이면 필드를 지웁니다."""
    try:
        from ..routers.recording import _save_sessions, get_sessions

        session = get_sessions().get(session_id)
        if session is None:
            return
        changed = False
        for key, value in fields.items():
            if value is None:
                if key in session:
                    session.pop(key, None)
                    changed = True
            elif session.get(key) != value:
                session[key] = value
                changed = True
        if changed:
            _save_sessions()
    except Exception as exc:
        logger.warning("[%s] 세션 필드 갱신 실패(계속 진행): %s", session_id, exc)


def _is_recoverable_translation_error(
    info: dict,
    ko_srt_path: Path,
    ja_srt_path: Path,
) -> bool:
    if info.get("status") != "error":
        return False
    if not ko_srt_path.exists() or ko_srt_path.stat().st_size <= 0:
        return False

    if Path(str(ja_srt_path) + ".complete").exists() or _has_checkpoint(ja_srt_path, "complete"):
        return False

    if info.get(_DETERMINISTIC_FAILURE_FIELD):
        return False
    if int(info.get("auto_recovery_attempts") or 0) >= AUTO_RECOVERY_MAX_ATTEMPTS:
        return False

    raw_detail = str(info.get("detail") or "")
    if any(marker in raw_detail for marker in _DETERMINISTIC_FAILURE_MARKERS):
        return False

    detail = raw_detail.lower()
    if any(hint.lower() in detail for hint in _RECOVERABLE_TRANSLATION_ERROR_HINTS):
        return True

    if not ja_srt_path.exists() or ja_srt_path.stat().st_size <= 0:
        return True

    return _is_translation_stale(ko_srt_path, ja_srt_path)


def _resolve_session_audio_file(session_id: str, info: dict) -> Path:
    """세션 복구/재시도 시 complete·incomplete 폴더와 filename 필드를 모두 탐색합니다."""
    candidates = [
        settings.recordings_complete_dir / f"{session_id}.wav",
        settings.recordings_incomplete_dir / f"{session_id}.wav",
    ]
    filename = info.get("filename")
    if filename:
        candidates.append(settings.recordings_complete_dir / filename)
        candidates.append(settings.recordings_incomplete_dir / filename)
    for candidate in candidates:
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
    return candidates[0]


def _is_owned_by_other_live_process(session_id: str, live_owner_pids: dict[str, int]) -> bool:
    """이 서버가 아닌 살아 있는 프로세스가 세션을 처리 중인지 확인합니다."""
    owner_pid = live_owner_pids.get(session_id)
    return owner_pid is not None and owner_pid != os.getpid()


def _collect_live_pipeline_owners() -> dict[str, int]:
    """활동 기록에서 주인 프로세스가 살아 있는 파이프라인 세션을 모읍니다.

    명령줄로 돌리는 세션을 서버 재시작 복구가 한 번 더 처리하지 않게 하려는
    용도입니다. 확인이 실패하면 빈 결과를 돌려 복구를 빠뜨리지 않습니다.
    """
    owners: dict[str, int] = {}
    try:
        from .background_job_state import list_jobs
        from .background_jobs import _resolve_live_state_process

        for entry in list_jobs():
            if not isinstance(entry, dict) or entry.get("type") != "pipeline":
                continue
            session_id = entry.get("session_id")
            if not session_id:
                continue
            try:
                if _resolve_live_state_process(entry) is None:
                    continue
                owners[str(session_id)] = int(entry.get("owner_pid"))
            except Exception as exc:
                logger.debug("[%s] 주인 프로세스 확인 실패(복구 대상 유지): %s", session_id, exc)
    except Exception as exc:
        logger.warning("파이프라인 활동 기록 조회 실패(복구 대상 유지): %s", exc)
    return owners


async def recover_interrupted_pipelines():
    """서버 재시작 후 중단된 파이프라인을 체크포인트 기반으로 자동 복구합니다."""
    try:
        from ..routers.recording import get_sessions
    except Exception as exc:
        logger.warning("자동 복구용 세션 조회 실패: %s", exc)
        return

    sessions = get_sessions()
    interrupted_recoveries: list[tuple[str, Path, str]] = []
    translation_recoveries: list[tuple[str, Path, str]] = []
    grace_seconds = settings.recording_recovery_grace_seconds
    # 음성 인식을 쓸 수 없으면 한국어 SRT 가 이미 있는 세션만 복구합니다.
    # 인식이 필요한 세션은 상태를 바꾸지 않고 그대로 둡니다.
    speech_unavailable = settings.cloud_only and not settings.allow_gcp_free_trial_speech
    live_owner_pids = _collect_live_pipeline_owners()

    for session_id, info in sessions.items():
        status = info.get("status", "")
        if status in ("done", "error"):
            if status == "error":
                audio_file = _resolve_session_audio_file(session_id, info)
                ko_srt_dir = settings.subtitles_ko_dir
                ko_srt = ko_srt_dir / f"{session_id}.srt"
                ja_srt_dir = settings.subtitles_ja_dir
                ja_srt = ja_srt_dir / f"{session_id}.srt"
                if _is_recoverable_translation_error(info, ko_srt, ja_srt):
                    attempts = int(info.get("auto_recovery_attempts") or 0) + 1
                    logger.info(
                        "[%s] 복구 가능한 번역 오류 세션 감지 — 번역 재개 큐 등록 (%d/%d회)",
                        session_id,
                        attempts,
                        AUTO_RECOVERY_MAX_ATTEMPTS,
                    )
                    _update_session_fields(session_id, auto_recovery_attempts=attempts)
                    translation_recoveries.append((session_id, audio_file, "error_resume"))
            continue

        if status not in RECOVERABLE_PIPELINE_STATUSES:
            continue

        if _is_owned_by_other_live_process(session_id, live_owner_pids):
            # 명령줄 실행이 직접 처리 중입니다. 끝난 뒤 한 번 더 처리하지 않습니다.
            logger.info(
                "[%s] 다른 프로세스(pid=%s)가 처리 중인 세션 — 자동 복구 스킵",
                session_id,
                live_owner_pids[session_id],
            )
            continue

        if speech_unavailable:
            ko_srt_file = settings.subtitles_ko_dir / f"{session_id}.srt"
            if not ko_srt_file.exists() or ko_srt_file.stat().st_size <= 0:
                logger.info(
                    "[%s] 음성 인식을 쓸 수 없고 한국어 SRT 도 없어 자동 복구를 건너뜁니다.",
                    session_id,
                )
                # 녹음 중이거나 준비 상태인 세션은 사용자가 아직 처리하지 않은 것이라 건드리지 않습니다.
                # 그 밖의 세션은 이유를 남겨, 화면에 진행 중으로만 보이는 일을 막습니다.
                if status not in ("recording", "ready"):
                    if (
                        status != "waiting_stt"
                        or info.get("detail") != SPEECH_UNAVAILABLE_DETAIL
                    ):
                        set_session_status(
                            session_id, "waiting_stt", SPEECH_UNAVAILABLE_DETAIL
                        )
                continue

        audio_file = _resolve_session_audio_file(session_id, info)

        if status in ("recording", "ready"):
            if status == "ready" and not settings.auto_pipeline_enabled:
                # 사용자가 자동 자막을 꺼 둔 세션을 서버 재시작 때 임의로
                # 처리하면 수 시간의 CPU/API 를 소모합니다.
                logger.info(
                    "[%s] 자동 자막이 꺼진 ready 세션 — 자동 처리 스킵",
                    session_id,
                )
                continue
            chunks_dir = settings.recordings_chunks_dir
            session_chunk_dir = chunks_dir / session_id
            session_chunks = (
                list(session_chunk_dir.glob("chunk_*.webm"))
                if session_chunk_dir.is_dir()
                else []
            )
            if not session_chunks:
                session_chunks = list(chunks_dir.glob(f"{session_id}_*.wav"))
            if session_chunks:
                try:
                    latest_mtime = max(c.stat().st_mtime for c in session_chunks)
                    elapsed = (datetime.now(timezone.utc).timestamp() - latest_mtime)
                    if elapsed < grace_seconds:
                        logger.info(
                            "[%s] 최근 청크 감지 (%.0fs전) — 진행 중인 녹음으로 판단, 자동 복구 스킵",
                            session_id,
                            elapsed,
                        )
                        continue
                except OSError as exc:
                    logger.debug("[%s] 청크 파일 mtime 확인 실패(계속 진행): %s", session_id, exc)

        if audio_file.exists() and audio_file.stat().st_size > 0:
            interrupted_recoveries.append((session_id, audio_file, status))
        elif status in ("processing", "queued"):
            temp_videos = list(settings.recordings_dir.glob(f"{session_id}_temp.*"))
            if not temp_videos:
                logger.info(
                    "[%s] 복구 불가능한 중단 비디오 세션 감지 (오디오/영상 없음) — 취소 상태로 정리",
                    session_id,
                )
                set_session_status(
                    session_id,
                    "canceled",
                    "서버 재시작으로 인해 중단되었습니다.",
                )

    recoveries = interrupted_recoveries + translation_recoveries
    if not recoveries:
        logger.info("자동 복구 대상 세션 없음.")
        return

    logger.info("중단된 파이프라인 %d개 감지, 복구 시작...", len(recoveries))
    _track_background_task(asyncio.create_task(_run_recovery_queue(recoveries)))


_background_pipeline_tasks: set[asyncio.Task] = set()


def _track_background_task(task: asyncio.Task) -> asyncio.Task:
    _background_pipeline_tasks.add(task)
    task.add_done_callback(_background_pipeline_tasks.discard)
    return task


async def _run_recovery_queue(queue: list[tuple[str, Path, str]]):
    """중단된 파이프라인을 전역 락 순서대로 재개합니다."""
    remaining_session_ids = [session_id for session_id, _, _ in queue]
    for session_id in remaining_session_ids:
        register_pipeline_activity(session_id, phase="queued", source="recovery")

    try:
        for session_id, audio_path, prev_status in queue:
            audio_path_obj = Path(audio_path)
            logger.info(
                "[%s] 자동 복구 시작 (이전 상태: %s, 오디오: %s)",
                session_id,
                prev_status,
                audio_path_obj.name,
            )
            try:
                await run_full_pipeline(session_id, audio_path_obj)
                logger.info("[%s] 자동 복구 성공!", session_id)
            except Exception as exc:
                logger.error("[%s] 자동 복구 실패: %s", session_id, exc)
                set_session_status(
                    session_id,
                    "error",
                    f"자동 복구 실패: {exc}",
                )
            finally:
                clear_pipeline_activity(session_id)
                if session_id in remaining_session_ids:
                    remaining_session_ids.remove(session_id)
    finally:
        for session_id in remaining_session_ids:
            clear_pipeline_activity(session_id)


# ─── 전체 오케스트레이션 ───

async def run_full_pipeline(session_id: str, audio_path: Path) -> Path:
    """전체 파이프라인 실행 (체크포인트 기반 자동 복구 지원)"""
    require_generation_enabled()
    register_pipeline_activity(session_id, phase="queued")
    lock = get_pipeline_lock()
    try:
        if lock.locked():
            set_session_status(
                session_id,
                "queued",
                "⏳ 이전 파이프라인 작업이 진행 중입니다. 대기열에서 완료를 기다리는 중...",
            )
        async with lock:
            async with pipeline_process_lock(session_id):
                register_pipeline_activity(session_id, phase="running")
                return await _run_full_pipeline_impl(session_id, audio_path)
    except PipelineLockTimeoutError as exc:
        # 상태를 쓰는 try 밖에서 나는 오류라 그대로 두면 세션이 queued 로 남습니다.
        # 감시기 경로는 호출부가 상태를 쓰지 않으므로 여기서 직접 씁니다.
        set_session_status(session_id, "error", f"파이프라인 대기 시간 초과: {exc}")
        logger.error("[%s] 파이프라인 대기 시간 초과: %s", session_id, exc)
        raise
    finally:
        clear_pipeline_activity(session_id)


async def _run_full_pipeline_impl(session_id: str, audio_path: Path) -> Path:
    # 새 실행이 시작되면 이전 실패의 "자동 복구 금지" 표시를 지웁니다.
    # 사용자가 설정을 바꾸고 다시 시도한 실행은 새로 판단해야 합니다.
    _update_session_fields(session_id, **{_DETERMINISTIC_FAILURE_FIELD: None})
    try:
        session_cfg = _refresh_machine_capability_config(
            _get_session_pipeline_config(session_id), session_id
        )

        src_lang = session_cfg.get("src_lang", "ko")
        tgt_langs_str = session_cfg.get("tgt_langs", "ja")
        tgt_langs = [l.strip() for l in tgt_langs_str.split(",") if l.strip()]
        dual_subtitle = session_cfg.get("dual_subtitle", False)

        src_srt_dir = settings.data_dir / "subtitles" / src_lang
        src_srt_path = src_srt_dir / (audio_path.stem + ".srt")

        demucs_setting_locked = bool(session_cfg.get("demucs_locked", False))

        # ── 1. STT ──
        if src_srt_path.exists() and src_srt_path.stat().st_size > 0:
            src_srt = src_srt_path
            logger.info(
                f"[{session_id}] ✓ 원본 언어({src_lang}) SRT 이미 존재, STT 건너뜀: {src_srt.name}"
            )
        else:
            # 새로 STT를 실행하면 이전 실행의 숨김 체크포인트를 먼저 모두 지웁니다.
            # 원본 경로의 .reviewed/.review_skipped 가 남으면 일본어 단독 교정을 건너뜁니다.
            # 번역본의 .complete 가 남으면 STT 도중 목록 갱신이 세션을 done 으로 바꿉니다.
            _clear_all_checkpoints(src_srt_path)
            for tgt_lang in tgt_langs:
                if tgt_lang != src_lang:
                    tgt_srt_path = settings.data_dir / "subtitles" / tgt_lang / src_srt_path.name
                    _clear_checkpoint(tgt_srt_path, "complete")
            primary_demucs_enabled = session_cfg.get("demucs_enabled", settings.demucs_enabled)
            src_srt = await run_stt_pipeline(
                session_id,
                audio_path,
                force_demucs_enabled=primary_demucs_enabled,
                language=src_lang,
            )

            if src_lang == "ko":
                primary_metrics = _assess_ko_srt_quality_file(src_srt)
                if _should_retry_stt_quality(primary_metrics) and not demucs_setting_locked:
                    alternate_demucs_enabled = not primary_demucs_enabled
                    primary_content = src_srt.read_text(encoding="utf-8")
                    set_session_status(session_id, "stt_processing", "품질 보정 재시도 중...")
                    try:
                        await run_stt_pipeline(
                            session_id,
                            audio_path,
                            force_demucs_enabled=alternate_demucs_enabled,
                            language=src_lang,
                        )
                        retry_metrics = _assess_ko_srt_quality_file(src_srt)
                        if _is_stt_quality_better(retry_metrics, primary_metrics):
                            logger.info(f"[{session_id}] STT 재시도 결과 채택")
                        else:
                            atomic_write_text(src_srt, primary_content)
                    except Exception as e:
                        logger.warning(f"[{session_id}] STT 자동 재시도 실패, 1차 결과 유지: {e}")
                        atomic_write_text(src_srt, primary_content)

        # 기존 체크포인트/수동 생성 SRT도 현재 품질 게이트를 반드시 통과시킵니다.
        _sanitize_subtitle_artifact(src_srt, session_id)
        cleanup_ml_memory()

        # ── 2. 원본 자막 보정 ──
        if src_lang == "ko" and is_review_pipeline_enabled(session_cfg):
            if _has_checkpoint(src_srt_path, "corrected"):
                logger.info(
                    f"[{session_id}] ✓ 한국어 보정 이미 완료, 건너뜀"
                )
            else:
                evidence_path = settings.stt_diagnostics_dir / f"{session_id}_cc_hybrid" / "stt.ko.srt"
                if not evidence_path.exists():
                    atomic_write_text(evidence_path, src_srt.read_text(encoding="utf-8"))
                set_session_status(
                    session_id, "waiting_ko_correction", "한국어 보정 대기..."
                )
                with collect_review_skips() as ko_skipped:
                    src_srt = await run_ko_correction_pipeline(session_id, src_srt)
                # 실패해 원본을 유지했다면 다시 시도 때 보정을 재실행하도록 표시하지 않습니다.
                if not ko_skipped:
                    _set_checkpoint(src_srt_path, "corrected")
        elif (
            src_lang == "ja"
            and bool(session_cfg.get("selective_language_enabled", False))
            and is_review_pipeline_enabled(session_cfg)
        ):
            src_srt = await _review_japanese_only(session_id, src_srt)
        cleanup_ml_memory()

        # ── 2.5. 한국어 가이드 자막(CC) 하이브리드 싱크 정렬·병합 ──
        if src_lang == "ko" and not _has_checkpoint(src_srt_path, "cc_hybrid"):
            try:
                from ..routers.recording import _save_sessions as _save_sess_hybrid, get_sessions as _get_sess_hybrid
                from .stt.reference_cc_hybrid import apply_reference_cc_hybrid_to_files

                sess_info = _get_sess_hybrid().get(session_id, {})
                sess_url = str(sess_info.get("url") or "")
                # 앵커 매칭이 SequenceMatcher 를 수만 번 돌려 수 초가 걸리므로 이벤트 루프 밖에서 실행합니다.
                hybrid_res = await asyncio.to_thread(
                    apply_reference_cc_hybrid_to_files,
                    session_id=session_id,
                    url=sess_url,
                    ko_srt_path=src_srt,
                )
                if hybrid_res.applied:
                    sess_info["subtitle_sync_offset_seconds"] = 0.0
                    sess_info["cc_hybrid_merged"] = {
                        "reference_session_id": hybrid_res.reference_session_id,
                        "cc_cue_count": hybrid_res.cc_cue_count,
                        "recorded_cue_count": hybrid_res.recorded_cue_count,
                        "added_recorded_cues": hybrid_res.added_recorded_cues,
                        "final_cue_count": hybrid_res.final_cue_count,
                        "anchor_count": hybrid_res.anchor_count,
                        "median_initial_offset_seconds": hybrid_res.median_initial_offset_seconds,
                        "median_final_offset_seconds": hybrid_res.median_final_offset_seconds,
                        "policy": "recorded_primary_v2",
                        "retained_recorded_cues": hybrid_res.retained_recorded_cues,
                        "added_cc_cues": hybrid_res.added_cc_cues,
                    }
                    _save_sess_hybrid()
                    logger.info(
                        "[%s] ✓ 녹음 중심 CC 병합 완료: 녹음 %d줄 보존, CC %d줄 보충 → %d줄 (초반 %+.2fs, 후반 %+.2fs 보정)",
                        session_id,
                        hybrid_res.retained_recorded_cues,
                        hybrid_res.added_cc_cues,
                        hybrid_res.final_cue_count,
                        hybrid_res.median_initial_offset_seconds,
                        hybrid_res.median_final_offset_seconds,
                    )
                    _set_checkpoint(src_srt_path, "cc_hybrid")
            except Exception as exc:
                logger.warning("[%s] 가이드 자막 하이브리드 병합 생략(원본 유지): %s", session_id, exc)

        # ── 3. 다국어 번역 ──
        translated_paths = {}
        for tgt_lang in tgt_langs:
            if tgt_lang == src_lang:
                translated_paths[tgt_lang] = src_srt
                continue

            tgt_srt_dir = settings.data_dir / "subtitles" / tgt_lang
            tgt_srt_path = tgt_srt_dir / src_srt.name

            ja_is_stale = _is_translation_stale(src_srt_path, tgt_srt_path)
            if tgt_srt_path.exists() and tgt_srt_path.stat().st_size > 0 and not ja_is_stale:
                logger.info(
                    f"[{session_id}] ✓ {tgt_lang} SRT 이미 존재, 번역 건너뜀: {tgt_srt_path.name}"
                )
            else:
                _clear_checkpoint(tgt_srt_path, "reviewed")
                _clear_checkpoint(tgt_srt_path, "review_skipped")
                _clear_checkpoint(tgt_srt_path, "complete")
                tgt_srt_path = await run_translation_pipeline(
                    session_id,
                    src_srt,
                    src_lang=src_lang,
                    tgt_lang=tgt_lang,
                )
            translated_paths[tgt_lang] = tgt_srt_path
        cleanup_ml_memory()

        # ── 4. 일본어 최종 교정 ──
        if "ja" in translated_paths:
            if src_lang == "ko":
                translated_paths["ja"] = await _review_japanese_translation(
                    session_id,
                    src_srt,
                    translated_paths["ja"],
                )
            elif src_lang != "ja":
                translated_paths["ja"] = await _review_japanese_only(
                    session_id,
                    translated_paths["ja"],
                )
        cleanup_ml_memory()

        # ── 5. 완료 전 품질 게이트 ──
        set_session_status(session_id, "reviewing", "최종 자막 품질 검사 중...")
        # 번역을 건너뛴 재개 경로에서는 위의 번역 직전 수리가 돌지 않는데
        # 게이트는 돕니다. 그럼 게이트가 산물을 만나 실패하고, 재시작해도
        # 같은 지점에서 같은 실패가 반복됩니다(실제로 그렇게 됐습니다).
        # 게이트 직전에 한 번 더 정리합니다. 이미 깨끗하면 아무 일도
        # 하지 않으므로 두 번 돌려도 안전합니다.
        try:
            _drop_repeat_artifact_positions(
                src_srt,
                [
                    path
                    for tgt_lang, path in translated_paths.items()
                    if tgt_lang != src_lang
                ],
                session_id,
            )
        except Exception as exc:
            logger.warning("게이트 직전 반복 산물 정리 실패(그대로 진행): %s", exc)

        _sanitize_parallel_translation_artifacts(
            src_srt,
            [
                path
                for tgt_lang, path in translated_paths.items()
                if tgt_lang != src_lang
            ],
            session_id,
        )

        # 원본이 비어 있으면 번역본을 검사하는 루프(tgt_lang != src_lang)를
        # 아예 건너뛰고 done 으로 게시될 수 있습니다. 언어쌍과 무관하게
        # 원본 자체를 먼저 검증합니다.
        try:
            source_cues = list(srt.parse(_strip_srt_metadata_header(
                src_srt.read_text(encoding="utf-8")
            )))
        except Exception as exc:
            raise SubtitleQualityError(
                f"원본 자막 파싱 실패: {src_srt.name}: {exc}"
            ) from exc
        if not source_cues:
            raise SubtitleQualityError(
                "원본 자막이 비어 있어 완성본으로 게시할 수 없습니다."
            )

        for tgt_lang, translated_path in translated_paths.items():
            if tgt_lang == src_lang:
                continue
            try:
                validate_translation_artifacts(
                    src_srt,
                    translated_path,
                    target_lang=tgt_lang,
                    require_reviewed=(
                        tgt_lang == "ja"
                        and is_review_pipeline_enabled(session_cfg)
                    ),
                )
            except SubtitleQualityError:
                # 실패한 번역본을 그대로 두면 재시도가 mtime·개수만 보고
                # 번역을 건너뛰어 같은 게이트에서 영구 실패합니다.
                _invalidate_translation_artifact(translated_path)
                raise

        # ── 6. 동시 자막(듀얼 자막) 병합 ──
        dual_created = False
        if dual_subtitle:
            dual_srt_dir = settings.data_dir / "subtitles" / "dual"
            dual_srt_dir.mkdir(parents=True, exist_ok=True)
            dual_srt_path = dual_srt_dir / src_srt.name

            srt1_path = None
            srt2_path = None

            if len(tgt_langs) >= 2:
                srt1_path = translated_paths[tgt_langs[0]]
                srt2_path = translated_paths[tgt_langs[1]]
            elif len(tgt_langs) == 1 and src_lang != tgt_langs[0]:
                srt1_path = src_srt
                srt2_path = translated_paths[tgt_langs[0]]

            if srt1_path and srt2_path:
                set_session_status(session_id, "translating", "동시 자막(듀얼 자막) 생성 중...")
                from .translation.base import merge_dual_subtitles
                merge_dual_subtitles(srt1_path, srt2_path, dual_srt_path)
                dual_created = True

        # ── 7. 플레이어 호환 SRT 유지 + sidecar 메타데이터 저장 ──
        _inject_srt_metadata(src_srt_path, session_id)
        for path in translated_paths.values():
            if path.exists():
                _inject_srt_metadata(path, session_id)
        if dual_created:
            _inject_srt_metadata(dual_srt_path, session_id)

        # ── 8. Google Drive 동기화 ──
        final_artifacts: dict[str, Path] = {src_lang: src_srt}
        final_artifacts.update(translated_paths)
        if dual_created and dual_srt_path and dual_srt_path.exists():
            final_artifacts["dual"] = dual_srt_path

        try:
            from ..routers.recording import get_sessions as _get_sess
            _sess = _get_sess()
            session_target_folder = _sess.get(session_id, {}).get("gdrive_target_folder", "")
        except Exception:
            session_target_folder = ""

        if settings.gdrive_enabled and (session_target_folder or settings.gdrive_folder_id):
            await _sync_languages_to_gdrive(session_id, final_artifacts)

        for path in {src_srt, *translated_paths.values()}:
            _set_checkpoint(path, "complete")

        # ── 8.5. 로컬 원본 영상 옆 자막 자동 배치 (실패해도 완료 상태 유지) ──
        try:
            from ..routers.recording import _save_sessions as _save_sess_place, get_sessions as _get_sess_place
            from .local_video_placement import place_subtitles_alongside_video

            sess_entry = _get_sess_place().get(session_id)
            source_video_path = str((sess_entry or {}).get("source_video_path") or "").strip()
            if source_video_path:
                effective_primary = (
                    "ko"
                    if "ko" in tgt_langs
                    else (tgt_langs[0] if tgt_langs else src_lang)
                )
                placed_subtitles = await asyncio.to_thread(
                    place_subtitles_alongside_video,
                    Path(source_video_path),
                    final_artifacts,
                    primary_lang=effective_primary,
                    previously_placed=(sess_entry or {}).get("placed_subtitles"),
                )
                if sess_entry is not None:
                    sess_entry["placed_subtitles"] = placed_subtitles
                    sess_entry["placed_directory"] = (
                        str(Path(source_video_path).parent) if placed_subtitles else ""
                    )
                    sess_entry["placement_error"] = None
                    _save_sess_place()
                logger.info(
                    "[%s] ✓ 로컬 영상 폴더 자막 자동 배치 완료 (%d개): %s",
                    session_id,
                    len(placed_subtitles),
                    Path(source_video_path).parent,
                )
        except Exception as place_exc:
            logger.warning("[%s] 로컬 영상 옆 자막 배치 실패(무시됨): %s", session_id, place_exc)
            try:
                from ..routers.recording import _save_sessions as _save_sess_place, get_sessions as _get_sess_place

                sess_entry = _get_sess_place().get(session_id)
                if sess_entry is not None:
                    sess_entry["placed_subtitles"] = {}
                    sess_entry["placed_directory"] = ""
                    sess_entry["placement_error"] = str(place_exc)
                    _save_sess_place()
            except Exception:
                pass

        _update_session_fields(session_id, auto_recovery_attempts=None)
        set_session_status(session_id, "done", "자막 작성이 완료되었습니다!")

        return next(iter(translated_paths.values()), src_srt)
    except SubtitleQualityError as e:
        _update_session_fields(session_id, **{_DETERMINISTIC_FAILURE_FIELD: "quality_gate"})
        set_session_status(session_id, "error", f"최종 품질 검사 실패: {e}")
        logger.error(f"[{session_id}] 최종 품질 검사 실패: {e}")
        raise
    except GcpSpeechCreditGuardError as e:
        # 설정을 바꾸기 전에는 다시 돌려도 같은 이유로 멈춥니다.
        _update_session_fields(session_id, **{_DETERMINISTIC_FAILURE_FIELD: "credit_guard"})
        set_session_status(session_id, "error", str(e))
        logger.error(f"[{session_id}] {e}")
        raise
    except RecoverableTranslationError:
        # run_translation_pipeline 이 waiting_translation 과 "체크포인트 보존됨"
        # 문구를 이미 기록했습니다. error 로 덮어쓰면 그 안내가 화면에 나오지 않습니다.
        logger.warning("[%s] 번역 일시 중단 — 체크포인트에서 재시도 대기", session_id)
        raise
    except FatalTranslationError as e:
        # 인증 실패·크레딧 차단·한도 소진은 다시 돌려도 같은 결과이고 재청구될 수 있습니다.
        # 재시작 자동 복구에서만 뺍니다. 사용자가 누르는 재시도는 그대로 됩니다.
        _update_session_fields(session_id, **{_DETERMINISTIC_FAILURE_FIELD: "fatal_translation"})
        set_session_status(session_id, "error", str(e))
        logger.error(f"[{session_id}] 번역 중단(치명적 오류): {e}")
        raise
    except Exception as e:
        set_session_status(session_id, "error", str(e))
        logger.exception(f"[{session_id}] 파이프라인 오류: {e}")
        raise


async def _sync_languages_to_gdrive(
    session_id: str,
    artifacts: dict[str, Path],
) -> None:
    try:
        from .cloud_storage import sync_after_pipeline_languages
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None,
            sync_after_pipeline_languages,
            session_id,
            artifacts,
        )
    except Exception as exc:
        logger.warning("[%s] Google Drive 다국어 동기화 실패 (로컬 자막은 정상): %s", session_id, exc)
