"""STT 엔진 공통 인터페이스 및 SRT 병합 유틸리티"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import srt

from ...utils.files import atomic_write_text

logger = logging.getLogger(__name__)

# 청크 양 끝의 이 폭 안쪽은 말이 잘려 들어가 있을 수 있어 믿지 않습니다.
_MERGE_EDGE_SECONDS = 2.0
_DUP_START_EPS = 1.20       # 중복 자막 시작 시각 유사 판정 (초)
_DUP_END_EPS = 1.20         # 중복 자막 종료 시각 유사 판정 (초)


@dataclass(frozen=True)
class DetectedTranscription:
    """자동 언어 감지를 포함한 STT 결과."""

    subtitles: list[srt.Subtitle]
    detected_language: str | None = None
    language_probability: float | None = None


class STTEngine(ABC):
    """STT 엔진 추상 클래스"""

    @abstractmethod
    async def transcribe(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        """
        오디오 파일을 텍스트로 변환.

        Args:
            audio_path: 오디오 파일 경로
            context_hint: 유저가 제공한 컨텍스트 힌트 (출연자 이름, 프로그램명 등)
            language: 오디오의 원본 언어 코드 (ko, en, ja, zh 등 또는 auto)

        Returns:
            srt.Subtitle 리스트
        """
        ...

    async def transcribe_rescue(
        self,
        audio_path: Path,
        context_hint: str = "",
        language: str = "ko",
    ) -> list[srt.Subtitle]:
        """짧은 누락 구간 재인식. 엔진별 구현이 없으면 일반 인식을 사용합니다."""
        return await self.transcribe(audio_path, context_hint=context_hint, language=language)

    async def transcribe_with_language_detection(
        self,
        audio_path: Path,
        context_hint: str = "",
    ) -> DetectedTranscription:
        """언어 자동 감지와 STT를 한 번에 수행합니다.

        엔진이 감지 메타데이터를 제공하지 않으면 언어는 ``None``입니다. 선택 언어
        모드는 이 값을 임의로 추측하지 않고 보수적으로 제외합니다.
        """
        subtitles = await self.transcribe(
            audio_path,
            context_hint=context_hint,
            language="auto",
        )
        return DetectedTranscription(subtitles=subtitles)

    def consume_filter_diagnostics(self) -> list[dict]:
        """마지막 호출들에서 필터링된 세그먼트 기록을 반환하고 비웁니다."""
        return []


def _resolve_chunk_boundary(
    before: list[srt.Subtitle],
    after: list[srt.Subtitle],
    cut: timedelta,
    half_overlap: timedelta,
) -> list[srt.Subtitle]:
    """앞 청크(누적) 결과와 뒤 청크 결과를 이음매 하나로 잇습니다.

    두 청크는 겹침 구간의 같은 소리를 서로 다르게 끊어 듣습니다. 그래서
    자막끼리 짝을 맞추지 않고, 양쪽 자막이 모두 끊기는 시각(이음매)을 컷에
    가장 가깝게 고릅니다. 이음매 앞은 앞 청크, 뒤는 뒤 청크 자막을 씁니다.

    - 이음매에 걸친 자막이 없으면 중복도 누락도 없습니다.
    - 그런 시각이 없으면(끊김 없이 긴 말) 걸친 몫이 가장 작은 시각을 고릅니다.
      걸친 자막은 자기 쪽 몫이 전체의 1/3 을 넘으면 남깁니다. 조금 겹치는
      편이 대사가 사라지는 것보다 낫습니다.
    - 상대 청크가 전혀 듣지 못한 자막은 이음매 반대편에 있어도 남깁니다.
      청크 가장자리 안에 통째로 들어간 짧은 조각만 예외입니다(잘린 말일 수 있음).
    """
    zero = timedelta(0)
    edge = timedelta(seconds=_MERGE_EDGE_SECONDS)
    # 두 청크가 함께 들은 구간입니다. 이 밖의 말은 한 청크만 들었습니다.
    shared_start = cut - half_overlap
    shared_end = cut + half_overlap
    zone_before = [sub for sub in before if sub.end > shared_start]
    zone_after = [sub for sub in after if sub.start < shared_end]

    def split_at(sub: srt.Subtitle, seam: timedelta) -> tuple[timedelta, timedelta]:
        """자막 길이를 (이음매 앞 몫, 이음매 뒤 몫)으로 나눕니다."""
        head = max(zero, min(seam, sub.end) - sub.start)
        tail = max(zero, sub.end - max(seam, sub.start))
        return head, tail

    def keeps_before(sub: srt.Subtitle, seam: timedelta) -> bool:
        head, tail = split_at(sub, seam)
        return head * 2 > tail

    def keeps_after(sub: srt.Subtitle, seam: timedelta) -> bool:
        head, tail = split_at(sub, seam)
        return tail * 2 >= head

    def straddle_cost(seam: timedelta) -> float:
        """이음매에 걸친 자막 때문에 겹치거나 사라질 길이(초)입니다."""
        total = zero
        for sub in zone_before:
            head, tail = split_at(sub, seam)
            total += min(tail, head * 2)
        for sub in zone_after:
            head, tail = split_at(sub, seam)
            total += min(head, tail * 2)
        # 0.1초보다 작은 차이로 컷에서 먼 이음매를 고르지 않게 합니다.
        return round(total.total_seconds(), 1)

    candidates = {cut}
    for sub in zone_before + zone_after:
        for moment in (sub.start, sub.end):
            if shared_start + edge <= moment <= shared_end - edge:
                candidates.add(moment)
    seam = min(candidates, key=lambda t: (straddle_cost(t), abs(t - cut), t))

    def heard_by(others: list[srt.Subtitle], sub: srt.Subtitle) -> bool:
        return any(min(sub.end, other.end) > max(sub.start, other.start) for other in others)

    # 상대 청크가 못 들은 자막은 남깁니다. 청크 가장자리 안에 통째로 들어간
    # 짧은 조각만 버립니다(청크 끝에서 잘린 말일 수 있음).
    result: list[srt.Subtitle] = []
    for sub in before:
        if keeps_before(sub, seam) or sub.start < shared_start:
            result.append(sub)
        elif sub.start < shared_end - edge and not heard_by(zone_after, sub):
            result.append(sub)
    for sub in after:
        if keeps_after(sub, seam) or sub.end > shared_end:
            result.append(sub)
        elif sub.end > shared_start + edge and not heard_by(zone_before, sub):
            result.append(sub)
    return result


def merge_chunk_subtitles(
    chunk_results: list[tuple[int, float, list[srt.Subtitle]]] | list[list[srt.Subtitle]],
    overlap_seconds: float = 30.0,
    *,
    chunk_offsets: Sequence[float] | None = None,
) -> list[srt.Subtitle]:
    """
    청크별 STT 결과를 하나의 자막으로 병합.

    각 청크는 이전 청크와 오버랩이 있으므로,
    오버랩 구간의 중복 자막을 제거하고 타임스탬프를 보정함.

    전략: 겹침의 중간점(컷) 근처에서 양쪽 자막이 모두 끊기는 시각을
    이음매로 삼아, 그 앞은 앞 청크, 뒤는 뒤 청크가 맡는다.
    이렇게 하면 각 청크의 "가장자리"(인식률 저하 구간) 대신
    상대 청크의 "안쪽"(인식률 높은 구간)이 사용됨.
    결과는 시작 시각 순이다.

    Args:
        chunk_results: (청크 인덱스, 청크 시작 오프셋(초), 자막 리스트) 튜플.
            이전 호출 형식에서는 자막 리스트들만 전달할 수 있습니다.
        overlap_seconds: 오버랩 길이(초)
        chunk_offsets: 이전 호출 형식용 청크 시작 오프셋 목록. 신규 코드는
            ``chunk_results`` 튜플에 오프셋을 포함해야 합니다.

    Returns:
        병합된 srt.Subtitle 리스트
    """
    def _normalize_text(text: str) -> str:
        return " ".join((text or "").strip().split())

    def _is_duplicate(prev: srt.Subtitle, curr: srt.Subtitle) -> bool:
        """경계 근처에서 같은 자막이 재인식된 경우를 완만하게 제거."""
        if _normalize_text(prev.content) != _normalize_text(curr.content):
            return False
        ds = abs((curr.start - prev.start).total_seconds())
        de = abs((curr.end - prev.end).total_seconds())
        return ds <= _DUP_START_EPS and de <= _DUP_END_EPS

    def _append_dedup(dst: list[srt.Subtitle], sub: srt.Subtitle) -> None:
        if not dst:
            dst.append(sub)
            return

        prev = dst[-1]
        if _is_duplicate(prev, sub):
            # 더 긴 버전을 채택 (경계 근처에서 다음 청크가 더 정확한 경우가 잦음)
            prev_dur = (prev.end - prev.start).total_seconds()
            curr_dur = (sub.end - sub.start).total_seconds()
            if curr_dur > prev_dur:
                dst[-1] = srt.Subtitle(
                    index=prev.index,
                    start=sub.start,
                    end=sub.end,
                    content=sub.content,
                )
            return

        dst.append(sub)

    if chunk_offsets is not None:
        if len(chunk_results) != len(chunk_offsets):
            raise ValueError(
                "chunk_results와 chunk_offsets의 길이가 일치해야 합니다: "
                f"{len(chunk_results)} != {len(chunk_offsets)}"
            )
        logger.warning(
            "merge_chunk_subtitles의 이전 chunk_offsets 호출 형식을 감지했습니다. "
            "(index, offset, subtitles) 튜플 형식으로 전환하세요."
        )
        normalized_results = [
            (idx, float(chunk_offsets[idx]), subtitles)
            for idx, subtitles in enumerate(chunk_results)
        ]
    else:
        normalized_results = list(chunk_results)
        for item in normalized_results:
            if not isinstance(item, tuple) or len(item) != 3:
                raise TypeError(
                    "chunk_results는 (index, offset_seconds, subtitles) 튜플 목록이어야 합니다."
                )

    # 호출자가 보유한 목록을 변경하지 않고 청크 인덱스 순서로 정렬
    normalized_results.sort(key=lambda x: x[0])

    def _to_global(offset_seconds: float, subtitles: list[srt.Subtitle]) -> list[srt.Subtitle]:
        offset = timedelta(seconds=offset_seconds)
        result = []
        for sub in subtitles:
            start = sub.start + offset
            end = sub.end + offset
            if end <= start:
                continue
            result.append(srt.Subtitle(index=0, start=start, end=end, content=sub.content))
        return result

    merged: list[srt.Subtitle] = []

    if overlap_seconds <= 0:
        # VAD 분할: 청크가 겹치지 않으므로 오프셋만 더해 순서대로 잇습니다.
        for _chunk_idx, offset_seconds, subtitles in normalized_results:
            for sub in _to_global(offset_seconds, subtitles):
                sub.index = len(merged) + 1
                _append_dedup(merged, sub)
    else:
        # 고정 분할: 청크 k 는 끝에 overlap 만큼 다음 청크와 겹칩니다.
        # 겹침의 중간점(컷) 근처의 이음매를 기준으로 앞은 앞 청크, 뒤는 뒤
        # 청크가 맡습니다.
        half_overlap = timedelta(seconds=overlap_seconds / 2)
        accumulated: list[srt.Subtitle] = []
        previous_empty = True  # 첫 청크 앞에는 겹치는 청크가 없습니다.
        for _chunk_idx, offset_seconds, subtitles in normalized_results:
            incoming = _to_global(offset_seconds, subtitles)
            if previous_empty or not incoming:
                # 바로 앞 청크나 이번 청크가 비어 있으면 겹침 구간을 들은 쪽은
                # 남은 쪽뿐입니다. 이때 자르면 대사가 사라집니다.
                accumulated.extend(incoming)
            else:
                cut = timedelta(seconds=offset_seconds) + half_overlap
                accumulated = _resolve_chunk_boundary(accumulated, incoming, cut, half_overlap)
            previous_empty = not incoming
        accumulated.sort(key=lambda sub: (sub.start, sub.end))
        for sub in accumulated:
            sub.index = len(merged) + 1
            _append_dedup(merged, sub)

    # 인덱스 재정렬
    for i, sub in enumerate(merged, 1):
        sub.index = i

    logger.info(f"자막 병합 완료: 총 {len(merged)}개 항목")
    return merged


def save_srt(subtitles: list[srt.Subtitle], output_path: Path) -> Path:
    """SRT 파일 저장"""
    content = srt.compose(subtitles)
    # 재개 로직은 비어 있지 않은 SRT를 완료본으로 보므로, 기록 도중 중단돼도 잘린 파일이 남으면 안 됩니다.
    atomic_write_text(output_path, content)
    logger.info(f"SRT 저장: {output_path} ({len(subtitles)}개 항목)")
    return output_path
