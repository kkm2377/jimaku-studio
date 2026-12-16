"""번역 (Ko -> Ja) 파이프라인 단계 모듈."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from pathlib import Path

import srt

from ...config import settings
from ..glossary import GlossaryEntry
from ..stt.postprocess import (
    REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    find_consecutive_duplicate_run_positions,
    find_sequential_numeric_run_positions,
    find_stt_repeat_artifacts,
    is_unambiguous_hallucination_text,
)
from ..translation.base import TranslationEngine
from ...utils.srt_metadata import preserve_srt_metadata, strip_srt_metadata as _strip_srt_metadata_header

logger = logging.getLogger(__name__)


class SubtitleQualityError(RuntimeError):
    """완성본으로 노출하면 안 되는 자막 구조/번역 품질 오류."""


def _resolve_engine_name(session_value, server_value: str, label: str) -> str:
    """호출자가 명시적으로 준 값을 따르되, 서버 설정과 다르면 로그로 남깁니다.

    두 가지 요구가 충돌하므로 층을 나눕니다.

    * **호출자가 준 값은 존중**합니다. 넷플릭스·티빙 "로컬" 모드가 서버 전역
      설정에 물려 Gemini 로 바뀌면 UI 라벨과 실제 과금이 어긋납니다.
    * **녹음 세션의 스냅샷은 서버 설정으로 갱신**합니다. 스냅샷은 녹음
      시작 시점 값이라, 그 뒤 서버 설정을 바꿔도 이전 값이 이겨 조용히
      느린 엔진으로 도는 일이 실제로 있었습니다.

    그래서 이 함수는 "다르다면 말해라" 만 하고, 스냅샷 갱신은 파이프라인
    쪽에서 합니다. 조용히 느린 경로를 쓰는 것이 진단 불가능한 문제입니다.
    """
    session_value = (session_value or "").strip()
    if session_value and session_value != server_value:
        logger.info(
            "%s 엔진: %s (서버 설정은 %r)",
            label, session_value, server_value,
        )
    return session_value or server_value


def create_translation_engine(
    src_lang: str = "ko",
    tgt_lang: str = "ja",
    ko_srt_path: Path | None = None,
    config: dict | None = None,
    glossary: list[GlossaryEntry] | None = None,
) -> TranslationEngine:
    """지정된 번역 엔진을 생성합니다."""
    config = config or {}
    requested = config.get("translation_engine", settings.translation_engine)
    if requested not in {"ollama", "google_cloud_nmt", "opencode_go"}:
        logger.warning(
            "지원하지 않는 번역 엔진 %r — 서버 설정으로 정규화",
            requested,
        )
    translation_engine = _resolve_engine_name(
        requested, settings.translation_engine, "번역"
    )
    timeout_seconds = config.get("ollama_timeout_seconds", settings.ollama_timeout_seconds)
    if translation_engine == "google_cloud_nmt":
        from ..translation.google_cloud_nmt import GoogleCloudNmtEngine

        return GoogleCloudNmtEngine(
            project=settings.google_cloud_translation_project,
            credentials_path=settings.google_cloud_translation_credentials,
            src_lang=src_lang,
            tgt_lang=tgt_lang,
            model=settings.google_cloud_translation_model,
            location=settings.google_cloud_translation_location,
            glossary=glossary,
            adaptive_glossary_enabled=settings.google_cloud_translation_adaptive_glossary,
        )
    if translation_engine == "opencode_go":
        from ..translation.opencode_go import OpenCodeGoTranslationEngine

        engine = OpenCodeGoTranslationEngine(
            api_key=config.get("opencode_go_api_key", settings.opencode_go_api_key),
            base_url=config.get("opencode_go_base_url", settings.opencode_go_base_url),
            model=config.get("opencode_go_translation_model", settings.opencode_go_translation_model),
            timeout_seconds=config.get("opencode_go_timeout_seconds", settings.opencode_go_timeout_seconds),
            src_lang=src_lang,
            tgt_lang=tgt_lang,
            glossary=glossary,
            session_id=config.get("opencode_go_session_id", "jimaku-translation"),
        )
        logger.info("번역 엔진: OpenCode Go (%s)", engine.model)
        return engine

    from ..translation.ollama import OllamaTranslationEngine
    engine = OllamaTranslationEngine(
        base_url=config.get("ollama_base_url", settings.ollama_base_url),
        model=config.get("ollama_translation_model", settings.ollama_translation_model),
        timeout_seconds=timeout_seconds,
        src_lang=src_lang,
        tgt_lang=tgt_lang,
        glossary=glossary,
    )
    logger.info("번역 엔진: 로컬 Ollama (%s)", engine.model)
    return engine


class LazyTranslationFallbackEngine(TranslationEngine):
    """보조 엔진이 실제로 필요해질 때만 만드는 지연 생성 래퍼.

    주 번역 엔진이 Gemini 인데 보조 엔진까지 먼저 만들면, 아무 데도 쓰지
    않는 로컬 교정 모델을 준비한 셈이 됩니다. 그랬다가 실제로 한 줄만
    걸리면 12B 모델이 통째로 메모리에 올라옵니다. 게다가 그 모델은
    번역이 끝나도 내려지지 않아 다음 STT 와 메모리를 놓고 다툩니다.

    그래서 "만들기"와 "사용하기"를 분리합니다. 수동 fallback 이나 문맥
    재번역이 실제로 불릴 때만 내부 엔진을 만들고, 한 번 만들면 재사용합니다.
    """

    def __init__(self, factory, *, model: str = "", label: str = "번역 보조"):
        self._factory = factory
        self._engine: TranslationEngine | None = None
        self._lock = asyncio.Lock()
        # 주 엔진이 Gemini 일 때 여러 배치가 동시에 로컬 fallback 으로
        # 떨어지면 12B 모델 요청이 한꺼번에 들어와 OOM/스래싱이 납니다.
        self._translate_lock = asyncio.Lock()
        self.model = model
        self.label = label
        # 한 번이라도 만들었는지는 닫아도 남겨 둡니다. 이 정보를 지우면
        # "마지막에 이 모델을 내려라" 는 정리가 조용히 사라집니다.
        self._loaded = False

    @property
    def is_created(self) -> bool:
        return self._loaded

    async def _ensure_engine(self) -> TranslationEngine:
        if self._engine is not None:
            return self._engine
        async with self._lock:
            if self._engine is None:
                logger.info("%s 엔진 생성 (실제 사용 시점)", self.label)
                self._engine = self._factory()
                self._loaded = True
        return self._engine

    async def translate_batch(self, texts: list[str]) -> list[str]:
        engine = await self._ensure_engine()
        # 로컬 보조 모델은 한 번에 한 요청만 처리해 메모리 경합을 막습니다.
        async with self._translate_lock:
            return await engine.translate_batch(texts)

    async def aclose(self) -> None:
        engine = self._engine
        self._engine = None
        if engine is None:
            return
        close = getattr(engine, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception as exc:
            logger.warning("%s 엔진 정리 실패(무시): %s", self.label, exc)


def create_translation_fallback_engine(
    src_lang: str,
    tgt_lang: str,
    config: dict | None = None,
    glossary: list[GlossaryEntry] | None = None,
) -> TranslationEngine | None:
    """짧은 고유명사·모호한 줄을 문맥으로 재번역할 보조 엔진.

    이 엔진은 주 경로가 아니라 안전망입니다. 주 번역 배치가 통째로 실패했을
    때 대신 번역하고, 짧은 고유명사를 원문 그대로 남긴 줄에 앞뒤 문맥을
    붙여 다시 번역합니다. 그래서 "평소에는 필요 없다" 는 이유로 없애면
    안 됩니다. 대신 필요하지 않을 때는 만들지 않도록 지연 생성합니다.
    """
    config = config or {}
    if tgt_lang not in {"ja", "ko"}:
        return None

    active_translation_engine = config.get("translation_engine", settings.translation_engine)
    opencode_api_key = (config.get("opencode_go_api_key", settings.opencode_go_api_key) or "").strip()
    if active_translation_engine == "opencode_go" and opencode_api_key:
        opencode_model = config.get("opencode_go_review_model", settings.opencode_go_review_model)
        opencode_base_url = config.get("opencode_go_base_url", settings.opencode_go_base_url)
        opencode_timeout = config.get("opencode_go_timeout_seconds", settings.opencode_go_timeout_seconds)

        def _opencode_factory() -> TranslationEngine:
            from ..translation.opencode_go import OpenCodeGoTranslationEngine

            return OpenCodeGoTranslationEngine(
                api_key=opencode_api_key,
                base_url=opencode_base_url,
                model=opencode_model,
                timeout_seconds=opencode_timeout,
                src_lang=src_lang,
                tgt_lang=tgt_lang,
                glossary=glossary,
                session_id="jimaku-translation-fallback",
            )

        return LazyTranslationFallbackEngine(
            _opencode_factory,
            model=opencode_model,
            label="OpenCode Go 보조",
        )

    if settings.cloud_only:
        return None

    # 이 엔진은 번역 단계 전용 교정 모델입니다. review_engine 설정은
    # 교정 단계가 이미 따로 쓰므로 여기서는 로컬 Gemma 를 그대로 씁니다.
    # 예전 코드는 review_engine 을 읽고 곧바로 "ollama" 로 덮어써서,
    # 설정값을 읽은 것처럼 보이면서 아무 영향도 주지 않았습니다.
    timeout_seconds = config.get("ollama_timeout_seconds", settings.ollama_timeout_seconds)
    model = config.get("ollama_review_model", settings.ollama_review_model)
    base_url = config.get("ollama_base_url", settings.ollama_base_url)

    def _factory() -> TranslationEngine:
        from ..translation.ollama import OllamaTranslationEngine

        return OllamaTranslationEngine(
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            src_lang=src_lang,
            tgt_lang=tgt_lang,
            glossary=glossary,
        )

    return LazyTranslationFallbackEngine(
        _factory,
        model=model,
        label="로컬 교정" if tgt_lang == "ja" else "로컬 보조",
    )


def _cue_count(path: Path) -> int | None:
    try:
        text = _strip_srt_metadata_header(path.read_text(encoding="utf-8"))
        return sum(1 for _ in srt.parse(text))
    except Exception:
        return None


def is_translation_stale(
    ko_srt_path: Path,
    ja_srt_path: Path,
    has_checkpoint_fn: callable,
) -> bool:
    """
    현재 일본어 번역본이 최신 한국어 자막 기준으로 stale한지 판단합니다.
    """
    if not ja_srt_path.exists() or ja_srt_path.stat().st_size <= 0:
        return True

    try:
        ja_mtime = ja_srt_path.stat().st_mtime
        ko_mtime = ko_srt_path.stat().st_mtime
    except FileNotFoundError:
        return True

    # 품질 게이트 실패 후 재시도에서는 JA가 KO보다 나중에 쓰여 mtime만으로는
    # stale을 판별할 수 없습니다. 개수가 다르면 반드시 다시 번역해야 합니다.
    ko_count = _cue_count(ko_srt_path)
    ja_count = _cue_count(ja_srt_path)
    if ko_count is None or ja_count is None or ko_count != ja_count:
        return True

    if ko_mtime > ja_mtime + 0.5:
        return True

    if has_checkpoint_fn(ko_srt_path, "corrected"):
        from ..pipeline import _checkpoint_path
        ko_corrected_marker = _checkpoint_path(ko_srt_path, "corrected")
        if ko_corrected_marker.exists():
            try:
                if ko_corrected_marker.stat().st_mtime > ja_mtime + 0.5:
                    return True
            except FileNotFoundError:
                return True

    return False


_EN_NUMBER_WORDS = frozenset({
    "zero", "oh", "one", "two", "three", "four", "five", "six", "seven",
    "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
    "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "hundred", "thousand", "million", "billion",
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh",
    "eighth", "ninth", "tenth",
})
_EN_NUMBER_CONNECTORS = frozenset({"and", "point", "percent"})
_KO_NUMBER_TOKEN_RE = re.compile(
    r"^(?:스물|서른|마흔|예순|일흔|여든|아흔|다섯|여섯|일곱|여덟|아홉|하나|둘|셋|넷|열|쉰|영|공|"
    r"[일이삼사오육칠팔구십백천만억])+"
    r"(?:번|개|명|시|분|초|살|층|원|엔|달러|프로|퍼센트)?$"
)
_CJK_NUMBER_RE = re.compile(r"^[〇零一二三四五六七八九十百千万億兆・、\s]+$")


def _is_spoken_number_expression(text: str) -> bool:
    """대사 원문이 구어체 숫자·서수·카운트다운 표현인지 판별합니다."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if re.fullmatch(r"[\d\s.,:%\-/()]+", stripped):
        return True

    en_cleaned = re.sub(r"[^A-Za-z0-9\s\-]", " ", stripped).strip().lower()
    if en_cleaned and not re.search(r"[^a-z0-9\s\-]", stripped_no_punct := re.sub(r"[.,:;!?~\"'()\[\]/%]+", "", stripped).strip().lower()):
        tokens = [tok for tok in re.split(r"[\s\-]+", stripped_no_punct) if tok]
        has_num = any(tok in _EN_NUMBER_WORDS or tok.isdigit() for tok in tokens)
        if has_num and all(tok in _EN_NUMBER_WORDS or tok in _EN_NUMBER_CONNECTORS or tok.isdigit() for tok in tokens):
            return True

    clean_tokens = re.sub(r"[.,:;!?~\"'()\[\]/%\-]+", " ", stripped).strip().split()
    if clean_tokens and all(_KO_NUMBER_TOKEN_RE.fullmatch(tok) for tok in clean_tokens):
        return True

    cjk_no_punct = re.sub(r"[.,:;!?~\"'()\[\]/%]+", "", stripped).strip()
    if cjk_no_punct and _CJK_NUMBER_RE.fullmatch(cjk_no_punct):
        return True

    return False


