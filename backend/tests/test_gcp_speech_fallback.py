"""GCP Cloud Speech 크레딧 하한선 자동 로컬 MLX 전환 회귀 테스트."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.gcp_lifecycle import (
    compute_lifecycle_status,
    evaluate_gcp_speech_credit_guard,
    record_gcp_speech_usage,
    record_gcp_translation_usage,
    update_lifecycle,
)
from app.services.pipeline_stages.stt_stage import _create_stt_engine
from app.services.stt.google_cloud_speech import GoogleCloudSpeechEngine
from app.services.stt.whisper_mlx import WhisperMLXEngine


def test_gcp_speech_usage_tracking_and_credit_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        type(settings), "gcp_lifecycle_path", property(lambda _self: tmp_path / "gcp_lifecycle.json")
    )
    update_lifecycle({
        "credit_budget_usd": 100.0,
        "trial_end_date": "2026-12-31",
    })

    # 정상 상태에서는 Cloud Speech 허용
    allow, reason = evaluate_gcp_speech_credit_guard(
        min_credit_percent=15.0,
        min_days_remaining=3,
        today=date(2026, 12, 1),
    )
    assert allow is True
    assert reason == ""

    # 86달러 상당의 오디오 사용 누적 → 잔여 14% <= 15% 안전선
    record_gcp_speech_usage(86.0 / 0.016 * 60.0)
    status = compute_lifecycle_status(today=date(2026, 12, 1))
    assert status["remaining_percent"] == pytest.approx(14.0, abs=0.2)

    allow, reason = evaluate_gcp_speech_credit_guard(
        min_credit_percent=15.0,
        min_days_remaining=3,
        today=date(2026, 12, 1),
    )
    assert allow is False
    assert "안전선" in reason

    # 실시간 탭 동기화로 잔여 50% 확인 시 speech_spent_since_sync_usd 초기화
    update_lifecycle({
        "synced_original_amount": 300.0,
        "synced_remaining_amount": 150.0,
        "synced_percent_remaining": 50.0,
        "last_synced_at": "2026-12-02T00:00:00Z",
    })
    allow, _ = evaluate_gcp_speech_credit_guard(
        min_credit_percent=15.0,
        min_days_remaining=3,
        today=date(2026, 12, 2),
    )
    assert allow is True

    # 만료 D-2 임박 시 잔여 크레딧이 충분해도 로컬 MLX로 자동 전환
    allow, reason = evaluate_gcp_speech_credit_guard(
        min_credit_percent=15.0,
        min_days_remaining=3,
        today=date(2026, 12, 29),
    )
    assert allow is False
    assert "D-2" in reason


def test_create_stt_engine_auto_switches_to_mlx_on_low_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        type(settings), "gcp_lifecycle_path", property(lambda _self: tmp_path / "gcp_lifecycle.json")
    )
    monkeypatch.setattr(settings, "cloud_only", False)
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "allow_gcp_free_trial_speech", True)
    monkeypatch.setattr(settings, "gcp_speech_auto_fallback_enabled", True)
    monkeypatch.setattr(settings, "gcp_speech_min_credit_percent", 20.0)
    monkeypatch.setattr(settings, "gcp_speech_min_days_remaining", 3)

    cred_file = tmp_path / "adc.json"
    cred_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(settings, "google_cloud_speech_credentials", str(cred_file))
    monkeypatch.setattr(settings, "google_cloud_speech_project", "demo-proj")

    update_lifecycle({
        "synced_original_amount": 300.0,
        "synced_remaining_amount": 180.0,
        "synced_percent_remaining": 60.0,
        "last_synced_at": "2026-11-29T00:00:00Z",
    })
    healthy_engine = _create_stt_engine({"stt_engine": "google_cloud_speech"})
    assert isinstance(healthy_engine, GoogleCloudSpeechEngine)

    update_lifecycle({
        "synced_original_amount": 300.0,
        "synced_remaining_amount": 45.0,
        "synced_percent_remaining": 15.0,
        "last_synced_at": "2026-11-29T01:00:00Z",
    })
    fallback_engine = _create_stt_engine({"stt_engine": "google_cloud_speech"})
    assert isinstance(fallback_engine, WhisperMLXEngine)


def test_config_api_updates_and_exposes_gcp_speech_fallback_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        type(settings), "gcp_lifecycle_path", property(lambda _self: tmp_path / "gcp_lifecycle.json")
    )
    monkeypatch.setattr(settings, "cloud_only", False)
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "gcp_speech_auto_fallback_enabled", True)
    monkeypatch.setattr(settings, "gcp_speech_min_credit_percent", 15.0)
    monkeypatch.setattr(settings, "gcp_speech_min_days_remaining", 3)
    monkeypatch.setattr("app.config._RUNTIME_CONFIG_PATH", tmp_path / "runtime_config.json")

    update_lifecycle({
        "synced_original_amount": 300.0,
        "synced_remaining_amount": 30.0,
        "synced_percent_remaining": 10.0,
        "last_synced_at": "2026-11-29T01:00:00Z",
    })

    client = TestClient(app, client=("127.0.0.1", 50000))
    origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    resp = client.put(
        "/api/config",
        json={
            "gcp_speech_auto_fallback_enabled": True,
            "gcp_speech_min_credit_percent": 20.0,
            "gcp_speech_min_days_remaining": 5,
        },
        headers={"origin": origin},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["gcp_speech_auto_fallback_enabled"] is True
    assert body["gcp_speech_min_credit_percent"] == 20.0
    assert body["gcp_speech_min_days_remaining"] == 5
    assert body["gcp_speech_credit_guard_active"] is True
    assert "안전선" in body["gcp_speech_credit_guard_reason"]


def test_gcp_translation_usage_ledger_pricing_and_sync_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        type(settings), "gcp_lifecycle_path", property(lambda _self: tmp_path / "gcp_lifecycle.json")
    )
    update_lifecycle({"credit_budget_usd": 300.0})

    # 1) general/translation-llm: 입력 $10/1M + 출력 $10/1M → 각 100,000자 = $2.00
    record_gcp_translation_usage(
        100_000,
        100_000,
        model="general/translation-llm",
        adaptive=False,
        today=date(2026, 11, 29),
    )
    status = compute_lifecycle_status(today=date(2026, 11, 29))
    assert status["tracked_translation_spent_usd"] == pytest.approx(2.0, abs=1e-4)
    assert status["remaining_credit_usd"] == pytest.approx(298.0, abs=0.01)
    assert status["tracked_translation_input_chars"] == 100_000
    assert status["tracked_translation_output_chars"] == 100_000

    # 2) Adaptive MT: 입력 $25/1M + 출력 $25/1M → 각 40,000자 = $2.00 (누적 $4.00)
    record_gcp_translation_usage(
        40_000,
        40_000,
        model="general/translation-llm",
        adaptive=True,
        today=date(2026, 11, 29),
    )
    status = compute_lifecycle_status(today=date(2026, 11, 29))
    assert status["tracked_translation_spent_usd"] == pytest.approx(4.0, abs=1e-4)
    assert status["remaining_credit_usd"] == pytest.approx(296.0, abs=0.01)

    # 3) general/nmt: 월 첫 500,000자 무료, 초과 100,000자만 $20/1M = $2.00 (누적 $6.00)
    record_gcp_translation_usage(
        600_000,
        600_000,
        model="general/nmt",
        adaptive=False,
        today=date(2026, 11, 29),
    )
    status = compute_lifecycle_status(today=date(2026, 11, 29))
    assert status["tracked_translation_spent_usd"] == pytest.approx(6.0, abs=1e-4)
    assert status["remaining_credit_usd"] == pytest.approx(294.0, abs=0.01)

    # 4) 실시간 동기화 후에는 translation_spent_since_sync_usd 초기화
    update_lifecycle({
        "synced_original_amount": 300.0,
        "synced_remaining_amount": 250.0,
        "synced_percent_remaining": 83.3,
        "last_synced_at": "2026-11-29T06:00:00Z",
    })
    status = compute_lifecycle_status(today=date(2026, 11, 29))
    assert status["translation_spent_since_sync_usd"] == 0.0
    assert status["remaining_percent"] == pytest.approx(83.3, abs=0.1)
