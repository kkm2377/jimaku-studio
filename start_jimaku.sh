#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"

source "$BACKEND_DIR/runtime_profile.sh" "$BACKEND_DIR"

if [[ "$AI_ENABLED" == "true" ]]; then
  if [[ -z "${OLLAMA_BIN:-}" ]]; then
    OLLAMA_BIN="$(command -v ollama 2>/dev/null || true)"
  fi
  if [[ -z "${OLLAMA_BIN:-}" && -x "/Applications/Ollama.app/Contents/Resources/ollama" ]]; then
    OLLAMA_BIN="/Applications/Ollama.app/Contents/Resources/ollama"
  fi
else
  echo "로컬 AI 없이 지마쿠 서버를 시작합니다."
fi

export AI_ENABLED AI_MODEL_DOWNLOADS_ENABLED OLLAMA_BIN

if ! command -v screen >/dev/null 2>&1; then
  if [[ "$AI_ENABLED" == "true" ]]; then
    echo "ERROR: AI 감독 실행에는 screen 명령이 필요합니다." >&2
    exit 1
  fi
  HOST="${HOST:-$(jimaku_read_env "$BACKEND_DIR/.env" HOST)}"
  PORT="${PORT:-$(jimaku_read_env "$BACKEND_DIR/.env" PORT)}"
  echo "screen이 없어 AI 없는 백엔드를 포그라운드로 실행합니다."
  cd "$BACKEND_DIR"
  exec "$PYTHON_BIN" -m uvicorn app.main:app \
    --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}"
fi

exec "$BACKEND_DIR/restart_server_daemon.sh"
