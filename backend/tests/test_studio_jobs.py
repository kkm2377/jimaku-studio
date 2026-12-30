"""Public HTTP contracts and real file handling. No external provider or native inference."""
from __future__ import annotations

from datetime import timedelta
import io
import json
from unittest.mock import AsyncMock, MagicMock
import wave

from fastapi.testclient import TestClient
import httpx
import pytest
import srt

from app.config import settings
from app.main import app
from app.services import engines, pipeline
from app.services.stt import google_cloud_speech
from app.services.translation import google_cloud_nmt
from app.services.translation.base import FatalTranslationError
from app.services.translation.ollama import OllamaTranslationEngine

API = "/api/studio"
JOBS = API + "/jobs"
SRT = ("1\n00:00:00,315 --> 00:00:02,130\n안녕하세요\n\n"
       "2\n00:00:01,920 --> 00:00:04,376\n잘 지냈어요?\n\n").encode()


@pytest.fixture
def client(monkeypatch):
    def status(_url, models, _timeout):
        return {"reachable": True, "models": {name: {"available": True} for name in models}}

    monkeypatch.setattr(engines, "get_ollama_models_status", status)
    monkeypatch.setattr(settings, "stt_engine", "none")
    with TestClient(app) as connection:
        yield connection


@pytest.fixture
def translator(monkeypatch):
    async def translated(texts):
        return [{"안녕하세요": "こんにちは", "잘 지냈어요?": "お元気でしたか？"}[t] for t in texts]

    mock = AsyncMock(side_effect=translated)
    monkeypatch.setattr(OllamaTranslationEngine, "translate_batch", mock)
    return mock


def submit(client, name="lesson.srt", data=SRT, **options):
    fields = {"kind": "srt", **options}
    return client.post(JOBS, files={"file": (name, data)}, data=fields)


def state(client, response):
    assert response.status_code == 202, response.text
    return client.get(f"{JOBS}/{response.json()['id']}").json()


def check_tracks(client, job, count):
    assert job["status"] == "done" and job["progress"] == 100
    assert set(job["downloads"]) == {"ko", "ja", "dual"}
    tracks = {}
    for key, url in job["downloads"].items():
        response = client.get(url)
        assert response.status_code == 200
        assert "attachment" in response.headers["content-disposition"]
        tracks[key] = list(srt.parse(response.content.decode("utf-8")))
        assert len(tracks[key]) == count
    times = lambda cues: [(s.index, s.start, s.end) for s in cues]
    assert times(tracks["ko"]) == times(tracks["ja"]) == times(tracks["dual"])
    return tracks


def test_defaults_home_readiness_and_health(client):
    assert client.get("/api/health").json() == {"status": "ok", "version": "3.1.0"}
    assert client.get("/video").status_code == 200
    body = client.get(API).json()
    assert body["mode"] == "local" and body["translation"]["ready"]
    assert body["translation"]["model"] == "gemma4:12b"
    assert body["review"]["model"] == "gemma4:12b"
    assert not body["stt"]["ready"] and settings.host == "127.0.0.1"
    assert client.get(JOBS).json() == {"jobs": []}


