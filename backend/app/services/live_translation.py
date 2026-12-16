"""넷플릭스·티빙·프라임 기존 자막을 재생 위치부터 번역하는 실시간 번역 작업.

작업은 영상 ID·원문 언어·번역 언어로 식별합니다. 번역한 줄은 배치마다 디스크에 남겨
중간에 끊겨도 이어서 번역하고, 완성본은 녹음 세션과 같은 형식으로 등록해 URL 자동
로드와 Google Drive 동기화를 그대로 사용합니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakValueDictionary

import srt

from ..config import require_ai_enabled, settings
from ..utils.files import atomic_write_text
from .glossary import parse_glossary
from .netflix_subtitles import parse_subtitle_document
from .pipeline_runtime import pipeline_process_lock, wait_for_pipeline_resources
from .published_sessions import language_dir, publish_session, start_drive_sync
from .translation.base import translate_text_batch_with_recovery
from .translation.bilingual import compose_clean_srt, wrap_japanese

logger = logging.getLogger(__name__)

ENGINE_LOCAL = "local"
ENGINE_API = "api"
LANGUAGES = ("ko", "en", "ja", "zh")
LOCAL_BATCH_SIZE = 24
API_BATCH_SIZE = 40
MAX_SUBTITLE_COUNT = 20_000
SERVICES = {
    "netflix": {"name": "Netflix", "label": "넷플릭스 자막 번역", "url": "https://www.netflix.com/watch/{video_id}"},
    "tving": {"name": "TVING", "label": "티빙 자막 번역", "url": "https://www.tving.com/player/{video_id}"},
    "prime": {"name": "Prime Video", "label": "프라임 자막 번역", "url": "https://www.primevideo.com/detail/{video_id}"},
}
# 넷플릭스는 숫자, 티빙은 E004615360 같은 영숫자 ID입니다. 작업 폴더 이름으로도 쓰므로 안전한 문자만 받습니다.
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JOB_ID_RE = re.compile(r"^(netflix|tving|prime)_[A-Za-z0-9_-]{1,64}_(ko|en|ja|zh)_(ja|ko)$")

_JOBS: dict[str, "LiveTranslationJob"] = {}
_TASKS: dict[str, asyncio.Task] = {}
# 작업마다 원문 전체와 번역을 메모리에 들고 있어 서버를 오래 켜 두면 계속 쌓입니다.
# 내보낸 작업은 디스크 체크포인트에서 다시 복원되므로 실행 중이 아닌 오래된 것부터 뺍니다.
MAX_IDLE_JOBS_IN_MEMORY = 16
_START_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _start_lock(job_id: str) -> asyncio.Lock:
    """같은 작업의 동시 시작 요청이 공유하는 락입니다.

    setdefault 자리에 바로 asyncio.Lock() 을 만들면 호출마다 버려지는 락이
    생깁니다. get 후 없으면 만드는 순서는 await 가 없어 단일 루프에서 안전하고,
    WeakValueDictionary 가 참조가 끊긴 락을 정리합니다.
    """
    lock = _START_LOCKS.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _START_LOCKS[job_id] = lock
    return lock


class LiveTranslationUnavailable(RuntimeError):
    """요청한 번역 엔진을 이 서버에서 쓸 수 없음."""


@dataclass
class LiveTranslationJob:
    job_id: str
    video_id: str
    title: str
    source_language: str
    target_language: str
    engine: str
    source: list[srt.Subtitle]
    source_sha256: str
    context_hint: str = ""
    translations: dict[int, str] = field(default_factory=dict)
    position_seconds: float = 0.0
    status: str = "queued"
    detail: str = ""
    error: str | None = None
    revision: int = 0
    usage: dict[str, int] = field(
        default_factory=lambda: {"requests": 0, "prompt_tokens": 0, "output_tokens": 0}
    )
    session_id: str = ""
    service: str = "netflix"
    active_engine: object | None = field(default=None, repr=False)
    source_saved: bool = field(default=False, repr=False)

    @property
    def url(self) -> str:
        return SERVICES[self.service]["url"].format(video_id=self.video_id)

    @property
    def complete(self) -> bool:
        return len(self.translations) >= len(self.source)


def job_id_for(video_id: str, source_language: str, target_language: str, service: str = "netflix") -> str:
    return f"{service}_{video_id}_{source_language}_{target_language}"


def is_valid_job_id(job_id: str) -> bool:
    return bool(_JOB_ID_RE.fullmatch(job_id or ""))


def next_batch_index(
    batches: list[tuple[int, int]],
    pending: set[int],
    subtitles: list[srt.Subtitle],
    position_seconds: float,
) -> int | None:
    """재생 위치가 들어 있는 배치부터 뒤로 번역하고, 끝까지 가면 앞부분을 채웁니다."""
    if not pending:
        return None
    ahead = [
        index for index in pending
        if subtitles[batches[index][1] - 1].end.total_seconds() >= position_seconds
    ]
    return min(ahead) if ahead else min(pending)


def _job_dir(job_id: str) -> Path:
    if not is_valid_job_id(job_id):
        raise ValueError("올바르지 않은 번역 작업 ID입니다.")
    return settings.live_translations_dir / job_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _finish_line(text: str, target_language: str) -> str:
    text = (text or "").strip()
    if target_language == "ko":
        return text
    return wrap_japanese(text) if target_language == "ja" and text else text


def _usage_snapshot(job: LiveTranslationJob) -> dict[str, int]:
    usage = dict(job.usage)
    live_usage = getattr(job.active_engine, "usage", None) or {}
    for key in usage:
        usage[key] += int(live_usage.get(key, 0))
    return usage


def _save_progress(job: LiveTranslationJob) -> None:
    job_dir = _job_dir(job.job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    if not job.source_saved:
        # 원문이 늘어나 새 작업으로 바뀌었을 수 있으므로 프로세스마다 한 번은 새로 씁니다.
        atomic_write_text(job_dir / "source.srt", compose_clean_srt(job.source))
        job.source_saved = True
    atomic_write_text(
        job_dir / "translations.json",
        json.dumps({str(k): v for k, v in sorted(job.translations.items())}, ensure_ascii=False),
    )
    atomic_write_text(job_dir / "status.json", json.dumps({
        "job_id": job.job_id,
        "service": job.service,
        "video_id": job.video_id,
        "title": job.title,
        "source_language": job.source_language,
        "target_language": job.target_language,
        "engine": job.engine,
        "status": job.status,
        "detail": job.detail,
        "error": job.error,
        "source_sha256": job.source_sha256,
        "total": len(job.source),
        "translated": len(job.translations),
        "usage": _usage_snapshot(job),
        "session_id": job.session_id,
        "updated_at": _utc_now(),
    }, ensure_ascii=False, indent=2))


def _cue_key(subtitle: srt.Subtitle) -> tuple[int, str]:
    return round(subtitle.start.total_seconds() * 1000), subtitle.content


def carry_over_translations(
    old_source: list[srt.Subtitle],
    old_translations: dict[int, str],
    new_source: list[srt.Subtitle],
) -> dict[int, str]:
    """자막이 재생 구간마다 나눠 들어와 원문이 늘어나도, 같은 시각·같은 대사의 번역은 다시 하지 않습니다."""
    translated = {
        _cue_key(subtitle): old_translations[index]
        for index, subtitle in enumerate(old_source)
        if index in old_translations
    }
    return {
        index: translated[_cue_key(subtitle)]
        for index, subtitle in enumerate(new_source)
        if _cue_key(subtitle) in translated
    }


def _restore_translations(
    job_id: str,
    source_sha256: str,
    subtitles: list[srt.Subtitle],
) -> tuple[dict[int, str], dict]:
    job_dir = settings.live_translations_dir / job_id
    try:
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        raw = json.loads((job_dir / "translations.json").read_text(encoding="utf-8"))
        if not isinstance(status, dict) or not isinstance(raw, dict):
            raise ValueError("번역 체크포인트 구조가 올바르지 않습니다.")
        saved = {
            int(key): value for key, value in raw.items()
            if str(key).isdigit() and isinstance(value, str) and value.strip()
        }
        if status.get("source_sha256") != source_sha256:
            old_source = list(srt.parse((job_dir / "source.srt").read_text(encoding="utf-8")))
            return carry_over_translations(old_source, saved, subtitles), {**status, "status": "stopped"}
        translations = {index: text for index, text in saved.items() if 0 <= index < len(subtitles)}
        return translations, status
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("[LiveTranslate] 저장된 번역을 무시하고 새로 시작합니다 (%s): %s", job_id, exc)
        return {}, {}


def _compose_translated(job: LiveTranslationJob) -> str:
    cues = [
        srt.Subtitle(
            index=index + 1,
            start=job.source[index].start,
            end=job.source[index].end,
            content=job.translations[index],
        )
        for index in sorted(job.translations)
        if job.translations[index].strip()
    ]
    return srt.compose(cues) if cues else ""


def _status_payload(
    job: LiveTranslationJob,
    since_revision: int | None = None,
    *,
    include_source: bool = False,
) -> dict:
    total = len(job.source)
    translated = len(job.translations)
    usage = _usage_snapshot(job)
    payload = {
        "job_id": job.job_id,
        "service": job.service,
        "status": job.status,
        "detail": job.detail,
        "error": job.error,
        "engine": job.engine,
        "title": job.title,
        "source_language": job.source_language,
        "target_language": job.target_language,
        "total": total,
        "translated": translated,
        "progress": 100 if job.status == "done" else min(99, round(translated / total * 100)),
        "revision": job.revision,
        "session_id": job.session_id,
        "passthrough": False,
        "usage": None,
    }
    if usage["requests"]:
        payload["usage"] = {
            **usage,
            "estimated_usd": 0.0,
        }
    if translated and since_revision != job.revision:
        payload["content"] = _compose_translated(job)
    if include_source:
        # 이중자막 표시용 원문. 매번 보내지 않고 시작 응답에서만 내려줍니다.
        payload["source_content"] = compose_clean_srt(job.source)
    return payload


def _cloud_translation_configured() -> bool:
    if settings.translation_engine != "google_cloud_nmt":
        return False
    project = settings.google_cloud_translation_project.strip()
    cred_path = settings.google_cloud_translation_credentials.strip()
    return bool(project and cred_path and Path(cred_path).expanduser().is_file())


def _opencode_go_translation_configured() -> bool:
    return bool(
        settings.translation_engine == "opencode_go"
        and settings.opencode_go_api_key.strip()
        and settings.opencode_go_base_url.strip()
    )


def _check_engine_available(engine: str) -> None:
    if engine == ENGINE_LOCAL:
        if _cloud_translation_configured() or _opencode_go_translation_configured():
            return
        if settings.cloud_only:
            raise LiveTranslationUnavailable("설정에서 클라우드 번역 연결을 확인해 주세요.")
        if not settings.ai_enabled:
            raise LiveTranslationUnavailable(
                "이 기기에서는 로컬 AI 번역이 꺼져 있습니다. AI 전용 장비의 서버를 사용해 주세요."
            )
        return
    raise ValueError(
        "Gemini API 실시간 번역은 제거되었습니다. 로컬 엔진(local)을 사용해 주세요."
    )


def create_translation_engines(
    engine_mode: str,
    source_language: str,
    target_language: str,
    *,
    context_hint: str = "",
):
    """실시간 자막 번역 엔진을 생성합니다."""
    glossary = parse_glossary(context_hint)
    if engine_mode == ENGINE_API:
        raise ValueError(
            "Gemini API 실시간 번역은 제거되었습니다. 로컬 엔진(local)을 사용해 주세요."
        )

    from .pipeline_stages.translation_stage import (
        create_translation_engine,
        create_translation_fallback_engine,
    )

    if _cloud_translation_configured():
        engine = create_translation_engine(
            source_language,
            target_language,
            config={"translation_engine": "google_cloud_nmt"},
            glossary=glossary,
        )
        return engine, None

    if _opencode_go_translation_configured():
        engine = create_translation_engine(
            source_language,
            target_language,
            config={
                "translation_engine": "opencode_go",
                "opencode_go_api_key": settings.opencode_go_api_key,
                "opencode_go_base_url": settings.opencode_go_base_url,
                "opencode_go_translation_model": settings.opencode_go_translation_model,
                "opencode_go_timeout_seconds": settings.opencode_go_timeout_seconds,
                "opencode_go_session_id": "jimaku-live-translation",
            },
            glossary=glossary,
        )
        return engine, None

    if settings.cloud_only:
        raise LiveTranslationUnavailable("설정에서 클라우드 번역 연결을 확인해 주세요.")

    config = {
        "translation_engine": (
            "ollama" if settings.translation_engine == "google_cloud_nmt"
            else settings.translation_engine
        ),
        "review_engine": settings.review_engine,
        "ollama_base_url": settings.ollama_base_url,
        "ollama_translation_model": settings.ollama_translation_model,
        "ollama_review_model": settings.ollama_review_model,
        "ollama_timeout_seconds": settings.ollama_timeout_seconds,
    }
    engine = create_translation_engine(
        source_language, target_language, config=config, glossary=glossary,
    )
    fallback = create_translation_fallback_engine(
        source_language, target_language, config, glossary=glossary,
    )
    return engine, fallback


def _create_engines(job: LiveTranslationJob):
    return create_translation_engines(
        job.engine,
        job.source_language,
        job.target_language,
        context_hint=job.context_hint,
    )


async def _close_engine(engine) -> None:
    close = getattr(engine, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        logger.warning("[LiveTranslate] 번역 클라이언트 정리 실패: %s", exc)


def _set_status(job: LiveTranslationJob, status: str, detail: str) -> None:
    job.status = status
    job.detail = detail
    _save_progress(job)


async def _translate_pending(
    job: LiveTranslationJob,
    engine,
    fallback,
    *,
    batch_size: int,
    concurrency: int,
) -> None:
    total = len(job.source)
    originals = [subtitle.content for subtitle in job.source]
    # 재생 위치부터 번역한 체크포인트는 중간에 빈 구간이 생길 수 있습니다.
    # 연속된 미번역 구간만 보내 기존 번역을 덮어쓰지 않습니다.
    batches = []
    for boundary in range(0, total, batch_size):
        end = min(boundary + batch_size, total)
        cursor = boundary
        while cursor < end:
            if cursor in job.translations:
                cursor += 1
                continue
            start = cursor
            while cursor < end and cursor not in job.translations:
                cursor += 1
            batches.append((start, cursor))
    pending = set(range(len(batches)))
    _set_status(job, "running", f"번역 중 ({len(job.translations)}/{total})")

    async def worker() -> None:
        while True:
            index = next_batch_index(batches, pending, job.source, job.position_seconds)
            if index is None:
                return
            pending.discard(index)
            start, end = batches[index]
            translated = await translate_text_batch_with_recovery(
                engine,
                originals[start:end],
                fallback_engine=fallback,
                all_originals=originals,
                global_offset=start,
                target_language=job.target_language,
            )
            for offset, text in enumerate(translated):
                job.translations[start + offset] = _finish_line(text, job.target_language)
            job.revision += 1
            _set_status(job, "running", f"번역 중 ({len(job.translations)}/{total})")

    workers = [
        asyncio.create_task(worker())
        for _ in range(max(1, min(concurrency, len(pending))))
    ]
    try:
        done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                raise task.exception()
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def _publish_local(job: LiveTranslationJob) -> dict[str, Path]:
    """완성본을 SRT로 쓰고 녹음 세션처럼 등록해 기존 자동 로드가 찾게 합니다."""
    session_id = f"live_{job.job_id}"
    paths = publish_session(
        session_id,
        srt_by_language={
            job.source_language: compose_clean_srt(job.source),
            job.target_language: compose_clean_srt([
                srt.Subtitle(index=i + 1, start=sub.start, end=sub.end, content=job.translations.get(i, ""))
                for i, sub in enumerate(job.source)
            ]),
        },
        url=job.url,
        title=job.title or f"{SERVICES[job.service]['name']} {job.video_id}",
        context_hint=job.context_hint,
        label=SERVICES[job.service]["label"],
        source_kind=f"{job.service}_subtitles",
        source_language=job.source_language,
        target_language=job.target_language,
        extra={"live_translation_engine": job.engine},
    )
    job.session_id = session_id
    return paths


async def _run_job(job: LiveTranslationJob) -> None:
    engine = fallback = None
    started = asyncio.get_running_loop().time()
    logger.info(
        "[LiveTranslate] 시작 %s: 엔진=%s, 대사 %d줄(번역됨 %d), 재생 위치 %.0f초",
        job.job_id,
        job.engine,
        len(job.source),
        len(job.translations),
        job.position_seconds,
    )
    try:
        engine, fallback = _create_engines(job)
        job.active_engine = engine
        is_cloud_engine = type(engine).__name__ in {"GoogleCloudNmtEngine", "OpenCodeGoTranslationEngine"}
        if is_cloud_engine or job.engine != ENGINE_LOCAL:
            await _translate_pending(
                job,
                engine,
                None,
                batch_size=API_BATCH_SIZE,
                concurrency=settings.live_translation_api_concurrency,
            )
        else:
            require_ai_enabled()
            _set_status(job, "waiting", "다른 자막 작업이 끝나기를 기다리는 중")
            async with pipeline_process_lock(f"live-translation-{job.job_id}"):
                _set_status(job, "waiting", "번역 실행 메모리 확보 대기 중")
                await wait_for_pipeline_resources(job.job_id, stage="실시간 자막 번역")
                await _translate_pending(
                    job, engine, fallback, batch_size=LOCAL_BATCH_SIZE, concurrency=1,
                )
        paths = await asyncio.to_thread(_publish_local, job)
        job.revision += 1
        _set_status(job, "done", "번역 자막 완성")
        logger.info(
            "[LiveTranslate] 완료 %s: %.1f초, 사용량 %s",
            job.job_id,
            asyncio.get_running_loop().time() - started,
            _usage_snapshot(job),
        )
        start_drive_sync(job.session_id, paths)
    except asyncio.CancelledError:
        _set_status(job, "stopped", "번역을 멈췄습니다. 다시 시작하면 이어서 번역합니다.")
        raise
    except Exception as exc:
        logger.exception("[LiveTranslate] 번역 실패: %s", job.job_id)
        job.error = str(exc)
        _set_status(job, "error", "번역 실패")
    finally:
        live_usage = getattr(job.active_engine, "usage", None) or {}
        for key in job.usage:
            job.usage[key] += int(live_usage.get(key, 0))
        job.active_engine = None
        _save_progress(job)
        await _close_engine(engine)
        if fallback is not engine:
            await _close_engine(fallback)


def _start_task(job: LiveTranslationJob) -> None:
    existing = _TASKS.get(job.job_id)
    if existing is not None and not existing.done():
        return
    job.error = None
    job.status = "queued"
    job.detail = "번역 준비 중"
    task = asyncio.create_task(_run_job(job))
    _TASKS[job.job_id] = task

    def _discard(finished: asyncio.Task) -> None:
        if _TASKS.get(job.job_id) is finished:
            _TASKS.pop(job.job_id, None)

    task.add_done_callback(_discard)


async def _cancel_task(job_id: str) -> None:
    task = _TASKS.get(job_id)
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _is_running(job_id: str) -> bool:
    task = _TASKS.get(job_id)
    return task is not None and not task.done()


async def start_live_translation(
    *,
    service: str = "netflix",
    video_id: str,
    title: str,
    source_language: str,
    target_language: str,
    subtitle_format: str,
    subtitle_content: str,
    engine: str,
    context_hint: str = "",
    position_seconds: float = 0.0,
) -> dict:
    if service not in SERVICES:
        raise ValueError("지원하지 않는 영상 서비스입니다.")
    if not _VIDEO_ID_RE.fullmatch(video_id or ""):
        raise ValueError("올바르지 않은 영상 ID입니다.")
    if source_language not in LANGUAGES:
        raise ValueError("지원하지 않는 자막 언어입니다.")
    # 번역 후 품질 복구는 일본어·한국어 출력 기준입니다.
    if target_language not in ("ja", "ko"):
        raise ValueError("현재는 일본어·한국어 번역만 지원합니다.")
    if engine not in (ENGINE_LOCAL, ENGINE_API):
        raise ValueError("번역 엔진은 local 또는 api여야 합니다.")

    # Gemini API 번역은 제거됐습니다. 이전 클라이언트가 "api" 를 보내도 에러로
    # 끝내지 않고 로컬(설정된 서버 엔진)로 처리합니다. 호출자는 engine_fallback
    # 으로 폴백 여부를 알 수 있습니다.
    engine_fallback = False
    if engine == ENGINE_API:
        logger.warning("[LiveTranslate] API 번역은 제거되어 서버 엔진으로 대체합니다")
        engine = ENGINE_LOCAL
        engine_fallback = True

    subtitles = parse_subtitle_document(subtitle_content, subtitle_format)
    if len(subtitles) > MAX_SUBTITLE_COUNT:
        raise ValueError("자막 대사가 너무 많습니다.")
    source_content = compose_clean_srt(subtitles)

    if source_language == target_language:
        return {
            "job_id": None,
            "status": "done",
            "detail": "공식 자막을 번역 없이 표시합니다",
            "error": None,
            "engine": None,
            "title": title,
            "source_language": source_language,
            "target_language": target_language,
            "total": len(subtitles),
            "translated": len(subtitles),
            "progress": 100,
            "revision": 1,
            "session_id": "",
            "passthrough": True,
            "usage": None,
            "content": source_content,
        }

    job_id = job_id_for(video_id, source_language, target_language, service)
    # 같은 작업의 원문 갱신과 엔진 전환은 취소·저장·재개까지 순서대로 처리합니다.
    async with _start_lock(job_id):
        source_sha256 = hashlib.sha256(source_content.encode("utf-8")).hexdigest()
        job = _JOBS.get(job_id)
        carried: dict[int, str] | None = None
        if job is not None and job.source_sha256 != source_sha256:
            await _cancel_task(job_id)
            carried = carry_over_translations(job.source, job.translations, subtitles)
            job = None

        if job is None:
            translations, saved = _restore_translations(job_id, source_sha256, subtitles)
            if carried is not None:
                translations = carried
            job = LiveTranslationJob(
                job_id=job_id,
                service=service,
                video_id=video_id,
                title=title or saved.get("title", ""),
                source_language=source_language,
                target_language=target_language,
                engine=engine,
                source=subtitles,
                source_sha256=source_sha256,
                context_hint=context_hint,
                translations=translations,
                usage={
                    key: int((saved.get("usage") or {}).get(key, 0))
                    for key in ("requests", "prompt_tokens", "output_tokens")
                },
                session_id=saved.get("session_id", ""),
                revision=len(translations),
            )
            if job.complete and saved.get("status") == "done":
                job.status = "done"
                job.detail = "이미 번역한 자막을 불러왔습니다"
            _JOBS[job_id] = job
            _evict_idle_jobs(keep_job_id=job_id)

        job.position_seconds = max(0.0, float(position_seconds or 0.0))
        if title:
            job.title = title
        context_changed = job.context_hint != context_hint
        job.context_hint = context_hint

        if job.complete:
            target_path = language_dir(target_language) / f"live_{job_id}.srt"
            if job.status != "done" or not target_path.exists():
                await asyncio.to_thread(_publish_local, job)
                job.revision += 1
                _set_status(job, "done", "이미 번역한 자막을 불러왔습니다")
            payload = _status_payload(job, include_source=job.service == "prime")
            if engine_fallback:
                payload["engine_fallback"] = True
            return payload

        _check_engine_available(engine)
        if _is_running(job_id) and (job.engine != engine or context_changed):
            await _cancel_task(job_id)
        job.engine = engine
        _start_task(job)
        payload = _status_payload(job, include_source=job.service == "prime")
        if engine_fallback:
            payload["engine_fallback"] = True
        return payload


def _evict_idle_jobs(*, keep_job_id: str) -> None:
    for job_id in list(_JOBS):
        if len(_JOBS) <= MAX_IDLE_JOBS_IN_MEMORY:
            return
        if job_id == keep_job_id or _is_running(job_id):
            continue
        _JOBS.pop(job_id, None)


def get_live_translation(
    job_id: str,
    *,
    position_seconds: float | None = None,
    since_revision: int | None = None,
) -> dict:
    job = _JOBS.get(job_id)
    if job is None:
        raise KeyError(job_id)
    if position_seconds is not None:
        job.position_seconds = max(0.0, float(position_seconds))
    return _status_payload(job, since_revision=since_revision)


async def stop_live_translations() -> None:
    tasks = [task for task in _TASKS.values() if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _TASKS.clear()
