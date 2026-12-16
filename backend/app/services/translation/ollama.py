"""Ollama (TranslateGemma) 번역 엔진 구현"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from ..glossary import GlossaryEntry, format_translation_glossary
from .base import FatalTranslationError, TranslationEngine

logger = logging.getLogger(__name__)

LANG_NAME_MAP = {
    "ko": "Korean",
    "ja": "Japanese",
    "en": "English",
    "zh": "Chinese",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
}

SYSTEM_PROMPT_TEMPLATE = """\
You are an expert translator specializing in translating subtitle texts from {src_name} to {tgt_name}.
Translate the given {src_name} lines into natural, fluid {tgt_name} subtitles for viewers.

【Rules】
1. Maintain the line numbers and the pipe delimiter ( | ) exactly as they are. Never change or omit them.
2. Avoid literal translation. Keep the translated text in a natural, colloquial spoken style.
3. Keep the translation concise, as it is used for video subtitles.
4. Output ONLY in the format "number|translated_text". Do not include any explanations, greetings, or block tags.
5. Only when translating into Japanese, avoid Hangul. Transliterate Korean names, places, and unknown proper nouns into Katakana. Use neighboring lines to infer ambiguous short words.
6. Only when translating into Japanese: do not replace general address terms like '오빠' (Oppa) with specific character names unless explicitly written. Translate '오빠' naturally as 'オッパ' or 'お兄さん'.
7. A broadcast may include dialogue in other languages. Translate every line into {tgt_name} from its actual language; preserve lines already in {tgt_name}. Never omit foreign-language dialogue.
"""

USER_TEMPLATE = """\
Translate the following {src_name} text into {tgt_name}. Each line is formatted as "number|{src_name}":

