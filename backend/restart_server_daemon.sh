#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

PID_FILE="$ROOT_DIR/server.pid"
LOG_FILE="$ROOT_DIR/server.log"
STATE_DIR="$ROOT_DIR/data/runtime"
STATE_FILE="$STATE_DIR/server_daemon_state.json"
SCREEN_NAME="${JIMAKU_SCREEN_NAME:-jimaku_backend}"
OLLAMA_SCREEN_NAME="${JIMAKU_OLLAMA_SCREEN_NAME:-jimaku_ollama}"
mkdir -p "$STATE_DIR"

# 파이썬 환경이 없으면 여기서 멈춥니다. (옛 서버를 내리기 전에 검사합니다.)
source "$ROOT_DIR/runtime_profile.sh" "$ROOT_DIR"

ENV_FILE="$ROOT_DIR/.env"
# 포트는 예전처럼 .env 만 봅니다. 터미널에 남아 있던 PORT 값 때문에
# 확장이 모르는 포트로 서버가 뜨지 않게 합니다.
PORT="$(jimaku_read_env "$ENV_FILE" PORT)"
PORT="${PORT:-8000}"
HOST="${HOST:-$(jimaku_read_env "$ENV_FILE" HOST)}"
HOST="${HOST:-0.0.0.0}"
if [[ ! "$PORT" =~ ^[0-9]+$ ]]; then
  echo "ERROR: PORT 값이 숫자가 아닙니다: $PORT" >&2
  exit 1
fi
if [[ ! "$HOST" =~ ^[A-Za-z0-9._:-]+$ ]]; then
  echo "ERROR: HOST 값이 올바르지 않습니다: $HOST" >&2
  exit 1
fi

TRANSLATION_ENGINE="$(jimaku_read_env "$ENV_FILE" TRANSLATION_ENGINE)"
REVIEW_ENGINE="$(jimaku_read_env "$ENV_FILE" REVIEW_ENGINE)"
TRANSLATION_ENGINE="${TRANSLATION_ENGINE:-ollama}"
REVIEW_ENGINE="${REVIEW_ENGINE:-ollama}"
OLLAMA_BASE_URL="$(jimaku_read_env "$ENV_FILE" OLLAMA_BASE_URL)"
if [[ -z "${OLLAMA_BASE_URL:-}" ]]; then
  OLLAMA_BASE_URL="http://127.0.0.1:11434"
fi
OLLAMA_PORT="$(printf '%s' "$OLLAMA_BASE_URL" | sed -nE 's#^https?://[^/:]+:([0-9]+).*$#\1#p')"
if [[ -z "${OLLAMA_PORT:-}" ]]; then
  OLLAMA_PORT="11434"
fi
if [[ -z "${OLLAMA_BIN:-}" ]]; then
  OLLAMA_BIN="$(command -v ollama 2>/dev/null || true)"
fi
if [[ -z "${OLLAMA_BIN:-}" && -x "$HOME/.local/bin/ollama" ]]; then
  OLLAMA_BIN="$HOME/.local/bin/ollama"
fi
if [[ -z "${OLLAMA_BIN:-}" && -x "/Applications/Ollama.app/Contents/Resources/ollama" ]]; then
  OLLAMA_BIN="/Applications/Ollama.app/Contents/Resources/ollama"
fi

stop_pid_if_running() {
  local pid="$1"
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in {1..20}; do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
}

find_supervisor_pids() {
  ps -axo pid=,command= \
    | awk -v needle="$ROOT_DIR/run_server_supervised.sh" -v self="$$" 'index($0, needle) && $1 != self && $2 !~ /(^|\/)awk$/ {print $1}' \
    | sort -rn \
    || true
}

find_ollama_supervisor_pids() {
  ps -axo pid=,command= \
    | awk -v needle="$ROOT_DIR/run_ollama_supervised.sh" -v self="$$" 'index($0, needle) && $1 != self && $2 !~ /(^|\/)awk$/ {print $1}' \
    | sort -rn \
    || true
}

stop_all_supervisors() {
  local pids
  pids="$(find_supervisor_pids)"
  [[ -n "${pids:-}" ]] || return 0

  while IFS= read -r p; do
    [[ -n "$p" ]] && kill "$p" 2>/dev/null || true
  done <<< "$pids"

  for _ in {1..30}; do
    [[ -z "$(find_supervisor_pids)" ]] && break
    sleep 0.2
  done

  pids="$(find_supervisor_pids)"
  if [[ -n "${pids:-}" ]]; then
    while IFS= read -r p; do
      [[ -n "$p" ]] && kill -9 "$p" 2>/dev/null || true
    done <<< "$pids"
  fi
}

