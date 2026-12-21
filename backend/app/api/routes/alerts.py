from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from backend.app.db.session import get_db
from backend.app.schemas.alert import (
    AlertFeedbackRequest,
    AlertListResponse,
    AlertResponse,
    AlertStatsResponse,
    AlertStatusUpdate,
)
from backend.app.services.alerts import (
    get_alert_by_id,
    get_alert_stats,
    get_alerts,
    record_alert_feedback,
    update_alert_status,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/alerts", tags=["alerts"])


@router.get("", response_model=AlertListResponse)
def list_alerts(
    db: Annotated[Session, Depends(get_db)],
    severity: Annotated[
        str | None, Query(pattern="(?i)^(LOW|MEDIUM|HIGH|CRITICAL)$")
    ] = None,
    alert_status: Annotated[
        str | None, Query(alias="status", pattern="(?i)^(OPEN|ACKNOWLEDGED|RESOLVED)$")
    ] = None,
    date_from: Annotated[
        datetime | None,
        Query(description="Filter alerts created after this ISO 8601 timestamp"),
    ] = None,
    date_to: Annotated[
        datetime | None,
        Query(description="Filter alerts created before this ISO 8601 timestamp"),
    ] = None,
    offset: Annotated[int, Query(ge=0, description="Pagination offset")] = 0,
    limit: Annotated[int, Query(ge=1, le=200, description="Page size")] = 50,
) -> AlertListResponse:

    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from must be earlier than or equal to date_to",
        )

    alerts, total = get_alerts(
        db,
        severity=severity,
        status=alert_status,
        date_from=date_from,
        date_to=date_to,
        offset=offset,
        limit=limit,
    )
    return AlertListResponse(
        alerts=[AlertResponse.model_validate(a) for a in alerts],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get("/stats", response_model=AlertStatsResponse)
def alert_statistics(
    db: Annotated[Session, Depends(get_db)],
) -> AlertStatsResponse:

    stats = get_alert_stats(db)
    return AlertStatsResponse(**stats)


@router.get("/{alert_id}", response_model=AlertResponse)
def get_alert(
    alert_id: int,
    db: Annotated[Session, Depends(get_db)],
) -> AlertResponse:

    alert = get_alert_by_id(db, alert_id)
    if alert is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Alert {alert_id} not found",
        )
    return AlertResponse.model_validate(alert)


@router.patch("/{alert_id}", response_model=AlertResponse)
def patch_alert_status(
    alert_id: int,
    body: AlertStatusUpdate,
    db: Annotated[Session, Depends(get_db)],
) -> AlertResponse:

    try:
        alert = update_alert_status(db, alert_id, body.status)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None

    if alert is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Alert {alert_id} not found",
        )
    return AlertResponse.model_validate(alert)


@router.post("/{alert_id}/feedback", response_model=AlertResponse)
def submit_alert_feedback(
    alert_id: int,
    body: AlertFeedbackRequest,
    db: Annotated[Session, Depends(get_db)],
) -> AlertResponse:
    """Attach a human-in-the-loop label (true_positive / false_positive / unsure) to an alert."""
    try:
        alert = record_alert_feedback(db, alert_id, body.label, body.note)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None

    if alert is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Alert {alert_id} not found",
        )
    return AlertResponse.model_validate(alert)

