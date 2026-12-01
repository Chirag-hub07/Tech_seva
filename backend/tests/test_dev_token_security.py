"""Security tests for the development token endpoint and actor-claim secret handling (Stage 1 / S2).

SEC-01 part 2:
- POST /api/v1/auth/token is unavailable (404) unless ENVIRONMENT=development AND
  DEV_TOKEN_ENDPOINT_ENABLED=true.
- The in-process development signing key is never created or registered at import time and is trusted
  only while the development opt-in is active.
- Registered test keys remain independent of ENVIRONMENT (runtime tests use them with production settings).
- Write paths fail closed when no actor-claim signing secret is configured.

Runtime settings are switched with monkeypatch on the shared settings object (bypassing settings
validation on purpose, to prove the request-time guards hold even if configuration were tampered with).
"""

import os
import secrets
import subprocess
import sys
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException, Request, status
from fastapi.testclient import TestClient

from backend.app.config import settings
from backend.app.core import auth as auth_module
from backend.app.core.actor_claims import ActorClaimConfigurationError, issue_actor_claim
from backend.app.core.auth import (
    DEV_TOKEN_KID,
    DevTokenUnavailableError,
    create_dev_token,
    jwt_verifier,
    reset_dev_signing_key,
)
from backend.app.database import get_db
from backend.app.main import app
from backend.app.models import ClinicianPatientAssignment
from backend.tests.conftest import make_jwt

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN_URL = "/api/v1/auth/token"


@pytest.fixture(autouse=True)
def _clean_dev_key_state():
    """Every test starts and ends without a development signing key."""
    reset_dev_signing_key()
    yield
    reset_dev_signing_key()


def enable_dev_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", True)


def assert_no_dev_key_registered() -> None:
    assert not jwt_verifier.has_registered_key(DEV_TOKEN_KID)
    assert auth_module._dev_private_key is None


# ==============================================================================
# 1. No development signing key at import time
# ==============================================================================


def _import_app_in_subprocess(extra_env: dict) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        **extra_env,
    }
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "import backend.app.main\n"
        "from backend.app.core import auth\n"
        "print(auth.jwt_verifier.has_registered_key(auth.DEV_TOKEN_KID), auth._dev_private_key is None)\n"
    ) % str(REPO_ROOT)
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "extra_env",
    [
        {"ENVIRONMENT": "testing"},
        {"ENVIRONMENT": "development", "DEV_TOKEN_ENDPOINT_ENABLED": "true"},
        {"ENVIRONMENT": "development", "DEV_TOKEN_ENDPOINT_ENABLED": "false"},
        {"ENVIRONMENT": "production"},
    ],
    ids=["testing", "development-opt-in", "development-opt-out", "production"],
)
def test_no_dev_signing_key_registered_at_import(extra_env: dict) -> None:
    env = dict(extra_env)
    if env["ENVIRONMENT"] != "testing":
        env["ACTOR_CLAIM_SECRET_KEY"] = secrets.token_urlsafe(48)
    assert _import_app_in_subprocess(env) == "False True"


def test_no_dev_signing_key_registered_in_test_process() -> None:
    assert_no_dev_key_registered()


# ==============================================================================
# 2. Development with explicit opt-in
# ==============================================================================


def test_dev_opt_in_issues_verifiable_token(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)
    response = raw_client.post(TOKEN_URL, json={"role": "administrator"})
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["user"]["role"] == "administrator"

    token = body["access_token"]
    assert jwt.get_unverified_header(token)["kid"] == DEV_TOKEN_KID
    payload = jwt_verifier.verify_token(token)
    assert payload["app_metadata"]["role"] == "administrator"
    assert jwt_verifier.has_registered_key(DEV_TOKEN_KID)


def test_dev_opt_in_reuses_single_key(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)
    first = raw_client.post(TOKEN_URL, json={"role": "clinician"})
    key_after_first = auth_module._dev_private_key
    second = raw_client.post(TOKEN_URL, json={"role": "clinician"})
    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert auth_module._dev_private_key is key_after_first
    jwt_verifier.verify_token(first.json()["access_token"])
    jwt_verifier.verify_token(second.json()["access_token"])


