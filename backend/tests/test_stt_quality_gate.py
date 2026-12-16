"""STT 자막 수 품질 게이트 회귀 테스트.

가장 위험한 종류의 버그입니다. 느려지는 건 눈에 보이지만, **자막이 거의
안 나왔는데 "완료" 로 통과하는 것**은 조용히 사용자에게 불량 자막을
전달합니다.

실제로 일어났습니다: 77분 오디오에 자막 85개(분당 1.2개, 오디오 커버리지
23%, 8~13분짜리 공백)가 "자막 작성이 완료되었습니다" 로 통과했습니다.
원인은 로컬 fallback 모델을 잘못 골랐지만, 그것을 게이트가 잡아내지 못한
것이 진짜 결함이었습니다.
"""

import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import srt

from app.config import settings
from app.services.pipeline_stages.stt_stage import (
    _assess_ko_srt_quality_file,
    _assess_ko_subtitle_quality,
    _should_retry_stt_quality,
)


def make_subs(count, span_minutes, prefix="대사"):
    """일정한 간격으로 자막을 만들어 분당 자막 수를 조절합니다."""
    if count <= 0:
        return []
    step = (span_minutes * 60.0) / count
    return [
        srt.Subtitle(
            index=i + 1,
            start=timedelta(seconds=i * step),
            end=timedelta(seconds=i * step + step * 0.8),
            content=f"{prefix} {i}",
        )
        for i in range(count)
    ]


class SubtitleDensityMetricTests(unittest.TestCase):
    def test_metrics_include_density_and_coverage(self):
        metrics = _assess_ko_subtitle_quality(make_subs(2194, 127.1))
        self.assertAlmostEqual(metrics["duration_minutes"], 127.1, delta=1.0)
        self.assertAlmostEqual(metrics["subtitles_per_minute"], 17.3, delta=1.0)
        self.assertGreater(metrics["coverage_ratio"], 0.0)
        self.assertLessEqual(metrics["coverage_ratio"], 1.0)

    def test_empty_result_reports_density_keys(self):
        metrics = _assess_ko_subtitle_quality([])
        for key in ("duration_minutes", "subtitles_per_minute", "coverage_ratio"):
            self.assertIn(key, metrics)

    def test_unreadable_file_reports_density_keys(self):
        metrics = _assess_ko_srt_quality_file(Path("/nonexistent/none.srt"))
        self.assertIn("subtitles_per_minute", metrics)
        self.assertEqual(metrics["total"], 0.0)


class SubtitleDensityGateTests(unittest.TestCase):
    """자막이 적을수록 실패로 판정되어야 합니다."""

    def test_healthy_episode_passes(self):
        metrics = _assess_ko_subtitle_quality(make_subs(2194, 127.1))
        self.assertFalse(_should_retry_stt_quality(metrics))

    def test_the_actual_85_cue_failure_is_now_caught(self):
        # 20260926_105232_ae3fa1 실측: 85개 / 71.7분 / 커버리지 23%
        metrics = _assess_ko_subtitle_quality(make_subs(85, 71.7))
        self.assertAlmostEqual(metrics["subtitles_per_minute"], 1.2, delta=0.2)
        self.assertTrue(
            _should_retry_stt_quality(metrics),
            "자막 85개인 회차가 '완료'로 통과해서는 안 됩니다",
        )

    def test_low_density_is_caught_even_with_thousands_of_cues(self):
        """자막 수가 많아도 분당 밀도가 낮으면 인식 실패입니다."""
        # 3000개지만 10시간에 걸쳐 나오면 분당 5개 — 정상 방송보다 크게 부족합니다.
        metrics = _assess_ko_subtitle_quality(make_subs(3000, 600.0))
        self.assertEqual(metrics["total"], 3000)
        self.assertLess(metrics["subtitles_per_minute"], 15.0)
        self.assertTrue(
            _should_retry_stt_quality(metrics),
            "분당 밀도가 낮으면 자막 수가 많아도 실패여야 합니다",
        )

    def test_short_clip_is_not_penalised_for_being_short(self):
        """30초 클립에 자막 1개(분당 2개)는 정상입니다."""
        metrics = _assess_ko_subtitle_quality(make_subs(1, 0.5))
        self.assertLess(metrics["subtitles_per_minute"], settings.stt_retry_min_per_minute)
        self.assertFalse(
            _should_retry_stt_quality(metrics),
            "짧은 녹음은 분당 자막 수가 낮아도 재시도해선 안 됩니다",
        )

    def test_density_rule_engages_past_the_duration_floor(self):
        floor = settings.stt_retry_min_per_minute_applies_after_minutes
        below = _assess_ko_subtitle_quality(make_subs(5, floor - 1.0))
        self.assertFalse(_should_retry_stt_quality(below))
        above = _assess_ko_subtitle_quality(make_subs(5, floor + 1.0))
        self.assertTrue(_should_retry_stt_quality(above))

    def test_density_threshold_is_configurable_and_sane(self):
        self.assertGreater(settings.stt_retry_min_per_minute, 0.0)
        self.assertLess(settings.stt_retry_min_per_minute, 15.0)

    def test_auto_retry_switch_still_wins(self):
        original = settings.stt_auto_retry_enabled
        try:
            settings.stt_auto_retry_enabled = False
            metrics = _assess_ko_subtitle_quality(make_subs(85, 71.7))
            self.assertFalse(_should_retry_stt_quality(metrics))
        finally:
            settings.stt_auto_retry_enabled = original


