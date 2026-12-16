#!/usr/bin/env python3
"""자막 무구간과 청크 경계 정렬 분석 도구."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import srt

SRT_META_PREFIX = ";; JIMAKU_META: "


def strip_meta(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines()
        if not line.startswith(SRT_META_PREFIX)
    ).lstrip("\n")


def load_srt(path: Path) -> list[srt.Subtitle]:
    return list(srt.parse(strip_meta(path.read_text(encoding="utf-8"))))


def fmt_time(seconds: float) -> str:
    total = max(int(seconds), 0)
    hh = total // 3600
    mm = (total % 3600) // 60
    ss = total % 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def nearest_boundary_distance(start: float, end: float, boundaries: list[float]) -> tuple[float, float | None]:
    best_dist = float("inf")
    best_boundary = None
    for boundary in boundaries:
        if start <= boundary <= end:
            return 0.0, boundary
        dist = min(abs(boundary - start), abs(boundary - end))
        if dist < best_dist:
            best_dist = dist
            best_boundary = boundary
    return best_dist, best_boundary


def analyze_gaps(
    subs: list[srt.Subtitle],
    boundaries: list[float],
    min_gap_seconds: float,
) -> dict:
    if not subs:
        return {"gap_count": 0, "gaps": []}

    ordered = sorted(subs, key=lambda sub: (sub.start, sub.end))
    gaps: list[dict] = []
    prev_sub = ordered[0]
    prev_end = prev_sub.end.total_seconds()

    for curr in ordered[1:]:
        start = prev_end
        end = curr.start.total_seconds()
        duration = end - start
        if duration >= min_gap_seconds:
            nearest_dist, nearest_boundary = nearest_boundary_distance(start, end, boundaries)
            gaps.append(
                {
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "duration": round(duration, 3),
                    "time_range": f"{fmt_time(start)}~{fmt_time(end)}",
                    "nearest_boundary": round(nearest_boundary, 3) if nearest_boundary is not None else None,
                    "nearest_boundary_time": fmt_time(nearest_boundary) if nearest_boundary is not None else None,
                    "distance_to_boundary": round(nearest_dist, 3) if nearest_boundary is not None else None,
                    "prev_text": prev_sub.content.strip(),
                    "next_text": curr.content.strip(),
                }
            )
        prev_end = max(prev_end, curr.end.total_seconds())
        prev_sub = curr

    aligned_15 = sum(1 for gap in gaps if (gap["distance_to_boundary"] or 999999) <= 15)
    aligned_30 = sum(1 for gap in gaps if (gap["distance_to_boundary"] or 999999) <= 30)
    gaps.sort(key=lambda item: (-item["duration"], item["start"]))
    return {
        "gap_count": len(gaps),
        "aligned_within_15s": aligned_15,
        "aligned_within_30s": aligned_30,
        "alignment_ratio_15s": round((aligned_15 / len(gaps) * 100.0), 2) if gaps else 0.0,
        "alignment_ratio_30s": round((aligned_30 / len(gaps) * 100.0), 2) if gaps else 0.0,
        "top_gaps": gaps[:20],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="무자막 갭과 청크 경계 정렬 분석")
    parser.add_argument("--srt", type=Path, required=True)
    parser.add_argument("--boundaries", nargs="+", type=float, required=True)
    parser.add_argument("--min-gap", type=float, default=10.0)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--label", type=str, default="")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    subs = load_srt(args.srt)
    boundaries = sorted(args.boundaries)
    report = {
        "label": args.label or args.srt.stem,
        "srt": str(args.srt),
        "boundaries": boundaries,
        "min_gap_seconds": args.min_gap,
        **analyze_gaps(subs, boundaries, args.min_gap),
    }

    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
