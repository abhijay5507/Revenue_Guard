from __future__ import annotations

import hashlib
import hmac
import json
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.detection.engine import AnomalyDetectionEngine
from backend.app.models.alert import Alert
from backend.app.models.transaction import Transaction
from backend.app.workers.tasks import process_payment_event
from mock.stream_transactions import generate_scenario


def signed(payload: dict, secret: str = "test-secret") -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, signature


def _send_event(client, payload):
    body, signature = signed(payload)
    return client.post(
        "/api/v1/webhooks/payment",
        content=body,
        headers={"X-RevenueGuard-Signature": signature},
    )


def _run_worker_inline(client, monkeypatch):
    def run(event_id):
        monkeypatch.setattr(
            "backend.app.workers.tasks.SessionLocal", client.testing_sessions
        )
        return process_payment_event.apply(args=[event_id]).get()

    monkeypatch.setattr(
        "backend.app.api.routes.webhooks.process_payment_event.delay", run
    )


def _insert_history(
    client,
    *,
    gateway: str,
    occurred_at: datetime,
    count: int,
    status: str = "succeeded",
    transaction_id_prefix: str = "history",
    shared_transaction_id: str | None = None,
):
    with client.testing_sessions() as db:
        for index in range(count):
            prior_time = occurred_at - timedelta(seconds=(count - index) * 20)
            db.add(
                Transaction(
                    event_id=f"evt_{transaction_id_prefix}_{index}",
                    transaction_id=shared_transaction_id
                    or f"txn_{transaction_id_prefix}_{index}",
                    event_type=f"payment.{status}",
                    occurred_at=prior_time,
                    received_at=prior_time,
                    amount=40,
                    currency="USD",
                    status=status,
                    gateway=gateway,
                    raw_payload={},
                )
            )
        db.commit()


def _payload(event_id: str, transaction_id: str, occurred_at: datetime, **values):
    data = {
        "event_id": event_id,
        "transaction_id": transaction_id,
        "event_type": "payment.succeeded",
        "occurred_at": occurred_at.isoformat(),
        "amount": "40.00",
        "currency": "USD",
        "status": "succeeded",
        "gateway": "stripe",
    }
    data.update(values)
    return data


def test_webhook_to_alert_api_preserves_response_contract(client, monkeypatch):
    _run_worker_inline(client, monkeypatch)
    base_time = datetime.now(UTC)
    history = {
        "gateway_transactions": [],
        "txn_id_transactions": [],
        "currency_amounts": [],
        "gateway_baseline_count": 0,
    }
    normal = next(
        event
        for event in generate_scenario("normal", random.Random(9), 100, base_time)
        if not AnomalyDetectionEngine().evaluate(event, history).has_anomalies
    )
    normal["event_id"] = "evt_e2e_normal"
    normal["transaction_id"] = "txn_e2e_normal"
    response = _send_event(client, normal)
    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "event_id": "evt_e2e_normal"}

    anomaly = _payload(
        "evt_e2e_large",
        "txn_e2e_large",
        base_time + timedelta(seconds=2),
        amount="35000.00",
    )
    anomaly_response = _send_event(client, anomaly)
    assert anomaly_response.status_code == 200
    alerts_response = client.get("/api/v1/alerts")
    assert alerts_response.status_code == 200
    alerts = alerts_response.json()
    assert alerts["total"] == 1
    alert = alerts["alerts"][0]
    assert alert["rule_code"] == "ML_ANOMALY"
    assert alert["detection_details"]["model_name"]
    assert alert["detection_details"]["model_version"] == "1.0.0"
    alert_id = alert["id"]

    patch_ack = client.patch(
        f"/api/v1/alerts/{alert_id}", json={"status": "ACKNOWLEDGED"}
    )
    assert patch_ack.status_code == 200
    assert patch_ack.json()["status"] == "ACKNOWLEDGED"
    stats = client.get("/api/v1/alerts/stats")
    assert stats.status_code == 200
    assert stats.json()["total_alerts"] == 1


@pytest.mark.parametrize(
    ("scenario", "history_count", "history_status", "transaction_id", "event_status"),
    [
        ("failure_burst", 18, "failed", "txn_failure_current", "succeeded"),
        ("volume_spike", 24, "succeeded", "txn_volume_current", "succeeded"),
        ("repeated_failures", 5, "failed", "txn_repeated", "failed"),
    ],
)
def test_behavioral_history_generates_ml_alert(
    scenario,
    history_count,
    history_status,
    transaction_id,
    event_status,
    client,
    monkeypatch,
):
    _run_worker_inline(client, monkeypatch)
    occurred_at = datetime.now(UTC)
    gateway = "paypal" if scenario == "volume_spike" else "stripe"
    _insert_history(
        client,
        gateway=gateway,
        occurred_at=occurred_at,
        count=history_count,
        status=history_status,
        transaction_id_prefix=scenario,
        shared_transaction_id=(
            transaction_id if scenario == "repeated_failures" else None
        ),
    )
    if scenario == "volume_spike":
        _insert_history(
            client,
            gateway=gateway,
            occurred_at=occurred_at - timedelta(minutes=15),
            count=80,
            transaction_id_prefix=f"{scenario}_baseline",
        )

    payload = _payload(
        f"evt_{scenario}_current",
        transaction_id,
        occurred_at,
        gateway=gateway,
        status=event_status,
        event_type=f"payment.{event_status}",
    )
    response = _send_event(client, payload)
    assert response.status_code == 200
    alerts = client.get("/api/v1/alerts?limit=200").json()["alerts"]
    assert any(alert["rule_code"] == "ML_ANOMALY" for alert in alerts)
    with client.testing_sessions() as db:
        persisted = db.execute(select(Alert)).scalars().all()
        assert len(persisted) == 1
        assert persisted[0].detection_details["features"]