def _split_inherited_runs(
    translated_runs: list[set[int]],
    source_runs: list[set[int]],
) -> tuple[int, int]:
    """번역본 블록을 (원본에도 있는 블록 수, 번역에서만 생긴 블록 수)로 나눕니다."""
    source_positions: set[int] = set().union(*source_runs) if source_runs else set()
    inherited = sum(1 for run in translated_runs if run & source_positions)
    return inherited, len(translated_runs) - inherited


# 이보다 짧은 줄(응/네/그래요/감사합니다)은 서로 달라도 같은 번역이 될 수 있습니다.
_COLLAPSE_MIN_SOURCE_CHARS = 6
# 짧은 줄이라도 서로 다른 줄이 이만큼 한 번역으로 접히면 번역 모델의 고장으로 봅니다.
_COLLAPSE_SHORT_MIN_CHARS = 3
_COLLAPSE_SHORT_MIN_LINES = 5
# 원문이 그대로 남은 줄은 이 비율까지 경고로 넘깁니다(문장 수준 한글 잔존과 같은 기준).
_UNTRANSLATED_ALLOWED_RATIO = 0.02


def _is_collapse_of_long_distinct_lines(run: set[int], source_subs: list[srt.Subtitle]) -> bool:
    """서로 다른 원문 여러 줄이 같은 번역 한 줄로 접혔는지 봅니다.

    짧은 맞장구가 같은 번역이 되는 것은 정상입니다. 서로 다른 긴 문장 3줄이나
    서로 다른 짧은 문장 5줄이 똑같이 번역됐다면 번역 모델이 같은 말을 되풀이한 것입니다.
    """
    long_lines = set()
    short_lines = set()
    for position in run:
        if position >= len(source_subs):
            continue
        compact = re.sub(r"[\s\W_]+", "", source_subs[position].content)
        if len(compact) >= _COLLAPSE_MIN_SOURCE_CHARS:
            long_lines.add(compact)
        if len(compact) >= _COLLAPSE_SHORT_MIN_CHARS:
            short_lines.add(compact)
    return len(long_lines) >= 3 or len(short_lines) >= _COLLAPSE_SHORT_MIN_LINES


