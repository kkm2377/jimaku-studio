"""STT 후처리 — 정크 자막 필터링 모듈

Whisper의 hallucination이나 무의미한 출력을 제거합니다.
"""

from __future__ import annotations

import logging
import re
import unicodedata

import srt

logger = logging.getLogger(__name__)


def _compact_text(text: str) -> str:
    """공백/구두점을 제거한 비교용 문자열을 반환합니다."""
    return re.sub(r"[\s!！?？.。、,…\-ー~～:：;；\(\)（）\[\]【】\{\}「」『』\"'`]+", "", text).lower()


def compact_subtitle_text(text: str) -> str:
    """외부 모듈에서 재사용할 수 있는 정규화 텍스트 헬퍼."""
    return _compact_text(text)

# ─── 알려진 hallucination 패턴 ───
# Whisper가 음악/노이즈 구간에서 반복 출력하는 것들
HALLUCINATION_PATTERNS = {
    # 일본어 hallucination
    "病気",
    "女性",
    "男性",
    "字幕",
    "日本語字幕",
    "韓国語字幕",
    "字幕放送",
    "字幕制作",
    "字幕提供",
    "ご視聴",
    "ご視聴ありがとうございました",
    "視聴ありがとうございました",
    "チャンネル登録",
    "チャンネル登録よろしくお願いします",
    "チャンネル登録お願いします",
    "高評価お願いします",
    # NOTE: "감사합니다", "ありがとうございました", "お願いします", "いいね"는
    # 실제 대화에도 흔합니다. 상시 제거 목록에 두면 드라마의 마무리 인사가
    # 통째로 사라지므로, 인트로/엔딩 문맥 필터에서만 판단합니다.
    # 한국어 방송사/플랫폼명 (음악 구간에서 반복 출력)
    "MBC",
    "KBS",
    "SBS",
    "tvN",
    "JTBC",
    "EBS",
    "OCN",
    "채널A",
    "TV조선",
    "쿠팡플레이",
    "넷플릭스",
    "티빙",
    "웨이브",
    "왓챠",
    "디즈니플러스",
    # 한국어 음악 구간 hallucination
    "시청해 주셔서 감사합니다",
    "시청해주셔서 감사합니다",
    "구독과 좋아요 부탁드립니다",
    "구독과 좋아요",
    "다음 시간에 만나요",
    "자막 제공",
    "자막 제작",
    "한국어 자막",
    "영상 제공",
    "제작 지원",
    "다시보기",
    # 영어 hallucination (음악 구간)
    "Thank you for watching",
    "Subscribe",
    "Like and subscribe",
    "Thanks for watching",
}
HALLUCINATION_PATTERNS_COMPACT = {_compact_text(text) for text in HALLUCINATION_PATTERNS}

# 방송 인트로/무음에서 문장 일부가 덧붙어도 확실하게 판별할 수 있는 패턴만 둡니다.
# "감사합니다"처럼 실제 대화에도 흔한 짧은 표현은 부분 일치 목록에 넣지 않습니다.
HALLUCINATION_SUBSTRING_PATTERNS_COMPACT = {
    _compact_text(text)
    for text in {
        "자막 제공",
        "자막 제작",
        "광고를 포함",
        "시청해 주셔서 감사합니다",
        "구독과 좋아요",
        "Thank you for watching",
        "Thanks for watching",
        "Like and subscribe",
        "ご視聴ありがとうございました",
        "チャンネル登録",
    }
}

# 정규식 패턴: 기호만 있는 자막
SYMBOL_ONLY_PATTERN = re.compile(r"^[\s!！?？.。、,…\-ー~～♪♫★☆※#＃@＠\(\)（）\[\]【】\{\}「」『』]+$")

# 정규식 패턴: 같은 글자만 매우 길게 반복되는 노이즈
LONG_SINGLE_CHAR_REPETITION_PATTERN = re.compile(r"^(.)\1{7,}$", re.DOTALL)

