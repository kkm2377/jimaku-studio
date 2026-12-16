"""2.0.5 파이프라인 감사 회귀 테스트.

각 테스트는 고치기 전 코드에서 실패하던 조건을 고정합니다.
실제 클라우드 API, 실제 backend/data, 개발 장비 .env 에 기대지 않습니다.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import srt

from app.config import settings
from app.routers import recording
from app.services import pipeline
from app.services.pipeline_stages import rescue_stage, review_stage, stt_stage
from app.services.pipeline_stages.translation_stage import (
    SubtitleQualityError,
    validate_translation_artifacts,
)
from app.services.stt.base import DetectedTranscription
from app.services.stt.google_cloud_speech import (
    CloudSpeechStoppedError,
    GoogleCloudSpeechEngine,
)
from app.services.translation.base import RecoverableTranslationError


def _sub(index: int, start: float, end: float, text: str) -> srt.Subtitle:
    return srt.Subtitle(
        index=index,
        start=timedelta(seconds=start),
        end=timedelta(seconds=end),
        content=text,
    )


def _write(path: Path, items: list[tuple[float, float, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subs = [_sub(i, s, e, t) for i, (s, e, t) in enumerate(items, 1)]
    path.write_text(srt.compose(subs), encoding="utf-8")


def _isolated_data_dir(stack: contextlib.ExitStack, root: Path) -> None:
    stack.enter_context(patch.object(
        type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
    ))
    for sub in ("subtitles/ko", "subtitles/ja", "runtime/stt_checkpoints", "diagnostics"):
        (root / sub).mkdir(parents=True, exist_ok=True)


class _FakeCloudSpeech(GoogleCloudSpeechEngine):
    """클래스 이름 검사를 통과하는 가짜 Cloud Speech 엔진입니다."""

    def __init__(self, results=None):
        super().__init__(credentials_path="", project="demo")
        self.calls: list[Path] = []
        self._results = list(results or [])
        self.rescue_calls: list[Path] = []

    async def transcribe(self, audio_path, context_hint="", language="ko"):
        self.calls.append(Path(audio_path))
        item = self._results.pop(0) if self._results else [_sub(1, 1, 2, "대사")]
        if isinstance(item, Exception):
            raise item
        return item

    async def transcribe_rescue(self, audio_path, context_hint="", language="ko"):
        self.rescue_calls.append(Path(audio_path))
        return []

    def consume_filter_diagnostics(self):
        return []


# 파이프라인은 import 없이 클래스 이름으로 Cloud Speech 엔진을 구분합니다.
_FakeCloudSpeech.__name__ = "GoogleCloudSpeechEngine"


# ─── 1. 최종 게이트 ───


class FinalGateKeepsRealDialogueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ko = self.root / "ko" / "s1.srt"
        self.ja = self.root / "ja" / "s1.srt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_distinct_source_lines_translated_identically_pass(self) -> None:
        """원본이 서로 다른 세 줄이면 번역이 같아져도 STT 산물이 아닙니다."""
        _write(self.ko, [(0, 1, "응."), (1, 2, "어."), (2, 3, "그래.")])
        _write(self.ja, [(0, 1, "うん。"), (1, 2, "うん。"), (2, 3, "うん。")])
        validate_translation_artifacts(self.ko, self.ja, target_lang="ja")
        self.assertTrue(self.ja.exists())

    def test_spoken_countdown_translated_to_digits_passes(self) -> None:
        """말로 센 숫자(하나/둘/셋/넷)를 1/2/3/4 로 번역한 것은 정상입니다."""
        _write(self.ko, [(0, 0.8, "하나"), (1, 1.8, "둘"), (2, 2.8, "셋"), (3, 3.8, "넷")])
        _write(self.ja, [(0, 0.8, "1"), (1, 1.8, "2"), (2, 2.8, "3"), (3, 3.8, "4")])
        validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_source_repeat_artifact_still_fails(self) -> None:
        """원본 자체가 0.15초 이내 3회 반복이면 계속 실패해야 합니다."""
        _write(self.ko, [(0, 1, "가자."), (1, 2, "가자."), (2, 3, "가자.")])
        _write(self.ja, [(0, 1, "行こう。"), (1, 2, "行こう。"), (2, 3, "行こう。")])
        with self.assertRaises(SubtitleQualityError):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_source_digit_run_still_fails(self) -> None:
        """원본도 숫자 단독 연속 증가이면 STT 숫자 환각으로 보고 실패합니다."""
        _write(self.ko, [(0, 0.8, "1"), (1, 1.8, "2"), (2, 2.8, "3"), (3, 3.8, "4")])
        _write(self.ja, [(0, 0.8, "1"), (1, 1.8, "2"), (2, 2.8, "3"), (3, 3.8, "4")])
        with self.assertRaises(SubtitleQualityError):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_distinct_long_lines_collapsed_into_one_translation_fail(self) -> None:
        """서로 다른 긴 문장 3줄이 같은 번역이 되면 번역 모델이 되풀이한 것입니다."""
        _write(self.ko, [
            (0, 1, "오늘 날씨가 정말 좋네요."),
            (1, 2, "점심은 뭐 먹을까요?"),
            (2, 3, "회의는 세 시에 시작합니다."),
        ])
        _write(self.ja, [(0, 1, "はい、そうです。"), (1, 2, "はい、そうです。"), (2, 3, "はい、そうです。")])
        with self.assertRaisesRegex(SubtitleQualityError, "같은 번역"):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_short_formulaic_lines_translated_identically_pass(self) -> None:
        """짧은 인사말은 서로 달라도 같은 번역이 될 수 있습니다."""
        _write(self.ko, [(0, 1, "감사합니다."), (1, 2, "고맙습니다."), (2, 3, "감사해요.")])
        _write(self.ja, [
            (0, 1, "ありがとうございます。"),
            (1, 2, "ありがとうございます。"),
            (2, 3, "ありがとうございます。"),
        ])
        validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_two_long_lines_among_short_ones_pass(self) -> None:
        """긴 문장이 두 줄뿐이면 실패시키지 않습니다(실제 대사를 지우지 않기 위해)."""
        _write(self.ko, [(0, 1, "네 알겠습니다 그렇게 할게요."), (1, 2, "네."), (2, 3, "예 그렇게 하겠습니다.")])
        _write(self.ja, [(0, 1, "はい、わかりました。"), (1, 2, "はい、わかりました。"), (2, 3, "はい、わかりました。")])
        validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_many_distinct_short_lines_collapsed_into_one_translation_fail(self) -> None:
        """짧은 줄이라도 서로 다른 다섯 줄이 한 번역으로 접히면 번역 모델의 고장입니다."""
        _write(self.ko, [
            (0, 1, "뭐 하는 거야"),
            (1, 2, "어디 가는데"),
            (2, 3, "왜 그래 진짜"),
            (3, 4, "그만 좀 해"),
            (4, 5, "빨리 와 봐"),
        ])
        _write(self.ja, [(i, i + 1, "何してるの") for i in range(5)])
        with self.assertRaisesRegex(SubtitleQualityError, "같은 번역"):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def _write_long_episode(self, untranslated: set[int], total: int = 200) -> None:
        ko = [(i * 2, i * 2 + 1, f"{i}번째 문장입니다") for i in range(total)]
        ja = [
            (i * 2, i * 2 + 1, ko[i][2] if i in untranslated else f"{i}番目の文です")
            for i in range(total)
        ]
        _write(self.ko, ko)
        _write(self.ja, ja)

    def test_one_untranslated_line_does_not_fail_whole_episode(self) -> None:
        """200줄 중 한 줄만 번역이 안 됐다고 회차 전체를 버리지 않습니다."""
        self._write_long_episode({100})
        report = validate_translation_artifacts(self.ko, self.ja, target_lang="ja")
        self.assertEqual(report["untranslated_count"], 1)

    def test_untranslated_lines_over_two_percent_fail(self) -> None:
        """원문이 그대로 남은 줄이 2%를 넘으면 번역 실패입니다."""
        self._write_long_episode({10, 50, 90, 130, 170})
        with self.assertRaisesRegex(SubtitleQualityError, "한국어 원문 잔존 5개"):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_untranslated_line_in_short_file_still_fails(self) -> None:
        """자막이 적은 파일은 한 줄만 남아도 실패시킵니다(비율로만 판단)."""
        self._write_long_episode({3}, total=10)
        with self.assertRaisesRegex(SubtitleQualityError, "한국어 원문 잔존 1개"):
            validate_translation_artifacts(self.ko, self.ja, target_lang="ja")

    def test_rejected_translation_is_kept_aside_for_diagnosis(self) -> None:
        """게이트에서 떨어진 번역본은 재사용하지 않지만 진단용으로 남깁니다."""
        _write(self.ja, [(0, 1, "こんにちは")])
        pipeline._set_checkpoint(self.ja, "complete")
        pipeline._invalidate_translation_artifact(self.ja)
        self.assertFalse(self.ja.exists())
        self.assertFalse(pipeline._has_checkpoint(self.ja, "complete"))
        rejected = pipeline._checkpoint_path(self.ja, "rejected")
        self.assertTrue(rejected.exists())
        self.assertIn("こんにちは", rejected.read_text(encoding="utf-8"))


# ─── 2. Cloud Speech 크레딧 가드 ───


class CloudOnlyCreditGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = contextlib.ExitStack()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        cred = self.root / "adc.json"
        cred.write_text("{}", encoding="utf-8")
        for name, value in (
            ("cloud_only", True),
            ("ai_enabled", False),
            ("allow_gcp_free_trial_speech", True),
            ("gcp_speech_auto_fallback_enabled", True),
            ("gcp_speech_min_credit_percent", 15.0),
            ("gcp_speech_min_days_remaining", 3),
            ("google_cloud_speech_credentials", str(cred)),
            ("google_cloud_speech_project", "demo-proj"),
        ):
            self._stack.enter_context(patch.object(settings, name, value))

    def tearDown(self) -> None:
        self._stack.close()
        self._tmp.cleanup()

    def _guard(self, *results):
        return patch(
            "app.services.gcp_lifecycle.evaluate_gcp_speech_credit_guard",
            side_effect=list(results),
        )

    def test_low_credit_stops_cloud_speech_in_cloud_only(self) -> None:
        reason = "GCP 잔여 크레딧(10.0%)이 안전선(15%) 이하라 로컬 MLX로 자동 전환됩니다."
        with self._guard((False, reason)):
            with self.assertRaises(stt_stage.GcpSpeechCreditGuardError) as ctx:
                stt_stage._create_stt_engine({"stt_engine": "google_cloud_speech"})
        message = str(ctx.exception)
        self.assertIn("안전선", message)
        self.assertIn("설정", message)
        self.assertNotIn("로컬 MLX로 자동 전환", message)

    def test_expiry_soon_stops_cloud_speech_in_cloud_only(self) -> None:
        reason = "GCP 무료 체험 만료 임박(D-1)으로 로컬 MLX로 자동 전환됩니다."
        with self._guard((False, reason)):
            with self.assertRaises(stt_stage.GcpSpeechCreditGuardError) as ctx:
                stt_stage._create_stt_engine({"stt_engine": "google_cloud_speech"})
        self.assertIn("D-1", str(ctx.exception))

    def test_real_lifecycle_low_credit_is_evaluated(self) -> None:
        """실제 가드 함수가 cloud_only 에서도 평가되는지 수명 파일로 확인합니다."""
        from app.services.gcp_lifecycle import update_lifecycle

        update_lifecycle({
            "synced_original_amount": 300.0,
            "synced_remaining_amount": 30.0,
            "synced_percent_remaining": 10.0,
            "last_synced_at": "2026-11-29T01:00:00Z",
        })
        with self.assertRaises(stt_stage.GcpSpeechCreditGuardError):
            stt_stage._create_stt_engine({"stt_engine": "google_cloud_speech"})

    def test_allowed_guard_keeps_cloud_engine(self) -> None:
        """가드가 허용하면(수명 정보 기본값 포함) 동작이 바뀌지 않습니다."""
        engine = stt_stage._create_stt_engine({"stt_engine": "google_cloud_speech"})
        self.assertIsInstance(engine, GoogleCloudSpeechEngine)

    def test_guard_switch_off_keeps_cloud_engine(self) -> None:
        with (
            patch.object(settings, "gcp_speech_auto_fallback_enabled", False),
            self._guard((False, "막아야 함")) as guard,
        ):
            engine = stt_stage._create_stt_engine({"stt_engine": "google_cloud_speech"})
        self.assertIsInstance(engine, GoogleCloudSpeechEngine)
        guard.assert_not_called()

    def _run_stt(self, engine, chunks: int = 2):
        audio = self.root / "s1.wav"
        if not audio.exists():
            # 체크포인트 지문이 오디오 mtime 을 보므로 재시도 때는 다시 쓰지 않습니다.
            audio.write_bytes(b"RIFF....WAVEfmt ....data....")
        chunk_paths = []
        for index in range(chunks):
            path = self.root / "s1_chunks" / f"chunk_{index}.wav"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"x")
            chunk_paths.append(path)
        statuses: list[tuple[str, str]] = []
        with contextlib.ExitStack() as stack:
            _isolated_data_dir(stack, self.root)
            stack.enter_context(patch.object(
                pipeline, "_get_session_pipeline_config",
                return_value={"vad_enabled": False, "stt_intro_guard_enabled": False,
                              "stt_gap_rescue_enabled": False},
            ))
            stack.enter_context(patch.object(pipeline, "_create_stt_engine", return_value=engine))
            stack.enter_context(patch.object(pipeline, "get_audio_duration", AsyncMock(return_value=1200.0)))
            stack.enter_context(patch.object(
                pipeline, "set_session_status",
                side_effect=lambda _sid, status, detail="": statuses.append((status, detail)),
            ))
            stack.enter_context(patch.object(pipeline, "wait_for_pipeline_resources", AsyncMock()))
            stack.enter_context(patch.object(pipeline, "split_audio", AsyncMock(return_value=chunk_paths)))
            stack.enter_context(patch.object(pipeline, "cleanup_chunks", lambda *_a, **_k: None))
            stack.enter_context(patch.object(pipeline, "_session_context_hint", return_value=""))
            result = asyncio.run(pipeline.run_stt_pipeline("s1", audio))
        return result, statuses

    def test_chunk_recheck_stops_and_keeps_checkpoints_for_retry(self) -> None:
        reason = "GCP 잔여 크레딧(14.0%)이 안전선(15%) 이하라 로컬 MLX로 자동 전환됩니다."
        engine = _FakeCloudSpeech()
        with self._guard((False, reason)):
            with self.assertRaises(stt_stage.GcpSpeechCreditGuardError):
                self._run_stt(engine)
        self.assertEqual(len(engine.calls), 1, "첫 청크만 인식하고 멈춰야 합니다")
        checkpoint = self.root / "runtime" / "stt_checkpoints" / "s1" / "chunk_000.json"
        self.assertTrue(checkpoint.exists(), "끝난 청크 체크포인트는 보존해야 합니다")

        # 사용자가 하한선을 바꾼 뒤 재시도하면 첫 청크는 체크포인트에서 이어집니다.
        retry_engine = _FakeCloudSpeech()
        with self._guard((True, ""), (True, "")):
            result, _ = self._run_stt(retry_engine)
        self.assertEqual(len(retry_engine.calls), 1)
        self.assertEqual(retry_engine.calls[0].name, "chunk_1.wav")
        self.assertTrue(Path(result).exists())

    def test_gap_rescue_does_not_bypass_guard(self) -> None:
        """주 전사 뒤 가드가 막으면 공백 재인식만 건너뛰고 주 결과는 저장합니다."""
        engine = _FakeCloudSpeech([[_sub(1, 1, 2, "앞 대사"), _sub(2, 30, 31, "뒤 대사")]])
        audio = self.root / "s1.wav"
        audio.write_bytes(b"RIFF")
        chunk = self.root / "s1_chunks" / "chunk_0.wav"
        chunk.parent.mkdir(exist_ok=True)
        chunk.write_bytes(b"x")
        with contextlib.ExitStack() as stack:
            _isolated_data_dir(stack, self.root)
            stack.enter_context(patch.object(
                pipeline, "_get_session_pipeline_config",
                return_value={"vad_enabled": False, "stt_intro_guard_enabled": False},
            ))
            stack.enter_context(patch.object(pipeline, "_create_stt_engine", return_value=engine))
            stack.enter_context(patch.object(pipeline, "get_audio_duration", AsyncMock(return_value=60.0)))
            stack.enter_context(patch.object(pipeline, "set_session_status"))
            stack.enter_context(patch.object(pipeline, "wait_for_pipeline_resources", AsyncMock()))
            stack.enter_context(patch.object(pipeline, "split_audio", AsyncMock(return_value=[chunk])))
            stack.enter_context(patch.object(pipeline, "cleanup_chunks", lambda *_a, **_k: None))
            stack.enter_context(patch.object(pipeline, "_session_context_hint", return_value=""))
            stack.enter_context(patch.object(rescue_stage, "extract_audio_segment", AsyncMock()))
            stack.enter_context(patch.object(settings, "stt_gap_rescue_enabled", True))
            stack.enter_context(self._guard((False, "GCP 무료 체험이 만료되어 로컬 MLX로 자동 전환됩니다.")))
            result = Path(asyncio.run(pipeline.run_stt_pipeline("s1", audio)))
            text = result.read_text(encoding="utf-8")
        self.assertIn("앞 대사", text)
        self.assertIn("뒤 대사", text)
        self.assertEqual(engine.rescue_calls, [], "가드가 막으면 공백 재인식이 Cloud Speech 를 부르면 안 됩니다")

    def test_selective_language_window_recheck_stops(self) -> None:
        engine = _FakeCloudSpeech()
        engine.transcribe_with_language_detection = AsyncMock(
            return_value=DetectedTranscription(subtitles=[], detected_language="ko")
        )
        audio = self.root / "s1.wav"
        audio.write_bytes(b"RIFF")
        with contextlib.ExitStack() as stack:
            _isolated_data_dir(stack, self.root)
            stack.enter_context(patch.object(pipeline, "set_session_status"))
            stack.enter_context(patch.object(pipeline, "wait_for_pipeline_resources", AsyncMock()))
            stack.enter_context(patch.object(pipeline, "extract_audio_segment", AsyncMock()))
            stack.enter_context(self._guard((False, "GCP 무료 체험이 만료되어 로컬 MLX로 자동 전환됩니다.")))
            with self.assertRaises(stt_stage.GcpSpeechCreditGuardError):
                asyncio.run(pipeline._run_selective_language_stt(
                    session_id="s1",
                    engine=engine,
                    stt_audio_path=audio,
                    output_path=self.root / "out.srt",
                    source_language="ko",
                    context_hint="",
                    session_cfg={"selective_window_seconds": 8.0},
                    audio_duration=20.0,
                ))
        self.assertEqual(engine.transcribe_with_language_detection.await_count, 1)


# ─── 3. 결정적 실패 세션의 자동 재실행 ───


class AutoRecoveryLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ko = self.root / "ko.srt"
        self.ja = self.root / "ja.srt"
        _write(self.ko, [(0, 1, "안녕하세요")])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_quality_gate_failure_is_not_auto_recovered(self) -> None:
        info = {"status": "error", "detail": "최종 품질 검사 실패: 동일 문구 연속 반복 1블록"}
        self.assertFalse(pipeline._is_recoverable_translation_error(info, self.ko, self.ja))

    def test_attempt_cap_stops_auto_recovery(self) -> None:
        info = {"status": "error", "detail": "번역되지 않은 자막이 남았습니다(index=2)."}
        self.assertTrue(pipeline._is_recoverable_translation_error(info, self.ko, self.ja))
        info["auto_recovery_attempts"] = pipeline.AUTO_RECOVERY_MAX_ATTEMPTS
        self.assertFalse(pipeline._is_recoverable_translation_error(info, self.ko, self.ja))

    def test_recovery_counts_attempts(self) -> None:
        sessions = {"sid": {"status": "error", "detail": "번역 배치 1/2 후처리 일시 실패"}}
        with contextlib.ExitStack() as stack:
            _isolated_data_dir(stack, self.root)
            _write(self.root / "subtitles" / "ko" / "sid.srt", [(0, 1, "안녕하세요")])
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(recording, "_save_sessions"))
            queue = stack.enter_context(patch.object(pipeline, "_run_recovery_queue", new=MagicMock()))
            stack.enter_context(patch.object(pipeline, "_track_background_task"))
            stack.enter_context(patch.object(pipeline.asyncio, "create_task"))
            for _ in range(pipeline.AUTO_RECOVERY_MAX_ATTEMPTS + 1):
                asyncio.run(pipeline.recover_interrupted_pipelines())
        self.assertEqual(queue.call_count, pipeline.AUTO_RECOVERY_MAX_ATTEMPTS)
        self.assertEqual(
            sessions["sid"]["auto_recovery_attempts"], pipeline.AUTO_RECOVERY_MAX_ATTEMPTS
        )


# ─── 4. waiting_translation 상태 보존 ───


def _full_pipeline_patches(stack, statuses, cfg):
    stack.enter_context(patch.object(pipeline, "_get_session_pipeline_config", return_value=cfg))
    stack.enter_context(patch.object(pipeline, "is_review_pipeline_enabled", return_value=False))
    stack.enter_context(patch.object(
        pipeline, "set_session_status",
        side_effect=lambda _sid, status, detail="": statuses.append((status, detail)),
    ))
    stack.enter_context(patch.object(pipeline, "cleanup_ml_memory"))
    stack.enter_context(patch.object(recording, "get_sessions", return_value={}))
    stack.enter_context(patch.object(recording, "_save_sessions"))


class WaitingTranslationStatusTests(unittest.TestCase):
    def test_recoverable_translation_error_keeps_waiting_status(self) -> None:
        statuses: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            _isolated_data_dir(stack, root)
            _write(root / "subtitles" / "ko" / "s1.srt", [(0, 1, "안녕하세요")])
            _full_pipeline_patches(stack, statuses, {"src_lang": "ko", "tgt_langs": "ja"})
            stack.enter_context(patch.object(pipeline, "_create_translation_engine", return_value=MagicMock()))
            stack.enter_context(patch.object(pipeline, "_create_translation_fallback_engine", return_value=None))
            stack.enter_context(patch.object(
                pipeline, "translate_srt_file",
                AsyncMock(side_effect=RecoverableTranslationError("번역 배치 1/2 후처리 일시 실패")),
            ))
            stack.enter_context(patch(
                "app.services.stt.reference_cc_hybrid.apply_reference_cc_hybrid_to_files",
                side_effect=RuntimeError("no cc"),
            ))
            with self.assertRaises(RecoverableTranslationError):
                asyncio.run(pipeline._run_full_pipeline_impl("s1", root / "s1.wav"))
        self.assertEqual(statuses[-1][0], "waiting_translation")
        self.assertIn("번역 일시 중단", statuses[-1][1])


# ─── 5. 클라우드 공백 복구 총 초 상한 ───


class CloudGapRescueBudgetTests(unittest.TestCase):
    def test_cloud_only_total_rescue_seconds_are_capped(self) -> None:
        items = [_sub(1, 0, 1, "시작"), _sub(2, 6, 7, "짧은 공백 뒤")]
        cursor = 7.0
        for index in range(20):
            cursor += 170.0
            items.append(_sub(3 + index, cursor, cursor + 1, f"대사 {index}"))
            cursor += 1
        durations: list[float] = []

        async def fake_extract(*, audio_path, output_path, start_seconds, duration_seconds):
            durations.append(duration_seconds)

        engine = MagicMock()
        engine.transcribe_rescue = AsyncMock(return_value=[])
        engine.consume_filter_diagnostics = lambda: []
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            _isolated_data_dir(stack, root)
            stack.enter_context(patch.object(settings, "cloud_only", True))
            stack.enter_context(patch.object(rescue_stage, "extract_audio_segment", side_effect=fake_extract))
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
        self.assertLessEqual(sum(durations), rescue_stage.CLOUD_GAP_RESCUE_MAX_TOTAL_SECONDS)
        self.assertTrue(durations, "예산 안의 공백은 재인식해야 합니다")
        self.assertLess(min(durations), 10.0, "짧은 5초 공백이 선택돼야 합니다")


# ─── 6. KO 교정 개수 불일치 ───


class KoCorrectionCountMismatchTests(unittest.TestCase):
    def test_count_mismatch_is_recorded_as_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ko = Path(tmp) / "s1.srt"
            _write(ko, [(0, 1, "첫 줄"), (1, 2, "둘째 줄"), (2, 3, "셋째 줄")])
            original = ko.read_text(encoding="utf-8")

            async def fake_correct(*, ko_srt_path, output_path, **_kwargs):
                _write(output_path, [(0, 2, "첫 줄 둘째 줄"), (2, 3, "셋째 줄")])
                return output_path

            engine = MagicMock()
            engine.correct_ko_srt = fake_correct
            with (
                patch.object(review_stage, "create_review_engine", return_value=engine),
                patch.object(review_stage, "_close_review_engine", new=AsyncMock()),
                patch.object(review_stage, "_unload_session_ollama_review", new=AsyncMock()),
                patch.object(review_stage, "_get_session_record", return_value=None),
                review_stage.collect_review_skips() as skipped,
            ):
                asyncio.run(review_stage.run_ko_correction_pipeline(
                    "s1", ko,
                    get_session_config_fn=lambda _sid: {},
                    set_session_status_fn=lambda *_a: None,
                    unload_ollama_fn=AsyncMock(),
                ))
            self.assertTrue(skipped, "개수가 달라 버린 교정은 건너뜀으로 기록해야 합니다")
            self.assertEqual(len(list(srt.parse(ko.read_text(encoding="utf-8")))), 3)
            self.assertEqual(
                list(srt.parse(ko.read_text(encoding="utf-8"))),
                list(srt.parse(original)),
            )


# ─── 7. 새 STT 실행 때 체크포인트 정리 ───


class FreshSttClearsCheckpointsTests(unittest.TestCase):
    def test_fresh_stt_clears_review_and_target_complete_markers(self) -> None:
        statuses: list[tuple[str, str]] = []
        seen: dict[str, bool] = {}
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            _isolated_data_dir(stack, root)
            ko = root / "subtitles" / "ko" / "s1.srt"
            ja = root / "subtitles" / "ja" / "s1.srt"
            _write(ja, [(0, 1, "こんにちは")])
            for path, stage in ((ko, "reviewed"), (ko, "review_skipped"), (ja, "complete")):
                pipeline._set_checkpoint(path, stage)
            _full_pipeline_patches(stack, statuses, {"src_lang": "ko", "tgt_langs": "ja"})

            async def fake_stt(*_args, **_kwargs):
                seen["ko_reviewed"] = pipeline._has_checkpoint(ko, "reviewed")
                seen["ko_review_skipped"] = pipeline._has_checkpoint(ko, "review_skipped")
                seen["ja_complete"] = pipeline._has_checkpoint(ja, "complete")
                raise RuntimeError("stop after stt")

            stack.enter_context(patch.object(pipeline, "run_stt_pipeline", new=fake_stt))
            with self.assertRaises(RuntimeError):
                asyncio.run(pipeline._run_full_pipeline_impl("s1", root / "s1.wav"))
        self.assertEqual(
            seen, {"ko_reviewed": False, "ko_review_skipped": False, "ja_complete": False}
        )


# ─── 8. 전역 락 대기 시간 초과 ───


class LockTimeoutStatusTests(unittest.TestCase):
    def test_lock_timeout_marks_session_error(self) -> None:
        from app.services.pipeline_runtime import PipelineLockTimeoutError

        @contextlib.asynccontextmanager
        async def timeout_lock(_sid):
            raise PipelineLockTimeoutError("다른 파이프라인이 7200초 이상 전역 실행권을 잡고 있습니다.")
            yield  # pragma: no cover

        statuses: list[tuple[str, str]] = []
        with (
            patch.object(pipeline, "require_generation_enabled"),
            patch.object(pipeline, "pipeline_process_lock", timeout_lock),
            patch.object(pipeline, "register_pipeline_activity"),
            patch.object(pipeline, "clear_pipeline_activity"),
            patch.object(
                pipeline, "set_session_status",
                side_effect=lambda _sid, status, detail="": statuses.append((status, detail)),
            ),
        ):
            with self.assertRaises(PipelineLockTimeoutError):
                asyncio.run(pipeline.run_full_pipeline("s1", Path("/nonexistent/s1.wav")))
        self.assertEqual(statuses[-1][0], "error")
        self.assertIn("전역 실행권", statuses[-1][1])


# ─── 9. Cloud→MLX 전환 기록 ───


class EngineSwitchRecordTests(unittest.TestCase):
    def test_switch_is_recorded_on_session(self) -> None:
        sessions = {"s1": {"status": "stt_processing"}}

        class FakeMLX:
            def __init__(self, model_size=""):
                self.model_size = model_size

            async def transcribe(self, *_a, **_k):
                return [_sub(1, 1, 2, "로컬 대사")]

            def consume_filter_diagnostics(self):
                return []

        engine = _FakeCloudSpeech([
            [_sub(1, 1, 2, "클라우드 대사")],
            CloudSpeechStoppedError("HTTP 403"),
        ])
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            _isolated_data_dir(stack, root)
            audio = root / "s1.wav"
            audio.write_bytes(b"RIFF")
            chunks = []
            for index in range(2):
                path = root / "s1_chunks" / f"chunk_{index}.wav"
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"x")
                chunks.append(path)
            for name, value in (
                ("cloud_only", False), ("ai_enabled", True),
                ("gcp_speech_auto_fallback_enabled", True),
            ):
                stack.enter_context(patch.object(settings, name, value))
            stack.enter_context(patch.object(
                pipeline, "_get_session_pipeline_config",
                return_value={"vad_enabled": False, "stt_intro_guard_enabled": False,
                              "stt_gap_rescue_enabled": False, "demucs_enabled": False},
            ))
            stack.enter_context(patch.object(pipeline, "_create_stt_engine", return_value=engine))
            stack.enter_context(patch.object(pipeline, "get_audio_duration", AsyncMock(return_value=1200.0)))
            stack.enter_context(patch.object(pipeline, "set_session_status"))
            stack.enter_context(patch.object(pipeline, "wait_for_pipeline_resources", AsyncMock()))
            stack.enter_context(patch.object(pipeline, "split_audio", AsyncMock(return_value=chunks)))
            stack.enter_context(patch.object(pipeline, "cleanup_chunks", lambda *_a, **_k: None))
            stack.enter_context(patch.object(pipeline, "_session_context_hint", return_value=""))
            stack.enter_context(patch("app.services.stt.whisper_mlx.WhisperMLXEngine", FakeMLX))
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(recording, "_save_sessions"))
            stack.enter_context(patch(
                "app.services.gcp_lifecycle.evaluate_gcp_speech_credit_guard",
                return_value=(True, ""),
            ))
            asyncio.run(pipeline.run_stt_pipeline("s1", audio))
        switch = sessions["s1"].get("stt_engine_switch")
        self.assertIsNotNone(switch, "전환 기록이 세션에 남아야 합니다")
        self.assertEqual(switch["at_chunk"], 2)
        self.assertIn("HTTP 403", switch["reason"])


# ─── 10. 선택 언어 실패 문구 ───


class SelectiveLanguageMessageTests(unittest.TestCase):
    def test_cloud_only_message_does_not_suggest_local_engines(self) -> None:
        engine = MagicMock()
        engine.transcribe_with_language_detection = AsyncMock(
            return_value=DetectedTranscription(subtitles=[], detected_language=None)
        )
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            _isolated_data_dir(stack, root)
            audio = root / "s1.wav"
            audio.write_bytes(b"RIFF")
            stack.enter_context(patch.object(settings, "cloud_only", True))
            stack.enter_context(patch.object(pipeline, "set_session_status"))
            stack.enter_context(patch.object(pipeline, "wait_for_pipeline_resources", AsyncMock()))
            stack.enter_context(patch.object(pipeline, "extract_audio_segment", AsyncMock()))
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(pipeline._run_selective_language_stt(
                    session_id="s1",
                    engine=engine,
                    stt_audio_path=audio,
                    output_path=root / "out.srt",
                    source_language="ko",
                    context_hint="",
                    session_cfg={"selective_window_seconds": 8.0},
                    audio_duration=10.0,
                ))
        self.assertNotIn("mlx-whisper", str(ctx.exception))
        self.assertNotIn("faster-whisper", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
