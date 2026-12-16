"""녹음 없이 만든 자막을 녹음 세션과 같은 형식으로 등록합니다.

세션 ID와 SRT 파일명(stem)을 맞추면 자막 목록·다운로드·URL 자동 로드·Google Drive
동기화가 녹음 자막과 똑같이 동작합니다.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from ..config import settings
from ..utils.files import atomic_write_text

_BACKGROUND_TASKS: set[asyncio.Task] = set()


def language_dir(language: str) -> Path:
    if language == "ja":
        return settings.subtitles_ja_dir
    if language == "ko":
        return settings.subtitles_ko_dir
    return settings.data_dir / "subtitles" / language


def publish_session(
    session_id: str,
    *,
    srt_by_language: dict[str, str],
    url: str,
    title: str,
    context_hint: str,
    label: str,
    source_kind: str,
    source_language: str,
    target_language: str,
    extra: dict | None = None,
) -> dict[str, Path]:
    from ..routers.recording import _apply_catalog_fields, _save_sessions, _sessions_lock, get_sessions

    paths: dict[str, Path] = {}
    for language, content in srt_by_language.items():
        directory = language_dir(language)
        directory.mkdir(parents=True, exist_ok=True)
        paths[language] = directory / f"{session_id}.srt"
        atomic_write_text(paths[language], content)

    now = datetime.now(timezone.utc).isoformat()
    with _sessions_lock:
        sessions = get_sessions()
        existing = sessions.get(session_id, {})
        info = {
            **existing,
            "title": title or existing.get("title") or session_id,
            "url": url,
            "context_hint": context_hint,
            "labels": existing.get("labels") or [label],
            "status": "done",
            "detail": f"{label} 완료",
            "filename": f"{session_id}.srt",
            "chunk_count": 0,
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
            "gdrive_target_folder": settings.gdrive_folder_id if settings.gdrive_enabled else "",
            "source_kind": source_kind,
            "pipeline_config": {"src_lang": source_language, "tgt_langs": target_language},
            **(extra or {}),
        }
        sessions[session_id] = info
        _apply_catalog_fields(info)
        _save_sessions()
    return paths


def start_drive_sync(session_id: str, paths: dict[str, Path]) -> None:
    """완성본을 Google Drive에 올립니다. 실패해도 예외를 던지지 않는 기존 동기화를 씁니다."""
    if not settings.gdrive_enabled:
        return
    from .cloud_storage import sync_after_pipeline

    task = asyncio.create_task(asyncio.to_thread(
        sync_after_pipeline, session_id, paths.get("ko"), paths.get("ja"),
    ))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
