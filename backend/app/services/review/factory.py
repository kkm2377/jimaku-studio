"""AI 교정 엔진 팩토리 및 상태 헬퍼"""

from __future__ import annotations

import logging
import uuid

from ...config import settings

logger = logging.getLogger(__name__)


def is_review_pipeline_enabled(config: dict | None = None) -> bool:
    """현재 설정 기준으로 AI 교정 단계를 실행할지 판정합니다."""
    enabled = config.get("review_enabled", settings.review_enabled) if config else settings.review_enabled
    return bool(enabled)


def get_review_engine_label() -> str:
    """UI/로그용 교정 엔진 라벨을 반환합니다."""
    if not settings.review_enabled:
        return ""
    if settings.review_engine == "opencode_go":
        ja_model = settings.opencode_go_review_model
        ko_model = (settings.opencode_go_ko_review_model or ja_model).strip()
        if ko_model != ja_model:
            return f"KO:{ko_model} / JA:{ja_model} (OpenCode Go)"
        return f"{ja_model} (OpenCode Go)"
    return f"{settings.ollama_review_model} (로컬)"


def _resolve_engine_name(session_value, server_value: str, label: str) -> str:
    """호출자가 명시적으로 준 값을 따르되, 서버 설정과 다르면 로그로 남깁니다.

    번역과 같은 층 구조입니다. 호출자가 명시적으로 준 값(예: 넷플릭스 "로컬"
    모드)은 존중하고, 녹음 세션 스냌샷의 낡은 값은 파이프라인 층에서 서버
    설정으로 갱신합니다.
    """
    session_value = (session_value or "").strip()
    if session_value and session_value != server_value:
        logger.info(
            "%s 엔진: %s (서버 설정은 %r)",
            label, session_value, server_value,
        )
    return session_value or server_value


def create_review_engine(config: dict | None = None, *, stage: str = "ja_review"):
    """설정에 맞는 AI 교정 엔진(로컬 Ollama 또는 OpenCode Go) 인스턴스를 생성합니다."""
    config = config or {}
    requested = config.get("review_engine", settings.review_engine)
    if requested not in {"ollama", "opencode_go"}:
        requested = "ollama"
    review_engine = _resolve_engine_name(requested, settings.review_engine, "AI 교정")
    if review_engine == "opencode_go":
        from .opencode_go import OpenCodeGoReviewEngine

        base_model = config.get("opencode_go_review_model", settings.opencode_go_review_model)
        if stage == "ko_correction":
            ko_override = (
                config.get("opencode_go_ko_review_model")
                or settings.opencode_go_ko_review_model
                or ""
            ).strip()
            selected_model = ko_override or base_model
        else:
            selected_model = base_model

        explicit_session = (config.get("opencode_go_session_id") or "").strip()
        session_id = explicit_session or f"jimaku-{stage}-{uuid.uuid4().hex[:12]}"

        engine = OpenCodeGoReviewEngine(
            api_key=config.get("opencode_go_api_key", settings.opencode_go_api_key),
            base_url=config.get("opencode_go_base_url", settings.opencode_go_base_url),
            model=selected_model,
            timeout_seconds=config.get("opencode_go_timeout_seconds", settings.opencode_go_timeout_seconds),
            session_id=session_id,
        )
        logger.info("AI 교정 엔진: OpenCode Go (%s, stage=%s)", engine.model, stage)
        return engine

    timeout_seconds = config.get("ollama_timeout_seconds", settings.ollama_timeout_seconds)

    from .ollama import OllamaReviewEngine
    engine = OllamaReviewEngine(
        base_url=config.get("ollama_base_url", settings.ollama_base_url),
        model=config.get("ollama_review_model", settings.ollama_review_model),
        timeout_seconds=timeout_seconds,
    )
    logger.info("AI 교정 엔진: 로컬 Ollama (%s)", engine.model)
    return engine
