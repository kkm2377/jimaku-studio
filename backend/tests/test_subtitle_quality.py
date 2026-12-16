"""자막 품질 감사 및 자체 복구 테스트.

"완료" 로 노출된 자막의 결함을 잡아내는 것이 이 모듈의 존재 이유입니다.
실제로 127분 회차 2,194줄 중 169줄이 한국어|일본어 이중 언어로 오염된 채
통과했고, 77분 회차는 자막 85개(분당 1.2개) 상태로 "완료" 가 됐습니다.
"""

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import srt

from app.services.subtitle_quality import (
    audit_subtitles,
    load_subtitles,
    repair_subtitles,
    split_bilingual_echo,
)


def write_srt(path: Path, rows):
    subs = [
        srt.Subtitle(i + 1, timedelta(seconds=a), timedelta(seconds=b), text)
        for i, (a, b, text) in enumerate(rows)
    ]
    path.write_text(srt.compose(subs), encoding="utf-8")
    return path


class BilingualEchoSplitTests(unittest.TestCase):
    def test_korean_pipe_japanese_yields_japanese(self):
        self.assertEqual(split_bilingual_echo("안전|こんにちは"), "こんにちは")

    def test_full_echoed_row_yields_last_field(self):
        self.assertEqual(
            split_bilingual_echo("음.|うん"), "うん",
        )

    def test_trailing_separator_is_stripped(self):
        self.assertEqual(split_bilingual_echo("お疲れ様でした。|"), "お疲れ様でした。")

    def test_multiple_fields_take_last_non_empty(self):
        self.assertEqual(split_bilingual_echo("a|b|日本語"), "日本語")

    def test_pure_japanese_with_pipe_is_cleaned(self):
        # 모델이 뒤에 구분자를 남기는 경우가 실제로 있었습니다.
        self.assertEqual(split_bilingual_echo("ワン＆オンリー|"), "ワン＆オンリー")

    def test_latin_only_translation_is_accepted(self):
        # 고유명사나外来語는 로마자로 번역되는데, 일본어 문자 검사로는
        # rightful 결과를 놓쳤습니다.
        self.assertEqual(split_bilingual_echo("민준|Orchestral"), "Orchestral")

    def test_clean_text_returns_none(self):
        self.assertIsNone(split_bilingual_echo("日本語のテキスト"))

    def test_empty_returns_none(self):
        self.assertIsNone(split_bilingual_echo(""))
        self.assertIsNone(split_bilingual_echo("|"))

    def test_repair_preserves_original_indices_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ja.srt"
            path.write_text(srt.compose([
                srt.Subtitle(3, timedelta(seconds=2), timedelta(seconds=3), "안녕|こんにちは"),
                srt.Subtitle(7, timedelta(seconds=1), timedelta(seconds=2), "世界"),
            ], reindex=False), encoding="utf-8")
            repair_subtitles(path)
            result = list(srt.parse(path.read_text(encoding="utf-8")))
            self.assertEqual([(sub.index, sub.content) for sub in result], [(3, "こんにちは"), (7, "世界")])

    def test_repair_preserves_legacy_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ja.srt"
            path.write_text(';; JIMAKU_META: {"title":"방송"}\n\n1\n00:00:01,000 --> 00:00:02,000\n안녕|こんにちは\n', encoding="utf-8")
            repair_subtitles(path)
            self.assertTrue(path.read_text(encoding="utf-8").startswith(';; JIMAKU_META: {"title":"방송"}'))


class ReviewEchoParserTests(unittest.TestCase):
    """교정 응답 파서가 되풀이 입력을 조용히 받아들이지 않아야 합니다."""

    def _strip(self, text):
        from app.services.review.ollama import _strip_echoed_review_fields

        return _strip_echoed_review_fields(text)

    def test_echoed_type_prefix_row_is_unwrapped(self):
        self.assertEqual(
            self._strip(" Diction|안녕하세요|こんにちは"), "こんにちは"
        )

    def test_compliant_row_is_untouched(self):
        self.assertEqual(self._strip("こんにちは"), "こんにちは")

    def test_trailing_separator_is_handled(self):
        self.assertEqual(self._strip("ありがとう|"), "ありがとう")

    def test_only_separator_yields_empty_to_keep_original(self):
        self.assertEqual(self._strip("|"), "")

    def test_parser_and_audit_agree(self):
        """두 구현이 어긋나면 같은 결함이 다시 통과합니다."""
        from app.services.review.ollama import _strip_echoed_review_fields

        for text in ("안전|こんにちは", "a|b|日本語", "going|", "|", "민준|Orchestral"):
            parser_view = _strip_echoed_review_fields(text)
            audit_view = split_bilingual_echo(text)
            self.assertEqual(
                parser_view, audit_view or "", f"판정이 다름: {text!r}"
            )
        # pipe 가 없으면 교정 파서는 원문을 그대로 통과시킵니다.
        self.assertEqual(_strip_echoed_review_fields("plain"), "plain")


