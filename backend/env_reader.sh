# .env 값을 읽는 공용 함수입니다. 파이썬(pydantic-settings)이 같은 줄을 읽는 방식과 맞춥니다.
# macOS 기본 bash 3.2 에서 동작해야 하므로 bash 4 전용 문법을 쓰지 않습니다.

# jimaku_read_env <.env 경로> <KEY>
# 파일이 없거나 키가 없으면 아무것도 출력하지 않고 성공합니다.
# 줄 끝 CR, `export ` 접두어, 앞뒤 공백, 따옴표, 따옴표 없는 값의 줄 끝 주석을 처리합니다.
# 같은 키가 여러 번 나오면 마지막 값을 씁니다.
jimaku_read_env() {
  local env_file="$1" key="$2"
  [[ -f "$env_file" ]] || return 0
  awk -v key="$key" '
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/^[ \t]+/, "", line)
      if (line == "" || substr(line, 1, 1) == "#") next
      if (line ~ /^export[ \t]+/) sub(/^export[ \t]+/, "", line)
      eq = index(line, "=")
      if (eq == 0) next
      name = substr(line, 1, eq - 1)
      sub(/[ \t]+$/, "", name)
      if (name != key) next
      value = substr(line, eq + 1)
      sub(/^[ \t]+/, "", value)
      quote = substr(value, 1, 1)
      if (quote == "\"" || quote == "\047") {
        rest = substr(value, 2)
        close_at = index(rest, quote)
        if (close_at > 0) value = substr(rest, 1, close_at - 1)
        else value = rest
      } else {
        sub(/[ \t]+#.*$/, "", value)
        sub(/[ \t]+$/, "", value)
      }
      found = 1
      result = value
    }
    END { if (found) print result }
  ' "$env_file" 2>/dev/null || true
}

# jimaku_lower <문자열> : 소문자로 바꿔 출력합니다.
jimaku_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

# jimaku_is_true <문자열> : 파이썬이 참으로 읽는 값이면 성공합니다.
jimaku_is_true() {
  case "$(jimaku_lower "$1")" in
    1|true|t|yes|y|on) return 0 ;;
    *) return 1 ;;
  esac
}

# jimaku_bool <문자열> : true 또는 false 로 정규화해 출력합니다.
jimaku_bool() {
  if jimaku_is_true "$1"; then printf 'true'; else printf 'false'; fi
}
