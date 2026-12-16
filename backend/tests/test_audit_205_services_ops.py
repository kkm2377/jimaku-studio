"""감사 2.0.5 services-ops 회귀 테스트."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"


# ---------------------------------------------------------------- 셸 스크립트

def _make_fake_backend(tmp_path, env_text=None, venvs=()):
    root = tmp_path / "proj"
    backend = root / "backend"
    backend.mkdir(parents=True)
    for name in ("runtime_profile.sh", "env_reader.sh"):
        shutil.copy(BACKEND / name, backend / name)
    if env_text is not None:
        (backend / ".env").write_bytes(env_text.encode())
    for venv in venvs:
        py = backend / venv / "bin" / "python"
        py.parent.mkdir(parents=True)
        py.write_text("#!/bin/sh\n")
        py.chmod(0o755)
    return backend


def _source_profile(backend, extra=""):
    script = (
        f'source "{backend}/runtime_profile.sh" "{backend}" || echo "RC=$?"\n'
        'echo "PY=$PYTHON_BIN"\necho "CLOUD=$CLOUD_ONLY"\necho "AI=$AI_ENABLED"\n'
        + extra
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLOUD_ONLY", "AI_ENABLED", "AI_MODEL_DOWNLOADS_ENABLED", "PORT", "HOST")}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def _values(out):
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def test_shell_scripts_parse_with_bash_n():
    for rel in ("start_jimaku.sh", "setup_no_ai.sh", "backend/runtime_profile.sh",
                "backend/env_reader.sh", "backend/restart_server_daemon.sh",
                "backend/run_server_supervised.sh", "backend/run_ollama_supervised.sh",
                "backend/install_launch_agent.sh", "backend/start_at_login.command"):
        r = subprocess.run(["bash", "-n", str(REPO_ROOT / rel)], capture_output=True, text=True)
        assert r.returncode == 0, (rel, r.stderr)


@pytest.mark.parametrize("line", [
    "CLOUD_ONLY=True", "CLOUD_ONLY=\"true\"", "CLOUD_ONLY=true # 주석", "export CLOUD_ONLY=1",
    "  CLOUD_ONLY = yes  ", "CLOUD_ONLY='TRUE'",
])
def test_env_cloud_only_variants_read_as_cloud(tmp_path, line):
    backend = _make_fake_backend(tmp_path, line + "\r\n", venvs=(".venv-cloud", "venv"))
    r = _source_profile(backend)
    vals = _values(r.stdout)
    assert vals["CLOUD"] == "true", r.stdout + r.stderr
    assert vals["PY"].endswith(".venv-cloud/bin/python")


def test_env_cloud_only_false_variants_use_venv(tmp_path):
    backend = _make_fake_backend(tmp_path, "CLOUD_ONLY=False\r\nAI_ENABLED=TRUE # x\r\n", venvs=("venv",))
    vals = _values(_source_profile(backend).stdout)
    assert vals["CLOUD"] == "false"
    assert vals["AI"] == "true"
    assert vals["PY"].endswith("/venv/bin/python")


def test_read_env_handles_quotes_comments_and_last_wins(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b'PORT="8001"\r\nHOST=\'127.0.0.1\' # lan\nexport NAME=a b  # c\nURL=http://x/#frag\nPORT=9000\n')
    script = (
        f'source "{BACKEND}/env_reader.sh"\n'
        f'echo "PORT=$(jimaku_read_env {env} PORT)"\n'
        f'echo "HOST=$(jimaku_read_env {env} HOST)"\n'
        f'echo "NAME=$(jimaku_read_env {env} NAME)"\n'
        f'echo "URL=$(jimaku_read_env {env} URL)"\n'
        f'echo "NONE=[$(jimaku_read_env {env} NOPE)]"\n'
    )
    vals = _values(subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout)
    assert vals["PORT"] == "9000"
    assert vals["HOST"] == "127.0.0.1"
    assert vals["NAME"] == "a b"
    assert vals["URL"] == "http://x/#frag"
    assert vals["NONE"] == "[]"


def test_missing_env_file_proceeds_with_defaults(tmp_path):
    backend = _make_fake_backend(tmp_path, None, venvs=(".venv-cloud",))
    r = _source_profile(backend)
    vals = _values(r.stdout)
    assert "RC=" not in r.stdout
    assert vals["CLOUD"] == "true"
    assert "backend/.env" in r.stderr


def test_cloud_only_falls_back_to_legacy_venv_with_notice(tmp_path):
    backend = _make_fake_backend(tmp_path, "CLOUD_ONLY=true\n", venvs=("venv",))
    r = _source_profile(backend)
    vals = _values(r.stdout)
    assert "RC=" not in r.stdout
    assert vals["PY"].endswith("/venv/bin/python")
    assert "backend/venv" in r.stderr


def test_missing_environment_gives_korean_guidance(tmp_path):
    backend = _make_fake_backend(tmp_path, "CLOUD_ONLY=true\n", venvs=())
    r = _source_profile(backend)
    assert "RC=1" in r.stdout
    assert "setup_no_ai.sh" in r.stderr


def _tool_path(tmp_path, tools, extra=None):
    """필요한 도구만 담은 PATH 를 만든다. uv 나 python3 가 없는 상황을 흉내 낸다."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for tool in tools:
        found = shutil.which(tool)
        assert found, tool
        (bindir / tool).symlink_to(found)
    for name, text in (extra or {}).items():
        f = bindir / name
        f.write_text(text)
        f.chmod(0o755)
    return str(bindir)


