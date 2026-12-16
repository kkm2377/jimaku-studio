"""자막 관련 API 라우터"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import PlainTextResponse

from ..config import settings
from ..models.schemas import (
    ConfigResponse,
    ConfigUpdateRequest,
    ContextPresetSyncRequest,
    ProcessingStatus,
    StatusResponse,
    SubtitleListItem,
    SubtitleListResponse,
)
from ..services.pipeline import get_session_status
from ..services.session_catalog import (
    calculate_title_affinity,
    derive_catalog_fields,
    is_experimental_session,
    normalize_labels,
)
from ..utils.files import atomic_write_text
from ..utils.srt_metadata import (
    parse_srt_metadata_file as _parse_srt_meta_header,
    strip_srt_metadata,
)
from ..utils.urls import normalize_media_url as _normalize_url

from ..services.review.factory import get_review_engine_label

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["subtitles"])


def _session_priority(
    info: dict,
    artifact_mtime: float = 0.0,
    title_affinity: float = 0.0,
    session_id: str = "",
) -> tuple[int, float, int, float, str, str, float]:
    """자동 로드 우선순위: 녹음/하이브리드 완성본 > 제목/회차 일치도 > 완료본 > 실제 자막 갱신 시각."""
    status = (info.get("status") or "").lower()
    is_done = 1 if status in {"done", "done_ko_only"} else 0
    source_kind = str(info.get("source_kind") or "").lower()
    is_live_cache = (
        str(session_id or "").startswith("live_")
        or source_kind.endswith("_subtitles")
    )
    is_recorded_quality = 0 if is_live_cache else 1
    affinity_val = float(title_affinity or 0.0)
    # 명시적 회차 불일치(title_affinity < 0)는 녹음본이라도 일치 회차를 이기면 안 됩니다.
    is_not_episode_mismatch = 0 if affinity_val < 0 else 1
    duration = float(info.get("duration_seconds") or 0.0)
    updated_at = info.get("updated_at", "")
    created_at = info.get("created_at", "")
    return (
        is_not_episode_mismatch,
        is_recorded_quality,
        affinity_val,
        is_done,
        float(artifact_mtime or 0.0),
        updated_at,
        created_at,
        duration,
    )


@router.get("/subtitles/list", response_model=SubtitleListResponse)
async def list_subtitles(language: str = "", include_experimental: bool = False):
    """
    자막 파일 목록 조회.
    sessions.json과 조인하여 제목, URL 등 메타데이터도 함께 반환.

    Query:
        language: "ko" 또는 "ja" (빈 문자열이면 모두 반환)
    """
    from .recording import get_sessions

    sessions = get_sessions()
    items: list[SubtitleListItem] = []

    supported_languages = ("ko", "ja", "en", "zh")
    if language and language not in supported_languages:
        raise HTTPException(status_code=400, detail="지원하지 않는 언어 코드입니다.")
    selected_languages = supported_languages if not language else (language,)
    language_dirs = {
        "ko": settings.subtitles_ko_dir,
        "ja": settings.subtitles_ja_dir,
        "en": settings.data_dir / "subtitles" / "en",
        "zh": settings.data_dir / "subtitles" / "zh",
    }
    dirs_to_scan: list[tuple[Path, str]] = [
        (language_dirs[lang], lang)
        for lang in selected_languages
    ]

    for dir_path, lang in dirs_to_scan:
        if not dir_path.exists():
            continue
        for f in sorted(dir_path.glob("*.srt")):
            stat = f.stat()
            # 파일명(stem)으로 세션 메타데이터 조인
            session_info = sessions.get(f.stem, {})

            # sessions.json에 제목이 없으면 SRT 헤더에서 fallback
            title = session_info.get("title")
            url = session_info.get("url")
            duration_seconds = session_info.get("duration_seconds")
            context_hint = session_info.get("context_hint", "")
            program_name = session_info.get("program_name")
            episode_label = session_info.get("episode_label")
            labels = normalize_labels(session_info.get("labels"))
            subtitle_sync_offset_seconds = session_info.get("subtitle_sync_offset_seconds")
            if (not title) or (not program_name) or (not episode_label) or (not labels):
                srt_meta = _parse_srt_meta_header(f)
                if srt_meta:
                    title = title or srt_meta.get("title")
                    url = url or srt_meta.get("url")
                    duration_seconds = duration_seconds or srt_meta.get("duration_seconds")
                    context_hint = context_hint or srt_meta.get("context_hint", "")
                    program_name = program_name or srt_meta.get("program_name")
                    episode_label = episode_label or srt_meta.get("episode_label")
                    labels = labels or normalize_labels(srt_meta.get("labels"))
                    subtitle_sync_offset_seconds = (
                        subtitle_sync_offset_seconds
                        if subtitle_sync_offset_seconds is not None
                        else srt_meta.get("subtitle_sync_offset_seconds")
                    )

            derived = derive_catalog_fields(
                title=title or "",
                context_hint=context_hint,
                labels=labels,
            )
            program_name = program_name or derived["program_name"]
            episode_label = episode_label or derived["episode_label"]
            labels = normalize_labels(labels or derived["labels"])

            if not include_experimental and is_experimental_session(title=title or "", labels=labels):
                continue

            items.append(
                SubtitleListItem(
                    session_id=f.stem,
                    language=lang,
                    filename=f.name,
                    size_bytes=stat.st_size,
                    created_at=datetime.fromtimestamp(
                        stat.st_ctime, tz=timezone.utc
                    ).isoformat(),
                    updated_at=datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat(),
                    title=title,
                    url=url,
                    duration_seconds=duration_seconds,
                    context_hint=context_hint,
                    program_name=program_name,
                    episode_label=episode_label,
                    labels=labels,
                    subtitle_sync_offset_seconds=subtitle_sync_offset_seconds,
                )
            )

    items.sort(key=lambda x: x.created_at, reverse=True)
    return SubtitleListResponse(subtitles=items)


@router.get("/subtitles/download/{session_id}")
async def download_subtitle(session_id: str, language: str = "ja"):
    """
    자막 파일 다운로드.

    Path:
        session_id: 세션 ID (WAV 파일명의 stem)
    Query:
        language: "ko" 또는 "ja" (기본: "ja")
    """
    session_id = session_id.strip()
    if (
        not session_id
        or "/" in session_id
        or "\\" in session_id
        or ".." in session_id
        or Path(session_id).name != session_id
    ):
        raise HTTPException(status_code=400, detail="잘못된 세션 ID입니다.")

    if language not in ("ko", "ja", "en", "zh", "dual"):
        raise HTTPException(
            status_code=400,
            detail="language는 ko, ja, en, zh, dual 중 하나여야 합니다.",
        )

    file_path = (
        settings.subtitles_ja_dir / f"{session_id}.srt" if language == "ja"
        else settings.subtitles_ko_dir / f"{session_id}.srt" if language == "ko"
        else settings.data_dir / "subtitles" / language / f"{session_id}.srt"
    )

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="자막 파일을 찾을 수 없습니다.")

    content = strip_srt_metadata(file_path.read_text(encoding="utf-8"))
    filename = f"{session_id}_{language}.srt"

    # RFC 5987: 비ASCII 파일명은 filename*=UTF-8'' 형식으로 인코딩
    encoded_filename = quote(filename)
    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=\"subtitle.srt\"; filename*=UTF-8''{encoded_filename}",
        },
    )


def _subtitle_quality_report(session_id: str, repair: bool) -> dict:
    from ..services.subtitle_quality import audit_subtitles, repair_subtitles

    session_id = session_id.strip()
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        raise HTTPException(status_code=400, detail="잘못된 세션 ID입니다.")

    results: dict[str, dict] = {}
    for language in ("ko", "ja"):
        path = settings.data_dir / "subtitles" / language / f"{session_id}.srt"
        if not path.exists() or path.stat().st_size <= 0:
            continue
        try:
            if repair:
                repair_subtitles(path, target_lang=language)
            results[language] = audit_subtitles(path, target_lang=language).as_dict()
        except Exception:
            logger.exception("자막 품질 조사 실패: %s", session_id)
            raise HTTPException(status_code=500, detail="자막 품질을 조사하지 못했습니다. 서버 로그를 확인하세요.")

    if not results:
        raise HTTPException(status_code=404, detail="자막 파일을 찾을 수 없습니다.")

    return {
        "session_id": session_id,
        "repaired": repair,
        "languages": results,
        "critical_total": sum(
            len(report["critical"]) for report in results.values()
        ),
    }


@router.get("/subtitle-quality/{session_id}")
async def audit_subtitle_quality(session_id: str):
    """자막 품질을 조사합니다. 파일은 바꾸지 않습니다.

    파이프라인이 "완료" 로 노출한 자막도 눈으로 확인하기 전까지는 신뢰할 수
    없습니다. 실제로 2,194줄 중 169줄이 이중 언어(한국어|일본어)로 오염된
    채 통과했습니다. 이 엔드포인트는 그 상태를 파일 단위로 확인해 줍니다.
    """
    return await asyncio.to_thread(_subtitle_quality_report, session_id, False)


@router.post("/subtitle-quality/{session_id}/repair")
async def repair_subtitle_quality(session_id: str):
    """안전한 오염(이중 언어 에코·내용 유실·시간 겹침)을 고친 뒤 다시 조사합니다.

    GET 이 파일을 바꾸면 원격 쓰기·Origin 차단을 우회하므로 복구는 POST 로만 받습니다.
    """
    return await asyncio.to_thread(_subtitle_quality_report, session_id, True)


@router.get("/subtitles/{language}/{filename}", include_in_schema=False)
async def get_subtitle_legacy(language: str, filename: str):
    """이전 확장/대시보드가 사용하는 자막 다운로드 경로를 호환합니다."""
    if language not in ("ko", "ja", "en", "zh", "dual"):
        raise HTTPException(status_code=400, detail="지원하지 않는 언어 코드입니다.")

    safe_filename = Path(filename).name
    if safe_filename != filename or not safe_filename.lower().endswith(".srt"):
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")

    dir_path = (
        settings.subtitles_ja_dir if language == "ja"
        else settings.subtitles_ko_dir if language == "ko"
        else settings.data_dir / "subtitles" / language
    )
    file_path = dir_path / safe_filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="자막 파일을 찾을 수 없습니다.")

    return PlainTextResponse(
        content=strip_srt_metadata(file_path.read_text(encoding="utf-8")),
        media_type="text/plain; charset=utf-8",
    )


@router.get("/subtitles/by-url")
async def get_subtitle_by_url(
    url: str,
    language: str = "ja",
    title: str = "",
    include_experimental: bool = False,
):
    """
    URL로 자막 조회.
    녹음했던 URL과 매칭되는 자막 파일을 자동으로 찾아 반환.
    동일 URL에 여러 에피소드가 존재할 경우 탭 제목/비디오명(title)과 에피소드 일치도를 우선 평가.

    Query:
        url: 녹음 당시의 페이지 URL
        language: "ko" 또는 "ja" (기본: "ja")
        title: 현재 탭의 제목 또는 비디오 제목 (에피소드 정밀 매칭용)
    """
    from .recording import snapshot_sessions

    if language not in ("ko", "ja", "en", "zh"):
        raise HTTPException(
            status_code=400,
            detail="language는 ko, ja, en, zh 중 하나여야 합니다.",
        )

    # 유지보수 스레드가 세션을 지워도 순회가 깨지지 않게 복사본을 씁니다.
    sessions = snapshot_sessions()
    normalized_input = _normalize_url(url)

    # URL이 매칭되는 세션들을 찾기
    matched_sessions = []
    for sid, info in sessions.items():
        session_url = info.get("url", "")
        if not session_url:
            continue
        if _normalize_url(session_url) == normalized_input:
            if not include_experimental and is_experimental_session(
                title=info.get("title", ""),
                labels=info.get("labels"),
            ):
                continue
            matched_sessions.append((sid, info))

    if not matched_sessions:
        raise HTTPException(status_code=404, detail="해당 URL에 대한 자막을 찾을 수 없습니다.")

    # 자막 파일 찾기
    dir_path = (
        settings.subtitles_ja_dir if language == "ja"
        else settings.subtitles_ko_dir if language == "ko"
        else settings.data_dir / "subtitles" / language
    )
    available_artifacts: list[tuple[str, dict, str, Path, float]] = []
    for sid, info in matched_sessions:
        status = str(info.get("status") or "").lower()
        if status and status not in {"done", "done_ko_only"}:
            continue
        if status == "done_ko_only" and language != "ko":
            continue
        filename = info.get("filename", "")
        if not filename:
            continue

        # WAV 확장자를 SRT로 변환
        srt_filename = filename.rsplit(".", 1)[0] + ".srt" if "." in filename else f"{filename}.srt"
        file_path = dir_path / srt_filename
        if file_path.exists():
            affinity = calculate_title_affinity(title, info) if title else 0.0
            available_artifacts.append((sid, info, srt_filename, file_path, affinity))

    available_artifacts.sort(
        key=lambda item: _session_priority(
            item[1],
            item[3].stat().st_mtime,
            title_affinity=item[4],
            session_id=item[0],
        ),
        reverse=True,
    )

    if available_artifacts:
        sid, info, srt_filename, file_path, _ = available_artifacts[0]
        content = strip_srt_metadata(file_path.read_text(encoding="utf-8"))
        session_title = info.get("title", srt_filename)
        encoded_title = quote(session_title, safe="")
        try:
            header_title = session_title
            header_title.encode("latin-1")
        except UnicodeEncodeError:
            header_title = srt_filename
        return PlainTextResponse(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={
                "X-Subtitle-Title": header_title,
                "X-Subtitle-Title-Encoded": encoded_title,
                "X-Subtitle-Session-Id": sid,
                "X-Subtitle-Filename": srt_filename,
                "X-Subtitle-Language": language,
                "X-Subtitle-Sync-Offset": str(info.get("subtitle_sync_offset_seconds") or 0.0),
                "X-Subtitle-Created-At": str(info.get("created_at", "")),
                "X-Subtitle-Updated-At": str(info.get("updated_at", "")),
                "X-Subtitle-Artifact-Mtime": datetime.fromtimestamp(
                    file_path.stat().st_mtime,
                    tz=timezone.utc,
                ).isoformat(),
            },
        )

    raise HTTPException(status_code=404, detail="해당 URL에 대한 자막 파일이 아직 생성되지 않았습니다.")


@router.get("/status/{session_id}", response_model=StatusResponse)
async def get_status(session_id: str):
    """처리 상태 조회"""
    from .recording import get_sessions, _load_sessions, _save_sessions, sync_session_status_from_artifacts

    _load_sessions()
    repaired = sync_session_status_from_artifacts(session_id)
    if repaired:
        _save_sessions()

    sessions = get_sessions()
    persisted_info = sessions.get(session_id, {})
    persisted_status = persisted_info.get("status")
    if persisted_status not in ProcessingStatus._value2member_map_:
        persisted_status = ProcessingStatus.unknown.value

    ko_path = settings.subtitles_ko_dir / f"{session_id}.srt"
    ja_path = settings.subtitles_ja_dir / f"{session_id}.srt"

    if persisted_status in {"done", "done_ko_only"}:
        resolved_status = "done" if ja_path.exists() else "done_ko_only"
        detail = "일본어 자막 생성 완료" if resolved_status == "done" else "한국어 자막만 생성 완료"
        return StatusResponse(
            session_id=session_id,
            status=resolved_status,
            detail=detail,
            korean_subtitle=f"{session_id}.srt" if ko_path.exists() else None,
            japanese_subtitle=f"{session_id}.srt" if ja_path.exists() else None,
        )

    status_info = get_session_status(session_id)

    # 재시작 후 메모리 상태가 없어도 sessions.json의 처리 상태를 우선합니다.
    # 중간 JA 파일의 존재만으로 완료 처리하면 AI 교정 전 파일이 노출될 수 있습니다.
    if status_info is None:
        if persisted_status != ProcessingStatus.unknown.value:
            status = persisted_status
            detail = persisted_info.get("detail", "저장된 처리 상태를 복구했습니다.")
        elif ja_path.exists():
            # 소유 세션 정보가 전혀 없는 수동 투입 파일만 레거시 fallback을 허용합니다.
            status = "done"
            detail = "세션 정보가 없는 기존 일본어 자막 파일입니다."
        elif ko_path.exists():
            detail = "세션 정보가 없는 기존 한국어 자막 파일입니다."
            status = "done_ko_only"
        else:
            status = "unknown"
            detail = "상태 정보를 찾을 수 없습니다."

        return StatusResponse(
            session_id=session_id,
            status=status,
            detail=detail,
            korean_subtitle=f"{session_id}.srt" if ko_path.exists() else None,
            japanese_subtitle=f"{session_id}.srt" if ja_path.exists() else None,
        )

    return StatusResponse(
        session_id=session_id,
        status=status_info["status"],
        detail=status_info.get("detail", ""),
        korean_subtitle=f"{session_id}.srt" if ko_path.exists() else None,
        japanese_subtitle=f"{session_id}.srt" if ja_path.exists() else None,
    )


@router.get("/config", response_model=ConfigResponse)
@router.get("/subtitles/config", response_model=ConfigResponse)
async def get_config(response: Response):
    """현재 설정 조회"""
    # 설정 화면은 절대 캐시되면 안 됩니다. 캐시가 개입하면 사용자가
    # 팝업을 다시 열어도 이전 값이 보여 "바꿨는데 반영이 안 된다" 는
    # 혼란을 만듭니다. 실제로 이 때문에 VAD 토글이 켜졌는데 꺼진 것으로
    # 보이는 일이 있었습니다.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return await asyncio.to_thread(_build_config_response)


def _reject_incoherent_engine_update(req: ConfigUpdateRequest) -> None:
    """번역·교정 엔진이 서로 어긋난 조합이면 거절합니다.

    파이프라인은 "한 번에 하나의 모드" 로 동작합니다. 번역만 클라우드로
    두고 교정만 로컬 12B 로 떨어지는 조합이 실제로 있었고(설정은 gemini,
    세션 스냅샷이 ollama 를 이김), 어느 쪽도 조용히 바뀌지 않아 26분이
    걸렸습니다. 지금은 파이프라인 층에서 세션 스냅샷을 서버 설정으로
    맞춥니다(``_refresh_machine_capability_config``). 이 검증은 그 위에서
    **애초에 모순된 설정을 들어오지 못하게** 막는 방어선입니다.

    판정은 **적용 후 값** 기준입니다. 이번 요청이 한쪽만 보낼 수 있고,
    나머지는 현재 값이 그대로 남기 때문입니다.

    이 검사는 엔진 설정을 손대는 요청에만 적용되며, 교정 자체를 끄면
    엔진 조합은 확인하지 않습니다.
    """
    review_active = (
        req.review_enabled if req.review_enabled is not None else settings.review_enabled
    )
    if not review_active:
        return
    if req.translation_engine is None and req.review_mode is None:
        return
    translation = req.translation_engine or settings.translation_engine
    review = req.review_mode or settings.review_engine
    allowed_mixed_pairs = {
        ("google_cloud_nmt", "ollama"),
        ("opencode_go", "ollama"),
        ("ollama", "opencode_go"),
        ("google_cloud_nmt", "opencode_go"),
    }
    if translation == review or (translation, review) in allowed_mixed_pairs:
        return
    raise HTTPException(
        status_code=400,
        detail=(
            f"번역 엔진({translation})과 교정 엔진({review})이 다릅니다. "
            "둘 중 하나만 바꾸면 한쪽만 다른 곳으로 떨어져 "
            "조용히 느려집니다. 둘을 함께 맞춰주세요."
        ),
    )


@router.put("/config", response_model=ConfigResponse)
@router.put("/subtitles/config", response_model=ConfigResponse)
async def update_config(req: ConfigUpdateRequest):
    """설정 업데이트 (런타임 변경)"""
    if req.stt_engine == "api":
        raise HTTPException(
            status_code=400,
            detail=(
                "유료 STT 엔진(api)은 제거되었습니다. "
                "로컬 MLX 전사를 사용하세요."
            ),
        )
    if req.stt_engine == "google_cloud_speech" and not settings.allow_gcp_free_trial_speech:
        raise HTTPException(
            status_code=400,
            detail=(
                "Google Cloud Speech-to-Text가 비활성화되어 있습니다. "
                "로컬 MLX 전사를 사용하거나 ALLOW_GCP_FREE_TRIAL_SPEECH=true를 설정하세요."
            ),
        )
    if settings.cloud_only and (
        req.stt_engine in {"mlx", "local"} or req.translation_engine == "ollama"
        or req.review_mode == "ollama" or req.vad_enabled or req.demucs_enabled
        or (req.review_enabled and (req.review_mode or settings.review_engine) == "ollama")
    ):
        raise HTTPException(400, "클라우드 모드에서는 로컬 모델을 사용할 수 없습니다.")
    _reject_incoherent_engine_update(req)
    # 저장이 실패하면 메모리 값을 되돌리려고, 바꾸기 전 값을 적어 둡니다.
    from ..config import _RUNTIME_CONFIG_FIELDS

    previous_values = {
        key: getattr(settings, key)
        for key in (*_RUNTIME_CONFIG_FIELDS, "gdrive_enabled", "gdrive_folder_id")
    }
    if req.stt_engine is not None:
        settings.stt_engine = req.stt_engine
    if req.gcp_speech_auto_fallback_enabled is not None:
        settings.gcp_speech_auto_fallback_enabled = req.gcp_speech_auto_fallback_enabled
    if req.gcp_speech_min_credit_percent is not None:
        settings.gcp_speech_min_credit_percent = float(req.gcp_speech_min_credit_percent)
    if req.gcp_speech_min_days_remaining is not None:
        settings.gcp_speech_min_days_remaining = int(req.gcp_speech_min_days_remaining)
    if req.whisper_model_size is not None:
        settings.whisper_model_size = req.whisper_model_size
    if req.ollama_base_url is not None:
        settings.ollama_base_url = req.ollama_base_url.rstrip("/")
    if req.ollama_model is not None:
        settings.ollama_model = req.ollama_model
    if req.ollama_timeout_seconds is not None:
        settings.ollama_timeout_seconds = max(10, req.ollama_timeout_seconds)
    if req.ollama_translation_model is not None:
        settings.ollama_translation_model = req.ollama_translation_model
    if req.ollama_review_model is not None:
        settings.ollama_review_model = req.ollama_review_model
    if req.translation_engine is not None:
        settings.translation_engine = req.translation_engine
    if req.google_cloud_translation_model is not None:
        settings.google_cloud_translation_model = req.google_cloud_translation_model
        if (
            req.google_cloud_translation_model == "general/translation-llm"
            and settings.google_cloud_translation_location == "global"
        ):
            settings.google_cloud_translation_location = "us-central1"
        elif (
            req.google_cloud_translation_model == "general/nmt"
            and settings.google_cloud_translation_location == "us-central1"
        ):
            settings.google_cloud_translation_location = "global"
    if req.google_cloud_translation_adaptive_glossary is not None:
        settings.google_cloud_translation_adaptive_glossary = (
            req.google_cloud_translation_adaptive_glossary
        )
    if req.opencode_go_translation_model is not None and req.opencode_go_translation_model.strip():
        settings.opencode_go_translation_model = req.opencode_go_translation_model.strip()
    if req.opencode_go_ko_review_model is not None:
        settings.opencode_go_ko_review_model = req.opencode_go_ko_review_model.strip()
    if req.opencode_go_review_model is not None and req.opencode_go_review_model.strip():
        settings.opencode_go_review_model = req.opencode_go_review_model.strip()

    if req.audio_chunk_minutes is not None:
        settings.audio_chunk_minutes = req.audio_chunk_minutes
    if req.stt_max_workers is not None:
        settings.stt_max_workers = req.stt_max_workers
    if req.min_auto_pipeline_seconds is not None:
        settings.min_auto_pipeline_seconds = req.min_auto_pipeline_seconds
    if req.auto_pipeline_enabled is not None:
        settings.auto_pipeline_enabled = req.auto_pipeline_enabled
    if req.translation_batch_size is not None:
        settings.translation_batch_size = req.translation_batch_size
    if req.vad_enabled is not None:
        settings.vad_enabled = req.vad_enabled
    if req.vad_threshold is not None:
        settings.vad_threshold = req.vad_threshold
    if req.vad_subtitle_overlap_threshold is not None:
        settings.vad_subtitle_overlap_threshold = req.vad_subtitle_overlap_threshold
    if req.demucs_enabled is not None:
        settings.demucs_enabled = req.demucs_enabled
    if req.demucs_safe_mode is not None:
        settings.demucs_safe_mode = req.demucs_safe_mode
    if req.demucs_device is not None:
        settings.demucs_device = req.demucs_device
    if req.demucs_chunk_minutes is not None:
        settings.demucs_chunk_minutes = req.demucs_chunk_minutes
    if req.demucs_max_audio_minutes is not None:
        settings.demucs_max_audio_minutes = req.demucs_max_audio_minutes
    if req.demucs_timeout_seconds is not None:
        settings.demucs_timeout_seconds = req.demucs_timeout_seconds
    if req.review_enabled is not None:
        settings.review_enabled = req.review_enabled
    if req.review_mode is not None:
        settings.review_engine = req.review_mode
    if req.review_batch_size is not None:
        settings.review_batch_size = max(1, req.review_batch_size)
    if req.api_batch_concurrency is not None:
        settings.api_batch_concurrency = max(1, min(16, req.api_batch_concurrency))
    if req.stt_rescue_initial_gap is not None:
        settings.stt_rescue_initial_gap = req.stt_rescue_initial_gap
    if req.stt_rescue_gap_seconds is not None:
        settings.stt_rescue_gap_seconds = req.stt_rescue_gap_seconds
    if req.stt_rescue_window_seconds is not None:
        settings.stt_rescue_window_seconds = req.stt_rescue_window_seconds
    if req.stt_intro_guard_enabled is not None:
        settings.stt_intro_guard_enabled = req.stt_intro_guard_enabled
    if req.stt_intro_guard_seconds is not None:
        settings.stt_intro_guard_seconds = max(0.0, req.stt_intro_guard_seconds)
    if req.stt_intro_isolated_gap_seconds is not None:
        settings.stt_intro_isolated_gap_seconds = max(0.0, req.stt_intro_isolated_gap_seconds)
    if req.stt_gap_rescue_enabled is not None:
        settings.stt_gap_rescue_enabled = req.stt_gap_rescue_enabled
    if req.stt_gap_rescue_min_gap_seconds is not None:
        settings.stt_gap_rescue_min_gap_seconds = max(0.5, req.stt_gap_rescue_min_gap_seconds)
    if req.stt_gap_rescue_max_gap_seconds is not None:
        settings.stt_gap_rescue_max_gap_seconds = max(0.0, req.stt_gap_rescue_max_gap_seconds)
    if req.stt_gap_rescue_padding_seconds is not None:
        settings.stt_gap_rescue_padding_seconds = max(0.0, req.stt_gap_rescue_padding_seconds)
    if req.stt_gap_rescue_min_speech_seconds is not None:
        settings.stt_gap_rescue_min_speech_seconds = max(0.1, req.stt_gap_rescue_min_speech_seconds)
    if req.stt_gap_rescue_min_speech_ratio is not None:
        settings.stt_gap_rescue_min_speech_ratio = min(max(0.0, req.stt_gap_rescue_min_speech_ratio), 1.0)
    if req.stt_gap_rescue_max_gaps is not None:
        settings.stt_gap_rescue_max_gaps = max(0, req.stt_gap_rescue_max_gaps)
    if req.gdrive_enabled is not None:
        settings.gdrive_enabled = req.gdrive_enabled
    if req.gdrive_folder_id is not None:
        settings.gdrive_folder_id = req.gdrive_folder_id

    from ..config import enforce_ai_safety, save_gdrive_config, save_runtime_config

    def _restore_previous_values() -> None:
        # 디스크에는 옛 값이 남으므로 메모리도 같게 맞춰 재시작 후 조용히 바뀌지 않게 합니다.
        for key, value in previous_values.items():
            setattr(settings, key, value)
        enforce_ai_safety()

    gdrive_saved = False

    # GDrive 설정이 변경되었으면 파일에 영속화 (서버 재시작 후에도 유지)
    if req.gdrive_enabled is not None or req.gdrive_folder_id is not None:
        try:
            save_gdrive_config()
        except OSError:
            logger.exception("Google Drive 설정 저장 실패")
            _restore_previous_values()
            raise HTTPException(
                status_code=500,
                detail="설정을 저장하지 못해 변경하지 않았습니다. 서버 로그를 확인하세요.",
            )
        gdrive_saved = True

    # 요청에서 실제로 변경한 파이프라인 설정만 저장합니다. AI 비활성
    # 안전장치가 메모리에서 끈 값을 GDrive-only 요청이 파일에 덮어쓰면,
    # 나중에 AI를 다시 켜도 자동 파이프라인이 계속 꺼지는 문제가 생깁니다.
    requested_runtime_fields = set(req.model_dump(exclude_none=True))
    if "review_mode" in requested_runtime_fields:
        requested_runtime_fields.add("review_engine")
    if "google_cloud_translation_model" in requested_runtime_fields:
        requested_runtime_fields.add("google_cloud_translation_location")
    try:
        save_runtime_config(requested_runtime_fields)
    except OSError:
        logger.exception("런타임 설정 저장 실패")
        _restore_previous_values()
        if gdrive_saved:
            # 앞에서 이미 새 Drive 값을 파일에 썼다면 옛 값으로 되돌립니다. 실패해도 오류 응답은 그대로 냅니다.
            try:
                save_gdrive_config()
            except OSError:
                logger.exception("Google Drive 설정 되돌리기 저장 실패")
        raise HTTPException(
            status_code=500,
            detail="설정을 저장하지 못해 변경하지 않았습니다. 서버 로그를 확인하세요.",
        )
    finally:
        enforce_ai_safety()

    logger.info(f"설정 업데이트: {req.model_dump(exclude_none=True)}")

    return await asyncio.to_thread(_build_config_response)


def _build_config_response() -> ConfigResponse:
    """현재 설정으로 ConfigResponse 생성"""
    needs_ollama_translation = settings.translation_engine == "ollama"
    needs_ollama_review = settings.review_enabled and settings.review_engine == "ollama"
    if settings.ai_enabled and (needs_ollama_translation or needs_ollama_review):
        from ..services.translation.ollama import get_ollama_models_status

        configured_models: list[str] = []
        if needs_ollama_translation:
            configured_models.append(settings.ollama_translation_model)
        if needs_ollama_review:
            configured_models.append(settings.ollama_review_model)
        ollama_status = get_ollama_models_status(
            base_url=settings.ollama_base_url,
            models=configured_models,
        )
        model_status = ollama_status.get("models", {})
        translation_ready = bool(
            ollama_status.get("reachable")
            and model_status.get(settings.ollama_translation_model, {}).get("available")
        )
        review_ready = bool(
            ollama_status.get("reachable")
            and model_status.get(settings.ollama_review_model, {}).get("available")
        )
        required_readiness = []
        if needs_ollama_translation:
            required_readiness.append(translation_ready)
        if needs_ollama_review:
            required_readiness.append(review_ready)
        ollama_ready = all(required_readiness) if required_readiness else bool(ollama_status.get("reachable"))
        ollama_status_message = str(ollama_status.get("message", ""))
    elif settings.ai_enabled:
        translation_ready = True
        review_ready = True
        ollama_ready = True
        ollama_status_message = "클라우드 번역·교정 사용 중 (로컬 Ollama 불필요)"
    else:
        translation_ready = False
        review_ready = False
        ollama_ready = False
        ollama_status_message = "AI 비활성 모드: Ollama와 모델을 확인하지 않습니다."

    nmt_project = settings.google_cloud_translation_project.strip()
    nmt_cred = settings.google_cloud_translation_credentials.strip()
    nmt_available = bool(nmt_project and nmt_cred and Path(nmt_cred).expanduser().is_file())
    opencode_go_available = bool(
        settings.opencode_go_api_key.strip() and settings.opencode_go_base_url.strip()
    )
    gcp_speech_guard_active = False
    gcp_speech_guard_reason = ""
    # 가드는 클라우드 전용에서도 평가합니다. 이때는 로컬로 전환하지 않고 호출을 멈춥니다.
    can_switch_local = not settings.cloud_only and settings.ai_enabled
    gcp_speech_guard_action = "switch_local" if can_switch_local else "stop"
    if settings.gcp_speech_auto_fallback_enabled and (
        can_switch_local or settings.allow_gcp_free_trial_speech
    ):
        from ..services.gcp_lifecycle import evaluate_gcp_speech_credit_guard

        allow_cloud_speech, guard_reason = evaluate_gcp_speech_credit_guard(
            min_credit_percent=settings.gcp_speech_min_credit_percent,
            min_days_remaining=settings.gcp_speech_min_days_remaining,
        )
        gcp_speech_guard_active = not allow_cloud_speech
        gcp_speech_guard_reason = guard_reason

    cohere_mlx_available = False
    if can_switch_local and settings.stt_engine == "mlx":
        from ..services.stt.cohere_mlx import is_available

        cohere_mlx_available = is_available()

    return ConfigResponse(
        ai_enabled=settings.ai_enabled,
        cloud_only=settings.cloud_only,
        ai_model_downloads_enabled=settings.ai_model_downloads_enabled,
        stt_engine=settings.stt_engine,
        cohere_mlx_available=cohere_mlx_available,
        whisper_model_size=settings.whisper_model_size,
        translation_engine=settings.translation_engine,
        google_cloud_translation_project=nmt_project if nmt_available else "",
        google_cloud_translation_available=nmt_available,
        google_cloud_translation_model=settings.google_cloud_translation_model,
        google_cloud_translation_location=settings.google_cloud_translation_location,
        google_cloud_translation_adaptive_glossary=settings.google_cloud_translation_adaptive_glossary,
        opencode_go_available=opencode_go_available,
        opencode_go_base_url=settings.opencode_go_base_url if opencode_go_available else "",
        opencode_go_translation_model=settings.opencode_go_translation_model,
        opencode_go_ko_review_model=settings.opencode_go_ko_review_model or settings.opencode_go_review_model,
        opencode_go_review_model=settings.opencode_go_review_model,
        allow_gcp_free_trial_speech=settings.allow_gcp_free_trial_speech,
        gcp_speech_auto_fallback_enabled=settings.gcp_speech_auto_fallback_enabled,
        gcp_speech_min_credit_percent=settings.gcp_speech_min_credit_percent,
        gcp_speech_min_days_remaining=settings.gcp_speech_min_days_remaining,
        gcp_speech_credit_guard_active=gcp_speech_guard_active,
        gcp_speech_credit_guard_reason=gcp_speech_guard_reason,
        gcp_speech_guard_action=gcp_speech_guard_action,
        ollama_base_url=settings.ollama_base_url,
        ollama_model=settings.ollama_model,
        ollama_translation_model=settings.ollama_translation_model,
        ollama_review_model=settings.ollama_review_model,
        ollama_ready=ollama_ready,
        ollama_translation_ready=translation_ready,
        ollama_review_ready=review_ready,
        ollama_status_message=ollama_status_message,
        audio_chunk_minutes=settings.audio_chunk_minutes,
        stt_max_workers=settings.stt_max_workers,
        min_auto_pipeline_seconds=settings.min_auto_pipeline_seconds,
        auto_pipeline_enabled=settings.auto_pipeline_enabled,
        translation_batch_size=settings.translation_batch_size,
        vad_enabled=settings.vad_enabled,
        vad_threshold=settings.vad_threshold,
        vad_subtitle_overlap_threshold=settings.vad_subtitle_overlap_threshold,
        demucs_enabled=settings.demucs_enabled,
        demucs_safe_mode=settings.demucs_safe_mode,
        demucs_device=settings.demucs_device,
        demucs_chunk_minutes=settings.demucs_chunk_minutes,
        demucs_max_audio_minutes=settings.demucs_max_audio_minutes,
        demucs_timeout_seconds=settings.demucs_timeout_seconds,
        review_enabled=settings.review_enabled,
        review_engine=get_review_engine_label() if settings.review_enabled else "",
        review_mode=settings.review_engine,
        stt_rescue_initial_gap=settings.stt_rescue_initial_gap,
        stt_rescue_gap_seconds=settings.stt_rescue_gap_seconds,
        stt_rescue_window_seconds=settings.stt_rescue_window_seconds,
        stt_intro_guard_enabled=settings.stt_intro_guard_enabled,
        stt_intro_guard_seconds=settings.stt_intro_guard_seconds,
        stt_intro_isolated_gap_seconds=settings.stt_intro_isolated_gap_seconds,
        stt_gap_rescue_enabled=settings.stt_gap_rescue_enabled,
        stt_gap_rescue_min_gap_seconds=settings.stt_gap_rescue_min_gap_seconds,
        stt_gap_rescue_max_gap_seconds=settings.stt_gap_rescue_max_gap_seconds,
        stt_gap_rescue_padding_seconds=settings.stt_gap_rescue_padding_seconds,
        stt_gap_rescue_min_speech_seconds=settings.stt_gap_rescue_min_speech_seconds,
        stt_gap_rescue_min_speech_ratio=settings.stt_gap_rescue_min_speech_ratio,
        stt_gap_rescue_max_gaps=settings.stt_gap_rescue_max_gaps,
        gdrive_enabled=settings.gdrive_enabled,
        gdrive_folder_id=settings.gdrive_folder_id,
    )


@router.get("/gdrive/metadata-url")
async def get_gdrive_metadata_url(folder_id: str = None):
    """Google Drive metadata.json의 공개 다운로드 URL을 반환합니다.

    Query Params:
        folder_id: 특정 폴더에서 검색. 없으면 백엔드 설정 폴더 사용.
    """
    if not settings.gdrive_enabled:
        raise HTTPException(status_code=404, detail="Google Drive 동기화가 비활성화되어 있습니다")

    try:
        from ..services.cloud_storage import get_metadata_url
        url = await asyncio.to_thread(get_metadata_url, folder_id=folder_id)
        if url:
            return {"url": url}
        else:
            raise HTTPException(status_code=404, detail="metadata.json이 아직 업로드되지 않았습니다")
    except HTTPException:
        raise
    except Exception:
        logger.exception("Google Drive 메타데이터 URL 조회 실패")
        raise HTTPException(status_code=500, detail="Google Drive 메타데이터 URL을 가져오지 못했습니다.")


@router.get("/gdrive/resolve-folder")
async def resolve_gdrive_folder(file_id: str):
    """이전 버전이 저장한 metadata.json 파일 ID에서 실제 공유 폴더를 복구합니다."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,300}", file_id or ""):
        raise HTTPException(status_code=400, detail="올바르지 않은 Google Drive 파일 ID입니다.")
    try:
        import asyncio
        from ..services.cloud_storage import resolve_drive_folder_id

        loop = asyncio.get_event_loop()
        folder_id = await loop.run_in_executor(None, resolve_drive_folder_id, file_id)
        if not folder_id:
            raise HTTPException(status_code=404, detail="부모 공유 폴더를 찾을 수 없습니다.")
        return {"folder_id": folder_id}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Google Drive 폴더 확인 실패")
        raise HTTPException(status_code=500, detail="Google Drive 폴더를 확인하지 못했습니다.") from exc


