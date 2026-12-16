"""단일 GCP 무료 크레딧·만료일 추적 및 실시간 크레딧 동기화 상태 관리."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from ..config import settings
from ..utils.files import atomic_write_text

logger = logging.getLogger(__name__)

_lock = threading.RLock()

_BILLING_ACCOUNT_RE = re.compile(
    r"/billing/([0-9A-Z]{6}-[0-9A-Z]{6}-[0-9A-Z]{6})",
    re.IGNORECASE,
)
_DEFAULT_CURRENCY_SYMBOLS = {
    "USD": "$",
    "JPY": "¥",
    "KRW": "₩",
    "EUR": "€",
}
_ZERO_DECIMAL_CURRENCIES = {"JPY", "KRW"}


def _default_lifecycle() -> dict[str, Any]:
    default_label = (
        settings.google_cloud_translation_project.strip()
        or "Jimaku GCP 무료 크레딧"
    )
    return {
        "project_label": default_label,
        "trial_start_date": "",
        "trial_end_date": "",
        "credit_budget_usd": 300.0,
        "manual_spent_offset_usd": 0.0,
        "billing_console_url": "https://console.cloud.google.com/billing",
        "billing_account_id": "",
        "currency_code": "JPY",
        "currency_symbol": "¥",
        "synced_credit_name": "",
        "synced_status_text": "",
        "synced_original_amount": None,
        "synced_remaining_amount": None,
        "synced_percent_remaining": None,
        "last_synced_at": "",
        "tracked_speech_spent_usd": 0.0,
        "speech_spent_since_sync_usd": 0.0,
        "tracked_translation_spent_usd": 0.0,
        "translation_spent_since_sync_usd": 0.0,
        "tracked_translation_input_chars": 0,
        "tracked_translation_output_chars": 0,
        "tracked_translation_requests": 0,
        "nmt_free_month": "",
        "nmt_monthly_chars": 0,
        "cancel_checklist_done": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def load_lifecycle() -> dict[str, Any]:
    """저장된 GCP 수명·크레딧 동기화 상태를 읽습니다."""
    path = settings.gcp_lifecycle_path
    with _lock:
        base = _default_lifecycle()
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    base.update(loaded)
                else:
                    _preserve_corrupt_file(path, "JSON 객체가 아닙니다")
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                _preserve_corrupt_file(path, str(exc))
            except OSError as exc:
                logger.warning("gcp_lifecycle.json 읽기 실패: %s", exc)
        return base


def _preserve_corrupt_file(path: Any, reason: str) -> None:
    """깨진 원장을 지우지 않고 옮겨 둡니다.

    기본값으로 이어 쓰면 누적 사용액과 NMT 무료 구간 기록이 덮어써집니다.
    """
    backup = path.with_name(f"{path.name}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
    try:
        os.replace(path, backup)
    except OSError as exc:
        logger.warning("gcp_lifecycle.json 이 손상됐지만 보존하지 못했습니다(%s): %s", reason, exc)
        return
    logger.warning(
        "gcp_lifecycle.json 이 손상돼 %s 로 옮기고 기본값으로 시작합니다. "
        "누적 사용액은 이 파일에서 확인하세요: %s",
        backup.name,
        reason,
    )


def _save_lifecycle(data: dict[str, Any]) -> dict[str, Any]:
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = settings.gcp_lifecycle_path
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return data


_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def validate_lifecycle_dates(patch: dict[str, Any]) -> None:
    """만료일 형식이 틀리면 ValueError 를 던집니다.

    잘못된 값이 저장되면 남은 일수를 계산하지 못해 만료일 가드가 조용히 꺼집니다.
    빈 문자열은 값을 지우는 동작이라 허용합니다.
    """
    for key in ("trial_start_date", "trial_end_date"):
        value = patch.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        try:
            if not _DATE_ONLY_RE.fullmatch(text):
                raise ValueError(text)
            date.fromisoformat(text)
        except ValueError:
            raise ValueError(
                f"날짜 형식이 올바르지 않습니다 ({key}): YYYY-MM-DD 형식의 실제 날짜를 입력하세요."
            ) from None
    synced = patch.get("last_synced_at")
    if synced is not None and str(synced).strip():
        try:
            datetime.fromisoformat(str(synced).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(
                "동기화 시각 형식이 올바르지 않습니다 (last_synced_at): ISO 8601 형식이어야 합니다."
            ) from None


def update_lifecycle(patch: dict[str, Any]) -> dict[str, Any]:
    """GCP 수명·크레딧 스냅샷 필드를 원자적으로 갱신합니다."""
    validate_lifecycle_dates(patch)
    with _lock:
        current = load_lifecycle()
        for key in (
            "project_label",
            "trial_start_date",
            "trial_end_date",
            "credit_budget_usd",
            "manual_spent_offset_usd",
            "billing_account_id",
            "currency_code",
            "currency_symbol",
            "synced_credit_name",
            "synced_status_text",
            "last_synced_at",
            "cancel_checklist_done",
        ):
            if key in patch and patch[key] is not None:
                current[key] = patch[key]
        for nullable_key in (
            "synced_original_amount",
            "synced_remaining_amount",
            "synced_percent_remaining",
        ):
            if nullable_key in patch:
                current[nullable_key] = patch[nullable_key]
        if (
            patch.get("last_synced_at")
            and patch.get("synced_remaining_amount") is not None
        ):
            current["speech_spent_since_sync_usd"] = 0.0
            current["translation_spent_since_sync_usd"] = 0.0
        if "currency_code" in patch and patch["currency_code"] is not None:
            normalized_code = str(patch["currency_code"]).strip().upper() or "USD"
            current["currency_code"] = normalized_code
            if patch.get("currency_symbol") is None and normalized_code in _DEFAULT_CURRENCY_SYMBOLS:
                current["currency_symbol"] = _DEFAULT_CURRENCY_SYMBOLS[normalized_code]
        if "billing_console_url" in patch and patch["billing_console_url"] is not None:
            current["billing_console_url"] = (
                str(patch["billing_console_url"]).strip()
                or "https://console.cloud.google.com/billing"
            )
        _save_lifecycle(current)
        return copy.deepcopy(current)


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        logger.warning("GCP 날짜 값을 해석하지 못해 만료일 가드가 꺼집니다: %r", raw)
        return None


def _extract_billing_context(data: dict[str, Any]) -> tuple[str, str, str]:
    """결제 콘솔 URL에서 결제 계정 ID와 authuser/project 쿼리를 추출합니다."""
    billing_url = (
        str(data.get("billing_console_url") or "").strip()
        or "https://console.cloud.google.com/billing"
    )
    acct = str(data.get("billing_account_id") or "").strip()
    if not acct:
        match = _BILLING_ACCOUNT_RE.search(billing_url)
        if match:
            acct = match.group(1).upper()

    parsed = urlparse(billing_url)
    qs = parse_qs(parsed.query)
    kept_params: list[tuple[str, str]] = []
    for key in ("authuser", "project"):
        values = qs.get(key)
        if values and str(values[0]).strip():
            kept_params.append((key, str(values[0]).strip()))
    query_suffix = f"?{urlencode(kept_params)}" if kept_params else ""
    return acct, query_suffix, billing_url


def _build_lifecycle_links(data: dict[str, Any]) -> dict[str, str]:
    """계정별 동적 URL이 반영된 GCP 크레딧·결제 콘솔 링크를 생성합니다."""
    acct, query_suffix, billing_url = _extract_billing_context(data)
    parsed = urlparse(billing_url)
    is_default_billing = parsed.path.rstrip("/") in ("", "/billing")

    if acct and is_default_billing:
        credits_url = f"https://console.cloud.google.com/billing/{acct}/credits/all{query_suffix}"
    else:
        credits_url = billing_url

    cost_breakdown_url = (
        f"https://console.cloud.google.com/billing/{acct}/reports/cost-breakdown{query_suffix}"
        if acct
        else f"https://console.cloud.google.com/billing{query_suffix}"
    )
    linked_projects_url = (
        f"https://console.cloud.google.com/billing/{acct}/projects{query_suffix}"
        if acct
        else f"https://console.cloud.google.com/billing/projects{query_suffix}"
    )
    manage_billing_url = (
        f"https://console.cloud.google.com/billing/{acct}/manage{query_suffix}"
        if acct
        else f"https://console.cloud.google.com/billing/manage{query_suffix}"
    )

    return {
        "signup_url": "https://cloud.google.com/free",
        "credits_url": credits_url,
        "cost_breakdown_url": cost_breakdown_url,
        "linked_projects_url": linked_projects_url,
        "manage_billing_url": manage_billing_url,
        "credentials_url": f"https://console.cloud.google.com/apis/credentials{query_suffix}",
    }


def _build_checklist_steps(links: dict[str, str]) -> list[dict[str, str]]:
    """계정별 동적 URL이 반영된 해지·과금 방지 체크리스트를 생성합니다."""
    return [
        {
            "id": "open_billing",
            "title": "GCP 크레딧·결제(Billing) 콘솔 확인",
            "desc": "무료 크레딧이 연결된 결제 계정의 남은 금액과 만료일을 확인합니다.",
            "url": links["credits_url"],
        },
        {
            "id": "unlink_projects",
            "title": "프로젝트 결제 연결 해제",
            "desc": "결제 계정에 연결된 프로젝트에서 [결제 사용 중지]를 실행해 추가 과금을 차단합니다.",
            "url": links["linked_projects_url"],
        },
        {
            "id": "disable_billing_or_close",
            "title": "결제 계정 닫기 (계정 관리)",
            "desc": "자동 유료 전환을 원치 않으면 [계정 관리]에서 결제 계정을 닫습니다.",
            "url": links["manage_billing_url"],
        },
        {
            "id": "revoke_unused_keys",
            "title": "미사용 API 키 / 서비스 계정 키 정리",
            "desc": "더 이상 사용하지 않는 인증 정보나 키를 GCP 콘솔에서 정리합니다.",
            "url": links["credentials_url"],
        },
    ]


def _format_amount(amount: float, symbol: str = "$", code: str = "USD") -> str:
    """통화 코드에 맞게 금액을 포맷팅합니다(JPY/KRW 정수, USD/EUR 소수 2자리)."""
    code_upper = (code or "USD").strip().upper() or "USD"
    sym = (symbol or "").strip() or _DEFAULT_CURRENCY_SYMBOLS.get(code_upper, "$")
    val = float(amount)
    sign = "-" if val < 0 else ""
    abs_val = abs(val)
    if code_upper in _ZERO_DECIMAL_CURRENCIES:
        return f"{sign}{sym}{round(abs_val):,}"
    return f"{sign}{sym}{abs_val:,.2f}"


def _resolve_display_metrics(
    data: dict[str, Any],
    *,
    budget_usd: float,
    total_spent_usd: float,
    remaining_usd: float,
) -> dict[str, Any]:
    """실시간 동기화 여부 및 다중 통화 표시 필드를 계산합니다."""
    is_live_synced = bool(
        data.get("last_synced_at") and data.get("synced_remaining_amount") is not None
    )
    if is_live_synced:
        code = str(data.get("currency_code") or "USD").strip().upper() or "USD"
        symbol = (
            str(data.get("currency_symbol") or "").strip()
            or _DEFAULT_CURRENCY_SYMBOLS.get(code, "$")
        )
        remaining_val = max(0.0, float(data.get("synced_remaining_amount") or 0.0))
        orig_raw = data.get("synced_original_amount")
        original_val = max(0.0, float(orig_raw)) if orig_raw is not None else remaining_val
        spent_val = max(0.0, original_val - remaining_val)
        pct_raw = data.get("synced_percent_remaining")
        if pct_raw is not None:
            base_remaining_percent = max(0.0, min(100.0, float(pct_raw)))
        elif original_val > 0:
            base_remaining_percent = max(0.0, min(100.0, (remaining_val / original_val) * 100.0))
        else:
            base_remaining_percent = 0.0
        speech_since_sync_usd = max(0.0, float(data.get("speech_spent_since_sync_usd") or 0.0))
        translation_since_sync_usd = max(
            0.0, float(data.get("translation_spent_since_sync_usd") or 0.0)
        )
        spent_since_sync_usd = speech_since_sync_usd + translation_since_sync_usd
        delta_pct = (spent_since_sync_usd / budget_usd) * 100.0 if budget_usd > 0 else 0.0
        remaining_percent = round(max(0.0, min(100.0, base_remaining_percent - delta_pct)), 1)
    else:
        code = "USD"
        symbol = "$"
        remaining_val = remaining_usd
        original_val = budget_usd
        spent_val = total_spent_usd
        remaining_percent = (
            round(max(0.0, min(100.0, (remaining_usd / budget_usd) * 100.0)), 1)
            if budget_usd > 0
            else 0.0
        )

    return {
        "is_live_synced": is_live_synced,
        "display_currency_code": code,
        "display_currency_symbol": symbol,
        "display_remaining_formatted": _format_amount(remaining_val, symbol, code),
        "display_original_formatted": _format_amount(original_val, symbol, code),
        "display_spent_formatted": _format_amount(spent_val, symbol, code),
        "remaining_percent": remaining_percent,
    }


def compute_lifecycle_status(
    *,
    tracked_spent_usd: float = 0.0,
    today: date | None = None,
) -> dict[str, Any]:
    """현재 GCP 무료 체험 수명·잔여 크레딧·체크리스트 상태를 계산해 반환합니다."""
    data = load_lifecycle()
    now_date = today or datetime.now().date()
    start_day = _parse_iso_date(data.get("trial_start_date"))
    end_day = _parse_iso_date(data.get("trial_end_date"))

    days_remaining: int | None = None
    if end_day is not None:
        days_remaining = (end_day - now_date).days

    total_days: int | None = None
    if start_day is not None and end_day is not None and end_day >= start_day:
        total_days = (end_day - start_day).days

    budget = max(0.0, float(data.get("credit_budget_usd") or 0.0))
    manual_offset = max(0.0, float(data.get("manual_spent_offset_usd") or 0.0))
    tracked_speech_spent = max(0.0, float(data.get("tracked_speech_spent_usd") or 0.0))
    tracked_translation_spent = max(0.0, float(data.get("tracked_translation_spent_usd") or 0.0))
    effective_tracked_spent = (
        float(tracked_spent_usd) + tracked_speech_spent + tracked_translation_spent
    )
    total_spent = round(effective_tracked_spent + manual_offset, 4)
    remaining_usd = round(max(0.0, budget - total_spent), 2)

    if days_remaining is not None and days_remaining < 0:
        phase = "expired"
    elif days_remaining is not None and days_remaining <= 3:
        phase = "urgent"
    elif days_remaining is not None and days_remaining <= 7:
        phase = "warning"
    else:
        phase = "healthy"

    acct, _, _ = _extract_billing_context(data)
    links = _build_lifecycle_links(data)
    display_metrics = _resolve_display_metrics(
        data,
        budget_usd=budget,
        total_spent_usd=total_spent,
        remaining_usd=remaining_usd,
    )

    safe = copy.deepcopy(data)
    safe["billing_account_id"] = acct
    safe["days_remaining"] = days_remaining
    safe["total_days"] = total_days
    safe["phase"] = phase
    safe["tracked_spent_usd"] = round(effective_tracked_spent, 4)
    safe["total_spent_usd"] = total_spent
    safe["remaining_credit_usd"] = remaining_usd
    safe["lifecycle_links"] = links
    safe.update(display_metrics)
    safe["checklist_steps"] = _build_checklist_steps(links)
    return safe


DEFAULT_GCP_SPEECH_RATE_PER_MINUTE_USD = 0.016
# Google Cloud Translation v3 공식 단가 (USD / 100만 글자)
GCP_TRANSLATION_LLM_INPUT_PER_M = 10.0
GCP_TRANSLATION_LLM_OUTPUT_PER_M = 10.0
GCP_ADAPTIVE_MT_INPUT_PER_M = 25.0
GCP_ADAPTIVE_MT_OUTPUT_PER_M = 25.0
GCP_NMT_INPUT_PER_M = 20.0
GCP_NMT_MONTHLY_FREE_CHARS = 500_000


def record_gcp_translation_usage(
    input_chars: int,
    output_chars: int,
    *,
    model: str = "general/translation-llm",
    adaptive: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Google Cloud Translation v3 입·출력 글자 수를 추정 USD 비용으로 누적 기록합니다."""
    in_chars = max(0, int(input_chars or 0))
    out_chars = max(0, int(output_chars or 0))
    if in_chars == 0 and out_chars == 0:
        return load_lifecycle()

    now_date = today or datetime.now().date()
    month_key = f"{now_date.year:04d}-{now_date.month:02d}"

    with _lock:
        current = load_lifecycle()
        if adaptive:
            cost_usd = (
                (in_chars / 1_000_000.0) * GCP_ADAPTIVE_MT_INPUT_PER_M
                + (out_chars / 1_000_000.0) * GCP_ADAPTIVE_MT_OUTPUT_PER_M
            )
        elif (model or "").strip() == "general/nmt":
            prev_month = str(current.get("nmt_free_month") or "")
            prev_chars = int(current.get("nmt_monthly_chars") or 0) if prev_month == month_key else 0
            new_total = prev_chars + in_chars
            free_remaining = max(0, GCP_NMT_MONTHLY_FREE_CHARS - prev_chars)
            billable_chars = max(0, in_chars - free_remaining)
            cost_usd = (billable_chars / 1_000_000.0) * GCP_NMT_INPUT_PER_M
            current["nmt_free_month"] = month_key
            current["nmt_monthly_chars"] = new_total
        else:
            cost_usd = (
                (in_chars / 1_000_000.0) * GCP_TRANSLATION_LLM_INPUT_PER_M
                + (out_chars / 1_000_000.0) * GCP_TRANSLATION_LLM_OUTPUT_PER_M
            )

        current["tracked_translation_spent_usd"] = round(
            max(0.0, float(current.get("tracked_translation_spent_usd") or 0.0)) + cost_usd,
            6,
        )
        current["translation_spent_since_sync_usd"] = round(
            max(0.0, float(current.get("translation_spent_since_sync_usd") or 0.0)) + cost_usd,
            6,
        )
        current["tracked_translation_input_chars"] = (
            max(0, int(current.get("tracked_translation_input_chars") or 0)) + in_chars
        )
        current["tracked_translation_output_chars"] = (
            max(0, int(current.get("tracked_translation_output_chars") or 0)) + out_chars
        )
        current["tracked_translation_requests"] = (
            max(0, int(current.get("tracked_translation_requests") or 0)) + 1
        )
        _save_lifecycle(current)
        return copy.deepcopy(current)


