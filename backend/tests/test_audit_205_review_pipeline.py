"""2.0.5 독립 검토 후속: 치명적 번역 오류 세션의 자동 복구 제외."""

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
from app.services.translation.base import FatalTranslationError


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sub = srt.Subtitle(1, timedelta(seconds=0), timedelta(seconds=1), text)
    path.write_text(srt.compose([sub]), encoding="utf-8")


class FatalTranslationRecoveryTests(unittest.TestCase):
    def _run(self, sessions: dict, root: Path) -> None:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                type(settings), "data_dir", new_callable=PropertyMock, return_value=root,
            ))
            _write(root / "subtitles" / "ko" / "s1.srt", "안녕하세요")
            stack.enter_context(patch.object(
                pipeline, "_get_session_pipeline_config",
                return_value={"src_lang": "ko", "tgt_langs": "ja"},
            ))
            stack.enter_context(patch.object(pipeline, "is_review_pipeline_enabled", return_value=False))
            stack.enter_context(patch.object(pipeline, "set_session_status"))
            stack.enter_context(patch.object(pipeline, "cleanup_ml_memory"))
            stack.enter_context(patch.object(recording, "get_sessions", return_value=sessions))
            stack.enter_context(patch.object(recording, "_save_sessions"))
            stack.enter_context(patch.object(pipeline, "_create_translation_engine", return_value=MagicMock()))
            stack.enter_context(patch.object(pipeline, "_create_translation_fallback_engine", return_value=None))
            stack.enter_context(patch.object(
                pipeline, "translate_srt_file",
                AsyncMock(side_effect=FatalTranslationError("Cloud Translation 인증 실패 (HTTP 403)")),
            ))
            stack.enter_context(patch(
                "app.services.stt.reference_cc_hybrid.apply_reference_cc_hybrid_to_files",
                side_effect=RuntimeError("no cc"),
            ))
            with self.assertRaises(FatalTranslationError):
                asyncio.run(pipeline._run_full_pipeline_impl("s1", root / "s1.wav"))

    def test_fatal_translation_error_blocks_auto_recovery(self) -> None:
        """인증 실패·한도 소진처럼 다시 돌려도 같은 실패는 재시작 자동 복구에서 뺍니다."""
        sessions = {"s1": {"status": "translating"}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run(sessions, root)
            self.assertEqual(sessions["s1"].get("auto_recovery_blocked"), "fatal_translation")
            info = {**sessions["s1"], "status": "error",
                    "detail": "Cloud Translation 인증 실패 (HTTP 403)"}
            self.assertFalse(pipeline._is_recoverable_translation_error(
                info,
                root / "subtitles" / "ko" / "s1.srt",
                root / "subtitles" / "ja" / "s1.srt",
            ))

    def test_manual_retry_clears_block(self) -> None:
        """사용자가 직접 다시 시도한 실행은 시작할 때 표시를 지우고 새로 판단합니다."""
        sessions = {"s1": {"status": "error", "auto_recovery_blocked": "fatal_translation"}}
        cleared: dict[str, object] = {}
        real_update = pipeline._update_session_fields

        def spy(session_id, **fields):
            if "auto_recovery_blocked" in fields and fields["auto_recovery_blocked"] is None:
                cleared["before"] = sessions["s1"].get("auto_recovery_blocked")
            real_update(session_id, **fields)
            if "auto_recovery_blocked" in fields and fields["auto_recovery_blocked"] is None:
                cleared["after"] = sessions["s1"].get("auto_recovery_blocked")

        with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline, "_update_session_fields", spy):
            self._run(sessions, Path(tmp))
        self.assertEqual(cleared, {"before": "fatal_translation", "after": None})


if __name__ == "__main__":
    unittest.main()