class SttModelChoiceTests(unittest.TestCase):
    def test_default_local_model_is_faster_than_large_v3(self):
        """large-v3 는 실시간 배속이라 폴백이 오히려 느립니다."""
        self.assertNotEqual(settings.whisper_model_size, "large-v3")
        self.assertEqual(settings.whisper_model_size, "large-v3-turbo")

    def test_retired_korean_tuning_models_fall_back_safely(self):
        """회귀: ghost613 계열은 TV 방송에서 문장이 깨져 매핑에서 뺐다.

        낡은 세션 스냅샷에 이름이 남아 있으므로 turbo 로 떨어져야 하고,
        조용히 바뀌면 안 되므로 경고가 남아야 합니다.
        """
        from app.services.stt.whisper_mlx import WhisperMLXEngine

        for retired in ("ko-turbo-4bit", "ko-turbo-fp16"):
            engine = WhisperMLXEngine(model_size=retired)
            self.assertNotIn(retired, engine._model_map)
            # 패키지와 모델 캐시가 없는 장비에서도 돌도록 가짜 모듈을 넣습니다.
            fake_hf = types.ModuleType("huggingface_hub")
            fake_hf.snapshot_download = MagicMock(return_value="/fake/cache")
            with (
                patch.object(settings, "ai_model_downloads_enabled", False),
                patch.dict(sys.modules, {"huggingface_hub": fake_hf}),
                self.assertLogs("app.services.stt.whisper_mlx", level="WARNING"),
            ):
                engine._get_model_path()
            fake_hf.snapshot_download.assert_called_once_with(
                repo_id="mlx-community/whisper-large-v3-turbo", local_files_only=True,
            )
            self.assertNotEqual(settings.whisper_model_size, retired)

    def test_long_form_disables_previous_text_conditioning(self):
        """자기 이전 출력에 조건을 걸면 구간을 통째로 건너뜁니다."""
        import inspect

        from app.services.stt.whisper_mlx import WhisperMLXEngine

        source = inspect.getsource(WhisperMLXEngine._transcribe_sync)
        self.assertIn(
            '"condition_on_previous_text": False', source,
            "장시간 전사에서 condition_on_previous_text 를 꺼야 합니다",
        )


class SubtitleGapVisibilityTests(unittest.TestCase):
    def test_huge_gaps_are_visible_in_metrics(self):
        """8~13분 공백은 max_gap_seconds 로 잡혀야 합니다."""
        subs = [
            srt.Subtitle(1, timedelta(seconds=0), timedelta(seconds=3), "첫 대사"),
            srt.Subtitle(2, timedelta(seconds=806), timedelta(seconds=809), "둘째 대사"),
        ]
        metrics = _assess_ko_subtitle_quality(subs)
        self.assertGreater(metrics["max_gap_seconds"], 700.0)
        self.assertGreaterEqual(
            metrics["long_gap_count"], 1.0,
        )


if __name__ == "__main__":
    unittest.main()


class WhisperMLXDefaultModelTests(unittest.TestCase):
    """기본값이 실제 제품 기본값과 어긋나면 안 됩니다.

    생성자 기본값과 미지의 이름 fallback 이 large-v3 로 남아 있으면,
    large-v3 캐시를 지운 뒤 오타 하나로 "모델이 로컬 캐시에 없습니다"
    라는 성질 다른 오류가 납니다.
    """

    def test_default_model_matches_product_default(self):
        from app.config import settings
        from app.services.stt.whisper_mlx import WhisperMLXEngine
        self.assertEqual(WhisperMLXEngine().model_size, settings.whisper_model_size)
        self.assertEqual(WhisperMLXEngine().model_size, "large-v3-turbo")

    def test_unknown_model_name_falls_back_to_default(self):
        from app.services.stt.whisper_mlx import WhisperMLXEngine
        engine = WhisperMLXEngine("large-v3-turb")  # 오타
        fake_hf = types.ModuleType("huggingface_hub")
        fake_hf.snapshot_download = MagicMock(return_value="/fake/cache")
        with (
            patch.object(settings, "ai_model_downloads_enabled", False),
            patch.dict(sys.modules, {"huggingface_hub": fake_hf}),
        ):
            engine._get_model_path()
        fake_hf.snapshot_download.assert_called_once_with(
            repo_id="mlx-community/whisper-large-v3-turbo", local_files_only=True,
        )


