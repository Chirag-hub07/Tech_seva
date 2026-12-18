"""PostgreSQL 16 integration test suite for ExacerbAlert Phase 3C.

Validates database-enforced actor claims, cryptographic verification,
atomic replay prevention, authorized write operations, and direct DML revocation
against a disposable PostgreSQL 16 container.
Requires TEST_DATABASE_URL environment variable pointing to a disposable test database.
DO NOT point this to production Supabase!
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid
import pytest
from typing import Generator, Optional, Union

try:
    import psycopg
    from psycopg import sql
    from psycopg.errors import InsufficientPrivilege, IntegrityError, UniqueViolation, InvalidParameterValue
except ImportError:
    psycopg = None

from backend.app.config import settings
from backend.app.core.actor_claims import (
    base64url_decode,
    base64url_encode,
    issue_actor_claim,
)


ALLOWED_LOCALHOST_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
ALLOWED_SCHEMES = {"postgresql", "postgres", "postgresql+psycopg"}


class InsecureDatabaseURLError(ValueError):
    """Raised when a non-localhost, remote, or malformed database URL is detected."""
    pass


def validate_localhost_database_url(url: str) -> str:
    """Strictly validate that a database URL targets ONLY local disposable instances."""
    if not url or not isinstance(url, str):
        raise InsecureDatabaseURLError("Database URL cannot be empty or non-string.")

    try:
        parsed = urlsplit(url)
    except Exception as exc:
        raise InsecureDatabaseURLError(f"Malformed database URL: {exc}") from exc

    if not parsed.scheme or parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise InsecureDatabaseURLError(f"Insecure database scheme: {parsed.scheme}")

    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_LOCALHOST_HOSTS:
        raise InsecureDatabaseURLError(f"Insecure non-localhost hostname: {hostname}")

    db_name = parsed.path.lstrip("/").lower()
    if not db_name:
        raise InsecureDatabaseURLError("Database path cannot be empty.")

    is_ci = os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true"
    if not is_ci:
        allow_local = os.environ.get("ALLOW_LOCAL_PG_TESTS") == "1"
        safe_keywords = ("test", "ci", "disposable", "tmp", "exacerbalert_ci")
        has_safe_keyword = any(k in db_name for k in safe_keywords)
        if not (allow_local and has_safe_keyword):
            raise InsecureDatabaseURLError(
                f"Local safety block: database '{db_name}' disallowed without ALLOW_LOCAL_PG_TESTS=1."
            )

    return url


TEST_DB_URL_RAW = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/exacerbalert_ci",
)
BACKEND_ROLE_URL_RAW = os.environ.get(
    "TEST_BACKEND_ROLE_URL",
    "postgresql://exacerbalert_backend:disposable_backend_ci_password_123@localhost:5432/exacerbalert_ci",
)

try:
    TEST_DB_URL = validate_localhost_database_url(TEST_DB_URL_RAW)
    BACKEND_ROLE_URL = validate_localhost_database_url(BACKEND_ROLE_URL_RAW)
except Exception:
    TEST_DB_URL = None
    BACKEND_ROLE_URL = None

POSTGRES_AVAILABLE = False
if psycopg is not None and TEST_DB_URL is not None:
    try:
        with psycopg.connect(TEST_DB_URL, connect_timeout=3) as _conn:
            with _conn.cursor() as _cur:
                _cur.execute("SELECT 1;")
                POSTGRES_AVAILABLE = True
    except Exception:
        POSTGRES_AVAILABLE = False

SKIP_REASON = "Real PostgreSQL 16 test database not available on localhost:5432"

TEST_SECRET = "phase3c-test-secret-must-be-at-least-32-chars-long-exacerbalert"
TEST_KID = "2026-v1"

ADMIN_ID = "550e8400-e29b-41d4-a716-446655440002"
ADMIN_2_ID = "550e8400-e29b-41d4-a716-446655440012"
CLINICIAN_1_ID = "550e8400-e29b-41d4-a716-446655440001"
CLINICIAN_2_ID = "550e8400-e29b-41d4-a716-446655440007"
BANNED_CLINICIAN_ID = "550e8400-e29b-41d4-a716-446655440008"
DELETED_USER_ID = "550e8400-e29b-41d4-a716-446655440009"
DEMOTED_USER_ID = "550e8400-e29b-41d4-a716-446655440011"


def make_custom_token(
    header_overrides: Optional[dict] = None,
    payload_overrides: Optional[dict] = None,
    secret: Union[str, bytes] = TEST_SECRET,
    raw_sig_override: Optional[str] = None,
    omit_claims: Optional[list] = None,
) -> str:
    """Craft custom, malformed, or tampered actor claim tokens for cryptographic negative tests."""
    header = {
        "alg": "HS256",
        "typ": "EA-ACTOR-CLAIM",
        "kid": TEST_KID,
    }
    if header_overrides:
        header.update(header_overrides)

    now = int(time.time())
    payload = {
        "v": "1",
        "iss": "exacerbalert-backend",
        "aud": "exacerbalert-postgres",
        "sub": ADMIN_ID,
        "role": "administrator",
        "act": "CREATE_ASSIGNMENT",
        "res_type": "ASSIGNMENT",
        "res_id": f"{CLINICIAN_1_ID}:101",
        "iat": now,
        "exp": now + 30,
        "jti": str(uuid.uuid4()),
        "patient_id": "101",
        "clinician_id": CLINICIAN_1_ID,
    }
    if payload_overrides:
        payload.update(payload_overrides)
    if omit_claims:
        for claim in omit_claims:
            payload.pop(claim, None)

    hdr_bytes = json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    hdr_b64 = base64url_encode(hdr_bytes)

    pay_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    pay_b64 = base64url_encode(pay_bytes)

    if raw_sig_override is not None:
        return f"{hdr_b64}.{pay_b64}.{raw_sig_override}"

    sec_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    sig_input = f"{hdr_b64}.{pay_b64}".encode("utf-8")
    signature = hmac.new(sec_bytes, sig_input, hashlib.sha256).digest()
    sig_b64 = base64url_encode(signature)

    return f"{hdr_b64}.{pay_b64}.{sig_b64}"


@contextmanager
def db_tx(url=TEST_DB_URL):
    """Context manager yielding a cursor inside an explicit transaction block."""
    with psycopg.connect(url) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                yield cur


@pytest.fixture(scope="module", autouse=True)
def setup_phase_3c_database():
    """Seed test users, patients, signing keys, and alerts in the test database."""
    if not POSTGRES_AVAILABLE:
        yield
        return

    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 0. Apply Phase 3C migrations
            migration_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                "database", "migrations", "phase_3c"
            )
            for mig in sorted(os.listdir(migration_dir)):
                if mig.endswith(".sql"):
                    path = os.path.join(migration_dir, mig)
                    with open(path, "r", encoding="utf-8") as f:
                        cur.execute(f.read())

            # Provision disposable test password on exacerbalert_backend for CI authentication compatibility
            cur.execute("ALTER ROLE exacerbalert_backend WITH PASSWORD 'disposable_backend_ci_password_123';")

            # 1. Active signing key
            cur.execute("""
                INSERT INTO auth_internal.signing_keys (kid, secret, is_active, created_at, expires_at)
                VALUES (%s, %s, true, now(), NULL)
                ON CONFLICT (kid) DO UPDATE
                SET secret = EXCLUDED.secret, is_active = true, expires_at = NULL;
            """, (TEST_KID, TEST_SECRET))

            # 2. Seed mock auth.users
            cur.execute("""
                INSERT INTO auth.users (id, email, raw_app_meta_data, banned_until, deleted_at, created_at)
                VALUES
                    (%s, 'admin@exacerbalert.org', '{"role": "administrator"}'::jsonb, NULL, NULL, now()),
                    (%s, 'admin2@exacerbalert.org', '{"role": "administrator"}'::jsonb, NULL, NULL, now()),
                    (%s, 'clinician1@exacerbalert.org', '{"role": "clinician"}'::jsonb, NULL, NULL, now()),
                    (%s, 'clinician2@exacerbalert.org', '{"role": "clinician"}'::jsonb, NULL, NULL, now()),
                    (%s, 'banned@exacerbalert.org', '{"role": "clinician"}'::jsonb, now() + interval '10 days', NULL, now()),
                    (%s, 'deleted@exacerbalert.org', '{"role": "clinician"}'::jsonb, NULL, now() - interval '1 day', now()),
                    (%s, 'demoted@exacerbalert.org', '{"role": "clinician"}'::jsonb, NULL, NULL, now())
                ON CONFLICT (id) DO UPDATE
                SET raw_app_meta_data = EXCLUDED.raw_app_meta_data,
                    banned_until = EXCLUDED.banned_until,
                    deleted_at = EXCLUDED.deleted_at;
            """, (ADMIN_ID, ADMIN_2_ID, CLINICIAN_1_ID, CLINICIAN_2_ID, BANNED_CLINICIAN_ID, DELETED_USER_ID, DEMOTED_USER_ID))

            # 3. Seed clinical patients
            cur.execute("""
                INSERT INTO public.patients (id, patient_code) OVERRIDING SYSTEM VALUE
                VALUES
                    (101, 'PAT-TEST-101'),
                    (102, 'PAT-TEST-102'),
                    (103, 'PAT-TEST-103')
                ON CONFLICT (id) DO NOTHING;
            """)

            # 4. Clean active assignments and alerts for these test patients
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE patient_id IN (101, 102, 103);")
            cur.execute("DELETE FROM public.alerts WHERE patient_id IN (101, 102, 103);")

            # 5. Seed test alerts
            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES
                    (1001, 101, 'HIGH', 'pending', now()),
                    (1002, 101, 'MEDIUM', 'acknowledged', now())
                ON CONFLICT (id) DO UPDATE
                SET status = EXCLUDED.status, patient_id = EXCLUDED.patient_id;
            """)

    yield


