"""회귀: 청크 경계 병합과 타임라인 겹침 정리.

1. 고정 분할은 청크 끝에 30초 겹침을 둔다. 병합이 앞 청크의 꼬리를
   자르지 않아 10분 경계마다 자막이 두 번 나오고 시간이 거꾸로 갔다.
2. normalize_timeline 이 포함 겹침의 뒤 자막을 0.25초짜리로 밀어내고,
   역순 자막은 겹친 채로 두었다.
"""

import random
import unittest
from datetime import timedelta

import srt

from app.services.stt.base import merge_chunk_subtitles
from app.services.subtitle_quality import MIN_CUE_SECONDS, normalize_timeline


def cue(start, end, text, index=1):
    return srt.Subtitle(
        index=index,
        start=timedelta(seconds=start),
        end=timedelta(seconds=end),
        content=text,
    )


def cues(rows):
    return [cue(a, b, text, i + 1) for i, (a, b, text) in enumerate(rows)]


def texts(subs):
    return [s.content for s in subs]


def starts(subs):
    return [s.start.total_seconds() for s in subs]


class ChunkBoundaryMergeTests(unittest.TestCase):
    """고정 분할(겹침 30초) 병합 규칙."""

    def assert_sorted_without_overlap_dup(self, merged):
        self.assertEqual(starts(merged), sorted(starts(merged)), "시작 시각이 거꾸로 갑니다")
        self.assertEqual([s.index for s in merged], list(range(1, len(merged) + 1)))

    def test_tail_of_previous_chunk_is_not_duplicated(self):
        """겹침 뒤쪽 절반에 자막이 여러 개 있어도 한 번씩만 나옵니다."""
        c0 = cues([(590, 594, "A"), (603, 606, "B"), (617, 620, "C"), (622, 627, "D")])
        c1 = cues([(3, 6, "B"), (17, 20, "C"), (22, 27, "D"), (35, 40, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "B", "C", "D", "E"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_scan_scenario_keeps_each_line_once(self):
        c0 = cues([(610, 613, "A"), (620, 623, "B"), (626, 629, "C")])
        c1 = cues([(10, 13, "A"), (20, 23, "B"), (26, 29, "C"), (40, 42, "D")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "B", "C", "D"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_crossing_cue_with_different_text_and_time_appears_once(self):
        """경계 컷(615초)을 가로지르는 자막은 양쪽 글자·시간이 달라도 한 번만 남습니다."""
        c0 = cues([(605, 609, "앞"), (612.0, 618.0, "그래서 갔어")])
        c1 = cues([(12.3, 18.4, "그래서 갔어요"), (20, 22, "다음")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        crossing = [t for t in texts(merged) if t.startswith("그래서")]
        self.assertEqual(len(crossing), 1, texts(merged))
        self.assertEqual(texts(merged)[0], "앞")
        self.assertEqual(texts(merged)[-1], "다음")
        self.assert_sorted_without_overlap_dup(merged)

    def test_crossing_cue_whose_versions_straddle_the_cut(self):
        """한쪽은 컷 앞에서, 다른 쪽은 컷 뒤에서 시작해도 중복도 누락도 없습니다."""
        # 앞 청크는 컷 앞, 뒤 청크는 컷 뒤에서 시작: 둘 다 남기면 안 됩니다.
        c0 = cues([(614.8, 616.0, "넷")])
        c1 = cues([(15.2, 16.2, "넷"), (30, 32, "끝")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["넷", "끝"])

        # 앞 청크는 컷 뒤, 뒤 청크는 컷 앞에서 시작: 둘 다 버리면 안 됩니다.
        c0 = cues([(615.2, 616.0, "다섯")])
        c1 = cues([(14.8, 16.0, "다섯"), (30, 32, "끝")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["다섯", "끝"])

    def test_crossing_cue_split_differently_is_taken_from_one_chunk(self):
        """한쪽이 한 줄, 다른 쪽이 두 줄로 나눠 인식해도 섞이지 않습니다."""
        c0 = cues([(612, 618, "가나다라")])
        c1 = cues([(12, 15, "가나"), (15.1, 18, "다라"), (25, 27, "마")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        body = texts(merged)[:-1]
        self.assertIn(body, (["가나다라"], ["가나", "다라"]))
        self.assertEqual(texts(merged)[-1], "마")
        self.assert_sorted_without_overlap_dup(merged)

    def test_distinct_lines_near_the_cut_are_all_kept(self):
        c0 = cues([(610, 612, "하나"), (613, 614.5, "둘"), (615.5, 617, "셋"), (625, 628, "꼬리")])
        c1 = cues([(10, 12, "하나"), (13, 14.5, "둘"), (15.5, 17, "셋"), (25.2, 28.1, "꼬리"), (40, 41, "넷")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["하나", "둘", "셋", "꼬리", "넷"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_cue_exactly_at_the_cut(self):
        c0 = cues([(613, 615, "컷에서 끝"), (615, 617, "컷에서 시작")])
        c1 = cues([(13, 15, "컷에서 끝"), (15, 17, "컷에서 시작")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["컷에서 끝", "컷에서 시작"])
        self.assertEqual(starts(merged), [613.0, 615.0])

    def test_three_chunks(self):
        c0 = cues([(100, 102, "a"), (612, 614, "b"), (620, 622, "c")])
        c1 = cues([(12, 14, "b"), (20, 22, "c"), (300, 302, "d"), (612, 614, "e"), (620, 622, "f")])
        c2 = cues([(12, 14, "e"), (20, 22, "f"), (100, 102, "g")])
        merged = merge_chunk_subtitles(
            [(0, 0.0, c0), (1, 600.0, c1), (2, 1200.0, c2)], overlap_seconds=30.0,
        )
        self.assertEqual(texts(merged), ["a", "b", "c", "d", "e", "f", "g"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_chunk_order_in_input_does_not_matter(self):
        c0 = cues([(603, 606, "B"), (617, 620, "C")])
        c1 = cues([(3, 6, "B"), (17, 20, "C"), (35, 40, "E")])
        merged = merge_chunk_subtitles([(1, 600.0, c1), (0, 0.0, c0)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["B", "C", "E"])

    def test_empty_chunk_does_not_drop_neighbour_lines(self):
        """한쪽 청크에 자막이 없으면 다른 쪽 겹침 구간 대사를 버리지 않습니다."""
        c0 = cues([(605, 608, "앞"), (620, 625, "앞 청크 꼬리")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, [])], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["앞", "앞 청크 꼬리"])

        c1 = cues([(5, 8, "뒤 청크 머리"), (40, 42, "뒤")])
        merged = merge_chunk_subtitles([(0, 0.0, []), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["뒤 청크 머리", "뒤"])
        self.assertEqual(starts(merged), [605.0, 640.0])

    def test_last_chunk_inside_previous_overlap(self):
        """마지막 청크가 앞 청크 겹침 안에 통째로 들어가도 한 번만 나옵니다."""
        c0 = cues([(590, 595, "가"), (605, 608, "나")])
        c1 = cues([(5, 8, "나")])  # 600~610초만 덮는 짧은 마지막 청크
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["가", "나"])

    def test_zero_overlap_keeps_previous_behaviour(self):
        """VAD 분할(overlap 0)은 오프셋만 더하고 순서대로 이어 붙입니다."""
        c0 = cues([(1, 2, "첫"), (50, 59, "둘")])
        c1 = cues([(0.5, 3, "셋"), (10, 12, "넷")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 60.0, c1)], overlap_seconds=0.0)
        self.assertEqual(texts(merged), ["첫", "둘", "셋", "넷"])
        self.assertEqual(starts(merged), [1.0, 50.0, 60.5, 70.0])

    def test_does_not_mutate_input(self):
        c0 = cues([(617, 620, "C")])
        c1 = cues([(17, 20, "C")])
        merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(c1[0].start, timedelta(seconds=17))
        self.assertEqual(c0[0].start, timedelta(seconds=617))

    def test_long_cue_across_cut_does_not_repeat_its_tail(self):
        """앞 청크의 긴 자막을 남기면 뒤 청크가 나눠 들은 조각은 모두 버립니다."""
        c0 = cues([(608, 619, "가 나 다")])
        c1 = cues([(8.2, 12, "가"), (12.5, 16, "나"), (17.2, 19, "다"), (40, 44, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["가 나 다", "E"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_long_cue_across_cut_does_not_lose_its_head(self):
        """뒤 청크 조각을 남기면 컷보다 한참 앞에서 끝난 첫 조각도 남깁니다."""
        c0 = cues([(610, 621, "가 나 다")])
        c1 = cues([(10.2, 12.8, "가"), (13.5, 17, "나"), (18, 21, "다"), (40, 44, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["가", "나", "다", "E"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_empty_middle_chunk_keeps_head_of_next_chunk(self):
        """가운데 청크가 비어 있으면 다음 청크의 앞부분 대사를 자르지 않습니다."""
        c0 = cues([(10, 12, "A"), (605, 609, "B")])
        c2 = cues([(5, 9, "C"), (50, 52, "D")])
        merged = merge_chunk_subtitles(
            [(0, 0.0, c0), (1, 600.0, []), (2, 1200.0, c2)], overlap_seconds=30.0
        )
        self.assertEqual(texts(merged), ["A", "B", "C", "D"])
        self.assertEqual(starts(merged), [10.0, 605.0, 1205.0, 1250.0])

    def test_unbroken_speech_overlaps_a_little_instead_of_losing_lines(self):
        """끊김 없는 말을 두 청크가 엇갈려 끊으면 깨끗한 이음매가 없습니다.

        이때는 걸친 자막(R)을 남겨 조금 겹치게 합니다. 594초부터 636초까지
        빈 구간이 생기면 대사가 사라진 것입니다.
        """
        c0 = cues([(594, 604, "P"), (604, 612, "Q"), (612, 620, "R"), (620, 630, "S")])
        c1 = cues([(0, 8, "p2"), (8, 16, "q2"), (16, 24, "r2"), (24, 36, "s2"), (40, 44, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["P", "Q", "R", "r2", "s2", "E"])
        self.assert_sorted_without_overlap_dup(merged)
        covered_until = merged[0].start.total_seconds()
        for sub in merged[:-1]:
            self.assertLessEqual(sub.start.total_seconds(), covered_until, "대사가 빈 구간이 있습니다")
            covered_until = max(covered_until, sub.end.total_seconds())
        self.assertEqual(covered_until, 636.0)

    def test_line_heard_by_only_one_chunk_is_kept(self):
        """상대 청크가 전혀 듣지 못한 대사는 이음매 반대편에 있어도 남깁니다."""
        c0 = cues([(10, 12, "A"), (620, 624, "앞 청크만")])
        c1 = cues([(5, 9, "뒤 청크만"), (40, 44, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "뒤 청크만", "앞 청크만", "E"])
        self.assert_sorted_without_overlap_dup(merged)

    def test_fragment_at_chunk_edge_heard_by_one_chunk_is_dropped(self):
        """청크 끝 2초 안쪽에만 있는 조각은 잘린 말일 수 있어 남기지 않습니다."""
        c0 = cues([(10, 12, "A"), (628.5, 630, "잘린 끝")])
        c1 = cues([(0, 1.2, "잘린 머리"), (40, 44, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "E"])

    def test_long_line_touching_chunk_edge_heard_by_one_chunk_is_kept(self):
        """한쪽 청크만 들은 긴 대사는 청크 가장자리에 걸쳐도 남깁니다."""
        # 앞 청크만 들은 말이 앞 청크 끝 2초 안에서 끝납니다.
        c0 = cues([(590, 600, "A"), (614, 629, "앞만 들은 긴 말")])
        c1 = cues([(35, 40, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "앞만 들은 긴 말", "E"])

        # 뒤 청크만 들은 말이 뒤 청크 처음 2초 안에서 시작합니다.
        c0 = cues([(590, 600, "A")])
        c1 = cues([(1, 16, "뒤만 들은 긴 말"), (35, 40, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "뒤만 들은 긴 말", "E"])

        # 컷 뒤에서 시작해 앞 청크 끝 직전에 끝나는 말도 남깁니다.
        c0 = cues([(590, 600, "A"), (616, 629.5, "컷 뒤 말")])
        c1 = cues([(35, 40, "E")])
        merged = merge_chunk_subtitles([(0, 0.0, c0), (1, 600.0, c1)], overlap_seconds=30.0)
        self.assertEqual(texts(merged), ["A", "컷 뒤 말", "E"])


class NormalizeTimelineReadabilityTests(unittest.TestCase):
    """겹침 정리는 읽을 수 있는 자막을 만들어야 합니다(AGENTS.md 불변식)."""

    def assert_clean(self, before, after):
        self.assertEqual(len(after), len(before), "개수는 바뀌면 안 됩니다")
        self.assertEqual(texts(after), texts(before), "순서와 내용은 그대로여야 합니다")
        self.assertEqual([s.index for s in after], [s.index for s in before])
        for prev, cur in zip(after, after[1:]):
            self.assertGreaterEqual(cur.start, prev.start, "시작 시각이 거꾸로 갑니다")
            self.assertGreaterEqual(cur.start, prev.end, "겹침이 남았습니다")
        for old, new in zip(before, after):
            if (old.start, old.end) != (new.start, new.end):
                self.assertGreaterEqual(
                    (new.end - new.start).total_seconds(), MIN_CUE_SECONDS - 1e-9,
                    f"정리하면서 너무 짧은 자막을 만들었습니다: {new.content}",
                )
        again, fixed_again = normalize_timeline(after)
        self.assertEqual(fixed_again, 0, "멱등이어야 합니다")
        self.assertEqual(srt.compose(again, reindex=False), srt.compose(after, reindex=False))

    def test_nested_cue_keeps_its_own_time(self):
        """2초에 한 말이 6초에 0.25초 동안 뜨면 안 됩니다."""
        before = cues([(0, 10, "long"), (2, 3, "nested")])
        after, fixed = normalize_timeline(before)
        self.assertEqual(fixed, 1)
        self.assert_clean(before, after)
        self.assertEqual((after[1].start.total_seconds(), after[1].end.total_seconds()), (2.0, 3.0))
        self.assertEqual(after[0].end.total_seconds(), 2.0)

    def test_nested_cue_starting_right_after_previous_shares_time(self):
        before = cues([(0, 10, "A"), (0.1, 5, "B")])
        after, _ = normalize_timeline(before)
        self.assert_clean(before, after)
        for sub in after:
            self.assertGreaterEqual((sub.end - sub.start).total_seconds(), 1.0)

    def test_chained_nested_overlap_does_not_reorder(self):
        before = cues([(0, 5, "1"), (1, 2, "2"), (2.1, 3, "3")])
        after, _ = normalize_timeline(before)
        self.assert_clean(before, after)
        self.assertEqual(starts(after), [0.0, 1.0, 2.1])

        before = cues([(0, 5, "1"), (1, 2, "2"), (2.1, 3, "3"), (3.1, 4, "4")])
        after, _ = normalize_timeline(before)
        self.assert_clean(before, after)

    def test_reversed_cues_are_untangled(self):
        before = cues([(620, 623, "B"), (626, 629, "C"), (620, 623, "B'"), (626, 629, "C'"), (640, 642, "D")])
        after, fixed = normalize_timeline(before)
        self.assertGreater(fixed, 0)
        self.assert_clean(before, after)

    def test_short_previous_cue_is_not_shrunk_below_minimum(self):
        before = cues([(10.0, 10.3, "짧음"), (10.05, 12, "다음")])
        after, _ = normalize_timeline(before)
        self.assert_clean(before, after)

    def test_partial_overlap_still_splits_at_midpoint(self):
        before = cues([(0, 10, "가"), (8, 20, "나")])
        after, _ = normalize_timeline(before)
        self.assert_clean(before, after)
        self.assertEqual(after[0].end.total_seconds(), 9.0)
        self.assertEqual(after[1].start.total_seconds(), 9.0)

    def test_clean_timeline_is_untouched(self):
        before = cues([(0, 0.1, "아주 짧은 원본"), (0.1, 2, "붙음"), (3, 4, "떨어짐"), (4, 4.2, "짧음")])
        after, fixed = normalize_timeline(before)
        self.assertEqual(fixed, 0)
        self.assertEqual(srt.compose(after, reindex=False), srt.compose(before, reindex=False))

    def test_random_timelines_satisfy_invariants(self):
        rng = random.Random(205)
        for _ in range(500):
            rows = []
            t = 0.0
            for i in range(rng.randint(1, 8)):
                t += rng.uniform(-3, 3)
                start = max(0.0, round(t, 2))
                rows.append((start, round(start + rng.uniform(-0.5, 6), 2), f"c{i}"))
            before = cues(rows)
            after, _ = normalize_timeline(before)
            self.assertEqual(len(after), len(before))
            for prev, cur in zip(after, after[1:]):
                self.assertGreaterEqual(cur.start, prev.end, rows)
            for old, new in zip(before, after):
                self.assertGreater(new.end, new.start, rows)
                if (old.start, old.end) != (new.start, new.end):
                    self.assertGreaterEqual(
                        (new.end - new.start).total_seconds(), MIN_CUE_SECONDS - 1e-9, rows,
                    )
            again, fixed_again = normalize_timeline(after)
            self.assertEqual(fixed_again, 0, rows)


if __name__ == "__main__":
    unittest.main()
