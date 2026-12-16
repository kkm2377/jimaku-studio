"""OpenAI-compatible proofreading using the same two-stage review as local AI."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..openai_client import OpenAIError, OpenAITransport, validate_config
from .ollama import _LOCAL_OUTPUT_STRICTNESS, OllamaReviewEngine, ReviewApiExhaustedError

if TYPE_CHECKING:
    from ...config import Settings


class OpenAIReviewEngine(OpenAITransport, OllamaReviewEngine):
    auth_mode = "openai"

    def __init__(self, settings: Settings):
        config = self._chat_config = validate_config(settings)
        super().__init__(
            base_url=config.base_url, model=config.model, timeout_seconds=config.timeout,
        )

    async def _call_api_async(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 4096,
        strict: bool = False,
    ) -> str:
        prompt = system_prompt.rstrip() + (_LOCAL_OUTPUT_STRICTNESS if strict else "")
        try:
            return await self.chat_completion_async(
                [{"role": "system", "content": prompt}, {"role": "user", "content": user_message}],
                max_tokens,
            )
        except OpenAIError as exc:
            raise ReviewApiExhaustedError(str(exc)) from exc
