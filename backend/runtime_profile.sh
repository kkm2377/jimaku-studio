# macOS bash 3.2 compatible. Read .env values without treating that file as shell code.
_JIMAKU_PROFILE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$_JIMAKU_PROFILE_DIR/env_reader.sh"
_JIMAKU_ENV_FILE="$1/.env"
JIMAKU_MODE="${JIMAKU_MODE:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" JIMAKU_MODE)}"
JIMAKU_MODE="${JIMAKU_MODE:-local}"
case "$JIMAKU_MODE" in
  local) PYTHON_BIN="$1/venv/bin/python";;
  api)
    PYTHON_BIN="$1/.venv-cloud/bin/python"
    STT_ENGINE="${STT_ENGINE:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" STT_ENGINE)}"
    # Explicit hybrid mode needs the full AI environment, not the API-only venv.
    case "$STT_ENGINE" in auto|mlx|local) PYTHON_BIN="$1/venv/bin/python";; esac
    ;;
  *) echo "Invalid JIMAKU_MODE: choose local or api." >&2; return 1;;
esac
if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Python environment missing. Run ./setup_jimaku.sh local for local Whisper, or ./setup_jimaku.sh api for API-only mode." >&2
  return 1
fi
HOST="${HOST:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" HOST)}"
PORT="${PORT:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" PORT)}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
if [[ ! "$HOST" =~ ^[A-Za-z0-9._:-]+$ || ! "$PORT" =~ ^[0-9]{1,5}$ ]] ||
   (( 10#$PORT < 1 || 10#$PORT > 65535 )); then
  echo "Invalid HOST or PORT." >&2
  return 1
fi
export JIMAKU_MODE HOST PORT
