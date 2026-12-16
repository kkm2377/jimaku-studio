#!/usr/bin/env bash
set -euo pipefail
BACKEND_DIR="$(cd "$(dirname "$0")" && pwd)/backend"
PYTHON_VERSION="${JIMAKU_PYTHON_VERSION:-3.11}"
MODE="${1:-local}"
case "$MODE" in
  local) VENV_DIR="$BACKEND_DIR/venv"; REQUIREMENTS=requirements-ai.txt; TEMPLATE=.env.ai.example;;
  api) VENV_DIR="$BACKEND_DIR/.venv-cloud"; REQUIREMENTS=requirements-core.txt; TEMPLATE=.env.example;;
  *) echo "Usage: ./setup_jimaku.sh [local|api]" >&2; exit 2;;
esac
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PYTHON_VERSION" "$VENV_DIR"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -m venv "$VENV_DIR"
  else
    echo "Install Python 3.11 or uv and try again." >&2
    exit 1
  fi
fi
if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VENV_DIR/bin/python" -r "$BACKEND_DIR/$REQUIREMENTS"
else
  "$VENV_DIR/bin/python" -m pip install -r "$BACKEND_DIR/$REQUIREMENTS"
fi
# Keep existing credentials and preferences. Never overwrite an existing .env.
if [[ ! -e "$BACKEND_DIR/.env" && ! -L "$BACKEND_DIR/.env" ]]; then
  (umask 077; set -C; cat "$BACKEND_DIR/$TEMPLATE" > "$BACKEND_DIR/.env")
else
  printf '%s\n' "Kept your existing backend/.env. Check JIMAKU_MODE before starting."
fi
printf '%s\n' "Selected installation: $MODE" "Start: ./start_jimaku.sh" "Studio: http://127.0.0.1:8000/video"
