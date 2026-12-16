"""백그라운드 작업 상태를 파일로 공유합니다."""

from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, TextIO

from ..config import settings


_STATE_PATH = settings.data_dir / "runtime" / "background_jobs.json"
_LOCK_PATH = settings.data_dir / "runtime" / "background_jobs.lock"


@contextmanager
def _state_lock() -> Iterator[TextIO]:
    _LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK_PATH.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load_state() -> dict[str, dict]:
    if not _STATE_PATH.exists():
        return {}
    try:
        return json.loads(_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict[str, dict]) -> None:
    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _STATE_PATH.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(_STATE_PATH)


def upsert_job(job_id: str, payload: dict) -> None:
    with _state_lock():
        state = _load_state()
        now = datetime.now(timezone.utc).isoformat()
        current = state.get(job_id, {})
        owner_changed = (
            "owner_pid" in payload
            and (
                current.get("owner_pid") != payload.get("owner_pid")
                or current.get("owner_process_started_at")
                != payload.get("owner_process_started_at")
            )
        )
        if owner_changed:
            current = {}
        if "started_at" not in current:
            current["started_at"] = now
        current.update(payload)
        current["updated_at"] = now
        state[job_id] = current
        _save_state(state)


def remove_job(job_id: str) -> None:
    with _state_lock():
        state = _load_state()
        if job_id in state:
            state.pop(job_id, None)
            _save_state(state)


def list_jobs() -> list[dict]:
    return list(_load_state().values())
