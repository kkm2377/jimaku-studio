from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
from pathlib import Path

sys.path.append(str(Path.cwd()))

from app.routers.recording import _run_pipeline_safe


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def _load_sessions(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_sessions(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _promote_incomplete_wav(root: Path, session_id: str) -> Path:
    incomplete = root / "data/recordings/incomplete" / f"{session_id}.wav"
    complete = root / "data/recordings/complete" / f"{session_id}.wav"

    if complete.exists():
        return complete
    if incomplete.exists():
        shutil.move(str(incomplete), str(complete))
        return complete
    # 만약 원본 자막(ko/*.srt)이 이미 존재한다면 오디오 파일이 없어도 번역이 가능하므로 가상의 경로를 반환합니다.
    ko_srt = root / f"data/subtitles/ko/{session_id}.srt"
    if ko_srt.exists() and ko_srt.stat().st_size > 0:
        return complete
    raise FileNotFoundError(f"WAV not found for session: {session_id}")


def _mark_waiting_stt(root: Path, session_id: str) -> Path:
    sessions_path = root / "data/sessions.json"
    sessions = _load_sessions(sessions_path)
    info = sessions[session_id]
    info["status"] = "waiting_stt"
    info["filename"] = f"{session_id}.wav"
    info.pop("gdrive_files", None)
    _save_sessions(sessions_path, sessions)
    return sessions_path


async def _main(session_id: str) -> None:
    root = Path.cwd()
    audio_path = _promote_incomplete_wav(root, session_id)
    _mark_waiting_stt(root, session_id)
    print(f"READY:{session_id}:{audio_path}")
    await _run_pipeline_safe(session_id, audio_path)
    print(f"DONE:{session_id}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("session_id")
    args = parser.parse_args()
    asyncio.run(_main(args.session_id))
