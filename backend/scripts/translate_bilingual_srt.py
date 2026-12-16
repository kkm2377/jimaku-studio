#!/usr/bin/env python3
"""외부 한국어 SRT를 일본어 및 한·일 동시 자막으로 변환합니다."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.services.pipeline_runtime import pipeline_process_lock
from app.services.pipeline_stages.translation_stage import (
    create_translation_engine,
    create_translation_fallback_engine,
    validate_translation_artifacts,
)
from app.services.review.factory import create_review_engine, is_review_pipeline_enabled
from app.services.translation.base import translate_srt_file
from app.services.translation.bilingual import (
    create_bilingual_ass,
    create_bilingual_srt,
    normalize_srt,
)
from app.utils.files import atomic_write_text


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("translate_bilingual_srt")


def _write_status(path: Path | None, status: str, detail: str, **extra) -> None:
    if path is None:
        return
    payload = {
        "status": status,
        "detail": detail,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **extra,
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


async def run(args: argparse.Namespace) -> None:
    source_path = args.input.resolve()
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    status_path = args.status_path.resolve() if args.status_path else None

    ko_path = output_dir / f"{args.basename}.ko.srt"
    ja_path = output_dir / f"{args.basename}.ja.srt"
    dual_srt_path = output_dir / f"{args.basename}.ko-ja.srt"
    dual_ass_path = output_dir / f"{args.basename}.ko-ja.ass"

    _write_status(status_path, "waiting", "다른 자막 작업의 완료를 기다리는 중")
    async with pipeline_process_lock(f"external-{args.basename}"):
        _write_status(status_path, "running", "한국어 원본 정리 중")
        normalize_srt(source_path, ko_path)

        config = {
            "translation_engine": settings.translation_engine,
            "review_engine": settings.review_engine,
            "ollama_translation_model": settings.ollama_translation_model,
            "ollama_review_model": settings.ollama_review_model,
            "ollama_base_url": settings.ollama_base_url,
            "ollama_timeout_seconds": settings.ollama_timeout_seconds,
        }
        engine = create_translation_engine("ko", "ja", ko_path, config)
        fallback = create_translation_fallback_engine("ko", "ja", config)

        def on_progress(current: int, total: int) -> None:
            _write_status(
                status_path,
                "translating",
                f"일본어 번역 중 ({current}/{total})",
                progress_current=current,
                progress_total=total,
            )

        await translate_srt_file(
            engine,
            ko_path,
            ja_path,
            batch_size=args.batch_size,
            on_progress=on_progress,
            fallback_engine=fallback,
        )

        if args.review and is_review_pipeline_enabled(config):
            _write_status(status_path, "reviewing", "일본어 문맥 교정 중")
            review_engine = create_review_engine(config)

            def on_review(status: str, detail: str) -> None:
                _write_status(status_path, "reviewing", detail)

            await review_engine.review_srt_file(
                ko_srt_path=ko_path,
                ja_srt_path=ja_path,
                output_path=ja_path,
                context_hint=args.context_hint,
                batch_size=args.review_batch_size,
                on_status=on_review,
            )

        metrics = validate_translation_artifacts(
            ko_path,
            ja_path,
            target_lang="ja",
        )
        _write_status(status_path, "rendering", "한·일 동시 자막 생성 중")
        create_bilingual_srt(ko_path, ja_path, dual_srt_path)
        create_bilingual_ass(ko_path, ja_path, dual_ass_path)
        _write_status(
            status_path,
            "done",
            "한국어·일본어·동시 자막 생성 완료",
            metrics=metrics,
            outputs=[str(ko_path), str(ja_path), str(dual_srt_path), str(dual_ass_path)],
        )
        logger.info("동시 자막 생성 완료: %s", output_dir)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--basename", default="인터스텔라")
    parser.add_argument("--status-path", type=Path)
    parser.add_argument("--batch-size", type=int, default=24)
    parser.add_argument("--review-batch-size", type=int, default=30)
    parser.add_argument("--review", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--context-hint", default="")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as exc:
        _write_status(args.status_path, "error", str(exc))
        raise


if __name__ == "__main__":
    main()
