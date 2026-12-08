from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from backend.app.detection.schemas import DetectionResult, RuleResult, Severity
from backend.app.models.alert import Alert
from backend.app.models.transaction import Transaction
from backend.app.services.alerts import _make_fingerprint, persist_alerts
from backend.app.workers.tasks import _count_gateway_transactions, process_payment_event


def test_alert_persistence_and_deduplication(client):
    with client.testing_sessions() as db:
        txn = Transaction(
            event_id="evt_test_alert",
            transaction_id="txn_test_alert",
            event_type="payment.failed",
            occurred_at=datetime.now(UTC),
            received_at=datetime.now(UTC),
            amount=10000.0,
            currency="USD",
            status="failed",
            gateway="stripe",
            raw_payload={},
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)

        det_result = DetectionResult(
            transaction_event_id=txn.event_id,
            triggered_rules=[
                RuleResult(
                    rule_code="ML_ANOMALY",
                    triggered=True,
                    severity=Severity.HIGH,
                    weight=65.0,
                    reason="Large payment",
                )
            ],
            risk_score=65.0,
            severity=Severity.HIGH,
            reasons=["Large payment"],
        )

        created = persist_alerts(db, txn.id, txn.event_id, det_result)
        assert created == 1

        alerts = (
            db.execute(select(Alert).where(Alert.transaction_id == txn.id))
            .scalars()
            .all()
        )
        assert len(alerts) == 1
        assert alerts[0].rule_code == "ML_ANOMALY"
        assert alerts[0].status == "OPEN"

        created_again = persist_alerts(db, txn.id, txn.event_id, det_result)
        assert created_again == 0

        alerts_after = (
            db.execute(select(Alert).where(Alert.transaction_id == txn.id))
            .scalars()
            .all()
        )
        assert len(alerts_after) == 1


def test_fingerprint_is_stable_per_detection_and_event():
    first = _make_fingerprint("ML_ANOMALY", "evt_first")
    assert _make_fingerprint("ML_ANOMALY", "evt_first") == first
    assert _make_fingerprint("ML_ANOMALY", "evt_second") != first


def test_alert_is_idempotent_per_event(client):
    with client.testing_sessions() as db:
        txn = Transaction(
            event_id="evt_ml_dedup",
            transaction_id="txn_ml_dedup",
            event_type="payment.succeeded",
            occurred_at=datetime.now(UTC),
            received_at=datetime.now(UTC),
            amount=10000,
            currency="USD",
            status="succeeded",
            gateway="stripe",
            raw_payload={},
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)
        result = DetectionResult(
            transaction_event_id=txn.event_id,
            triggered_rules=[
                RuleResult(
                    rule_code="ML_ANOMALY",
                    triggered=True,
                    severity=Severity.HIGH,
                    weight=80,
                    reason="Isolation Forest marked an outlier",
                    details={"model_version": "1.0.0"},
                )
            ],
            risk_score=80,
            severity=Severity.CRITICAL,
            reasons=["Isolation Forest marked an outlier"],
        )
        assert persist_alerts(db, txn.id, txn.event_id, result) == 1
        assert persist_alerts(db, txn.id, txn.event_id, result) == 0
        assert len(db.execute(select(Alert)).scalars().all()) == 1


def test_alert_api_endpoints(client):
    with client.testing_sessions() as db:
        txn = Transaction(
            event_id="evt_api_test",
            transaction_id="txn_api_test",
            event_type="payment.succeeded",
            occurred_at=datetime.now(UTC),
            received_at=datetime.now(UTC),
            amount=50000.0,
            currency="USD",
            status="succeeded",
            gateway="paypal",
            raw_payload={},
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)

        alert = Alert(
            transaction_id=txn.id,
            fingerprint="fp_api_test",
            rule_code="ML_ANOMALY",
            severity="CRITICAL",
            risk_score=85.0,
            description="Exorbitant amount",
            detection_details={"amount": 50000.0},
            status="OPEN",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        db.add(alert)
        db.commit()
        db.refresh(alert)
        alert_id = alert.id

    resp = client.get("/api/v1/alerts")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] >= 1
    assert any(a["id"] == alert_id for a in data["alerts"])

    resp_stats = client.get("/api/v1/alerts/stats")
    assert resp_stats.status_code == 200
    stats = resp_stats.json()
    assert stats["total_alerts"] >= 1
    assert stats["open_alerts"] >= 1

    resp_single = client.get(f"/api/v1/alerts/{alert_id}")
    assert resp_single.status_code == 200
    assert resp_single.json()["severity"] == "CRITICAL"

    resp_patch = client.patch(
        f"/api/v1/alerts/{alert_id}", json={"status": "ACKNOWLEDGED"}
    )
    assert resp_patch.status_code == 200
    assert resp_patch.json()["status"] == "ACKNOWLEDGED"

    resp_resolve = client.patch(
        f"/api/v1/alerts/{alert_id}", json={"status": "RESOLVED"}
    )
    assert resp_resolve.status_code == 200
    assert resp_resolve.json()["status"] == "RESOLVED"
    assert resp_resolve.json()["resolved_at"] is not None

    resp_reopen = client.patch(f"/api/v1/alerts/{alert_id}", json={"status": "OPEN"})
    assert resp_reopen.status_code == 200
    assert resp_reopen.json()["resolved_at"] is None

    assert client.get("/api/v1/alerts?severity=INVALID").status_code == 422
    assert (
        client.get(
            "/api/v1/alerts?date_from=2026-01-02T00:00:00Z&date_to=2026-01-01T00:00:00Z"
        ).status_code
        == 422
    )


def test_full_process_payment_event_task(client, monkeypatch):
    with client.testing_sessions() as db:
        txn = Transaction(
            event_id="evt_worker_test",
            transaction_id="txn_worker_test",
            event_type="payment.succeeded",
            occurred_at=datetime.now(UTC),
            received_at=datetime.now(UTC),
            amount=50000.0,
            currency="USD",
            status="succeeded",
            gateway="stripe",
            raw_payload={},
        )
        db.add(txn)
        db.commit()

    monkeypatch.setattr(
        "backend.app.workers.tasks.SessionLocal", client.testing_sessions
    )

    result = process_payment_event.apply(args=["evt_worker_test"]).get()
    assert result["status"] == "processed"
    assert result["risk_score"] > 0
    assert result["alerts_created"] >= 1

    with client.testing_sessions() as db:
        alerts = db.execute(select(Alert)).scalars().all()
        assert len(alerts) >= 1
        assert alerts[0].rule_code == "ML_ANOMALY"


def test_historical_volume_window_excludes_its_end_boundary(client):
    boundary = datetime.now(UTC)
    with client.testing_sessions() as db:
        for index, occurred_at in enumerate(
            [boundary - timedelta(minutes=1), boundary]
        ):
            db.add(
                Transaction(
                    event_id=f"evt_boundary_{index}",
                    transaction_id=f"txn_boundary_{index}",
                    event_type="payment.succeeded",
                    occurred_at=occurred_at,
                    received_at=boundary,
                    amount=10,
                    currency="USD",
                    status="succeeded",
                    gateway="stripe",
                    raw_payload={},
                )
            )
        db.commit()

        count = _count_gateway_transactions(
            db,
            "stripe",
            boundary - timedelta(minutes=5),
            boundary,
            end_exclusive=True,
        )

    assert count == 1
