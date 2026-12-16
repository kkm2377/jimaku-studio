from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.config import settings
from app.services import cloud_storage


class OAuthClientConfigTests(unittest.TestCase):
    """Drive 로그인 클라이언트는 환경 변수로 주입하며 개인 키를 내장하지 않습니다."""

    def test_requires_env_config_without_embedded_secret(self) -> None:
        self.assertIsNone(cloud_storage._EMBEDDED_CLIENT_CONFIG)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GDRIVE_CLIENT_CONFIG_JSON", None)
            with self.assertRaises(RuntimeError):
                cloud_storage._client_config()

    def test_env_override_wins(self) -> None:
        override = {"installed": {
            "client_id": "own.apps.googleusercontent.com",
            "client_secret": "own-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }}
        with patch.dict(os.environ, {"GDRIVE_CLIENT_CONFIG_JSON": json.dumps(override)}):
            self.assertEqual(
                cloud_storage._client_config()["installed"]["client_id"],
                "own.apps.googleusercontent.com",
            )

    def test_broken_override_raises_clear_error(self) -> None:
        for raw in ("not-json", '{"foo": 1}', "[]"):
            with patch.dict(os.environ, {"GDRIVE_CLIENT_CONFIG_JSON": raw}):
                with self.assertRaises(RuntimeError, msg=raw):
                    cloud_storage._client_config()


class MetadataUploadTests(unittest.TestCase):
    def test_isolated_edition_does_not_replace_other_devices_metadata(self):
        existing = {"original": {"title":"remote title", "status":"done", "files":{"ja":"original"}}}
        sessions = {"original": {"title":"stale local title", "status":"done"},
                    "improved": {"title":"개선판", "status":"done", "gdrive_files":{"ja":"improved"}}}
        with (patch.object(settings, "gdrive_enabled", True),
              patch("app.routers.recording.get_sessions", return_value=sessions),
              patch.object(cloud_storage, "_fetch_existing_metadata", return_value=dict(existing)),
              patch.object(cloud_storage, "_upload_or_update_file", return_value="metadata") as upload):
            cloud_storage.upload_metadata("folder", include_session_id="improved", only_session_id="improved")
        result = json.loads(upload.call_args.args[2])
        self.assertEqual(result["original"], existing["original"])
        self.assertEqual(result["improved"]["files"]["ja"], "improved")

    def test_remote_read_failure_is_not_an_empty_catalog(self) -> None:
        with patch.object(cloud_storage, "_drive_api_call", side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                cloud_storage._fetch_existing_metadata("folder-id")
            with self.assertRaises(RuntimeError):
                cloud_storage._fetch_drive_json("presets.json", "folder-id")

    def test_remote_malformed_catalog_is_not_empty(self) -> None:
        service = MagicMock()
        service.files().list().execute.return_value = {"files": [{"id": "existing"}]}
        service.files().get_media().execute.return_value = b"[]"
        with patch.object(cloud_storage, "_drive_api_call", side_effect=lambda fn: fn(service)):
            with self.assertRaises(ValueError):
                cloud_storage._fetch_existing_metadata("folder-id")
            with self.assertRaises(ValueError):
                cloud_storage._fetch_drive_json("presets.json", "folder-id")

    def test_metadata_read_failure_does_not_overwrite_remote(self) -> None:
        with (patch.object(settings, "gdrive_enabled", True),
              patch("app.routers.recording.get_sessions", return_value={}),
              patch.object(cloud_storage, "_fetch_existing_metadata", side_effect=RuntimeError("offline")),
              patch.object(cloud_storage, "_upload_or_update_file") as upload):
            cloud_storage.upload_metadata("folder-id")
        upload.assert_not_called()

    def test_uploaded_srt_does_not_include_internal_metadata_header(self) -> None:
        uploaded: dict[str, str] = {}

        def capture_upload(name: str, parent_id: str, content: str, mime_type: str) -> str:
            uploaded["content"] = content
            return "subtitle-file-id"

        with tempfile.TemporaryDirectory() as tmp_dir:
            ko_path = Path(tmp_dir) / "sample.srt"
            ko_path.write_text(
                ";; JIMAKU_META: {\"title\": \"internal\"}\n\n"
                "1\n00:00:00,000 --> 00:00:01,000\n안녕\n",
                encoding="utf-8",
            )
            with (
                patch.object(settings, "gdrive_enabled", True),
                patch.object(settings, "gdrive_folder_id", "folder-id"),
                patch.object(
                    cloud_storage,
                    "_ensure_folder_structure",
                    return_value={"ko": "ko-folder", "ja": "ja-folder"},
                ),
                patch.object(
                    cloud_storage,
                    "_upload_or_update_file",
                    side_effect=capture_upload,
                ),
                patch.object(cloud_storage, "_share_file"),
            ):
                cloud_storage.upload_subtitles("session-1", ko_path, None)

        self.assertTrue(uploaded["content"].startswith("1\n"))
        self.assertNotIn("JIMAKU_META", uploaded["content"])

    def test_upload_language_subtitles_uploads_dual_folder(self) -> None:
        uploaded_parents: dict[str, str] = {}

        def capture_upload(name: str, parent_id: str, content: str, mime_type: str) -> str:
            uploaded_parents[name] = parent_id
            return f"id-{name}"

        with tempfile.TemporaryDirectory() as tmp_dir:
            dual_path = Path(tmp_dir) / "session-1.srt"
            dual_path.write_text("1\n00:00:00,000 --> 00:00:01,000\n안녕\nこんにちは\n", encoding="utf-8")
            with (
                patch.object(settings, "gdrive_enabled", True),
                patch.object(settings, "gdrive_folder_id", "folder-id"),
                patch.object(
                    cloud_storage,
                    "_ensure_folder_structure",
                    return_value={"ko": "ko-folder", "ja": "ja-folder", "dual": "dual-folder"},
                ),
                patch.object(
                    cloud_storage,
                    "_upload_or_update_file",
                    side_effect=capture_upload,
                ),
                patch.object(cloud_storage, "_get_download_url", return_value="https://drive.google.com/dual"),
            ):
                urls = cloud_storage.upload_language_subtitles("session-1", {"dual": dual_path})

        self.assertIn("dual", urls)
        self.assertEqual(uploaded_parents.get("session-1.srt"), "dual-folder")

    def test_pipeline_sync_forces_just_uploaded_session_into_metadata(self) -> None:
        session_id = "20260721_221336_6313a9"
        sessions = {
            session_id: {
                "status": "translating",
                "gdrive_target_folder": "folder-id",
            }
        }
        download_urls = {
            "ko": "https://drive.google.com/ko",
            "ja": "https://drive.google.com/ja",
        }

        with (
            patch.object(settings, "gdrive_enabled", True),
            patch("app.routers.recording.get_sessions", return_value=sessions),
            patch("app.routers.recording._save_sessions") as save_sessions,
            patch.object(cloud_storage, "upload_subtitles", return_value=download_urls),
            patch.object(cloud_storage, "upload_metadata") as upload_metadata,
        ):
            cloud_storage.sync_after_pipeline(session_id, None, None)

        self.assertEqual(sessions[session_id]["gdrive_files"], download_urls)
        save_sessions.assert_called_once_with()
        upload_metadata.assert_called_once_with(
            "folder-id",
            include_session_id=session_id,
        )

    def test_just_uploaded_session_is_included_before_done_status(self) -> None:
        session_id = "20260721_221336_6313a9"
        sessions = {
            session_id: {
                "title": "15. 하트시그널 시즌5 15화 | TVING",
                "status": "translating",
                "gdrive_files": {
                    "ko": "https://drive.google.com/ko",
                    "ja": "https://drive.google.com/ja",
                },
            }
        }
        uploaded: dict[str, str] = {}

        def capture_upload(name: str, parent_id: str, content: str, mime_type: str) -> str:
            uploaded["content"] = content
            return "metadata-file-id"

        with (
            patch.object(settings, "gdrive_enabled", True),
            patch.object(settings, "gdrive_folder_id", "folder-id"),
            patch("app.routers.recording.get_sessions", return_value=sessions),
            patch.object(cloud_storage, "_fetch_existing_metadata", return_value={}),
            patch.object(cloud_storage, "_upload_or_update_file", side_effect=capture_upload),
        ):
            cloud_storage.upload_metadata(
                "folder-id",
                include_session_id=session_id,
            )

        metadata = json.loads(uploaded["content"])
        self.assertIn(session_id, metadata)
        self.assertEqual(metadata[session_id]["status"], "done")
        self.assertEqual(metadata[session_id]["files"], sessions[session_id]["gdrive_files"])

    def test_unfinished_session_is_still_excluded_from_periodic_metadata_upload(self) -> None:
        sessions = {"unfinished": {"status": "translating"}}
        uploaded: dict[str, str] = {}

        def capture_upload(name: str, parent_id: str, content: str, mime_type: str) -> str:
            uploaded["content"] = content
            return "metadata-file-id"

        with (
            patch.object(settings, "gdrive_enabled", True),
            patch.object(settings, "gdrive_folder_id", "folder-id"),
            patch("app.routers.recording.get_sessions", return_value=sessions),
            patch.object(cloud_storage, "_fetch_existing_metadata", return_value={}),
            patch.object(cloud_storage, "_upload_or_update_file", side_effect=capture_upload),
        ):
            cloud_storage.upload_metadata("folder-id")

        self.assertEqual(
            json.loads(uploaded["content"]),
            {"_jimaku": {"schema_version": 1, "shared_folder_id": "folder-id"}},
        )


class ContextPresetSyncTests(unittest.TestCase):
    def test_newer_tombstone_prevents_deleted_preset_resurrection(self) -> None:
        old_local = {
            "id": "더 타임 호텔", "name": "더 타임 호텔",
            "contextHint": "예전 힌트", "labels": "#예전",
            "updatedAt": 100, "deletedAt": None,
        }
        deleted_remote = {**old_local, "updatedAt": 200, "deletedAt": 200}

        merged = cloud_storage.merge_context_preset_records([old_local], [deleted_remote])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["deletedAt"], 200)

    def test_sync_merges_remote_and_local_before_upload(self) -> None:
        remote = {"schema_version": 1, "presets": [{
            "id": "remote", "name": "원격", "contextHint": "원격 힌트",
            "labels": "", "updatedAt": 20, "deletedAt": None,
        }]}
        local = [{
            "id": "local", "name": "로컬", "contextHint": "로컬 힌트",
            "labels": "", "updatedAt": 30, "deletedAt": None,
        }]
        uploaded: dict[str, str] = {}

        def capture_upload(name: str, parent_id: str, content: str, mime_type: str) -> str:
            uploaded.update(name=name, parent_id=parent_id, content=content, mime_type=mime_type)
            return "preset-file-id"

        with (
            patch.object(cloud_storage, "_fetch_drive_json", return_value=remote),
            patch.object(cloud_storage, "_upload_or_update_file", side_effect=capture_upload),
        ):
            result = cloud_storage.sync_context_presets("folder-id-123", local)

        self.assertEqual(uploaded["name"], "jimaku-presets.json")
        self.assertEqual(uploaded["parent_id"], "folder-id-123")
        self.assertEqual(uploaded["mime_type"], "application/json")
        self.assertEqual({item["id"] for item in result["presets"]}, {"local", "remote"})
        self.assertEqual(
            {item["id"] for item in json.loads(uploaded["content"])["presets"]},
            {"local", "remote"},
        )

    def test_sync_does_not_overwrite_drive_when_remote_read_fails(self) -> None:
        with (
            patch.object(cloud_storage, "_fetch_drive_json", side_effect=RuntimeError("temporary")),
            patch.object(cloud_storage, "_upload_or_update_file") as upload,
        ):
            with self.assertRaises(RuntimeError):
                cloud_storage.sync_context_presets("folder-id-123", [])

        upload.assert_not_called()

    def test_metadata_file_id_resolves_to_parent_folder(self) -> None:
        request = unittest.mock.MagicMock()
        request.execute.return_value = {
            "id": "metadata-file-id",
            "mimeType": "application/json",
            "parents": ["root-folder-id"],
        }
        service = unittest.mock.MagicMock()
        service.files.return_value.get.return_value = request
        with patch.object(cloud_storage, "_get_service", return_value=service):
            resolved = cloud_storage.resolve_drive_folder_id("metadata-file-id")

        self.assertEqual(resolved, "root-folder-id")


if __name__ == "__main__":
    unittest.main()