def test_example_srt_endpoint(client):
    response = client.get(f"{API}/example-srt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    cues = list(srt.parse(response.text))
    assert len(cues) >= 2 and "안녕하세요" in cues[0].content


@pytest.mark.parametrize("system,machine,installed,expected", [
    ("Darwin", "arm64", {"mlx_whisper"}, "mlx"),
    ("Darwin", "arm64", {"faster_whisper"}, "local"),
    ("Darwin", "arm64", set(), "mlx"),
    ("Windows", "AMD64", {"mlx_whisper", "faster_whisper"}, "local"),
    ("Linux", "x86_64", {"faster_whisper"}, "local"),
    ("Darwin", "x86_64", {"faster_whisper"}, "local"),
])
def test_resolve_stt_engine_auto(monkeypatch, system, machine, installed, expected):
    monkeypatch.setattr(engines.platform, "system", lambda: system)
    monkeypatch.setattr(engines.platform, "machine", lambda: machine)
    monkeypatch.setattr(engines, "_installed", lambda *pkgs: all(p in installed for p in pkgs))
    assert engines.resolve_stt_engine("auto") == expected
    assert engines.resolve_stt_engine("none") == "none"


@pytest.mark.parametrize("name,raw,options", [
    ("invalid.srt", b"junk", {}),
    ("empty.srt", b"", {}),
    ("suffix.txt", SRT, {}),
    ("wrong-kind.srt", SRT, {"kind": "media"}),
    ("same.srt", SRT, {"target_lang": "ko"}),
    ("review.srt", SRT, {"target_lang": "en", "review": True}),
    ("audio.srt", SRT, {"demucs": True}),
])
def test_reject_before_scheduling(client, translator, name, raw, options):
    assert submit(client, name, raw, **options).status_code == 422
    assert client.get(JOBS).json() == {"jobs": []}
    translator.assert_not_called()


@pytest.mark.parametrize("engine", ["openai", "google_cloud_nmt"])
def test_disallow_stale_paid_config_in_local_mode(client, monkeypatch, engine):
    monkeypatch.setattr(settings, "translation_engine", engine)
    monkeypatch.setattr(settings, "stt_engine", "google_cloud_speech")
    assert not client.get(API).json()["translation"]["ready"]
    assert submit(client).status_code == 409
    with pytest.raises(ValueError):
        engines.speech()
    with pytest.raises(ValueError):
        engines.translation("ko", "ja", "")
    with pytest.raises(ValueError):
        engines.reviewer()


def test_chat_only_rejects_media_in_api_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "jimaku_mode", "api")
    monkeypatch.setattr(settings, "translation_engine", "openai")
    monkeypatch.setattr(settings, "openai_model", "local-model")
    monkeypatch.setattr(settings, "openai_api_base_url", "http://127.0.0.1:1234/v1")
    monkeypatch.setattr(engines, "probe_local_openai_models", lambda _cfg: "")
    assert client.get(API).json()["translation"]["ready"]
    response = submit(client, "movie.mp4", b"media", kind="media", expected_mode="api")
    assert response.status_code == 409 and response.json()["detail"] == engines.NO_STT
    assert submit(client).status_code == 409  # local UI must not approve an API job


def test_local_failure_stays_local_and_redacts_errors(client, monkeypatch):
    secret = "never-echo-this-value"
    monkeypatch.setattr(settings, "openai_api_key", secret)
    monkeypatch.setattr(OllamaTranslationEngine, "translate_batch", AsyncMock(side_effect=RuntimeError(secret)))
    job = state(client, submit(client))
    assert job["status"] == "error" and not job["downloads"]
    assert secret not in json.dumps(job) + client.get(API).text + client.get(JOBS).text
    assert secret not in (settings.data_dir / "studio" / job["id"] / "job.json").read_text()


def test_duplicate_names_isolation_overlaps_and_filename_confinement(client, translator, tmp_path):
    original = tmp_path / "lesson.srt"
    original.write_bytes(SRT)
    first = state(client, submit(client, str(original)))
    second = state(client, submit(client, "../lesson.srt"))
    assert first["id"] != second["id"] and original.read_bytes() == SRT
    assert first["filename"] == second["filename"] == "lesson.srt"
    expected = list(srt.parse(SRT.decode()))
    for job in [first, second]:
        tracks = check_tracks(client, job, 2)
        assert [(s.start, s.end) for s in tracks["ko"]] == [(s.start, s.end) for s in expected]
        assert tracks["dual"][0].content == "こんにちは\n안녕하세요"
        assert client.post(f"{JOBS}/{job['id']}/retry").status_code == 409
        assert client.get(f"{JOBS}/{job['id']}/download/job.json").status_code == 404
        directory = settings.data_dir / "studio" / job["id"]
        assert not (directory / "input.srt").exists()
        assert (directory / ".source.ko.srt.corrected").is_file()
        assert (directory / ".target.ja.srt.complete").is_file()
    assert client.get(f"{JOBS}/not-a-job-id").status_code == 404


def test_batch_failure_persists_only_known_good_progress(client, monkeypatch):
    monkeypatch.setattr(settings, "translation_batch_size", 1)
    mock = AsyncMock(side_effect=[["こんにちは"], FatalTranslationError("failed"), ["お元気でしたか？"]])
    monkeypatch.setattr(OllamaTranslationEngine, "translate_batch", mock)
    job = state(client, submit(client))
    assert job["status"] == "error"
    directory = settings.data_dir / "studio" / job["id"]
    assert (directory / "input.srt").read_bytes() == SRT
    assert client.get(f"{JOBS}/{job['id']}/download/ko").status_code == 404
    retry = f"{JOBS}/{job['id']}/retry"
    with monkeypatch.context() as patch:
        patch.setattr(settings, "ollama_translation_model", "another-model")
        assert client.post(retry).status_code == 409
    recovered = state(client, client.post(retry))
    check_tracks(client, recovered, 2)
    assert [call.args[0] for call in mock.await_args_list] == [["안녕하세요"], ["잘 지냈어요?"], ["잘 지냈어요?"]]


