"""Administrator endpoints for user management and RBAC policy enforcement."""

from datetime import datetime, timezone
import json
import uuid
import logging
from typing import Annotated, List
from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.app.core.actor_claims import issue_actor_claim, set_transaction_actor_claim
from backend.app.core.auth import get_current_user, require_authoritative_user, require_role
from backend.app.core.db_errors import GatewayErrorResponse, log_database_error, raise_database_http_error
from backend.app.database import get_db, is_test_database_fallback_allowed, require_test_database_fallback
from backend.app.models import ClinicianPatientAssignment
from backend.app.schemas.auth import (
    AuthenticatedUser,
    PatientAccessAssignmentRequest,
    PatientAssignmentCreateRequest,
    PatientAssignmentResponse,
    RoleAssignmentRequest,
    UserResponse,
    UserRole,
)

logger = logging.getLogger("backend.app.admin")

router = APIRouter(prefix="/admin", tags=["Administration"])


@router.get(
    "/users",
    response_model=List[UserResponse],
    status_code=status.HTTP_200_OK,
    summary="List managed users (Administrator only)",
    description="Retrieve all registered users and their assigned roles and patient access permissions.",
)
def list_users(
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> List[UserResponse]:
    """List users via the protected database gateway without direct auth.users access."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    if db.bind and db.bind.dialect.name == "postgresql":
        token = issue_actor_claim(
            actor_id=current_user.id,
            role="administrator",
            action="LIST_USERS",
            res_type="USER_DIRECTORY",
            res_id="ALL",
        )
        set_transaction_actor_claim(db, token)
        try:
            query = text("""
                SELECT id, email, role, patient_ids, created_at
                FROM public.list_auth_users_for_admin()
            """)
            rows = db.execute(query).fetchall()
            users = []
            for row in rows:
                role_enum = None
                if row.role:
                    try:
                        role_enum = UserRole(str(row.role).lower())
                    except ValueError:
                        pass
                patient_ids = [str(pid) for pid in (row.patient_ids or [])]
                users.append(
                    UserResponse(
                        id=str(row.id),
                        email=row.email,
                        role=role_enum,
                        patient_ids=patient_ids,
                        created_at=row.created_at,
                    )
                )
            # Commit so the claim's single-use JTI consumption persists; a rolled-back read would leave the
            # same LIST_USERS claim replayable for its remaining lifetime.
            db.commit()
            return users
        except Exception as exc:
            db.rollback()
            raise_database_http_error(
                logger,
                "list_users",
                exc,
                fallback=GatewayErrorResponse(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "AUTH_STATUS_UNAVAILABLE",
                    "Unable to retrieve user directory.",
                ),
            )

    # Isolated SQLite unit-test path (SQLite AND ENVIRONMENT=testing only): derive patient_ids strictly
    # from clinician_patient_assignments
    if not is_test_database_fallback_allowed(db):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "AUTH_STATUS_UNAVAILABLE", "message": "Authoritative PostgreSQL user directory is required."},
        )

    try:
        query = text(
            "SELECT id, email, raw_app_meta_data, created_at FROM auth.users WHERE deleted_at IS NULL ORDER BY created_at DESC"
        )
        rows = db.execute(query).fetchall()
        active_assignments = (
            db.query(ClinicianPatientAssignment)
            .filter(ClinicianPatientAssignment.revoked_at.is_(None))
            .order_by(ClinicianPatientAssignment.patient_id.asc())
            .all()
        )
        pids_by_clinician: dict[str, List[str]] = {}
        for assignment in active_assignments:
            cid = str(assignment.clinician_id)
            pids_by_clinician.setdefault(cid, []).append(str(assignment.patient_id))

        users = []
        for row in rows:
            app_meta = row.raw_app_meta_data or {}
            if isinstance(app_meta, str):
                try:
                    app_meta = json.loads(app_meta)
                except Exception:
                    app_meta = {}

            raw_role = app_meta.get("role")
            role_enum = None
            if raw_role:
                try:
                    role_enum = UserRole(str(raw_role).lower())
                except ValueError:
                    pass

            uid = str(row.id)
            users.append(
                UserResponse(
                    id=uid,
                    email=row.email,
                    role=role_enum,
                    patient_ids=pids_by_clinician.get(uid, []),
                    created_at=row.created_at,
                )
            )
        return users
    except Exception as exc:
        log_database_error(logger, "list_users_test_directory", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "AUTH_STATUS_UNAVAILABLE", "message": "Failed to retrieve users from database."},
        )


@router.post(
    "/users/{user_id}/role",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
    summary="Assign user role (Administrator only)",
    description="Assign an approved application role (clinician or administrator) to a user in app_metadata via signed actor claim.",
)
def assign_user_role(
    user_id: Annotated[uuid.UUID, Path(description="Target user UUID")],
    payload: RoleAssignmentRequest,
    request: Request,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Update role using database-enforced actor claims and public.update_user_role. Fail-closed on error."""
    user_id = str(user_id)  # canonical lower-case UUID (validated by FastAPI)
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    # Safeguard 1: Prevent self-promotion or non-admin privilege escalation
    if current_user.role != UserRole.ADMINISTRATOR:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only administrators can assign application roles.",
        )

    # Safeguard 2: Prevent administrators from accidentally demoting themselves if they are the sole admin
    if user_id == current_user.id and payload.role != UserRole.ADMINISTRATOR:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Self-demotion protection: Administrators cannot remove their own administrator privileges.",
        )

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")[:256] if request.headers.get("user-agent") else None

    # Issue short-lived actor claim bound to this role update
    token = issue_actor_claim(
        actor_id=current_user.id,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=user_id,
        extra_claims={"new_role": payload.role.value},
    )

    if db.bind and db.bind.dialect.name == "postgresql":
        set_transaction_actor_claim(db, token)
        try:
            query = text("""
                SELECT id, email, role, patient_ids, created_at
                FROM public.update_user_role(:user_id, :role, :ip, :ua)
            """)
            row = db.execute(
                query,
                {
                    "user_id": user_id,
                    "role": payload.role.value,
                    "ip": client_ip,
                    "ua": user_agent,
                },
            ).fetchone()
            if row is None:
                # The protected gateway must return the affected row; treat anything else as a failure.
                raise RuntimeError("Protected database gateway returned no row.")
            db.commit()

            patient_ids_raw = row.patient_ids or []
            if isinstance(patient_ids_raw, str):
                try:
                    patient_ids_raw = json.loads(patient_ids_raw)
                except Exception:
                    patient_ids_raw = []
            if isinstance(patient_ids_raw, list):
                patient_ids_list = [str(pid) for pid in patient_ids_raw]
            else:
                patient_ids_list = []

            return UserResponse(
                id=str(row.id),
                email=row.email,
                role=UserRole(row.role.lower()),
                patient_ids=patient_ids_list,
                created_at=row.created_at,
            )
        except Exception as exc:
            db.rollback()
            raise_database_http_error(
                logger,
                "update_user_role",
                exc,
                fallback=GatewayErrorResponse(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "ROLE_UPDATE_FAILED",
                    "Failed to update user role.",
                ),
                user_id=user_id,
            )
    else:
        # Fallback for SQLite in-memory test environments
        require_test_database_fallback(db)
        try:
            fetch_query = text("SELECT id, email, raw_app_meta_data, created_at FROM auth.users WHERE id = :uid")
            row = db.execute(fetch_query, {"uid": user_id}).fetchone()
            if not row:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User with ID '{user_id}' not found.",
                )

            app_meta = row.raw_app_meta_data or {}
            if isinstance(app_meta, str):
                app_meta = json.loads(app_meta)

            app_meta["role"] = payload.role.value
            app_meta["roles"] = [payload.role.value]

            update_query = text(
                "UPDATE auth.users SET raw_app_meta_data = :meta WHERE id = :uid"
            )
            db.execute(update_query, {"meta": json.dumps(app_meta), "uid": user_id})
            db.commit()

            return UserResponse(
                id=str(row.id),
                email=row.email,
                role=payload.role,
                patient_ids=app_meta.get("patient_ids", []),
                created_at=row.created_at,
            )
        except HTTPException:
            raise
        except Exception as exc:
            log_database_error(logger, "update_user_role_test_directory", exc, user_id=user_id)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to update role for user '{user_id}'.",
            )


