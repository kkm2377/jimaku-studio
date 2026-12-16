from __future__ import annotations

import asyncio
import json
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.main import app
from app.routers import recording, video
from app.services import local_video_placement


class LocalVideoPlacementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, client=("127.0.0.1", 50000))

    def test_locate_validate_and_place_nfd_nfc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            downloads = root / "Downloads" / "FileSun" / "Odyssey"
            downloads.mkdir(parents=True)
            desktop = root / "Desktop"
            desktop.mkdir(parents=True)
            outside = root / "Outside"
            outside.mkdir(parents=True)

            nfc_name = "[최신 영화] 오디세이 The Odyssey.2026 테스트.mkv"
            nfd_name = unicodedata.normalize("NFD", nfc_name)
            video_file = downloads / nfd_name
            payload = b"mkv-binary-sample-payload"
            video_file.write_bytes(payload)

            found = local_video_placement.locate_local_video(
                nfc_name,
                size=len(payload),
                search_roots=[downloads.parent.parent, desktop],
            )
            self.assertTrue(found["found"])
            self.assertEqual(found["reason"], "matched")
            self.assertEqual(found["path"], str(video_file.resolve()))

            # 다른 바이트 크기이면 매칭하지 않는다.
            mismatch = local_video_placement.locate_local_video(
                nfc_name,
                size=len(payload) + 99,
                search_roots=[downloads.parent.parent],
            )
            self.assertFalse(mismatch["found"])
            self.assertEqual(mismatch["reason"], "not_found")

            # 동일 이름·크기 중복 시 모호성으로 자동 선택하지 않는다.
            (desktop / nfd_name).write_bytes(payload)
            ambiguous = local_video_placement.locate_local_video(
                nfc_name,
                size=len(payload),
                search_roots=[downloads.parent.parent, desktop],
            )
            self.assertFalse(ambiguous["found"])
            self.assertEqual(ambiguous["reason"], "ambiguous")
            self.assertEqual(len(ambiguous["candidates"]), 2)

            # 경로 검증: 허용 루트 / 외부 경로 / 잘못된 확장자 / 미존재 파일
            self.assertEqual(
                local_video_placement.validate_local_video_path(
                    str(video_file),
                    allowed_roots=[root / "Downloads"],
                ),
                video_file.resolve(),
            )
            outside_mkv = outside / "blocked.mkv"
            outside_mkv.write_bytes(b"blocked")
            with self.assertRaises(PermissionError):
                local_video_placement.validate_local_video_path(
                    str(outside_mkv),
                    allowed_roots=[root / "Downloads"],
                )
            bad_ext = downloads / "readme.txt"
            bad_ext.write_text("hi", encoding="utf-8")
            with self.assertRaises(ValueError):
                local_video_placement.validate_local_video_path(
                    str(bad_ext),
                    allowed_roots=[root / "Downloads"],
                )
            with self.assertRaises(FileNotFoundError):
                local_video_placement.validate_local_video_path(
                    str(downloads / "missing.mp4"),
                    allowed_roots=[root / "Downloads"],
                )

            # 영상 옆 자막 배치 (on-disk NFD stem 그대로 보존)
            sub_tmp = root / "subtitles"
            sub_tmp.mkdir()
            ko_srt = sub_tmp / "vid1.ko.srt"
            ja_srt = sub_tmp / "vid1.ja.srt"
            en_srt = sub_tmp / "vid1.en.srt"
            dual_srt = sub_tmp / "vid1.dual.srt"
            ko_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n한국어\n\n", encoding="utf-8")
            ja_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n日本語\n\n", encoding="utf-8")
            en_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nEnglish\n\n", encoding="utf-8")
            dual_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n한국어\n日本語\n\n", encoding="utf-8")

            placed = local_video_placement.place_subtitles_alongside_video(
                video_file,
                {"en": en_srt, "ko": ko_srt, "ja": ja_srt, "dual": dual_srt},
                primary_lang="ko",
            )
            stem = video_file.stem
            self.assertEqual(set(placed.keys()), {"default", "en", "ko", "ja", "dual"})
            for suffix in (".srt", ".dual.srt", ".ko.srt", ".ja.srt", ".en.srt"):
                self.assertTrue((downloads / f"{stem}{suffix}").exists(), f"Missing {suffix}")

    def test_video_locate_from_path_and_cleanup_safety(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch.object(Settings, "data_dir", property(lambda _self: Path(tmp_dir))),
            patch.object(settings, "ai_enabled", True),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_session_runtime_secrets", {}),
            patch.object(recording, "_sessions_file", Path(tmp_dir) / "sessions.json"),
        ):
            root = Path(tmp_dir)
            (root / "recordings" / "complete").mkdir(parents=True)
            user_movies = root / "UserHome" / "Movies"
            user_movies.mkdir(parents=True)
            outside_dir = root / "Outside"
            outside_dir.mkdir()

            original_video = user_movies / unicodedata.normalize("NFD", "테스트 영화.mkv")
            original_bytes = b"DO-NOT-DELETE-ORIGINAL-MOVIE"
            original_video.write_bytes(original_bytes)

            outside_video = outside_dir / "outside.mkv"
            outside_video.write_bytes(b"outside")

            with (
                patch.object(local_video_placement, "default_allowed_roots", return_value=[root / "UserHome"]),
                patch.object(local_video_placement, "default_search_roots", return_value=[user_movies]),
            ):
                loc_res = self.client.get(
                    "/api/video/locate",
                    params={"filename": "테스트 영화.mkv", "size": len(original_bytes)},
                )
                self.assertEqual(loc_res.status_code, 200)
                self.assertTrue(loc_res.json()["found"])
                self.assertEqual(loc_res.json()["path"], str(original_video.resolve()))

                bad_ext = user_movies / "notes.txt"
                bad_ext.write_text("bad", encoding="utf-8")

                self.assertEqual(
                    self.client.post("/api/video/from-path", json={"file_path": str(outside_video)}).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        "/api/video/from-path",
                        json={"file_path": str(user_movies / "missing.mkv")},
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.post("/api/video/from-path", json={"file_path": str(bad_ext)}).status_code,
                    400,
                )

                with patch.object(video, "process_video_background", new=AsyncMock()) as mock_bg:
                    ok_res = self.client.post(
                        "/api/video/from-path",
                        json={
                            "file_path": str(original_video),
                            "src_lang": "en",
                            "tgt_langs": "ko,ja",
                            "dual_subtitle": True,
                        },
                    )
                    self.assertEqual(ok_res.status_code, 200)
                    body = ok_res.json()
                    sid = body["session_id"]
                    self.assertEqual(body["source_video_path"], str(original_video.resolve()))
                    self.assertEqual(mock_bg.call_count, 1)
                    self.assertFalse(mock_bg.call_args.kwargs["delete_source_video"])

                    sess = recording._sessions[sid]
                    sess["placed_directory"] = str(user_movies.resolve())
                    sess["placed_subtitles"] = {"default": str(user_movies / "테스트 영화.srt")}
                    status_res = self.client.get(f"/api/video/status/{sid}")
                    self.assertEqual(status_res.status_code, 200)
                    status_body = status_res.json()
                    self.assertEqual(status_body["source_video_path"], str(original_video.resolve()))
                    self.assertEqual(status_body["placed_directory"], str(user_movies.resolve()))
                    self.assertEqual(
                        status_body["placed_subtitles"],
                        {"default": str(user_movies / "테스트 영화.srt")},
                    )

            # process_video_background 실패 시에도 delete_source_video=False 및 recordings_dir 밖 원본 보존 검증
            with (
                patch.object(video, "extract_audio_from_video", new=AsyncMock(side_effect=RuntimeError("boom"))),
            ):
                asyncio.run(
                    video.process_video_background(
                        session_id="video_safety_check",
                        video_path=original_video,
                        audio_path=root / "recordings" / "complete" / "video_safety_check.wav",
                        delete_source_video=False,
                    )
                )
            self.assertTrue(original_video.exists())
            self.assertEqual(original_video.read_bytes(), original_bytes)

            # 실수로 delete_source_video=True가 넘어가더라도 recordings_dir 밖의 파일은 삭제 불가
            video._cleanup_temp_video_if_safe(original_video, True)
            self.assertTrue(original_video.exists())

            # recordings_dir 내부 임시 파일만 삭제 가능
            temp_upload = settings.recordings_dir / "video_tmp_temp.mp4"
            temp_upload.write_bytes(b"temp")
            video._cleanup_temp_video_if_safe(temp_upload, True)
            self.assertFalse(temp_upload.exists())

    def test_video_dashboard_and_version_sync(self) -> None:
        project_root = Path(__file__).resolve().parents[2]
        dashboard = (
            project_root / "backend" / "app" / "templates" / "video_dashboard.html"
        ).read_text(encoding="utf-8")
        version_text = (project_root / "VERSION").read_text(encoding="utf-8").strip()
        manifest = json.loads((project_root / "extension" / "manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(app.version, version_text)
        self.assertEqual(manifest["version"], version_text)
        self.assertIn('id="local-video-path-input"', dashboard)
        self.assertIn('id="local-path-status"', dashboard)
        self.assertIn('id="placed-subtitles-banner"', dashboard)
        self.assertIn("/api/video/locate", dashboard)
        self.assertIn("/api/video/from-path", dashboard)
