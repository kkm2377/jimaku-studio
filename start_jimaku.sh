#!/usr/bin/env bash
set -euo pipefail
BACKEND_DIR="$(cd "$(dirname "$0")" && pwd)/backend"
source "$BACKEND_DIR/runtime_profile.sh" "$BACKEND_DIR"
cd "$BACKEND_DIR"
exec "$PYTHON_BIN" -m uvicorn app.main:app --no-proxy-headers --host "$HOST" --port "$PORT"