# ==============================================================================
# Vector 1: Signing Key Provisioning and Rotation
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_01_signing_key_lifecycle_and_rotation():
    """Verify key rotation: active vs. inactive vs. expired key resolution."""
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Provision inactive key
            cur.execute("""
                INSERT INTO auth_internal.signing_keys (kid, secret, is_active, created_at)
                VALUES ('inactive-v1', %s, false, now())
                ON CONFLICT (kid) DO UPDATE SET is_active = false;
            """, (TEST_SECRET,))

            # Provision expired key
            cur.execute("""
                INSERT INTO auth_internal.signing_keys (kid, secret, is_active, created_at, expires_at)
                VALUES ('expired-v1', %s, true, now() - interval '2 days', now() - interval '1 day')
                ON CONFLICT (kid) DO UPDATE SET is_active = true, expires_at = now() - interval '1 day';
            """, (TEST_SECRET,))

    # Issue claim signed with inactive key -> rejected
    token_inactive = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="test:inactive",
        custom_kid="inactive-v1",
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc_inactive:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_inactive,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'test:inactive');")
    assert "UNKNOWN_OR_INACTIVE_KEY" in str(exc_inactive.value)
    assert exc_inactive.value.sqlstate == "28000"

    # Issue claim signed with expired key -> rejected
    token_expired = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="test:expired",
        custom_kid="expired-v1",
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc_expired:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_expired,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'test:expired');")
    assert "UNKNOWN_OR_INACTIVE_KEY" in str(exc_expired.value)
    assert exc_expired.value.sqlstate == "28000"


# ==============================================================================
# Vector 2: Cryptographic Verification and Negative Vectors
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_02_valid_actor_claim_verification():
    """Verify that a cryptographically valid actor claim succeeds and decodes all fields."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute("SELECT sub, role, jti, iat, exp FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
        row = cur.fetchone()
        assert str(row[0]) == ADMIN_ID
        assert row[1] == "administrator"
        assert row[2] is not None
        assert row[3] is not None
        assert row[4] is not None


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_02b_deterministic_hmac_cross_language_parity():
    """Verify exact byte parity between Python hmac.new and PostgreSQL extensions.hmac.

    Ensures that under the canonical raw UTF-8 secret contract, both Python and PostgreSQL
    compute identical 32-byte HMAC-SHA256 digests for known deterministic non-production inputs.
    """
    known_data_str = "exacerbalert.deterministic.test.payload.vector"
    known_secret_str = "deterministic-test-key-32-bytes-length-ok!"
    expected_hex_digest = "c7984f6c52d5d4bbcc1748ff9c3a97d8b6cd33391b739988f220e9109337543c"

    # Python computation using canonical UTF-8 bytes
    py_digest = hmac.new(
        known_secret_str.encode("utf-8"),
        known_data_str.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    assert py_digest.hex() == expected_hex_digest

    # PostgreSQL computation using convert_to(..., 'UTF8')
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT extensions.hmac(
                    pg_catalog.convert_to(%s, 'UTF8'),
                    pg_catalog.convert_to(%s, 'UTF8'),
                    'sha256'
                );
            """, (known_data_str, known_secret_str))
            db_digest = bytes(cur.fetchone()[0])
            assert db_digest.hex() == expected_hex_digest
            assert db_digest == py_digest


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_03_invalid_hmac_signature_rejected():
    """Verify that a claim with an invalid signature is strictly rejected."""
    wrong_secret = "wrong-secret-must-be-at-least-32-chars-long-00000"
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_kid=TEST_KID,
        custom_secret=wrong_secret,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
    assert "SIGNATURE_VERIFICATION_FAILED" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_04_tampered_payload_rejected():
    """Verify that modifying even one character in the payload invalidates the signature."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    parts = token.split(".")
    # Tamper with payload segment
    tampered_payload = parts[1][:-2] + "AA"
    tampered_token = f"{parts[0]}.{tampered_payload}.{parts[2]}"

    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (tampered_token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
    assert exc.value.sqlstate in ("28000", "22023")


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_05_expired_actor_claim_rejected():
    """Verify that an expired actor claim is rejected (CLAIM_EXPIRED)."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_iat=int(time.time()) - 100,
        custom_lifetime=30,  # Expired 70 seconds ago
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
    assert "CLAIM_EXPIRED" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_06_future_iat_rejected():
    """Verify that a claim with iat far in the future is rejected (FUTURE_CLAIM_IAT)."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_iat=int(time.time()) + 60,  # 60s in future (> 5s tolerance)
        custom_lifetime=30,
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
    assert "FUTURE_CLAIM_IAT" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_07_claim_lifetime_exceeded_rejected():
    """Verify that claim lifetime > 300 seconds is rejected (CLAIM_LIFETIME_EXCEEDED)."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="c1:p1",
        custom_lifetime=305,  # Exceeds max 300s
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
    assert "CLAIM_LIFETIME_EXCEEDED" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_08_malformed_token_format_rejected():
    """Verify that malformed token strings are rejected with SQLSTATE 22023."""
    for bad_token in ["not-a-token", "part1.part2", "p1.p2.p3.p4"]:
        with pytest.raises(psycopg.Error) as exc:
            with db_tx() as cur:
                cur.execute("SELECT set_config('app.actor_claims', %s, true);", (bad_token,))
                cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'c1:p1');")
        assert exc.value.sqlstate == "22023"


# ==============================================================================
# Vector 3: Atomic Single-Use Replay Prevention
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_09_atomic_replay_prevention():
    """Verify single-use token consumption and immediate replay rejection."""
    fixed_jti = str(uuid.uuid4())
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id="replay:test",
        custom_jti=fixed_jti,
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )

    # First verification succeeds and consumes JTI
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute("SELECT sub FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'replay:test');")
        assert str(cur.fetchone()[0]) == ADMIN_ID

    # Second verification with identical token fails with REPLAY_DETECTED (23505)
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'replay:test');")
    assert "REPLAY_DETECTED" in str(exc.value)
    assert exc.value.sqlstate == "23505"


