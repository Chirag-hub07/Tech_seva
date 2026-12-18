"""API endpoints for Clinical Alert resources with RBAC enforcement."""

from datetime import datetime, timezone
import logging
from typing import Annotated, Optional
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend.app.api.routes.patients import get_patient_or_404
from backend.app.core.actor_claims import issue_actor_claim, set_transaction_actor_claim
from backend.app.core.auth import require_authoritative_user, verify_patient_access
from backend.app.core.db_errors import GatewayErrorResponse, raise_database_http_error
from backend.app.database import get_db, require_test_database_fallback
from backend.app.models import Alert, ClinicianPatientAssignment
from backend.app.schemas.alert import AlertListResponse, AlertResponse, AlertStatus
from backend.app.schemas.auth import AuthenticatedUser, UserRole

logger = logging.getLogger("backend.app.alerts")

router = APIRouter(tags=["Alerts"])


@router.get(
    "/patients/{patient_id}/alerts",
    response_model=AlertListResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Patient Alerts",
    description=(
        "Retrieve risk notifications for an existing patient. "
        "Supports filtering by lifecycle status (pending, acknowledged, resolved). "
        "Returns an empty collection if no alerts exist. Requires patient authorization."
    ),
)
def get_patient_alerts(
    patient_id: Annotated[int, Path(gt=0, description="Patient identifier")],
    status_filter: Optional[AlertStatus] = Query(None, alias="status", description="Filter by status: pending, acknowledged, resolved"),
    limit: int = Query(100, ge=1, le=500, description="Page limit"),
    offset: int = Query(0, ge=0, description="Page offset"),
    current_user: AuthenticatedUser = Depends(
        require_authoritative_user([UserRole.CLINICIAN, UserRole.ADMINISTRATOR])
    ),
    db: Session = Depends(get_db),
) -> AlertListResponse:
    """Retrieve alerts for an existing patient with patient access check."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    # 1. Verify patient-level access with authoritative database session
    verify_patient_access(patient_id, current_user, db=db)

    # 2. Verify patient exists (raises 404 if missing)
    get_patient_or_404(patient_id, db)

    # 3. Base query
    filters = [Alert.patient_id == patient_id]
    if status_filter:
        filters.append(Alert.status == status_filter.value)

    query = select(Alert).where(*filters).order_by(Alert.created_at.desc(), Alert.id.desc())
    count_query = select(func.count()).select_from(Alert).where(*filters)

    total = db.scalar(count_query) or 0
    records = db.scalars(query.limit(limit).offset(offset)).all()

    return AlertListResponse(
        items=[AlertResponse.model_validate(a) for a in records],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/alerts/{alert_id}/acknowledge",
    response_model=AlertResponse,
    status_code=status.HTTP_200_OK,
    summary="Acknowledge Alert",
    description="Acknowledge a pending clinical alert using database-enforced actor claims.",
)
def acknowledge_alert(
    alert_id: Annotated[int, Path(gt=0, description="Alert identifier")],
    request: Request,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.CLINICIAN)),
    db: Session = Depends(get_db),
) -> AlertResponse:
    """Acknowledge a pending clinical alert via database-enforced actor claims."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    # Administrators MUST NOT acknowledge alerts
    if current_user.role != UserRole.CLINICIAN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only assigned clinicians are authorized to acknowledge alerts.",
        )

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")[:256] if request.headers.get("user-agent") else None

    # Issue short-lived actor claim bound to this specific alert and clinician
    token = issue_actor_claim(
        actor_id=current_user.id,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id=str(alert_id),
    )

    if db.bind and db.bind.dialect.name == "postgresql":
        set_transaction_actor_claim(db, token)
        try:
            query = text("""
                SELECT id, patient_id, prediction_id, alert_level, status,
                       deduplication_key, acknowledged_at, resolved_at, created_at
                FROM public.acknowledge_alert(:alert_id, :ip, :ua)
            """)
            row = db.execute(
                query,
                {"alert_id": alert_id, "ip": client_ip, "ua": user_agent},
            ).fetchone()
            if row is None:
                # The protected gateway must return the affected row; treat anything else as a failure.
                raise RuntimeError("Protected database gateway returned no row.")
            db.commit()
            return AlertResponse(
                id=row.id,
                patient_id=row.patient_id,
                prediction_id=row.prediction_id,
                alert_level=row.alert_level,
                status=row.status,
                message=f"Alert {row.id} for patient {row.patient_id} ({row.alert_level})",
                deduplication_key=row.deduplication_key,
                acknowledged_at=row.acknowledged_at,
                resolved_at=row.resolved_at,
                created_at=row.created_at,
            )
        except Exception as exc:
            db.rollback()
            raise_database_http_error(
                logger,
                "acknowledge_alert",
                exc,
                fallback=GatewayErrorResponse(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "ALERT_ACKNOWLEDGE_FAILED",
                    "Failed to acknowledge alert.",
                ),
                alert_id=alert_id,
            )
    else:
        # Fallback for SQLite in-memory test environments
        require_test_database_fallback(db)
        alert = db.query(Alert).filter(Alert.id == alert_id).first()
        if not alert:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Alert with ID {alert_id} not found.")
        if alert.status != "pending":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Alert is not in pending status.")
        # Check active assignment in SQLite
        assignment = db.query(ClinicianPatientAssignment).filter(
            ClinicianPatientAssignment.clinician_id == current_user.id,
            ClinicianPatientAssignment.patient_id == alert.patient_id,
            ClinicianPatientAssignment.revoked_at.is_(None),
        ).first()
        if not assignment:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden: Clinician is not actively assigned to this patient.")
        alert.status = "acknowledged"
        alert.acknowledged_at = datetime.now(timezone.utc)
        db.commit()
        return AlertResponse.model_validate(alert)