@router.post(
    "/users/{user_id}/patient-access",
    response_model=UserResponse,
    status_code=status.HTTP_501_NOT_IMPLEMENTED,
    summary="Assign patient access permissions (Permanently Disabled)",
    description="Deprecated: Patient access is managed strictly via /admin/assignments backed by clinician_patient_assignments.",
)
def assign_patient_access(
    user_id: Annotated[uuid.UUID, Path(description="Target user UUID")],
    payload: PatientAccessAssignmentRequest,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Legacy metadata-based patient access is disabled. Fail with truthful 501."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="LEGACY_METADATA_DISABLED: Direct patient ID assignment via app_metadata is permanently disabled. Authoritative clinical access must be granted via /admin/assignments.",
    )


@router.get(
    "/assignments",
    response_model=List[PatientAssignmentResponse],
    status_code=status.HTTP_200_OK,
    summary="List clinician-patient assignments (Administrator only)",
    description="Retrieve authoritative clinician-patient assignments from clinician_patient_assignments.",
)
def list_assignments(
    active_only: bool = False,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> List[PatientAssignmentResponse]:
    """List clinician-patient assignments from the authoritative database table."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    if db.bind and db.bind.dialect.name == "postgresql":
        where_clause = "WHERE revoked_at IS NULL" if active_only else ""
        query = text(f"""
            SELECT id, clinician_id, patient_id, assigned_at, assigned_by, revoked_at, revoked_by
            FROM public.clinician_patient_assignments
            {where_clause}
            ORDER BY assigned_at DESC, id DESC
        """)
        try:
            rows = db.execute(query).fetchall()
            return [
                PatientAssignmentResponse(
                    id=row.id,
                    clinician_id=str(row.clinician_id),
                    patient_id=row.patient_id,
                    assigned_at=row.assigned_at,
                    assigned_by=str(row.assigned_by),
                    revoked_at=row.revoked_at,
                    revoked_by=str(row.revoked_by) if row.revoked_by else None,
                )
                for row in rows
            ]
        except Exception as exc:
            log_database_error(logger, "list_assignments", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "AUTH_STATUS_UNAVAILABLE", "message": "Unable to retrieve patient assignments."},
            ) from exc

    # Fallback for SQLite in-memory test environments
    require_test_database_fallback(db)
    q = db.query(ClinicianPatientAssignment)
    if active_only:
        q = q.filter(ClinicianPatientAssignment.revoked_at.is_(None))
    rows = q.order_by(
        ClinicianPatientAssignment.assigned_at.desc(),
        ClinicianPatientAssignment.id.desc(),
    ).all()
    return [
        PatientAssignmentResponse(
            id=row.id,
            clinician_id=str(row.clinician_id),
            patient_id=row.patient_id,
            assigned_at=row.assigned_at,
            assigned_by=str(row.assigned_by),
            revoked_at=row.revoked_at,
            revoked_by=str(row.revoked_by) if row.revoked_by else None,
        )
        for row in rows
    ]


@router.post(
    "/assignments",
    response_model=PatientAssignmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create clinician-patient assignment (Administrator only)",
    description="Assign a clinician to monitor a patient using database-enforced actor claims.",
)
def create_assignment(
    payload: PatientAssignmentCreateRequest,
    request: Request,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> PatientAssignmentResponse:
    """Create a clinician-patient assignment using database-enforced actor claim."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")[:256] if request.headers.get("user-agent") else None

    # Issue short-lived actor claim bound to this action and target pair
    token = issue_actor_claim(
        actor_id=current_user.id,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{payload.clinician_id}:{payload.patient_id}",
        extra_claims={
            "clinician_id": payload.clinician_id,
            "patient_id": payload.patient_id,
        },
    )

    if db.bind and db.bind.dialect.name == "postgresql":
        set_transaction_actor_claim(db, token)
        try:
            query = text("""
                SELECT id, clinician_id, patient_id, assigned_at, assigned_by, revoked_at, revoked_by
                FROM public.create_patient_assignment(:clinician_id, :patient_id, :ip, :ua)
            """)
            row = db.execute(
                query,
                {
                    "clinician_id": payload.clinician_id,
                    "patient_id": payload.patient_id,
                    "ip": client_ip,
                    "ua": user_agent,
                },
            ).fetchone()
            if row is None:
                # The protected gateway must return the affected row; treat anything else as a failure.
                raise RuntimeError("Protected database gateway returned no row.")
            db.commit()
            return PatientAssignmentResponse(
                id=row.id,
                clinician_id=str(row.clinician_id),
                patient_id=row.patient_id,
                assigned_at=row.assigned_at,
                assigned_by=str(row.assigned_by),
                revoked_at=row.revoked_at,
                revoked_by=str(row.revoked_by) if row.revoked_by else None,
            )
        except Exception as exc:
            db.rollback()
            raise_database_http_error(
                logger,
                "create_assignment",
                exc,
                fallback=GatewayErrorResponse(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "ASSIGNMENT_CREATE_FAILED",
                    "Assignment creation failed.",
                ),
                patient_id=payload.patient_id,
            )
    else:
        # Fallback for SQLite in-memory test environments
        require_test_database_fallback(db)
        cpa = ClinicianPatientAssignment(
            clinician_id=payload.clinician_id,
            patient_id=payload.patient_id,
            assigned_by=current_user.id,
        )
        db.add(cpa)
        db.commit()
        db.refresh(cpa)
        return PatientAssignmentResponse(
            id=cpa.id,
            clinician_id=str(cpa.clinician_id),
            patient_id=cpa.patient_id,
            assigned_at=cpa.assigned_at,
            assigned_by=str(cpa.assigned_by),
            revoked_at=cpa.revoked_at,
            revoked_by=str(cpa.revoked_by) if cpa.revoked_by else None,
        )


