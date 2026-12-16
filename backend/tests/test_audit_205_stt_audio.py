"""2.0.5 STT·오디오 감사 회귀 테스트."""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
import srt

from app.config import settings
from app.services import audio
from app.services.stt import google_cloud_speech as gcs
from app.services.stt.whisper_local import WhisperLocalEngine
from app.services.stt.whisper_mlx import WhisperMLXEngine


# ---------------------------------------------------------------- Cloud Speech

class _FakeCredentials:
    def before_request(self, request, method, url, headers):
        headers["authorization"] = "Bearer test"


def _word(text: str, start: float, end: float) -> dict:
    return {"word": text, "startOffset": f"{start}s", "endOffset": f"{end}s"}


def _ok_body(words: list[dict]) -> dict:
    transcript = " ".join(w["word"] for w in words)
    return {"results": [{
        "languageCode": "ko-kr",
        "alternatives": [{"transcript": transcript, "words": words}],
    }]}


def _run_recognize(tmp_path: Path, duration: float, handler, *, sleeps=None):
    """가짜 전송과 가짜 ffmpeg 로 _recognize 를 돌린다. (결과 또는 예외, 원장 호출 목록)."""
    engine = gcs.GoogleCloudSpeechEngine("fake.json", "proj")
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    recorded: list[float] = []

    async def fake_duration(_path):
        return duration

    async def fake_extract(_src, out, _start, _dur):
        Path(out).write_bytes(b"RIFFfake")
        return out

    async def fake_sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)

    def fake_client(**kwargs):
        return original_client(transport=transport, **kwargs)

    with (
        patch.object(engine, "_load_credentials", return_value=(_FakeCredentials(), "proj")),
        patch.object(gcs, "get_audio_duration", fake_duration),
        patch.object(gcs, "extract_audio_segment", fake_extract),
        patch.object(gcs.asyncio, "sleep", fake_sleep),
        patch.object(gcs.httpx, "AsyncClient", fake_client),
        patch("app.services.gcp_lifecycle.record_gcp_speech_usage", recorded.append),
    ):
        try:
            result = asyncio.run(engine._recognize(tmp_path / "a.wav", "ko"))
        except Exception as exc:  # noqa: BLE001
            result = exc
    return result, recorded


def test_부분_실패해도_성공한_구간의_사용량이_기록된다(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=_ok_body([_word("안녕", 0.0, 0.5)]))
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "message": "x"}})

    result, recorded = _run_recognize(tmp_path, 120.0, handler)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert sum(recorded) == pytest.approx(55.0)  # 성공한 첫 슬라이스만 기록한다


def test_첫_구간부터_오류_응답이면_기록_호출이_없다(tmp_path):
    def handler(request):
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "message": "x"}})

    result, recorded = _run_recognize(tmp_path, 120.0, handler)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert recorded == []


def test_성공_응답_뒤_파싱이_실패해도_그_구간은_기록된다(tmp_path):
    def handler(request):
        body = {"results": [{"alternatives": [{"transcript": "안녕", "words": []}]}]}
        return httpx.Response(200, json=body)

    result, recorded = _run_recognize(tmp_path, 30.0, handler)

    assert isinstance(result, ValueError)
    assert sum(recorded) == pytest.approx(30.0)


def test_네트워크_오류만_난_슬라이스는_기록하지_않는다(tmp_path):
    def handler(request):
        raise httpx.ConnectError("끊김")

    result, recorded = _run_recognize(tmp_path, 60.0, handler)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert sum(recorded) == 0


def test_원장_기록_실패는_경고를_남기고_결과를_유지한다(tmp_path, caplog):
    def handler(request):
        return httpx.Response(200, json=_ok_body([_word("안녕", 0.0, 0.5)]))

    def broken(_seconds):
        raise OSError("디스크 오류")

    engine = gcs.GoogleCloudSpeechEngine("fake.json", "proj")
    original_client = httpx.AsyncClient

    async def fake_duration(_p):
        return 30.0

    async def fake_extract(_s, out, _a, _b):
        Path(out).write_bytes(b"x")

    with (
        patch.object(engine, "_load_credentials", return_value=(_FakeCredentials(), "proj")),
        patch.object(gcs, "get_audio_duration", fake_duration),
        patch.object(gcs, "extract_audio_segment", fake_extract),
        patch.object(gcs.httpx, "AsyncClient",
                     lambda **kw: original_client(transport=httpx.MockTransport(handler), **kw)),
        patch("app.services.gcp_lifecycle.record_gcp_speech_usage", broken),
        caplog.at_level(logging.WARNING, logger=gcs.logger.name),
    ):
        result = asyncio.run(engine._recognize(tmp_path / "a.wav", "ko"))

    assert len(result.subtitles) == 1
    assert any("원장" in r.getMessage() for r in caplog.records)


