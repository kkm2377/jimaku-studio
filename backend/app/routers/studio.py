"""Same-origin file jobs. One Uvicorn worker; serial inference protects local memory."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import uuid
from pathlib import Path
from typing import Literal

import aiofiles
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse

from ..config import settings
from ..services import engines, pipeline
from ..services.openai_client import OpenAIError
from ..services.translation.bilingual import parse_external_srt, safe_subtitle_stem
from ..utils.files import atomic_write_text

router = APIRouter(prefix="/api/studio")
logger = logging.getLogger(__name__)
_MEDIA = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm", ".wav", ".mp3",
          ".flac", ".ogg", ".m4a", ".aac", ".opus"}
_LOCK = asyncio.Lock()
_ACTIVE: set[str] = set()
Language = Literal["ko", "ja", "en"]


def _root():
    return settings.data_dir / "studio"


def _save(directory, job):
    atomic_write_text(directory / "job.json", json.dumps(job, ensure_ascii=False, indent=2))


def _load(job_id):
    if not re.fullmatch("[0-9a-f]{32}", job_id):
        raise HTTPException(404, "작업을 찾을 수 없습니다.")
    directory = _root() / job_id
    try:
        if directory.is_symlink() or (directory / "job.json").is_symlink():
            raise ValueError
        job = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        if (not isinstance(job, dict) or job["id"] != job_id
                or not re.fullmatch(r"input\.[a-z0-9]+", job["upload"])
                or job["source_lang"] not in ("ko", "ja", "en")
                or job["target_lang"] not in ("ko", "ja", "en")):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        raise HTTPException(404, "작업 기록을 찾을 수 없습니다.") from None
    if job["status"] in {"queued", "running"} and job_id not in _ACTIVE:
        job.update(status="error", error="서버가 중단되었습니다. 재시도로 이어서 진행하세요.")
    return directory, job


def _public(job):
    return {key: value for key, value in job.items() if key not in {"upload", "signature", "preset"}}


def _check_mode(expected_mode):
    if (expected_mode or "local") != settings.jimaku_mode:
        raise HTTPException(409, "실행 모드가 다릅니다. 새로고침 후 현재 엔진과 비용을 확인하세요.")


def _validate(job):
    capabilities = engines.status()
    if job["kind"] == "media":
        if not capabilities["stt"]["ready"]:
            raise HTTPException(409, capabilities["stt"]["reason"])
        if job["demucs"] and not capabilities["demucs_ready"]:
            raise HTTPException(409, "Demucs 패키지가 설치되지 않았습니다.")
        if job["vad"] and not capabilities["vad_ready"]:
            raise HTTPException(409, "Silero VAD 의존성이 설치되지 않았습니다.")
    if not capabilities["translation"]["ready"]:
        raise HTTPException(409, capabilities["translation"]["reason"])
    if job["review"]:
        if (job["source_lang"], job["target_lang"]) != ("ko", "ja"):
            raise HTTPException(422, "AI 교정은 한국어 → 일본어만 지원합니다.")
        if not capabilities["review"]["ready"]:
            raise HTTPException(409, capabilities["review"]["reason"])


def _error_message(exc, stage):
    if isinstance(exc, OpenAIError):
        return str(exc)
    if isinstance(exc.__cause__, OpenAIError):
        return str(exc.__cause__)
    if isinstance(exc, pipeline.SubtitleQualityError):
        return "자막 개수·타임라인 또는 번역 품질 검증에 실패했습니다. 원문과 설정을 확인하세요."
    if isinstance(exc, OSError):
        return "작업 파일을 읽거나 쓸 수 없습니다. 저장 공간과 권한을 확인하세요."
    return {
        2: "음성 인식에 실패했습니다. 오디오 트랙, 모델 또는 STT 인증을 확인하세요.",
        3: "번역에 실패했습니다. 번역 서버, 모델명, 인증 및 한도를 확인하세요.",
        4: "교정에 실패했습니다. 교정 모델과 인증을 확인하세요.",
    }.get(stage, "자막 파일을 만들지 못했습니다.")


async def _execute(directory, job):
    def progress(stage, percent, message):
        job.update(stage=stage, progress=percent, message=message)
        job["logs"] = (job["logs"] + [message])[-50:]
        _save(directory, job)
    try:
        async with _LOCK:
            job["status"] = "running"
            outputs = await pipeline.run_job(directory, job, progress)
            job.update(status="done", downloads={
                key: f"/api/studio/jobs/{job['id']}/download/{key}" for key in outputs
            })
            progress(5, 100, "완료")
            # Only the generated upload copy is disposable, never a client path.
            try:
                (directory / job["upload"]).unlink(missing_ok=True)
            except OSError:
                logger.warning("Temporary copy retained for job %s", job["id"])
    except Exception as exc:
        # Do not expose provider errors, machine paths, transcripts or credentials.
        logger.warning("Job %s failed in stage %s: %s", job["id"], job["stage"], type(exc).__name__)
        job.update(status="error", error=_error_message(exc, job["stage"]), downloads={})
        progress(job["stage"], job["progress"], job["error"])
    finally:
        _ACTIVE.discard(job["id"])


def _enqueue(directory, job, background):
    job.update(status="queued", progress=5, stage=1, message="대기 중", error="", downloads={})
    _save(directory, job)
    _ACTIVE.add(job["id"])
    background.add_task(_execute, directory, job)
    return {"id": job["id"]}


@router.get("")
def capabilities():
    return engines.status()


@router.get("/example-srt", response_class=PlainTextResponse)
def example_srt():
    path = Path(__file__).resolve().parents[3] / "examples" / "hello.ko.srt"
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "샘플 SRT 파일을 찾을 수 없습니다.")
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8")


@router.post("/jobs", status_code=202)
async def create_job(
    background: BackgroundTasks, file: UploadFile = File(...),
    kind: Literal["srt", "media"] = Form(...),
    expected_mode: str = Form("local"), source_lang: Language = Form("ko"),
    target_lang: Language = Form("ja"), preset: str = Form("", max_length=2000),
    review: bool = Form(False), demucs: bool = Form(False), vad: bool = Form(False),
):
    _check_mode(expected_mode)
    if source_lang == target_lang:
        raise HTTPException(422, "서로 다른 언어를 선택하세요.")
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(filename).suffix.lower()
    if suffix not in (_MEDIA if kind == "media" else {".srt"}):
        raise HTTPException(422, "이 작업에서 지원하지 않는 파일 형식입니다.")
    if kind == "srt" and (demucs or vad):
        raise HTTPException(422, "음성 옵션은 미디어 입력 전용입니다.")
    limit = 10 * 1024**2 if kind == "srt" else 20 * 1024**3
    if file.size and file.size > limit:
        raise HTTPException(413, "파일 크기 제한을 초과했습니다.")
    job = dict(id=uuid.uuid4().hex, mode=settings.jimaku_mode, filename=filename, kind=kind,
               upload="input" + suffix, source_lang=source_lang, target_lang=target_lang,
               preset=preset, review=review, demucs=demucs, vad=vad, logs=["파일 접수"],
               signature=engines.signature(media=kind == "media", review=review))
    await asyncio.to_thread(_validate, job)
    directory = _root() / job["id"]
    directory.mkdir(parents=True, mode=0o700)
    try:
        size = 0
        path = directory / job["upload"]
        async with aiofiles.open(path, "xb") as stream:
            while block := await file.read(1024**2):
                size += len(block)
                if size > limit:
                    raise HTTPException(413, "파일 크기 제한을 초과했습니다.")
                await stream.write(block)
        if not size:
            raise HTTPException(422, "빈 파일입니다.")
        if kind == "srt":
            try:
                await asyncio.to_thread(parse_external_srt, path.read_bytes())
            except (ValueError, OverflowError):
                raise HTTPException(422, "SRT 형식이나 문자 인코딩을 확인하세요.") from None
        return _enqueue(directory, job, background)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


@router.get("/jobs")
def recent_jobs():
    entries = []
    for path in _root().glob("*/job.json"):
        try:
            entries.append((path.stat().st_mtime_ns, path.parent.name))
        except OSError:
            continue
    jobs = []
    for _, job_id in sorted(entries, reverse=True)[:20]:
        try:
            jobs.append(_public(_load(job_id)[1]))
        except HTTPException:
            continue
    return {"jobs": jobs}


@router.get("/jobs/{job_id}")
def job_status(job_id: str):
    return _public(_load(job_id)[1])


@router.post("/jobs/{job_id}/retry", status_code=202)
async def retry_job(job_id: str, background: BackgroundTasks, expected_mode: str = Form("local")):
    _check_mode(expected_mode)
    directory, job = _load(job_id)
    if job["status"] != "error" or job_id in _ACTIVE:
        raise HTTPException(409, "중단되거나 실패한 작업만 재시도할 수 있습니다.")
    if job["signature"] != engines.signature(media=job["kind"] == "media", review=job["review"]):
        raise HTTPException(409, "사용 중인 엔진이 바뀌었습니다. 새 작업으로 시작하세요.")
    await asyncio.to_thread(_validate, job)
    if job_id in _ACTIVE or _load(job_id)[1]["status"] != "error":
        raise HTTPException(409, "이미 재시도 중이거나 완료된 작업입니다.")
    return _enqueue(directory, job, background)


@router.get("/jobs/{job_id}/download/{track}")
def download(job_id: str, track: str):
    directory, job = _load(job_id)
    outputs = pipeline.tracks(directory, job)
    if job["status"] != "done" or track not in outputs:
        raise HTTPException(404, "다운로드할 자막이 없습니다.")
    path = outputs[track]
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "결과 파일을 찾을 수 없습니다.")
    filename = f"{safe_subtitle_stem(job['filename'])}.{track}.srt"
    return FileResponse(path, media_type="application/x-subrip", filename=filename)
