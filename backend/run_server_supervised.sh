#!/usr/bin/env bash
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${JIMAKU_PYTHON_BIN:-$ROOT_DIR/venv/bin/python}"
export PATH="$(dirname "$PYTHON_BIN"):/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
LOG_FILE="${JIMAKU_LOG_FILE:-$ROOT_DIR/server.log}"
PID_FILE="${JIMAKU_PID_FILE:-$ROOT_DIR/server.pid}"
MAX_LOG_MB="${JIMAKU_MAX_LOG_MB:-100}"
MAX_LOG_BACKUPS="${JIMAKU_MAX_LOG_BACKUPS:-10}"
RESTART_DELAY="${JIMAKU_RESTART_DELAY_SECONDS:-3}"
STATE_DIR="${JIMAKU_STATE_DIR:-$ROOT_DIR/data/runtime}"
LOCK_DIR="$STATE_DIR/server-supervisor.lock"
LOCK_PID_FILE="$LOCK_DIR/pid"

child_pid=""
lock_owned="false"

mkdir -p "$STATE_DIR"

acquire_supervisor_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_PID_FILE"
    lock_owned="true"
    return 0
  fi

  local owner_pid=""
  owner_pid="$(cat "$LOCK_PID_FILE" 2>/dev/null || true)"
  if [[ "$owner_pid" =~ ^[0-9]+$ ]] && kill -0 "$owner_pid" 2>/dev/null; then
    printf '%s [supervisor] another supervisor is already running (pid=%s); exiting\n' \
      "$(date '+%Y-%m-%d %H:%M:%S')" "$owner_pid" >> "$LOG_FILE"
    return 1
  fi

  rm -f "$LOCK_PID_FILE"
  rmdir "$LOCK_DIR" 2>/dev/null || return 1
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_PID_FILE"
    lock_owned="true"
    return 0
  fi

  printf '%s [supervisor] failed to acquire single-instance lock; exiting\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"
  return 1
}

stop_child() {
  if [[ -n "$child_pid" ]] && kill -0 "$child_pid" 2>/dev/null; then
    kill "$child_pid" 2>/dev/null || true
    wait "$child_pid" 2>/dev/null || true
  fi
}

release_supervisor_lock() {
  if [[ "$lock_owned" == "true" ]] && [[ "$(cat "$LOCK_PID_FILE" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "$LOCK_PID_FILE"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  fi
  lock_owned="false"
}

shutdown_supervisor() {
  stop_child
  release_supervisor_lock
  exit 0
}

trap shutdown_supervisor HUP TERM INT
trap release_supervisor_lock EXIT

rotate_log_if_needed() {
  [[ -f "$LOG_FILE" ]] || return 0
  local size_bytes max_bytes timestamp
  size_bytes="$(stat -f%z "$LOG_FILE" 2>/dev/null || echo 0)"
  max_bytes=$((MAX_LOG_MB * 1024 * 1024))
  if (( size_bytes < max_bytes )); then
    return 0
  fi

  timestamp="$(date +%Y%m%d_%H%M%S)"
  cp "$LOG_FILE" "$LOG_FILE.bak.$timestamp"
  : > "$LOG_FILE"

  local backups=()
  while IFS= read -r backup; do
    backups+=("$backup")
  done < <(find "$ROOT_DIR" -maxdepth 1 -name 'server.log.bak.*' -type f -print | sort -r)
  for ((i=MAX_LOG_BACKUPS; i<${#backups[@]}; i++)); do
    rm -f "${backups[$i]}"
  done
}

if ! acquire_supervisor_lock; then
  exit 73
fi

while true; do
  rotate_log_if_needed

  existing_listener="$(lsof -ti TCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  if [[ -n "$existing_listener" ]]; then
    printf '%s [supervisor] port %s is already owned by pid=%s; refusing duplicate server start\n' \
      "$(date '+%Y-%m-%d %H:%M:%S')" "$PORT" "$existing_listener" >> "$LOG_FILE"
    exit 73
  fi

  "$PYTHON_BIN" -m uvicorn app.main:app --host "$HOST" --port "$PORT" >> "$LOG_FILE" 2>&1 &
  child_pid=$!
  printf '%s\n' "$child_pid" > "$PID_FILE"

  while kill -0 "$child_pid" 2>/dev/null; do
    sleep 30
    rotate_log_if_needed
  done

  wait "$child_pid" 2>/dev/null
  exit_code=$?
  child_pid=""
  rm -f "$PID_FILE"
  printf '%s [supervisor] server exited with code=%s; restarting in %ss\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" "$exit_code" "$RESTART_DELAY" >> "$LOG_FILE"
  sleep "$RESTART_DELAY"
done
