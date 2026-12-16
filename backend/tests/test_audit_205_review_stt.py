"""2.0.5 독립 검토 후속: 공백 재인식 예산과 읽기 시간 초과 사용량."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import httpx
import srt

from app.config import settings
from app.services.pipeline_stages import rescue_stage
from app.services.stt import google_cloud_speech as gcs
from app.services.stt.google_cloud_speech import GoogleCloudSpeechEngine


def _sub(index: int, start: float, end: float, text: str) -> srt.Subtitle:
    return srt.Subtitle(index, timedelta(seconds=start), timedelta(seconds=end), text)


def _subs_with_many_gaps() -> tuple[list[srt.Subtitle], float]:
    items = [_sub(1, 0, 1, "시작"), _sub(2, 6, 7, "짧은 공백 뒤")]
    cursor = 7.0
    for index in range(20):
        cursor += 170.0
        items.append(_sub(3 + index, cursor, cursor + 1, f"대사 {index}"))
        cursor += 1
    return items, cursor


def _run_rescue(engine, *, cloud_only: bool) -> list[float]:
    items, cursor = _subs_with_many_gaps()
    durations: list[float] = []

    async def fake_extract(*, audio_path, output_path, start_seconds, duration_seconds):
        durations.append(duration_seconds)

    engine.transcribe_rescue = AsyncMock(return_value=[])
    engine.consume_filter_diagnostics = lambda: []
    # 로컬 VAD 경로에서는 모든 공백에 음성이 있다고 돌려준다.
    speech = [{"start": 0.0, "end": cursor + 10}]
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp)
        stack.enter_context(patch.object(
            type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
        ))
        for sub in ("diagnostics",):
            (root / sub).mkdir(parents=True, exist_ok=True)
        stack.enter_context(patch.object(settings, "cloud_only", cloud_only))
        stack.enter_context(patch.object(rescue_stage, "extract_audio_segment", side_effect=fake_extract))
        stack.enter_context(patch("app.services.stt.vad.get_speech_segments", return_value=speech))
        asyncio.run(rescue_stage.rescue_internal_gap_subtitles(
            session_id="s1",
            engine=engine,
            raw_audio_path=root / "s1.wav",
            primary_audio_path=root / "s1.wav",
            subtitles=items,
            context_hint="",
            language="ko",
            audio_duration=cursor + 10,
            session_cfg={"stt_gap_rescue_enabled": True},
        ))
    return durations


def test_cloud_only_가_아니어도_Cloud_Speech_엔진이면_재인식_예산이_걸린다():
    engine = GoogleCloudSpeechEngine("", project="demo")
    durations = _run_rescue(engine, cloud_only=False)

    assert durations
    assert sum(durations) <= rescue_stage.CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS


def test_로컬_엔진은_예산이_걸리지_않는다():
    durations = _run_rescue(MagicMock(), cloud_only=False)

    assert sum(durations) > rescue_stage.CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS


# ---- 읽기 시간 초과 사용량 ----

class _Creds:
    def before_request(self, request, method, url, headers):
        headers["authorization"] = "Bearer t"


def _run_recognize(handler, duration: float):
    engine = GoogleCloudSpeechEngine("fake.json", "proj")
    original = httpx.AsyncClient
    recorded: list[float] = []

    async def fake_duration(_p):
        return duration

    async def fake_extract(_s, out, _a, _b):
        Path(out).write_bytes(b"x")

    async def fake_sleep(_s):
        return None

    with (
        patch.object(engine, "_load_credentials", return_value=(_Creds(), "proj")),
        patch.object(gcs, "get_audio_duration", fake_duration),
        patch.object(gcs, "extract_audio_segment", fake_extract),
        patch.object(gcs.asyncio, "sleep", fake_sleep),
        patch.object(gcs.httpx, "AsyncClient",
                     lambda **kw: original(transport=httpx.MockTransport(handler), **kw)),
        patch("app.services.gcp_lifecycle.record_gcp_speech_usage", recorded.append),
    ):
        try:
            result = asyncio.run(engine._recognize(Path("a.wav"), "ko"))
        except Exception as exc:  # noqa: BLE001
            result = exc
    return result, recorded


def _ok():
    words = [{"word": "안녕", "startOffset": "0s", "endOffset": "0.5s"}]
    return httpx.Response(200, json={"results": [{
        "languageCode": "ko-kr",
        "alternatives": [{"transcript": "안녕", "words": words}],
    }]})


def test_읽기_시간_초과로_버린_시도도_사용량에_넣는다():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("느림")
        return _ok()

    result, recorded = _run_recognize(handler, 30.0)

    assert not isinstance(result, Exception)
    assert calls["n"] == 2
    assert sum(recorded) == 60.0  # 버린 시도 30초 + 성공한 시도 30초


def test_읽기_시간_초과가_계속되어_중단돼도_시도_횟수만큼_기록한다():
    def handler(request):
        raise httpx.ReadTimeout("느림")

    result, recorded = _run_recognize(handler, 30.0)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert sum(recorded) == 90.0  # 3회 시도


def test_연결_실패는_사용량에_넣지_않는다():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("끊김")
        return _ok()

    result, recorded = _run_recognize(handler, 30.0)

    assert not isinstance(result, Exception)
    assert sum(recorded) == 30.0
