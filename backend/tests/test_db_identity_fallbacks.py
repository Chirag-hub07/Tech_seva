"""Security tests for runtime database identity enforcement (S6) and test-only fallback restriction (S7).

S6: only PostgreSQL and SQLite engines are permitted; identity is verified before any request is served
    (in every environment); a wrong identity fails closed; an unreachable database fails closed with 503;
    verification state is reset with the engine.
S7: test-only database fallbacks run ONLY for SQLite sessions with ENVIRONMENT=testing; every other
    environment or database configuration (including no session at all) fails closed.

No real database is used: engines are faked and the identity check is monkeypatched.
"""

from types import SimpleNamespace
from typing import Any, List

import psycopg
import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.app import database as db_module
from backend.app.config import settings
from backend.app.core import auth as auth_module
from backend.app.database import (
    RuntimeDatabaseIdentityError,
    get_db,
    is_test_database_fallback_allowed,
    require_test_database_fallback,
)
from backend.app.main import app
from backend.app.models import Alert, ClinicianPatientAssignment, Patient
from backend.app.schemas.auth import AuthenticatedUser, UserRole
from backend.tests.conftest import make_jwt

ADMIN_ID = "550e8400-e29b-41d4-a716-446655440002"
CLINICIAN_ID = "550e8400-e29b-41d4-a716-446655440001"
FAKE_PG_URL = "postgresql://placeholder@localhost:1/placeholder"


class FakeEngine:
    def __init__(self, dialect: str):
        self.dialect = SimpleNamespace(name=dialect)
        self.disposed = False

    def dispose(self):
        self.disposed = True


def connection_error() -> OperationalError:
    return OperationalError("SELECT 1", None, psycopg.OperationalError("connection refused"))


@pytest.fixture
def fake_engine_factory(monkeypatch):
    """Route get_engine() through a fake create_engine; yields a list of created engines."""
    created: List[FakeEngine] = []
    state = {"dialect": "postgresql"}

    def _fake_create_engine(url, **kwargs):
        engine = FakeEngine(state["dialect"])
        created.append(engine)
        return engine

    db_module.reset_engine()
    monkeypatch.setattr(settings, "DATABASE_URL", FAKE_PG_URL)
    monkeypatch.setattr(db_module, "create_engine", _fake_create_engine)
    yield SimpleNamespace(created=created, state=state)
    db_module.reset_engine()


@pytest.fixture
def identity_check(monkeypatch):
    """Controllable replacement for verify_runtime_database_identity."""
    control = SimpleNamespace(calls=0, outcome="ok")

    def _fake_verify(engine):
        control.calls += 1
        if control.outcome == "connection_error":
            raise connection_error()
        if control.outcome == "wrong_identity":
            raise RuntimeDatabaseIdentityError("Runtime database connection must use 'exacerbalert_backend', got 'postgres'.")
        return {"verified": True, "dialect": engine.dialect.name, "role": "exacerbalert_backend"}

    monkeypatch.setattr(db_module, "verify_runtime_database_identity", _fake_verify)
    return control


def drive_get_db():
    """Run the get_db dependency generator up to its yield."""
    generator = get_db()
    session = next(generator)
    generator.close()
    return session


# ==============================================================================
# S6.1 Dialect allow-list
# ==============================================================================


@pytest.mark.parametrize("dialect", ["mysql", "mssql", "oracle"])
def test_unsupported_dialect_is_refused_and_not_cached(fake_engine_factory, dialect: str) -> None:
    fake_engine_factory.state["dialect"] = dialect
    with pytest.raises(RuntimeDatabaseIdentityError) as exc:
        db_module.get_engine()
    assert "Unsupported database dialect" in str(exc.value)
    assert fake_engine_factory.created[-1].disposed is True
    assert db_module._engine is None
    assert db_module.is_runtime_identity_verified() is False


@pytest.mark.parametrize("dialect", ["mysql", "oracle"])
def test_verify_runtime_identity_rejects_unsupported_dialects(dialect: str) -> None:
    with pytest.raises(RuntimeDatabaseIdentityError):
        db_module.verify_runtime_database_identity(FakeEngine(dialect))


