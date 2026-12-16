from __future__ import annotations

import fcntl
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import psutil
import srt

from app.config import settings
from app.services import pipeline
from app.services.pipeline_runtime import _try_lock, get_resource_snapshot
from app.services.pipeline_stages.rescue_stage import rescue_initial_gap_subtitles
from app.services.pipeline_stages.review_stage import stabilize_ko_corrections
from app.services.stt.base import merge_chunk_subtitles
from app.services.stt.postprocess import (
    count_consecutive_duplicate_runs,
    count_sequential_numeric_runs,
    filter_intro_ghost_subtitles,
    filter_junk_subtitles,
)


class PipelineProcessLockTests(unittest.TestCase):
    def test_file_lock_blocks_a_second_process_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "pipeline.lock"
            first = lock_path.open("a+", encoding="utf-8")
            second = lock_path.open("a+", encoding="utf-8")
            try:
                self.assertTrue(_try_lock(first))
                self.assertFalse(_try_lock(second))
            finally:
                fcntl.flock(first.fileno(), fcntl.LOCK_UN)
                first.close()
                second.close()


class SttCheckpointTests(unittest.TestCase):
    def test_chunk_checkpoint_round_trip_and_fingerprint_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            checkpoint_path = Path(tmp_dir) / "chunk.json"
            subtitle = srt.Subtitle(
                index=1,
                start=timedelta(seconds=1.25),
                end=timedelta(seconds=2.5),
                content="체크포인트",
            )
            with patch.object(
                pipeline,
                "_stt_chunk_checkpoint_path",
                return_value=checkpoint_path,
            ):
                pipeline._save_stt_chunk_checkpoint(
                    "session",
                    0,
                    "fingerprint-a",
                    [subtitle],
                    [{"reason": "test"}],
                )
                restored = pipeline._load_stt_chunk_checkpoint(
                    "session",
                    0,
                    "fingerprint-a",
                )
                stale = pipeline._load_stt_chunk_checkpoint(
                    "session",
                    0,
                    "fingerprint-b",
                )

            self.assertIsNotNone(restored)
            restored_subtitles, diagnostics = restored or ([], [])
            self.assertEqual(restored_subtitles[0].content, "체크포인트")
            self.assertEqual(restored_subtitles[0].start.total_seconds(), 1.25)
            self.assertEqual(diagnostics, [{"reason": "test"}])
            self.assertIsNone(stale)

    def test_existing_vocal_track_is_reused_only_when_duration_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            vocal_path = Path(tmp_dir) / "vocals.wav"
            vocal_path.write_bytes(b"0" * (1024 * 1024))
            with patch.object(
                pipeline,
                "get_audio_duration",
                new=AsyncMock(return_value=120.5),
            ):
                self.assertTrue(
                    __import__("asyncio").run(
                        pipeline._is_reusable_vocal_track(vocal_path, 120.0)
                    )
                )
                self.assertFalse(
                    __import__("asyncio").run(
                        pipeline._is_reusable_vocal_track(vocal_path, 140.0)
                    )
                )


class SubtitleMergeCompatibilityTests(unittest.TestCase):
    @staticmethod
    def _subtitle(text: str) -> srt.Subtitle:
        return srt.Subtitle(
            index=1,
            start=timedelta(seconds=1),
            end=timedelta(seconds=2),
            content=text,
        )

    def test_legacy_offsets_call_matches_current_tuple_contract(self) -> None:
        first = [self._subtitle("첫 청크")]
        second = [self._subtitle("둘째 청크")]

        current = merge_chunk_subtitles(
            [(0, 0.0, first), (1, 60.0, second)],
            overlap_seconds=0.0,
        )
        legacy = merge_chunk_subtitles(
            [first, second],
            overlap_seconds=0.0,
            chunk_offsets=[0.0, 60.0],
        )

        self.assertEqual(srt.compose(current), srt.compose(legacy))
        self.assertEqual(legacy[1].start.total_seconds(), 61.0)

    def test_legacy_offsets_length_mismatch_fails_clearly(self) -> None:
        with self.assertRaisesRegex(ValueError, "길이가 일치"):
            merge_chunk_subtitles(
                [[self._subtitle("청크")]],
                chunk_offsets=[0.0, 60.0],
            )


class ResourceGuardTests(unittest.TestCase):
    def test_resource_thresholds_fit_physical_memory(self) -> None:
        snapshot = get_resource_snapshot()
        physical_gb = psutil.virtual_memory().total / float(1024**3)
        self.assertGreater(snapshot["available_gb"], 0)
        self.assertGreater(settings.pipeline_min_available_memory_gb, 0)
        self.assertGreater(settings.mlx_memory_limit_gb, 0)
        self.assertLess(settings.mlx_memory_limit_gb, physical_gb)
        self.assertGreater(settings.mlx_cache_limit_mb, 0)
        self.assertLessEqual(settings.mlx_cache_limit_mb, 2048)