@router.post("/gdrive/sync")
async def trigger_gdrive_sync():
    """로컬 자막 및 메타데이터를 Google Drive에 즉시 강제 동기화합니다."""
    if not settings.gdrive_enabled:
        raise HTTPException(status_code=400, detail="Google Drive 동기화가 비활성화되어 있습니다.")

    try:
        import asyncio
        from ..services.cloud_storage import sync_missing_subtitles, upload_metadata
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, sync_missing_subtitles)
        # 누락 자막이 없어도 폴더 식별자 등 최신 공유 메타데이터는 갱신합니다.
        await loop.run_in_executor(None, upload_metadata, settings.gdrive_folder_id)
        return {"status": "ok", "message": "Google Drive 동기화 완료"}
    except Exception as e:
        logger.error(f"[GDrive Sync Trigger] 동기화 실패: {e}")
        raise HTTPException(status_code=500, detail="Google Drive 동기화에 실패했습니다. 서버 로그를 확인하세요.")


@router.post("/gdrive/presets/sync")
async def sync_gdrive_context_presets(req: ContextPresetSyncRequest):
    """저장된 컨텍스트 힌트 프리셋을 Drive 문서와 충돌 없이 병합합니다."""
    if not settings.gdrive_enabled:
        raise HTTPException(status_code=400, detail="Google Drive 동기화가 비활성화되어 있습니다.")

    try:
        import asyncio
        from ..services.cloud_storage import sync_context_presets

        loop = asyncio.get_event_loop()
        records = [record.model_dump() for record in req.records]
        document = await loop.run_in_executor(
            None,
            sync_context_presets,
            req.folder_id,
            records,
        )
        return document
    except Exception as exc:
        logger.error("[GDrive Presets] 동기화 실패: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="Google Drive 프리셋 동기화에 실패했습니다. 서버 로그를 확인하세요.",
        ) from exc


