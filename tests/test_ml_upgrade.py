from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from backend.app.detection.drift import (
    analyze_drift,
    classify_psi,
    compute_ks_drift,
    compute_psi,
)
from backend.app.detection.engine import AnomalyDetectionEngine
from backend.app.detection.experiments import run_experiments
from backend.app.detection.explain import compute_feature_baselines, explain_features
from backend.app.detection.features import (
    FEATURE_NAMES,
    NUMERIC_FEATURES,
    extract_features,
)
from backend.app.detection.model import load_model, predict_features
from backend.app.models.transaction import Transaction
from backend.app.services.alerts import persist_alerts


def _txn(amount: float = 100.0, event_id: str = "evt_ml_1") -> dict:
    return {
        "event_id": event_id,
        "transaction_id": f"txn_{event_id}",
        "event_type": "payment.succeeded",
        "occurred_at": datetime(2025, 1, 15, 12, tzinfo=UTC),
        "amount": amount,
        "currency": "USD",
        "status": "succeeded",
        "gateway": "stripe",
    }


def test_single_pass_prediction_matches_sklearn_methods():
    bundle = load_model()
    model = bundle["model"]
    features = extract_features(_txn(amount=25000.0), {})
    row = np.asarray([[features[name] for name in FEATURE_NAMES]], dtype=object)

    prediction = predict_features(features)
    expected_is_anomaly = bool(model.predict(row)[0] == -1)
    expected_raw = float(model.score_samples(row)[0])
    expected_decision = float(model.decision_function(row)[0])

    assert prediction.is_anomaly == expected_is_anomaly
    assert prediction.raw_anomaly_score == pytest.approx(expected_raw)
    assert prediction.decision_score == pytest.approx(expected_decision)


def test_explainability_identifies_large_amount_driver():
    bundle = load_model()
    assert "feature_baselines" in bundle
    assert "reference_features" in bundle

    features = extract_features(_txn(amount=50000.0), {})
    explanation = explain_features(features, bundle["feature_baselines"], top_k=3)
    top_names = [item["feature"] for item in explanation["top_contributors"]]

    assert len(explanation["top_contributors"]) == 3
    assert "Top drivers:" in explanation["summary"]
    assert "amount_vs_currency_baseline" in top_names or "log_amount" in top_names


def test_engine_attaches_explanation_to_alert_details():
    result = AnomalyDetectionEngine().evaluate(_txn(amount=50000.0), {})
    assert result.has_anomalies
    details = result.triggered_rules[0].details
    assert details["explanation_summary"]
    assert len(details["top_contributors"]) >= 1
    assert "Top drivers:" in result.reasons[0]


def test_feature_baselines_handle_empty_and_normal_rows():
    assert compute_feature_baselines([]) == {}
    rows = [extract_features(_txn(amount=100 + i), {}) for i in range(10)]
    baselines = compute_feature_baselines(rows)
    assert set(NUMERIC_FEATURES).issubset(baselines.keys())
    assert len(baselines["log_amount"]["bin_edges"]) >= 2


def test_drift_detection_distinguishes_stable_and_shifted_distributions():
    rng = np.random.default_rng(7)
    ref = rng.normal(loc=0.0, scale=1.0, size=300)
    stable = rng.normal(loc=0.02, scale=1.0, size=300)
    shifted = rng.normal(loc=3.5, scale=1.2, size=300)

    stable_psi = compute_psi(ref, stable)
    shifted_psi = compute_psi(ref, shifted)
    assert classify_psi(stable_psi) == "STABLE"
    assert classify_psi(shifted_psi) == "SIGNIFICANT_DRIFT"

    stable_ks = compute_ks_drift(ref, stable)
    shifted_ks = compute_ks_drift(ref, shifted)
    assert stable_ks["p_value"] > 0.05
    assert shifted_ks["p_value"] < 0.01

    report = analyze_drift(
        {"log_amount": ref.tolist()},
        {"log_amount": shifted.tolist()},
        reference_scores=ref,
        live_scores=shifted,
    )
    assert report["overall_status"] == "SIGNIFICANT_DRIFT"
    assert "log_amount" in report["drifted_features"]
    assert report["score_drift"]["status"] == "SIGNIFICANT_DRIFT"