# 정규식 패턴: 음절/단어 단위 루프 환각 (1~6글자 토큰이 10회 이상 연속 반복)
LOOP_HALLUCINATION_PATTERN = re.compile(r"(.{1,6}?)\1{9,}", re.DOTALL)

# 쇼 타이틀 계열 hallucination (단독/크레딧형)
SHOW_TITLE_ONLY_PATTERN = re.compile(
    r"^(?:환승연애\s*4|乗り換え恋愛\s*4|transit\s*love\s*4)[\s!！?？.,、。~～\-]*$",
    re.IGNORECASE,
)
SHOW_TITLE_CREDIT_PATTERN = re.compile(
    r"(?:환승연애\s*4|乗り換え恋愛\s*4).{0,16}(?:출연진|キャスト|字幕|제공|提供)",
    re.IGNORECASE,
)

# Whisper가 무음·음악 구간에서 일본어/한국어 자막 제작 크레딧을 발화처럼 반복 생성하는
# 대표 패턴입니다. 실제 발화가 아닌 자막 메타 문구만 상시 제거합니다.
UNAMBIGUOUS_CREDIT_HALLUCINATION_PATTERN = re.compile(
    r"^(?:"
    r"(?:(?:日本語|韓国語|英語|中国語)\s*(?:の)?\s*)?字幕(?:作成|制作|提供|放送|翻訳)(?:者)?(?:\s*(?:by\s*|：|:|\/|-)\s*.*|\s+.*)?|"
    r"(?:日本語|韓国語|英語|中国語)\s*(?:の)?\s*字幕(?:\s*(?:by\s*|：|:|\/|-)\s*.*|\s*(?:を|が|の|は)?(?:使っ|作成|制作|利用|表示|ご覧).*)*|"
    r"字幕(?:\s*(?:を|が|の|は))?(?:使っ|作成|制作|利用|表示|ご覧|提供)(?:て|いただき|.*)?|"
    r"日本語字幕(?:\s*(?:は|が|を|で|に|の))?.*|"
    r"(?:한국어|일본어)\s*자막(?:\s*(?:제작|제공|:)\s*.*)?|"
    r"자막\s*(?:제작|제공)(?:\s*:?\s*.*)?|"
    r"(?:ご)?視聴(?:ありがとう|感謝)(?:ございま(?:した|す))?.*|"
    r"チャンネル登録(?:과 좋아요|と高評価)?(?:よろしく|お願い)?.*|"
    r"(?:subtitles?|captions?)\s+(?:by|created\s+by|provided\s+by).*|"
    r"translated\s+by.*"
    r")$",
    re.IGNORECASE,
)
DELETION_PLACEHOLDER_PATTERN = re.compile(
    r"^[\(\[【（]?\s*(?:削除|삭제|removed?)\s*[\)\]】）]?$",
    re.IGNORECASE,
)

NUMERIC_ONLY_PATTERN = re.compile(
    r"^[+-]?\d{1,4}\s*(?:번째|番目|등|위|번|位|番)?$",
    re.IGNORECASE,
)
MAX_DUPLICATE_GAP_SECONDS = 8.0
MAX_NUMERIC_SEQUENCE_STEP_SECONDS = 2.5
MAX_NUMERIC_SEQUENCE_INCREMENT = 10


def _is_hallucination_text(text: str) -> bool:
    """정규화 매칭까지 포함해 hallucination 여부를 판단합니다."""
    if text in HALLUCINATION_PATTERNS:
        return True

    compact = _compact_text(text)
    if compact in HALLUCINATION_PATTERNS_COMPACT:
        return True

    if any(pattern in compact for pattern in HALLUCINATION_SUBSTRING_PATTERNS_COMPACT):
        return True

    if SHOW_TITLE_ONLY_PATTERN.match(text):
        return True

    if SHOW_TITLE_CREDIT_PATTERN.search(text):
        return True

    if UNAMBIGUOUS_CREDIT_HALLUCINATION_PATTERN.match(text):
        return True

    return False


