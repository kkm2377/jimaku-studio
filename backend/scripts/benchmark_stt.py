"""동일 한국어 음원에서 STT 결과를 비교하고 세션별 증거를 저장합니다."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import unicodedata
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psutil
import srt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

API_MODEL = "cohere-transcribe-2.0"
API_URL = "https://api.cohere.com/v2/audio/transcriptions"
WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def log_event(path, **fields):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": utc_now(), **fields}, ensure_ascii=False) + "\n")


def normalize(text):
    return re.sub(r"[^\w\s]|_", "", unicodedata.normalize("NFKC", text).casefold())


def edits(reference, hypothesis):
    """편집 거리와 삽입, 삭제, 치환 개수를 반환합니다."""
    previous = [(j, j, 0, 0) for j in range(len(hypothesis) + 1)]
    for i, left in enumerate(reference, 1):
        current = [(i, 0, i, 0)]
        for j, right in enumerate(hypothesis, 1):
            diagonal = previous[j - 1]
            if left == right:
                current.append(diagonal)
                continue
            cost, ins, delete, sub = diagonal
            replace = (cost + 1, ins, delete, sub + 1)
            cost, ins, delete, sub = current[j - 1]
            insert = (cost + 1, ins + 1, delete, sub)
            cost, ins, delete, sub = previous[j]
            remove = (cost + 1, ins, delete + 1, sub)
            current.append(min((replace, insert, remove), key=lambda row: row[0]))
        previous = current
    return previous[-1]


def validate_cues(cues, duration):
    timeline_problems = []
    last_end = 0.0
    for i, cue in enumerate(cues, 1):
        start, end = cue.start.total_seconds(), cue.end.total_seconds()
        if cue.index != i or not 0 <= start < end <= duration + .002 or not cue.content.strip():
            timeline_problems.append(i)
        if start < last_end:
            timeline_problems.append(i)
        last_end = max(last_end, end)
    return sorted(set(timeline_problems))


def score(cues, spans):
    by_span = [[] for _ in spans]
    outside = []
    for cue in cues:
        start, end = cue.start.total_seconds(), cue.end.total_seconds()
        overlaps = [max(0, min(end, span["end"]) - max(start, span["start"])) for span in spans]
        if overlaps and max(overlaps) > 0:
            by_span[overlaps.index(max(overlaps))].append(cue)
        else:
            outside.append(cue.content)
    rows = []
    for span, local_cues in zip(spans, by_span):
        hypothesis = " ".join(cue.content.replace("\n", " ") for cue in local_cues)
        reference = normalize(span["text"]).split()
        words = normalize(hypothesis).split()
        chars, predicted_chars = "".join(reference), "".join(words)
        ce, _, _, _ = edits(chars, predicted_chars)
        we, insert, delete, replace = edits(reference, words)
        rows.append({
            **span, "hypothesis": hypothesis, "chars": len(chars), "char_errors": ce,
            "words": len(reference), "word_errors": we, "insertions": insert, "deletions": delete,
            "substitutions": replace, "missing_span": not local_cues,
            "names_hit": sum("".join(normalize(name).split()) in predicted_chars for name in span.get("names", [])),
            "start_delta_sec": round(local_cues[0].start.total_seconds() - span["start"], 3) if local_cues else None,
            "end_delta_sec": round(local_cues[-1].end.total_seconds() - span["end"], 3) if local_cues else None,
        })
    return rows, outside


def transcript_scores(cues, spans):
    reference = normalize(" ".join(span["text"] for span in spans)).split()
    hypothesis = normalize(" ".join(cue.content for cue in cues)).split()
    chars = "".join(reference)
    return {
        "cer": edits(chars, "".join(hypothesis))[0] / len(chars) if chars else None,
        "wer": edits(reference, hypothesis)[0] / len(reference) if reference else None,
    }


class APIError(Exception):
    pass


def transcribe_api(audio, key, log):
    from app.services.stt.word_cues import _words_to_subtitles

    if audio.stat().st_size > 25_000_000:
        raise APIError("audio_over_25mb")
    fields = {
        "model": API_MODEL, "language": "ko", "transcript_mode": "verbatim",
        "response_format": "verbose_json", "timestamp_granularities[]": "word",
    }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(timeout=httpx.Timeout(45, connect=10), follow_redirects=False) as client:
        for attempt in range(1, 4):
            delay = 2 ** (attempt - 1)
            try:
                with audio.open("rb") as stream:
                    response = client.post(
                        API_URL, headers=headers, data=fields,
                        files={"file": (audio.name, stream, "audio/wav")},
                    )
            except httpx.TransportError as exc:
                issue = type(exc).__name__
                transient = True
            else:
                issue = f"HTTP_{response.status_code}"
                if response.is_success:
                    data = response.json()
                    words = data.get("words") or []
                    log_event(log, event="api_response", audio=audio.name, status=response.status_code,
                              attempt=attempt, language=data.get("language"),
                              reported_duration_sec=data.get("duration"), word_timestamps=len(words),
                              billed_usd=None)
                    if data.get("text", "").strip() and not words:
                        raise APIError("missing_word_timestamps")
                    cues = _words_to_subtitles([
                        {"text": word["word"], "start_offset": word["start"], "end_offset": word["end"]}
                        for word in words
                    ], language="ko")
                    return cues
                transient = response.status_code in (408, 429, 500, 502, 503, 504)
                retry_after = response.headers.get("Retry-After", "")
                if retry_after:
                    try:
                        delay = max(delay, int(retry_after))
                    except ValueError:
                        from email.utils import parsedate_to_datetime
                        try:
                            delay = max(delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                        except (TypeError, ValueError, OverflowError):
                            transient = False
            retry = bool(key and transient and attempt < 3 and delay <= 30)
            log_event(log, event="api_attempt", audio=audio.name, attempt=attempt, result=issue,
                      retry=retry, retry_delay_sec=delay if retry else None, billed_usd=None)
            if not retry:
                raise APIError(issue)
            time.sleep(delay)


async def run(args, output):
    from app.config import settings
    from app.services.stt.cohere_mlx import MODEL_REPO, MODEL_REVISION, CohereMLXEngine
    from app.services.stt.whisper_mlx import WhisperMLXEngine

    settings.ai_enabled = True
    settings.ai_model_downloads_enabled = False
    engines = {}
    if not args.api_only:
        engines.update(cohere=(MODEL_REPO, MODEL_REVISION), whisper=(WHISPER_MODEL, None))
    if args.api or args.api_only:
        engines["cohere_api"] = (API_MODEL, None)
    key = os.getenv("CO_API_KEY") or os.getenv("COHERE_API_KEY") or os.getenv("TRIAL_KEY")
    cases = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("음원 목록이 비어 있거나 JSON 배열이 아닙니다.")
    started = utc_now()
    comparison = []
    evidence = []
    validation = output / "subtitle_validation.log"
    api_probe_done = False
    for engine_name, (model, revision) in engines.items():
        log = output / f"{engine_name}_stt.log"
        local = engine_name != "cohere_api"
        if local:
            import mlx.core as mx
            engine = CohereMLXEngine("large-v3-turbo") if engine_name == "cohere" else WhisperMLXEngine("large-v3-turbo")
            class RescueLog(logging.Handler):
                fallback_count = 0
                whisper_peak_gib = 0.0

                def emit(self, record):
                    message = record.getMessage()
                    if record.name.endswith("cohere_mlx") and "Whisper" in message:
                        self.fallback_count += 1
                    if message.startswith("MLX 메모리 사용:"):
                        self.whisper_peak_gib = max(self.whisper_peak_gib, float(record.args[2]))
                    log_event(log, event="engine_diagnostic", message=message)

            handler = RescueLog()
            diagnostics = [logging.getLogger(f"app.services.stt.{module}") for module in ("cohere_mlx", "whisper_mlx")]
            for diag in diagnostics:
                diag.addHandler(handler)
                diag.setLevel(logging.INFO)
        repetitions = args.repeat if local else 1
        for repeat in range(1, repetitions + 1):
            for i, case in enumerate(cases, 1):
                audio = (args.manifest.parent / case["audio"]).resolve()
                with wave.open(str(audio)) as file:
                    duration = file.getnframes() / file.getframerate()
                if duration <= 0:
                    raise ValueError(f"비어 있는 WAV 파일: {audio.name}")
                with audio.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                row = dict(engine=engine_name, model=model, revision=revision, audio=audio.name,
                           audio_sha256=digest,
                           audio_duration_sec=duration, repeat=repeat, status="ok",
                           stt_api_billed_usd=0 if local else None)
                if not local and not key and (not args.probe_without_key or api_probe_done):
                    comparison.append({**row, "status": "missing_api_key"})
                    continue
                if local:
                    mx.reset_peak_memory()
                    handler.fallback_count = 0
                    handler.whisper_peak_gib = 0.0
                log_event(log, event="start", **row)
                clock, cpu = time.perf_counter(), time.process_time()
                try:
                    if local:
                        cues = await engine.transcribe(audio, language="ko")
                    else:
                        api_probe_done = True
                        cues = await asyncio.to_thread(transcribe_api, audio, key, log)
                except Exception as exc:
                    # 원격 오류 본문과 요청 헤더는 저장하지 않습니다.
                    row["status"] = str(exc) if isinstance(exc, APIError) else type(exc).__name__
                elapsed = time.perf_counter() - clock
                row.update(stt_elapsed_sec=round(elapsed, 5), rtf=round(elapsed/duration, 6),
                           process_cpu_seconds=round(time.process_time()-cpu, 5))
                if local:
                    peak = max(mx.get_peak_memory(), round(handler.whisper_peak_gib * 1024**3))
                    row.update(mlx_peak_bytes=peak, mlx_active_bytes=mx.get_active_memory(),
                               rss_after_bytes=psutil.Process().memory_info().rss,
                               whisper_fallback_events=handler.fallback_count)
                if row["status"] == "ok":
                    srt_path = output / f"{engine_name}-{repeat}-{i}.ko.srt"
                    srt_path.write_text(srt.compose(cues, reindex=False), encoding="utf-8")
                    problems = validate_cues(list(srt.parse(srt_path.read_text(encoding="utf-8"))), duration)
                    spans, outside = score(cues, case.get("spans", []))
                    row.update(cues=len(cues), invalid_cues=len(problems),
                               **transcript_scores(cues, case.get("spans", [])),
                               missing_spans=sum(x["missing_span"] for x in spans) if spans else None,
                               silence_cues=len(outside) if spans else None,
                               names_hit=sum(x["names_hit"] for x in spans) if spans else None,
                               names_expected=sum(len(x.get("names", [])) for x in spans) if spans else None)
                    log_event(validation, engine=engine_name, repeat=repeat, audio=audio.name,
                              srt=srt_path.name, invalid_cues=problems, silence_cue_text=outside)
                    evidence.append({"engine": engine_name, "repeat": repeat, "audio": audio.name, "spans": spans})
                comparison.append(row)
                log_event(log, event="finish", **row)
        if local:
            for diag in diagnostics:
                diag.removeHandler(handler)
            del engine
            mx.clear_cache()

    columns = list(dict.fromkeys(k for row in comparison for k in row))
    with (output / "stt_comparison.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(comparison)
    write_json(output / "span_scores.json", evidence)
    write_json(output / "session_summary.json", {
        "session_id": output.name, "started_at": started, "finished_at": utc_now(),
        "manifest": str(args.manifest.resolve()),
        "api_key_configured": bool(key) if "cohere_api" in engines else None,
        "disk_free_bytes": shutil.disk_usage(output).free, "runs": comparison,
    })
    report = [
        f"# STT 비교 {output.name}", "",
        "CER은 공백과 문장부호를 제거한 문자 기준이고, WER은 문장부호를 제거한 공백 단위입니다.",
        "정답 원문과 청구 금액을 확인할 수 없는 값은 빈칸으로 표시합니다.", "",
        "| 엔진 | 음원 | 반복 | 상태 | 초 | RTF | CER | WER | SRT 위반 | STT 청구 USD |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    report_keys = ("engine", "audio", "repeat", "status", "stt_elapsed_sec", "rtf",
                   "cer", "wer", "invalid_cues", "stt_api_billed_usd")
    for row in comparison:
        cells = []
        for key in report_keys:
            value = row.get(key)
            if value is not None and key in ("cer", "wer"):
                value = f"{value:.1%}"
            cells.append(str(value).replace("|", "\\|") if value is not None else "")
        report.append("| " + " | ".join(cells) + " |")
    (output / "quality_report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(output.resolve())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="audio 및 선택 spans(start, end, text) 목록 JSON")
    parser.add_argument("--output-root", type=Path, default=Path(__file__).resolve().parents[1] / "data/cohere_runs")
    parser.add_argument("--repeat", type=int, default=1)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--api", action="store_true", help="권한이 확보된 테스트 음원을 Cohere 서버에도 전송")
    mode.add_argument("--api-only", action="store_true", help="Cohere API만 시험")
    parser.add_argument("--probe-without-key", action="store_true", help="키 없이 API에 테스트 요청 1회")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    if args.probe_without_key and not (args.api or args.api_only):
        parser.error("--probe-without-key requires --api or --api-only")
    output = args.output_root / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:10]}"
    output.mkdir(parents=True, mode=0o700)
    asyncio.run(run(args, output))
