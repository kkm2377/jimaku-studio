"""Google Cloud Translation Advanced v3 (NMT) 번역 엔진."""

from __future__ import annotations

import asyncio
from pathlib import Path

import google.auth
import httpx
from google.auth import impersonated_credentials
from google.oauth2 import service_account

from .base import FatalTranslationError, TranslationEngine

_SCOPES = ["https://www.googleapis.com/auth/cloud-translation"]
_CHARS_PER_REQUEST = 5000
_LINES_PER_REQUEST = 100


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


class GoogleCloudNmtEngine(TranslationEngine):
    """Google Cloud Translation Advanced v3 번역 엔진 (NMT)."""

    def __init__(
        self,
        *,
        project: str,
        credentials_path: str,
        src_lang: str,
        tgt_lang: str,
    ):
        project = (project or "").strip()
        if not project or not (credentials_path or "").strip():
            raise ValueError("Cloud Translation 프로젝트와 서비스 계정 파일을 설정하세요.")
        resolved_model, resolved_location = "general/nmt", "global"
        credentials, _ = google.auth.load_credentials_from_file(
            str(Path(credentials_path).expanduser()), scopes=_SCOPES
        )
        if not isinstance(credentials, (service_account.Credentials, impersonated_credentials.Credentials)):
            raise ValueError("Cloud Translation에는 서비스 계정 인증이 필요합니다.")
        if not (credentials.service_account_email or "").endswith(f"@{project}.iam.gserviceaccount.com"):
            raise ValueError("Cloud Translation 서비스 계정과 지정한 프로젝트가 다릅니다.")

        self.model = resolved_model
        self.location = resolved_location
        self._credentials = credentials.with_quota_project(None)
        parent = f"projects/{project}/locations/{resolved_location}"
        self._url = f"https://translation.googleapis.com/v3/{parent}:translateText"
        self._config = {
            "mimeType": "text/plain",
            "sourceLanguageCode": src_lang,
            "targetLanguageCode": tgt_lang,
            "model": f"{parent}/models/{resolved_model}",
        }
        self._auth_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(trust_env=False, timeout=30)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def translate_batch(self, texts: list[str]) -> list[str]:
        output = list(texts)
        max_lines, max_chars = _LINES_PER_REQUEST, _CHARS_PER_REQUEST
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
        from ..google_auth import before_google_request

        batch_contents = [texts[i] for i in indexes]
        target_url = self._url
        payload = {**self._config, "contents": batch_contents}
        headers: dict[str, str] = {}
        try:
            async with self._auth_lock:
                await asyncio.to_thread(
                    before_google_request, self._credentials, target_url, headers
                )
        except Exception as exc:
            raise CloudTranslationStoppedError(
                f"Cloud Translation 인증 갱신 실패 ({type(exc).__name__}) — "
                "인증 상태 및 계정을 확인하세요. 유료 API 우회 없이 중단합니다."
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
                "API 사용 한도 및 권한을 확인하세요. 유료 API 우회 없이 중단합니다."
            )
        try:
            body = response.json()
            translations = body.get("translations", []) if isinstance(body, dict) else []
        except ValueError:
            translations = []
        if len(translations) != len(indexes):
            raise CloudTranslationStoppedError("Cloud Translation 응답의 자막 개수가 요청과 다릅니다.")
        for index, translated in zip(indexes, translations, strict=True):
            text = translated.get("translatedText")
            if not isinstance(text, str) or not text.strip():
                raise CloudTranslationStoppedError("Cloud Translation이 빈 자막을 반환했습니다.")
            output[index] = text
