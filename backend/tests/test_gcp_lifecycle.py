"""GCP 무료 크레딧 수명·동기화 API 회귀 테스트."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def test_gcp_status_and_lifecycle_live_sync_update(tmp_path: Path, monkeypatch) -> None:
    lifecycle_file = tmp_path / "gcp_lifecycle.json"
    cred_file = tmp_path / "adc.json"
    cred_file.write_text('{"type": "authorized_user"}', encoding="utf-8")

    monkeypatch.setattr(
        type(settings),
        "gcp_lifecycle_path",
        property(lambda _self: lifecycle_file),
    )
    monkeypatch.setattr(settings, "google_cloud_translation_project", "project-315ba820-5cae-400a-924")
    monkeypatch.setattr(settings, "google_cloud_translation_credentials", str(cred_file))

    client = TestClient(app, client=("127.0.0.1", 50000))

    initial = client.get("/api/gcp/status")
    assert initial.status_code == 200
    body = initial.json()
    assert body["credentials"]["auth_mode"] == "gcp_adc"
    assert body["credentials"]["nmt_available"] is True
    assert body["credentials"]["nmt_project"] == "project-315ba820-5cae-400a-924"
    assert body["lifecycle"]["project_label"] == "project-315ba820-5cae-400a-924"
    assert body["lifecycle"]["is_live_synced"] is False
    assert body["lifecycle"]["days_remaining"] is None

    # 실시간 Billing Credits 스냅샷 동기화
    with patch("app.services.gcp_lifecycle.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = date(2026, 11, 26)
        mock_dt.now.return_value.isoformat.return_value = "2026-11-26T06:00:00+00:00"
        updated = client.put(
            "/api/gcp/lifecycle",
            json={
                "billing_account_id": "01AAAA-BBBBBB-CCCCCC",
                "billing_console_url": "https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits/all?project=project-315ba820-5cae-400a-924",
                "trial_end_date": "2027-02-24",
                "currency_code": "JPY",
                "synced_credit_name": "Welcome credit",
                "synced_status_text": "Available",
                "synced_original_amount": 49124.0,
                "synced_remaining_amount": 47462.0,
                "synced_percent_remaining": 97.0,
                "last_synced_at": "2026-11-26T06:00:00Z",
                "cancel_checklist_done": ["open_billing"],
            },
            headers={"Origin": "chrome-extension://" + "a" * 32},
        )
    assert updated.status_code == 200
    u_data = updated.json()["lifecycle"]
    assert u_data["is_live_synced"] is True
    assert u_data["display_remaining_formatted"] == "¥47,462"
    assert u_data["display_original_formatted"] == "¥49,124"
    assert u_data["display_spent_formatted"] == "¥1,662"
    assert u_data["remaining_percent"] == 97.0
    assert u_data["days_remaining"] == 90
    assert u_data["cancel_checklist_done"] == ["open_billing"]
    assert "01AAAA-BBBBBB-CCCCCC/credits/all" in u_data["lifecycle_links"]["credits_url"]
