#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="${JIMAKU_LAUNCHD_LABEL:-com.jimaku-studio.backend}"
USER_ID="$(id -u)"
DOMAIN="gui/$USER_ID"
TARGET="$DOMAIN/$LABEL"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$LAUNCH_AGENTS_DIR/$LABEL.plist"
START_SCRIPT="$ROOT_DIR/restart_server_daemon.sh"
LOG_DIR="$HOME/Library/Logs/Jimaku"
LOG_PATH="$LOG_DIR/launch-agent.log"
TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/jimaku-launch-agent.XXXXXX")"
TEMP_PLIST="$TEMP_DIR/$LABEL.plist"
PLIST_BUDDY="/usr/libexec/PlistBuddy"

cleanup() {
  rm -rf "$TEMP_DIR"
}
trap cleanup EXIT

if [[ ! -x "$START_SCRIPT" ]]; then
  echo "ERROR: 실행 스크립트를 찾을 수 없습니다: $START_SCRIPT" >&2
  exit 1
fi

"$PLIST_BUDDY" -c "Add :Label string $LABEL" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :ProgramArguments array" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :ProgramArguments:0 string /bin/bash" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :ProgramArguments:1 string $START_SCRIPT" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :EnvironmentVariables dict" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :EnvironmentVariables:HOME string $HOME" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :EnvironmentVariables:PATH string /opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :RunAtLoad bool true" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :ProcessType string Background" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :ThrottleInterval integer 10" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :StandardOutPath string $LOG_PATH" "$TEMP_PLIST"
"$PLIST_BUDDY" -c "Add :StandardErrorPath string $LOG_PATH" "$TEMP_PLIST"
plutil -lint "$TEMP_PLIST" >/dev/null

mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR"
launchctl bootout "$TARGET" >/dev/null 2>&1 || true
install -m 0644 "$TEMP_PLIST" "$PLIST_PATH"
launchctl bootstrap "$DOMAIN" "$PLIST_PATH"
launchctl enable "$TARGET"

source "$ROOT_DIR/env_reader.sh"
PORT="$(jimaku_read_env "$ROOT_DIR/.env" PORT)"
PORT="${PORT:-8000}"
OLD_PID="$(lsof -ti TCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
launchctl kickstart -k "$TARGET"

for _ in {1..240}; do
  NEW_PID="$(lsof -ti TCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  if [[ -n "$NEW_PID" && ( -z "$OLD_PID" || "$NEW_PID" != "$OLD_PID" ) ]] \
    && curl -fsS --max-time 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    echo "LaunchAgent 설치 완료: $LABEL"
    echo "plist=$PLIST_PATH"
    echo "pid=$NEW_PID"
    echo "health=http://127.0.0.1:$PORT/health"
    exit 0
  fi
  sleep 0.5
done

echo "ERROR: LaunchAgent는 등록됐지만 서버 상태 확인에 실패했습니다." >&2
echo "로그를 확인하세요: $LOG_PATH, $ROOT_DIR/server.log" >&2
exit 1
