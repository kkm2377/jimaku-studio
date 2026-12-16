from datetime import timedelta
import json
from types import SimpleNamespace

import srt
import pytest

from app.routers.subtitles import _session_priority
from app.services.stt.reference_cc_hybrid import (
    apply_reference_cc_hybrid_to_files,
    compute_anchor_matches,
    estimate_piecewise_offset,
    merge_cc_and_recorded_subtitles,
)


def _cue(index: int, start_s: float, end_s: float, content: str) -> srt.Subtitle:
    return srt.Subtitle(
        index=index,
        start=timedelta(seconds=start_s),
        end=timedelta(seconds=end_s),
        content=content,
    )


def _matching_anchors():
    return [
        _cue(i, i * 10, i * 10 + 2, f"지금부터 고유한 앵커 대사 {i}번을 시작합니다")
        for i in range(1, 6)
    ]


def test_recorded_primary_keeps_short_and_overlapping_dialogue():
    cc = _matching_anchors()
    recorded = sorted(cc + [
        _cue(6, 10.4, 11.4, "맞아요"),
        _cue(7, 20.4, 21.4, "다른 화자가 덧붙인 중요한 대사입니다"),
        _cue(8, 25, 27, "아"),
        _cue(9, 27.5, 29, "아"),
    ], key=lambda cue: cue.start)
    merged, _, result = merge_cc_and_recorded_subtitles(recorded, cc)
    assert result.applied
    text = "\n".join(cue.content for cue in merged)
    for cue in recorded:
        assert cue.content in text
    assert text.splitlines().count("아") == 2
    assert all(a.end <= b.start for a, b in zip(merged, merged[1:]))
    assert next(cue for cue in merged if "맞아요" in cue.content).end.total_seconds() >= 12


def test_recorded_primary_keeps_long_sentence_duration_despite_cc_overlap():
    anchors = _matching_anchors()
    sentence = "미국에서 계속 오래 살다 보니까 이런 상황이 익숙하지 않은 거예요"
    recorded = anchors + [_cue(6, 60, 64, sentence)]
    cc = anchors + [_cue(6, 61, 63, "미국에서 오래 살아서")]
    merged, _, _ = merge_cc_and_recorded_subtitles(recorded, cc)
    cue = next(cue for cue in merged if sentence in cue.content)
    assert cue.start.total_seconds() <= 60
    assert cue.end.total_seconds() >= 64


def test_recorded_primary_adds_cc_only_dialogue_with_parallel_japanese():
    recorded = _matching_anchors()
    cc = recorded + [_cue(6, 60, 62, "녹음 인식이 놓친 추가 대사입니다")]
    recorded_ja = [_cue(c.index, c.start.total_seconds(), c.end.total_seconds(), f"録音{c.index}") for c in recorded]
    cc_ja = recorded_ja + [_cue(6, 60, 62, "認識が見落とした追加の発言です")]
    ko, ja, result = merge_cc_and_recorded_subtitles(recorded, cc, recorded_ja, cc_ja)
    assert result.applied
    assert ja is not None and len(ko) == len(ja)
    assert any("녹음 인식이 놓친" in c.content for c in ko)
    assert any("認識が見落とした" in c.content for c in ja)
    assert all((a.index, a.start, a.end) == (b.index, b.start, b.end) for a, b in zip(ko, ja))


def test_recorded_primary_supplements_only_missing_cc_speaker():
    anchors = _matching_anchors()
    recorded = anchors + [_cue(6, 60, 64, "첫 번째 사람이 자세히 설명했습니다")]
    cc = anchors + [_cue(6, 61, 63, "첫 번째 사람이 자세히 설명했습니다\n- 저도 그렇게 생각해요")]
    merged, _, _ = merge_cc_and_recorded_subtitles(recorded, cc)
    text = "\n".join(cue.content for cue in merged)
    assert text.count("첫 번째 사람이 자세히 설명했습니다") == 1
    assert "저도 그렇게 생각해요" in text


