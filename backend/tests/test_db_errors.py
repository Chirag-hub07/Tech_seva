"""Tests for the shared database error mapper and leak-free error handling (S4 / BUG-04, S5 / SEC-03).

No database is required: psycopg errors are fabricated and wrapped in real SQLAlchemy DBAPIError
instances whose text includes the SQL statement and bound parameters (the worst case, as if
hide_parameters were off). A stub session drives the PostgreSQL code paths of the write routes.
"""

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import psycopg
import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError, OperationalError

from backend.app import database as db_module
from backend.app.config import settings
from backend.app.core.db_errors import (
    CONSTRAINT_RESPONSES,
    GatewayErrorResponse,
    PREFIX_RESPONSES,
    describe_db_error,
    is_database_error,
    log_database_error,
    map_database_error,
    raise_database_http_error,
)
from backend.app.database import get_db
from backend.app.main import app
from backend.tests.conftest import make_jwt

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "database" / "migrations"

ADMIN_ID = "550e8400-e29b-41d4-a716-446655440002"
CLINICIAN_ID = "550e8400-e29b-41d4-a716-446655440001"

# A hostile user agent that tries to steer substring-based classification and inject log lines.
MALICIOUS_USER_AGENT = (
    "Mozilla/5.0 FORBIDDEN_ROLE ASSIGNMENT_NOT_FOUND: 28000 23505 P0002 DUPLICATE_ACTIVE_ASSIGNMENT "
    "'); DROP TABLE public.alerts;--\r\nFAKE-LOG-LINE level=CRITICAL"
)
UA_MARKER = "FAKE-LOG-LINE"
LEAK_MARKERS = ("[SQL:", "[parameters:", "public.", "SELECT ", UA_MARKER, "DROP TABLE", "10.9.8.7")


def db_error(
    sqlstate: str,
    message: str,
    *,
    statement: str = "SELECT * FROM public.acknowledge_alert(%(alert_id)s, %(ip)s, %(ua)s)",
    params: Optional[Dict[str, Any]] = None,
) -> DBAPIError:
    """Build a real SQLAlchemy DBAPIError wrapping a psycopg error with the given SQLSTATE and message."""
    driver_cls = psycopg.errors.lookup(sqlstate)
    driver_error = driver_cls(message)
    return DBAPIError.instance(
        statement,
        params if params is not None else {"alert_id": 1, "ip": "10.9.8.7", "ua": MALICIOUS_USER_AGENT},
        driver_error,
        psycopg.Error,
    )


class FakeDiagError(Exception):
    """Duck-typed DBAPI error exposing server diagnostics (sqlstate, diag.constraint_name)."""

    def __init__(self, sqlstate: str, message_primary: Optional[str] = None, constraint_name: Optional[str] = None):
        super().__init__(message_primary or "")
        self.sqlstate = sqlstate
        self.diag = SimpleNamespace(message_primary=message_primary, constraint_name=constraint_name)


def assert_no_leaks(text: str) -> None:
    for marker in LEAK_MARKERS:
        assert marker not in text, f"leaked {marker!r} in: {text[:300]}"


# ==============================================================================
# 1. describe_db_error: safe diagnostics only
# ==============================================================================


def test_wrapper_text_contains_parameters_but_describe_does_not() -> None:
    exc = db_error("P0001", "ALERT_NOT_PENDING: Alert 5 is already in status \"acknowledged\".")
    assert MALICIOUS_USER_AGENT.splitlines()[0] in str(exc)  # worst case: wrapper embeds parameters

    info = describe_db_error(exc)
    assert info.prefix == "ALERT_NOT_PENDING"
    assert info.sqlstate == "P0001"
    assert info.error_class == "RaiseException"
    assert_no_leaks(info.log_summary())


def test_prefix_must_be_at_start_of_primary_message() -> None:
    exc = db_error("P0001", "something went wrong ALERT_NOT_FOUND: Alert 1 does not exist.")
    assert describe_db_error(exc).prefix is None


def test_prefix_ignores_lowercase_or_unprefixed_messages() -> None:
    assert describe_db_error(db_error("42883", "function public.x(bigint) does not exist")).prefix is None
    assert describe_db_error(db_error("P0001", "alert_not_found: lower case")).prefix is None


