from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

ML_ANOMALY = "ML_ANOMALY"


class Severity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class RuleResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_code: str = Field(description="Detection identifier, for example ML_ANOMALY")
    triggered: bool = Field(description="Whether the rule was triggered")
    severity: Severity = Field(description="Severity when triggered")
    weight: float = Field(ge=0, le=100, description="Weight for risk scoring")
    reason: str = Field(description="Human-readable explanation")
    details: dict[str, Any] = Field(
        default_factory=dict, description="Additional context"
    )


class DetectionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    transaction_event_id: str
    triggered_rules: list[RuleResult] = Field(default_factory=list)
    risk_score: float = Field(ge=0, le=100, default=0)
    severity: Severity = Field(default=Severity.LOW)
    reasons: list[str] = Field(default_factory=list)

    @property
    def has_anomalies(self) -> bool:
        return len(self.triggered_rules) > 0
