"""One isolated directory per job. Never edit a source file or promote unchecked output."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory


from ..config import settings
from ..utils.files import atomic_write_text
from . import audio, engines
from .glossary import strip_glossary_targets
from .pipeline_stages.stt_stage import _assess_ko_subtitle_quality, _should_retry_stt_quality
from .pipeline_stages.translation_stage import (
    SubtitleQualityError, is_translation_stale, validate_translation_artifacts,
)
from .stt.base import merge_chunk_subtitles
from .stt.postprocess import collapse_stt_repeat_artifacts, filter_junk_subtitles
from .translation.base import translate_srt_file
from .translation.bilingual import (
    compose_clean_srt, create_bilingual_srt, parse_external_srt, read_srt,
)


def _sanitize_context_hint_for_stt(preset):
    return strip_glossary_targets(preset)[:240]


def _checkpoint_path(path: Path, stage: str) -> Path:
    return path.with_name(f".{path.name}.{stage}")


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _set_checkpoint(path: Path, stage: str):
    atomic_write_text(_checkpoint_path(path, stage), _digest(path))


def _has_checkpoint(path: Path, stage: str) -> bool:
    marker = _checkpoint_path(path, stage)
    return (marker.is_file() and path.is_file() and path.stat().st_size > 0
            and marker.read_text().strip() == _digest(path))


def tracks(directory, job):
    src, tgt = job["source_lang"], job["target_lang"]
    return {src: directory / f"source.{src}.srt", tgt: directory / f"target.{tgt}.srt",
            "dual": directory / "dual.srt"}


async def _recognize(media, directory, job, progress):
    # Large intermediates are disposable. The caller owns only the private upload copy.
    with TemporaryDirectory(dir=directory, prefix=".audio-") as tmp:
        wav = await audio.extract_audio_from_video(media, Path(tmp) / "input.wav")
        if job["demucs"]:
            progress(2, 14, "Demucs 보컬 분리")
            wav = await audio.separate_vocals(wav, model_name="htdemucs")
        duration = await audio.get_audio_duration(wav)
        if not duration or duration <= 0:
            raise ValueError("오디오 길이를 확인할 수 없습니다.")
        parts = None
        if job["vad"]:
            from .stt.vad import get_speech_segments
            progress(2, 18, "Silero 음성 감지")
            segments = await asyncio.to_thread(get_speech_segments, wav)
            if not segments:
                raise ValueError("음성이 감지되지 않았습니다.")
            parts = await audio.split_audio_by_vad(wav, segments, duration)
        overlap = 0
        if not parts:
            if duration > 600 and settings.stt_engine != "google_cloud_speech":
                parts = [(path, index * 600) for index, path in enumerate(await audio.split_audio(wav))]
                overlap = 30
            else:
                parts = [(wav, 0)]
        engine = engines.speech()
        results = []
        for index, (path, offset) in enumerate(parts):
            progress(2, 20 + int(19 * index / len(parts)), f"음성 인식 {index + 1}/{len(parts)}")
            cues = await engine.transcribe(
                path, context_hint=_sanitize_context_hint_for_stt(job["preset"]), language=job["source_lang"]
            )
            results.append((index, offset, cues))
        cues = merge_chunk_subtitles(results, overlap_seconds=overlap)
        cues = filter_junk_subtitles(cues, remove_hallucinations=True)
        cues, _ = collapse_stt_repeat_artifacts(cues)
        if job["source_lang"] == "ko" and _should_retry_stt_quality(_assess_ko_subtitle_quality(cues)):
            progress(2, 39, "인식 품질 점검 권장 · 음성이 드문 구간 또는 반복 확인")
        return cues


def _check_cues(cues):
    if not cues or any(c.end <= c.start or c.start.total_seconds() < 0 or not c.content.strip() for c in cues):
        raise SubtitleQualityError("빈 자막 또는 유효하지 않은 시간 구간이 있습니다.")


async def _prepare_source(directory, src_path, job, progress):
    is_media = job["kind"] == "media"
    original = directory / job["upload"]
    if not _has_checkpoint(src_path, "corrected"):
        if is_media:
            raw = directory / ".transcript.srt"
            if not _has_checkpoint(raw, "transcribed"):
                cues = await _recognize(original, directory, job, progress)
                _check_cues(cues)
                atomic_write_text(raw, compose_clean_srt(cues))
                _set_checkpoint(raw, "transcribed")
            if job["review"]:
                progress(2, 40, "한국어 인식문 교정")
                async with aclosing(engines.reviewer()) as reviewer:
                    await reviewer.correct_ko_srt(raw, src_path, context_hint=_sanitize_context_hint_for_stt(job["preset"]))
                before, after = read_srt(raw), read_srt(src_path)
                if ([(s.index, s.start, s.end) for s in before] != [(s.index, s.start, s.end) for s in after]):
                    raise SubtitleQualityError("한국어 교정 중 자막 개수나 시간이 달라졌습니다.")
                _check_cues(after)
            else:
                atomic_write_text(src_path, raw.read_text(encoding="utf-8"))
        else:
            cues = parse_external_srt(original.read_bytes())
            _check_cues(cues)
            atomic_write_text(src_path, compose_clean_srt(cues))
        _set_checkpoint(src_path, "corrected")


async def run_job(directory: Path, job: dict, progress):
    src, tgt = job["source_lang"], job["target_lang"]
    outputs = tracks(directory, job)
    source, target = outputs[src], outputs[tgt]
    progress(2, 10, "오디오 준비" if job["kind"] == "media" else "SRT 읽기")
    await _prepare_source(directory, source, job, progress)
    progress(3, 42, "번역 준비")
    draft = directory / f".draft.{tgt}.srt"

    if (not _has_checkpoint(draft, "translated") or is_translation_stale(source, draft, _has_checkpoint)):
        async with aclosing(engines.translation(src, tgt, job["preset"])) as translator:
            await translate_srt_file(
                translator, source, draft,
                batch_size=settings.translation_batch_size, target_language=tgt,
                on_progress=lambda n, total: progress(3, 42 + 34 * n // total, f"번역 {n}/{total}"),
            )
        _set_checkpoint(draft, "translated")
        _checkpoint_path(target, "reviewed").unlink(missing_ok=True)
        _checkpoint_path(target, "complete").unlink(missing_ok=True)

    progress(4, 78, "번역 교정 및 검증" if job["review"] else "개수 및 타임라인 검증")
    if not _has_checkpoint(target, "complete"):
        if job["review"]:
            if not _has_checkpoint(target, "reviewed"):
                async with aclosing(engines.reviewer()) as reviewer:
                    await reviewer.review_srt_file(source, draft, target, context_hint=job["preset"])
                _set_checkpoint(target, "reviewed")
        else:
            atomic_write_text(target, draft.read_text(encoding="utf-8"))
        try:
            validate_translation_artifacts(source, target, target_lang=tgt)
        except SubtitleQualityError:
            # No output link until a corrected generation passes. A manual retry must be
            # able to regenerate a bad draft instead of replaying a known failure.
            _checkpoint_path(target, "reviewed").unlink(missing_ok=True)
            _checkpoint_path(draft, "translated").unlink(missing_ok=True)
            raise
        if job["review"]:
            _set_checkpoint(target, "reviewed")
        _set_checkpoint(target, "complete")

    progress(5, 96, "이중언어 SRT 저장")
    create_bilingual_srt(source, target, outputs["dual"])
    _set_checkpoint(outputs["dual"], "complete")
    return outputs
