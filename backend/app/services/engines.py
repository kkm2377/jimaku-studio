"""The same hard mode boundary is enforced for readiness checks and actual execution."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import platform
from pathlib import Path
from urllib.parse import urlsplit

from ..config import settings
from .glossary import parse_glossary
from .openai_client import OpenAIError, probe_local_openai_models, validate_config
from .translation.ollama import OllamaTranslationEngine, get_ollama_models_status

NO_STT = "채팅 API만으로는 타임스탬프 자막 추출 불가 — 로컬 Whisper를 켜거나 기존 .srt 번역 모드를 사용하세요"
LOCAL_ONLY = "무료 로컬 AI에서는 외부 API를 호출하지 않습니다. 서버에서 JIMAKU_MODE=api를 명시해야 합니다."


def _installed(*packages):
    return all(importlib.util.find_spec(name) is not None for name in packages)


def _google_ready(project, credentials):
    return bool(project.strip() and credentials.strip() and Path(credentials).expanduser().is_file())


def _allow_remote():
    if settings.jimaku_mode != "api":
        raise ValueError(LOCAL_ONLY)


def _check_ollama():
    url = urlsplit(settings.ollama_base_url)
    if (url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("로컬 Ollama 주소는 127.0.0.1 또는 localhost여야 합니다.")


def _engine(engine, model, reason=""):
    return dict(engine=engine, model=model, ready=not reason, reason=reason)


def resolve_stt_engine(name: str | None = None) -> str:
    """Resolve STT_ENGINE='auto' to mlx on Apple Silicon or local faster-whisper elsewhere."""
    selected = settings.stt_engine if name is None else name
    if selected != "auto":
        return selected
    if platform.system() == "Darwin" and platform.machine().lower() in {"arm64", "aarch64"}:
        if _installed("mlx_whisper") or not _installed("faster_whisper"):
            return "mlx"
    return "local"


def _speech_status():
    name = resolve_stt_engine()
    if name == "google_cloud_speech":
        if settings.jimaku_mode != "api":
            return _engine(name, "chirp_3", LOCAL_ONLY)
        configured = _google_ready(settings.google_cloud_speech_project, settings.google_cloud_speech_credentials)
        return _engine(name, "chirp_3", "" if configured else NO_STT + " (Cloud STT 설정 필요)")
    if name == "none":
        return _engine(name, "", NO_STT)
    module = "mlx_whisper" if name == "mlx" else "faster_whisper"
    return _engine(name, settings.whisper_model_size, "" if _installed(module) else NO_STT)


def _text_status():
    name = settings.translation_engine
    if name == "ollama":
        translate, review = settings.ollama_translation_model, settings.ollama_review_model
        try:
            _check_ollama()
            info = get_ollama_models_status(settings.ollama_base_url, [translate, review], 2)
        except (ValueError, AttributeError, TypeError):
            return tuple(_engine(name, model, "Ollama 주소와 서버 설정을 확인하세요.") for model in (translate, review))

        def local(model):
            reason = "" if info["models"].get(model, {}).get("available") else (
                f"ollama pull {model}" if info["reachable"] else "Ollama 서버를 먼저 시작하세요."
            )
            return _engine(name, model, reason)
        return local(translate), local(review)

    if name == "openai":
        try:
            config = validate_config(settings)
        except OpenAIError as exc:
            stage = _engine(name, settings.openai_model, str(exc))
        else:
            reason = probe_local_openai_models(config)
            stage = _engine(name, config.model, reason)
        return stage, stage
    ready = _google_ready(settings.google_cloud_translation_project, settings.google_cloud_translation_credentials)
    reason = "" if ready else "Google Cloud Translation 프로젝트와 인증 파일을 설정하세요."
    return (
        _engine(name, "general/nmt", reason if settings.jimaku_mode == "api" else LOCAL_ONLY),
        _engine("none", "", "NMT에는 교정 모델이 없습니다."),
    )


def status():
    translation, review = _text_status()
    presets = []
    path = settings.data_dir / "presets.json"
    if path.is_file():
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(items, dict):
                presets = [
                    {"name": name, "description": hint}
                    for name, hint in items.items()
                    if isinstance(hint, str) and 0 < len(hint) <= 2000
                ]
        except (OSError, ValueError):
            pass
    return dict(mode=settings.jimaku_mode, stt=_speech_status(), translation=translation, review=review,
                demucs_ready=_installed("torch", "torchaudio", "soundfile", "demucs"),
                vad_ready=_installed("torch", "torchaudio", "soundfile"), presets=presets)


def signature(*, media, review):
    """Do not mix checkpoints across engines or switch providers on a retry."""
    selected = {"mode": settings.jimaku_mode, "translator": settings.translation_engine}
    if settings.translation_engine == "ollama":
        selected.update(url=settings.ollama_base_url, model=settings.ollama_translation_model)
        if review:
            selected["review"] = settings.ollama_review_model
    elif settings.translation_engine == "openai":
        selected.update(url=settings.openai_api_base_url, model=settings.openai_model)
    else:
        selected["project"] = settings.google_cloud_translation_project
    if media:
        resolved = resolve_stt_engine()
        selected["speech"] = resolved
        selected["speech_model"] = (settings.google_cloud_speech_project if resolved == "google_cloud_speech"
                                    else settings.whisper_model_size)
    return hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()


def speech():
    name = resolve_stt_engine()
    if name == "google_cloud_speech":
        _allow_remote()
        from .stt.google_cloud_speech import GoogleCloudSpeechEngine
        return GoogleCloudSpeechEngine(settings.google_cloud_speech_credentials, settings.google_cloud_speech_project)
    if name == "mlx":
        from .stt.whisper_mlx import WhisperMLXEngine
        return WhisperMLXEngine(settings.whisper_model_size)
    if name == "local":
        from .stt.whisper_local import WhisperLocalEngine
        return WhisperLocalEngine(settings.whisper_model_size)
    raise ValueError(NO_STT)


def translation(source, target, preset):
    args = dict(src_lang=source, tgt_lang=target, glossary=parse_glossary(preset))
    if settings.translation_engine == "ollama":
        _check_ollama()
        return OllamaTranslationEngine(base_url=settings.ollama_base_url, model=settings.ollama_translation_model,
                                       timeout_seconds=settings.ollama_timeout_seconds, **args)
    _allow_remote()
    if settings.translation_engine == "openai":
        from .translation.openai import OpenAITranslationEngine
        return OpenAITranslationEngine(settings, **args)
    if settings.translation_engine == "google_cloud_nmt":
        from .translation.google_cloud_nmt import GoogleCloudNmtEngine
        return GoogleCloudNmtEngine(project=settings.google_cloud_translation_project,
                                    credentials_path=settings.google_cloud_translation_credentials,
                                    src_lang=source, tgt_lang=target)
    raise ValueError("지원되지 않는 번역 엔진입니다.")


def reviewer():
    if settings.translation_engine == "ollama":
        _check_ollama()
        from .review.ollama import OllamaReviewEngine
        return OllamaReviewEngine(base_url=settings.ollama_base_url, model=settings.ollama_review_model,
                                  timeout_seconds=settings.ollama_timeout_seconds)
    _allow_remote()
    if settings.translation_engine == "openai":
        from .review.openai import OpenAIReviewEngine
        return OpenAIReviewEngine(settings)
    raise ValueError("교정 엔진이 없습니다.")