def test_constraint_name_is_extracted_from_diagnostics() -> None:
    info = describe_db_error(FakeDiagError("23505", "duplicate key value", "idx_cpa_active_pair"))
    assert info.constraint == "idx_cpa_active_pair"
    assert info.sqlstate == "23505"


def test_non_database_exception_description() -> None:
    info = describe_db_error(ValueError("secret detail"))
    assert info == describe_db_error(ValueError("other"))
    assert info.sqlstate is None and info.prefix is None
    assert "secret detail" not in info.log_summary()


def test_is_database_error() -> None:
    assert is_database_error(db_error("P0001", "ALERT_NOT_FOUND: x"))
    assert is_database_error(FakeDiagError("23505"))
    assert not is_database_error(ValueError("x"))


# ==============================================================================
# 2. Every gateway prefix raised by the migrations is mapped
# ==============================================================================


def _migration_prefixes() -> set:
    prefixes = set()
    for sql_file in list((MIGRATIONS_DIR / "phase_3c").glob("*.sql")) + list((MIGRATIONS_DIR / "phase_4c").glob("*.sql")):
        prefixes.update(re.findall(r"RAISE EXCEPTION '([A-Z][A-Z0-9_]+):", sql_file.read_text(encoding="utf-8")))
    return {p for p in prefixes if not p.startswith("MIGRATION_")}  # migration-time only


def test_all_runtime_gateway_prefixes_are_mapped() -> None:
    prefixes = _migration_prefixes()
    assert len(prefixes) >= 40, "prefix extraction unexpectedly found too few prefixes"
    unmapped = sorted(prefixes - set(PREFIX_RESPONSES))
    assert unmapped == [], f"Unmapped gateway error prefixes: {unmapped}"


def test_mapped_messages_never_contain_placeholders_or_internals() -> None:
    for response in list(PREFIX_RESPONSES.values()) + list(CONSTRAINT_RESPONSES.values()):
        assert "%" not in response.message and "{" not in response.message
        assert_no_leaks(response.message)
        assert re.fullmatch(r"[A-Z][A-Z0-9_]+", response.code)


# ==============================================================================
# 3. Mapping by prefix, constraint and SQLSTATE
# ==============================================================================


