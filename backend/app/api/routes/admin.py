"""Administrator endpoints for user management and RBAC policy enforcement."""

from datetime import datetime, timezone
import json
import logging
from typing import List
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.app.core.actor_claims import issue_actor_claim, set_transaction_actor_claim
from backend.app.core.auth import get_current_user, require_authoritative_user, require_role
from backend.app.database import get_db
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
            return users
        except Exception as exc:
            db.rollback()
            err_msg = str(exc)
            if "FORBIDDEN_ROLE" in err_msg or "28000" in err_msg:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Only active administrators can list the user directory.",
                )
            logger.error(f"Protected user-directory gateway failed: {exc}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "AUTH_STATUS_UNAVAILABLE", "message": "Unable to retrieve user directory."},
            ) from exc

    # Isolated SQLite unit-test path: derive patient_ids strictly from clinician_patient_assignments
    from backend.app.config import settings
    if settings.ENVIRONMENT != "testing":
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
        logger.error(f"Failed to query test user directory: {exc}")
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
    user_id: str,
    payload: RoleAssignmentRequest,
    request: Request,
    current_user: AuthenticatedUser = Depends(require_authoritative_user(UserRole.ADMINISTRATOR)),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Update role using database-enforced actor claims and public.update_user_role. Fail-closed on error."""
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
            err_msg = str(exc)
            if "TARGET_USER_NOT_FOUND" in err_msg or "P0002" in err_msg:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User with ID '{user_id}' not found.",
                )
            elif "SELF_DEMOTION_FORBIDDEN" in err_msg:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Self-demotion protection: Administrators cannot remove their own administrator privileges.",
                )
            elif "FORBIDDEN_ROLE" in err_msg or "28000" in err_msg:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Only administrators can assign roles.",
                )
            else:
                logger.error(f"Failed to update user role for {user_id}: {exc}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to update role for user '{user_id}'.",
                )
    else:
        # Fallback for SQLite in-memory test environments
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
            logger.error(f"Failed to update user role for {user_id}: {exc}")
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
    user_id: str,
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
            logger.error(f"Failed to list clinician-patient assignments: {exc}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "AUTH_STATUS_UNAVAILABLE", "message": "Unable to retrieve patient assignments."},
            ) from exc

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
            err_msg = str(exc)
            if "DUPLICATE_ACTIVE_ASSIGNMENT" in err_msg or "23505" in err_msg:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Active assignment already exists for clinician {payload.clinician_id} and patient {payload.patient_id}.",
                )
            elif "TARGET_CLINICIAN_NOT_FOUND" in err_msg or "PATIENT_NOT_FOUND" in err_msg:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=err_msg)
            elif "TARGET_NOT_A_CLINICIAN" in err_msg or "TARGET_CLINICIAN_BANNED" in err_msg or "TARGET_CLINICIAN_DELETED" in err_msg:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)
            elif "FORBIDDEN_ROLE" in err_msg or "28000" in err_msg:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden: Only administrators can create assignments.")
            else:
                logger.error(f"Failed to create assignment: {exc}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Assignment creation failed.")
    else:
        # Fallback for SQLite in-memory test environments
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
    assignment_id: int,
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
            err_msg = str(exc)
            if "ASSIGNMENT_NOT_FOUND" in err_msg:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Assignment with ID {assignment_id} not found.")
            elif "ASSIGNMENT_ALREADY_REVOKED" in err_msg:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is already revoked.")
            elif "FORBIDDEN_ROLE" in err_msg or "28000" in err_msg:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden: Only administrators can revoke assignments.")
            else:
                logger.error(f"Failed to revoke assignment {assignment_id}: {exc}")
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Assignment revocation failed.")
    else:
        # Fallback for SQLite in-memory test environments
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