def validate_translation_artifacts(
    source_path: Path,
    translated_path: Path,
    *,
    target_lang: str,
    require_reviewed: bool = False,
    has_checkpoint_fn: callable = None,
) -> dict[str, int | float]:
    """완료 직전 번역 SRT의 개수·시간·빈 줄·원문 잔존을 검증합니다."""
    try:
        original = list(srt.parse(_strip_srt_metadata_header(source_path.read_text(encoding="utf-8"))))
        translated = list(srt.parse(_strip_srt_metadata_header(translated_path.read_text(encoding="utf-8"))))
        source_times = [(sub.start, sub.end) for sub in original]
        translated_times = [(sub.start, sub.end) for sub in translated]
        if (
            len(source_times) > 1
            and len(source_times) == len(translated_times)
            and source_times != translated_times
            and Counter(source_times) == Counter(translated_times)
        ):
            raise SubtitleQualityError("번역 자막 순서가 바뀌어 타임라인 불일치")
    except SubtitleQualityError:
        raise
    except Exception:
        # 파싱 오류는 아래의 품질 검사에서 보고합니다.
        pass

    # 게이트를 통과하기 전에 안전하게 고칠 수 있는 오염을 먼저 되돌립니다.
    # 이중 언어 자막(교정 모델이 입력 형식 ``번호|type|한국어|일본어`` 를
    # 그대로 되풀이한 결과)은 그대로 두면 사용자에게 두 언어가 섞인 자막이
    # 전달됩니다. 실제로 2,194줄 중 169줄이 그렇게 통과했습니다.
    if target_lang not in ("ko", "kor"):
        try:
            from ..subtitle_quality import repair_subtitles

            repair_subtitles(translated_path, target_lang=target_lang)
        except Exception as exc:
            logger.warning("자막 자체 복구 실패(게이트로 계속): %s", exc)

    # 타임라인을 원본(KO)에 맞춥니다. 위 복구는 번역본의 겹침만 고치는데,
    # 원본이 겹친 채로면 KO 와 JA 의 시간이 어긋나 게이트가 항상 실패합니다.
    # 실제로 2시간 회차가 "타임라인 불일치 59개" 로 여기서 끝났습니다.
    # 순서가 중요합니다: 원본을 먼저 정규화하고, 그 결과를 번역본에 채택합니다.
    # 더빙 자막은 원본과 같은 타이밍이어야 하므로 개수만 같으면 안전합니다.
    try:
        from ..subtitle_quality import adopt_reference_timeline, normalize_timeline

        src_content = source_path.read_text(encoding="utf-8")
        tgt_content = translated_path.read_text(encoding="utf-8")
        src_subs = list(srt.parse(_strip_srt_metadata_header(src_content)))
        tgt_subs = list(srt.parse(_strip_srt_metadata_header(tgt_content)))
        if src_subs and len(src_subs) == len(tgt_subs):
            src_subs, src_fixed = normalize_timeline(src_subs)
            tgt_subs, tgt_fixed = adopt_reference_timeline(tgt_subs, src_subs)
            if src_fixed or tgt_fixed:
                from ...utils.files import atomic_write_text

                if src_fixed:
                    atomic_write_text(source_path, preserve_srt_metadata(src_content, srt.compose(src_subs, reindex=False)))
                atomic_write_text(translated_path, preserve_srt_metadata(tgt_content, srt.compose(tgt_subs, reindex=False)))
                logger.warning(
                    "타임라인 정렬: 원본 겹침 %d개 정리, 번역본 %d개를 원본에 맞춤",
                    src_fixed, tgt_fixed,
                )
        else:
            logger.warning(
                "타임라인 정렬을 건너뜁니다: 원본 %d개 vs 번역본 %d개",
                len(src_subs), len(tgt_subs),
            )
    except Exception as exc:
        logger.warning("타임라인 정렬 실패(게이트로 계속): %s", exc)

    try:
        source_subs = list(srt.parse(_strip_srt_metadata_header(
            source_path.read_text(encoding="utf-8")
        )))
        translated_subs = list(srt.parse(_strip_srt_metadata_header(
            translated_path.read_text(encoding="utf-8")
        )))
    except Exception as exc:
        raise SubtitleQualityError(f"SRT 파싱 실패: {translated_path.name}: {exc}") from exc

    issues: list[str] = []
    if not source_subs:
        issues.append("원본 자막이 비어 있음")
    if len(source_subs) != len(translated_subs):
        issues.append(f"자막 개수 불일치 {len(source_subs)}→{len(translated_subs)}")

    empty_count = sum(not sub.content.strip() for sub in translated_subs)
    if empty_count:
        issues.append(f"빈 번역 {empty_count}개")

    timeline_mismatch = 0
    untranslated_count = 0
    untranslated_indexes: list[int] = []
    hangul_lines = 0
    comparable = min(len(source_subs), len(translated_subs))
    for source, translated in zip(source_subs[:comparable], translated_subs[:comparable]):
        if (
            source.index != translated.index
            or source.start != translated.start
            or source.end != translated.end
        ):
            timeline_mismatch += 1

        source_text = re.sub(r"[\s\W_]+", "", source.content).casefold()
        translated_text = re.sub(r"[\s\W_]+", "", translated.content).casefold()
        source_has_hangul = bool(re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", source.content))
        if source_has_hangul and source_text and source_text == translated_text:
            untranslated_count += 1
            untranslated_indexes.append(translated.index)
        if re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", translated.content):
            hangul_lines += 1

    if timeline_mismatch:
        issues.append(f"인덱스/타임라인 불일치 {timeline_mismatch}개")
    # 끝내 번역되지 않은 줄 몇 개 때문에 회차 전체를 버리지 않습니다. 버리면 다시
    # 번역해도 같은 줄에서 같은 결과가 나오고 비용만 다시 듭니다. 비율로만 판단하므로
    # 자막이 적은 파일은 한 줄만 남아도 실패합니다.
    untranslated_limit = int(len(translated_subs) * _UNTRANSLATED_ALLOWED_RATIO)
    if untranslated_count > untranslated_limit:
        issues.append(f"한국어 원문 잔존 {untranslated_count}개 (허용 {untranslated_limit})")
    elif untranslated_count:
        logger.warning(
            "번역되지 않고 원문이 남은 줄 %d개(허용 %d)를 그대로 둡니다: %s",
            untranslated_count, untranslated_limit, untranslated_indexes[:10],
        )

    # 번역 단계가 실수로 `한국어|일본어` 형태의 이중 언어 자막을 만들면 최종
    # 게이트가 반드시 잡아야 합니다. 이전에는 hangul_lines 카운트만 있고
    # 상한이 5% 여서, 실제로는 2,194줄 중 69줄이 조용히 오염된 채 통과했습니다.
    bilingual_lines = [
        sub.index for sub in translated_subs
        if "|" in sub.content
        and re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", sub.content)
        and re.search(r"[぀-ヿ一-鿿]", sub.content)
    ]
    if bilingual_lines:
        issues.append(
            f"이중 언어 자막 {len(bilingual_lines)}개 (한국어|일본어)"
        )

    introduced_hallucinations = sum(
        is_unambiguous_hallucination_text(translated.content)
        and not is_unambiguous_hallucination_text(source.content)
        for source, translated in zip(source_subs, translated_subs)
    )
    if introduced_hallucinations:
        issues.append(f"번역에 잘못 들어간 크레딧/삭제 표식 {introduced_hallucinations}개")

    symbol_only_mismatch = sum(
        bool(re.search(r"[^\W_]", source.content))
        and bool(translated.content.strip())
        and not re.search(r"[^\W_]", translated.content)
        for source, translated in zip(source_subs, translated_subs)
    )
    if symbol_only_mismatch:
        issues.append(f"문장이 기호만 남은 줄 {symbol_only_mismatch}개")

    # 짧은 고유명사는 허용되지만, 문장 수준으로 한글이 남으면 번역 실패입니다.
    # '고유명사 여부 확인 권장' 으로 넘기지 않고 실제로 걸러냅니다.
    # 비율만으로 판단합니다. 절대 하한(예: 최소 10줄)을 두면 자막이 적은
    # 파일일수록 검사가 느슨해져, 정작 가장 부서뜨리기 쉬운 경우를 놓칩니다.
    sentence_hangul = [
        sub.index for sub in translated_subs
        if re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", sub.content)
        and len(re.findall(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", sub.content)) >= 4
    ]
    severe_hangul_limit = int(len(translated_subs) * 0.02)
    if target_lang == "ja" and len(sentence_hangul) > severe_hangul_limit:
        issues.append(
            f"문장 수준 한글 잔존 {len(sentence_hangul)}줄 (한글 4자 이상, 허용 {severe_hangul_limit})"
        )

    # 이 두 검사는 STT 반복·숫자 환각을 잡기 위한 것입니다. 원본의 같은 위치에도
    # 같은 블록이 있을 때만 실패시킵니다. 원본은 서로 다른 줄인데 번역이 같아진
    # 경우(응./어./그래. → うん。 3회, 하나/둘/셋/넷 → 1/2/3/4)는 실제 대사이므로
    # 경고만 남깁니다. 숫자만 남은 번역 실패는 아래 numeric_only_mismatch 가 따로 잡습니다.
    # 단, 서로 다른 긴 문장 3줄 이상(짧은 문장은 5줄 이상)이 같은 번역이 된 블록은 실패시킵니다.
    translated_duplicate_runs = find_consecutive_duplicate_run_positions(
        translated_subs, threshold=3, max_gap_seconds=REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    )
    source_duplicate_runs = find_consecutive_duplicate_run_positions(
        source_subs, threshold=3, max_gap_seconds=REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    )
    duplicate_runs, collapsed_duplicate_runs = _split_inherited_runs(
        translated_duplicate_runs, source_duplicate_runs,
    )
    # 예외: 서로 다른 긴 문장들이 같은 번역으로 접힌 블록은 번역 모델의 고장입니다.
    source_duplicate_positions: set[int] = (
        set().union(*source_duplicate_runs) if source_duplicate_runs else set()
    )
    collapsed_long_runs = sum(
        1
        for run in translated_duplicate_runs
        if not (run & source_duplicate_positions)
        and _is_collapse_of_long_distinct_lines(run, source_subs)
    )
    collapsed_duplicate_runs -= collapsed_long_runs
    numeric_sequence_runs, translated_only_numeric_runs = _split_inherited_runs(
        find_sequential_numeric_run_positions(translated_subs, threshold=4),
        find_sequential_numeric_run_positions(source_subs, threshold=4),
    )
    if collapsed_duplicate_runs or translated_only_numeric_runs:
        logger.warning(
            "번역에서만 생긴 반복 %d블록, 숫자 연속 %d블록은 원본이 정상 대사라 통과시킵니다",
            collapsed_duplicate_runs, translated_only_numeric_runs,
        )
    if duplicate_runs:
        issues.append(f"동일 문구 연속 반복 {duplicate_runs}블록")
    if collapsed_long_runs:
        issues.append(f"서로 다른 문장들이 같은 번역으로 접힌 블록 {collapsed_long_runs}개")
    # threshold=3 은 문장 2회 반복을 하나도 못 잡습니다(실측 17건 전부 통과).
    # 간격 0.15초 이하의 동일 문구는 대화가 아니라 STT 반복 산물이므로
    # 파이프라인이 지운 뒤에도 남아 있으면 반드시 실패시킵니다.
    # 단, **원본은 정상인데 번역이 두 줄을 같은 문구로 접은** 경우는
    # STT 산물이 아니라 번역 품질 문제입니다. 거기서 지우면 진짜 대사를
    # 잃으므로 실패시키지 않고 경고로만 남깁니다.
    inherited_artifacts = sorted(
        set(find_stt_repeat_artifacts(translated_subs))
        & set(find_stt_repeat_artifacts(source_subs))
    )
    if inherited_artifacts:
        issues.append(
            f"STT 반복 산물 {len(inherited_artifacts)}건이 번역본에 남아 있음 "
            f"(같은 문구를 연속 2회 표시)"
        )
    collapsed_lines = sorted(
        set(find_stt_repeat_artifacts(translated_subs))
        - set(find_stt_repeat_artifacts(source_subs))
    )
    if collapsed_lines:
        logger.warning(
            "원본은 서로 다른 %d줄을 번역이 같은 문구로 접었습니다: %s",
            len(collapsed_lines), collapsed_lines[:10],
        )
    if numeric_sequence_runs:
        issues.append(f"숫자 단독 연속 증가 {numeric_sequence_runs}블록")

    # 원본은 문장인데 번역이 숫자 하나뿐이면 번역 실패입니다.
    # 실제로 "너무 좋아." / "진짜 너무 멋있다 진짜." / "와우 와우" 가 각각
    # "2" / "3" / "4" 로 번역되어 연속 숫자 자막으로 등장했습니다.
    numeric_only_mismatch = 0
    numeric_mismatch_samples: list[str] = []
    for source, translated in zip(source_subs[:comparable], translated_subs[:comparable]):
        translated_text = translated.content.strip()
        if not translated_text or not re.fullmatch(r"[\d\s.,:%\-/()]+", translated_text):
            continue
        if _is_spoken_number_expression(source.content):
            continue
        source_text = re.sub(r"[\s\W_]+", "", source.content)
        if len(source_text) >= 2 and not re.fullmatch(r"[\d.,:%\-/()]+", source_text):
            numeric_only_mismatch += 1
            if len(numeric_mismatch_samples) < 3:
                src_preview = source.content.strip().replace("\n", " ")[:24]
                numeric_mismatch_samples.append(f"#{source.index} '{src_preview}'→'{translated_text}'")
    if numeric_only_mismatch:
        sample_info = f" ({target_lang}: {', '.join(numeric_mismatch_samples)})" if numeric_mismatch_samples else ""
        issues.append(f"문장이 숫자로만 번역된 줄 {numeric_only_mismatch}개{sample_info}")

    # 교정 실패로 원본을 게시한 경우(review_skipped)도 통과시켜 주 결과를 버리지 않습니다(1.7.64).
    if (
        require_reviewed
        and has_checkpoint_fn
        and not has_checkpoint_fn(translated_path, "reviewed")
        and not has_checkpoint_fn(translated_path, "review_skipped")
    ):
        issues.append("필수 일본어 AI 교정 체크포인트 없음")

    if issues:
        raise SubtitleQualityError("; ".join(issues))

    if target_lang == "ja" and hangul_lines:
        logger.warning(
            "자막 품질 검사: %s에 한글 포함 줄 %d개(허용 범위) — 고유명사 여부 확인 권장",
            translated_path.name,
            hangul_lines,
        )

    return {
        "source_count": len(source_subs),
        "translated_count": len(translated_subs),
        "empty_count": empty_count,
        "timeline_mismatch": timeline_mismatch,
        "untranslated_count": untranslated_count,
        "hangul_lines": hangul_lines,
        "bilingual_lines": len(bilingual_lines),
        "sentence_hangul_lines": len(sentence_hangul),
        "duplicate_runs": duplicate_runs,
        "numeric_sequence_runs": numeric_sequence_runs,
        "numeric_only_mismatch": numeric_only_mismatch,
    }
