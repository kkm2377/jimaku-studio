#!/usr/bin/env python3
"""짧은 샘플 구간만 현재 파이프라인으로 재생성해 old/new를 비교합니다."""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import srt

from app.config import settings
from app.routers.recording import _apply_catalog_fields, _run_pipeline_safe, _save_sessions, get_sessions
from app.services.audio import extract_audio_segment
from full_subtitle_validation import compare_metrics, pair_metrics, strip_meta


logger = logging.getLogger("sample_regen_compare")


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _parse_sample(raw: str) -> tuple[str, float, float, str]:
    parts = raw.split(":", 3)
    if len(parts) != 4:
        raise ValueError(f"invalid sample format: {raw}")
    sid, start_s, end_s, label = parts
    start = float(start_s)
    end = float(end_s)
    if end <= start:
        raise ValueError(f"sample end must be greater than start: {raw}")
    return sid, start, end, label


def _new_session_id() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]


def _clone_sample_session(source_sid: str, label: str, start: float, end: float, audio_path: Path) -> str:
    sessions = get_sessions()
    source = copy.deepcopy(sessions[source_sid])
    new_sid = audio_path.stem
    now = datetime.now(timezone.utc).isoformat()

    source["title"] = f"{source.get('title', source_sid)} [SAMPLE REGEN {label}]"
    source["status"] = "waiting_stt"
    source["filename"] = audio_path.name
    source["created_at"] = now
    source["updated_at"] = now
    source["chunk_count"] = 0
    source["duration_seconds"] = round(end - start, 3)
    source["gdrive_target_folder"] = ""
    source["source_session_id"] = source_sid
    source["sample_start_seconds"] = start
    source["sample_end_seconds"] = end
    source["labels"] = list(dict.fromkeys([*(source.get("labels") or []), "sample_regen"]))
    source.pop("gdrive_files", None)

    _apply_catalog_fields(source)
    sessions[new_sid] = source
    _save_sessions()
    return new_sid


def _clip_srt(source_path: Path, output_path: Path, start: float, end: float) -> Path:
    source_subs = list(srt.parse(strip_meta(source_path.read_text(encoding="utf-8"))))
    clipped: list[srt.Subtitle] = []

    for sub in source_subs:
        sub_start = sub.start.total_seconds()
        sub_end = sub.end.total_seconds()
        if sub_end <= start or sub_start >= end:
            continue

        new_start = max(sub_start, start) - start
        new_end = min(sub_end, end) - start
        if new_end <= new_start:
            continue

        clipped.append(
            srt.Subtitle(
                index=len(clipped) + 1,
                start=timedelta(seconds=new_start),
                end=timedelta(seconds=new_end),
                content=sub.content,
            )
        )

    output_path.write_text(srt.compose(clipped), encoding="utf-8")
    return output_path


def _write_markdown(report_path: Path, label: str, source_sid: str, new_sid: str, comp: dict) -> None:
    lines = [
        f"# Sample Regen Comparison: {label}",
        "",
        f"- source_session_id: `{source_sid}`",
        f"- new_session_id: `{new_sid}`",
        "",
        "| Metric | Old | New | Delta |",
        "|---|---:|---:|---:|",
        f"| KO count | {comp['old']['ko_count']} | {comp['new']['ko_count']} | {comp['delta']['ko_count']} |",
        f"| JA count | {comp['old']['ja_count']} | {comp['new']['ja_count']} | {comp['delta']['ja_count']} |",
        f"| suspicious JA lines | {comp['old']['suspicious_count']} | {comp['new']['suspicious_count']} | {comp['delta']['suspicious_count']} |",
        f"| JA identical to KO | {comp['old']['identical_to_ko_count']} | {comp['new']['identical_to_ko_count']} | {comp['delta']['identical_to_ko_count']} |",
        f"| JA Hangul lines | {comp['old']['hangul_in_ja_count']} | {comp['new']['hangul_in_ja_count']} | {comp['delta']['hangul_in_ja_count']} |",
        "",
        "## Top Bucket Deltas",
    ]

    if comp["top_bucket_deltas"]:
        for item in comp["top_bucket_deltas"][:10]:
            lines.append(
                f"- {item['bucket']}: old={item['old']}, new={item['new']}, delta={item['delta']}"
            )
    else:
        lines.append("- none")

    report_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


async def _run_sample(source_sid: str, start: float, end: float, label: str, output_root: Path) -> dict:
    source_audio = settings.recordings_complete_dir / f"{source_sid}.wav"
    if not source_audio.exists():
        raise FileNotFoundError(f"source audio not found: {source_audio}")

    new_sid = _new_session_id()
    sample_dir = output_root / f"{label}_{source_sid}_to_{new_sid}"
    sample_dir.mkdir(parents=True, exist_ok=True)

    sample_audio = settings.recordings_complete_dir / f"{new_sid}.wav"
    await extract_audio_segment(source_audio, sample_audio, start_seconds=start, duration_seconds=end - start)
    _clone_sample_session(source_sid, label, start, end, sample_audio)

    old_ko = _clip_srt(settings.subtitles_ko_dir / f"{source_sid}.srt", sample_dir / "old.ko.srt", start, end)
    old_ja = _clip_srt(settings.subtitles_ja_dir / f"{source_sid}.srt", sample_dir / "old.ja.srt", start, end)

    await _run_pipeline_safe(new_sid, sample_audio)

    new_ko = settings.subtitles_ko_dir / f"{new_sid}.srt"
    new_ja = settings.subtitles_ja_dir / f"{new_sid}.srt"
    old_metrics = pair_metrics(f"{label} old", old_ko, old_ja)
    new_metrics = pair_metrics(f"{label} new", new_ko, new_ja)
    comp = compare_metrics(label, old_metrics, new_metrics)

    report = {
        "sample_label": label,
        "source_session_id": source_sid,
        "new_session_id": new_sid,
        "start_seconds": start,
        "end_seconds": end,
        "comparison": comp,
    }
    (sample_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_markdown(sample_dir / "report.md", label, source_sid, new_sid, comp)

    return {
        "label": label,
        "source_session_id": source_sid,
        "new_session_id": new_sid,
        "sample_dir": str(sample_dir),
        "comparison": comp,
    }


async def amain() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", action="append", required=True, help="session_id:start:end:label")
    parser.add_argument("--output-root", type=Path, default=None)
    args = parser.parse_args()

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_root = args.output_root or (Path("data/subtitles_compare") / f"sample_regen_{ts}")
    output_root.mkdir(parents=True, exist_ok=True)

    settings.gdrive_enabled = False
    settings.gdrive_folder_id = ""

    results = []
    for raw in args.sample:
        source_sid, start, end, label = _parse_sample(raw)
        logger.info("=== sample start: %s (%s %.1f~%.1f) ===", source_sid, label, start, end)
        result = await _run_sample(source_sid, start, end, label, output_root)
        logger.info("=== sample done: %s -> %s ===", source_sid, result["new_session_id"])
        results.append(result)

    (output_root / "index.json").write_text(json.dumps({"results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output_root)
    return 0


def main() -> int:
    _setup_logging()
    return asyncio.run(amain())


if __name__ == "__main__":
    raise SystemExit(main())
