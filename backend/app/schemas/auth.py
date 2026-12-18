"""Pydantic schemas for authentication and role-based access control (RBAC)."""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Union
import uuid
from pydantic import BaseModel, Field, field_validator


class UserRole(str, Enum):
    """Approved application roles for ExacerbAlert."""

    CLINICIAN = "clinician"
    ADMINISTRATOR = "administrator"


class AuthenticatedUser(BaseModel):
    """Authenticated user context extracted from verified JWT claims."""

    id: str = Field(..., description="Unique user identifier (Supabase auth.users UUID)")
    email: Optional[str] = Field(default=None, description="User email address")
    role: Optional[UserRole] = Field(default=None, description="Assigned role from server-controlled app_metadata")
    patient_ids: List[str] = Field(
        default_factory=list,
        description="List of authorized patient IDs assigned to this clinician",
    )
    app_metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description="Server-controlled app_metadata from Supabase Auth",
    )

    def can_access_patient(self, patient_id: Union[str, int]) -> bool:
        """Evaluate if user is authorized to access records for a given patient.

        Rules:
        - Clinicians: Authorized strictly if patient_id is present in patient_ids.
        - Administrators: Least privilege enforced. Clinical access requires explicit
          clinical patient assignment or permission in app_metadata.
        - Unassigned/empty: Denied by default.
        """
        pid_str = str(patient_id)
        authorized_set = {str(p) for p in self.patient_ids}
        return pid_str in authorized_set


class UserResponse(BaseModel):
    """Public user response for admin management views."""

    id: str
    email: Optional[str] = None
    role: Optional[UserRole] = None
    patient_ids: List[str] = Field(default_factory=list)
    created_at: Optional[datetime] = None


class RoleAssignmentRequest(BaseModel):
    """Request payload for an administrator assigning a role."""

    role: UserRole = Field(..., description="Role to assign to the target user")


class PatientAccessAssignmentRequest(BaseModel):
    """Request payload for an administrator assigning patient permissions."""

    patient_ids: List[str] = Field(
        ...,
        description="List of patient IDs the clinician is permitted to access",
    )


class PatientAssignmentCreateRequest(BaseModel):
    """Request payload for creating a clinician-patient assignment."""

    clinician_id: str = Field(..., description="Target clinician user UUID")
    patient_id: int = Field(..., gt=0, description="Target patient ID")

    @field_validator("clinician_id")
    @classmethod
    def validate_clinician_uuid(cls, value: str) -> str:
        """Require a well-formed UUID and normalize it to canonical lower-case form."""
        try:
            return str(uuid.UUID(str(value).strip()))
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("clinician_id must be a valid UUID") from exc


class PatientAssignmentResponse(BaseModel):
    """Authoritative response representing a clinician-patient assignment."""

    id: int = Field(..., description="Assignment unique identifier")
    clinician_id: str = Field(..., description="Clinician UUID")
    patient_id: int = Field(..., description="Patient ID")
    assigned_at: datetime = Field(..., description="Timestamp of assignment")
    assigned_by: str = Field(..., description="Administrator UUID who created the assignment")
    revoked_at: Optional[datetime] = Field(None, description="Timestamp of revocation if revoked")
    revoked_by: Optional[str] = Field(None, description="Administrator UUID who revoked the assignment")


class AuthMeResponse(BaseModel):
    """User profile and active permissions response for /auth/me."""

    id: str
    email: Optional[str] = None
    role: Optional[UserRole] = None
    patient_ids: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(
        default_factory=list,
        description="Computed permission capabilities for the active session",
    )