stop_all_ollama_supervisors() {
  local pids
  pids="$(find_ollama_supervisor_pids)"
  [[ -n "${pids:-}" ]] || return 0

  while IFS= read -r p; do
    [[ -n "$p" ]] && kill "$p" 2>/dev/null || true
  done <<< "$pids"

  for _ in {1..30}; do
    [[ -z "$(find_ollama_supervisor_pids)" ]] && break
    sleep 0.2
  done

  pids="$(find_ollama_supervisor_pids)"
  if [[ -n "${pids:-}" ]]; then
    while IFS= read -r p; do
      [[ -n "$p" ]] && kill -9 "$p" 2>/dev/null || true
    done <<< "$pids"
  fi
}

# 로컬 번역(Ollama)이 필요한 구성인지 확인합니다.
ollama_needed() {
  [[ "$AI_ENABLED" == "true" ]] || return 1
  [[ "$TRANSLATION_ENGINE" == "ollama" || "$REVIEW_ENGINE" == "ollama" || "$REVIEW_ENGINE" == "ollama_hybrid" ]]
}

# 옛 서버를 내리기 전에 Ollama 실행 파일부터 확인합니다.
check_ollama_binary() {
  if ollama_needed && [[ -z "${OLLAMA_BIN:-}" || ! -x "$OLLAMA_BIN" ]]; then
    echo "ERROR: ollama 실행 파일을 찾을 수 없습니다. Ollama.app 을 설치하거나 OLLAMA_BIN 을 지정하세요. (기존 서버는 건드리지 않았습니다.)" >&2
    exit 1
  fi
}

ensure_ollama_running() {
  if [[ "$AI_ENABLED" != "true" ]]; then
    if [[ "$CLOUD_ONLY" == "true" ]]; then
      screen -S "$OLLAMA_SCREEN_NAME" -X quit >/dev/null 2>&1 || true
      stop_all_ollama_supervisors
    fi
    echo "로컬 모델 감독을 사용하지 않습니다."
    return 0
  fi

  if ! ollama_needed; then
    return 0
  fi

  check_ollama_binary

  # screen 종료 뒤 남은 login/bash 감시 프로세스까지 정리해 감시자도 한 개만 유지합니다.
  screen -S "$OLLAMA_SCREEN_NAME" -X quit >/dev/null 2>&1 || true
  stop_all_ollama_supervisors
  rm -f "$STATE_DIR/ollama-supervisor.lock/pid"
  rmdir "$STATE_DIR/ollama-supervisor.lock" 2>/dev/null || true
  screen -dmS "$OLLAMA_SCREEN_NAME" bash -lc "exec env OLLAMA_BIN='$OLLAMA_BIN' OLLAMA_BASE_URL='$OLLAMA_BASE_URL' '$ROOT_DIR/run_ollama_supervised.sh'"

  for _ in {1..30}; do
    if curl -fsS "$OLLAMA_BASE_URL/api/tags" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done

  echo "ERROR: Ollama failed to start at $OLLAMA_BASE_URL" >&2
  exit 1
}

# 0) 사전 검사는 모두 옛 서버를 내리기 전에 끝냅니다.
if ! command -v screen >/dev/null 2>&1; then
  echo "ERROR: screen 명령을 찾을 수 없습니다. 설치한 뒤 다시 실행하세요. (기존 서버는 건드리지 않았습니다.)" >&2
  exit 1
fi
check_ollama_binary

# 1) 기존 screen 세션 종료 (screen -list는 PID.name 형식으로 표시됨)
EXISTING_SCREEN_SESSIONS="$(
  screen -list 2>/dev/null \
    | awk -v suffix=".${SCREEN_NAME}" '$1 ~ (suffix "$") {print $1}' \
    || true
)"
if [[ -n "${EXISTING_SCREEN_SESSIONS:-}" ]]; then
  while IFS= read -r screen_session; do
    [[ -n "$screen_session" ]] && screen -S "$screen_session" -X quit >/dev/null 2>&1 || true
  done <<< "$EXISTING_SCREEN_SESSIONS"
  sleep 1
