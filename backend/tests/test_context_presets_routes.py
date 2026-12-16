import asyncio
import json
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest
from fastapi import HTTPException

from app.config import settings
from app.routers.subtitles import get_context_presets, save_context_presets


def test_context_presets_can_be_saved_and_read(tmp_path: Path):
    presets = [{"id": "test", "name": "테스트"}]
    with (
        patch.object(type(settings), "data_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(settings, "gdrive_enabled", False),
    ):
        assert asyncio.run(save_context_presets(presets))["status"] == "saved"
        loaded = asyncio.run(get_context_presets())
    assert [(p["id"], p["name"]) for p in loaded] == [("test", "테스트")]
    assert json.loads((tmp_path / "context_presets.json").read_text()) == loaded


@pytest.fixture
def local_presets(tmp_path, monkeypatch):
    monkeypatch.setattr(type(settings), "data_dir", property(lambda _: tmp_path))
    monkeypatch.setattr(settings, "gdrive_enabled", False)
    return tmp_path / "context_presets.json"


def test_concurrent_clients_keep_each_others_presets(local_presets):
    async def save_both():
        await asyncio.gather(
            save_context_presets([{"id": "a", "name": "한국어", "updatedAt": 10}]),
            save_context_presets([{"id": "b", "name": "일본어", "updatedAt": 11}]),
        )

    asyncio.run(save_both())
    assert {p["id"] for p in asyncio.run(get_context_presets())} == {"a", "b"}


def test_stale_client_cannot_revert_newer_edit_or_delete(local_presets):
    original = {"id": "a", "name": "첫째", "updatedAt": 1}
    removed = {"id": "b", "name": "둘째", "updatedAt": 2}
    asyncio.run(save_context_presets([
        {**original, "contextHint": "수정본", "updatedAt": 3},
        {**removed, "deletedAt": 2},
    ]))
    # 같은 시각에 저장한 항목보다 명시적으로 삭제한 항목을 우선합니다.
    asyncio.run(save_context_presets([original, removed]))
    visible = asyncio.run(get_context_presets())
    assert [(p["id"], p["contextHint"]) for p in visible] == [("a", "수정본")]
    disk = json.loads(local_presets.read_text(encoding="utf-8"))
    assert {p["id"]: p["deletedAt"] for p in disk} == {"a": None, "b": 2}


@pytest.mark.parametrize("content", [b'[{"name":', b'{"not": "a list"}'])
def test_invalid_local_document_is_not_overwritten(local_presets, content):
    local_presets.write_bytes(content)
    with pytest.raises(HTTPException) as error:
        asyncio.run(save_context_presets([{"name": "새 항목", "updatedAt": 3}]))
    assert error.value.status_code == 500
    assert local_presets.read_bytes() == content


def test_corrupt_document_survives_mock_drive_refresh(local_presets, monkeypatch):
    content = b"[bad json"
    local_presets.write_bytes(content)
    monkeypatch.setattr(settings, "gdrive_enabled", True)
    monkeypatch.setattr(settings, "gdrive_folder_id", "test-folder")
    remote = {"presets": [{"id": "a", "name": "원격", "updatedAt": 4}]}
    with patch("app.services.cloud_storage._fetch_drive_json", return_value=remote):
        assert [p["id"] for p in asyncio.run(get_context_presets())] == ["a"]
    assert local_presets.read_bytes() == content


def test_legacy_replace_and_empty_list_still_work(local_presets):
    asyncio.run(save_context_presets([{"id": "a", "name": "첫째", "updatedAt": 4}]))
    reply = asyncio.run(save_context_presets([{"id": "b", "name": "둘째"}]))
    assert reply == {"status": "saved", "count": 1}
    assert [p["id"] for p in asyncio.run(get_context_presets())] == ["b"]
    assert asyncio.run(save_context_presets([])) == {"status": "saved", "count": 0}
    assert asyncio.run(get_context_presets()) == []
