"""Keep tests out of real jobs, model caches, project secrets and settings."""

import pytest

from app.config import Settings, settings


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path_factory):
    for name, field in Settings.model_fields.items():
        monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.setattr(settings, name, field.default)
    monkeypatch.setattr(settings, "data_dir", tmp_path_factory.mktemp("studio-data"))
    monkeypatch.setattr(settings, "ai_model_downloads_enabled", False)