def test_cc_paraphrase_does_not_duplicate_recorded_speech_or_bridge_cues():
    anchors = _matching_anchors()
    recorded = anchors + [
        _cue(6, 60, 63, "이미 그 사람한테 마음이 있다고 이야기했어요"),
        _cue(7, 63, 66, "하지만 지금은 잘 모르겠고 조금 더 생각할래요"),
    ]
    cc = anchors + [_cue(6, 61, 65, "호감이 있었지만 지금은 고민 중이래요")]
    merged, _, result = merge_cc_and_recorded_subtitles(recorded, cc)
    assert len(merged) == len(recorded)
    assert result.added_cc_cues == 0
    assert all("호감이 있었지만" not in cue.content for cue in merged)
    assert [cue.content for cue in merged[-2:]] == [cue.content for cue in recorded[-2:]]


def test_hybrid_preserves_source_snapshot_and_recorded_provenance(tmp_path, monkeypatch):
    from app.services.stt import reference_cc_hybrid

    settings = SimpleNamespace(data_dir=tmp_path, stt_diagnostics_dir=tmp_path / "stt_diagnostics")
    monkeypatch.setattr(reference_cc_hybrid, "settings", settings)
    ko_path = tmp_path / "subtitles/ko/session.srt"
    cc_path = tmp_path / "subtitles/cc/session_ko.srt"
    ko_path.parent.mkdir(parents=True)
    cc_path.parent.mkdir(parents=True)
    recorded = _matching_anchors() + [_cue(6, 60, 64, "추가 녹음 대사는 온전히 보존합니다")]
    original = srt.compose(recorded)
    ko_path.write_text(original, encoding="utf-8")
    cc_path.write_text(srt.compose(_matching_anchors()), encoding="utf-8")
    result = apply_reference_cc_hybrid_to_files("session", "", ko_path)
    evidence_dir = settings.stt_diagnostics_dir / "session_cc_hybrid"
    assert result.applied
    assert (evidence_dir / "recorded.ko.srt").read_text(encoding="utf-8") == original
    report = json.loads((evidence_dir / "report.json").read_text(encoding="utf-8"))
    assert report["policy"] == "recorded_primary_v2"
    indices = [idx for cue in report["provenance"] for idx in cue["recorded_indices"]]
    assert sorted(indices) == [cue.index for cue in recorded]


