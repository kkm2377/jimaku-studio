"""OpenCode Go OpenAI-compatible Chat Completions 공통 클라이언트."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
DEFAULT_OPENCODE_GO_SESSION_ID = "jimaku-opencode-go"
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class OpenCodeGoFatalError(RuntimeError):
    """인증 오류·모델 미지원 등 재시도해도 해결되지 않는 치명적 오류."""


# Retry-After 가 이 값보다 길면 일시 혼잡이 아니라 5시간·주간 한도 소진으로 봅니다.
_MAX_RETRY_AFTER_SECONDS = 60.0


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Retry-After 헤더(초 또는 HTTP 날짜)를 초 단위로 읽습니다. 없거나 해석 못 하면 None."""
    raw = (response.headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone

        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _rate_limit_wait(response: httpx.Response, attempt: int, api_key: str) -> float:
    """429 응답에서 기다릴 시간을 정합니다. 한도 소진이면 재시도하지 않고 치명 오류를 던집니다."""
    retry_after = _retry_after_seconds(response)
    if retry_after is not None and retry_after > _MAX_RETRY_AFTER_SECONDS:
        detail = _safe_error_text(response, api_key)
        raise OpenCodeGoFatalError(
            f"OpenCode Go 사용 한도를 모두 썼습니다 (429, {int(retry_after)}초 뒤 재시도 가능): {detail}"
        )
    backoff = 1.5 * (attempt + 1)
    return max(backoff, retry_after or 0.0)


def _extract_message_content(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("OpenCode Go 응답에 choices가 비어 있습니다.")

    first = choices[0] or {}
    message = first.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("text"):
                parts.append(str(part["text"]))
            elif isinstance(part, str):
                parts.append(part)
        text = "".join(parts).strip()
    else:
        text = str(content or "").strip()

    if not text:
        finish_reason = first.get("finish_reason") or "unknown"
        raise RuntimeError(f"OpenCode Go 응답 본문이 비어 있습니다 (finish_reason={finish_reason}).")
    return text


def _build_headers(api_key: str, session_id: str) -> dict[str, str]:
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise OpenCodeGoFatalError(
            "OpenCode Go API 키가 설정되지 않았습니다. backend/.env에 OPENCODE_GO_API_KEY를 설정하세요."
        )
    clean_session = (session_id or "").strip() or DEFAULT_OPENCODE_GO_SESSION_ID
    return {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json",
        # OpenCode Go 라우터는 일관된 세션 헤더가 없으면 400을 반환합니다.
        "x-opencode-session": clean_session,
    }


def _safe_error_text(response: httpx.Response, api_key: str) -> str:
    text = (response.text or "").strip().replace("\n", " ")[:300]
    if api_key and api_key in text:
        text = text.replace(api_key, "[REDACTED]")
    return text


def _extract_usage(payload: dict[str, Any]) -> dict[str, int]:
    usage = payload.get("usage") or {}
    return {
        "requests": 1,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }


def default_reasoning_effort(model: str) -> str:
    """모델 계열별 기본 reasoning_effort를 반환합니다.

    Luna 계열(gpt-6-luna 등)은 ``none`` 을 지원해 불필요한 추론 토큰 소모를
    줄이면서도 자막 포맷·문체 일관성이 안정적입니다.
    """
    if "luna" in (model or "").lower():
        return "none"
    return "low"


def build_chat_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.2,
    max_tokens: int = 4096,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """OpenCode Go Chat Completions 요청 페이로드를 구성합니다."""
    effort = reasoning_effort if reasoning_effort is not None else default_reasoning_effort(model)
    return {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # thinking 모델(glm-5.3-flash 등)이 reasoning_content에 토큰을 다 쓰지 않도록 낮춥니다.
        "reasoning_effort": effort,
    }


async def chat_completion_async(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    session_id: str,
    payload: dict[str, Any],
    max_retries: int = 2,
) -> tuple[str, dict[str, int]]:
    """OpenCode Go Chat Completions API를 비동기로 호출하고 본문과 사용량을 반환합니다."""
    url = f"{(base_url or DEFAULT_OPENCODE_GO_BASE_URL).rstrip('/')}/chat/completions"
    headers = _build_headers(api_key, session_id)

    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            response = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            last_error = exc
            if attempt < max_retries:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"OpenCode Go 연결 오류: {exc}") from exc

        if response.status_code in (401, 403):
            detail = _safe_error_text(response, api_key)
            raise OpenCodeGoFatalError(
                f"OpenCode Go 인증 실패 ({response.status_code}): {detail}"
            )
        if response.status_code == 400:
            detail = _safe_error_text(response, api_key)
            raise OpenCodeGoFatalError(
                f"OpenCode Go 요청 형식 오류 (400): {detail}"
            )
        if response.status_code in _RETRYABLE_STATUS_CODES:
            detail = _safe_error_text(response, api_key)
            last_error = RuntimeError(
                f"OpenCode Go 일시 오류 ({response.status_code}): {detail}"
            )
            wait = (
                _rate_limit_wait(response, attempt, api_key)
                if response.status_code == 429
                else 1.5 * (attempt + 1)
            )
            if attempt < max_retries:
                await asyncio.sleep(wait)
                continue
            raise last_error
        if response.status_code >= 400:
            detail = _safe_error_text(response, api_key)
            raise RuntimeError(f"OpenCode Go API 오류 ({response.status_code}): {detail}")

        data = response.json()
        return _extract_message_content(data), _extract_usage(data)

    assert last_error is not None
    raise last_error


DEFAULT_OPENCODE_GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
_USAGE_CACHE_TTL_SECONDS = 60.0
_usage_cache: tuple[float, str, dict[str, Any]] | None = None


def clear_opencode_go_usage_cache() -> None:
    global _usage_cache
    _usage_cache = None


def _resolve_usage_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    if not clean or "opencode.ai/" in clean:
        return DEFAULT_OPENCODE_GO_USAGE_URL
    if clean.endswith("/openai/v1"):
        return f"{clean[:-len('/openai/v1')]}/v1/usage"
    return f"{clean}/usage"


def _normalize_usage_window(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"status": "unknown", "percent": None, "resets_at": None}
    percent = raw.get("percent")
    return {
        "status": str(raw.get("status") or "unknown"),
        "percent": int(percent) if isinstance(percent, (int, float)) else None,
        "resets_at": raw.get("resetsAt") or raw.get("resets_at"),
    }


async def fetch_opencode_go_usage_async(
    api_key: str,
    base_url: str = DEFAULT_OPENCODE_GO_BASE_URL,
    *,
    force_refresh: bool = False,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """OpenCode Go 할당량(5시간/주간/월간)을 조회합니다 (60초 캐시, 키 비노출)."""
    global _usage_cache
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {"available": False, "configured": False, "error": "OpenCode Go API 키가 설정되지 않았습니다."}

    url = _resolve_usage_url(base_url)
    now = time.monotonic()
    if not force_refresh and _usage_cache is not None:
        cached_at, cached_url, cached_payload = _usage_cache
        if cached_url == url and (now - cached_at) < _USAGE_CACHE_TTL_SECONDS:
            return dict(cached_payload)

    headers = {"Authorization": f"Bearer {clean_key}"}
    try:
        if client is not None:
            response = await client.get(url, headers=headers)
        else:
            timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
            async with httpx.AsyncClient(timeout=timeout) as temp_client:
                response = await temp_client.get(url, headers=headers)
        if response.status_code >= 400:
            detail = _safe_error_text(response, clean_key)
            return {
                "available": False,
                "configured": True,
                "error": f"사용량 조회 실패 ({response.status_code}): {detail}",
            }
        data = response.json()
        usage = data.get("usage") if isinstance(data, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        result = {
            "available": True,
            "configured": True,
            "rolling": _normalize_usage_window(usage.get("rolling")),
            "weekly": _normalize_usage_window(usage.get("weekly")),
            "monthly": _normalize_usage_window(usage.get("monthly")),
        }
        _usage_cache = (now, url, result)
        return dict(result)
    except Exception as exc:
        safe_msg = str(exc).replace(clean_key, "[REDACTED]")
        return {
            "available": False,
            "configured": True,
            "error": f"사용량 조회 오류: {safe_msg}",
        }