{lines}"""


def get_ollama_models_status(
    base_url: str,
    models: list[str],
    timeout_seconds: int = 5,
) -> dict[str, Any]:
    """한 번의 태그 조회로 여러 Ollama 모델의 설치 상태를 확인합니다."""
    requested_models = list(dict.fromkeys(model for model in models if model))
    normalized_base_url = base_url.rstrip("/")
    timeout = httpx.Timeout(connect=2.0, read=float(timeout_seconds), write=5.0, pool=2.0)
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.get(f"{normalized_base_url}/api/tags")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        return {
            "reachable": False,
            "ready": False,
            "models": {model: {"available": False} for model in requested_models},
            "message": f"Ollama 연결 실패: {exc}",
        }

    installed_models: set[str] = set()
    for entry in payload.get("models", []):
        name = entry.get("name") or entry.get("model")
        if name:
            installed_models.add(str(name))

    model_status = {
        model: {"available": model in installed_models}
        for model in requested_models
    }
    missing_models = [model for model in requested_models if not model_status[model]["available"]]
    if missing_models:
        message = "모델 없음: " + ", ".join(missing_models)
    else:
        message = "설정된 로컬 모델이 준비되었습니다."

    return {
        "reachable": True,
        "ready": not missing_models,
        "models": model_status,
        "message": message,
    }


class OllamaTranslationEngine(TranslationEngine):
    """Ollama 로 구동되는 로컬 TranslateGemma 번역 엔진"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "translategemma:12b",
        timeout_seconds: int = 240,
        src_lang: str = "ko",
        tgt_lang: str = "ja",
        glossary: list[GlossaryEntry] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.src_lang = src_lang
        self.tgt_lang = tgt_lang
        self.glossary = list(glossary or [])

        # 언어 전체 이름 변환
        self.src_name = LANG_NAME_MAP.get(src_lang, src_lang)
        self.tgt_name = LANG_NAME_MAP.get(tgt_lang, tgt_lang)
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        """연결 풀링을 지원하는 재사용 비동기 HTTP 클라이언트를 반환합니다."""
        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(
                connect=5.0,
                read=float(self.timeout_seconds),
                write=30.0,
                pool=5.0,
            )
            limits = httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
                keepalive_expiry=60.0,
            )
            self._client = httpx.AsyncClient(trust_env=False, timeout=timeout, limits=limits)
        return self._client

    async def aclose(self) -> None:
        """클라이언트 리소스를 안전하게 닫습니다."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def translate_batch(self, texts: list[str]) -> list[str]:
        from .base import is_japanese_original
        if self.tgt_lang != "ja":
            return await self._translate_batch_impl(texts)
        result = list(texts)
        english, other = [], []
        for index, text in enumerate(texts):
            if is_japanese_original(text):
                continue
            if (self.src_lang != "en" and re.search(r"[A-Za-z]", text)
                    and not re.search(r"[가-힣ぁ-んァ-ン一-龯]", text)):
                english.append(index)
            else:
                other.append(index)
        if english:
            foreign = OllamaTranslationEngine(base_url=self.base_url, model=self.model,
                timeout_seconds=self.timeout_seconds, src_lang="en", tgt_lang="ja")
            # Reuse the owning engine's transport without changing shared language state.
            foreign._chat = self._chat
            values = await foreign._translate_batch_impl([texts[i] for i in english])
            for index, value in zip(english, values):
                result[index] = value
        if other:
            values = await self._translate_batch_impl([texts[i] for i in other])
            for index, value in zip(other, values):
                result[index] = value
        return result

    async def _translate_batch_impl(self, texts: list[str]) -> list[str]:
        if not texts:
            return []

        # 대사 내 줄바꿈을 공백으로 단일화하여 프롬프트 내에 번호 없는 유령 줄이 생기지 않도록 방지합니다.
        sanitized_texts = [re.sub(r"\s+", " ", t).strip() for t in texts]
        lines = [f"{i}|{text}" for i, text in enumerate(sanitized_texts)]
        user_message_lines = "\n".join(lines)
        glossary_rule = format_translation_glossary(self.glossary, texts)
        n = len(texts)

        # 모델명이 TranslateGemma인 경우, 공식 가이드라인에 최적화된 단일 User 프롬프트와 온도를 적용합니다.
        if "translategemma" in self.model.lower():
            japanese_rules = (
                "The Japanese output must not contain Hangul. Transliterate Korean names, places, "
                "and unknown proper nouns into Katakana, and use neighboring lines to infer ambiguous short words. "
                "Do not replace address terms like '오빠' with specific character names unless explicitly written. "
                "Translate '오빠' naturally as 'オッパ' or 'お兄さん'. "
            ) if self.tgt_lang == "ja" else ""
            prompt = (
                f"You are a professional {self.src_name} ({self.src_lang}) to {self.tgt_name} ({self.tgt_lang}) subtitle translator.\n"
                f"The input has {n} subtitle lines, numbered exactly from 0 to {n-1}.\n"
                f"CRITICAL RULES:\n"
                f"1. Output EXACTLY {n} lines in 'number|translated_text' format, with one line per number from 0 to {n-1}.\n"
                f"2. NEVER merge two numbers into one. NEVER split one number into two. NEVER skip or renumber any line.\n"
                f"3. If a sentence is split or incomplete across multiple lines, translate each line piece as an incomplete fragment so it continues on the next line! Do NOT combine them into a single number.\n"
                f"4. The broadcast may switch languages: translate each line from its actual language and preserve lines already in {self.tgt_name}. Never omit foreign dialogue.\n"
                f"{japanese_rules}\n"
                f"{glossary_rule}\n"
                f"5. Produce only the translated lines, without any additional explanations or commentary.\n\n"
                f"Subtitles to translate:\n"
                f"{user_message_lines}"
            )
            payload = {
                "model": self.model,
                "stream": False,
                "think": False,
                "keep_alive": "30m",
                "messages": [
                    {"role": "user", "content": prompt}
                ],
                "options": {
                    "temperature": 0.1,
                    "num_ctx": 8192,
                    "num_predict": 4096,
                },
            }
        else:
            system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
                src_name=self.src_name,
                tgt_name=self.tgt_name,
            )
            if glossary_rule:
                system_prompt += f"8. {glossary_rule.strip()}\n"
            user_message = USER_TEMPLATE.format(
                src_name=self.src_name,
                tgt_name=self.tgt_name,
                lines=user_message_lines,
            )
            payload = {
                "model": self.model,
                "stream": False,
                "think": False,
                "keep_alive": "30m",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                "options": {
                    "temperature": 0.2,
                    "top_p": 0.95,
                    "top_k": 64,
                    "num_ctx": 8192,
                    "num_predict": 4096,
                },
            }

        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = await self._chat(payload)
                return self._parse_response(response, texts)
            except FatalTranslationError:
                # 인증 실패·과금 차단은 되풀이해도 풀리지 않습니다.
                raise
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Ollama 번역 재시도 %s/3 실패: %s",
                    attempt + 1,
                    exc,
                )

        # 이진 분할 재시도는 응답 줄 수 누락(ValueError)에만 적용합니다.
        # 연결 거부·타임아웃·404(모델 미설치)까지 재귀 분할하면 50줄 배치가
        # 297회 HTTP 호출로 폭주해 상위 fallback 으로 넘어가지 못합니다.
        is_missing_line_error = (
            isinstance(last_error, ValueError)
            and "번역 응답 누락 행 감지" in str(last_error)
        )
        if len(texts) > 1 and is_missing_line_error:
            logger.info("Ollama 배치 번역 분할 재시도: %d개 -> 2개 하위 배치", len(texts))
            mid = len(texts) // 2
            left = await self._translate_batch_impl(texts[:mid])
            right = await self._translate_batch_impl(texts[mid:])
            return left + right

        assert last_error is not None
        raise last_error

    async def _chat(self, payload: dict[str, Any]) -> str:
        client = self._get_client()
        response = await client.post(f"{self.base_url}/api/chat", json=payload)

        if response.status_code == 404 and "not found" in response.text.lower():
            raise ValueError(
                f"Ollama 모델 `{self.model}` 이 설치되어 있지 않습니다. "
                f"`ollama pull {self.model}` 을 먼저 실행하세요."
            )

        response.raise_for_status()
        payload = response.json()
        message = payload.get("message") or {}
        content = str(message.get("content") or "").strip()
        if not content:
            raise RuntimeError("Ollama 응답이 비어 있습니다.")
        return content

    def _parse_response(self, response: str, original_texts: list[str]) -> list[str]:
        """Ollama 응답에서 자막 텍스트 추출"""
        cleaned = response.strip()
        cleaned = re.sub(r"^```(?:text)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

        results = [""] * len(original_texts)

        # 파이프(번호|대사) 형식이 하나라도 있으면 파이프만 엔트리 시작으로 인정합니다.
        # 그렇지 않으면 멀티라인 번역의 둘째 줄이 "10:00に出発" 나 "3.5倍" 처럼 숫자와
        # 콜론·점으로 시작할 때 10번·3번 자막으로 오인해 기존 번역을 덮어씁니다.
        pipe_pattern = re.compile(r"^(\d+)\|(.*)$")
        fallback_pattern = re.compile(r"^(\d+)[.:]\s+(.*)$")
        has_pipe_entries = any(
            pipe_pattern.match(line.strip()) for line in cleaned.splitlines()
        )
        entry_pattern = pipe_pattern if has_pipe_entries else fallback_pattern
        current_idx: int | None = None
        current_lines: list[str] = []

        for line in cleaned.splitlines():
            line_str = line.strip()
            match = entry_pattern.match(line_str)
            if match:
                if current_idx is not None and 0 <= current_idx < len(results):
                    results[current_idx] = " ".join(current_lines).strip()
                idx_str = match.group(1)
                current_idx = int(idx_str) if idx_str and idx_str.isdigit() else None
                first_text = match.group(2).strip()
                current_lines = [first_text] if first_text else []
            else:
                if current_idx is not None and line_str:
                    current_lines.append(line_str)

        if current_idx is not None and 0 <= current_idx < len(results):
            results[current_idx] = " ".join(current_lines).strip()

        missing = [i for i, r in enumerate(results) if not r]
        if missing:
            raise ValueError(
                f"번역 응답 누락 행 감지 ({len(missing)}/{len(original_texts)}개 누락, missing={missing[:5]}): "
                f"응답 라인 수 불일치로 인한 오프셋 밀림을 방지하기 위해 재시도합니다."
            )

        return results
