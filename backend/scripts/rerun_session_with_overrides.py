#!/usr/bin/env python3
"""원본 세션을 보존한 채 파이프라인 설정을 덮어쓴 비교 세션을 생성/실행합니다."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import srt

from app.config import settings
from app.routers.recording import _save_sessions, get_sessions
from app.services.pipeline import _inject_srt_metadata, run_full_pipeline, run_stt_pipeline
from app.services.session_variants import clone_session_variant

logger = logging.getLogger("rerun_session_with_overrides")
_SRT_META_PREFIX = ";; JIMAKU_META: "


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _load_subtitles(path: Path) -> list[srt.Subtitle]:
    text = path.read_text(encoding="utf-8")
    text = "\n".join(
        line for line in text.splitlines() if not line.startswith(_SRT_META_PREFIX)
    ).lstrip("\n")
    return list(srt.parse(text))


def _compute_gap_metrics(subtitles: list[srt.Subtitle]) -> dict[str, float | int]:
    if not subtitles:
        return {
            "subtitle_count": 0,
            "coverage_seconds": 0.0,
            "gap_count_ge_15s": 0,
            "gap_count_ge_30s": 0,
            "max_gap_seconds": 0.0,
        }

    coverage = 0.0
    prev_end = subtitles[0].end.total_seconds()
    gap_count_15 = 0
    gap_count_30 = 0
    max_gap = 0.0

    coverage += max(subtitles[0].end.total_seconds() - subtitles[0].start.total_seconds(), 0.0)
    for sub in subtitles[1:]:
        start = sub.start.total_seconds()
        end = sub.end.total_seconds()
        coverage += max(end - start, 0.0)
        gap = max(0.0, start - prev_end)
        if gap >= 15.0:
            gap_count_15 += 1
        if gap >= 30.0:
            gap_count_30 += 1
        if gap > max_gap:
            max_gap = gap
        prev_end = max(prev_end, end)

    return {
        "subtitle_count": len(subtitles),
        "coverage_seconds": round(coverage, 3),
        "gap_count_ge_15s": gap_count_15,
        "gap_count_ge_30s": gap_count_30,
        "max_gap_seconds": round(max_gap, 3),
    }


def _top_gaps(subtitles: list[srt.Subtitle], top_n: int = 10) -> list[dict]:
    if len(subtitles) < 2:
        return []

    rows: list[dict] = []
    prev_end = subtitles[0].end.total_seconds()
    for sub in subtitles[1:]:
        start = sub.start.total_seconds()
        gap = max(0.0, start - prev_end)
        if gap > 0:
            rows.append(
                {
                    "gap_seconds": round(gap, 3),
                    "prev_end_seconds": round(prev_end, 3),
                    "next_start_seconds": round(start, 3),
                    "next_text_preview": sub.content.strip()[:120],
                }
            )
        prev_end = max(prev_end, sub.end.total_seconds())

    rows.sort(key=lambda item: item["gap_seconds"], reverse=True)
    return rows[:top_n]


def _write_report(output_dir: Path, source_sid: str, target_sid: str) -> None:
    source_path = settings.subtitles_ko_dir / f"{source_sid}.srt"
    if not source_path.exists():
        source_path = settings.subtitles_ja_dir / f"{source_sid}.srt"
    target_path = settings.subtitles_ko_dir / f"{target_sid}.srt"
    if not target_path.exists():
        target_path = settings.subtitles_ja_dir / f"{target_sid}.srt"

    source_subs = _load_subtitles(source_path) if source_path.exists() else []
    target_subs = _load_subtitles(target_path) if target_path.exists() else []

    source_metrics = _compute_gap_metrics(source_subs)
    target_metrics = _compute_gap_metrics(target_subs)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_session_id": source_sid,
        "target_session_id": target_sid,
        "source_path": str(source_path),
        "target_path": str(target_path),
        "source_metrics": source_metrics,
        "target_metrics": target_metrics,
        "delta": {
            key: round(float(target_metrics[key]) - float(source_metrics[key]), 3)
            for key in source_metrics.keys()
        },
        "source_top_gaps": _top_gaps(source_subs),
        "target_top_gaps": _top_gaps(target_subs),
    }
    (output_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines = [
        f"# Session Compare: {source_sid} -> {target_sid}",
        "",
        "| Metric | Source | Target | Delta |",
        "|---|---:|---:|---:|",
    ]
    for key in [
        "subtitle_count",
        "coverage_seconds",
        "gap_count_ge_15s",
        "gap_count_ge_30s",
        "max_gap_seconds",
    ]:
        lines.append(
            f"| {key} | {source_metrics[key]} | {target_metrics[key]} | {report['delta'][key]} |"
        )
    (output_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def amain() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-session-id", required=True)
    parser.add_argument("--title-suffix", default="")
    parser.add_argument("--label", action="append", default=None)
    parser.add_argument("--demucs-enabled", action="store_true", default=False)
    parser.add_argument("--vad-enabled", action="store_true", default=False)
    parser.add_argument("--full-pipeline", action="store_true", help="KO만이 아니라 번역/교정까지 전체 실행")
    parser.add_argument("--output-root", type=Path, default=None)
    args = parser.parse_args()

    source_sid = args.source_session_id
    config_bits = [
        "비교판",
        f"Demucs {'ON' if args.demucs_enabled else 'OFF'}",
        f"VAD {'ON' if args.vad_enabled else 'OFF'}",
    ]
    title_suffix = args.title_suffix.strip() or " ".join(f"[{bit}]" for bit in config_bits)
    labels = list(args.label or [])
    if not labels:
        labels = config_bits

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_root = args.output_root or (Path("data/subtitles_compare") / f"session_override_compare_{ts}")
    output_root.mkdir(parents=True, exist_ok=True)

    new_sid, audio_path = clone_session_variant(
        source_sid,
        title_suffix=title_suffix,
        labels=labels,
        status="waiting_stt",
    )

    sessions = get_sessions()
    info = sessions.get(new_sid, {})
    pipeline_config = dict(info.get("pipeline_config") or {})
    pipeline_config["demucs_enabled"] = args.demucs_enabled
    pipeline_config["vad_enabled"] = args.vad_enabled
    info["pipeline_config"] = pipeline_config
    info["status"] = "waiting_stt"
    info["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_sessions()

    logger.info(
        "비교 세션 생성: %s -> %s (Demucs=%s, VAD=%s)",
        source_sid,
        new_sid,
        args.demucs_enabled,
        args.vad_enabled,
    )

    if args.full_pipeline:
        await run_full_pipeline(new_sid, audio_path)
    else:
        ko_srt_path = await run_stt_pipeline(new_sid, audio_path)
        _inject_srt_metadata(ko_srt_path, new_sid)
        info["status"] = "done"
        info["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_sessions()

    compare_dir = output_root / f"{source_sid}_to_{new_sid}"
    compare_dir.mkdir(parents=True, exist_ok=True)
    _write_report(compare_dir, source_sid, new_sid)

    print(json.dumps({
        "source_session_id": source_sid,
        "target_session_id": new_sid,
        "compare_dir": str(compare_dir),
        "audio_path": str(audio_path),
    }, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    _setup_logging()
    return asyncio.run(amain())


if __name__ == "__main__":
    raise SystemExit(main())