def is_unambiguous_hallucination_text(text: str) -> bool:
    """위치와 설정에 관계없이 제거해도 되는 크레딧/삭제 표식을 판별합니다."""
    stripped = (text or "").strip()
    return bool(
        UNAMBIGUOUS_CREDIT_HALLUCINATION_PATTERN.match(stripped)
        or DELETION_PLACEHOLDER_PATTERN.match(stripped)
    )


def _is_long_single_char_repetition(text: str) -> bool:
    """공백/기호를 제외했을 때 같은 글자만 길게 반복되는지 확인합니다."""
    compact = _compact_text(text)
    if len(compact) < 8:
        return False
    return bool(LONG_SINGLE_CHAR_REPETITION_PATTERN.match(compact))


def is_syllable_loop_hallucination_text(text: str) -> bool:
    """단어나 음절이 비정상적으로 많이 반복되는 STT 루프 환각(예: 따라라라라라...)을 판별합니다."""
    compact = _compact_text(text)
    if len(compact) < 20:
        return False
    match = LOOP_HALLUCINATION_PATTERN.search(compact)
    if not match:
        return False
    repeated_chunk = match.group(0)
    return len(repeated_chunk) >= 30 or (len(repeated_chunk) / len(compact) >= 0.5)


def is_physically_impossible_speech(text: str, duration_sec: float) -> bool:
    """물리적으로 발화가 불가능한 초당 글자수(CPS)를 가진 정크 자막을 판별합니다."""
    length = len(text.strip())
    if length < 40:
        return False
    if duration_sec < 0:
        # end < start 인 긴 큐는 타임스탬프 자체가 깨진 정크입니다.
        return True
    if duration_sec <= 0.2 and length >= 40:
        return True
    if duration_sec <= 0.5 and length >= 70:
        return True
    if duration_sec <= 1.0 and length >= 120:
        return True
    return False


