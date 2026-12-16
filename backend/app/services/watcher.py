"""수동으로 투입된 한국어 SRT를 정상 후처리 파이프라인에 연결합니다."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from pathlib import Path
from typing import Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from ..config import settings

logger = logging.getLogger(__name__)


class SubtitleWatcher(FileSystemEventHandler):
    """subtitles/ko/ 폴더 감시 → 보정·번역·JA 교정·품질검사 트리거

    주의: pipeline.py에서 STT 후 자동으로 번역을 실행하므로,
    이 워처는 수동으로 ko/ 폴더에 자막을 넣었을 때만 동작.
    기존 JA 파일이 있어도 KO보다 오래되었으면 정상 파이프라인이 재생성합니다.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._processing: set[str] = set()
        self._processing_lock = threading.Lock()

    def _is_pipeline_owned_session(self, session_id: str) -> bool:
        """
        활성 파이프라인이나 공식 자막 번역이 관리하는 세션은 건너뜁니다.

        ko/ 폴더 watcher는 수동 자막 투입용 보조 장치이므로,
        정규 파이프라인 세션과 중복 실행되면 타이밍이 꼬일 수 있습니다.
        """
        try:
            from ..routers.recording import snapshot_sessions

            info = snapshot_sessions().get(session_id)
        except Exception:
            info = None

        if not info:
            return False

        # 공식 자막 번역의 KO 파일은 원문 또는 번역 결과입니다.
        # 수동 입력으로 재처리하면 번역 방향과 완성본이 바뀔 수 있습니다.
        if info.get("source_kind") in {"netflix_subtitles", "tving_subtitles", "prime_subtitles"}:
            return True
        status = info.get("status", "")
        return status not in {"error", "incomplete"}

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return

        path = Path(event.src_path)

        if path.suffix.lower() != ".srt":
            return

        session_id = path.stem
        if self._is_pipeline_owned_session(session_id):
            logger.info(
                "파이프라인 관리 세션의 KO SRT 생성 감지: %s → watcher 번역 건너뜀",
                path.name,
            )
            return

        with self._processing_lock:
            if path.name in self._processing:
                return
            self._processing.add(path.name)
        logger.info(f"새 한국어 자막 감지: {path.name}")

        asyncio.run_coroutine_threadsafe(
            self._run_translation(session_id, path),
            self._loop,
        )

    async def _run_translation(self, session_id: str, ko_srt_path: Path):
        try:
            await asyncio.sleep(1)
            # 파일 기록 직후 세션 등록이 끝나는 경우도 다시 확인합니다.
            if self._is_pipeline_owned_session(session_id):
                return
            ja_srt_path = settings.subtitles_ja_dir / f"{session_id}.srt"
            try:
                if (
                    ja_srt_path.exists()
                    and ja_srt_path.stat().st_size > 0
                    and ko_srt_path.exists()
                    and ja_srt_path.stat().st_mtime >= ko_srt_path.stat().st_mtime - 2.0
                ):
                    logger.info(
                        "이미 완성된 일본어 자막이 함께 존재함: %s → watcher 번역 건너뜀",
                        ko_srt_path.name,
                    )
                    return
            except OSError:
                pass
            from .pipeline import run_full_pipeline

            # KO SRT가 이미 존재하므로 STT는 자동으로 건너뛰고 정상 파이프라인의
            # KO 보정 → 번역 → JA 교정 → 품질 검사 → 메타데이터/동기화를 공유합니다.
            virtual_audio_path = settings.recordings_complete_dir / f"{session_id}.wav"
            await run_full_pipeline(session_id, virtual_audio_path)
        except Exception as e:
            logger.exception(f"수동 자막 후처리 실패: {session_id} - {e}")
        finally:
            with self._processing_lock:
                self._processing.discard(ko_srt_path.name)


class FolderWatcherService:
    """폴더 감시 서비스 관리"""

    def __init__(self):
        self._observer: Optional[Observer] = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """감시 시작"""
        if not settings.generation_enabled:
            logger.info("AI 비활성 모드: 자막 생성 폴더 감시를 시작하지 않습니다.")
            return
        settings.ensure_dirs()

        # macOS 27에서 FSEvents의 watch 등록이 무기한 대기해 API 시작을 막는
        # 사례가 있습니다. 작은 수동 SRT 폴더는 폴링으로 안정적으로 감시합니다.
        self._observer = PollingObserver() if sys.platform == "darwin" else Observer()

        # WAV 감시기는 두지 않습니다. recording.py 의 finalize_recording() 이
        # 파이프라인을 직접 호출하고, 중복 트리거는 mlx-whisper 동시 실행으로
        # Metal GPU 충돌을 일으킵니다.

        # subtitles/ko/ 감시 (수동 자막 투입 시 자동 번역용)
        self._observer.schedule(
            SubtitleWatcher(loop),
            str(settings.subtitles_ko_dir),
            recursive=False,
        )

        self._observer.daemon = True
        self._observer.start()
        logger.info(
            f"폴더 감시 시작: "
            f"subtitles/ko={settings.subtitles_ko_dir}"
        )

    def stop(self) -> None:
        """감시 중지"""
        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=5)
            logger.info("폴더 감시 중지")


# 싱글턴 인스턴스
watcher_service = FolderWatcherService()
