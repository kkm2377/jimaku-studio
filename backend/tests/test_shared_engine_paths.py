"""공유 엔진 경로 및 파이프라인 엔진 조합 회귀 테스트."""

import asyncio
import unittest
from unittest.mock import patch

from app.config import settings
from app.services.pipeline_stages.translation_stage import (
    create_translation_engine,
    create_translation_fallback_engine,
)
from app.services.review.factory import create_review_engine


class TranslationEnginePathsTests(unittest.TestCase):
    """번역·보조·교정 엔진 생성 경로가 안정적으로 동작하는지 검증합니다."""

    def setUp(self):
        self._orig = (
            settings.translation_engine,
            settings.review_engine,
            settings.whisper_model_size,
        )

    def tearDown(self):
        (
            settings.translation_engine,
            settings.review_engine,
            settings.whisper_model_size,
        ) = self._orig

    def test_ollama_still_selectable(self):
        settings.translation_engine = "ollama"
        engine = create_translation_engine(src_lang="ko", tgt_lang="ja", config={})
        self.assertEqual(type(engine).__name__, "OllamaTranslationEngine")

    def test_fallback_engine_for_context_keeps_working(self):
        """교정 컨텍스트용 보조 엔진은 지원하는 타깃 언어일 때만 나옵니다."""
        settings.translation_engine = "google_cloud_nmt"
        engine = create_translation_fallback_engine(
            src_lang="ko", tgt_lang="ja", config={}
        )
        self.assertIsNotNone(engine)
        self.assertIsNone(
            create_translation_fallback_engine(src_lang="ko", tgt_lang="en", config={})
        )

    def test_fallback_engine_supports_korean_target(self):
        """일본어→한국어 실시간 번역도 보조 안전망을 쓸 수 있어야 합니다."""
        engine = create_translation_fallback_engine(
            src_lang="ja", tgt_lang="ko", config={}
        )
        self.assertEqual(type(engine).__name__, "LazyTranslationFallbackEngine")
        self.assertEqual(engine.model, settings.ollama_review_model)

    def test_fallback_engine_is_not_built_until_it_is_actually_used(self):
        from app.services.translation.base import translate_text_batch_with_recovery

        settings.translation_engine = "google_cloud_nmt"
        fallback = create_translation_fallback_engine(
            src_lang="ko", tgt_lang="ja", config={}
        )
        self.assertEqual(type(fallback).__name__, "LazyTranslationFallbackEngine")
        self.assertFalse(getattr(fallback, "is_created", False))

        class _CleanEngine:
            def __init__(self):
                self.calls = 0

            async def translate_batch(self, texts):
                self.calls += 1
                return [f"訳{index}" for index, _ in enumerate(texts)]

            async def aclose(self):
                return None

        primary = _CleanEngine()
        translated = asyncio.run(
            translate_text_batch_with_recovery(
                primary,
                ["안녕하세요", "감사합니다"],
                fallback_engine=fallback,
            )
        )
        self.assertEqual(len(translated), 2)
        self.assertFalse(getattr(fallback, "is_created", False))

    def test_fallback_engine_is_built_when_primary_batch_fails(self):
        from app.services.translation.base import translate_text_batch_with_recovery

        settings.translation_engine = "google_cloud_nmt"
        fallback = create_translation_fallback_engine(
            src_lang="ko", tgt_lang="ja", config={"ollama_review_model": "test-model"}
        )

        class _BrokenEngine:
            async def translate_batch(self, texts):
                raise RuntimeError("주 엔진 불가")

        class _StubOllama:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            async def translate_batch(self, texts):
                return [f"復旧{index}" for index, _ in enumerate(texts)]

            async def aclose(self):
                return None

        with patch("app.services.translation.ollama.OllamaTranslationEngine", _StubOllama):
            translated = asyncio.run(
                translate_text_batch_with_recovery(
                    _BrokenEngine(),
                    ["안녕하세요"],
                    fallback_engine=fallback,
                )
            )
        self.assertEqual(translated, ["復旧0"])
        self.assertTrue(getattr(fallback, "is_created", False))

    def test_lazy_fallback_aclose_before_creation(self):
        from app.services.pipeline_stages.translation_stage import (
            LazyTranslationFallbackEngine,
        )

        def _explode():
            raise AssertionError("만들어선 안 됩니다")

        lazy = LazyTranslationFallbackEngine(_explode, model="gemma-test")
        asyncio.run(lazy.aclose())
        self.assertFalse(lazy.is_created)
        self.assertEqual(lazy.model, "gemma-test")

    def test_review_engine_uses_ollama(self):
        orig = settings.review_engine
        try:
            settings.review_engine = "ollama"
            engine = create_review_engine({})
            self.assertEqual(type(engine).__name__, "OllamaReviewEngine")
        finally:
            settings.review_engine = orig