class AuditDetectionTests(unittest.TestCase):
    def test_detects_bilingual_echo_as_critical(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "안전빵은|確実なのは…"),
                (2, 4, "こんにちは"),
                (4, 6, "世界"),
            ])
            report = audit_subtitles(path)
            kinds = {i.kind for i in report.critical}
            self.assertIn("bilingual_echo", kinds)

    def test_detects_sentence_level_hangul(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "これは日本語の字幕です"),
                (2, 4, "이것은 한국어 문장입니다"),
            ])
            report = audit_subtitles(path, target_lang="ja")
            self.assertIn("sentence_hangul", {i.kind for i in report.critical})

    def test_short_hangul_is_not_flagged(self):
        """고유명사 수준의 짧은 한글은 정상입니다."""
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "민준とspeaks"),
                (2, 4, "日本語の字幕です"),
            ])
            report = audit_subtitles(path, target_lang="ja")
            self.assertNotIn("sentence_hangul", {i.kind for i in report.critical})

    def test_korean_source_is_not_flagged_for_being_korean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "ko.srt", [
                (0, 2, "이것은 한국어 문장입니다"),
                (2, 4, "그리고 이것도 한국어입니다"),
            ])
            report = audit_subtitles(path, target_lang="ko")
            self.assertEqual(report.critical, [], "한국어 원본을 한국어라고 지적하면 안 됩니다")

    def test_detects_low_density(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "하나"), (3000, 3002, "둘"),
            ])
            report = audit_subtitles(path)
            self.assertIn("low_density", {i.kind for i in report.critical})

    def test_detects_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.srt"
            path.write_text("", encoding="utf-8")
            report = audit_subtitles(path)
            self.assertEqual(report.critical[0].kind, "empty")

    def test_detects_overlap_and_short_and_long(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 5, "重叠" * 45),                # 90자 → 2줄(80자) 초과
                (3, 3.1, "短"),                     # 너무 짧음 + 겹침
            ])
            kinds = {i.kind for i in audit_subtitles(path).issues}
            self.assertIn("time_overlap", kinds)
            self.assertIn("too_short", kinds)
            self.assertIn("too_long", kinds)

    def test_two_line_limit_is_script_aware(self):
        """1줄 기준(42자)으로 재면 정상 자막이 전부 오탐됩니다."""
        with tempfile.TemporaryDirectory() as tmp:
            japanese = write_srt(Path(tmp) / "ja.srt", [
                (0, 5, "あ" * 50),      # 일본어 2줄 허용 안쪽
            ])
            self.assertNotIn("too_long", {i.kind for i in audit_subtitles(japanese).issues})

            too_long = write_srt(Path(tmp) / "ja2.srt", [
                (0, 5, "あ" * 85),      # 일본어 2줄 초과
            ])
            self.assertIn("too_long", {i.kind for i in audit_subtitles(too_long).issues})

            latin_ok = write_srt(Path(tmp) / "en.srt", [
                (0, 5, "a" * 60),       # 라틴 2줄 허용 안쪽
            ])
            self.assertNotIn("too_long", {i.kind for i in audit_subtitles(latin_ok).issues})

            latin_long = write_srt(Path(tmp) / "en2.srt", [
                (0, 5, "a" * 90),       # 라틴 2줄 초과
            ])
            self.assertIn("too_long", {i.kind for i in audit_subtitles(latin_long).issues})


