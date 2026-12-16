"""장기 실행 시 로컬 산출물 용량을 관찰하고 선택적으로 정리합니다."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from ..config import settings

logger = logging.getLogger(__name__)


def _directory_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return total
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


# 이 상태의 세션은 더 이상 작업 중이 아닙니다. 그 밖의 상태는 살아 있는 세션으로 봅니다.
_FINISHED_STATUSES = {"done", "done_ko_only", "error"}


def _protected_session_ids() -> set[str]:
    """지우면 안 되는 세션 ID. 작업 중인 세션과 미완성 보존 세션이다."""
    from ..routers.recording import snapshot_sessions
    from .background_job_state import list_jobs

    protected = {
        sid for sid, info in snapshot_sessions().items()
        if str((info or {}).get("status") or "") not in _FINISHED_STATUSES
    }
    protected.update(
        job["session_id"] for job in list_jobs()
        if isinstance(job, dict) and job.get("session_id")
    )
    return protected


def _delete_files_older_than(path: Path, retention_days: int) -> int:
    if retention_days <= 0 or not path.exists():
        return 0
    try:
        protected = _protected_session_ids()
    except Exception as exc:
        # 세션 상태를 모르면 작업 중인 파일을 지울 수 있으니 이번 정리는 건너뜁니다.
        logger.warning("[유지보수] 세션 상태를 읽지 못해 보존 기간 정리를 건너뜁니다: %s", exc)
        return 0
    cutoff = time.time() - retention_days * 86400
    deleted = 0
    for item in path.rglob("*"):
        try:
            top_name = item.relative_to(path).parts[0]
            if any(top_name.startswith(sid) for sid in protected):
                continue
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
                deleted += 1
        except OSError as exc:
            logger.warning("보존 정책 파일 정리 실패: %s: %s", item, exc)
    # 파일을 지운 뒤 비어 버린 하위 폴더를 정리합니다.
    for sub in sorted((d for d in path.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
        try:
            sub.rmdir()
        except OSError:
            pass
    return deleted


def _corrupt_sessions_file_present() -> bool:
    """손상돼 옆으로 옮긴 sessions.json 이 남아 있는지 확인합니다."""
    from ..routers.recording import _sessions_file

    try:
        return any(_sessions_file.parent.glob(f"{_sessions_file.name}.corrupt-*"))
    except OSError:
        return False


def _delete_orphan_recordings(retention_hours: int = 1) -> int:
    """세션 목록(sessions.json)에 등록되어 있지 않은 고아 WAV 파일을 정리합니다."""
    if not settings.recordings_complete_dir.exists():
        return 0
    from ..routers.recording import snapshot_sessions

    if _corrupt_sessions_file_present():
        # 옛 세션이 손상 파일에만 남았을 수 있어 고아로 단정하지 않습니다.
        logger.warning("[유지보수] 손상된 sessions.json 백업이 있어 고아 오디오 정리를 건너뜁니다.")
        return 0
    sessions = snapshot_sessions()
    if not sessions:
        # 세션 저장소를 읽지 못한 상태에서는 모든 WAV가 고아로 보이므로 지우지 않습니다.
        logger.warning("[유지보수] 세션 목록이 비어 있어 고아 오디오 정리를 건너뜁니다.")
        return 0
    valid_filenames = {info.get("filename", "") for info in sessions.values() if info.get("filename")}
    valid_session_ids = set(sessions.keys())

    cutoff = time.time() - retention_hours * 3600
    deleted = 0
    for item in settings.recordings_complete_dir.glob("*.wav"):
        try:
            if not item.is_file() or item.stat().st_mtime >= cutoff:
                continue
            stem = item.stem
            base_stem = stem.removesuffix("_vocals")
            if item.name not in valid_filenames and stem not in valid_session_ids and base_stem not in valid_session_ids:
                item.unlink()
                deleted += 1
                logger.info("[유지보수] 고아 오디오 파일 자동 정리: %s", item.name)
        except OSError as exc:
            logger.warning("고아 오디오 파일 정리 실패: %s: %s", item, exc)
    return deleted


def _delete_expired_incomplete_recordings(retention_days: int) -> int:
    """보관 기간이 지난 미완성 녹음을 세션 기록과 함께 지웁니다."""
    if retention_days <= 0:
        return 0
    from ..routers.recording import (
        _load_sessions,
        _parse_updated_at,
        delete_recording_sessions,
        discard_recording_artifacts,
        snapshot_sessions,
    )

    _load_sessions()
    cutoff = time.time() - retention_days * 86400
    sessions = snapshot_sessions()
    expired: dict[str, dict] = {}
    for session_id, info in sessions.items():
        if info.get("status") != "incomplete":
            continue
        updated = _parse_updated_at(info.get("updated_at")) or _parse_updated_at(info.get("created_at"))
        if updated is not None and updated.timestamp() < cutoff:
            expired[session_id] = info

    for session_id, info in expired.items():
        discard_recording_artifacts(session_id, info)
    deleted = len(delete_recording_sessions(expired))

    # 다시 시도로 처리 중인 세션도 incomplete/ 의 WAV를 쓰므로, 세션이 없는 파일만 지웁니다.
    remaining = snapshot_sessions()
    owned = {f"{session_id}.wav" for session_id in remaining}
    owned.update(Path(str(info["filename"])).name for info in remaining.values() if info.get("filename"))
    if remaining and settings.recordings_incomplete_dir.exists():
        for item in settings.recordings_incomplete_dir.glob("*.wav"):
            try:
                if item.name not in owned and item.stat().st_mtime < cutoff:
                    item.unlink()
                    deleted += 1
            except OSError as exc:
                logger.warning("미완성 녹음 정리 실패: %s: %s", item, exc)
    if deleted:
        logger.info("[유지보수] 보관 기간(%d일)이 지난 미완성 녹음 %d개 정리", retention_days, deleted)
    return deleted


def _delete_stale_upload_temps(retention_hours: int) -> int:
    """완성본이 아닌 업로드 임시 영상만 제한적으로 정리합니다."""
    if retention_hours <= 0:
        return 0
    cutoff = time.time() - retention_hours * 3600
    deleted = 0
    for item in settings.recordings_dir.glob("*_temp.*"):
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
                deleted += 1
        except OSError as exc:
            logger.warning("업로드 임시 파일 정리 실패: %s: %s", item, exc)
    return deleted


def _delete_stale_chunk_directories(retention_hours: int = 2) -> int:
    """비정상 종료나 중단으로 남겨진 임시 청크 디렉터리(*_chunks*)를 안전하게 정리합니다."""
    import shutil
    from .background_job_state import list_jobs

    active_jobs = list_jobs()
    active_session_ids = {
        job.get("session_id")
        for job in active_jobs
        if isinstance(job, dict) and job.get("session_id")
    }

    cutoff = time.time() - max(1, retention_hours) * 3600
    deleted = 0

    search_dirs = [settings.recordings_complete_dir, settings.recordings_dir]
    for parent in search_dirs:
        if not parent.exists():
            continue
        for chunk_dir in parent.glob("*_chunks*"):
            try:
                if not chunk_dir.is_dir():
                    continue
                # 활성 세션에 속해 있으면 스킵
                dir_name = chunk_dir.name
                if any(sid and sid in dir_name for sid in active_session_ids):
                    continue
                if chunk_dir.stat().st_mtime < cutoff:
                    shutil.rmtree(chunk_dir)
                    deleted += 1
                    logger.info("[유지보수] 중단된 임시 청크 디렉터리 자동 정리: %s", chunk_dir.name)
            except OSError as exc:
                logger.warning("임시 청크 디렉터리 정리 실패: %s: %s", chunk_dir, exc)

    deleted += _delete_stale_recording_chunks(cutoff, active_session_ids)
    return deleted


def _delete_stale_recording_chunks(cutoff: float, active_session_ids: set) -> int:
    """녹음 청크 저장소(recordings/chunks/<세션ID>)의 오래된 폴더를 정리합니다.

    세션 기록이 없거나 이미 끝난 세션의 폴더만 지웁니다.
    녹음 중, 마무리 중, 처리 중, 미완성 보존 중인 세션의 청크는 남깁니다.
    """
    import shutil
    from ..routers.recording import snapshot_sessions

    root = settings.recordings_chunks_dir
    if not root.exists():
        return 0
    if _corrupt_sessions_file_present():
        logger.warning("[유지보수] 손상된 sessions.json 백업이 있어 고아 청크 정리를 건너뜁니다.")
        return 0
    sessions = snapshot_sessions()
    if not sessions:
        # 세션 저장소를 읽지 못했을 수 있으니 모두 고아로 보고 지우지 않습니다.
        return 0
    deleted = 0
    for chunk_dir in root.iterdir():
        try:
            if not chunk_dir.is_dir() or chunk_dir.name in active_session_ids:
                continue
            info = sessions.get(chunk_dir.name)
            if info is not None and str(info.get("status") or "") not in _FINISHED_STATUSES:
                continue
            if chunk_dir.stat().st_mtime < cutoff:
                shutil.rmtree(chunk_dir)
                deleted += 1
                logger.info("[유지보수] 남은 녹음 청크 폴더 정리: %s", chunk_dir.name)
        except OSError as exc:
            logger.warning("녹음 청크 폴더 정리 실패: %s: %s", chunk_dir, exc)
    return deleted


def run_storage_maintenance() -> dict[str, int]:
    """용량을 기록하고, 명시적으로 설정된 보존 기간만 적용합니다."""
    before = {
        "recordings_bytes": _directory_size(settings.recordings_dir),
        "diagnostics_bytes": _directory_size(settings.stt_diagnostics_dir),
    }
    deleted_recordings = _delete_files_older_than(
        settings.recordings_complete_dir,
        settings.recording_retention_days,
    )
    deleted_upload_temps = _delete_stale_upload_temps(settings.upload_temp_retention_hours)
    deleted_orphan_recordings = _delete_orphan_recordings(retention_hours=1)
    deleted_incomplete = _delete_expired_incomplete_recordings(
        settings.incomplete_recording_retention_days
    )
    from .subtitle_conversion_jobs import cleanup_finished_conversion_jobs
    deleted_conversion_jobs = cleanup_finished_conversion_jobs(
        settings.subtitle_conversion_job_retention_days
    )
    deleted_chunk_dirs = _delete_stale_chunk_directories(retention_hours=2)
    logger.info(
        "저장소 점검: recordings=%.2fGB, diagnostics=%.2fMB, "
        "정리=%d recordings/%d stale upload files/%d orphan recordings/"
        "%d conversion jobs/%d stale chunk dirs/%d expired incomplete recordings",
        before["recordings_bytes"] / (1024 ** 3),
        before["diagnostics_bytes"] / (1024 ** 2),
        deleted_recordings,
        deleted_upload_temps,
        deleted_orphan_recordings,
        deleted_conversion_jobs,
        deleted_chunk_dirs,
        deleted_incomplete,
    )
    return {
        **before,
        "deleted_recordings": deleted_recordings,
        "deleted_upload_temps": deleted_upload_temps,
        "deleted_orphan_recordings": deleted_orphan_recordings,
        "deleted_conversion_jobs": deleted_conversion_jobs,
        "deleted_chunk_dirs": deleted_chunk_dirs,
        "deleted_incomplete_recordings": deleted_incomplete,
    }
