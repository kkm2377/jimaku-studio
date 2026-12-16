import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config
from app.models.schemas import ConfigUpdateRequest, RecordingRetryRequest
from app.routers import recording, subtitles


class RuntimeConfigPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "runtime.json"
        self.settings = config.Settings(_env_file=None, ai_enabled=False)
        for target, name, value in (
            (config, "settings", self.settings),
            (subtitles, "settings", self.settings),
            (recording, "settings", self.settings),
            (config, "_RUNTIME_CONFIG_PATH", self.path),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_gdrive_update_preserves_enabled_preference(self):
        original = '{"auto_pipeline_enabled": true, "review_enabled": true}'
        self.path.write_text(original)
        config.enforce_ai_safety()
        with patch.object(config, "save_gdrive_config"), patch.object(subtitles, "_build_config_response"):
            asyncio.run(subtitles.update_config(ConfigUpdateRequest(gdrive_enabled=True)))
        self.assertEqual(self.path.read_text(), original)
        self.assertFalse(self.settings.auto_pipeline_enabled)

    def test_explicit_preference_survives_safety_and_reload(self):
        config.enforce_ai_safety()
        with patch.object(subtitles, "_build_config_response"):
            asyncio.run(subtitles.update_config(ConfigUpdateRequest(auto_pipeline_enabled=True)))
        self.assertTrue(json.loads(self.path.read_text())["auto_pipeline_enabled"])
        self.assertFalse(self.settings.auto_pipeline_enabled)
        self.settings.ai_enabled = True
        config._load_runtime_config()
        self.assertTrue(self.settings.auto_pipeline_enabled)

    def test_corrupt_settings_are_preserved_and_safety_still_applies(self):
        for original in ('{broken', '[]'):
            with self.subTest(original=original):
                for stale in self.path.parent.glob("runtime.json*"):
                    stale.unlink()
                self.path.write_text(original)
                with patch.object(subtitles, "_build_config_response"):
                    asyncio.run(subtitles.update_config(ConfigUpdateRequest(auto_pipeline_enabled=True)))
                # 손상된 파일은 지우지 않고 옆으로 보존하며, 새 설정은 정상 저장됩니다.
                kept = list(self.path.parent.glob("runtime.json.corrupt-*"))
                self.assertEqual([item.read_text() for item in kept], [original])
                self.assertTrue(json.loads(self.path.read_text())["auto_pipeline_enabled"])
                self.assertFalse(self.settings.auto_pipeline_enabled)

    def test_disabled_ai_retry_leaves_ready_session_unchanged(self):
        from fastapi import HTTPException

        session = {"status": "ready", "filename": "test.wav"}
        with patch.object(recording, "_load_sessions"), patch.object(recording, "_sessions", {"test": session}):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(recording.retry_recording_pipeline(RecordingRetryRequest(session_id="test")))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(session["status"], "ready")