def test_sqlite_engine_is_permitted_and_verified_without_role(fake_engine_factory) -> None:
    fake_engine_factory.state["dialect"] = "sqlite"
    assert db_module.get_engine() is not None
    assert db_module.is_runtime_identity_verified() is True
    assert db_module.verify_runtime_database_identity(FakeEngine("sqlite"))["role"] is None


# ==============================================================================
# S6.2 Identity verified before requests are served (every environment)
# ==============================================================================


@pytest.mark.parametrize("environment", ["testing", "development", "staging", "production"])
def test_identity_verified_at_engine_creation_in_every_environment(
    fake_engine_factory, identity_check, monkeypatch, environment: str
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    assert db_module.get_engine() is not None
    assert identity_check.calls == 1
    assert db_module.is_runtime_identity_verified() is True


def test_wrong_identity_at_engine_creation_fails_closed(fake_engine_factory, identity_check) -> None:
    identity_check.outcome = "wrong_identity"
    with pytest.raises(RuntimeDatabaseIdentityError):
        db_module.get_engine()
    assert fake_engine_factory.created[-1].disposed is True
    assert db_module._engine is None
    assert db_module.is_runtime_identity_verified() is False


def test_unreachable_database_leaves_engine_unverified(fake_engine_factory, identity_check) -> None:
    identity_check.outcome = "connection_error"
    assert db_module.get_engine() is not None
    assert db_module.is_runtime_identity_verified() is False


def test_get_db_refuses_sessions_until_identity_verified(fake_engine_factory, identity_check) -> None:
    identity_check.outcome = "connection_error"
    db_module.get_engine()

    with pytest.raises(HTTPException) as exc:
        drive_get_db()
    assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc.value.detail["code"] == "DATABASE_UNAVAILABLE"
    assert db_module.is_runtime_identity_verified() is False

    # Database recovers: the first successful use verifies identity, then sessions are served.
    identity_check.outcome = "ok"
    calls_before = identity_check.calls
    session = drive_get_db()
    assert session is not None
    assert db_module.is_runtime_identity_verified() is True
    assert identity_check.calls == calls_before + 1

    # Once verified, no further verification round-trips are made.
    drive_get_db()
    assert identity_check.calls == calls_before + 1


def test_get_db_wrong_identity_after_deferral_fails_closed_and_discards_engine(fake_engine_factory, identity_check) -> None:
    identity_check.outcome = "connection_error"
    engine = db_module.get_engine()

    identity_check.outcome = "wrong_identity"
    with pytest.raises(RuntimeDatabaseIdentityError):
        drive_get_db()
    assert engine.disposed is True
    assert db_module._engine is None
    assert db_module._SessionFactory is None
    assert db_module.is_runtime_identity_verified() is False


def test_reset_engine_clears_verification_state(fake_engine_factory, identity_check) -> None:
    db_module.get_engine()
    assert db_module.is_runtime_identity_verified() is True
    db_module.reset_engine()
    assert db_module.is_runtime_identity_verified() is False
    assert db_module._engine is None


def test_unverified_engine_request_returns_503(fake_engine_factory, identity_check) -> None:
    # Database unreachable from startup onwards: neither the startup check nor the request may verify identity.
    identity_check.outcome = "connection_error"
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/patients",
            headers={"Authorization": f"Bearer {make_jwt(sub=CLINICIAN_ID, role='clinician')}"},
        )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert db_module.is_runtime_identity_verified() is False


def test_verify_database_uses_shared_verification(fake_engine_factory, identity_check) -> None:
    identity_check.outcome = "connection_error"
    db_module.get_engine()
    result = db_module.verify_database()
    assert result["status"] == "error" and result["error"] == "DATABASE_UNAVAILABLE"

    identity_check.outcome = "wrong_identity"
    with pytest.raises(RuntimeDatabaseIdentityError):
        db_module.verify_database()
    assert db_module._engine is None


# ==============================================================================
# S7.1 Fallback permission matrix
# ==============================================================================


def _session(dialect: Any) -> Any:
    return SimpleNamespace(bind=SimpleNamespace(dialect=SimpleNamespace(name=dialect)), get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name=dialect)))