@pytest.mark.parametrize("with_reference_cc", [True, False])
def test_new_recording_merges_korean_before_translation(tmp_path, monkeypatch, with_reference_cc):
    """회차와 무관하게 새 녹음의 추가 대사와 CC 보충분을 함께 번역합니다."""
    import asyncio

    from app.routers import recording
    from app.services import pipeline
    from app.services.stt import reference_cc_hybrid

    session_id = "new_recording"
    local_settings = SimpleNamespace(
        cloud_only=False,
        data_dir=tmp_path,
        stt_diagnostics_dir=tmp_path / "stt_diagnostics",
        demucs_enabled=False,
        gdrive_enabled=False,
    )
    monkeypatch.setattr(pipeline, "settings", local_settings)
    monkeypatch.setattr(reference_cc_hybrid, "settings", local_settings)
    sessions = {session_id: {"url": "", "status": "waiting_stt"}}
    monkeypatch.setattr(recording, "get_sessions", lambda: sessions)
    monkeypatch.setattr(recording, "_save_sessions", lambda: None)
    monkeypatch.setattr(pipeline, "_get_session_pipeline_config", lambda _: {})
    monkeypatch.setattr(pipeline, "is_review_pipeline_enabled", lambda _: True)
    monkeypatch.setattr(pipeline, "cleanup_ml_memory", lambda: None)
    monkeypatch.setattr(pipeline, "_should_retry_stt_quality", lambda _: False)
    monkeypatch.setattr(
        pipeline, "set_session_status",
        lambda sid, status, detail="": sessions[sid].update(status=status),
    )

    ko_path = tmp_path / f"subtitles/ko/{session_id}.srt"
    ja_path = tmp_path / f"subtitles/ja/{session_id}.srt"
    cc_path = tmp_path / f"subtitles/cc/{session_id}_ko.srt"
    ko_path.parent.mkdir(parents=True)
    ja_path.parent.mkdir(parents=True)
    cc_path.parent.mkdir(parents=True)
    if with_reference_cc:
        cc_path.write_text(srt.compose(
            _matching_anchors() + [_cue(6, 70, 72, "녹음에서 놓친 추가 발언입니다")]
        ), encoding="utf-8")
    events = []

    async def transcribe(*args, **kwargs):
        events.append("stt")
        ko_path.write_text(srt.compose(
            _matching_anchors() + [_cue(6, 60, 62, "네")]
        ), encoding="utf-8")
        return ko_path

    async def correct(sid, path):
        events.append("ko_correction")
        cues = list(srt.parse(path.read_text(encoding="utf-8")))
        cues[-1].content = "네, 감사합니다"
        path.write_text(srt.compose(cues), encoding="utf-8")
        return path

    async def translate(sid, path, **kwargs):
        events.append("translation")
        cues = list(srt.parse(path.read_text(encoding="utf-8")))
        assert any(c.content == "네, 감사합니다" for c in cues)
        if with_reference_cc:
            assert any(c.content == "녹음에서 놓친 추가 발언입니다" for c in cues)
            assert sessions[sid]["cc_hybrid_merged"]["policy"] == "recorded_primary_v2"
        else:
            assert "cc_hybrid_merged" not in sessions[sid]
        for cue in cues:
            cue.content = f"日本語の台詞 {cue.index}"
        ja_path.write_text(srt.compose(cues), encoding="utf-8")
        return ja_path

    async def review(sid, source, target):
        events.append("ja_review")
        return target

    monkeypatch.setattr(pipeline, "run_stt_pipeline", transcribe)
    monkeypatch.setattr(pipeline, "run_ko_correction_pipeline", correct)
    monkeypatch.setattr(pipeline, "run_translation_pipeline", translate)
    monkeypatch.setattr(pipeline, "run_review_pipeline", review)
    asyncio.run(pipeline._run_full_pipeline_impl(session_id, tmp_path / f"{session_id}.wav"))

    assert events == ["stt", "ko_correction", "translation", "ja_review"]
    assert sessions[session_id]["status"] == "done"
    ko = list(srt.parse(ko_path.read_text(encoding="utf-8")))
    ja = list(srt.parse(ja_path.read_text(encoding="utf-8")))
    assert len(ko) == len(ja) == (7 if with_reference_cc else 6)
    assert [(c.index, c.start, c.end) for c in ko] == [(c.index, c.start, c.end) for c in ja]


