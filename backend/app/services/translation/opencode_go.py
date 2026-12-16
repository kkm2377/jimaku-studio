"""OpenCode Go 기반 클라우드 자막 번역 엔진."""

from __future__ import annotations

import logging
from typing import Any

from ..glossary import GlossaryEntry
from ..opencode_go_client import (
    DEFAULT_OPENCODE_GO_BASE_URL,
    OpenCodeGoFatalError,
    build_chat_payload,
    chat_completion_async,
)
from .base import FatalTranslationError
from .ollama import OllamaTranslationEngine

logger = logging.getLogger(__name__)


class OpenCodeGoTranslationEngine(OllamaTranslationEngine):
    """OpenCode Go Chat Completions API로 동작하는 자막 번역 엔진."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_OPENCODE_GO_BASE_URL,
        model: str = "gpt-6-luna",
        timeout_seconds: int = 120,
        src_lang: str = "ko",
        tgt_lang: str = "ja",
        glossary: list[GlossaryEntry] | None = None,
        session_id: str = "jimaku-translation",
    ):
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise FatalTranslationError(
                "OpenCode Go API 키가 설정되지 않았습니다. ~/.config/opencode/opencode_go.env에 OPENCODE_GO_API_KEY를 설정하세요."
            )
        super().__init__(
            base_url=base_url or DEFAULT_OPENCODE_GO_BASE_URL,
            model=model or "gpt-6-luna",
            timeout_seconds=timeout_seconds,
            src_lang=src_lang,
            tgt_lang=tgt_lang,
            glossary=glossary,
        )
        self.api_key = clean_key
        self.session_id = (session_id or "").strip() or "jimaku-translation"
        self.usage: dict[str, int] = {
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
        }

    async def _chat(self, payload: dict[str, Any]) -> str:
        options = payload.get("options") or {}
        req_payload = build_chat_payload(
            model=self.model,
            messages=payload.get("messages") or [],
            temperature=float(options.get("temperature", 0.2)),
            max_tokens=int(options.get("num_predict", 4096)),
        )
        client = self._get_client()
        try:
            content, usage = await chat_completion_async(
                client,
                base_url=self.base_url,
                api_key=self.api_key,
                session_id=self.session_id,
                payload=req_payload,
            )
        except OpenCodeGoFatalError as exc:
            raise FatalTranslationError(str(exc)) from exc

        for key in self.usage:
            self.usage[key] += int(usage.get(key, 0))
        return content
