"""Public v3 launchers use loopback and explicit profiles without sourcing secrets."""
import os
from pathlib import Path
from shutil import copy2
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"


@pytest.fixture
def tree(tmp_path):
    b = tmp_path / "backend"
    b.mkdir()
    for name in ("env_reader.sh", "runtime_profile.sh"):
        copy2(BACKEND / name, b / name)
    for mode in ("venv", ".venv-cloud"):
        py = b / mode / "bin/python"
        py.parent.mkdir(parents=True)
        py.write_text('#!/bin/sh\nprintf "%s\n" "$0" "$@"\n')
        py.chmod(0o700)
    copy2(ROOT / "start_jimaku.sh", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "values,venv,host",
    [
        ("", "venv", "127.0.0.1"),
        ("JIMAKU_MODE=api\nSTT_ENGINE=none\n", ".venv-cloud", "127.0.0.1"),
        ("JIMAKU_MODE=api\nSTT_ENGINE=auto\n", "venv", "127.0.0.1"),
        ("JIMAKU_MODE=api\nSTT_ENGINE=mlx\n", "venv", "127.0.0.1"),
        ("JIMAKU_MODE=local\nHOST='0.0.0.0' # explicit\n", "venv", "0.0.0.0"),
    ],
)
def test_launch_profiles(tree, values, venv, host):
    backend = tree / "backend"
    (backend / ".env").write_text(values + "OPENAI_API_KEY=$(exit 91); never-run\n")
    result = subprocess.run(
        ["bash", str(tree / "start_jimaku.sh")],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=True,
    )
    exe, *args = result.stdout.splitlines()
    assert Path(exe) == backend / venv / "bin/python"
    assert args == ["-m", "uvicorn", "app.main:app", "--no-proxy-headers", "--host", host, "--port", "8000"]


@pytest.mark.parametrize("values", ["PORT=0\n", "PORT=65536\n", "JIMAKU_MODE=wrong\n", "HOST=bad/path\n"])
def test_launcher_rejects_invalid_values(tree, values):
    (tree / "backend" / ".env").write_text(values)
    result = subprocess.run(
        ["bash", str(tree / "start_jimaku.sh")],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Invalid" in result.stderr


def test_both_templates_default_to_loopback_and_scripts_parse():
    for name in (".env.example", ".env.ai.example"):
        assert "\nHOST=127.0.0.1\n" in (BACKEND / name).read_text()
    for name in ("setup_jimaku.sh", "setup_no_ai.sh", "start_jimaku.sh", "backend/runtime_profile.sh"):
        subprocess.run(["bash", "-n", str(ROOT / name)], check=True)


def test_setup_api_keeps_existing_env_and_quickstart_uses_core(tree):
    backend = tree / "backend"
    copy2(ROOT / "setup_jimaku.sh", tree)
    copy2(ROOT / "setup_no_ai.sh", tree)
    (backend / ".env.example").write_text("JIMAKU_MODE=api\nHOST=127.0.0.1\n")
    tools = tree / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    uv.chmod(0o700)
    envp = {"PATH": f"{tools}:{os.environ['PATH']}"}
    cmd = ["bash", str(tree / "setup_no_ai.sh")]
    first = subprocess.run(cmd, env=envp, capture_output=True, text=True, check=True)
    assert "requirements-core.txt" in first.stdout
    local = backend / ".env"
    assert local.read_text().startswith("JIMAKU_MODE=api")
    assert local.stat().st_mode & 0o077 == 0
    local.write_text("JIMAKU_MODE=local\n")
    subprocess.run(cmd, env=envp, check=True, capture_output=True)
    assert local.read_text() == "JIMAKU_MODE=local\n"


def test_setup_local_optional_preprocess_and_windows_scripts(tree):
    backend = tree / "backend"
    copy2(ROOT / "setup_jimaku.sh", tree)
    (backend / ".env.ai.example").write_text("JIMAKU_MODE=local\nSTT_ENGINE=auto\nHOST=127.0.0.1\n")
    tools = tree / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    uv.chmod(0o700)
    envp = {"PATH": f"{tools}:{os.environ['PATH']}"}
    base = subprocess.run(["bash", str(tree / "setup_jimaku.sh"), "local"], env=envp, capture_output=True, text=True, check=True)
    assert "requirements-ai.txt" in base.stdout
    assert "requirements-preprocess.txt" not in base.stdout
    extra = subprocess.run(["bash", str(tree / "setup_jimaku.sh"), "local", "--with-preprocess"], env=envp, capture_output=True, text=True, check=True)
    assert "requirements-preprocess.txt" in extra.stdout
    bad = subprocess.run(["bash", str(tree / "setup_jimaku.sh"), "api", "--with-preprocess"], env=envp, capture_output=True, text=True)
    assert bad.returncode == 2

    # Ensure split preprocess requirements and Windows PowerShell launchers exist with safe defaults.
    preprocess = (BACKEND / "requirements-preprocess.txt").read_text(encoding="utf-8")
    ai_req = (BACKEND / "requirements-ai.txt").read_text(encoding="utf-8")
    assert "demucs" in preprocess and "torch" in preprocess
    assert "demucs" not in ai_req and "torch" not in ai_req
    setup_ps1 = (ROOT / "setup_jimaku.ps1").read_text(encoding="utf-8")
    start_ps1 = (ROOT / "start_jimaku.ps1").read_text(encoding="utf-8")
    assert "WithPreprocess" in setup_ps1 and "requirements-preprocess.txt" in setup_ps1
    assert "Read-JimakuEnvFile" in start_ps1 and "Invoke-Expression" not in start_ps1
    assert "STT_ENGINE" in start_ps1 and "NoBrowser" in start_ps1
    assert "STT_ENGINE=auto" in (BACKEND / ".env.ai.example").read_text(encoding="utf-8")
    assert "OLLAMA_TRANSLATION_MODEL=gemma4:12b" in (BACKEND / ".env.ai.example").read_text(encoding="utf-8")
