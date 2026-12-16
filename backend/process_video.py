#!/usr/bin/env python3
"""
Jimaku 비디오 자막 생성 CLI 도구

사용법:
    python process_video.py [비디오 파일 경로] [옵션]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

# 백엔드 루트를 sys.path에 추가하여 app 모듈을 불러올 수 있도록 설정
BACKEND_ROOT = Path(__file__).resolve().parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("jimaku-cli")

try:
    from app.config import settings
    from app.services.audio import extract_audio_from_video
    from app.services.pipeline import run_full_pipeline, set_session_status
    from app.services.pipeline_runtime import clear_pipeline_activity, register_pipeline_activity
    from app.routers.recording import get_sessions, _save_sessions, _apply_catalog_fields, normalize_labels
except ImportError as e:
    logger.error("Jimaku 백엔드 모듈을 임포트하지 못했습니다. 가상환경이 활성화되어 있는지 확인해 주세요.")
    logger.error(f"오류 상세: {e}")
    sys.exit(1)


async def main_async():
    parser = argparse.ArgumentParser(description="Jimaku 비디오 자막 생성 CLI 도구")
    parser.add_argument("video_path", type=str, help="자막을 생성할 로컬 비디오 파일 경로")
    parser.add_argument("--title", type=str, default=None, help="자막 세션 제목 (생략 시 파일명 사용)")
    parser.add_argument("--hint", type=str, default="", help="STT에 사용할 이름 및 고유명사 힌트 (쉼표 구분)")
    parser.add_argument("--labels", type=str, default="", help="자막에 설정할 라벨 태그 (쉼표 구분)")
    parser.add_argument("--keep-audio", action="store_true", help="추출된 임시 오디오(WAV) 파일을 삭제하지 않고 유지")
    parser.add_argument("--src-lang", type=str, default="ko", help="원본 영상 언어 (기본값: ko)")
    parser.add_argument("--tgt-langs", type=str, default="ja", help="자막 번역 대상 언어 (쉼표 구분, 기본값: ja)")
    parser.add_argument("--dual-subtitle", action="store_true", help="동시 자막(듀얼 자막) 파일 생성 여부")
    parser.add_argument(
        "--output-ja",
        type=str,
        default=None,
        help="완성된 일본어 자막을 추가로 복사할 경로",
    )

    args = parser.parse_args()

    video_path = Path(args.video_path).resolve()
    if not video_path.exists():
        logger.error(f"비디오 파일을 찾을 수 없습니다: {video_path}")
        sys.exit(1)
    if not settings.generation_enabled:
        logger.error("이 장비는 AI 비활성 모드이므로 자막 생성 CLI를 실행하지 않습니다.")
        sys.exit(2)

    # 기본 디렉토리 보장
    settings.ensure_dirs()

    # 세션 ID 생성
    session_id = "video_cli_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    title = args.title or video_path.stem

    # 임시 및 최종 경로 설정
    # 서버 재시작 복구가 찾는 위치(complete)에 둡니다.
    audio_path = settings.recordings_complete_dir / f"{session_id}.wav"
    failed = False

    logger.info("=" * 60)
    logger.info("Jimaku 비디오 처리 시작")
    logger.info(f"  세션 ID: {session_id}")
    logger.info(f"  영상 파일: {video_path}")
    logger.info(f"  자막 제목: {title}")
    logger.info(f"  원본 언어: {args.src_lang}")
    logger.info(f"  대상 언어: {args.tgt_langs}")
    logger.info(f"  동시 자막: {'활성화' if args.dual_subtitle else '비활성화'}")
    logger.info("=" * 60)

    # 세션 등록
    sessions = get_sessions()
    label_list = [l.strip() for l in args.labels.split(",")] if args.labels else []

    sessions[session_id] = {
        "title": title,
        "filename": f"{session_id}.wav",
        "context_hint": args.hint,
        "labels": normalize_labels(label_list),
        "status": "processing",
        "detail": "CLI 모드로 시작됨, 오디오 추출 중...",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "gdrive_target_folder": settings.gdrive_folder_id,

        "pipeline_config": {
            "stt_engine": settings.stt_engine,
            "whisper_model_size": settings.whisper_model_size,
            "audio_chunk_minutes": settings.audio_chunk_minutes,
            "stt_max_workers": settings.stt_max_workers,
            "vad_enabled": settings.vad_enabled,
            "vad_threshold": settings.vad_threshold,
            "vad_subtitle_overlap_threshold": settings.vad_subtitle_overlap_threshold,
            "demucs_enabled": settings.demucs_enabled,
            "demucs_safe_mode": settings.demucs_safe_mode,
            "demucs_device": settings.demucs_device,
            "demucs_chunk_minutes": settings.demucs_chunk_minutes,
            "demucs_max_audio_minutes": settings.demucs_max_audio_minutes,
            "demucs_timeout_seconds": settings.demucs_timeout_seconds,
            "review_enabled": settings.review_enabled,
            "review_engine": settings.review_engine,
            "translation_engine": settings.translation_engine,
            "translation_batch_size": settings.translation_batch_size,
            "stt_rescue_initial_gap": settings.stt_rescue_initial_gap,
            "stt_rescue_gap_seconds": settings.stt_rescue_gap_seconds,
            "stt_rescue_window_seconds": settings.stt_rescue_window_seconds,
            "stt_intro_guard_enabled": settings.stt_intro_guard_enabled,
            "stt_intro_guard_seconds": settings.stt_intro_guard_seconds,
            "stt_intro_isolated_gap_seconds": settings.stt_intro_isolated_gap_seconds,
            "stt_gap_rescue_enabled": settings.stt_gap_rescue_enabled,
            "stt_gap_rescue_min_gap_seconds": settings.stt_gap_rescue_min_gap_seconds,
            "stt_gap_rescue_max_gap_seconds": settings.stt_gap_rescue_max_gap_seconds,
            "stt_gap_rescue_padding_seconds": settings.stt_gap_rescue_padding_seconds,
            "stt_gap_rescue_min_speech_seconds": settings.stt_gap_rescue_min_speech_seconds,
            "stt_gap_rescue_min_speech_ratio": settings.stt_gap_rescue_min_speech_ratio,
            "stt_gap_rescue_max_gaps": settings.stt_gap_rescue_max_gaps,
            "src_lang": args.src_lang,
            "tgt_langs": args.tgt_langs,
            "dual_subtitle": args.dual_subtitle,
        },
    }
    _apply_catalog_fields(sessions[session_id])
    _save_sessions()
    register_pipeline_activity(session_id, phase="running", source="video_cli")

    try:
        # 1. 음성 추출
        logger.info("1단계: 비디오 파일에서 오디오 스트림 추출 중...")
        await extract_audio_from_video(video_path, audio_path)

        # 2. 파이프라인 구동
        logger.info("2단계: STT 및 자막 생성 파이프라인 구동 중...")
        await run_full_pipeline(session_id, audio_path)

        # 결과 경로 확인
        src_lang = args.src_lang
        tgt_langs = [l.strip() for l in args.tgt_langs.split(",") if l.strip()]
        src_srt = settings.data_dir / "subtitles" / src_lang / f"{session_id}.srt"

        logger.info("=" * 60)
        logger.info("🎉 자막 생성이 완료되었습니다!")
        if src_srt.exists():
            logger.info(f"  - 원본 자막(STT - {src_lang.upper()}): {src_srt}")

        for tgt_lang in tgt_langs:
            if tgt_lang != src_lang:
                tgt_srt = settings.data_dir / "subtitles" / tgt_lang / f"{session_id}.srt"
                if tgt_srt.exists():
                    logger.info(f"  - 번역 자막({tgt_lang.upper()}): {tgt_srt}")
                    if tgt_lang == "ja" and args.output_ja:
                        output_ja = Path(args.output_ja).expanduser().resolve()
                        output_ja.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(tgt_srt, output_ja)
                        logger.info(f"  - 일본어 자막 추가 복사: {output_ja}")

        if args.dual_subtitle:
            dual_srt = settings.data_dir / "subtitles" / "dual" / f"{session_id}.srt"
            if dual_srt.exists():
                logger.info(f"  - 동시 자막(DUAL): {dual_srt}")
        logger.info("=" * 60)

    except Exception as e:
        logger.exception(f"❌ 자막 생성 도중 치명적인 오류가 발생했습니다: {e}")
        set_session_status(session_id, "error", str(e))
        failed = True
        sys.exit(1)
    finally:
        clear_pipeline_activity(session_id)
        # 임시 오디오 파일 정리
        # 실패했을 때는 다시 시도할 수 있게 오디오를 남깁니다.
        if not args.keep_audio and not failed and audio_path.exists():
            audio_path.unlink()
            logger.info("임시 오디오(WAV) 파일 삭제 완료.")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main_async())
