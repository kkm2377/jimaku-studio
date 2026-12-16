from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import srt

from app.services.translation.bilingual import (
    create_bilingual_ass,
    create_bilingual_srt,
    normalize_srt,
    parse_external_srt,
    read_srt,
    wrap_japanese,
)


class BilingualSubtitleTests(unittest.TestCase):
    def _write_pair(self, root: Path) -> tuple[Path, Path]:
        ko = root / "ko.srt"
        ja = root / "ja.srt"
        subtitle = srt.Subtitle(
            index=1,
            start=timedelta(seconds=1),
            end=timedelta(seconds=3),
            content="첫째 줄\n둘째 줄",
        )
        ko.write_text(srt.compose([subtitle]), encoding="utf-8")
        subtitle.content = "これは十分に長い日本語字幕なので、画面の端まで届かないように適切な位置で二行に分けます。"
        ja.write_text(srt.compose([subtitle]), encoding="utf-8")
        return ko, ja

    def test_normalize_srt_handles_bom_and_reindexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            source = root / "source.srt"
            output = root / "normalized.srt"
            source.write_text(
                "\ufeff0\n00:00:01,000 --> 00:00:02,000\n자막\n",
                encoding="utf-8",
            )
            normalize_srt(source, output)
            subtitles = read_srt(output)
            self.assertEqual(subtitles[0].index, 1)
            self.assertEqual(subtitles[0].content, "자막")

    def test_compatibility_srt_uses_japanese_then_single_line_korean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ko, ja = self._write_pair(root)
            output = root / "dual.srt"
            create_bilingual_srt(ko, ja, output)
            content = read_srt(output)[0].content
            self.assertTrue(content.startswith("これは"))
            self.assertTrue(content.endswith("첫째 줄 둘째 줄"))
            self.assertLessEqual(len(content.splitlines()), 3)

    def test_ass_separates_language_styles_and_dynamic_margins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ko, ja = self._write_pair(root)
            output = root / "dual.ass"
            create_bilingual_ass(ko, ja, output)
            content = output.read_text(encoding="utf-8")
            self.assertIn("Style: Japanese,Hiragino Sans,48", content)
            self.assertIn("Style: Korean,Apple SD Gothic Neo,36", content)
            self.assertIn("Dialogue: 0,0:00:01.00,0:00:03.00,Korean,,0,0,176", content)
            self.assertIn("Dialogue: 1,0:00:01.00,0:00:03.00,Japanese", content)

    def test_japanese_wraps_to_at_most_two_lines(self) -> None:
        wrapped = wrap_japanese("これは十分に長い日本語字幕なので、画面の端まで届かないように適切な位置で二行に分けます。")
        self.assertEqual(len(wrapped.splitlines()), 2)

    def test_japanese_preserves_katakana_and_kanji_word_boundaries(self) -> None:
        # 26자 초과 긴 문장에서 단어 중간(ロールス/ロイス, 大きな)이 잘리지 않고 어절/조사 단위로 나뉘는지 검증
        wrapped1 = wrap_japanese("スポンサーシップにおけるロールスロイスのような存在になる予定ですよ。")
        self.assertEqual(len(wrapped1.splitlines()), 2)
        self.assertNotIn("ロールス\nロイス", wrapped1)

        wrapped2 = wrap_japanese("レコード会社にとって非常に大きな助けになると考えているところです。")
        self.assertEqual(len(wrapped2.splitlines()), 2)
        self.assertNotIn("大\nきな", wrapped2)

    def test_japanese_cleans_html_tags_before_wrapping(self) -> None:
        wrapped = wrap_japanese("<font color='#ffffff'><i>これはテスト字幕です。</i></font>")
        self.assertNotIn("<font", wrapped)
        self.assertNotIn("<i>", wrapped)
        self.assertEqual(wrap_japanese("&lt;i&gt;字幕&lt;/i&gt;"), "字幕")

    def test_japanese_wrap_respects_basic_kinsoku_boundaries(self) -> None:
        small_kana = wrap_japanese("あいうえきゃくおか", max_fullwidth_chars=4)
        self.assertNotIn("き\nゃ", small_kana)

        opening_bracket = wrap_japanese("あいうえ「かきくけこ", max_fullwidth_chars=4)
        self.assertNotIn("「\n", opening_bracket)

    def test_external_srt_parser_accepts_cp949_and_decodes_entities(self) -> None:
        raw = (
            "7\n00:00:01,000 --> 00:00:02,000\n<i>한글 &amp; 자막</i>\n"
        ).encode("cp949")
        subtitles = parse_external_srt(raw)
        self.assertEqual(subtitles[0].index, 1)
        self.assertEqual(subtitles[0].content, "한글 & 자막")


if __name__ == "__main__":
    unittest.main()