@pytest.mark.parametrize(
    ("sqlstate", "message", "expected_status", "expected_code"),
    [
        ("P0001", "ALERT_NOT_FOUND: Alert with ID 9 does not exist.", 404, "ALERT_NOT_FOUND"),
        ("P0001", "ALERT_NOT_PENDING: Alert 9 is already in status \"resolved\".", 409, "ALERT_NOT_PENDING"),
        ("P0001", "ASSIGNMENT_NOT_FOUND: Assignment with ID 9 does not exist.", 404, "ASSIGNMENT_NOT_FOUND"),
        ("P0001", "ASSIGNMENT_ALREADY_REVOKED: Assignment 9 was already revoked.", 409, "ASSIGNMENT_ALREADY_REVOKED"),
        ("23505", "DUPLICATE_ACTIVE_ASSIGNMENT: Active assignment already exists.", 409, "DUPLICATE_ACTIVE_ASSIGNMENT"),
        ("P0001", "PATIENT_NOT_FOUND: Patient with ID 9 does not exist.", 404, "PATIENT_NOT_FOUND"),
        ("P0001", "TARGET_CLINICIAN_NOT_FOUND: User with ID x does not exist.", 404, "CLINICIAN_NOT_FOUND"),
        ("P0001", "TARGET_NOT_A_CLINICIAN: User x has role \"administrator\".", 400, "TARGET_NOT_A_CLINICIAN"),
        ("P0002", "TARGET_USER_NOT_FOUND: User with ID x does not exist.", 404, "USER_NOT_FOUND"),
        ("28000", "TARGET_USER_DELETED: User with ID x is deleted.", 400, "TARGET_USER_DELETED"),
        ("28000", "SELF_DEMOTION_FORBIDDEN: Administrators cannot remove their own privileges.", 400, "SELF_DEMOTION_FORBIDDEN"),
        ("28000", "FORBIDDEN_ROLE: Only administrators can create patient assignments.", 403, "FORBIDDEN_ROLE"),
        ("28000", "UNAUTHORIZED_CLINICIAN_ASSIGNMENT: Clinician x lacks assignment.", 403, "FORBIDDEN_PATIENT_ACCESS"),
        # Previously misclassified as HTTP 500 because SQLSTATE text never appears in the message:
        ("28000", "ROLE_REVOKED: Database role \"clinician\" does not match claim role \"administrator\".", 403, "ROLE_CHANGED"),
        ("28000", "ACCOUNT_BANNED: Authenticated subject user x is banned until y.", 403, "ACCOUNT_BANNED"),
        ("28000", "ACCOUNT_DELETED: Authenticated subject user x is deleted.", 401, "ACCOUNT_DELETED"),
        ("28000", "ACCOUNT_NOT_FOUND: Authenticated subject user x does not exist.", 401, "ACCOUNT_NOT_FOUND"),
        ("28000", "NO_ACTOR_CLAIM: No actor claim found in transaction context.", 503, "ACTOR_CLAIM_REJECTED"),
        ("28000", "UNKNOWN_OR_INACTIVE_KEY: Signing key \"x\" is unknown, expired, or inactive.", 503, "ACTOR_CLAIM_REJECTED"),
        ("28000", "SIGNATURE_VERIFICATION_FAILED: Claim signature is invalid.", 503, "ACTOR_CLAIM_REJECTED"),
        ("28000", "CLAIM_EXPIRED: Token expired at x.", 503, "ACTOR_CLAIM_REJECTED"),
        ("22023", "MALFORMED_CLAIM: Token must contain exactly 3 segments.", 503, "ACTOR_CLAIM_REJECTED"),
        # Replay shares SQLSTATE 23505 with duplicates but must not be reported as a duplicate assignment:
        ("23505", "REPLAY_DETECTED: Claim JTI \"x\" has already been consumed.", 409, "ACTOR_CLAIM_REPLAYED"),
    ],
)
def test_prefix_mapping(sqlstate: str, message: str, expected_status: int, expected_code: str) -> None:
    response = map_database_error(db_error(sqlstate, message))
    assert (response.status_code, response.code) == (expected_status, expected_code)
    assert_no_leaks(response.message)


def test_constraint_mapping_for_active_assignment_race() -> None:
    response = map_database_error(FakeDiagError("23505", "duplicate key value violates unique constraint", "idx_cpa_active_pair"))
    assert (response.status_code, response.code) == (409, "DUPLICATE_ACTIVE_ASSIGNMENT")


def test_unknown_constraint_falls_back_to_sqlstate() -> None:
    response = map_database_error(FakeDiagError("23505", "duplicate key value", "some_other_index"))
    assert (response.status_code, response.code) == (409, "CONFLICT")


@pytest.mark.parametrize(
    ("sqlstate", "expected_status", "expected_code"),
    [
        ("28000", 403, "FORBIDDEN"),
        ("23503", 400, "INVALID_REFERENCE"),
        ("22P02", 400, "INVALID_INPUT"),
        ("P0002", 404, "NOT_FOUND"),
        ("40P01", 503, "DATABASE_CONFLICT_RETRY"),
        ("40001", 503, "DATABASE_CONFLICT_RETRY"),
        ("08006", 503, "DATABASE_UNAVAILABLE"),
        ("57P01", 503, "DATABASE_UNAVAILABLE"),
        ("42883", 503, "DATABASE_MISCONFIGURED"),
        ("42501", 503, "DATABASE_MISCONFIGURED"),
        ("XX000", 500, "DATABASE_ERROR"),
    ],
)
def test_sqlstate_fallbacks(sqlstate: str, expected_status: int, expected_code: str) -> None:
    response = map_database_error(db_error(sqlstate, "server message without a gateway prefix"))
    assert (response.status_code, response.code) == (expected_status, expected_code)


