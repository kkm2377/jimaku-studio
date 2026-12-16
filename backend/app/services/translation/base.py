"""번역 엔진 공통 인터페이스"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Optional

import srt

from ...utils.srt_metadata import strip_srt_metadata as _strip_srt_metadata_header
from ...utils.files import atomic_write_text

logger = logging.getLogger(__name__)
_HANGUL_RE = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")
_KANA_RE = re.compile(r"[ぁ-んァ-ン]")
_NON_TEXT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


class RecoverableTranslationError(RuntimeError):
    """체크포인트에서 자동 재시도할 수 있는 일시적 번역 오류."""


class FatalTranslationError(RuntimeError):
    """보조 엔진으로 우회·폴백하지 않고 즉시 중단해야 하는 치명적 번역 오류."""


_HANGUL_ONSET_ROWS: tuple[tuple[str, str, str, str, str], ...] = (
    ("カ", "キ", "ク", "ケ", "コ"),   # ㄱ
    ("ッカ", "ッキ", "ック", "ッケ", "ッコ"),  # ㄲ
    ("ナ", "ニ", "ヌ", "ネ", "ノ"),   # ㄴ
    ("タ", "ティ", "トゥ", "テ", "ト"),  # ㄷ
    ("ッタ", "ッティ", "ットゥ", "ッテ", "ット"),  # ㄸ
    ("ラ", "リ", "ル", "レ", "ロ"),   # ㄹ
    ("マ", "ミ", "ム", "メ", "モ"),   # ㅁ
    ("パ", "ピ", "プ", "ペ", "ポ"),   # ㅂ
    ("ッパ", "ッピ", "ップ", "ッペ", "ッポ"),  # ㅃ
    ("サ", "シ", "ス", "セ", "ソ"),   # ㅅ
    ("ッサ", "ッシ", "ッス", "ッセ", "ッソ"),  # ㅆ
    ("ア", "イ", "ウ", "エ", "オ"),   # ㅇ
    ("チャ", "チ", "チュ", "チェ", "チョ"),  # ㅈ
    ("ッチャ", "ッチ", "ッチュ", "ッチェ", "ッチョ"),  # ㅉ
    ("チャ", "チ", "チュ", "チェ", "チョ"),  # ㅊ
    ("カ", "キ", "ク", "ケ", "コ"),   # ㅋ
    ("タ", "ティ", "トゥ", "テ", "ト"),  # ㅌ
    ("パ", "ピ", "プ", "ペ", "ポ"),   # ㅍ
    ("ハ", "ヒ", "フ", "ヘ", "ホ"),   # ㅎ
)
_HANGUL_VOWEL_SPECS = (
    "a", "e", "ya", "ye", "o", "e", "yo", "ye", "o", "wa", "we",
    "we", "yo", "u", "wo", "we", "wi", "yu", "u", "wi", "i",
)
_HANGUL_CODA_KATAKANA = (
    "", "ク", "ク", "ク", "ン", "ン", "ン", "ッ", "ル", "ルク", "ルム",
    "ルプ", "ルス", "ルト", "ルプ", "ル", "ム", "プ", "プ", "ッ", "ッ",
    "ン", "ッ", "ッ", "ク", "ッ", "プ", "ッ",
)


def _onset_vowel_to_katakana(onset: int, vowel: int) -> str:
    row = _HANGUL_ONSET_ROWS[onset]
    spec = _HANGUL_VOWEL_SPECS[vowel]
    basic_slots = {"a": 0, "i": 1, "u": 2, "e": 3, "o": 4}
    if spec in basic_slots:
        return row[basic_slots[spec]]

    if spec.startswith("y"):
        suffix = {"ya": "ャ", "ye": "ェ", "yo": "ョ", "yu": "ュ"}[spec]
        # 모음 시작 음절은 일반 야/예/요/유 표기를 사용합니다.
        if onset == 11:
            return {"ya": "ヤ", "ye": "イェ", "yo": "ヨ", "yu": "ユ"}[spec]
        stem = row[1]
        # 이미 요음으로 끝나는 ㅈ/ㅉ/ㅊ 행은 중복 소문자를 피합니다.
        if stem.endswith(("ャ", "ュ", "ョ")):
            stem = stem[:-1]
        return f"{stem}{suffix}"

    if onset == 11:
        return {"wa": "ワ", "we": "ウェ", "wo": "ウォ", "wi": "ウィ"}[spec]
    suffix = {"wa": "ァ", "we": "ェ", "wo": "ォ", "wi": "ィ"}[spec]
    return f"{row[2]}{suffix}"


def hangul_to_katakana(text: str) -> str:
    """모델이 끝내 남긴 한글 고유명사를 발음 보존형 가타카나로 변환합니다."""
    converted: list[str] = []
    for char in text or "":
        code = ord(char)
        if 0xAC00 <= code <= 0xD7A3:
            syllable = code - 0xAC00
            onset = syllable // 588
            vowel = (syllable % 588) // 28
            coda = syllable % 28
            converted.append(
                _onset_vowel_to_katakana(onset, vowel)
                + _HANGUL_CODA_KATAKANA[coda]
            )
        else:
            converted.append(char)

    # 호환 자모가 남아도 일본어 결과에 한글을 유출하지 않습니다.
    return _HANGUL_RE.sub("・", "".join(converted))


def _safe_deterministic_translation(
    original: str,
    current: str = "",
    target_language: str = "ja",
) -> str:
    candidate = (current or "").strip()
    if not candidate or _normalize_text(candidate) == _normalize_text(original):
        candidate = original
    if target_language != "ja":
        # 일본어가 아닌 목표어는 가타카나 음역 규칙을 적용하지 않습니다.
        # 빈 칸으로 두는 것보다 원문을 남기는 편이 타임라인을 유지합니다.
        return candidate or "(자막 판독 불가)"
    if _is_sentence_level_hangul(candidate):
        # 문장을 발음 표기로 바꾸면 의미 없는 자막이 품질 게이트를 통과합니다.
        # 한글을 남겨 의심 판정과 게이트에서 번역 실패로 드러나게 합니다.
        return candidate
    repaired = hangul_to_katakana(candidate).strip()
    return repaired or "（字幕判読不能）"


def _is_sentence_level_hangul(text: str) -> bool:
    """짧은 고유명사가 아니라 문장 수준으로 한글이 남았는지 봅니다."""
    count = _count_hangul_chars(text)
    if count >= 6:
        return True
    return count >= 4 and len(text.split()) >= 2


def _normalize_text(text: str) -> str:
    """공백/기호 차이를 줄여 원문-번역 동일 여부를 비교합니다."""
    return _NON_TEXT_RE.sub("", (text or "").strip()).casefold()


def _count_hangul_chars(text: str) -> int:
    return len(_HANGUL_RE.findall(text or ""))


def is_japanese_original(text: str) -> bool:
    """Conservative script check: preserve Japanese, not mixed foreign dialogue."""
    return bool(re.search(r"[ぁ-んァ-ン]", text or "")) and not bool(
        _HANGUL_RE.search(text or "") or re.search(r"[A-Za-z]{2,}", text or ""))


def is_korean_original(text: str) -> bool:
    """한국어 원문은 한글이 있고 일본어 가나가 없는 보수적인 기준으로 봅니다."""
    return bool(_HANGUL_RE.search(text or "")) and not bool(_KANA_RE.search(text or ""))


def _is_suspicious_translation(
    original: str,
    translated: str,
    target_language: str = "ja",
) -> bool:
    """번역 누락 또는 원문 유지 가능성이 높은 결과를 탐지합니다."""
    translated = (translated or "").strip()
    if not translated:
        return True

    original_norm = _normalize_text(original)
    translated_norm = _normalize_text(translated)
    if original_norm and translated_norm == original_norm:
        if target_language == "ko":
            return not is_korean_original(original)
        return not is_japanese_original(original)

    if target_language == "ja":
        # 번역된 자막에 한글 문자가 단 1자라도 포함되어 있다면 의심스러운 번역(실패)으로 판단하여 재시도 대상으로 분류합니다.
        if _count_hangul_chars(translated) > 0:
            return True
    elif target_language == "ko":
        # 한국어 결과에 일본어 가나가 남아 있으면 번역이 덜 된 것으로 봅니다.
        if _KANA_RE.search(translated):
            return True

    return False


def _is_retry_improvement(
    original: str,
    current: str,
    retried: str,
    target_language: str = "ja",
) -> bool:
    """재번역 결과가 현재 결과보다 낫다고 볼 수 있는지 판정합니다."""
    current_bad = _is_suspicious_translation(original, current, target_language)
    retried_bad = _is_suspicious_translation(original, retried, target_language)

    if current_bad and not retried_bad:
        return True
    if current.strip() and not retried.strip():
        return False
    if current_bad and retried_bad:
        if target_language == "ko":
            return len(_KANA_RE.findall(retried)) < len(_KANA_RE.findall(current))
        return _count_hangul_chars(retried) < _count_hangul_chars(current)
    return False


def _coerce_translation_length(texts: list[str], translated_texts: list[str]) -> list[str]:
    """엔진이 잘못된 길이의 결과를 반환해도 타임코드 매핑이 깨지지 않게 보정합니다."""
    # 긴 대사도 끝까지 보존합니다. 줄바꿈은 출력 단계에서 처리합니다.
    for text in translated_texts:
        if len(text) > 150:
            logger.warning(f"[Sanity Check] 긴 번역 결과를 보존합니다 ({len(text)}자).")

    if len(translated_texts) == len(texts):
        return translated_texts

    logger.warning(
        "번역 결과 길이 불일치: input=%d output=%d — 누락 칸은 원문으로 보정",
        len(texts),
        len(translated_texts),
    )
    padded = list(translated_texts[: len(texts)])
    if len(padded) < len(texts):
        padded.extend(texts[len(padded) :])
    return padded


async def _retry_suspicious_translations(
    engine: TranslationEngine,
    originals: list[str],
    translated_texts: list[str],
    *,
    fallback_engine: TranslationEngine | None = None,
    all_originals: list[str] | None = None,
    global_offset: int = 0,
    target_language: str = "ja",
) -> list[str]:
    """
    수상한 번역 결과만 작은 배치로 재시도합니다.

    타임코드/순서는 유지하고 텍스트만 교체합니다.
    """
    suspicious_indexes = [
        idx for idx, (original, translated) in enumerate(zip(originals, translated_texts))
        if _is_suspicious_translation(original, translated, target_language)
    ]
    if not suspicious_indexes:
        return translated_texts

    logger.info(
        "번역 후 재점검: 수상한 줄 %d개 감지 — 소배치 재시도",
        len(suspicious_indexes),
    )

    improved = list(translated_texts)
    retry_chunk_size = 8

    for start in range(0, len(suspicious_indexes), retry_chunk_size):
        batch_indexes = suspicious_indexes[start : start + retry_chunk_size]
        retry_inputs = [originals[idx] for idx in batch_indexes]
        try:
            retried = _coerce_translation_length(
                retry_inputs,
                await engine.translate_batch(retry_inputs),
            )
        except FatalTranslationError:
            raise
        except Exception as exc:
            logger.warning("수상한 번역 소배치 재시도 실패: %s", exc)
            continue
        for idx, retried_text in zip(batch_indexes, retried):
            current_text = improved[idx]
            if _is_retry_improvement(originals[idx], current_text, retried_text, target_language):
                improved[idx] = retried_text

    remaining = [
        idx for idx in suspicious_indexes
        if _is_suspicious_translation(originals[idx], improved[idx], target_language)
    ]
    if remaining:
        logger.info("번역 후 재점검: 잔여 수상한 줄 %d개 — 단건 재시도", len(remaining))
    for idx in remaining:
        try:
            retried = _coerce_translation_length(
                [originals[idx]],
                await engine.translate_batch([originals[idx]]),
            )[0]
        except FatalTranslationError:
            raise
        except Exception as exc:
            logger.warning("수상한 번역 단건 재시도 실패: index=%d — %s", idx + 1, exc)
            continue
        if _is_retry_improvement(originals[idx], improved[idx], retried, target_language):
            improved[idx] = retried

    # 번역 전용 모델이 짧은 고유명사를 원문 그대로 보존하는 경우, 교정 모델에
    # 앞뒤 문맥까지 함께 제공해 가운데 줄만 다시 번역합니다.
    remaining = [
        idx for idx in suspicious_indexes
        if _is_suspicious_translation(originals[idx], improved[idx], target_language)
    ]
    if remaining and fallback_engine is not None:
        corpus = all_originals or originals
        for idx in remaining:
            global_idx = global_offset + idx if all_originals is not None else idx
            start = max(0, global_idx - 1)
            end = min(len(corpus), global_idx + 2)
            context_inputs = corpus[start:end]
            try:
                context_outputs = _coerce_translation_length(
                    context_inputs,
                    await fallback_engine.translate_batch(context_inputs),
                )
                retried = context_outputs[global_idx - start]
                if not _is_suspicious_translation(originals[idx], retried, target_language):
                    improved[idx] = retried
                    logger.info(
                        "문맥 fallback 번역 성공: index=%d, %r → %r",
                        global_idx + 1,
                        originals[idx],
                        retried,
                    )
            except FatalTranslationError:
                raise
            except Exception as exc:
                logger.warning(
                    "문맥 fallback 번역 실패: index=%d — 안전 음역 사용: %s",
                    global_idx + 1,
                    exc,
                )

    # 어떤 모델도 해결하지 못한 줄은 파이프라인 전체를 실패시키지 않습니다.
    # 목표어가 일본어일 때만 이후 AI 교정 단계가 발음을 보존한 가타카나 결과를
    # 다듬을 수 있습니다. 다른 목표어는 원문을 남겨 타임라인을 유지합니다.
    remaining = [
        idx for idx in suspicious_indexes
        if _is_suspicious_translation(originals[idx], improved[idx], target_language)
    ]
    for idx in remaining:
        fallback = _safe_deterministic_translation(originals[idx], improved[idx], target_language)
        logger.warning(
            "모델 번역 잔여 실패를 안전 음역으로 복구: index=%d, %r → %r",
            global_offset + idx + 1,
            originals[idx],
            fallback,
        )
        improved[idx] = fallback

    return improved


async def translate_text_batch_with_recovery(
    engine: TranslationEngine,
    originals: list[str],
    *,
    fallback_engine: TranslationEngine | None = None,
    all_originals: list[str] | None = None,
    global_offset: int = 0,
    target_language: str = "ja",
) -> list[str]:
    """SRT 작업과 동일한 길이·품질 복구 규칙으로 텍스트 한 배치를 번역합니다."""
    if not originals:
        return []
    try:
        translated = _coerce_translation_length(
            originals,
            await engine.translate_batch(originals),
        )
    except Exception as primary_exc:
        if isinstance(primary_exc, FatalTranslationError) or fallback_engine is None:
            raise
        logger.warning("주 번역 엔진 배치 실패 — fallback 엔진으로 대체: %s", primary_exc)
        try:
            translated = _coerce_translation_length(
                originals,
                await fallback_engine.translate_batch(originals),
            )
        except FatalTranslationError:
            raise
        except Exception as fallback_exc:
            raise RuntimeError(
                f"주·fallback 번역 엔진이 모두 실패했습니다: {fallback_exc}"
            ) from fallback_exc

    return await _retry_suspicious_translations(
        engine=engine,
        originals=originals,
        translated_texts=translated,
        fallback_engine=fallback_engine,
        all_originals=all_originals,
        global_offset=global_offset,
        target_language=target_language,
    )


class TranslationEngine(ABC):
    """번역 엔진 추상 클래스"""

    @abstractmethod
    async def translate_batch(self, texts: list[str]) -> list[str]:
        """
        자막 텍스트 배치를 목표 언어로 번역.

        Args:
            texts: 원문 텍스트 리스트

        Returns:
            번역 텍스트 리스트 (동일 순서)
        """
        ...


def _translation_checkpoint_paths(output_path: Path) -> tuple[Path, Path]:
    partial_path = output_path.with_suffix(output_path.suffix + ".partial")
    metadata_path = output_path.with_suffix(output_path.suffix + ".partial.json")
    return partial_path, metadata_path


def _load_translation_checkpoint(
    input_content: str,
    subtitles: list[srt.Subtitle],
    output_path: Path,
) -> list[srt.Subtitle]:
    partial_path, metadata_path = _translation_checkpoint_paths(output_path)
    if not partial_path.exists() or not metadata_path.exists():
        return []

    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        expected_hash = hashlib.sha256(input_content.encode("utf-8")).hexdigest()
        completed_count = int(metadata.get("completed_count", 0))
        if metadata.get("source_sha256") != expected_hash:
            raise ValueError("원본 SRT 해시 변경")
        if int(metadata.get("total_count", -1)) != len(subtitles):
            raise ValueError("원본 자막 개수 변경")
        if completed_count <= 0 or completed_count > len(subtitles):
            raise ValueError("완료 개수 범위 오류")

        partial_subs = list(srt.parse(partial_path.read_text(encoding="utf-8")))
        if len(partial_subs) < completed_count:
            raise ValueError("partial SRT가 메타데이터보다 짧음")
        partial_subs = partial_subs[:completed_count]
        for source, translated in zip(subtitles[:completed_count], partial_subs):
            if (
                source.index != translated.index
                or source.start != translated.start
                or source.end != translated.end
            ):
                raise ValueError(f"타임라인 불일치 index={source.index}")

        logger.info(
            "번역 체크포인트 복구: %s (%d/%d)",
            partial_path.name,
            completed_count,
            len(subtitles),
        )
        return partial_subs
    except Exception as exc:
        logger.warning("번역 체크포인트 무시 후 새로 시작: %s", exc)
        return []


def _save_translation_checkpoint(
    input_content: str,
    total_count: int,
    translated_subs: list[srt.Subtitle],
    output_path: Path,
) -> None:
    partial_path, metadata_path = _translation_checkpoint_paths(output_path)
    atomic_write_text(partial_path, srt.compose(translated_subs, reindex=False))
    metadata = {
        "source_sha256": hashlib.sha256(input_content.encode("utf-8")).hexdigest(),
        "total_count": total_count,
        "completed_count": len(translated_subs),
    }
    atomic_write_text(metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2))


def _batch_concurrency(engine: TranslationEngine) -> int:
    """배치 동시 실행 폭을 결정합니다.

    API 엔진은 여러 배치를 동시에 처리하지만, 로컬 엔진은 16GB unification
    메모리에서 모델 하나가 메모리를 다 잡으므로 병렬로 돌리면 OOM에 걸립니다.
    따라서 엔진 종류에 따라 폭을 다르게 합니다.

    엔진 판별이 실패하면 조용히 직렬로 떨어지고, 그 결과로 배치 병렬화가
    통째로 무력화됩니다(실제로 그렇게 조용히 느려졌습니다). 그래서 실패
    원인을 로그로 남깁니다.
    """
    from ...config import settings

    try:
        from .google_cloud_nmt import GoogleCloudNmtEngine
        from .opencode_go import OpenCodeGoTranslationEngine
    except Exception as exc:
        logger.warning("번역 엔진 판별 실패로 배치 병렬 처리를 끕니다: %s", exc)
        return 1

    if isinstance(engine, (GoogleCloudNmtEngine, OpenCodeGoTranslationEngine)):
        return max(1, min(4, int(settings.api_batch_concurrency)))

    return 1


async def translate_srt_file(
    engine: TranslationEngine,
    input_path: Path,
    output_path: Path,
    batch_size: int = 50,
    on_progress: Optional[Callable[[int, int], None]] = None,
    fallback_engine: TranslationEngine | None = None,
    target_language: str = "ja",
) -> Path:
    """
    SRT 자막 파일을 번역.

    ~2800개 자막을 batch_size(기본 50)개씩 묶어서 번역 API 호출.
    이렇게 하면 56회 정도의 API 호출로 처리 가능.

    Args:
        engine: 번역 엔진
        input_path: 한국어 SRT 파일
        output_path: 일본어 SRT 출력 경로
        batch_size: 배치 크기
        on_progress: 진행 콜백 (current, total) — 배치 완료마다 호출

    Returns:
        생성된 일본어 SRT 파일 경로
    """
    # 0 이하 배치 크기는 0 나누기로 번역 시작 때 죽습니다.
    batch_size = max(1, int(batch_size))
    content = input_path.read_text(encoding="utf-8")
    subtitles = list(srt.parse(_strip_srt_metadata_header(content)))

    # 긴 원문도 끝까지 번역합니다. 반복 산물 검사는 파이프라인이 담당합니다.
    for sub in subtitles:
        if len(sub.content) > 150:
            logger.warning(
                "[Sanity Check] 긴 원문 자막을 보존합니다 (index=%s, %d자).",
                sub.index, len(sub.content),
            )

    total = len(subtitles)
    logger.info(f"번역 시작: {input_path.name} ({total}개 자막, 배치 크기={batch_size})")

    translated_subs = _load_translation_checkpoint(content, subtitles, output_path)
    resumed_count = len(translated_subs)
    all_originals = [sub.content for sub in subtitles]
    if translated_subs and on_progress:
        on_progress(len(translated_subs), total)

    total_batches = (total + batch_size - 1) // batch_size

    async def run_batch(batch_num: int) -> tuple[int, list[str]]:
        i = max((batch_num - 1) * batch_size, resumed_count)
        texts = [sub.content for sub in subtitles[i : batch_num * batch_size]]
        try:
            translated_texts = await translate_text_batch_with_recovery(
                engine,
                originals=texts,
                fallback_engine=fallback_engine,
                all_originals=all_originals,
                global_offset=i,
                target_language=target_language,
            )
        except FatalTranslationError:
            # 인증 실패·과금 차단은 체크포인트 재시도로 풀리지 않습니다.
            raise
        except Exception as exc:
            raise RecoverableTranslationError(
                f"번역 배치 {batch_num}/{total_batches} 후처리 일시 실패 — "
                f"체크포인트에서 자동 재시도합니다: {exc}"
            ) from exc

        hard_failures = [
            position
            for position, (original, translated) in enumerate(
                zip(texts, translated_texts)
            )
            if not translated.strip()
            or _is_suspicious_translation(original, translated, target_language)
        ]
        if hard_failures:
            # 방어적 최종 보정. 정상적으로는 위 fallback 단계에서 모두 해결됩니다.
            for position in hard_failures:
                translated_texts[position] = _safe_deterministic_translation(
                    texts[position], translated_texts[position], target_language
                )
            logger.warning("번역 하드 실패 %d줄을 안전 음역으로 복구", len(hard_failures))
        return batch_num, translated_texts

    # API 엔진은 여러 배치를 동시에 처리할 수 있지만, 체크포인트는 반드시
    # 인덱스 순서로 커밋해야 재시작 시 같은 자막이 중복되지 않는다. 그래서
    # 동시 실행은 "파도" 단위로 하고, 각 파도 안에서는 순서대로 커밋한다.
    first_batch = len(translated_subs) // batch_size + 1
    remaining = list(range(first_batch, total_batches + 1))
    width = _batch_concurrency(engine)
    if width > 1 and len(remaining) > 1:
        logger.info(
            "번역 배치 %d개를 동시 %d개로 처리합니다", len(remaining), width
        )

    for wave_start in range(0, len(remaining), width):
        wave = remaining[wave_start : wave_start + width]
        tasks = [asyncio.create_task(run_batch(num)) for num in wave]
        try:
            # 한 배치가 실패하면 아직 도는 형제는 취소하되(아래 finally),
            # 먼저 끝난 형제 배치는 이미 청구됐으므로 결과를 버리지 않습니다.
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        finally:
            # 취소(CancelledError)로 빠져나올 때도 엔진을 닫기 전에 모두 종료합니다.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # 결과를 배치 순서대로 봅니다. 취소된 형제는 실패가 아니라 빈 칸으로 취급합니다.
        stopped = False
        errors: list[BaseException] = []
        cancelled_batches: list[int] = []
        for batch_num, task in zip(wave, tasks):
            if task.cancelled():
                stopped = True
                cancelled_batches.append(batch_num)
                continue
            error = task.exception()
            if error is not None:
                stopped = True
                errors.append(error)
                continue
            if stopped:
                # 체크포인트는 앞에서부터 이어진 구간만 담습니다. 뒤 배치는 버립니다.
                continue
            outcome = task.result()
            translated_texts = outcome[1]
            i = max((batch_num - 1) * batch_size, resumed_count)
            batch = subtitles[i : batch_num * batch_size]
            logger.info(
                "번역 배치 %d/%d (%d개)", batch_num, total_batches, len(batch)
            )
            for sub, translated in zip(batch, translated_texts):
                translated_subs.append(srt.Subtitle(
                    index=sub.index,
                    start=sub.start,
                    end=sub.end,
                    content=translated,
                ))
            _save_translation_checkpoint(content, total, translated_subs, output_path)
            if on_progress:
                on_progress(min(batch_num * batch_size, total), total)
        if errors:
            # 치명 오류가 섞여 있으면 일시 오류보다 먼저 올려 자동 재시도를 막습니다.
            fatal = next((e for e in errors if isinstance(e, FatalTranslationError)), None)
            raise fatal or errors[0]
        if cancelled_batches:
            # 오류 없이 취소된 배치를 넘기면 체크포인트에 구멍이 납니다.
            raise RecoverableTranslationError(
                f"번역 배치 {cancelled_batches} 가 취소되어 체크포인트에서 다시 시도합니다."
            )

    # 번역된 SRT 저장
    atomic_write_text(output_path, srt.compose(translated_subs, reindex=False))
    partial_path, metadata_path = _translation_checkpoint_paths(output_path)
    partial_path.unlink(missing_ok=True)
    metadata_path.unlink(missing_ok=True)
    logger.info(f"번역 완료: {output_path.name} ({len(translated_subs)}개 자막)")

    return output_path


def merge_dual_subtitles(srt1_path: Path, srt2_path: Path, output_path: Path) -> Path:
    """인덱스로 두 SRT를 병합하며 한쪽에만 있는 자막도 버리지 않습니다."""
    import srt

    if not srt1_path.exists() or not srt2_path.exists():
        logger.error(f"동시 자막 병합 실패: 소스 파일 없음 ({srt1_path.name} 또는 {srt2_path.name})")
        raise FileNotFoundError("동시 자막 병합에 필요한 원본/번역 자막 파일을 찾을 수 없습니다.")

    content1 = srt1_path.read_text(encoding="utf-8")
    content2 = srt2_path.read_text(encoding="utf-8")

    subs1 = list(srt.parse(_strip_srt_metadata_header(content1)))
    subs2 = list(srt.parse(_strip_srt_metadata_header(content2)))

    by_index_1 = {sub.index: sub for sub in subs1}
    by_index_2 = {sub.index: sub for sub in subs2}
    ordered_indexes = sorted(set(by_index_1) | set(by_index_2))

    merged_subs: list[srt.Subtitle] = []
    unmatched = 0
    for output_index, source_index in enumerate(ordered_indexes, 1):
        sub1 = by_index_1.get(source_index)
        sub2 = by_index_2.get(source_index)
        if sub1 and sub2:
            combined_content = f"{sub1.content}\n{sub2.content}"
            start = min(sub1.start, sub2.start)
            end = max(sub1.end, sub2.end)
        else:
            unmatched += 1
            only = sub1 or sub2
            assert only is not None
            combined_content = only.content
            start = only.start
            end = only.end

        merged_subs.append(srt.Subtitle(
            index=output_index,
            start=start,
            end=end,
            content=combined_content,
        ))

    # 부모 디렉토리 생성 보장
    atomic_write_text(output_path, srt.compose(merged_subs))
    if unmatched:
        logger.warning(
            "동시 자막 병합: 한쪽에만 존재하는 자막 %d개를 단일 줄로 보존했습니다.",
            unmatched,
        )
    logger.info(f"동시 자막 병합 생성 완료: {output_path.name} ({len(merged_subs)}개 자막)")

    return output_path
