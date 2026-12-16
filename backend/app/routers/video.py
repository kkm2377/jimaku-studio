"""비디오 자막 생성 관련 API 라우터"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..config import settings
from ..services.audio import extract_audio_from_video
from ..services.local_video_placement import locate_local_video, validate_local_video_path
from ..services.pipeline import run_full_pipeline, set_session_status
from ..services.pipeline_runtime import clear_pipeline_activity, register_pipeline_activity
from .recording import (
    _apply_catalog_fields,
    _save_sessions,
    get_sessions,
    normalize_labels,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/video", tags=["video"])


class VideoUploadResponse(BaseModel):
    session_id: str
    message: str
    source_video_path: str | None = None


class VideoFromPathRequest(BaseModel):
    file_path: str = Field(..., min_length=1)
    title: str | None = None
    context_hint: str | None = None
    labels: str | None = None
    src_lang: str = "ko"
    tgt_langs: str | list[str] = "ja"
    dual_subtitle: bool = False


_VIDEO_UPLOAD_MAX_BYTES = 12 * 1024**3
_ALLOWED_LANGS = {"ko", "ja", "en", "zh"}


def _cleanup_temp_video_if_safe(video_path: Path, delete_source_video: bool) -> None:
    """업로드 임시 디렉터리 내부의 비디오 파일만 안전하게 삭제합니다."""
    if not delete_source_video:
        return
    try:
        resolved_video = video_path.resolve(strict=False)
        resolved_temp_root = settings.recordings_dir.resolve(strict=False)
        if resolved_video.is_relative_to(resolved_temp_root) and resolved_video.exists():
            resolved_video.unlink()
            logger.info(f"임시 비디오 파일 삭제 완료: {resolved_video}")
    except OSError as exc:
        logger.warning(f"임시 비디오 파일 삭제 중 오류(무시됨): {video_path} - {exc}")


async def process_video_background(
    session_id: str,
    video_path: Path,
    audio_path: Path,
    *,
    delete_source_video: bool = True,
):
    register_pipeline_activity(session_id, phase="running", source="video_upload")
    try:
        set_session_status(session_id, "processing", "비디오 파일에서 오디오를 추출하고 있습니다...")
        # 1. 오디오 추출
        await extract_audio_from_video(video_path, audio_path)

        # 2. 파이프라인 구동 (기존 run_full_pipeline 재사용)
        set_session_status(session_id, "processing", "오디오 추출 완료. STT 및 번역 파이프라인을 실행합니다...")
        await run_full_pipeline(session_id, audio_path)

        # run_full_pipeline이 성공하면 내부적으로 최종 상태가 'done' 등으로 업데이트됨
    except Exception as e:
        logger.exception(f"비디오 파이프라인 처리 중 오류 발생: {session_id} - {e}")
        set_session_status(session_id, "error", "오류 발생: 영상 처리에 실패했습니다. 서버 로그를 확인하세요.")
    finally:
        clear_pipeline_activity(session_id)
        _cleanup_temp_video_if_safe(video_path, delete_source_video)


def _validate_video_request_inputs(
    *,
    src_lang: str,
    tgt_langs: str | list[str],
) -> tuple[str, str]:
    """공통 AI 활성 상태와 언어 코드를 검증한다."""
    if settings.cloud_only and not settings.allow_gcp_free_trial_speech:
        raise HTTPException(409, "서버에서 클라우드 음성 인식 사용이 꺼져 있습니다. 기존 자막 번역은 사용할 수 있습니다.")
    if not settings.generation_enabled:
        raise HTTPException(
            status_code=503,
            detail="이 장비는 AI 비활성 모드이므로 영상 자막 생성을 실행하지 않습니다.",
        )

    clean_src = (src_lang or "").strip().lower()
    if clean_src not in _ALLOWED_LANGS:
        raise HTTPException(status_code=400, detail=f"지원하지 않는 원본 언어 코드입니다: {src_lang}")

    tgt_raw = ",".join(tgt_langs) if isinstance(tgt_langs, list) else (tgt_langs or "")
    parsed_tgt_langs = [lang.strip().lower() for lang in tgt_raw.split(",") if lang.strip()]
    if not parsed_tgt_langs or any(lang not in _ALLOWED_LANGS for lang in parsed_tgt_langs):
        raise HTTPException(status_code=400, detail=f"지원하지 않는 대상 언어 코드입니다: {tgt_langs}")
    clean_tgt_langs = ",".join(dict.fromkeys(parsed_tgt_langs))

    return clean_src, clean_tgt_langs


def _register_video_session_and_launch(
    background_tasks: BackgroundTasks,
    *,
    session_id: str,
    video_input_path: Path,
    audio_path: Path,
    file_title: str,
    context_hint: str | None,
    labels: str | None,
    src_lang: str,
    tgt_langs: str,
    dual_subtitle: bool,
    source_video_path: str | None,
    initial_detail: str,
    delete_source_video: bool,
) -> None:
    sessions = get_sessions()
    label_list = [l.strip() for l in labels.split(",")] if labels else []
    now_iso = datetime.now(timezone.utc).isoformat()

    sessions[session_id] = {
        "title": file_title,
        "filename": f"{session_id}.wav",
        "context_hint": context_hint or "",
        "labels": normalize_labels(label_list),
        "status": "processing",
        "detail": initial_detail,
        "created_at": now_iso,
        "updated_at": now_iso,
        "src_lang": src_lang,
        "tgt_langs": tgt_langs,
        "dual_subtitle": dual_subtitle,
        "gdrive_target_folder": settings.gdrive_folder_id,
        "source_video_path": source_video_path,
        "placed_directory": "",
        "placed_subtitles": {},
        "placement_error": None,
        "pipeline_config": {
            "src_lang": src_lang,
            "tgt_langs": tgt_langs,
            "dual_subtitle": dual_subtitle,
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
            "stt_rescue_initial_gap": settings.stt_rescue_initial_gap,
            "stt_rescue_gap_seconds": settings.stt_rescue_gap_seconds,
            "stt_rescue_window_seconds": settings.stt_rescue_window_seconds,
            "stt_intro_guard_enabled": settings.stt_intro_guard_enabled,
            "stt_intro_guard_seconds": settings.stt_intro_guard_seconds,
            "stt_intro_isolated_gap_seconds": settings.stt_intro_isolated_gap_seconds,
            "stt_gap_rescue_enabled": settings.stt_gap_rescue_enabled,
            "stt_gap_rescue_min_gap_seconds": settings.stt_gap_rescue_min_gap_seconds,
            "stt_gap_rescue_max_gap_seconds": settings.stt_gap_rescue_max_gap_seconds,
            "stt_gap_rescue_padding_seconds": settings.stt_gap_rescue_padding_seconds,
            "stt_gap_rescue_min_speech_seconds": settings.stt_gap_rescue_min_speech_seconds,
            "stt_gap_rescue_min_speech_ratio": settings.stt_gap_rescue_min_speech_ratio,
            "stt_gap_rescue_max_gaps": settings.stt_gap_rescue_max_gaps,
        },
    }
    _apply_catalog_fields(sessions[session_id])
    _save_sessions()

    background_tasks.add_task(
        process_video_background,
        session_id=session_id,
        video_path=video_input_path,
        audio_path=audio_path,
        delete_source_video=delete_source_video,
    )


@router.get("/locate")
async def locate_video_file(filename: str, size: int | None = None) -> dict[str, Any]:
    """업로드 전 파일명과 크기로 로컬 영상 원본 경로를 자동 탐색합니다."""
    return await asyncio.to_thread(locate_local_video, filename, size)


@router.post("/from-path", response_model=VideoUploadResponse)
async def create_video_from_path(
    payload: VideoFromPathRequest,
    background_tasks: BackgroundTasks,
):
    """로컬 영상 경로를 검증한 뒤 대용량 업로드 없이 바로 자막 파이프라인을 시작합니다."""
    try:
        validated_path = validate_local_video_path(payload.file_path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    clean_src, clean_tgt_langs = _validate_video_request_inputs(
        src_lang=payload.src_lang,
        tgt_langs=payload.tgt_langs,
    )

    session_id = "video_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    audio_path = settings.recordings_complete_dir / f"{session_id}.wav"
    file_title = (payload.title or "").strip() or validated_path.stem

    _register_video_session_and_launch(
        background_tasks,
        session_id=session_id,
        video_input_path=validated_path,
        audio_path=audio_path,
        file_title=file_title,
        context_hint=payload.context_hint,
        labels=payload.labels,
        src_lang=clean_src,
        tgt_langs=clean_tgt_langs,
        dual_subtitle=payload.dual_subtitle,
        source_video_path=str(validated_path),
        initial_detail="로컬 영상 경로 확인 완료, 오디오 추출 대기 중...",
        delete_source_video=False,
    )

    return VideoUploadResponse(
        session_id=session_id,
        message="로컬 영상 경로를 확인했습니다. 업로드 없이 바로 자막 생성을 시작합니다.",
        source_video_path=str(validated_path),
    )


@router.post("/upload", response_model=VideoUploadResponse)
async def upload_video(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    title: str = Form(None),
    context_hint: str = Form(None),
    labels: str = Form(None),
    src_lang: str = Form("ko"),
    tgt_langs: str = Form("ja"),
    dual_subtitle: bool = Form(False),
    source_video_path: str = Form(""),
    original_size: int | None = Form(None),
):
    """영상 파일을 업로드하고 백그라운드에서 자막 생성 파이프라인을 실행합니다."""
    clean_src, clean_tgt_langs = _validate_video_request_inputs(
        src_lang=src_lang,
        tgt_langs=tgt_langs,
    )
    original_filename = file.filename or "uploaded_video.mp4"
    file_title = title or Path(original_filename).stem

    session_id = "video_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]

    video_ext = Path(original_filename).suffix or ".mp4"
    temp_video_path = settings.recordings_dir / f"{session_id}_temp{video_ext}"
    audio_path = settings.recordings_complete_dir / f"{session_id}.wav"

    logger.info(f"업로드 파일 저장 중: {temp_video_path}")
    uploaded_bytes = 0
    try:
        with temp_video_path.open("wb") as buffer:
            while chunk := await file.read(1024 * 1024):  # 1MB chunk
                uploaded_bytes += len(chunk)
                if uploaded_bytes > _VIDEO_UPLOAD_MAX_BYTES:
                    raise OverflowError("비디오 파일은 12GB 이하여야 합니다.")
                # 큰 파일 쓰기가 이벤트 루프를 붙잡지 않게 스레드에서 씁니다.
                await asyncio.to_thread(buffer.write, chunk)
    except OverflowError as exc:
        temp_video_path.unlink(missing_ok=True)
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as e:
        logger.exception(f"업로드 파일 저장 실패: {e}")
        if temp_video_path.exists():
            temp_video_path.unlink()
        raise HTTPException(status_code=500, detail="업로드 파일을 저장하지 못했습니다. 서버 로그를 확인하세요.")

    resolved_source_path: str | None = None
    if source_video_path.strip():
        try:
            resolved_source_path = str(validate_local_video_path(source_video_path))
        except (PermissionError, FileNotFoundError, ValueError):
            resolved_source_path = None
    if resolved_source_path is None and file.filename:
        located = await asyncio.to_thread(
            locate_local_video,
            file.filename,
            original_size if original_size is not None else uploaded_bytes,
        )
        if located.get("found") and located.get("path"):
            resolved_source_path = str(located["path"])

    _register_video_session_and_launch(
        background_tasks,
        session_id=session_id,
        video_input_path=temp_video_path,
        audio_path=audio_path,
        file_title=file_title,
        context_hint=context_hint,
        labels=labels,
        src_lang=clean_src,
        tgt_langs=clean_tgt_langs,
        dual_subtitle=dual_subtitle,
        source_video_path=resolved_source_path,
        initial_detail="업로드 완료, 오디오 추출 대기 중...",
        delete_source_video=True,
    )

    return VideoUploadResponse(
        session_id=session_id,
        message="비디오 업로드 성공. 자막 생성이 시작되었습니다.",
        source_video_path=resolved_source_path,
    )


@router.get("/status/{session_id}")
async def get_video_status(session_id: str):
    """비디오 세션 상태 및 결과 다운로드 정보 반환"""
    sessions = get_sessions()
    session_info = sessions.get(session_id)
    if not session_info:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")

    status = session_info.get("status")
    detail = session_info.get("detail", "")
    title = session_info.get("title", "")
    src_lang = session_info.get("src_lang", "ko")
    tgt_langs_str = session_info.get("tgt_langs", "ja")
    tgt_langs = [l.strip() for l in tgt_langs_str.split(",") if l.strip()]
    dual_subtitle = session_info.get("dual_subtitle", False)

    srt_filename = f"{session_id}.srt"

    src_exists = (settings.data_dir / "subtitles" / src_lang / srt_filename).exists()

    translations = []
    for tgt in tgt_langs:
        if tgt == src_lang:
            continue
        exists = (settings.data_dir / "subtitles" / tgt / srt_filename).exists()
        translations.append({
            "lang": tgt,
            "exists": exists,
            "url": f"/api/subtitles/download/{session_id}?language={tgt}" if exists else None
        })

    dual_exists = False
    if dual_subtitle:
        dual_exists = (settings.data_dir / "subtitles" / "dual" / srt_filename).exists()

    return {
        "session_id": session_id,
        "title": title,
        "status": status,
        "detail": detail,
        "created_at": session_info.get("created_at"),
        "updated_at": session_info.get("updated_at"),
        "src_lang": src_lang,
        "tgt_langs": tgt_langs,
        "dual_subtitle": dual_subtitle,
        "pipeline_config": session_info.get("pipeline_config", {}),
        "live_logs": session_info.get("live_logs", []),
        "source_video_path": session_info.get("source_video_path"),
        "placed_directory": str(session_info.get("placed_directory") or ""),
        "placed_subtitles": dict(session_info.get("placed_subtitles") or {}),
        "placement_error": session_info.get("placement_error"),
        "subtitles": {
            "src": {
                "lang": src_lang,
                "exists": src_exists,
                "url": f"/api/subtitles/download/{session_id}?language={src_lang}" if src_exists else None
            },
            "translations": translations,
            "dual": {
                "exists": dual_exists,
                "url": f"/api/subtitles/download/{session_id}?language=dual" if dual_exists else None
            }
        }
    }
