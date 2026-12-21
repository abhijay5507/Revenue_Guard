from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import IsolationForest
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.neighbors import LocalOutlierFactor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.svm import OneClassSVM

from backend.app.detection.explain import compute_feature_baselines
from backend.app.detection.features import (
    CATEGORICAL_FEATURES,
    FEATURE_NAMES,
    NUMERIC_FEATURES,
    extract_features,
)
from backend.app.detection.model import PROJECT_ROOT
from backend.app.detection.train import _training_rows, make_evaluation_records

EXPERIMENTS_DIR = PROJECT_ROOT / "artifacts" / "experiments"
LATEST_REPORT_PATH = EXPERIMENTS_DIR / "latest_benchmark.json"


def _build_preprocessor() -> ColumnTransformer:
    numeric_indices = [FEATURE_NAMES.index(name) for name in NUMERIC_FEATURES]
    categorical_indices = [FEATURE_NAMES.index(name) for name in CATEGORICAL_FEATURES]
    return ColumnTransformer(
        [
            ("numeric", StandardScaler(), numeric_indices),
            (
                "categorical",
                OneHotEncoder(handle_unknown="ignore", sparse_output=False),
                categorical_indices,
            ),
        ],
        remainder="drop",
    )


def _rows_to_matrix(rows: list[dict[str, float | str]]) -> np.ndarray:
    return np.asarray(
        [[row[name] for name in FEATURE_NAMES] for row in rows], dtype=object
    )


def compute_classification_metrics(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    anomaly_scores: np.ndarray,
    scenarios: list[str],
) -> dict[str, Any]:
    """Compute aggregate, threshold-independent, and per-scenario anomaly detection metrics."""
    tp = int(np.sum((y_true == 1) & (y_pred == 1)))
    fp = int(np.sum((y_true == 0) & (y_pred == 1)))
    tn = int(np.sum((y_true == 0) & (y_pred == 0)))
    fn = int(np.sum((y_true == 1) & (y_pred == 0)))

    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    f1 = (2 * precision * recall) / max(1e-12, precision + recall)
    fpr = fp / max(1, fp + tn)

    roc_auc = None
    pr_auc = None
    if len(np.unique(y_true)) == 2 and np.isfinite(anomaly_scores).all():
        roc_auc = round(float(roc_auc_score(y_true, anomaly_scores)), 4)
        pr_auc = round(float(average_precision_score(y_true, anomaly_scores)), 4)

    by_scenario: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for truth, pred, scenario in zip(y_true, y_pred, scenarios, strict=True):
        grouped[scenario].append((int(truth), int(pred)))
    for scenario, pairs in sorted(grouped.items()):
        total = len(pairs)
        flagged = sum(pred for _, pred in pairs)
        is_anomaly_scenario = any(truth == 1 for truth, _ in pairs)
        metric_name = "recall" if is_anomaly_scenario else "false_positive_rate"
        by_scenario[scenario] = {
            "count": total,
            "flagged": flagged,
            metric_name: round(flagged / max(1, total), 4),
        }

    return {
        "confusion_matrix": {
            "true_positive": tp,
            "false_positive": fp,
            "true_negative": tn,
            "false_negative": fn,
        },
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "false_positive_rate": round(fpr, 4),
        "roc_auc": roc_auc,
        "pr_auc": pr_auc,
        "by_scenario": by_scenario,
    }


