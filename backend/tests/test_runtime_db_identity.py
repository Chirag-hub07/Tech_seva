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
PHASE_4C_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "database"
    / "migrations"
    / "phase_4c"
    / "20261129_000_create_admin_user_directory_gateway.sql"
)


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


@pytest.fixture(scope="module", autouse=True)
def _apply_phase_4c_migration():
    if not PG_READY:
        return
    sql_text = PHASE_4C_MIGRATION.read_text(encoding="utf-8")
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql_text)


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