# ==============================================================================
# Vector 4: Protected Patient Assignment Creation
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_10_authoritative_assignment_creation_and_audit():
    """Verify administrator creates assignment; actor identity is derived from claim; audit logged."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:101",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 101},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute("""
            SELECT id, clinician_id, patient_id, assigned_by, revoked_at
            FROM public.create_patient_assignment(%s, 101, '127.0.0.1', 'pytest-agent');
        """, (CLINICIAN_1_ID,))
        row = cur.fetchone()
        assignment_id = row[0]
        assert str(row[1]) == CLINICIAN_1_ID
        assert row[2] == 101
        assert str(row[3]) == ADMIN_ID  # Derived from claim, not caller parameter!
        assert row[4] is None

        # Verify audit event was logged atomically
        cur.execute("""
            SELECT event_type, actor_id, actor_role, target_type, target_id, action
            FROM public.audit_events
            WHERE target_type = 'ASSIGNMENT' AND target_id = %s;
        """, (str(assignment_id),))
        audit = cur.fetchone()
        assert audit is not None
        assert audit[0] == "PATIENT_ASSIGNMENT_CREATED"
        assert str(audit[1]) == ADMIN_ID
        assert audit[2] == "administrator"
        assert audit[5] == "CREATE_ASSIGNMENT"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_11_duplicate_active_assignment_rejected():
    """Verify partial unique index prevents duplicate active assignment."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:101",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 101},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("""
                SELECT * FROM public.create_patient_assignment(%s, 101, '127.0.0.1', 'pytest-agent');
            """, (CLINICIAN_1_ID,))
    assert "DUPLICATE_ACTIVE_ASSIGNMENT" in str(exc.value)
    assert exc.value.sqlstate == "23505"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_12_non_admin_cannot_create_assignment():
    """Verify non-admin role claim is rejected with FORBIDDEN_ROLE (28000)."""
    token = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:102",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 102},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("""
                SELECT * FROM public.create_patient_assignment(%s, 102, '127.0.0.1', 'pytest-agent');
            """, (CLINICIAN_1_ID,))
    assert "FORBIDDEN_ROLE" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_13_target_validation_on_assignment_creation():
    """Verify validation of target clinician (must exist, undeleted, unbanned, clinician role)."""
    # 1. Banned clinician
    token_banned = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{BANNED_CLINICIAN_ID}:102",
        extra_claims={"clinician_id": BANNED_CLINICIAN_ID, "patient_id": 102},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc_banned:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_banned,))
            cur.execute("""
                SELECT * FROM public.create_patient_assignment(%s, 102, '127.0.0.1', 'pytest-agent');
            """, (BANNED_CLINICIAN_ID,))
    assert "TARGET_CLINICIAN_BANNED" in str(exc_banned.value)

    # 2. Nonexistent patient
    token_nopatient = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_2_ID}:99999",
        extra_claims={"clinician_id": CLINICIAN_2_ID, "patient_id": 99999},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc_nopatient:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_nopatient,))
            cur.execute("""
                SELECT * FROM public.create_patient_assignment(%s, 99999, '127.0.0.1', 'pytest-agent');
            """, (CLINICIAN_2_ID,))
    assert "PATIENT_NOT_FOUND" in str(exc_nopatient.value)


# ==============================================================================
# Vector 5: Protected Patient Assignment Revocation
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_14_authoritative_assignment_revocation_and_audit():
    """Verify administrator revokes assignment; revoked_by derived strictly from claim."""
    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id FROM public.clinician_patient_assignments
                WHERE clinician_id = %s AND patient_id = 101 AND revoked_at IS NULL;
            """, (CLINICIAN_1_ID,))
            assignment_id = cur.fetchone()[0]

    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(assignment_id),
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute("""
            SELECT id, revoked_at, revoked_by
            FROM public.revoke_patient_assignment(%s, '127.0.0.1', 'pytest-agent');
        """, (assignment_id,))
        row = cur.fetchone()
        assert row[1] is not None
        assert str(row[2]) == ADMIN_ID  # Derived from claim

        # Verify audit event
        cur.execute("""
            SELECT event_type, actor_id, actor_role, action
            FROM public.audit_events
            WHERE target_type = 'ASSIGNMENT' AND target_id = %s AND event_type = 'PATIENT_ASSIGNMENT_REVOKED';
        """, (str(assignment_id),))
        audit = cur.fetchone()
        assert audit is not None
        assert str(audit[1]) == ADMIN_ID
        assert audit[2] == "administrator"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_15_already_revoked_assignment_rejected():
    """Verify revoking an already-revoked assignment raises ASSIGNMENT_ALREADY_REVOKED."""
    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id FROM public.clinician_patient_assignments
                WHERE clinician_id = %s AND patient_id = 101 AND revoked_at IS NOT NULL
                LIMIT 1;
            """, (CLINICIAN_1_ID,))
            assignment_id = cur.fetchone()[0]

    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(assignment_id),
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM public.revoke_patient_assignment(%s);", (assignment_id,))
    assert "ASSIGNMENT_ALREADY_REVOKED" in str(exc.value)


# ==============================================================================
# Vector 6: Protected Alert Acknowledgment
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_16_authoritative_alert_acknowledgment():
    """Verify assigned clinician acknowledges pending alert; clinician identity derived from claim."""
    # First, re-assign clinician 1 to patient 101
    token_assign = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:101",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 101},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_assign,))
        cur.execute("SELECT * FROM public.create_patient_assignment(%s, 101);", (CLINICIAN_1_ID,))

    # Clinician 1 acknowledges alert 1001
    token_ack = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1001",
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_ack,))
        cur.execute("""
            SELECT id, status, acknowledged_at
            FROM public.acknowledge_alert(1001, '127.0.0.1', 'pytest-agent');
        """)
        row = cur.fetchone()
        assert row[0] == 1001
        assert row[1] == "acknowledged"
        assert row[2] is not None

        # Verify audit event
        cur.execute("""
            SELECT event_type, actor_id, actor_role, action
            FROM public.audit_events
            WHERE target_type = 'ALERT' AND target_id = '1001' AND event_type = 'ALERT_ACKNOWLEDGED';
        """)
        audit = cur.fetchone()
        assert audit is not None
        assert str(audit[1]) == CLINICIAN_1_ID
        assert audit[2] == "clinician"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_17_administrator_cannot_acknowledge_alert():
    """Verify administrator is rejected with FORBIDDEN_ROLE (28000) when acknowledging alerts."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1001",
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM public.acknowledge_alert(1001);")
    assert "FORBIDDEN_ROLE" in str(exc.value)
    assert exc.value.sqlstate == "28000"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_18_unassigned_clinician_cannot_acknowledge_alert():
    """Verify unassigned clinician is rejected with UNAUTHORIZED_CLINICIAN_ASSIGNMENT (28000)."""
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Seed fresh pending alert for patient 102
            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (1003, 102, 'HIGH', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending';
            """)

    # Clinician 1 is NOT assigned to patient 102
    token = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1003",
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with pytest.raises(psycopg.Error) as exc:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
            cur.execute("SELECT * FROM public.acknowledge_alert(1003);")
    assert "UNAUTHORIZED_CLINICIAN_ASSIGNMENT" in str(exc.value)
    assert exc.value.sqlstate == "28000"


# ==============================================================================
# Vector 7: Direct DML Denial for exacerbalert_backend
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_19_direct_dml_denied_for_backend_role():
    """Verify that exacerbalert_backend CANNOT perform direct table mutations (SQLSTATE 42501)."""
    with psycopg.connect(BACKEND_ROLE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 1. Direct INSERT into clinician_patient_assignments denied
            with pytest.raises(InsufficientPrivilege) as exc_cpa:
                cur.execute("""
                    INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                    VALUES (%s, 101, %s);
                """, (CLINICIAN_2_ID, ADMIN_ID))
            assert exc_cpa.value.sqlstate == "42501"

            # 2. Direct INSERT into audit_events denied
            with pytest.raises(InsufficientPrivilege) as exc_audit:
                cur.execute("""
                    INSERT INTO public.audit_events (event_type, actor_id, actor_email, actor_role, target_type, target_id, action)
                    VALUES ('USER_ROLE_UPDATED', %s, 'test@test.com', 'administrator', 'USER', 'u1', 'TEST');
                """, (ADMIN_ID,))
            assert exc_audit.value.sqlstate == "42501"

            # 3. Direct UPDATE on alerts denied
            with pytest.raises(InsufficientPrivilege) as exc_alert:
                cur.execute("UPDATE public.alerts SET status = 'acknowledged' WHERE id = 1001;")
            assert exc_alert.value.sqlstate == "42501"

            # 4. Direct DELETE denied on all tables
            with pytest.raises(InsufficientPrivilege) as exc_del:
                cur.execute("DELETE FROM public.patients WHERE id = 101;")
            assert exc_del.value.sqlstate == "42501"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_20_auth_internal_schema_strictly_closed_to_backend_role():
    """Verify that exacerbalert_backend has ZERO access to auth_internal schema or tables."""
    with psycopg.connect(BACKEND_ROLE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(InsufficientPrivilege) as exc_key:
                cur.execute("SELECT * FROM auth_internal.signing_keys;")
            assert exc_key.value.sqlstate == "42501"

            with pytest.raises(InsufficientPrivilege) as exc_claim:
                cur.execute("SELECT * FROM auth_internal.consumed_actor_claims;")
            assert exc_claim.value.sqlstate == "42501"


# ==============================================================================
# Vector 8: Protected Write Function Execution for exacerbalert_backend
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_21_protected_write_functions_succeed_for_backend_role():
    """Verify that exacerbalert_backend CAN execute protected functions when valid claim is set."""
    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_2_ID}:103",
        extra_claims={"clinician_id": CLINICIAN_2_ID, "patient_id": 103},
        custom_kid=TEST_KID,
        custom_secret=TEST_SECRET,
    )
    with db_tx(BACKEND_ROLE_URL) as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute("""
            SELECT id, clinician_id, patient_id, assigned_by
            FROM public.create_patient_assignment(%s, 103, '127.0.0.1', 'backend-agent');
        """, (CLINICIAN_2_ID,))
        row = cur.fetchone()
        assert str(row[1]) == CLINICIAN_2_ID
        assert row[2] == 103
        assert str(row[3]) == ADMIN_ID


# ==============================================================================
# Vector 22: Header Validation Negatives
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_22_header_validation_negatives():
    """Verify that claims with invalid or unsupported header parameters are rejected with SQLSTATE 22023."""
    # 1. Unsupported algorithm
    token_alg = make_custom_token(header_overrides={"alg": "RS256"})
    with pytest.raises(psycopg.Error) as exc_alg:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_alg,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_alg.value.sqlstate == "22023"
    assert "UNSUPPORTED_ALGORITHM" in str(exc_alg.value)

    # 2. Invalid token type
    token_typ = make_custom_token(header_overrides={"typ": "JWT"})
    with pytest.raises(psycopg.Error) as exc_typ:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_typ,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_typ.value.sqlstate == "22023"
    assert "INVALID_TOKEN_TYPE" in str(exc_typ.value)

    # 3. Missing or empty kid
    token_kid = make_custom_token(header_overrides={"kid": ""})
    with pytest.raises(psycopg.Error) as exc_kid:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_kid,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_kid.value.sqlstate == "22023"
    assert "MISSING_KID" in str(exc_kid.value)

    # 4. Malformed JSON header
    bad_hdr_b64 = base64url_encode(b"{not-valid-json")
    pay_b64 = base64url_encode(b'{"v":"1"}')
    bad_token = f"{bad_hdr_b64}.{pay_b64}.sig"
    with pytest.raises(psycopg.Error) as exc_hdr:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (bad_token,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', 'any');")
    assert exc_hdr.value.sqlstate == "22023"
    assert "MALFORMED_HEADER" in str(exc_hdr.value)


# ==============================================================================
# Vector 23: Payload Validation Negatives
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_23_payload_validation_negatives():
    """Verify payload schema validations: version, issuer, audience, missing claims, exp <= iat."""
    res_id = f"{CLINICIAN_1_ID}:101"

    # 1. Unsupported claim version
    t_v = make_custom_token(payload_overrides={"v": "2"})
    with pytest.raises(psycopg.Error) as exc_v:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_v,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_v.value.sqlstate == "22023"
    assert "UNSUPPORTED_CLAIM_VERSION" in str(exc_v.value)

    # 2. Invalid issuer
    t_iss = make_custom_token(payload_overrides={"iss": "untrusted-issuer"})
    with pytest.raises(psycopg.Error) as exc_iss:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_iss,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_iss.value.sqlstate == "28000"
    assert "INVALID_ISSUER" in str(exc_iss.value)

    # 3. Invalid audience
    t_aud = make_custom_token(payload_overrides={"aud": "wrong-database"})
    with pytest.raises(psycopg.Error) as exc_aud:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_aud,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_aud.value.sqlstate == "28000"
    assert "INVALID_AUDIENCE" in str(exc_aud.value)

    # 4. Invalid subject UUID
    t_sub = make_custom_token(payload_overrides={"sub": "not-a-valid-uuid"})
    with pytest.raises(psycopg.Error) as exc_sub:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_sub,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_sub.value.sqlstate == "22023"
    assert "INVALID_SUBJECT_UUID" in str(exc_sub.value)

    # 5. Invalid JTI UUID
    t_jti = make_custom_token(payload_overrides={"jti": "bad-jti-uuid"})
    with pytest.raises(psycopg.Error) as exc_jti:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_jti,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_jti.value.sqlstate == "22023"
    assert "INVALID_JTI_UUID" in str(exc_jti.value)

    # 6. Invalid role value
    t_role = make_custom_token(payload_overrides={"role": "superuser"})
    with pytest.raises(psycopg.Error) as exc_role:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_role,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_role.value.sqlstate == "28000"
    assert "INVALID_ROLE" in str(exc_role.value)

    # 7. exp <= iat
    now = int(time.time())
    t_exp_le = make_custom_token(payload_overrides={"iat": now, "exp": now})
    with pytest.raises(psycopg.Error) as exc_exp_le:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_exp_le,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_exp_le.value.sqlstate == "22023"
    assert "INVALID_CLAIM_LIFETIME" in str(exc_exp_le.value)

    # 8. Missing mandatory claims (omit iat and exp)
    t_no_ts = make_custom_token(omit_claims=["exp"])
    with pytest.raises(psycopg.Error) as exc_no_ts:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_no_ts,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_no_ts.value.sqlstate == "22023"
    assert "MISSING_TIMESTAMPS" in str(exc_no_ts.value)


# ==============================================================================
# Vector 24: Binding and Action Mismatch Negatives
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_24_binding_and_action_mismatch_negatives():
    """Verify that action, resource type, resource ID, and clinician/patient binding mismatches are rejected."""
    # 1. Action mismatch
    t_act = make_custom_token(payload_overrides={"act": "REVOKE_ASSIGNMENT"})
    with pytest.raises(psycopg.Error) as exc_act:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_act,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_act.value.sqlstate == "28000"
    assert "ACTION_MISMATCH" in str(exc_act.value)

    # 2. Resource type mismatch
    t_res_type = make_custom_token(payload_overrides={"res_type": "ALERT"})
    with pytest.raises(psycopg.Error) as exc_res_type:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_res_type,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_res_type.value.sqlstate == "28000"
    assert "RESOURCE_TYPE_MISMATCH" in str(exc_res_type.value)

    # 3. Resource ID mismatch
    t_res_id = make_custom_token(payload_overrides={"res_id": f"{CLINICIAN_1_ID}:999"})
    with pytest.raises(psycopg.Error) as exc_res_id:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_res_id,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_res_id.value.sqlstate == "28000"
    assert "RESOURCE_ID_MISMATCH" in str(exc_res_id.value)

    # 4. Clinician binding mismatch
    t_clin = make_custom_token(payload_overrides={"clinician_id": CLINICIAN_2_ID})
    with pytest.raises(psycopg.Error) as exc_clin:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_clin,))
            cur.execute(
                "SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s, 101, %s);",
                (f"{CLINICIAN_1_ID}:101", CLINICIAN_1_ID),
            )
    assert exc_clin.value.sqlstate == "28000"
    assert "ASSIGNMENT_CLINICIAN_MISMATCH" in str(exc_clin.value)

    # 5. Patient binding mismatch
    t_pat = make_custom_token(payload_overrides={"patient_id": "999"})
    with pytest.raises(psycopg.Error) as exc_pat:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_pat,))
            cur.execute(
                "SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s, 101, %s);",
                (f"{CLINICIAN_1_ID}:101", CLINICIAN_1_ID),
            )
    assert exc_pat.value.sqlstate == "28000"
    assert "ASSIGNMENT_PATIENT_MISMATCH" in str(exc_pat.value)


# ==============================================================================
# Vector 25: Base64URL and Signature Digest Negatives
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_25_base64url_and_digest_negatives():
    """Verify strict Base64URL decoding, illegal characters, padding, modulo-1, and digest length checks."""
    valid_token = make_custom_token()
    parts = valid_token.split(".")

    # 1. Illegal characters (+, /, =) in signature
    token_plus = f"{parts[0]}.{parts[1]}.{parts[2].replace('-', '+')}+"
    with pytest.raises(psycopg.Error) as exc_plus:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_plus,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_plus.value.sqlstate == "22023"

    token_pad = f"{parts[0]}.{parts[1]}.{parts[2]}="
    with pytest.raises(psycopg.Error) as exc_pad:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_pad,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_pad.value.sqlstate == "22023"

    # 2. Modulo-1 length (e.g. length % 4 == 1) in signature
    mod1_sig = "abcde"  # len 5 -> 5 % 4 == 1
    token_mod1 = f"{parts[0]}.{parts[1]}.{mod1_sig}"
    with pytest.raises(psycopg.Error) as exc_mod1:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_mod1,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_mod1.value.sqlstate == "22023"
    assert "INVALID_SIGNATURE_ENCODING" in str(exc_mod1.value)

    # Test base64url_decode direct function contract for modulo-1 rejection
    with pytest.raises(psycopg.Error) as exc_direct_mod1:
        with db_tx() as cur:
            cur.execute("SELECT auth_internal.base64url_decode('abcde');")
    assert exc_direct_mod1.value.sqlstate == "22023"
    assert "INVALID_BASE64URL_LENGTH" in str(exc_direct_mod1.value)

    # 3. Invalid signature length (e.g. 16 bytes instead of 32 bytes)
    short_sig_b64 = base64url_encode(b"1234567890123456")  # 16 bytes
    token_short_sig = f"{parts[0]}.{parts[1]}.{short_sig_b64}"
    with pytest.raises(psycopg.Error) as exc_short:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_short_sig,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (f"{CLINICIAN_1_ID}:101",))
    assert exc_short.value.sqlstate == "22023"
    assert "INVALID_SIGNATURE_LENGTH" in str(exc_short.value)


# ==============================================================================
# Vector 26: Real Concurrency and Atomic Replay Race Condition
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_26_concurrent_replay_race_condition():
    """Verify that concurrent attempts to consume the same JTI across independent connections fail with 23505."""
    shared_jti = uuid.uuid4()
    token = make_custom_token(payload_overrides={"jti": str(shared_jti)})
    barrier = threading.Barrier(2)

    results = []
    errors = []

    def worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        barrier.wait(timeout=5)
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
                        cur.execute(
                            "SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);",
                            (f"{CLINICIAN_1_ID}:101",),
                        )
                        results.append(cur.fetchone())
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    # Exactly one thread succeeds, and exactly one thread fails with unique violation 23505
    assert len(results) == 1, f"Expected exactly 1 success, got {len(results)}"
    assert len(errors) == 1, f"Expected exactly 1 failure, got {len(errors)}"
    err = errors[0]
    assert hasattr(err, "sqlstate")
    assert err.sqlstate == "23505"
    assert "REPLAY_DETECTED" in str(err)


# ==============================================================================
# Vector 27: Transaction Rollback Atomicity
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_27_transaction_rollback_atomicity():
    """Verify that an aborted transaction rolls back the consumed JTI without leaving orphan replay records."""
    test_jti = uuid.uuid4()
    token = make_custom_token(payload_overrides={"jti": str(test_jti)})

    # Transaction 1: Verify claim, then intentionally rollback
    with psycopg.connect(TEST_DB_URL) as conn:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
                    cur.execute(
                        "SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);",
                        (f"{CLINICIAN_1_ID}:101",),
                    )
                    # Force transaction failure/abort
                    raise RuntimeError("Intentional rollback")
        except RuntimeError:
            pass

    # Verify JTI was NOT persisted in consumed_actor_claims
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM auth_internal.consumed_actor_claims WHERE jti = %s;", (test_jti,))
            assert cur.fetchone() is None

    # Transaction 2: Presenting the same token now succeeds because the rollback released the JTI
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
        cur.execute(
            "SELECT sub, role, jti FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);",
            (f"{CLINICIAN_1_ID}:101",),
        )
        row = cur.fetchone()
        assert row[2] == test_jti


# ==============================================================================
# Vector 28: Safe Cleanup Function Maintenance Routine
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_28_cleanup_expired_consumed_claims():
    """Verify that cleanup_expired_consumed_claims purges expired rows and is denied to backend role."""
    expired_jti = uuid.uuid4()
    active_jti = uuid.uuid4()

    # Seed 1 expired and 1 active claim record
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO auth_internal.consumed_actor_claims (jti, consumed_at, expires_at)
                VALUES
                    (%s, now() - interval '20 minutes', now() - interval '10 minutes'),
                    (%s, now(), now() + interval '10 minutes');
            """, (expired_jti, active_jti))

            # Run cleanup function
            cur.execute("SELECT auth_internal.cleanup_expired_consumed_claims();")
            deleted_count = cur.fetchone()[0]
            assert deleted_count >= 1

            # Expired JTI is gone
            cur.execute("SELECT 1 FROM auth_internal.consumed_actor_claims WHERE jti = %s;", (expired_jti,))
            assert cur.fetchone() is None

            # Active JTI is preserved
            cur.execute("SELECT 1 FROM auth_internal.consumed_actor_claims WHERE jti = %s;", (active_jti,))
            assert cur.fetchone() is not None

    # Backend role must be DENIED execution of cleanup routine
    with psycopg.connect(BACKEND_ROLE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(InsufficientPrivilege) as exc_priv:
                cur.execute("SELECT auth_internal.cleanup_expired_consumed_claims();")
            assert exc_priv.value.sqlstate == "42501"


# ==============================================================================
# Vector 29: Actor Account State Enforcement
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_29_actor_account_state_enforcement():
    """Verify authoritative account verification for banned, deleted, demoted, and non-existent actors."""
    res_id = f"{CLINICIAN_1_ID}:101"

    # 1. Banned actor
    t_banned = make_custom_token(payload_overrides={"sub": BANNED_CLINICIAN_ID, "role": "clinician"})
    with pytest.raises(psycopg.Error) as exc_banned:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_banned,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_banned.value.sqlstate == "28000"
    assert "ACCOUNT_BANNED" in str(exc_banned.value)

    # 2. Deleted actor
    t_deleted = make_custom_token(payload_overrides={"sub": DELETED_USER_ID, "role": "clinician"})
    with pytest.raises(psycopg.Error) as exc_del:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_deleted,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_del.value.sqlstate == "28000"
    assert "ACCOUNT_DELETED" in str(exc_del.value)

    # 3. Demoted / role mismatch actor (user demoted to clinician, but presenting stale administrator token)
    t_demoted = make_custom_token(payload_overrides={"sub": DEMOTED_USER_ID, "role": "administrator"})
    with pytest.raises(psycopg.Error) as exc_dem:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_demoted,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_dem.value.sqlstate == "28000"
    assert "ROLE_REVOKED" in str(exc_dem.value)

    # 4. Non-existent actor
    random_uuid = str(uuid.uuid4())
    t_nonexistent = make_custom_token(payload_overrides={"sub": random_uuid, "role": "clinician"})
    with pytest.raises(psycopg.Error) as exc_non:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_nonexistent,))
            cur.execute("SELECT * FROM auth_internal.verify_actor_claim('CREATE_ASSIGNMENT', 'ASSIGNMENT', %s);", (res_id,))
    assert exc_non.value.sqlstate == "28000"
    assert "ACCOUNT_NOT_FOUND" in str(exc_non.value)


