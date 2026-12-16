#!/usr/bin/env python3
"""비파괴 STT 단계 진단 도구.

원본 WAV를 건드리지 않고 현재 설정으로 STT 파이프라인의 각 단계 산출물을 저장한다.
주요 목적은 "어디서 자막이 사라지는가"를 회차 전체 기준으로 진단하는 것이다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import srt

from app.config import settings
from app.routers.recording import get_sessions
from app.services.audio import (
    cleanup_chunks,
    extract_audio_segment,
    get_audio_duration,
    separate_vocals,
    split_audio,
    split_audio_by_vad,
)
from app.services.pipeline import (
    _build_srt_meta_header,
    _create_stt_engine,
    _sanitize_context_hint_for_stt,
)
from app.services.stt.base import merge_chunk_subtitles
from app.services.stt.postprocess import filter_junk_subtitles

logger = logging.getLogger("diagnose_stt_pipeline")


@dataclass
class StageStats:
    name: str
    count: int
    coverage_seconds: float
    coverage_pct: float
    longest_gap: float
    gaps_ge_10: int
    gaps_ge_20: int
    alignment_ratio_15s: float
    alignment_ratio_30s: float


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _write_srt(path: Path, session_id: str, subtitles: list[srt.Subtitle]) -> None:
    body = srt.compose(subtitles)
    header = _build_srt_meta_header(session_id)
    path.write_text(header + "\n\n" + body, encoding="utf-8")


def _subtitle_key(sub: srt.Subtitle) -> tuple[int, int, str]:
    return (
        int(round(sub.start.total_seconds() * 1000)),
        int(round(sub.end.total_seconds() * 1000)),
        sub.content.strip(),
    )


def _removed_subtitles(before: list[srt.Subtitle], after: list[srt.Subtitle]) -> list[dict]:
    after_keys = {_subtitle_key(sub) for sub in after}
    removed = []
    for sub in before:
        if _subtitle_key(sub) in after_keys:
            continue
        removed.append(
            {
                "start": round(sub.start.total_seconds(), 3),
                "end": round(sub.end.total_seconds(), 3),
                "duration": round((sub.end - sub.start).total_seconds(), 3),
                "time_range": _fmt_time(sub.start.total_seconds()) + "~" + _fmt_time(sub.end.total_seconds()),
                "text": sub.content.strip(),
            }
        )
    removed.sort(key=lambda item: (-item["duration"], item["start"]))
    return removed


def _fmt_time(seconds: float) -> str:
    total = max(int(seconds), 0)
    hh = total // 3600
    mm = (total % 3600) // 60
    ss = total % 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _gap_summary(subtitles: list[srt.Subtitle]) -> tuple[float, int, int, list[dict]]:
    if not subtitles:
        return 0.0, 0, 0, []
    ordered = sorted(subtitles, key=lambda sub: (sub.start, sub.end))
    prev_end = ordered[0].end.total_seconds()
    longest_gap = 0.0
    gaps_ge_10 = 0
    gaps_ge_20 = 0
    gaps = []
    for prev_sub, curr_sub in zip(ordered, ordered[1:]):
        start = prev_sub.end.total_seconds()
        end = curr_sub.start.total_seconds()
        gap = max(end - start, 0.0)
        if gap > longest_gap:
            longest_gap = gap
        if gap >= 10:
            gaps_ge_10 += 1
        if gap >= 20:
            gaps_ge_20 += 1
        if gap >= 10:
            gaps.append(
                {
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "duration": round(gap, 3),
                    "time_range": _fmt_time(start) + "~" + _fmt_time(end),
                    "prev_text": prev_sub.content.strip(),
                    "next_text": curr_sub.content.strip(),
                }
            )
        prev_end = max(prev_end, curr_sub.end.total_seconds())
    gaps.sort(key=lambda item: (-item["duration"], item["start"]))
    return longest_gap, gaps_ge_10, gaps_ge_20, gaps[:20]


def _boundary_alignment(
    subtitles: list[srt.Subtitle],
    boundaries: list[float],
    min_gap_seconds: float = 10.0,
) -> tuple[float, float]:
    if not subtitles or not boundaries:
        return 0.0, 0.0
    ordered = sorted(subtitles, key=lambda sub: (sub.start, sub.end))
    aligned_15 = 0
    aligned_30 = 0
    gap_count = 0
    for prev_sub, curr_sub in zip(ordered, ordered[1:]):
        start = prev_sub.end.total_seconds()
        end = curr_sub.start.total_seconds()
        gap = max(end - start, 0.0)
        if gap < min_gap_seconds:
            continue
        gap_count += 1
        nearest = min(min(abs(boundary - start), abs(boundary - end)) for boundary in boundaries)
        if any(start <= boundary <= end for boundary in boundaries):
            nearest = 0.0
        if nearest <= 15:
            aligned_15 += 1
        if nearest <= 30:
            aligned_30 += 1
    if gap_count == 0:
        return 0.0, 0.0
    return aligned_15 / gap_count * 100.0, aligned_30 / gap_count * 100.0


def _stage_stats(
    name: str,
    subtitles: list[srt.Subtitle],
    total_duration: float,
    boundaries: list[float],
) -> tuple[StageStats, list[dict]]:
    coverage = sum(max((sub.end - sub.start).total_seconds(), 0.0) for sub in subtitles)
    longest_gap, gaps_ge_10, gaps_ge_20, top_gaps = _gap_summary(subtitles)
    aligned_15, aligned_30 = _boundary_alignment(subtitles, boundaries)
    return StageStats(
        name=name,
        count=len(subtitles),
        coverage_seconds=round(coverage, 3),
        coverage_pct=round((coverage / total_duration * 100.0), 2) if total_duration > 0 else 0.0,
        longest_gap=round(longest_gap, 3),
        gaps_ge_10=gaps_ge_10,
        gaps_ge_20=gaps_ge_20,
        alignment_ratio_15s=round(aligned_15, 2),
        alignment_ratio_30s=round(aligned_30, 2),
    ), top_gaps


async def _rescue_head_subtitles_non_destructive(
    engine,
    stt_audio_path: Path,
    subtitles: list[srt.Subtitle],
    context_hint: str,
    output_dir: Path,
) -> list[srt.Subtitle]:
    first_start = subtitles[0].start.total_seconds() if subtitles else float("inf")
    if subtitles and first_start <= settings.stt_rescue_gap_seconds:
        return subtitles

    rescue_seconds = settings.stt_rescue_window_seconds
    if subtitles:
        rescue_seconds = max(rescue_seconds, int(first_start + 15))
    rescue_seconds = min(rescue_seconds, 180)

    rescue_path = output_dir / f"{stt_audio_path.stem}_head_rescue.wav"
    try:
        await extract_audio_segment(
            audio_path=stt_audio_path,
            output_path=rescue_path,
            start_seconds=0,
            duration_seconds=rescue_seconds,
        )
        head_subs = await engine.transcribe(rescue_path, context_hint=context_hint)
        head_subs = filter_junk_subtitles(head_subs)
        cutoff = first_start - 0.2 if subtitles else rescue_seconds + 0.1
        head_subs = [s for s in head_subs if s.start.total_seconds() < cutoff]
        if not head_subs:
            return subtitles

        merged = head_subs + subtitles
        merged.sort(key=lambda s: (s.start.total_seconds(), s.end.total_seconds()))

        deduped: list[srt.Subtitle] = []
        for sub in merged:
            if deduped:
                prev = deduped[-1]
                dt = abs(sub.start.total_seconds() - prev.start.total_seconds())
                if dt < 0.35 and sub.content.strip() == prev.content.strip():
                    continue
            deduped.append(sub)

        return [
            srt.Subtitle(index=i, start=sub.start, end=sub.end, content=sub.content)
            for i, sub in enumerate(deduped, 1)
        ]
    finally:
        rescue_path.unlink(missing_ok=True)


def _link_or_copy(src: Path, dst: Path) -> Path:
    if dst.exists():
        return dst
    try:
        os.symlink(src.resolve(), dst)
    except Exception:
        dst.write_bytes(src.read_bytes())
    return dst


async def run_diagnostic(session_id: str, output_root: Path) -> Path:
    sessions = get_sessions()
    info = sessions.get(session_id)
    if not info:
        raise SystemExit(f"session not found: {session_id}")

    audio_path = settings.recordings_complete_dir / info.get("filename", f"{session_id}.wav")
    if not audio_path.exists():
        raise SystemExit(f"audio not found: {audio_path}")

    output_dir = output_root / session_id
    output_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "session_id": session_id,
        "title": info.get("title", ""),
        "audio_path": str(audio_path),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "settings": {
            "stt_engine": settings.stt_engine,
            "whisper_model_size": settings.whisper_model_size,
            "vad_enabled": settings.vad_enabled,
            "vad_threshold": settings.vad_threshold,
            "vad_min_speech_duration_ms": settings.vad_min_speech_duration_ms,
            "vad_min_silence_duration_ms": settings.vad_min_silence_duration_ms,
            "demucs_enabled": settings.demucs_enabled,
            "demucs_model": settings.demucs_model,
            "demucs_chunk_minutes": settings.demucs_chunk_minutes,
            "demucs_device": settings.demucs_device,
            "audio_chunk_minutes": settings.audio_chunk_minutes,
            "stt_rescue_initial_gap": settings.stt_rescue_initial_gap,
            "stt_rescue_gap_seconds": settings.stt_rescue_gap_seconds,
            "stt_rescue_window_seconds": settings.stt_rescue_window_seconds,
        },
    }

    work_audio = _link_or_copy(audio_path, output_dir / audio_path.name)
    engine = _create_stt_engine()
    raw_duration = await get_audio_duration(audio_path) or 0.0
    context_hint = info.get("context_hint", "")
    stt_context_hint = _sanitize_context_hint_for_stt(context_hint)

    stt_audio_path = work_audio
    demucs_used = False
    if settings.demucs_enabled:
        vocals_path = output_dir / f"{audio_path.stem}_vocals.wav"
        stt_audio_path = await separate_vocals(
            work_audio,
            output_path=vocals_path,
            model_name=settings.demucs_model,
            chunk_minutes=settings.demucs_chunk_minutes,
            device_preference=settings.demucs_device,
            timeout_seconds=settings.demucs_timeout_seconds,
        )
        demucs_used = True

    duration = await get_audio_duration(stt_audio_path) or raw_duration

    vad_segments = None
    if settings.vad_enabled:
        from app.services.stt.vad import get_speech_segments

        vad_segments = await asyncio.get_event_loop().run_in_executor(
            None,
            get_speech_segments,
            stt_audio_path,
            settings.vad_min_speech_duration_ms,
            settings.vad_min_silence_duration_ms,
            settings.vad_threshold,
        )
        (output_dir / "vad_segments.json").write_text(
            json.dumps(vad_segments, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    chunk_minutes = settings.audio_chunk_minutes
    boundaries = [0.0, duration]
    split_mode = "single"
    chunk_results = []

    if duration and duration < chunk_minutes * 60 * 1.5:
        subs = await engine.transcribe(stt_audio_path, context_hint=stt_context_hint)
        chunk_results.append((0, 0.0, subs))
    else:
        use_vad_split = False
        vad_chunk_info = None
        if vad_segments and duration:
            try:
                vad_chunk_info = await split_audio_by_vad(
                    stt_audio_path,
                    vad_segments,
                    duration,
                    target_chunk_minutes=chunk_minutes,
                )
                if vad_chunk_info:
                    use_vad_split = True
            except Exception as e:
                logger.warning("[%s] VAD split failed, fallback to fixed split: %s", session_id, e)

        if use_vad_split and vad_chunk_info:
            split_mode = "vad"
            boundaries = [offset for _, offset in vad_chunk_info] + [duration]
            for idx, (chunk_path, offset) in enumerate(vad_chunk_info):
                subs = await engine.transcribe(chunk_path, context_hint=stt_context_hint)
                chunk_results.append((idx, offset, subs))
            cleanup_chunks(vad_chunk_info[0][0].parent)
        else:
            split_mode = "fixed"
            chunk_paths = await split_audio(stt_audio_path, chunk_minutes=chunk_minutes)
            boundaries = [idx * chunk_minutes * 60 for idx in range(len(chunk_paths))] + [duration]
            for idx, chunk_path in enumerate(chunk_paths):
                offset = idx * chunk_minutes * 60
                subs = await engine.transcribe(chunk_path, context_hint=stt_context_hint)
                chunk_results.append((idx, offset, subs))
            if chunk_paths:
                cleanup_chunks(chunk_paths[0].parent)

    merged_raw = merge_chunk_subtitles(list(chunk_results), overlap_seconds=0 if split_mode == "vad" else 30.0)
    _write_srt(output_dir / "01_merged_raw.ko.srt", session_id, merged_raw)

    # 1차 자막에는 VAD 필터를 쓰지 않으므로(VAD 는 분할에만 쓴다) 이 단계는 없다.
    after_junk = filter_junk_subtitles(merged_raw)
    _write_srt(output_dir / "02_after_junk.ko.srt", session_id, after_junk)

    after_head_rescue = after_junk
    if settings.stt_rescue_initial_gap:
        after_head_rescue = await _rescue_head_subtitles_non_destructive(
            engine=engine,
            stt_audio_path=stt_audio_path,
            subtitles=after_junk,
            context_hint=stt_context_hint,
            output_dir=output_dir,
        )
    _write_srt(output_dir / "03_after_head_rescue.ko.srt", session_id, after_head_rescue)

    existing_ko_path = settings.subtitles_ko_dir / f"{session_id}.srt"
    existing_ko = []
    if existing_ko_path.exists():
        existing_ko = list(srt.parse(
            "\n".join(
                line for line in existing_ko_path.read_text(encoding="utf-8").splitlines()
                if not line.startswith(";; JIMAKU_META: ")
            ).lstrip("\n")
        ))

    stats = []
    top_gaps = {}
    for name, subtitles in [
        ("merged_raw", merged_raw),
        ("after_junk", after_junk),
        ("after_head_rescue", after_head_rescue),
        ("existing_ko", existing_ko),
    ]:
        if not subtitles:
            continue
        stat, gaps = _stage_stats(name, subtitles, duration, boundaries)
        stats.append(asdict(stat))
        top_gaps[name] = gaps

    report = {
        "manifest": manifest,
        "split_mode": split_mode,
        "demucs_used": demucs_used,
        "chunk_boundaries": [round(value, 3) for value in boundaries],
        "chunk_count": len(chunk_results),
        "stage_stats": stats,
        "top_gaps": top_gaps,
        "removed_by_junk": _removed_subtitles(merged_raw, after_junk)[:30],
        "added_by_head_rescue": _removed_subtitles(after_head_rescue, after_junk)[:30],
    }

    (output_dir / "diagnostic_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md_lines = [
        f"# STT Diagnostic: {session_id}",
        "",
        f"- title: {info.get('title', '')}",
        f"- audio: `{audio_path.name}`",
        f"- duration: {duration:.1f}s ({duration / 60:.1f}m)",
        f"- split_mode: `{split_mode}`",
        f"- chunk_count: {len(chunk_results)}",
        f"- demucs_used: `{demucs_used}`",
        f"- boundaries: {', '.join(_fmt_time(v) for v in boundaries)}",
        "",
        "| Stage | Count | Coverage% | Longest gap(s) | Gaps>=10 | Gaps>=20 | Align<=15s | Align<=30s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for stat in stats:
        md_lines.append(
            f"| {stat['name']} | {stat['count']} | {stat['coverage_pct']:.2f} | "
            f"{stat['longest_gap']:.1f} | {stat['gaps_ge_10']} | {stat['gaps_ge_20']} | "
            f"{stat['alignment_ratio_15s']:.2f}% | {stat['alignment_ratio_30s']:.2f}% |"
        )

    for section_name, items in [
        ("Removed By Junk", report["removed_by_junk"]),
        ("Added By Head Rescue", report["added_by_head_rescue"]),
    ]:
        md_lines.extend(["", f"## {section_name}"])
        if not items:
            md_lines.append("- none")
            continue
        for item in items[:10]:
            text = item["text"].replace("\n", " ")
            md_lines.append(
                f"- {item['time_range']} ({item['duration']:.1f}s): {text[:120]}"
            )

    for stage_name in ["merged_raw", "after_junk", "after_head_rescue", "existing_ko"]:
        items = top_gaps.get(stage_name)
        if not items:
            continue
        md_lines.extend(["", f"## Top Gaps: {stage_name}"])
        for item in items[:10]:
            md_lines.append(
                f"- {item['time_range']} ({item['duration']:.1f}s)"
            )

    (output_dir / "diagnostic_report.md").write_text(
        "\n".join(md_lines).rstrip() + "\n",
        encoding="utf-8",
    )

    manifest["output_dir"] = str(output_dir)
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return output_dir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="비파괴 STT 진단")
    parser.add_argument("--session-id", action="append", required=True)
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="기본: data/subtitles_compare/stt_diagnostics_<timestamp>",
    )
    return parser.parse_args()


async def amain() -> int:
    args = parse_args()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_root = args.output_root or (Path("data/subtitles_compare") / f"stt_diagnostics_{ts}")
    output_root.mkdir(parents=True, exist_ok=True)

    results = []
    for session_id in args.session_id:
        logger.info("=== STT diagnostic start: %s ===", session_id)
        output_dir = await run_diagnostic(session_id, output_root)
        logger.info("=== STT diagnostic done: %s -> %s ===", session_id, output_dir)
        results.append({"session_id": session_id, "output_dir": str(output_dir)})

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
