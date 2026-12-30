#!/usr/bin/env bash
set -euo pipefail
BACKEND_DIR="$(cd "$(dirname "$0")" && pwd)/backend"
PYTHON_VERSION="${JIMAKU_PYTHON_VERSION:-3.11}"
MODE=""
WITH_PREPROCESS=0
for arg in "$@"; do
  case "$arg" in
    local|api)
      if [[ -n "$MODE" ]]; then
        echo "Usage: ./setup_jimaku.sh [local|api] [--with-preprocess]" >&2
        exit 2
      fi
      MODE="$arg"
      ;;
    --with-preprocess) WITH_PREPROCESS=1 ;;
    *)
      echo "Usage: ./setup_jimaku.sh [local|api] [--with-preprocess]" >&2
      exit 2
      ;;
  esac
done
MODE="${MODE:-local}"
if [[ "$WITH_PREPROCESS" -eq 1 && "$MODE" != "local" ]]; then
  echo "--with-preprocess is only supported with local mode." >&2
  exit 2
fi
case "$MODE" in
  local) VENV_DIR="$BACKEND_DIR/venv"; REQUIREMENTS=requirements-ai.txt; TEMPLATE=.env.ai.example;;
  api) VENV_DIR="$BACKEND_DIR/.venv-cloud"; REQUIREMENTS=requirements-core.txt; TEMPLATE=.env.example;;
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
  if [[ "$WITH_PREPROCESS" -eq 1 ]]; then
    uv pip install --python "$VENV_DIR/bin/python" -r "$BACKEND_DIR/requirements-preprocess.txt"
  fi
else
  "$VENV_DIR/bin/python" -m pip install -r "$BACKEND_DIR/$REQUIREMENTS"
  if [[ "$WITH_PREPROCESS" -eq 1 ]]; then
    "$VENV_DIR/bin/python" -m pip install -r "$BACKEND_DIR/requirements-preprocess.txt"
  fi
fi
# Keep existing credentials and preferences. Never overwrite an existing .env.
if [[ ! -e "$BACKEND_DIR/.env" && ! -L "$BACKEND_DIR/.env" ]]; then
  (umask 077; set -C; cat "$BACKEND_DIR/$TEMPLATE" > "$BACKEND_DIR/.env")
else
  printf '%s\n' "Kept your existing backend/.env. Check JIMAKU_MODE before starting."
fi
printf '%s\n' "Selected installation: $MODE" "Start: ./start_jimaku.sh" "Studio: http://127.0.0.1:8000/video"