@pytest.mark.parametrize(
    ("environment", "session", "allowed"),
    [
        ("testing", _session("sqlite"), True),
        ("testing", _session("postgresql"), False),
        ("testing", _session("mysql"), False),
        ("testing", None, False),
        ("testing", object(), False),  # dialect cannot be determined
        ("development", _session("sqlite"), False),
        ("staging", _session("sqlite"), False),
        ("production", _session("sqlite"), False),
    ],
    ids=["testing-sqlite", "testing-postgresql", "testing-mysql", "testing-no-session", "testing-unknown",
         "development-sqlite", "staging-sqlite", "production-sqlite"],
)
def test_fallback_permission_matrix(monkeypatch, environment: str, session: Any, allowed: bool) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    assert is_test_database_fallback_allowed(session) is allowed
    if allowed:
        require_test_database_fallback(session)
    else:
        with pytest.raises(HTTPException) as exc:
            require_test_database_fallback(session)
        assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert exc.value.detail["code"] == "DATABASE_UNSUPPORTED"


# ==============================================================================
# S7.2 Core authorization lookups fail closed outside SQLite + testing
# ==============================================================================


@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_auth_lookups_refuse_sqlite_outside_testing(mock_db_session, monkeypatch, environment: str) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    with pytest.raises(auth_module.AuthoritativeStatusError):
        auth_module.get_authoritative_user_status(CLINICIAN_ID, mock_db_session)
    with pytest.raises(auth_module.AssignmentLookupError):
        auth_module.has_active_patient_assignment(CLINICIAN_ID, 1, mock_db_session)
    with pytest.raises(auth_module.AssignmentLookupError):
        auth_module.get_active_patient_assignments(CLINICIAN_ID, mock_db_session)


def test_auth_lookups_refuse_unsupported_dialect_in_testing(monkeypatch) -> None:
    other = _session("mysql")
    with pytest.raises(auth_module.AssignmentLookupError):
        auth_module.has_active_patient_assignment(CLINICIAN_ID, 1, other)
    with pytest.raises(auth_module.AssignmentLookupError):
        auth_module.get_active_patient_assignments(CLINICIAN_ID, other)


def test_auth_lookups_still_work_for_sqlite_in_testing(mock_db_session) -> None:
    assert auth_module.has_active_patient_assignment(CLINICIAN_ID, 1, mock_db_session) is True
    assert auth_module.get_active_patient_assignments(CLINICIAN_ID, mock_db_session) == [1, 2, 3]
    assert auth_module.get_authoritative_user_status(CLINICIAN_ID, mock_db_session)["role"] == "clinician"


@pytest.mark.parametrize("environment", ["testing", "production"])
def test_no_session_fails_closed_in_every_environment(monkeypatch, environment: str) -> None:
    import asyncio

    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    user = AuthenticatedUser(id=CLINICIAN_ID, role=UserRole.CLINICIAN, patient_ids=["1"])

    with pytest.raises(HTTPException) as exc_access:
        auth_module.verify_patient_access(1, user)
    assert exc_access.value.status_code == 503

    dependency = auth_module.require_authoritative_user(UserRole.CLINICIAN)
    with pytest.raises(HTTPException) as exc_status:
        asyncio.run(dependency(user, db=None))
    assert exc_status.value.status_code == 503


def test_auth_me_without_session_fails_closed_in_testing(raw_client: TestClient) -> None:
    def _no_db():
        yield None

    app.dependency_overrides[get_db] = _no_db
    try:
        response = raw_client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {make_jwt(sub=CLINICIAN_ID, role='clinician')}"}
        )
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "AUTH_STATUS_UNAVAILABLE"


# ==============================================================================
# S7.3 Route fallbacks fail closed with SQLite outside testing (no writes performed)
# ==============================================================================