class HallucinationRunFilterTests(unittest.TestCase):
    @staticmethod
    def _sub(index: int, start: float, text: str) -> srt.Subtitle:
        return srt.Subtitle(
            index=index,
            start=timedelta(seconds=start),
            end=timedelta(seconds=start + 0.8),
            content=text,
        )

    def test_repeated_phrase_burst_keeps_only_first_line(self) -> None:
        # 기계 산물은 앞 자막이 끝나는 즉시 같은 문구로 이어집니다(gap 0.0초).
        subtitles = [
            self._sub(1, 0, "はい、そうです。"),
            self._sub(2, 0.8, "はい、そうです"),
            self._sub(3, 1.6, "はい、そうです。"),
            self._sub(4, 2.4, "次の台詞"),
        ]

        self.assertEqual(count_consecutive_duplicate_runs(subtitles), 1)
        filtered = filter_junk_subtitles(
            subtitles,
            remove_consecutive_duplicates=3,
        )

        self.assertEqual([sub.content for sub in filtered], ["はい、そうです。", "次の台詞"])
        self.assertEqual([sub.index for sub in filtered], [1, 2])

    def test_real_speech_repetition_with_pause_is_preserved(self) -> None:
        # 사람이 같은 말을 되풀이할 때는 자막 사이에 쉼이 있습니다(0.2초 간격).
        # AGENTS.md 불변식: 제거는 간격 0.15초 이하의 기계 산물에만 적용합니다.
        subtitles = [
            self._sub(1, 0, "はい、そうです。"),
            self._sub(2, 1, "はい、そうです"),
            self._sub(3, 2, "はい、そうです。"),
            self._sub(4, 3, "次の台詞"),
        ]

        filtered = filter_junk_subtitles(
            subtitles,
            remove_consecutive_duplicates=3,
        )

        self.assertEqual(
            [sub.content for sub in filtered],
            ["はい、そうです。", "はい、そうです", "はい、そうです。", "次の台詞"],
        )

    def test_fast_ascending_numeric_burst_is_removed(self) -> None:
        subtitles = [
            self._sub(1, 0, "대사"),
            self._sub(2, 1, "11"),
            self._sub(3, 2, "12"),
            self._sub(4, 3, "13"),
            self._sub(5, 4, "14"),
            self._sub(6, 5, "다음 대사"),
        ]

        self.assertEqual(count_sequential_numeric_runs(subtitles), 1)
        filtered = filter_junk_subtitles(
            subtitles,
            remove_sequential_numbers=4,
        )
        self.assertEqual([sub.content for sub in filtered], ["대사", "다음 대사"])

    def test_short_or_slow_numeric_mentions_are_preserved(self) -> None:
        subtitles = [
            self._sub(1, 0, "11"),
            self._sub(2, 1, "12"),
            self._sub(3, 2, "13"),
            self._sub(4, 20, "14"),
        ]
        filtered = filter_junk_subtitles(
            subtitles,
            remove_sequential_numbers=4,
        )
        self.assertEqual(len(filtered), 4)

    def test_skipped_ordinal_rank_burst_is_removed(self) -> None:
        subtitles = [
            self._sub(1, 0, "1등"),
            self._sub(2, 1, "3등"),
            self._sub(3, 2, "5등"),
            self._sub(4, 3, "6등"),
            self._sub(5, 4, "다음 대사"),
        ]

        filtered = filter_junk_subtitles(
            subtitles,
            remove_sequential_numbers=4,
        )
        self.assertEqual([sub.content for sub in filtered], ["다음 대사"])

    def test_intro_repeated_phrase_burst_is_removed_entirely(self) -> None:
        subtitles = [
            self._sub(1, 5, "はい、そうです。"),
            self._sub(2, 6, "はい、そうです"),
            self._sub(3, 7, "はい、そうです。"),
            self._sub(4, 120, "본편 대사"),
        ]

        filtered = filter_intro_ghost_subtitles(subtitles)

        self.assertEqual([sub.content for sub in filtered], ["본편 대사"])
        self.assertEqual([sub.index for sub in filtered], [1])

    def test_isolated_intro_line_is_removed_but_dialogue_cluster_is_kept(self) -> None:
        subtitles = [
            self._sub(1, 5, "고립된 한 줄"),
            self._sub(2, 30, "이어지는 대사 하나"),
            self._sub(3, 35, "이어지는 대사 둘"),
            self._sub(4, 40, "이어지는 대사 셋"),
            self._sub(5, 120, "본편 대사"),
        ]

        filtered = filter_intro_ghost_subtitles(subtitles)

        self.assertEqual(
            [sub.content for sub in filtered],
            ["이어지는 대사 하나", "이어지는 대사 둘", "이어지는 대사 셋", "본편 대사"],
        )

    def test_known_hallucination_is_removed_only_inside_intro_window(self) -> None:
        subtitles = [
            self._sub(1, 5, "시청해 주셔서 감사합니다"),
            self._sub(2, 120, "감사합니다"),
        ]

        filtered = filter_intro_ghost_subtitles(subtitles)

        self.assertEqual([sub.content for sub in filtered], ["감사합니다"])

    def test_common_conversational_phrases_are_kept_outside_intro(self) -> None:
        subtitles = [
            self._sub(1, 0, "감사합니다."),
            self._sub(2, 5, "ありがとうございました"),
            self._sub(3, 10, "お願いします"),
            self._sub(4, 15, "いいね"),
            self._sub(5, 20, "시청해 주셔서 감사합니다"),
        ]

        filtered = filter_junk_subtitles(subtitles, remove_hallucinations=True)

        self.assertEqual(
            [sub.content for sub in filtered],
            ["감사합니다.", "ありがとうございました", "お願いします", "いいね"],
        )

    def test_extended_credit_phrase_is_removed_inside_intro_window(self) -> None:
        subtitles = [
            self._sub(1, 5, "자막 제공 및 광고를 포함하고 있습니다."),
            self._sub(2, 20, "실제 대사 하나"),
            self._sub(3, 24, "실제 대사 둘"),
        ]

        filtered = filter_intro_ghost_subtitles(subtitles)
        self.assertEqual(
            [sub.content for sub in filtered],
            ["실제 대사 하나", "실제 대사 둘"],
        )

    def test_repeated_dialogue_after_intro_window_is_untouched(self) -> None:
        subtitles = [
            self._sub(1, 100, "はい、そうです。"),
            self._sub(2, 101, "はい、そうです"),
            self._sub(3, 102, "はい、そうです。"),
        ]

        filtered = filter_intro_ghost_subtitles(subtitles)

        self.assertEqual(len(filtered), 3)

    def test_japanese_subtitle_credit_hallucinations_are_removed_anywhere(self) -> None:
        subtitles = [
            self._sub(1, 3700, "審査員枠1人目は?"),
            self._sub(2, 3705, "日本語字幕"),
            self._sub(3, 3710, "日本語字幕作成者 初音ミク"),
            self._sub(4, 3720, "日本語字幕作成 by 天神子兎音"),
            self._sub(5, 3730, "字幕について説明します"),
        ]

        filtered = filter_junk_subtitles(subtitles)

        self.assertEqual(
            [sub.content for sub in filtered],
            ["審査員枠1人目は?", "字幕について説明します"],
        )

    def test_ai_deletion_placeholders_are_not_rendered_as_subtitles(self) -> None:
        subtitles = [
            self._sub(1, 100, "本編の発話"),
            self._sub(2, 110, "（削除）"),
            self._sub(3, 120, "[removed]"),
        ]

        filtered = filter_junk_subtitles(subtitles)

        self.assertEqual([sub.content for sub in filtered], ["本編の発話"])

    def test_syllable_loop_hallucination_is_filtered(self) -> None:
        subtitles = [
            self._sub(1, 100, "정상적인 대사입니다."),
            self._sub(2, 110, "따라" + "라" * 50),
            self._sub(3, 120, "아 진짜 진짜 진짜 대박이다"),  # 자연스러운 일상 반복은 보존
        ]

        filtered = filter_junk_subtitles(subtitles)

        self.assertEqual(
            [sub.content for sub in filtered],
            ["정상적인 대사입니다.", "아 진짜 진짜 진짜 대박이다"],
        )

    def test_physically_impossible_speech_is_filtered(self) -> None:
        subtitles = [
            srt.Subtitle(
                index=1,
                start=timedelta(seconds=10),
                end=timedelta(seconds=10.1),
                content="가" * 500,  # 0.1초에 500자
            ),
            srt.Subtitle(
                index=2,
                start=timedelta(seconds=11),
                end=timedelta(seconds=13),
                content="안녕하세요 반갑습니다.",
            ),
        ]

        filtered = filter_junk_subtitles(subtitles)

        self.assertEqual([sub.content for sub in filtered], ["안녕하세요 반갑습니다."])