def test_일시_오류는_재시도해_성공한다(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "busy"}})
        return httpx.Response(200, json=_ok_body([_word("안녕", 0.0, 0.5)]))

    sleeps: list[float] = []
    result, recorded = _run_recognize(tmp_path, 30.0, handler, sleeps=sleeps)

    assert not isinstance(result, Exception)
    assert calls["n"] == 2
    assert len(sleeps) == 1
    assert sum(recorded) == pytest.approx(30.0)  # 슬라이스는 한 번만 센다


def test_일시_오류가_계속되면_횟수를_제한하고_중단한다(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "q"}})

    result, _ = _run_recognize(tmp_path, 30.0, handler)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert calls["n"] == 3  # 처음 1회 + 재시도 2회


def test_권한_오류는_재시도하지_않는다(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "message": "x"}})

    result, _ = _run_recognize(tmp_path, 30.0, handler)

    assert isinstance(result, gcs.CloudSpeechStoppedError)
    assert calls["n"] == 1


def test_짧은_발화는_최소_길이까지만_늘어나고_다음_자막과_떨어진다():
    words = [
        {"text": "네", "start_offset": 10.0, "end_offset": 10.1},
        {"text": "다음", "start_offset": 12.0, "end_offset": 12.5},
    ]
    subs = gcs._words_to_subtitles(words, language="ko")

    assert len(subs) == 2
    assert subs[0].start == timedelta(seconds=10.0)
    assert subs[0].end == timedelta(seconds=11.0)
    assert (subs[1].start - subs[0].end).total_seconds() >= 0.2 - 1e-9


def test_짧은_자막은_다음_자막이_가까우면_간격_앞에서_멈춘다():
    subs = [
        srt.Subtitle(1, timedelta(seconds=10.0), timedelta(seconds=10.1), "네"),
        srt.Subtitle(2, timedelta(seconds=10.6), timedelta(seconds=12.0), "다음"),
    ]
    from app.services.stt.word_cues import _stretch_short_cues

    _stretch_short_cues(subs)

    assert subs[0].end == timedelta(seconds=10.4)


def test_길이가_최소값_이상인_자막은_끝_시간이_바뀌지_않는다():
    words = [
        {"text": "안녕하세요", "start_offset": 10.0, "end_offset": 11.5},
        {"text": "다음", "start_offset": 20.0, "end_offset": 20.3},
    ]
    subs = gcs._words_to_subtitles(words, language="ko")

    assert subs[0].end == timedelta(seconds=11.5)


# ---------------------------------------------------------------- 테스트 격리

def _fake_module(name: str, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def test_faster_whisper_철회된_모델_이름은_기본_모델로_바뀐다():
    fake = _fake_module("faster_whisper", WhisperModel=MagicMock())
    with (
        patch.dict(sys.modules, {"faster_whisper": fake}),
        patch.object(settings, "ai_model_downloads_enabled", False),
        patch.object(sys.modules["app.services.stt.whisper_local"], "logger") as log,
    ):
        WhisperLocalEngine("ko-turbo-4bit")._get_model()

    assert fake.WhisperModel.call_args.args[0] == "large-v3-turbo"
    assert log.warning.called


def test_faster_whisper_모델_누락은_CPU_재시도_없이_원인을_그대로_올린다():
    fake = _fake_module("faster_whisper", WhisperModel=MagicMock(side_effect=FileNotFoundError("캐시 없음")))
    with (
        patch.dict(sys.modules, {"faster_whisper": fake}),
        patch.object(settings, "ai_model_downloads_enabled", False),
    ):
        with pytest.raises(RuntimeError, match="로컬 캐시"):
            WhisperLocalEngine("large-v3-turbo")._get_model()

    assert fake.WhisperModel.call_count == 1


def test_일본어_프롬프트에_한글이_섞이지_않는다():
    import inspect
    import re

    for engine in (WhisperLocalEngine, WhisperMLXEngine):
        source = inspect.getsource(engine._transcribe_sync)
        line = next(l for l in source.splitlines() if '"ja":' in l)
        assert not re.search(r"[가-힣]", line), line


# ---------------------------------------------------------------- 오디오 원자적 쓰기

def _fake_ffmpeg(seen: list[Path], *, returncode: int = 0):
    async def fake(cmd, *, timeout_seconds, label):
        out = Path(cmd[-1])
        seen.append(out)
        out.write_bytes(b"R" * (2 * 1024 * 1024))
        return returncode, b"", b"fail" if returncode else b""
    return fake


def test_영상_오디오_추출은_임시_파일에_쓰고_성공하면_이름을_바꾼다(tmp_path):
    final = tmp_path / "out.wav"
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen)):
        asyncio.run(audio.extract_audio_from_video(tmp_path / "v.mp4", final))

    assert seen and seen[0] != final
    assert seen[0].suffix == ".wav"  # ffmpeg 는 확장자로 형식을 고른다
    assert final.exists()
    assert not seen[0].exists()