@pytest.fixture
def sqlite_outside_testing(mock_db_session, monkeypatch):
    """SQLite session in a non-testing environment with authorization checks stubbed to pass,
    so each route's own fallback guard is exercised."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    def _status(user_id, db):
        role = "administrator" if user_id == ADMIN_ID else "clinician"
        return {"id": user_id, "email": "x@test.org", "role": role, "permissions": [], "banned_until": None, "deleted_at": None}

    monkeypatch.setattr(auth_module, "get_authoritative_user_status", _status)
    monkeypatch.setattr(auth_module, "has_active_patient_assignment", lambda user_id, patient_id, db: True)
    app.dependency_overrides[get_db] = lambda: mock_db_session
    yield mock_db_session
    app.dependency_overrides.pop(get_db, None)


def _auth(user_id: str, role: str) -> dict:
    return {"Authorization": f"Bearer {make_jwt(sub=user_id, role=role)}"}


ROUTE_FALLBACK_CASES = [
    ("POST", "/api/v1/admin/assignments", ADMIN_ID, "administrator",
     {"clinician_id": "550e8400-e29b-41d4-a716-446655440009", "patient_id": 2}, "DATABASE_UNSUPPORTED"),
    ("POST", "/api/v1/admin/assignments/1/revoke", ADMIN_ID, "administrator", None, "DATABASE_UNSUPPORTED"),
    ("POST", f"/api/v1/admin/users/{CLINICIAN_ID}/role", ADMIN_ID, "administrator",
     {"role": "administrator"}, "DATABASE_UNSUPPORTED"),
    ("GET", "/api/v1/admin/assignments", ADMIN_ID, "administrator", None, "DATABASE_UNSUPPORTED"),
    ("GET", "/api/v1/admin/users", ADMIN_ID, "administrator", None, "AUTH_STATUS_UNAVAILABLE"),
    ("PATCH", "/api/v1/alerts/1/acknowledge", CLINICIAN_ID, "clinician", None, "DATABASE_UNSUPPORTED"),
    ("GET", "/api/v1/patients/1/measurements/latest", CLINICIAN_ID, "clinician", None, "DATABASE_UNSUPPORTED"),
]


@pytest.mark.parametrize(
    ("method", "url", "user_id", "role", "body", "expected_code"),
    ROUTE_FALLBACK_CASES,
    ids=[f"{c[0]}-{c[1].replace('/api/v1/', '')}" for c in ROUTE_FALLBACK_CASES],
)
def test_route_fallbacks_fail_closed_outside_testing(
    sqlite_outside_testing, method: str, url: str, user_id: str, role: str, body, expected_code: str
) -> None:
    session = sqlite_outside_testing
    assignments_before = session.query(ClinicianPatientAssignment).count()
    active_before = session.query(ClinicianPatientAssignment).filter(ClinicianPatientAssignment.revoked_at.is_(None)).count()

    with TestClient(app) as client:
        response = client.request(method, url, json=body, headers=_auth(user_id, role))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.text
    assert response.json()["error"]["code"] == expected_code
    session.expire_all()
    assert session.query(ClinicianPatientAssignment).count() == assignments_before
    assert session.query(ClinicianPatientAssignment).filter(ClinicianPatientAssignment.revoked_at.is_(None)).count() == active_before


def test_alert_not_acknowledged_by_fallback_outside_testing(sqlite_outside_testing) -> None:
    session = sqlite_outside_testing
    session.add(Alert(id=1, patient_id=1, alert_level="HIGH", status="pending", message="test alert"))
    session.commit()
    with TestClient(app) as client:
        response = client.patch("/api/v1/alerts/1/acknowledge", headers=_auth(CLINICIAN_ID, "clinician"))
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    session.expire_all()
    assert session.get(Alert, 1).status == "pending"


def test_role_not_changed_by_fallback_outside_testing(sqlite_outside_testing) -> None:
    from sqlalchemy import text

    session = sqlite_outside_testing
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/admin/users/{CLINICIAN_ID}/role", json={"role": "administrator"}, headers=_auth(ADMIN_ID, "administrator")
        )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    meta = session.execute(text("SELECT raw_app_meta_data FROM auth.users WHERE id = :uid"), {"uid": CLINICIAN_ID}).scalar()
    assert "administrator" not in meta


def test_route_fallbacks_still_work_with_sqlite_in_testing(mock_db_session, admin_token: str) -> None:
    """SQLite + ENVIRONMENT=testing keeps the isolated fallback paths working for the unit suite."""
    app.dependency_overrides[get_db] = lambda: mock_db_session
    try:
        with TestClient(app) as client:
            response = client.get("/api/v1/admin/assignments", headers={"Authorization": f"Bearer {admin_token}"})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == status.HTTP_200_OK
    assert len(response.json()) >= 4
