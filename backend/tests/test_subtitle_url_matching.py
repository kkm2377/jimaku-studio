"""URL 및 에피소드/제목 기반 자막 자동 매칭 단위 테스트 (unittest 기반)"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from fastapi.testclient import TestClient

from app.main import app
from app.config import Settings
from app.services.session_catalog import (
    calculate_title_affinity,
    extract_episode_number,
)


class TestSubtitleUrlMatching(unittest.TestCase):
    def test_improved_label_cannot_override_newer_completed_same_episode(self):
        from app.routers.subtitles import _session_priority
        query = "디렉터스 워 4화"
        older = {"title": "디렉터스 워 4화 [개선판]", "status": "done"}
        newer = {"title": "디렉터스 워 4화", "status": "done"}
        old_score = calculate_title_affinity(query, older)
        new_score = calculate_title_affinity(query, newer)
        self.assertEqual(old_score, new_score)
        self.assertGreater(_session_priority(newer, 200, new_score), _session_priority(older, 100, old_score))

    def test_subtitle_list_and_download_contracts(self):
        with TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ja_dir = tmp_path / "subtitles" / "ja"
            ja_dir.mkdir(parents=True)
            subtitle_path = ja_dir / "session-1.srt"
            subtitle_path.write_text(
                ";; JIMAKU_META: {\"title\": \"internal\"}\n\n"
                "1\n00:00:01,000 --> 00:00:03,000\n字幕です\n",
                encoding="utf-8",
            )
            fake_sessions = {
                "session-1": {
                    "title": "테스트 1화",
                    "url": "https://example.test/episode/1",
                    "filename": "session-1.wav",
                    "status": "done",
                    "created_at": "2026-08-20T10:00:00Z",
                    "updated_at": "2026-08-21T10:00:00Z",
                    "context_hint": "테스트 문맥",
                }
            }

            with patch.object(Settings, "data_dir", property(lambda self: tmp_path)), \
                 patch("app.routers.recording.get_sessions", return_value=fake_sessions):
                client = TestClient(app)

                listing = client.get("/api/subtitles/list", params={"language": "ja"})
                self.assertEqual(listing.status_code, 200)
                payload = listing.json()
                self.assertEqual(list(payload), ["subtitles"])
                self.assertEqual(payload["subtitles"][0]["session_id"], "session-1")
                self.assertIn("updated_at", payload["subtitles"][0])
                self.assertEqual(payload["subtitles"][0]["context_hint"], "테스트 문맥")

                canonical = client.get(
                    "/api/subtitles/download/session-1",
                    params={"language": "ja"},
                )
                self.assertEqual(canonical.status_code, 200)
                self.assertTrue(canonical.text.startswith("1\n"))
                self.assertNotIn("JIMAKU_META", canonical.text)
                self.assertIn("字幕です", canonical.text)

                legacy = client.get("/api/subtitles/ja/session-1.srt")
                self.assertEqual(legacy.status_code, 200)
                self.assertEqual(legacy.text, canonical.text)

    def test_extract_episode_number(self):
        self.assertEqual(extract_episode_number("1. ＃１ ビューティバトルロワイヤル 開幕 | Prime Video"), 1)
        self.assertEqual(extract_episode_number("2. メイクに宿る それぞれの物語 | Prime Video"), 2)
        self.assertEqual(extract_episode_number("3. ひとつのコスメ ふたつの世界 | Prime Video"), 3)
        self.assertEqual(extract_episode_number("4. もう負けるのは 怖くない | Prime Video"), 4)
        self.assertEqual(extract_episode_number("피의 게임 X 7화 1080p"), 7)
        self.assertEqual(extract_episode_number("Bloody.Game.X.S01E08.1080p.mkv"), 8)
        self.assertEqual(extract_episode_number("第2話 決戦の時"), 2)
        self.assertEqual(extract_episode_number("EP.05 - The Final"), 5)
        self.assertIsNone(extract_episode_number("인터스텔라 (Interstellar)"))

    def test_spaced_japanese_episode_is_recognized_in_matching(self):
        from app.services.session_catalog import calculate_title_affinity

        title = "私はSOLOエ ピ ソ ー ド 35 : 2022-03-09"
        self.assertEqual(extract_episode_number(title), 35)
        self.assertEqual(extract_episode_number("私はSOLOエピソード３６"), 36)
        self.assertLess(calculate_title_affinity(title, {"title": "私はSOLOエ ピ ソ ー ド 36"}), 0)

    def test_korean_episode_word_is_recognized_in_matching(self):
        for title, expected in (
            ("작품 에피소드 38", 38),
            ("작품 에피소드３９", 39),
            ("작품 에 피 소 드 004", 4),
        ):
            with self.subTest(title=title):
                self.assertEqual(extract_episode_number(title), expected)
        self.assertIsNone(extract_episode_number("에피소드를 기다리는 38명"))

        query = "작품エ ピ ソ ー ド 38 : 2022-03-30"
        self.assertLess(calculate_title_affinity(query, {"title": "작품 에피소드 37"}), 0)
        self.assertGreater(calculate_title_affinity(query, {"title": "작품 에피소드 38"}), 5000)

    def test_calculate_title_affinity_prime_video_episodes(self):
        prime_url = "https://www.primevideo.com/detail/0IYMY31SP0EYW4HLP1URR9VNNF"

        session_ep1 = {
            "title": "1. ＃１ ビューティバトルロワイヤル 開幕 | Prime Video",
            "url": prime_url,
            "episode_label": "1화",
        }
        session_ep2 = {
            "title": "2. メイクに宿る それぞれの物語 | Prime Video",
            "url": prime_url,
            "episode_label": "2화",
        }
        session_ep3 = {
            "title": "3. ひとつのコスメ ふたつの世界 | Prime Video",
            "url": prime_url,
            "episode_label": "3화",
        }

        # 2화 시청 중일 때 (탭 타이틀: 2. メイクに宿る...)
        query_title_ep2 = "2. メイクに宿る それぞれの物語 | Prime Video"

        score_ep1 = calculate_title_affinity(query_title_ep2, session_ep1)
        score_ep2 = calculate_title_affinity(query_title_ep2, session_ep2)
        score_ep3 = calculate_title_affinity(query_title_ep2, session_ep3)

        self.assertGreater(score_ep2, score_ep1)
        self.assertGreater(score_ep2, score_ep3)
        self.assertGreater(score_ep2, 5000.0)

    def test_get_subtitle_by_url_with_title_filter(self):
        with TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            prime_url = "https://www.primevideo.com/detail/0IYMY31SP0EYW4HLP1URR9VNNF"

            ja_dir = tmp_path / "subtitles" / "ja"
            ja_dir.mkdir(parents=True, exist_ok=True)

            (ja_dir / "sess_ep1.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n第1話の字幕です\n", encoding="utf-8")
            (ja_dir / "sess_ep2.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n第2話の字幕です\n", encoding="utf-8")
            (ja_dir / "sess_ep3.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n第3話の字幕です\n", encoding="utf-8")

            fake_sessions = {
                "sess_ep1": {
                    "title": "1. ＃１ ビューティバトルロワイヤル 開幕 | Prime Video",
                    "url": prime_url,
                    "filename": "sess_ep1.wav",
                    "status": "done",
                    "created_at": "2026-08-10T10:00:00Z",
                    "updated_at": "2026-08-10T10:00:00Z",
                },
                "sess_ep2": {
                    "title": "2. メイクに宿る それぞれ의物語 | Prime Video",
                    "url": prime_url,
                    "filename": "sess_ep2.wav",
                    "status": "done",
                    "created_at": "2026-08-11T10:00:00Z",
                    "updated_at": "2026-08-11T10:00:00Z",
                },
                "sess_ep3": {
                    "title": "3. ひとつのコスメ ふたつの世界 | Prime Video",
                    "url": prime_url,
                    "filename": "sess_ep3.wav",
                    "status": "done",
                    "created_at": "2026-08-12T10:00:00Z",
                    "updated_at": "2026-08-12T10:00:00Z",
                },
            }

            with patch.object(Settings, "data_dir", property(lambda self: tmp_path)), \
                 patch("app.routers.recording.get_sessions", return_value=fake_sessions):
                client = TestClient(app)

                # 1. 2화 제목으로 요청 시 2화 자막(sess_ep2)이 반환되어야 함
                resp2 = client.get(
                    "/api/subtitles/by-url",
                    params={
                        "url": prime_url,
                        "title": "2. メイクに宿る それぞれの物語 | Prime Video",
                        "language": "ja",
                    },
                )
                self.assertEqual(resp2.status_code, 200)
                self.assertEqual(resp2.headers["X-Subtitle-Session-Id"], "sess_ep2")
                self.assertIn("第2話の字幕です", resp2.text)

                # 2. 1화 제목으로 요청 시 1화 자막(sess_ep1)이 반환되어야 함
                resp1 = client.get(
                    "/api/subtitles/by-url",
                    params={
                        "url": prime_url,
                        "title": "1. ＃１ ビューティバトルロワイヤル 開幕 | Prime Video",
                        "language": "ja",
                    },
                )
                self.assertEqual(resp1.status_code, 200)
                self.assertEqual(resp1.headers["X-Subtitle-Session-Id"], "sess_ep1")
                self.assertIn("第1話の字幕입니다".replace("입니다", "です"), resp1.text)

                # 3. 3화 제목으로 요청 시 3화 자막(sess_ep3)이 반환되어야 함
                resp3 = client.get(
                    "/api/subtitles/by-url",
                    params={
                        "url": prime_url,
                        "title": "3. ひとつのコスメ ふたつの世界 | Prime Video",
                        "language": "ja",
                    },
                )
                self.assertEqual(resp3.status_code, 200)
                self.assertEqual(resp3.headers["X-Subtitle-Session-Id"], "sess_ep3")
                self.assertIn("第3話の字幕です", resp3.text)


if __name__ == "__main__":
    unittest.main()