def test_영상_오디오_추출이_실패하면_임시_파일도_최종_파일도_남지_않는다(tmp_path):
    final = tmp_path / "out.wav"
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen, returncode=1)):
        with pytest.raises(RuntimeError):
            asyncio.run(audio.extract_audio_from_video(tmp_path / "v.mp4", final))

    assert not final.exists()
    assert not any(p.exists() for p in seen)


def test_녹음_병합은_임시_파일에_쓰고_성공하면_이름을_바꾼다(tmp_path):
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    (chunk_dir / "chunk_0.webm").write_bytes(b"abc")
    final = tmp_path / "complete.wav"
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen)):
        asyncio.run(audio.merge_webm_chunks(chunk_dir, final))

    assert seen and seen[0] != final
    assert seen[0].suffix == ".wav"
    assert final.exists()
    assert not seen[0].exists()


def test_녹음_병합이_실패하면_임시_파일도_최종_파일도_남지_않는다(tmp_path):
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    (chunk_dir / "chunk_0.webm").write_bytes(b"abc")
    final = tmp_path / "complete.wav"
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen, returncode=1)):
        with pytest.raises(RuntimeError):
            asyncio.run(audio.merge_webm_chunks(chunk_dir, final))

    assert not final.exists()
    assert not any(p.exists() for p in seen)


def test_녹음_병합이_실패해도_기존_최종_파일은_그대로_남는다(tmp_path):
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    (chunk_dir / "chunk_0.webm").write_bytes(b"abc")
    final = tmp_path / "complete.wav"
    final.write_bytes("이전 실행의 온전한 WAV".encode("utf-8"))
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen, returncode=1)):
        with pytest.raises(RuntimeError):
            asyncio.run(audio.merge_webm_chunks(chunk_dir, final))

    assert final.read_bytes() == "이전 실행의 온전한 WAV".encode("utf-8")
    assert not any(p.exists() for p in seen)


def test_녹음_병합_실패_테스트는_최종_파일이_없을_때도_남기지_않는다(tmp_path):
    # 기존 실패 테스트(최종 파일 없음)와 같은 성질을 한 번 더 고정한다.
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    (chunk_dir / "chunk_0.webm").write_bytes(b"abc")
    with patch.object(audio, "_run_media_command", _fake_ffmpeg([], returncode=1)):
        with pytest.raises(RuntimeError):
            asyncio.run(audio.merge_webm_chunks(chunk_dir, tmp_path / "c.wav"))
    assert not (tmp_path / "c.wav").exists()


def test_영상_추출이_실패해도_기존_최종_파일은_그대로_남는다(tmp_path):
    final = tmp_path / "out.wav"
    final.write_bytes(b"x" * 100)  # 1MB 미만이라 재사용되지 않고 다시 추출한다
    seen: list[Path] = []
    with patch.object(audio, "_run_media_command", _fake_ffmpeg(seen, returncode=1)):
        with pytest.raises(RuntimeError):
            asyncio.run(audio.extract_audio_from_video(tmp_path / "v.mp4", final))

    assert final.read_bytes() == b"x" * 100
    assert not any(p.exists() for p in seen)
