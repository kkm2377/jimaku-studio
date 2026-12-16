"""Persistent background jobs for external Korean SRT conversion."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import srt

from ..config import require_generation_enabled, settings
from ..utils.files import atomic_write_text
from .pipeline_runtime import pipeline_process_lock, wait_for_pipeline_resources
from .pipeline_stages.translation_stage import (
    create_translation_engine,
    create_translation_fallback_engine,
)
from .translation.base import translate_text_batch_with_recovery
from .translation.bilingual import (
    compose_clean_srt,
    parse_external_srt,
    safe_subtitle_stem,
    wrap_japanese,
)

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_SUBTITLE_COUNT = 20_000
TRANSLATION_BATCH_SIZE = 24
_ACTIVE_TASKS: dict[str, asyncio.Task] = {}
_RESUMABLE_STATUSES = {"queued", "waiting", "running"}
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _jobs_root() -> Path:
    return settings.data_dir / "runtime" / "subtitle_conversions"


def _job_dir(job_id: str) -> Path:
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("올바르지 않은 변환 작업 ID입니다.")
    return _jobs_root() / job_id


def _status_path(job_id: str) -> Path:
    return _job_dir(job_id) / "status.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_status(job_id: str) -> dict:
    path = _status_path(job_id)
    if not path.exists():
        raise FileNotFoundError(job_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"변환 작업 상태를 읽을 수 없습니다: {job_id}") from exc
    if not isinstance(payload, dict) or payload.get("job_id") != job_id:
        raise RuntimeError(f"변환 작업 상태가 손상되었습니다: {job_id}")
    return payload


def _write_status(job_id: str, **updates) -> dict:
    path = _status_path(job_id)
    current = _read_status(job_id) if path.exists() else {"job_id": job_id}
    current.update(updates)
    current["updated_at"] = _utc_now()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(current, ensure_ascii=False, indent=2))
    return current


def _engine_config() -> dict:
    return {
        "translation_engine": settings.translation_engine,
        "review_engine": settings.review_engine,
        "ollama_base_url": settings.ollama_base_url,
        "ollama_translation_model": settings.ollama_translation_model,
        "ollama_review_model": settings.ollama_review_model,
        "ollama_timeout_seconds": settings.ollama_timeout_seconds,
    }


async def _close_engine(engine) -> None:
    close = getattr(engine, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        logger.warning("[SRT Convert] 번역 클라이언트 정리 실패: %s", exc)


def _publish_outputs(stem: str, ko_content: str, ja_content: str, dual_content: str) -> bool:
    """공용 폴더에는 동명 파일이 없을 때만 새 자막 세트를 공개합니다."""
    targets = (
        (settings.subtitles_ja_dir / f"{stem}.srt", ja_content),
        (settings.data_dir / "subtitles" / "dual" / f"{stem}.srt", dual_content),
        (settings.subtitles_ko_dir / f"{stem}.srt", ko_content),
    )
    # 한 언어라도 겹치면 기존 세트를 그대로 두고 작업별 결과만 제공합니다.
    if any(path.exists() or path.is_symlink() for path, _ in targets):
        return False
    with ExitStack() as stack:
        staged = []
        for path, content in targets:
            path.parent.mkdir(parents=True, exist_ok=True)
            file = stack.enter_context(
                tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent)
            )
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            staged.append((file.name, path))
        for temporary, path in staged:
            try:
                # 사전 검사 후 다른 작업이 먼저 만든 파일도 덮어쓰지 않습니다.
                os.link(temporary, path)
            except FileExistsError:
                return False
    return True


def _load_partial_translation(
    job_dir: Path,
    ko_subtitles: list[srt.Subtitle],
) -> list[srt.Subtitle]:
    partial_path = job_dir / "ja.partial.srt"
    if not partial_path.exists():
        return []
    try:
        partial = list(srt.parse(partial_path.read_text(encoding="utf-8"), ignore_errors=False))
        if len(partial) > len(ko_subtitles):
            raise ValueError("부분 번역이 원본보다 깁니다.")
        for source, translated in zip(ko_subtitles, partial):
            if (
                source.index != translated.index
                or source.start != translated.start
                or source.end != translated.end
            ):
                raise ValueError(f"부분 번역 타임라인 불일치: index={source.index}")
        return partial
    except Exception as exc:
        logger.warning("[SRT Convert] 손상된 부분 번역을 무시합니다: %s", exc)
        return []


async def _run_conversion_job(job_id: str) -> None:
    # 두 서버가 같은 저장소에서 재개해도 엔진 생성·체크포인트 조회는 한 번만 합니다.
    # 전역 파이프라인 락만으로는 나중에 기다리던 작업의 재번역을 막지 못합니다.
    with (_job_dir(job_id) / "conversion.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        status = _read_status(job_id)
        if status.get("status") in _RESUMABLE_STATUSES:
            await _run_claimed_conversion(job_id, status)


async def _run_claimed_conversion(job_id: str, status: dict) -> None:
    job_dir = _job_dir(job_id)
    engine = None
    fallback_engine = None
    try:
        require_generation_enabled()
        source_content = (job_dir / "source.srt").read_text(encoding="utf-8")
        ko_subtitles = list(srt.parse(source_content, ignore_errors=False))
        if not ko_subtitles:
            raise ValueError("정규화된 한국어 자막이 비어 있습니다.")

        from .glossary import parse_glossary

        context_hint = str(status.get("context_hint") or "")
        glossary = parse_glossary(context_hint) if context_hint else None
        config = _engine_config()
        if glossary:
            engine = create_translation_engine("ko", "ja", config=config, glossary=glossary)
            fallback_engine = create_translation_fallback_engine(
                "ko", "ja", config, glossary=glossary
            )
        else:
            engine = create_translation_engine("ko", "ja", config=config)
            fallback_engine = create_translation_fallback_engine("ko", "ja", config)
        originals = [subtitle.content for subtitle in ko_subtitles]
        ja_subtitles = _load_partial_translation(job_dir, ko_subtitles)
        total = len(ko_subtitles)
        resumed_count = len(ja_subtitles)
        if any(not cue.content.strip() for cue in ja_subtitles):
            raise ValueError("부분 번역에 빈 자막이 있어 자동 재개를 중지했습니다.")

        _write_status(
            job_id,
            status="waiting",
            detail="다른 자막 작업의 완료를 기다리는 중",
            completed_lines=resumed_count,
            progress=round(resumed_count / total * 90),
        )
        async with pipeline_process_lock(f"external-srt-{job_id}"):
            _write_status(job_id, status="waiting", detail="번역 실행 메모리 확보 대기 중")
            await wait_for_pipeline_resources(job_id, stage="외부 SRT 일본어 번역")
            _write_status(
                job_id,
                status="running",
                detail=f"일본어 번역 중 ({resumed_count}/{total})",
            )
            for index in range(resumed_count, total, TRANSLATION_BATCH_SIZE):
                batch = ko_subtitles[index : index + TRANSLATION_BATCH_SIZE]
                batch_texts = [subtitle.content for subtitle in batch]
                translated = await translate_text_batch_with_recovery(
                    engine,
                    batch_texts,
                    fallback_engine=fallback_engine,
                    all_originals=originals,
                    global_offset=index,
                )
                # zip과 SRT 정규화가 누락을 숨기기 전에 검사합니다.
                if len(translated) != len(batch):
                    raise ValueError(
                        f"번역 자막 수 불일치: 원본 {len(batch)}개, 번역 {len(translated)}개"
                    )
                for source, translated_text in zip(batch, translated):
                    content = wrap_japanese(
                        translated_text,
                        max_fullwidth_chars=int(status["max_chars_per_line"]),
                    )
                    if not content:
                        raise ValueError(f"{source.index}번 자막의 번역이 비어 있습니다.")
                    ja_subtitles.append(srt.Subtitle(
                        index=source.index,
                        start=source.start,
                        end=source.end,
                        content=content,
                    ))
                completed = len(ja_subtitles)
                atomic_write_text(job_dir / "ja.partial.srt", compose_clean_srt(ja_subtitles))
                _write_status(
                    job_id,
                    status="running",
                    detail=f"일본어 번역 중 ({completed}/{total})",
                    completed_lines=completed,
                    progress=min(90, round(completed / total * 90)),
                )

            if (
                settings.review_enabled
                and settings.review_engine == "opencode_go"
                and settings.opencode_go_api_key.strip()
            ):
                _write_status(
                    job_id,
                    status="running",
                    detail=f"OpenCode Go ({settings.opencode_go_review_model}) 일본어 자막 교정 중...",
                    progress=94,
                )
                raw_ja_path = job_dir / "ja.raw.srt"
                reviewed_ja_path = job_dir / "ja.reviewed.srt"
                atomic_write_text(raw_ja_path, compose_clean_srt(ja_subtitles))
                review_engine = None
                try:
                    from .review.factory import create_review_engine

                    review_engine = create_review_engine(config, stage="ja_review")
                    await review_engine.review_srt_file(
                        ko_srt_path=job_dir / "source.srt",
                        ja_srt_path=raw_ja_path,
                        output_path=reviewed_ja_path,
                        context_hint=context_hint,
                        batch_size=int(settings.review_batch_size),
                    )
                    reviewed_subs = list(
                        srt.parse(reviewed_ja_path.read_text(encoding="utf-8-sig"), ignore_errors=False)
                    )
                    if len(reviewed_subs) == len(ko_subtitles):
                        max_chars = int(status["max_chars_per_line"])
                        ja_subtitles = [
                            srt.Subtitle(
                                index=ko.index,
                                start=ko.start,
                                end=ko.end,
                                content=wrap_japanese(
                                    (rev.content or "").strip() or orig_ja.content,
                                    max_fullwidth_chars=max_chars,
                                ) or orig_ja.content,
                            )
                            for ko, orig_ja, rev in zip(ko_subtitles, ja_subtitles, reviewed_subs)
                        ]
                except Exception as review_exc:
                    logger.warning(
                        "[SRT Convert %s] OpenCode Go 교정 실패, 번역본 유지 후 건너뜀: %s",
                        job_id,
                        review_exc,
                    )
                finally:
                    await _close_engine(review_engine)
                    raw_ja_path.unlink(missing_ok=True)
                    reviewed_ja_path.unlink(missing_ok=True)

            dual_subtitles = [
                srt.Subtitle(
                    index=ko.index,
                    start=ko.start,
                    end=ko.end,
                    content=f"{ko.content.strip()}\n{ja.content.strip()}",
                )
                for ko, ja in zip(ko_subtitles, ja_subtitles)
            ]
            ko_content = compose_clean_srt(ko_subtitles)
            ja_content = compose_clean_srt(ja_subtitles)
            dual_content = compose_clean_srt(dual_subtitles)

            atomic_write_text(job_dir / "ko.srt", ko_content)
            atomic_write_text(job_dir / "ja.srt", ja_content)
            atomic_write_text(job_dir / "dual.srt", dual_content)
            # 이미 확장자를 뺀 파일명을 다시 자르면 회차 번호까지 사라집니다.
            stem = safe_subtitle_stem(
                status.get("original_filename") or f"{status.get('filename') or 'subtitle'}.srt"
            )
            detail = "한국어·일본어 동시 자막 변환 완료"
            try:
                if not _publish_outputs(stem, ko_content, ja_content, dual_content):
                    detail = "변환 완료. 기존 동명 파일은 그대로 두었습니다. 작업 결과를 별도로 다운로드하세요."
            except OSError as exc:
                # 작업별 결과는 이미 저장했습니다. 공용 저장 실패로 재번역하지 않습니다.
                logger.warning("[SRT Convert %s] 공용 폴더 저장 실패: %s", job_id, exc)
                detail = "변환 완료. 공용 폴더에 모두 저장하지 못했습니다. 작업 결과를 별도로 다운로드하세요."
            (job_dir / "ja.partial.srt").unlink(missing_ok=True)

        _write_status(
            job_id,
            status="done",
            detail=detail,
            completed_lines=total,
            progress=100,
            error=None,
        )
    except asyncio.CancelledError:
        _write_status(
            job_id,
            status="queued",
            detail="서버 재시작 후 자동 재개 대기 중",
        )
        raise
    except Exception as exc:
        logger.exception("[SRT Convert] 작업 실패: %s", job_id)
        _write_status(job_id, status="error", detail="자막 변환 실패", error=str(exc))
    finally:
        await _close_engine(engine)
        if fallback_engine is not engine:
            await _close_engine(fallback_engine)


def _start_job(job_id: str) -> None:
    existing = _ACTIVE_TASKS.get(job_id)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_run_conversion_job(job_id))
    _ACTIVE_TASKS[job_id] = task

    def _discard(_task: asyncio.Task) -> None:
        if not _task.cancelled() and _task.exception() is not None:
            logger.error("[SRT Convert] 작업 실행 실패: %s", job_id, exc_info=_task.exception())
        if _ACTIVE_TASKS.get(job_id) is _task:
            _ACTIVE_TASKS.pop(job_id, None)

    task.add_done_callback(_discard)


def create_conversion_job(
    raw_bytes: bytes,
    filename: str | None,
    max_chars_per_line: int,
) -> dict:
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise OverflowError("SRT 파일은 8MB 이하여야 합니다.")
    subtitles = parse_external_srt(raw_bytes)
    if len(subtitles) > MAX_SUBTITLE_COUNT:
        raise OverflowError("SRT 자막은 20,000개 대사 이하여야 합니다.")
    require_generation_enabled()

    job_id = uuid.uuid4().hex
    stem = safe_subtitle_stem(filename)
    job_dir = _job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=False)
    atomic_write_text(job_dir / "source.srt", compose_clean_srt(subtitles))
    status = _write_status(
        job_id,
        status="queued",
        filename=stem,
        original_filename=filename or "subtitle.srt",
        max_chars_per_line=max_chars_per_line,
        total_lines=len(subtitles),
        completed_lines=0,
        progress=0,
        detail="변환 작업 대기 중",
        error=None,
        created_at=_utc_now(),
    )
    _start_job(job_id)
    return status


def get_conversion_job(job_id: str, *, include_result: bool = True) -> dict:
    status = _read_status(job_id)
    if include_result and status.get("status") == "done":
        job_dir = _job_dir(job_id)
        try:
            status.update({
                "ko_content": (job_dir / "ko.srt").read_text(encoding="utf-8"),
                "ja_content": (job_dir / "ja.srt").read_text(encoding="utf-8"),
                "dual_content": (job_dir / "dual.srt").read_text(encoding="utf-8"),
            })
        except (OSError, UnicodeError) as exc:
            raise RuntimeError("완료된 변환 결과를 읽을 수 없습니다.") from exc
    return status


def recover_subtitle_conversion_jobs() -> int:
    if not settings.generation_enabled:
        return 0
    recovered = 0
    root = _jobs_root()
    if not root.exists():
        return 0
    for status_path in root.glob("*/status.json"):
        try:
            job_id = status_path.parent.name
            active = _ACTIVE_TASKS.get(job_id)
            if active is not None and not active.done():
                continue
            # 폴더명과 상태 파일의 ID를 함께 검증하고, 점유 전에는 상태를 쓰지 않습니다.
            status = _read_status(job_id)
            if (
                status.get("status") in _RESUMABLE_STATUSES
                and (status_path.parent / "source.srt").is_file()
            ):
                _start_job(job_id)
                recovered += 1
        except Exception as exc:
            logger.warning("[SRT Convert] 중단 작업 복구 건너뜀: %s", exc)
    return recovered


async def stop_subtitle_conversion_jobs() -> None:
    tasks = [task for task in _ACTIVE_TASKS.values() if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _ACTIVE_TASKS.clear()


def cleanup_finished_conversion_jobs(retention_days: int) -> int:
    """Remove old terminal job payloads after their published subtitles are safe."""
    if retention_days <= 0 or not _jobs_root().exists():
        return 0
    cutoff = time.time() - retention_days * 86400
    deleted = 0
    for status_path in _jobs_root().glob("*/status.json"):
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
            job_id = status.get("job_id")
            if status.get("status") not in {"done", "error"}:
                continue
            if isinstance(job_id, str) and job_id in _ACTIVE_TASKS:
                continue
            if status_path.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(status_path.parent)
            deleted += 1
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            logger.warning("[SRT Convert] 만료 작업 정리 실패: %s", exc)
    return deleted