_presets_file_lock = threading.Lock()


def _read_local_presets(presets_file: Path) -> list[dict]:
    try:
        with presets_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("로컬 프리셋 파일 형식이 올바르지 않습니다.")
    return data


def _write_local_presets(presets_file: Path, records: list[dict]) -> None:
    atomic_write_text(
        presets_file,
        json.dumps(records, ensure_ascii=False, indent=2),
    )


@router.get("/presets")
@router.get("/subtitles/presets")
async def get_context_presets() -> list[dict]:
    """저장된 컨텍스트 프리셋 목록 조회 (Google Drive 동기화 포함)"""
    presets_file = settings.data_dir / "context_presets.json"

    drive_presets = []
    if settings.gdrive_enabled and settings.gdrive_folder_id:
        try:
            from ..services.cloud_storage import _fetch_drive_json, _PRESETS_FILENAME
            doc = await asyncio.to_thread(_fetch_drive_json, _PRESETS_FILENAME, settings.gdrive_folder_id)
            if isinstance(doc, dict) and isinstance(doc.get("presets"), list):
                drive_presets = doc["presets"]
        except Exception as exc:
            logger.warning("[Presets] Google Drive 프리셋 조회 실패: %s", exc)

    from ..services.cloud_storage import merge_context_preset_records

    def _merge_and_cache() -> list[dict]:
        with _presets_file_lock:
            try:
                local_presets = _read_local_presets(presets_file)
            except (OSError, ValueError) as exc:
                # 열지 못한 로컬 파일을 원격 캐시로 덮어쓰지 않습니다.
                logger.warning("[Presets] 로컬 프리셋 파일 읽기 실패: %s", exc)
                return merge_context_preset_records(drive_presets)
            merged = merge_context_preset_records(drive_presets, local_presets)
            if merged and merged != local_presets:
                try:
                    _write_local_presets(presets_file, merged)
                except OSError as exc:
                    logger.warning("[Presets] 로컬 프리셋 캐시 저장 실패: %s", exc)
            return merged

    merged = await asyncio.to_thread(_merge_and_cache)

    # 삭제되지 않은 유효한 프리셋만 반환
    return [p for p in merged if p.get("deletedAt") is None]