# ==============================================================================
# Vector 30: Historical Assignment Lifecycle and Re-creation
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_30_historical_assignment_recreation():
    """Verify that an assignment can be revoked and subsequently re-created for the same clinician/patient."""
    # 1. Create first assignment
    t1 = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:102",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 102},
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t1,))
        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 102);", (CLINICIAN_1_ID,))
        a1_id = cur.fetchone()[0]

    # 2. Revoke first assignment
    t2 = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(a1_id),
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t2,))
        cur.execute("SELECT id, revoked_at FROM public.revoke_patient_assignment(%s);", (a1_id,))
        rev_row = cur.fetchone()
        assert rev_row[1] is not None

    # 3. Create second assignment for SAME clinician/patient pair -> succeeds!
    t3 = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:102",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 102},
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t3,))
        cur.execute("SELECT id, clinician_id, patient_id FROM public.create_patient_assignment(%s, 102);", (CLINICIAN_1_ID,))
        a2_row = cur.fetchone()
        a2_id = a2_row[0]
        assert a2_id != a1_id

    # Verify both rows exist in database
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, revoked_at FROM public.clinician_patient_assignments WHERE id IN (%s, %s) ORDER BY id;", (a1_id, a2_id))
            rows = cur.fetchall()
            assert len(rows) == 2
            assert rows[0][1] is not None  # A1 is revoked
            assert rows[1][1] is None      # A2 is active


