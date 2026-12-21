from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from backend.app.detection.features import NUMERIC_FEATURES

# Robust MAD-to-std conversion factor for a normal distribution.
_MAD_SCALE = 1.4826
_EPS = 1e-9


def compute_feature_baselines(
    rows: Sequence[Mapping[str, float | str]],
) -> dict[str, dict[str, float]]:
    """Compute robust summary statistics for each numeric feature from normal training rows."""
    baselines: dict[str, dict[str, float]] = {}
    for name in NUMERIC_FEATURES:
        values = np.asarray([float(row[name]) for row in rows], dtype=float)
        if values.size == 0:
            continue
        median = float(np.median(values))
        q25 = float(np.percentile(values, 25))
        q75 = float(np.percentile(values, 75))
        iqr = q75 - q25
        mad = float(np.median(np.abs(values - median)))
        mean = float(np.mean(values))
        std = float(np.std(values))
        robust_scale = max(mad * _MAD_SCALE, iqr / 1.349 if iqr > 0 else 0.0, std, _EPS)
        # Store 10-bin histogram edges from training quantiles for PSI drift monitoring.
        edges = np.unique(np.quantile(values, np.linspace(0.0, 1.0, 11)))
        if edges.size < 2:
            edges = np.array([median - 1.0, median + 1.0], dtype=float)
        baselines[name] = {
            "mean": round(mean, 6),
            "std": round(std, 6),
            "median": round(median, 6),
            "iqr": round(iqr, 6),
            "mad": round(mad, 6),
            "robust_scale": round(robust_scale, 6),
            "p05": round(float(np.percentile(values, 5)), 6),
            "p50": round(median, 6),
            "p95": round(float(np.percentile(values, 95)), 6),
            "p99": round(float(np.percentile(values, 99)), 6),
            "min": round(float(np.min(values)), 6),
            "max": round(float(np.max(values)), 6),
            "bin_edges": [round(float(edge), 6) for edge in edges],
        }
    return baselines


def explain_features(
    features: Mapping[str, float | str],
    baselines: Mapping[str, Mapping[str, Any]] | None,
    *,
    top_k: int = 3,
) -> dict[str, Any]:
    """Return top contributing numeric features ranked by robust deviation from normal."""
    if not baselines:
        return {"top_contributors": [], "summary": "No feature baseline available."}

    contributions: list[dict[str, Any]] = []
    for name in NUMERIC_FEATURES:
        if name not in features or name not in baselines:
            continue
        stats = baselines[name]
        value = float(features[name])
        median = float(stats["median"])
        raw_scale = float(stats.get("robust_scale", stats.get("std", 1.0)))
        raw_std = float(stats.get("std", raw_scale))
        # Ignore near-constant baseline features to avoid floating-point noise explosions.
        if max(raw_scale, raw_std) < 1e-4:
            continue
        scale = max(raw_scale, 1e-2)
        z_score = (value - median) / scale
        if not math.isfinite(z_score):
            continue
        direction = "high" if z_score > 0.5 else ("low" if z_score < -0.5 else "normal")
        contributions.append(
            {
                "feature": name,
                "value": round(value, 4),
                "baseline_median": round(median, 4),
                "baseline_p95": round(float(stats.get("p95", median)), 4),
                "robust_z_score": round(z_score, 3),
                "abs_deviation": round(abs(z_score), 3),
                "direction": direction,
            }
        )

    contributions.sort(key=lambda item: item["abs_deviation"], reverse=True)
    top_contributors = contributions[: max(1, top_k)]
    summary_parts = [
        f"{item['feature']}={item['value']:.2f} "
        f"(median {item['baseline_median']:.2f}, {item['robust_z_score']:+.1f}z)"
        for item in top_contributors
    ]
    summary = (
        "Top drivers: " + ", ".join(summary_parts)
        if summary_parts
        else "No notable feature deviations."
    )
    return {
        "top_contributors": top_contributors,
        "summary": summary,
    }
