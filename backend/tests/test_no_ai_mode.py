from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import config
from app.config import (
    AI_DISABLED_MESSAGE,
    enforce_ai_safety,
    save_runtime_config,
    settings,
)
from app.main import _readiness_payload
from app.services import pipeline
from app.services.stt.whisper_local import WhisperLocalEngine
from app.services.stt.whisper_mlx import WhisperMLXEngine


class NoAiModeTests(unittest.TestCase):
    def test_local_whisper_default_uses_the_verified_turbo_model(self):
        self.assertEqual(WhisperLocalEngine().model_size, "large-v3-turbo")

    def test_no_ai_mode_forces_model_backed_stages_off(self) -> None:
        guarded_fields = {
            "auto_pipeline_enabled": True,
            "review_enabled": True,
            "vad_enabled": True,
            "demucs_enabled": True,
            "stt_rescue_initial_gap": True,
            "stt_gap_rescue_enabled": True,
        }
        with patch.object(settings, "ai_enabled", False):
            with patch.multiple(settings, **guarded_fields):
                enforce_ai_safety()
                for field in guarded_fields:
                    self.assertFalse(getattr(settings, field), field)

    def test_readiness_is_healthy_without_contacting_ollama(self) -> None:
        with patch.object(settings, "ai_enabled", False):
            payload = asyncio.run(_readiness_payload())

        self.assertTrue(payload["ready"])
        self.assertFalse(payload["ai_enabled"])
        self.assertEqual(payload["required_models"], [])

    def test_pipeline_refuses_before_loading_models(self) -> None:
        with (
            patch.object(settings, "ai_enabled", False),
            self.assertRaisesRegex(RuntimeError, AI_DISABLED_MESSAGE),
        ):
            asyncio.run(pipeline.run_full_pipeline("no-ai", Path("/tmp/no-ai.wav")))

    def test_unrelated_update_does_not_persist_ai_safety_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime_path = Path(tmp_dir) / "runtime_config.json"
            runtime_path.write_text(
                json.dumps({
                    "auto_pipeline_enabled": True,
                    "review_enabled": True,
                    "translation_batch_size": 50,
                }),
                encoding="utf-8",
            )

            with (
                patch.object(config, "_RUNTIME_CONFIG_PATH", runtime_path),
                patch.object(settings, "ai_enabled", False),
                patch.object(settings, "auto_pipeline_enabled", True),
                patch.object(settings, "review_enabled", True),
                patch.object(settings, "translation_batch_size", 75),
            ):
                enforce_ai_safety()
                save_runtime_config({"translation_batch_size"})

            persisted = json.loads(runtime_path.read_text(encoding="utf-8"))
            self.assertTrue(persisted["auto_pipeline_enabled"])
            self.assertTrue(persisted["review_enabled"])
            self.assertEqual(persisted["translation_batch_size"], 75)

    def test_mlx_uses_local_cache_when_downloads_are_disabled(self) -> None:
        # 클라우드 전용 설치에는 huggingface_hub 가 없으므로 가짜 모듈을 넣습니다.
        fake_hf = types.ModuleType("huggingface_hub")
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake_hf.snapshot_download = MagicMock(return_value=tmp_dir)
            snapshot_download = fake_hf.snapshot_download
            with (
                patch.object(settings, "ai_model_downloads_enabled", False),
                patch.dict(sys.modules, {"huggingface_hub": fake_hf}),
            ):
                resolved = WhisperMLXEngine("large-v3")._get_model_path()

        self.assertEqual(resolved, tmp_dir)
        snapshot_download.assert_called_once_with(
            repo_id="mlx-community/whisper-large-v3-mlx",
            local_files_only=True,
        )

    def test_faster_whisper_disables_network_model_lookup(self) -> None:
        # 클라우드 전용 설치에는 faster_whisper 가 없으므로 가짜 모듈을 넣습니다.
        fake_fw = types.ModuleType("faster_whisper")
        model_class = fake_fw.WhisperModel = MagicMock()
        with (
            patch.object(settings, "ai_model_downloads_enabled", False),
            patch.dict(sys.modules, {"faster_whisper": fake_fw}),
        ):
            WhisperLocalEngine("large-v3")._get_model()

        model_class.assert_called_once_with(
            "large-v3",
            device="auto",
            compute_type="auto",
            local_files_only=True,
        )


class DependencyProfileTests(unittest.TestCase):
    def test_core_requirements_exclude_ai_runtimes(self) -> None:
        backend_dir = Path(__file__).resolve().parents[1]
        core = (backend_dir / "requirements-core.txt").read_text(encoding="utf-8").lower()

        for package in ("torch", "demucs", "mlx-whisper", "faster-whisper", "openai"):
            self.assertNotIn(package, core)


if __name__ == "__main__":
    unittest.main()
