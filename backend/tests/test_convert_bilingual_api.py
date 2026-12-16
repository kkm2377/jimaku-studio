from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi.testclient import TestClient
import srt

from app.config import settings
from app.main import app
from app.services import subtitle_conversion_jobs


class FakeTranslationEngine:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False
        self.inputs: list[list[str]] = []

    async def translate_batch(self, texts: list[str]) -> list[str]:
        self.inputs.append(list(texts))
        if self.fail:
            raise RuntimeError("model unavailable")
        return [f"自然な日本語 {index}" for index, _text in enumerate(texts, 1)]

    async def aclose(self) -> None:
        self.closed = True


class ConvertBilingualApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, client=("127.0.0.1", 50000))
        patcher = patch.object(subtitle_conversion_jobs, "wait_for_pipeline_resources", new=AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)
        orig_review = (settings.review_enabled, settings.review_engine)
        settings.review_enabled = False
        self.addCleanup(lambda: setattr(settings, "review_enabled", orig_review[0]))
        self.addCleanup(lambda: setattr(settings, "review_engine", orig_review[1]))

    def _wait_for_job(self, job_id: str) -> dict:
        for _attempt in range(100):
            response = self.client.get(f"/api/subtitle-conversions/{job_id}")
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            if payload["status"] in {"done", "error"}:
                return payload
            time.sleep(0.01)
        self.fail(f"conversion job did not finish: {job_id}")

    def test_convert_bilingual_srt_endpoint_success(self):
        sample_srt = (
            ";; JIMAKU_META: {\"title\": \"must not leak\"}\n"
            "# player-incompatible first-line comment\n"
            "1\n00:00:01,000 --> 00:00:03,000\n마이클, 오늘 밤 앨범 작업을 시작해서 정말 기뻐요.\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\n그때 가서 하면 되잖아.\n"
        ).encode("utf-8")
        engine = FakeTranslationEngine()

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(
                type(settings),
                "data_dir",
                new_callable=PropertyMock,
                return_value=Path(tmp_dir),
            ),
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_engine",
                return_value=engine,
            ) as create_engine,
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_fallback_engine",
                return_value=None,
            ),
            patch("app.services.subtitle_conversion_jobs.require_generation_enabled"),
        ):
            response = self.client.post(
                "/api/subtitles/convert-bilingual",
                files={"file": ("test_movie.ko.srt", sample_srt, "text/plain")},
                data={"max_chars_per_line": "26"},
            )
            self.assertEqual(response.status_code, 202)
            data = self._wait_for_job(response.json()["job_id"])

            root = Path(tmp_dir) / "subtitles"
            self.assertTrue((root / "ko" / "test_movie.srt").exists())
            self.assertTrue((root / "ja" / "test_movie.srt").exists())
            self.assertTrue((root / "dual" / "test_movie.srt").exists())
            self.assertFalse((root / "ja" / "test_movie.ja.srt").exists())
            self.assertEqual(
                self.client.get(
                    "/api/subtitles/download/test_movie?language=dual"
                ).status_code,
                200,
            )

        self.assertEqual(data["status"], "done")
        self.assertEqual(data["filename"], "test_movie")
        self.assertEqual(data["total_lines"], 2)
        self.assertTrue(data["ko_content"].startswith("1\n"))
        self.assertNotIn("JIMAKU_META", data["ko_content"])
        self.assertNotIn("player-incompatible", data["ko_content"])
        self.assertIn("마이클", data["ko_content"])
        self.assertIn("自然な日本語", data["ja_content"])
        self.assertIn("마이클", data["dual_content"])
        self.assertIn("自然な日本語", data["dual_content"])
        self.assertTrue(engine.closed)
        config = create_engine.call_args.kwargs["config"]
        self.assertEqual(config["ollama_base_url"], settings.ollama_base_url)

    def test_convert_bilingual_empty_file_fails(self):
        response = self.client.post(
            "/api/subtitles/convert-bilingual",
            files={"file": ("empty.srt", b"", "text/plain")},
        )
        self.assertEqual(response.status_code, 400)

    def test_convert_bilingual_accepts_utf16_and_sanitizes_windows_filename(self):
        sample_srt = (
            "1\n00:00:01,000 --> 00:00:03,000\n<i>hello &amp; goodbye</i>\n"
        ).encode("utf-16")
        engine = FakeTranslationEngine()
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(
                type(settings),
                "data_dir",
                new_callable=PropertyMock,
                return_value=Path(tmp_dir),
            ),
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_engine",
                return_value=engine,
            ),
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_fallback_engine",
                return_value=None,
            ),
            patch("app.services.subtitle_conversion_jobs.require_generation_enabled"),
        ):
            response = self.client.post(
                "/api/subtitles/convert-bilingual",
                files={"file": (r"C:\Downloads\movie.ko.srt", sample_srt, "text/plain")},
            )
            self.assertEqual(response.status_code, 202)
            data = self._wait_for_job(response.json()["job_id"])

        self.assertEqual(data["status"], "done")
        self.assertEqual(data["filename"], "movie")
        self.assertIn("hello & goodbye", data["ko_content"])

    def test_convert_bilingual_does_not_publish_untranslated_output_on_engine_failure(self):
        sample_srt = "1\n00:00:01,000 --> 00:00:03,000\n안녕하세요.\n".encode()
        engine = FakeTranslationEngine(fail=True)
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(
                type(settings),
                "data_dir",
                new_callable=PropertyMock,
                return_value=Path(tmp_dir),
            ),
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_engine",
                return_value=engine,
            ),
            patch(
                "app.services.subtitle_conversion_jobs.create_translation_fallback_engine",
                return_value=None,
            ),
            patch("app.services.subtitle_conversion_jobs.require_generation_enabled"),
        ):
            response = self.client.post(
                "/api/subtitles/convert-bilingual",
                files={"file": ("failed.srt", sample_srt, "text/plain")},
            )
            self.assertEqual(response.status_code, 202)
            data = self._wait_for_job(response.json()["job_id"])
            self.assertFalse((Path(tmp_dir) / "subtitles" / "ja" / "failed.srt").exists())

        self.assertEqual(data["status"], "error")
        self.assertIn("model unavailable", data["error"])
        self.assertTrue(engine.closed)

    def test_convert_bilingual_rejects_out_of_range_line_width(self):
        response = self.client.post(
            "/api/subtitles/convert-bilingual",
            files={"file": ("sample.srt", b"content", "text/plain")},
            data={"max_chars_per_line": "7"},
        )
        self.assertEqual(response.status_code, 422)

    def test_convert_bilingual_respects_ai_disabled_safety_setting(self):
        sample_srt = "1\n00:00:01,000 --> 00:00:03,000\n안녕하세요.\n".encode()
        with patch(
            "app.services.subtitle_conversion_jobs.require_generation_enabled",
            side_effect=RuntimeError("AI disabled"),
        ):
            response = self.client.post(
                "/api/subtitles/convert-bilingual",
                files={"file": ("sample.srt", sample_srt, "text/plain")},
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "AI disabled")

    def test_persisted_partial_translation_resumes_after_restart(self):
        sample_srt = (
            "1\n00:00:01,000 --> 00:00:02,000\n하나\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\n둘\n"
        ).encode()
        engine = FakeTranslationEngine()
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(
                type(settings),
                "data_dir",
                new_callable=PropertyMock,
                return_value=Path(tmp_dir),
            ),
            patch("app.services.subtitle_conversion_jobs.require_generation_enabled"),
            patch("app.services.subtitle_conversion_jobs._start_job"),
        ):
            status = subtitle_conversion_jobs.create_conversion_job(
                sample_srt,
                "resume.srt",
                26,
            )
            job_id = status["job_id"]
            job_dir = Path(tmp_dir) / "runtime" / "subtitle_conversions" / job_id
            source = list(srt.parse((job_dir / "source.srt").read_text(encoding="utf-8")))
            partial = srt.Subtitle(
                index=source[0].index,
                start=source[0].start,
                end=source[0].end,
                content="一",
            )
            (job_dir / "ja.partial.srt").write_text(
                srt.compose([partial]),
                encoding="utf-8",
            )

            with (
                patch(
                    "app.services.subtitle_conversion_jobs.create_translation_engine",
                    return_value=engine,
                ),
                patch(
                    "app.services.subtitle_conversion_jobs.create_translation_fallback_engine",
                    return_value=None,
                ),
            ):
                asyncio.run(subtitle_conversion_jobs._run_conversion_job(job_id))

            result = subtitle_conversion_jobs.get_conversion_job(job_id)
            self.assertEqual(result["status"], "done")
            self.assertEqual(engine.inputs, [["둘"]])
            self.assertIn("一", result["ja_content"])
            self.assertFalse((job_dir / "ja.partial.srt").exists())

    def test_convert_bilingual_runs_opencode_review_and_preserves_translation_on_error(self):
        sample_srt = "1\n00:00:01,000 --> 00:00:03,000\n안녕하세요.\n".encode()

        class FakeReviewer:
            def __init__(self, *, fail: bool = False):
                self.fail = fail
                self.closed = False

            async def review_srt_file(self, ko_srt_path, ja_srt_path, output_path, **_kwargs):
                if self.fail:
                    raise RuntimeError("429 quota exceeded")
                output_path.write_text(
                    "1\n00:00:01,000 --> 00:00:03,000\nこんにちは（校正済み）\n\n",
                    encoding="utf-8",
                )
                return output_path

            async def aclose(self):
                self.closed = True

        for should_fail, expected_text in ((False, "こんにちは（校正済み）"), (True, "自然な日本語 1")):
            engine = FakeTranslationEngine()
            reviewer = FakeReviewer(fail=should_fail)
            with (
                tempfile.TemporaryDirectory() as tmp_dir,
                patch.object(type(settings), "data_dir", new_callable=PropertyMock, return_value=Path(tmp_dir)),
                patch.object(settings, "review_enabled", True),
                patch.object(settings, "review_engine", "opencode_go"),
                patch.object(settings, "opencode_go_api_key", "test-key"),
                patch("app.services.subtitle_conversion_jobs.create_translation_engine", return_value=engine),
                patch("app.services.subtitle_conversion_jobs.create_translation_fallback_engine", return_value=None),
                patch("app.services.review.factory.create_review_engine", return_value=reviewer),
                patch("app.services.subtitle_conversion_jobs.require_generation_enabled"),
            ):
                response = self.client.post(
                    "/api/subtitles/convert-bilingual",
                    files={"file": ("reviewed.ko.srt", sample_srt, "text/plain")},
                )
                self.assertEqual(response.status_code, 202)
                data = self._wait_for_job(response.json()["job_id"])
            self.assertEqual(data["status"], "done")
            self.assertIn(expected_text, data["ja_content"])
            self.assertTrue(reviewer.closed)


if __name__ == "__main__":
    unittest.main()
