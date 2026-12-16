"""녹음 관련 API 라우터"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile

from ..config import quarantine_corrupt_file, settings
from ..utils.files import atomic_write_text
from ..models.schemas import (
    ProcessingStatus,
    RecordingAbortRequest,
    RecordingAbortResponse,
    RecordingFinalizeRequest,
    RecordingFinalizeResponse,
    RecordingListItem,
    RecordingRetryRequest,
    RecordingRetryResponse,
    RecordingStartRequest,
    RecordingStartResponse,
    RecordingSyncAnchorRequest,
    RecordingSyncAnchorResponse,
    SessionTitleUpdateRequest,
)
from ..services.audio import merge_webm_chunks, get_audio_duration, read_sync_levels
from ..services.background_jobs import _calc_progress, list_background_jobs
from ..services.review.factory import is_review_pipeline_enabled
from ..services.session_catalog import derive_catalog_fields, is_experimental_session, normalize_labels

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recording", tags=["recording"])

# 세션 메타데이터 저장소 (메모리 + JSON 파일)
_sessions: dict[str, dict] = {}
_sessions_file = settings.data_dir / "sessions.json"
_sessions_lock = threading.RLock()
_session_runtime_secrets: dict[str, dict[str, str]] = {}

_SILENT_CHUNK_MAX_BYTES = 20 * 1024
# 30초 128kbps Opus 청크는 약 0.5MB입니다. 잘못된 요청이 메모리·디스크를 채우지 못하게 넉넉한 상한만 둡니다.
_MAX_CHUNK_BYTES = 16 * 1024 * 1024
_MAX_CHUNK_INDEX = 99_999
_SILENT_CHUNK_MIN_COUNT = 3
_SILENT_CHUNK_MIN_KEPT_COUNT = 10

_last_loaded_mtime_ns: int | None = None
_last_loaded_size: int | None = None
_disk_sessions_cache: dict[str, dict] = {}


class SessionStoreReadError(RuntimeError):
    """sessions.json을 읽지 못했을 때 빈 저장으로 덮어쓰지 않기 위한 오류."""


def _remove_persisted_secrets(info: dict) -> bool:
    """세션 JSON에 실수로 들어간 API 키를 제거합니다."""
    pipeline_config = info.get("pipeline_config")
    if isinstance(pipeline_config, dict):
        return pipeline_config.pop("gemini_api_key", None) is not None
    return False


def pop_session_runtime_secret(session_id: str, name: str) -> str:
    """프로세스 메모리에만 보관한 일회성 세션 비밀을 꺼냅니다."""
    with _sessions_lock:
        secrets = _session_runtime_secrets.get(session_id, {})
        value = secrets.pop(name, "")
        if not secrets:
            _session_runtime_secrets.pop(session_id, None)
        return value


def set_session_runtime_secret(session_id: str, name: str, value: str) -> None:
    """API 키를 디스크에 쓰지 않고 해당 프로세스의 세션 수명 동안만 보관합니다."""
    if not value:
        return
    with _sessions_lock:
        _session_runtime_secrets.setdefault(session_id, {})[name] = value


def clear_session_runtime_secrets(session_id: str) -> None:
    with _sessions_lock:
        _session_runtime_secrets.pop(session_id, None)


# ─── 세션 단위 작업 직렬화 ───
# finalize 와 abort 는 같은 청크 디렉토리를 공유합니다. 둘이 동시에 실행되면
# merge_webm_chunks 의 공유 임시 파일 이름이 겹쳐 서로의 산출물을 읽거나, 한쪽이
# 디렉토리를 지워 다른 쪽이 FileNotFoundError 를 만납니다. finalize 는 UI 중복
# 클릭·워치독·URL 변경 경로가 겹쳐 실제로 함께 호출됩니다.
_session_operations: set[str] = set()
_session_operations_lock = threading.Lock()


def _acquire_session_operation(session_id: str, operation: str) -> None:
    """세션 작업 중복을 차단합니다. 이미 실행 중이면 409 를 던집니다."""
    with _session_operations_lock:
        if session_id in _session_operations:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "recording_operation_in_progress",
                    "message": f"이 세션의 {operation} 작업을 이미 처리 중입니다.",
                },
            )
        _session_operations.add(session_id)


def _release_session_operation(session_id: str) -> None:
    with _session_operations_lock:
        _session_operations.discard(session_id)


def _trailing_silent_chunk_candidates(
    session_dir: Path, min_kept_chunks: int = _SILENT_CHUNK_MIN_KEPT_COUNT
) -> list[Path]:
    """30초 단위 WebM 청크의 크기로 확실한 디지털 무음 꼬리를 찾습니다."""
    chunks = sorted(
        session_dir.glob("chunk_*.webm"),
        key=lambda path: int(path.stem.split("_")[1]),
    )
    trailing: list[Path] = []
    for chunk in reversed(chunks):
        if chunk.stat().st_size > _SILENT_CHUNK_MAX_BYTES:
            break
        trailing.append(chunk)

    if len(trailing) < _SILENT_CHUNK_MIN_COUNT:
        return []
    if len(chunks) - len(trailing) < min_kept_chunks:
        return []
    return list(reversed(trailing))


def _quarantine_trailing_silent_chunks(
    session_id: str,
    session_dir: Path,
    min_kept_chunks: int = _SILENT_CHUNK_MIN_KEPT_COUNT,
) -> int:
    """자동 종료를 촉발한 무음 청크를 병합 대상에서 빼고 복구 폴더에 보존합니다."""
    candidates = _trailing_silent_chunk_candidates(session_dir, min_kept_chunks)
    if not candidates:
        return 0

    recovery_dir = settings.data_dir / "recovery" / f"{session_id}_trailing_silence"
    recovery_dir.mkdir(parents=True, exist_ok=True)
    for chunk in candidates:
        target = recovery_dir / chunk.name
        if target.exists():
            target.unlink()
        shutil.move(str(chunk), str(target))
    return len(candidates)


def _read_sessions_from_disk() -> dict[str, dict]:
    """sessions.json 스냅샷을 읽습니다. (mtime & size 변경 시에만 디스크 I/O)"""
    global _last_loaded_mtime_ns, _last_loaded_size, _disk_sessions_cache
    with _sessions_lock:
        if not _sessions_file.exists():
            _last_loaded_mtime_ns = None
            _last_loaded_size = None
            _disk_sessions_cache = {}
            return {}

        try:
            stat = _sessions_file.stat()
            mtime_ns = stat.st_mtime_ns
            size = stat.st_size
            if (
                _last_loaded_mtime_ns == mtime_ns
                and _last_loaded_size == size
                and _disk_sessions_cache
            ):
                return dict(_disk_sessions_cache)

            try:
                data = json.loads(_sessions_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("sessions.json 형식이 객체가 아닙니다.")
            except ValueError as exc:
                # JSON 이 깨졌거나 UTF-8 이 아닌 경우입니다. 지우지 않고 옆으로 보존해
                # 사람이 복구할 수 있게 하고, 녹음이 계속되도록 비운 저장소로 이어 갑니다.
                logger.error("sessions.json 이 손상되었습니다: %s", exc)
                quarantine_corrupt_file(_sessions_file)
                _last_loaded_mtime_ns = None
                _last_loaded_size = None
                return dict(_disk_sessions_cache)
            _last_loaded_mtime_ns = mtime_ns
            _last_loaded_size = size
            _disk_sessions_cache = data
            return dict(data)
        except Exception as exc:
            logger.warning("sessions.json을 읽지 못했습니다: %s", exc)
            if _disk_sessions_cache:
                return dict(_disk_sessions_cache)
            raise SessionStoreReadError(
                "sessions.json을 읽지 못해 기존 세션 파일을 유지합니다."
            ) from exc


def _parse_updated_at(value: str | None) -> datetime | None:
    """ISO 시간 문자열을 안전하게 파싱합니다."""
    if not value:
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def _merge_sessions(preferred: dict[str, dict], fallback: dict[str, dict]) -> dict[str, dict]:
    """
    두 세션 스냅샷을 병합합니다.

    같은 세션이 양쪽에 있으면 updated_at이 더 최신인 쪽을 채택합니다.
    """
    merged = dict(fallback)

    for session_id, info in preferred.items():
        other = merged.get(session_id)
        if other is None:
            merged[session_id] = info
            continue

        preferred_updated = _parse_updated_at(info.get("updated_at"))
        fallback_updated = _parse_updated_at(other.get("updated_at"))

        if preferred_updated and fallback_updated:
            merged[session_id] = info if preferred_updated >= fallback_updated else other
        elif preferred_updated and not fallback_updated:
            merged[session_id] = info
        else:
            merged[session_id] = other

    return merged


def _get_session_stem(session_id: str, info: dict) -> str:
    filename = info.get("filename")
    if filename:
        return Path(filename).stem
    return session_id


def _coerce_processing_status(value: str | None) -> str:
    """알 수 없는 상태 문자열을 안전한 enum 값으로 정규화합니다."""
    if value in ProcessingStatus._value2member_map_:
        return value
    return ProcessingStatus.unknown.value


def sync_session_status_from_artifacts(session_id: str) -> bool:
    """
    자막/체크포인트 파일을 보고 저장 상태를 자동 복구합니다.

    별도 프로세스가 수동 파이프라인을 끝냈는데 서버 메모리 상태가 남아 있는 경우를
    흡수하기 위한 안전장치입니다.
    """
    info = _sessions.get(session_id)
    if not info:
        return False

    status = info.get("status", "")
    if status in ("done", "error", "recording", "finalizing", "processing"):
        return False

    stem = _get_session_stem(session_id, info)
    ko_srt_path = settings.subtitles_ko_dir / f"{stem}.srt"
    ja_srt_path = settings.subtitles_ja_dir / f"{stem}.srt"
    ko_corrected_markers = (
        ko_srt_path.with_suffix(".srt.corrected"),
        ko_srt_path.parent / f".{ko_srt_path.name}.corrected",
    )
    ja_complete_markers = (
        ja_srt_path.with_suffix(".srt.complete"),  # 이전 버전 호환
        ja_srt_path.parent / f".{ja_srt_path.name}.complete",
    )

    repaired_status = None
    if any(marker.exists() for marker in ja_complete_markers):
        repaired_status = "done"
    elif status == "done_ko_only" and ja_srt_path.exists():
        repaired_status = "waiting_review" if is_review_pipeline_enabled() else "done"
    elif status in ("waiting_review", "analyzing", "reviewing") and ja_srt_path.exists():
        if not is_review_pipeline_enabled():
            repaired_status = "done"
    elif status in ("waiting_translation", "translating") and ja_srt_path.exists():
        repaired_status = "waiting_review" if is_review_pipeline_enabled() else "done"
    elif status in ("waiting_ko_correction", "reviewing_ko") and any(
        marker.exists() for marker in ko_corrected_markers
    ):
        repaired_status = "waiting_translation"

    if not repaired_status or repaired_status == status:
        return False

    info["status"] = repaired_status
    info["updated_at"] = datetime.now(timezone.utc).isoformat()
    return True


def _replace_sessions_in_place(merged: dict) -> None:
    """세션 저장소를 객체 교체 없이 제자리에서 갱신합니다.

    예전 구현은 ``_sessions = _merge_sessions(...)`` 로 전역을 다시 바인딩했기
    때문에, 그 사이 ``get_sessions()`` 로 받은 참조를 가진 호출자는 갱신되지
    않은 딕셔너리에 쓰게 되고 그 변경이 조용히 사라졌습니다(그리고 유지보수
    스레드가 세션을 순회 중이면 ``dictionary changed size during iteration`` 이
    나 유지보수 작업 전체가 조용히 건너뛰어집니다). 제자리 갱신은 두 문제를 함께
    없앱니다.
    """
    # clear() 후 update() 하면 그 사이 잠금 없이 읽는 스레드(유지보수의 고아 WAV
    # 정리 등)가 빈 저장소를 보고 완성 녹음을 지울 수 있어, 사라진 키만 뺍니다.
    for stale_id in [session_id for session_id in _sessions if session_id not in merged]:
        del _sessions[stale_id]
    _sessions.update(merged)


def _load_sessions():
    """세션 정보를 파일에서 로드 (외부 변경이 있을 때만 디스크 I/O)"""
    with _sessions_lock:
        stat_tuple = None
        if _sessions_file.exists():
            try:
                st = _sessions_file.stat()
                stat_tuple = (st.st_mtime_ns, st.st_size)
            except Exception:
                pass

        if (
            stat_tuple is not None
            and stat_tuple[0] == _last_loaded_mtime_ns
            and stat_tuple[1] == _last_loaded_size
            and _sessions
        ):
            return

        try:
            disk_sessions = _read_sessions_from_disk()
        except SessionStoreReadError:
            logger.error("sessions.json을 읽지 못해 메모리에 있는 세션을 유지합니다.")
            return
        _replace_sessions_in_place(_merge_sessions(_sessions, disk_sessions))
        removed_secrets = False
        for info in list(_sessions.values()):
            removed_secrets = _remove_persisted_secrets(info) or removed_secrets
            _apply_catalog_fields(info)
        if removed_secrets:
            _write_sessions_locked()


def _save_sessions():
    """세션 정보를 잠금과 원자적 교체를 사용해 파일에 저장 및 캐시 갱신"""
    with _sessions_lock:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            disk_sessions = _read_sessions_from_disk()
        except SessionStoreReadError:
            logger.error("sessions.json 저장을 건너뜁니다. 손상된 파일을 빈 내용으로 덮어쓰지 않습니다.")
            raise
        _replace_sessions_in_place(_merge_sessions(_sessions, disk_sessions))
        _write_sessions_locked()


def _write_sessions_locked():
    global _last_loaded_mtime_ns, _last_loaded_size, _disk_sessions_cache
    with _sessions_lock:
        for info in list(_sessions.values()):
            _remove_persisted_secrets(info)
            _apply_catalog_fields(info)
        # 목록을 먼저 복사한 뒤 직렬화해야 저장 도중 다른 곳이 세션을 추가해도
        # "dictionary changed size during iteration" 이 나지 않습니다.
        snapshot = json.dumps(dict(_sessions), ensure_ascii=False, indent=2, default=str)
        temp_path = _sessions_file.with_suffix(".json.tmp")
        # 정전 때 빈 파일이 남지 않도록 디스크에 내려 쓴 뒤 교체합니다.
        with temp_path.open("w", encoding="utf-8") as handle:
            handle.write(snapshot)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(_sessions_file)

        try:
            st = _sessions_file.stat()
            _last_loaded_mtime_ns = st.st_mtime_ns
            _last_loaded_size = st.st_size
            _disk_sessions_cache = dict(_sessions)
        except Exception:
            pass


def get_sessions() -> dict[str, dict]:
    """세션 정보를 외부에서 조회할 수 있도록 노출"""
    return _sessions


def snapshot_sessions() -> dict[str, dict]:
    """다른 스레드에서 순회할 때 쓰는 잠금 아래의 얕은 복사본입니다."""
    with _sessions_lock:
        return dict(get_sessions())


def delete_recording_sessions(session_ids) -> list[str]:
    """세션 기록을 지웁니다. 저장은 디스크와 병합하므로 병합한 뒤에 제거해야 되살아나지 않습니다."""
    targets = set(session_ids)
    if not targets:
        return []
    global _sessions_dirty
    with _sessions_lock:
        try:
            disk_sessions = _read_sessions_from_disk()
        except SessionStoreReadError:
            logger.error("sessions.json을 읽지 못해 세션 삭제를 건너뜁니다.")
            raise
        _replace_sessions_in_place(_merge_sessions(_sessions, disk_sessions))
        removed = [session_id for session_id in targets if _sessions.pop(session_id, None) is not None]
        if removed:
            _sessions_dirty = False
            _write_sessions_locked()
    return removed


def discard_recording_artifacts(session_id: str, info: dict | None = None) -> None:
    """자막을 만들지 않을 녹음의 청크·WAV·과거 화면 샘플을 지웁니다."""

    shutil.rmtree(settings.recordings_chunks_dir / session_id, ignore_errors=True)
    (settings.data_dir / "subtitles" / "cc" / f"{session_id}_ko.srt").unlink(missing_ok=True)
    filenames = {f"{session_id}.wav"}
    if info and info.get("filename"):
        filenames.add(Path(str(info["filename"])).name)
    for filename in filenames:
        (settings.recordings_incomplete_dir / filename).unlink(missing_ok=True)
    legacy_sample_id = "".join(ch for ch in session_id if ch.isalnum() or ch in {"_", "-"})
    if legacy_sample_id:
        shutil.rmtree(settings.data_dir / "ocr_samples" / legacy_sample_id, ignore_errors=True)


def update_session_status(session_id: str, status: str, detail: str = "") -> None:
    """세션 상태 및 상세 메시지(detail) 갱신 및 실시간 로그 기록"""
    with _sessions_lock:
        if session_id in _sessions:
            _sessions[session_id]["status"] = status
            if detail is not None:
                _sessions[session_id]["detail"] = detail
            now_iso = datetime.now(timezone.utc).isoformat()
            _sessions[session_id]["updated_at"] = now_iso

            if detail:
                logs = _sessions[session_id].setdefault("live_logs", [])
                time_str = datetime.now().strftime("%H:%M:%S")
                if not logs or logs[-1].get("detail") != detail:
                    log_type = "info"
                    if "오류" in detail or "실패" in detail or status == "error":
                        log_type = "error"
                    elif "⚠️" in detail or "경고" in detail or "전환" in detail or "스킵" in detail:
                        log_type = "warn"
                    elif "완료" in detail or "성공" in detail or status == "done":
                        log_type = "success"
                    logs.append({
                        "time": time_str,
                        "status": status,
                        "detail": detail,
                        "type": log_type
                    })
                    if len(logs) > 60:
                        _sessions[session_id]["live_logs"] = logs[-60:]
            _mark_sessions_dirty(
                force=status in _FLUSH_IMMEDIATELY_STATUSES or status == "error"
            )


# 진행률 틱마다 500KB sessions.json 을 이벤트 루프에서 다시 직렬화하면, 팝업의
# 1.5초 주기 폴링까지 함께 멈춥니다. 진행 상황은 아티팩트에서 복구할 수 있고
# 완료/실패 같은 결정적 상태만 즉시 flush 하면 안전합니다.
_FLUSH_IMMEDIATELY_STATUSES = frozenset({
    "done", "done_ko_only", "error", "incomplete", "canceled", "recording",
})
_sessions_dirty = False
_sessions_flush_handle = None
_SESSIONS_FLUSH_DEBOUNCE_SECONDS = 0.5


def _mark_sessions_dirty(*, force: bool = False) -> None:
    """세션 변경을 표시하고 파일 쓰기를 병합합니다."""
    global _sessions_dirty, _sessions_flush_handle
    _sessions_dirty = True
    if force:
        flush_sessions()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 이벤트 루프 밖(유지보수 스레드)에서는 바로 기록해도 됩니다.
        flush_sessions()
        return
    if _sessions_flush_handle is not None:
        return
    _sessions_flush_handle = loop.call_later(
        _SESSIONS_FLUSH_DEBOUNCE_SECONDS, _flush_sessions_later
    )


def _flush_sessions_later() -> None:
    global _sessions_flush_handle
    _sessions_flush_handle = None
    try:
        flush_sessions()
    except Exception as exc:
        logger.warning("세션 상태 병합 저장 실패: %s", exc)


def flush_sessions() -> None:
    """변경된 세션 상태를 즉시 디스크에 기록합니다."""
    global _sessions_dirty
    if not _sessions_dirty:
        return
    _sessions_dirty = False
    try:
        _save_sessions()
    except BaseException:
        # 저장이 실패하면 다음 변경 전까지 기록되지 않으므로 다시 표시해 둡니다.
        _sessions_dirty = True
        raise


def merge_session_gdrive_files(
    session_id: str,
    download_urls: dict[str, str],
    *,
    save: bool = True,
) -> bool:
    """스레드 안전하게 세션의 gdrive_files 메타데이터를 병합하고 updated_at을 갱신합니다."""
    if not download_urls:
        return False
    with _sessions_lock:
        sessions = get_sessions()
        info = sessions.get(session_id)
        if not info:
            return False
        merged_files = dict(info.get("gdrive_files") or {})
        merged_files.update(download_urls)
        info["gdrive_files"] = merged_files
        info["updated_at"] = datetime.now(timezone.utc).isoformat()
    if save:
        _save_sessions()
    return True


def _apply_catalog_fields(info: dict) -> None:
    """세션 dict에 프로그램/회차/라벨 메타데이터를 반영합니다."""
    try:
        title = info.get("title", "")
        context_hint = info.get("context_hint", "")
        labels = normalize_labels(info.get("labels"))
        info["labels"] = labels
        info.update(derive_catalog_fields(title=title, context_hint=context_hint, labels=labels))
    except Exception as exc:
        # 세션 하나의 이상한 값이 모든 세션의 저장을 막으면 안 됩니다.
        logger.warning("세션 분류 필드를 계산하지 못해 건너뜁니다: %s", exc)


# 초기 로드
_load_sessions()


@router.post("/start", response_model=RecordingStartResponse)
async def start_recording(req: RecordingStartRequest):
    """
    새 녹음 세션 시작.
    Chrome Extension에서 녹음 시작 시 호출.
    """
    if req.turbo_stt_enabled:
        raise HTTPException(
            status_code=400,
            detail="Gemini 터보 STT는 제거되었습니다. 로컬 MLX 전사를 사용하세요.",
        )

    session_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]

    # 세션 디렉토리 생성 (청크 저장용 — chunks/ 하위)
    session_dir = settings.recordings_chunks_dir / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    session_info = {
        "title": req.title,
        "url": req.url,
        "context_hint": req.context_hint,
        "labels": normalize_labels(req.labels),
        "selective_language_enabled": bool(req.selective_language_enabled),
        "selective_source_language": req.selective_source_language,
        "selective_output_language": req.selective_output_language,
        "status": "recording",
        "chunk_count": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "gdrive_target_folder": settings.gdrive_folder_id if settings.gdrive_enabled else "",
        "pipeline_config": {
            "src_lang": (
                req.selective_source_language
                if req.selective_language_enabled
                else "ko"
            ),
            "tgt_langs": (
                req.selective_output_language
                if req.selective_language_enabled
                else "ja"
            ),
            "dual_subtitle": False,
            "selective_language_enabled": bool(req.selective_language_enabled),
            "selective_source_language": req.selective_source_language,
            "selective_output_language": req.selective_output_language,
            "selective_pipeline_preset": (
                f"selective_{req.selective_source_language}_to_{req.selective_output_language}_v2"
                if req.selective_language_enabled
                else ""
            ),
            "selective_window_seconds": 8.0,
            "selective_join_gap_seconds": 0.5,
            "selective_vad_threshold": 0.38,
            "stt_engine": settings.stt_engine,
            "whisper_model_size": settings.whisper_model_size,
            "audio_chunk_minutes": settings.audio_chunk_minutes,
            "stt_max_workers": settings.stt_max_workers,
            "vad_enabled": settings.vad_enabled,
            "vad_threshold": settings.vad_threshold,
            "vad_subtitle_overlap_threshold": settings.vad_subtitle_overlap_threshold,
            "demucs_enabled": settings.demucs_enabled,
            "demucs_model": settings.demucs_model,
            "demucs_safe_mode": settings.demucs_safe_mode,
            "demucs_device": settings.demucs_device,
            "demucs_chunk_minutes": settings.demucs_chunk_minutes,
            "demucs_max_audio_minutes": settings.demucs_max_audio_minutes,
            "demucs_timeout_seconds": settings.demucs_timeout_seconds,
            "review_enabled": settings.review_enabled,
            "review_engine": settings.review_engine,
            "translation_engine": settings.translation_engine,
            "translation_batch_size": settings.translation_batch_size,
            "ollama_base_url": settings.ollama_base_url,
            "ollama_translation_model": settings.ollama_translation_model,
            "ollama_review_model": settings.ollama_review_model,
            "ollama_timeout_seconds": settings.ollama_timeout_seconds,
            "review_batch_size": settings.review_batch_size,
            "stt_rescue_initial_gap": (
                False if req.selective_language_enabled else settings.stt_rescue_initial_gap
            ),
            "stt_rescue_gap_seconds": settings.stt_rescue_gap_seconds,
            "stt_rescue_window_seconds": settings.stt_rescue_window_seconds,
            "stt_intro_guard_enabled": settings.stt_intro_guard_enabled,
            "stt_intro_guard_seconds": settings.stt_intro_guard_seconds,
            "stt_intro_isolated_gap_seconds": settings.stt_intro_isolated_gap_seconds,
            "stt_gap_rescue_enabled": (
                False if req.selective_language_enabled else settings.stt_gap_rescue_enabled
            ),
            "stt_gap_rescue_min_gap_seconds": settings.stt_gap_rescue_min_gap_seconds,
            "stt_gap_rescue_max_gap_seconds": settings.stt_gap_rescue_max_gap_seconds,
            "stt_gap_rescue_padding_seconds": settings.stt_gap_rescue_padding_seconds,
            "stt_gap_rescue_min_speech_seconds": settings.stt_gap_rescue_min_speech_seconds,
            "stt_gap_rescue_min_speech_ratio": settings.stt_gap_rescue_min_speech_ratio,
            "stt_gap_rescue_max_gaps": settings.stt_gap_rescue_max_gaps,
        },
    }
    try:
        with _sessions_lock:
            _sessions[session_id] = session_info
            _apply_catalog_fields(_sessions[session_id])
            _save_sessions()
    except Exception as exc:
        # 저장하지 못한 세션이 메모리와 디스크에 유령으로 남지 않게 되돌립니다.
        with _sessions_lock:
            _sessions.pop(session_id, None)
        shutil.rmtree(session_dir, ignore_errors=True)
        logger.error("녹음 세션 저장 실패(%s): %s", session_id, exc)
        raise HTTPException(
            status_code=503,
            detail="세션 기록(sessions.json)을 저장하지 못해 녹음을 시작할 수 없습니다. 서버 로그를 확인하세요.",
        ) from exc

    logger.info(f"녹음 세션 시작: {session_id} (URL: {req.url})")

    return RecordingStartResponse(
        session_id=session_id,
        message="녹음 세션이 시작되었습니다.",
    )


@router.get("/{session_id}/sync-levels")
def recording_sync_levels(session_id: str, position: float = Query(ge=0, le=86400)):
    """기존 WAV 시간축을 쓰는 자막만 재생 소리와 비교할 수 있습니다."""
    info = _sessions.get(session_id)
    if not info or not all(ch.isalnum() or ch in "_-" for ch in session_id):
        raise HTTPException(status_code=404, detail="녹음 세션을 찾을 수 없습니다.")
    if info.get("cc_hybrid_merged"):
        raise HTTPException(status_code=409, detail="공식 자막 시간에 맞춘 회차입니다. CC 자동 싱크를 사용해 주세요.")
    path = settings.recordings_complete_dir / f"{session_id}.wav"
    if not path.is_file() or path.is_symlink():
        raise HTTPException(status_code=404, detail="서버에 이 회차의 녹음 WAV가 없습니다.")
    try:
        return read_sync_levels(path, position)
    except (wave.Error, OSError, EOFError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="이 구간의 녹음 음량을 읽을 수 없습니다.") from exc


@router.post("/sync-anchor", response_model=RecordingSyncAnchorResponse)
async def save_recording_sync_anchor(req: RecordingSyncAnchorRequest):
    """MediaRecorder 시작과 실제 영상 재생의 기준점을 세션에 영구 저장합니다."""
    with _sessions_lock:
        info = _sessions.get(req.session_id)
        if not info:
            raise HTTPException(status_code=404, detail="녹음 세션을 찾을 수 없습니다.")

        info["recording_video_start_time_seconds"] = round(
            float(req.video_start_time_seconds), 3
        )
        info["subtitle_sync_offset_seconds"] = round(
            float(req.subtitle_sync_offset_seconds), 3
        )
        info["recording_sync"] = {
            "recorder_started_at_ms": req.recorder_started_at_ms,
            "video_started_at_ms": req.video_started_at_ms,
            "video_duration_seconds": req.video_duration_seconds,
            "video_was_paused": bool(req.video_was_paused),
            "playback_rate": float(req.playback_rate),
            "method": req.sync_method,
        }
        info["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()

    logger.info(
        "녹음-영상 자동 싱크 저장: %s (video=%.3fs, offset=%+.3fs)",
        req.session_id,
        req.video_start_time_seconds,
        req.subtitle_sync_offset_seconds,
    )
    return RecordingSyncAnchorResponse(
        session_id=req.session_id,
        subtitle_sync_offset_seconds=round(float(req.subtitle_sync_offset_seconds), 3),
        message="녹음-영상 자동 싱크 기준점이 저장되었습니다.",
    )


@router.post("/reference-cc")
async def save_recording_reference_cc(payload: dict):
    """녹음 중인 영상의 한국어 가이드 자막(CC)을 하이브리드 싱크·병합용 참조 파일로 저장한다."""
    import srt as _srt
    from ..services.netflix_subtitles import parse_subtitle_document

    session_id = str(payload.get("session_id") or "").strip()
    subtitle_format = str(payload.get("subtitle_format") or "webvtt").strip().lower()
    subtitle_content = str(payload.get("subtitle_content") or "")
    if not session_id or session_id not in _sessions:
        raise HTTPException(status_code=404, detail="녹음 세션을 찾을 수 없습니다.")
    if not subtitle_content.strip():
        raise HTTPException(status_code=400, detail="가이드 자막 내용이 비어 있습니다.")

    try:
        parsed_subs = await asyncio.to_thread(parse_subtitle_document, subtitle_content, subtitle_format)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"가이드 자막 파싱 실패: {exc}") from exc

    if not parsed_subs:
        raise HTTPException(status_code=400, detail="가이드 자막에서 유효한 대사를 찾지 못했습니다.")

    cc_path = settings.data_dir / "subtitles" / "cc" / f"{session_id}_ko.srt"
    await asyncio.to_thread(atomic_write_text, cc_path, _srt.compose(parsed_subs))

    with _sessions_lock:
        info = _sessions.get(session_id)
        if info is not None:
            info.setdefault("recording_runtime_state", {}).pop("reference_cc_failure", None)
            info["reference_cc_cue_count"] = len(parsed_subs)
            info["updated_at"] = datetime.now(timezone.utc).isoformat()
            _save_sessions()

    logger.info(
        "[%s] 한국어 가이드 자막(CC) 참조본 저장 완료: %d줄 (%s)",
        session_id,
        len(parsed_subs),
        cc_path.name,
    )
    return {
        "session_id": session_id,
        "cue_count": len(parsed_subs),
        "message": "한국어 가이드 자막 참조본이 저장되었습니다.",
    }



def _require_active_chunk_directory(session_id: str) -> Path:
    """세션 잠금을 획득한 상태에서 확인합니다."""
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    session_status = _sessions[session_id].get("status")
    if session_status != "recording":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "recording_session_not_active",
                "message": f"활성 녹음 세션이 아닙니다 (status={session_status}).",
            },
        )

    session_dir = settings.recordings_chunks_dir / session_id
    if not session_dir.exists():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "recording_directory_missing",
                "message": "녹음 저장 디렉토리가 없어 업로드를 계속할 수 없습니다.",
            },
        )
    return session_dir


def _store_recording_chunk(session_id: str, chunk_index: int, content: bytes) -> None:
    # 청크 본문은 잠금 밖에서 준비합니다. 읽기·쓰기 중에도 종료 요청이 올 수 있습니다.
    with tempfile.NamedTemporaryFile(dir=settings.recordings_chunks_dir) as pending:
        pending.write(content)
        pending.flush()
        with _sessions_lock:
            # 청크 공개와 메타데이터 갱신 사이에 병합·폐기 작업이 시작되지 않게 합니다.
            with _session_operations_lock:
                session_dir = _require_active_chunk_directory(session_id)
                if session_id in _session_operations:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "recording_operation_in_progress",
                            "message": "녹음 종료 처리 중이라 청크를 추가할 수 없습니다.",
                        },
                    )
                path = session_dir / f"chunk_{chunk_index:06d}.webm"
                try:
                    os.link(pending.name, path)
                except FileExistsError:
                    if path.stat().st_size != len(content) or path.read_bytes() != content:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "recording_chunk_conflict",
                                "message": "같은 번호에 다른 청크가 이미 저장되어 있습니다.",
                            },
                        )

                info = _sessions[session_id]
                info["chunk_count"] = max(int(info.get("chunk_count") or 0), chunk_index + 1)
                now_iso = datetime.now(timezone.utc).isoformat()
                info["last_chunk_at"] = now_iso
                info["updated_at"] = now_iso
            _save_sessions()


@router.post("/chunk")
async def upload_chunk(
    session_id: str = Form(...),
    chunk_index: int = Form(..., ge=0, le=_MAX_CHUNK_INDEX),
    audio: UploadFile = File(...),
):
    """
    오디오 청크 업로드.
    Chrome Extension에서 30초마다 호출.
    메모리에 쌓지 않고 즉시 파일로 저장하여 장시간 안정성 확보.
    """
    with _sessions_lock:
        _require_active_chunk_directory(session_id)

    content = await audio.read(_MAX_CHUNK_BYTES + 1)
    if len(content) > _MAX_CHUNK_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "recording_chunk_too_large",
                "message": f"오디오 청크가 {_MAX_CHUNK_BYTES // (1024 * 1024)}MB를 넘습니다.",
            },
        )
    await asyncio.to_thread(_store_recording_chunk, session_id, chunk_index, content)

    logger.debug(f"청크 저장: {session_id}/chunk_{chunk_index:06d}.webm ({len(content)} bytes)")

    return {"status": "ok", "chunk_index": chunk_index}


@router.patch("/{session_id}/title")
async def update_session_title(session_id: str, body: SessionTitleUpdateRequest):
    """
    세션 타이틀 업데이트.
    URL 변경 시 새 페이지 로딩 완료 후 정확한 타이틀로 갱신하기 위해 사용.
    """
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    new_title = body.title
    if new_title:
        with _sessions_lock:
            info = _sessions.get(session_id)
            if info is None:
                raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")
            info["title"] = new_title
            # updated_at 을 올리지 않으면 디스크의 최신본과 병합할 때 이 변경이
            # 오래된 것으로 판정돼 되돌려집니다.
            info["updated_at"] = datetime.now(timezone.utc).isoformat()
            _apply_catalog_fields(info)
        _save_sessions()
        logger.info(f"세션 타이틀 업데이트: {session_id} → {new_title}")

    return {"status": "ok", "title": (_sessions.get(session_id) or {}).get("title", "")}


@router.patch("/{session_id}/runtime-state")
async def update_session_runtime_state(session_id: str, body: dict):
    """확장 프로그램의 마지막 종료 감시 판단을 세션 진단 정보로 저장합니다."""
    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    if body.get("heartbeat") is True:
        # 광고 등으로 청크가 오지 않아도 살아 있는 녹음임을 알리는 신호입니다.
        with _sessions_lock:
            session = _sessions.get(session_id)
            if session is not None and session.get("status") in {"recording", "finalizing"}:
                session["updated_at"] = datetime.now(timezone.utc).isoformat()
                _save_sessions()
        return {"status": "ok"}

    watchdog = body.get("silence_watchdog")
    failure = body.get("reference_cc_failure")
    failure_codes = (
        "track_info_unavailable", "track_unavailable", "download_unavailable",
        "download_failed", "collection_failed", "save_failed",
    )
    if not isinstance(watchdog, dict) and failure not in failure_codes:
        raise HTTPException(status_code=422, detail="유효한 녹음 진단 정보가 필요합니다.")
    with _sessions_lock:
        session = _sessions[session_id]
        diagnostics = session.setdefault("recording_runtime_state", {})
        if isinstance(watchdog, dict):
            diagnostics["silence_watchdog"] = watchdog
        elif session.get("reference_cc_cue_count"):
            return {"status": "ok"}
        if failure in failure_codes and not session.get("reference_cc_cue_count"):
            diagnostics["reference_cc_failure"] = failure
            logger.warning("[%s] 공식 자막 수집 실패: %s", session_id, failure)
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()
    return {"status": "ok"}


@router.post("/finalize", response_model=RecordingFinalizeResponse)
async def finalize_recording(req: RecordingFinalizeRequest):
    """
    녹음 완료 처리.
    URL 변경 감지 또는 수동 종료 시 호출.
    청크들을 하나의 WAV 파일로 병합.
    """
    session_id = req.session_id

    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    session_dir = settings.recordings_chunks_dir / session_id
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="세션 디렉토리를 찾을 수 없습니다.")

    # finalize 와 abort 가 같은 세션 디렉토리에서 동시에 merge_webm_chunks 를
    # 호출하면 공유 임시 파일 이름을 두고 서로의 산출물을 읽거나 디렉토리 정리를
    # 서로 방해합니다. 세션 단위 직렬화로 이를 막습니다. 점유를 먼저 얻어야
    # 중복 호출이 거절되기 전에 첫 호출의 상태와 사유를 덮어쓰지 못합니다.
    _acquire_session_operation(session_id, "녹음 완료 처리")

    # 출력 파일명: 세션 ID → complete/ 폴더에 저장
    output_filename = f"{session_id}.wav"
    output_path = settings.recordings_complete_dir / output_filename

    try:
        with _sessions_lock:
            _sessions[session_id]["status"] = "finalizing"
            _sessions[session_id]["finalize_reason"] = req.finalize_reason
            # 병합 시 updated_at 이 없으면 디스크 최신본에 밀려 "finalizing" 전환이
            # 되돌아가 팝업의 중복 finalize 방지와 planManualStop 판단이 깨집니다.
            _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()

        trimmed_silent_chunks = 0
        if req.trim_trailing_silent_chunks:
            trimmed_silent_chunks = _quarantine_trailing_silent_chunks(
                session_id,
                session_dir,
            )
            if trimmed_silent_chunks:
                original_count = int(_sessions[session_id].get("chunk_count") or 0)
                _sessions[session_id]["chunk_count"] = max(
                    0,
                    original_count - trimmed_silent_chunks,
                )
                _sessions[session_id]["trimmed_trailing_silent_chunks"] = (
                    trimmed_silent_chunks
                )
                _save_sessions()
                logger.info(
                    "지속 무음 꼬리 %d개 청크 격리: %s",
                    trimmed_silent_chunks,
                    session_id,
                )

        missing_chunks = _record_missing_chunks(session_id, session_dir)

        # 청크 병합 → WAV
        await merge_webm_chunks(session_dir, output_path)

        # 오디오 길이 확인
        duration = await get_audio_duration(output_path)

        # 회차 전환이나 탭 닫힘만으로 끝까지 녹음했다고 볼 수 없습니다.
        # 완료 시점의 재생 위치 대신 시작 때 확인한 본편 길이와 실제 WAV를 비교합니다.
        sync = _sessions[session_id].get("recording_sync") or {}
        expected = sync.get("video_duration_seconds")
        covered = (duration or 0.0) * (sync.get("playback_rate") or 1.0)
        incomplete_reason = ""
        if missing_chunks:
            incomplete_reason = f"녹음 조각 {len(missing_chunks)}개가 누락됐습니다."
        elif (duration or 0.0) < settings.min_auto_pipeline_seconds:
            incomplete_reason = f"녹음이 {settings.min_auto_pipeline_seconds:.1f}초보다 짧습니다."
        elif expected and covered < expected * 0.95:
            incomplete_reason = f"본편 {expected / 60:.1f}분 중 녹음 분량이 {covered / 60:.1f}분입니다."
        elif not expected and req.finalize_reason in {"tab_closed", "left_playback_page"}:
            incomplete_reason = "본편 종료를 확인하기 전에 재생 화면을 닫았습니다."

        if incomplete_reason:
            incomplete_path = settings.recordings_incomplete_dir / output_filename
            incomplete_path.parent.mkdir(parents=True, exist_ok=True)
            if incomplete_path.exists() or incomplete_path.is_symlink():
                incomplete_path.unlink()
            shutil.move(str(output_path), str(incomplete_path))

            _sessions[session_id]["detail"] = incomplete_reason
            _sessions[session_id]["status"] = "incomplete"
            _sessions[session_id]["filename"] = output_filename
            _sessions[session_id]["duration_seconds"] = duration
            _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
            _save_sessions()

            logger.warning(
                f"미완성 녹음: {output_filename} {incomplete_reason} "
                f"(청크 {_sessions[session_id]['chunk_count']}개, "
                f"길이 {(duration or 0):.2f}초) → incomplete/ 자동 자막 처리 생략"
            )

            # 청크 디렉토리 정리
            for f in session_dir.iterdir():
                f.unlink(missing_ok=True)
            session_dir.rmdir()
            clear_session_runtime_secrets(session_id)

            return RecordingFinalizeResponse(
                session_id=session_id,
                filename=output_filename,
                duration_seconds=duration,
                message=f"{incomplete_reason} 자동 자막 처리를 생략했습니다.",
            )

        # 클라우드 전사가 꺼져 있어도 녹음 파일은 재처리할 수 있게 보관합니다.
        speech_blocked = settings.cloud_only and not settings.allow_gcp_free_trial_speech
        start_pipeline = settings.auto_pipeline_enabled and not speech_blocked
        if start_pipeline:
            _sessions[session_id]["status"] = "waiting_stt"
            _sessions[session_id]["detail"] = "STT 파이프라인 시작 대기 중..."
        else:
            _sessions[session_id]["status"] = "ready"
            _sessions[session_id]["detail"] = (
                "녹음 보관 완료 · 클라우드 음성 인식 사용이 꺼져 있습니다." if speech_blocked
                else "자동 자막 처리가 꺼져 있습니다. 재시작 버튼으로 자막 처리를 시작할 수 있습니다."
            )
        _sessions[session_id]["filename"] = output_filename
        _sessions[session_id]["duration_seconds"] = duration
        _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()

        logger.info(
            f"녹음 완료: {output_filename} "
            f"(청크 {_sessions[session_id]['chunk_count']}개, "
            f"길이 {(duration or 0) / 60:.1f}분)"
        )

        # 청크 디렉토리 정리
        for f in session_dir.iterdir():
            f.unlink(missing_ok=True)
        session_dir.rmdir()

        # 비동기로 STT + 번역 파이프라인 직접 시작 (Watcher 의존 제거)
        if start_pipeline:
            _spawn_background_task(_run_pipeline_safe(session_id, output_path))
            message_text = "녹음 파일이 생성되었습니다. STT 처리가 곧 시작됩니다."
        else:
            clear_session_runtime_secrets(session_id)
            message_text = "녹음 파일이 생성되었습니다. 자동 자막 처리가 비활성화되어 준비 완료 상태로 대기합니다."

        return RecordingFinalizeResponse(
            session_id=session_id,
            filename=output_filename,
            duration_seconds=duration,
            message=message_text,
        )

    except Exception:
        clear_session_runtime_secrets(session_id)
        logger.exception(f"녹음 완료 실패: {session_id}")
        await _keep_chunks_after_finalize_failure(session_id, session_dir)
        raise HTTPException(
            status_code=500,
            detail="녹음 완료 처리에 실패했습니다. 남은 오디오는 미완성 녹음으로 보관됩니다. 서버 로그를 확인하세요.",
        )
    finally:
        _release_session_operation(session_id)


async def _keep_chunks_after_finalize_failure(session_id: str, session_dir: Path) -> None:
    """finalize 가 실패해도 청크를 잃지 않게 미완성 녹음으로 남깁니다.

    ``error`` 로 두면 abort 가 거절되고 청크 폴더는 어떤 정리 작업도 보지 않아
    디스크에 영구히 남기 때문입니다. 호출한 쪽이 세션 작업 점유를 쥐고 있습니다.
    """
    try:
        has_chunks = session_dir.is_dir() and any(session_dir.glob("chunk_*.webm"))
    except OSError:
        has_chunks = False
    try:
        if has_chunks:
            await _abort_recording_locked(RecordingAbortRequest(session_id=session_id), session_id)
            return
        with _sessions_lock:
            if session_id in _sessions:
                _sessions[session_id]["status"] = "error"
                _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()
    except Exception:
        logger.exception("finalize 실패 뒤 상태 정리도 실패했습니다: %s", session_id)


@router.post("/abort", response_model=RecordingAbortResponse)
async def abort_recording(req: RecordingAbortRequest):
    """
    녹음 수동 중단 처리.
    사용자가 녹음 중단 버튼을 눌렀을 때 호출.
    확인한 폐기 요청만 삭제하고 그 외에는 미완성 WAV로 보관합니다. 자막은 만들지 않습니다.
    """
    session_id = req.session_id

    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    # 완료·처리 중 세션을 늦게 도착한 abort 로 건드리지 않습니다. ready 는 finalize 가
    # 끝난 완성 녹음이므로 대상이 아닙니다. abort 는 녹음 중(recording)과 병합 중
    # (finalizing)에 허용하고, finalize 가 실패해 청크가 남은 error/incomplete 도
    # 청크가 있을 때만 허용합니다(미완성 녹음으로 다시 보관하는 재시도).
    status = str(_sessions[session_id].get("status") or "")
    chunk_dir = settings.recordings_chunks_dir / session_id
    has_leftover_chunks = chunk_dir.is_dir() and any(chunk_dir.glob("chunk_*.webm"))
    if status not in {"recording", "finalizing"} and not (
        status in {"error", "incomplete"} and has_leftover_chunks
    ):
        raise HTTPException(
            status_code=409,
            detail=f"현재 상태({status or '알 수 없음'})에서는 녹음을 중단할 수 없습니다.",
        )

    # finalize 와 같은 청크 디렉토리를 공유하므로 함께 실행되지 않게 합니다.
    # 확장이 저장 실패 시 finalize 도중 abort 를 쏘는 경로가 실제로 있습니다.
    _acquire_session_operation(session_id, "녹음 중단 처리")
    try:
        # 확인창을 연 뒤 이미 보존·완료 처리에 들어간 세션은 뒤늦게 폐기할 수 없습니다.
        if req.discard and _sessions.get(session_id, {}).get("status") != "recording":
            raise HTTPException(status_code=409, detail="녹음 상태가 바뀌어 폐기하지 않았습니다.")
        # 409로 거절될 abort 가 진행 중인 finalize 의 터보 STT 키를 지우지 않도록
        # 작업 점유를 얻은 뒤에 비웁니다.
        clear_session_runtime_secrets(session_id)
        return await _abort_recording_locked(req, session_id)
    finally:
        _release_session_operation(session_id)


async def _abort_recording_locked(req: RecordingAbortRequest, session_id: str):
    if req.discard:
        chunk_count = _sessions[session_id].get("chunk_count")
        discard_recording_artifacts(session_id, _sessions[session_id])
        delete_recording_sessions([session_id])
        logger.info(f"영상 도중 중지한 녹음 삭제: {session_id} (청크 {chunk_count}개)")
        return RecordingAbortResponse(
            session_id=session_id,
            message="영상 도중 중지한 녹음을 삭제했습니다. 자막은 만들지 않습니다.",
        )

    session_dir = settings.recordings_chunks_dir / session_id

    # 청크가 없는 경우 (빈 녹음)
    if not session_dir.exists() or not any(session_dir.iterdir()):
        _sessions[session_id]["status"] = "incomplete"
        _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()
        # 빈 디렉토리 정리
        if session_dir.exists():
            session_dir.rmdir()
        logger.info(f"녹음 중단 (청크 없음): {session_id}")
        return RecordingAbortResponse(
            session_id=session_id,
            message="녹음이 중단되었습니다 (청크 없음).",
        )

    # 청크를 WAV로 병합 → incomplete/ 폴더에 저장
    output_filename = f"{session_id}.wav"
    output_path = settings.recordings_incomplete_dir / output_filename

    try:
        if req.trim_trailing_silent_chunks:
            trimmed_count = _quarantine_trailing_silent_chunks(
                session_id, session_dir, min_kept_chunks=1
            )
            if trimmed_count:
                _sessions[session_id]["trimmed_trailing_silent_chunks"] = trimmed_count
                _sessions[session_id]["chunk_count"] = max(
                    0, int(_sessions[session_id].get("chunk_count") or 0) - trimmed_count
                )
                _save_sessions()
        _record_missing_chunks(session_id, session_dir)
        await merge_webm_chunks(session_dir, output_path)
        duration = await get_audio_duration(output_path)

        _sessions[session_id]["status"] = "incomplete"
        _sessions[session_id]["filename"] = output_filename
        _sessions[session_id]["duration_seconds"] = duration
        _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()

        logger.info(
            f"녹음 중단: {output_filename} "
            f"(청크 {_sessions[session_id]['chunk_count']}개, "
            f"길이 {(duration or 0) / 60:.1f}분) → incomplete/"
        )

        # 청크 디렉토리 정리
        for f in session_dir.iterdir():
            f.unlink(missing_ok=True)
        session_dir.rmdir()

        return RecordingAbortResponse(
            session_id=session_id,
            filename=output_filename,
            duration_seconds=duration,
            message="녹음이 중단되었습니다. 자막 처리는 실행되지 않습니다.",
        )

    except Exception:
        _sessions[session_id]["status"] = "incomplete"
        _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()
        logger.exception(f"녹음 중단 처리 실패: {session_id}")
        # 중단은 에러 대신 incomplete로 남김 (WAV 병합 실패해도 치명적이지 않음)
        return RecordingAbortResponse(
            session_id=session_id,
            message="녹음이 중단되었습니다 (WAV 병합 실패). 오디오 청크는 보관됩니다.",
        )


@router.post("/retry", response_model=RecordingRetryResponse)
async def retry_recording_pipeline(req: RecordingRetryRequest):
    """
    오류 또는 중단된 세션의 파이프라인을 남은 단계부터 재시작합니다.
    기존 STT/번역/교정 체크포인트를 스캔하여 완료된 작업은 재사용하고
    실패하거나 남은 단계부터 비동기로 파이프라인을 재개합니다.
    """
    session_id = req.session_id
    _load_sessions()

    if session_id not in _sessions:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    session_info = _sessions[session_id]
    if not settings.generation_enabled:
        from ..config import AI_DISABLED_MESSAGE

        raise HTTPException(status_code=409, detail=AI_DISABLED_MESSAGE)
    session_status = str(session_info.get("status") or "")
    if session_status in {"done", "recording", "finalizing"}:
        raise HTTPException(
            status_code=409,
            detail=f"현재 상태({session_status})에서는 파이프라인을 재시작할 수 없습니다.",
        )

    # 위 검사와 태스크 생성 사이에는 다른 요청이 끼어들 수 있었습니다(TOCTOU).
    # 두 요청이 모두 통과하면 같은 세션의 파이프라인이 두 개 생성되고, 먼저
    # 끝난 쪽이 공유 job 레코드를 지워 아직 실행 중인 쪽이 화면에서 사라집니다.
    # 원자적으로 세션을 점유합니다.
    _acquire_session_operation(session_id, "파이프라인 재시작")

    try:
        # 작업 목록 조회는 디스크를 읽으므로 이벤트 루프를 막지 않게 스레드에서 돌립니다.
        running_jobs = await asyncio.to_thread(
            list_background_jobs, settings.base_dir, force_refresh=True
        )
        if any(job.get("session_id") == session_id for job in running_jobs):
            raise HTTPException(
                status_code=409,
                detail="이미 실행 중이거나 대기 중인 파이프라인입니다.",
            )
        audio_path, response = await _retry_recording_pipeline_claimed(req, session_id, session_info)
    except BaseException:
        _release_session_operation(session_id)
        raise

    # 점유권을 태스크로 넘기고, 끝나면 해제합니다. 이 뒤로는 예외 경로가 없어야
    # 실행 중인 파이프라인의 점유가 먼저 풀리지 않습니다.
    task = _spawn_background_task(_run_pipeline_safe(session_id, audio_path))
    task.add_done_callback(lambda _task: _release_session_operation(session_id))
    return response


async def _retry_recording_pipeline_claimed(
    req: RecordingRetryRequest, session_id: str, session_info: dict
) -> tuple[Path, RecordingRetryResponse]:
    # 오디오 파일 찾기 (complete/ -> incomplete/ -> 세션 filename 순)
    audio_path = settings.recordings_complete_dir / f"{session_id}.wav"
    if not audio_path.exists():
        audio_path = settings.recordings_incomplete_dir / f"{session_id}.wav"
    if not audio_path.exists():
        filename = session_info.get("filename")
        if filename:
            cand1 = settings.recordings_complete_dir / filename
            cand2 = settings.recordings_incomplete_dir / filename
            if cand1.exists():
                audio_path = cand1
            elif cand2.exists():
                audio_path = cand2

    if not audio_path.exists():
        raise HTTPException(
            status_code=400,
            detail=f"세션의 오디오 파일({session_id}.wav)을 찾을 수 없어 재시작할 수 없습니다.",
        )

    # 어디서부터 재시작되는지 스캔
    src_lang = session_info.get("src_lang") or session_info.get("pipeline_config", {}).get("src_lang", "ko")
    src_srt_path = settings.data_dir / "subtitles" / src_lang / f"{audio_path.stem}.srt"
    ja_srt_path = settings.data_dir / "subtitles" / "ja" / f"{audio_path.stem}.srt"

    if src_srt_path.exists() and src_srt_path.stat().st_size > 0:
        if ja_srt_path.exists() and ja_srt_path.stat().st_size > 0:
            resume_stage = "자막 보정 및 최종 동기화"
        else:
            resume_stage = "번역 및 AI 교정"
    else:
        resume_stage = "STT 음성 인식 (체크포인트 복구)"
        # 원본 SRT 가 있으면 STT 를 건너뛰므로, 음성 인식이 필요한 때만 거절합니다.
        if settings.cloud_only and not settings.allow_gcp_free_trial_speech:
            raise HTTPException(409, "클라우드 음성 인식 사용이 꺼져 있습니다. 녹음은 보관됩니다.")

    logger.info(
        f"[{session_id}] 사용자 UI 요청으로 파이프라인 재시작 "
        f"(시작 단계: {resume_stage}, 오디오: {audio_path.name})"
    )

    # 세션 상태 갱신
    update_session_status(session_id, "waiting_stt", f"파이프라인 재시작 중 ({resume_stage})...")

    return audio_path, RecordingRetryResponse(
        ok=True,
        session_id=session_id,
        message=f"'{session_info.get('title', session_id)}' 세션이 {resume_stage} 단계부터 재시작되었습니다.",
        resume_stage=resume_stage,
    )


_background_tasks: set[asyncio.Task] = set()


def _spawn_background_task(coro) -> asyncio.Task:
    """태스크 참조를 붙들어 두어 실행 도중 회수되지 않게 합니다."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _record_missing_chunks(session_id: str, session_dir: Path) -> list[int]:
    """0 부터 마지막 번호 사이에 빠진 청크 번호를 세션에 남깁니다.

    빠진 청크 뒤의 오디오는 그만큼 앞당겨져 자막 싱크가 어긋납니다. 보정은
    할 수 없으므로 누락을 기록하고 자동 자막 처리를 막습니다.
    """
    try:
        present = {
            int(path.stem.split("_")[1]) for path in session_dir.glob("chunk_*.webm")
        }
    except (OSError, ValueError, IndexError):
        return []
    if not present:
        return []
    missing = [index for index in range(max(present) + 1) if index not in present]
    if missing:
        logger.warning(
            "[%s] 오디오 청크 %d개가 빠져 있습니다(번호: %s). 이후 자막 싱크가 어긋날 수 있습니다.",
            session_id,
            len(missing),
            missing[:20],
        )
        with _sessions_lock:
            info = _sessions.get(session_id)
            if info is not None:
                info["missing_chunks"] = missing
    return missing


