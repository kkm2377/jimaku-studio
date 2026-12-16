"""2.0.5 후속: 테스트가 실제 backend/data 를 읽거나 쓰지 않는지 고정합니다.

서버가 도는 장비에서 테스트를 돌려도 실제 녹음, 자막, 세션 파일이 바뀌면 안 됩니다.
격리는 conftest.py 의 _isolate_data_dir 가 맡습니다.
"""

from __future__ import annotations

from pathlib import Path

from app import config
from app.config import settings
from app.routers import recording
from app.services import background_job_state

_REAL_DATA_DIR = (settings.base_dir / "data").resolve()


def _inside_real_data(path: Path) -> bool:
    return path.resolve().is_relative_to(_REAL_DATA_DIR)


def test_data_dir_is_redirected_during_tests() -> None:
    assert not _inside_real_data(settings.data_dir)
    for derived in (
        settings.recordings_dir,
        settings.recordings_chunks_dir,
        settings.recordings_complete_dir,
        settings.recordings_incomplete_dir,
        settings.subtitles_ko_dir,
        settings.subtitles_ja_dir,
        settings.stt_diagnostics_dir,
        settings.live_translations_dir,
        settings.gcp_lifecycle_path,
    ):
        assert not _inside_real_data(derived), derived


def test_standard_data_folders_exist_in_the_redirected_dir() -> None:
    # 폴더가 있어야 업로드처럼 바로 파일을 쓰는 코드가 테스트에서 그대로 돕니다.
    for folder in (
        settings.recordings_dir,
        settings.recordings_chunks_dir,
        settings.recordings_complete_dir,
        settings.recordings_incomplete_dir,
        settings.subtitles_ko_dir,
        settings.subtitles_ja_dir,
    ):
        assert folder.is_dir(), folder


def test_precomputed_paths_are_redirected_during_tests() -> None:
    # import 할 때 실제 경로로 계산해 둔 상수들입니다.
    for path in (
        recording._sessions_file,
        background_job_state._STATE_PATH,
        background_job_state._LOCK_PATH,
        config._GDRIVE_CONFIG_PATH,
        config._RUNTIME_CONFIG_PATH,
    ):
        assert not _inside_real_data(path), path