def _setup_tree(tmp_path):
    root = tmp_path / "proj"
    (root / "backend").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "setup_no_ai.sh", root / "setup_no_ai.sh")
    (root / "backend" / "requirements-core.txt").write_text("")
    (root / "backend" / ".env.example").write_text("CLOUD_ONLY=true\n")
    return root


def test_setup_without_uv_and_python_prints_guidance(tmp_path):
    root = _setup_tree(tmp_path)
    path = _tool_path(tmp_path, ["dirname", "cp", "mkdir"])
    r = subprocess.run([shutil.which("bash"), str(root / "setup_no_ai.sh")], capture_output=True,
                       text=True, env={"PATH": path})
    assert r.returncode != 0
    assert "python3" in r.stderr and "uv" in r.stderr


def test_setup_without_uv_uses_python_venv_and_pip(tmp_path):
    root = _setup_tree(tmp_path)
    log = tmp_path / "calls.log"
    fake_python3 = (
        "#!/bin/bash\n"
        f'echo "python3 $*" >> "{log}"\n'
        'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
        '  mkdir -p "$3/bin"\n'
        f'  printf \'#!/bin/bash\\necho "venvpy $*" >> "{log}"\\n\' > "$3/bin/python"\n'
        '  chmod +x "$3/bin/python"\nfi\n'
    )
    path = _tool_path(tmp_path, ["dirname", "cp", "mkdir", "bash", "chmod"], {"python3": fake_python3})
    r = subprocess.run([shutil.which("bash"), str(root / "setup_no_ai.sh")], capture_output=True,
                       text=True, env={"PATH": path})
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert "python3 -m venv" in calls
    assert "venvpy -m pip install -r" in calls
    assert (root / "backend" / ".env").exists()


def test_restart_script_checks_ollama_before_stopping_old_server():
    text = (BACKEND / "restart_server_daemon.sh").read_text()
    first_stop = text.index("# 1) 기존 screen 세션 종료")
    assert text.index("\ncheck_ollama_binary\n") < first_stop
    assert "HOST='$HOST'" in text
    assert "jimaku_read_env" in text and "awk -F=" not in text


# ---------------------------------------------------------------- cloud_storage
import json
import threading
import time
from unittest.mock import patch

from app.config import settings
from app.services import cloud_storage


def test_drive_list_failure_skips_sync_instead_of_reuploading_everything(tmp_path):
    sessions = {"s1": {"status": "done", "gdrive_target_folder": "root"}}
    ko_dir = tmp_path / "subtitles" / "ko"
    ja_dir = tmp_path / "subtitles" / "ja"
    ko_dir.mkdir(parents=True)
    ja_dir.mkdir(parents=True)
    (ko_dir / "s1.srt").write_text("x")
    (ja_dir / "s1.srt").write_text("x")
    with patch.object(settings, "gdrive_enabled", True), \
         patch.object(settings, "gdrive_folder_id", "root"), \
         patch.object(type(settings), "data_dir", tmp_path), \
         patch("app.routers.recording.snapshot_sessions", return_value=sessions), \
         patch.object(cloud_storage, "_ensure_folder_structure", return_value={"ko": "k", "ja": "j"}), \
         patch.object(cloud_storage, "_drive_api_call", side_effect=RuntimeError("offline")), \
         patch.object(cloud_storage, "upload_subtitles") as upload, \
         patch.object(cloud_storage, "upload_metadata") as meta:
        cloud_storage.sync_missing_subtitles()
    upload.assert_not_called()
    meta.assert_not_called()


