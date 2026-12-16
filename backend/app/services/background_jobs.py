"""자막 관련 백그라운드 작업 상태 수집."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import psutil

from .background_job_state import list_jobs as list_job_state_entries

_jobs_cache: dict[str, tuple[float, list[dict]]] = {}
_jobs_cache_lock = threading.Lock()
# 팝업 `_startBackgroundJobPolling`은 3초마다 이 목록을 다시 요청한다.
# 1.7.38의 2.5초 캐시는 그 간격보다 짧아서 평소 폴링이 매번 캐시를 지나쳤다.
# 세션 목록 폴링 주기는 그대로 두고, 비싼 프로세스 스캔만 여러 폴링 동안 재사용한다.
# 재시작처럼 지금 실행 중인지가 중요한 경로는 force_refresh=True로 우회한다.
# 자세한 이유는 docs/worknotes/background-job-polling.md 를 본다.
BACKGROUND_JOBS_CACHE_TTL_SECONDS = 10.0


def clear_background_jobs_cache() -> None:
    with _jobs_cache_lock:
        _jobs_cache.clear()

_TERMINAL_SESSION_STATUSES = {"done", "done_ko_only", "error", "incomplete", "canceled", "unknown"}

# 이 시간 동안 상태가 한 번도 갱신되지 않았다면 멈춘 것으로 봅니다.
# 경과 시간은 계속 증가하므로, 이 표시가 없으면 멈춘 작업을 진행 중으로
# 착각하게 됩니다. 실측 기준 가장 느린 단계도 3분 남짓이므로 15분이면
# 정상 작업과 정지 상태를 확실히 가릅니다.
STALL_AFTER_SECONDS = 900.0

_ACTIVE_PIPELINE_STATUSES = {
    "processing",
    "queued",
    "waiting_stt",
    "stt_processing",
    "waiting_ko_correction",
    "reviewing_ko",
    "waiting_translation",
    "translating",
    "waiting_review",
    "analyzing",
    "reviewing",
}
_WAITING_PIPELINE_STATUSES = {
    "queued",
    "waiting_stt",
    "waiting_ko_correction",
    "waiting_translation",
    "waiting_review",
}


def _load_sessions(sessions_path: Path) -> dict[str, dict]:
    if not sessions_path.exists():
        return {}
    try:
        return json.loads(sessions_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _extract_arg(cmdline: list[str], flag: str) -> str | None:
    for idx, part in enumerate(cmdline):
        if part == flag and idx + 1 < len(cmdline):
            return cmdline[idx + 1]
    return None


def _extract_session_id(cmdline: list[str]) -> str | None:
    for part in cmdline:
        m = re.search(r"(\d{8}_\d{6}_[0-9a-f]{6})", part)
        if m:
            return m.group(1)
    return None


def _format_clip(cmdline: list[str]) -> str | None:
    start = _extract_arg(cmdline, "--start-seconds")
    duration = _extract_arg(cmdline, "--duration-seconds")
    if not start or not duration:
        return None
    try:
        start_f = float(start)
        duration_f = float(duration)
        end_f = start_f + duration_f
        return f"{start_f:.0f}s~{end_f:.0f}s"
    except Exception:
        return None


def _classify_process(cmdline: list[str]) -> tuple[str, str] | None:
    joined = " ".join(cmdline)
    if "rerun_sessions_non_destructive.py" in joined:
        return "regen_batch", "개선판 재생성 중"
    return None


def describe_idle(state: dict, now: float | None = None, *, session_updated_at: str | None = None) -> tuple[bool, float | None]:
    """작업이 멈췄는지 판정합니다. ``(멈춤 여부, 마지막 갱신 후 초)`` 반환.

    경과 시간은 시작 이후로 계속 증가하므로 멈춤을 드러내지 못합니다.
    상태가 마지막으로 갱신된 시각을 봅니다.
    """
    updated_dt = _parse_iso_timestamp(
        session_updated_at if session_updated_at is not None else state.get("updated_at")
    )
    if not updated_dt:
        return False, None
    idle = (now or time.time()) - updated_dt.timestamp()
    return idle >= STALL_AFTER_SECONDS, idle


def _format_elapsed(seconds: float) -> str:
    total = max(int(seconds), 0)
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours > 0:
        return f"{hours}시간 {minutes}분"
    if minutes > 0:
        return f"{minutes}분 {secs}초"
    return f"{secs}초"


def _status_label(status: str) -> str:
    labels = {
        "queued": "대기열 대기",
        "waiting_stt": "STT 대기",
        "processing": "영상 오디오 추출 중",
        "stt_processing": "STT 처리 중",
        "waiting_ko_correction": "한국어 보정 대기",
        "reviewing_ko": "한국어 보정 중",
        "waiting_translation": "번역 대기",
        "translating": "번역 중",
        "waiting_review": "AI 교정 대기",
        "analyzing": "문맥 분석 중",
        "reviewing": "AI 교정 중",
        "canceled": "취소됨",
    }
    return labels.get(status, status or "작업 중")


def _calc_progress(status: str, detail: str) -> int | None:
    """세션 상태와 detail 문자열로 전체 파이프라인 진행률을 대략 계산합니다."""
    m = re.search(r"\((\d+)/(\d+)", detail or "")
    ratio = 0.0
    if m:
        current, total = int(m.group(1)), int(m.group(2))
        ratio = current / total if total > 0 else 0.0

    if status in {"queued", "waiting_stt"}:
        return 0
    if status == "processing":
        return 3
    if status == "stt_processing":
        if detail and "다국어 교차 검사" in detail and m:
            return 50 + int(ratio * 5)
        if detail and ("보컬 분리" in detail or "Demucs" in detail):
            return 5
        if detail and ("음성 구간" in detail or "VAD" in detail):
            return 12
        if detail and "오디오 분석" in detail:
            return 1
        if detail and "오디오 분할" in detail:
            return 14
        if detail and "중간 공백" in detail:
            return 53 + int(ratio * 2)
        if m:
            return 15 + int(ratio * 40)
        if detail and ("병합" in detail or "필터" in detail or "정크" in detail):
            return 53
        return 15
    if status == "waiting_ko_correction":
        return 55
    if status == "reviewing_ko":
        if detail and "문맥 분석" in detail:
            return 56
        if m:
            return 55 + int(ratio * 15)
        return 58
    if status == "waiting_translation":
        return 70
    if status == "translating":
        if m:
            return 70 + int(ratio * 15)
        return 72
    if status == "waiting_review":
        return 85
    if status == "analyzing":
        return 86
    if status == "reviewing":
        if m:
            return 85 + int(ratio * 15)
        return 88
    return None


def _job_sort_key(item: dict) -> tuple[int, int, float, int]:
    """실제로 실행 중인 작업을 단순 대기 세션보다 먼저 노출합니다."""
    status = item.get("status") or ""
    activity_priority = 1 if status in _WAITING_PIPELINE_STATUSES else 0
    type_priority = {
        "pipeline": 0,
        "regen_batch": 1,
    }
    return (
        activity_priority,
        type_priority.get(item.get("type"), 99),
        -(item.get("cpu_percent") or 0.0),
        item.get("pid") or 0,
    )


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def _resolve_live_state_process(entry: dict) -> psutil.Process | None:
    """작업 등록 당시와 같은 OS 프로세스가 여전히 살아 있는지 확인합니다."""
    try:
        owner_pid = int(entry.get("owner_pid"))
        owner_started_at = float(entry.get("owner_process_started_at"))
        process = psutil.Process(owner_pid)
        if not process.is_running():
            return None
        if abs(process.create_time() - owner_started_at) > 1.0:
            return None
        return process
    except (TypeError, ValueError, psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _resolve_display_session(
    job_type: str,
    session_id: str | None,
    sessions: dict[str, dict],
) -> tuple[str | None, str]:
    """
    백그라운드 작업과 화면에 보여줄 세션 제목을 연결합니다.

    비파괴 재생성 배치는 원본 session_id만 커맨드라인에 남는 경우가 많아서,
    source_session_id를 참조하는 실제 파생 세션이 진행 중이면 그쪽 제목을 우선 표시합니다.
    """
    if not session_id:
        return None, ""

    if job_type != "regen_batch":
        info = sessions.get(session_id, {})
        return session_id, info.get("title", "")

    variants = []
    for sid, info in sessions.items():
        if info.get("source_session_id") != session_id:
            continue
        variants.append((sid, info))

    variants.sort(key=lambda item: item[1].get("created_at", ""), reverse=True)
    for sid, info in variants:
        if info.get("status") not in _TERMINAL_SESSION_STATUSES:
            return sid, info.get("title", "")

    source_info = sessions.get(session_id, {})
    return session_id, source_info.get("title", "")


def list_background_jobs(base_dir: Path, force_refresh: bool = False) -> list[dict]:
    cache_key = str(base_dir.resolve())
    now = time.time()
    if not force_refresh:
        with _jobs_cache_lock:
            cached = _jobs_cache.get(cache_key)
            if cached and (now - cached[0]) < BACKGROUND_JOBS_CACHE_TTL_SECONDS:
                return [dict(job) for job in cached[1]]

    sessions = _load_sessions(base_dir / "data" / "sessions.json")
    jobs: list[dict] = []
    state_entries = {
        entry.get("job_id"): entry for entry in list_job_state_entries()
        if isinstance(entry, dict) and entry.get("job_id")
    }
    seen_session_ids: set[str] = set()

    # cmdline과 cpu를 attrs로 넘기면 이름 필터 전에 모든 프로세스의 명령줄과
    # CPU를 읽는다. 1.7.38은 파이썬이 아닌 프로세스를 건너뛰었지만, 그 비용은
    # 이미 발생한 뒤였다. 이름은 먼저 보고, 파이썬 프로세스만 자세히 읽는다.
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "python" not in name:
                continue
            cmdline = proc.cmdline() or []
            classified = _classify_process(cmdline)
            if not classified:
                continue

            job_type, label = classified
            session_id = _extract_session_id(cmdline)
            if session_id and session_id in seen_session_ids:
                continue
            clip_label = _format_clip(cmdline)
            display_session_id, session_title = _resolve_display_session(job_type, session_id, sessions)

            detail = label
            if clip_label:
                detail = f"{label} ({clip_label})"

            progress = None
            try:
                elapsed = _format_elapsed(time.time() - proc.create_time())
            except Exception:
                elapsed = None

            item = {
                "pid": proc.info["pid"],
                "type": job_type,
                "session_id": display_session_id or session_id,
                "title": session_title,
                "detail": detail,
                "progress": progress,
                "elapsed": elapsed,
                "cpu_percent": round(float(proc.cpu_percent() or 0.0), 1),
                "memory_percent": round(float(proc.memory_percent() or 0.0), 1),
            }
            jobs.append(item)
            if display_session_id:
                seen_session_ids.add(display_session_id)
            elif session_id:
                seen_session_ids.add(session_id)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    try:
        from .pipeline import get_session_status
    except Exception:
        get_session_status = None

    # sessions.json의 waiting/processing 문자열은 과거 실행 기록일 뿐입니다.
    # 실제 태스크가 등록되어 있고 등록 당시의 OS 프로세스까지 살아 있을 때만
    # 활성 파이프라인으로 노출합니다.
    if get_session_status is not None:
        for state in state_entries.values():
            if state.get("type") != "pipeline":
                continue

            session_id = state.get("session_id")
            if not session_id or session_id in seen_session_ids:
                continue

            process = _resolve_live_state_process(state)
            if process is None:
                continue

            info = sessions.get(session_id, {})
            runtime_status = get_session_status(session_id) or {}
            status = runtime_status.get("status") or info.get("status") or ""
            if status not in _ACTIVE_PIPELINE_STATUSES:
                continue

            detail = runtime_status.get("detail") or _status_label(status)
            progress = _calc_progress(status, detail)
            started_dt = _parse_iso_timestamp(state.get("started_at"))
            elapsed = None
            if started_dt:
                elapsed = _format_elapsed(time.time() - started_dt.timestamp())

            # 멈춘 작업을 "진행 중"으로 전시하면 안 됩니다. 실제로 그런 일이
            # 있었고, 3분짜리 STT 가 화면에 "재시작 1시간 16분" 으로
            # 몇 시간 동안 진행 중으로 남았습니다. 경과 시간만 보면
            # 아무도 멈췄는지 알 수 없으므로 마지막 갱신 시각으로 판단합니다.
            # 작업 등록 파일은 작업 시작 때 한 번만 기록되므로, 상태 갱신은
            # 매 진행률 업데이트마다 바뀌는 세션 상태의 updated_at을 함께 본다.
            session_updated_at = runtime_status.get("updated_at") or info.get("updated_at")
            stalled, idle_seconds = describe_idle(
                state, session_updated_at=session_updated_at
            )
            if stalled:
                detail = f"{detail} — {int(idle_seconds // 60)}분간 갱신 없음"

            try:
                cpu_percent = round(float(process.cpu_percent() or 0.0), 1)
                memory_percent = round(float(process.memory_percent() or 0.0), 1)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

            jobs.append({
                "pid": process.pid,
                "type": "pipeline",
                "session_id": session_id,
                "title": info.get("title", "") or state.get("title", ""),
                "status": status,
                "detail": detail,
                "progress": progress,
                "elapsed": elapsed,
                "cpu_percent": cpu_percent,
                "memory_percent": memory_percent,
                "phase": "stalled" if stalled else state.get("phase", "running"),
                "stalled": stalled,
                "idle_seconds": int(idle_seconds) if idle_seconds is not None else None,
            })
            seen_session_ids.add(session_id)

    # 실행 중 작업 우선, 같은 분류에서는 CPU 사용량 높은 순
    jobs.sort(key=_job_sort_key)
    with _jobs_cache_lock:
        _jobs_cache[cache_key] = (now, [dict(job) for job in jobs])
    return jobs