def test_piecewise_offset_tracks_step_change_after_ad_break():
    cc_ko = [
        _cue(1, 10.0, 12.0, "오늘 첫인상 선택을 시작하겠습니다"),
        _cue(2, 20.0, 22.0, "영숙님 마음이 어디로 향할지 궁금합니다"),
        _cue(3, 30.0, 32.0, "광수님이 인터뷰를 하러 걸어갑니다"),
        _cue(4, 40.0, 42.0, "정숙님도 표정이 아주 밝아 보입니다"),
        _cue(5, 100.0, 102.0, "데이트를 나간다 그러면 누구랑 가고 싶나요"),
        _cue(6, 110.0, 112.0, "영자 아니면 정숙이었는데 마음이 바뀌었어요"),
        _cue(7, 120.0, 122.0, "옥순님이 갑자기 눈물을 흘리기 시작합니다"),
        _cue(8, 130.0, 132.0, "스튜디오에서도 모두가 깜짝 놀란 순간입니다"),
    ]
    # 전반부는 -5.0초 오프셋, 광고 이후(100초~)는 +8.0초 오프셋이 발생한 녹음 자막
    rec_ko = [
        _cue(1, 5.0, 7.0, "오늘 첫인상 선택을 시작하겠습니다"),
        _cue(2, 15.0, 17.0, "영숙님 마음이 어디로 향할지 궁금합니다"),
        _cue(3, 25.0, 27.0, "광수님이 인터뷰를 하러 걸어갑니다"),
        _cue(4, 35.0, 37.0, "정숙님도 표정이 아주 밝아 보입니다"),
        _cue(5, 108.0, 110.0, "데이트를 나간다 그러면 누구랑 가고 싶나요"),
        _cue(6, 118.0, 120.0, "영자 아니면 정숙이었는데 마음이 바뀌었어요"),
        _cue(7, 128.0, 130.0, "옥순님이 갑자기 눈물을 흘리기 시작합니다"),
        _cue(8, 138.0, 140.0, "스튜디오에서도 모두가 깜짝 놀란 순간입니다"),
    ]

    anchors = compute_anchor_matches(rec_ko, cc_ko)
    assert len(anchors) == 8
    assert abs(estimate_piecewise_offset(20.0, anchors) - (-5.0)) < 0.2
    assert abs(estimate_piecewise_offset(125.0, anchors) - 8.0) < 0.2


def test_merge_cc_and_recorded_subtitles_keeps_cc_and_inserts_extra_dialogue():
    cc_ko = [
        _cue(1, 10.0, 12.0, "오늘 첫인상 선택을 시작하겠습니다"),
        _cue(2, 14.0, 15.5, "[흥미로운 음악]"),
        _cue(3, 20.0, 22.0, "영숙님 마음이 어디로 향할지 궁금합니다"),
        _cue(4, 30.0, 32.0, "광수님이 인터뷰를 하러 걸어갑니다"),
        _cue(5, 40.0, 42.0, "정숙님도 표정이 아주 밝아 보입니다"),
        _cue(6, 50.0, 52.0, "영철님 인터뷰하고 오셨어요 지금"),
    ]
    cc_ja = [
        _cue(1, 10.0, 12.0, "今日の第一印象選択を始めます"),
        _cue(2, 14.0, 15.5, "[興味深い音楽]"),
        _cue(3, 20.0, 22.0, "ヨンスクさんの気持ちがどこへ向かうのか気になります"),
        _cue(4, 30.0, 32.0, "グァンスさんがインタビューに行きます"),
        _cue(5, 40.0, 42.0, "ジョンスクさんも表情がとても明るく見えます"),
        _cue(6, 50.0, 52.0, "ヨンチョルさんインタビューしてきましたか"),
    ]

    # 녹음 자막은 +1.0초 밀려 있고, 16초(정렬 후 15초)에 스튜디오 추가 리액션 대사가 있음
    rec_ko = [
        _cue(1, 11.0, 13.0, "오늘 첫인상 선택을 시작하겠습니다"),
        _cue(2, 16.0, 18.0, "와 진짜 대박이다 어떻게 저래"),
        _cue(3, 21.0, 23.0, "영숙님 마음이 어디로 향할지 궁금합니다"),
        _cue(4, 31.0, 33.0, "광수님이 인터뷰를 하러 걸어갑니다"),
        _cue(5, 41.0, 43.0, "정숙님도 표정이 아주 밝아 보입니다"),
        _cue(6, 51.0, 53.0, "영철님 인터뷰하고 오셨어요 지금"),
    ]
    rec_ja = [
        _cue(1, 11.0, 13.0, "今日の第一印象選択を始めます"),
        _cue(2, 16.0, 18.0, "うわ、本当にすごいな、どうしてああなるの"),
        _cue(3, 21.0, 23.0, "ヨンスクさんの気持ちがどこへ向かうのか気になります"),
        _cue(4, 31.0, 33.0, "グァンスさんがインタビューに行きます"),
        _cue(5, 41.0, 43.0, "ジョンスクさんも表情がとても明るく見えます"),
        _cue(6, 51.0, 53.0, "ヨンチョルさんインタビューしてきましたか"),
    ]

    merged_ko, merged_ja, result = merge_cc_and_recorded_subtitles(
        recorded_ko=rec_ko,
        cc_ko=cc_ko,
        recorded_ja=rec_ja,
        cc_ja=cc_ja,
    )

    assert result.applied is True
    assert result.added_recorded_cues == 1
    assert merged_ja is not None
    assert len(merged_ko) == len(merged_ja) == 6
    assert any("와 진짜 대박이다" in cue.content for cue in merged_ko)
    assert not any("[흥미로운 음악]" in cue.content for cue in merged_ko)


