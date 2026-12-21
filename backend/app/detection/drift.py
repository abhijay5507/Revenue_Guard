from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
from scipy.stats import ks_2samp

from backend.app.detection.features import NUMERIC_FEATURES

_EPS = 1e-6


def classify_psi(psi: float) -> str:
    if psi < 0.1:
        return "STABLE"
    if psi < 0.25:
        return "MODERATE_DRIFT"
    return "SIGNIFICANT_DRIFT"


def compute_psi(
    expected: Sequence[float] | np.ndarray,
    actual: Sequence[float] | np.ndarray,
    *,
    bin_edges: Sequence[float] | np.ndarray | None = None,
    bins: int = 10,
) -> float:
    """Compute Population Stability Index (PSI) between reference and live samples."""
    expected_arr = np.asarray(expected, dtype=float)
    actual_arr = np.asarray(actual, dtype=float)
    expected_arr = expected_arr[np.isfinite(expected_arr)]
    actual_arr = actual_arr[np.isfinite(actual_arr)]
    if expected_arr.size < 2 or actual_arr.size < 2:
        return 0.0

    if bin_edges is not None:
        edges = np.asarray(bin_edges, dtype=float)
    else:
        edges = np.unique(np.quantile(expected_arr, np.linspace(0.0, 1.0, bins + 1)))
    if edges.size < 2:
        return 0.0

    # Expand outermost edges so out-of-range live observations are counted in end bins.
    edges = edges.copy()
    edges[0] = -np.inf
    edges[-1] = np.inf

    expected_counts, _ = np.histogram(expected_arr, bins=edges)
    actual_counts, _ = np.histogram(actual_arr, bins=edges)

    expected_pct = np.clip(expected_counts / max(1, expected_counts.sum()), _EPS, 1.0)
    actual_pct = np.clip(actual_counts / max(1, actual_counts.sum()), _EPS, 1.0)
    psi = float(np.sum((actual_pct - expected_pct) * np.log(actual_pct / expected_pct)))
    return round(max(0.0, psi), 6)


def compute_ks_drift(
    expected: Sequence[float] | np.ndarray,
    actual: Sequence[float] | np.ndarray,
) -> dict[str, float]:
    """Compute two-sample Kolmogorov-Smirnov test statistic and p-value."""
    expected_arr = np.asarray(expected, dtype=float)
    actual_arr = np.asarray(actual, dtype=float)
    expected_arr = expected_arr[np.isfinite(expected_arr)]
    actual_arr = actual_arr[np.isfinite(actual_arr)]
    if expected_arr.size < 2 or actual_arr.size < 2:
        return {"ks_statistic": 0.0, "p_value": 1.0}
    result = ks_2samp(expected_arr, actual_arr)
    return {
        "ks_statistic": round(float(result.statistic), 6),
        "p_value": round(float(result.pvalue), 6),
    }


def analyze_drift(
    reference_features: Mapping[str, Sequence[float]],
    live_features: Mapping[str, Sequence[float]],
    *,
    reference_scores: Sequence[float] | np.ndarray | None = None,
    live_scores: Sequence[float] | np.ndarray | None = None,
    feature_baselines: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate feature-level and score-level drift against training reference distributions."""
    feature_report: dict[str, dict[str, Any]] = {}
    max_psi = 0.0
    drifted_features: list[str] = []

    for name in NUMERIC_FEATURES:
        ref = reference_features.get(name, ())
        live = live_features.get(name, ())
        if len(ref) < 2 or len(live) < 2:
            continue
        edges = None
        if feature_baselines and name in feature_baselines:
            edges = feature_baselines[name].get("bin_edges")
        psi = compute_psi(ref, live, bin_edges=edges)
        ks = compute_ks_drift(ref, live)
        status = classify_psi(psi)
        max_psi = max(max_psi, psi)
        if status == "SIGNIFICANT_DRIFT":
            drifted_features.append(name)
        feature_report[name] = {
            "psi": psi,
            "status": status,
            "reference_mean": round(float(np.mean(ref)), 4),
            "live_mean": round(float(np.mean(live)), 4),
            **ks,
        }

    score_report: dict[str, Any] | None = None
    if (
        reference_scores is not None
        and live_scores is not None
        and len(reference_scores) >= 2
        and len(live_scores) >= 2
    ):
        score_psi = compute_psi(reference_scores, live_scores)
        score_ks = compute_ks_drift(reference_scores, live_scores)
        score_status = classify_psi(score_psi)
        max_psi = max(max_psi, score_psi)
        score_report = {
            "psi": score_psi,
            "status": score_status,
            "reference_mean": round(float(np.mean(reference_scores)), 4),
            "live_mean": round(float(np.mean(live_scores)), 4),
            **score_ks,
        }

    return {
        "overall_status": classify_psi(max_psi),
        "max_psi": round(max_psi, 6),
        "drifted_features": drifted_features,
        "features": feature_report,
        "score_drift": score_report,
    }