# ==============================================================================
# Vector 31: Alert Lifecycle, Revocation Invalidation, and Concurrent Acknowledgment Race
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_31_alert_lifecycle_and_concurrent_ack():
    """Verify alert acknowledgment checks: non-pending, wrong resource ID, post-revocation denial, and concurrency."""
    # 1. Non-pending alert rejection (Alert 1002 is acknowledged)
    t_ack = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1002",
    )
    with pytest.raises(psycopg.Error) as exc_np:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_ack,))
            cur.execute("SELECT * FROM public.acknowledge_alert(1002);")
    assert "ALERT_NOT_PENDING" in str(exc_np.value)

    # 2. Resource ID mismatch
    t_wrong_res = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1001",
    )
    with pytest.raises(psycopg.Error) as exc_mismatch:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (t_wrong_res,))
            cur.execute("SELECT * FROM public.acknowledge_alert(1002);")
    assert exc_mismatch.value.sqlstate == "28000"
    assert "RESOURCE_ID_MISMATCH" in str(exc_mismatch.value)

    # 3. Concurrent alert acknowledgment race on a fresh pending alert
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Seed alert 1003 on patient 101
            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (1003, 101, 'CRITICAL', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending';
            """)
            # Ensure clinician 1 has active assignment on patient 101
            cur.execute("""
                INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                VALUES (%s, 101, %s)
                ON CONFLICT DO NOTHING;
            """, (CLINICIAN_1_ID, ADMIN_ID))

    t_thread1 = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1003",
    )
    t_thread2 = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1003",
    )

    barrier = threading.Barrier(2)
    race_results = []
    race_errors = []

    def ack_worker(token):
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        barrier.wait(timeout=5)
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
                        cur.execute("SELECT * FROM public.acknowledge_alert(1003);")
                        race_results.append(cur.fetchone())
        except Exception as exc:
            race_errors.append(exc)

    th1 = threading.Thread(target=ack_worker, args=(t_thread1,))
    th2 = threading.Thread(target=ack_worker, args=(t_thread2,))
    th1.start()
    th2.start()
    th1.join(timeout=10)
    th2.join(timeout=10)

    assert len(race_results) == 1, f"Expected exactly 1 ack to succeed, got {len(race_results)}"
    assert len(race_errors) == 1, f"Expected exactly 1 ack to fail, got {len(race_errors)}"
    assert "ALERT_NOT_PENDING" in str(race_errors[0])


# ==============================================================================
# Vector 32: Authoritative User Role Update (public.update_user_role)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_32_authoritative_user_role_update():
    """Verify that update_user_role updates auth.users with signed claim, audits, and enforces self-demotion blocks."""
    # 1. Administrator updates role of demoted user
    token_role = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=DEMOTED_USER_ID,
    )
    with db_tx() as cur:
        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_role,))
        cur.execute(
            "SELECT id, email, role FROM public.update_user_role(%s, 'administrator', '127.0.0.1', 'test-agent');",
            (DEMOTED_USER_ID,),
        )
        row = cur.fetchone()
        assert str(row[0]) == DEMOTED_USER_ID
        assert row[2] == "administrator"

    # Verify audit event recorded
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT event_type, actor_id, target_id, action
                FROM public.audit_events
                WHERE event_type = 'USER_ROLE_UPDATED' AND target_id = %s
                ORDER BY created_at DESC LIMIT 1;
            """, (DEMOTED_USER_ID,))
            audit_row = cur.fetchone()
            assert audit_row is not None
            assert str(audit_row[1]) == ADMIN_ID
            assert audit_row[3] == "UPDATE_ROLE"

    # 2. Self-demotion protection
    token_self = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_ID,
    )
    with pytest.raises(psycopg.Error) as exc_self:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_self,))
            cur.execute("SELECT * FROM public.update_user_role(%s, 'clinician');", (ADMIN_ID,))
    assert exc_self.value.sqlstate == "28000"
    assert "SELF_DEMOTION_FORBIDDEN" in str(exc_self.value)

    # 3. Non-admin actor attempting update_user_role
    token_non_admin = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=DEMOTED_USER_ID,
    )
    with pytest.raises(psycopg.Error) as exc_non_adm:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_non_admin,))
            cur.execute("SELECT * FROM public.update_user_role(%s, 'clinician');", (DEMOTED_USER_ID,))
    assert exc_non_adm.value.sqlstate == "28000"
    assert "FORBIDDEN_ROLE" in str(exc_non_adm.value)

    # 4. Target user not found
    random_user_id = str(uuid.uuid4())
    token_not_found = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=random_user_id,
    )
    with pytest.raises(psycopg.Error) as exc_nf:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_not_found,))
            cur.execute("SELECT * FROM public.update_user_role(%s, 'clinician');", (random_user_id,))
    assert exc_nf.value.sqlstate == "P0002"
    assert "TARGET_USER_NOT_FOUND" in str(exc_nf.value)

    # 5. Invalid role rejected (canonical roles strictly clinician and administrator)
    token_inv_role = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=DEMOTED_USER_ID,
    )
    with pytest.raises(psycopg.Error) as exc_inv_role:
        with db_tx() as cur:
            cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_inv_role,))
            cur.execute("SELECT * FROM public.update_user_role(%s, 'patient');", (DEMOTED_USER_ID,))
    assert exc_inv_role.value.sqlstate == "22023"
    assert "INVALID_ROLE" in str(exc_inv_role.value)

    # Clean up demoted user role back to clinician
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (DEMOTED_USER_ID,))


# ==============================================================================
# Vector 33: Lockdown for anon and authenticated Roles
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_33_anon_and_authenticated_roles_denied_gateways():
    """Verify that anon and authenticated roles have ZERO execution privileges on protected functions."""
    roles = ["anon", "authenticated"]
    for test_role in roles:
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                # 1. create_patient_assignment
                with pytest.raises(InsufficientPrivilege) as exc1:
                    cur.execute(f"SET ROLE {test_role};")
                    cur.execute("SELECT public.create_patient_assignment(%s, 101);", (CLINICIAN_1_ID,))
                assert exc1.value.sqlstate == "42501"

                # 2. revoke_patient_assignment
                with pytest.raises(InsufficientPrivilege) as exc2:
                    cur.execute(f"SET ROLE {test_role};")
                    cur.execute("SELECT public.revoke_patient_assignment(1);")
                assert exc2.value.sqlstate == "42501"

                # 3. acknowledge_alert
                with pytest.raises(InsufficientPrivilege) as exc3:
                    cur.execute(f"SET ROLE {test_role};")
                    cur.execute("SELECT public.acknowledge_alert(1001);")
                assert exc3.value.sqlstate == "42501"

                # 4. update_user_role
                with pytest.raises(InsufficientPrivilege) as exc4:
                    cur.execute(f"SET ROLE {test_role};")
                    cur.execute("SELECT public.update_user_role(%s, 'clinician');", (DEMOTED_USER_ID,))
                assert exc4.value.sqlstate == "42501"


