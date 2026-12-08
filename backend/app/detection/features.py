from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

NUMERIC_FEATURES = (
    "log_amount",
    "amount_vs_currency_baseline",
    "hour_sin",
    "hour_cos",
    "weekday_sin",
    "weekday_cos",
    "recent_gateway_transaction_count",
    "recent_gateway_failure_rate",
    "recent_gateway_volume",
    "volume_vs_baseline",
    "repeated_failure_count",
    "current_status_failed",
    "current_status_pending",
)
CATEGORICAL_FEATURES = ("gateway",)
FEATURE_NAMES = NUMERIC_FEATURES + CATEGORICAL_FEATURES
CURRENCY_FALLBACK_BASELINES = {
    "USD": 150.0,
    "EUR": 140.0,
    "GBP": 120.0,
    "INR": 12000.0,
}


class FeatureExtractionError(ValueError):
    pass


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise FeatureExtractionError(
                "occurred_at must be an ISO timestamp"
            ) from exc
    if not isinstance(value, datetime):
        raise FeatureExtractionError("occurred_at must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise FeatureExtractionError("occurred_at must include a timezone")
    return value.astimezone(UTC)


def _amount(value: Any) -> float:
    try:
        amount = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FeatureExtractionError(
            "amount must be a finite non-negative number"
        ) from exc
    if not math.isfinite(amount) or amount < 0:
        raise FeatureExtractionError("amount must be a finite non-negative number")
    return amount


def _value(transaction: Mapping[str, Any], key: str, default: Any = None) -> Any:
    value = transaction.get(key, default)
    return default if value is None else value


def _category(value: Any) -> str:
    return str(value).strip().upper() if value not in (None, "") else "UNKNOWN"


def extract_features(
    transaction: Mapping[str, Any], history: Mapping[str, Any] | None = None
) -> dict[str, float | str]:
    history = history or {}
    amount = _amount(_value(transaction, "amount"))
    occurred_at = _as_datetime(_value(transaction, "occurred_at"))
    currency = _category(_value(transaction, "currency"))
    gateway = _category(_value(transaction, "gateway"))
    status = _category(_value(transaction, "status"))

    recent_start = occurred_at - timedelta(minutes=60)
    volume_start = occurred_at - timedelta(minutes=15)
    gateway_transactions = _prior_transactions(
        history.get("gateway_transactions", ()), occurred_at, recent_start, gateway
    )
    recent_volume_transactions = [
        item
        for item in gateway_transactions
        if _as_datetime(_value(item, "occurred_at")) >= volume_start
    ]
    transaction_id = str(_value(transaction, "transaction_id", ""))
    repeated_transactions = [
        item
        for item in _prior_transactions(
            history.get("txn_id_transactions", ()), occurred_at, recent_start
        )
        if str(_value(item, "transaction_id", "")) == transaction_id
        and _category(_value(item, "status")) == "FAILED"
    ]

    currency_amounts = [
        _amount(value)
        for value in history.get("currency_amounts", ())
        if value is not None and _amount(value) > 0
    ]
    currency_baseline = (
        median(currency_amounts)
        if currency_amounts
        else (CURRENCY_FALLBACK_BASELINES.get(currency, 150.0))
    )
    if currency_baseline <= 0:
        currency_baseline = CURRENCY_FALLBACK_BASELINES.get(currency, 150.0)

    transaction_count = len(gateway_transactions) + 1
    failed_count = sum(
        _category(_value(item, "status")) == "FAILED" for item in gateway_transactions
    ) + int(status == "FAILED")
    recent_volume = amount + sum(
        _amount(_value(item, "amount", 0)) for item in gateway_transactions
    )
    baseline_count = float(history.get("gateway_baseline_count", 10.0))
    if not math.isfinite(baseline_count) or baseline_count < 0:
        raise FeatureExtractionError(
            "gateway_baseline_count must be finite and non-negative"
        )
    baseline_count = max(baseline_count, 5.0)
    current_window_count = len(recent_volume_transactions) + 1
    hour_angle = 2 * math.pi * (occurred_at.hour + occurred_at.minute / 60) / 24
    weekday_angle = 2 * math.pi * occurred_at.weekday() / 7

    values: dict[str, float | str] = {
        "log_amount": math.log1p(amount),
        "amount_vs_currency_baseline": amount / currency_baseline,
        "hour_sin": math.sin(hour_angle),
        "hour_cos": math.cos(hour_angle),
        "weekday_sin": math.sin(weekday_angle),
        "weekday_cos": math.cos(weekday_angle),
        "recent_gateway_transaction_count": float(transaction_count),
        "recent_gateway_failure_rate": failed_count / transaction_count,
        "recent_gateway_volume": math.log1p(recent_volume),
        "volume_vs_baseline": current_window_count / baseline_count,
        "repeated_failure_count": float(
            len(repeated_transactions) + int(status == "FAILED")
        ),
        "current_status_failed": float(status == "FAILED"),
        "current_status_pending": float(status == "PENDING"),
        "gateway": gateway,
    }
    return values


def _prior_transactions(
    records: Sequence[Mapping[str, Any]],
    occurred_at: datetime,
    start_at: datetime,
    gateway: str | None = None,
) -> list[Mapping[str, Any]]:
    prior = []
    for item in records:
        timestamp = _value(item, "occurred_at")
        if timestamp is None:
            continue
        timestamp = _as_datetime(timestamp)
        if not start_at <= timestamp < occurred_at:
            continue
        if gateway is not None and _category(_value(item, "gateway")) != gateway:
            continue
        prior.append(item)
    return prior
