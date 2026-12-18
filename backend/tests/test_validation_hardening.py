"""Stage 2 correctness and validation tests (V1 input validation, V2 validation errors, V3 fail-closed
edge cases, V4 single-use claim persistence for the user directory read).

No database is required: a stub session drives the PostgreSQL code paths.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from backend.app.core import auth as auth_module
from backend.app.database import get_db
from backend.app.main import app
from backend.app.models import ClinicianPatientAssignment
from backend.tests.conftest import make_jwt

ADMIN_ID = "550e8400-e29b-41d4-a716-446655440002"
CLINICIAN_ID = "550e8400-e29b-41d4-a716-446655440001"


def admin_headers() -> dict:
    return {"Authorization": f"Bearer {make_jwt(sub=ADMIN_ID, role='administrator')}"}


def clinician_headers() -> dict:
    return {"Authorization": f"Bearer {make_jwt(sub=CLINICIAN_ID, role='clinician')}"}


@pytest.fixture
def sqlite_client(mock_db_session):
    app.dependency_overrides[get_db] = lambda: mock_db_session
    with TestClient(app) as client:
        yield client, mock_db_session
    app.dependency_overrides.pop(get_db, None)


# ==============================================================================
# V1: Input validation
# ==============================================================================


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/patients/0",
        "/api/v1/patients/-1",
        "/api/v1/patients/0/predictions/latest",
        "/api/v1/patients/0/predictions",
        "/api/v1/patients/0/measurements/latest",
        "/api/v1/patients/0/measurements?sensor_type=BRI",
        "/api/v1/patients/0/alerts",
    ],
)
def test_non_positive_patient_ids_are_rejected(sqlite_client, url: str) -> None:
    client, _ = sqlite_client
    response = client.get(url, headers=clinician_headers())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_non_positive_alert_id_is_rejected(sqlite_client) -> None:
    client, _ = sqlite_client
    assert client.patch("/api/v1/alerts/0/acknowledge", headers=clinician_headers()).status_code == 422


def test_non_positive_assignment_id_is_rejected(sqlite_client) -> None:
    client, _ = sqlite_client
    assert client.post("/api/v1/admin/assignments/0/revoke", headers=admin_headers()).status_code == 422


@pytest.mark.parametrize("bad_user_id", ["not-a-uuid", "12345", "550e8400-e29b-41d4-a716"])
def test_malformed_user_id_path_is_rejected(sqlite_client, bad_user_id: str) -> None:
    client, _ = sqlite_client
    response = client.post(f"/api/v1/admin/users/{bad_user_id}/role", json={"role": "clinician"}, headers=admin_headers())
    assert response.status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"clinician_id": "not-a-uuid", "patient_id": 2},
        {"clinician_id": "", "patient_id": 2},
        {"clinician_id": "550e8400-e29b-41d4-a716-446655440009", "patient_id": 0},
        {"clinician_id": "550e8400-e29b-41d4-a716-446655440009", "patient_id": -5},
    ],
)
def test_invalid_assignment_payload_is_rejected(sqlite_client, body: dict) -> None:
    client, session = sqlite_client
    before = session.query(ClinicianPatientAssignment).count()
    response = client.post("/api/v1/admin/assignments", json=body, headers=admin_headers())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert session.query(ClinicianPatientAssignment).count() == before


def test_clinician_uuid_is_normalized_to_lower_case(sqlite_client) -> None:
    client, session = sqlite_client
    response = client.post(
        "/api/v1/admin/assignments",
        json={"clinician_id": "550E8400-E29B-41D4-A716-446655440009", "patient_id": 2},
        headers=admin_headers(),
    )
    assert response.status_code == 201, response.text
    assert response.json()["clinician_id"] == "550e8400-e29b-41d4-a716-446655440009"


def test_overlong_country_filter_is_rejected(sqlite_client) -> None:
    client, _ = sqlite_client
    response = client.get(f"/api/v1/patients?country={'X' * 65}", headers=clinician_headers())
    assert response.status_code == 422


# ==============================================================================
# V2: Validation errors are serializable and never log submitted values
# ==============================================================================


def test_validator_value_error_returns_422_not_500(sqlite_client) -> None:
    """A ValueError raised inside a validator must serialize cleanly (previously crashed the handler)."""
    client, _ = sqlite_client
    response = client.post(
        "/api/v1/admin/assignments", json={"clinician_id": "not-a-uuid", "patient_id": 2}, headers=admin_headers()
    )
    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert isinstance(details, list) and details[0]["loc"][-1] == "clinician_id"


def test_validation_logs_omit_submitted_values(sqlite_client, caplog) -> None:
    client, _ = sqlite_client
    secret_value = "SUBMITTED-SECRET-VALUE-91f2"
    with caplog.at_level(logging.INFO, logger="backend.app.core.exceptions"):
        client.post(
            "/api/v1/admin/assignments", json={"clinician_id": secret_value, "patient_id": 2}, headers=admin_headers()
        )
    messages = [r.getMessage() for r in caplog.records if r.name == "backend.app.core.exceptions"]
    assert any("Validation error" in m for m in messages)
    assert all(secret_value not in m for m in messages)


# ==============================================================================
# V3: Fail-closed edge cases
# ==============================================================================


@pytest.mark.parametrize("banned_until", ["not-a-timestamp", "2026-13-45", 12345])
def test_unparseable_ban_timestamp_denies_access(sqlite_client, monkeypatch, banned_until) -> None:
    client, _ = sqlite_client
    monkeypatch.setattr(
        auth_module,
        "get_authoritative_user_status",
        lambda uid, db: {"id": uid, "email": "x@test.org", "role": "clinician", "permissions": [],
                         "banned_until": banned_until, "deleted_at": None},
    )
    response = client.get("/api/v1/auth/me", headers=clinician_headers())
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "ACCOUNT_BANNED"


def test_past_ban_timestamp_still_allows_access(sqlite_client, monkeypatch) -> None:
    client, _ = sqlite_client
    monkeypatch.setattr(
        auth_module,
        "get_authoritative_user_status",
        lambda uid, db: {"id": uid, "email": "x@test.org", "role": "clinician", "permissions": [],
                         "banned_until": "2001-01-01T00:00:00+00:00", "deleted_at": None},
    )
    assert client.get("/api/v1/auth/me", headers=clinician_headers()).status_code == status.HTTP_200_OK


class StubResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class StubPostgresSession:
    """PostgreSQL-dialect session: authoritative status succeeds; gateway returns the configured rows."""

    def __init__(self, gateway_rows, role: str):
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        self.gateway_rows = gateway_rows
        self.role = role
        self.committed = False
        self.rolled_back = False

    def get_bind(self):
        return self.bind

    def execute(self, statement, params=None):
        sql = str(statement)
        if "get_auth_user_status" in sql:
            return StubResult([SimpleNamespace(id=params["uid"], email="stub@test.org", role=self.role,
                                               permissions=[], banned_until=None, deleted_at=None)])
        if "set_config" in sql:
            return StubResult([])
        return StubResult(self.gateway_rows)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


GATEWAY_NO_ROW_CASES = [
    ("POST", "/api/v1/admin/assignments", "administrator",
     {"clinician_id": CLINICIAN_ID, "patient_id": 1}, "ASSIGNMENT_CREATE_FAILED"),
    ("POST", "/api/v1/admin/assignments/5/revoke", "administrator", None, "ASSIGNMENT_REVOKE_FAILED"),
    ("POST", f"/api/v1/admin/users/{CLINICIAN_ID}/role", "administrator", {"role": "administrator"}, "ROLE_UPDATE_FAILED"),
    ("PATCH", "/api/v1/alerts/5/acknowledge", "clinician", None, "ALERT_ACKNOWLEDGE_FAILED"),
]


@pytest.mark.parametrize(("method", "url", "role", "body", "expected_code"), GATEWAY_NO_ROW_CASES)
def test_gateway_returning_no_row_fails_safely(method, url, role, body, expected_code) -> None:
    session = StubPostgresSession(gateway_rows=[], role=role)
    sub = ADMIN_ID if role == "administrator" else CLINICIAN_ID
    app.dependency_overrides[get_db] = lambda: session
    try:
        with TestClient(app) as client:
            response = client.request(
                method, url, json=body, headers={"Authorization": f"Bearer {make_jwt(sub=sub, role=role)}"}
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["error"]["code"] == expected_code
    assert session.committed is False
    assert session.rolled_back is True


# ==============================================================================
# V4: The user-directory read commits so its single-use claim cannot be replayed
# ==============================================================================


def test_list_users_commits_after_successful_read() -> None:
    row = SimpleNamespace(id=CLINICIAN_ID, email="c@test.org", role="clinician", patient_ids=[1, 2],
                          created_at=datetime.now(timezone.utc))
    session = StubPostgresSession(gateway_rows=[row], role="administrator")
    app.dependency_overrides[get_db] = lambda: session
    try:
        with TestClient(app) as client:
            response = client.get("/api/v1/admin/users", headers=admin_headers())
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()[0]["patient_ids"] == ["1", "2"]
    assert session.committed is True
    assert session.rolled_back is False
