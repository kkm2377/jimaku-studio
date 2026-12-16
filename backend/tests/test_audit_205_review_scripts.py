"""process_video.py 후속 검토 항목 (K-1, K-2)."""

from __future__ import annotations

import ast
import os
import time
from pathlib import Path


from app.config import settings
from app.services import maintenance

SOURCE = Path(__file__).resolve().parents[1] / "process_video.py"


def test_자리표시자_없는_f_문자열이_없다():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    bad = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr) and not any(isinstance(v, ast.FormattedValue) for v in node.values)
    ]
    assert not bad, f"자리표시자 없는 f-string: 줄 {bad}"


def test_cli_세션은_오디오_파일명을_sessions에_등록한다():
    """고아 녹음 정리는 sessions 의 filename 으로 보호합니다. CLI 가 이를 빠뜨리면 안 됩니다."""
    text = SOURCE.read_text(encoding="utf-8")
    assert 'audio_path = settings.recordings_complete_dir / f"{session_id}.wav"' in text
    assert '"filename": f"{session_id}.wav"' in text
    # 등록 직후 디스크에 저장해야 별도 프로세스인 서버의 정리 작업이 본다.
    assert text.index("_save_sessions()") < text.index("await extract_audio_from_video")


def test_등록된_cli_오디오는_오래돼도_고아로_지워지지_않는다(tmp_path, monkeypatch):
    complete = tmp_path / "complete"
    complete.mkdir()
    monkeypatch.setattr(type(settings), "recordings_complete_dir", property(lambda self: complete))
    kept = complete / "video_cli_20260101_000000_abc123.wav"
    orphan = complete / "video_cli_other.wav"
    for item in (kept, orphan):
        item.write_bytes(b"x")
        old = time.time() - 7200
        os.utime(item, (old, old))
    sessions = {"video_cli_20260101_000000_abc123": {"filename": kept.name, "status": "error"}}
    monkeypatch.setattr("app.routers.recording.snapshot_sessions", lambda: sessions)

    assert maintenance._delete_orphan_recordings(retention_hours=1) == 1
    assert kept.exists()
    assert not orphan.exists()
