"""원본 세션을 보존한 채 파생 세션(개선판 등)을 생성하는 유틸리티."""

from __future__ import annotations

import copy
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..config import settings
from ..routers.recording import _apply_catalog_fields, _save_sessions, get_sessions
from .session_catalog import normalize_labels


def new_session_id() -> str:
    """새 세션 ID를 생성합니다."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]


def clone_session_variant(
    source_session_id: str,
    *,
    title_suffix: str = "",
    labels: list[str] | None = None,
    status: str = "waiting_stt",
    source_audio_path: Path | None = None,
) -> tuple[str, Path]:
    """
    원본 세션을 보존한 채 파생 세션을 생성합니다.

    오디오는 symlink로 연결하고, 세션 메타데이터만 새 session_id로 분리합니다.
    """
    sessions = get_sessions()
    if source_session_id not in sessions:
        raise KeyError(f"session not found: {source_session_id}")

    source = copy.deepcopy(sessions[source_session_id])
    now = datetime.now(timezone.utc)
    new_sid = new_session_id()

    source_audio = source_audio_path or (settings.recordings_complete_dir / f"{source_session_id}.wav")
    if not source_audio.exists():
        raise FileNotFoundError(f"source audio not found: {source_audio}")

    new_audio = settings.recordings_complete_dir / f"{new_sid}.wav"
    if new_audio.exists() or new_audio.is_symlink():
        new_audio.unlink()
    os.symlink(source_audio.resolve(), new_audio)

    title = source.get("title", "")
    if title_suffix and title_suffix not in title:
        title = f"{title} {title_suffix}".strip()

    merged_labels = normalize_labels([*(source.get("labels") or []), *(labels or [])])

    source["title"] = title
    source["status"] = status
    source["filename"] = f"{new_sid}.wav"
    source["created_at"] = now.isoformat()
    source["updated_at"] = now.isoformat()
    source["chunk_count"] = 0
    source["gdrive_target_folder"] = ""
    source["source_session_id"] = source_session_id
    source["labels"] = merged_labels
    source.pop("gdrive_files", None)
    # 변형 세션이 원본 영상 옆의 자막을 덮어쓰지 않도록 배치 정보를 물려주지 않습니다.
    for key in ("source_video_path", "placed_directory", "placed_subtitles", "placement_error"):
        source.pop(key, None)

    _apply_catalog_fields(source)
    sessions[new_sid] = source
    _save_sessions()

    return new_sid, new_audio
