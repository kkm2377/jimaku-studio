from __future__ import annotations

import asyncio
import tempfile
import unittest
import wave
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

import srt

from app.models.schemas import RecordingStartRequest
from app.routers import recording
from app.services.stt.base import DetectedTranscription
from app.services import pipeline
from app.services.stt.language_selective import (
    SpeechWindow,
    WindowTranscription,
    group_speech_segments,
    merge_selected_windows,
    select_target_language_windows,
)


def _item(
    start: float,
    end: float,
    language: str | None,
    text: str,
    probability: float | None = None,
) -> WindowTranscription:
    return WindowTranscription(
        window=SpeechWindow(start, end),
        result=DetectedTranscription(
            subtitles=[
                srt.Subtitle(
                    index=1,
                    start=timedelta(seconds=0),
                    end=timedelta(seconds=max(end - start, 0.1)),
                    content=text,
                )
            ],
            detected_language=language,
            language_probability=probability,
        ),
    )


class SelectiveLanguageTests(unittest.TestCase):
    def test_vad_segments_are_grouped_without_crossing_short_window_limit(self) -> None:
        windows = group_speech_segments(
            [
                {"start": 1.0, "end": 3.0},
                {"start": 3.3, "end": 6.0},
                {"start": 8.0, "end": 10.0},
            ],
            total_duration=20.0,
            max_window_seconds=6.0,
            max_join_gap_seconds=0.65,
        )
        self.assertEqual(windows, [SpeechWindow(1.0, 6.0), SpeechWindow(8.0, 10.0)])

    def test_continuous_long_speech_is_split_for_language_changes(self) -> None:
        windows = group_speech_segments(
            [{"start": 0.0, "end": 35.0}],
            total_duration=35.0,
            max_window_seconds=16.0,
        )
        self.assertEqual(
            windows,
            [SpeechWindow(0.0, 16.0), SpeechWindow(16.0, 32.0), SpeechWindow(32.0, 35.0)],
        )

    def test_explicit_korean_speech_is_not_kept_as_japanese(self) -> None:
        # 한국어 텍스트는 LID나 세그먼트 검사에서 확실히 제외됩니다.
        items = [
            _item(0, 4, "ja", "始めましょう"),
            _item(4, 8, "ko", "안녕하세요 반갑습니다."),
            _item(8, 12, "ja", "次はこちらです"),
        ]
        selected = select_target_language_windows(items, "ja")
        self.assertEqual([item.window.start for item in selected], [0, 8])

    def test_korean_window_containing_japanese_speech_is_rescued(self) -> None:
        # 윈도우 전체는 ko로 감지되었더라도, 실제 일본어 대사 세그먼트는 구출됩니다.
        item = WindowTranscription(
            window=SpeechWindow(0.0, 6.0),
            result=DetectedTranscription(
                subtitles=[
                    srt.Subtitle(1, timedelta(seconds=0), timedelta(seconds=2), "네 맞아요"),
                    srt.Subtitle(2, timedelta(seconds=2), timedelta(seconds=5), "すごく綺麗ですね"),
                ],
                detected_language="ko",
                language_probability=0.9,
            ),
        )
        selected = select_target_language_windows([item], "ja")
        self.assertEqual(len(selected), 1)
        self.assertEqual([s.content for s in selected[0].result.subtitles], ["すごく綺麗ですね"])

    def test_credit_hallucinations_are_filtered_out(self) -> None:
        # 日本語字幕, ご視聴ありがとうございました 등의 Whisper 환각은 제거됩니다.
        items = [
            _item(0, 4, "ja", "日本語字幕"),
            _item(4, 8, "ja", "アイシャドウを選んでください"),
            _item(8, 12, "ja", "ご視聴ありがとうございました"),
        ]
        selected = select_target_language_windows(items, "ja")
        self.assertEqual([item.window.start for item in selected], [4])
        self.assertEqual(selected[0].result.subtitles[0].content, "アイシャドウを選んでください")

    def test_ambiguous_short_japanese_between_japanese_neighbors_is_kept(self) -> None:
        items = [
            _item(0, 3, "ja", "始めます"),
            _item(3, 4, None, "はい、わかりました"),
            _item(4, 8, "ja", "大丈夫です"),
        ]
        selected = select_target_language_windows(items, "ja")
        self.assertEqual([item.window.start for item in selected], [0, 3, 4])

    def test_selected_subtitles_keep_original_timeline_offsets(self) -> None:
        merged = merge_selected_windows([_item(61.5, 64.0, "ja", "聞こえます")])
        self.assertEqual(merged[0].start.total_seconds(), 61.5)
        self.assertEqual(merged[0].end.total_seconds(), 64.0)
        self.assertEqual(merged[0].index, 1)

    def test_recording_session_freezes_safe_selective_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            request = RecordingStartRequest(
                title="뷰티 배틀로얄 1화",
                url="https://example.test/episode/1",
                selective_language_enabled=True,
                selective_source_language="ja",
                selective_output_language="ja",
            )
            with (
                patch.object(recording, "_sessions", {}),
                patch.object(recording, "_sessions_file", root / "sessions.json"),
                patch.object(
                    type(recording.settings),
                    "recordings_chunks_dir",
                    new_callable=PropertyMock,
                    return_value=root / "chunks",
                ),
            ):
                response = asyncio.run(recording.start_recording(request))
                session = recording._sessions[response.session_id]

            config = session["pipeline_config"]
            self.assertTrue(config["selective_language_enabled"])
            self.assertEqual(config["src_lang"], "ja")
            self.assertEqual(config["tgt_langs"], "ja")
            self.assertEqual(config["selective_pipeline_preset"], "selective_ja_to_ja_v2")
            self.assertEqual(config["selective_window_seconds"], 8.0)
            self.assertFalse(config["stt_rescue_initial_gap"])
            self.assertFalse(config["stt_gap_rescue_enabled"])

    def test_selective_stt_integration_preserves_only_target_windows(self) -> None:
        class FakeEngine:
            async def transcribe_with_language_detection(self, audio_path, context_hint=""):
                index = int(audio_path.stem.rsplit("_", 1)[-1])
                language = ["ja", "ko", "ja"][index]
                text = ["始めます", "안녕하세요 반갑습니다.", "終わりました"][index]
                return DetectedTranscription(
                    subtitles=[
                        srt.Subtitle(
                            index=1,
                            start=timedelta(seconds=0),
                            end=timedelta(seconds=2),
                            content=text,
                        )
                    ],
                    detected_language=language,
                    language_probability=0.95,
                )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            audio_path = root / "mixed.wav"
            with wave.open(str(audio_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b"\x00\x00" * 16000 * 12)
            output_path = root / "selected.srt"

            with (
                patch.object(
                    pipeline,
                    "get_speech_segments",
                    return_value=[
                        {"start": 0.0, "end": 2.0},
                        {"start": 4.0, "end": 6.0},
                        {"start": 8.0, "end": 10.0},
                    ],
                ),
                patch.object(pipeline, "wait_for_pipeline_resources", new=AsyncMock()),
                patch.object(pipeline, "set_session_status"),
                patch.object(pipeline, "cleanup_chunks"),
                patch.object(
                    type(pipeline.settings),
                    "data_dir",
                    new_callable=PropertyMock,
                    return_value=root,
                ),
            ):
                result = asyncio.run(pipeline._run_selective_language_stt(
                    session_id="selective-test",
                    engine=FakeEngine(),
                    stt_audio_path=audio_path,
                    output_path=output_path,
                    source_language="ja",
                    context_hint="뷰티 배틀로얄",
                    session_cfg={"stt_intro_guard_enabled": False},
                    audio_duration=12.0,
                ))

            subtitles = list(srt.parse(result.read_text(encoding="utf-8")))
            self.assertEqual([sub.content for sub in subtitles], ["始めます", "終わりました"])
            self.assertEqual([sub.start.total_seconds() for sub in subtitles], [0.0, 8.0])


class SelectiveLanguageExtensionTests(unittest.TestCase):
    def test_extension_exposes_and_persists_generic_language_controls(self) -> None:
        project_root = Path(__file__).resolve().parents[2]
        html = (project_root / "extension" / "popup.html").read_text(encoding="utf-8")
        popup = (project_root / "extension" / "popup.js").read_text(encoding="utf-8")
        background = (project_root / "extension" / "background.js").read_text(encoding="utf-8")

        self.assertIn('id="selectiveLanguageEnabled"', html)
        self.assertIn('id="selectiveSourceLanguage"', html)
        self.assertIn('id="selectiveOutputLanguage"', html)
        self.assertIn("getSelectiveLanguageSettings()", popup)
        self.assertIn("languageSettings,", popup)
        self.assertGreaterEqual(background.count("selective_language_enabled"), 2)
        self.assertIn("state._selectiveSourceLanguage", background)
        self.assertIn("state._selectiveOutputLanguage", background)
        self.assertIn("autoLanguage", background)


if __name__ == "__main__":
    unittest.main()
