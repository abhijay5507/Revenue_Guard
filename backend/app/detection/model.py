from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import IsolationForest
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from backend.app.detection.explain import explain_features
from backend.app.detection.features import (
    CATEGORICAL_FEATURES,
    FEATURE_NAMES,
    NUMERIC_FEATURES,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODEL_ARTIFACT_PATH = PROJECT_ROOT / "artifacts" / "isolation_forest.joblib"
MODEL_NAME = "RevenueGuard Isolation Forest"
MODEL_VERSION = "1.0.0"
MODEL_FORMAT_VERSION = 1


class ModelArtifactError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelPrediction:
    is_anomaly: bool
    raw_anomaly_score: float
    decision_score: float
    risk_score: float
    threshold: float
    metadata: dict[str, Any]
    top_contributors: tuple[dict[str, Any], ...] = ()
    explanation_summary: str = ""


def create_pipeline(
    contamination: float, seed: int, max_samples: int = 512
) -> Pipeline:
    numeric_indices = [FEATURE_NAMES.index(name) for name in NUMERIC_FEATURES]
    categorical_indices = [FEATURE_NAMES.index(name) for name in CATEGORICAL_FEATURES]
    preprocessing = ColumnTransformer(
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
    return Pipeline(
        [
            ("preprocessor", preprocessing),
            (
                "model",
                IsolationForest(
                    n_estimators=150,
                    contamination=contamination,
                    random_state=seed,
                    n_jobs=-1,
                    max_features=0.5,
                    max_samples=max_samples,
                ),
            ),
        ]
    )


@lru_cache(maxsize=1)
def load_model() -> dict[str, Any]:
    path = MODEL_ARTIFACT_PATH
    if not path.is_file():
        raise ModelArtifactError(
            f"Isolation Forest artifact is missing at {path}. "
            "Train it with `python -m backend.app.detection.train` before starting a worker."
        )
    try:
        bundle = joblib.load(path)
    except Exception as exc:
        raise ModelArtifactError(
            f"Could not load trusted model artifact at {path}"
        ) from exc

    if not isinstance(bundle, dict) or not {
        "model",
        "metadata",
        "reference_scores",
        "feature_names",
    }.issubset(bundle):
        raise ModelArtifactError("Model artifact has an unsupported structure")
    metadata = bundle["metadata"]
    if not isinstance(metadata, dict):
        raise ModelArtifactError("Model artifact metadata is invalid")
    if (
        metadata.get("model_format_version") != MODEL_FORMAT_VERSION
        or metadata.get("model_version") != MODEL_VERSION
        or metadata.get("sklearn_version") != sklearn.__version__
        or not isinstance(bundle["feature_names"], list)
        or tuple(bundle["feature_names"]) != FEATURE_NAMES
    ):
        raise ModelArtifactError(
            "Model artifact is incompatible with this code or scikit-learn version; retrain it."
        )
    if any(
        not hasattr(bundle["model"], method)
        for method in ("predict", "score_samples", "decision_function")
    ):
        raise ModelArtifactError(
            "Model artifact does not contain a compatible Isolation Forest"
        )
    reference_scores = np.asarray(bundle["reference_scores"], dtype=float)
    if reference_scores.size < 20 or not np.isfinite(reference_scores).all():
        raise ModelArtifactError(
            "Model artifact has invalid calibration reference scores"
        )
    bundle["reference_scores"] = np.sort(reference_scores)
    return bundle


def predict_features(features: dict[str, float | str]) -> ModelPrediction:
    if set(features) != set(FEATURE_NAMES):
        raise ValueError("Feature names do not match the trained model schema")
    row = np.asarray([[features[name] for name in FEATURE_NAMES]], dtype=object)
    bundle = load_model()
    model = bundle["model"]
    estimator = model.named_steps["model"]
    threshold = float(estimator.offset_)

    # Single tree-traversal pass: mathematically identical to decision_function and predict.
    raw_score = float(model.score_samples(row)[0])
    decision_score = raw_score - threshold
    is_anomaly = decision_score < 0.0

    reference_scores = bundle["reference_scores"]
    normal_percentile = float(
        np.searchsorted(reference_scores, raw_score, side="left")
        / len(reference_scores)
    )
    risk_score = float(min(100.0, max(0.0, (1.0 - normal_percentile) * 100.0)))
    if is_anomaly:
        risk_score = max(75.0, risk_score)
    else:
        risk_score = min(74.0, risk_score)

    explanation = explain_features(features, bundle.get("feature_baselines"))
    return ModelPrediction(
        is_anomaly=is_anomaly,
        raw_anomaly_score=raw_score,
        decision_score=decision_score,
        risk_score=float(round(risk_score, 2)),
        threshold=threshold,
        metadata=bundle["metadata"],
        top_contributors=tuple(explanation["top_contributors"]),
        explanation_summary=str(explanation["summary"]),
    )


def write_artifact(bundle: dict[str, Any], path: Path = MODEL_ARTIFACT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    joblib.dump(bundle, temporary_path)
    temporary_path.replace(path)
    metadata_path = path.with_suffix(".json")
    metadata_temporary = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
    metadata_temporary.write_text(
        json.dumps(bundle["metadata"], indent=2, sort_keys=True), encoding="utf-8"
    )
    metadata_temporary.replace(metadata_path)
