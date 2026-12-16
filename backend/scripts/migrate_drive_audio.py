#!/usr/bin/env python3
"""기존 Google Drive의 지마쿠 WAV를 전용 계정으로 이관합니다.

저장소 루트에서 backend/venv/bin/python3 backend/scripts/migrate_drive_audio.py로 실행합니다.
--auth --expected-email EMAIL로 전용 계정을 연결한 뒤 --copy --dry-run으로 확인하고
--copy로 이관합니다. 미리보기에서 복사할 파일이 남으면 종료 코드는 1입니다.
--delete-source --confirm-delete는 모든 원본의 복사본을 검증한 뒤 원본을 영구 삭제합니다.
복구가 필요할 수 있으면 --trash-only를 추가하세요. 만료된 복사본까지 검증하려면 원본
정리를 마친 뒤 새 서버를 시작하세요. 가동 중인 서버에서는 자동 보존 정책이 적용됩니다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    backend_dir = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(backend_dir))
    os.chdir(backend_dir)

from app import config
from app.services import cloud_storage as drive
from app.utils.files import atomic_write_text

BYTES_PER_GB = 10**9
WAV_FIELDS = "id,name,size,createdTime,modifiedTime"


def _account(service) -> tuple[str, dict]:
    about = service.about().get(fields="user(emailAddress),storageQuota").execute()
    email = about.get("user", {}).get("emailAddress", "").strip()
    if not email:
        raise RuntimeError("인증된 Google Drive 계정의 이메일을 확인할 수 없습니다.")
    return email, about.get("storageQuota", {})


def _print_quota(email: str, quota: dict) -> None:
    usage = quota.get("usage")
    limit = quota.get("limit")
    used_gb = f"{int(usage) / BYTES_PER_GB:.3f} GB" if usage is not None else "확인 불가"
    limit_gb = f"{int(limit) / BYTES_PER_GB:.3f} GB" if limit is not None else "한도 미표시"
    print(f"계정 {email}의 저장 공간 사용량 {used_gb} / {limit_gb}")


def _authenticate(expected_email: str, folder_name: str) -> None:
    from googleapiclient.discovery import build
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(drive._client_config(), drive.SCOPES)
    credentials = flow.run_local_server(port=0)
    service = build("drive", "v3", credentials=credentials)
    email, quota = _account(service)
    if email.casefold() != expected_email.casefold():
        raise RuntimeError(f"로그인 계정 {email}이 요청한 계정 {expected_email}과 다릅니다. 토큰을 저장하지 않았습니다.")

    folders = drive._list_drive_children(service, "root", "id", folder_name=folder_name)
    if len(folders) > 1:
        raise RuntimeError(f"내 드라이브에 {folder_name!r} 폴더가 여러 개 있습니다. 고유한 --folder-name을 지정하세요.")
    if folders:
        folder_id = folders[0]["id"]
    else:
        folder = service.files().create(body={
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["root"],
        }, fields="id").execute()
        folder_id = folder["id"]

    token_path = drive._AUDIO_TOKEN_PATH
    previous_token = token_path.read_text(encoding="utf-8") if token_path.exists() else None
    if config._GDRIVE_CONFIG_PATH.exists():
        config._load_gdrive_config()
    previous_folder = config.settings.gdrive_audio_folder_id
    # 임시 파일을 0600으로 생성한 뒤 교체하므로 토큰 내용이 노출되지 않습니다.
    atomic_write_text(token_path, credentials.to_json())
    try:
        token_path.chmod(0o600)
        config.settings.gdrive_audio_folder_id = folder_id
        config.save_gdrive_config(gdrive_audio_folder_id=folder_id)
    except Exception:
        config.settings.gdrive_audio_folder_id = previous_folder
        if previous_token is None:
            token_path.unlink(missing_ok=True)
        else:
            atomic_write_text(token_path, previous_token)
        raise
    _print_quota(email, quota)
    print(f"전용 오디오 폴더 ID {folder_id}")


def _source_roots() -> set[str]:
    roots = {config.settings.gdrive_folder_id} - {""}
    path = config.settings.data_dir / "sessions.json"
    try:
        sessions = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sessions = {}
    if not isinstance(sessions, dict):
        raise ValueError("sessions.json의 세션 목록이 객체 형식이 아닙니다.")
    for session in sessions.values():
        if not isinstance(session, dict):
            raise ValueError("sessions.json에 읽을 수 없는 세션이 있습니다.")
        if target := session.get("gdrive_target_folder"):
            roots.add(target)
    if not roots:
        raise RuntimeError("원본 Google Drive 폴더 설정을 찾지 못했습니다.")
    return roots


def _source_wavs(service, destination_folder: str) -> list[dict]:
    folder_ids = {
        folder["id"]
        for root in sorted(_source_roots())
        for subfolder_name in ("audio", "recordings")
        for folder in drive._list_drive_children(service, root, "id", folder_name=subfolder_name)
    }
    if destination_folder in folder_ids:
        raise RuntimeError("대상 폴더가 원본 오디오 폴더에도 포함되어 이관을 중단합니다.")
    wavs = {}
    for folder_id in sorted(folder_ids):
        for item in drive._list_drive_children(service, folder_id, WAV_FIELDS):
            if drive._JIMAKU_WAV_NAME_RE.fullmatch(item.get("name", "")):
                wavs[item["id"]] = item
    return list(wavs.values())


def _size(file: dict) -> int:
    size = int(file["size"])
    if size < 0:
        raise ValueError("Drive 파일의 크기가 유효하지 않습니다.")
    return size


def _destination_index(service, folder_id: str, source_ids: set[str]) -> dict[tuple[str, int], dict]:
    matches = {}
    for item in drive._list_drive_children(service, folder_id, "id,name,size,modifiedTime"):
        # 다른 계정에서 같은 공유 파일이 보이는 경우에도 별도 복사본을 요구합니다.
        if item["id"] in source_ids:
            continue
        try:
            matches[item["name"], _size(item)] = item
        except (KeyError, TypeError, ValueError):
            continue
    return matches


def _copy_wav(source, destination, folder_id: str, item: dict, size: int, modified_time: str) -> dict:
    from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

    with TemporaryDirectory(prefix="jimaku-drive-audio-") as temporary_dir:
        path = Path(temporary_dir) / "audio.wav"
        with path.open("wb") as target:
            request = source.files().get_media(fileId=item["id"])
            downloader = MediaIoBaseDownload(target, request)
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=3)
        if path.stat().st_size != size:
            raise RuntimeError("다운로드 크기가 원본 Drive 파일과 다릅니다.")

        upload = MediaFileUpload(str(path), mimetype="audio/wav", resumable=True)
        copied = destination.files().create(
            body={"name": item["name"], "parents": [folder_id], "modifiedTime": modified_time},
            media_body=upload,
            fields="id,name,size,modifiedTime",
        ).execute(num_retries=3)
        if _size(copied) != size:
            raise RuntimeError("업로드 크기가 원본 Drive 파일과 다릅니다.")
        return copied


def _copy_all(source, destination, folder_id: str, wavs: list[dict], matches: dict, *, dry_run: bool) -> int:
    copied = skipped = failed = expired = total_bytes = 0
    cutoff = drive._previous_month_cutoff()
    for item in wavs:
        name = item["name"]
        try:
            size = _size(item)
            total_bytes += size
            modified_time = item.get("modifiedTime") or item["createdTime"]
            if drive._parse_drive_timestamp(modified_time) <= cutoff:
                expired += 1
            key = (name, size)
            if key in matches:
                skipped += 1
            elif not dry_run:
                matches[key] = _copy_wav(source, destination, folder_id, item, size, modified_time)
                copied += 1
        except Exception as exc:
            failed += 1
            print(f"{name} 복사 또는 검증 실패 ({exc})", file=sys.stderr)

    verified = copied + skipped
    summary = {
        "dry_run": dry_run,
        "total": len(wavs),
        "copied": copied,
        "already_synced": skipped,
        "verified": verified,
        "failed": failed,
        "pending": len(wavs) - verified - failed,
        "total_gb": round(total_bytes / BYTES_PER_GB, 6),
        "at_least_one_month_old": expired,
    }
    print(json.dumps(summary, ensure_ascii=False))
    print(
        f"{'미리보기' if dry_run else '복사 결과'} — 원본 {len(wavs)}개 ({total_bytes / BYTES_PER_GB:.3f} GB), "
        f"복사 {copied}개, 이미 동기화 {skipped}개, 검증 {verified}개, 실패 {failed}개, "
        f"복사 대기 {summary['pending']}개, 보존 기간 만료 {expired}개"
    )
    return int(failed != 0 or verified != len(wavs))


def _delete_verified(source, destination, folder_id: str, wavs: list[dict], matches: dict, *, trash_only: bool) -> int:
    verified = []
    for item in wavs:
        try:
            match = matches.get((item["name"], _size(item)))
        except (KeyError, TypeError, ValueError):
            match = None
        if match is None:
            print(f"일치하는 복사본을 검증하지 못했습니다 ({item['name']}).", file=sys.stderr)
        else:
            verified.append((item, match))
    if len(verified) != len(wavs):
        raise RuntimeError("모든 복사본 검증을 마쳐야 원본을 정리할 수 있습니다. 원본은 변경하지 않았습니다.")

    changed_bytes = failed = 0
    current_fields = "id,name,size,modifiedTime,trashed,parents"
    for item, match in verified:
        try:
            source_now = source.files().get(fileId=item["id"], fields=current_fields).execute()
            destination_now = destination.files().get(fileId=match["id"], fields=current_fields).execute()
            size = _size(item)
            if (
                source_now.get("trashed") or destination_now.get("trashed")
                or source_now.get("modifiedTime") != item.get("modifiedTime")
                or source_now.get("name") != item["name"] or destination_now.get("name") != item["name"]
                or _size(source_now) != size or _size(destination_now) != size
                or folder_id not in destination_now.get("parents", [])
            ):
                raise RuntimeError("검증 이후 원본 또는 복사본이 변경되었습니다.")
            if trash_only:
                source.files().update(fileId=item["id"], body={"trashed": True}, fields="id,trashed").execute()
            else:
                source.files().delete(fileId=item["id"]).execute()
            changed_bytes += size
        except Exception as exc:
            failed += 1
            print(f"{item['name']} 원본 정리 실패 ({exc})", file=sys.stderr)

    action = "휴지통 이동" if trash_only else "영구 삭제"
    print(f"원본 {action} {len(wavs) - failed}개 ({changed_bytes / BYTES_PER_GB:.3f} GB), 실패 {failed}개")
    return failed


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--auth", action="store_true", help="전용 Google Drive 계정 연결")
    operation.add_argument("--copy", action="store_true", help="원본 WAV 복사 및 검증")
    operation.add_argument("--delete-source", action="store_true", help="모든 복사본을 검증한 뒤 원본 정리")
    parser.add_argument("--expected-email", help="--auth에서 로그인할 전용 계정 이메일")
    parser.add_argument("--folder-name", help="--auth에서 사용할 폴더 이름 (기본값 Jimaku Audio)")
    parser.add_argument("--dry-run", action="store_true", help="--copy에서 파일을 변경하지 않고 검증과 집계만 수행")
    parser.add_argument("--confirm-delete", action="store_true", help="--delete-source 실행 확인")
    parser.add_argument("--trash-only", action="store_true", help="--delete-source에서 영구 삭제 대신 휴지통 이동")
    args = parser.parse_args(argv)
    if args.auth and not (args.expected_email or "").strip():
        parser.error("--auth에는 --expected-email이 필요합니다.")
    if not args.auth and (args.expected_email is not None or args.folder_name is not None):
        parser.error("--expected-email과 --folder-name은 --auth에서 사용합니다.")
    if args.folder_name is not None and not args.folder_name.strip():
        parser.error("--folder-name은 비워 둘 수 없습니다.")
    if args.dry_run and not args.copy:
        parser.error("--dry-run은 --copy에서 사용합니다.")
    if args.delete_source and not args.confirm_delete:
        parser.error("원본을 정리하려면 --confirm-delete를 명시해야 합니다.")
    if not args.delete_source and (args.confirm_delete or args.trash_only):
        parser.error("--confirm-delete와 --trash-only는 --delete-source에서 사용합니다.")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.auth:
            _authenticate(args.expected_email.strip(), args.folder_name or "Jimaku Audio")
            return 0

        folder_id = config.settings.gdrive_audio_folder_id
        if not drive.is_audio_drive_configured():
            raise RuntimeError("--auth로 전용 오디오 Drive를 먼저 연결하세요.")
        source = drive._get_service(drive._TOKEN_PATH, interactive=False)
        destination = drive._get_service(drive._AUDIO_TOKEN_PATH, interactive=False)
        source_email, before_quota = _account(source)
        destination_email, _ = _account(destination)
        if source_email.casefold() == destination_email.casefold():
            raise RuntimeError(f"원본과 대상이 같은 계정({source_email})이므로 이관을 중단합니다.")
        print(f"원본 계정 {source_email} → 전용 계정 {destination_email}")

        wavs = _source_wavs(source, folder_id)
        matches = _destination_index(destination, folder_id, {item["id"] for item in wavs})
        if args.copy:
            return _copy_all(source, destination, folder_id, wavs, matches, dry_run=args.dry_run)

        failed = _delete_verified(source, destination, folder_id, wavs, matches, trash_only=args.trash_only)
        _, after_quota = _account(source)
        if before_quota.get("usage") is not None and after_quota.get("usage") is not None:
            freed_bytes = int(before_quota["usage"]) - int(after_quota["usage"])
            print(f"저장 공간 사용량 감소 {freed_bytes / BYTES_PER_GB:.3f} GB")
        _print_quota(source_email, after_quota)
        return int(failed != 0)
    except Exception as exc:
        print(f"Drive 오디오 이관 실패 ({exc})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
