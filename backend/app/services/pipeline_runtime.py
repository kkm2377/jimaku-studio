"""파이프라인 단일 실행과 시스템 자원 보호 도구."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterator, TextIO

import psutil

from ..config import settings
from .background_job_state import remove_job, upsert_job

logger = logging.getLogger(__name__)


class PipelineResourcePressureError(RuntimeError):
    """파이프라인을 안전하게 시작할 메모리가 부족합니다."""


class PipelineLockTimeoutError(RuntimeError):
    """전역 실행권이 다른 파이프라인에 너무 오래 잡혀 있습니다."""


def cleanup_ml_memory() -> None:
    """Demucs/Whisper/Ollama 등 ML 모델 전환 시점마다 시스템 메모리와 GPU/메탈 캐시를 적극 회수합니다."""
    if settings.cloud_only:
        return
    import gc
    gc.collect()

    # PyTorch MPS 캐시 회수
    try:
        import torch
        if hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
            torch.mps.empty_cache()
    except Exception:
        pass

    # MLX Metal 캐시 회수
    try:
        import mlx.core as mx
        if hasattr(mx, "metal") and hasattr(mx.metal, "clear_cache"):
            mx.metal.clear_cache()
    except Exception:
        pass


def _pipeline_job_id(session_id: str) -> str:
    return f"pipeline:{session_id}"


def register_pipeline_activity(
    session_id: str,
    *,
    phase: str = "queued",
    source: str | None = None,
) -> None:
    """실제로 생성된 파이프라인 태스크를 프로세스 간 상태 파일에 등록합니다."""
    payload = {
        "job_id": _pipeline_job_id(session_id),
        "type": "pipeline",
        "session_id": session_id,
        "phase": phase,
        "owner_pid": os.getpid(),
        "owner_process_started_at": psutil.Process(os.getpid()).create_time(),
    }
    if source:
        payload["source"] = source
    upsert_job(_pipeline_job_id(session_id), payload)


def clear_pipeline_activity(session_id: str) -> None:
    """완료·실패·취소된 파이프라인 태스크를 활성 목록에서 제거합니다."""
    remove_job(_pipeline_job_id(session_id))


def get_resource_snapshot() -> dict[str, float]:
    """현재 물리 메모리와 스왑 사용량을 GiB 단위로 반환합니다."""
    memory = psutil.virtual_memory()
    swap = psutil.swap_memory()
    gib = float(1024**3)
    return {
        "available_gb": memory.available / gib,
        "memory_percent": float(memory.percent),
        "swap_used_gb": swap.used / gib,
        "swap_percent": float(swap.percent),
    }


async def wait_for_pipeline_resources(
    session_id: str,
    *,
    stage: str,
    timeout_seconds: float | None = None,
) -> dict[str, float]:
    """메모리가 안전 기준을 충족할 때까지 대기합니다.

    이 대기는 전역 파이프라인 락을 잡은 상태에서 호출됩니다. ``timeout_seconds``
    없이 무한정 기다리면 메모리 압력이 지속되는 순간 이후의 모든 녹음이 영구히
    줄 서고, 서버를 재시작하지 않는 한 풀리지 않습니다. 그래서 기본 제한 시간을
    두어 "조금 기다리되 영구히 묶이지 않는다"를 보장합니다. 제한 시간을 넘기면
    원본 오디오로 진행하거나 명확히 실패합니다.
    """
    if settings.cloud_only:
        return get_resource_snapshot()
    if timeout_seconds is None:
        timeout_seconds = settings.pipeline_resource_wait_timeout_seconds
    started = asyncio.get_running_loop().time()
    logged_wait = False

    while True:
        snapshot = get_resource_snapshot()
        enough_memory = (
            snapshot["available_gb"] >= settings.pipeline_min_available_memory_gb
        )
        safe_swap = snapshot["swap_used_gb"] <= settings.pipeline_max_swap_used_gb
        if enough_memory and safe_swap:
            if logged_wait:
                logger.info(
                    "[%s] 시스템 자원 회복 — %s 재개 "
                    "(available=%.1fGiB, swap=%.1fGiB)",
                    session_id,
                    stage,
                    snapshot["available_gb"],
                    snapshot["swap_used_gb"],
                )
            return snapshot

        elapsed = asyncio.get_running_loop().time() - started
        if not logged_wait:
            logger.warning(
                "[%s] 시스템 자원 부족 — %s 시작 대기 "
                "(available=%.1fGiB, swap=%.1fGiB)",
                session_id,
                stage,
                snapshot["available_gb"],
                snapshot["swap_used_gb"],
            )
            logged_wait = True

        if timeout_seconds and elapsed >= timeout_seconds:
            raise PipelineResourcePressureError(
                f"{stage} 시작에 필요한 메모리가 {int(timeout_seconds)}초 동안 확보되지 않았습니다 "
                f"(available={snapshot['available_gb']:.1f}GiB, "
                f"swap={snapshot['swap_used_gb']:.1f}GiB)"
            )
        await asyncio.sleep(settings.pipeline_resource_poll_seconds)


def _try_lock(handle: TextIO) -> bool:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


@asynccontextmanager
async def pipeline_process_lock(session_id: str) -> AsyncIterator[None]:
    """서로 다른 Python 프로세스까지 포함해 파이프라인을 하나만 실행합니다."""
    lock_path = settings.data_dir / "runtime" / "pipeline.global.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle: TextIO | None = None
    wait_logged = False
    started = asyncio.get_running_loop().time()

    try:
        while handle is None:
            candidate = lock_path.open("a+", encoding="utf-8")
            if _try_lock(candidate):
                handle = candidate
                break
            candidate.close()
            waited = asyncio.get_running_loop().time() - started
            if not wait_logged:
                logger.warning(
                    "[%s] 다른 파이프라인이 실행 중이므로 전역 실행권을 대기합니다.",
                    session_id,
                )
                wait_logged = True
            # 장시간짜리 파이프라인은 정상적으로 오래 걸릴 수 있으므로 제한을
            # 넉넉히 두되, 락을 잡은 채로 영원히 잠기지 않게 상한은 둡니다.
            if waited >= settings.pipeline_lock_max_wait_seconds:
                raise PipelineLockTimeoutError(
                    f"다른 파이프라인이 {int(waited)}초 이상 전역 실행권을 잡고 있습니다."
                )
            await asyncio.sleep(settings.pipeline_lock_poll_seconds)

        metadata = {
            "pid": os.getpid(),
            "session_id": session_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(metadata, ensure_ascii=False))
        handle.flush()
        os.fsync(handle.fileno())
        logger.info("[%s] 전역 파이프라인 잠금 획득 (pid=%s)", session_id, os.getpid())
        yield
    finally:
        if handle is not None:
            try:
                handle.seek(0)
                handle.truncate()
                handle.flush()
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
            logger.info("[%s] 전역 파이프라인 잠금 해제", session_id)
