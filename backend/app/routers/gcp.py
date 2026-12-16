"""GCP 무료 크레딧 수명·예산·실시간 동기화 상태 라우터."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Response

from ..config import settings
from ..models.schemas import GcpLifecycleUpdateRequest, GcpStatusResponse
from ..services.gcp_lifecycle import (
    compute_lifecycle_status,
    update_lifecycle,
    validate_lifecycle_dates,
)

router = APIRouter(prefix="/api/gcp", tags=["gcp"])


def _cloud_translation_credential_summary() -> dict[str, Any]:
    """현재 Cloud Translation ADC 설정 연결 요약을 반환합니다."""
    project = settings.google_cloud_translation_project.strip()
    cred_path = settings.google_cloud_translation_credentials.strip()
    nmt_available = bool(project and cred_path and Path(cred_path).expanduser().is_file())
    return {
        "auth_mode": "gcp_adc" if nmt_available else "none",
        "available": nmt_available,
        "source": "gcp_adc" if nmt_available else "none",
        "project_id": project,
        "nmt_available": nmt_available,
        "nmt_project": project,
    }


def _build_gcp_status() -> dict[str, Any]:
    return {
        "lifecycle": compute_lifecycle_status(),
        "credentials": _cloud_translation_credential_summary(),
    }


@router.get("/status", response_model=GcpStatusResponse)
async def get_gcp_status(response: Response) -> dict[str, Any]:
    """단일 GCP 무료 크레딧 수명 상태 및 Cloud Translation 연결 요약을 반환합니다."""
    response.headers["Cache-Control"] = "no-store"
    return _build_gcp_status()


@router.put("/lifecycle", response_model=GcpStatusResponse)
async def put_gcp_lifecycle(
    payload: GcpLifecycleUpdateRequest,
    response: Response,
) -> dict[str, Any]:
    """무료 체험 기간, 예산, 실시간 크레딧 스냅샷 및 해지 체크리스트를 갱신합니다."""
    response.headers["Cache-Control"] = "no-store"
    patch = payload.model_dump(exclude_unset=True)
    try:
        validate_lifecycle_dates(patch)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    update_lifecycle(patch)
    return _build_gcp_status()
