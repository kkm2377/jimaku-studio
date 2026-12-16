import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from app import config
from app.services import cloud_storage
from scripts import migrate_drive_audio


def test_old_jimaku_wav_only_is_trashed():
    files = MagicMock()
    service = MagicMock()
    service.files.return_value = files
    files.list.return_value.execute.side_effect = [
        {"files": [{"id": "audio"}]},
        {"files": [
            {"id": "old", "name": "20261001_120000_abcdef.wav", "createdTime": "2026-10-01T00:00:00Z", "modifiedTime": "2026-10-01T00:00:00Z"},
            {"id": "new", "name": "20261001_120001_abcdef.wav", "createdTime": "2026-10-01T00:00:00Z", "modifiedTime": "2026-12-01T00:00:00Z"},
            {"id": "other", "name": "personal.wav", "createdTime": "2026-10-01T00:00:00Z", "modifiedTime": "2026-10-01T00:00:00Z"},
        ]},
    ]
    with patch.object(cloud_storage, "_drive_api_call", side_effect=lambda fn: fn(service)):
        result = cloud_storage.trash_expired_audio({"root"}, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert result == ["20261001_120000_abcdef.wav"]
    files.update.assert_called_once_with(fileId="old", body={"trashed": True}, fields="id,trashed")


NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def _wav(file_id, name, modified, *, created="2026-12-11"):
    return {
        "id": file_id,
        "name": name,
        "size": "12",
        "createdTime": f"{created}T00:00:00Z",
        "modifiedTime": f"{modified}T00:00:00Z",
    }


def test_primary_retention_uses_modified_time_and_accepts_video_and_custom_ids():
    video = _wav("video", "video_20261007_055301_6a6316.wav", "2026-10-07")
    custom = _wav("custom", "20261017_163210_ep0111.wav", "2026-10-17")
    recent = _wav("recent", "20261209_141251_b54b7f.wav", "2026-12-09")
    personal = _wav("personal", "personal.wav", "2026-10-01")
    service = MagicMock()
    files = service.files.return_value
    files.list.return_value.execute.side_effect = [
        {"files": [{"id": "audio"}]},
        {"files": [video, custom, recent, personal]},
    ]

    with patch.object(cloud_storage, "_drive_api_call", side_effect=lambda fn: fn(service)):
        assert cloud_storage.trash_expired_audio({"root"}, now=NOW) == [video["name"], custom["name"]]

    assert files.update.call_args_list == [
        call(fileId=file_id, body={"trashed": True}, fields="id,trashed")
        for file_id in ("video", "custom")
    ]


def test_dedicated_retention_lists_folder_directly_and_never_opens_browser(tmp_path, monkeypatch):
    token = tmp_path / "gdrive_audio_token.json"
    monkeypatch.setattr(cloud_storage, "_AUDIO_TOKEN_PATH", token)
    monkeypatch.setattr(config.settings, "gdrive_audio_folder_id", "private-audio")
    service = MagicMock()
    files = service.files.return_value
    old = _wav("old", "20261017_163210_ep0111.wav", "2026-10-17")
    recent = _wav("recent", "20261209_141251_b54b7f.wav", "2026-12-09")
    files.list.return_value.execute.side_effect = [
        {"files": [recent], "nextPageToken": "page-2"},
        {"files": [old]},
    ]

    with patch.object(cloud_storage, "_drive_api_call", side_effect=lambda fn, **_: fn(service)) as api:
        assert cloud_storage.trash_expired_audio_in_audio_drive(now=NOW) == []
        api.assert_not_called()
        token.touch()
        assert cloud_storage.trash_expired_audio_in_audio_drive(now=NOW) == [old["name"]]
        assert all(entry.kwargs == {"token_path": token, "interactive": False} for entry in api.call_args_list)

    assert [c.kwargs["q"] for c in files.list.call_args_list] == ["'private-audio' in parents and trashed=false"] * 2
    assert files.list.call_args.kwargs["pageToken"] == "page-2"
    files.update.assert_called_once_with(fileId="old", body={"trashed": True}, fields="id,trashed")


@pytest.mark.parametrize("dedicated", [True, False])
def test_upload_audio_uses_private_dedicated_drive_or_primary_fallback(tmp_path, monkeypatch, dedicated):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"audio")
    token = tmp_path / "gdrive_audio_token.json"
    monkeypatch.setattr(cloud_storage, "_AUDIO_TOKEN_PATH", token)
    monkeypatch.setattr(config.settings, "gdrive_enabled", True)
    monkeypatch.setattr(config.settings, "gdrive_folder_id", "primary-root")
    monkeypatch.setattr(config.settings, "gdrive_audio_folder_id", "private-audio")
    if dedicated:
        token.touch()
    service = MagicMock()
    files = service.files.return_value
    files.list.return_value.execute.return_value = {"files": []}
    files.create.return_value.execute.return_value = {"id": "uploaded"}

    with (
        patch.object(cloud_storage, "_drive_api_call", side_effect=lambda fn, **_: fn(service)) as api,
        patch.object(cloud_storage, "_ensure_folder_structure", return_value={"audio": "primary-audio"}) as folders,
        patch.object(cloud_storage, "_share_file") as share,
    ):
        assert cloud_storage.upload_audio_file("session", audio, "per-session-root") == cloud_storage._get_download_url("uploaded")

    body = files.create.call_args.kwargs["body"]
    assert body == {"name": "session.wav", "parents": ["private-audio" if dedicated else "primary-audio"]}
    if dedicated:
        folders.assert_not_called()
        share.assert_not_called()
        assert api.call_args.kwargs == {"token_path": token, "interactive": False}
    else:
        folders.assert_called_once_with("per-session-root")
        share.assert_called_once_with("uploaded")
        assert api.call_args.kwargs == {}


