#!/usr/bin/env python3
"""원본 세션을 보존한 채 현재 파이프라인으로 재생성합니다."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.routers.recording import _run_pipeline_safe
from app.services.session_variants import clone_session_variant

logger = logging.getLogger("rerun_sessions_non_destructive")


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


@contextmanager
def _temporary_profile(profile: str):
    original = {
        "gdrive_enabled": settings.gdrive_enabled,
        "gdrive_folder_id": settings.gdrive_folder_id,
        "vad_subtitle_overlap_threshold": settings.vad_subtitle_overlap_threshold,
    }
    try:
        settings.gdrive_enabled = False
        settings.gdrive_folder_id = ""
        if profile == "coverage-first":
            settings.vad_subtitle_overlap_threshold = 0.18
        yield
    finally:
        for key, value in original.items():
            setattr(settings, key, value)


def _write_compare_manifest(output_dir: Path, source_sid: str, new_sid: str) -> dict:
    manifest = {
        "source_session_id": source_sid,
        "new_session_id": new_sid,
        "source_ko": str(settings.subtitles_ko_dir / f"{source_sid}.srt"),
        "source_ja": str(settings.subtitles_ja_dir / f"{source_sid}.srt"),
        "new_ko": str(settings.subtitles_ko_dir / f"{new_sid}.srt"),
        "new_ja": str(settings.subtitles_ja_dir / f"{new_sid}.srt"),
    }
    (output_dir / "compare_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


async def _compare_with_validation(output_dir: Path, label: str, manifest: dict) -> None:
    from full_subtitle_validation import compare_metrics, pair_metrics

    old_metrics = pair_metrics(f"{label} old", Path(manifest["source_ko"]), Path(manifest["source_ja"]))
    new_metrics = pair_metrics(f"{label} new", Path(manifest["new_ko"]), Path(manifest["new_ja"]))
    comp = compare_metrics(label, old_metrics, new_metrics)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "comparison": comp,
    }
    (output_dir / "validation_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines = [
        f"# Rerun Comparison: {label}",
        "",
        f"- source_session_id: `{manifest['source_session_id']}`",
        f"- new_session_id: `{manifest['new_session_id']}`",
        "",
        "| Metric | Old | New | Delta |",
        "|---|---:|---:|---:|",
        f"| KO count | {comp['old']['ko_count']} | {comp['new']['ko_count']} | {comp['delta']['ko_count']} |",
        f"| JA count | {comp['old']['ja_count']} | {comp['new']['ja_count']} | {comp['delta']['ja_count']} |",
        f"| timing mismatches | {comp['old']['timing_mismatch_count']} | {comp['new']['timing_mismatch_count']} | {comp['delta']['timing_mismatch_count']} |",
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

    (output_dir / "validation_report.md").write_text(
        "\n".join(lines).rstrip() + "\n",
        encoding="utf-8",
    )


async def _run_one(
    source_sid: str,
    output_root: Path,
    suffix_label: str,
    labels: list[str],
    profile: str,
) -> dict:
    new_sid, audio_path = clone_session_variant(
        source_sid,
        title_suffix=suffix_label,
        labels=labels,
        status="waiting_stt",
    )
    compare_dir = output_root / f"{source_sid}_to_{new_sid}"
    compare_dir.mkdir(parents=True, exist_ok=True)
    manifest = _write_compare_manifest(compare_dir, source_sid, new_sid)
    with _temporary_profile(profile):
        await _run_pipeline_safe(new_sid, audio_path)
    try:
        await _compare_with_validation(compare_dir, source_sid, manifest)
    except Exception as e:
        logger.warning(f"원본 세션 파일이 부족하여 품질 비교 검증 보고서 생성을 건너뜁니다: {e}")

    return {
        "source_session_id": source_sid,
        "new_session_id": new_sid,
        "compare_dir": str(compare_dir),
    }


async def amain() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-id", action="append", required=True)
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--title-suffix",
        default="[개선판] [커버리지 우선]",
    )
    parser.add_argument(
        "--label",
        action="append",
        default=["개선판", "커버리지 우선"],
    )
    parser.add_argument(
        "--profile",
        choices=["standard", "coverage-first"],
        default="coverage-first",
    )
    args = parser.parse_args()

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_root = args.output_root or (Path("data/subtitles_compare") / f"regen_validation_{ts}")
    output_root.mkdir(parents=True, exist_ok=True)

    results = []
    for source_sid in args.session_id:
        logger.info("=== rerun start: %s ===", source_sid)
        result = await _run_one(
            source_sid,
            output_root,
            args.title_suffix,
            args.label,
            args.profile,
        )
        logger.info("=== rerun done: %s -> %s ===", source_sid, result["new_session_id"])
        results.append(result)

    (output_root / "index.json").write_text(
        json.dumps({"results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(output_root)
    return 0


def main() -> int:
    _setup_logging()
    return asyncio.run(amain())


if __name__ == "__main__":
    raise SystemExit(main())
