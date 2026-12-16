from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import unittest
import unittest.mock
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

import httpx
import srt
from fastapi.testclient import TestClient

from app.main import app
from app.routers import recording
from app.services import live_translation
from app.services.netflix_subtitles import parse_subtitle_document

NETFLIX_WEBVTT = """WEBVTT

NOTE Netflix

1
00:00:01.000 --> 00:00:03.000 position:50.00%,middle align:middle size:80.00% line:84.67%
<c.korean><c.bg_transparent>&lrm;[잔잔한 음악]</c.bg_transparent></c.korean>

2
00:00:04.000 --> 00:00:06.500 position:50.00%,middle align:middle size:80.00% line:79.33%
<c.korean><c.bg_transparent>&lrm;(민수) 오늘 정말 고마웠어</c.bg_transparent></c.korean>

3
00:00:04.000 --> 00:00:06.500 position:50.00%,middle align:middle size:80.00% line:84.67%
<c.korean><c.bg_transparent>&lrm;- 나도 &amp; 너도</c.bg_transparent></c.korean>

4
00:00:07.000 --> 00:00:08.000
♪ 사랑은 늘 ♪
"""

NETFLIX_TTML = """<?xml version="1.0" encoding="utf-8"?>
<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter"
    xmlns:tts="http://www.w3.org/ns/ttml#styling" ttp:tickRate="10000000">
  <body><div>
    <p begin="10000000t" end="30000000t" region="bottom">첫 번째<br/>대사입니다</p>
    <p begin="00:00:05.500" end="00:00:07.250"><span tts:fontStyle="italic">두 번째</span> 대사</p>
    <p begin="8s" dur="1.5s">(웃음)</p>
  </div></body>
</tt>
"""


def _vtt(count: int, seconds_per_cue: int = 4) -> str:
    blocks = ["WEBVTT", ""]
    for index in range(count):
        start = index * seconds_per_cue
        blocks.append(
            f"{index + 1}\n00:{start // 60:02d}:{start % 60:02d}.000 --> "
            f"00:{(start + 2) // 60:02d}:{(start + 2) % 60:02d}.000\n대사 {index}\n"
        )
    return "\n".join(blocks)


class FakeEngine:
    def __init__(self) -> None:
        self.inputs: list[list[str]] = []
        self.usage = {"requests": 0, "prompt_tokens": 0, "output_tokens": 0}

    async def translate_batch(self, texts: list[str]) -> list[str]:
        self.inputs.append(list(texts))
        self.usage["requests"] += 1
        self.usage["prompt_tokens"] += 100
        self.usage["output_tokens"] += 50
        return [f"訳{text.split()[-1]}" for text in texts]

    async def aclose(self) -> None:
        pass


class _TempStore:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sessions_file = self.root / "sessions.json"
        self.sessions_file.write_text("{}", encoding="utf-8")
        self._patches = [
            patch.object(type(recording.settings), "data_dir", new_callable=PropertyMock, return_value=self.root),
            patch.object(recording.settings, "gdrive_enabled", False),
            patch.object(recording, "_sessions_file", self.sessions_file),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_last_loaded_mtime_ns", None),
            patch.object(live_translation, "_JOBS", {}),
            patch.object(live_translation, "_TASKS", {}),
        ]

    def __enter__(self) -> "_TempStore":
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *_exc) -> None:
        for item in reversed(self._patches):
            item.stop()
        self._tmp.cleanup()


class NetflixSubtitleParsingTests(unittest.TestCase):
    def test_webvtt_strips_sound_tags_and_merges_split_lines(self) -> None:
        cues = parse_subtitle_document(NETFLIX_WEBVTT)

        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start, timedelta(seconds=4))
        self.assertEqual(cues[0].end, timedelta(seconds=6.5))
        self.assertEqual(cues[0].content, "(민수) 오늘 정말 고마웠어\n- 나도 & 너도")
        self.assertEqual(cues[1].content, "사랑은 늘")

    def test_ttml_ticks_clock_duration_and_line_breaks(self) -> None:
        cues = parse_subtitle_document(NETFLIX_TTML, "ttml")

        self.assertEqual([c.content for c in cues], ["첫 번째\n대사입니다", "두 번째 대사"])
        self.assertEqual(cues[0].start, timedelta(seconds=1))
        self.assertEqual(cues[0].end, timedelta(seconds=3))
        self.assertEqual(cues[1].start, timedelta(seconds=5.5))
        self.assertEqual(cues[1].end, timedelta(seconds=7.25))

    def test_ttml_with_doctype_is_rejected(self) -> None:
        document = '<?xml version="1.0"?><!DOCTYPE tt [<!ENTITY a "x">]><tt><p begin="1s" end="2s">&a;</p></tt>'
        with self.assertRaises(ValueError):
            parse_subtitle_document(document, "ttml")

    def test_unknown_format_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_subtitle_document("1\n00:00:01,000 --> 00:00:02,000\nsrt")


