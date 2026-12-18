"""PostgreSQL 16 integration tests proving FastAPI runtime uses restricted exacerbalert_backend role."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from urllib.parse import urlsplit
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

try:
    import psycopg
except ImportError:
    psycopg = None

from backend.app import database as db_module
from backend.app.config import settings
from backend.app.main import app
from backend.tests.conftest import make_jwt


TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")
TEST_BACKEND_URL = os.environ.get("TEST_BACKEND_ROLE_URL")
ALLOW_LOCAL_PG = os.environ.get("ALLOW_LOCAL_PG_TESTS") == "1"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "database" / "migrations"
PHASE_4C_DIR = MIGRATIONS_DIR / "phase_4c"
PHASE_3B_SECURITY_DEFINER_MIGRATION = (
    MIGRATIONS_DIR / "phase_3b" / "20261125_003_create_security_definer_functions.sql"
)
LEGACY_REVOKE_MIGRATION = PHASE_4C_DIR / "20261201_001_drop_legacy_revoke_patient_assignment_overload.sql"

# Phase 4C migrations, applied in filename (timestamp) order after Phase 3B and Phase 3C.
PHASE_4C_MIGRATIONS = sorted(PHASE_4C_DIR.glob("*.sql"))

LEGACY_REVOKE_SIGNATURE = "public.revoke_patient_assignment(bigint, uuid, character varying, character varying)"
PROTECTED_REVOKE_SIGNATURE = "public.revoke_patient_assignment(bigint, character varying, character varying)"


def _is_local_pg(url: str | None) -> bool:
    if not url or not psycopg:
        return False
    parsed = urlsplit(url)
    return parsed.hostname in {"localhost", "127.0.0.1", "::1", "[::1]"}


PG_READY = bool(
    ALLOW_LOCAL_PG
    and _is_local_pg(TEST_DB_URL)
    and _is_local_pg(TEST_BACKEND_URL)
)


def _apply_migration_file(path: Path) -> None:
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module", autouse=True)
def _apply_phase_4c_migrations():
    if not PG_READY:
        return
    for migration in PHASE_4C_MIGRATIONS:
        _apply_migration_file(migration)


@pytest.fixture(autouse=True)
def _restore_engine():
    db_module.reset_engine()
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()
    db_module.reset_engine()


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_runtime_engine_fails_closed_when_connected_as_privileged_postgres(monkeypatch):
    """Startup and get_engine() fail closed when PostgreSQL connection is privileged 'postgres'."""
    monkeypatch.setattr(settings, "DATABASE_URL", TEST_DB_URL)
    for env_name in ("development", "production"):
        db_module.reset_engine()
        monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
        with pytest.raises(db_module.RuntimeDatabaseIdentityError) as exc:
            db_module.get_engine()
        assert "exacerbalert_backend" in str(exc.value)


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_runtime_engine_verifies_exacerbalert_backend_identity_and_executes_api_flow(monkeypatch):
    """FastAPI runtime initializes with exacerbalert_backend, denies direct writes/auth.users SELECT, and permits gateway RPCs."""
    clinician_id = str(uuid.uuid4())
    admin_id = str(uuid.uuid4())
    patient_id = 91001
    alert_id = 91001

    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO auth.users (id, email, raw_app_meta_data)
                VALUES
                    (%s, %s, '{"role": "clinician", "patient_ids": ["99999"]}'::jsonb),
                    (%s, %s, '{"role": "administrator"}'::jsonb)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    clinician_id,
                    f"rt-clin-{clinician_id[:8]}@test.org",
                    admin_id,
                    f"rt-admin-{admin_id[:8]}@test.org",
                ),
            )
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'patients'
                  AND column_name IN ('participant_id', 'patient_code')
                LIMIT 1
                """
            )
            col_row = cur.fetchone()
            code_col = col_row[0] if col_row else "patient_code"
            cur.execute(
                f"""
                INSERT INTO public.patients (id, {code_col}) OVERRIDING SYSTEM VALUE
                VALUES (%s, %s)
                ON CONFLICT (id) DO NOTHING
                """,
                (patient_id, f"RT-{patient_id}"),
            )
            cur.execute(
                """
                INSERT INTO public.alerts (id, patient_id, alert_level, status, created_at) OVERRIDING SYSTEM VALUE
                VALUES (%s, %s, 'HIGH', 'pending', now())
                ON CONFLICT (id) DO UPDATE SET status = 'pending', acknowledged_at = NULL
                """,
                (alert_id, patient_id),
            )

    try:
        # 1 & 2. Initialize FastAPI SQLAlchemy engine with restricted exacerbalert_backend URL
        monkeypatch.setattr(settings, "DATABASE_URL", TEST_BACKEND_URL)
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        engine = db_module.get_engine()
        assert engine is not None

        identity = db_module.verify_runtime_database_identity(engine)
        assert identity["verified"] is True
        assert identity["role"] == "exacerbalert_backend"
        assert identity["rolsuper"] is False
        assert identity["rolbypassrls"] is False

        # Direct SELECT from auth.users and direct writes on protected clinical tables are denied
        with engine.connect() as conn:
            current_role = conn.execute(text("SELECT current_user")).scalar()
            assert current_role == "exacerbalert_backend"

            with pytest.raises(ProgrammingError):
                conn.execute(text("SELECT id, email FROM auth.users LIMIT 1"))
            conn.rollback()

            with pytest.raises(ProgrammingError):
                conn.execute(
                    text("INSERT INTO public.patients (id, participant_id, country) VALUES (91999, 'ILLEGAL', 'US')")
                )
            conn.rollback()

            with pytest.raises(ProgrammingError):
                conn.execute(
                    text(
                        "INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by) "
                        "VALUES (CAST(:cid AS uuid), :pid, CAST(:aid AS uuid))"
                    ),
                    {"cid": clinician_id, "pid": patient_id, "aid": admin_id},
                )
            conn.rollback()

        admin_jwt = make_jwt(sub=admin_id, email=f"rt-admin-{admin_id[:8]}@test.org", role="administrator")
        clin_jwt = make_jwt(sub=clinician_id, email=f"rt-clin-{clinician_id[:8]}@test.org", role="clinician")
        admin_headers = {"Authorization": f"Bearer {admin_jwt}"}
        clin_headers = {"Authorization": f"Bearer {clin_jwt}"}

        with TestClient(app) as client:
            # Admin creates assignment via gateway function + actor claim
            r_assign = client.post(
                "/api/v1/admin/assignments",
                headers=admin_headers,
                json={"clinician_id": clinician_id, "patient_id": patient_id},
            )
            assert r_assign.status_code == 201
            assignment_id = r_assign.json()["id"]

            # Admin lists directory via protected gateway: ignores stale app_metadata.patient_ids ("99999"),
            # includes active assignment (patient_id), and excludes sensitive auth columns.
            r_users = client.get("/api/v1/admin/users", headers=admin_headers)
            assert r_users.status_code == 200
            users_by_id = {u["id"]: u for u in r_users.json()}
            assert clinician_id in users_by_id
            assert admin_id in users_by_id
            assert users_by_id[clinician_id]["patient_ids"] == [str(patient_id)]
            assert "99999" not in users_by_id[clinician_id]["patient_ids"]
            assert set(users_by_id[clinician_id].keys()) <= {"id", "email", "role", "patient_ids", "created_at"}

            # Clinician access to /admin/users returns 403
            r_clin_dir = client.get("/api/v1/admin/users", headers=clin_headers)
            assert r_clin_dir.status_code == 403

            # Admin lists assignments
            r_list_assign = client.get("/api/v1/admin/assignments?active_only=true", headers=admin_headers)
            assert r_list_assign.status_code == 200
            assert any(a["id"] == assignment_id for a in r_list_assign.json())

            # Clinician reads /auth/me and clinical alert row through the application session
            r_me = client.get("/api/v1/auth/me", headers=clin_headers)
            assert r_me.status_code == 200
            assert str(patient_id) in r_me.json()["patient_ids"]

            with next(db_module.get_db()) as app_db:
                row = app_db.execute(
                    text("SELECT id, alert_level, status FROM public.alerts WHERE patient_id = :pid"),
                    {"pid": patient_id},
                ).fetchone()
                assert row is not None and row.id == alert_id

            # Clinician acknowledges alert via gateway function + actor claim
            r_ack = client.patch(f"/api/v1/alerts/{alert_id}/acknowledge", headers=clin_headers)
            assert r_ack.status_code == 200
            assert r_ack.json()["status"] == "acknowledged"

            # Admin revokes assignment via gateway function + actor claim
            r_revoke = client.post(f"/api/v1/admin/assignments/{assignment_id}/revoke", headers=admin_headers)
            assert r_revoke.status_code == 200
            assert r_revoke.json()["revoked_at"] is not None

            # Revoked assignment no longer appears as active in /admin/users
            r_users_after_revoke = client.get("/api/v1/admin/users", headers=admin_headers)
            assert r_users_after_revoke.status_code == 200
            after_map = {u["id"]: u for u in r_users_after_revoke.json()}
            assert after_map[clinician_id]["patient_ids"] == []

            # Admin updates role via gateway function + actor claim
            r_role = client.post(
                f"/api/v1/admin/users/{clinician_id}/role",
                headers=admin_headers,
                json={"role": "clinician"},
            )
            assert r_role.status_code == 200
    finally:
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM public.clinician_patient_assignments WHERE clinician_id = %s", (clinician_id,))
                cur.execute("DELETE FROM public.alerts WHERE id = %s", (alert_id,))
                cur.execute("DELETE FROM public.patients WHERE id = %s", (patient_id,))


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_admin_user_directory_rejects_banned_deleted_and_demoted_admins(monkeypatch):
    """Banned, deleted, and demoted administrators are rejected on GET /api/v1/admin/users."""
    banned_admin_id = str(uuid.uuid4())
    deleted_admin_id = str(uuid.uuid4())
    demoted_admin_id = str(uuid.uuid4())
    future_ban = datetime.now(timezone.utc) + timedelta(days=2)
    now_ts = datetime.now(timezone.utc)

    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO auth.users (id, email, raw_app_meta_data, banned_until, deleted_at)
                VALUES
                    (%s, %s, '{"role": "administrator"}'::jsonb, %s, NULL),
                    (%s, %s, '{"role": "administrator"}'::jsonb, NULL, %s),
                    (%s, %s, '{"role": "clinician"}'::jsonb, NULL, NULL)
                ON CONFLICT (id) DO NOTHING
                """,
                (
                    banned_admin_id,
                    f"rt-banned-{banned_admin_id[:8]}@test.org",
                    future_ban,
                    deleted_admin_id,
                    f"rt-deleted-{deleted_admin_id[:8]}@test.org",
                    now_ts,
                    demoted_admin_id,
                    f"rt-demoted-{demoted_admin_id[:8]}@test.org",
                ),
            )

    monkeypatch.setattr(settings, "DATABASE_URL", TEST_BACKEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    engine = db_module.get_engine()
    assert engine is not None

    with TestClient(app) as client:
        banned_jwt = make_jwt(sub=banned_admin_id, email="banned@test.org", role="administrator")
        r_banned = client.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {banned_jwt}"})
        assert r_banned.status_code == 403
        assert r_banned.json()["error"]["code"] == "ACCOUNT_BANNED"

        deleted_jwt = make_jwt(sub=deleted_admin_id, email="deleted@test.org", role="administrator")
        r_deleted = client.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {deleted_jwt}"})
        assert r_deleted.status_code == 401
        assert r_deleted.json()["error"]["code"] == "ACCOUNT_DELETED"

        demoted_jwt = make_jwt(sub=demoted_admin_id, email="demoted@test.org", role="administrator")
        r_demoted = client.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {demoted_jwt}"})
        assert r_demoted.status_code == 403
        assert r_demoted.json()["error"]["code"] == "ROLE_DEMOTED"


# ==============================================================================
# SEC-02: Legacy claimless revoke_patient_assignment overload removed (Phase 4C)
# ==============================================================================


def _superuser_rows(sql: str, params: tuple = ()) -> list:
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _revoke_overloads() -> list:
    return [
        row[0]
        for row in _superuser_rows(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_catalog.pg_proc p
            WHERE p.proname = 'revoke_patient_assignment'
              AND p.pronamespace = 'public'::regnamespace
            ORDER BY 1
            """
        )
    ]