def test_merge_cc_preserves_recorded_dialogue_omitted_by_cc():
    # 넷플릭스 등에서 화면 자막이 표시되어 CC 가이드에서는 중간 대사가 생략된 경우:
    # CC: "저는 이제 마음속으론" (10.0~11.5) ... [화면 자막으로 공백] ... "라고 생각을 했습니다" (16.0~17.2)
    # 녹음 자막(Rec): 화면 자막 대사를 포함해 온전한 전체 문장을 발화함
    cc_ko = [
        _cue(1, 0.0, 2.0, "진정성이 있고 진심으로 느껴졌어요"),
        _cue(2, 10.0, 11.5, "저는 이제 마음속으론"),
        _cue(3, 16.0, 17.2, "라고 생각을 했습니다"),
        _cue(4, 18.0, 20.0, "굉장히 처세를 잘한다 밸런스가 좋다"),
        _cue(5, 30.0, 32.0, "상대방 기분을 잘 맞추고 잘 살펴요"),
        _cue(6, 40.0, 42.0, "저런 배분이 쉽지가 않거든요"),
    ]
    # 녹음 자막: CC에서 생략되었던 "솔로 나라에서 두 분 중에서 선택해야겠다"가 온전히 들어있음
    rec_ko = [
        _cue(1, 0.0, 2.0, "진정성이 있고 진심으로 느껴졌어요"),
        _cue(2, 10.0, 14.5, "저는 이제 마음속으론 아 나는 이제 이 솔로 나라에서 이 두 분 중에 한 명을"),
        _cue(3, 14.5, 17.2, "선택해야겠다 라고 생각을 했습니다"),
        _cue(4, 18.0, 20.0, "굉장히 처세를 잘한다 밸런스가 좋다"),
        _cue(5, 30.0, 32.0, "상대방 기분을 잘 맞추고 잘 살펴요"),
        _cue(6, 40.0, 42.0, "저런 배분이 쉽지가 않거든요"),
    ]

    merged_ko, _, result = merge_cc_and_recorded_subtitles(
        recorded_ko=rec_ko,
        cc_ko=cc_ko,
    )

    assert result.applied is True
    merged_contents = " ".join(cue.content for cue in merged_ko)
    # 부분 문자열 일치로 인해 온전한 대사가 버려지지 않고 반드시 포함되어야 함
    assert "솔로 나라에서 이 두 분 중에 한 명을" in merged_contents
    assert "선택해야겠다" in merged_contents
    assert "저는 이제 마음속으론" in merged_contents
    assert "라고 생각을 했습니다" in merged_contents


def test_session_priority_prefers_recorded_over_live_cache():
    recorded_priority = _session_priority(
        {"status": "done", "updated_at": "2026-10-17T08:00:00Z"},
        artifact_mtime=100.0,
        title_affinity=100.0,
        session_id="20261017_071507_aee426",
    )
    live_cache_priority = _session_priority(
        {"status": "done", "updated_at": "2026-10-17T09:00:00Z", "source_kind": "netflix_subtitles"},
        artifact_mtime=999.0,
        title_affinity=500.0,
        session_id="live_netflix_81662817_ko_ja",
    )
    assert recorded_priority > live_cache_priority