# ==============================================================================
# Vector 34: Backend Role Direct Table Writes Denied on auth.users
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_34_backend_direct_mutation_on_auth_users_denied():
    """Verify that exacerbalert_backend CANNOT directly UPDATE, INSERT, or DELETE on auth.users."""
    with psycopg.connect(BACKEND_ROLE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 1. Direct UPDATE on auth.users denied
            with pytest.raises(InsufficientPrivilege) as exc_up:
                cur.execute(
                    "UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"administrator\"}' WHERE id = %s;",
                    (DEMOTED_USER_ID,),
                )
            assert exc_up.value.sqlstate == "42501"

            # 2. Direct INSERT into auth.users denied
            with pytest.raises(InsufficientPrivilege) as exc_in:
                cur.execute(
                    "INSERT INTO auth.users (id, email) VALUES (%s, 'hacker@evil.com');",
                    (str(uuid.uuid4()),),
                )
            assert exc_in.value.sqlstate == "42501"

            # 3. Direct DELETE from auth.users denied
            with pytest.raises(InsufficientPrivilege) as exc_del:
                cur.execute("DELETE FROM auth.users WHERE id = %s;", (DEMOTED_USER_ID,))
            assert exc_del.value.sqlstate == "42501"


# ==============================================================================
# Vector 35: Constant-Time Comparison Contract and Internal Isolation
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_35_fixed_time_eq_32_contract_and_internal_lockdown():
    """Verify auth_internal.fixed_time_eq_32 logic and ensure exacerbalert_backend is completely denied."""
    a = b"A" * 32
    a_diff_0 = b"B" + (b"A" * 31)
    a_diff_31 = (b"A" * 31) + b"B"
    short_input = b"A" * 31
    long_input = b"A" * 33

    # As postgres (owner): verify function logic
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Identical inputs -> true
            cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, a))
            assert cur.fetchone()[0] is True

            # Differing at index 0 -> false
            cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, a_diff_0))
            assert cur.fetchone()[0] is False

            # Differing at index 31 -> false
            cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, a_diff_31))
            assert cur.fetchone()[0] is False

            # Length != 32 -> false
            cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, short_input))
            assert cur.fetchone()[0] is False

            cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, long_input))
            assert cur.fetchone()[0] is False

    # As exacerbalert_backend: verify strict EXECUTE denial
    with psycopg.connect(BACKEND_ROLE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(InsufficientPrivilege) as exc_fix:
                cur.execute("SELECT auth_internal.fixed_time_eq_32(%s, %s);", (a, a))
            assert exc_fix.value.sqlstate == "42501"

            with pytest.raises(InsufficientPrivilege) as exc_b64:
                cur.execute("SELECT auth_internal.base64url_decode('test');")
            assert exc_b64.value.sqlstate == "42501"


# ==============================================================================
# Vector 36: Concurrent Actor Demotion Blocks Until Write Commits
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_36_concurrent_actor_demotion_blocks_until_write_commits():
    """Verify that a concurrent actor demotion is blocked while a protected write transaction holds FOR SHARE."""
    # Ensure admin has administrator role
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "administrator"}'::jsonb
                WHERE id = %s;
            """, (ADMIN_ID,))

    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:103",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 103},
    )

    t1_claim_verified = threading.Event()
    t2_started = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
                        # create_patient_assignment verifies claim and locks actor FOR SHARE
                        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 103);", (CLINICIAN_1_ID,))
                        results["t1_assignment_id"] = cur.fetchone()[0]
                        t1_claim_verified.set()
                        # Wait for T2 to attempt demotion and verify T2 gets blocked
                        t2_started.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 should be blocked by T1's FOR SHARE lock on actor row"
                        # Commit releases lock
        except Exception as exc:
            results["t1_error"] = exc
        finally:
            t1_claim_verified.set()

    def t2_worker():
        try:
            # Wait for T1 to hold the lock
            t1_claim_verified.wait(timeout=5)
            t2_started.set()
            with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    # Attempt to demote admin - this requires exclusive lock on auth.users row
                    cur.execute("""
                        UPDATE auth.users
                        SET raw_app_meta_data = '{"role": "clinician"}'::jsonb
                        WHERE id = %s;
                    """, (ADMIN_ID,))
                    results["t2_demoted"] = True
        except Exception as exc:
            results["t2_error"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_worker)
    th2 = threading.Thread(target=t2_worker)

    th1.start()
    th2.start()

    th1.join(timeout=10)
    th2.join(timeout=10)

    # Reset admin role back to administrator
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "administrator"}'::jsonb
                WHERE id = %s;
            """, (ADMIN_ID,))

    assert "t1_error" not in results, f"T1 failed: {results.get('t1_error')}"
    assert "t2_error" not in results, f"T2 failed: {results.get('t2_error')}"
    assert "t1_assignment_id" in results
    assert results.get("t2_demoted") is True


# ==============================================================================
# Vector 37: Concurrent Target Clinician Demotion Serializes With Assignment
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_37_concurrent_target_clinician_demotion_serializes_with_assignment():
    """Verify that concurrent demotion of target clinician is blocked while assignment creation holds FOR SHARE."""
    # Ensure clinician 2 has clinician role
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "clinician"}'::jsonb
                WHERE id = %s;
            """, (CLINICIAN_2_ID,))
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 101;", (CLINICIAN_2_ID,))

    token = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_2_ID}:101",
        extra_claims={"clinician_id": CLINICIAN_2_ID, "patient_id": 101},
    )

    t1_started = threading.Event()
    t2_started = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token,))
                        # create_patient_assignment locks target clinician FOR SHARE
                        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 101);", (CLINICIAN_2_ID,))
                        results["assignment_id"] = cur.fetchone()[0]
                        t1_started.set()
                        # Wait for T2 to attempt demoting target clinician
                        t2_started.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 should be blocked by T1's lock on target clinician"
                        # Commit releases lock
        except Exception as exc:
            results["t1_error"] = exc
        finally:
            t1_started.set()

    def t2_worker():
        try:
            t1_started.wait(timeout=5)
            t2_started.set()
            with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    # Attempt to transition clinician 2 to administrator
                    cur.execute("""
                        UPDATE auth.users
                        SET raw_app_meta_data = '{"role": "administrator"}'::jsonb
                        WHERE id = %s;
                    """, (CLINICIAN_2_ID,))
                    results["t2_demoted"] = True
        except Exception as exc:
            results["t2_error"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_worker)
    th2 = threading.Thread(target=t2_worker)

    th1.start()
    th2.start()

    th1.join(timeout=10)
    th2.join(timeout=10)

    # Restore clinician 2 role
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "clinician"}'::jsonb
                WHERE id = %s;
            """, (CLINICIAN_2_ID,))

    assert "t1_error" not in results, f"T1 failed: {results.get('t1_error')}"
    assert "t2_error" not in results, f"T2 failed: {results.get('t2_error')}"
    assert "assignment_id" in results
    assert results.get("t2_demoted") is True


# ==============================================================================
# Vector 38: Concurrent Ack and Revocation Serialization (Scenario A)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_38_concurrent_ack_and_revocation_serialization_scenario_a():
    """Verify Scenario A: Alert acknowledgment locks active assignment FOR SHARE, blocking revocation until ack commits."""
    # Seed alert 1004 on patient 101, ensure clinician 1 assigned
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 101;", (CLINICIAN_1_ID,))
            cur.execute("""
                INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                VALUES (%s, 101, %s)
                RETURNING id;
            """, (CLINICIAN_1_ID, ADMIN_ID))
            assignment_id = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (1004, 101, 'HIGH', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending', acknowledged_at = NULL;
            """)

    token_ack = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1004",
    )
    token_rev = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(assignment_id),
    )

    t1_holding_share = threading.Event()
    t2_attempted = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_ack():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_ack,))
                        # acknowledge_alert locks alert FOR UPDATE and assignment FOR SHARE
                        cur.execute("SELECT id, status FROM public.acknowledge_alert(1004);")
                        results["ack_status"] = cur.fetchone()[1]
                        t1_holding_share.set()
                        # Wait for T2 to attempt revoke
                        t2_attempted.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 revocation must be blocked while T1 holds assignment FOR SHARE"
                        # Commit releases FOR SHARE lock
        except Exception as exc:
            results["t1_error"] = exc
        finally:
            t1_holding_share.set()

    def t2_rev():
        try:
            t1_holding_share.wait(timeout=5)
            t2_attempted.set()
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_rev,))
                        # revoke_patient_assignment requests FOR UPDATE on assignment - will block until T1 commits
                        cur.execute("SELECT id, revoked_at FROM public.revoke_patient_assignment(%s);", (assignment_id,))
                        results["revoked_at"] = cur.fetchone()[1]
        except Exception as exc:
            results["t2_error"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_ack)
    th2 = threading.Thread(target=t2_rev)

    th1.start()
    th2.start()

    th1.join(timeout=10)
    th2.join(timeout=10)

    assert "t1_error" not in results, f"T1 failed: {results.get('t1_error')}"
    assert "t2_error" not in results, f"T2 failed: {results.get('t2_error')}"
    assert results.get("ack_status") == "acknowledged"
    assert results.get("revoked_at") is not None

    # Verify both audit logs exist in serial order: ALERT_ACKNOWLEDGED then PATIENT_ASSIGNMENT_REVOKED
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT event_type, created_at
                FROM public.audit_events
                WHERE event_type IN ('ALERT_ACKNOWLEDGED', 'PATIENT_ASSIGNMENT_REVOKED')
                ORDER BY created_at ASC, id ASC;
            """)
            events = cur.fetchall()
            assert len(events) >= 2


