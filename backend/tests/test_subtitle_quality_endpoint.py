from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

# 두 번째 큐가 첫 번째 큐 끝보다 먼저 시작해 겹침 복구 대상이 됩니다.
OVERLAPPING_SRT = """1
00:00:01,000 --> 00:00:05,000
첫 대사

2
00:00:03,000 --> 00:00:06,000
둘째 대사
"""


class SubtitleQualityEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.srt = root / "subtitles" / "ko" / "s1.srt"
        self.srt.parent.mkdir(parents=True)
        self.srt.write_text(OVERLAPPING_SRT, encoding="utf-8")
        self._patch = patch.object(
            type(settings), "data_dir", new_callable=PropertyMock, return_value=root
        )
        self._patch.start()
        self.client = TestClient(app, client=("127.0.0.1", 50000))

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_get_never_modifies_files(self) -> None:
        response = self.client.get("/api/subtitle-quality/s1", params={"repair": "true"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.srt.read_text(encoding="utf-8"), OVERLAPPING_SRT)

    def test_repair_requires_post_from_trusted_origin(self) -> None:
        blocked = self.client.post(
            "/api/subtitle-quality/s1/repair", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(self.srt.read_text(encoding="utf-8"), OVERLAPPING_SRT)

    def test_local_post_repairs_overlap(self) -> None:
        response = self.client.post("/api/subtitle-quality/s1/repair")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotEqual(self.srt.read_text(encoding="utf-8"), OVERLAPPING_SRT)
        self.assertEqual(list(self.srt.parent.glob(".s1.srt.*")), [])

    def test_download_subtitle_rejects_traversal_session_id(self) -> None:
        response = self.client.get(
            "/api/subtitles/download/..%5C..%5Csecret", params={"language": "ko"}
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