class RepairTests(unittest.TestCase):
    def test_repair_unwraps_bilingual_and_keeps_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "안전빵은|確実なのは…"),
                (2, 4, "こんにちは"),
            ])
            result = repair_subtitles(path)
            self.assertEqual(result["bilingual_echo"], 1)
            texts = [s.content for s in load_subtitles(path)]
            self.assertEqual(texts, ["確実なのは…", "こんにちは"])

    def test_repair_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [(0, 2, "안전|こんにちは")])
            repair_subtitles(path)
            first = path.read_text(encoding="utf-8")
            repair_subtitles(path)
            self.assertEqual(path.read_text(encoding="utf-8"), first)

    def test_repair_removes_overlaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 5, "하나"), (3, 8, "둘"),
            ])
            result = repair_subtitles(path)
            self.assertGreaterEqual(result["time_overlap"], 1)
            subs = load_subtitles(path)
            for a, b in zip(subs, subs[1:]):
                self.assertGreaterEqual(b.start, a.end, "겹침이 남았습니다")

    def test_repair_never_changes_subtitle_count(self):
        """개수가 바뀌면 KO/JA 개수 일치 게이트가 깨집니다.

        실제로 내용 없는 줄을 버리다 2,194줄이 2,176줄로 줄고, 뒤따르는
        모든 인덱스가 어긋나 2,038줄이 "타임라인 불일치" 로 보고됐습니다.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "하나"), (2, 4, "|"), (4, 6, "셋"),
            ])
            repair_subtitles(path)
            subs = load_subtitles(path)
            self.assertEqual(len(subs), 3, "자막 개수가 바뀌면 안 됩니다")
            self.assertEqual([s.index for s in subs], [1, 2, 3])

    def test_repair_restores_content_instead_of_dropping(self):
        """내용을 살릴 수 없으면 원문을 되돌립니다."""
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "하나"), (2, 4, "|"), (4, 6, "셋"),
            ])
            result = repair_subtitles(path)
            self.assertEqual(result["content_restored"], 1)
            self.assertEqual(
                [s.content for s in load_subtitles(path)], ["하나", "|", "셋"]
            )

    def test_repair_preserves_indices(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "하나"), (2, 4, "둘"),
            ])
            repair_subtitles(path)
            self.assertEqual(
                [s.index for s in load_subtitles(path)], [1, 2]
            )

    def test_repair_leaves_clean_file_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "こんにちは"), (2, 4, "世界"),
            ])
            before = path.read_text(encoding="utf-8")
            repair_subtitles(path)
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_repair_then_audit_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_srt(Path(tmp) / "a.srt", [
                (0, 2, "안전|確実なのは…"),
                (2, 4, "こんにちは|"),
                (4, 6, "世界"),
            ])
            repair_subtitles(path)
            self.assertEqual(audit_subtitles(path).critical, [])


class GateIntegrationTests(unittest.TestCase):
    def test_gate_repairs_before_failing(self):
        """파이프라인 게이트가 복구를 먼저 시도해야 합니다."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ko = write_srt(root / "ko.srt", [
                (0, 2, "안전빵은"), (2, 4, "안녕"),
            ])
            ja = write_srt(root / "ja.srt", [
                (0, 2, "안전빵은|確実なのは…"),
                (2, 4, "こんにちは"),
            ])
            from app.services.pipeline_stages.translation_stage import (
                validate_translation_artifacts,
            )

            stats = validate_translation_artifacts(ko, ja, target_lang="ja")
            self.assertEqual(stats["translated_count"], 2)
            self.assertEqual(stats["bilingual_lines"], 0)

    def test_gate_fails_on_unrepairable_hangul(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ko = write_srt(root / "ko.srt", [
                (0, 2, "가나다라마바"), (2, 4, "가나다라마바"),
            ])
            ja = write_srt(root / "ja.srt", [
                (0, 2, "이것은 번역되지 않은 한국어 문장입니다"),
                (2, 4, "カタカナ"),
            ])
            from app.services.pipeline_stages.translation_stage import (
                SubtitleQualityError,
                validate_translation_artifacts,
            )

            with self.assertRaises(SubtitleQualityError) as caught:
                validate_translation_artifacts(ko, ja, target_lang="ja")
            self.assertIn("한글", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class TimelineNormalizationTests(unittest.TestCase):
    """회귀: STT 가 끼워 넣은 cue 때문에 KO/JA 타임라인이 어긋났다."""

    def _overlaps(self, subs):
        return sum(1 for i in range(1, len(subs)) if subs[i].start < subs[i - 1].end)

    def test_normalize_timeline_removes_overlap_without_changing_count(self):
        from app.services.subtitle_quality import normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=4), "가"),
            srt.Subtitle(2, srt.timedelta(seconds=2), srt.timedelta(seconds=5), "나"),
            srt.Subtitle(3, srt.timedelta(seconds=4.5), srt.timedelta(seconds=6), "다"),
        ]
        out, fixed = normalize_timeline(subs)
        self.assertEqual(len(out), 3, "개수는 절대 바뀌면 안 됩니다")
        self.assertEqual(fixed, 2)
        self.assertEqual(self._overlaps(out), 0)
        for sub in out:
            self.assertGreater((sub.end - sub.start).total_seconds(), 0)

    def test_normalize_timeline_never_inverts_a_cue(self):
        """회귀: 중간 경계가 앞 자막 시작을 넘겨 end <= start 가 됐다."""
        from app.services.subtitle_quality import normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=10), srt.timedelta(seconds=10.1), "가"),
            srt.Subtitle(2, srt.timedelta(seconds=9.9), srt.timedelta(seconds=11), "나"),
        ]
        out, _ = normalize_timeline(subs)
        for sub in out:
            self.assertGreater((sub.end - sub.start).total_seconds(), 0)

    def test_normalize_timeline_splits_overlap_between_both_cues(self):
        """한쪽만 밀면 그쪽이 깜빡임이 되므로 겹침을 나누어 씁니다."""
        from app.services.subtitle_quality import normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=10), "가"),
            srt.Subtitle(2, srt.timedelta(seconds=8), srt.timedelta(seconds=20), "나"),
        ]
        out, _ = normalize_timeline(subs)
        self.assertLess((out[0].end - out[0].start).total_seconds(), 10)
        self.assertLess((out[1].end - out[1].start).total_seconds(), 12)

    def test_normalize_timeline_keeps_minimum_cue_length(self):
        from app.services.subtitle_quality import normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=10), "가"),
            srt.Subtitle(2, srt.timedelta(seconds=9.99), srt.timedelta(seconds=10.0), "나"),
        ]
        out, _ = normalize_timeline(subs)
        self.assertGreaterEqual((out[1].end - out[1].start).total_seconds(), 0.2)
        self.assertEqual(self._overlaps(out), 0)

    def test_adopt_reference_timeline_only_when_counts_match(self):
        from app.services.subtitle_quality import adopt_reference_timeline
        ko = [srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=2), "가"),
              srt.Subtitle(2, srt.timedelta(seconds=2), srt.timedelta(seconds=4), "나")]
        ja = [srt.Subtitle(1, srt.timedelta(seconds=0), srt.timedelta(seconds=2), "ア"),
              srt.Subtitle(2, srt.timedelta(seconds=9), srt.timedelta(seconds=9.1), "イ")]
        out, fixed = adopt_reference_timeline(ja, ko)
        self.assertEqual(fixed, 1)
        self.assertEqual(out[1].start, ko[1].start)
        self.assertEqual(out[1].content, "イ", "내용은 그대로여야 합니다")

        # 개수가 다르면 손대지 않습니다.
        same, fixed2 = adopt_reference_timeline(ja[:1], ko)
        self.assertEqual(fixed2, 0)
        self.assertEqual(same[0].start, ja[0].start)

    def test_normalize_timeline_repairs_already_inverted_cues(self):
        """end <= start 는 SRT 스펙 위반입니다. 겹침과 무관하게 고칩니다."""
        from app.services.subtitle_quality import normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=5), srt.timedelta(seconds=3), "역행"),
            srt.Subtitle(2, srt.timedelta(seconds=0), srt.timedelta(seconds=0), "제로길이"),
        ]
        out, fixed = normalize_timeline(subs)
        self.assertEqual(len(out), 2, "개수는 바뀌면 안 됩니다")
        # 역행 2개를 고친 뒤, 2번이 1번보다 먼저 시작하는 역순도 정리합니다.
        self.assertEqual(fixed, 3)
        self.assertGreaterEqual(out[1].start, out[0].end)
        for sub in out:
            self.assertGreater((sub.end - sub.start).total_seconds(), 0)

    def test_normalize_timeline_resolves_nested_overlap_and_protects_previous_duration(self):
        """포함(nested) 겹침도 해소하고 양쪽 모두 최소 가독 길이(0.25초)를 유지합니다."""
        from app.services.subtitle_quality import MIN_CUE_SECONDS, normalize_timeline
        subs = [
            srt.Subtitle(1, srt.timedelta(seconds=0.0), srt.timedelta(seconds=5.0), "긴 앞 자막"),
            srt.Subtitle(2, srt.timedelta(seconds=1.0), srt.timedelta(seconds=2.0), "안쪽 자막"),
        ]
        out, fixed = normalize_timeline(subs)
        self.assertEqual(fixed, 1)
        self.assertEqual(self._overlaps(out), 0)
        for sub in out:
            self.assertGreaterEqual((sub.end - sub.start).total_seconds(), MIN_CUE_SECONDS)
