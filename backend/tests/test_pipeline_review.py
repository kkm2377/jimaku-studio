from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import srt

from app.services import pipeline
from app.services.review.ollama import OllamaReviewEngine


class JapaneseReviewPipelineTests(unittest.TestCase):

    def test_review_preserves_continuation_lines_and_next_cue(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        result = engine._parse_review_response(
            "143|それなら明日は僕がスーパーデート権を\nヒョンスクさんに使います\n"
            "144|- はい\n- ありがとうございます\n145|次の字幕",
            ["내일 현숙 님한테 쓸게요", "- 네\n- 감사합니다", "다음 자막"],
            ["元の一行目", "元の二行目", "元の三行目"],
            143,
        )
        self.assertEqual(result, [
            "それなら明日は僕がスーパーデート権を\nヒョンスクさんに使います",
            "- はい\n- ありがとうございます",
            "次の字幕",
        ])

    def test_review_numbered_fallback_keeps_multiline_dialogue(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        self.assertEqual(engine._parse_review_response(
            "1. - 何の話？\n- 真面目な話\n2. 次の字幕",
            ["- 무슨 얘기?\n- 무거운 얘기", "다음 자막"],
            ["元の字幕", "次の字幕"], 1,
        ), ["- 何の話？\n- 真面目な話", "次の字幕"])

    def test_review_keeps_complete_translation_when_second_speaker_is_removed(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        original = "- はい、はい\n- ありがとうございます"
        self.assertEqual(engine._parse_review_response(
            "144|- はい", ["- 네, 네\n- 감사합니다"], [original], 144,
        ), [original])

    def test_review_on_flattened_input_keeps_both_speakers(self) -> None:
        # 교정 입력은 줄바꿈을 공백으로 펴서 보내므로, 같은 줄의 두 화자도 두 명으로 봐야 합니다.
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        self.assertEqual(engine._parse_review_response(
            "7|- はい、そうです - ありがとうございます",
            ["- 네 맞아요\n- 감사합니다"], ["- はい\n- ありがとう"], 7,
        ), ["- はい、そうです - ありがとうございます"])

    def test_review_dropping_speaker_from_space_joined_translation_is_rejected(self) -> None:
        # 로컬 번역은 이어지는 줄을 공백으로 합치므로 원래 번역에도 줄바꿈이 없습니다.
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        original = "- はい、はい - ありがとうございます"
        self.assertEqual(engine._parse_review_response(
            "8|- はい", ["- 네, 네\n- 감사합니다"], [original], 8,
        ), [original])

    def test_review_cannot_introduce_hangul_into_japanese_translation(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        original = "序盤に話す方がよかったです"
        self.assertEqual(engine._parse_review_response(
            "1|序반に話す方がよかったです", ["초반에 얘기하는 게 더 좋았어요"], [original], 1,
        ), [original])

    def test_review_preserves_translation_when_response_is_only_a_number(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        self.assertEqual(engine._parse_review_response(
            "1|2\n2|4", ["너무 좋아", "네 명"], ["とてもいい", "4"], 1,
        ), ["とてもいい", "4"])

    def test_review_preserves_translation_when_response_contains_only_symbols(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        self.assertEqual(engine._parse_review_response(
            "1|♪\n2|…", ["영어 가사", "다음 대사"], ["歌詞の訳", "次の台詞"], 1,
        ), ["歌詞の訳", "次の台詞"])

    def test_exhausted_api_error_is_not_retried_by_batch_loop(self) -> None:
        from app.services.review.ollama import ReviewApiExhaustedError

        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._invoke_api = AsyncMock(side_effect=ReviewApiExhaustedError("429 quota"))
        with patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(ReviewApiExhaustedError):
                asyncio.run(engine._call_and_parse_review("s", "u", ["원문"], ["原文"], 1))
        # 엔진 안에서 이미 재시도했으므로 배치 루프는 한 번만 부릅니다.
        self.assertEqual(engine._invoke_api.await_count, 1)

    def test_every_review_batch_prompt_carries_glossary(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine.analyze_context = AsyncMock(return_value="モデルが作った文脈ガイド")
        prompts: list[str] = []

        async def fake_invoke(system_prompt, user_message, **_kwargs):
            prompts.append(system_prompt)
            return "1|ベクヒョン、行こう"

        engine._invoke_api = fake_invoke
        with tempfile.TemporaryDirectory() as tmp:
            ko = Path(tmp) / "ko.srt"
            ja = Path(tmp) / "ja.srt"
            ko.write_text("1\n00:00:01,000 --> 00:00:02,000\n백현 가자\n", encoding="utf-8")
            ja.write_text("1\n00:00:01,000 --> 00:00:02,000\nペッキョン、行こう\n", encoding="utf-8")
            asyncio.run(engine.review_srt_file(ko, ja, ja, context_hint="백현=ベクヒョン"))
        self.assertTrue(prompts)
        self.assertTrue(all("백현→ベクヒョン" in prompt for prompt in prompts))

    def test_partial_review_response_keeps_missing_lines_from_source(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._call_api_async = AsyncMock(return_value=(
            "391|修正された一行目\n"
            "392|修正された二行目\n"
            "393|修正された三行目\n"
            "394|\n395|\n396|\n397|\n398|\n399|"
        ))

        originals = [f"原文{i}" for i in range(391, 400)]
        with patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()):
            reviewed = asyncio.run(engine._call_and_parse_review(
                "system",
                "user",
                originals,
                originals,
                391,
            ))

        self.assertEqual(
            reviewed,
            ["修正された一行目", "修正された二行目", "修正された三行目", *originals[3:]],
        )
        self.assertEqual(engine._call_api_async.await_count, 3)

    def test_unavailable_review_service_still_fails_after_retries(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._call_api_async = AsyncMock(side_effect=RuntimeError("service unavailable"))

        with (
            patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()),
            self.assertRaisesRegex(RuntimeError, "AI 교정 배치가 3회 실패"),
        ):
            asyncio.run(
                engine._call_and_parse_review(
                    "system",
                    "user",
                    ["原文"],
                    ["原文"],
                    1,
                )
            )

        self.assertEqual(engine._call_api_async.await_count, 3)

    def test_zero_based_review_response_is_rejected_instead_of_shifting(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        with self.assertRaisesRegex(Exception, "기대 범위"):
            engine._parse_review_response(
                "0|가\n1|나\n2|다",
                ["첫째 원문", "둘째 원문", "셋째 원문"],
                ["第一原文", "第二原文", "第三原文"],
                1,
            )

    def test_unparseable_review_response_is_not_marked_successful(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        engine._call_api_async = AsyncMock(return_value="번호 없는 일반 텍스트")
        with (
            patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()),
            self.assertRaisesRegex(RuntimeError, "하나도 파싱하지 못했습니다"),
        ):
            asyncio.run(
                engine._call_and_parse_review(
                    "system",
                    "user",
                    ["원문"],
                    ["原文"],
                    1,
                )
            )

    def test_review_runs_and_writes_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ko_path = Path(tmp_dir) / "sample.ko.srt"
            ja_path = Path(tmp_dir) / "sample.ja.srt"
            ko_path.write_text("", encoding="utf-8")
            ja_path.write_text("", encoding="utf-8")

            with (
                patch.object(pipeline, "is_review_pipeline_enabled", return_value=True),
                patch.object(
                    pipeline,
                    "run_review_pipeline",
                    new=AsyncMock(return_value=ja_path),
                ) as review_mock,
                patch.object(pipeline, "set_session_status") as status_mock,
            ):
                result = asyncio.run(
                    pipeline._review_japanese_translation("session-1", ko_path, ja_path)
                )

            self.assertEqual(result, ja_path)
            review_mock.assert_awaited_once_with("session-1", ko_path, ja_path)
            status_mock.assert_called_once_with(
                "session-1", "waiting_review", "일본어 AI 교정 대기..."
            )
            self.assertTrue(pipeline._has_checkpoint(ja_path, "reviewed"))

    def test_disabled_review_leaves_translation_untouched(self) -> None:
        ja_path = Path("/tmp/jimaku-review-disabled.srt")
        with (
            patch.object(pipeline, "is_review_pipeline_enabled", return_value=False),
            patch.object(pipeline, "run_review_pipeline", new=AsyncMock()) as review_mock,
        ):
            result = asyncio.run(
                pipeline._review_japanese_translation(
                    "session-2",
                    Path("/tmp/jimaku-review-disabled-ko.srt"),
                    ja_path,
                )
            )

        self.assertEqual(result, ja_path)
        review_mock.assert_not_awaited()

    def test_review_preserves_all_japanese_lines_when_counts_differ(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ko_path = Path(tmp_dir) / "sample.ko.srt"
            ja_path = Path(tmp_dir) / "sample.ja.srt"
            ko_path.write_text(
                srt.compose([
                    srt.Subtitle(
                        index=1,
                        start=timedelta(seconds=0),
                        end=timedelta(seconds=1),
                        content="첫 줄",
                    )
                ]),
                encoding="utf-8",
            )
            ja_path.write_text(
                srt.compose([
                    srt.Subtitle(
                        index=1,
                        start=timedelta(seconds=0),
                        end=timedelta(seconds=1),
                        content="一行目",
                    ),
                    srt.Subtitle(
                        index=2,
                        start=timedelta(seconds=2),
                        end=timedelta(seconds=3),
                        content="二行目",
                    ),
                ]),
                encoding="utf-8",
            )

            engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
            engine.analyze_context = AsyncMock(return_value="テスト用ガイド")
            engine.review_batch = AsyncMock(return_value=["一行目", "二行目"])

            asyncio.run(engine.review_srt_file(ko_path, ja_path, ja_path, batch_size=10))

            reviewed = list(srt.parse(ja_path.read_text(encoding="utf-8")))
            self.assertEqual([sub.content for sub in reviewed], ["一行目", "二行目"])
            self.assertEqual(reviewed[1].start.total_seconds(), 2.0)
            self.assertEqual(
                engine.review_batch.await_args.kwargs["ko_texts"],
                ["첫 줄", ""],
            )

    def test_review_never_writes_a_short_or_long_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ko = Path(tmp_dir) / "ko.srt"
            ja = Path(tmp_dir) / "ja.srt"
            ko.write_text("1\n00:00:01,000 --> 00:00:02,000\n첫 대사\n\n2\n00:00:03,000 --> 00:00:04,000\n둘째 대사\n\n", encoding="utf-8")
            ja.write_text("1\n00:00:01,000 --> 00:00:02,000\n最初の台詞\n\n2\n00:00:03,000 --> 00:00:04,000\n二番目の台詞\n\n", encoding="utf-8")
            for method in ("review_srt_file", "review_srt_file_ja_only", "correct_ko_srt"):
                for output in (["一行"], ["一行", "二行", "三行"]):
                    with self.subTest(method=method, count=len(output)):
                        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
                        engine.analyze_context = AsyncMock(return_value="")
                        engine.analyze_context_ja_only = AsyncMock(return_value="")
                        engine.analyze_ko_context = AsyncMock(return_value="")
                        engine.review_batch = AsyncMock(return_value=output)
                        engine.review_batch_ja_only = AsyncMock(return_value=output)
                        engine.correct_ko_batch = AsyncMock(return_value=output)
                        path = ko if method == "correct_ko_srt" else ja
                        original = path.read_text(encoding="utf-8")
                        args = (ko, ja, ja) if method == "review_srt_file" else (path, path)
                        with self.assertRaises(ValueError):
                            asyncio.run(getattr(engine, method)(*args, batch_size=10))
                        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_review_preserves_nonsequential_source_indices_and_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ko = Path(tmp_dir) / "ko.srt"
            ja = Path(tmp_dir) / "ja.srt"
            def write(path, contents):
                path.write_text(srt.compose([
                    srt.Subtitle(3, timedelta(seconds=2), timedelta(seconds=3), contents[0]),
                    srt.Subtitle(7, timedelta(seconds=1), timedelta(seconds=2), contents[1]),
                ], reindex=False), encoding="utf-8")
            for method in ("review_srt_file", "review_srt_file_ja_only", "correct_ko_srt"):
                with self.subTest(method=method):
                    write(ko, ["첫 대사", "둘째 대사"])
                    write(ja, ["最初", "次"])
                    engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
                    engine.analyze_context = AsyncMock(return_value="")
                    engine.analyze_context_ja_only = AsyncMock(return_value="")
                    engine.analyze_ko_context = AsyncMock(return_value="")
                    engine.review_batch = AsyncMock(return_value=["最初", "次"])
                    engine.review_batch_ja_only = AsyncMock(return_value=["最初", "次"])
                    engine.correct_ko_batch = AsyncMock(return_value=["첫 대사", "둘째 대사"])
                    path = ko if method == "correct_ko_srt" else ja
                    args = (ko, ja, ja) if method == "review_srt_file" else (path, path)
                    asyncio.run(getattr(engine, method)(*args, batch_size=10))
                    self.assertEqual([x.index for x in srt.parse(path.read_text())], [3, 7])

if __name__ == "__main__":

    unittest.main()


class BackgroundJobStallTests(unittest.TestCase):
    """멈춘 작업을 '진행 중'으로 전시하면 안 됩니다.

    실제 3분짜리 STT 가 화면에 "재시작 1시간 16분" 으로 몇 시간 동안
    진행 중으로 남은 적이 있습니다. 경과 시간만으로는 멈춤을 알 수 없습니다.
    """

    def _state(self, age_seconds, now):
        from datetime import datetime, timezone
        iso = datetime.fromtimestamp(now - age_seconds, timezone.utc).isoformat()
        return {"updated_at": iso}

    def test_freshly_updated_job_is_running(self):
        from app.services.background_jobs import describe_idle
        now = time.time()
        for age in (5, 60, 840):          # 14분까지는 정상 작업으로 봅니다
            stalled, idle = describe_idle(self._state(age, now), now)
            self.assertFalse(stalled, f"{age}초 째 갱신된 작업을 멈췄다고 하면 안 됩니다")
            self.assertAlmostEqual(idle, age, delta=2)

    def test_long_silence_is_reported_as_stalled(self):
        from app.services.background_jobs import describe_idle
        now = time.time()
        for age in (3600, 28800):         # 1시간, 8시간
            stalled, idle = describe_idle(self._state(age, now), now)
            self.assertTrue(stalled, f"{age}초간 갱신 없음은 멈춤입니다")
            self.assertAlmostEqual(idle, age, delta=2)

    def test_missing_timestamp_is_not_flagged_as_stalled(self):
        """갱신 시각이 없으면 오탐으로 표시되면 안 됩니다."""
        from app.services.background_jobs import describe_idle
        self.assertEqual(describe_idle({}), (False, None))
        self.assertEqual(describe_idle({"updated_at": "훼손됨"}), (False, None))

    def test_session_progress_prevents_stale_registry_misreport(self):
        now = time.time()
        registry = self._state(7200, now)
        fresh = self._state(30, now)["updated_at"]
        from app.services.background_jobs import describe_idle
        stalled, idle = describe_idle(registry, now, session_updated_at=fresh)
        self.assertFalse(stalled)
        self.assertAlmostEqual(idle, 30, delta=2)

    def test_threshold_exceeds_slowest_real_stage(self):
        from app.services.background_jobs import STALL_AFTER_SECONDS
        # 실측 기준 가장 느린 단계(전체 STT)가 3분 남짓이므로 15분이면 충분
        self.assertGreaterEqual(STALL_AFTER_SECONDS, 600.0)