def test_drive_config_round_trip_and_preserves_audio_folder(tmp_path, monkeypatch):
    path = tmp_path / "gdrive_config.json"
    monkeypatch.setattr(config, "_GDRIVE_CONFIG_PATH", path)
    monkeypatch.setattr(config.settings, "gdrive_enabled", False)
    monkeypatch.setattr(config.settings, "gdrive_folder_id", "")
    monkeypatch.setattr(config.settings, "gdrive_audio_folder_id", "")
    path.write_text(json.dumps({"gdrive_enabled": True, "gdrive_folder_id": "primary"}))
    config._load_gdrive_config()
    assert config.settings.gdrive_audio_folder_id == ""

    config.settings.gdrive_audio_folder_id = "private-audio"
    config.save_gdrive_config()
    assert json.loads(path.read_text()) == {
        "gdrive_enabled": True,
        "gdrive_folder_id": "primary",
        "gdrive_audio_folder_id": "private-audio",
    }

    config.settings.gdrive_audio_folder_id = ""
    config.settings.gdrive_folder_id = "new-primary"
    config.save_gdrive_config()
    config._load_gdrive_config()
    assert config.settings.gdrive_enabled is True
    assert config.settings.gdrive_folder_id == "new-primary"
    assert config.settings.gdrive_audio_folder_id == "private-audio"

    config.save_gdrive_config(gdrive_audio_folder_id="")
    config._load_gdrive_config()
    assert config.settings.gdrive_audio_folder_id == ""