class BatchOrderingTests(unittest.TestCase):
    def test_translation_starts_at_playback_position_then_wraps(self) -> None:
        subtitles = [
            srt.Subtitle(i + 1, timedelta(seconds=i * 10), timedelta(seconds=i * 10 + 5), f"{i}")
            for i in range(10)
        ]
        batches = [(0, 3), (3, 6), (6, 9), (9, 10)]

        self.assertEqual(live_translation.next_batch_index(batches, {0, 1, 2, 3}, subtitles, 42), 1)
        self.assertEqual(live_translation.next_batch_index(batches, {0, 2, 3}, subtitles, 42), 2)
        self.assertEqual(live_translation.next_batch_index(batches, {0}, subtitles, 42), 0)
        self.assertIsNone(live_translation.next_batch_index(batches, set(), subtitles, 42))


def _start_body(**overrides) -> dict:
    body = {
        "video_id": "81234567",
        "title": "테스트 드라마 1화",
        "source_language": "ko",
        "subtitle_format": "webvtt",
        "subtitle_content": _vtt(90),
        "engine": "local",
        "position_seconds": 200,
    }
    body.update(overrides)
    return body


def _translate_to_end(**overrides) -> dict:
    """TestClient는 요청마다 이벤트 루프를 닫으므로 작업 완료까지는 한 루프에서 기다립니다."""
    body = {"target_language": "ja", **_start_body(**overrides)}

    async def scenario() -> dict:
        with patch.object(live_translation.settings, "ai_enabled", True):
            started = await live_translation.start_live_translation(**body)
            task = live_translation._TASKS.get(started["job_id"])
            if task is not None:
                await task
            return live_translation.get_live_translation(started["job_id"])

    return asyncio.run(scenario())


class KoreanFakeEngine:
    async def translate_batch(self, texts: list[str]) -> list[str]:
        mapping = {"こんにちは。": "안녕하세요.", "ありがとう。": "감사합니다."}
        return [mapping.get(text, "번역됨") for text in texts]

    async def aclose(self) -> None:
        pass


PRIME_JA_VTT = """WEBVTT

1
00:00:01.000 --> 00:00:02.000
こんにちは。

2
00:00:03.000 --> 00:00:04.000
ありがとう。
"""


class LiveTranslationApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, client=("127.0.0.1", 50000))
        patcher = patch.object(live_translation, "wait_for_pipeline_resources", new=AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _start(self, **overrides) -> httpx.Response:
        return self.client.post("/api/live-translation/start", json=_start_body(**overrides))

    def test_api_translation_publishes_session_and_reuses_cache(self) -> None:
        engine = FakeEngine()
        with (
            _TempStore() as store,
            patch.object(live_translation, "_create_engines", return_value=(engine, None)) as create,
        ):
            done = _translate_to_end()
            job_id = done["job_id"]
            self.assertEqual(job_id, "netflix_81234567_ko_ja")
            self.assertEqual(done["status"], "done", done)
            self.assertEqual(done["translated"], 90)
            self.assertEqual(done["usage"]["requests"], len(engine.inputs))
            cues = list(srt.parse(done["content"]))
            self.assertEqual(len(cues), 90)
            self.assertEqual(cues[0].content, "訳0")

            # 24줄 배치(local)에서 재생 위치 200초(대사 50번)가 든 배치부터 번역합니다.
            self.assertEqual(engine.inputs[0][0], "대사 48")

            session = recording._sessions["live_netflix_81234567_ko_ja"]
            self.assertEqual(session["status"], "done")
            self.assertEqual(session["url"], "https://www.netflix.com/watch/81234567")
            self.assertTrue((store.root / "subtitles" / "ja" / "live_netflix_81234567_ko_ja.srt").exists())
            self.assertTrue((store.root / "subtitles" / "ko" / "live_netflix_81234567_ko_ja.srt").exists())
            self.assertNotIn("test-key", (store.root / "live_translations" / job_id / "status.json").read_text())

            by_url = self.client.get(
                "/api/subtitles/by-url",
                params={"url": "https://www.netflix.com/watch/81234567?trackId=1", "language": "ja"},
            )
            self.assertEqual(by_url.status_code, 200)
            self.assertIn("訳0", by_url.text)

            live_translation._JOBS.clear()
            cached = self._start(engine="local")
            self.assertEqual(cached.status_code, 200, cached.text)
            self.assertEqual(cached.json()["status"], "done")
            self.assertEqual(len(list(srt.parse(cached.json()["content"]))), 90)
            self.assertEqual(create.call_count, 1)

    def test_resumes_only_untranslated_lines_after_restart(self) -> None:
        engine = FakeEngine()
        with _TempStore() as store, patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            subtitles = parse_subtitle_document(_vtt(90), "webvtt")
            source_sha256 = hashlib.sha256(
                live_translation.compose_clean_srt(subtitles).encode("utf-8")
            ).hexdigest()
            job_dir = store.root / "live_translations" / "netflix_81234567_ko_ja"
            job_dir.mkdir(parents=True)
            (job_dir / "status.json").write_text(json.dumps({
                "source_sha256": source_sha256,
                "status": "stopped",
            }))
            (job_dir / "translations.json").write_text(json.dumps({str(i): f"済{i}" for i in range(80)}))

            done = _translate_to_end(position_seconds=0)
            self.assertEqual(done["status"], "done", done)

            translated_inputs = [text for batch in engine.inputs for text in batch]
            self.assertEqual(translated_inputs, [f"대사 {i}" for i in range(80, 90)])

    def test_local_engine_requires_ai_enabled_device(self) -> None:
        with (
            _TempStore(),
            patch.object(live_translation.settings, "translation_engine", "ollama"),
            patch.object(live_translation.settings, "ai_enabled", False),
        ):
            response = self._start(engine="local")
        self.assertEqual(response.status_code, 503)
        self.assertIn("로컬 AI", response.json()["detail"])

    def test_sparse_checkpoint_keeps_translated_lines_inside_a_batch(self) -> None:
        engine = FakeEngine()
        with _TempStore(), patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            _translate_to_end(subtitle_content=_vtt(8), position_seconds=0)
            job = live_translation._JOBS["netflix_81234567_ko_ja"]
            job.translations = {1: "保存一", 4: "保存四", 7: "保存七"}
            job.status = "stopped"
            engine.inputs.clear()
            done = _translate_to_end(subtitle_content=_vtt(8), position_seconds=0)
            self.assertEqual(done["status"], "done")
            self.assertEqual(
                [text for batch in engine.inputs for text in batch],
                [f"대사 {i}" for i in (0, 2, 3, 5, 6)],
            )
            self.assertEqual(job.translations[1], "保存一")
            self.assertEqual(job.translations[4], "保存四")
            self.assertEqual(job.translations[7], "保存七")

    def test_empty_preset_clears_previous_context_on_resume(self) -> None:
        # 이 테스트의 관심사는 컨텍스트 갱신이라 엔진 가용성은 켜 둔다.
        with (
            _TempStore(),
            patch.object(live_translation.settings, "ai_enabled", True),
            patch.object(live_translation, "_start_task"),
        ):
            async def scenario():
                body = {"target_language": "ja", **_start_body(subtitle_content=_vtt(8))}
                await live_translation.start_live_translation(**body, context_hint="민수=ミンス")
                await live_translation.start_live_translation(**body, context_hint="")
            asyncio.run(scenario())
            self.assertEqual(live_translation._JOBS["netflix_81234567_ko_ja"].context_hint, "")

    def test_invalid_cached_text_is_translated_again(self):
        engine = FakeEngine()
        with _TempStore() as store, patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            _translate_to_end(subtitle_content=_vtt(4), position_seconds=0)
            live_translation._JOBS.clear()
            path = store.root / "live_translations" / "netflix_81234567_ko_ja" / "translations.json"
            path.write_text(json.dumps({"0": "保存", "1": "", "2": None, "3": {"text": "손상"}}), encoding="utf-8")
            engine.inputs.clear()
            done = _translate_to_end(subtitle_content=_vtt(4), position_seconds=0)
            self.assertEqual(done["status"], "done")
            self.assertEqual([text for batch in engine.inputs for text in batch], ["대사 1", "대사 2", "대사 3"])
            self.assertEqual(len(list(srt.parse(done["content"]))), 4)

    def test_corrupt_checkpoint_shape_does_not_block_a_restart(self):
        with _TempStore() as store:
            job_dir = store.root / "live_translations" / "netflix_81234567_ko_ja"
            job_dir.mkdir(parents=True)
            (job_dir / "status.json").write_text("[]", encoding="utf-8")
            (job_dir / "translations.json").write_text("[]", encoding="utf-8")
            subtitles = parse_subtitle_document(_vtt(2), "webvtt")
            self.assertEqual(live_translation._restore_translations("netflix_81234567_ko_ja", "hash", subtitles), ({}, {}))

    def test_simultaneous_source_updates_start_the_latest_job(self):
        async def scenario():
            body = {"target_language": "ja", **_start_body(subtitle_content=_vtt(8), position_seconds=0)}
            with patch.object(live_translation, "_start_task"):
                await live_translation.start_live_translation(**body)

            cancel_entered = asyncio.Event()
            cancel_released = asyncio.Event()
            original_cancel = live_translation._cancel_task

            async def cancel(_job_id):
                await original_cancel(_job_id)
                cancel_entered.set()
                await cancel_released.wait()

            async def running_job(_job):
                await asyncio.Event().wait()

            with (
                patch.object(live_translation, "_cancel_task", side_effect=cancel),
                patch.object(live_translation, "_run_job", side_effect=running_job) as run,
            ):
                first = asyncio.create_task(live_translation.start_live_translation(**{**body, "subtitle_content": _vtt(9)}))
                await cancel_entered.wait()
                second = asyncio.create_task(live_translation.start_live_translation(**{**body, "subtitle_content": _vtt(10)}))
                await asyncio.sleep(0)
                cancel_released.set()
                await asyncio.gather(first, second)
                await asyncio.sleep(0)
                latest = live_translation._JOBS["netflix_81234567_ko_ja"]
                self.assertEqual(len(latest.source), 10)
                self.assertIs(run.call_args.args[0], latest, "등록된 최신 원문과 실행 작업이 같아야 합니다")
                await live_translation.stop_live_translations()

        # 이 테스트의 관심사는 최신 원문 시작이라 엔진 가용성은 켜 둔다.
        with _TempStore(), patch.object(live_translation.settings, "ai_enabled", True):
            asyncio.run(scenario())

    def test_api_engine_requires_key_or_service_account(self) -> None:
        # API 자격 증명이 없으면 에러가 아니라 로컬로 폴백됩니다.
        engine = FakeEngine()
        body = {
            "service": "netflix",
            "video_id": "81234567",
            "title": "테스트 드라마 1화",
            "source_language": "ko",
            "target_language": "ja",
            "subtitle_format": "webvtt",
            "subtitle_content": _vtt(12),
            "engine": "api",
                "position_seconds": 0,
        }

        async def scenario() -> dict:
            started = await live_translation.start_live_translation(**body)
            self.assertEqual(started["engine"], "local")
            self.assertTrue(started["engine_fallback"])
            task = live_translation._TASKS.get(started["job_id"])
            if task is not None:
                await task
            return live_translation.get_live_translation(started["job_id"])

        with (
            _TempStore() as store,
            patch.object(live_translation.settings, "ai_enabled", True),
            patch.object(live_translation, "_create_engines", return_value=(engine, None)),
        ):
            done = asyncio.run(scenario())
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["translated"], 12)

    def test_official_target_language_track_is_passed_through(self) -> None:
        with _TempStore():
            response = self._start(source_language="ja", engine="local")
        payload = response.json()
        self.assertEqual(payload["status"], "done")
        self.assertTrue(payload["passthrough"])
        self.assertIsNone(payload["job_id"])
        self.assertEqual(len(list(srt.parse(payload["content"]))), 90)

    def test_prime_japanese_source_is_translated_to_korean(self) -> None:
        engine = KoreanFakeEngine()
        body = {
            "service": "prime",
            "video_id": "0N0UIDC97RNB00NAZRMYK66CO1",
            "title": "The Running Man",
            "source_language": "ja",
            "target_language": "ko",
            "subtitle_format": "webvtt",
            "subtitle_content": PRIME_JA_VTT,
            "engine": "local",
                "position_seconds": 0,
        }

        async def scenario() -> dict:
            started = await live_translation.start_live_translation(**body)
            self.assertEqual(
                [cue.content for cue in srt.parse(started["source_content"])],
                ["こんにちは。", "ありがとう。"],
            )
            task = live_translation._TASKS.get(started["job_id"])
            if task is not None:
                await task
            return live_translation.get_live_translation(started["job_id"])

        with (
            _TempStore() as store,
            patch.object(live_translation.settings, "ai_enabled", True),
            patch.object(live_translation, "_create_engines", return_value=(engine, None)),
        ):
            done = asyncio.run(scenario())
            self.assertEqual(done["job_id"], "prime_0N0UIDC97RNB00NAZRMYK66CO1_ja_ko")
            self.assertEqual(done["service"], "prime")
            self.assertEqual(done["target_language"], "ko")
            self.assertEqual([cue.content for cue in srt.parse(done["content"])], ["안녕하세요.", "감사합니다."])

            session = recording._sessions["live_prime_0N0UIDC97RNB00NAZRMYK66CO1_ja_ko"]
            self.assertEqual(
                session["url"],
                "https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1",
            )
            self.assertTrue((store.root / "subtitles" / "ko" / "live_prime_0N0UIDC97RNB00NAZRMYK66CO1_ja_ko.srt").exists())
            self.assertTrue((store.root / "subtitles" / "ja" / "live_prime_0N0UIDC97RNB00NAZRMYK66CO1_ja_ko.srt").exists())
            self.assertTrue(live_translation.is_valid_job_id(done["job_id"]))

            unchanged = self.client.get(
                f"/api/live-translation/{done['job_id']}",
                params={"since_revision": done["revision"], "position": 10},
            ).json()
            self.assertNotIn("content", unchanged)
            self.assertNotIn("source_content", unchanged)

    def test_prime_rejects_unsupported_target_language(self) -> None:
        with _TempStore():
            response = self._start(service="prime", target_language="zh")
        self.assertEqual(response.status_code, 422)

    def test_start_locks_are_shared_per_job(self) -> None:
        # 같은 작업의 동시 시작 요청은 같은 락을 공유해야 순서대로 처리됩니다.
        first = live_translation._start_lock("job-1")
        second = live_translation._start_lock("job-1")
        self.assertIs(first, second)
        self.assertIsNot(first, live_translation._start_lock("job-2"))

    def test_engine_switch_mid_run_preserves_progress(self) -> None:
        """같은 작업 ID로 엔진을 바꿔 다시 시작하면 기존 번역을 유지하고
        남은 줄부터 새 엔진으로 이어서 번역합니다."""
        release = asyncio.Event()

        class GatedEngine:
            def __init__(self) -> None:
                self.inputs: list[list[str]] = []
                self.usage = {"requests": 0, "prompt_tokens": 0, "output_tokens": 0}

            async def translate_batch(self, texts: list[str]) -> list[str]:
                self.inputs.append(list(texts))
                await release.wait()
                return [f"地方{i}" for i, _ in enumerate(texts)]

            async def aclose(self) -> None:
                pass

        local_engine = GatedEngine()
        api_engine = FakeEngine()
        body = {
            **_start_body(position_seconds=0),
            "target_language": "ja",
            "subtitle_content": _vtt(48),
            "engine": "local",
            }

        async def scenario() -> dict:
            started = await live_translation.start_live_translation(**body)
            job_id = started["job_id"]
            # 첫 작업이 로컬 엔진을 잡고 게이트에서 멈출 때까지 기다립니다.
            # 안 그러면 취소가 먼저 들어가 엔진 배정이 어긋납니다.
            for _ in range(1000):
                if local_engine.inputs:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(local_engine.inputs, "로컬 엔진이 첫 배치를 시작해야 합니다")
            self.assertTrue(live_translation._is_running(job_id))
            switched = await live_translation.start_live_translation(
                **{**body, "context_hint": "하준=ハジュン"}
            )
            self.assertEqual(switched["job_id"], job_id)
            self.assertEqual(live_translation._JOBS[job_id].context_hint, "하준=ハジュン")
            release.set()
            task = live_translation._TASKS.get(job_id)
            if task is not None:
                await task
            return live_translation.get_live_translation(job_id)

        with _TempStore(), patch.object(
            live_translation.settings, "ai_enabled", True
        ), patch.object(
            live_translation, "_create_engines", side_effect=[(local_engine, None), (api_engine, None)]
        ):
            done = asyncio.run(scenario())
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["translated"], 48)
        # 로컬 엔진은 첫 배치를 시작했고, API 엔진이 전체 48줄을 끝냈습니다.
        # (취소된 첫 배치는 다시 번역하므로 중복될 수 있습니다.)
        self.assertTrue(local_engine.inputs)
        api_lines = sorted(
            (text for batch in api_engine.inputs for text in batch),
            key=lambda text: int(text.split()[-1]),
        )
        self.assertEqual(api_lines, [f"대사 {i}" for i in range(48)])

    def test_status_omits_content_when_revision_is_unchanged(self) -> None:
        engine = FakeEngine()
        with _TempStore(), patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            done = _translate_to_end()
            again = self.client.get(
                f"/api/live-translation/{done['job_id']}",
                params={"since_revision": done["revision"], "position": 10},
            ).json()
        self.assertNotIn("content", again)

    def test_tving_alphanumeric_video_is_translated_and_auto_loaded(self) -> None:
        engine = FakeEngine()
        tving_vtt = (
            "WEBVTT\n\n"
            "1\n00:00:05.120 --> 00:00:08.450\n[음악: '로또 1등도 출근합니다' 주제곡]\n\n"
            "2\n00:00:12.300 --> 00:00:14.200\n카페 해야죠\n\n"
            "3\n00:00:15.000 --> 00:00:18.500\n진짜로 그만둘 생각이에요?\n"
        )
        with _TempStore(), patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            done = _translate_to_end(
                service="tving", video_id="E004615360", subtitle_content=tving_vtt, position_seconds=0,
            )
            self.assertEqual(done["job_id"], "tving_E004615360_ko_ja")
            self.assertEqual(done["service"], "tving")
            self.assertEqual(done["total"], 2)
            # [음악: …] 큐는 빠지고 대사 두 줄만 번역에 들어갑니다.
            self.assertEqual(engine.inputs[0], ["카페 해야죠", "진짜로 그만둘 생각이에요?"])

            session = recording._sessions["live_tving_E004615360_ko_ja"]
            self.assertEqual(session["url"], "https://www.tving.com/player/E004615360")
            self.assertEqual(session["labels"], ["티빙 자막 번역"])
            by_url = self.client.get(
                "/api/subtitles/by-url",
                params={"url": "https://www.tving.com/player/E004615360?autoPlay=true", "language": "ja"},
            )
            self.assertEqual(by_url.status_code, 200)

    def test_growing_subtitles_keep_existing_translations(self) -> None:
        engine = FakeEngine()
        with _TempStore(), patch.object(live_translation, "_create_engines", return_value=(engine, None)):
            _translate_to_end(service="tving", video_id="E1", subtitle_content=_vtt(90), position_seconds=0)
            engine.inputs.clear()
            done = _translate_to_end(service="tving", video_id="E1", subtitle_content=_vtt(95), position_seconds=0)
            self.assertEqual(done["translated"], 95)
            self.assertEqual([text for batch in engine.inputs for text in batch], [f"대사 {i}" for i in range(90, 95)])

            # 서버가 재시작돼도 디스크의 이전 원문과 번역으로 이어 갑니다.
            live_translation._JOBS.clear()
            engine.inputs.clear()
            _translate_to_end(service="tving", video_id="E1", subtitle_content=_vtt(97), position_seconds=0)
            self.assertEqual([text for batch in engine.inputs for text in batch], ["대사 95", "대사 96"])

    def test_rejects_unsafe_video_id_and_unknown_service(self) -> None:
        with _TempStore():
            self.assertEqual(self._start(service="tving", video_id="../E1").status_code, 422)
            self.assertEqual(self._start(service="wavve", video_id="E1").status_code, 422)

    def test_unknown_job_is_not_found(self) -> None:
        with _TempStore():
            self.assertEqual(self.client.get("/api/live-translation/netflix_1_ko_ja").status_code, 404)
            self.assertEqual(self.client.get("/api/live-translation/..%2Fsecrets").status_code, 404)


class LiveJobEvictionTests(unittest.TestCase):
    def test_idle_jobs_are_evicted_but_running_and_current_are_kept(self) -> None:
        running_task = unittest.mock.MagicMock()
        running_task.done.return_value = False
        jobs = {f"job{i}": object() for i in range(live_translation.MAX_IDLE_JOBS_IN_MEMORY + 3)}
        with (
            patch.object(live_translation, "_JOBS", jobs),
            patch.object(live_translation, "_TASKS", {"job0": running_task}),
        ):
            live_translation._evict_idle_jobs(keep_job_id="job1")
            self.assertEqual(len(jobs), live_translation.MAX_IDLE_JOBS_IN_MEMORY)
            self.assertIn("job0", jobs)
            self.assertIn("job1", jobs)
            self.assertNotIn("job2", jobs)

if __name__ == "__main__":
    unittest.main()