class SttRepeatArtifactTests(unittest.TestCase):
    """문장 2회 반복이 게이트를 통과하던 문제.

    게이트는 ``threshold=3`` 을 써서 "같은 문구를 두 번만 보여주는" 실제
    결함 17건을 하나도 잡지 못했습니다. 사람이 되풀이한 말에는 사이에
    쉼이 있다는 점으로 기계 산물과 구분합니다.
    """

    def _cue(self, start, end, text):
        return srt.Subtitle(1, srt.timedelta(seconds=start),
                            srt.timedelta(seconds=end), text)

    def test_back_to_back_duplicate_is_detected(self):
        from app.services.stt.postprocess import find_stt_repeat_artifacts
        subs = [
            self._cue(0, 2, "가나다라"),
            self._cue(2, 4, "가나다라"),   # gap 0 -> 산물
            self._cue(5, 7, "라마바"),
        ]
        self.assertEqual(find_stt_repeat_artifacts(subs), [1])

    def test_genuine_repeat_with_pause_is_kept(self):
        from app.services.stt.postprocess import find_stt_repeat_artifacts
        for gap in (0.5, 2.5, 3.4):
            subs = [self._cue(0, 2, "아"), self._cue(2 + gap, 3 + gap, "아")]
            self.assertEqual(find_stt_repeat_artifacts(subs), [],
                             f"간격 {gap}초는 실제 반복입니다")

    def test_collapse_keeps_first_of_each_run(self):
        from app.services.stt.postprocess import collapse_stt_repeat_artifacts
        subs = [
            self._cue(0, 2, "같은 말"),
            self._cue(2, 4, "같은 말"),
            self._cue(4, 6, "같은 말"),
            self._cue(9, 11, "아"),
            self._cue(13, 15, "아"),
        ]
        kept, dropped = collapse_stt_repeat_artifacts(subs)
        self.assertEqual(dropped, [1, 2], "세 번 반복이면 두 번째부터 제거")
        self.assertEqual([s.content for s in kept],
                         ["같은 말", "아", "아"], "실제 반복 '아' 는 보존")

    def test_collapse_preserves_indices_for_ko_ja_alignment(self):
        """제거 인덱스를 상대 언어에 그대로 쓸 수 있어야 KO/JA 개수가맞습니다."""
        from app.services.stt.postprocess import collapse_stt_repeat_artifacts
        subs = [self._cue(i * 2, i * 2 + 1.5, f"라인{i}") for i in range(6)]
        subs[3] = self._cue(subs[2].end.total_seconds(),
                            subs[2].end.total_seconds() + 1.5, subs[2].content)
        kept, dropped = collapse_stt_repeat_artifacts(subs)
        self.assertEqual(dropped, [3])
        self.assertEqual(len(kept), len(subs) - len(dropped))

    def test_no_duplicate_is_no_op(self):
        from app.services.stt.postprocess import collapse_stt_repeat_artifacts
        subs = [self._cue(i * 2, i * 2 + 1.5, f"라인{i}") for i in range(4)]
        kept, dropped = collapse_stt_repeat_artifacts(subs)
        self.assertEqual(dropped, [])
        self.assertEqual(kept, subs)

    def test_existing_gate_threshold_missed_two_run_duplicates(self):
        """회귀 문서: threshold=3 은 2회 반복을 놓칩니다."""
        from app.services.stt.postprocess import (
            find_consecutive_duplicate_run_positions,
            find_stt_repeat_artifacts,
        )
        subs = [
            self._cue(0, 2, "순간들이 되게 광야를 지나는 것만 같은"),
            self._cue(2, 4, "순간들이 되게 광야를 지나는 것만 같은"),
        ]
        self.assertEqual(find_consecutive_duplicate_run_positions(subs, 3), [])
        self.assertEqual(find_stt_repeat_artifacts(subs), [1])


class ImpossibleSpeechTests(unittest.TestCase):
    def test_negative_duration_long_subtitle_is_impossible(self):
        # end < start 인 40자 이상 큐는 물리적으로 불가능하므로 정크입니다.
        from app.services.stt.postprocess import is_physically_impossible_speech
        self.assertTrue(is_physically_impossible_speech("가" * 40, -1.0))

    def test_short_subtitle_ignores_duration(self):
        from app.services.stt.postprocess import is_physically_impossible_speech
        self.assertFalse(is_physically_impossible_speech("짧은 대사", -1.0))