# 청크는 약 30초마다 올라옵니다. 이 시간 동안 아무 소식이 없으면 끊긴 녹음으로 봅니다.
STALLED_RECORDING_SECONDS = 600
# 서버 재시작 직후에도 브라우저는 같은 세션에 청크를 계속 올리므로, 재시작 시각부터 다시 셉니다.
_PROCESS_STARTED_AT = time.time()
# 직전 점검과 이 시간보다 더 벌어지면 PC 가 절전했다 깬 것으로 봅니다.
_SLEEP_GAP_SECONDS = 180
_last_stall_check_at: float | None = None


def _recording_last_activity(session_id: str, info: dict) -> float:
    """세션이 마지막으로 움직인 시각(epoch 초)입니다. 서버 시작 시각보다 이르지 않습니다."""
    latest = _PROCESS_STARTED_AT
    for key in ("last_chunk_at", "updated_at", "created_at"):
        parsed = _parse_updated_at(info.get(key))
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            latest = max(latest, parsed.timestamp())
    chunk_dir = settings.recordings_chunks_dir / session_id
    try:
        for path in chunk_dir.glob("chunk_*.webm"):
            latest = max(latest, path.stat().st_mtime)
    except OSError:
        pass
    return latest


async def recover_stalled_recordings(stale_seconds: float | None = None) -> list[str]:
    """오래 소식이 없는 recording/finalizing 세션을 미완성 녹음으로 보관합니다.

    서버나 브라우저가 비정상 종료되면 세션이 영구히 recording 으로 남습니다.
    진행 중인 녹음을 건드리지 않도록 "마지막 청크 수신 이후 충분히 오래" 일 때만
    움직이며, 오디오는 지우지 않고 기존 abort 와 같은 방식으로 보관합니다.
    """
    global _PROCESS_STARTED_AT, _last_stall_check_at
    limit = STALLED_RECORDING_SECONDS if stale_seconds is None else stale_seconds
    now = time.time()
    previous_check, _last_stall_check_at = _last_stall_check_at, now
    if previous_check is not None and now - previous_check > _SLEEP_GAP_SECONDS:
        # 절전에서 깨면 시계가 한 번에 건너뜁니다. 녹음기도 멈춰 있었으므로
        # 이번 점검은 건너뛰고 모든 세션에 다시 판정 시간을 줍니다.
        logger.warning("점검 간격이 %.0f초로 길어 절전으로 보고 끊긴 녹음 판정을 미룹니다.", now - previous_check)
        _PROCESS_STARTED_AT = now
        return []
    recovered: list[str] = []
    for session_id, info in list(snapshot_sessions().items()):
        if info.get("status") not in {"recording", "finalizing"}:
            continue
        if time.time() - _recording_last_activity(session_id, info) < limit:
            continue
        try:
            _acquire_session_operation(session_id, "끊긴 녹음 정리")
        except HTTPException:
            continue  # finalize·abort 등이 처리 중입니다.
        try:
            current = _sessions.get(session_id)
            if (
                current is None
                or current.get("status") not in {"recording", "finalizing"}
                or time.time() - _recording_last_activity(session_id, current) < limit
            ):
                continue
            logger.warning("[%s] 오래 청크가 오지 않아 미완성 녹음으로 보관합니다.", session_id)
            clear_session_runtime_secrets(session_id)
            await _abort_recording_locked(RecordingAbortRequest(session_id=session_id), session_id)
            update_session_status(
                session_id,
                "incomplete",
                "녹음이 중간에 끊겨 미완성 녹음으로 보관했습니다. 녹음 기록에서 다시 시도할 수 있습니다.",
            )
            recovered.append(session_id)
        except Exception:
            logger.exception("끊긴 녹음 정리 실패: %s", session_id)
        finally:
            _release_session_operation(session_id)
    return recovered