@router.post("/presets")
@router.post("/subtitles/presets")
async def save_context_presets(presets: list[dict]):
    """컨텍스트 프리셋 목록 저장 (Google Drive 및 로컬 동기화)"""
    presets_file = settings.data_dir / "context_presets.json"
    try:
        from ..services.cloud_storage import merge_context_preset_records

        def _save_locked() -> list[dict]:
            with _presets_file_lock:
                current = _read_local_presets(presets_file)
                # 확장과 대시보드는 삭제도 시각과 함께 보냅니다. 오래된 창의 저장이
                # 최신 수정·삭제를 되돌리지 않도록 같은 잠금 안에서 디스크와 병합합니다.
                # 시각이 없는 구형 요청과 빈 목록은 기존 전체 교체 동작을 유지합니다.
                versioned = any("updatedAt" in p or "deletedAt" in p for p in presets)
                merged = merge_context_preset_records(current if versioned else [], presets)
                _write_local_presets(presets_file, merged)
                return merged

        merged = await asyncio.to_thread(_save_locked)

        if settings.gdrive_enabled and settings.gdrive_folder_id:
            try:
                from ..services.cloud_storage import sync_context_presets
                await asyncio.to_thread(sync_context_presets, settings.gdrive_folder_id, merged)
            except Exception as ge:
                logger.warning("[Presets] Google Drive 프리셋 업로드 실패: %s", ge)

        return {"status": "saved", "count": len(merged)}
    except Exception:
        logger.exception("프리셋 저장 실패")
        raise HTTPException(status_code=500, detail="프리셋을 저장하지 못했습니다. 서버 로그를 확인하세요.")


