from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.routers.recording import _trailing_silent_chunk_candidates


class RecordingSilenceTailTests(unittest.TestCase):
    def _write_chunks(self, root: Path, sizes: list[int]) -> None:
        for index, size in enumerate(sizes):
            (root / f"chunk_{index:06d}.webm").write_bytes(b"x" * size)

    def test_finds_three_or_more_small_chunks_only_at_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, ([100_000] * 10) + ([7_000] * 4))

            result = _trailing_silent_chunk_candidates(root)

            self.assertEqual(
                [path.name for path in result],
                [f"chunk_{index:06d}.webm" for index in range(10, 14)],
            )

    def test_keeps_short_silence_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, ([100_000] * 10) + ([7_000] * 2))

            self.assertEqual(_trailing_silent_chunk_candidates(root), [])

    def test_requires_at_least_five_minutes_of_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, ([100_000] * 9) + ([7_000] * 3))

            self.assertEqual(_trailing_silent_chunk_candidates(root), [])

    def test_stalled_abort_can_preserve_short_audio_and_quarantine_silence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, [473_314, 250_083] + ([7_031] * 20))

            self.assertEqual(_trailing_silent_chunk_candidates(root), [])
            self.assertEqual(
                len(_trailing_silent_chunk_candidates(root, min_kept_chunks=1)), 20
            )

    def test_does_not_trim_small_chunks_inside_active_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, ([100_000] * 10) + ([7_000] * 3) + [100_000])

            self.assertEqual(_trailing_silent_chunk_candidates(root), [])

    def test_matches_episode_four_failure_pattern(self) -> None:
        """실제 4화에서 관찰한 본편 71개 + 무음 50개 패턴을 재현합니다."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_chunks(root, ([483_000] * 71) + ([7_031] * 50))

            result = _trailing_silent_chunk_candidates(root)

            self.assertEqual(len(result), 50)
            self.assertEqual(result[0].name, "chunk_000071.webm")
            self.assertEqual(result[-1].name, "chunk_000120.webm")


if __name__ == "__main__":
    unittest.main()
