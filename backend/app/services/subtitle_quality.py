"""자막 품질 감사 및 자체 복구.

"완료" 로 노출된 자막에는 눈에 잘 띄지 않는 오염이 남습니다. 실측 사례:

* 번역/교정 모델이 입력 형식(``번호|type|한국어|일본어``)을 그대로 되풀이해
  ``한국어|일본어`` 형태의 이중 언어 자막이혼합 — 2,194줄 중 64줄.
* STT 조각(``2.`` / ``3.``)이 독립 자막으로 남아 번역 단계에서 숫자로 뭉개짐.
* 인접 자막이 서로 겹쳐 한 화면에 두 줄이 겹쳐 보임.

이 모듈은 문제를 **감지**하는 데서 끝나지 않고, 안전하게 고칠 수 있는 것은
고친 뒤, 고칠 수 없는 것은 확정적인 근거와 함께 보고합니다. 조용히 통과시키지
않는 것이 첫 번째 목표입니다.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Optional

import srt

from ..utils.files import atomic_write_text
from ..utils.srt_metadata import preserve_srt_metadata, strip_srt_metadata

logger = logging.getLogger(__name__)

_HANGUL_RE = re.compile(r"[가-힣ㄱ-ㅎㅏ-ㅣ]")
_KANA_CJK_RE = re.compile(r"[぀-ヿㇰ-ㇿ一-鿿]")
_NUMERIC_ONLY_RE = re.compile(r"^[\d\s.,:%\-/()]+$")
# 글자도 숫자도 없는 자막은 표시할 내용이 없습니다. 구분자만 남은 줄("|")
# 같은 잔재도 여기서 걸러집니다.
_HAS_CONTENT_RE = re.compile(r"[0-9A-Za-z぀-ヿㇰ-ㇿ一-鿿가-힣ㄱ-ㅎㅏ-ㅣ]")


@dataclass
class QualityIssue:
    kind: str
    count: int
    severity: str          # "critical" | "warning"
    detail: str
    positions: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "count": self.count,
            "severity": self.severity,
            "detail": self.detail,
            "positions": self.positions[:50],
        }


@dataclass
class QualityReport:
    path: str
    total: int
    duration_minutes: float
    subtitles_per_minute: float
    coverage_ratio: float
    issues: list[QualityIssue] = field(default_factory=list)

    @property
    def critical(self) -> list[QualityIssue]:
        return [i for i in self.issues if i.severity == "critical"]

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "total": self.total,
            "duration_minutes": round(self.duration_minutes, 1),
            "subtitles_per_minute": round(self.subtitles_per_minute, 1),
            "coverage_ratio": round(self.coverage_ratio, 3),
            "critical": [i.as_dict() for i in self.critical],
            "warnings": [i.as_dict() for i in self.issues if i.severity == "warning"],
        }


def load_subtitles(path: Path) -> list[srt.Subtitle]:
    return list(srt.parse(strip_srt_metadata(path.read_text(encoding="utf-8"))))


def split_bilingual_echo(text: str) -> Optional[str]:
    """``한국어|일본어`` 형태에서 일본어만 반환합니다. 아니면 None.

    교정 모델이 형식을 지키지 않고 입력을 그대로 되풀이하면 마지막 필드가
    번역 결과입니다. 이 파이프라인에서 pipe 는 오직 그 형식에서만 나오므로
    pipe 가 있으면 마지막 필드를 취하는 것이 맞습니다.

    일본어 문자가 없더라도 취합니다. 고유명사나 외래어는 로마자·숫자로
    번역되는 경우가 많고, 실제로 30줄이 여기 해당했습니다. 마지막 필드가
    비었을 때만 손대지 않습니다.
    """
    if "|" not in text:
        return None
    # 모델이 뒤에 구분자를 남기는 경우가 있어 빈 필드는 버립니다.
    # "ありがとう|" 처럼 일본어만 남은 줄도 여기서 정리됩니다.
    fields = [field.strip() for field in text.split("|")]
    fields = [field for field in fields if field]
    return fields[-1] if fields else None


def audit_subtitles(path: Path, *, target_lang: str = "ja") -> QualityReport:
    """자막 파일의 결함을 전부 조사합니다."""
    subtitles = load_subtitles(path)
    if not subtitles:
        return QualityReport(
            path=str(path), total=0, duration_minutes=0.0,
            subtitles_per_minute=0.0, coverage_ratio=0.0,
            issues=[QualityIssue("empty", 1, "critical", "자막이 비어 있습니다")],
        )

    duration = (subtitles[-1].end - subtitles[0].start).total_seconds() / 60.0
    coverage = sum(
        max((s.end - s.start).total_seconds(), 0.0) for s in subtitles
    ) / 60.0
    issues: list[QualityIssue] = []

    # 1) 이중 언어 자막
    bilingual = [
        s.index for s in subtitles
        if target_lang == "ja" and split_bilingual_echo(s.content) is not None
    ]
    if bilingual:
        issues.append(QualityIssue(
            "bilingual_echo", len(bilingual), "critical",
            "한국어와 일본어가 한 줄에 섞여 있습니다 (교정 응답 형식 위반)",
            bilingual,
        ))

    # 2) 문장 수준 한글 잔존 (짧은 고유명사는 정상).
    #    번역본을 대상으로만 봅니다. 한국어 원본은 당연히 한글이므로
    #    같은 기준을 적용하면 전부 결함으로 잡힙니다.
    sentence_hangul: list[int] = []
    if target_lang not in ("ko", "kor"):
        sentence_hangul = [
            s.index for s in subtitles
            if _HANGUL_RE.search(s.content)
            and len(_HANGUL_RE.findall(s.content)) >= 4
        ]
        if sentence_hangul:
            issues.append(QualityIssue(
                "sentence_hangul", len(sentence_hangul), "critical",
                "문장 수준으로 한글이 남았습니다 (번역 누락)",
                sentence_hangul,
            ))

    # 3) 단독 숫자 자막
    numeric = [
        s.index for s in subtitles
        if s.content.strip() and _NUMERIC_ONLY_RE.match(s.content.strip())
        and not _HANGUL_RE.search(s.content)
    ]
    if numeric:
        issues.append(QualityIssue(
            "numeric_only", len(numeric), "warning",
            "숫자만 있는 독립 자막입니다 (STT 조각)",
            numeric,
        ))

    # 4) 빈 자막
    empty = [s.index for s in subtitles if not s.content.strip()]
    if empty:
        issues.append(QualityIssue("empty_line", len(empty), "critical",
                                   "내용 없는 자막", empty))

    # 5) 인접 자막 시간 겹침
    overlaps = [
        b.index for a, b in zip(subtitles, subtitles[1:]) if b.start < a.end
    ]
    if overlaps:
        issues.append(QualityIssue(
            "time_overlap", len(overlaps), "warning",
            "이전 자막과 시간이 겹칩니다", overlaps,
        ))

    # 6) 지나치게 긴 자막.
    #    기준은 "1줄"이 아니라 "2줄"입니다. Netflix 계열 일본어 자막 지침은
    #    한 줄 40자 × 2줄 = 80자, 라틴 문자는 한 줄 42자 × 2줄 = 84자입니다.
    #    42자를 기준으로 삼으면 정상적인 연속 발화 자막이 전부 오탐됩니다
    #    (2,194줄 중 99줄이 걸렸지만 실제 초과분은 4줄이었습니다).
    long_lines: list[int] = []
    for sub in subtitles:
        text = sub.content.strip()
        if not text:
            continue
        limit = 80 if _KANA_CJK_RE.search(text) else 84
        if len(text) > limit:
            long_lines.append(sub.index)
    if long_lines:
        issues.append(QualityIssue(
            "too_long", len(long_lines), "warning",
            "2줄 자막 한도(일본어 80자/영어 84자)를 넘는 자막입니다",
            long_lines,
        ))

    # 7) 지나치게 짧은 자막
    fleeting = [
        s.index for s in subtitles
        if 0 < (s.end - s.start).total_seconds() < 0.35
    ]
    if fleeting:
        issues.append(QualityIssue(
            "too_short", len(fleeting), "warning",
            "0.35초 미만이라 읽을 수 없습니다", fleeting,
        ))

    report = QualityReport(
        path=str(path),
        total=len(subtitles),
        duration_minutes=duration,
        subtitles_per_minute=len(subtitles) / duration if duration else 0.0,
        coverage_ratio=coverage / duration if duration else 0.0,
        issues=issues,
    )
    if report.subtitles_per_minute < 8.0 and duration >= 5.0:
        report.issues.append(QualityIssue(
            "low_density", 1, "critical",
            f"분당 자막이 {report.subtitles_per_minute:.1f}개로 부족합니다 (인식 누락)",
        ))
    return report


MIN_CUE_SECONDS = 0.25


def normalize_timeline(subtitles: list[srt.Subtitle]) -> tuple[list[srt.Subtitle], int]:
    """인접 자막의 시간 겹침을 없앱니다. **개수는 절대 바뀌지 않습니다.**

    STT 공백 복구가 cue 를 끼워 넣으면 이전 자막과 시간이 겹칠 수 있습니다.
    번역본은 이 타임라인을 그대로 물려받으므로, 원본이 겹친 채로 내려가면
    JA 만 정상화되고 KO 는 그대로 남아 최종 게이트가 "타임라인 불일치" 로
    실패합니다(실제로 2시간 회차가 그렇게 실패했습니다). 그래서 원본을
    먼저 정규화합니다.
    """
    if not subtitles:
        return [], 0
    kept = [
        srt.Subtitle(index=sub.index, start=sub.start, end=sub.end,
                     content=sub.content,
                     proprietary=getattr(sub, "proprietary", ""))
        for sub in subtitles
    ]
    fixed = 0
    min_delta = timedelta(seconds=MIN_CUE_SECONDS)
    # 이미 역전된 자막( end <= start )은 SRT 스펙 위반이라 플레이어가
    # 이상하게 표시합니다. 겹침 정리와 무관하게 먼저 유효한 구간으로
    # 고칩니다. 개수는 그대로 둡니다.
    for sub in kept:
        if sub.end <= sub.start:
            sub.end = sub.start + min_delta
            fixed += 1
    # 순서는 바꾸지 않습니다. 번역본이 같은 위치의 타임라인을 물려받기 때문입니다.
    # 앞에서부터 한 쌍씩 경계 하나를 정합니다. 앞 자막의 끝과 뒤 자막의 시작을
    # 같은 경계로 두므로 겹침과 시작 역전이 함께 사라집니다.
    for previous, current in zip(kept, kept[1:]):
        if current.start >= previous.end:
            continue
        if current.end <= previous.end:
            # 포함 겹침: 뒤 자막은 원래 시간을 지키고 앞 자막을 거기서 끊습니다.
            # 뒤 자막이 앞 자막 시작 직후에 오면 둘이 시간을 나눠 씁니다.
            boundary = max(current.start, previous.start + (current.end - previous.start) / 2)
        else:
            # 일부 겹침: 겹친 구간의 중간에서 나눕니다.
            boundary = previous.end - (previous.end - max(previous.start, current.start)) / 2
        low = previous.start + min_delta
        high = current.end - min_delta
        if low <= high:
            # 양쪽 모두 최소 길이를 지킵니다.
            boundary = min(max(boundary, low), high)
        else:
            # 역순이거나 너무 짧아 경계를 둘 곳이 없습니다. 두 자막이 덮던
            # 구간을 반씩 나눠, 어느 쪽도 0.25초짜리로 밀려나지 않게 합니다.
            span_end = max(previous.end, current.end)
            boundary = previous.start + max(min_delta, (span_end - previous.start) / 2)
            current.end = max(span_end, boundary + min_delta)
        previous.end = boundary
        current.start = boundary
        fixed += 1
    # 마지막 안전 패스: 경계 계산이 앞 자막을 역전시킬 수 있고, 원본부터
    # 역전되어 있던 자막도 남을 수 있습니다. end <= start 인 자막은 플레이어가
    # 이상하게 표시하므로, 어떤 경로로든 남지 않게 여기서 확정합니다.
    for sub in kept:
        if sub.end <= sub.start:
            sub.end = sub.start + min_delta
            fixed += 1
    return kept, fixed


def adopt_reference_timeline(
    subtitles: list[srt.Subtitle], reference: list[srt.Subtitle],
) -> tuple[list[srt.Subtitle], int]:
    """번역본 타임라인을 원본(KO)에 맞춥니다. 개수가 같을 때만 적용합니다.

    내용이 인덱스별로 1:1 대응하는 상태에서, 어느 한쪽만 임의로 시간을
    조정한 경우(겹침 해소 등)에 원본 타임라인을 그대로 쓰는 것이 맞습니다.
    더빙 자막은 원본과 같은 타이밍이어야 하기 때문입니다.
    """
    if len(subtitles) != len(reference) or not subtitles:
        return subtitles, 0
    fixed = 0
    kept = []
    for sub, ref in zip(subtitles, reference):
        if sub.index != ref.index or sub.start != ref.start or sub.end != ref.end:
            fixed += 1
        kept.append(srt.Subtitle(
            index=ref.index, start=ref.start, end=ref.end, content=sub.content,
            proprietary=getattr(sub, "proprietary", ""),
        ))
    return kept, fixed


def repair_subtitles(path: Path, *, target_lang: str = "ja") -> dict[str, int]:
    """안전하게 고칠 수 있는 결함을 고치고, 고친 내용을 파일에 반영합니다.

    **개수를 절대 바꾸지 않습니다.** KO 원본과 JA 번역본의 자막 개수가
    같아야 타임라인이 맞는다는 것이 최종 게이트의 핵심 조건이기 때문입니다.
    내용을 못 살릴 수 있는 줄도 버리지 않고 원문을 그대로 둡니다.
    """
    original_content = path.read_text(encoding="utf-8")
    subtitles = list(srt.parse(strip_srt_metadata(original_content)))
    if not subtitles:
        return {"bilingual_echo": 0, "content_restored": 0, "time_overlap": 0}

    fixed_bilingual = 0
    restored = 0
    fixed_overlap = 0
    kept: list[srt.Subtitle] = []

    for sub in subtitles:
        original = sub.content
        text = original

        # 이중 언어 → 번역문만
        if target_lang not in ("ko", "kor"):
            japanese = split_bilingual_echo(text)
            if japanese is not None and japanese != text:
                text = japanese
                fixed_bilingual += 1

        text = text.strip()
        # 내용이 남지 않으면(구분자만 남은 줄 등) 원문을 되돌립니다.
        # 줄을 버리면 KO/JA 개수가 어긋나 타임라인이 깨집니다.
        if not _HAS_CONTENT_RE.search(text):
            text = original.strip() or original
            restored += 1

        kept.append(srt.Subtitle(
            index=sub.index, start=sub.start, end=sub.end,
            content=text, proprietary=getattr(sub, "proprietary", ""),
        ))

    # 인접 겹침 해소: 공유 정규화 함수를 씁니다 (개수 보존).
    kept, fixed_overlap = normalize_timeline(kept)

    if not any((fixed_bilingual, restored, fixed_overlap)):
        return {"bilingual_echo": 0, "content_restored": 0, "time_overlap": 0}

    atomic_write_text(path, preserve_srt_metadata(original_content, srt.compose(kept, reindex=False)))
    result = {
        "bilingual_echo": fixed_bilingual,
        "content_restored": restored,
        "time_overlap": fixed_overlap,
    }
    logger.warning(
        "[%s] 자막 자체 복구: 이중언어 %d, 내용복원 %d, 겹침 %d (개수 변경 없음)",
        path.name, fixed_bilingual, restored, fixed_overlap,
    )
    return result