def _is_transient_pipeline_error(exc: Exception) -> bool:
    """자동 재시도가 가능한 일시적 시스템/I/O/소켓/네트워크 오류인지 판별합니다."""
    from ..services.pipeline import SubtitleQualityError
    from ..services.pipeline_stages.stt_stage import GcpSpeechCreditGuardError
    from ..services.translation.base import RecoverableTranslationError

    # 크레딧 가드는 설정을 바꾸기 전에는 다시 돌려도 같은 이유로 멈춥니다.
    if isinstance(
        exc,
        (SubtitleQualityError, GcpSpeechCreditGuardError, FileNotFoundError, PermissionError, KeyError),
    ):
        return False

    if isinstance(exc, RecoverableTranslationError):
        return True

    if isinstance(
        exc,
        (
            BrokenPipeError,
            ConnectionResetError,
            ConnectionRefusedError,
            ConnectionError,
            TimeoutError,
            asyncio.TimeoutError,
        ),
    ):
        return True

    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (32, 54, 60, 104, 110):
        return True

    err_str = str(exc).lower()
    transient_keywords = (
        "broken pipe",
        "connection reset",
        "connection refused",
        "remotedisconnected",
        "timed out",
        "timeout",
    )
    return any(keyword in err_str for keyword in transient_keywords)