fi

# screen 종료 뒤에도 login/bash 자식이 고아 프로세스로 남을 수 있으므로
# 프로젝트의 supervisor 프로세스를 명시적으로 모두 정리합니다.
stop_all_supervisors
rm -f "$STATE_DIR/server-supervisor.lock/pid"
rmdir "$STATE_DIR/server-supervisor.lock" 2>/dev/null || true

# 2) 혹시 남아있는 동일 포트 리스너 종료
EXISTING_PIDS="$(lsof -ti TCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -n "${EXISTING_PIDS:-}" ]]; then
  while IFS= read -r p; do
    [[ -n "$p" ]] && stop_pid_if_running "$p"
  done <<< "$EXISTING_PIDS"
fi

# 3) 기존 PID 파일 제거
rm -f "$PID_FILE"

# 4) 로그 백업
if [[ -f "$LOG_FILE" ]]; then
  TS="$(date +%Y%m%d_%H%M%S)"
  mv "$LOG_FILE" "$ROOT_DIR/server.log.bak.$TS"
fi

# 오래된 로그 백업은 최신 10개만 유지
LOG_BACKUPS=("$ROOT_DIR"/server.log.bak.*)
if (( ${#LOG_BACKUPS[@]} > 10 )); then
  IFS=$'\n' SORTED_LOG_BACKUPS=($(printf '%s\n' "${LOG_BACKUPS[@]}" | sort -r))
  unset IFS
  for ((i=10; i<${#SORTED_LOG_BACKUPS[@]}; i++)); do
    rm -f "${SORTED_LOG_BACKUPS[$i]}"
  done
fi

# 5.5) 로컬 번역을 쓰는 경우 Ollama 선기동
ensure_ollama_running

# 6) screen 안에서 감독 프로세스 실행 (비정상 종료 시 자동 재시작)
screen -dmS "$SCREEN_NAME" bash -lc "cd '$ROOT_DIR' && exec env JIMAKU_PYTHON_BIN='$PYTHON_BIN' HOST='$HOST' PORT='$PORT' JIMAKU_LOG_FILE='$LOG_FILE' JIMAKU_PID_FILE='$PID_FILE' '$ROOT_DIR/run_server_supervised.sh'"

NEW_PID=""
for _ in {1..20}; do
  NEW_PID="$(lsof -ti TCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  if [[ -n "${NEW_PID:-}" ]]; then
    break
  fi
  sleep 0.5
done
if [[ -z "${NEW_PID:-}" ]]; then
  echo "ERROR: server failed to start on port $PORT. see $LOG_FILE" >&2
  screen -list || true
  exit 1
fi
echo "$NEW_PID" > "$PID_FILE"

HEALTH_OK="false"
READY_CODE="000"
for _ in {1..60}; do
  READY_CODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/ready" 2>/dev/null || true)"
  if [[ "$READY_CODE" == "200" ]]; then
    HEALTH_OK="true"
    break
  fi
  sleep 0.5
done

STARTED_AT="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
cat > "$STATE_FILE" <<EOF
{
  "pid": $NEW_PID,
  "port": $PORT,
  "started_at_utc": "$STARTED_AT",
  "cwd": "$ROOT_DIR",
  "log_file": "$LOG_FILE",
  "pid_file": "$PID_FILE",
  "manager": "screen-supervisor",
  "screen_name": "$SCREEN_NAME",
  "ai_enabled": $([[ "$AI_ENABLED" == "true" ]] && echo true || echo false),
  "health_ready": $HEALTH_OK,
  "command": "$ROOT_DIR/run_server_supervised.sh"
}
EOF

echo "started pid=$NEW_PID port=$PORT"
echo "manager=screen session=$SCREEN_NAME"
echo "state_file=$STATE_FILE"
echo "log_file=$LOG_FILE"

if [[ "$HEALTH_OK" != "true" && "$READY_CODE" == "503" ]]; then
  echo "서버는 떴고 모델을 준비하는 중입니다. 잠시 뒤 다시 확인하세요."
elif [[ "$HEALTH_OK" != "true" ]]; then
  echo "ERROR: 서버 프로세스는 떴지만 30초 안에 /ready 응답이 없습니다. 로그를 확인하세요: $LOG_FILE" >&2
  exit 1
fi
