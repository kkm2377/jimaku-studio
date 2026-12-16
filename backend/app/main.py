"""FastAPI 애플리케이션 엔트리포인트"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import TextIO
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .routers import gcp, live_translation, recording, subtitles, video
from fastapi.responses import HTMLResponse, JSONResponse
from pathlib import Path
from .services.review.factory import get_review_engine_label
from .services.watcher import watcher_service

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

_instance_lock_handle: TextIO | None = None


def _acquire_server_instance_lock() -> None:
    """포트 바인딩 전에 두 번째 앱 인스턴스의 startup 부작용을 차단합니다."""
    global _instance_lock_handle
    lock_path = settings.data_dir / "runtime" / "server.instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise RuntimeError("Jimaku backend instance is already running") from exc

    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    _instance_lock_handle = handle


def _release_server_instance_lock() -> None:
    global _instance_lock_handle
    if _instance_lock_handle is None:
        return
    try:
        fcntl.flock(_instance_lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        _instance_lock_handle.close()
        _instance_lock_handle = None

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """부분 초기화 실패와 종료 오류가 있어도 이 인스턴스의 잠금을 해제합니다."""
    # 획득에 실패한 두 번째 인스턴스는 실행 중인 서비스에 손대지 않습니다.
    _acquire_server_instance_lock()
    try:
        await startup_event()
        yield
    finally:
        try:
            await shutdown_event()
        finally:
            _release_server_instance_lock()


# FastAPI 앱 생성
app = FastAPI(
    title="Jimaku Subtitle Pipeline",
    description="실시간 브라우저 오디오 캡처 + Whisper STT + TranslateGemma/Cloud Translation 번역 + OpenCode Go/Gemma 교정 파이프라인",
    version="2.1.0",
    lifespan=lifespan,
)

# CORS 설정 (Chrome Extension에서의 요청 허용)
SUBTITLE_EXPOSE_HEADERS = [
    "X-Subtitle-Title",
    "X-Subtitle-Title-Encoded",
    "X-Subtitle-Session-Id",
    "X-Subtitle-Filename",
    "X-Subtitle-Sync-Offset",
    "X-Subtitle-Created-At",
    "X-Subtitle-Updated-At",
    "X-Subtitle-Artifact-Mtime",
]
# 일반 웹사이트가 사용자의 브라우저를 통해 로컬 서버 응답을 읽거나 상태를 바꾸지 못하도록
# 교차 출처 허용은 확장 프로그램으로 한정합니다. /video 대시보드는 같은 출처라 CORS가 필요 없습니다.
TRUSTED_EXTENSION_ORIGIN_PATTERN = r"^chrome-extension://[a-p]{32}$"
_TRUSTED_EXTENSION_ORIGIN_RE = re.compile(TRUSTED_EXTENSION_ORIGIN_PATTERN)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=TRUSTED_EXTENSION_ORIGIN_PATTERN,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=SUBTITLE_EXPOSE_HEADERS,
)

_MUTATING_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_known_local_host(host: str | None) -> bool:
    if not host:
        return False
    if host.casefold() in {"localhost", "jimaku.local"}:
        return True
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return True
    except ValueError:
        return False


def _is_trusted_write_origin(request: Request) -> bool:
    """브라우저가 붙인 Origin이 확장 프로그램이나 같은 서버 페이지일 때만 쓰기를 허용합니다."""
    origin = request.headers.get("origin")
    if origin is None:
        # curl·운영 스크립트처럼 브라우저가 아닌 클라이언트는 Origin을 보내지 않습니다.
        return True
    if _TRUSTED_EXTENSION_ORIGIN_RE.match(origin):
        return True
    host = request.headers.get("host")
    try:
        parsed_origin = urlsplit(origin)
    except ValueError:
        return False
    return (
        bool(host)
        and parsed_origin.scheme == request.url.scheme
        and parsed_origin.netloc.casefold() == host.casefold()
        and _is_known_local_host(parsed_origin.hostname)
    )


def _is_loopback_client(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return host.casefold() == "localhost"


def _is_local_client(host: str | None) -> bool:
    """이 기기에서 온 요청인지 판단합니다.

    loopback 은 물론이고, 서버 자신의 LAN IP 에서 온 요청도 로컬로 봅니다.
    같은 기기의 확장 프로그램이 jimaku.local(mDNS 이름)로 붙으면 출발지 IP 가
    본체의 LAN IP 가 되는데, 이때 쓰기가 막히면 안 되기 때문입니다. TCP 연결이
    맺어진 이상 출발지 IP 를 속일 수 없으므로, 출발지가 본체 주소이면 본체에서
    온 요청입니다. 광고 IP 는 DHCP 변경을 따라가므로(services.discovery)
    고정값으로 두지 않습니다.
    """
    if _is_loopback_client(host):
        return True
    if not host:
        return False
    try:
        from .services.discovery import advertised_ip
    except ImportError:
        return False
    advertised = advertised_ip()
    return bool(advertised) and host.split("%", 1)[0].casefold() == advertised.casefold()


# 서버 파일 시스템을 뒤지므로 조회라도 로컬 접속에만 허용하는 경로입니다.
_LOCAL_ONLY_READ_PATHS = frozenset({"/api/video/locate"})
# 멀티파트 본문 오버헤드 여유. 본문을 받기 전에 Content-Length 로 먼저 거절합니다.
_UPLOAD_OVERHEAD_BYTES = 1024 * 1024


@app.middleware("http")
async def restrict_remote_writes(request: Request, call_next):
    """LAN 기기에는 자막 조회만 허용하고 상태 변경은 서버 로컬로 제한합니다."""
    client_host = request.client.host if request.client else None
    is_mutating = request.method.upper() in _MUTATING_HTTP_METHODS
    if (
        request.url.path in _LOCAL_ONLY_READ_PATHS
        and not settings.allow_remote_writes
        and not _is_local_client(client_host)
    ):
        return JSONResponse(
            status_code=403,
            content={"detail": "영상 위치 탐색은 Jimaku 서버가 실행 중인 기기에서만 가능합니다."},
        )
    if is_mutating and not _is_trusted_write_origin(request):
        return JSONResponse(
            status_code=403,
            content={"detail": "허용되지 않은 웹페이지에서 보낸 변경 요청입니다."},
        )
    if (
        is_mutating
        and not settings.allow_remote_writes
        and not _is_local_client(client_host)
    ):
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "원격 디바이스는 자막 조회만 사용할 수 있습니다. "
                    "녹음·업로드·설정 변경·재처리는 Jimaku 서버가 실행 중인 기기에서만 가능합니다."
                )
            },
        )
    if is_mutating and request.url.path == "/api/video/upload":
        try:
            declared_length = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared_length = 0
        if declared_length > video._VIDEO_UPLOAD_MAX_BYTES + _UPLOAD_OVERHEAD_BYTES:
            return JSONResponse(
                status_code=413,
                content={"detail": "비디오 파일이 너무 큽니다. 로컬 경로로 자막을 만들어 주세요."},
            )
    return await call_next(request)

# 라우터 등록
app.include_router(recording.router)
app.include_router(subtitles.router)
app.include_router(video.router)
app.include_router(live_translation.router)
app.include_router(gcp.router)


async def startup_event():
    """서버 시작 시 초기화"""
    global _gdrive_sync_task, _maintenance_task, _stalled_task
    # 디렉토리 생성
    settings.ensure_dirs()
    from .utils.srt_metadata import migrate_legacy_srt_metadata
    migrated_srt_files = migrate_legacy_srt_metadata(settings.data_dir / "subtitles")
    if migrated_srt_files:
        logger.info(
            "레거시 SRT 첫 줄 메타데이터 %d개를 sidecar로 이전했습니다.",
            migrated_srt_files,
        )

    # AI 비활성 장비에서는 모델을 부를 수 있는 폴더 감시도 시작하지 않습니다.
    if settings.generation_enabled:
        loop = asyncio.get_event_loop()
        watcher_service.start(loop)

    # Bonjour 로 서버 이름을 광고합니다. DHCP 로 IP 가 바뀌어도
    # http://jimaku.local:8000 은 그대로이므로 다른 기기에서 접속 주소를
    # 다시 입력할 필요가 없습니다. 광고 실패는 서버 기동을 막지 않습니다.
    from .services.discovery import publish_async as _publish_discovery

    try:
        await _publish_discovery()
    except Exception as _discovery_error:
        logger.info(f"Bonjour 광고 생략: {_discovery_error}")

    logger.info("=" * 60)
    logger.info("Jimaku 서버 시작")
    logger.info("클라우드 전용 모드: %s", settings.cloud_only)
    logger.info("자막 생성: %s", "사용" if settings.generation_enabled else "조회 전용")
    logger.info(
        f"  AI 모델 자동 다운로드: "
        f"{'허용' if settings.ai_model_downloads_enabled else '차단'}"
    )
    logger.info(f"  STT 엔진: {settings.stt_engine}")
    logger.info(f"  번역 엔진: {settings.translation_engine}")
    logger.info(f"  오디오 청크 크기: {settings.audio_chunk_minutes}분")
    logger.info(f"  STT 워커 수: {settings.stt_max_workers}")
    logger.info(f"  번역 배치 크기: {settings.translation_batch_size}")
    logger.info(f"  VAD: {'ON' if settings.vad_enabled else 'OFF'}")
    logger.info(f"  Demucs: {'ON' if settings.demucs_enabled else 'OFF'}")
    logger.info(f"  누락 대사 자동 복구: {'ON' if settings.stt_gap_rescue_enabled else 'OFF'}")
    logger.info(f"  AI 교정: {'ON' if settings.review_enabled else 'OFF'}")
    if settings.review_enabled:
        logger.info(f"  AI 교정 엔진: {get_review_engine_label()}")
    logger.info(f"  녹음 폴더: {settings.recordings_dir}")
    logger.info(f"  자막 폴더: {settings.data_dir / 'subtitles'}")
    if settings.gdrive_enabled and settings.gdrive_folder_id:
        logger.info(f"  Google Drive: ON (folder={settings.gdrive_folder_id[:12]}...)")
    elif settings.gdrive_enabled:
        logger.info("  Google Drive: ON (폴더 미설정 — 익스텐션에서 연결 필요)")
    else:
        logger.info("  Google Drive: OFF")
    if settings.gdrive_audio_folder_id:
        logger.info("  전용 오디오 Drive: ON (folder=%s...)", settings.gdrive_audio_folder_id[:12])
    logger.info("=" * 60)

    # AI 전용 장비에서만 중단된 파이프라인을 자동 복구합니다.
    # 복구는 보조 단계라서, 실패해도 서버가 뜨는 것을 막지 않습니다.
    if settings.generation_enabled:
        from .services.pipeline import recover_interrupted_pipelines
        from .services.subtitle_conversion_jobs import recover_subtitle_conversion_jobs
        try:
            await recover_interrupted_pipelines()
        except Exception:
            logger.exception("중단된 파이프라인 자동 복구에 실패했습니다. 서버는 계속 시작합니다.")
        try:
            recovered_conversions = recover_subtitle_conversion_jobs()
            if recovered_conversions:
                logger.info("중단된 외부 SRT 변환 %d개를 다시 시작합니다.", recovered_conversions)
        except Exception:
            logger.exception("중단된 외부 SRT 변환 복구에 실패했습니다. 서버는 계속 시작합니다.")
    else:
        logger.info("AI 비활성 모드: 자막 생성·복구·모델 로딩을 건너뜁니다.")

    # Google Drive 누락 자막 동기화 (시작 시 + 5분 주기)
    _gdrive_sync_task = asyncio.create_task(_gdrive_sync_loop())
    _maintenance_task = asyncio.create_task(_maintenance_loop())
    _stalled_task = asyncio.create_task(_stalled_recording_loop())


# Google Drive 주기적 동기화 태스크
_gdrive_sync_task: asyncio.Task | None = None
_maintenance_task: asyncio.Task | None = None
_stalled_task: asyncio.Task | None = None


async def _stalled_recording_loop():
    """오래 소식이 없는 녹음을 미완성으로 보관합니다. 서버 시작 직후에는 한 주기 기다립니다."""
    from .routers.recording import recover_stalled_recordings

    while True:
        await asyncio.sleep(60)
        try:
            await recover_stalled_recordings()
        except Exception as exc:
            logger.warning("끊긴 녹음 점검 실패: %s", exc)


async def _maintenance_loop():
    """저장소 용량을 주기적으로 기록하고, 설정된 보존 정책을 적용합니다."""
    while True:
        try:
            from .services.maintenance import run_storage_maintenance
            await asyncio.get_event_loop().run_in_executor(None, run_storage_maintenance)
        except Exception as exc:
            logger.warning("저장소 점검 실패: %s", exc)
        await asyncio.sleep(max(settings.maintenance_interval_hours, 1) * 3600)

async def _gdrive_sync_loop():
    """서버 시작 시 1회 + 이후 5분마다 로컬↔Google Drive 누락 자막 동기화"""
    # 시작 직후 약간 대기 (파이프라인 복구가 먼저 진행되도록)
    await asyncio.sleep(10)

    while True:
        if (settings.gdrive_enabled and settings.gdrive_folder_id) or settings.gdrive_audio_folder_id:
            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, _run_gdrive_sync)
            except Exception as e:
                logger.warning(f"[GDrive Sync] 동기화 오류: {e}")
        await asyncio.sleep(300)  # 5분 대기


def _run_gdrive_sync():
    """누락 자막을 동기화하고 만료된 Drive 오디오를 정리합니다."""
    from .services.cloud_storage import sync_missing_subtitles, trash_expired_audio, trash_expired_audio_in_audio_drive
    from .routers.recording import snapshot_sessions

    try:
        trash_expired_audio_in_audio_drive()
    except Exception:
        logger.exception("[GDrive] 전용 오디오 Drive의 오래된 WAV 정리 실패")

    if not settings.gdrive_enabled or not settings.gdrive_folder_id:
        return
    folders = {settings.gdrive_folder_id}
    folders.update(
        info.get("gdrive_target_folder") for info in snapshot_sessions().values()
        if info.get("gdrive_target_folder")
    )
    try:
        trash_expired_audio(folders)
    except Exception:
        logger.exception("[GDrive] 오래된 WAV 정리 실패")
    sync_missing_subtitles()


async def shutdown_event():
    """서버 종료 시 정리"""
    global _gdrive_sync_task, _maintenance_task, _stalled_task
    from .services.live_translation import stop_live_translations
    from .services.subtitle_conversion_jobs import stop_subtitle_conversion_jobs

    from .services.discovery import unpublish as _unpublish_discovery
    from .routers.recording import flush_sessions

    # 정리 하나가 실패해도 나머지 작업과 세션 저장을 끝냅니다.
    for label, cleanup in (
        ("Bonjour", lambda: asyncio.to_thread(_unpublish_discovery)),
        ("폴더 감시", lambda: asyncio.to_thread(watcher_service.stop)),
        ("외부 SRT 변환", stop_subtitle_conversion_jobs),
        ("실시간 번역", stop_live_translations),
        ("세션 저장", lambda: asyncio.to_thread(flush_sessions)),
    ):
        try:
            await cleanup()
        except Exception as exc:
            logger.warning("종료 시 %s 정리 실패: %s", label, exc)

    tasks = [task for task in (_gdrive_sync_task, _maintenance_task, _stalled_task) if task is not None]
    _gdrive_sync_task = _maintenance_task = _stalled_task = None
    for task in tasks:
        if not task.done():
            task.cancel()
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, Exception):
            logger.warning("종료 시 주기 작업 정리 실패: %s", result)
    logger.info("Jimaku 서버 종료")


@app.get("/")
async def root():
    return {
        "name": "Jimaku - 자막 생성 시스템",
        "version": app.version,
        "status": "running",
    }


@app.get("/video", response_class=HTMLResponse)
async def get_video_dashboard():
    """비디오 자막 생성 웹 대시보드 화면을 반환합니다."""
    import aiofiles
    template_path = Path(__file__).parent / "templates" / "video_dashboard.html"
    if not template_path.exists():
        return HTMLResponse(
            content="<h1>비디오 대시보드 템플릿 파일을 찾을 수 없습니다.</h1>",
            status_code=404
        )
    async with aiofiles.open(template_path, mode="r", encoding="utf-8") as f:
        content = await f.read()
    return HTMLResponse(content=content)


@app.get("/health")
async def health_check():
    """프로세스 생존 확인. 모델 준비 여부는 /ready에서 확인합니다."""
    return {
        "service": "jimaku",
        "status": "healthy",
        "ready": None,
        "ollama": "not_checked",
    }


async def _readiness_payload() -> dict:
    import httpx

    if not settings.ai_enabled:
        return {
            "ready": True,
            "ai_enabled": False,
            "ai_model_downloads_enabled": False,
            "ollama_reachable": False,
            "required_models": [],
            "missing_models": [],
        }

    required_models: list[str] = []
    if settings.translation_engine == "ollama":
        required_models.append(settings.ollama_translation_model)
    if settings.review_enabled and settings.review_engine == "ollama":
        required_models.append(settings.ollama_review_model)

    # Ollama가 필요하지 않은 구성은 API 서버가 뜨면 준비 완료입니다.
    if not required_models:
        return {
            "ready": True,
            "ai_enabled": True,
            "ai_model_downloads_enabled": settings.ai_model_downloads_enabled,
            "ollama_reachable": True,
            "required_models": [],
            "missing_models": [],
        }

    available_models: set[str] = set()
    reachable = False
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get(f"{settings.ollama_base_url.rstrip('/')}/api/tags")
            if response.status_code == 200:
                reachable = True
                for item in response.json().get("models", []):
                    for key in ("name", "model"):
                        value = item.get(key)
                        if value:
                            available_models.add(str(value))
    except Exception as exc:
        logger.debug("Ollama readiness 확인 실패: %s", exc)

    missing_models = [model for model in required_models if model not in available_models]
    return {
        "ready": reachable and not missing_models,
        "ai_enabled": True,
        "ai_model_downloads_enabled": settings.ai_model_downloads_enabled,
        "ollama_reachable": reachable,
        "required_models": list(dict.fromkeys(required_models)),
        "missing_models": list(dict.fromkeys(missing_models)),
    }


@app.get("/ready")
async def readiness_check():
    """번역/교정에 필요한 로컬 모델까지 실제 사용 가능한지 확인합니다."""
    payload = await _readiness_payload()
    if settings.cloud_only:
        payload.update(status="ready_cloud", cloud_speech_enabled=settings.allow_gcp_free_trial_speech)
    elif not payload["ai_enabled"]:
        payload["status"] = "ready_no_ai"
    else:
        payload["status"] = "ready" if payload["ready"] else "not_ready"
    return JSONResponse(payload, status_code=200 if payload["ready"] else 503)
