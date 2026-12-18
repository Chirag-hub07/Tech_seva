"""Shared, leak-free mapping of database errors to safe HTTP responses and log summaries.

Classification relies ONLY on server-generated PostgreSQL diagnostics:
  1. the RAISE prefix at the start of the primary message (e.g. "ALERT_NOT_FOUND: ..."),
  2. the constraint name for integrity violations,
  3. the SQLSTATE code.

It never inspects the SQLAlchemy wrapper text (``str(exc)``), which embeds the SQL statement and bound
parameters (client IP, user agent, identifiers). Client-supplied values therefore cannot influence the
mapping, and responses and logs never contain raw database text or parameters.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, NoReturn, Optional

from fastapi import HTTPException, status

# Prefix format used by every protected gateway: an upper-case identifier at the very start of the message.
_PREFIX_RE = re.compile(r"^([A-Z][A-Z0-9_]{2,63}):")

ACTIVE_ASSIGNMENT_UNIQUE_INDEX = "idx_cpa_active_pair"


@dataclass(frozen=True)
class DatabaseErrorInfo:
    """Safe, structured description of a database error (contains no message text or parameters)."""

    error_class: str
    sqlstate: Optional[str]
    prefix: Optional[str]
    constraint: Optional[str]

    def log_summary(self) -> str:
        return (
            f"error_class={self.error_class} sqlstate={self.sqlstate or '-'} "
            f"prefix={self.prefix or '-'} constraint={self.constraint or '-'}"
        )


@dataclass(frozen=True)
class GatewayErrorResponse:
    """Safe HTTP response for a database error."""

    status_code: int
    code: str
    message: str


def _driver_error(exc: BaseException) -> BaseException:
    """Return the underlying DBAPI (psycopg) error if exc is a SQLAlchemy wrapper, else exc itself."""
    orig = getattr(exc, "orig", None)
    return orig if isinstance(orig, BaseException) else exc


def describe_db_error(exc: BaseException) -> DatabaseErrorInfo:
    """Extract safe diagnostics from a (possibly SQLAlchemy-wrapped) database error."""
    driver_error = _driver_error(exc)
    sqlstate = getattr(driver_error, "sqlstate", None)
    diag = getattr(driver_error, "diag", None)

    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if primary is None and driver_error is not exc and getattr(driver_error, "args", None):
        # psycopg errors raised by the server carry the primary message as their first argument.
        first_arg = driver_error.args[0]
        primary = first_arg if isinstance(first_arg, str) else None

    prefix = None
    if isinstance(primary, str):
        match = _PREFIX_RE.match(primary.strip())
        prefix = match.group(1) if match else None

    constraint = getattr(diag, "constraint_name", None) if diag is not None else None

    return DatabaseErrorInfo(
        error_class=type(driver_error).__name__,
        sqlstate=sqlstate if isinstance(sqlstate, str) else None,
        prefix=prefix,
        constraint=constraint if isinstance(constraint, str) else None,
    )


# ------------------------------------------------------------------------------
# Prefix mappings (server-generated RAISE prefixes from Phase 3C / 4C gateways)
# ------------------------------------------------------------------------------

_ACTOR_CLAIM_REJECTED = GatewayErrorResponse(
    status.HTTP_503_SERVICE_UNAVAILABLE,
    "ACTOR_CLAIM_REJECTED",
    "Write authorization could not be verified by the database. Please retry later.",
)

# Actor-claim integrity / configuration failures: the backend-issued claim was rejected. These indicate a
# server-side signing or configuration problem, never a client error, so they fail closed with 503.
_CLAIM_INTEGRITY_PREFIXES = (
    "NO_ACTOR_CLAIM",
    "MALFORMED_CLAIM",
    "MALFORMED_HEADER",
    "MALFORMED_PAYLOAD",
    "UNSUPPORTED_ALGORITHM",
    "INVALID_TOKEN_TYPE",
    "MISSING_KID",
    "UNKNOWN_OR_INACTIVE_KEY",
    "INVALID_SIGNATURE_ENCODING",
    "INVALID_SIGNATURE_LENGTH",
    "SIGNATURE_VERIFICATION_FAILED",
    "UNSUPPORTED_CLAIM_VERSION",
    "INVALID_ISSUER",
    "INVALID_AUDIENCE",
    "INVALID_SUBJECT_UUID",
    "INVALID_ROLE",
    "ACTION_MISMATCH",
    "RESOURCE_TYPE_MISMATCH",
    "RESOURCE_ID_MISMATCH",
    "INVALID_TIMESTAMPS",
    "MISSING_TIMESTAMPS",
    "INVALID_CLAIM_LIFETIME",
    "CLAIM_LIFETIME_EXCEEDED",
    "CLAIM_EXPIRED",
    "FUTURE_CLAIM_IAT",
    "INVALID_JTI_UUID",
    "ASSIGNMENT_PATIENT_MISMATCH",
    "ASSIGNMENT_CLINICIAN_MISMATCH",
    "NEW_ROLE_MISMATCH",
    "BASE64URL_OVERFLOW",
    "INVALID_BASE64URL_CHARACTERS",
    "INVALID_BASE64URL_LENGTH",
)

PREFIX_RESPONSES: Dict[str, GatewayErrorResponse] = {
    **{prefix: _ACTOR_CLAIM_REJECTED for prefix in _CLAIM_INTEGRITY_PREFIXES},
    # Replay of a single-use claim
    "REPLAY_DETECTED": GatewayErrorResponse(
        status.HTTP_409_CONFLICT, "ACTOR_CLAIM_REPLAYED", "This write authorization has already been used."
    ),
    # Authoritative actor account state (re-checked inside the database transaction)
    "ACCOUNT_NOT_FOUND": GatewayErrorResponse(
        status.HTTP_401_UNAUTHORIZED, "ACCOUNT_NOT_FOUND", "User account record not found."
    ),
    "ACCOUNT_DELETED": GatewayErrorResponse(
        status.HTTP_401_UNAUTHORIZED, "ACCOUNT_DELETED", "User account has been deleted."
    ),
    "ACCOUNT_BANNED": GatewayErrorResponse(
        status.HTTP_403_FORBIDDEN, "ACCOUNT_BANNED", "User account is suspended."
    ),
    "ROLE_REVOKED": GatewayErrorResponse(
        status.HTTP_403_FORBIDDEN, "ROLE_CHANGED", "Access denied. Authoritative user role no longer permits this action."
    ),
    "FORBIDDEN_ROLE": GatewayErrorResponse(
        status.HTTP_403_FORBIDDEN, "FORBIDDEN_ROLE", "Access denied. Your role does not permit this action."
    ),
    "UNAUTHORIZED_CLINICIAN_ASSIGNMENT": GatewayErrorResponse(
        status.HTTP_403_FORBIDDEN,
        "FORBIDDEN_PATIENT_ACCESS",
        "Forbidden: Clinician does not hold active assignment to patient.",
    ),
    "SELF_DEMOTION_FORBIDDEN": GatewayErrorResponse(
        status.HTTP_400_BAD_REQUEST,
        "SELF_DEMOTION_FORBIDDEN",
        "Self-demotion protection: Administrators cannot remove their own administrator privileges.",
    ),
    # Resource state
    "ALERT_NOT_FOUND": GatewayErrorResponse(status.HTTP_404_NOT_FOUND, "ALERT_NOT_FOUND", "Alert not found."),
    "ALERT_NOT_PENDING": GatewayErrorResponse(
        status.HTTP_409_CONFLICT, "ALERT_NOT_PENDING", "Alert is not in pending status."
    ),
    "ASSIGNMENT_NOT_FOUND": GatewayErrorResponse(
        status.HTTP_404_NOT_FOUND, "ASSIGNMENT_NOT_FOUND", "Assignment not found."
    ),
    "ASSIGNMENT_ALREADY_REVOKED": GatewayErrorResponse(
        status.HTTP_409_CONFLICT, "ASSIGNMENT_ALREADY_REVOKED", "Assignment is already revoked."
    ),
    "DUPLICATE_ACTIVE_ASSIGNMENT": GatewayErrorResponse(
        status.HTTP_409_CONFLICT,
        "DUPLICATE_ACTIVE_ASSIGNMENT",
        "An active assignment already exists for this clinician and patient.",
    ),
    "PATIENT_NOT_FOUND": GatewayErrorResponse(status.HTTP_404_NOT_FOUND, "PATIENT_NOT_FOUND", "Patient not found."),
    "TARGET_USER_NOT_FOUND": GatewayErrorResponse(status.HTTP_404_NOT_FOUND, "USER_NOT_FOUND", "User not found."),
    "TARGET_USER_DELETED": GatewayErrorResponse(
        status.HTTP_400_BAD_REQUEST, "TARGET_USER_DELETED", "Target user account has been deleted."
    ),
    "TARGET_CLINICIAN_NOT_FOUND": GatewayErrorResponse(
        status.HTTP_404_NOT_FOUND, "CLINICIAN_NOT_FOUND", "Clinician not found."
    ),
    "TARGET_NOT_A_CLINICIAN": GatewayErrorResponse(
        status.HTTP_400_BAD_REQUEST, "TARGET_NOT_A_CLINICIAN", "Target user does not hold the clinician role."
    ),
    "TARGET_CLINICIAN_BANNED": GatewayErrorResponse(
        status.HTTP_400_BAD_REQUEST, "TARGET_CLINICIAN_BANNED", "Target clinician account is suspended."
    ),
    "TARGET_CLINICIAN_DELETED": GatewayErrorResponse(
        status.HTTP_400_BAD_REQUEST, "TARGET_CLINICIAN_DELETED", "Target clinician account has been deleted."
    ),
}

# Constraint-name mappings for integrity violations raised by the database itself.
CONSTRAINT_RESPONSES: Dict[str, GatewayErrorResponse] = {
    ACTIVE_ASSIGNMENT_UNIQUE_INDEX: PREFIX_RESPONSES["DUPLICATE_ACTIVE_ASSIGNMENT"],
}

_DATABASE_UNAVAILABLE = GatewayErrorResponse(
    status.HTTP_503_SERVICE_UNAVAILABLE, "DATABASE_UNAVAILABLE", "The database is temporarily unavailable."
)


def _response_for_sqlstate(sqlstate: Optional[str]) -> Optional[GatewayErrorResponse]:
    """Generic SQLSTATE fallbacks used when no gateway prefix or known constraint is present."""
    if not sqlstate:
        return None
    if sqlstate == "28000":  # invalid_authorization_specification (gateway authorization failure)
        return GatewayErrorResponse(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Access denied.")
    if sqlstate == "23505":  # unique_violation
        return GatewayErrorResponse(status.HTTP_409_CONFLICT, "CONFLICT", "The request conflicts with existing data.")
    if sqlstate == "23503":  # foreign_key_violation
        return GatewayErrorResponse(
            status.HTTP_400_BAD_REQUEST, "INVALID_REFERENCE", "The request references a record that does not exist."
        )
    if sqlstate in ("22P02", "22023", "22001", "22003", "22007", "22008"):  # invalid input / out of range
        return GatewayErrorResponse(status.HTTP_400_BAD_REQUEST, "INVALID_INPUT", "The request contains invalid values.")
    if sqlstate == "P0002":  # no_data_found
        return GatewayErrorResponse(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Requested record not found.")
    if sqlstate in ("40001", "40P01"):  # serialization failure / deadlock (retryable)
        return GatewayErrorResponse(
            status.HTTP_503_SERVICE_UNAVAILABLE, "DATABASE_CONFLICT_RETRY", "The request could not complete. Please retry."
        )
    if sqlstate.startswith("08") or sqlstate in ("57P01", "57P02", "57P03", "57014", "53300"):
        return _DATABASE_UNAVAILABLE  # connection exceptions, shutdown, cancel, too many connections
    if sqlstate in ("42501", "42883", "42P01"):  # missing privilege / function / table (deployment issue)
        return GatewayErrorResponse(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DATABASE_MISCONFIGURED",
            "The service is temporarily unavailable.",
        )
    return None


def map_database_error(
    exc: BaseException,
    *,
    fallback: Optional[GatewayErrorResponse] = None,
) -> GatewayErrorResponse:
    """Map a database error to a safe HTTP response (prefix > constraint > SQLSTATE > fallback)."""
    info = describe_db_error(exc)
    if info.prefix and info.prefix in PREFIX_RESPONSES:
        return PREFIX_RESPONSES[info.prefix]
    if info.constraint and info.constraint in CONSTRAINT_RESPONSES:
        return CONSTRAINT_RESPONSES[info.constraint]
    by_sqlstate = _response_for_sqlstate(info.sqlstate)
    if by_sqlstate is not None:
        return by_sqlstate
    return fallback or GatewayErrorResponse(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "DATABASE_ERROR",
        "The request could not be completed due to a database error.",
    )


_UNSAFE_LOG_CHARS_RE = re.compile(r"[^A-Za-z0-9_.:@/\-]")


def is_database_error(exc: BaseException) -> bool:
    """True for SQLAlchemy database errors or DBAPI (psycopg) errors carrying a SQLSTATE."""
    from sqlalchemy.exc import SQLAlchemyError

    return isinstance(exc, SQLAlchemyError) or isinstance(getattr(exc, "sqlstate", None), str)


def _safe_log_value(value: Any, max_length: int = 64) -> str:
    """Render a context value for logs without control characters or log-injection payloads."""
    text = _UNSAFE_LOG_CHARS_RE.sub("?", str(value))
    return text[:max_length] + ("..." if len(text) > max_length else "")


def log_database_error(
    logger: logging.Logger,
    operation: str,
    exc: BaseException,
    *,
    level: int = logging.ERROR,
    **context: Any,
) -> DatabaseErrorInfo:
    """Log a database error using only safe diagnostics (no message text, SQL or bound parameters)."""
    info = describe_db_error(exc)
    context_text = " ".join(f"{key}={_safe_log_value(value)}" for key, value in context.items())
    logger.log(
        level,
        f"Database operation '{_safe_log_value(operation)}' failed: "
        f"{info.log_summary()}{' ' + context_text if context_text else ''}",
    )
    return info


def raise_database_http_error(
    logger: logging.Logger,
    operation: str,
    exc: BaseException,
    *,
    fallback: Optional[GatewayErrorResponse] = None,
    **context: Any,
) -> NoReturn:
    """Log safely, then raise an HTTPException with a safe {code, message} body.

    Expected client/state outcomes (4xx) are logged at WARNING; server-side failures (5xx) at ERROR.
    """
    response = map_database_error(exc, fallback=fallback)
    level = logging.ERROR if response.status_code >= 500 else logging.WARNING
    log_database_error(logger, operation, exc, level=level, **context)
    raise HTTPException(
        status_code=response.status_code,
        detail={"code": response.code, "message": response.message},
    ) from exc