def test_route_fallback_used_only_when_nothing_matches() -> None:
    fallback = GatewayErrorResponse(503, "AUTH_STATUS_UNAVAILABLE", "Unable to retrieve user directory.")
    assert map_database_error(db_error("XX000", "internal error"), fallback=fallback) == fallback
    assert map_database_error(RuntimeError("not a database error"), fallback=fallback) == fallback
    # A known prefix still wins over the route fallback
    assert map_database_error(db_error("28000", "FORBIDDEN_ROLE: x"), fallback=fallback).code == "FORBIDDEN_ROLE"


# ==============================================================================
# 4. Malicious user-agent input cannot influence classification
# ==============================================================================


@pytest.mark.parametrize(
    ("driver_message", "expected_code"),
    [
        ("ALERT_NOT_PENDING: Alert 1 is already in status \"acknowledged\".", "ALERT_NOT_PENDING"),
        ("SIGNATURE_VERIFICATION_FAILED: Claim signature is invalid or payload was modified.", "ACTOR_CLAIM_REJECTED"),
        ("internal error without prefix", "DATABASE_ERROR"),
    ],
)
def test_malicious_user_agent_in_parameters_does_not_change_mapping(driver_message: str, expected_code: str) -> None:
    exc = db_error("P0001" if ":" in driver_message.split(" ")[0] else "XX000", driver_message)
    assert "FORBIDDEN_ROLE" in str(exc) and "ASSIGNMENT_NOT_FOUND" in str(exc)  # markers present in wrapper text
    assert map_database_error(exc).code == expected_code


def test_malicious_message_text_after_prefix_is_ignored() -> None:
    """Values interpolated after the server prefix (e.g. claim fields) cannot select another mapping."""
    exc = db_error("28000", "RESOURCE_ID_MISMATCH: Claim authorized res_id \"FORBIDDEN_ROLE: x\", expected \"1\"")
    assert map_database_error(exc).code == "ACTOR_CLAIM_REJECTED"


# ==============================================================================
# 5. Logging never contains SQL, parameters or injected lines
# ==============================================================================


