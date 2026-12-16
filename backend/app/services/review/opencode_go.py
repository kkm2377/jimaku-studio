"""OpenCode Go 기반 클라우드 AI 자막 교정 엔진."""

from __future__ import annotations

import logging
import uuid

from ..opencode_go_client import (
    DEFAULT_OPENCODE_GO_BASE_URL,
    OpenCodeGoFatalError,
    build_chat_payload,
    chat_completion_async,
)
from .ollama import (
    _LOCAL_OUTPUT_STRICTNESS,
    OllamaReviewEngine,
    ReviewApiExhaustedError,
)

logger = logging.getLogger(__name__)


class OpenCodeGoReviewEngine(OllamaReviewEngine):
    """OpenCode Go Chat Completions API로 동작하는 2-Phase 자막 교정 엔진."""

    auth_mode = "opencode_go"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_OPENCODE_GO_BASE_URL,
        model: str = "gpt-6-luna",
        timeout_seconds: int = 120,
        session_id: str | None = None,
    ):
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise ReviewApiExhaustedError(
                "OpenCode Go API 키가 설정되지 않았습니다. ~/.config/opencode/opencode_go.env에 OPENCODE_GO_API_KEY를 설정하세요."
            )
        super().__init__(
            base_url=base_url or DEFAULT_OPENCODE_GO_BASE_URL,
            model=model or "gpt-6-luna",
            timeout_seconds=timeout_seconds,
        )
        self.api_key = clean_key
        self.session_id = (session_id or "").strip() or f"jimaku-review-{uuid.uuid4().hex[:12]}"
        self.usage: dict[str, int] = {
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
        }

    def _build_messages(self, system_prompt: str, user_message: str, strict: bool) -> list[dict[str, str]]:
        prompt_content = system_prompt.rstrip()
        if strict:
            prompt_content = f"{prompt_content}{_LOCAL_OUTPUT_STRICTNESS}"
        return [
            {"role": "system", "content": prompt_content},
            {"role": "user", "content": user_message},
        ]

    async def _call_api_async(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 4096,
        strict: bool = False,
    ) -> str:
        payload = build_chat_payload(
            model=self.model,
            messages=self._build_messages(system_prompt, user_message, strict),
            temperature=0.2,
            max_tokens=min(max_tokens, 4096),
        )
        client = self._get_client()
        try:
            content, usage = await chat_completion_async(
                client,
                base_url=self.base_url,
                api_key=self.api_key,
                session_id=self.session_id,
                payload=payload,
            )
        except (OpenCodeGoFatalError, RuntimeError) as exc:
            raise ReviewApiExhaustedError(str(exc)) from exc

        for key in self.usage:
            self.usage[key] += int(usage.get(key, 0))
        return content
