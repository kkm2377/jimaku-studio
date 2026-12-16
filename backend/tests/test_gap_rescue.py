from __future__ import annotations

import unittest
import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import srt

from app.services.stt.gap_rescue import (
    SubtitleGap,
    find_internal_gaps,
    fit_recovered_subtitles_to_gap,
    merge_gap_recoveries,
    select_speech_gaps,
)
from app.services.stt.base import STTEngine
from app.services import pipeline


def subtitle(index: int, start: float, end: float, text: str) -> srt.Subtitle:
    return srt.Subtitle(
        index=index,
        start=timedelta(seconds=start),
        end=timedelta(seconds=end),
        content=text,
    )


class GapDetectionTests(unittest.TestCase):
    def test_finds_only_internal_gaps_in_configured_range(self) -> None:
        subtitles = [
            subtitle(1, 1.0, 3.0, "첫 문장"),
            subtitle(2, 4.0, 5.0, "짧은 간격"),
            subtitle(3, 9.0, 10.0, "복구 대상"),
            subtitle(4, 30.0, 31.0, "너무 긴 간격"),
        ]

        gaps = find_internal_gaps(subtitles, min_gap_seconds=2.0, max_gap_seconds=10.0)

        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].start, 5.0)
        self.assertEqual(gaps[0].end, 9.0)

    def test_selects_gap_only_when_speech_amount_and_ratio_pass(self) -> None:
        gaps = [
            SubtitleGap(index=1, start=5.0, end=10.0),
            SubtitleGap(index=2, start=20.0, end=30.0),
        ]
        speech = [
            {"start": 6.0, "end": 8.0},
            {"start": 20.0, "end": 20.4},
        ]

        selected = select_speech_gaps(
            gaps,
            speech,
            min_speech_seconds=0.6,
            min_speech_ratio=0.12,
        )

        self.assertEqual([gap.index for gap in selected], [1])
        self.assertAlmostEqual(selected[0].speech_seconds, 2.0)
        self.assertAlmostEqual(selected[0].speech_ratio, 0.4)


class GapRecoveryTests(unittest.TestCase):
    def test_recovered_times_are_shifted_and_clamped_to_gap(self) -> None:
        gap = SubtitleGap(index=1, start=10.0, end=15.0, speech_seconds=3.0)
        recovered = [
            subtitle(1, 0.5, 3.0, "누락된 대사"),
            subtitle(2, 6.0, 6.1, "공백 밖"),
        ]

        fitted = fit_recovered_subtitles_to_gap(
            recovered,
            gap,
            window_start=9.0,
        )

        self.assertEqual(len(fitted), 1)
        self.assertEqual(fitted[0].start.total_seconds(), 10.0)
        self.assertEqual(fitted[0].end.total_seconds(), 12.0)
        self.assertEqual(fitted[0].content, "누락된 대사")

    def test_context_prompt_echo_is_rejected(self) -> None:
        gap = SubtitleGap(index=1, start=10.0, end=15.0, speech_seconds=3.0)
        recovered = [subtitle(1, 1.0, 4.0, "이광수 김우빈 도경수 김기방")]

        fitted = fit_recovered_subtitles_to_gap(
            recovered,
            gap,
            window_start=9.0,
            context_hint="이광수 김우빈 도경수 김기방",
        )

        self.assertEqual(fitted, [])

    def test_candidate_without_local_speech_overlap_is_rejected(self) -> None:
        gap = SubtitleGap(index=1, start=10.0, end=15.0, speech_seconds=1.0)
        recovered = [subtitle(1, 0.0, 1.0, "침묵 구간 환각")]

        fitted = fit_recovered_subtitles_to_gap(
            recovered,
            gap,
            window_start=10.0,
            speech_segments=[{"start": 13.0, "end": 14.0}],
        )

        self.assertEqual(fitted, [])

    def test_merge_preserves_originals_and_rejects_overlap_and_machine_duplicate(self) -> None:
        originals = [
            subtitle(1, 0.0, 2.0, "안녕"),
            subtitle(2, 8.0, 10.0, "다음 문장"),
        ]
        recovered = [
            subtitle(1, 3.0, 4.0, "복구 문장"),
            subtitle(2, 1.5, 2.5, "기존과 겹침"),
            # 기계 산물: 이웃 자막과 쉼 없이(0.05초) 이어진 같은 문구 재방출
            subtitle(3, 7.85, 7.95, "다음 문장"),
        ]

        merged, accepted = merge_gap_recoveries(originals, recovered)

        self.assertEqual([sub.content for sub in accepted], ["복구 문장"])
        self.assertEqual([sub.content for sub in merged], ["안녕", "복구 문장", "다음 문장"])
        self.assertEqual([sub.index for sub in merged], [1, 2, 3])

    def test_merge_keeps_real_repeated_line_after_short_pause(self) -> None:
        # 0.5초 뒤에 같은 말을 되풀이한 실제 대화는 기계 산물이 아닙니다.
        originals = [
            subtitle(1, 8.0, 10.0, "다음 문장"),
        ]
        recovered = [
            subtitle(1, 6.5, 7.5, "다음 문장"),
        ]

        merged, accepted = merge_gap_recoveries(originals, recovered)

        self.assertEqual([sub.content for sub in accepted], ["다음 문장"])
        self.assertEqual([sub.content for sub in merged], ["다음 문장", "다음 문장"])


class FakeRescueEngine(STTEngine):
    async def transcribe(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        return []

    async def transcribe_rescue(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        return [subtitle(1, 1.5, 3.5, "되찾은 대사")]


class GapRecoveryPipelineTests(unittest.TestCase):
    def test_pipeline_rescans_speech_gap_and_keeps_original_timeline(self) -> None:
        originals = [
            subtitle(1, 0.0, 2.0, "앞 문장"),
            subtitle(2, 8.0, 10.0, "뒤 문장"),
        ]
        speech_detector = MagicMock(return_value=[{"start": 3.0, "end": 7.0}])

        with (
            patch("app.services.stt.vad.get_speech_segments", speech_detector),
            patch("app.services.pipeline_stages.rescue_stage.extract_audio_segment", new=AsyncMock(return_value=Path("/tmp/test-segment.wav"))),
            patch.object(pipeline, "set_session_status"),
            patch("app.services.pipeline_stages.rescue_stage.write_gap_rescue_report", return_value=None),
        ):
            merged = asyncio.run(pipeline._rescue_internal_gap_subtitles(
                session_id="test-session",
                engine=FakeRescueEngine(),
                raw_audio_path=Path("/tmp/test-gap.wav"),
                primary_audio_path=Path("/tmp/test-gap.wav"),
                subtitles=originals,
                context_hint="",
                language="ko",
                audio_duration=12.0,
                session_cfg={
                    "stt_gap_rescue_enabled": True,
                    "stt_gap_rescue_min_gap_seconds": 2.0,
                    "stt_gap_rescue_max_gap_seconds": 20.0,
                    "stt_gap_rescue_padding_seconds": 1.0,
                    "stt_gap_rescue_min_speech_seconds": 0.5,
                    "stt_gap_rescue_min_speech_ratio": 0.1,
                },
            ))

        self.assertEqual([sub.content for sub in merged], ["앞 문장", "되찾은 대사", "뒤 문장"])
        self.assertEqual(merged[1].start.total_seconds(), 2.5)
        self.assertEqual(merged[1].end.total_seconds(), 4.5)


if __name__ == "__main__":
    unittest.main()
