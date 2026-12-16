from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import srt

from app.services import pipeline
from app.services.translation.base import (
    RecoverableTranslationError,
    TranslationEngine,
    hangul_to_katakana,
    merge_dual_subtitles,
    translate_text_batch_with_recovery,
    translate_srt_file,
)


def write_srt(path: Path, rows: list[tuple[int, float, float, str]]) -> None:
    subtitles = [
        srt.Subtitle(
            index=index,
            start=timedelta(seconds=start),
            end=timedelta(seconds=end),
            content=text,
        )
        for index, start, end, text in rows
    ]
    path.write_text(srt.compose(subtitles), encoding="utf-8")


class FailingEngine(TranslationEngine):
    async def translate_batch(self, texts: list[str]) -> list[str]:
        raise RuntimeError("model unavailable")


class EchoEngine(TranslationEngine):
    async def translate_batch(self, texts: list[str]) -> list[str]:
        return list(texts)


class ContextFallbackEngine(TranslationEngine):
    async def translate_batch(self, texts: list[str]) -> list[str]:
        mapping = {
            "어, 그렇구나.": "あ、そうなんだ。",
            "경심.": "キョンシム。",
            "아니, 해봐.": "いや、やってみて。",
        }
        return [mapping.get(text, "訳文") for text in texts]


class FailAfterFirstBatchEngine(TranslationEngine):
    def __init__(self) -> None:
        self.calls = 0

    async def translate_batch(self, texts: list[str]) -> list[str]:
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("temporary outage")
        return ["一"]


class RecordingEngine(TranslationEngine):
    def __init__(self) -> None:
        self.inputs: list[list[str]] = []

    async def translate_batch(self, texts: list[str]) -> list[str]:
        self.inputs.append(list(texts))
        return ["二" for _ in texts]


