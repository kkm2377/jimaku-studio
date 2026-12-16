#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="$HOME/Library/Logs/Jimaku"
mkdir -p "$LOG_DIR"
exec "$ROOT_DIR/restart_server_daemon.sh" >> "$LOG_DIR/login-start.log" 2>&1