def test_dev_opt_in_still_validates_request_body(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)
    response = raw_client.post(TOKEN_URL, json={"role": "superuser"})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# ==============================================================================
# 3. Development without opt-in
# ==============================================================================


def test_dev_without_opt_in_returns_404(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    response = raw_client.post(TOKEN_URL, json={"role": "administrator"})
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "access_token" not in response.text
    assert_no_dev_key_registered()


def test_disabled_endpoint_returns_404_before_body_validation(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A disabled endpoint must look like a missing route, not reveal its schema via 422."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    response = raw_client.post(TOKEN_URL, content=b"not-json", headers={"Content-Type": "application/json"})
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_disabled_endpoint_matches_unknown_route_response(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    disabled = raw_client.post(TOKEN_URL, json={})
    unknown = raw_client.post("/api/v1/auth/does-not-exist", json={})
    assert disabled.status_code == unknown.status_code == status.HTTP_404_NOT_FOUND
    assert disabled.json() == unknown.json()


@pytest.mark.parametrize("method", ["get", "put", "delete", "patch"])
def test_disabled_endpoint_other_methods_match_unknown_route(
    raw_client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Other HTTP methods must not return 405, which would reveal that the disabled route exists."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    disabled = getattr(raw_client, method)(TOKEN_URL)
    unknown = getattr(raw_client, method)("/api/v1/auth/does-not-exist")
    assert disabled.status_code == unknown.status_code == status.HTTP_404_NOT_FOUND
    assert disabled.json() == unknown.json()


def test_enabled_endpoint_rejects_other_methods(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)
    assert raw_client.get(TOKEN_URL).status_code == status.HTTP_405_METHOD_NOT_ALLOWED


def test_route_handler_guard_rejects_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defense in depth: even if routing matched, the handler itself refuses while disabled."""
    import asyncio

    from backend.app.api.routes.auth import DevTokenRoute, issue_token

    route = DevTokenRoute("/api/v1/auth/token", issue_token, methods=["POST"])
    handler = route.get_route_handler()
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    scope = {"type": "http", "method": "POST", "path": "/api/v1/auth/token", "headers": [], "query_string": b""}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(handler(Request(scope)))
    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert_no_dev_key_registered()


def test_create_dev_token_raises_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    with pytest.raises(DevTokenUnavailableError):
        create_dev_token()
    assert_no_dev_key_registered()


# ==============================================================================
# 4. Development opt-in with missing or invalid development key: fail safely
# ==============================================================================


def test_key_generation_failure_returns_503(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)

    def _boom():
        raise RuntimeError("simulated key generation failure")

    monkeypatch.setattr(auth_module, "_generate_dev_private_key", _boom)
    response = raw_client.post(TOKEN_URL, json={"role": "clinician"})
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "DEV_TOKEN_UNAVAILABLE"
    assert "access_token" not in response.text
    assert "simulated key generation failure" not in response.text
    assert_no_dev_key_registered()


@pytest.mark.parametrize(
    "invalid_key_factory",
    [
        lambda: None,
        lambda: "not-a-key",
        lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048),
        lambda: ec.generate_private_key(ec.SECP384R1()),
    ],
    ids=["none", "string", "rsa-key", "wrong-curve"],
)
def test_invalid_dev_key_returns_503(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch, invalid_key_factory) -> None:
    enable_dev_tokens(monkeypatch)
    monkeypatch.setattr(auth_module, "_generate_dev_private_key", invalid_key_factory)
    response = raw_client.post(TOKEN_URL, json={"role": "clinician"})
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "DEV_TOKEN_UNAVAILABLE"
    assert "access_token" not in response.text
    assert_no_dev_key_registered()


def test_unregistered_dev_key_returns_503(raw_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the verifier no longer holds the development key, never issue unverifiable tokens."""
    enable_dev_tokens(monkeypatch)
    assert raw_client.post(TOKEN_URL, json={"role": "clinician"}).status_code == status.HTTP_200_OK
    jwt_verifier.unregister_test_key(DEV_TOKEN_KID)
    response = raw_client.post(TOKEN_URL, json={"role": "clinician"})
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "access_token" not in response.text


# ==============================================================================
# 5. Staging, production and testing: endpoint unavailable regardless of opt-in
# ==============================================================================


@pytest.mark.parametrize("environment", ["staging", "production", "testing"])
@pytest.mark.parametrize("opt_in", [True, False])
def test_endpoint_unavailable_outside_development(
    raw_client: TestClient, monkeypatch: pytest.MonkeyPatch, environment: str, opt_in: bool
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", opt_in)
    response = raw_client.post(TOKEN_URL, json={"role": "administrator"})
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "access_token" not in response.text
    assert_no_dev_key_registered()


def test_endpoint_hidden_from_openapi_when_not_enabled_at_startup() -> None:
    assert TOKEN_URL not in app.openapi()["paths"]


# ==============================================================================
# 6. Development key trusted only under the opt-in; test keys unaffected
# ==============================================================================


@pytest.mark.parametrize("environment", ["staging", "production", "testing"])
def test_dev_token_rejected_once_opt_in_inactive(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    enable_dev_tokens(monkeypatch)
    token = create_dev_token()
    jwt_verifier.verify_token(token)

    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    with pytest.raises(HTTPException) as exc:
        jwt_verifier.verify_token(token)
    assert exc.value.status_code == status.HTTP_401_UNAUTHORIZED


def test_dev_token_rejected_by_protected_route_once_opt_in_inactive(
    raw_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable_dev_tokens(monkeypatch)
    token = create_dev_token()
    monkeypatch.setattr(settings, "DEV_TOKEN_ENDPOINT_ENABLED", False)
    response = raw_client.get("/api/v1/patients", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("environment", ["testing", "production", "staging", "development"])
def test_registered_test_keys_not_tied_to_environment(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    """Runtime PostgreSQL tests rely on registered test keys while using production settings."""
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    token = make_jwt(role="clinician", patient_ids=["1"])
    payload = jwt_verifier.verify_token(token)
    assert payload["app_metadata"]["role"] == "clinician"


def test_reset_removes_dev_key_but_keeps_other_test_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_dev_tokens(monkeypatch)
    create_dev_token()
    reset_dev_signing_key()
    assert_no_dev_key_registered()
    jwt_verifier.verify_token(make_jwt(role="clinician"))


# ==============================================================================
# 7. Write paths fail closed without an actor-claim signing secret
# ==============================================================================


def test_issue_actor_claim_requires_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ACTOR_CLAIM_SECRET_KEY", None)
    with pytest.raises(ActorClaimConfigurationError):
        issue_actor_claim(
            actor_id="550e8400-e29b-41d4-a716-446655440002",
            role="administrator",
            action="REVOKE_ASSIGNMENT",
            res_type="ASSIGNMENT",
            res_id="1",
        )


def test_issue_actor_claim_rejects_empty_custom_secret_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ACTOR_CLAIM_SECRET_KEY", "")
    with pytest.raises(ActorClaimConfigurationError):
        issue_actor_claim(
            actor_id="550e8400-e29b-41d4-a716-446655440001",
            role="clinician",
            action="ACKNOWLEDGE_ALERT",
            res_type="ALERT",
            res_id="1",
        )


def test_write_route_fails_closed_without_actor_claim_secret(
    mock_db_session, admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With actor claims disabled and no secret (testing only), a write must not reach the database."""
    monkeypatch.setattr(settings, "ACTOR_CLAIM_ENABLED", False)
    monkeypatch.setattr(settings, "ACTOR_CLAIM_SECRET_KEY", None)
    before = mock_db_session.query(ClinicianPatientAssignment).count()

    app.dependency_overrides[get_db] = lambda: mock_db_session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post(
                "/api/v1/admin/assignments",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"clinician_id": "550e8400-e29b-41d4-a716-446655440009", "patient_id": 2},
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    mock_db_session.expire_all()
    assert mock_db_session.query(ClinicianPatientAssignment).count() == before