async def _run_pipeline_safe(
    session_id: str,
    audio_path: Path,
    max_retries: int = 3,
    initial_backoff_seconds: float = 5.0,
):
    """파이프라인을 안전하게 실행하고 일시적 오류 시 지수 백오프로 자동 재시도하며 세션 상태를 갱신"""
    from ..services.pipeline import run_full_pipeline, set_session_status
    from ..services.translation.base import RecoverableTranslationError
    from ..services.pipeline_runtime import (
        clear_pipeline_activity,
        register_pipeline_activity,
    )

    attempt = 0
    backoff = initial_backoff_seconds

    try:
        while True:
            try:
                await run_full_pipeline(session_id, audio_path)
                # 파이프라인 완료 시 세션 상태 갱신
                if session_id in _sessions:
                    _sessions[session_id]["status"] = "done"
                    _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
                    _save_sessions()
                return
            except Exception as e:
                attempt += 1
                is_transient = _is_transient_pipeline_error(e)
                if is_transient and attempt <= max_retries:
                    logger.warning(
                        f"[{session_id}] 파이프라인 일시적 오류 감지 ({e}), "
                        f"{backoff:.1f}초 후 자동 재시도합니다 (시도 {attempt}/{max_retries})"
                    )
                    register_pipeline_activity(
                        session_id,
                        phase="queued",
                        source="retry_backoff",
                    )
                    # 번역 단계의 일시 오류는 STT 를 다시 하지 않으므로 상태를 되돌리지 않습니다.
                    retry_status = (
                        "waiting_translation"
                        if isinstance(e, RecoverableTranslationError)
                        else "waiting_stt"
                    )
                    set_session_status(
                        session_id,
                        retry_status,
                        f"일시적 오류 감지, 자동 재시도 중 ({attempt}/{max_retries})...",
                    )
                    if session_id in _sessions:
                        _sessions[session_id]["status"] = retry_status
                        _sessions[session_id]["detail"] = f"자동 재시도 대기 중 ({attempt}/{max_retries}): {e}"
                        _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
                        _save_sessions()
                    await asyncio.sleep(backoff)
                    backoff *= 2.0
                    continue

                logger.exception(f"파이프라인 최종 실패: {session_id} (시도 {attempt}회)")
                if session_id in _sessions:
                    _sessions[session_id]["status"] = "error"
                    _sessions[session_id]["detail"] = str(e)
                    _sessions[session_id]["updated_at"] = datetime.now(timezone.utc).isoformat()
                    _save_sessions()
                return
    finally:
        clear_pipeline_activity(session_id)