def record_gcp_speech_usage(
    audio_seconds: float,
    *,
    rate_per_minute_usd: float = DEFAULT_GCP_SPEECH_RATE_PER_MINUTE_USD,
) -> dict[str, Any]:
    """Google Cloud Speech 처리 길이를 추정 USD 비용으로 누적 기록합니다."""
    seconds = max(0.0, float(audio_seconds or 0.0))
    if seconds <= 0.0:
        return load_lifecycle()
    cost_usd = (seconds / 60.0) * max(0.0, float(rate_per_minute_usd))
    with _lock:
        current = load_lifecycle()
        current["tracked_speech_spent_usd"] = round(
            max(0.0, float(current.get("tracked_speech_spent_usd") or 0.0)) + cost_usd,
            4,
        )
        current["speech_spent_since_sync_usd"] = round(
            max(0.0, float(current.get("speech_spent_since_sync_usd") or 0.0)) + cost_usd,
            4,
        )
        _save_lifecycle(current)
        return copy.deepcopy(current)


# 가드 사유 문구의 꼬리입니다. 사유를 만드는 쪽과 꼬리를 떼는 쪽이 이 상수 하나를 씁니다.
GUARD_LOCAL_SWITCH_TAIL = "로컬 MLX로 자동 전환됩니다."
_GUARD_LOCAL_SWITCH_TAIL_RE = re.compile(
    r"\s*(?:으로|이라|라|되어)?\s*" + re.escape(GUARD_LOCAL_SWITCH_TAIL.rstrip(".")) + r"\.?\s*$"
)


