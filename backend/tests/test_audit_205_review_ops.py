"""독립 검토 후속(wp-e) 회귀 테스트."""
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.services import local_video_placement as lvp
from app.services import maintenance

BACKEND = Path(__file__).resolve().parents[1]
_SRT = "1\n00:00:00,000 --> 00:00:01,000\n안녕\n\n"
_OLD = time.time() - 5 * 3600


def _age(path):
    os.utime(path, (_OLD, _OLD))


def test_restart_script_checks_screen_before_stopping_old_server():
    text = (BACKEND / "restart_server_daemon.sh").read_text(encoding="utf-8")
    check = text.index("command -v screen")
    assert check < text.index("# 1) 기존 screen 세션 종료")
    assert subprocess.run(["bash", "-n", str(BACKEND / "restart_server_daemon.sh")]).returncode == 0


def test_restart_script_treats_503_as_started():
    text = (BACKEND / "restart_server_daemon.sh").read_text(encoding="utf-8")
    assert "503" in text and "모델을 준비" in text


def _orphan_setup(tmp_path, with_corrupt):
    complete = tmp_path / "recordings" / "complete"
    complete.mkdir(parents=True)
    wav = complete / "oldsid.wav"
    wav.write_bytes(b"x")
    _age(wav)
    chunk = tmp_path / "recordings" / "chunks" / "oldsid"
    chunk.mkdir(parents=True)
    (chunk / "c0.wav").write_bytes(b"x")
    _age(chunk)
    sessions_file = tmp_path / "sessions.json"
    if with_corrupt:
        (tmp_path / "sessions.json.corrupt-20260101_000000_000000").write_text("{")
    return wav, chunk, sessions_file


def _run_cleanups(tmp_path, sessions_file):
    from app.routers import recording
    sessions = {"newsid": {"status": "recording"}}
    with patch.object(Settings, "data_dir", property(lambda _s: tmp_path)), \
         patch.object(recording, "_sessions_file", sessions_file), \
         patch("app.routers.recording.snapshot_sessions", return_value=sessions), \
         patch("app.services.background_job_state.list_jobs", return_value=[]):
        a = maintenance._delete_orphan_recordings(retention_hours=1)
        b = maintenance._delete_stale_chunk_directories(retention_hours=2)
    return a, b


def test_cleanup_skips_orphans_while_corrupt_sessions_file_exists(tmp_path):
    wav, chunk, sessions_file = _orphan_setup(tmp_path, True)
    assert _run_cleanups(tmp_path, sessions_file) == (0, 0)
    assert wav.exists() and chunk.exists()


def test_cleanup_still_removes_real_orphans_without_corrupt_file(tmp_path):
    wav, chunk, sessions_file = _orphan_setup(tmp_path, False)
    assert _run_cleanups(tmp_path, sessions_file) == (1, 1)
    assert not wav.exists() and not chunk.exists()


def _video(tmp_path):
    video = tmp_path / "m" / "ep1.mkv"
    video.parent.mkdir()
    video.write_bytes(b"v")
    src = tmp_path / "gen.srt"
    src.write_text(_SRT, encoding="utf-8")
    return video, src


def test_backup_uses_numbered_slot_when_bak_differs(tmp_path):
    video, src = _video(tmp_path)
    dst = video.parent / "ep1.srt"
    (video.parent / "ep1.srt.bak").write_text("첫 백업", encoding="utf-8")
    dst.write_text("두번째 사용자 파일", encoding="utf-8")
    lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert (video.parent / "ep1.srt.bak").read_text(encoding="utf-8") == "첫 백업"
    assert (video.parent / "ep1.srt.bak.1").read_text(encoding="utf-8") == "두번째 사용자 파일"
    # 같은 내용은 새로 만들지 않는다
    dst.write_text("두번째 사용자 파일", encoding="utf-8")
    lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert not (video.parent / "ep1.srt.bak.2").exists()
    # 다른 내용이면 다음 번호
    dst.write_text("세번째", encoding="utf-8")
    lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert (video.parent / "ep1.srt.bak.2").read_text(encoding="utf-8") == "세번째"
