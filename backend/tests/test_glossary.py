from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock

from app.services.glossary import (
    GlossaryEntry,
    parse_glossary,
    strip_glossary_targets,
)
from app.services.pipeline import _sanitize_context_hint_for_stt
from app.services.translation.ollama import OllamaTranslationEngine


HINT = "출연자: 백현=ベクヒョン, 윤녕\n프로그램: 환승연애4\n해은→ヘウン、현규 => ヒョンギュ"


class GlossaryParsingTests(unittest.TestCase):
    def test_parses_all_separators_and_label_prefix(self) -> None:
        self.assertEqual(
            parse_glossary(HINT),
            [
                GlossaryEntry("백현", "ベクヒョン"),
                GlossaryEntry("해은", "ヘウン"),
                GlossaryEntry("현규", "ヒョンギュ"),
            ],
        )

    def test_plain_hint_has_no_glossary(self) -> None:
        self.assertEqual(parse_glossary("출연자: 백현, 윤녕\n프로그램: 환승연애4"), [])

    def test_stt_prompt_keeps_only_source_spelling(self) -> None:
        self.assertEqual(
            strip_glossary_targets(HINT),
            "출연자: 백현, 윤녕\n프로그램: 환승연애4\n해은, 현규",
        )
        sanitized = _sanitize_context_hint_for_stt(HINT)
        self.assertNotIn("ベクヒョン", sanitized)
        self.assertIn("백현", sanitized)
        self.assertIn("해은", sanitized)

    def test_translation_prompt_lists_only_terms_in_batch(self) -> None:
        for model in ("translategemma:12b", "gemma4:12b"):
            with self.subTest(model=model):
                engine = OllamaTranslationEngine(model=model, glossary=parse_glossary(HINT))
                engine._chat = AsyncMock(return_value="0|ベクヒョンさん、こんにちは。")
                asyncio.run(engine._translate_batch_impl(["백현 씨 안녕하세요."]))
                messages = engine._chat.await_args.args[0]["messages"]
                prompt = "\n".join(message["content"] for message in messages)
                self.assertIn("백현 → ベクヒョン", prompt)
                self.assertNotIn("ヘウン", prompt)

    def test_translation_prompt_unchanged_without_glossary(self) -> None:
        engine = OllamaTranslationEngine(model="translategemma:12b")
        engine._chat = AsyncMock(return_value="0|こんにちは。")
        asyncio.run(engine._translate_batch_impl(["안녕하세요."]))
        prompt = engine._chat.await_args.args[0]["messages"][0]["content"]
        self.assertNotIn("Always translate these names", prompt)


if __name__ == "__main__":
    unittest.main()