class InitialGapRescueConfigTests(unittest.TestCase):
    def test_session_snapshot_can_disable_initial_gap_rescue(self) -> None:
        subtitle = srt.Subtitle(
            index=1,
            start=timedelta(seconds=60),
            end=timedelta(seconds=61),
            content="첫 대사",
        )
        engine = AsyncMock()

        with patch.object(settings, "stt_rescue_initial_gap", True):
            result = __import__("asyncio").run(
                rescue_initial_gap_subtitles(
                    session_id="session",
                    engine=engine,
                    stt_audio_path=Path("unused.wav"),
                    subtitles=[subtitle],
                    context_hint="",
                    session_cfg={"stt_rescue_initial_gap": False},
                )
            )

        self.assertEqual(result, [subtitle])
        engine.transcribe.assert_not_awaited()


class KoCorrectionGuardTests(unittest.TestCase):
    @staticmethod
    def _sub(text: str) -> srt.Subtitle:
        return srt.Subtitle(
            index=1,
            start=timedelta(seconds=1),
            end=timedelta(seconds=2),
            content=text,
        )

    def test_semantic_rewrite_is_reverted(self) -> None:
        original = [self._sub("목숨이 이거 사기템 아니야?")]
        corrected = [self._sub("당신의 삶은 사기입니다.")]

        stabilized, reverted = stabilize_ko_corrections(original, corrected, [])

        self.assertEqual(stabilized[0].content, original[0].content)
        self.assertEqual(reverted, 1)

    def test_nearby_known_name_is_canonicalized(self) -> None:
        original = [self._sub("존방님 되게 신났네")]
        corrected = [self._sub("존방님 되게 신났네")]

        stabilized, reverted = stabilize_ko_corrections(
            original,
            corrected,
            ["존박"],
        )

        self.assertEqual(stabilized[0].content, "존박님 되게 신났네")
        self.assertEqual(reverted, 0)

    def test_two_character_name_does_not_replace_ordinary_word(self) -> None:
        original = [self._sub("존나 신났네")]
        corrected = [self._sub("존나 신났네")]

        stabilized, reverted = stabilize_ko_corrections(
            original,
            corrected,
            ["존박"],
        )

        self.assertEqual(stabilized[0].content, "존나 신났네")
        self.assertEqual(reverted, 0)


class ReviewStageFaultToleranceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ko_correction_failure_falls_back_to_original_subtitles(self) -> None:
        from app.services.pipeline_stages.review_stage import run_ko_correction_pipeline

        with tempfile.TemporaryDirectory() as tmp_dir:
            srt_path = Path(tmp_dir) / "test.srt"
            srt_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n안녕하세요\n\n", encoding="utf-8")
            engine_mock = AsyncMock()
            engine_mock.correct_ko_srt.side_effect = RuntimeError("Gemini MAX_TOKENS")
            with patch("app.services.pipeline_stages.review_stage.create_review_engine", return_value=engine_mock):
                res_path = await run_ko_correction_pipeline(
                    session_id="test_session",
                    ko_srt_path=srt_path,
                    get_session_config_fn=lambda _: {},
                    set_session_status_fn=lambda *args: None,
                    unload_ollama_fn=AsyncMock(),
                )
            self.assertEqual(res_path, srt_path)
            self.assertIn("안녕하세요", res_path.read_text(encoding="utf-8"))

    async def test_ja_review_failure_falls_back_to_original_subtitles(self) -> None:
        from app.services.pipeline_stages.review_stage import run_review_pipeline

        with tempfile.TemporaryDirectory() as tmp_dir:
            ko_path = Path(tmp_dir) / "test_ko.srt"
            ja_path = Path(tmp_dir) / "test_ja.srt"
            ko_path.write_text("1\n00:00:01,000 --> 00:00:02,000\n안녕하세요\n\n", encoding="utf-8")
            ja_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n", encoding="utf-8")
            engine_mock = AsyncMock()
            engine_mock.review_srt_file.side_effect = RuntimeError("Gemini MAX_TOKENS")
            with (
                patch("app.services.pipeline_stages.review_stage.create_review_engine", return_value=engine_mock),
                patch("app.services.pipeline_stages.review_stage.settings") as review_settings,
            ):
                review_settings.stt_diagnostics_dir = Path(tmp_dir)
                review_settings.review_batch_size = 30
                res_path = await run_review_pipeline(
                    session_id="test_session",
                    ko_srt_path=ko_path,
                    ja_srt_path=ja_path,
                    get_session_config_fn=lambda _: {},
                    set_session_status_fn=lambda *args: None,
                    unload_ollama_fn=AsyncMock(),
                )
            self.assertEqual(res_path, ja_path)
            self.assertIn("こんにちは", res_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