def is_obvious_junk_subtitle_text(text: str, duration_sec: float = 0.0) -> bool:
    """VAD 등 상위 단계에서도 재사용 가능한 명백한 정크 판별."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    if SYMBOL_ONLY_PATTERN.match(stripped):
        return True
    if _is_long_single_char_repetition(stripped):
        return True
    if is_syllable_loop_hallucination_text(stripped):
        return True
    if duration_sec > 0 and is_physically_impossible_speech(stripped, duration_sec):
        return True
    return False


def filter_intro_ghost_subtitles(
    subtitles: list[srt.Subtitle],
    intro_window_seconds: float = 90.0,
    isolated_gap_seconds: float = 12.0,
    duplicate_threshold: int = 3,
) -> list[srt.Subtitle]:
    """초반 무음·로고 구간의 신뢰하기 어려운 유령 자막을 보수적으로 제거합니다.

    초반 보호 구간에서 알려진 STT 환각, 짧은 간격으로 반복되는 동일 문구
    블록 전체, 양옆 대사와 멀리 떨어진 한 줄을 제거합니다. 실제 대사가 여러 줄로
    이어지는 구간과 보호 구간 이후 자막은 그대로 유지합니다.
    """
    if not subtitles or intro_window_seconds <= 0:
        return subtitles

    intro_limit = float(intro_window_seconds)
    isolation_limit = max(0.0, float(isolated_gap_seconds))
    positions_to_remove: set[int] = set()
    removed_reasons: dict[str, int] = {}

    def mark_positions(positions: set[int], reason: str) -> None:
        new_positions = positions - positions_to_remove
        if not new_positions:
            return
        positions_to_remove.update(new_positions)
        removed_reasons[reason] = removed_reasons.get(reason, 0) + len(new_positions)

    known_hallucinations = {
        index
        for index, sub in enumerate(subtitles)
        if sub.start.total_seconds() <= intro_limit
        and _is_hallucination_text(sub.content.strip())
    }
    mark_positions(known_hallucinations, "known_hallucination")

    for run in find_consecutive_duplicate_run_positions(
        subtitles,
        threshold=duplicate_threshold,
    ):
        first_position = min(run)
        if subtitles[first_position].start.total_seconds() <= intro_limit:
            mark_positions(run, "repeated_block")

    remaining_positions = [
        index
        for index in range(len(subtitles))
        if index not in positions_to_remove
    ]
    isolated_positions: set[int] = set()
    for candidate_index, position in enumerate(remaining_positions):
        sub = subtitles[position]
        if sub.start.total_seconds() > intro_limit:
            continue

        previous_gap = float("inf")
        if candidate_index > 0:
            previous_sub = subtitles[remaining_positions[candidate_index - 1]]
            previous_gap = max(
                0.0,
                (sub.start - previous_sub.end).total_seconds(),
            )

        next_gap = float("inf")
        if candidate_index + 1 < len(remaining_positions):
            next_sub = subtitles[remaining_positions[candidate_index + 1]]
            next_gap = max(
                0.0,
                (next_sub.start - sub.end).total_seconds(),
            )

        if previous_gap > isolation_limit and next_gap > isolation_limit:
            isolated_positions.add(position)

    mark_positions(isolated_positions, "isolated_intro_line")

    if not positions_to_remove:
        return subtitles

    kept_subtitles = [
        sub
        for position, sub in enumerate(subtitles)
        if position not in positions_to_remove
    ]
    result = [
        srt.Subtitle(
            index=new_index,
            start=sub.start,
            end=sub.end,
            content=sub.content,
        )
        for new_index, sub in enumerate(kept_subtitles, 1)
    ]
    logger.info(
        "[초반 보호] 유령 자막 제거: %d/%d개 (%s)",
        len(positions_to_remove),
        len(subtitles),
        ", ".join(
            f"{reason}={count}"
            for reason, count in sorted(removed_reasons.items())
        ),
    )
    return result


def filter_junk_subtitles(
    subtitles: list[srt.Subtitle],
    min_duration_sec: float = 0.0,
    max_single_char: bool = False,
    remove_hallucinations: bool = False,
    remove_consecutive_duplicates: int = 0,
    remove_sequential_numbers: int = 0,
) -> list[srt.Subtitle]:
    """
    정크 자막을 필터링합니다.

    Args:
        subtitles: 원본 자막 리스트
        min_duration_sec: 최소 자막 표시 시간 (초). 이보다 짧으면 제거.
        max_single_char: True이면 단일 문자 자막 제거 ("!", "あ" 등)
        remove_hallucinations: True이면 알려진 hallucination 패턴 제거
        remove_consecutive_duplicates: N이면 동일 텍스트가 N회 이상 연속 시 제거 (0=비활성)
        remove_sequential_numbers: N이면 작은 폭으로 증가하는 숫자·순위 자막이
            N회 이상 빠르게 이어질 때 제거 (0=비활성)

    Returns:
        필터링된 자막 리스트 (인덱스 재부여됨)
    """
    original_count = len(subtitles)
    removed_reasons: dict[str, int] = {}

    def mark_removed(reason: str):
        removed_reasons[reason] = removed_reasons.get(reason, 0) + 1

    filtered: list[srt.Subtitle] = []

    for i, sub in enumerate(subtitles):
        text = sub.content.strip()
        duration = (sub.end - sub.start).total_seconds()

        # 1. 빈 텍스트
        if not text:
            mark_removed("empty")
            continue

        # 무음 구간에서 반복 생성되는 명백한 일본어 자막 제작 크레딧 환각은
        # 위치와 사용자 설정에 관계없이 제거합니다.
        if is_unambiguous_hallucination_text(text):
            mark_removed(
                "deletion_placeholder"
                if DELETION_PLACEHOLDER_PATTERN.match(text)
                else "credit_hallucination"
            )
            continue

        # 2. 너무 짧은 자막 (coverage 우선 파이프라인에서는 기본 비활성)
        if min_duration_sec > 0 and duration < min_duration_sec:
            mark_removed("too_short")
            continue

        # 3. 기호만 있는 자막
        if SYMBOL_ONLY_PATTERN.match(text):
            mark_removed("symbol_only")
            continue

        # 4. 단일 문자 자막 (일본어 한 글자 등)
        if max_single_char and len(text) <= 1:
            mark_removed("single_char")
            continue

        # 5. 알려진 hallucination 패턴
        if remove_hallucinations and _is_hallucination_text(text):
            mark_removed("hallucination")
            continue

        # 6. 같은 글자만 매우 길게 반복되는 노이즈
        if _is_long_single_char_repetition(text):
            mark_removed("long_single_char_repetition")
            continue

        # 6-1. 음절/단어가 비정상적으로 반복되는 루프 환각 노이즈 (예: "따라라라라...")
        if is_syllable_loop_hallucination_text(text):
            mark_removed("syllable_loop_hallucination")
            continue

        # 6-2. 물리적으로 발화가 불가능한 비현실적 CPS 자막
        if is_physically_impossible_speech(text, duration):
            mark_removed("physically_impossible_speech")
            continue

        filtered.append(sub)

    # 7. 연속 중복 제거 (같은 텍스트가 N번 연속)
    if remove_consecutive_duplicates > 0:
        deduped = _remove_consecutive_duplicates(filtered, remove_consecutive_duplicates)
        dup_removed = len(filtered) - len(deduped)
        if dup_removed > 0:
            removed_reasons["consecutive_duplicate"] = dup_removed
        filtered = deduped

    # 8. 숫자만 11, 12, 13... 식으로 빠르게 증가하는 STT 환각 제거
    if remove_sequential_numbers > 0:
        without_sequences = _remove_sequential_numeric_runs(
            filtered,
            threshold=remove_sequential_numbers,
        )
        sequence_removed = len(filtered) - len(without_sequences)
        if sequence_removed > 0:
            removed_reasons["sequential_number"] = sequence_removed
        filtered = without_sequences

    # 인덱스 재부여
    result = []
    for i, sub in enumerate(filtered, 1):
        content = sub.content.strip()
        for prefix in ("speech|", "onscreen_text|", "mixed|"):
            if content.startswith(prefix):
                content = content[len(prefix):].strip()
                break
        result.append(srt.Subtitle(
            index=i,
            start=sub.start,
            end=sub.end,
            content=content,
        ))

    removed_count = original_count - len(result)

    if removed_count > 0:
        logger.info(
            f"[후처리] 정크 자막 제거: {removed_count}/{original_count}개 "
            f"({removed_count / original_count * 100:.1f}%)"
        )
        for reason, count in sorted(removed_reasons.items(), key=lambda x: -x[1]):
            logger.info(f"  - {reason}: {count}개")
    else:
        logger.info(f"[후처리] 정크 자막 없음 ({original_count}개 모두 유지)")

    return result


def _remove_consecutive_duplicates(
    subtitles: list[srt.Subtitle],
    threshold: int = 3,
) -> list[srt.Subtitle]:
    """
    동일한 텍스트가 threshold 회 이상 기계 산물 간격으로 연속되면 첫 자막만 남깁니다.

    AGENTS.md 불변식: 간격 0.15초 이하만 기계 산물로 보고, 그보다 띄어진
    반복(0.2~8초)은 실제 대화 반복일 수 있으므로 유지합니다. 8초 기준은
    `find_consecutive_duplicate_run_positions` 의 진단용 기본값일 뿐
    제거에 쓰면 안 됩니다.
    """
    if not subtitles:
        return subtitles

    positions_to_remove: set[int] = set()
    for run in find_consecutive_duplicate_run_positions(
        subtitles,
        threshold=threshold,
        max_gap_seconds=REPEAT_ARTIFACT_MAX_GAP_SECONDS,
    ):
        positions_to_remove.update(sorted(run)[1:])
    if not positions_to_remove:
        return subtitles
    return [
        sub for index, sub in enumerate(subtitles)
        if index not in positions_to_remove
    ]


def find_consecutive_duplicate_run_positions(
    subtitles: list[srt.Subtitle],
    threshold: int = 3,
    max_gap_seconds: float = MAX_DUPLICATE_GAP_SECONDS,
) -> list[set[int]]:
    """짧은 간격으로 반복된 동일 문구 블록의 리스트 위치를 반환합니다.

    ``max_gap_seconds`` 는 같은 문구로 이어졌다고 볼 최대 뒤 간격입니다.
    진단·게이트용 기본값은 8초이고, **제거** 경로는 호출부에서
    0.15초로 좁혀 실제 대화 반복을 지우지 않게 합니다.
    """
    if not subtitles or threshold <= 1:
        return []

    runs: list[set[int]] = []
    run_start = 0
    prev_text = _compact_text(subtitles[0].content)
    previous_sub = subtitles[0]
    for index, sub in enumerate(subtitles[1:], 1):
        current_text = _compact_text(sub.content)
        gap_seconds = (sub.start - previous_sub.end).total_seconds()

        if current_text and current_text == prev_text and gap_seconds <= max_gap_seconds:
            pass
        else:
            if index - run_start >= threshold:
                runs.append(set(range(run_start, index)))
            run_start = index
            prev_text = current_text
        previous_sub = sub

    if len(subtitles) - run_start >= threshold:
        runs.append(set(range(run_start, len(subtitles))))
    return runs


# STT 가 같은 구간을 두 번 뱉을 때 두 자막 사이에는 쉼이 없습니다.
# 앞 자막이 끝나는 즉시 다음 자막이 같은 문구로 시작합니다. 대화에서
# 사람이 같은 말을 되풀이했다면 그 사이에는 반드시 간격이 있습니다.
# 실측(라스트 스테이지 2화) 기준, 동일 문구 17건 중 14건이 gap 0.00초였고
# 나머지 3건(아 / 쇼지. / 정민준, 캐스퍼입니다.)은 0.5~3.4초로 실제
# 반복이었습니다. 이 기준으로 갈라야 말이 지워지지 않습니다.
REPEAT_ARTIFACT_MAX_GAP_SECONDS = 0.15



def find_stt_repeat_artifacts(
    subtitles: list[srt.Subtitle],
) -> list[int]:
    """STT 반복 산물로 판단되는 자막 인덱스들을 반환합니다.

    ``find_consecutive_duplicate_run_positions`` 는 8초까지의 간격을
    동일 문구로 보고하므로 실제 대화 반복까지 잡아냅니다. 그래서
    ``threshold=2`` 로 낮추면 "아" "아" 도 걸리고, 그대로 낮추면
    문장 2회 반복(실제 17건)은 하나도 못 잡았습니다. 여기서는 간격
    0.15초 이하로 좁혀 **기계 산물만** 가리킵니다.

    반환은 "제거할 자막 인덱스" 목록입니다. 각 반복 묶음의 첫 자막은
    남기고 두 번째부터를 돌려줍니다.
    """
    if not subtitles:
        return []
    drop: list[int] = []
    prev_text = _compact_text(subtitles[0].content)
    previous_sub = subtitles[0]
    for index, sub in enumerate(subtitles[1:], 1):
        current_text = _compact_text(sub.content)
        gap = (sub.start - previous_sub.end).total_seconds()
        if (current_text and current_text == prev_text
                and gap <= REPEAT_ARTIFACT_MAX_GAP_SECONDS):
            drop.append(index)
        else:
            prev_text = current_text
        previous_sub = sub
    return drop


def collapse_stt_repeat_artifacts(
    subtitles: list[srt.Subtitle],
) -> tuple[list[srt.Subtitle], list[int]]:
    """STT 반복 산물을 제거합니다. 각 반복의 첫 자막은 남깁니다.

    인덱스는 그대로 두어 KO/JA 정렬이 깨지지 않게 하고, 반환된 제거
    인덱스를 상대 언어 파일에도 그대로 적용하면 개수가 맞습니다.
    """
    drop = set(find_stt_repeat_artifacts(subtitles))
    if not drop:
        return list(subtitles), []
    kept = [sub for index, sub in enumerate(subtitles) if index not in drop]
    return kept, sorted(drop)


def _numeric_subtitle_value(text: str) -> int | None:
    """숫자·순위 단독 자막을 정수로 변환하고 일반 대사/시간/금액은 제외합니다."""
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    normalized = normalized.rstrip(".!。")
    if not NUMERIC_ONLY_PATTERN.fullmatch(normalized):
        return None
    try:
        match = re.match(r"^[+-]?\d{1,4}", normalized)
        return int(match.group(0)) if match else None
    except ValueError:
        return None


def find_sequential_numeric_run_positions(
    subtitles: list[srt.Subtitle],
    threshold: int = 4,
) -> list[set[int]]:
    """빠른 오름차순 숫자·순위 자막 블록의 리스트 위치를 반환합니다.

    STT 환각은 1, 3, 5처럼 일부 숫자를 건너뛰기도 하므로 정확히 +1만 보지
    않고, 짧은 시간 안에 작은 폭으로 계속 증가하는 블록을 검출합니다.
    """
    if threshold <= 1 or not subtitles:
        return []

    runs: list[set[int]] = []
    index = 0
    while index < len(subtitles):
        first_value = _numeric_subtitle_value(subtitles[index].content)
        if first_value is None:
            index += 1
            continue

        end = index + 1
        previous_value = first_value
        while end < len(subtitles):
            current_value = _numeric_subtitle_value(subtitles[end].content)
            step_seconds = (
                subtitles[end].start - subtitles[end - 1].start
            ).total_seconds()
            if (
                current_value is None
                or current_value <= previous_value
                or current_value - previous_value > MAX_NUMERIC_SEQUENCE_INCREMENT
                or step_seconds > MAX_NUMERIC_SEQUENCE_STEP_SECONDS
            ):
                break
            previous_value = current_value
            end += 1

        if end - index >= threshold:
            runs.append(set(range(index, end)))
            index = end
        else:
            index += 1

    return runs


def count_sequential_numeric_runs(
    subtitles: list[srt.Subtitle],
    threshold: int = 4,
) -> int:
    """품질 게이트에서 재사용할 오름차순 숫자 환각 블록 수입니다."""
    return len(find_sequential_numeric_run_positions(subtitles, threshold=threshold))


def _remove_sequential_numeric_runs(
    subtitles: list[srt.Subtitle],
    threshold: int = 4,
) -> list[srt.Subtitle]:
    positions = set().union(
        *find_sequential_numeric_run_positions(subtitles, threshold=threshold)
    ) if subtitles else set()
    if not positions:
        return subtitles
    return [sub for index, sub in enumerate(subtitles) if index not in positions]


def count_consecutive_duplicate_runs(
    subtitles: list[srt.Subtitle],
    threshold: int = 3,
    max_gap_seconds: float = REPEAT_ARTIFACT_MAX_GAP_SECONDS,
) -> int:
    """기계 산물 간격(기본 0.15초 이하)의 연속 복제 문자열 블록 수를 반환합니다."""
    return len(
        find_consecutive_duplicate_run_positions(
            subtitles,
            threshold=threshold,
            max_gap_seconds=max_gap_seconds,
        )
    )
