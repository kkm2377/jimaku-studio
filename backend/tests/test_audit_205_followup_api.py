"""2.0.5 후속: 서버 API 회귀 테스트 (canceled 상태, 설정 저장 실패 되돌리기, 터보 잔재 제거)."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.models.schemas import ProcessingStatus
from app.routers import recording
from app.services import background_jobs

from .test_incomplete_recording_policy import _TempStore


def _client() -> TestClient:
    return TestClient(app, client=("127.0.0.1", 50000))


ORIGIN = {"origin": "chrome-extension://" + "a" * 32}


class CanceledStatusTests(unittest.TestCase):
    def test_enum_has_canceled(self) -> None:
        self.assertEqual(ProcessingStatus("canceled"), ProcessingStatus.canceled)

    def test_status_api_keeps_canceled(self) -> None:
        sessions = {
            "c1": {
                "status": "canceled",
                "detail": "서버 재시작으로 인해 중단되었습니다.",
                "updated_at": "2026-09-24T00:00:00+00:00",
            }
        }
        with _TempStore(sessions):
            resp = _client().get("/api/status/c1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "canceled")

    def test_recording_list_keeps_canceled(self) -> None:
        sessions = {
            "c2": {
                "status": "canceled",
                "title": "t",
                "updated_at": "2026-09-24T00:00:00+00:00",
            }
        }
        with _TempStore(sessions):
            items = asyncio.run(recording.list_recordings())
        by_id = {item.session_id: item for item in items}
        self.assertEqual(by_id["c2"].status, "canceled")

    def test_canceled_is_terminal_and_not_active(self) -> None:
        self.assertIn("canceled", background_jobs._TERMINAL_SESSION_STATUSES)
        self.assertNotIn("canceled", background_jobs._ACTIVE_PIPELINE_STATUSES)
        self.assertEqual(background_jobs._status_label("canceled"), "취소됨")

    def test_canceled_variant_is_not_shown_as_running(self) -> None:
        sessions = {
            "src": {"title": "원본"},
            "var": {
                "title": "취소된 변형",
                "source_session_id": "src",
                "status": "canceled",
                "created_at": "2026-09-24T00:00:00+00:00",
            },
        }
        sid, title = background_jobs._resolve_display_session("regen_batch", "src", sessions)
        self.assertEqual(sid, "src")
        self.assertEqual(title, "원본")


class ConfigSaveFailureRollbackTests(unittest.TestCase):
    def test_save_failure_returns_500_and_restores_settings(self) -> None:
        before_chunk = settings.audio_chunk_minutes
        before_model = settings.ollama_translation_model
        before_gdrive = settings.gdrive_folder_id
        with patch("app.config.save_runtime_config", side_effect=OSError("/secret/path 디스크 가득")):
            resp = _client().put(
                "/api/config",
                json={
                    "audio_chunk_minutes": before_chunk + 1,
                    "ollama_translation_model": before_model + "-x",
                },
                headers=ORIGIN,
            )
        self.assertEqual(resp.status_code, 500)
        self.assertNotIn("/secret/path", resp.text)
        self.assertIn("저장", resp.json()["detail"])
        self.assertEqual(settings.audio_chunk_minutes, before_chunk)
        self.assertEqual(settings.ollama_translation_model, before_model)
        self.assertEqual(settings.gdrive_folder_id, before_gdrive)

    def test_gdrive_save_failure_restores_settings(self) -> None:
        before = settings.gdrive_folder_id
        with patch("app.config.save_gdrive_config", side_effect=OSError("x")):
            resp = _client().put(
                "/api/config", json={"gdrive_folder_id": before + "zz"}, headers=ORIGIN
            )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(settings.gdrive_folder_id, before)

    def test_successful_save_keeps_new_value(self) -> None:
        before = settings.audio_chunk_minutes
        new_value = before + 1 if before < 60 else before - 1
        try:
            with patch("app.config.save_runtime_config") as saver:
                resp = _client().put(
                    "/api/config", json={"audio_chunk_minutes": new_value}, headers=ORIGIN
                )
            self.assertEqual(resp.status_code, 200)
            saver.assert_called_once()
            self.assertEqual(settings.audio_chunk_minutes, new_value)
        finally:
            settings.audio_chunk_minutes = before


class TurboRemovedTests(unittest.TestCase):
    def test_turbo_token_endpoint_is_gone(self) -> None:
        resp = _client().post(
            "/api/video/turbo-token", json={"gemini_api_key": "AIza"}, headers=ORIGIN
        )
        self.assertIn(resp.status_code, (404, 405))

    def test_config_response_has_no_turbo_keys(self) -> None:
        body = _client().get("/api/config").json()
        self.assertFalse([key for key in body if "turbo" in key])

    def test_video_status_has_no_turbo_used(self) -> None:
        sessions = {"v1": {"status": "done", "title": "t", "src_lang": "ko", "tgt_langs": "ja"}}
        with _TempStore(sessions):
            resp = _client().get("/api/video/status/v1")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("turbo_used", resp.json())

    def test_turbo_flag_is_ignored_on_validation(self) -> None:
        from app.routers import video

        with patch.object(settings, "cloud_only", False), patch.object(settings, "ai_enabled", True):
            result = video._validate_video_request_inputs(src_lang="ko", tgt_langs="ja")
        self.assertEqual(result, ("ko", "ja"))

    def test_upload_ignores_turbo_form_field(self) -> None:
        with patch.object(settings, "cloud_only", False), patch.object(settings, "ai_enabled", True), patch(
            "app.routers.video._register_video_session_and_launch"
        ) as launcher, patch("app.routers.video.locate_local_video", return_value={}):
            resp = _client().post(
                "/api/video/upload",
                files={"file": ("clip.mp4", b"fake", "video/mp4")},
                data={"src_lang": "ko", "tgt_langs": "ja", "turbo_stt_enabled": "true"},
                headers=ORIGIN,
            )
        self.assertEqual(resp.status_code, 200)
        launcher.assert_called_once()
        self.assertNotIn("turbo_stt_enabled", launcher.call_args.kwargs)
        self.assertNotIn("turbo_auth_mode", launcher.call_args.kwargs)
        # 업로드 임시 파일을 실제 녹음 폴더에 남기면 안 됩니다.
        saved = Path(launcher.call_args.kwargs["video_input_path"])
        self.assertFalse(saved.is_relative_to(settings.base_dir / "data"))


if __name__ == "__main__":
    unittest.main()
