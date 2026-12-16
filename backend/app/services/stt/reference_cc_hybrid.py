"""넷플릭스·티빙 한국어 가이드 자막(CC) 기반 구간별 싱크 보정 및 하이브리드 병합."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path

import srt

from ...config import settings
from ...utils.srt_metadata import strip_srt_metadata
from ...utils.files import atomic_write_text
from .postprocess import REPEAT_ARTIFACT_MAX_GAP_SECONDS

logger = logging.getLogger(__name__)

_NETFLIX_WATCH_RE = re.compile(r"netflix\.com/watch/(\d{1,20})", re.IGNORECASE)
_TVING_PLAYER_RE = re.compile(r"tving\.com/player/([A-Za-z0-9_-]{1,40})", re.IGNORECASE)
_BRACKET_TAG_RE = re.compile(r"(\[[^\]]*\]|\([^)]*\))")
_SPEAKER_DASH_RE = re.compile(r"(?:^|\s)-\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9]+")

MIN_ANCHOR_TEXT_CHARS = 6
MIN_ANCHOR_SIMILARITY = 0.72
MAX_ANCHOR_TIME_DIFF_SECONDS = 35.0
STEP_CHANGE_THRESHOLD_SECONDS = 0.65
MIN_INSERTED_CUE_DURATION_SECONDS = 0.45


_STRETCH_GAP_BEFORE_NEXT_SECONDS = REPEAT_ARTIFACT_MAX_GAP_SECONDS + 0.05


@dataclass(frozen=True)
class AnchorMatch:
    rec_time: float
    cc_time: float
    offset_seconds: float
    similarity: float


@dataclass(frozen=True)
class HybridMergeResult:
    applied: bool
    cc_cue_count: int
    recorded_cue_count: int
    added_recorded_cues: int
    final_cue_count: int
    anchor_count: int
    median_initial_offset_seconds: float
    median_final_offset_seconds: float
    reference_session_id: str = ""
    retained_recorded_cues: int = 0
    added_cc_cues: int = 0
    provenance: list[dict] = field(default_factory=list)


def normalize_for_matching(text: str) -> str:
    """괄호 지시문, 화자 기호, 문장부호를 제거해 대사 일치도를 비교하기 쉽게 만든다."""
    cleaned = _BRACKET_TAG_RE.sub(" ", text or "")
    cleaned = _SPEAKER_DASH_RE.sub(" ", cleaned)
    cleaned = _PUNCT_RE.sub("", cleaned)
    return _WHITESPACE_RE.sub("", cleaned).strip().lower()


def is_pure_sound_effect_cue(text: str) -> bool:
    """대사 없이 [음악], (웃음) 등 효과음/지시문만 있는 자막인지 판별한다."""
    stripped = _BRACKET_TAG_RE.sub("", text or "")
    stripped = _SPEAKER_DASH_RE.sub("", stripped)
    stripped = _PUNCT_RE.sub("", stripped).strip()
    return len(stripped) == 0


def extract_live_service_and_video_id(url: str) -> tuple[str, str] | None:
    """영상 URL에서 서비스명(netflix/tving)과 videoId를 추출한다."""
    if not url:
        return None
    nf_match = _NETFLIX_WATCH_RE.search(url)
    if nf_match:
        return ("netflix", nf_match.group(1))
    tv_match = _TVING_PLAYER_RE.search(url)
    if tv_match:
        return ("tving", tv_match.group(1))
    return None


def find_reference_cc_paths(session_id: str, url: str) -> tuple[Path | None, Path | None, str]:
    """세션 ID 또는 영상 URL에 대응하는 한국어 가이드 자막(KO) 및 번역 캐시(JA) 경로를 찾는다."""
    cc_dir = settings.data_dir / "subtitles" / "cc"
    explicit_ko = cc_dir / f"{session_id}_ko.srt"
    explicit_ja = cc_dir / f"{session_id}_ja.srt"
    if explicit_ko.exists() and explicit_ko.stat().st_size > 0:
        ja_path = explicit_ja if (explicit_ja.exists() and explicit_ja.stat().st_size > 0) else None
        return (explicit_ko, ja_path, f"cc_{session_id}")

    parsed = extract_live_service_and_video_id(url)
    if not parsed:
        return (None, None, "")
    service, video_id = parsed
    prefix = f"live_{service}_{video_id}_ko_"
    ko_candidates = sorted(
        settings.subtitles_ko_dir.glob(f"{prefix}*.srt"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for ko_candidate in ko_candidates:
        if ko_candidate.stat().st_size <= 0:
            continue
        ref_sid = ko_candidate.stem
        ja_candidate = settings.subtitles_ja_dir / f"{ref_sid}.srt"
        ja_path = ja_candidate if (ja_candidate.exists() and ja_candidate.stat().st_size > 0) else None
        return (ko_candidate, ja_path, ref_sid)

    return (None, None, "")


def compute_anchor_matches(
    recorded_subs: list[srt.Subtitle],
    cc_subs: list[srt.Subtitle],
) -> list[AnchorMatch]:
    """녹음 STT 자막과 가이드 자막(CC) 사이의 고신뢰 앵커 매칭 목록을 추출한다."""
    cc_prepared: list[tuple[float, str]] = []
    for cue in cc_subs:
        norm = normalize_for_matching(cue.content)
        if len(norm) >= MIN_ANCHOR_TEXT_CHARS:
            cc_prepared.append((cue.start.total_seconds(), norm))

    anchors: list[AnchorMatch] = []
    for rec_cue in recorded_subs:
        rec_norm = normalize_for_matching(rec_cue.content)
        if len(rec_norm) < MIN_ANCHOR_TEXT_CHARS:
            continue
        rec_start = rec_cue.start.total_seconds()
        best_ratio = 0.0
        best_cc_start = 0.0
        for cc_start, cc_norm in cc_prepared:
            if abs(cc_start - rec_start) > MAX_ANCHOR_TIME_DIFF_SECONDS:
                continue
            ratio = SequenceMatcher(None, rec_norm, cc_norm).ratio()
            if ratio >= MIN_ANCHOR_SIMILARITY and ratio > best_ratio:
                best_ratio = ratio
                best_cc_start = cc_start
        if best_ratio >= MIN_ANCHOR_SIMILARITY:
            anchors.append(
                AnchorMatch(
                    rec_time=rec_start,
                    cc_time=best_cc_start,
                    offset_seconds=rec_start - best_cc_start,
                    similarity=best_ratio,
                )
            )
    return anchors


def estimate_piecewise_offset(rec_time: float, anchors: list[AnchorMatch]) -> float:
    """광고 전후 구간별 계단식 오프셋 변화를 반영하여 특정 녹음 시각의 오프셋(rec - cc)을 추정한다."""
    if not anchors:
        return 0.0
    if len(anchors) == 1:
        return anchors[0].offset_seconds

    segments: list[list[AnchorMatch]] = [[anchors[0]]]
    for anchor in anchors[1:]:
        prev_seg = segments[-1]
        prev_offsets = sorted(a.offset_seconds for a in prev_seg[-7:])
        prev_median = prev_offsets[len(prev_offsets) // 2]
        if abs(anchor.offset_seconds - prev_median) > STEP_CHANGE_THRESHOLD_SECONDS:
            segments.append([anchor])
        else:
            prev_seg.append(anchor)

    stable_segments = [seg for seg in segments if len(seg) >= 3]
    target_segments = stable_segments if stable_segments else segments

    chosen_seg = target_segments[0]
    for seg in target_segments:
        seg_start = seg[0].rec_time
        seg_end = seg[-1].rec_time
        if seg_start <= rec_time <= seg_end:
            chosen_seg = seg
            break
        if rec_time > seg_end:
            chosen_seg = seg

    nearby = sorted(chosen_seg, key=lambda a: abs(a.rec_time - rec_time))[:11]
    offsets = sorted(a.offset_seconds for a in nearby)
    return offsets[len(offsets) // 2]


@dataclass
class _MergeCue:
    start: float
    end: float
    ko: str
    ja: str | None
    recorded_indices: list[int]
    cc_indices: list[int]


def _covered_by_dialogue(text: str, nearby: list[_MergeCue]) -> bool:
    """CC에 대응하는 발화가 녹음에 있는지 보수적으로 확인한다."""
    normalized = normalize_for_matching(text)
    combined = "".join(normalize_for_matching(cue.ko) for cue in nearby)
    if not normalized or not combined:
        return False
    if normalized in combined:
        return True
    if len(normalized) < MIN_ANCHOR_TEXT_CHARS:
        return False
    matched = sum(block.size for block in SequenceMatcher(None, normalized, combined).get_matching_blocks())
    return matched / len(normalized) >= 0.85


def merge_cc_and_recorded_subtitles(
    recorded_ko: list[srt.Subtitle],
    cc_ko: list[srt.Subtitle],
    recorded_ja: list[srt.Subtitle] | None = None,
    cc_ja: list[srt.Subtitle] | None = None,
) -> tuple[list[srt.Subtitle], list[srt.Subtitle] | None, HybridMergeResult]:
    """녹음 발화를 보존하고 CC로 시간을 정렬하며 인식 누락만 보충한다."""
    has_ja_pair = (
        recorded_ja is not None
        and cc_ja is not None
        and len(recorded_ja) == len(recorded_ko)
        and len(cc_ja) == len(cc_ko)
    )
    anchors = compute_anchor_matches(recorded_ko, cc_ko)
    if len(anchors) < 5:
        return recorded_ko, recorded_ja, HybridMergeResult(
            applied=False, cc_cue_count=len(cc_ko), recorded_cue_count=len(recorded_ko),
            added_recorded_cues=0, final_cue_count=len(recorded_ko), anchor_count=len(anchors),
            median_initial_offset_seconds=0.0, median_final_offset_seconds=0.0,
        )

    initial = sorted(a.offset_seconds for a in anchors[:15])
    final = sorted(a.offset_seconds for a in anchors[-15:])
    items: list[_MergeCue] = []
    used_cc: set[int] = set()
    additional_recorded = 0
    for idx, rec in enumerate(recorded_ko):
        # 짧은 추임새와 실제 반복도 주 전사 결과이므로 그대로 보존한다.
        start = max(0.0, rec.start.total_seconds() - estimate_piecewise_offset(rec.start.total_seconds(), anchors))
        end = start + max(MIN_INSERTED_CUE_DURATION_SECONDS, (rec.end - rec.start).total_seconds())
        ko_text = rec.content.strip()
        normalized = normalize_for_matching(ko_text)
        nearby = [
            (i, cc) for i, cc in enumerate(cc_ko)
            if cc.start.total_seconds() < end + 0.35 and cc.end.total_seconds() > start - 0.35
            and not is_pure_sound_effect_cue(cc.content)
        ]
        matching = [
            (i, cc) for i, cc in nearby
            if i not in used_cc and len(normalized) >= MIN_ANCHOR_TEXT_CHARS
            and normalize_for_matching(cc.content) == normalized
            and abs(cc.start.total_seconds() - start) <= 1.5
        ]
        cc_indices: list[int] = []
        if matching:
            i, reference = min(matching, key=lambda pair: abs(pair[1].start.total_seconds() - start))
            used_cc.add(i)
            cc_indices.append(reference.index)
            # 동일 발화의 CC 시간과 표기만 채택하고, 원래 발화 길이를 줄이지 않는다.
            start = reference.start.total_seconds()
            end = start + max(MIN_INSERTED_CUE_DURATION_SECONDS, (rec.end - rec.start).total_seconds())
            ko_text = reference.content.strip()
        elif not _covered_by_dialogue(ko_text, [
            _MergeCue(cc.start.total_seconds(), cc.end.total_seconds(), cc.content, None, [], [cc.index])
            for _, cc in nearby
        ]):
            additional_recorded += 1
        ja_text = recorded_ja[idx].content.strip() if has_ja_pair else None
        items.append(_MergeCue(start, end, ko_text, ja_text, [rec.index], cc_indices))

    recorded_items = list(items)
    added_cc = 0
    for idx, cc in enumerate(cc_ko):
        if not cc.content.strip() or is_pure_sound_effect_cue(cc.content):
            continue
        start = max(0.0, cc.start.total_seconds())
        end = max(start + MIN_INSERTED_CUE_DURATION_SECONDS, cc.end.total_seconds())
        nearby = [cue for cue in recorded_items if cue.start < end + 0.35 and cue.end > start - 0.35]
        spoken_lines = [line for line in cc.content.splitlines() if not is_pure_sound_effect_cue(line)]
        missing_lines = [line for line in spoken_lines if not _covered_by_dialogue(line, nearby)]
        if not missing_lines:
            continue
        if len(missing_lines) < len(spoken_lines) and nearby:
            # 같은 CC 항목의 다른 화자는 대응 녹음 항목에 보충한다.
            # CC 전체 시간으로 이웃 녹음 항목까지 연결하지 않는다.
            missing_turns = [line for line in missing_lines if re.match(r"\s*-\s+", line)]
            if not missing_turns:
                continue
            target = max(nearby, key=lambda cue: sum(
                _covered_by_dialogue(line, [cue]) for line in spoken_lines if line not in missing_lines))
            target.ko += "\n" + "\n".join(missing_turns)
            if has_ja_pair:
                target.ja += "\n" + cc_ja[idx].content.strip()
            target.cc_indices.append(cc.index)
            added_cc += 1
            continue
        if len(missing_lines) == len(spoken_lines):
            overlap = sum(max(0.0, min(end, cue.end) - max(start, cue.start)) for cue in nearby)
            # 주 전사가 있는 시간의 다른 표현을 추가 대사로 단정하지 않는다.
            if overlap >= (end - start) * 0.5:
                continue
        # KO 단독 병합에서는 CC 안에서도 누락된 발화만 보충한다.
        # 이미 번역된 쌍은 문장별 대응을 추측하지 않고 같은 항목 전체를 유지한다.
        cc_text = cc.content.strip() if has_ja_pair else "\n".join(missing_lines)
        items.append(_MergeCue(start, end, cc_text,
            cc_ja[idx].content.strip() if has_ja_pair else None, [], [cc.index]))
        added_cc += 1

    # 동시 발화는 같은 시간대에 함께 표시한다. 공간 확보를 위해 대사를 버리거나 잘라내지 않는다.
    groups: list[_MergeCue] = []
    for cue in sorted(items, key=lambda item: (item.start, not bool(item.recorded_indices), item.end)):
        if groups and cue.start < groups[-1].end:
            group = groups[-1]
            group.end = max(group.end, cue.end)
            group.ko += "\n" + cue.ko
            if has_ja_pair:
                group.ja += "\n" + cue.ja
            group.recorded_indices.extend(cue.recorded_indices)
            group.cc_indices.extend(cue.cc_indices)
        else:
            groups.append(cue)

    # 짧은 대사는 뒤의 실제 빈 시간만 사용해 읽을 시간을 확보한다.
    # 다음 대사에 딱 붙이면 번역 전 STT 반복 산물 정리(간격 0.15초 이하의 같은 문구)가
    # 실제 반복 발화("네" "네")를 지우므로 그 기준보다 넓은 간격을 남긴다.
    for idx, cue in enumerate(groups):
        desired = max(1.0, min(6.0, len(normalize_for_matching(cue.ko)) / 10.0))
        limit = (
            groups[idx + 1].start - _STRETCH_GAP_BEFORE_NEXT_SECONDS
            if idx + 1 < len(groups) else cue.end
        )
        cue.end = max(cue.end, min(cue.start + desired, limit))

    def subtitles(language: str) -> list[srt.Subtitle]:
        return [srt.Subtitle(index=i + 1, start=timedelta(seconds=round(cue.start, 3)),
            end=timedelta(seconds=round(cue.end, 3)), content=cue.ko if language == "ko" else cue.ja)
            for i, cue in enumerate(groups)]

    return subtitles("ko"), subtitles("ja") if has_ja_pair else None, HybridMergeResult(
        applied=True, cc_cue_count=len(cc_ko), recorded_cue_count=len(recorded_ko),
        added_recorded_cues=additional_recorded, final_cue_count=len(groups), anchor_count=len(anchors),
        median_initial_offset_seconds=round(initial[len(initial) // 2], 3),
        median_final_offset_seconds=round(final[len(final) // 2], 3),
        retained_recorded_cues=len(recorded_ko), added_cc_cues=added_cc,
        provenance=[{"index": i + 1, "recorded_indices": cue.recorded_indices,
            "cc_indices": cue.cc_indices} for i, cue in enumerate(groups)],
    )


def apply_reference_cc_hybrid_to_files(
    session_id: str,
    url: str,
    ko_srt_path: Path,
    ja_srt_path: Path | None = None,
) -> HybridMergeResult:
    """세션의 KO(및 선택적 JA) SRT 파일에 가이드 자막 기반 싱크 보정·병합을 적용한다."""
    ref_ko_path, ref_ja_path, ref_sid = find_reference_cc_paths(session_id, url)
    if not ref_ko_path or not ko_srt_path.exists():
        return HybridMergeResult(
            applied=False,
            cc_cue_count=0,
            recorded_cue_count=0,
            added_recorded_cues=0,
            final_cue_count=0,
            anchor_count=0,
            median_initial_offset_seconds=0.0,
            median_final_offset_seconds=0.0,
        )

    rec_ko_subs = list(srt.parse(strip_srt_metadata(ko_srt_path.read_text(encoding="utf-8"))))
    cc_ko_subs = list(srt.parse(strip_srt_metadata(ref_ko_path.read_text(encoding="utf-8"))))

    rec_ja_subs: list[srt.Subtitle] | None = None
    cc_ja_subs: list[srt.Subtitle] | None = None
    if ja_srt_path and ja_srt_path.exists() and ref_ja_path and ref_ja_path.exists():
        rec_ja_subs = list(srt.parse(strip_srt_metadata(ja_srt_path.read_text(encoding="utf-8"))))
        cc_ja_subs = list(srt.parse(strip_srt_metadata(ref_ja_path.read_text(encoding="utf-8"))))

    merged_ko, merged_ja, result = merge_cc_and_recorded_subtitles(
        recorded_ko=rec_ko_subs,
        cc_ko=cc_ko_subs,
        recorded_ja=rec_ja_subs,
        cc_ja=cc_ja_subs,
    )
    if not result.applied:
        return result

    # ja_srt_path 가 함께 주어졌는데 JA 병합본을 같은 개수로 만들지 못했다면
    # KO 단독 덮어쓰기를 중단해 KO/JA 자막 개수 불변식을 지킵니다.
    if ja_srt_path and (merged_ja is None or len(merged_ja) != len(merged_ko)):
        return HybridMergeResult(
            applied=False,
            cc_cue_count=result.cc_cue_count,
            recorded_cue_count=result.recorded_cue_count,
            added_recorded_cues=0,
            final_cue_count=len(rec_ko_subs),
            anchor_count=result.anchor_count,
            median_initial_offset_seconds=result.median_initial_offset_seconds,
            median_final_offset_seconds=result.median_final_offset_seconds,
            reference_session_id=ref_sid,
        )

    # 원본과 출처를 자막 게시 폴더 밖에 보존해 재처리와 누락 조사를 가능하게 한다.
    evidence_dir = settings.stt_diagnostics_dir / f"{session_id}_cc_hybrid"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("recorded.ko.srt", srt.compose(rec_ko_subs)),
        ("reference.ko.srt", srt.compose(cc_ko_subs)),
    ):
        path = evidence_dir / name
        if not path.exists():
            atomic_write_text(path, content)
    if rec_ja_subs is not None and not (evidence_dir / "recorded.ja.srt").exists():
        atomic_write_text(evidence_dir / "recorded.ja.srt", srt.compose(rec_ja_subs))
    result = replace(result, reference_session_id=ref_sid)
    atomic_write_text(evidence_dir / "report.json", json.dumps(
        {"policy": "recorded_primary_v2", **asdict(result)}, ensure_ascii=False, indent=2))
    atomic_write_text(ko_srt_path, srt.compose(merged_ko))
    if ja_srt_path and merged_ja is not None:
        atomic_write_text(ja_srt_path, srt.compose(merged_ja))
    return result
