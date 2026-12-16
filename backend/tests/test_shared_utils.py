from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

from app.utils.srt_metadata import (
    SRT_META_PREFIX,
    extract_srt_metadata_lines,
    parse_srt_metadata_file,
    migrate_legacy_srt_metadata,
    strip_srt_metadata,
)
from app.utils.urls import normalize_media_url
from app.services.translation.ollama import get_ollama_models_status


class NormalizeMediaUrlTests(unittest.TestCase):
    def test_youtube_variants_share_video_identifier(self) -> None:
        expected = "youtube:abc123"
        self.assertEqual(normalize_media_url("https://www.youtube.com/watch?v=abc123&t=20"), expected)
        self.assertEqual(normalize_media_url("https://youtu.be/abc123?si=share"), expected)

    def test_non_youtube_url_drops_query_and_fragment(self) -> None:
        self.assertEqual(
            normalize_media_url("https://WWW.Example.com/show/4?episode=2#player"),
            "https://example.com/show/4",
        )


class SrtMetadataTests(unittest.TestCase):
    def test_strip_and_extract_preserve_srt_body(self) -> None:
        header = f'{SRT_META_PREFIX}{{"title": "테스트"}}'
        content = f"{header}\n\n1\n00:00:00,000 --> 00:00:01,000\n안녕\n"
        self.assertEqual(extract_srt_metadata_lines(content), [header])
        self.assertEqual(
            strip_srt_metadata(content),
            "1\n00:00:00,000 --> 00:00:01,000\n안녕",
        )

    def test_parse_file_returns_dict_or_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            valid = Path(tmp_dir) / "valid.srt"
            invalid = Path(tmp_dir) / "invalid.srt"
            valid.write_text(f'{SRT_META_PREFIX}{{"title": "테스트"}}\n', encoding="utf-8")
            invalid.write_text(f"{SRT_META_PREFIX}not-json\n", encoding="utf-8")
            self.assertEqual(parse_srt_metadata_file(valid), {"title": "테스트"})
            self.assertIsNone(parse_srt_metadata_file(invalid))

    def test_sidecar_metadata_keeps_srt_first_line_player_compatible(self) -> None:
        from app.services import pipeline

        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "clean.srt"
            path.write_text(
                f'{SRT_META_PREFIX}{{"title": "legacy"}}\n\n'
                "1\n00:00:00,000 --> 00:00:01,000\n안녕\n",
                encoding="utf-8",
            )
            with patch.object(
                pipeline,
                "_build_srt_meta_header",
                return_value=f'{SRT_META_PREFIX}{{"title": "sidecar"}}',
            ):
                pipeline._inject_srt_metadata(path, "session-1")

            self.assertTrue(path.read_text(encoding="utf-8").startswith("1\n"))
            self.assertEqual(parse_srt_metadata_file(path), {"title": "sidecar"})

    def test_legacy_metadata_migration_cleans_existing_srt_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "legacy.srt"
            path.write_text(
                f'{SRT_META_PREFIX}{{"title": "legacy"}}\n\n'
                "1\n00:00:00,000 --> 00:00:01,000\n안녕\n",
                encoding="utf-8",
            )
            self.assertEqual(migrate_legacy_srt_metadata(Path(tmp_dir)), 1)
            self.assertTrue(path.read_text(encoding="utf-8").startswith("1\n"))
            self.assertEqual(parse_srt_metadata_file(path), {"title": "legacy"})


class AutomaticSubtitleSelectionTests(unittest.TestCase):
    def test_newest_artifact_wins_even_when_older_recording_is_longer(self) -> None:
        from app.routers import recording, subtitles

        with tempfile.TemporaryDirectory() as tmp_dir:
            subtitle_dir = Path(tmp_dir)
            older_path = subtitle_dir / "older.srt"
            newer_path = subtitle_dir / "newer.srt"
            older_path.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n오래된 자막\n",
                encoding="utf-8",
            )
            newer_path.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n최신 개선 자막\n",
                encoding="utf-8",
            )
            os.utime(older_path, (100, 100))
            os.utime(newer_path, (200, 200))
            sessions = {
                "older": {
                    "title": "이전 긴 자막",
                    "url": "https://example.com/watch/15",
                    "status": "done",
                    "duration_seconds": 7200,
                    "filename": "older.wav",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T02:00:00+00:00",
                },
                "newer": {
                    "title": "최신 개선 자막",
                    "url": "https://example.com/watch/15",
                    "status": "done",
                    "duration_seconds": 60,
                    "filename": "newer.wav",
                    "created_at": "2026-01-02T00:00:00+00:00",
                    "updated_at": "2026-01-02T00:01:00+00:00",
                },
            }

            with (
                patch.object(recording, "get_sessions", return_value=sessions),
                patch.object(
                    type(subtitles.settings),
                    "subtitles_ja_dir",
                    new_callable=PropertyMock,
                    return_value=subtitle_dir,
                ),
            ):
                response = asyncio.run(subtitles.get_subtitle_by_url(
                    url="https://example.com/watch/15?resume=1",
                    language="ja",
                ))

            self.assertEqual(response.headers["x-subtitle-session-id"], "newer")
            self.assertIn("최신 개선 자막", response.body.decode("utf-8"))


class OllamaStatusTests(unittest.TestCase):
    @patch("app.services.translation.ollama.httpx.Client")
    def test_multiple_models_are_checked_with_one_tag_request(self, client_class: MagicMock) -> None:
        response = MagicMock()
        response.json.return_value = {
            "models": [
                {"name": "translategemma:12b"},
                {"name": "gemma4:4b"},
            ]
        }
        client = client_class.return_value.__enter__.return_value
        client.get.return_value = response

        result = get_ollama_models_status(
            "http://127.0.0.1:11434",
            ["translategemma:12b", "gemma4:12b"],
        )

        client.get.assert_called_once_with("http://127.0.0.1:11434/api/tags")
        self.assertTrue(result["reachable"])
        self.assertFalse(result["ready"])
        self.assertTrue(result["models"]["translategemma:12b"]["available"])
        self.assertFalse(result["models"]["gemma4:12b"]["available"])

    @patch("app.services.translation.ollama.get_ollama_models_status")
    def test_config_response_exposes_gap_rescue(self, status_mock: MagicMock) -> None:
        from app.routers.subtitles import _build_config_response

        status_mock.return_value = {
            "reachable": True,
            "ready": True,
            "message": "ready",
            "models": {
                "translategemma:12b": {"available": True},
                "gemma4:12b": {"available": True},
            },
        }

        from app.config import settings
        for enabled in (True, False):
            with self.subTest(enabled=enabled), patch.object(settings, "stt_gap_rescue_enabled", enabled):
                response = _build_config_response()
                self.assertEqual(response.stt_gap_rescue_enabled, enabled)
                self.assertGreaterEqual(response.stt_gap_rescue_min_gap_seconds, 0.5)


if __name__ == "__main__":
    unittest.main()
