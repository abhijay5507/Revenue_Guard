from __future__ import annotations

import argparse
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import sklearn

from backend.app.detection.explain import compute_feature_baselines
from backend.app.detection.features import (
    FEATURE_NAMES,
    NUMERIC_FEATURES,
    extract_features,
)
from backend.app.detection.model import (
    MODEL_ARTIFACT_PATH,
    MODEL_FORMAT_VERSION,
    MODEL_NAME,
    MODEL_VERSION,
    create_pipeline,
    write_artifact,
)
from mock.stream_transactions import generate_scenario


def _normal_history(rng: random.Random, transaction: dict[str, Any]) -> dict[str, Any]:
    occurred_at = datetime.fromisoformat(transaction["occurred_at"])
    gateway = transaction["gateway"]
    gateway_transactions = []
    for index in range(rng.randint(0, 18)):
        offset = rng.randint(1, 60)
        gateway_transactions.append(
            {
                "event_id": f"history_{index}",
                "transaction_id": f"gateway_txn_{index}",
                "occurred_at": occurred_at - timedelta(minutes=offset),
                "amount": rng.uniform(5, 450),
                "currency": transaction["currency"],
                "status": "failed" if rng.random() < 0.12 else "succeeded",
                "gateway": gateway,
            }
        )
    txn_history = [
        {
            "transaction_id": transaction["transaction_id"],
            "occurred_at": occurred_at - timedelta(minutes=rng.randint(1, 59)),
            "status": "failed",
        }
        for _ in range(rng.choices([0, 1, 2], weights=[0.9, 0.08, 0.02])[0])
    ]
    return {
        "gateway_transactions": gateway_transactions,
        "txn_id_transactions": txn_history,
        "currency_amounts": [rng.uniform(40, 400) for _ in range(15)],
        "gateway_baseline_count": rng.uniform(8, 20),
    }


