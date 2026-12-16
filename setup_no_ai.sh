#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
VENV_DIR="$BACKEND_DIR/.venv-cloud"
REQUIREMENTS="$BACKEND_DIR/requirements-core.txt"
# uv 가 쓸 파이썬 버전입니다. (실행 파일 경로가 아니라 버전입니다.)
PYTHON_VERSION="${JIMAKU_PYTHON_VERSION:-3.11}"

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PYTHON_VERSION" "$VENV_DIR"
  elif command -v python3 >/dev/null 2>&1; then
    echo "uv 가 없어 python3 -m venv 로 환경을 만듭니다."
    if ! python3 -m venv "$VENV_DIR"; then
      echo "python3 -m venv 가 실패했습니다. Python 3.10 이상(venv 포함)이 필요합니다." >&2
      exit 1
    fi
  else
    echo "Python 을 찾을 수 없습니다. python3(3.10 이상) 또는 uv 를 먼저 설치하세요." >&2
    echo "예: brew install python@3.11  또는  brew install uv" >&2
    exit 1
  fi
fi

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VENV_DIR/bin/python" -r "$REQUIREMENTS"
else
  "$VENV_DIR/bin/python" -m pip install -r "$REQUIREMENTS"
fi

if [[ ! -f "$BACKEND_DIR/.env" ]]; then
  cp "$BACKEND_DIR/.env.example" "$BACKEND_DIR/.env"
fi
echo "클라우드 모드 설치가 완료되었습니다."
echo "실행: ./start_jimaku.sh"
