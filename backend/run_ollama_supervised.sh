#!/usr/bin/env bash
set -uo pipefail

OLLAMA_BIN="${OLLAMA_BIN:?OLLAMA_BIN is required}"
OLLAMA_BASE_URL="${OLLAMA_BASE_URL:-http://127.0.0.1:11434}"
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR="${JIMAKU_STATE_DIR:-$ROOT_DIR/data/runtime}"
LOCK_DIR="$STATE_DIR/ollama-supervisor.lock"
LOCK_PID_FILE="$LOCK_DIR/pid"
lock_owned="false"
child_pid=""

mkdir -p "$STATE_DIR"

release_lock() {
  if [[ "$lock_owned" == "true" ]] && [[ "$(cat "$LOCK_PID_FILE" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "$LOCK_PID_FILE"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  fi
}

shutdown_supervisor() {
  if [[ -n "$child_pid" ]] && kill -0 "$child_pid" 2>/dev/null; then
    kill "$child_pid" 2>/dev/null || true
    wait "$child_pid" 2>/dev/null || true
  fi
  release_lock
  exit 0
}

if mkdir "$LOCK_DIR" 2>/dev/null; then
  printf '%s\n' "$$" > "$LOCK_PID_FILE"
  lock_owned="true"
else
  owner_pid="$(cat "$LOCK_PID_FILE" 2>/dev/null || true)"
  if [[ "$owner_pid" =~ ^[0-9]+$ ]] && kill -0 "$owner_pid" 2>/dev/null; then
    exit 0
  fi
  rm -f "$LOCK_PID_FILE"
  rmdir "$LOCK_DIR" 2>/dev/null || exit 0
  mkdir "$LOCK_DIR" 2>/dev/null || exit 0
  printf '%s\n' "$$" > "$LOCK_PID_FILE"
  lock_owned="true"
fi

trap shutdown_supervisor HUP TERM INT
trap release_lock EXIT

while true; do
  if curl -fsS "$OLLAMA_BASE_URL/api/tags" >/dev/null 2>&1; then
    sleep 30
    continue
  fi

  "$OLLAMA_BIN" serve &
  child_pid=$!
  wait "$child_pid"
  exit_code=$?
  child_pid=""
  printf '%s [ollama-supervisor] ollama exited with code=%s; restarting in 3s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" "$exit_code" >&2
  sleep 3
done
