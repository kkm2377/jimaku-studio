"""Google Drive 자막 동기화 서비스

파이프라인 완료 후 SRT 파일 + 메타데이터를 Google Drive에 업로드합니다.
다른 디바이스에서 Chrome Extension이 공개 공유 링크로 직접 자막을 읽어갈 수 있도록 합니다.

인증: OAuth 2.0 (최초 1회 브라우저 로그인, 이후 자동 갱신)

폴더 구조 (Google Drive):
  <공유 폴더>/
  ├── metadata.json
  └── subtitles/
      ├── ja/
      │   └── {session_id}.srt
      └── ko/
          └── {session_id}.srt
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Optional

from ..config import settings
from ..utils.files import atomic_write_text
from ..utils.srt_metadata import strip_srt_metadata

logger = logging.getLogger(__name__)

# Google Drive API 스코프 (drive: 사용자 폴더 접근 + 파일 생성/공유에 필요)
SCOPES = ["https://www.googleapis.com/auth/drive"]

# 오픈소스 공개판에는 개인 OAuth 클라이언트를 내장하지 않습니다.
# Google Drive 연동을 사용하려면 Google Cloud Console에서 Desktop OAuth 클라이언트를
# 발급받아 backend/.env 의 GDRIVE_CLIENT_CONFIG_JSON 에 JSON 문자열로 설정하세요.
_EMBEDDED_CLIENT_CONFIG: Optional[dict] = None


def _client_config() -> dict:
    """Drive OAuth 클라이언트 설정을 읽습니다.

    backend/.env 의 GDRIVE_CLIENT_CONFIG_JSON (Google Cloud Desktop client_secrets JSON)이
    필수입니다. 설정이 없거나 형식이 잘못되면 명확한 오류를 발생시킵니다.
    """
    raw = (os.getenv("GDRIVE_CLIENT_CONFIG_JSON") or "").strip()
    if not raw:
        raise RuntimeError(
            "GDRIVE_CLIENT_CONFIG_JSON 이 설정되어 있지 않습니다. "
            "Google Cloud Console 에서 Desktop OAuth 클라이언트 JSON 을 발급받아 "
            "backend/.env 에 설정해 주세요."
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"GDRIVE_CLIENT_CONFIG_JSON 이 올바른 JSON 이 아닙니다: {exc}"
        ) from exc
    if not isinstance(parsed, dict) or not any(
        isinstance(parsed.get(key), dict) for key in ("installed", "web")
    ):
        raise RuntimeError(
            "GDRIVE_CLIENT_CONFIG_JSON 에 installed 또는 web 항목이 없습니다."
        )
    logger.info("GDrive: .env 의 OAuth 클라이언트 설정을 사용합니다")
    return parsed

# googleapiclient의 httplib2 연결은 스레드 안전하지 않으므로 작업 스레드마다
# 독립된 Drive service를 사용합니다. 토큰 갱신/저장만 잠금으로 직렬화합니다.
_drive_service_local = threading.local()
_drive_service_init_lock = threading.RLock()

# 하위 폴더 ID 캐시: {"subtitles": "...", "subtitles/ja": "...", ...}
_folder_cache: dict[str, str] = {}
_folder_cache_lock = threading.RLock()

# metadata.json 파일 ID 캐시
_metadata_file_id: Optional[str] = None

_PRESETS_FILENAME = "jimaku-presets.json"
_preset_sync_lock = threading.RLock()
# metadata.json 은 읽고 합치고 쓰는 사이에 다른 스레드가 끼면 항목이 사라집니다.
_metadata_lock = threading.RLock()

# 토큰 저장 경로
_TOKEN_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "gdrive_token.json"
_AUDIO_TOKEN_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "gdrive_audio_token.json"
_JIMAKU_WAV_NAME_RE = re.compile(r"^(?:video_)?\d{8}_\d{6}_[0-9a-zA-Z_-]+\.wav$")


def _reset_service(token_path: Optional[Path] = None) -> None:
    """Broken pipe 또는 소켓 오류 시 캐시된 서비스 인스턴스를 무효화합니다."""
    service_key = str((token_path or _TOKEN_PATH).resolve())
    getattr(_drive_service_local, "services", {}).pop(service_key, None)
    # 이전 캐시 속성을 직접 초기화하는 호출자와 호환합니다.
    if token_path is None and hasattr(_drive_service_local, "service"):
        del _drive_service_local.service


def _get_service(token_path: Optional[Path] = None, *, interactive: bool = True):
    """작업 스레드와 OAuth 토큰별로 Google Drive API 서비스를 반환합니다."""
    resolved_path = (token_path or _TOKEN_PATH).resolve()
    service_key = str(resolved_path)
    services = getattr(_drive_service_local, "services", None)
    if services is None:
        services = _drive_service_local.services = {}
    if service_key in services:
        return services[service_key]

    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from google.oauth2.credentials import Credentials

    with _drive_service_init_lock:
        auth_error = f"[GDrive] 유효한 인증 토큰이 없습니다. 다시 인증해 주세요 ({resolved_path.name})."
        creds = None
        save_token = False
        try:
            if resolved_path.exists():
                creds = Credentials.from_authorized_user_file(str(resolved_path), SCOPES)
            if creds and not creds.valid and creds.refresh_token and (creds.expired or not interactive):
                logger.info("[GDrive] 토큰 갱신 중 (%s)", resolved_path.name)
                creds.refresh(Request())
                save_token = True
        except (GoogleAuthError, OSError, ValueError, TypeError, AttributeError) as exc:
            if not interactive:
                raise RuntimeError(auth_error) from exc
            raise

        if not creds or not creds.valid:
            if not interactive:
                raise RuntimeError(auth_error)
            from google_auth_oauthlib.flow import InstalledAppFlow

            logger.info("[GDrive] 최초 인증 — 브라우저에서 Google 계정으로 로그인해주세요...")
            flow = InstalledAppFlow.from_client_config(_client_config(), SCOPES)
            creds = flow.run_local_server(port=0)
            save_token = True

        if save_token:
            atomic_write_text(resolved_path, creds.to_json())
            logger.info("[GDrive] 토큰 저장: %s", resolved_path)

        service = build("drive", "v3", credentials=creds)
        services[service_key] = service
        return service


def _drive_api_call(func, *args, token_path: Optional[Path] = None, interactive: bool = True, **kwargs):
    """Drive API 호출을 실행하며 Broken pipe/소켓 오류 시 서비스 리셋 후 1회 자동 재연결합니다."""
    get_service = _get_service
    if token_path is not None or not interactive:
        get_service = partial(_get_service, token_path, interactive=interactive)
    try:
        return func(get_service(), *args, **kwargs)
    except (BrokenPipeError, ConnectionResetError, ConnectionError, OSError) as exc:
        is_socket_error = (
            isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionError))
            or getattr(exc, "errno", None) in (32, 54, 60, 104, 110)
        )
        if is_socket_error:
            logger.warning("[GDrive] 소켓/파이프 연결 끊김 감지(%s) — 서비스 재연결 후 재시도합니다.", exc)
            if token_path is None:
                _reset_service()
            else:
                _reset_service(token_path)
            return func(get_service(), *args, **kwargs)
        raise


def _escape_drive_query_literal(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _find_or_create_folder(name: str, parent_id: str) -> str:
    """
    부모 폴더 안에서 이름으로 폴더를 찾고, 없으면 생성합니다.

    Returns:
        폴더 ID
    """
    cache_key = f"{parent_id}/{name}"
    with _folder_cache_lock:
        if cache_key in _folder_cache:
            return _folder_cache[cache_key]

        def _call(service):
            escaped_name = _escape_drive_query_literal(name)
            escaped_parent = _escape_drive_query_literal(parent_id)
            query = (
                f"name='{escaped_name}' and '{escaped_parent}' in parents "
                f"and mimeType='application/vnd.google-apps.folder' and trashed=false"
            )
            results = service.files().list(q=query, fields="files(id, name)", spaces="drive").execute()
            files = results.get("files", [])
            if files:
                return files[0]["id"]
            metadata = {
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            }
            folder = service.files().create(body=metadata, fields="id").execute()
            folder_id = folder["id"]
            _share_file(folder_id)
            logger.info(f"[GDrive] 폴더 생성: {name} ({folder_id})")
            return folder_id

        folder_id = _drive_api_call(_call)
        _folder_cache[cache_key] = folder_id
        return folder_id


def _share_file(file_id: str, *, token_path: Optional[Path] = None):
    """파일/폴더를 '링크가 있는 모든 사용자 — 뷰어'로 공유 설정"""
    def _call(service):
        service.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
            fields="id",
        ).execute()

    try:
        if token_path is None:
            _drive_api_call(_call)
        else:
            _drive_api_call(_call, token_path=token_path, interactive=False)
    except Exception as e:
        # 이미 공유되어 있으면 에러 무시
        logger.debug(f"[GDrive] 공유 설정: {e}")


def _get_download_url(file_id: str) -> str:
    """파일의 직접 다운로드 URL 생성"""
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def is_audio_drive_configured() -> bool:
    return bool(settings.gdrive_audio_folder_id and _AUDIO_TOKEN_PATH.exists())


def _previous_month_cutoff(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    year = now.year - (now.month == 1)
    month = 12 if now.month == 1 else now.month - 1
    return now.replace(year=year, month=month, day=min(now.day, calendar.monthrange(year, month)[1]))


def _parse_drive_timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Drive 날짜에 시간대가 없습니다.")
    return timestamp


def _list_drive_children(service, parent_id: str, fields: str, *, folder_name: str | None = None) -> list[dict]:
    parent = _escape_drive_query_literal(parent_id)
    query = f"'{parent}' in parents and trashed=false"
    if folder_name is not None:
        name = _escape_drive_query_literal(folder_name)
        query += f" and name='{name}' and mimeType='application/vnd.google-apps.folder'"
    items = []
    page_token = None
    while True:
        response = service.files().list(
            q=query, fields=f"nextPageToken,files({fields})", pageSize=1000,
            pageToken=page_token, spaces="drive",
        ).execute()
        items.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return items


def _trash_expired_audio_in_folder(folder_id: str, cutoff: datetime, api_call) -> list[str]:
    files = api_call(lambda service: _list_drive_children(service, folder_id, "id,name,modifiedTime"))
    removed = []
    for file in files:
        name = file.get("name", "")
        if not _JIMAKU_WAV_NAME_RE.fullmatch(name):
            continue
        try:
            modified = _parse_drive_timestamp(file["modifiedTime"])
        except (KeyError, TypeError, ValueError):
            logger.warning("[GDrive] WAV 날짜 확인 실패: %s", name)
            continue
        # 이관된 파일은 생성일이 복사 날짜이고 수정일이 원본 날짜입니다.
        if modified > cutoff:
            continue
        api_call(lambda service: service.files().update(
            fileId=file["id"], body={"trashed": True}, fields="id,trashed"
        ).execute())
        removed.append(name)
        logger.info("[GDrive] 오래된 WAV 휴지통 이동: %s", name)
    return removed


def trash_expired_audio(root_folders: set[str], *, now: datetime | None = None) -> list[str]:
    """기본 Drive의 오디오 폴더에서 한 달 이상 지난 지마쿠 WAV를 정리합니다."""
    cutoff = _previous_month_cutoff(now)
    removed = []

    for root in root_folders:
        folders = _drive_api_call(lambda service: _list_drive_children(service, root, "id", folder_name="audio"))
        for folder in folders:
            removed.extend(_trash_expired_audio_in_folder(folder["id"], cutoff, _drive_api_call))
    return removed


def trash_expired_audio_in_audio_drive(*, now: datetime | None = None) -> list[str]:
    """전용 Drive에서 한 달 이상 지난 지마쿠 WAV를 휴지통으로 옮깁니다."""
    if not is_audio_drive_configured():
        return []
    api_call = partial(_drive_api_call, token_path=_AUDIO_TOKEN_PATH, interactive=False)
    return _trash_expired_audio_in_folder(settings.gdrive_audio_folder_id, _previous_month_cutoff(now), api_call)


def _ensure_folder_structure(root_folder_id: str) -> dict[str, str]:
    """
    Google Drive에 자막 및 오디오 폴더 구조를 확보합니다.

    Returns:
        {"subtitles": id, "ja": id, "ko": id, "en": id, "zh": id, "audio": id}
    """
    subtitles_id = _find_or_create_folder("subtitles", root_folder_id)
    ja_id = _find_or_create_folder("ja", subtitles_id)
    ko_id = _find_or_create_folder("ko", subtitles_id)
    en_id = _find_or_create_folder("en", subtitles_id)
    zh_id = _find_or_create_folder("zh", subtitles_id)
    dual_id = _find_or_create_folder("dual", subtitles_id)
    audio_id = _find_or_create_folder("audio", root_folder_id)
    return {
        "subtitles": subtitles_id,
        "ja": ja_id,
        "ko": ko_id,
        "en": en_id,
        "zh": zh_id,
        "dual": dual_id,
        "audio": audio_id,
    }


def _upload_or_update_binary_file(
    name: str,
    parent_id: str,
    file_path: Path,
    mime_type: str = "audio/wav",
    *,
    token_path: Optional[Path] = None,
    share_public: bool = True,
) -> str:
    """대용량 바이너리 파일(WAV 오디오 등)을 청크 단위로 업로드합니다."""
    from googleapiclient.http import MediaFileUpload

    def _call(service):
        escaped_name = _escape_drive_query_literal(name)
        escaped_parent = _escape_drive_query_literal(parent_id)
        query = f"name='{escaped_name}' and '{escaped_parent}' in parents and trashed=false"
        results = service.files().list(q=query, fields="files(id)", spaces="drive").execute()
        existing = results.get("files", [])

        media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=True)

        if existing:
            file_id = existing[0]["id"]
            service.files().update(fileId=file_id, media_body=media).execute()
            logger.debug("[GDrive] 바이너리 파일 업데이트: %s (%s)", name, file_id)
        else:
            metadata = {"name": name, "parents": [parent_id]}
            file_obj = service.files().create(
                body=metadata, media_body=media, fields="id"
            ).execute()
            file_id = file_obj["id"]
            if share_public:
                if token_path is None:
                    _share_file(file_id)
                else:
                    _share_file(file_id, token_path=token_path)
            logger.info("[GDrive] 바이너리 파일 생성: %s (%s)", name, file_id)

        return file_id

    if token_path is not None:
        return _drive_api_call(_call, token_path=token_path, interactive=False)
    return _drive_api_call(_call)


def _upload_or_update_file(
    name: str,
    parent_id: str,
    content: str,
    mime_type: str = "text/plain",
) -> str:
    """
    파일을 업로드하거나 동명 파일이 있으면 내용을 업데이트합니다.

    Returns:
        파일 ID
    """
    from googleapiclient.http import MediaInMemoryUpload

    def _call(service):
        escaped_name = _escape_drive_query_literal(name)
        escaped_parent = _escape_drive_query_literal(parent_id)
        query = f"name='{escaped_name}' and '{escaped_parent}' in parents and trashed=false"
        results = service.files().list(q=query, fields="files(id)", spaces="drive").execute()
        existing = results.get("files", [])

        media = MediaInMemoryUpload(content.encode("utf-8"), mimetype=mime_type)

        if existing:
            file_id = existing[0]["id"]
            service.files().update(fileId=file_id, media_body=media).execute()
            logger.debug(f"[GDrive] 파일 업데이트: {name} ({file_id})")
        else:
            metadata = {"name": name, "parents": [parent_id]}
            file_obj = service.files().create(
                body=metadata, media_body=media, fields="id"
            ).execute()
            file_id = file_obj["id"]
            _share_file(file_id)
            logger.info(f"[GDrive] 파일 생성: {name} ({file_id})")

        return file_id

    return _drive_api_call(_call)


def upload_subtitles(
    session_id: str,
    ko_srt_path: Optional[Path],
    ja_srt_path: Optional[Path],
    target_folder_id: Optional[str] = None,
) -> dict[str, str]:
    """
    세션의 자막 파일들을 Google Drive에 업로드합니다.

    Args:
        target_folder_id: 업로드 대상 폴더 ID. None이면 현재 설정의 폴더 사용.

    Returns:
        {"ja": download_url, "ko": download_url} 형태의 딕셔너리
    """
    folder_id = target_folder_id or settings.gdrive_folder_id
    if not settings.gdrive_enabled or not folder_id:
        return {}

    download_urls = {}

    try:
        folders = _ensure_folder_structure(folder_id)

        if ko_srt_path and ko_srt_path.exists():
            content = strip_srt_metadata(ko_srt_path.read_text(encoding="utf-8"))
            file_id = _upload_or_update_file(
                ko_srt_path.name, folders["ko"], content, "text/plain; charset=utf-8"
            )
            download_urls["ko"] = _get_download_url(file_id)
            logger.info(f"[GDrive] KO 자막 업로드: {ko_srt_path.name}")

        if ja_srt_path and ja_srt_path.exists():
            content = strip_srt_metadata(ja_srt_path.read_text(encoding="utf-8"))
            file_id = _upload_or_update_file(
                ja_srt_path.name, folders["ja"], content, "text/plain; charset=utf-8"
            )
            download_urls["ja"] = _get_download_url(file_id)
            logger.info(f"[GDrive] JA 자막 업로드: {ja_srt_path.name}")

    except Exception as e:
        logger.warning(f"[GDrive] 자막 업로드 실패 (로컬 자막은 정상): {e}")

    return download_urls


def upload_language_subtitles(
    session_id: str,
    artifacts: dict[str, Path],
    target_folder_id: Optional[str] = None,
) -> dict[str, str]:
    """언어 코드별 SRT를 같은 언어의 Drive 폴더에 업로드합니다."""
    folder_id = target_folder_id or settings.gdrive_folder_id
    if not settings.gdrive_enabled or not folder_id:
        return {}
    download_urls: dict[str, str] = {}
    try:
        folders = _ensure_folder_structure(folder_id)
        for language, path in artifacts.items():
            if language not in {"ko", "ja", "en", "zh", "dual"} or not path.exists():
                continue
            content = strip_srt_metadata(path.read_text(encoding="utf-8"))
            file_id = _upload_or_update_file(
                path.name,
                folders[language],
                content,
                "text/plain; charset=utf-8",
            )
            download_urls[language] = _get_download_url(file_id)
            logger.info("[GDrive] %s 자막 업로드: %s", language.upper(), path.name)
    except Exception as exc:
        logger.warning("[GDrive] 다국어 자막 업로드 실패 (로컬 자막은 정상): %s", exc)
    return download_urls


def upload_audio_file(
    session_id: str,
    audio_path: Path,
    target_folder_id: Optional[str] = None,
) -> Optional[str]:
    """세션의 WAV를 전용 Drive 또는 기존 Drive의 audio 폴더에 백업합니다."""
    dedicated = is_audio_drive_configured()
    folder_id = target_folder_id or settings.gdrive_folder_id
    if not dedicated and (not settings.gdrive_enabled or not folder_id):
        return None
    if not audio_path or not audio_path.exists():
        return None
    try:
        audio_name = f"{session_id}.wav"
        if dedicated:
            file_id = _upload_or_update_binary_file(
                audio_name,
                settings.gdrive_audio_folder_id,
                audio_path,
                "audio/wav",
                token_path=_AUDIO_TOKEN_PATH,
                share_public=False,
            )
            logger.info("[GDrive] 전용 오디오 Drive 업로드 완료: %s (%s)", audio_name, file_id)
        else:
            folders = _ensure_folder_structure(folder_id)
            file_id = _upload_or_update_binary_file(audio_name, folders["audio"], audio_path, "audio/wav")
            logger.info("[GDrive] 음성 파일 업로드 완료: %s (%s)", audio_name, file_id)
        return _get_download_url(file_id)
    except Exception as exc:
        logger.warning("[GDrive] 음성 파일 업로드 실패 (자막 처리는 정상 계속): %s", exc)
        return None


def sync_after_pipeline_languages(
    session_id: str,
    artifacts: dict[str, Path],
) -> None:
    """파이프라인의 실제 언어 산출물 및 음성 파일을 Drive와 메타데이터에 동기화합니다."""
    if not settings.gdrive_enabled:
        return
    try:
        from ..routers.recording import get_sessions, _save_sessions
        sessions = get_sessions()
        info = sessions.get(session_id, {})
        target_folder = info.get("gdrive_target_folder", "") or settings.gdrive_folder_id
    except Exception:
        target_folder = settings.gdrive_folder_id
        sessions = {}
    if not target_folder:
        return

    # 1. 자막 파일들 업로드
    download_urls = upload_language_subtitles(
        session_id,
        artifacts,
        target_folder_id=target_folder,
    )

    # 2. 음성 파일(.wav)도 함께 Drive에 자동 백업
    audio_file_path = settings.recordings_complete_dir / f"{session_id}.wav"
    if audio_file_path.exists():
        audio_url = upload_audio_file(session_id, audio_file_path, target_folder_id=target_folder)
        if audio_url:
            download_urls["audio"] = audio_url

    if download_urls and session_id in sessions:
        from ..routers.recording import merge_session_gdrive_files

        if not merge_session_gdrive_files(session_id, download_urls, save=True):
            sessions[session_id].setdefault("gdrive_files", {}).update(download_urls)
            _save_sessions()
    upload_metadata(
        target_folder,
        include_session_id=session_id if download_urls else None,
    )


def _fetch_existing_metadata(target_folder_id: Optional[str] = None) -> dict:
    """Google Drive에서 기존 metadata.json을 다운로드하여 반환합니다.

    다른 디바이스가 올린 세션 정보를 보존하기 위해 머지 전에 호출합니다.
    조회 실패는 전파합니다. 없는 파일과 읽을 수 없는 파일을 구분해 원격 데이터를 보호합니다.
    """
    global _metadata_file_id

    folder_id = target_folder_id or settings.gdrive_folder_id
    if not folder_id:
        return {}

    def _call(service):
        global _metadata_file_id
        query = (
            f"name='metadata.json' and '{folder_id}' in parents "
            f"and trashed=false"
        )
        results = service.files().list(q=query, fields="files(id)", spaces="drive").execute()
        files = results.get("files", [])

        if not files:
            return {}

        file_id = files[0]["id"]
        if folder_id == settings.gdrive_folder_id:
            _metadata_file_id = file_id
        content = service.files().get_media(fileId=file_id).execute()
        parsed = json.loads(content.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Drive metadata.json must contain an object")
        return parsed

    return _drive_api_call(_call)


def _normalize_context_preset_record(record: dict) -> Optional[dict]:
    """신뢰할 수 없는 로컬/Drive 레코드를 병합 가능한 형태로 정규화합니다."""
    if not isinstance(record, dict):
        return None
    name = str(record.get("name") or "").strip()[:200]
    record_id = str(record.get("id") or name.casefold()).strip()[:200]
    if not name or not record_id:
        return None
    try:
        updated_at = max(0, int(record.get("updatedAt") or 0))
    except (TypeError, ValueError):
        updated_at = 0
    deleted_raw = record.get("deletedAt")
    try:
        deleted_at = max(0, int(deleted_raw)) if deleted_raw is not None else None
    except (TypeError, ValueError):
        deleted_at = None
    return {
        "id": record_id,
        "name": name,
        "contextHint": str(record.get("contextHint") or "")[:20000],
        "labels": str(record.get("labels") or "")[:5000],
        "updatedAt": updated_at,
        "deletedAt": deleted_at,
    }


def merge_context_preset_records(*record_lists: list[dict]) -> list[dict]:
    """ID별 최신 수정본을 선택합니다. 같은 시각이면 삭제 기록을 우선합니다."""
    merged: dict[str, dict] = {}
    for records in record_lists:
        for raw in records or []:
            record = _normalize_context_preset_record(raw)
            if record is None:
                continue
            current = merged.get(record["id"])
            if current is None:
                merged[record["id"]] = record
                continue
            incoming_key = (
                record["updatedAt"],
                1 if record["deletedAt"] is not None else 0,
                json.dumps(record, ensure_ascii=False, sort_keys=True),
            )
            current_key = (
                current["updatedAt"],
                1 if current["deletedAt"] is not None else 0,
                json.dumps(current, ensure_ascii=False, sort_keys=True),
            )
            if incoming_key > current_key:
                merged[record["id"]] = record
    return sorted(merged.values(), key=lambda item: (item["name"].casefold(), item["id"]))


def _fetch_drive_json(filename: str, folder_id: str) -> dict:
    def _call(service):
        escaped_name = filename.replace("'", "\\'")
        query = f"name='{escaped_name}' and '{folder_id}' in parents and trashed=false"
        results = service.files().list(q=query, fields="files(id)", spaces="drive").execute()
        files = results.get("files", [])
        if not files:
            return {}
        content = service.files().get_media(fileId=files[0]["id"]).execute()
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError(f"Drive {filename} must contain an object")
        return parsed

    return _drive_api_call(_call)


def resolve_drive_folder_id(file_or_folder_id: str) -> Optional[str]:
    """Drive 폴더 ID는 그대로, 파일 ID는 인증된 API로 부모 폴더 ID를 반환합니다."""
    if not file_or_folder_id:
        return None

    def _call(service):
        info = service.files().get(
            fileId=file_or_folder_id,
            fields="id,mimeType,parents",
        ).execute()
        if info.get("mimeType") == "application/vnd.google-apps.folder":
            return info.get("id") or file_or_folder_id
        parents = info.get("parents") or []
        return parents[0] if parents else None

    try:
        return _drive_api_call(_call)
    except Exception as exc:
        logger.warning("[GDrive] 폴더 ID 확인 실패 (%s): %s", file_or_folder_id, exc)
        return None


def sync_context_presets(folder_id: str, local_records: list[dict]) -> dict:
    """Drive의 프리셋 문서와 클라이언트 레코드를 병합하고 공개 파일로 저장합니다."""
    if not folder_id:
        raise ValueError("Google Drive 폴더 ID가 필요합니다.")
    with _preset_sync_lock:
        # 조회 장애를 빈 문서로 간주하면 원격 프리셋을 잃을 수 있으므로
        # 파일이 실제로 없을 때만 _fetch_drive_json의 빈 문서를 사용합니다.
        remote_document = _fetch_drive_json(_PRESETS_FILENAME, folder_id)
        remote_records = remote_document.get("presets", [])
        merged = merge_context_preset_records(remote_records, local_records)
        document = {
            "schema_version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "presets": merged,
        }
        content = json.dumps(document, ensure_ascii=False, indent=2)
        file_id = _upload_or_update_file(
            _PRESETS_FILENAME,
            folder_id,
            content,
            "application/json",
        )
        document["download_url"] = _get_download_url(file_id)
        logger.info("[GDrive] 컨텍스트 프리셋 동기화 완료 (%d개 레코드)", len(merged))
        return document

def upload_metadata(
    target_folder_id: Optional[str] = None,
    include_session_id: Optional[str] = None,
    only_session_id: Optional[str] = None,
):
    """
    세션 메타데이터(metadata.json)를 Google Drive에 업로드합니다.

    Args:
        target_folder_id: 업로드 대상 폴더 ID. None이면 현재 설정의 폴더 사용.
        only_session_id: 지정하면 그 세션만 머지하며 다른 원격 항목을 변경하지 않습니다.

    다른 디바이스가 올린 기존 항목을 보존하면서 로컬 done 세션을 머지합니다.
    - 로컬 done 세션 중 해당 폴더에 속하는 것만 추가/업데이트
    - 파이프라인 직후 호출에서는 방금 업로드한 세션을 상태와 무관하게 포함
    - Drive에만 있는 항목: 그대로 유지
    """
    with _metadata_lock:
        _upload_metadata_locked(target_folder_id, include_session_id, only_session_id)


def _upload_metadata_locked(
    target_folder_id: Optional[str],
    include_session_id: Optional[str],
    only_session_id: Optional[str],
):
    global _metadata_file_id

    folder_id = target_folder_id or settings.gdrive_folder_id
    if not settings.gdrive_enabled or not folder_id:
        return

    try:
        from ..routers.recording import snapshot_sessions
        # 실행기 스레드에서 순회하므로 다른 요청이 세션을 추가·삭제해도 깨지지 않게 복사본을 씁니다.
        sessions = snapshot_sessions()

        # 1) Drive의 기존 metadata.json을 기반으로 시작 (다른 디바이스 항목 보존)
        shared_metadata = _fetch_existing_metadata(folder_id)
        shared_metadata["_jimaku"] = {
            "schema_version": 1,
            "shared_folder_id": folder_id,
        }

        # 2) 로컬 done 세션으로 머지 (해당 폴더에 속하는 세션만)
        for sid, info in sessions.items():
            if only_session_id and sid != only_session_id:
                continue
            is_just_uploaded = sid == include_session_id
            if info.get("status") != "done" and not is_just_uploaded:
                continue

            # gdrive_target_folder가 있으면 해당 폴더 세션만,
            # 없으면 (기존 세션) 현재 폴더로 fallback 허용
            session_folder = info.get("gdrive_target_folder", "")
            if session_folder and session_folder != folder_id:
                continue

            shared_metadata[sid] = {
                "session_id": sid,
                "title": info.get("title", ""),
                "program_name": info.get("program_name", ""),
                "episode_label": info.get("episode_label", ""),
                "labels": info.get("labels", []),
                "url": info.get("url", ""),
                "duration_seconds": info.get("duration_seconds"),
                "recording_video_start_time_seconds": info.get("recording_video_start_time_seconds"),
                "subtitle_sync_offset_seconds": info.get("subtitle_sync_offset_seconds"),
                "created_at": info.get("created_at", ""),
                "updated_at": info.get("updated_at", ""),
                "status": "done" if is_just_uploaded else info.get("status", ""),
                "files": info.get("gdrive_files", {}),
            }

        content = json.dumps(shared_metadata, ensure_ascii=False, indent=2, default=str)
        file_id = _upload_or_update_file(
            "metadata.json",
            folder_id,
            content,
            "application/json",
        )

        # 기본 폴더인 경우만 캐시
        if not target_folder_id or target_folder_id == settings.gdrive_folder_id:
            _metadata_file_id = file_id
        logger.info(
            f"[GDrive] 메타데이터 업로드 완료 "
            f"({len([key for key in shared_metadata if key != '_jimaku'])}개 세션) "
            f"→ 폴더 {folder_id} — 공유 URL: {_get_download_url(file_id)}"
        )

    except Exception as e:
        logger.warning(f"[GDrive] 메타데이터 업로드 실패: {e}")


def get_metadata_url(folder_id: Optional[str] = None) -> Optional[str]:
    """metadata.json의 공개 다운로드 URL을 반환합니다.

    Args:
        folder_id: 특정 폴더에서 검색할 경우 폴더 ID. None이면 설정된 기본 폴더 사용.
    """
    global _metadata_file_id

    target_folder = folder_id or settings.gdrive_folder_id

    # 기본 폴더 + 캐시가 있으면 바로 반환
    if not folder_id and _metadata_file_id:
        return _get_download_url(_metadata_file_id)

    if not settings.gdrive_enabled or not target_folder:
        return None

    def _call(service):
        global _metadata_file_id
        query = (
            f"name='metadata.json' and '{target_folder}' in parents "
            f"and trashed=false"
        )
        results = service.files().list(q=query, fields="files(id)", spaces="drive").execute()
        files = results.get("files", [])

        if files:
            file_id = files[0]["id"]
            if not folder_id:  # 기본 폴더인 경우만 캐시
                _metadata_file_id = file_id
            return _get_download_url(file_id)
        return None

    try:
        return _drive_api_call(_call)
    except Exception as e:
        logger.warning(f"[GDrive] metadata.json 조회 실패: {e}")
        return None


def sync_after_pipeline(session_id: str, ko_srt_path: Optional[Path], ja_srt_path: Optional[Path]):
    """
    파이프라인 완료 후 호출하는 통합 동기화 함수.

    1. 세션에 기록된 gdrive_target_folder 사용 (없으면 현재 설정 폴더)
    2. 자막 파일 업로드 + 공유 설정
    3. 세션에 다운로드 URL 저장
    4. metadata.json 업데이트 (해당 폴더 세션만)

    Google Drive가 비활성화이거나 실패해도 예외를 던지지 않습니다.
    """
    if not settings.gdrive_enabled:
        return

    # 세션에 기록된 대상 폴더 사용, 없으면 현재 설정 폴더로 fallback
    try:
        from ..routers.recording import get_sessions
        sessions = get_sessions()
        session_info = sessions.get(session_id, {})
        target_folder = session_info.get("gdrive_target_folder", "") or settings.gdrive_folder_id
    except Exception:
        target_folder = settings.gdrive_folder_id

    if not target_folder:
        return

    logger.info(f"[GDrive] 자막 동기화 시작: {session_id} → 폴더 {target_folder}")

    # 자막 업로드 (세션의 대상 폴더로)
    download_urls = upload_subtitles(session_id, ko_srt_path, ja_srt_path, target_folder)

    # 세션에 다운로드 URL 저장 (metadata.json에 포함되도록)
    if download_urls:
        try:
            from ..routers.recording import _save_sessions, get_sessions, merge_session_gdrive_files

            if not merge_session_gdrive_files(session_id, download_urls, save=True):
                sessions = get_sessions()
                if session_id in sessions:
                    merged_files = dict(sessions[session_id].get("gdrive_files") or {})
                    merged_files.update(download_urls)
                    sessions[session_id]["gdrive_files"] = merged_files
                    _save_sessions()
        except Exception as e:
            logger.warning(f"[GDrive] 세션 URL 저장 실패: {e}")

    # 메타데이터 업데이트 (해당 폴더만)
    # 파이프라인은 최종 상태를 done으로 바꾸기 직전에 동기화합니다. 방금 SRT가
    # 정상 업로드된 세션은 상태 필터 때문에 metadata.json에서 빠지지 않도록
    # 명시적으로 포함합니다.
    upload_metadata(
        target_folder,
        include_session_id=session_id if download_urls else None,
    )

    logger.info(f"[GDrive] 자막 동기화 완료: {session_id} → 폴더 {target_folder}")


def _list_drive_files(folder_id: str) -> set[str]:
    """Google Drive 폴더 내 파일명 목록을 페이지네이션 포함하여 모두 반환"""
    def _call(service):
        escaped_folder = _escape_drive_query_literal(folder_id)
        query = f"'{escaped_folder}' in parents and trashed=false"
        names: set[str] = set()
        page_token: Optional[str] = None
        while True:
            kwargs = {
                "q": query,
                "fields": "nextPageToken, files(name)",
                "spaces": "drive",
                "pageSize": 200,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            results = service.files().list(**kwargs).execute()
            for file_obj in results.get("files", []):
                name = file_obj.get("name")
                if name:
                    names.add(name)
            page_token = results.get("nextPageToken")
            if not page_token:
                break
        return names

    # 실패를 빈 집합으로 바꾸면 호출부가 "Drive 가 비었다" 로 읽어 전부 다시 올립니다.
    # 예외를 그대로 올려 호출부가 그 주기의 동기화를 건너뛰게 합니다.
    return _drive_api_call(_call)


def sync_missing_subtitles():
    """
    로컬 자막과 Google Drive를 비교하여 누락분을 업로드합니다.

    done 상태의 세션에 대해:
      - 세션별 gdrive_target_folder(없으면 현재 설정 폴더)에 업로드
      - 로컬에 KO/JA SRT가 있지만 Google Drive에 없으면 업로드
      - 이미 있으면 건너뜀

    서버 시작 시 및 주기적으로 호출됩니다.
    """
    if not settings.gdrive_enabled:
        return

    try:
        from ..routers.recording import snapshot_sessions, _save_sessions
        sessions = snapshot_sessions()
    except Exception:
        return

    # done 상태 세션만 대상
    done_sessions = {
        sid: info for sid, info in sessions.items()
        if info.get("status") == "done"
    }
    if not done_sessions:
        return

    # 세션을 대상 폴더별로 그룹화
    folder_groups: dict[str, list[tuple[str, dict]]] = {}
    for sid, info in done_sessions.items():
        target = info.get("gdrive_target_folder", "") or settings.gdrive_folder_id
        if not target:
            continue
        folder_groups.setdefault(target, []).append((sid, info))

    if not folder_groups:
        return

    uploaded_count = 0
    updated_sessions = False
    metadata_folders: set[str] = set()  # metadata 갱신이 필요한 폴더들

    for folder_id, group in folder_groups.items():
        try:
            folders = _ensure_folder_structure(folder_id)
        except Exception as e:
            logger.warning(f"[GDrive Sync] 폴더 구조 확보 실패 ({folder_id}): {e}")
            continue

        # Google Drive에 있는 파일 목록 조회
        try:
            drive_ko_files = _list_drive_files(folders["ko"])
            drive_ja_files = _list_drive_files(folders["ja"])
            drive_dual_files = _list_drive_files(folders["dual"]) if "dual" in folders else set()
        except Exception as e:
            logger.warning(f"[GDrive Sync] 파일 목록 조회 실패 ({folder_id}): {e}")
            continue

        for sid, _info in group:
            ko_path = settings.subtitles_ko_dir / f"{sid}.srt"
            ja_path = settings.subtitles_ja_dir / f"{sid}.srt"
            dual_path = settings.data_dir / "subtitles" / "dual" / f"{sid}.srt"

            needs_upload_ko = ko_path.exists() and ko_path.name not in drive_ko_files
            needs_upload_ja = ja_path.exists() and ja_path.name not in drive_ja_files
            needs_upload_dual = (
                dual_path.exists()
                and dual_path.name not in drive_dual_files
                and "dual" in folders
            )

            if not needs_upload_ko and not needs_upload_ja and not needs_upload_dual:
                continue

            try:
                download_urls = {}
                if needs_upload_ko or needs_upload_ja:
                    download_urls.update(upload_subtitles(
                        sid,
                        ko_path if needs_upload_ko else None,
                        ja_path if needs_upload_ja else None,
                        target_folder_id=folder_id,
                    ))
                if needs_upload_dual:
                    download_urls.update(upload_language_subtitles(
                        sid,
                        {"dual": dual_path},
                        target_folder_id=folder_id,
                    ))

                if download_urls:
                    from ..routers.recording import merge_session_gdrive_files

                    if not merge_session_gdrive_files(sid, download_urls, save=False):
                        sessions[sid].setdefault("gdrive_files", {}).update(download_urls)
                    updated_sessions = True
                    metadata_folders.add(folder_id)

                langs = []
                if needs_upload_ko:
                    langs.append("KO")
                if needs_upload_ja:
                    langs.append("JA")
                if needs_upload_dual:
                    langs.append("DUAL")
                logger.info(f"[GDrive Sync] {sid}: {'+'.join(langs)} → 폴더 {folder_id}")
                uploaded_count += 1

            except Exception as e:
                logger.warning(f"[GDrive Sync] {sid}: 업로드 실패 — {e}")

    if updated_sessions:
        try:
            _save_sessions()
        except Exception as exc:
            logger.warning(f"[GDrive Sync] 세션 메타데이터 저장 실패: {exc}")

    if uploaded_count > 0:
        # 영향 받은 폴더별로 metadata.json 갱신
        for fid in metadata_folders:
            try:
                upload_metadata(fid)
            except Exception as exc:
                logger.warning(f"[GDrive Sync] 폴더({fid}) metadata.json 갱신 실패: {exc}")
        logger.info(f"[GDrive Sync] 누락 자막 {uploaded_count}개 세션 업로드 완료")
    else:
        logger.info("[GDrive Sync] 누락 자막 없음 — 동기화 완료")
