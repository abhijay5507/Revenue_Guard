from __future__ import annotations

import hashlib
import hmac
import json
import random
from datetime import UTC, datetime, timedelta

from backend.app.models.transaction import Transaction
from backend.app.workers.tasks import process_payment_event
from mock.stream_transactions import generate_scenario


def signed(payload: dict, secret: str = "test-secret") -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, signature


def test_end_to_end_anomaly_flow(client, monkeypatch):

    events_enqueued = []

    def mock_delay(event_id: str):
        events_enqueued.append(event_id)

        monkeypatch.setattr(
            "backend.app.workers.tasks.SessionLocal", client.testing_sessions
        )
        process_payment_event.apply(args=[event_id]).get()

    monkeypatch.setattr(
        "backend.app.api.routes.webhooks.process_payment_event.delay", mock_delay
    )

    normal_payload = {
        "event_id": "evt_e2e_normal",
        "transaction_id": "txn_e2e_1",
        "event_type": "payment.succeeded",
        "occurred_at": datetime.now(UTC).isoformat(),
        "amount": "45.0000",
        "currency": "USD",
        "status": "succeeded",
        "gateway": "stripe",
    }
    body, sig = signed(normal_payload)
    resp = client.post(
        "/api/v1/webhooks/payment",
        content=body,
        headers={"X-RevenueGuard-Signature": sig},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "accepted"

    stats_resp = client.get("/api/v1/alerts/stats")
    assert stats_resp.json()["total_alerts"] == 0

    anom_payload = {
        "event_id": "evt_e2e_anom",
        "transaction_id": "txn_e2e_2",
        "event_type": "payment.succeeded",
        "occurred_at": datetime.now(UTC).isoformat(),
        "amount": "35000.0000",
        "currency": "USD",
        "status": "succeeded",
        "gateway": "stripe",
    }
    body_anom, sig_anom = signed(anom_payload)
    resp_anom = client.post(
        "/api/v1/webhooks/payment",
        content=body_anom,
        headers={"X-RevenueGuard-Signature": sig_anom},
    )
    assert resp_anom.status_code == 200
    assert resp_anom.json()["status"] == "accepted"

    alerts_resp = client.get("/api/v1/alerts?severity=CRITICAL")
    assert alerts_resp.status_code == 200
    alerts_data = alerts_resp.json()
    assert alerts_data["total"] == 1
    alert = alerts_data["alerts"][0]
    assert alert["rule_code"] == "LARGE_TRANSACTION"
    assert alert["severity"] == "CRITICAL"
    assert alert["status"] == "OPEN"
    alert_id = alert["id"]

    patch_ack = client.patch(
        f"/api/v1/alerts/{alert_id}", json={"status": "ACKNOWLEDGED"}
    )
    assert patch_ack.status_code == 200
    assert patch_ack.json()["status"] == "ACKNOWLEDGED"

    patch_resolve = client.patch(
        f"/api/v1/alerts/{alert_id}", json={"status": "RESOLVED"}
    )
    assert patch_resolve.status_code == 200
    assert patch_resolve.json()["status"] == "RESOLVED"
    assert patch_resolve.json()["resolved_at"] is not None

    final_stats = client.get("/api/v1/alerts/stats").json()
    assert final_stats["total_alerts"] == 1
    assert final_stats["open_alerts"] == 0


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
        process_payment_event.apply(args=[event_id]).get()

    monkeypatch.setattr(
        "backend.app.api.routes.webhooks.process_payment_event.delay", run
    )


def test_failure_spike_webhook_to_alert(client, monkeypatch):
    _run_worker_inline(client, monkeypatch)
    occurred_at = datetime.now(UTC).isoformat()

    for index in range(10):
        payment_status = "failed" if index < 8 else "succeeded"
        response = _send_event(
            client,
            {
                "event_id": f"evt_failure_spike_{index}",
                "transaction_id": f"txn_failure_spike_{index}",
                "event_type": f"payment.{payment_status}",
                "occurred_at": occurred_at,
                "amount": "40.00",
                "currency": "USD",
                "status": payment_status,
                "gateway": "stripe",
            },
        )
        assert response.status_code == 200

    alerts = client.get("/api/v1/alerts?limit=200").json()["alerts"]
    failure_alerts = [
        alert
        for alert in alerts
        if alert["rule_code"] == "PAYMENT_FAILURE_SPIKE"
        and alert["detection_details"].get("gateway") == "stripe"
    ]
    assert len(failure_alerts) == 1


def test_volume_spike_generator_webhook_to_alert(client, monkeypatch):
    _run_worker_inline(client, monkeypatch)
    base_time = datetime.now(UTC)
    with client.testing_sessions() as db:
        for index in range(5):
            db.add(
                Transaction(
                    event_id=f"evt_volume_baseline_{index}",
                    transaction_id=f"txn_volume_baseline_{index}",
                    event_type="payment.succeeded",
                    occurred_at=base_time - timedelta(minutes=30),
                    received_at=base_time,
                    amount=40,
                    currency="USD",
                    status="succeeded",
                    gateway="paypal",
                    raw_payload={"scenario": "normal"},
                )
            )
        db.commit()

    events = generate_scenario("volume_spike", random.Random(42), 25, base_time)
    for event in events:
        event["gateway"] = (
            "paypal" if event["scenario"] == "volume_spike" else event["gateway"]
        )
        event["occurred_at"] = base_time.isoformat()
        response = _send_event(client, event)
        assert response.status_code == 200

    alerts = client.get("/api/v1/alerts?limit=200").json()["alerts"]
    volume_alerts = [
        alert
        for alert in alerts
        if alert["rule_code"] == "TRANSACTION_VOLUME_SPIKE"
        and alert["detection_details"].get("gateway") == "paypal"
    ]
    assert len(volume_alerts) == 1


def test_repeated_failures_webhook_to_alert(client, monkeypatch):
    _run_worker_inline(client, monkeypatch)
    occurred_at = datetime.now(UTC).isoformat()

    for index in range(3):
        response = _send_event(
            client,
            {
                "event_id": f"evt_repeat_failure_{index}",
                "transaction_id": "txn_repeat_failure",
                "event_type": "payment.failed",
                "occurred_at": occurred_at,
                "amount": "20.00",
                "currency": "USD",
                "status": "failed",
                "gateway": "stripe",
            },
        )
        assert response.status_code == 200

    alerts = client.get("/api/v1/alerts?limit=200").json()["alerts"]
    repeated_alerts = [
        alert
        for alert in alerts
        if alert["rule_code"] == "REPEATED_FAILURES"
        and alert["detection_details"].get("transaction_id") == "txn_repeat_failure"
    ]
    assert len(repeated_alerts) == 1