class LiveTranslationEngineTests(unittest.TestCase):
    """넷플릭스·티빙 실시간 번역 엔진 선택 회귀 테스트."""

    def setUp(self):
        self._orig = (settings.translation_engine, settings.review_engine)

    def tearDown(self):
        settings.translation_engine, settings.review_engine = self._orig

    def _engine(self, mode):
        from app.services.live_translation import create_translation_engines

        return create_translation_engines(mode, "ko", "ja", context_hint="")[0]

    def test_api_mode_is_rejected(self):
        from app.services.live_translation import ENGINE_API

        with self.assertRaises(ValueError):
            self._engine(ENGINE_API)

    def test_live_translation_follows_server_cloud_translation_setting(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from google.oauth2 import service_account
        from app.services.live_translation import ENGINE_LOCAL

        fake_creds = MagicMock(spec=service_account.Credentials)
        fake_creds.service_account_email = "sa@demo-proj.iam.gserviceaccount.com"
        fake_creds.with_quota_project.return_value = fake_creds

        with tempfile.TemporaryDirectory() as tmpdir:
            cred_file = Path(tmpdir) / "adc.json"
            cred_file.write_text('{"type":"service_account"}', encoding="utf-8")
            with (
                patch.object(settings, "translation_engine", "google_cloud_nmt"),
                patch.object(settings, "google_cloud_translation_project", "demo-proj"),
                patch.object(settings, "google_cloud_translation_credentials", str(cred_file)),
                patch("google.auth.load_credentials_from_file", return_value=(fake_creds, "demo-proj")),
            ):
                from app.services.live_translation import create_translation_engines
                engine, fallback = create_translation_engines(ENGINE_LOCAL, "ko", "ja", context_hint="")
                self.assertEqual(type(engine).__name__, "GoogleCloudNmtEngine")
                self.assertIsNone(fallback)

        with patch.object(settings, "translation_engine", "ollama"):
            engine = self._engine(ENGINE_LOCAL)
            self.assertEqual(type(engine).__name__, "OllamaTranslationEngine")

    def test_removed_engine_name_does_not_crash(self):
        from app.services.live_translation import ENGINE_LOCAL

        for stale in ("turboquant", "gemini", "존재하지않는엔진"):
            settings.translation_engine = stale
            engine = self._engine(ENGINE_LOCAL)
            self.assertEqual(type(engine).__name__, "OllamaTranslationEngine")

    def test_modes_exist(self):
        from app.services import live_translation as lt

        self.assertTrue(hasattr(lt, "ENGINE_LOCAL"))
        self.assertTrue(hasattr(lt, "ENGINE_API"))


class SubtitleConversionJobTests(unittest.TestCase):
    """외부 SRT 이중 언어 변환은 공유 번역 엔진을 씁니다."""

    def test_module_imports_and_exposes_lifecycle(self):
        from app.services import subtitle_conversion_jobs as scj

        self.assertTrue(hasattr(scj, "recover_subtitle_conversion_jobs"))
        self.assertTrue(hasattr(scj, "stop_subtitle_conversion_jobs"))

    def test_uses_shared_translation_engine(self):
        import inspect

        from app.services import subtitle_conversion_jobs as scj

        source = inspect.getsource(scj)
        self.assertIn("create_translation_engine", source)

    def test_recovery_is_safe_when_no_jobs_exist(self):
        from app.services import subtitle_conversion_jobs as scj

        self.assertIsInstance(scj.recover_subtitle_conversion_jobs(), (int, list))


class PipelineResourceTimeoutTests(unittest.TestCase):
    """공유 락 대기에 상한이 있는지 확인합니다 (행걸림 방지)."""

    def test_both_waits_are_bounded(self):
        from app.services import pipeline_runtime

        self.assertGreater(settings.pipeline_resource_wait_timeout_seconds, 0)
        self.assertGreater(settings.pipeline_lock_max_wait_seconds, 0)
        self.assertTrue(hasattr(pipeline_runtime, "PipelineLockTimeoutError"))


class EngineCombinationValidationTests(unittest.TestCase):
    """번역·교정 엔진 조합 검증 테스트."""

    def _req(self, **kw):
        from app.models.schemas import ConfigUpdateRequest

        return ConfigUpdateRequest(**kw)

    def test_matching_engines_are_accepted(self):
        from app.routers.subtitles import _reject_incoherent_engine_update

        _reject_incoherent_engine_update(
            self._req(translation_engine="ollama", review_mode="ollama")
        )
        _reject_incoherent_engine_update(
            self._req(translation_engine="google_cloud_nmt", review_mode="ollama")
        )

    def test_mismatched_engines_are_rejected(self):
        from fastapi import HTTPException
        from app.routers.subtitles import _reject_incoherent_engine_update

        with (
            patch.object(settings, "review_enabled", True),
            patch.object(settings, "translation_engine", "other"),
            self.assertRaises(HTTPException) as ctx,
        ):
            _reject_incoherent_engine_update(self._req(review_mode="ollama"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("함께 맞춰주세요", ctx.exception.detail)

    def test_disabling_review_exempts_inactive_engine_pair(self):
        from app.routers.subtitles import _reject_incoherent_engine_update

        _reject_incoherent_engine_update(
            self._req(
                translation_engine="google_cloud_nmt",
                review_mode="ollama",
                review_enabled=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
