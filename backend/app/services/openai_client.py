"""Small, server-configured Chat Completions transport shared by both text stages."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from ..config import Settings

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_REASONING_EFFORT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_LOCAL_RETRY_STATUSES = {500, 502, 503, 504}
_RETRY_DELAY_SECONDS = 1.5
_DEFAULT_RETRY_BUDGET = 5


def is_loopback_host(host: str | None) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


class OpenAIError(RuntimeError):
    """Safe to show to users: no provider response, prompt, URL or credentials."""


@dataclass(frozen=True)
class ChatConfig:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    timeout: int
    reasoning_effort: str = ""


def validate_config(settings: Settings) -> ChatConfig:
    """Read server settings only. Never accept endpoint overrides from uploaded jobs."""
    if settings.jimaku_mode != "api":
        raise OpenAIError("OpenAI 호환 번역·교정은 JIMAKU_MODE=api에서만 사용할 수 있습니다.")

    base = settings.openai_api_base_url.strip().rstrip("/")
    model = settings.openai_model.strip()
    key = settings.openai_api_key.strip()
    invalid = "OPENAI_API_BASE_URL에는 인증 정보나 쿼리 없이 API 기본 URL을 지정하세요."
    if any(c in base for c in "\\@?#") or any(c.isspace() for c in base):
        raise OpenAIError(invalid)
    try:
        url = httpx.URL(base)
        host = url.host
    except (ValueError, httpx.InvalidURL):
        raise OpenAIError(invalid) from None
    if (
        not host
        or "%" in host
        or url.scheme not in {"https", "http"}
        or (url.port is not None and not 1 <= url.port <= 65535)
        or url.path.endswith("/chat/completions")
    ):
        raise OpenAIError(invalid)
    if host not in {"localhost", "127.0.0.1", "::1"}:
        if url.scheme != "https":
            raise OpenAIError("로컬 외부 OPENAI_API_BASE_URL은 HTTPS가 필요합니다.")
        if not key:
            raise OpenAIError("OPENAI_API_KEY를 설정하세요.")
    if key and (not key.isascii() or not key.isprintable() or " " in key):
        raise OpenAIError("OPENAI_API_KEY 형식을 확인하세요.")
    if not model or not model.isprintable():
        raise OpenAIError("OPENAI_MODEL에 채팅 모델 ID를 설정하세요.")
    reasoning_effort = (getattr(settings, "openai_reasoning_effort", "") or "").strip()
    if reasoning_effort and not _REASONING_EFFORT_RE.fullmatch(reasoning_effort):
        raise OpenAIError("OPENAI_REASONING_EFFORT 형식을 확인하세요 (예: low, medium, high, none).")
    if settings.openai_timeout_seconds <= 0:
        raise OpenAIError("OPENAI_TIMEOUT_SECONDS는 양수여야 합니다.")
    return ChatConfig(str(url), model, key, settings.openai_timeout_seconds, reasoning_effort)


def probe_local_openai_models(config: ChatConfig, timeout_seconds: float = 2.0) -> str:
    """루프백 OpenAI 호환 서버의 가용성 및 모델 존재 여부를 사전 점검합니다."""
    host = httpx.URL(config.base_url).host
    if not is_loopback_host(host):
        return ""
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_seconds, connect=1.5), trust_env=False) as client:
            response = client.get(f"{config.base_url}/models", headers=headers, follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL):
        return "로컬 OpenAI 호환 서버에 연결할 수 없습니다. 서버가 실행 중인지 확인하세요."
    if not response.is_success:
        return f"로컬 OpenAI 호환 서버 상태 확인 실패 (HTTP {response.status_code})."
    try:
        items = response.json().get("data") or []
    except (ValueError, AttributeError):
        return ""
    ids = {str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")}
    if ids and config.model not in ids:
        return f"로컬 OpenAI 호환 서버에 모델 '{config.model}'이 없습니다."
    return ""


def _content(response: httpx.Response) -> str:
    """Handle text and typed text parts, not tool calls, refusals or truncated output."""
    try:
        data = response.json()
        choice = data["choices"][0]
        message = choice["message"]
        if (
            data.get("error")
            or choice.get("finish_reason") not in (None, "stop")
            or message.get("role", "assistant") != "assistant"
            or message.get("refusal")
            or message.get("tool_calls")
        ):
            raise OpenAIError("채팅 API가 완전한 답변을 반환하지 않았습니다. 모델과 배치 크기를 확인하세요.")
        text = message["content"]
        if isinstance(text, list):
            if any(part["type"] != "text" for part in text):
                raise OpenAIError("채팅 API에서 텍스트 외의 응답을 받았습니다.")
            text = "".join(part["text"] for part in text)
        if isinstance(text, str) and text.strip():
            return text.strip()
    except (AttributeError, KeyError, TypeError, IndexError, ValueError):
        pass
    raise OpenAIError("채팅 API 응답이 비어 있거나 Chat Completions 형식이 아닙니다.")


class OpenAITransport:
    """The engines reuse their existing prompt, parser and aclose implementations."""

    _chat_config: ChatConfig
    _client: httpx.AsyncClient | None
    _retry_budget: int = _DEFAULT_RETRY_BUDGET

    async def chat_completion_async(
        self, messages: list[dict[str, str]], max_tokens: int = 4096,
    ) -> str:
        config = self._chat_config
        if self._client is None or self._client.is_closed:
            # A local endpoint (e.g. LM Studio) must never go through a system proxy.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(config.timeout, connect=10.0), trust_env=False,
            )
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        # Current OpenAI reasoning models no longer accept legacy max_tokens.
        host = httpx.URL(config.base_url).host
        limit = "max_completion_tokens" if host == "api.openai.com" else "max_tokens"
        payload: dict[str, object] = {
            "model": config.model,
            "messages": messages,
            limit: min(max_tokens, 4096),
        }
        if config.reasoning_effort:
            payload["reasoning_effort"] = config.reasoning_effort
        retryable = _LOCAL_RETRY_STATUSES if is_loopback_host(host) else ()

        for attempt in range(2):
            try:
                response = await self._client.post(
                    f"{config.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                    follow_redirects=False,
                )
            except httpx.TimeoutException:
                raise OpenAIError("채팅 API 응답 시간이 초과되었습니다.") from None
            except (httpx.HTTPError, httpx.InvalidURL):
                raise OpenAIError("채팅 API에 연결할 수 없습니다. 주소와 네트워크를 확인하세요.") from None
            if (
                attempt == 0
                and response.status_code in retryable
                and getattr(self, "_retry_budget", _DEFAULT_RETRY_BUDGET) > 0
            ):
                self._retry_budget = getattr(self, "_retry_budget", _DEFAULT_RETRY_BUDGET) - 1
                await asyncio.sleep(_RETRY_DELAY_SECONDS)
                continue
            break
        if not response.is_success:
            hint = {
                401: "인증 키를 확인하세요.",
                403: "모델 접근 권한을 확인하세요.",
                404: "API 기본 URL과 모델 ID를 확인하세요.",
                429: "요청 한도와 잔여 할당량을 확인하세요.",
            }.get(response.status_code, "서버 설정과 모델을 확인하세요.")
            raise OpenAIError(f"채팅 API 오류 (HTTP {response.status_code}): {hint}")
        return _content(response)
