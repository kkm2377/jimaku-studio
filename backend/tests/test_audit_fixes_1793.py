"""1.7.93 전체 코드 감사에서 수정한 백엔드 결함 회귀 테스트."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.routers import recording
from app.services import pipeline
from app.services.maintenance import _delete_orphan_recordings


class VideoUploadValidationTests(unittest.TestCase):
    def test_upload_video_rejects_invalid_or_traversal_lang_codes(self) -> None:
        client = TestClient(app)
        with (
            patch.object(pipeline.settings, "ai_enabled", True),
            patch.object(pipeline.settings, "allow_remote_writes", True),
        ):
            resp_src = client.post(
                "/api/video/upload",
                files={"file": ("clip.mp4", b"fake-mp4", "video/mp4")},
                data={"src_lang": "../chunks", "tgt_langs": "ja"},
            )
            self.assertEqual(resp_src.status_code, 400)

            resp_tgt = client.post(
                "/api/video/upload",
                files={"file": ("clip.mp4", b"fake-mp4", "video/mp4")},
                data={"src_lang": "ko", "tgt_langs": "ja,../evil"},
            )
            self.assertEqual(resp_tgt.status_code, 400)


class MaintenanceVocalsPreservationTests(unittest.TestCase):
    def test_orphan_cleanup_preserves_valid_session_vocals_wav(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            complete = root / "recordings" / "complete"
            complete.mkdir(parents=True)

            valid_wav = complete / "sess_keep.wav"
            valid_vocals = complete / "sess_keep_vocals.wav"
            orphan_vocals = complete / "sess_orphan_vocals.wav"
            for path in (valid_wav, valid_vocals, orphan_vocals):
                path.write_bytes(b"x")
                stale = time.time() - 3 * 3600
                os.utime(path, (stale, stale))

            sessions = {"sess_keep": {"filename": "sess_keep.wav", "status": "processing"}}
            with (
                patch.object(
                    type(recording.settings),
                    "data_dir",
                    new_callable=PropertyMock,
                    return_value=root,
                ),
                patch.object(recording, "_sessions", sessions),
            ):
                deleted = _delete_orphan_recordings(retention_hours=1)

            self.assertEqual(deleted, 1)
            self.assertTrue(valid_wav.exists())
            self.assertTrue(valid_vocals.exists())
            self.assertFalse(orphan_vocals.exists())


class RecoveryChunkGlobTests(unittest.IsolatedAsyncioTestCase):
    async def test_recover_interrupted_skips_active_webm_chunks_in_session_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chunks_subdir = root / "recordings" / "chunks" / "sess_live"
            chunks_subdir.mkdir(parents=True)
            (chunks_subdir / "chunk_0.webm").write_bytes(b"webm")
            complete_dir = root / "recordings" / "complete"
            complete_dir.mkdir(parents=True)
            (complete_dir / "sess_live.wav").write_bytes(b"wav")

            sessions = {
                "sess_live": {
                    "filename": "sess_live.wav",
                    "status": "recording",
                    "updated_at": "2026-11-22T00:00:00+00:00",
                }
            }
            with (
                patch.object(
                    type(pipeline.settings),
                    "data_dir",
                    new_callable=PropertyMock,
                    return_value=root,
                ),
                patch.object(pipeline.settings, "ai_enabled", True),
                patch.object(recording, "_load_sessions"),
                patch.object(recording, "get_sessions", return_value=sessions),
                patch.object(pipeline, "_run_recovery_queue", new=AsyncMock()) as mock_queue,
            ):
                await pipeline.recover_interrupted_pipelines()

            mock_queue.assert_not_awaited()


class DemucsOverlapTrimMathTests(unittest.TestCase):
    def test_actual_overlap_trim_preserves_short_final_chunk_audio(self) -> None:
        """마지막 청크가 5초 미만일 때 직전 청크의 실제 오디오를 잘라내지 않는지 검증합니다."""
        file_sr = 44100
        chunk_frames = 360 * file_sr
        overlap_frames = 5 * file_sr
        # 362초 오디오 -> 청크 0(0~360s), 청크 1(360~362s, 2초 나머지)
        total_frames = 362 * file_sr
        num_chunks = 2

        kept_16k = 0
        for i in range(num_chunks):
            chunk_start = i * chunk_frames
            chunk_end = min(total_frames, (i + 1) * chunk_frames)
            start = max(0, chunk_start - overlap_frames)
            end = min(total_frames, chunk_end + overlap_frames)
            chunk_16k_len = round((end - start) * 16000 / file_sr)
            left_16k = round((chunk_start - start) * 16000 / file_sr)
            right_16k = round((end - chunk_end) * 16000 / file_sr)
            trim_end = chunk_16k_len - right_16k if right_16k > 0 else chunk_16k_len
            kept_16k += max(0, trim_end - left_16k)

        self.assertEqual(kept_16k, 362 * 16000)


if __name__ == "__main__":
    unittest.main()
