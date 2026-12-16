# 두 실행 진입점이 같은 환경과 파이썬을 사용합니다.
# 사용법: source runtime_profile.sh <backend 폴더>
# PYTHON_BIN 은 이 파일이 정한 "파이썬 실행 파일 경로" 입니다(환경 변수로 받지 않습니다).
_JIMAKU_PROFILE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$_JIMAKU_PROFILE_DIR/env_reader.sh"

_JIMAKU_ENV_FILE="$1/.env"
if [[ ! -f "$_JIMAKU_ENV_FILE" ]]; then
  echo "backend/.env 가 없어 기본값으로 진행합니다. (./setup_no_ai.sh 가 만들어 줍니다.)" >&2
fi

AI_ENABLED="${AI_ENABLED:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" AI_ENABLED)}"
AI_ENABLED="$(jimaku_bool "${AI_ENABLED:-false}")"
AI_MODEL_DOWNLOADS_ENABLED="${AI_MODEL_DOWNLOADS_ENABLED:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" AI_MODEL_DOWNLOADS_ENABLED)}"
AI_MODEL_DOWNLOADS_ENABLED="$(jimaku_bool "${AI_MODEL_DOWNLOADS_ENABLED:-false}")"
CLOUD_ONLY="${CLOUD_ONLY:-$(jimaku_read_env "$_JIMAKU_ENV_FILE" CLOUD_ONLY)}"
export CLOUD_ONLY="$(jimaku_bool "${CLOUD_ONLY:-true}")"

PYTHON_BIN="$1/venv/bin/python"
_JIMAKU_ENV_HINT="backend/venv 가 없습니다. python3 -m venv backend/venv 로 만들고 requirements-ai.txt 를 설치하세요."
if [[ "$CLOUD_ONLY" == "true" ]]; then
  PYTHON_BIN="$1/.venv-cloud/bin/python"
  AI_ENABLED=false
  AI_MODEL_DOWNLOADS_ENABLED=false
  _JIMAKU_ENV_HINT="지마쿠 실행 환경이 없습니다. 먼저 ./setup_no_ai.sh를 실행하세요."
  # 예전에 설치한 장비는 backend/venv 만 있습니다. 새로 만들기 전까지 그것을 씁니다.
  if [[ ! -x "$PYTHON_BIN" && -x "$1/venv/bin/python" ]]; then
    PYTHON_BIN="$1/venv/bin/python"
    echo "backend/.venv-cloud 가 없어 기존 backend/venv 를 사용합니다. (./setup_no_ai.sh 로 새 환경을 만들 수 있습니다.)" >&2
  fi
fi

if [[ "$AI_MODEL_DOWNLOADS_ENABLED" != "true" ]]; then
  export HF_HUB_OFFLINE=1
  export TRANSFORMERS_OFFLINE=1
fi

export AI_ENABLED AI_MODEL_DOWNLOADS_ENABLED

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "$_JIMAKU_ENV_HINT" >&2
  return 1
fi