class TranslationQualityTests(unittest.TestCase):
    def test_mixed_language_batch_routes_english_and_preserves_japanese(self):
        from app.services.translation.ollama import OllamaTranslationEngine
        engine = OllamaTranslationEngine(model="translategemma:12b")
        engine._chat = AsyncMock(side_effect=["0|こんにちは。", "0|ありがとう。"])
        result = asyncio.run(engine.translate_batch(["Hello there.", "すごいですね。", "고마워요."]))
        self.assertEqual(result, ["こんにちは。", "すごいですね。", "ありがとう。"])
        first_prompt = engine._chat.await_args_list[0].args[0]["messages"][0]["content"]
        self.assertIn("English (en)", first_prompt)

    def test_long_translation_is_not_silently_truncated(self):
        from app.services.translation.base import _coerce_translation_length, _is_suspicious_translation
        text = "大切な言葉です。" * 30
        self.assertEqual(_coerce_translation_length(["source"], [text]), [text])
        self.assertFalse(_is_suspicious_translation("すごいですね。", "すごいですね。"))

    def test_srt_translation_preserves_the_full_source_text(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.srt"
            output = Path(tmp_dir) / "translated.srt"
            text = "긴 대사를 끝까지 번역해야 합니다. " * 15 + "마지막 핵심 정보"
            write_srt(source, [(1, 1, 8, text)])
            engine = RecordingEngine()
            asyncio.run(translate_srt_file(engine, source, output))
            self.assertEqual(engine.inputs, [[text]])
            cues = list(srt.parse(output.read_text(encoding="utf-8")))
            self.assertEqual(len(cues), 1)
            self.assertEqual(cues[0].start, timedelta(seconds=1))
            self.assertEqual(cues[0].end, timedelta(seconds=8))

    def test_srt_translation_uses_the_selected_target_quality_rules(self):
        class KoreanEngine(TranslationEngine):
            async def translate_batch(self, texts):
                return ["안녕하세요." for _ in texts]

        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.srt"
            output = Path(tmp_dir) / "translated.srt"
            write_srt(source, [(1, 1, 3, "こんにちは。")])
            asyncio.run(translate_srt_file(KoreanEngine(), source, output, target_language="ko"))
            self.assertEqual(list(srt.parse(output.read_text(encoding="utf-8")))[0].content, "안녕하세요.")

    def test_changed_batch_size_resumes_without_duplicate_cues(self):
        from app.services.translation.base import _save_translation_checkpoint
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.srt"
            output = Path(tmp_dir) / "translated.srt"
            write_srt(source, [(i + 1, i * 2, i * 2 + 1, f"대사 {i}") for i in range(7)])
            source_content = source.read_text(encoding="utf-8")
            partial = list(srt.parse(source_content))[:3]
            for sub in partial:
                sub.content = f"保存{sub.index}"
            _save_translation_checkpoint(source_content, 7, partial, output)
            engine = RecordingEngine()
            asyncio.run(translate_srt_file(engine, source, output, batch_size=5))
            self.assertEqual([text for batch in engine.inputs for text in batch], [f"대사 {i}" for i in range(3, 7)])
            cues = list(srt.parse(output.read_text(encoding="utf-8")))
            self.assertEqual(len(cues), 7)
            self.assertEqual([sub.content for sub in cues[:3]], ["保存1", "保存2", "保存3"])

    def test_failed_parallel_batch_drains_other_workers(self):
        async def scenario(source, output):
            sibling_started = asyncio.Event()
            sibling_stopped = asyncio.Event()

            async def translate(_engine, originals, **kwargs):
                if originals == ["첫째"]:
                    await sibling_started.wait()
                    raise RuntimeError("일시 오류")
                sibling_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    sibling_stopped.set()

            with (
                patch("app.services.translation.base._batch_concurrency", return_value=2),
                patch("app.services.translation.base.translate_text_batch_with_recovery", side_effect=translate),
            ):
                with self.assertRaises(RecoverableTranslationError):
                    await translate_srt_file(RecordingEngine(), source, output, batch_size=1)
            self.assertTrue(sibling_stopped.is_set(), "실패한 파도의 다른 요청도 정리되어야 합니다")

        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.srt"
            output = Path(tmp_dir) / "translated.srt"
            write_srt(source, [(1, 0, 1, "첫째"), (2, 2, 3, "둘째")])
            asyncio.run(scenario(source, output))

    def test_korean_target_does_not_receive_japanese_only_rules(self):
        from app.services.translation.ollama import OllamaTranslationEngine
        for target in ("ko", "ja"):
            engine = OllamaTranslationEngine(model="translategemma:12b", src_lang="en", tgt_lang=target)
            engine._chat = AsyncMock(return_value="0|번역" if target == "ko" else "0|訳文")
            asyncio.run(engine.translate_batch(["Welcome."]))
            prompt = engine._chat.await_args.args[0]["messages"][0]["content"]
            self.assertEqual("must not contain Hangul" in prompt, target == "ja")
            self.assertIn("actual language", prompt)

    def test_korean_target_uses_korean_quality_rules(self) -> None:
        from app.services.translation.base import (
            _is_suspicious_translation,
            _safe_deterministic_translation,
        )

        self.assertTrue(_is_suspicious_translation("こんにちは。", "こんにちは。", "ko"))
        self.assertFalse(_is_suspicious_translation("안녕하세요.", "안녕하세요.", "ko"))
        self.assertFalse(_is_suspicious_translation("こんにちは。", "안녕하세요.", "ko"))
        self.assertTrue(_is_suspicious_translation("こんにちは。", "こんにちはです。", "ko"))
        self.assertEqual(
            _safe_deterministic_translation("こんにちは。", "", "ko"),
            "こんにちは。",
        )

    def test_korean_target_keeps_clean_korean_without_fallback(self) -> None:
        class KoreanEngine(TranslationEngine):
            async def translate_batch(self, texts: list[str]) -> list[str]:
                return ["안녕하세요." for _ in texts]

        translated = asyncio.run(translate_text_batch_with_recovery(
            KoreanEngine(),
            ["こんにちは。"],
            target_language="ko",
        ))
        self.assertEqual(translated, ["안녕하세요."])

    def test_batch_recovery_uses_fallback_when_primary_is_unavailable(self) -> None:
        translated = asyncio.run(translate_text_batch_with_recovery(
            FailingEngine(),
            ["안녕하세요"],
            fallback_engine=ContextFallbackEngine(),
        ))
        self.assertEqual(translated, ["訳文"])

    def test_translation_failure_releases_clients_and_returns_to_outer_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source.srt"
            write_srt(source, [(1, 0, 1, "안녕하세요")])
            primary = Mock()
            primary.aclose = AsyncMock()
            fallback = Mock()
            fallback.aclose = AsyncMock()

            with (
                patch.object(
                    type(pipeline.settings),
                    "data_dir",
                    new_callable=PropertyMock,
                    return_value=root,
                ),
                patch.object(pipeline, "_get_session_pipeline_config", return_value={}),
                patch.object(pipeline, "_create_translation_engine", return_value=primary),
                patch.object(
                    pipeline,
                    "_create_translation_fallback_engine",
                    return_value=fallback,
                ),
                patch.object(
                    pipeline,
                    "translate_srt_file",
                    new=AsyncMock(
                        side_effect=RecoverableTranslationError("temporary outage")
                    ),
                ) as translate_mock,
                patch.object(pipeline, "set_session_status"),
                patch.object(pipeline, "unload_ollama_model", new=AsyncMock()),
            ):
                with self.assertRaises(RecoverableTranslationError):
                    asyncio.run(
                        pipeline.run_translation_pipeline("session-1", source)
                    )

            self.assertEqual(translate_mock.await_count, 1)
            primary.aclose.assert_awaited_once()
            fallback.aclose.assert_awaited_once()

    def test_batch_failure_preserves_previous_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source.srt"
            output = root / "translated.srt"
            write_srt(source, [(1, 0, 1, "안녕하세요")])
            output.write_text("previous completed subtitle", encoding="utf-8")

            with self.assertRaises(RuntimeError):
                asyncio.run(translate_srt_file(FailingEngine(), source, output))

            self.assertEqual(output.read_text(encoding="utf-8"), "previous completed subtitle")

    def test_context_fallback_resolves_ambiguous_hangul_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source.srt"
            output = root / "translated.srt"
            write_srt(source, [
                (2193, 0, 1, "어, 그렇구나."),
                (2194, 1, 2, "경심."),
                (2195, 2, 3, "아니, 해봐."),
            ])

            asyncio.run(translate_srt_file(
                EchoEngine(),
                source,
                output,
                batch_size=3,
                fallback_engine=ContextFallbackEngine(),
            ))

            translated = list(srt.parse(output.read_text(encoding="utf-8")))
            self.assertEqual(translated[1].content, "キョンシム。")
            self.assertNotRegex(translated[1].content, r"[가-힣]")

    def test_hangul_to_katakana_is_deterministic_last_resort(self) -> None:
        self.assertEqual(hangul_to_katakana("경심."), "キョンシム.")

    def test_translation_resumes_from_batch_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source.srt"
            output = root / "translated.srt"
            write_srt(source, [(1, 0, 1, "하나"), (2, 2, 3, "둘")])

            with self.assertRaises(RecoverableTranslationError):
                asyncio.run(translate_srt_file(
                    FailAfterFirstBatchEngine(),
                    source,
                    output,
                    batch_size=1,
                ))

            self.assertTrue(Path(str(output) + ".partial").exists())
            resume_engine = RecordingEngine()
            asyncio.run(translate_srt_file(
                resume_engine,
                source,
                output,
                batch_size=1,
            ))

            self.assertEqual(resume_engine.inputs, [["둘"]])
            translated = list(srt.parse(output.read_text(encoding="utf-8")))
            self.assertEqual([sub.content for sub in translated], ["一", "二"])
            self.assertFalse(Path(str(output) + ".partial").exists())

    def test_dual_merge_preserves_unmatched_subtitles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            first = root / "ko.srt"
            second = root / "ja.srt"
            output = root / "dual.srt"
            write_srt(first, [(1, 0, 1, "하나"), (2, 2, 3, "둘")])
            write_srt(second, [(1, 0, 1, "一")])

            merge_dual_subtitles(first, second, output)
            merged = list(srt.parse(output.read_text(encoding="utf-8")))

            self.assertEqual(len(merged), 2)
            self.assertEqual(merged[0].content, "하나\n一")
            self.assertEqual(merged[1].content, "둘")

    def test_quality_gate_rejects_line_count_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "ko.srt"
            translated = root / "ja.srt"
            write_srt(source, [(1, 0, 1, "하나"), (2, 2, 3, "둘")])
            write_srt(translated, [(1, 0, 1, "一")])

            with self.assertRaises(pipeline.SubtitleQualityError):
                pipeline.validate_translation_artifacts(
                    source,
                    translated,
                    target_lang="ja",
                )

    def test_quality_gate_aligns_overlapping_parallel_timelines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 4, "첫 문장"), (2, 3, 5, "다음 문장")])
            write_srt(translated, [(1, 0, 4, "最初の文"), (2, 3, 5, "次の文")])

            stats = pipeline.validate_translation_artifacts(source, translated, target_lang="ja")

            self.assertEqual(stats["timeline_mismatch"], 0)
            ko = list(srt.parse(source.read_text(encoding="utf-8")))
            ja = list(srt.parse(translated.read_text(encoding="utf-8")))
            self.assertEqual([(x.start, x.end) for x in ko], [(x.start, x.end) for x in ja])
            self.assertEqual([x.content for x in ja], ["最初の文", "次の文"])

    def test_quality_gate_alignment_preserves_legacy_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 4, "첫 문장"), (2, 3, 5, "다음 문장")])
            write_srt(translated, [(1, 0, 4, "最初の文"), (2, 3, 5, "次の文")])
            for path, lang in ((source, "ko"), (translated, "ja")):
                path.write_text(f';; JIMAKU_META: {{"language":"{lang}"}}\n\n' + path.read_text(), encoding="utf-8")
            pipeline.validate_translation_artifacts(source, translated, target_lang="ja")
            self.assertTrue(source.read_text().startswith(';; JIMAKU_META: {"language":"ko"}'))
            self.assertTrue(translated.read_text().startswith(';; JIMAKU_META: {"language":"ja"}'))

    def test_quality_gate_restores_source_indices_without_renumbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            rows = [(3, 0, 1, "첫 문장"), (7, 2, 3, "다음 문장")]
            source.write_text(srt.compose([
                srt.Subtitle(i, timedelta(seconds=start), timedelta(seconds=end), text)
                for i, start, end, text in rows
            ], reindex=False), encoding="utf-8")
            write_srt(translated, [(1, 0, 1, "最初の文"), (2, 2, 3, "次の文")])

            pipeline.validate_translation_artifacts(source, translated, target_lang="ja")

            self.assertEqual([x.index for x in srt.parse(source.read_text())], [3, 7])
            self.assertEqual([x.index for x in srt.parse(translated.read_text())], [3, 7])

    def test_quality_gate_rejects_reordered_translation_instead_of_retiming_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            source.write_text(srt.compose([
                srt.Subtitle(1, timedelta(seconds=2), timedelta(seconds=3), "첫 문장"),
                srt.Subtitle(2, timedelta(seconds=1), timedelta(seconds=2), "다음 문장"),
            ], reindex=False), encoding="utf-8")
            translated.write_text(srt.compose([
                srt.Subtitle(1, timedelta(seconds=1), timedelta(seconds=2), "次の文"),
                srt.Subtitle(2, timedelta(seconds=2), timedelta(seconds=3), "最初の文"),
            ], reindex=False), encoding="utf-8")
            original = translated.read_text()
            with self.assertRaisesRegex(pipeline.SubtitleQualityError, "타임라인 불일치"):
                pipeline.validate_translation_artifacts(source, translated, target_lang="ja")
            self.assertEqual(translated.read_text(), original)

    def test_translation_resume_preserves_source_order_and_indices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            source.write_text(srt.compose([
                srt.Subtitle(3, timedelta(seconds=2), timedelta(seconds=3), "하나"),
                srt.Subtitle(7, timedelta(seconds=1), timedelta(seconds=2), "둘"),
            ], reindex=False), encoding="utf-8")
            with self.assertRaises(RecoverableTranslationError):
                asyncio.run(translate_srt_file(FailAfterFirstBatchEngine(), source, translated, batch_size=1))
            engine = RecordingEngine()
            asyncio.run(translate_srt_file(engine, source, translated, batch_size=1))
            self.assertEqual(engine.inputs, [["둘"]])
            actual = list(srt.parse(translated.read_text(encoding="utf-8")))
            self.assertEqual([(x.index, x.content) for x in actual], [(3, "一"), (7, "二")])

    def test_quality_gate_warns_on_translation_only_repeat_burst(self) -> None:
        """원본이 서로 다른 줄이면 번역이 같아져도 STT 산물이 아니므로 경고만 남깁니다(2.0.5)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "ko.srt"
            translated = root / "ja.srt"
            write_srt(source, [
                (1, 0, 1, "첫 문장"),
                (2, 1, 2, "둘째 문장"),
                (3, 2, 3, "셋째 문장"),
            ])
            write_srt(translated, [
                (1, 0, 1, "はい、そうです。"),
                (2, 1, 2, "はい、そうです"),
                (3, 2, 3, "はい、そうです。"),
            ])

            with self.assertLogs(
                "app.services.pipeline_stages.translation_stage", level="WARNING"
            ) as captured:
                stats = pipeline.validate_translation_artifacts(
                    source,
                    translated,
                    target_lang="ja",
                )
            self.assertEqual(stats["duplicate_runs"], 0)
            self.assertTrue(any("번역에서만 생긴 반복 1블록" in line for line in captured.output))

    def test_quality_gate_allows_real_dialogue_repetition_with_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "ko.srt"
            translated = root / "ja.srt"
            write_srt(source, [
                (1, 0.0, 1.0, "네"),
                (2, 1.5, 2.5, "네"),
                (3, 3.0, 4.0, "네"),
            ])
            write_srt(translated, [
                (1, 0.0, 1.0, "はい"),
                (2, 1.5, 2.5, "はい"),
                (3, 3.0, 4.0, "はい"),
            ])

            stats = pipeline.validate_translation_artifacts(
                source,
                translated,
                target_lang="ja",
            )
            self.assertEqual(stats["translated_count"], 3)

    def test_invalidate_translation_artifact_clears_dot_prefixed_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ja_srt = root / "session1.srt"
            ja_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nテスト\n\n", encoding="utf-8")
            pipeline._set_checkpoint(ja_srt, "reviewed")
            pipeline._set_checkpoint(ja_srt, "review_skipped")
            pipeline._set_checkpoint(ja_srt, "complete")

            pipeline._invalidate_translation_artifact(ja_srt)

            self.assertFalse(ja_srt.exists())
            self.assertFalse(pipeline._has_checkpoint(ja_srt, "reviewed"))
            self.assertFalse(pipeline._has_checkpoint(ja_srt, "review_skipped"))
            self.assertFalse(pipeline._has_checkpoint(ja_srt, "complete"))

    def test_parallel_final_sanitizer_preserves_source_when_only_translation_repeats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "ko.srt"
            translated = root / "ja.srt"
            write_srt(source, [
                (1, 0, 1, "첫 문장"),
                (2, 1, 2, "둘째 문장"),
                (3, 2, 3, "셋째 문장"),
                (4, 3, 4, "마지막 문장"),
            ])
            write_srt(translated, [
                (1, 0, 1, "はい、そうです。"),
                (2, 1, 2, "はい、そうです"),
                (3, 2, 3, "はい、そうです。"),
                (4, 3, 4, "最後の文"),
            ])

            removed = pipeline._sanitize_parallel_translation_artifacts(
                source,
                [translated],
                "session-1",
            )
            source_subs = list(srt.parse(source.read_text(encoding="utf-8")))
            translated_subs = list(srt.parse(translated.read_text(encoding="utf-8")))

            self.assertEqual(removed, 0)
            self.assertEqual([sub.content for sub in source_subs], ["첫 문장", "둘째 문장", "셋째 문장", "마지막 문장"])
            self.assertEqual(
                [sub.content for sub in translated_subs],
                ["はい、そうです。", "はい、そうです", "はい、そうです。", "最後の文"],
            )
            # 원본은 정상 대사이므로 게이트는 번역본을 버리지 않습니다(2.0.5).
            stats = pipeline.validate_translation_artifacts(source, translated, target_lang="ja")
            self.assertEqual(stats["translated_count"], 4)

    def test_parallel_final_sanitizer_removes_source_artifacts_from_both_languages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 1, "같은 말"), (2, 1, 2, "같은 말"),
                               (3, 2, 3, "같은 말"), (4, 3, 4, "마지막 문장")])
            write_srt(translated, [(1, 0, 1, "同じ言葉"), (2, 1, 2, "同じ言葉"),
                                   (3, 2, 3, "同じ言葉"), (4, 3, 4, "最後の文")])
            self.assertEqual(pipeline._sanitize_parallel_translation_artifacts(source, [translated], "fixture"), 2)
            self.assertEqual(len(list(srt.parse(source.read_text()))), 2)
            self.assertEqual(len(list(srt.parse(translated.read_text()))), 2)

    def test_repeat_cleanup_preserves_source_if_translation_count_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 1, "같은 말"), (2, 1, 2, "같은 말")])
            write_srt(translated, [(1, 0, 1, "同じ言葉")])
            original = source.read_text()
            self.assertEqual(pipeline._drop_repeat_artifact_positions(source, [translated], "fixture"), 0)
            self.assertEqual(source.read_text(), original)

    def test_parallel_cleanup_preserves_order_even_when_times_are_not_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            for cleanup in (pipeline._drop_repeat_artifact_positions, pipeline._sanitize_parallel_translation_artifacts):
                with self.subTest(cleanup=cleanup.__name__):
                    for path, texts in ((source, ["같은 말", "같은 말", "같은 말", "다른 말"]),
                                        (translated, ["同じ言葉", "同じ言葉", "同じ言葉", "別の言葉"])):
                        path.write_text(srt.compose([
                            srt.Subtitle(i + 1, timedelta(seconds=start), timedelta(seconds=end), text)
                            for i, (start, end, text) in enumerate(zip([2, 3, 4, 1], [3, 4, 5, 2], texts))
                        ], reindex=False), encoding="utf-8")
                    cleanup(source, [translated], "fixture")
                    ko = list(srt.parse(source.read_text()))
                    ja = list(srt.parse(translated.read_text()))
                    self.assertEqual([x.content for x in ko], ["같은 말", "다른 말"])
                    self.assertEqual([x.content for x in ja], ["同じ言葉", "別の言葉"])

    def test_quality_gate_rejects_translation_placeholder_without_deleting_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 1, "정상 대사")])
            write_srt(translated, [(1, 0, 1, "削除")])
            self.assertEqual(pipeline._sanitize_parallel_translation_artifacts(source, [translated], "fixture"), 0)
            with self.assertRaisesRegex(pipeline.SubtitleQualityError, "삭제 표식"):
                pipeline.validate_translation_artifacts(source, translated, target_lang="ja")
            self.assertEqual(list(srt.parse(source.read_text()))[0].content, "정상 대사")

    def test_quality_gate_rejects_words_translated_to_only_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "ko.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [(1, 0, 1, "Fight!"), (2, 2, 3, "♪")])
            write_srt(translated, [(1, 0, 1, "♪"), (2, 2, 3, "♪")])
            with self.assertRaisesRegex(pipeline.SubtitleQualityError, "기호만"):
                pipeline.validate_translation_artifacts(source, translated, target_lang="ja")

    def test_recovery_queue_uses_full_pipeline(self) -> None:
        full_pipeline = AsyncMock()
        register_activity = Mock()
        clear_activity = Mock()
        with (
            patch.object(pipeline, "run_full_pipeline", new=full_pipeline),
            patch.object(pipeline, "register_pipeline_activity", new=register_activity),
            patch.object(pipeline, "clear_pipeline_activity", new=clear_activity),
        ):
            asyncio.run(pipeline._run_recovery_queue([
                ("session-1", Path("/tmp/session-1.wav"), "error"),
            ]))

        full_pipeline.assert_awaited_once_with("session-1", Path("/tmp/session-1.wav"))
        register_activity.assert_called_once_with(
            "session-1", phase="queued", source="recovery"
        )
        clear_activity.assert_called_once_with("session-1")

    def test_recovery_failure_is_persisted_as_error(self) -> None:
        full_pipeline = AsyncMock(side_effect=RuntimeError("model unavailable"))
        set_status = Mock()
        with (
            patch.object(pipeline, "run_full_pipeline", new=full_pipeline),
            patch.object(pipeline, "register_pipeline_activity"),
            patch.object(pipeline, "clear_pipeline_activity"),
            patch.object(pipeline, "set_session_status", new=set_status),
        ):
            asyncio.run(pipeline._run_recovery_queue([
                ("session-1", Path("/tmp/session-1.wav"), "reviewing_ko"),
            ]))

        set_status.assert_called_once_with(
            "session-1",
            "error",
            "자동 복구 실패: model unavailable",
        )

    def test_repeat_artifact_cleanup_renumbers_both_languages(self) -> None:
        """KO 원본에 구멍 번호가 남으면 JA만 다시 부여해 게이트가 깨집니다."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "ko.srt"
            translated = root / "ja.srt"
            source.write_text(
                ';; JIMAKU_META: {"source": "fixture"}\n\n'
                + srt.compose([
                    srt.Subtitle(1, timedelta(seconds=0), timedelta(seconds=2), "같은 말"),
                    srt.Subtitle(4, timedelta(seconds=2), timedelta(seconds=4), "같은 말"),
                    srt.Subtitle(5, timedelta(seconds=4), timedelta(seconds=6), "다른 말"),
                ]),
                encoding="utf-8",
            )
            write_srt(translated, [
                (1, 0, 2, "同じ文"),
                (2, 2, 4, "同じ文"),
                (3, 4, 6, "違う文"),
            ])
            removed = pipeline._drop_repeat_artifact_positions(
                source, [translated], "fixture"
            )

            self.assertEqual(removed, 1)
            source_subs = list(srt.parse(
                pipeline._strip_srt_metadata_header(source.read_text(encoding="utf-8"))
            ))
            translated_subs = list(srt.parse(
                pipeline._strip_srt_metadata_header(translated.read_text(encoding="utf-8"))
            ))
            self.assertEqual([sub.index for sub in source_subs], [1, 2])
            self.assertEqual([sub.index for sub in translated_subs], [1, 2])
            self.assertTrue(source.read_text(encoding="utf-8").startswith(
                ';; JIMAKU_META: {"source": "fixture"}'
            ))

    def test_waiting_stt_is_recoverable_after_server_restart(self) -> None:
        self.assertIn("waiting_stt", pipeline.RECOVERABLE_PIPELINE_STATUSES)

    def test_review_stage_statuses_are_recoverable(self) -> None:
        """회귀: reviewing_ko 로 멈춘 세션이 서버 재시작 후 복구되지 않았다.

        목록에 없으면 상태만 남고 아무 태스크도 없으므로 UI 에는 영원히
        진행 중으로 표시되며 재시작이 통하지 않는 것처럼 보입니다.
        """
        for status in ("reviewing_ko", "analyzing", "reviewing",
                       "stt_processing", "translating"):
            self.assertIn(status, pipeline.RECOVERABLE_PIPELINE_STATUSES)

    def test_legacy_translation_error_is_recoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ko_srt = root / "ko.srt"
            ja_srt = root / "ja.srt"
            write_srt(ko_srt, [(1, 0, 1, "경심.")])
            info = {
                "status": "error",
                "detail": "번역되지 않은 자막이 남았습니다(index=2194).",
            }

            self.assertTrue(
                pipeline._is_recoverable_translation_error(info, ko_srt, ja_srt)
            )

            Path(str(ja_srt) + ".complete").touch()
            self.assertFalse(
                pipeline._is_recoverable_translation_error(info, ko_srt, ja_srt)
            )

    def test_ollama_translation_parse_response_integrity(self) -> None:
        """Ollama 번역 응답 파서가 번호별 줄바꿈을 안전하게 합치고, 누락 행 발생 시 예외를 발생시켜 재시도하는지 검증합니다."""
        from app.services.translation.ollama import OllamaTranslationEngine

        engine = OllamaTranslationEngine(model="translategemma:12b")
        originals = ["대사 1", "대사 2\n세부내용", "대사 3"]

        # 1) 정상 응답 (내부 줄바꿈 포함된 경우)
        response_valid = (
            "0|セリフ1\n"
            "1|セリフ2\n"
            "詳細内容\n"
            "2|セリフ3"
        )
        parsed = engine._parse_response(response_valid, originals)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], "セリフ1")
        self.assertEqual(parsed[1], "セリフ2 詳細内容")
        self.assertEqual(parsed[2], "セリフ3")

        # 2) 모델이 1번과 2번을 임의로 합쳐서 줄 수가 부족한 경우 -> ValueError 발생으로 재시도 유도
        response_merged = (
            "0|セリフ1\n"
            "1|セリフ2と3が結合された翻訳"
        )
        with self.assertRaises(ValueError) as ctx:
            engine._parse_response(response_merged, originals)
        self.assertIn("번역 응답 누락 행 감지", str(ctx.exception))

        # 3) 파이프 형식 응답 내부에 시간("10:00")이나 소수점("1.5")으로 시작하는 후속 줄이 있어도 인덱스로 오인하지 않음
        response_with_time = (
            "0|セリフ1\n"
            "1|明日の\n"
            "10:00に出発します\n"
            "2|セリフ3"
        )
        parsed_time = engine._parse_response(response_with_time, originals)
        self.assertEqual(parsed_time[1], "明日の 10:00に出発します")

    def test_ollama_translation_does_not_binary_split_on_connection_error(self) -> None:
        """연결 오류(비-ValueError)에서는 재귀 이진 분할을 하지 않고 3회 시도 후 즉시 실패해야 합니다."""
        from app.services.translation.ollama import OllamaTranslationEngine

        engine = OllamaTranslationEngine(model="translategemma:12b")
        engine._chat = AsyncMock(side_effect=RuntimeError("connection refused"))
        with self.assertRaises(RuntimeError):
            asyncio.run(engine._translate_batch_impl(["대사1", "대사2", "대사3", "대사4"]))
        self.assertEqual(engine._chat.await_count, 3)

    def test_ko_correction_and_review_normalize_multiline_inputs(self) -> None:
        """한국어 교정 입력도 줄바꿈을 정규화하고, 일본어 교정의 원문 에코 복구도 2줄 원문에서 동작해야 합니다."""
        from app.services.review.ollama import OllamaReviewEngine

        engine = OllamaReviewEngine()
        engine._call_and_parse_review = AsyncMock(side_effect=lambda _sys, user_msg, ko_t, ja_t, _idx: (
            ["첫 줄 둘째 줄"] if "첫 줄 둘째 줄" in user_msg and "\n둘째 줄" not in user_msg else ["실패"]
        ))
        corrected = asyncio.run(engine.correct_ko_batch(["첫 줄\n둘째 줄"], context_guide=""))
        self.assertEqual(corrected, ["첫 줄 둘째 줄"])

        # review_batch 에서 모델이 공백 정규화된 한국어 원문을 그대로 에코하면 기존 일본어 번역으로 복원
        engine._call_and_parse_review = AsyncMock(return_value=["한국어 첫 줄 한국어 둘째 줄"])
        reviewed = asyncio.run(
            engine.review_batch(["한국어 첫 줄\n한국어 둘째 줄"], ["日本語の翻訳"], context_guide="")
        )
        self.assertEqual(reviewed, ["日本語の翻訳"])

    def test_translation_stale_when_cue_counts_differ_even_if_ja_is_newer(self) -> None:
        from app.services.pipeline_stages.translation_stage import is_translation_stale

        with tempfile.TemporaryDirectory() as tmp:
            ko_path = Path(tmp) / "ko.srt"
            ja_path = Path(tmp) / "ja.srt"
            write_srt(ko_path, [
                (1, 0, 1, "첫째 대사"),
                (2, 1, 2, "둘째 대사"),
            ])
            write_srt(ja_path, [(1, 0, 1, "第一のセリフ")])
            newer = time.time() + 10
            os.utime(ja_path, (newer, newer))

            self.assertTrue(
                is_translation_stale(ko_path, ja_path, lambda *_: False),
                "개수가 다르면 JA가 더 최신이어도 재번역해야 합니다",
            )

            write_srt(ja_path, [
                (1, 0, 1, "第一のセリフ"),
                (2, 1, 2, "第二のセリフ"),
            ])
            os.utime(ja_path, (newer, newer))
            self.assertFalse(
                is_translation_stale(ko_path, ja_path, lambda *_: False),
                "개수가 같고 JA가 최신이면 재번역하지 않습니다",
            )

    def test_quality_gate_allows_spoken_number_words_translated_to_digits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "en.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [
                (1, 0, 1, "Three."),
                (2, 1, 2, "Two."),
                (3, 2, 3, "Twenty-five."),
                (4, 3, 4, "One."),
            ])
            write_srt(translated, [
                (1, 0, 1, "3."),
                (2, 1, 2, "2."),
                (3, 2, 3, "25"),
                (4, 3, 4, "1"),
            ])
            stats = pipeline.validate_translation_artifacts(source, translated, target_lang="ja")
            self.assertEqual(stats["numeric_only_mismatch"], 0)

    def test_quality_gate_rejects_non_numeric_sentences_translated_to_digits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "en.srt"
            translated = Path(tmp_dir) / "ja.srt"
            write_srt(source, [
                (1, 0, 1, "Three men walked in."),
                (2, 1, 2, "Too good to be true."),
            ])
            write_srt(translated, [
                (1, 0, 1, "3"),
                (2, 1, 2, "2"),
            ])
            with self.assertRaisesRegex(pipeline.SubtitleQualityError, r"문장이 숫자로만 번역된 줄 2개.*#1"):
                pipeline.validate_translation_artifacts(source, translated, target_lang="ja")


if __name__ == "__main__":
    unittest.main()


