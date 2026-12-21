from __future__ import annotations

import time

import numpy as np

from backend.app.detection.engine import AnomalyDetectionEngine
from backend.app.detection.experiments import compute_classification_metrics
from backend.app.detection.model import load_model
from backend.app.detection.train import make_evaluation_records


def run_benchmark() -> None:
    bundle = load_model()
    engine = AnomalyDetectionEngine()
    records = make_evaluation_records(seed=2025, normal_count=100, anomaly_count=30)

    y_true_list: list[int] = []
    y_pred_list: list[int] = []
    scores_list: list[float] = []
    scenarios: list[str] = []
    sample_explanation: str | None = None

    for transaction, history, expected, scenario in records:
        result = engine.evaluate(transaction, history)
        y_true_list.append(int(expected))
        y_pred_list.append(int(result.has_anomalies))
        scores_list.append(float(result.risk_score))
        scenarios.append(scenario)
        if expected and result.has_anomalies and sample_explanation is None:
            details = result.triggered_rules[0].details
            sample_explanation = details.get("explanation_summary") or result.reasons[0]

    metrics = compute_classification_metrics(
        np.asarray(y_true_list, dtype=int),
        np.asarray(y_pred_list, dtype=int),
        np.asarray(scores_list, dtype=float),
        scenarios,
    )

    iterations = 1000
    latencies_ms: list[float] = []
    total_start = time.perf_counter()
    for index in range(iterations):
        txn, history, _, _ = records[index % len(records)]
        t0 = time.perf_counter()
        engine.evaluate(txn, history)
        latencies_ms.append((time.perf_counter() - t0) * 1000)
    elapsed = time.perf_counter() - total_start
    lat_arr = np.asarray(latencies_ms, dtype=float)
    throughput = iterations / elapsed

    print(
        f"Model: {bundle['metadata']['model_name']} {bundle['metadata']['model_version']}"
    )
    print(f"Synthetic evaluation records: {len(records)}")
    print(f"Confusion matrix: {metrics['confusion_matrix']}")
    print(f"Precision: {metrics['precision']:.2%}")
    print(f"Recall: {metrics['recall']:.2%}")
    print(f"F1 score: {metrics['f1']:.2%}")
    print(f"False-positive rate: {metrics['false_positive_rate']:.2%}")
    print(f"ROC-AUC: {metrics['roc_auc']:.4f}")
    print(f"PR-AUC (Average Precision): {metrics['pr_auc']:.4f}")
    print("\nPer-scenario breakdown:")
    for scenario, stats in metrics["by_scenario"].items():
        if "recall" in stats:
            print(
                f"  - {scenario:<18} recall={stats['recall']:.2%} "
                f"({stats['flagged']}/{stats['count']})"
            )
        else:
            print(
                f"  - {scenario:<18} fpr={stats['false_positive_rate']:.2%} "
                f"({stats['flagged']}/{stats['count']})"
            )
    print("\nLatency (feature extraction + model inference + explanation):")
    print(
        f"  mean={lat_arr.mean():.4f} ms | p50={np.percentile(lat_arr, 50):.4f} ms | "
        f"p95={np.percentile(lat_arr, 95):.4f} ms | p99={np.percentile(lat_arr, 99):.4f} ms"
    )
    print(f"Inference throughput: {throughput:.2f} evaluations/second")
    if sample_explanation:
        print(f"Sample explanation: {sample_explanation}")
    print(
        "Metrics describe this synthetic dataset only, not production fraud accuracy."
    )


if __name__ == "__main__":
    run_benchmark()