def test_multi_model_experiments_report_all_models_and_metrics(tmp_path):
    report_path = tmp_path / "latest_benchmark.json"
    report = run_experiments(
        train_records=250,
        normal_count=20,
        anomaly_count=10,
        save_report=True,
        report_path=report_path,
    )
    assert report_path.is_file()
    expected_models = {
        "zscore_baseline",
        "isolation_forest",
        "local_outlier_factor",
        "one_class_svm",
        "ensemble_if_lof",
    }
    assert set(report["models"].keys()) == expected_models
    assert report["best_by_pr_auc"] in expected_models
    for metrics in report["models"].values():
        assert 0.0 <= metrics["roc_auc"] <= 1.0
        assert 0.0 <= metrics["pr_auc"] <= 1.0
        assert 0.0 <= metrics["f1"] <= 1.0
        assert "large_payment" in metrics["by_scenario"]


def _seed_alert(client, event_id: str, amount: float = 50000.0) -> int:
    db = client.testing_sessions()
    try:
        txn = Transaction(
            event_id=event_id,
            transaction_id=f"txn_{event_id}",
            event_type="payment.succeeded",
            occurred_at=datetime(2025, 1, 15, 12, tzinfo=UTC),
            received_at=datetime(2025, 1, 15, 12, tzinfo=UTC),
            amount=amount,
            currency="USD",
            status="succeeded",
            gateway="stripe",
            raw_payload={"event_id": event_id},
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)
        result = AnomalyDetectionEngine().evaluate(_txn(amount=amount, event_id=event_id), {})
        persist_alerts(db, txn.id, event_id, result)
        from backend.app.models.alert import Alert

        alert = db.query(Alert).filter(Alert.transaction_id == txn.id).first()
        assert alert is not None
        return alert.id
    finally:
        db.close()


def test_ml_observability_and_feedback_endpoints(client, monkeypatch, tmp_path):
    alert_1 = _seed_alert(client, "evt_fb_1", amount=50000.0)
    alert_2 = _seed_alert(client, "evt_fb_2", amount=60000.0)

    # Model metadata
    model_resp = client.get("/api/v1/ml/model")
    assert model_resp.status_code == 200
    assert model_resp.json()["has_feature_baselines"] is True
    assert model_resp.json()["has_reference_features"] is True

    # Feedback labeling
    fb1 = client.post(
        f"/api/v1/alerts/{alert_1}/feedback",
        json={"label": "true_positive", "note": "Verified fraud burst"},
    )
    assert fb1.status_code == 200
    assert fb1.json()["detection_details"]["operator_feedback"]["label"] == "true_positive"

    fb2 = client.post(
        f"/api/v1/alerts/{alert_2}/feedback",
        json={"label": "false_positive", "note": "Legitimate enterprise invoice"},
    )
    assert fb2.status_code == 200

    summary = client.get("/api/v1/ml/feedback/summary")
    assert summary.status_code == 200
    assert summary.json() == {
        "total_labeled": 2,
        "true_positive": 1,
        "false_positive": 1,
        "unsure": 0,
        "empirical_precision": 0.5,
    }

    # Drift endpoint
    drift_resp = client.get("/api/v1/ml/drift")
    assert drift_resp.status_code == 200
    assert drift_resp.json()["sample_count"] == 2
    assert "overall_status" in drift_resp.json()

    # Experiments endpoint (404 before run, 200 after)
    report_path = tmp_path / "latest_benchmark.json"
    monkeypatch.setattr("backend.app.api.routes.ml.LATEST_REPORT_PATH", report_path)
    assert client.get("/api/v1/ml/experiments").status_code == 404
    run_experiments(
        train_records=220,
        normal_count=15,
        anomaly_count=5,
        save_report=True,
        report_path=report_path,
    )
    exp_resp = client.get("/api/v1/ml/experiments")
    assert exp_resp.status_code == 200
    assert "models" in exp_resp.json()