@router.get("/opencode-go/usage")
async def get_opencode_go_usage(force_refresh: bool = False):
    """OpenCode Go 구독의 5시간·주간·월간 사용량(%)을 조회합니다."""
    from ..services.opencode_go_client import fetch_opencode_go_usage_async

    return await fetch_opencode_go_usage_async(
        settings.opencode_go_api_key,
        settings.opencode_go_base_url,
        force_refresh=force_refresh,
    )


@router.post("/subtitles/convert-bilingual", status_code=202)
async def convert_bilingual_subtitle(
    file: UploadFile = File(...),
    max_chars_per_line: int = Form(26, ge=8, le=80),
):
    """외부 한국어 SRT를 영속 백그라운드 변환 작업으로 등록합니다."""
    from ..services.subtitle_conversion_jobs import (
        MAX_UPLOAD_BYTES,
        create_conversion_job,
    )

    if file.filename and not file.filename.lower().endswith(".srt"):
        raise HTTPException(status_code=400, detail=".srt 자막 파일만 지원합니다.")

    raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    try:
        return create_conversion_job(raw_bytes, file.filename, max_chars_per_line)
    except OverflowError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/subtitle-conversions/{job_id}")
async def get_bilingual_conversion_job(job_id: str):
    """팝업이 다시 열려도 영속 변환 작업 상태와 완료 결과를 반환합니다."""
    import re
    from ..services.subtitle_conversion_jobs import get_conversion_job

    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(status_code=404, detail="변환 작업을 찾을 수 없습니다.")
    try:
        return get_conversion_job(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="변환 작업을 찾을 수 없습니다.") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
