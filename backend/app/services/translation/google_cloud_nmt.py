"""Google Cloud Translation Advanced v3 (Translation LLM / NMT / Adaptive MT) 번역 엔진."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import google.auth
import httpx
from google.auth import impersonated_credentials
from google.oauth2 import service_account

from ..glossary import GlossaryEntry, relevant_glossary
from .base import FatalTranslationError, TranslationEngine

logger = logging.getLogger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/cloud-translation"]
_CHARS_PER_REQUEST = 5000
_LINES_PER_REQUEST = 100
_ADAPTIVE_CHARS_PER_REQUEST = 3000
_ADAPTIVE_LINES_PER_REQUEST = 25
_ADAPTIVE_MAX_PAIRS = 20
_SUPPORTED_MODELS = frozenset({"general/translation-llm", "general/nmt"})


class CloudTranslationStoppedError(FatalTranslationError):
    """Free Trial 만료·크레딧 소진·인증 실패 시 우회 없이 즉시 중단하는 오류."""


def _extract_google_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        status = str(err.get("status") or "").strip()
        message = str(err.get("message") or "").strip()
        combined = f"{status}: {message}" if status and message else (message or status)
        if combined:
            return combined[:240]
    return f"HTTP {response.status_code}"


def _resolve_model_and_location(model: str | None, location: str | None) -> tuple[str, str]:
    resolved_model = (model or "general/translation-llm").strip()
    if resolved_model not in _SUPPORTED_MODELS:
        raise ValueError(
            f"지원하지 않는 Cloud Translation 모델입니다: {resolved_model!r}"
        )
    raw_loc = (location or "").strip()
    if resolved_model == "general/translation-llm":
        resolved_loc = "us-central1" if not raw_loc or raw_loc == "global" else raw_loc
    else:
        resolved_loc = raw_loc or "global"
    return resolved_model, resolved_loc


class GoogleCloudNmtEngine(TranslationEngine):
    """Google Cloud Translation Advanced v3 번역 엔진 (Translation LLM · NMT · Adaptive MT)."""

    def __init__(
        self,
        *,
        project: str,
        credentials_path: str,
        src_lang: str,
        tgt_lang: str,
        model: str | None = None,
        location: str | None = None,
        glossary: list[GlossaryEntry] | None = None,
        adaptive_glossary_enabled: bool | None = None,
    ):
        project = (project or "").strip()
        if not project or not (credentials_path or "").strip():
            raise ValueError("Cloud Translation 프로젝트와 서비스 계정 파일을 설정하세요.")
        resolved_model, resolved_location = _resolve_model_and_location(model, location)
        credentials, _ = google.auth.load_credentials_from_file(
            str(Path(credentials_path).expanduser()), scopes=_SCOPES
        )
        if not isinstance(credentials, (service_account.Credentials, impersonated_credentials.Credentials)):
            raise ValueError("Cloud Translation에는 서비스 계정 인증이 필요합니다.")
        if not (credentials.service_account_email or "").endswith(f"@{project}.iam.gserviceaccount.com"):
            raise ValueError("Cloud Translation 서비스 계정과 지정한 프로젝트가 다릅니다.")

        self.model = resolved_model
        self.location = resolved_location
        self._src_lang = src_lang
        self._tgt_lang = tgt_lang
        self._glossary = list(glossary or [])
        self._adaptive_glossary_enabled = (
            True if adaptive_glossary_enabled is None else bool(adaptive_glossary_enabled)
        )
        self._credentials = credentials.with_quota_project(None)
        parent = f"projects/{project}/locations/{resolved_location}"
        self._url = f"https://translation.googleapis.com/v3/{parent}:translateText"
        self._adaptive_url = f"https://translation.googleapis.com/v3/{parent}:adaptiveMtTranslate"
        self._config = {
            "mimeType": "text/plain",
            "sourceLanguageCode": src_lang,
            "targetLanguageCode": tgt_lang,
            "model": f"{parent}/models/{resolved_model}",
        }
        self._auth_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(timeout=30)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _use_adaptive_for_glossary(self) -> bool:
        return (
            self._adaptive_glossary_enabled
            and self.model == "general/translation-llm"
            and bool(self._glossary)
        )

    async def translate_batch(self, texts: list[str]) -> list[str]:
        output = list(texts)
        adaptive_capable = self._use_adaptive_for_glossary()
        max_lines = _ADAPTIVE_LINES_PER_REQUEST if adaptive_capable else _LINES_PER_REQUEST
        max_chars = _ADAPTIVE_CHARS_PER_REQUEST if adaptive_capable else _CHARS_PER_REQUEST

        indexes: list[int] = []
        size = 0
        for index, line in enumerate(texts):
            if not line.strip():
                continue
            if len(line) > _CHARS_PER_REQUEST:
                raise ValueError("Cloud Translation 자막 한 줄이 5,000자를 넘습니다.")
            if indexes and (len(indexes) >= max_lines or size + len(line) > max_chars):
                await self._translate_lines(texts, output, indexes)
                indexes = []
                size = 0
            indexes.append(index)
            size += len(line)
        if indexes:
            await self._translate_lines(texts, output, indexes)
        return output

    async def _translate_lines(self, texts: list[str], output: list[str], indexes: list[int]) -> None:
        from google.auth.transport.requests import Request

        batch_contents = [texts[i] for i in indexes]
        matched_glossary = (
            relevant_glossary(self._glossary, batch_contents)
            if self._use_adaptive_for_glossary()
            else []
        )
        if matched_glossary:
            target_url = self._adaptive_url
            pairs = [
                {"sourceSentence": entry.source, "targetSentence": entry.target}
                for entry in matched_glossary[:_ADAPTIVE_MAX_PAIRS]
            ]
            # Adaptive MT API 규칙: referenceSentencePairLists 길이는 content 길이와 반드시 일치해야 합니다.
            payload = {
                "content": batch_contents,
                "referenceSentenceConfig": {
                    "sourceLanguageCode": self._src_lang,
                    "targetLanguageCode": self._tgt_lang,
                    "referenceSentencePairLists": [
                        {"referenceSentencePairs": pairs} for _ in batch_contents
                    ],
                },
            }
        else:
            target_url = self._url
            payload = {**self._config, "contents": batch_contents}

        headers: dict[str, str] = {}
        try:
            async with self._auth_lock:
                await asyncio.to_thread(
                    self._credentials.before_request, Request(), "POST", target_url, headers
                )
        except Exception as exc:
            raise CloudTranslationStoppedError(
                f"Cloud Translation 인증 갱신 실패 ({type(exc).__name__}) — "
                "인증 상태 또는 Free Trial 계정을 확인하세요. 유료 API 우회 없이 중단합니다."
            ) from exc

        try:
            response = await self._client.post(target_url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise CloudTranslationStoppedError(
                f"Cloud Translation 네트워크 요청 실패 ({type(exc).__name__}) — "
                "유료 API 우회 없이 중단합니다."
            ) from exc

        if response.status_code >= 400:
            detail = _extract_google_error_detail(response)
            raise CloudTranslationStoppedError(
                f"Cloud Translation 요청 실패 (HTTP {response.status_code}): {detail} — "
                "Free Trial 만료·크레딧 소진 또는 권한을 확인하세요. 유료 API 우회 없이 중단합니다."
            )
        # 200 응답은 이미 청구된 호출입니다. 검증 오류로 중단하더라도 글자 수는 먼저 기록합니다.
        try:
            body = response.json()
            translations = body.get("translations", []) if isinstance(body, dict) else []
        except ValueError:
            translations = []
        output_chars = sum(
            len(item["translatedText"])
            for item in translations
            if isinstance(item, dict) and isinstance(item.get("translatedText"), str)
        )
        try:
            from ..gcp_lifecycle import record_gcp_translation_usage

            record_gcp_translation_usage(
                input_chars=sum(len(item) for item in batch_contents),
                output_chars=output_chars,
                model=self.model,
                adaptive=bool(matched_glossary),
            )
        except Exception as exc:
            logger.warning("Cloud Translation 사용량 기록 실패(번역은 계속합니다): %s", exc)

        if len(translations) != len(indexes):
            raise CloudTranslationStoppedError("Cloud Translation 응답의 자막 개수가 요청과 다릅니다.")
        for index, translated in zip(indexes, translations, strict=True):
            text = translated.get("translatedText")
            if not isinstance(text, str) or not text.strip():
                raise CloudTranslationStoppedError("Cloud Translation이 빈 자막을 반환했습니다.")
            output[index] = text
