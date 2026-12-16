"""백엔드 테스트 공통 격리 픽스처."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.config import Settings, settings

# 개발 장비의 backend/.env, 런타임 설정, opencode_go.env 에 따라 테스트 결과가
# 달라지지 않게 코드 기본값으로 고정하는 엔진·과금 설정입니다.
_PINNED_SETTING_NAMES = (
    "cloud_only",
    "ai_enabled",
    "stt_engine",
    "allow_gcp_free_trial_speech",
    "google_cloud_speech_project",
    "google_cloud_speech_credentials",
    "translation_engine",
    "google_cloud_translation_project",
    "google_cloud_translation_credentials",
    "google_cloud_translation_model",
    "google_cloud_translation_location",
    "google_cloud_translation_adaptive_glossary",
    "opencode_go_api_key",
    "opencode_go_base_url",
    "review_engine",
    "ai_model_downloads_enabled",
)

# ai_enabled=False 일 때 enforce_ai_safety 가 import 시점에 끄는 설정입니다.
# CLOUD_ONLY 환경에서 import 된 값이 남지 않도록 같은 값으로 고정합니다.
_AI_OFF_SETTINGS = {
    "auto_pipeline_enabled": False,
    "review_enabled": False,
    "vad_enabled": False,
    "demucs_enabled": False,
    "stt_rescue_initial_gap": False,
    "stt_gap_rescue_enabled": False,
}


@pytest.fixture(autouse=True)
def _isolate_engine_settings(monkeypatch: pytest.MonkeyPatch):
    """엔진·과금 설정을 코드 기본값으로 고정하고, 테스트가 끝나면 원래 값으로 되돌립니다."""
    names = (*_PINNED_SETTING_NAMES, *_AI_OFF_SETTINGS)
    # 테스트가 Settings() 를 새로 만들 때도 환경 변수가 새어 들지 않게 합니다.
    for name in _PINNED_SETTING_NAMES:
        monkeypatch.delenv(name.upper(), raising=False)
    original = {name: getattr(settings, name) for name in names}
    for name in _PINNED_SETTING_NAMES:
        setattr(settings, name, Settings.model_fields[name].default)
    for name, value in _AI_OFF_SETTINGS.items():
        setattr(settings, name, value)
    try:
        yield
    finally:
        for name, value in original.items():
            setattr(settings, name, value)


@pytest.fixture(autouse=True)
def _isolate_gcp_lifecycle_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """테스트 실행 중 실제 backend/data/gcp_lifecycle.json 이 오염되지 않도록 격리합니다."""
    lifecycle_path = tmp_path / "gcp_lifecycle.json"
    monkeypatch.setattr(
        type(settings),
        "gcp_lifecycle_path",
        property(lambda _self, _path=lifecycle_path: _path),
    )


# import 할 때 실제 backend/data 경로로 계산해 둔 상수입니다. (모듈, 이름, 데이터 폴더 기준 상대 경로)
_PRECOMPUTED_DATA_PATHS = (
    ("app.config", "_GDRIVE_CONFIG_PATH", ("gdrive_config.json",)),
    ("app.config", "_RUNTIME_CONFIG_PATH", ("runtime_config.json",)),
    ("app.routers.recording", "_sessions_file", ("sessions.json",)),
    ("app.services.background_job_state", "_STATE_PATH", ("runtime", "background_jobs.json")),
    ("app.services.background_job_state", "_LOCK_PATH", ("runtime", "background_jobs.lock")),
)


@pytest.fixture(autouse=True)
def _isolate_data_dir(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """테스트가 실제 backend/data 를 읽거나 쓰지 않게 데이터 폴더를 임시 폴더로 돌립니다.

    서버가 도는 장비에서 테스트를 돌려도 실제 녹음, 자막, 세션 파일이 바뀌면 안 됩니다.
    테스트의 tmp_path 안에 폴더가 늘지 않도록 별도 임시 폴더를 씁니다.
    """
    data_root = tmp_path_factory.mktemp("jimaku-data").resolve()
    monkeypatch.setattr(
        type(settings),
        "data_dir",
        property(lambda _self, _path=data_root: _path),
    )
    settings.ensure_dirs()
    # 아직 import 되지 않은 모듈은 건드리지 않습니다. 테스트 중에 import 되면 위 설정을 따라갑니다.
    for module_name, attr, parts in _PRECOMPUTED_DATA_PATHS:
        module = sys.modules.get(module_name)
        if module is not None:
            monkeypatch.setattr(module, attr, data_root.joinpath(*parts))
