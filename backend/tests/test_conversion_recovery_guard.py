"""외부 SRT 변환의 중복 실행·누락·복구 회귀 검사."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
import srt

from app.services import subtitle_conversion_jobs as jobs


@pytest.fixture
def conversion(monkeypatch):
    # conftest의 임시 data_dir에서만 작업하고 유료·로컬 엔진을 모두 차단합니다.
    monkeypatch.setattr(jobs.settings, "ai_enabled", True)
    monkeypatch.setattr(jobs, "_ACTIVE_TASKS", {})
    monkeypatch.setattr(jobs, "_start_job", Mock())
    monkeypatch.setattr(jobs, "create_translation_engine", Mock(return_value=None))
    monkeypatch.setattr(jobs, "create_translation_fallback_engine", Mock(return_value=None))
    monkeypatch.setattr(jobs, "wait_for_pipeline_resources", AsyncMock())
    translate = AsyncMock(return_value=["一", "二"])
    monkeypatch.setattr(jobs, "translate_text_batch_with_recovery", translate)
    source = (
        "1\n00:00:01,000 --> 00:00:02,000\n하나\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n둘\n"
    ).encode()
    job_id = jobs.create_conversion_job(source, "episode.01.ko.srt", 26)["job_id"]
    jobs._start_job.reset_mock()
    return job_id, translate


@pytest.mark.parametrize("broken", [["一"], ["一", "  "], ["一", "<i></i>"], ["一", "二", "三"]])
def test_bad_batch_does_not_publish_or_replace_checkpoint(conversion, broken):
    job_id, translate = conversion
    translate.return_value = broken
    directory = jobs._job_dir(job_id)
    source = (directory / "source.srt").read_bytes()

    asyncio.run(jobs._run_conversion_job(job_id))

    assert jobs.get_conversion_job(job_id)["status"] == "error"
    assert (directory / "source.srt").read_bytes() == source
    assert not (directory / "ja.partial.srt").exists()
    assert not (directory / "dual.srt").exists()
    assert not list(jobs.settings.subtitles_ja_dir.glob("*.srt"))
    translate.assert_awaited_once()


def test_dotted_episode_name_and_partial_resume_preserve_timeline(conversion):
    job_id, translate = conversion
    directory = jobs._job_dir(job_id)
    (directory / "ja.partial.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n一\n\n", encoding="utf-8"
    )
    previous = jobs.settings.subtitles_ja_dir / "episode.srt"
    previous.write_bytes(b"keep")
    translate.return_value = ["二"]

    asyncio.run(jobs._run_conversion_job(job_id))

    assert translate.await_args.args[1] == ["둘"]
    assert previous.read_bytes() == b"keep"
    result = jobs.get_conversion_job(job_id)
    assert result["status"] == "done"
    assert result["filename"] == "episode.01"
    for language in ("ko", "ja", "dual"):
        path = jobs.settings.data_dir / "subtitles" / language / "episode.01.srt"
        content = path.read_text(encoding="utf-8")
        assert content == result[f"{language}_content"]
        assert [(s.index, s.start.seconds, s.end.seconds) for s in srt.parse(content)] == [
            (1, 1, 2), (2, 3, 4)
        ]


@pytest.mark.parametrize("terminal", ["done", "error"])
def test_late_worker_does_not_restart_terminal_job(conversion, terminal):
    job_id, translate = conversion
    previous = jobs._write_status(job_id, status=terminal)
    asyncio.run(jobs._run_conversion_job(job_id))
    assert jobs.get_conversion_job(job_id, include_result=False) == previous
    translate.assert_not_awaited()


def test_concurrent_workers_translate_only_once(conversion, monkeypatch):
    job_id, translate = conversion
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_first(*args, **kwargs):
        entered.set()
        await release.wait()
        return ["一", "二"]

    async def run_two_workers():
        translate.side_effect = hold_first
        first = asyncio.create_task(jobs._run_conversion_job(job_id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            second = asyncio.create_task(jobs._run_conversion_job(job_id))
            await asyncio.sleep(0)
            assert jobs.get_conversion_job(job_id)["status"] == "running"
        finally:
            release.set()
            await first
        await second

    monkeypatch.setattr(jobs.settings, "pipeline_lock_poll_seconds", 0.01)
    asyncio.run(run_two_workers())
    translate.assert_awaited_once()
    assert jobs.get_conversion_job(job_id)["status"] == "done"


def test_recovery_skips_active_and_misfiled_status(conversion):
    job_id, _ = conversion
    previous = jobs._write_status(job_id, status="running")
    active = Mock()
    active.done.return_value = False
    jobs._ACTIVE_TASKS[job_id] = active
    assert jobs.recover_subtitle_conversion_jobs() == 0
    assert jobs.get_conversion_job(job_id) == previous

    jobs._ACTIVE_TASKS.clear()
    jobs._write_status(job_id, status="error")
    other = jobs._job_dir("a" * 32)
    other.mkdir()
    (other / "status.json").write_text(json.dumps(previous), encoding="utf-8")
    (other / "source.srt").write_text("broken", encoding="utf-8")
    assert jobs.recover_subtitle_conversion_jobs() == 0
    assert jobs.get_conversion_job(job_id)["status"] == "error"
    jobs._start_job.assert_not_called()

    jobs._write_status(job_id, status="waiting")
    assert jobs.recover_subtitle_conversion_jobs() == 1
    jobs._start_job.assert_called_once_with(job_id)


def test_failed_later_batch_preserves_good_checkpoint(conversion, monkeypatch):
    job_id, translate = conversion
    monkeypatch.setattr(jobs, "TRANSLATION_BATCH_SIZE", 1)
    translate.side_effect = [["一"], [" "]]
    asyncio.run(jobs._run_conversion_job(job_id))
    state = jobs.get_conversion_job(job_id)
    assert state["status"] == "error"
    assert state["completed_lines"] == 1
    partial = (jobs._job_dir(job_id) / "ja.partial.srt").read_text(encoding="utf-8")
    assert [cue.content for cue in srt.parse(partial)] == ["一"]
    assert translate.await_count == 2


@pytest.mark.parametrize("existing", ["real", "symlink", "broken"])
def test_existing_output_stays_intact_and_new_result_is_downloadable(conversion, existing):
    job_id, translate = conversion
    previous = jobs.settings.subtitles_ko_dir / "episode.01.srt"
    original = jobs.settings.data_dir / "existing.srt"
    if existing == "real":
        previous.write_bytes(b"keep")
    else:
        if existing == "symlink":
            original.write_bytes(b"keep")
        previous.symlink_to(original)

    asyncio.run(jobs._run_conversion_job(job_id))

    result = jobs.get_conversion_job(job_id)
    assert result["status"] == "done"
    assert "기존" in result["detail"]
    assert "하나" in result["ko_content"]
    assert "一" in result["ja_content"]
    assert "둘" in result["dual_content"]
    assert "二" in result["dual_content"]
    if existing != "broken":
        assert previous.read_bytes() == b"keep"
    if existing != "real":
        assert previous.is_symlink()
        assert previous.readlink() == original
    assert not (jobs.settings.subtitles_ja_dir / "episode.01.srt").exists()
    assert not (jobs.settings.data_dir / "subtitles" / "dual" / "episode.01.srt").exists()
    translate.assert_awaited_once()


def test_publication_io_error_keeps_completed_job_downloadable(conversion, monkeypatch):
    job_id, translate = conversion
    monkeypatch.setattr(jobs.os, "link", Mock(side_effect=OSError("unsupported")))

    asyncio.run(jobs._run_conversion_job(job_id))

    result = jobs.get_conversion_job(job_id)
    assert result["status"] == "done"
    assert result["progress"] == 100
    assert "다운로드" in result["detail"]
    assert "동명" not in result["detail"]
    assert "하나" in result["ko_content"]
    assert "一" in result["ja_content"]
    assert "二" in result["dual_content"]
    translate.assert_awaited_once()