def _rank_normalize(scores: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Map higher-is-more-anomalous scores to [0, 1] empirical percentile against normal ref."""
    ref_sorted = np.sort(reference)
    return np.searchsorted(ref_sorted, scores, side="left") / max(1, len(ref_sorted))


def run_experiments(
    *,
    train_records: int = 1500,
    train_seed: int = 42,
    eval_seed: int = 2025,
    normal_count: int = 100,
    anomaly_count: int = 30,
    contamination: float = 0.07,
    save_report: bool = True,
    report_path: Path = LATEST_REPORT_PATH,
) -> dict[str, Any]:
    """Benchmark multiple anomaly detection models on the exact same train/eval split."""
    train_rows = _training_rows(train_records, train_seed)
    ref_rows = _training_rows(max(200, train_records // 5), train_seed + 1)
    eval_records = make_evaluation_records(
        seed=eval_seed, normal_count=normal_count, anomaly_count=anomaly_count
    )
    eval_rows = [extract_features(txn, history) for txn, history, _, _ in eval_records]
    y_true = np.asarray([int(expected) for _, _, expected, _ in eval_records], dtype=int)
    scenarios = [scenario for _, _, _, scenario in eval_records]

    X_train = _rows_to_matrix(train_rows)
    X_ref = _rows_to_matrix(ref_rows)
    X_eval = _rows_to_matrix(eval_rows)
    baselines = compute_feature_baselines(train_rows)

    results: dict[str, dict[str, Any]] = {}

    # 1. Statistical baseline: max absolute robust z-score across numeric features.
    def _zscore_scores(rows: list[dict[str, float | str]]) -> np.ndarray:
        scores = np.zeros(len(rows), dtype=float)
        for idx, row in enumerate(rows):
            max_z = 0.0
            for name in NUMERIC_FEATURES:
                stats = baselines[name]
                scale = max(float(stats["robust_scale"]), 1e-9)
                z = abs((float(row[name]) - float(stats["median"])) / scale)
                max_z = max(max_z, z)
            scores[idx] = max_z
        return scores

    t0 = time.perf_counter()
    z_ref = _zscore_scores(ref_rows)
    z_threshold = float(np.quantile(z_ref, 1.0 - contamination))
    z_eval = _zscore_scores(eval_rows)
    z_elapsed_ms = (time.perf_counter() - t0) * 1000 / max(1, len(eval_rows))
    results["zscore_baseline"] = {
        **compute_classification_metrics(
            y_true, (z_eval > z_threshold).astype(int), z_eval, scenarios
        ),
        "threshold": round(z_threshold, 4),
        "avg_batch_ms_per_event": round(z_elapsed_ms, 4),
    }

    # 2. Primary model: Isolation Forest
    iso_pipeline = Pipeline(
        [
            ("preprocessor", _build_preprocessor()),
            (
                "model",
                IsolationForest(
                    n_estimators=150,
                    contamination=contamination,
                    random_state=train_seed,
                    n_jobs=-1,
                    max_features=0.5,
                    max_samples=min(512, train_records),
                ),
            ),
        ]
    )
    iso_pipeline.fit(X_train)
    iso_ref_scores = -iso_pipeline.score_samples(X_ref)
    t0 = time.perf_counter()
    iso_raw = iso_pipeline.score_samples(X_eval)
    iso_elapsed_ms = (time.perf_counter() - t0) * 1000 / max(1, len(eval_rows))
    iso_scores = -iso_raw
    iso_offset = float(iso_pipeline.named_steps["model"].offset_)
    iso_pred = (iso_raw < iso_offset).astype(int)
    results["isolation_forest"] = {
        **compute_classification_metrics(y_true, iso_pred, iso_scores, scenarios),
        "threshold": round(-iso_offset, 4),
        "avg_batch_ms_per_event": round(iso_elapsed_ms, 4),
    }

    # 3. Density-based detector: Local Outlier Factor (novelty=True)
    lof_pipeline = Pipeline(
        [
            ("preprocessor", _build_preprocessor()),
            (
                "model",
                LocalOutlierFactor(
                    n_neighbors=20,
                    contamination=contamination,
                    novelty=True,
                    n_jobs=-1,
                ),
            ),
        ]
    )
    lof_pipeline.fit(X_train)
    lof_ref_scores = -lof_pipeline.score_samples(X_ref)
    t0 = time.perf_counter()
    lof_raw = lof_pipeline.score_samples(X_eval)
    lof_elapsed_ms = (time.perf_counter() - t0) * 1000 / max(1, len(eval_rows))
    lof_scores = -lof_raw
    lof_offset = float(lof_pipeline.named_steps["model"].offset_)
    lof_pred = (lof_raw < lof_offset).astype(int)
    results["local_outlier_factor"] = {
        **compute_classification_metrics(y_true, lof_pred, lof_scores, scenarios),
        "threshold": round(-lof_offset, 4),
        "avg_batch_ms_per_event": round(lof_elapsed_ms, 4),
    }

    # 4. Kernel-based boundary detector: One-Class SVM
    svm_pipeline = Pipeline(
        [
            ("preprocessor", _build_preprocessor()),
            ("model", OneClassSVM(kernel="rbf", nu=contamination, gamma="scale")),
        ]
    )
    svm_pipeline.fit(X_train)
    t0 = time.perf_counter()
    svm_decision = svm_pipeline.decision_function(X_eval)
    svm_elapsed_ms = (time.perf_counter() - t0) * 1000 / max(1, len(eval_rows))
    svm_scores = -svm_decision
    svm_pred = (svm_decision < 0.0).astype(int)
    results["one_class_svm"] = {
        **compute_classification_metrics(y_true, svm_pred, svm_scores, scenarios),
        "threshold": 0.0,
        "avg_batch_ms_per_event": round(svm_elapsed_ms, 4),
    }

    # 5. Ensemble: rank-averaged Isolation Forest + Local Outlier Factor
    ens_ref = 0.5 * _rank_normalize(iso_ref_scores, iso_ref_scores) + 0.5 * _rank_normalize(
        lof_ref_scores, lof_ref_scores
    )
    ens_eval = 0.5 * _rank_normalize(iso_scores, iso_ref_scores) + 0.5 * _rank_normalize(
        lof_scores, lof_ref_scores
    )
    ens_threshold = float(np.quantile(ens_ref, 1.0 - contamination))
    ens_pred = (ens_eval > ens_threshold).astype(int)
    results["ensemble_if_lof"] = {
        **compute_classification_metrics(y_true, ens_pred, ens_eval, scenarios),
        "threshold": round(ens_threshold, 4),
        "avg_batch_ms_per_event": round(iso_elapsed_ms + lof_elapsed_ms, 4),
    }

    best_model = max(
        results.items(),
        key=lambda item: (item[1]["pr_auc"] or 0.0, item[1]["f1"]),
    )[0]

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "train_records": len(train_rows),
        "reference_records": len(ref_rows),
        "eval_records": len(eval_rows),
        "train_seed": train_seed,
        "eval_seed": eval_seed,
        "contamination": contamination,
        "best_by_pr_auc": best_model,
        "models": results,
        "note": "Synthetic benchmark for relative model comparison; not production fraud accuracy.",
    }
    if save_report:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
        )
    return report


def _print_report(report: dict[str, Any]) -> None:
    print(
        f"RevenueGuard Multi-Model Benchmark "
        f"(train={report['train_records']}, eval={report['eval_records']}, "
        f"contamination={report['contamination']})"
    )
    print("-" * 88)
    print(
        f"{'Model':<24} {'Prec':>7} {'Recall':>7} {'F1':>7} {'FPR':>7} "
        f"{'ROC-AUC':>8} {'PR-AUC':>8} {'ms/evt':>7}"
    )
    print("-" * 88)
    for name, metrics in report["models"].items():
        roc = f"{metrics['roc_auc']:.4f}" if metrics["roc_auc"] is not None else "n/a"
        pr = f"{metrics['pr_auc']:.4f}" if metrics["pr_auc"] is not None else "n/a"
        print(
            f"{name:<24} {metrics['precision']:>6.2%} {metrics['recall']:>6.2%} "
            f"{metrics['f1']:>6.2%} {metrics['false_positive_rate']:>6.2%} "
            f"{roc:>8} {pr:>8} {metrics['avg_batch_ms_per_event']:>7.4f}"
        )
    print("-" * 88)
    print(f"Best model by PR-AUC: {report['best_by_pr_auc']}")
    print(report["note"])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run multi-model anomaly detection benchmark for RevenueGuard"
    )
    parser.add_argument("--train-records", type=int, default=1500)
    parser.add_argument("--train-seed", type=int, default=42)
    parser.add_argument("--eval-seed", type=int, default=2025)
    parser.add_argument("--normal-count", type=int, default=100)
    parser.add_argument("--anomaly-count", type=int, default=30)
    parser.add_argument("--contamination", type=float, default=0.07)
    args = parser.parse_args()
    report = run_experiments(
        train_records=args.train_records,
        train_seed=args.train_seed,
        eval_seed=args.eval_seed,
        normal_count=args.normal_count,
        anomaly_count=args.anomaly_count,
        contamination=args.contamination,
    )
    _print_report(report)
    print(f"Saved report to {LATEST_REPORT_PATH}")


if __name__ == "__main__":
    main()
