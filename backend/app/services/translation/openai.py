"""OpenAI-compatible translation with the same numbered cue parser as local AI."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..glossary import GlossaryEntry
from ..openai_client import OpenAIError, OpenAITransport, validate_config
from .base import FatalTranslationError
from .ollama import OllamaTranslationEngine

if TYPE_CHECKING:
    from ...config import Settings


class OpenAITranslationEngine(OpenAITransport, OllamaTranslationEngine):
    def __init__(
        self,
        settings: Settings,
        *,
        src_lang: str = "ko",
        tgt_lang: str = "ja",
        glossary: list[GlossaryEntry] | None = None,
    ):
        config = self._chat_config = validate_config(settings)
        super().__init__(
            base_url=config.base_url, model=config.model, timeout_seconds=config.timeout,
            src_lang=src_lang, tgt_lang=tgt_lang, glossary=glossary,
        )

    async def _chat(self, payload: dict[str, Any]) -> str:
        # Only messages cross the adapter boundary, never Ollama-specific parameters.
        try:
            return await self.chat_completion_async(payload["messages"])
        except OpenAIError as exc:
            # Do not retry or split a failed billable request through a different engine.
            raise FatalTranslationError(str(exc)) from exc
