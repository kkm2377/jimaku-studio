"""Google Cloud Speech-to-Text V2 (Chirp 3) 기반 전사 엔진."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

import google.auth
import httpx
import srt
from google.auth import impersonated_credentials
from google.oauth2 import service_account

from ..audio import extract_audio_segment, get_audio_duration
from .base import DetectedTranscription, STTEngine
from .word_cues import _offset_seconds, _words_to_subtitles as _group_word_cues

logger = logging.getLogger(__name__)

_SLICE_SECONDS = 55
_REGION = "us"
_LANGUAGE_CODES = {"ko": "ko-KR", "ja": "ja-JP", "en": "en-US", "zh": "cmn-Hans-CN"}
_AUTH_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
# 일시 오류만 다시 시도한다. 인증·권한(401/403)과 잘못된 요청(400)은 바로 멈춘다.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_RETRY_BACKOFF_SECONDS = (2.0, 5.0)


class CloudSpeechStoppedError(RuntimeError):
    """Free Trial 만료·권한 부족·인증 실패 시 유료 API 우회 없이 즉시 중단하는 오류."""


def _words_to_subtitles(words: list[dict[str, Any]], *, language: str) -> list[srt.Subtitle]:
    try:
        return _group_word_cues(words, language=language)
    except ValueError as exc:
        raise CloudSpeechStoppedError(
            "Cloud Speech 단어 타임스탬프에서 유효한 자막을 만들지 못했습니다."
        ) from exc


def _extract_speech_error_detail(response: httpx.Response) -> str:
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


class GoogleCloudSpeechEngine(STTEngine):
    """서비스 계정 JSON 및 서비스 계정 가장 ADC를 지원하는 Speech-to-Text V2 엔진."""

    model = "chirp_3"

    def __init__(self, credentials_path: str, project: str = ""):
        self.credentials_path = (credentials_path or "").strip()
        self.project = (project or "").strip()

    async def transcribe(
        self, audio_path: Path, context_hint: str = "", language: str = "ko"
    ) -> list[srt.Subtitle]:
        return (await self._recognize(audio_path, language)).subtitles

    async def transcribe_with_language_detection(
        self, audio_path: Path, context_hint: str = ""
    ) -> DetectedTranscription:
        return await self._recognize(audio_path, "auto")

    def _load_credentials(self):
        if not self.credentials_path:
            raise ValueError("GOOGLE_CLOUD_SPEECH_CREDENTIALS 또는 Translation 인증 설정이 필요합니다.")
        cred_file = Path(self.credentials_path).expanduser()
        if not cred_file.is_file():
            raise ValueError(f"Cloud Speech 인증 파일을 찾을 수 없습니다: {cred_file}")
        credentials, detected_project = google.auth.load_credentials_from_file(
            str(cred_file), scopes=_AUTH_SCOPES
        )
        if not isinstance(
            credentials, (service_account.Credentials, impersonated_credentials.Credentials)
        ):
            raise ValueError("Cloud Speech에는 서비스 계정 또는 가장 인증이 필요합니다.")
        sa_email = getattr(credentials, "service_account_email", "") or ""
        project = self.project or (getattr(credentials, "project_id", None) or detected_project or "")
        if not project and sa_email.endswith(".iam.gserviceaccount.com") and "@" in sa_email:
            domain = sa_email.split("@", 1)[1]
            project = domain.removesuffix(".iam.gserviceaccount.com")
        if not project:
            raise ValueError("Cloud Speech 프로젝트 ID를 확인할 수 없습니다.")
        if sa_email and not sa_email.endswith(f"@{project}.iam.gserviceaccount.com"):
            raise ValueError("Cloud Speech 서비스 계정과 지정한 프로젝트가 다릅니다.")
        return credentials.with_quota_project(None), project

    @staticmethod
    def _record_usage(seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            from ..gcp_lifecycle import record_gcp_speech_usage

            record_gcp_speech_usage(seconds)
        except Exception:
            # 기록이 실패하면 크레딧 가드가 실제보다 여유 있게 보이므로 반드시 알린다.
            logger.warning("Cloud Speech 사용량 원장 기록 실패 (%.0f초)", seconds, exc_info=True)

    @staticmethod
    async def _post_with_retry(
        client: httpx.AsyncClient,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        on_possibly_billed: Callable[[], None] | None = None,
    ) -> httpx.Response:
        """일시 오류(429/5xx, 전송 오류)만 횟수를 제한해 다시 시도합니다."""
        attempt = 0
        while True:
            try:
                response = await client.post(endpoint, headers=headers, json=payload)
            except httpx.TransportError as exc:
                # 읽기 시간 초과는 서버가 이미 처리했을 수 있어 과금될 수 있다.
                if isinstance(exc, httpx.ReadTimeout) and on_possibly_billed:
                    on_possibly_billed()
                if attempt >= len(_RETRY_BACKOFF_SECONDS):
                    raise CloudSpeechStoppedError(
                        f"Cloud Speech 네트워크 요청 실패 ({type(exc).__name__})."
                    ) from exc
            except httpx.HTTPError as exc:
                raise CloudSpeechStoppedError(
                    f"Cloud Speech 네트워크 요청 실패 ({type(exc).__name__})."
                ) from exc
            else:
                if response.status_code not in _RETRYABLE_STATUS or attempt >= len(_RETRY_BACKOFF_SECONDS):
                    return response
            delay = _RETRY_BACKOFF_SECONDS[attempt]
            attempt += 1
            logger.warning("Cloud Speech 일시 오류, %.0f초 뒤 재시도 (%d회째)", delay, attempt)
            await asyncio.sleep(delay)

    async def _recognize(self, audio_path: Path, language: str) -> DetectedTranscription:
        credentials, project = await asyncio.to_thread(self._load_credentials)

        duration = await get_audio_duration(audio_path)
        if duration is None or not math.isfinite(duration) or duration <= 0:
            raise ValueError("Cloud Speech로 전사할 오디오의 길이를 확인할 수 없습니다.")

        endpoint = (
            f"https://{_REGION}-speech.googleapis.com/v2/projects/{project}"
            f"/locations/{_REGION}/recognizers/_:recognize"
        )
        language_codes = ["auto" if language == "auto" else _LANGUAGE_CODES.get(language, language)]
        config = {
            "autoDecodingConfig": {},
            "languageCodes": language_codes,
            "model": self.model,
            "features": {"enableWordTimeOffsets": True, "enableAutomaticPunctuation": True},
        }
        words = []
        languages: Counter[str] = Counter()

        from google.auth.transport.requests import Request

        billed_seconds = 0.0
        try:
            auth_lock = asyncio.Lock()
            async with httpx.AsyncClient(timeout=90) as client:
                with TemporaryDirectory(prefix="jimaku-speech-") as workdir:
                    wav = Path(workdir) / "slice.wav"
                    for offset in range(0, math.ceil(duration), _SLICE_SECONDS):
                        await extract_audio_segment(
                            audio_path, wav, offset, min(_SLICE_SECONDS, duration - offset)
                        )
                        headers: dict[str, str] = {}
                        try:
                            async with auth_lock:
                                await asyncio.to_thread(
                                    credentials.before_request, Request(), "POST", endpoint, headers
                                )
                        except Exception as exc:
                            raise CloudSpeechStoppedError(
                                f"Cloud Speech 인증 갱신 실패 ({type(exc).__name__}) — "
                                "Free Trial 계정과 IAM 권한을 확인하세요."
                            ) from exc

                        payload = {
                            "config": config,
                            "content": base64.b64encode(wav.read_bytes()).decode("ascii"),
                        }
                        slice_seconds = min(_SLICE_SECONDS, duration - offset)

                        def add_lost_attempt(seconds: float = slice_seconds) -> None:
                            nonlocal billed_seconds
                            billed_seconds += seconds

                        response = await self._post_with_retry(
                            client, endpoint, headers, payload, add_lost_attempt
                        )
                        if response.status_code < 400:
                            # 성공 응답만 과금된다. 이후 파싱이 실패해도 기록한다.
                            billed_seconds += slice_seconds
                        else:
                            detail = _extract_speech_error_detail(response)
                            raise CloudSpeechStoppedError(
                                f"Cloud Speech 요청 실패 (HTTP {response.status_code}): {detail} — "
                                "speech.googleapis.com 활성화 및 Cloud Speech Client 권한을 확인하세요."
                            )

                        for result in response.json().get("results", []):
                            alternatives = result.get("alternatives", [])
                            if not alternatives:
                                continue
                            first = alternatives[0]
                            recognized_words = first.get("words", [])
                            if first.get("transcript", "").strip() and not recognized_words:
                                raise ValueError("Cloud Speech가 단어 타임스탬프를 반환하지 않았습니다.")
                            result_language = result.get("languageCode", "").split("-", 1)[0]
                            if result_language:
                                languages[result_language] += len(recognized_words)
                            for word in recognized_words:
                                words.append({
                                    "text": word["word"],
                                    "start_offset": offset + _offset_seconds(word.get("startOffset")),
                                    "end_offset": offset + _offset_seconds(word.get("endOffset")),
                                })
        finally:
            # 중간에 실패해도 이미 요청한 구간은 사용량 원장에 남긴다.
            self._record_usage(billed_seconds)

        detected = languages.most_common(1)[0][0] if languages else None
        cue_language = (detected or "ko") if language == "auto" else language
        subtitles = _words_to_subtitles(words, language=cue_language) if words else []
        return DetectedTranscription(subtitles, detected_language=detected)