def test_session_priority_never_picks_wrong_episode_recorded_over_matching_live():
    wrong_episode_recorded = _session_priority(
        {"status": "done", "updated_at": "2026-10-17T09:00:00Z"},
        artifact_mtime=999.0,
        title_affinity=-5000.0,
        session_id="20261017_071507_ep1",
    )
    matching_episode_live = _session_priority(
        {"status": "done", "updated_at": "2026-10-17T08:00:00Z", "source_kind": "prime_subtitles"},
        artifact_mtime=100.0,
        title_affinity=5000.0,
        session_id="live_prime_B01_ja_ko",
    )
    assert matching_episode_live > wrong_episode_recorded


def test_merge_cc_preserves_all_dialogue_when_absorbed_candidate_overlaps():
    # 녹음 중심 병합에서는 같은 시간대의 발화를 함께 표시해 양쪽 내용을 보존한다.
    cc_ko = [
        _cue(1, 0.0, 2.0, "앵커 대사 첫 번째 문장입니다"),
        _cue(2, 11.2, 12.0, "앞쪽 고정 자막"),
        _cue(3, 12.02, 12.20, "짧은대사"),
        _cue(4, 12.22, 13.0, "뒤쪽 고정 자막"),
        _cue(5, 20.0, 22.0, "앵커 대사 두 번째 문장입니다"),
        _cue(6, 30.0, 32.0, "앵커 대사 세 번째 문장입니다"),
        _cue(7, 40.0, 42.0, "앵커 대사 네 번째 문장입니다"),
        _cue(8, 50.0, 52.0, "앵커 대사 다섯 번째 문장입니다"),
    ]
    rec_ko = [
        _cue(1, 0.0, 2.0, "앵커 대사 첫 번째 문장입니다"),
        # 11.9~12.35 구간이 앞뒤 0.8초 고정 자막(축소 불가)에 막혀 가용 폭이 0.22초(< 0.45초)뿐인 상황
        _cue(2, 11.9, 12.35, "짧은대사 그리고 추가된 긴 설명입니다"),
        _cue(3, 20.0, 22.0, "앵커 대사 두 번째 문장입니다"),
        _cue(4, 30.0, 32.0, "앵커 대사 세 번째 문장입니다"),
        _cue(5, 40.0, 42.0, "앵커 대사 네 번째 문장입니다"),
        _cue(6, 50.0, 52.0, "앵커 대사 다섯 번째 문장입니다"),
    ]
    merged_ko, _, result = merge_cc_and_recorded_subtitles(recorded_ko=rec_ko, cc_ko=cc_ko)
    assert result.applied is True
    text = "\n".join(cue.content for cue in merged_ko)
    assert "짧은대사 그리고 추가된 긴 설명입니다" in text
    assert "앞쪽 고정 자막" in text
    assert "뒤쪽 고정 자막" in text


def test_reading_time_stretch_does_not_turn_real_repeats_into_stt_artifacts():
    from app.services.stt.postprocess import collapse_stt_repeat_artifacts

    cc = _matching_anchors()
    recorded = sorted(cc + [
        _cue(6, 35.0, 35.3, "네"),
        _cue(7, 35.8, 36.1, "네"),
    ], key=lambda cue: cue.start)
    merged, _, result = merge_cc_and_recorded_subtitles(recorded, cc)
    assert result.applied
    # 번역 전에 반복 산물 정리가 돌기 때문에, 병합이 만든 간격 때문에 실제 반복이 지워지면 안 됩니다.
    kept, dropped = collapse_stt_repeat_artifacts(merged)
    assert dropped == []
    assert [cue.content for cue in kept].count("네") == 2