def test_phase_4c_migrations_applied_in_timestamp_order() -> None:
    names = [m.name for m in PHASE_4C_MIGRATIONS]
    assert names == sorted(names)
    assert names.index("20261129_000_create_admin_user_directory_gateway.sql") < names.index(
        LEGACY_REVOKE_MIGRATION.name
    )


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_legacy_revoke_overload_no_longer_exists() -> None:
    (row,) = _superuser_rows(
        "SELECT pg_catalog.to_regprocedure(%s) IS NULL, pg_catalog.to_regprocedure(%s) IS NOT NULL",
        (LEGACY_REVOKE_SIGNATURE, PROTECTED_REVOKE_SIGNATURE),
    )
    assert row == (True, True)


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_revoke_patient_assignment_overload_allowlist() -> None:
    """Exactly one overload exists: the protected, SECURITY DEFINER, postgres-owned 3-argument gateway."""
    assert _revoke_overloads() == [
        "revoke_patient_assignment(bigint,character varying,character varying)"
    ]
    (row,) = _superuser_rows(
        """
        SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig
        FROM pg_catalog.pg_proc p
        WHERE p.oid = pg_catalog.to_regprocedure(%s)
        """,
        (PROTECTED_REVOKE_SIGNATURE,),
    )
    is_security_definer, owner, proconfig = row
    assert is_security_definer is True
    assert owner == "postgres"
    assert "search_path=pg_catalog, pg_temp" in (proconfig or [])


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_protected_revoke_overload_privileges() -> None:
    """exacerbalert_backend may execute the protected overload; PUBLIC, anon and authenticated may not."""
    (backend_exec,) = _superuser_rows(
        "SELECT pg_catalog.has_function_privilege('exacerbalert_backend', pg_catalog.to_regprocedure(%s), 'EXECUTE')",
        (PROTECTED_REVOKE_SIGNATURE,),
    )[0]
    assert backend_exec is True

    public_grants = _superuser_rows(
        """
        SELECT a.privilege_type
        FROM pg_catalog.pg_proc p, LATERAL pg_catalog.aclexplode(p.proacl) a
        WHERE p.oid = pg_catalog.to_regprocedure(%s)
          AND a.grantee = 0
        """,
        (PROTECTED_REVOKE_SIGNATURE,),
    )
    assert public_grants == []

    for browser_role in ("anon", "authenticated"):
        rows = _superuser_rows(
            """
            SELECT pg_catalog.has_function_privilege(r.rolname, pg_catalog.to_regprocedure(%s), 'EXECUTE')
            FROM pg_catalog.pg_roles r
            WHERE r.rolname = %s
            """,
            (PROTECTED_REVOKE_SIGNATURE, browser_role),
        )
        if rows:  # role exists (always on Supabase; created by the Phase 3B test fixture)
            assert rows[0][0] is False


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
@pytest.mark.parametrize(
    ("sql", "params"),
    [
        (
            "SELECT * FROM public.revoke_patient_assignment(%s::bigint, %s::uuid, %s::varchar, %s::varchar)",
            (1, "00000000-0000-0000-0000-000000000000", "127.0.0.1", "pytest-agent"),
        ),
        (
            "SELECT * FROM public.revoke_patient_assignment(%s, %s, %s, %s)",
            (1, "00000000-0000-0000-0000-000000000000", "127.0.0.1", "pytest-agent"),
        ),
        (
            "SELECT * FROM public.revoke_patient_assignment(%s::bigint, %s::uuid)",
            (1, "00000000-0000-0000-0000-000000000000"),
        ),
    ],
    ids=["explicit-legacy-signature", "untyped-four-arguments", "explicit-uuid-two-arguments"],
)
def test_backend_role_cannot_call_legacy_overload(sql: str, params: tuple) -> None:
    """Regression (SEC-02): the claimless legacy signature is no longer callable by exacerbalert_backend."""
    with psycopg.connect(TEST_BACKEND_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.UndefinedFunction) as exc:
                cur.execute(sql, params)
    assert exc.value.sqlstate == "42883"


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_legacy_two_argument_call_pattern_cannot_revoke_without_claim() -> None:
    """The legacy (assignment_id, revoking_admin_uuid) call now reaches only the protected gateway,
    which rejects it for lacking an actor claim, and the assignment stays active."""
    clinician_id = str(uuid.uuid4())
    admin_id = str(uuid.uuid4())
    patient_id = 91002

    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO auth.users (id, email, raw_app_meta_data)
                VALUES (%s, %s, '{"role": "clinician"}'::jsonb), (%s, %s, '{"role": "administrator"}'::jsonb)
                ON CONFLICT (id) DO NOTHING
                """,
                (clinician_id, f"sec02-clin-{clinician_id[:8]}@test.org", admin_id, f"sec02-admin-{admin_id[:8]}@test.org"),
            )
            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'patients'
                  AND column_name IN ('participant_id', 'patient_code')
                LIMIT 1
                """
            )
            code_col = (cur.fetchone() or ("patient_code",))[0]
            cur.execute(
                f"INSERT INTO public.patients (id, {code_col}) OVERRIDING SYSTEM VALUE VALUES (%s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (patient_id, f"SEC02-{patient_id}"),
            )
            cur.execute(
                """
                INSERT INTO public.clinician_patient_assignments (clinician_id, patient_id, assigned_by)
                VALUES (%s, %s, %s) RETURNING id
                """,
                (clinician_id, patient_id, admin_id),
            )
            assignment_id = cur.fetchone()[0]

    with psycopg.connect(TEST_BACKEND_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification) as exc:
                cur.execute("SELECT * FROM public.revoke_patient_assignment(%s, %s);", (assignment_id, admin_id))
    assert exc.value.sqlstate == "28000"
    assert "NO_ACTOR_CLAIM" in str(exc.value)

    (revoked_at, revoked_by) = _superuser_rows(
        "SELECT revoked_at, revoked_by FROM public.clinician_patient_assignments WHERE id = %s",
        (assignment_id,),
    )[0]
    assert revoked_at is None and revoked_by is None


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_legacy_revoke_migration_is_idempotent() -> None:
    _apply_migration_file(LEGACY_REVOKE_MIGRATION)
    _apply_migration_file(LEGACY_REVOKE_MIGRATION)
    assert _revoke_overloads() == [
        "revoke_patient_assignment(bigint,character varying,character varying)"
    ]


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_migration_removes_legacy_overload_recreated_by_phase_3b() -> None:
    """Reproduce the vulnerable pre-S3 state from the real Phase 3B migration, then prove the fix removes it."""
    try:
        _apply_migration_file(PHASE_3B_SECURITY_DEFINER_MIGRATION)
        (legacy_exists, legacy_backend_exec) = _superuser_rows(
            """
            SELECT pg_catalog.to_regprocedure(%s) IS NOT NULL,
                   pg_catalog.has_function_privilege('exacerbalert_backend', %s, 'EXECUTE')
            """,
            (LEGACY_REVOKE_SIGNATURE, LEGACY_REVOKE_SIGNATURE),
        )[0]
        assert legacy_exists is True and legacy_backend_exec is True  # vulnerable state reproduced
    finally:
        _apply_migration_file(LEGACY_REVOKE_MIGRATION)

    assert _revoke_overloads() == [
        "revoke_patient_assignment(bigint,character varying,character varying)"
    ]
    (protected_exec,) = _superuser_rows(
        "SELECT pg_catalog.has_function_privilege('exacerbalert_backend', pg_catalog.to_regprocedure(%s), 'EXECUTE')",
        (PROTECTED_REVOKE_SIGNATURE,),
    )[0]
    assert protected_exec is True


