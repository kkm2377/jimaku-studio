#!/usr/bin/env python3
"""회차 전체 자막 검증 도구.

용도:
- KO/JA 한 쌍의 타임코드 안전성 검증
- 번역 누락/원문 잔류 의심 구간을 회차 전체 기준으로 집계
- old/new 버전을 회차 전체 기준으로 비교

예시:
  python3 full_subtitle_validation.py \
    --compare EP17 old_ko.srt old_ja.srt new_ko.srt new_ja.srt
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import srt

SRT_META_PREFIX = ";; JIMAKU_META: "
HANGUL_RE = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")
NON_TEXT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
TITLE_KO_RE = re.compile(r"환승연애4")
TITLE_JA_RE = re.compile(r"乗り換え恋愛4")
CREDIT_KO_RE = re.compile(r"(자막|제공)")
CREDIT_JA_RE = re.compile(r"(字幕|提供)")


@dataclass
class SuspiciousInterval:
    start: float
    end: float
    count: int
    first_ko: str
    first_ja: str


def strip_meta(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines()
        if not line.startswith(SRT_META_PREFIX)
    ).lstrip("\n")


def load_srt(path: Path) -> list[srt.Subtitle]:
    return list(srt.parse(strip_meta(path.read_text(encoding="utf-8"))))


def normalize_text(text: str) -> str:
    return NON_TEXT_RE.sub("", (text or "").strip()).casefold()


def count_hangul(text: str) -> int:
    return len(HANGUL_RE.findall(text or ""))


def is_suspicious_translation(ko_text: str, ja_text: str) -> bool:
    ja_text = (ja_text or "").strip()
    if not ja_text:
        return True

    ko_norm = normalize_text(ko_text)
    ja_norm = normalize_text(ja_text)
    if ko_norm and ko_norm == ja_norm:
        return True

    hangul_count = count_hangul(ja_text)
    if hangul_count == 0:
        return False

    visible_len = max(len(NON_TEXT_RE.sub("", ja_text)), 1)
    hangul_ratio = hangul_count / visible_len
    return hangul_count >= 4 and hangul_ratio >= 0.45


def sec(td) -> float:
    return td.total_seconds()


def fmt_time(seconds: float) -> str:
    total = max(int(seconds), 0)
    hh = total // 3600
    mm = (total % 3600) // 60
    ss = total % 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def build_suspicious_intervals(
    ko_subs: list[srt.Subtitle],
    ja_subs: list[srt.Subtitle],
    merge_gap_seconds: float = 8.0,
) -> list[dict]:
    intervals: list[SuspiciousInterval] = []
    current: SuspiciousInterval | None = None

    for ko_sub, ja_sub in zip(ko_subs, ja_subs):
        if not is_suspicious_translation(ko_sub.content, ja_sub.content):
            continue

        start = sec(ko_sub.start)
        end = sec(ko_sub.end)
        if current and start - current.end <= merge_gap_seconds:
            current.end = max(current.end, end)
            current.count += 1
            continue

        if current:
            intervals.append(current)
        current = SuspiciousInterval(
            start=start,
            end=end,
            count=1,
            first_ko=ko_sub.content.strip(),
            first_ja=ja_sub.content.strip(),
        )

    if current:
        intervals.append(current)

    intervals.sort(key=lambda item: (-item.count, -(item.end - item.start), item.start))
    return [
        {
            "start": round(item.start, 3),
            "end": round(item.end, 3),
            "duration": round(item.end - item.start, 3),
            "count": item.count,
            "time_range": f"{fmt_time(item.start)}~{fmt_time(item.end)}",
            "sample_ko": item.first_ko,
            "sample_ja": item.first_ja,
        }
        for item in intervals
    ]


def bucket_suspicious_counts(
    ko_subs: list[srt.Subtitle],
    ja_subs: list[srt.Subtitle],
    bucket_seconds: int = 600,
) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for ko_sub, ja_sub in zip(ko_subs, ja_subs):
        if not is_suspicious_translation(ko_sub.content, ja_sub.content):
            continue
        bucket = int(sec(ko_sub.start) // bucket_seconds)
        start = bucket * bucket_seconds
        end = start + bucket_seconds
        label = f"{fmt_time(start)}~{fmt_time(end)}"
        counts[label] += 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def timing_mismatches(
    ko_subs: list[srt.Subtitle],
    ja_subs: list[srt.Subtitle],
) -> list[dict]:
    mismatches: list[dict] = []
    compare_len = min(len(ko_subs), len(ja_subs))
    for idx in range(compare_len):
        ko_sub = ko_subs[idx]
        ja_sub = ja_subs[idx]
        if abs(sec(ko_sub.start) - sec(ja_sub.start)) > 0.001 or abs(sec(ko_sub.end) - sec(ja_sub.end)) > 0.001:
            mismatches.append(
                {
                    "index": idx + 1,
                    "ko_start": sec(ko_sub.start),
                    "ko_end": sec(ko_sub.end),
                    "ja_start": sec(ja_sub.start),
                    "ja_end": sec(ja_sub.end),
                    "ko_text": ko_sub.content.strip(),
                    "ja_text": ja_sub.content.strip(),
                }
            )
    return mismatches


def pair_metrics(label: str, ko_path: Path, ja_path: Path) -> dict:
    ko_subs = load_srt(ko_path)
    ja_subs = load_srt(ja_path)
    compare_len = min(len(ko_subs), len(ja_subs))
    pair_ko = ko_subs[:compare_len]
    pair_ja = ja_subs[:compare_len]
    suspicious = build_suspicious_intervals(pair_ko, pair_ja)
    suspicious_buckets = bucket_suspicious_counts(pair_ko, pair_ja)
    mismatches = timing_mismatches(ko_subs, ja_subs)

    same_as_ko = 0
    hangul_in_ja = 0
    empty_ja = 0
    suspicious_count = 0
    for ko_sub, ja_sub in zip(pair_ko, pair_ja):
        ko_text = ko_sub.content.strip()
        ja_text = ja_sub.content.strip()
        if not ja_text:
            empty_ja += 1
        if count_hangul(ja_text) > 0:
            hangul_in_ja += 1
        if normalize_text(ko_text) and normalize_text(ko_text) == normalize_text(ja_text):
            same_as_ko += 1
        if is_suspicious_translation(ko_text, ja_text):
            suspicious_count += 1

    return {
        "label": label,
        "ko_path": str(ko_path),
        "ja_path": str(ja_path),
        "ko_count": len(ko_subs),
        "ja_count": len(ja_subs),
        "paired_count": compare_len,
        "count_delta": len(ja_subs) - len(ko_subs),
        "timing_mismatch_count": len(mismatches),
        "timing_mismatch_examples": mismatches[:10],
        "suspicious_count": suspicious_count,
        "suspicious_pct": round((suspicious_count / compare_len * 100.0), 2) if compare_len else 0.0,
        "identical_to_ko_count": same_as_ko,
        "hangul_in_ja_count": hangul_in_ja,
        "empty_ja_count": empty_ja,
        "ko_title_exact_count": sum(1 for sub in ko_subs if TITLE_KO_RE.search(sub.content or "")),
        "ja_title_exact_count": sum(1 for sub in ja_subs if TITLE_JA_RE.search(sub.content or "")),
        "ko_credit_like_count": sum(1 for sub in ko_subs if CREDIT_KO_RE.search(sub.content or "")),
        "ja_credit_like_count": sum(1 for sub in ja_subs if CREDIT_JA_RE.search(sub.content or "")),
        "suspicious_buckets": suspicious_buckets,
        "top_suspicious_intervals": suspicious[:10],
        "top_suspicious_buckets": list(suspicious_buckets.items())[:10],
    }


def compare_metrics(label: str, old_metrics: dict, new_metrics: dict) -> dict:
    old_bucket_map = dict(old_metrics["suspicious_buckets"])
    new_bucket_map = dict(new_metrics["suspicious_buckets"])
    all_buckets = sorted(set(old_bucket_map) | set(new_bucket_map))
    bucket_deltas = []
    for bucket in all_buckets:
        old_val = old_bucket_map.get(bucket, 0)
        new_val = new_bucket_map.get(bucket, 0)
        if old_val == new_val:
            continue
        bucket_deltas.append(
            {
                "bucket": bucket,
                "old": old_val,
                "new": new_val,
                "delta": new_val - old_val,
            }
        )
    bucket_deltas.sort(key=lambda item: (abs(item["delta"]), item["bucket"]), reverse=True)

    return {
        "label": label,
        "old": old_metrics,
        "new": new_metrics,
        "delta": {
            "ko_count": new_metrics["ko_count"] - old_metrics["ko_count"],
            "ja_count": new_metrics["ja_count"] - old_metrics["ja_count"],
            "timing_mismatch_count": new_metrics["timing_mismatch_count"] - old_metrics["timing_mismatch_count"],
            "suspicious_count": new_metrics["suspicious_count"] - old_metrics["suspicious_count"],
            "identical_to_ko_count": new_metrics["identical_to_ko_count"] - old_metrics["identical_to_ko_count"],
            "hangul_in_ja_count": new_metrics["hangul_in_ja_count"] - old_metrics["hangul_in_ja_count"],
            "ja_title_exact_count": new_metrics["ja_title_exact_count"] - old_metrics["ja_title_exact_count"],
            "ja_credit_like_count": new_metrics["ja_credit_like_count"] - old_metrics["ja_credit_like_count"],
        },
        "top_bucket_deltas": bucket_deltas[:10],
    }


def render_pair_md(metrics: dict) -> list[str]:
    lines = [
        f"### {metrics['label']}",
        f"- KO count: {metrics['ko_count']}",
        f"- JA count: {metrics['ja_count']}",
        f"- count delta (JA-KO): {metrics['count_delta']}",
        f"- timing mismatches: {metrics['timing_mismatch_count']}",
        f"- suspicious JA lines: {metrics['suspicious_count']} ({metrics['suspicious_pct']}%)",
        f"- JA identical to KO: {metrics['identical_to_ko_count']}",
        f"- JA lines containing Hangul: {metrics['hangul_in_ja_count']}",
        f"- JA empty lines: {metrics['empty_ja_count']}",
        f"- title-like lines KO/JA: {metrics['ko_title_exact_count']} / {metrics['ja_title_exact_count']}",
        f"- credit-like lines KO/JA: {metrics['ko_credit_like_count']} / {metrics['ja_credit_like_count']}",
    ]
    if metrics["top_suspicious_buckets"]:
        lines.append("- top suspicious 10-min buckets:")
        for bucket, count in metrics["top_suspicious_buckets"][:5]:
            lines.append(f"  - {bucket}: {count}")
    if metrics["top_suspicious_intervals"]:
        lines.append("- top suspicious intervals:")
        for item in metrics["top_suspicious_intervals"][:5]:
            lines.append(
                f"  - {item['time_range']} | count={item['count']} | "
                f"ko='{item['sample_ko'][:50]}' | ja='{item['sample_ja'][:50]}'"
            )
    return lines


def render_compare_md(comp: dict) -> list[str]:
    lines = [
        f"## {comp['label']}",
        "",
        "| Metric | Old | New | Delta |",
        "|---|---:|---:|---:|",
        f"| KO count | {comp['old']['ko_count']} | {comp['new']['ko_count']} | {comp['delta']['ko_count']} |",
        f"| JA count | {comp['old']['ja_count']} | {comp['new']['ja_count']} | {comp['delta']['ja_count']} |",
        f"| timing mismatches | {comp['old']['timing_mismatch_count']} | {comp['new']['timing_mismatch_count']} | {comp['delta']['timing_mismatch_count']} |",
        f"| suspicious JA lines | {comp['old']['suspicious_count']} | {comp['new']['suspicious_count']} | {comp['delta']['suspicious_count']} |",
        f"| JA identical to KO | {comp['old']['identical_to_ko_count']} | {comp['new']['identical_to_ko_count']} | {comp['delta']['identical_to_ko_count']} |",
        f"| JA Hangul lines | {comp['old']['hangul_in_ja_count']} | {comp['new']['hangul_in_ja_count']} | {comp['delta']['hangul_in_ja_count']} |",
        f"| JA title-like lines | {comp['old']['ja_title_exact_count']} | {comp['new']['ja_title_exact_count']} | {comp['delta']['ja_title_exact_count']} |",
        f"| JA credit-like lines | {comp['old']['ja_credit_like_count']} | {comp['new']['ja_credit_like_count']} | {comp['delta']['ja_credit_like_count']} |",
        "",
        "### Old",
        *render_pair_md(comp["old"]),
        "",
        "### New",
        *render_pair_md(comp["new"]),
    ]
    if comp["top_bucket_deltas"]:
        lines.extend(["", "### Largest suspicious-bucket deltas"])
        for item in comp["top_bucket_deltas"][:5]:
            lines.append(
                f"- {item['bucket']}: old={item['old']}, new={item['new']}, delta={item['delta']}"
            )
    return lines


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="전체 회차 자막 검증")
    parser.add_argument(
        "--pair",
        action="append",
        nargs=3,
        metavar=("LABEL", "KO_SRT", "JA_SRT"),
        default=[],
        help="검증할 KO/JA 자막 쌍",
    )
    parser.add_argument(
        "--compare",
        action="append",
        nargs=5,
        metavar=("LABEL", "OLD_KO", "OLD_JA", "NEW_KO", "NEW_JA"),
        default=[],
        help="비교할 old/new 자막 쌍",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="출력 폴더 (기본: data/subtitles_compare/full_validation_<timestamp>)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.pair and not args.compare:
        raise SystemExit("at least one --pair or --compare is required")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_dir = args.output_dir or (Path("data/subtitles_compare") / f"full_validation_{ts}")
    output_dir.mkdir(parents=True, exist_ok=True)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "pairs": [],
        "comparisons": [],
    }
    lines = [
        "# Full Subtitle Validation",
        "",
        f"- generated_at_utc: {report['generated_at_utc']}",
        "",
    ]

    for label, ko_srt, ja_srt in args.pair:
        metrics = pair_metrics(label, Path(ko_srt), Path(ja_srt))
        report["pairs"].append(metrics)
        lines.extend(render_pair_md(metrics))
        lines.append("")

    for label, old_ko, old_ja, new_ko, new_ja in args.compare:
        old_metrics = pair_metrics(f"{label} old", Path(old_ko), Path(old_ja))
        new_metrics = pair_metrics(f"{label} new", Path(new_ko), Path(new_ja))
        comp = compare_metrics(label, old_metrics, new_metrics)
        report["comparisons"].append(comp)
        lines.extend(render_compare_md(comp))
        lines.append("")

    (output_dir / "report.md").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    (output_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