@router.post(
    "/assignments/{assignment_id}/revoke",
    response_model=PatientAssignmentResponse,
    status_code=status.HTTP_200_OK,
    summary="Revoke clinician-patient assignment (Administrator only)",
    description="Revoke an active clinician-patient assignment using database-enforced actor claims.",
)
def revoke_assignment(
    assignment_id: Annotated[int, Path(gt=0, description="Assignment identifier")],
    request: Request,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> PatientAssignmentResponse:
    """Revoke a clinician-patient assignment via database-enforced actor claim."""
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection is not available.",
        )

    client_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")[:256] if request.headers.get("user-agent") else None

    # Issue short-lived actor claim bound to this assignment revocation
    token = issue_actor_claim(
        actor_id=current_user.id,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(assignment_id),
    )

    if db.bind and db.bind.dialect.name == "postgresql":
        set_transaction_actor_claim(db, token)
        try:
            query = text("""
                SELECT id, clinician_id, patient_id, assigned_at, assigned_by, revoked_at, revoked_by
                FROM public.revoke_patient_assignment(:assignment_id, :ip, :ua)
            """)
            row = db.execute(
                query,
                {"assignment_id": assignment_id, "ip": client_ip, "ua": user_agent},
            ).fetchone()
            if row is None:
                # The protected gateway must return the affected row; treat anything else as a failure.
                raise RuntimeError("Protected database gateway returned no row.")
            db.commit()
            return PatientAssignmentResponse(
                id=row.id,
                clinician_id=str(row.clinician_id),
                patient_id=row.patient_id,
                assigned_at=row.assigned_at,
                assigned_by=str(row.assigned_by),
                revoked_at=row.revoked_at,
                revoked_by=str(row.revoked_by) if row.revoked_by else None,
            )
        except Exception as exc:
            db.rollback()
            raise_database_http_error(
                logger,
                "revoke_assignment",
                exc,
                fallback=GatewayErrorResponse(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "ASSIGNMENT_REVOKE_FAILED",
                    "Assignment revocation failed.",
                ),
                assignment_id=assignment_id,
            )
    else:
        # Fallback for SQLite in-memory test environments
        require_test_database_fallback(db)
        cpa = db.query(ClinicianPatientAssignment).filter(ClinicianPatientAssignment.id == assignment_id).first()
        if not cpa:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Assignment with ID {assignment_id} not found.")
        if cpa.revoked_at is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is already revoked.")
        cpa.revoked_at = datetime.now(timezone.utc)
        cpa.revoked_by = current_user.id
        db.commit()
        db.refresh(cpa)
        return PatientAssignmentResponse(
            id=cpa.id,
            clinician_id=str(cpa.clinician_id),
            patient_id=cpa.patient_id,
            assigned_at=cpa.assigned_at,
            assigned_by=str(cpa.assigned_by),
            revoked_at=cpa.revoked_at,
            revoked_by=str(cpa.revoked_by) if cpa.revoked_by else None,
        )
