from __future__ import annotations

import time

from backend.app.detection.engine import AnomalyDetectionEngine
from backend.app.detection.model import load_model
from backend.app.detection.train import make_evaluation_records


def run_benchmark() -> None:
    bundle = load_model()
    engine = AnomalyDetectionEngine()
    records = make_evaluation_records(seed=2025, normal_count=100, anomaly_count=30)
    confusion = {
        "true_positive": 0,
        "false_positive": 0,
        "true_negative": 0,
        "false_negative": 0,
    }
    for transaction, history, expected, _scenario in records:
        result = engine.evaluate(transaction, history)
        predicted = result.has_anomalies
        if expected and predicted:
            confusion["true_positive"] += 1
        elif not expected and predicted:
            confusion["false_positive"] += 1
        elif not expected and not predicted:
            confusion["true_negative"] += 1
        else:
            confusion["false_negative"] += 1

    iterations = 1000
    start = time.perf_counter()
    for index in range(iterations):
        engine.evaluate(
            records[index % len(records)][0], records[index % len(records)][1]
        )
    elapsed = time.perf_counter() - start
    average_ms = elapsed * 1000 / iterations
    throughput = iterations / elapsed
    true_positive = confusion["true_positive"]
    false_positive = confusion["false_positive"]
    true_negative = confusion["true_negative"]
    false_negative = confusion["false_negative"]
    precision = true_positive / max(1, true_positive + false_positive)
    recall = true_positive / max(1, true_positive + false_negative)
    false_positive_rate = false_positive / max(1, false_positive + true_negative)

    print(
        f"Model: {bundle['metadata']['model_name']} {bundle['metadata']['model_version']}"
    )
    print(f"Synthetic evaluation records: {len(records)}")
    print(f"Confusion matrix: {confusion}")
    print(f"Precision: {precision:.2%}")
    print(f"Recall: {recall:.2%}")
    print(f"False-positive rate: {false_positive_rate:.2%}")
    print(f"Average inference latency: {average_ms:.4f} ms")
    print(f"Inference throughput: {throughput:.2f} evaluations/second")
    print(
        "Metrics describe this synthetic dataset only, not production fraud accuracy."
    )


if __name__ == "__main__":
    run_benchmark()