# ==============================================================================
# S4 / S5: Real gateway errors are mapped by SQLSTATE/prefix and never leak SQL, parameters or input
# ==============================================================================

S45_UA_MARKER = "S45-UA-MARKER"
S45_MALICIOUS_USER_AGENT = (
    "Mozilla/5.0 FORBIDDEN_ROLE ASSIGNMENT_NOT_FOUND: 28000 23505 P0002 DUPLICATE_ACTIVE_ASSIGNMENT "
    f"'); DROP TABLE public.alerts;-- {S45_UA_MARKER}"
)
S45_LEAK_MARKERS = ("[SQL:", "[parameters:", "SQL parameters hidden", S45_UA_MARKER, "DROP TABLE", "SELECT ")


def _assert_no_s45_leaks(text_value: str) -> None:
    for marker in S45_LEAK_MARKERS:
        assert marker not in text_value, f"leaked {marker!r}: {text_value[:300]}"


@pytest.fixture
def s45_gateway_env(monkeypatch):
    """Seed an administrator, a clinician and a patient; run FastAPI as exacerbalert_backend."""
    if not PG_READY:
        pytest.skip("Disposable local PostgreSQL 16 not configured")
    admin_id, clinician_id, patient_id = str(uuid.uuid4()), str(uuid.uuid4()), 91003
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO auth.users (id, email, raw_app_meta_data)
                VALUES (%s, %s, '{"role": "administrator"}'::jsonb), (%s, %s, '{"role": "clinician"}'::jsonb)
                ON CONFLICT (id) DO NOTHING
                """,
                (admin_id, f"s45-admin-{admin_id[:8]}@test.org", clinician_id, f"s45-clin-{clinician_id[:8]}@test.org"),
            )
            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'patients'
                  AND column_name IN ('participant_id', 'patient_code')
                LIMIT 1
                """
            )
            code_col = (cur.fetchone() or ("patient_code",))[0]
            cur.execute(
                f"INSERT INTO public.patients (id, {code_col}) OVERRIDING SYSTEM VALUE VALUES (%s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (patient_id, f"S45-{patient_id}"),
            )
    monkeypatch.setattr(settings, "DATABASE_URL", TEST_BACKEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert db_module.get_engine() is not None

    def headers(user_id: str, role: str) -> dict:
        return {
            "Authorization": f"Bearer {make_jwt(sub=user_id, role=role)}",
            "User-Agent": S45_MALICIOUS_USER_AGENT,
        }

    return {"admin_id": admin_id, "clinician_id": clinician_id, "patient_id": patient_id, "headers": headers}


def test_real_server_error_diagnostics_are_extracted_safely(monkeypatch) -> None:
    """Prefix and SQLSTATE come from real PostgreSQL diagnostics; the engine hides bound parameters."""
    if not PG_READY:
        pytest.skip("Disposable local PostgreSQL 16 not configured")
    from sqlalchemy.exc import DBAPIError

    from backend.app.core.db_errors import describe_db_error, map_database_error

    monkeypatch.setattr(settings, "DATABASE_URL", TEST_BACKEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    engine = db_module.get_engine()
    with engine.connect() as conn:
        with pytest.raises(DBAPIError) as exc_info:
            conn.execute(
                text("SELECT * FROM public.acknowledge_alert(:alert_id, :ip, :ua)"),
                {"alert_id": 1, "ip": "10.9.8.7", "ua": S45_MALICIOUS_USER_AGENT},
            )

    exc = exc_info.value
    assert S45_UA_MARKER not in str(exc) and "10.9.8.7" not in str(exc)  # hide_parameters=True
    info = describe_db_error(exc)
    assert (info.sqlstate, info.prefix) == ("28000", "NO_ACTOR_CLAIM")
    assert exc.orig.diag.message_primary.startswith("NO_ACTOR_CLAIM:")
    assert map_database_error(exc).code == "ACTOR_CLAIM_REJECTED"


def test_real_gateway_errors_are_mapped_safely_over_http(s45_gateway_env, caplog) -> None:
    env = s45_gateway_env
    admin_h = env["headers"](env["admin_id"], "administrator")
    clin_h = env["headers"](env["clinician_id"], "clinician")
    responses = []

    with caplog.at_level("DEBUG"):
        with TestClient(app) as client:
            missing_patient = client.post(
                "/api/v1/admin/assignments", headers=admin_h,
                json={"clinician_id": env["clinician_id"], "patient_id": 999999901},
            )
            created = client.post(
                "/api/v1/admin/assignments", headers=admin_h,
                json={"clinician_id": env["clinician_id"], "patient_id": env["patient_id"]},
            )
            assert created.status_code == 201, created.text
            assignment_id = created.json()["id"]
            duplicate = client.post(
                "/api/v1/admin/assignments", headers=admin_h,
                json={"clinician_id": env["clinician_id"], "patient_id": env["patient_id"]},
            )
            not_a_clinician = client.post(
                "/api/v1/admin/assignments", headers=admin_h,
                json={"clinician_id": env["admin_id"], "patient_id": env["patient_id"]},
            )
            revoked = client.post(f"/api/v1/admin/assignments/{assignment_id}/revoke", headers=admin_h)
            assert revoked.status_code == 200, revoked.text
            already_revoked = client.post(f"/api/v1/admin/assignments/{assignment_id}/revoke", headers=admin_h)
            missing_assignment = client.post("/api/v1/admin/assignments/999999902/revoke", headers=admin_h)
            missing_alert = client.patch("/api/v1/alerts/999999903/acknowledge", headers=clin_h)
            missing_user = client.post(
                f"/api/v1/admin/users/{uuid.uuid4()}/role", headers=admin_h, json={"role": "clinician"}
            )
            responses = [
                (missing_patient, 404, "PATIENT_NOT_FOUND"),
                (duplicate, 409, "DUPLICATE_ACTIVE_ASSIGNMENT"),
                (not_a_clinician, 400, "TARGET_NOT_A_CLINICIAN"),
                (already_revoked, 409, "ASSIGNMENT_ALREADY_REVOKED"),
                (missing_assignment, 404, "ASSIGNMENT_NOT_FOUND"),
                (missing_alert, 404, "ALERT_NOT_FOUND"),
                (missing_user, 404, "USER_NOT_FOUND"),
            ]

    for response, expected_status, expected_code in responses:
        assert response.status_code == expected_status, response.text
        assert response.json()["error"]["code"] == expected_code
        _assert_no_s45_leaks(response.text)
    for record in caplog.records:
        _assert_no_s45_leaks(record.getMessage())


@pytest.mark.parametrize("misconfiguration", ["unknown_kid", "wrong_secret"])
def test_actor_claim_rejections_fail_closed_with_503(s45_gateway_env, monkeypatch, caplog, misconfiguration) -> None:
    """Claims rejected by PostgreSQL (formerly HTTP 500) return 503 ACTOR_CLAIM_REJECTED and write nothing."""
    env = s45_gateway_env
    if misconfiguration == "unknown_kid":
        monkeypatch.setattr(settings, "ACTOR_CLAIM_ACTIVE_KID", "s45-unknown-kid")
    else:
        monkeypatch.setattr(settings, "ACTOR_CLAIM_SECRET_KEY", "s45-wrong-secret-" + uuid.uuid4().hex + uuid.uuid4().hex)

    with caplog.at_level("DEBUG"):
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/admin/assignments",
                headers=env["headers"](env["admin_id"], "administrator"),
                json={"clinician_id": env["clinician_id"], "patient_id": env["patient_id"]},
            )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "ACTOR_CLAIM_REJECTED"
    _assert_no_s45_leaks(response.text)
    for record in caplog.records:
        _assert_no_s45_leaks(record.getMessage())
    (active_count,) = _superuser_rows(
        "SELECT count(*) FROM public.clinician_patient_assignments WHERE clinician_id = %s AND revoked_at IS NULL",
        (env["clinician_id"],),
    )[0]
    assert active_count == 0


# ==============================================================================
# S6 / S7: identity enforced in every environment; PostgreSQL sessions never use test fallbacks
# ==============================================================================


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_privileged_identity_rejected_even_in_testing_environment(monkeypatch) -> None:
    """S6: there is no ENVIRONMENT=testing exemption from runtime identity verification."""
    monkeypatch.setattr(settings, "DATABASE_URL", TEST_DB_URL)  # privileged 'postgres' role
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    with pytest.raises(db_module.RuntimeDatabaseIdentityError) as exc:
        db_module.get_engine()
    assert "exacerbalert_backend" in str(exc.value)
    assert db_module._engine is None
    assert db_module.is_runtime_identity_verified() is False


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_restricted_identity_verified_and_postgres_session_never_uses_test_fallbacks(monkeypatch) -> None:
    """S6: the restricted role is verified before sessions are served. S7: a real PostgreSQL session is never
    eligible for test-only fallbacks, even when ENVIRONMENT=testing."""
    from backend.app.database import get_db, is_test_database_fallback_allowed

    monkeypatch.setattr(settings, "DATABASE_URL", TEST_BACKEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    assert db_module.get_engine() is not None
    assert db_module.is_runtime_identity_verified() is True

    generator = get_db()
    session = next(generator)
    try:
        assert session.get_bind().dialect.name == "postgresql"
        assert is_test_database_fallback_allowed(session) is False
        assert session.execute(text("SELECT current_user")).scalar() == "exacerbalert_backend"
    finally:
        generator.close()


# ==============================================================================
# Stage 2: V4 (user-directory claim persisted), V5 (new_role binding, missing-clinician error)
# ==============================================================================

HARDENING_MIGRATION = PHASE_4C_DIR / "20261218_002_harden_role_update_and_assignment_creation.sql"


def _role_of(user_id: str) -> str:
    return _superuser_rows("SELECT raw_app_meta_data->>'role' FROM auth.users WHERE id = %s", (user_id,))[0][0]


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
@pytest.mark.parametrize(
    ("claim_new_role", "requested_role"),
    [(None, "administrator"), ("clinician", "administrator"), ("administrator", "clinician")],
    ids=["claim-without-new-role", "claim-clinician-request-admin", "claim-admin-request-clinician"],
)
def test_update_user_role_requires_matching_new_role_claim(s45_gateway_env, claim_new_role, requested_role) -> None:
    """SEC-07: the requested role must equal the verified claim's new_role; nothing changes otherwise."""
    from backend.app.core.actor_claims import issue_actor_claim

    env = s45_gateway_env
    target = env["clinician_id"]
    before = _role_of(target)
    token = issue_actor_claim(
        actor_id=env["admin_id"], role="administrator", action="UPDATE_ROLE", res_type="USER", res_id=target,
        extra_claims={"new_role": claim_new_role} if claim_new_role else None,
    )
    with psycopg.connect(TEST_BACKEND_URL) as conn:
        with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification) as exc:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.actor_claims', %s, true)", (token,))
                    cur.execute("SELECT * FROM public.update_user_role(%s, %s)", (target, requested_role))
    assert exc.value.sqlstate == "28000"
    assert exc.value.diag.message_primary.startswith("NEW_ROLE_MISMATCH:")
    assert _role_of(target) == before


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_update_user_role_with_matching_claim_succeeds_over_http(s45_gateway_env) -> None:
    """The backend binds new_role in its claim, so the API role update still works end to end."""
    env = s45_gateway_env
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/admin/users/{env['clinician_id']}/role",
            headers=env["headers"](env["admin_id"], "administrator"),
            json={"role": "administrator"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "administrator"
    assert _role_of(env["clinician_id"]) == "administrator"


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
@pytest.mark.parametrize(
    "missing_clinician_id",
    ["00000000-0000-4000-8000-000000000000", "ffffffff-ffff-4fff-8fff-ffffffffffff"],
    ids=["sorts-before-admin", "sorts-after-admin"],
)
def test_missing_clinician_reports_not_found_in_both_lock_orders(s45_gateway_env, missing_clinician_id) -> None:
    """BUG-09: a non-existent clinician is reported as not found regardless of UUID ordering."""
    env = s45_gateway_env
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/admin/assignments",
            headers=env["headers"](env["admin_id"], "administrator"),
            json={"clinician_id": missing_clinician_id, "patient_id": env["patient_id"]},
        )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "CLINICIAN_NOT_FOUND"


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_user_directory_read_persists_claim_consumption(s45_gateway_env) -> None:
    """V4: the LIST_USERS claim's JTI is committed, so the claim cannot be replayed."""
    env = s45_gateway_env
    count_sql = "SELECT count(*) FROM auth_internal.consumed_actor_claims"
    (before,) = _superuser_rows(count_sql)[0]
    with TestClient(app) as client:
        response = client.get("/api/v1/admin/users", headers=env["headers"](env["admin_id"], "administrator"))
    assert response.status_code == 200, response.text
    (after,) = _superuser_rows(count_sql)[0]
    assert after == before + 1


@pytest.mark.skipif(not PG_READY, reason="Disposable local PostgreSQL 16 not configured")
def test_hardening_migration_is_idempotent() -> None:
    _apply_migration_file(HARDENING_MIGRATION)
    _apply_migration_file(HARDENING_MIGRATION)
    rows = _superuser_rows(
        """
        SELECT p.proname, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner),
               pg_catalog.has_function_privilege('exacerbalert_backend', p.oid, 'EXECUTE')
        FROM pg_catalog.pg_proc p
        WHERE p.pronamespace = 'public'::regnamespace
          AND p.proname IN ('update_user_role', 'create_patient_assignment')
        ORDER BY p.proname
        """
    )
    assert rows == [
        ("create_patient_assignment", True, "postgres", True),
        ("update_user_role", True, "postgres", True),
    ]