def test_list_drive_files_propagates_failure():
    with patch.object(cloud_storage, "_drive_api_call", side_effect=RuntimeError("offline")):
        with pytest.raises(RuntimeError):
            cloud_storage._list_drive_files("folder")


def test_concurrent_metadata_uploads_do_not_lose_entries():
    sessions = {
        "a": {"status": "done", "title": "A"},
        "b": {"status": "done", "title": "B"},
    }
    remote = {"doc": {}}

    def fetch(folder_id):
        snapshot = json.loads(json.dumps(remote["doc"]))
        time.sleep(0.15)  # 읽은 뒤 쓰기 전 틈을 벌린다
        return snapshot

    def upload(name, parent, content, mime):
        remote["doc"] = json.loads(content)
        return "meta-id"

    with patch.object(settings, "gdrive_enabled", True), \
         patch("app.routers.recording.snapshot_sessions",
               side_effect=lambda: {"a": dict(sessions["a"]), "b": dict(sessions["b"])}), \
         patch.object(cloud_storage, "_fetch_existing_metadata", side_effect=fetch), \
         patch.object(cloud_storage, "_upload_or_update_file", side_effect=upload), \
         patch.object(cloud_storage, "_get_download_url", return_value="u"):
        threads = [
            threading.Thread(target=cloud_storage.upload_metadata, args=("f",),
                             kwargs={"include_session_id": sid, "only_session_id": sid})
            for sid in ("a", "b")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert "a" in remote["doc"] and "b" in remote["doc"]


# ---------------------------------------------------------------- 영상 옆 자막 배치
from app.services import local_video_placement as lvp

_SRT = "1\n00:00:00,000 --> 00:00:01,000\n안녕\n\n"


def _video_and_srt(tmp_path, content=_SRT):
    video = tmp_path / "movies" / "ep1.mkv"
    video.parent.mkdir()
    video.write_bytes(b"v")
    src = tmp_path / "gen" / "ko.srt"
    src.parent.mkdir()
    src.write_text(content, encoding="utf-8")
    return video, src


def test_placement_backs_up_users_existing_srt_once(tmp_path):
    video, src = _video_and_srt(tmp_path)
    mine = video.parent / "ep1.srt"
    mine.write_text("사용자가 교정한 자막", encoding="utf-8")
    lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert mine.read_text(encoding="utf-8") == _SRT
    bak = video.parent / "ep1.srt.bak"
    assert bak.read_text(encoding="utf-8") == "사용자가 교정한 자막"
    # 두 번째 배치는 첫 백업을 덮어쓰지 않는다
    src.write_text(_SRT.replace("안녕", "다시"), encoding="utf-8")
    lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert bak.read_text(encoding="utf-8") == "사용자가 교정한 자막"
    assert "다시" in mine.read_text(encoding="utf-8")


def test_placement_overwrites_jimaku_files_without_backup(tmp_path):
    video, src = _video_and_srt(tmp_path)
    old = video.parent / "ep1.ko.srt"
    old.write_text(';; JIMAKU_META: {"a": 1}\n\n' + _SRT, encoding="utf-8")
    prior = video.parent / "ep1.srt"
    prior.write_text("지마쿠가 예전에 둔 파일", encoding="utf-8")
    lvp.place_subtitles_alongside_video(
        video, {"ko": src}, primary_lang="ko", previously_placed={"default": str(prior)}
    )
    assert not (video.parent / "ep1.ko.srt.bak").exists()
    assert not (video.parent / "ep1.srt.bak").exists()
    assert old.read_text(encoding="utf-8") == _SRT


def test_placement_makes_files_world_readable(tmp_path):
    video, src = _video_and_srt(tmp_path)
    src.chmod(0o600)
    placed = lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    for path in placed.values():
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o644


def test_placement_skips_symlink_destination(tmp_path):
    video, src = _video_and_srt(tmp_path)
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep")
    (video.parent / "ep1.srt").symlink_to(target)
    placed = lvp.place_subtitles_alongside_video(video, {"ko": src}, primary_lang="ko")
    assert target.read_text() == "keep"
    assert "default" not in placed


def test_locate_truncated_scan_is_not_a_confirmed_match(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a_dir").mkdir()
    for i in range(10):
        (root / "a_dir" / f"x{i}.txt").write_text("")
    (root / "ep.mkv").write_bytes(b"1")
    result = lvp.locate_local_video("ep.mkv", search_roots=[root], max_entries=2)
    assert result["found"] is False
    assert result["truncated"] is True
    full = lvp.locate_local_video("ep.mkv", search_roots=[root])
    assert full["found"] is True and full["truncated"] is False


def test_variant_clone_drops_source_video_and_placement_fields(tmp_path):
    from app.config import Settings
    from app.services import session_variants

    complete = tmp_path / "recordings" / "complete"
    complete.mkdir(parents=True)
    (complete / "orig.wav").write_bytes(b"w")
    sessions = {"orig": {
        "title": "t", "labels": [], "source_video_path": "/Users/x/ep.mkv",
        "placed_directory": "/Users/x", "placed_subtitles": {"default": "/Users/x/ep.srt"},
        "placement_error": None,
    }}
    with patch.object(Settings, "data_dir", property(lambda _s: tmp_path)), \
         patch.object(session_variants, "get_sessions", return_value=sessions), \
         patch.object(session_variants, "_save_sessions"), \
         patch.object(session_variants, "_apply_catalog_fields"):
        new_sid, _ = session_variants.clone_session_variant("orig")
    clone = sessions[new_sid]
    for key in ("source_video_path", "placed_directory", "placed_subtitles", "placement_error"):
        assert key not in clone
    assert sessions["orig"]["source_video_path"] == "/Users/x/ep.mkv"


# ---------------------------------------------------------------- maintenance
from app.config import Settings
from app.services import maintenance

_OLD = time.time() - 60 * 86400


def _age(path, when=_OLD):
    os.utime(path, (when, when))


def test_real_chunk_storage_is_cleaned_but_live_sessions_are_kept(tmp_path):
    chunks = tmp_path / "recordings" / "chunks"
    layout = {"orphan": None, "done1": "done", "rec": "recording", "fin": "finalizing",
              "work": "stt_processing", "inc": "incomplete", "job": "waiting_stt"}
    for sid in layout:
        d = chunks / sid
        d.mkdir(parents=True)
        (d / "c0.wav").write_bytes(b"x")
        _age(d)
    sessions = {sid: {"status": st} for sid, st in layout.items() if st}
    with patch.object(Settings, "data_dir", property(lambda _s: tmp_path)), \
         patch("app.routers.recording.snapshot_sessions", return_value=sessions), \
         patch("app.services.background_job_state.list_jobs", return_value=[{"session_id": "job"}]):
        deleted = maintenance._delete_stale_chunk_directories(retention_hours=2)
    assert deleted == 2
    assert not (chunks / "orphan").exists() and not (chunks / "done1").exists()
    for sid in ("rec", "fin", "work", "inc", "job"):
        assert (chunks / sid).exists(), sid


def test_retention_does_not_delete_files_of_active_sessions(tmp_path):
    complete = tmp_path / "recordings" / "complete"
    complete.mkdir(parents=True)
    files = {n: complete / n for n in ("busy.wav", "busy_vocals.wav", "job1.wav", "old.wav", "old_vocals.wav")}
    for f in files.values():
        f.write_bytes(b"x")
        _age(f)
    sessions = {"busy": {"status": "stt_processing"}, "job1": {"status": "error"}, "old": {"status": "done"}}
    with patch.object(Settings, "data_dir", property(lambda _s: tmp_path)), \
         patch("app.routers.recording.snapshot_sessions", return_value=sessions), \
         patch("app.services.background_job_state.list_jobs", return_value=[{"session_id": "job1"}]):
        deleted = maintenance._delete_files_older_than(complete, 30)
    assert deleted == 2
    assert files["busy.wav"].exists() and files["busy_vocals.wav"].exists() and files["job1.wav"].exists()
    assert not files["old.wav"].exists() and not files["old_vocals.wav"].exists()


# ---------------------------------------------------------------- 기타
def _req_names(filename):
    names = set()
    for line in (BACKEND / filename).read_text().splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-"):
            names.add(line.split(";")[0].split(">=")[0].split("[")[0].strip().lower())
    return names


def test_requirements_match_direct_imports():
    core = _req_names("requirements-core.txt")
    assert "pydub" not in core
    assert {"google-auth", "requests"} <= core
    ai_lines = (BACKEND / "requirements-ai.txt").read_text()
    assert "-r requirements-core.txt" in ai_lines
    assert {"pyyaml", "huggingface_hub", "soundfile"} <= _req_names("requirements-ai.txt")


def test_bonjour_advertises_the_configured_port():
    from app.services import discovery
    with patch.object(settings, "port", 9123):
        assert discovery._advertised_port() == 9123
    assert "通" not in Path(discovery.__file__).read_text(encoding="utf-8")


def test_process_video_gate_uses_generation_enabled():
    text = (BACKEND / "process_video.py").read_text(encoding="utf-8")
    assert "settings.ai_enabled" not in text
    assert "settings.generation_enabled" in text
