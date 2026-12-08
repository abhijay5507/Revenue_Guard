from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import joblib
import numpy as np
import pytest

from backend.app.detection.engine import AnomalyDetectionEngine, _severity
from backend.app.detection.features import (
    CATEGORICAL_FEATURES,
    FEATURE_NAMES,
    FeatureExtractionError,
    extract_features,
)
from backend.app.detection.model import (
    ModelArtifactError,
    load_model,
    predict_features,
)
from backend.app.detection.schemas import ML_ANOMALY, Severity
from backend.app.detection.train import make_evaluation_records, train_model
from mock.stream_transactions import generate_scenario


def _transaction(amount=100, **updates):
    transaction = {
        "event_id": "evt_feature_test",
        "transaction_id": "txn_feature_test",
        "event_type": "payment.succeeded",
        "occurred_at": datetime(2025, 1, 1, tzinfo=UTC),
        "amount": amount,
        "currency": "USD",
        "status": "succeeded",
        "gateway": "stripe",
    }
    transaction.update(updates)
    return transaction


def test_feature_schema_excludes_payment_identifiers_and_labels():
    assert "event_id" not in FEATURE_NAMES
    assert "transaction_id" not in FEATURE_NAMES
    assert "scenario" not in FEATURE_NAMES
    assert set(CATEGORICAL_FEATURES).issubset(FEATURE_NAMES)


def test_features_are_deterministic_and_normalize_currency():
    first = extract_features(_transaction(currency="usd"), {})
    second = extract_features(_transaction(currency="USD"), {})
    assert first == second
    assert first["amount_vs_currency_baseline"] == second["amount_vs_currency_baseline"]


def test_optional_context_fields_are_not_required():
    features = extract_features(_transaction(), {})
    assert "browser" not in features
    assert "country" not in features
    assert "error_code" not in features


@pytest.mark.parametrize("amount", [-1, float("nan"), "bad"])
def test_invalid_amount_is_rejected(amount):
    with pytest.raises(FeatureExtractionError):
        extract_features(_transaction(amount=amount), {})


def test_timezone_is_required_for_transaction_features():
    with pytest.raises(FeatureExtractionError, match="timezone"):
        extract_features(
            _transaction(occurred_at=datetime.fromisoformat("2025-01-01")), {}
        )


def test_historical_features_ignore_future_rows():
    now = datetime(2025, 1, 1, 12, tzinfo=UTC)
    history = {
        "gateway_transactions": [
            {
                "occurred_at": now - timedelta(minutes=1),
                "gateway": "stripe",
                "status": "failed",
                "amount": 50,
            },
            {
                "occurred_at": now + timedelta(minutes=1),
                "gateway": "stripe",
                "status": "failed",
                "amount": 50000,
            },
        ],
        "txn_id_transactions": [],
        "currency_amounts": [100, 200, 300],
        "gateway_baseline_count": 2,
    }
    features = extract_features(_transaction(100, occurred_at=now), history)
    assert features["recent_gateway_transaction_count"] == 2
    assert features["recent_gateway_failure_rate"] == 0.5
    assert features["recent_gateway_volume"] == pytest.approx(
        __import__("math").log1p(150)
    )


def test_training_writes_loadable_artifact_and_metadata(tmp_path, monkeypatch):
    artifact = tmp_path / "isolation_forest.joblib"
    metadata = train_model(records=200, seed=7, artifact_path=artifact)
    assert artifact.is_file()
    assert artifact.with_suffix(".json").is_file()
    assert metadata["training_records"] == 200
    assert metadata["calibration_records"] == 100
    monkeypatch.setattr("backend.app.detection.model.MODEL_ARTIFACT_PATH", artifact)
    load_model.cache_clear()


def test_training_predictions_are_reproducible(tmp_path):
    first_path = tmp_path / "first.joblib"
    second_path = tmp_path / "second.joblib"
    train_model(records=200, seed=19, artifact_path=first_path)
    train_model(records=200, seed=19, artifact_path=second_path)
    first_model = joblib.load(first_path)["model"]
    second_model = joblib.load(second_path)["model"]
    features = extract_features(_transaction(50000), {})
    row = np.asarray([[features[name] for name in FEATURE_NAMES]], dtype=object)
    assert first_model.predict(row).tolist() == second_model.predict(row).tolist()
    assert (
        first_model.score_samples(row).tolist()
        == second_model.score_samples(row).tolist()
    )
    bundle = load_model()
    assert tuple(bundle["feature_names"]) == FEATURE_NAMES
    load_model.cache_clear()


def test_missing_model_fails_with_training_instruction(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "backend.app.detection.model.MODEL_ARTIFACT_PATH",
        tmp_path / "missing.joblib",
    )
    load_model.cache_clear()
    with pytest.raises(ModelArtifactError, match="Train it"):
        load_model()
    load_model.cache_clear()


def test_model_is_cached_and_unknown_categories_are_supported():
    features = extract_features(
        _transaction(currency="CAD", gateway="new-gateway", browser="NewBrowser"), {}
    )
    first = load_model()
    assert load_model() is first
    prediction = predict_features(features)
    assert isinstance(prediction.is_anomaly, bool)
    assert 0 <= prediction.risk_score <= 100
    assert prediction.metadata["model_version"] == "1.0.0"


def test_large_payment_generates_compatible_ml_detection():
    result = AnomalyDetectionEngine().evaluate(_transaction(50000), {})
    assert result.transaction_event_id == "evt_feature_test"
    assert result.has_anomalies
    assert result.triggered_rules[0].rule_code == ML_ANOMALY
    assert 0 <= result.risk_score <= 100
    details = result.triggered_rules[0].details
    assert details["model_name"]
    assert details["raw_anomaly_score"] <= 1
    assert details["calibrated_risk_score"] == result.risk_score
    assert "fraud probability" not in result.reasons[0].lower()


def test_severity_mapping_uses_existing_categories():
    assert _severity(10) == Severity.LOW
    assert _severity(40) == Severity.MEDIUM
    assert _severity(70) == Severity.HIGH
    assert _severity(90) == Severity.CRITICAL


def test_held_out_synthetic_records_keep_labels_outside_features():
    records = make_evaluation_records(seed=123, normal_count=10, anomaly_count=3)
    assert {scenario for _, _, _, scenario in records} == {
        "normal",
        "large_payment",
        "failure_burst",
        "volume_spike",
        "repeated_failures",
    }
    for transaction, history, _, _ in records:
        assert "scenario" not in extract_features(transaction, history)


def test_mock_generator_remains_seeded_and_labeled():
    base_time = datetime(2026, 1, 1, tzinfo=UTC)
    first = generate_scenario("failure_burst", random.Random(42), 12, base_time)
    second = generate_scenario("failure_burst", random.Random(42), 12, base_time)
    assert first == second
    assert len({event["event_id"] for event in first}) == 12
    burst_times = [
        datetime.fromisoformat(event["occurred_at"])
        for event in first
        if event["scenario"] == "failure_burst"
    ]
    assert burst_times == sorted(burst_times)
