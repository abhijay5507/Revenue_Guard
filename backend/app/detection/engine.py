from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from backend.app.detection.features import extract_features
from backend.app.detection.model import predict_features
from backend.app.detection.schemas import (
    ML_ANOMALY,
    DetectionResult,
    RuleResult,
    Severity,
)

logger = logging.getLogger(__name__)


def _severity(score: float) -> Severity:
    if score <= 25:
        return Severity.LOW
    if score <= 50:
        return Severity.MEDIUM
    if score <= 75:
        return Severity.HIGH
    return Severity.CRITICAL


class AnomalyDetectionEngine:
    def evaluate(
        self,
        transaction: Mapping[str, Any],
        history: Mapping[str, Any] | None = None,
    ) -> DetectionResult:
        event_id = str(transaction.get("event_id", ""))
        features = extract_features(transaction, history)
        prediction = predict_features(features)
        severity = _severity(prediction.risk_score)
        rules: list[RuleResult] = []
        reasons: list[str] = []

        if prediction.is_anomaly:
            reason = (
                f"Isolation Forest marked the event as anomalous "
                f"(calibrated risk score {prediction.risk_score:.1f}/100; "
                f"raw score {prediction.raw_anomaly_score:.6f})"
            )
            if prediction.explanation_summary:
                reason = f"{reason}. {prediction.explanation_summary}"
            reasons.append(reason)
            rules.append(
                RuleResult(
                    rule_code=ML_ANOMALY,
                    triggered=True,
                    severity=severity,
                    weight=prediction.risk_score,
                    reason=reason,
                    details={
                        "model_name": prediction.metadata["model_name"],
                        "model_version": prediction.metadata["model_version"],
                        "raw_anomaly_score": prediction.raw_anomaly_score,
                        "decision_score": prediction.decision_score,
                        "calibrated_risk_score": prediction.risk_score,
                        "threshold": prediction.threshold,
                        "contamination": prediction.metadata["contamination"],
                        "calibration_method": prediction.metadata["calibration_method"],
                        "explanation_summary": prediction.explanation_summary,
                        "top_contributors": list(prediction.top_contributors),
                        "features": features,
                    },
                )
            )

        logger.info(
            "Evaluated event %s with model %s: anomaly=%s risk_score=%.1f",
            event_id,
            prediction.metadata["model_version"],
            prediction.is_anomaly,
            prediction.risk_score,
            extra={
                "event_id": event_id,
                "risk_score": prediction.risk_score,
                "is_anomaly": prediction.is_anomaly,
            },
        )
        return DetectionResult(
            transaction_event_id=event_id,
            triggered_rules=rules,
            risk_score=prediction.risk_score,
            severity=severity,
            reasons=reasons,
        )