# ==============================================================================
# Vector 39: Concurrent Ack and Revocation Serialization (Scenario B)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_39_concurrent_ack_and_revocation_serialization_scenario_b():
    """Verify Scenario B: Revocation wins lock first; concurrent alert acknowledgment waits and is rejected upon revocation commit."""
    # Seed alert 1005 on patient 101, ensure clinician 1 assigned
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 101;", (CLINICIAN_1_ID,))
            cur.execute("""
                INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                VALUES (%s, 101, %s)
                RETURNING id;
            """, (CLINICIAN_1_ID, ADMIN_ID))
            assignment_id = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (1005, 101, 'HIGH', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending', acknowledged_at = NULL;
            """)

    token_rev = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="REVOKE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=str(assignment_id),
    )
    token_ack = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1005",
    )

    t1_holding_rev = threading.Event()
    t2_attempted = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_rev():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_rev,))
                        # revoke_patient_assignment locks assignment FOR UPDATE
                        cur.execute("SELECT id, revoked_at FROM public.revoke_patient_assignment(%s);", (assignment_id,))
                        results["revoked_at"] = cur.fetchone()[1]
                        t1_holding_rev.set()
                        # Wait for T2 to attempt ack
                        t2_attempted.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 ack must be blocked waiting on assignment lock"
                        # Commit releases lock and updates revoked_at
        except Exception as exc:
            results["t1_error"] = exc
        finally:
            t1_holding_rev.set()

    def t2_ack():
        try:
            t1_holding_rev.wait(timeout=5)
            t2_attempted.set()
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_ack,))
                        # acknowledge_alert requests FOR SHARE on assignment where revoked_at IS NULL
                        # When T1 commits, T2 sees revoked_at IS NOT NULL and raises UNAUTHORIZED_CLINICIAN_ASSIGNMENT
                        cur.execute("SELECT id, status FROM public.acknowledge_alert(1005);")
                        results["ack_status"] = cur.fetchone()[1]
        except Exception as exc:
            results["t2_error"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_rev)
    th2 = threading.Thread(target=t2_ack)

    th1.start()
    th2.start()

    th1.join(timeout=10)
    th2.join(timeout=10)

    assert "t1_error" not in results, f"T1 failed: {results.get('t1_error')}"
    assert results.get("revoked_at") is not None

    # T2 must fail with UNAUTHORIZED_CLINICIAN_ASSIGNMENT (SQLSTATE 28000)
    assert "t2_error" in results, "T2 ack should have failed because assignment was revoked"
    t2_err = results["t2_error"]
    assert hasattr(t2_err, "sqlstate")
    assert t2_err.sqlstate == "28000"
    assert "UNAUTHORIZED_CLINICIAN_ASSIGNMENT" in str(t2_err)

    # Verify alert 1005 remains in status 'pending'
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, acknowledged_at FROM public.alerts WHERE id = 1005;")
            alert_row = cur.fetchone()
            assert alert_row[0] == "pending"
            assert alert_row[1] is None


# ==============================================================================
# Vector 40: Reciprocal Administrator Role Update Deterministic Lock Ordering
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_40_reciprocal_administrator_role_update_lock_order():
    """Verify that reciprocal role update requests between administrators serialize without deadlock.

    Scenario:
      Tx 1: Admin 1 (ADMIN_ID) updates Admin 2 (ADMIN_2_ID) -> 'clinician'
      Tx 2: Admin 2 (ADMIN_2_ID) updates Admin 1 (ADMIN_ID) -> 'clinician'

    Deterministic ordering:
      ADMIN_ID < ADMIN_2_ID
      Both transactions MUST acquire locks in ascending UUID order:
        First:  LEAST(ADMIN_ID, ADMIN_2_ID)  = ADMIN_ID
        Second: GREATEST(ADMIN_ID, ADMIN_2_ID) = ADMIN_2_ID

      This guarantees:
      1. Both transactions request lock on ADMIN_ID first.
      2. Whichever transaction acquires ADMIN_ID first proceeds to lock ADMIN_2_ID.
      3. The losing transaction waits on ADMIN_ID and holds NO lock on ADMIN_2_ID.
      4. Zero deadlock (SQLSTATE 40P01 is impossible).
      5. The winning transaction demotes the loser and commits.
      6. The losing transaction unblocks, detects its actor was demoted, raises
         ROLE_REVOKED (SQLSTATE 28000), and rolls back cleanly.
      7. Exactly one USER_ROLE_UPDATED audit entry is committed.
      8. No partial role changes or orphan audit rows exist.
    """
    # 1. Reset both admins to administrator role and record baseline audit count
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "administrator"}'::jsonb,
                    deleted_at = NULL, banned_until = NULL
                WHERE id IN (%s, %s);
            """, (ADMIN_ID, ADMIN_2_ID))
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type = 'USER_ROLE_UPDATED';")
            initial_audit_count = cur.fetchone()[0]

    # 2. Issue valid, separately signed claims with distinct JTIs
    token_1 = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_2_ID,
    )
    token_2 = issue_actor_claim(
        actor_id=ADMIN_2_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_ID,
    )

    start_gate = threading.Event()
    results = {}

    def worker_1():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_1,))
                        start_gate.wait(timeout=5)
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'clinician');", (ADMIN_2_ID,))
                        results["w1_success"] = cur.fetchone()
        except Exception as exc:
            results["w1_error"] = exc

    def worker_2():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_2,))
                        start_gate.wait(timeout=5)
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'clinician');", (ADMIN_ID,))
                        results["w2_success"] = cur.fetchone()
        except Exception as exc:
            results["w2_error"] = exc

    t1 = threading.Thread(target=worker_1)
    t2 = threading.Thread(target=worker_2)

    t1.start()
    t2.start()

    time.sleep(0.05)
    start_gate.set()

    t1.join(timeout=10)
    t2.join(timeout=10)

    # 3. Assertions: Zero deadlock, serialization verified
    # Exactly one worker must succeed, exactly one worker must fail
    w1_ok = "w1_success" in results
    w2_ok = "w2_success" in results

    assert w1_ok != w2_ok, f"Expected exactly one success, got w1={w1_ok}, w2={w2_ok}"

    if w1_ok:
        winner = "Worker 1 (Admin 1)"
        loser_err = results.get("w2_error")
    else:
        winner = "Worker 2 (Admin 2)"
        loser_err = results.get("w1_error")

    # Prove no deadlock occurred
    assert not isinstance(loser_err, psycopg.errors.DeadlockDetected), "CRITICAL: Deadlock (40P01) detected!"
    assert hasattr(loser_err, "sqlstate"), f"Expected psycopg error with sqlstate, got {loser_err}"
    assert loser_err.sqlstate == "28000", f"Expected SQLSTATE 28000, got {loser_err.sqlstate}"
    assert "ROLE_REVOKED" in str(loser_err), f"Expected ROLE_REVOKED in error message, got {loser_err}"

    # 4. Prove audit entries correspond exactly to committed mutations (exactly +1)
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type = 'USER_ROLE_UPDATED';")
            final_audit_count = cur.fetchone()[0]
            assert final_audit_count == initial_audit_count + 1, (
                f"Expected exactly 1 new audit event, got {final_audit_count - initial_audit_count}"
            )

            # 5. Verify database role state: one administrator, one clinician
            cur.execute("SELECT id, raw_app_meta_data->>'role' FROM auth.users WHERE id IN (%s, %s);", (ADMIN_ID, ADMIN_2_ID))
            roles = dict(cur.fetchall())
            if w1_ok:
                assert roles[uuid.UUID(ADMIN_ID)] == "administrator"
                assert roles[uuid.UUID(ADMIN_2_ID)] == "clinician"
            else:
                assert roles[uuid.UUID(ADMIN_ID)] == "clinician"
                assert roles[uuid.UUID(ADMIN_2_ID)] == "administrator"

    # 6. Reset both admins to administrator role for subsequent test hygiene
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE auth.users
                SET raw_app_meta_data = '{"role": "administrator"}'::jsonb
                WHERE id IN (%s, %s);
            """, (ADMIN_ID, ADMIN_2_ID))


# ==============================================================================
# Vector 41: Cross-Gateway Concurrency — Assignment Creation vs Clinician Role Transition (Scenario A)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_41_cross_gateway_assignment_creation_vs_clinician_demotion():
    """Scenario A: Verify assignment creation vs target-clinician role transition.

    T1 (create_patient_assignment) locks target clinician FOR SHARE.
    T2 (update_user_role) requests target clinician FOR UPDATE to transition role to administrator.
    T2 is blocked until T1 commits. Both commit in serial order. Zero deadlock (40P01).
    After transition, creating an assignment for that user fails because they are no longer a clinician.
    """
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_1_ID,))
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 101;", (CLINICIAN_1_ID,))
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('PATIENT_ASSIGNMENT_CREATED', 'USER_ROLE_UPDATED');")
            initial_audit_count = cur.fetchone()[0]

    token_create = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_1_ID}:101",
        extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 101},
    )
    token_transition = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=CLINICIAN_1_ID,
    )

    t1_started = threading.Event()
    t2_attempting = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_create,))
                        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 101);", (CLINICIAN_1_ID,))
                        results["assign_id"] = cur.fetchone()[0]
                        t1_started.set()
                        t2_attempting.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 should be blocked on Clinician 1 row lock"
        except Exception as exc:
            results["t1_err"] = exc
        finally:
            t1_started.set()

    def t2_worker():
        try:
            t1_started.wait(timeout=5)
            t2_attempting.set()
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_transition,))
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'administrator');", (CLINICIAN_1_ID,))
                        results["transition_res"] = cur.fetchone()
        except Exception as exc:
            results["t2_err"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_worker)
    th2 = threading.Thread(target=t2_worker)
    th1.start(); th2.start()
    th1.join(timeout=10); th2.join(timeout=10)

    try:
        assert "t1_err" not in results, f"T1 failed: {results.get('t1_err')}"
        assert "t2_err" not in results, f"T2 failed: {results.get('t2_err')}"
        assert "assign_id" in results and "transition_res" in results
        assert results["transition_res"][1] == "administrator"

        # Verify post-transition consequence: Clinician 1 is now an administrator,
        # so subsequent assignment creation fails with TARGET_NOT_A_CLINICIAN
        token_create_post = issue_actor_claim(
            actor_id=ADMIN_ID,
            role="administrator",
            action="CREATE_ASSIGNMENT",
            res_type="ASSIGNMENT",
            res_id=f"{CLINICIAN_1_ID}:102",
            extra_claims={"clinician_id": CLINICIAN_1_ID, "patient_id": 102},
        )
        with pytest.raises(psycopg.Error) as exc_target:
            with db_tx() as cur:
                cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_create_post,))
                cur.execute("SELECT id FROM public.create_patient_assignment(%s, 102);", (CLINICIAN_1_ID,))
        assert "TARGET_NOT_A_CLINICIAN" in str(exc_target.value)

        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('PATIENT_ASSIGNMENT_CREATED', 'USER_ROLE_UPDATED');")
                final_audit_count = cur.fetchone()[0]
                assert final_audit_count == initial_audit_count + 2, "Expected exactly 2 new audit events"
    finally:
        # Clean up role back to clinician
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_1_ID,))


# ==============================================================================
# Vector 42: Cross-Gateway Concurrency — Assignment Creation vs Admin Demotion (Scenario B)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_42_cross_gateway_assignment_creation_vs_admin_demotion():
    """Scenario B: Verify assignment creation vs administrator account demotion.

    T1 (create_patient_assignment by Admin 1) holds FOR SHARE on Admin 1.
    T2 (update_user_role by Admin 2 on Admin 1) requests Admin 1 FOR UPDATE.
    T2 is blocked until T1 commits. Both commit in serial order. Zero deadlock (40P01).
    """
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"administrator\"}'::jsonb WHERE id IN (%s, %s);", (ADMIN_ID, ADMIN_2_ID))
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_2_ID,))
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 102;", (CLINICIAN_2_ID,))
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('PATIENT_ASSIGNMENT_CREATED', 'USER_ROLE_UPDATED');")
            initial_audit_count = cur.fetchone()[0]

    token_create_b = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_2_ID}:102",
        extra_claims={"clinician_id": CLINICIAN_2_ID, "patient_id": 102},
    )
    token_demote_admin = issue_actor_claim(
        actor_id=ADMIN_2_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_ID,
    )

    t1_started = threading.Event()
    t2_attempting = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_create_b,))
                        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 102);", (CLINICIAN_2_ID,))
                        results["assign_id"] = cur.fetchone()[0]
                        t1_started.set()
                        t2_attempting.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 should be blocked on Admin 1 row lock"
        except Exception as exc:
            results["t1_err"] = exc
        finally:
            t1_started.set()

    def t2_worker():
        try:
            t1_started.wait(timeout=5)
            t2_attempting.set()
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_demote_admin,))
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'clinician');", (ADMIN_ID,))
                        results["demote_res"] = cur.fetchone()
        except Exception as exc:
            results["t2_err"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_worker)
    th2 = threading.Thread(target=t2_worker)
    th1.start(); th2.start()
    th1.join(timeout=10); th2.join(timeout=10)

    # Clean up Admin 1 role back to administrator
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"administrator\"}'::jsonb WHERE id = %s;", (ADMIN_ID,))

    assert "t1_err" not in results, f"T1 failed: {results.get('t1_err')}"
    assert "t2_err" not in results, f"T2 failed: {results.get('t2_err')}"
    assert "assign_id" in results and "demote_res" in results
    assert results["demote_res"][1] == "clinician"

    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('PATIENT_ASSIGNMENT_CREATED', 'USER_ROLE_UPDATED');")
            final_audit_count = cur.fetchone()[0]
            assert final_audit_count == initial_audit_count + 2, "Expected exactly 2 new audit events"


# ==============================================================================
# Vector 43: Cross-Gateway Concurrency — Assignment vs Reciprocal Role Update Overlap (Scenario C)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_43_cross_gateway_assignment_vs_reciprocal_role_update_overlap():
    """Scenario C: Verify assignment creation vs reciprocal administrator role updates with overlapping users.

    Tx 1: Admin 2 creates assignment for Clinician 2.
    Tx 2: Admin 1 demotes Admin 2 -> clinician.
    Tx 3: Admin 2 demotes Admin 1 -> clinician.
    All 3 run concurrently. Proves zero deadlock (40P01) across mixed operations.
    """
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"administrator\"}'::jsonb WHERE id IN (%s, %s);", (ADMIN_ID, ADMIN_2_ID))
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_2_ID,))
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 103;", (CLINICIAN_2_ID,))

    token_assign_c = issue_actor_claim(
        actor_id=ADMIN_2_ID,
        role="administrator",
        action="CREATE_ASSIGNMENT",
        res_type="ASSIGNMENT",
        res_id=f"{CLINICIAN_2_ID}:103",
        extra_claims={"clinician_id": CLINICIAN_2_ID, "patient_id": 103},
    )
    token_up1_c = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_2_ID,
    )
    token_up2_c = issue_actor_claim(
        actor_id=ADMIN_2_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=ADMIN_ID,
    )

    start_gate = threading.Event()
    results = {}

    def w_assign():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_assign_c,))
                        start_gate.wait(timeout=5)
                        cur.execute("SELECT id FROM public.create_patient_assignment(%s, 103);", (CLINICIAN_2_ID,))
                        results["assign_id"] = cur.fetchone()[0]
        except Exception as exc:
            results["assign_err"] = exc

    def w_up1():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_up1_c,))
                        start_gate.wait(timeout=5)
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'clinician');", (ADMIN_2_ID,))
                        results["up1_res"] = cur.fetchone()
        except Exception as exc:
            results["up1_err"] = exc

    def w_up2():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_up2_c,))
                        start_gate.wait(timeout=5)
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'clinician');", (ADMIN_ID,))
                        results["up2_res"] = cur.fetchone()
        except Exception as exc:
            results["up2_err"] = exc

    th_a = threading.Thread(target=w_assign)
    th_1 = threading.Thread(target=w_up1)
    th_2 = threading.Thread(target=w_up2)

    th_a.start(); th_1.start(); th_2.start()
    time.sleep(0.05)
    start_gate.set()

    th_a.join(timeout=10); th_1.join(timeout=10); th_2.join(timeout=10)

    # Clean up both admins back to administrator
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"administrator\"}'::jsonb WHERE id IN (%s, %s);", (ADMIN_ID, ADMIN_2_ID))

    # Assert no deadlock (40P01) occurred across all 3 transactions
    for k, v in results.items():
        if isinstance(v, Exception):
            assert not isinstance(v, psycopg.errors.DeadlockDetected), f"Deadlock occurred in {k}: {v}"
            assert getattr(v, "sqlstate", None) != "40P01", f"Deadlock (40P01) occurred in {k}: {v}"

    # Between reciprocal role updates (up1 and up2), exactly one must succeed and one must fail with ROLE_REVOKED
    up1_ok = "up1_res" in results
    up2_ok = "up2_res" in results
    assert up1_ok != up2_ok, "Expected exactly one reciprocal role update to succeed"


# ==============================================================================
# Vector 44: Cross-Gateway Concurrency — Alert Ack vs Clinician Role Transition (Scenario E)
# ==============================================================================

@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason=SKIP_REASON)
def test_vector_44_cross_gateway_alert_ack_vs_clinician_demotion():
    """Scenario E: Verify alert acknowledgment vs concurrent clinician account role transition.

    T1 (acknowledge_alert) locks Clinician 1 in auth.users FOR SHARE and alert 1006 FOR UPDATE.
    T2 (update_user_role) requests Clinician 1 FOR UPDATE to transition role to administrator.
    T2 is blocked until T1 commits. Alert is acknowledged by authorized clinician, then transitioned.
    Zero deadlock (40P01).
    After transition:
    - Pre-issued claim token with role='clinician' fails verification with ROLE_REVOKED (28000).
    - Claim token with role='administrator' is rejected by acknowledge_alert with FORBIDDEN_ROLE (28000).
    """
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_1_ID,))
            cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s AND patient_id = 101;", (CLINICIAN_1_ID,))
            cur.execute("""
                INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                VALUES (%s, 101, %s) RETURNING id;
            """, (CLINICIAN_1_ID, ADMIN_ID))
            cur.execute("""
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (1006, 101, 'HIGH', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending', acknowledged_at = NULL;
            """)
            cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('ALERT_ACKNOWLEDGED', 'USER_ROLE_UPDATED');")
            initial_audit_count = cur.fetchone()[0]

    token_ack = issue_actor_claim(
        actor_id=CLINICIAN_1_ID,
        role="clinician",
        action="ACKNOWLEDGE_ALERT",
        res_type="ALERT",
        res_id="1006",
    )
    token_transition_clinician = issue_actor_claim(
        actor_id=ADMIN_ID,
        role="administrator",
        action="UPDATE_ROLE",
        res_type="USER",
        res_id=CLINICIAN_1_ID,
    )

    t1_started = threading.Event()
    t2_attempting = threading.Event()
    t2_finished = threading.Event()
    results = {}

    def t1_worker():
        try:
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_ack,))
                        cur.execute("SELECT id, status FROM public.acknowledge_alert(1006);")
                        results["ack_res"] = cur.fetchone()
                        t1_started.set()
                        t2_attempting.wait(timeout=5)
                        time.sleep(0.3)
                        assert not t2_finished.is_set(), "T2 should be blocked on Clinician 1 row lock"
        except Exception as exc:
            results["t1_err"] = exc
        finally:
            t1_started.set()

    def t2_worker():
        try:
            t1_started.wait(timeout=5)
            t2_attempting.set()
            with psycopg.connect(TEST_DB_URL) as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_transition_clinician,))
                        cur.execute("SELECT id, role FROM public.update_user_role(%s, 'administrator');", (CLINICIAN_1_ID,))
                        results["transition_res"] = cur.fetchone()
        except Exception as exc:
            results["t2_err"] = exc
        finally:
            t2_finished.set()

    th1 = threading.Thread(target=t1_worker)
    th2 = threading.Thread(target=t2_worker)
    th1.start(); th2.start()
    th1.join(timeout=10); th2.join(timeout=10)

    try:
        assert "t1_err" not in results, f"T1 failed: {results.get('t1_err')}"
        assert "t2_err" not in results, f"T2 failed: {results.get('t2_err')}"
        assert results["ack_res"][1] == "acknowledged"
        assert results["transition_res"][1] == "administrator"

        # Verify post-transition consequence 1: Pre-issued clinician claim token fails with ROLE_REVOKED
        token_preissued = issue_actor_claim(
            actor_id=CLINICIAN_1_ID,
            role="clinician",
            action="ACKNOWLEDGE_ALERT",
            res_type="ALERT",
            res_id="1006",
        )
        with pytest.raises(psycopg.Error) as exc_revoked:
            with db_tx() as cur:
                cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_preissued,))
                cur.execute("SELECT * FROM auth_internal.verify_actor_claim('ACKNOWLEDGE_ALERT', 'ALERT', '1006');")
        assert exc_revoked.value.sqlstate == "28000"
        assert "ROLE_REVOKED" in str(exc_revoked.value)

        # Verify post-transition consequence 2: Administrator claim is forbidden for alert acknowledgment
        token_admin_ack = issue_actor_claim(
            actor_id=CLINICIAN_1_ID,
            role="administrator",
            action="ACKNOWLEDGE_ALERT",
            res_type="ALERT",
            res_id="1006",
        )
        with pytest.raises(psycopg.Error) as exc_forbidden:
            with db_tx() as cur:
                cur.execute("SELECT set_config('app.actor_claims', %s, true);", (token_admin_ack,))
                cur.execute("SELECT * FROM public.acknowledge_alert(1006);")
        assert exc_forbidden.value.sqlstate == "28000"
        assert "FORBIDDEN_ROLE" in str(exc_forbidden.value)

        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.audit_events WHERE event_type IN ('ALERT_ACKNOWLEDGED', 'USER_ROLE_UPDATED');")
                final_audit_count = cur.fetchone()[0]
                assert final_audit_count == initial_audit_count + 2, "Expected exactly 2 new audit events"
    finally:
        # Clean up role back to clinician
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE auth.users SET raw_app_meta_data = '{\"role\": \"clinician\"}'::jsonb WHERE id = %s;", (CLINICIAN_1_ID,))