def test_service_cache_and_reconnect_keep_tokens_separate(tmp_path, monkeypatch):
    primary = tmp_path / "primary.json"
    audio = tmp_path / "audio.json"
    primary.touch()
    audio.touch()
    monkeypatch.setattr(cloud_storage, "_TOKEN_PATH", primary)
    monkeypatch.setattr(cloud_storage, "_drive_service_local", threading.local())

    with (
        patch("google.oauth2.credentials.Credentials.from_authorized_user_file") as load,
        patch("googleapiclient.discovery.build", side_effect=lambda *args, **kwargs: object()) as build,
    ):
        primary_service = cloud_storage._get_service()
        audio_service = cloud_storage._get_service(audio, interactive=False)
        action = MagicMock(side_effect=[BrokenPipeError(), "reconnected"])
        assert cloud_storage._drive_api_call(action, token_path=audio, interactive=False) == "reconnected"
        assert cloud_storage._get_service() is primary_service
        assert action.call_args_list == [call(audio_service), call(cloud_storage._get_service(audio))]
        assert action.call_args.args[0] is not audio_service
        assert load.call_args_list == [call(str(path.resolve()), cloud_storage.SCOPES) for path in (primary, audio, audio)]
        assert build.call_count == 3


@pytest.mark.parametrize("token_contents", [None, "[]"])
def test_noninteractive_drive_rejects_missing_or_malformed_token(tmp_path, token_contents):
    token = tmp_path / "audio-token.json"
    if token_contents is not None:
        token.write_text(token_contents)
    with (
        patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config") as oauth,
        pytest.raises(RuntimeError, match="audio-token.json"),
    ):
        cloud_storage._get_service(token, interactive=False)
    oauth.assert_not_called()


def test_migration_auth_rejects_wrong_account_and_keeps_token_private(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "GDRIVE_CLIENT_CONFIG_JSON",
        json.dumps({"installed": {"client_id": "test.apps.googleusercontent.com", "client_secret": "test-secret"}}),
    )
    token = tmp_path / "audio-token.json"
    path = tmp_path / "gdrive_config.json"
    old_config = {"gdrive_enabled": True, "gdrive_folder_id": "primary"}
    path.write_text(json.dumps(old_config))
    monkeypatch.setattr(cloud_storage, "_AUDIO_TOKEN_PATH", token)
    monkeypatch.setattr(config, "_GDRIVE_CONFIG_PATH", path)
    for field in (*old_config, "gdrive_audio_folder_id"):
        monkeypatch.setattr(config.settings, field, getattr(config.settings, field))
    service = MagicMock()
    service.about.return_value.get.return_value.execute.return_value = {"user": {"emailAddress": "Audio@example.com"}}
    service.files.return_value.list.return_value.execute.return_value = {"files": [{"id": "audio-folder"}]}
    args = ["--auth", "--expected-email"]

    with (
        patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config") as oauth,
        patch("googleapiclient.discovery.build", return_value=service),
    ):
        oauth.return_value.run_local_server.return_value.to_json.return_value = "{}"
        assert migrate_drive_audio.main([*args, "other@example.com"]) == 1
        assert not token.exists()
        assert json.loads(path.read_text()) == old_config
        service.files.assert_not_called()
        assert migrate_drive_audio.main([*args, "audio@EXAMPLE.com"]) == 0

    assert token.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text()) == {**old_config, "gdrive_audio_folder_id": "audio-folder"}


def test_migration_dry_run_and_streaming_copy_verify_size(capsys):
    item = _wav("old", "20261017_163210_ep0111.wav", "2026-10-17")
    source, destination = MagicMock(), MagicMock()
    files = destination.files.return_value
    files.create.return_value.execute.return_value = {**item, "id": "copied"}
    matches = {}

    assert migrate_drive_audio._copy_all(source, destination, "audio", [item], matches, dry_run=True) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[0])["pending"] == 1
    source.files.assert_not_called()
    destination.files.assert_not_called()

    download_paths = []

    def make_download(target, _request):
        download_paths.append(Path(target.name))
        target.write(b"123456789012")
        return MagicMock(next_chunk=MagicMock(return_value=(None, True)))

    with patch("googleapiclient.http.MediaIoBaseDownload", side_effect=make_download):
        assert migrate_drive_audio._copy_all(source, destination, "audio", [item], matches, dry_run=False) == 0

    assert len(download_paths) == 1 and not download_paths[0].exists()
    assert files.create.call_args.kwargs["body"]["modifiedTime"] == item["modifiedTime"]
    assert files.create.call_args.kwargs["media_body"].resumable()
    assert migrate_drive_audio._copy_all(source, destination, "audio", [item], matches, dry_run=False) == 0
    files.create.assert_called_once()


