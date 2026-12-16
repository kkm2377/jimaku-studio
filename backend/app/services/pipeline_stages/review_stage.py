"""AI 교정 (KO STT correction & JA subtitle review) 파이프라인 단계 모듈."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import SequenceMatcher
from pathlib import Path

import srt

from ...config import settings
from ...utils.files import atomic_write_text
from ..glossary import format_review_glossary, parse_glossary, strip_glossary_targets
from ..review.factory import create_review_engine
from ..stt.postprocess import filter_junk_subtitles
from ...utils.srt_metadata import (
    extract_srt_metadata_lines as _extract_srt_meta_lines,
    strip_srt_metadata as _strip_srt_metadata_header,
)

logger = logging.getLogger(__name__)

# 교정 실패 시 원본을 그대로 게시하더라도(1.7.64), 호출자는 "교정 완료" 체크포인트를
# 찍지 않아야 다시 시도 때 교정을 재실행합니다. 반환값을 바꾸지 않고 사유를 모읍니다.
_review_skip_reasons: ContextVar[list[str] | None] = ContextVar("review_skip_reasons", default=None)


@contextmanager
def collect_review_skips():
    reasons: list[str] = []
    token = _review_skip_reasons.set(reasons)
    try:
        yield reasons
    finally:
        _review_skip_reasons.reset(token)


def _record_review_skip(reason: str) -> None:
    reasons = _review_skip_reasons.get()
    if reasons is not None:
        reasons.append(reason)

_NON_NAME_LABEL_PATTERN = re.compile(
    r"^(?:\d+(?:화|회|편)|개선판|최종|final|테스트|test|ocr\s*보강|타입\s*보정)$",
    re.IGNORECASE,
)
_KO_TEXT_PATTERN = re.compile(r"[^0-9A-Za-z가-힣]+")
_KO_WORD_PATTERN = re.compile(r"[가-힣]{2,12}")
_KO_NAME_SUFFIXES = ("오빠", "언니", "누나", "형", "님", "씨")


async def _close_review_engine(engine: object) -> None:
    close = getattr(engine, "aclose", None)
    if callable(close):
        try:
            await close()
        except Exception as exc:
            logger.warning("교정 엔진 HTTP 클라이언트 정리 실패: %s", exc)


async def _unload_session_ollama_review(
    session_cfg: dict,
    unload_ollama_fn: callable,
) -> None:
    if session_cfg.get("review_engine", settings.review_engine) == "ollama":
        await unload_ollama_fn(
            session_cfg.get("ollama_review_model", settings.ollama_review_model),
            session_cfg.get("ollama_base_url", settings.ollama_base_url),
        )


def _review_context_and_protected_terms(session_info: dict) -> tuple[str, list[str]]:
    """세션 힌트에 출연자 라벨과 용어집 원문을 고유명사 사전으로 결합합니다."""
    raw_hint = str(session_info.get("context_hint") or "").strip()
    # 한국어 교정 모델에는 일본어 표기가 필요 없으므로 용어집은 원문만 남깁니다.
    context_hint = strip_glossary_targets(raw_hint).strip()
    protected_terms: list[str] = []
    glossary_sources = [entry.source for entry in parse_glossary(raw_hint)]
    for raw_label in [*(session_info.get("labels") or []), *glossary_sources]:
        label = str(raw_label).strip().lstrip("#")
        if (
            len(label) < 2
            or len(label) > 20
            or _NON_NAME_LABEL_PATTERN.fullmatch(label)
            or label in protected_terms
        ):
            continue
        protected_terms.append(label)

    if protected_terms:
        context_hint = "\n".join(
            part for part in (
                context_hint,
                "정확한 고유명사(표기 변경 금지): " + ", ".join(protected_terms),
            ) if part
        )
    return context_hint, protected_terms


def _ja_review_context_hint(session_info: dict) -> str:
    context_hint = str(session_info.get("context_hint") or "").strip()
    glossary_rule = format_review_glossary(parse_glossary(context_hint))
    return "\n".join(part for part in (context_hint, glossary_rule) if part)


def _compact_ko_correction_text(text: str) -> str:
    return _KO_TEXT_PATTERN.sub("", text or "").casefold()


def _canonicalize_nearby_protected_terms(text: str, protected_terms: list[str]) -> str:
    """한 글자만 어긋난 알려진 한국어 이름을 보수적으로 원복합니다."""
    result = text
    for term in protected_terms:
        if not re.fullmatch(r"[가-힣]{2,8}", term) or term in result:
            continue
        for match in list(_KO_WORD_PATTERN.finditer(result)):
            token = match.group(0)
            stem = token
            suffix = ""
            for candidate_suffix in _KO_NAME_SUFFIXES:
                if token.endswith(candidate_suffix) and len(token) > len(candidate_suffix) + 1:
                    stem = token[:-len(candidate_suffix)]
                    suffix = candidate_suffix
                    break
            if len(stem) != len(term):
                continue
            # 두 글자 이름은 일반 단어와 우연히 한 글자만 겹칠 가능성이 높으므로
            # 존방님→존박님처럼 사람 호칭이 붙은 경우에만 자동 치환합니다.
            if len(term) == 2 and not suffix:
                continue
            differences = sum(left != right for left, right in zip(stem, term))
            if differences != 1 or stem[0] != term[0]:
                continue
            replacement = term + suffix
            result = result[:match.start()] + replacement + result[match.end():]
            break
    return result


def stabilize_ko_corrections(
    original_subtitles: list[srt.Subtitle],
    corrected_subtitles: list[srt.Subtitle],
    protected_terms: list[str],
) -> tuple[list[srt.Subtitle], int]:
    """AI가 교정 범위를 넘어 의미를 바꾼 줄을 원문으로 되돌립니다."""
    if len(original_subtitles) != len(corrected_subtitles):
        logger.warning(
            "[KO Correction Guard] 자막 수가 달라 AI 결과를 사용하지 않습니다: %d → %d",
            len(original_subtitles),
            len(corrected_subtitles),
        )
        return original_subtitles, len(original_subtitles)

    stabilized: list[srt.Subtitle] = []
    reverted = 0
    for original, corrected in zip(original_subtitles, corrected_subtitles):
        candidate = _canonicalize_nearby_protected_terms(
            corrected.content.strip(),
            protected_terms,
        )
        source_compact = _compact_ko_correction_text(original.content)
        candidate_compact = _compact_ko_correction_text(candidate)
        missing_known_term = any(
            term in original.content and term not in candidate
            for term in protected_terms
        )
        similarity = SequenceMatcher(None, source_compact, candidate_compact).ratio()
        semantic_drift = (
            min(len(source_compact), len(candidate_compact)) >= 6
            and similarity < 0.35
        )
        if not candidate_compact or missing_known_term or semantic_drift:
            candidate = original.content
            reverted += 1

        stabilized.append(srt.Subtitle(
            index=original.index,
            start=original.start,
            end=original.end,
            content=candidate,
        ))
    return stabilized, reverted


def _get_session_record(session_id: str) -> dict | None:
    try:
        from ...routers.recording import get_sessions
        sessions = get_sessions()
        record = sessions.get(session_id)
        return record if isinstance(record, dict) else None
    except Exception:
        return None


async def run_ko_correction_pipeline(
    session_id: str,
    ko_srt_path: Path,
    get_session_config_fn: callable,
    set_session_status_fn: callable,
    unload_ollama_fn: callable,
) -> Path:
    """
    한국어 STT 보정 파이프라인.

    STT 결과의 오인식(동음이의어, 고유명사 등)을 AI가 보정합니다.
    보정된 SRT로 원본을 덮어씁니다.
    """
    session_cfg = get_session_config_fn(session_id)

    context_hint = ""
    protected_terms: list[str] = []
    original_content = ko_srt_path.read_text(encoding="utf-8")
    original_meta_lines = _extract_srt_meta_lines(original_content)
    original_subs = list(srt.parse(_strip_srt_metadata_header(original_content)))
    session_record = _get_session_record(session_id)
    if session_record:
        context_hint, protected_terms = _review_context_and_protected_terms(
            session_record
        )

    def on_status(status: str, detail: str):
        set_session_status_fn(session_id, status, detail)

    engine = None
    try:
        engine = create_review_engine(session_cfg, stage="ko_correction")
        corrected_path = await engine.correct_ko_srt(
            ko_srt_path=ko_srt_path,
            output_path=ko_srt_path,
            context_hint=context_hint,
            batch_size=int(session_cfg.get("review_batch_size", settings.review_batch_size)),
            on_status=on_status,
        )
    except Exception as exc:
        logger.warning(f"[{session_id}] 한국어 AI 교정 실패, 원본 STT 자막 유지: {exc}")
        _record_review_skip(f"한국어 AI 교정 실패: {exc}")
        atomic_write_text(ko_srt_path, original_content)
        corrected_path = ko_srt_path
    finally:
        await _close_review_engine(engine)
        await _unload_session_ollama_review(session_cfg, unload_ollama_fn)

    try:
        corrected_content = corrected_path.read_text(encoding="utf-8")
        corrected_subs = list(srt.parse(_strip_srt_metadata_header(corrected_content)))
        if len(corrected_subs) != len(original_subs):
            # 개수가 다르면 아래에서 교정 결과를 통째로 버립니다. 건너뜀으로 기록해야
            # .corrected 가 찍히지 않고 다시 시도 때 교정을 재실행합니다.
            _record_review_skip(
                f"한국어 AI 교정 결과 개수 불일치 {len(original_subs)}→{len(corrected_subs)}"
            )
        corrected_subs, reverted_count = stabilize_ko_corrections(
            original_subs,
            corrected_subs,
            protected_terms,
        )
        if reverted_count:
            logger.warning(
                f"[{session_id}] 한국어 의미 변형 방지: AI 교정 {reverted_count}줄 원문 복원"
            )
        before_count = len(corrected_subs)
        corrected_subs = filter_junk_subtitles(
            corrected_subs,
            remove_consecutive_duplicates=3,
            remove_sequential_numbers=4,
        )
        after_count = len(corrected_subs)

        if after_count != before_count:
            logger.info(
                f"[{session_id}] 한국어 보정 후 정크 2차 필터: "
                f"{before_count} → {after_count}개 ({before_count - after_count}개 제거)"
            )
        body = srt.compose(corrected_subs)
        if original_meta_lines:
            body = "\n".join(original_meta_lines) + "\n\n" + body
        atomic_write_text(corrected_path, body)
    except Exception as e:
        logger.warning(f"[{session_id}] 한국어 보정 안전 검사 실패, 원문 복원: {e}")
        _record_review_skip(f"한국어 보정 안전 검사 실패: {e}")
        atomic_write_text(corrected_path, original_content)

    logger.info(f"[{session_id}] 한국어 보정 완료: {corrected_path.name}")
    return corrected_path


async def run_review_pipeline(
    session_id: str,
    ko_srt_path: Path,
    ja_srt_path: Path,
    get_session_config_fn: callable,
    set_session_status_fn: callable,
    unload_ollama_fn: callable,
    line_hints: list[dict[str, str]] | None = None,
) -> Path:
    """
    AI 교정 파이프라인 실행 (2-Phase).
    """
    session_cfg = get_session_config_fn(session_id)

    session_record = _get_session_record(session_id)
    context_hint = _ja_review_context_hint(session_record) if session_record else ""

    def on_status(status: str, detail: str):
        set_session_status_fn(session_id, status, detail)

    original_ja_content = ja_srt_path.read_text(encoding="utf-8")
    try:
        evidence_dir = settings.stt_diagnostics_dir / f"{session_id}_cc_hybrid"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(evidence_dir / "translated.ja.srt", original_ja_content)
    except Exception as exc:
        logger.warning("[%s] 교정 전 번역본 진단 사본 저장 실패(계속 진행): %s", session_id, exc)
    engine = None
    try:
        engine = create_review_engine(session_cfg, stage="ja_review")
        reviewed_path = await engine.review_srt_file(
            ko_srt_path=ko_srt_path,
            ja_srt_path=ja_srt_path,
            output_path=ja_srt_path,
            context_hint=context_hint,
            batch_size=int(session_cfg.get("review_batch_size", settings.review_batch_size)),
            on_status=on_status,
            line_hints=line_hints,
        )
    except Exception as exc:
        logger.warning(f"[{session_id}] 일본어 AI 교정 실패, 원본 번역 자막 유지: {exc}")
        _record_review_skip(f"일본어 AI 교정 실패: {exc}")
        atomic_write_text(ja_srt_path, original_ja_content)
        reviewed_path = ja_srt_path
    finally:
        await _close_review_engine(engine)
        await _unload_session_ollama_review(session_cfg, unload_ollama_fn)

    set_session_status_fn(session_id, "reviewing", f"AI 교정 완료, 품질 검사 대기: {reviewed_path.name}")
    return reviewed_path


async def run_ja_only_review_pipeline(
    session_id: str,
    ja_srt_path: Path,
    get_session_config_fn: callable,
    set_session_status_fn: callable,
    unload_ollama_fn: callable,
) -> Path:
    """일본어 음성을 일본어 자막으로 만든 결과를 번역 원문 없이 교정합니다."""
    session_cfg = get_session_config_fn(session_id)

    session_record = _get_session_record(session_id)
    context_hint = _ja_review_context_hint(session_record) if session_record else ""

    def on_status(status: str, detail: str):
        set_session_status_fn(session_id, status, detail)

    original_ja_content = ja_srt_path.read_text(encoding="utf-8")
    engine = None
    try:
        engine = create_review_engine(session_cfg, stage="ja_only_review")
        if not hasattr(engine, "review_srt_file_ja_only"):
            logger.warning("[%s] 현재 교정 엔진은 일본어 단독 교정을 지원하지 않습니다.", session_id)
            _record_review_skip("일본어 단독 교정 미지원 엔진")
            return ja_srt_path
        reviewed_path = await engine.review_srt_file_ja_only(
            ja_srt_path=ja_srt_path,
            output_path=ja_srt_path,
            context_hint=context_hint,
            batch_size=int(session_cfg.get("review_batch_size", settings.review_batch_size)),
            on_status=on_status,
        )
    except Exception as exc:
        logger.warning(f"[{session_id}] 일본어 단독 AI 교정 실패, 원본 자막 유지: {exc}")
        _record_review_skip(f"일본어 단독 AI 교정 실패: {exc}")
        atomic_write_text(ja_srt_path, original_ja_content)
        reviewed_path = ja_srt_path
    finally:
        await _close_review_engine(engine)
        await _unload_session_ollama_review(session_cfg, unload_ollama_fn)
    set_session_status_fn(
        session_id,
        "reviewing",
        f"일본어 단독 교정 완료, 품질 검사 대기: {reviewed_path.name}",
    )
    return reviewed_path