def _normal_transactions(count: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    base_time = datetime(2025, 1, 15, 12, tzinfo=UTC)
    return generate_scenario("normal", rng, count, base_time, anomaly_rate=0.0)


def _training_rows(count: int, seed: int) -> list[dict[str, float | str]]:
    rng = random.Random(seed + 100_003)
    rows = []
    for transaction in _normal_transactions(count, seed):
        payload = {
            key: value for key, value in transaction.items() if key != "scenario"
        }
        history = (
            {
                "gateway_transactions": [],
                "txn_id_transactions": [],
                "currency_amounts": [],
                "gateway_baseline_count": 0,
            }
            if rng.random() < 0.15
            else _normal_history(rng, payload)
        )
        rows.append(extract_features(payload, history))
    return rows


def make_evaluation_records(
    seed: int = 2025, normal_count: int = 100, anomaly_count: int = 30
) -> list[tuple[dict[str, Any], dict[str, Any], bool, str]]:
    rng = random.Random(seed)
    records: list[tuple[dict[str, Any], dict[str, Any], bool, str]] = []
    for transaction in _normal_transactions(normal_count, seed):
        payload = {
            key: value for key, value in transaction.items() if key != "scenario"
        }
        records.append((payload, _normal_history(rng, payload), False, "normal"))

    for index in range(anomaly_count):
        transaction = _normal_transactions(1, seed + 10_000 + index)[0]
        transaction.pop("scenario", None)
        transaction["amount"] = str(rng.uniform(6000, 50000))
        records.append(
            (transaction, _normal_history(rng, transaction), True, "large_payment")
        )

    for index in range(anomaly_count):
        transaction = _normal_transactions(1, seed + 20_000 + index)[0]
        transaction.pop("scenario", None)
        occurred_at = datetime.fromisoformat(transaction["occurred_at"])
        history = _normal_history(rng, transaction)
        history["gateway_transactions"] = [
            {
                "transaction_id": f"failure_{index}_{item}",
                "occurred_at": occurred_at - timedelta(minutes=15 - item / 2),
                "amount": rng.uniform(10, 400),
                "currency": transaction["currency"],
                "status": "failed" if item < 18 else "succeeded",
                "gateway": transaction["gateway"],
            }
            for item in range(20)
        ]
        records.append((transaction, history, True, "failure_burst"))

    for index in range(anomaly_count):
        transaction = _normal_transactions(1, seed + 30_000 + index)[0]
        transaction.pop("scenario", None)
        occurred_at = datetime.fromisoformat(transaction["occurred_at"])
        history = _normal_history(rng, transaction)
        history["gateway_transactions"] = [
            {
                "transaction_id": f"volume_{index}_{item}",
                "occurred_at": occurred_at - timedelta(minutes=14 - item / 2),
                "amount": rng.uniform(10, 400),
                "currency": transaction["currency"],
                "status": "succeeded",
                "gateway": transaction["gateway"],
            }
            for item in range(24)
        ]
        history["gateway_baseline_count"] = 1.0
        records.append((transaction, history, True, "volume_spike"))

    for index in range(anomaly_count):
        transaction = _normal_transactions(1, seed + 40_000 + index)[0]
        transaction.pop("scenario", None)
        occurred_at = datetime.fromisoformat(transaction["occurred_at"])
        history = _normal_history(rng, transaction)
        history["txn_id_transactions"] = [
            {
                "transaction_id": transaction["transaction_id"],
                "occurred_at": occurred_at - timedelta(minutes=item + 1),
                "status": "failed",
            }
            for item in range(5)
        ]
        records.append((transaction, history, True, "repeated_failures"))
    return records


def train_model(
    records: int = 3000,
    seed: int = 42,
    contamination: float = 0.07,
    artifact_path: Path = MODEL_ARTIFACT_PATH,
) -> dict[str, Any]:
    if records < 200:
        raise ValueError("Training requires at least 200 normal transactions")
    if not 0.001 <= contamination <= 0.2:
        raise ValueError("contamination must be between 0.001 and 0.2")

    training_rows = _training_rows(records, seed)
    reference_rows = _training_rows(max(100, records // 5), seed + 1)
    training_matrix = np.asarray(
        [[row[name] for name in FEATURE_NAMES] for row in training_rows], dtype=object
    )
    reference_matrix = np.asarray(
        [[row[name] for name in FEATURE_NAMES] for row in reference_rows], dtype=object
    )
    model = create_pipeline(contamination, seed, min(512, records))
    model.fit(training_matrix)
    reference_scores = model.score_samples(reference_matrix)
    threshold = float(model.named_steps["model"].offset_)
    feature_baselines = compute_feature_baselines(training_rows)
    reference_features = {
        name: [round(float(row[name]), 6) for row in reference_rows]
        for name in NUMERIC_FEATURES
    }
    metadata = {
        "model_name": MODEL_NAME,
        "model_version": MODEL_VERSION,
        "model_format_version": MODEL_FORMAT_VERSION,
        "sklearn_version": sklearn.__version__,
        "trained_at": datetime.now(UTC).isoformat(),
        "training_records": len(training_rows),
        "calibration_records": len(reference_rows),
        "feature_names": list(FEATURE_NAMES),
        "contamination": contamination,
        "decision_threshold": threshold,
        "calibration_method": "empirical lower-tail rank from held-out normal score_samples",
        "explainability_method": "robust z-score deviation against normal training baseline",
        "training_dataset_source": "synthetic normal scenario generator; no anomaly scenarios included",
        "random_seed": seed,
    }
    bundle = {
        "model": model,
        "metadata": metadata,
        "feature_names": list(FEATURE_NAMES),
        "reference_scores": np.asarray(reference_scores, dtype=float),
        "feature_baselines": feature_baselines,
        "reference_features": reference_features,
    }
    write_artifact(bundle, artifact_path)
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train RevenueGuard's Isolation Forest"
    )
    parser.add_argument("--records", type=int, default=3000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--contamination", type=float, default=0.07)
    args = parser.parse_args()
    metadata = train_model(args.records, args.seed, args.contamination)
    print(f"Saved model to {MODEL_ARTIFACT_PATH}")
    print(f"Training rows: {metadata['training_records']}")
    print(f"Calibration rows: {metadata['calibration_records']}")
    print(f"Decision threshold: {metadata['decision_threshold']:.6f}")


if __name__ == "__main__":
    main()