def test_copy_cli_scans_primary_and_session_folders(monkeypatch, capsys):
    source, destination = MagicMock(), MagicMock()
    source.about.return_value.get.return_value.execute.return_value = {"user": {"emailAddress": "source@example.com"}}
    destination.about.return_value.get.return_value.execute.return_value = {"user": {"emailAddress": "audio@example.com"}}
    monkeypatch.setattr(config.settings, "gdrive_folder_id", "primary-root")
    monkeypatch.setattr(config.settings, "gdrive_audio_folder_id", "dedicated")
    (config.settings.data_dir / "sessions.json").write_text(json.dumps({
        "session-a": {"gdrive_target_folder": "custom-root"},
        "session-b": {"gdrive_target_folder": "primary-root"},
    }))
    current = _wav("current", "20261209_141251_b54b7f.wav", "2026-12-09")
    historical = _wav("historical", "video_20261007_055301_6a6316.wav", "2026-10-07")
    legacy = _wav("legacy", "20261017_163210_ep0111.wav", "2026-10-17")
    source.files.return_value.list.return_value.execute.side_effect = [
        {"files": [{"id": "custom-audio"}]},
        {"files": [{"id": "custom-recordings"}]},
        {"files": [{"id": "primary-audio"}]},
        {"files": []},
        {"files": [historical, _wav("personal", "personal.wav", "2026-10-01")]},
        {"files": [legacy]},
        {"files": [current]},
    ]
    destination.files.return_value.list.return_value.execute.return_value = {
        "files": [
            {**current, "id": "current-copy"},
            {**historical, "id": "historical-copy"},
            {**legacy, "id": "legacy-copy"},
        ],
    }

    with (
        patch.object(cloud_storage, "is_audio_drive_configured", return_value=True),
        patch.object(cloud_storage, "_get_service", side_effect=[source, destination]) as get_service,
    ):
        assert migrate_drive_audio.main(["--copy", "--dry-run"]) == 0
    assert get_service.call_args_list == [
        call(cloud_storage._TOKEN_PATH, interactive=False), call(cloud_storage._AUDIO_TOKEN_PATH, interactive=False),
    ]
    summary = json.loads(capsys.readouterr().out.splitlines()[1])
    assert summary["total"] == summary["already_synced"] == summary["verified"] == 3
    assert summary["copied"] == summary["failed"] == 0


@pytest.mark.parametrize("trash_only", [True, False])
def test_migration_deletes_only_after_all_copies_are_verified(trash_only):
    old = _wav("old", "20261017_163210_ep0111.wav", "2026-10-17")
    recent = _wav("recent", "20261209_141251_b54b7f.wav", "2026-12-09")
    source, destination = MagicMock(), MagicMock()
    source_files = source.files.return_value
    old_copy = {**old, "id": "old-copy", "parents": ["audio"]}
    matches = {(old["name"], 12): old_copy}

    with pytest.raises(RuntimeError, match="모든 복사본 검증"):
        migrate_drive_audio._delete_verified(source, destination, "audio", [old, recent], matches, trash_only=trash_only)
    source.files.assert_not_called()

    source_files.get.return_value.execute.return_value = old
    destination.files.return_value.get.return_value.execute.return_value = old_copy
    assert migrate_drive_audio._delete_verified(source, destination, "audio", [old], matches, trash_only=trash_only) == 0
    if trash_only:
        source_files.update.assert_called_once_with(fileId="old", body={"trashed": True}, fields="id,trashed")
        source_files.delete.assert_not_called()
    else:
        source_files.delete.assert_called_once_with(fileId="old")
        source_files.update.assert_not_called()