@router.get("/list")
async def list_recordings(include_experimental: bool = False) -> list[RecordingListItem]:
    """녹음 세션 목록 조회 (처리 중인 세션은 detail + progress 포함)"""
    from ..services.pipeline import get_session_status as get_pipeline_status

    _load_sessions()

    repaired_any = False
    for sid, info in list(_sessions.items()):
        status = info.get("status", "")
        if status in ("done", "error", "recording", "finalizing", "processing", "incomplete"):
            continue
        repaired_any = sync_session_status_from_artifacts(sid) or repaired_any
    if repaired_any:
        _save_sessions()

    items = []
    for sid, info in list(_sessions.items()):
        if sid.startswith("live_") or str(info.get("source_kind") or "").endswith("_subtitles"):
            continue
        if not include_experimental and is_experimental_session(
            title=info.get("title", ""),
            labels=info.get("labels"),
        ):
            continue

        status = _coerce_processing_status(info.get("status", "recording"))
        detail = info.get("detail") or None
        progress = None

        # 파이프라인 메모리 상태에서 detail 조회
        pipeline_info = get_pipeline_status(sid)
        if pipeline_info:
            detail = pipeline_info.get("detail") or detail
            progress = _calc_progress(status, detail)
        else:
            progress = _calc_progress(status, "")

        items.append(RecordingListItem(
            session_id=sid,
            title=info.get("title", ""),
            url=info.get("url", ""),
            status=status,
            chunk_count=info.get("chunk_count", 0),
            filename=info.get("filename"),
            created_at=info.get("created_at", datetime.now(timezone.utc).isoformat()),
            detail=detail,
            progress=progress,
            duration_seconds=info.get("duration_seconds"),
        ))

    # 최신순 정렬
    items.sort(key=lambda x: x.created_at, reverse=True)
    return items


@router.get("/background-jobs")
async def get_background_jobs() -> list[dict]:
    """자막 관련 백그라운드 작업 상태 요약."""
    return await asyncio.to_thread(list_background_jobs, settings.base_dir)