def test_log_database_error_is_safe(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("backend.tests.db_errors")
    with caplog.at_level(logging.DEBUG, logger="backend.tests.db_errors"):
        log_database_error(
            logger,
            "acknowledge_alert",
            db_error("P0001", "ALERT_NOT_FOUND: Alert with ID 1 does not exist."),
            alert_id=1,
            user_id="abc\r\nFAKE-LOG-LINE injected",
        )
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "prefix=ALERT_NOT_FOUND" in message and "sqlstate=P0001" in message
    # The hostile context value is flattened onto the same line (no CR/LF, so no forged log entries).
    assert "\n" not in message and "\r" not in message
    assert "user_id=abc??FAKE-LOG-LINE?injected" in message
    # No SQL, parameters or wrapper text from the database error itself.
    for marker in ("[SQL:", "[parameters:", "public.", "SELECT ", "DROP TABLE", "10.9.8.7", "Mozilla"):
        assert marker not in message


@pytest.mark.parametrize(
    ("sqlstate", "message", "expected_level"),
    [
        ("P0001", "ALERT_NOT_PENDING: x", logging.WARNING),
        ("XX000", "internal failure", logging.ERROR),
        ("28000", "SIGNATURE_VERIFICATION_FAILED: x", logging.ERROR),
    ],
)
def test_raise_database_http_error(caplog: pytest.LogCaptureFixture, sqlstate: str, message: str, expected_level: int) -> None:
    logger = logging.getLogger("backend.tests.db_errors")
    with caplog.at_level(logging.DEBUG, logger="backend.tests.db_errors"):
        with pytest.raises(HTTPException) as exc_info:
            raise_database_http_error(logger, "op", db_error(sqlstate, message))
    detail = exc_info.value.detail
    assert set(detail) == {"code", "message"}
    assert_no_leaks(str(detail))
    assert caplog.records[0].levelno == expected_level
    assert_no_leaks(caplog.records[0].getMessage())


def test_unhandled_database_error_is_logged_safely(caplog: pytest.LogCaptureFixture) -> None:
    """The global handler must not log SQL text or parameters for database errors."""
    exc = db_error("XX000", "internal failure")

    def _raise_db_error():
        raise exc

    app.dependency_overrides[get_db] = _raise_db_error
    try:
        with caplog.at_level(logging.DEBUG):
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(
                    "/api/v1/patients",
                    headers={"Authorization": f"Bearer {make_jwt(role='clinician')}"},
                )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert_no_leaks(response.text)
    for record in caplog.records:
        assert_no_leaks(record.getMessage())
        assert record.exc_info is None or not is_database_error(record.exc_info[1])


# ==============================================================================
# 6. Write routes (PostgreSQL code path via stub session) return safe mapped errors
# ==============================================================================


class StubResult:
    def __init__(self, row: Any = None):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [] if self._row is None else [self._row]


class StubPostgresSession:
    """Minimal session exercising the PostgreSQL branches: authoritative status succeeds, gateway fails."""

    def __init__(self, gateway_error: BaseException, role: str):
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        self.gateway_error = gateway_error
        self.role = role
        self.rolled_back = False
        self.committed = False

    def get_bind(self):
        return self.bind

    def execute(self, statement, params=None):
        sql = str(statement)
        if "get_auth_user_status" in sql:
            return StubResult(
                SimpleNamespace(
                    id=params["uid"], email="stub@exacerbalert.org", role=self.role,
                    permissions=[], banned_until=None, deleted_at=None,
                )
            )
        if "set_config" in sql:
            return StubResult()
        raise self.gateway_error

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def _call_route(method: str, url: str, role: str, gateway_error: BaseException, json_body=None):
    session = StubPostgresSession(gateway_error, role)
    sub = ADMIN_ID if role == "administrator" else CLINICIAN_ID
    app.dependency_overrides[get_db] = lambda: session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.request(
                method,
                url,
                json=json_body,
                headers={
                    "Authorization": f"Bearer {make_jwt(sub=sub, role=role)}",
                    "User-Agent": MALICIOUS_USER_AGENT.replace("\r\n", " "),
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
    return response, session


ROUTE_CASES = [
    # (method, url, role, body, sqlstate, server message, expected status, expected code)
    ("PATCH", "/api/v1/alerts/7/acknowledge", "clinician", None, "P0001",
     "ALERT_NOT_FOUND: Alert with ID 7 does not exist.", 404, "ALERT_NOT_FOUND"),
    ("PATCH", "/api/v1/alerts/7/acknowledge", "clinician", None, "28000",
     "ROLE_REVOKED: Database role \"administrator\" does not match claim role \"clinician\".", 403, "ROLE_CHANGED"),
    ("PATCH", "/api/v1/alerts/7/acknowledge", "clinician", None, "28000",
     "UNAUTHORIZED_CLINICIAN_ASSIGNMENT: Clinician x does not hold active assignment to patient 3.", 403,
     "FORBIDDEN_PATIENT_ACCESS"),
    ("POST", "/api/v1/admin/assignments", "administrator",
     {"clinician_id": CLINICIAN_ID, "patient_id": 424242}, "P0001",
     "PATIENT_NOT_FOUND: Patient with ID 424242 does not exist.", 404, "PATIENT_NOT_FOUND"),
    ("POST", "/api/v1/admin/assignments", "administrator",
     {"clinician_id": CLINICIAN_ID, "patient_id": 1}, "23505",
     "DUPLICATE_ACTIVE_ASSIGNMENT: Active assignment already exists for clinician x and patient 1.", 409,
     "DUPLICATE_ACTIVE_ASSIGNMENT"),
    ("POST", "/api/v1/admin/assignments/55/revoke", "administrator", None, "23505",
     "REPLAY_DETECTED: Claim JTI \"x\" has already been consumed.", 409, "ACTOR_CLAIM_REPLAYED"),
    ("POST", "/api/v1/admin/assignments/55/revoke", "administrator", None, "P0001",
     "ASSIGNMENT_ALREADY_REVOKED: Assignment 55 was already revoked at y.", 409, "ASSIGNMENT_ALREADY_REVOKED"),
    ("POST", f"/api/v1/admin/users/{CLINICIAN_ID}/role", "administrator", {"role": "administrator"}, "P0002",
     "TARGET_USER_NOT_FOUND: User with ID x does not exist.", 404, "USER_NOT_FOUND"),
    ("POST", f"/api/v1/admin/users/{CLINICIAN_ID}/role", "administrator", {"role": "administrator"}, "28000",
     "UNKNOWN_OR_INACTIVE_KEY: Signing key \"2026-v1\" is unknown, expired, or inactive.", 503, "ACTOR_CLAIM_REJECTED"),
    ("GET", "/api/v1/admin/users", "administrator", None, "XX000",
     "unexpected internal failure", 503, "AUTH_STATUS_UNAVAILABLE"),
    ("GET", "/api/v1/admin/users", "administrator", None, "42883",
     "function public.list_auth_users_for_admin() does not exist", 503, "DATABASE_MISCONFIGURED"),
]


@pytest.mark.parametrize(
    ("method", "url", "role", "body", "sqlstate", "server_message", "expected_status", "expected_code"),
    ROUTE_CASES,
    ids=[f"{c[0]}-{c[1].split('/')[3]}-{c[7]}" for c in ROUTE_CASES],
)
def test_write_routes_return_safe_mapped_errors(
    caplog: pytest.LogCaptureFixture,
    method: str, url: str, role: str, body, sqlstate: str, server_message: str,
    expected_status: int, expected_code: str,
) -> None:
    gateway_error = db_error(
        sqlstate,
        server_message,
        statement="SELECT * FROM public.gateway(%(ip)s, %(ua)s)",
        params={"ip": "10.9.8.7", "ua": MALICIOUS_USER_AGENT},
    )
    with caplog.at_level(logging.DEBUG):
        response, session = _call_route(method, url, role, gateway_error, body)

    assert response.status_code == expected_status, response.text
    error = response.json()["error"]
    assert error["code"] == expected_code
    assert_no_leaks(response.text)
    assert server_message not in response.text
    assert session.rolled_back is True
    assert session.committed is False
    for record in caplog.records:
        assert_no_leaks(record.getMessage())


# ==============================================================================
# 7. Health check and engine configuration
# ==============================================================================


class _FailingEngine:
    dialect = SimpleNamespace(name="postgresql")

    def connect(self):
        raise OperationalError(
            "SELECT NOW()",
            None,
            psycopg.OperationalError(
                'connection to server at "db.secret-project-ref.supabase.co" (10.9.8.7), port 5432 failed: '
                'FATAL: password authentication failed for user "exacerbalert_backend"'
            ),
        )


def test_health_check_failure_returns_generic_safe_payload(
    raw_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://placeholder@localhost:1/placeholder")
    monkeypatch.setattr(db_module, "get_engine", lambda: _FailingEngine())
    with caplog.at_level(logging.DEBUG):
        response = raw_client.get("/health")

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"]["connected"] is False
    assert body["database"]["error"] == "DATABASE_UNAVAILABLE"
    assert body["database"]["message"] == "Database connectivity check failed."
    for secret_fragment in ("secret-project-ref", "supabase.co", "password authentication", "exacerbalert_backend", "10.9.8.7"):
        assert secret_fragment not in response.text
        for record in caplog.records:
            assert secret_fragment not in record.getMessage()


def test_verify_database_failure_payload_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://placeholder@localhost:1/placeholder")
    monkeypatch.setattr(db_module, "get_engine", lambda: _FailingEngine())
    result = db_module.verify_database()
    assert result == {
        "status": "error",
        "connected": False,
        "message": "Database connectivity check failed.",
        "error": "DATABASE_UNAVAILABLE",
        "tables": [],
    }


def test_engine_hides_bound_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: Dict[str, Any] = {}

    def _fake_create_engine(url, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(dispose=lambda: None, dialect=SimpleNamespace(name="postgresql"))

    db_module.reset_engine()
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://placeholder@localhost:1/placeholder")
    monkeypatch.setattr(db_module, "create_engine", _fake_create_engine)
    try:
        assert db_module.get_engine() is not None
    finally:
        db_module.reset_engine()
    assert captured.get("hide_parameters") is True
