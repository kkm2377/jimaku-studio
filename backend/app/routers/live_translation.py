"""넷플릭스·티빙·프라임 기존 자막 실시간 번역 API"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..services import live_translation
from ..services.netflix_subtitles import MAX_SUBTITLE_DOCUMENT_CHARS

router = APIRouter(prefix="/api/live-translation", tags=["live-translation"])


class LiveTranslationStartRequest(BaseModel):
    service: Literal["netflix", "tving", "prime"] = "netflix"
    video_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")
    title: str = Field("", max_length=300)
    source_language: Literal["ko", "en", "ja", "zh"]
    target_language: Literal["ja", "ko"] = "ja"
    subtitle_format: Literal["auto", "webvtt", "ttml"] = "auto"
    subtitle_content: str = Field(..., min_length=1, max_length=MAX_SUBTITLE_DOCUMENT_CHARS)
    engine: Literal["local", "api"] = "local"
    context_hint: str = Field("", max_length=20000)
    position_seconds: float = Field(0.0, ge=0, le=86400)


@router.post("/start")
async def start_live_translation(req: LiveTranslationStartRequest):
    try:
        return await live_translation.start_live_translation(
            service=req.service,
            video_id=req.video_id,
            title=req.title.strip(),
            source_language=req.source_language,
            target_language=req.target_language,
            subtitle_format=req.subtitle_format,
            subtitle_content=req.subtitle_content,
            engine=req.engine,
            context_hint=req.context_hint,
            position_seconds=req.position_seconds,
        )
    except live_translation.LiveTranslationUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{job_id}")
async def get_live_translation(
    job_id: str,
    position: Optional[float] = Query(None, ge=0, le=86400),
    since_revision: Optional[int] = None,
):
    if not live_translation.is_valid_job_id(job_id):
        raise HTTPException(status_code=404, detail="번역 작업을 찾을 수 없습니다.")
    try:
        return live_translation.get_live_translation(
            job_id,
            position_seconds=position,
            since_revision=since_revision,
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail="번역 작업을 찾을 수 없습니다. 서버가 재시작되었다면 번역을 다시 시작해 주세요.",
        ) from exc