def test_real_ffmpeg_mock_mlx_review_and_resume(client, translator, monkeypatch):
    monkeypatch.setattr(settings, "stt_engine", "mlx")
    monkeypatch.setattr(engines, "_installed", lambda *_: True)
    raw = io.BytesIO()
    with wave.open(raw, "wb") as wav:
        wav.setparams((1, 2, 16000, 16000, "NONE", "PCM"))
        wav.writeframes(bytes(32000))

    async def transcribe(path, **kwargs):
        assert kwargs["language"] == "ko" and path.read_bytes()[:4] == b"RIFF"
        return [srt.Subtitle(1, timedelta(), timedelta(seconds=1), "안녕하세요")]

    async def copy_correction(source, target, **kwargs):
        target.write_bytes(source.read_bytes())

    async def copy_review(source, draft, target, **kwargs):
        target.write_bytes(draft.read_bytes())

    speech, reviewer = AsyncMock(), AsyncMock()
    speech.transcribe.side_effect = transcribe
    reviewer.correct_ko_srt.side_effect = copy_correction
    reviewer.review_srt_file.side_effect = copy_review
    monkeypatch.setattr(engines, "speech", lambda: speech)
    monkeypatch.setattr(engines, "reviewer", lambda: reviewer)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("out of space")
        patch.setattr(pipeline, "create_bilingual_srt", fail)
        job = state(client, submit(client, "media.wav", raw.getvalue(), kind="media", review=True))
    assert job["status"] == "error" and job["stage"] == 5
    directory = settings.data_dir / "studio" / job["id"]
    assert (directory / ".target.ja.srt.reviewed").is_file()
    assert (directory / ".source.ko.srt.corrected").is_file()
    recovered = state(client, client.post(f"{JOBS}/{job['id']}/retry"))
    check_tracks(client, recovered, 1)
    speech.transcribe.assert_awaited_once()
    reviewer.correct_ko_srt.assert_awaited_once()
    reviewer.review_srt_file.assert_awaited_once()
    translator.assert_awaited_once()


def test_cross_origin_and_lan_write_boundaries(client, monkeypatch):
    assert client.post(JOBS, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.get(API, headers={"Host": "other.invalid"}).status_code == 403
    monkeypatch.setattr(settings, "host", "0.0.0.0")
    with TestClient(app, client=("192.168.1.33", 41234), base_url="http://192.168.1.4:8000") as lan:
        assert lan.get(API).status_code == 200
        assert lan.post(JOBS, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
        monkeypatch.setattr(settings, "allow_remote_writes", True)
        assert lan.post(JOBS).status_code == 422


def test_cloud_nmt_and_speech_are_separate_adapters(client, monkeypatch, tmp_path):
    cred = tmp_path / "service.json"
    cred.write_text("{}")
    monkeypatch.setattr(settings, "jimaku_mode", "api")
    monkeypatch.setattr(settings, "stt_engine", "google_cloud_speech")
    monkeypatch.setattr(settings, "translation_engine", "google_cloud_nmt")
    for service in ("speech", "translation"):
        monkeypatch.setattr(settings, f"google_cloud_{service}_project", "demo")
        monkeypatch.setattr(settings, f"google_cloud_{service}_credentials", str(cred))
    assert isinstance(engines.speech(), google_cloud_speech.GoogleCloudSpeechEngine)
    fake = MagicMock(spec=google_cloud_nmt.service_account.Credentials)
    fake.service_account_email = "service" + "@demo.iam.gserviceaccount.com"
    fake.with_quota_project.return_value = fake
    monkeypatch.setattr(google_cloud_nmt.google.auth, "load_credentials_from_file", lambda *a, **kw: (fake, "demo"))
    post = AsyncMock(return_value=httpx.Response(200, json={"translations": [
        {"translatedText": "こんにちは"}, {"translatedText": "お元気でしたか？"}
    ]}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    job = state(client, submit(client, expected_mode="api"))
    check_tracks(client, job, 2)
    assert post.await_args.kwargs["json"]["model"].endswith("/models/general/nmt")
    assert not client.get(API).json()["review"]["ready"]