def strip_local_switch_tail(reason: str) -> str:
    """가드 사유에서 "로컬로 전환" 꼬리를 떼고 멈춘 이유만 돌려줍니다."""
    return _GUARD_LOCAL_SWITCH_TAIL_RE.sub("", (reason or "").strip()).strip()


def evaluate_gcp_speech_credit_guard(
    *,
    min_credit_percent: float = 15.0,
    min_days_remaining: int = 3,
    today: date | None = None,
) -> tuple[bool, str]:
    """GCP 크레딧 잔여 비율·만료일을 확인해 Cloud Speech 사용 가능 여부를 반환합니다."""
    status = compute_lifecycle_status(today=today)
    days_remaining = status.get("days_remaining")
    remaining_percent = float(status.get("remaining_percent") or 0.0)
    floor_pct = max(0.0, min(95.0, float(min_credit_percent)))
    floor_days = max(0, int(min_days_remaining))

    if days_remaining is not None and days_remaining <= floor_days:
        if days_remaining < 0:
            return False, f"GCP 무료 체험이 만료되어 {GUARD_LOCAL_SWITCH_TAIL}"
        return (
            False,
            f"GCP 무료 체험 만료 임박(D-{days_remaining})으로 {GUARD_LOCAL_SWITCH_TAIL}",
        )

    if remaining_percent <= floor_pct:
        return (
            False,
            f"GCP 잔여 크레딧({remaining_percent:.1f}%)이 안전선({floor_pct:.0f}%) 이하라 {GUARD_LOCAL_SWITCH_TAIL}",
        )

    return True, ""
