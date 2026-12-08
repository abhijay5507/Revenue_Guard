from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.db.session import SessionLocal
from backend.app.detection.engine import AnomalyDetectionEngine
from backend.app.models.transaction import Transaction
from backend.app.services.alerts import persist_alerts
from backend.app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)
HISTORY_WINDOW = timedelta(minutes=60)
VOLUME_WINDOW = timedelta(minutes=15)
BASELINE_WINDOW = timedelta(hours=24)


def _serialize_transaction(txn: Transaction) -> dict[str, Any]:
    occurred_at = txn.occurred_at
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)
    else:
        occurred_at = occurred_at.astimezone(UTC)
    return {
        "event_id": txn.event_id,
        "transaction_id": txn.transaction_id,
        "event_type": txn.event_type,
        "occurred_at": occurred_at,
        "received_at": txn.received_at,
        "amount": float(txn.amount),
        "currency": txn.currency,
        "status": txn.status,
        "gateway": txn.gateway,
        "browser": txn.browser,
        "country": txn.country,
        "error_code": txn.error_code,
    }


def _load_transaction(db: Session, event_id: str) -> Transaction | None:
    return db.execute(
        select(Transaction).where(Transaction.event_id == event_id)
    ).scalar_one_or_none()


def _count_gateway_transactions(
    db: Session,
    gateway: str,
    window_start: datetime,
    window_end: datetime,
    *,
    end_exclusive: bool = False,
) -> int:
    end_condition = (
        Transaction.occurred_at < window_end
        if end_exclusive
        else Transaction.occurred_at <= window_end
    )
    return (
        db.execute(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.gateway == gateway,
                Transaction.occurred_at >= window_start,
                end_condition,
            )
        ).scalar()
        or 0
    )


def _load_history(db: Session, txn: Transaction) -> dict[str, Any]:
    timestamp = txn.occurred_at
    history_start = timestamp - HISTORY_WINDOW
    baseline_start = timestamp - BASELINE_WINDOW
    volume_start = timestamp - VOLUME_WINDOW
    gateway_rows = (
        db.execute(
            select(Transaction)
            .where(
                Transaction.gateway == txn.gateway,
                Transaction.occurred_at >= history_start,
                Transaction.occurred_at < timestamp,
            )
            .order_by(Transaction.occurred_at.desc())
        )
        .scalars()
        .all()
    )
    transaction_rows = (
        db.execute(
            select(Transaction)
            .where(
                Transaction.transaction_id == txn.transaction_id,
                Transaction.occurred_at >= history_start,
                Transaction.occurred_at < timestamp,
            )
            .order_by(Transaction.occurred_at.desc())
        )
        .scalars()
        .all()
    )
    currency_amounts = (
        db.execute(
            select(Transaction.amount)
            .where(
                Transaction.currency == txn.currency,
                Transaction.occurred_at >= baseline_start,
                Transaction.occurred_at < timestamp,
                Transaction.amount > 0,
            )
            .order_by(Transaction.occurred_at.desc())
            .limit(500)
        )
        .scalars()
        .all()
    )
    baseline_total = _count_gateway_transactions(
        db, txn.gateway, baseline_start, volume_start, end_exclusive=True
    )
    baseline_minutes = max(1, int((volume_start - baseline_start).total_seconds() / 60))
    return {
        "gateway_transactions": [_serialize_transaction(row) for row in gateway_rows],
        "txn_id_transactions": [
            _serialize_transaction(row) for row in transaction_rows
        ],
        "currency_amounts": [float(amount) for amount in currency_amounts],
        "gateway_baseline_count": baseline_total
        * VOLUME_WINDOW.total_seconds()
        / (baseline_minutes * 60),
        "gateway_baseline_sample_count": baseline_total,
    }


@celery_app.task(
    name="revenueguard.process_payment_event",
    bind=True,
    max_retries=3,
    default_retry_delay=10,
    acks_late=True,
    reject_on_worker_lost=True,
)
def process_payment_event(self, event_id: str) -> dict[str, Any]:
    started = time.monotonic()
    db = SessionLocal()
    try:
        txn = _load_transaction(db, event_id)
        if txn is None:
            logger.warning("No transaction found for event_id=%s", event_id)
            return {
                "status": "skipped",
                "reason": "transaction_not_found",
                "event_id": event_id,
            }

        transaction = _serialize_transaction(txn)
        result = AnomalyDetectionEngine().evaluate(transaction, _load_history(db, txn))
        alerts_created = (
            persist_alerts(db, txn.id, event_id, result) if result.has_anomalies else 0
        )
        elapsed = time.monotonic() - started
        logger.info(
            "Processed event %s in %.4fs; risk_score=%.1f severity=%s alerts_created=%d",
            event_id,
            elapsed,
            result.risk_score,
            result.severity.value,
            alerts_created,
        )
        return {
            "status": "processed",
            "event_id": event_id,
            "risk_score": result.risk_score,
            "severity": result.severity.value,
            "rules_triggered": [rule.rule_code for rule in result.triggered_rules],
            "alerts_created": alerts_created,
            "elapsed_seconds": round(elapsed, 4),
        }
    except Exception as exc:
        logger.exception("Error processing event %s", event_id)
        try:
            self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            logger.error("Maximum retries exceeded for event %s", event_id)
            return {"status": "failed", "event_id": event_id, "error": str(exc)}
        return {"status": "retrying", "event_id": event_id}
    finally:
        db.close()
