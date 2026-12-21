from __future__ import annotations

import json
from collections import defaultdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.db.session import get_db
from backend.app.detection.drift import analyze_drift
from backend.app.detection.experiments import LATEST_REPORT_PATH
from backend.app.detection.features import NUMERIC_FEATURES
from backend.app.detection.model import ModelArtifactError, load_model
from backend.app.models.alert import Alert
from backend.app.schemas.alert import FeedbackSummaryResponse
from backend.app.services.alerts import get_feedback_summary

router = APIRouter(prefix="/ml", tags=["ml"])


@router.get("/model")
def active_model_info() -> dict[str, Any]:
    """Return active model metadata, feature schema, and baseline summary."""
    try:
        bundle = load_model()
    except ModelArtifactError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None

    return {
        "metadata": bundle["metadata"],
        "feature_names": bundle["feature_names"],
        "has_feature_baselines": "feature_baselines" in bundle,
        "has_reference_features": "reference_features" in bundle,
    }


@router.get("/drift")
def model_drift_report(
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[
        int, Query(ge=2, le=5000, description="Recent alerts to include in drift check")
    ] = 500,
) -> dict[str, Any]:
    """Compute PSI and KS-test drift comparing recent alert features/scores vs training baseline."""
    try:
        bundle = load_model()
    except ModelArtifactError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None

    rows = (
        db.execute(
            select(Alert.detection_details)
            .order_by(Alert.created_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )

    live_features: dict[str, list[float]] = defaultdict(list)
    live_scores: list[float] = []
    for details in rows:
        if not isinstance(details, dict):
            continue
        raw_score = details.get("raw_anomaly_score")
        if isinstance(raw_score, (int, float)):
            live_scores.append(float(raw_score))
        features = details.get("features")
        if isinstance(features, dict):
            for name in NUMERIC_FEATURES:
                value = features.get(name)
                if isinstance(value, (int, float)):
                    live_features[name].append(float(value))

    report = analyze_drift(
        bundle.get("reference_features", {}),
        live_features,
        reference_scores=bundle.get("reference_scores"),
        live_scores=live_scores,
        feature_baselines=bundle.get("feature_baselines"),
    )
    return {
        "sample_count": len(rows),
        "model_version": bundle["metadata"].get("model_version"),
        **report,
    }


@router.get("/feedback/summary", response_model=FeedbackSummaryResponse)
def feedback_summary(
    db: Annotated[Session, Depends(get_db)],
) -> FeedbackSummaryResponse:
    """Summarize human-in-the-loop operator feedback labels and empirical precision."""
    return FeedbackSummaryResponse(**get_feedback_summary(db))


@router.get("/experiments")
def latest_experiments() -> dict[str, Any]:
    """Return the latest saved multi-model benchmark report if available."""
    if not LATEST_REPORT_PATH.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "No experiment report found. "
                "Run `python -m backend.app.detection.experiments` first."
            ),
        )
    return json.loads(LATEST_REPORT_PATH.read_text(encoding="utf-8"))
