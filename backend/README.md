# ExacerbAlert Backend Service

FastAPI backend for the **ExacerbAlert COPD early-warning prototype**. It serves patient, sensor, prediction and
alert data from Supabase PostgreSQL to the React frontend, with Supabase JWT authentication, role-based access
control, per-patient authorization and database-enforced write protection.

> **Research prototype.** Predictions are not clinically validated and must not be used for clinical decisions.

## 1. Architecture Overview

- **Framework:** FastAPI, synchronous SQLAlchemy 2.0, `psycopg` 3
- **Database:** Supabase PostgreSQL (runtime role `exacerbalert_backend`)
- **Authentication:** Supabase Auth JWTs (ES256/RS256 via JWKS), re-checked against `auth.users` on every request
- **Authorization:** roles `clinician` / `administrator` from server-controlled `app_metadata`; patient access only
  through active rows in `public.clinician_patient_assignments`
- **Writes:** never direct table DML. Every write calls a `SECURITY DEFINER` gateway function that verifies a
  short-lived, single-use HMAC actor claim issued by the backend and records an audit event in the same transaction
- **Configuration:** Pydantic Settings (`backend/app/config.py`), environment variables or `backend/.env`
- **API prefix:** `/api/v1` (plus an unversioned `/health`)

## 2. Directory Layout

```text
backend/
├── app/
│   ├── main.py                  # FastAPI app, lifespan, CORS, router registration
│   ├── config.py                # Settings and fail-closed security validation
│   ├── database.py              # Engine, runtime identity verification, sessions, test-fallback guard
│   ├── models.py                # SQLAlchemy models mapped to existing tables (never create_all in production)
│   ├── api/routes/
│   │   ├── health.py            # /health and /api/v1/health
│   │   ├── auth.py              # /auth/me and the opt-in development token endpoint
│   │   ├── admin.py             # User directory, role updates, clinician-patient assignments
│   │   ├── patients.py          # Patient list and detail
│   │   ├── predictions.py       # Latest prediction and prediction history
│   │   ├── measurements.py      # Latest sensor readings and sensor history
│   │   └── alerts.py            # Patient alerts and alert acknowledgement
│   ├── core/
│   │   ├── auth.py              # JWT verification, authoritative account checks, RBAC, patient access
│   │   ├── actor_claims.py      # HMAC actor claims for database write gateways
│   │   ├── db_errors.py         # Leak-free mapping of database errors to HTTP responses and logs
│   │   └── exceptions.py        # Central exception handlers and error response format
│   └── schemas/                 # Pydantic request/response models
├── tests/                       # Unit, RBAC, security and PostgreSQL integration suites (see section 7)
├── .env.example                 # Configuration template (placeholders only, fail-closed defaults)
└── requirements.txt             # Python dependencies (minimum versions)
```

## 3. API Endpoints

All endpoints except `/health` and `/api/v1/health` require `Authorization: Bearer <Supabase access token>`.

| Method | Path | Roles | Notes |
|---|---|---|---|
| GET | `/health`, `/api/v1/health` | public | Service status and database connectivity; failures return a generic `DATABASE_UNAVAILABLE` |
| GET | `/api/v1/auth/me` | clinician, administrator | Authoritative role, active patient assignments, permissions |
| POST | `/api/v1/auth/token` | — | Development only, see section 5; returns 404 otherwise |
| GET | `/api/v1/patients` | clinician, administrator | Only actively assigned patients; `limit`, `offset`, `country` |
| GET | `/api/v1/patients/{patient_id}` | clinician, administrator | Requires an active assignment |
| GET | `/api/v1/patients/{patient_id}/predictions/latest` | clinician, administrator | `null` when no prediction exists |
| GET | `/api/v1/patients/{patient_id}/predictions` | clinician, administrator | Paginated history |
| GET | `/api/v1/patients/{patient_id}/measurements/latest` | clinician, administrator | Latest reading per sensor stream |
| GET | `/api/v1/patients/{patient_id}/measurements` | clinician, administrator | `sensor_type`, `range` (7d…90d, all) anchored to the latest reading |
| GET | `/api/v1/patients/{patient_id}/alerts` | clinician, administrator | Optional `status` filter |
| PATCH | `/api/v1/alerts/{alert_id}/acknowledge` | clinician | Assigned clinicians only, via the `acknowledge_alert` gateway |
| GET | `/api/v1/admin/users` | administrator | User directory via the `list_auth_users_for_admin` gateway |
| POST | `/api/v1/admin/users/{user_id}/role` | administrator | Role change via the `update_user_role` gateway |
| GET | `/api/v1/admin/assignments` | administrator | `active_only` filter |
| POST | `/api/v1/admin/assignments` | administrator | Create via the `create_patient_assignment` gateway |
| POST | `/api/v1/admin/assignments/{assignment_id}/revoke` | administrator | Revoke via the `revoke_patient_assignment` gateway |
| POST | `/api/v1/admin/users/{user_id}/patient-access` | administrator | Legacy, always `501`; use `/admin/assignments` |

Administrators see clinical data only for patients explicitly assigned to them. Path identifiers are validated:
patient, alert and assignment IDs must be positive integers and user IDs must be UUIDs (`422` otherwise).

**Error format.** Every error response has the shape
`{"error": {"code": "...", "message": "...", "details": ...}}`. Database errors are mapped by SQLSTATE, the
gateway's error prefix and constraint names to stable codes (for example `ALERT_NOT_FOUND`,
`DUPLICATE_ACTIVE_ASSIGNMENT`, `ACTOR_CLAIM_REJECTED`); responses and logs never contain SQL, bound parameters
or raw driver messages.

## 4. Database

The backend maps to existing Supabase tables and never runs `Base.metadata.create_all()` or DDL at runtime:

- Clinical data: `patients`, `sensor_measurements`, `clinical_assessments`, `exacerbations`, `predictions`, `alerts`
- Security: `clinician_patient_assignments`, `audit_events` (append-only), `auth_internal.signing_keys`,
  `auth_internal.consumed_actor_claims` (closed to the backend role)

### 4.1 Migration order (operator-applied, connected as `postgres`)

Migrations are applied deliberately by an authorized operator, never by the application. Apply in this order:

1. `database/migrations/002_clinical_source_record_id.sql`, `003_exacerbation_event_data.sql` (data import support)
2. `database/migrations/phase_3b/` — `20261125_000` … `20261125_003` (backend role, assignments, audit log, status function)
3. `database/migrations/phase_3c/` — `20261128_000` … `20261128_003` (signing keys, claim verification, protected write gateways, revoke direct writes)
4. `database/migrations/phase_4c/`, in filename order:
   - `20261129_000_create_admin_user_directory_gateway.sql` — administrator user directory gateway
   - `20261201_001_drop_legacy_revoke_patient_assignment_overload.sql` — removes the claimless Phase 3B revoke function
   - `20261218_002_harden_role_update_and_assignment_creation.sql` — binds the requested role to the actor claim and reports missing clinicians correctly

Every Phase 3B/3C/4C migration checks that it runs as a member of `postgres`, runs in a single transaction and is
safe to re-run. Never apply migrations to production as part of testing.

### 4.2 Operator steps after migrating

1. **Backend role password** (never committed):
   ```sql
   ALTER ROLE exacerbalert_backend WITH PASSWORD '<strong-generated-password>';
   ```
2. **Actor-claim signing key:** generate a Base64 secret with a CSPRNG (for example `openssl rand -base64 48`),
   store it in a `0600` file and provision it with `scripts/provision_signing_key.py`
   (`PROVISIONER_DATABASE_URL` connected as `postgres`, `ACTOR_CLAIM_ACTIVE_KID`, `ACTOR_CLAIM_SECRET_FILE`).
   Set the backend's `ACTOR_CLAIM_SECRET_KEY` to the **same Base64 string** and `ACTOR_CLAIM_ACTIVE_KID` to the same kid.
3. **Claim replay-store cleanup:** `auth_internal.consumed_actor_claims` grows with every write. Periodically run,
   as `postgres` (for example via `pg_cron` or an operator job):
   ```sql
   SELECT auth_internal.cleanup_expired_consumed_claims();
   ```

## 5. Configuration

Copy the template and fill in real values (never commit `.env`):

```bash
cp backend/.env.example backend/.env
```

| Variable | Required | Notes |
|---|---|---|
| `ENVIRONMENT` | recommended | `development`, `testing`, `staging` or `production`; **defaults to `production`**; any other value fails startup. `testing` is reserved for automated tests |
| `DATABASE_URL` | yes (runtime) | Must connect as `exacerbalert_backend`, e.g. `postgresql+psycopg://exacerbalert_backend:<password>@db.<project-ref>.supabase.co:5432/postgres` (or the Supabase pooler URL) |
| `ACTOR_CLAIM_SECRET_KEY` | yes outside `testing` | ≥ 32 bytes; the publicly known test secret is rejected outside `testing` |
| `ACTOR_CLAIM_ACTIVE_KID` | yes | Must match the active kid in `auth_internal.signing_keys` |
| `ACTOR_CLAIM_LIFETIME_SECONDS` | no | 5–300, default 30 |
| `ACTOR_CLAIM_ENABLED` | no | Must stay `true` outside `testing` (startup fails otherwise) |
| `DEV_TOKEN_ENDPOINT_ENABLED` | no | Default `false`. Effective only with `ENVIRONMENT=development`; startup fails if `true` in staging or production |
| `SUPABASE_URL`, `SUPABASE_JWKS_URL`, `SUPABASE_JWT_ISSUER`, `SUPABASE_JWT_AUDIENCE` | per project | JWT verification settings |
| `CORS_ORIGINS` | no | JSON list or comma-separated origins |

Startup **fails closed** on an unknown environment, a missing/short/known-test actor-claim secret outside
`testing`, `ACTOR_CLAIM_ENABLED=false` outside `testing`, or the development token flag in staging/production.
Validation errors never echo configured values.

**Development token endpoint.** `POST /api/v1/auth/token` and its in-process signing key exist only when
`ENVIRONMENT=development` and `DEV_TOKEN_ENDPOINT_ENABLED=true`. Otherwise the route returns `404` for every method
and tokens signed by the development key are rejected. The frontend signs in through Supabase and does not use it.

## 6. Running the Application

Install dependencies and start the server **from the repository root** (imports use the `backend.app` package):

```bash
pip install -r backend/requirements.txt
```

```bash
python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
```

- API base: `http://localhost:8000`
- Swagger: `http://localhost:8000/docs`, ReDoc: `http://localhost:8000/redoc`
- Health: `http://localhost:8000/health`, `http://localhost:8000/api/v1/health`

## 7. Tests

Run the suites that need no database from the repository root:

```bash
pytest backend/tests -v
```

PostgreSQL suites skip unless a **disposable local PostgreSQL 16** database is configured. Never point tests at
Supabase:

```bash
ALLOW_LOCAL_PG_TESTS=1 ENVIRONMENT=testing \
TEST_DATABASE_URL=postgresql://postgres:<pw>@localhost:5432/exacerbalert_ci \
TEST_BACKEND_ROLE_URL=postgresql://exacerbalert_backend:disposable_backend_ci_password_123@localhost:5432/exacerbalert_ci \
pytest backend/tests/test_phase_3b_postgres.py
```

Run `test_phase_3b_postgres.py` first on a fresh database, then `test_phase_3c_postgres.py` together with
`test_runtime_db_identity.py` (which applies all Phase 4C migrations), then `test_provision_signing_key.py`.
This is the order used by CI (`.github/workflows/postgres-validation.yml`), which also runs every unit and
security suite. `test_live_supabase.py` is opt-in (`RUN_LIVE_SUPABASE_TESTS=1`) and read-only.

| Suite | Covers |
|---|---|
| `test_health`, `test_patients`, `test_predictions`, `test_measurements`, `test_alerts` | Read API contracts (SQLite) |
| `test_auth`, `test_rbac` | JWT verification, authoritative account checks, RBAC, patient access |
| `test_config_security` | Environment allow-list and actor-claim secret rules |
| `test_dev_token_security` | Development token opt-in and key handling |
| `test_db_errors` | Database error mapping and leak-free logging |
| `test_db_identity_fallbacks` | Runtime identity verification and test-fallback restrictions |
| `test_validation_hardening` | Input validation and fail-closed edge cases |
| `test_phase_3b_postgres`, `test_phase_3c_postgres`, `test_runtime_db_identity` | Migrations, privileges, actor claims, gateways and the API on real PostgreSQL |
| `test_provision_signing_key` | Signing-key provisioner |

## 8. Security Model and Threat Model

- **Runtime identity:** only PostgreSQL and SQLite engines are accepted. The PostgreSQL role is verified to be
  `exacerbalert_backend` (no superuser, `BYPASSRLS` or privileged memberships) before any request is served, in
  every environment. A wrong identity fails closed; while the database is unreachable requests get
  `503 DATABASE_UNAVAILABLE`.
- **Test-only fallbacks:** the SQLite code paths used by unit tests run only for SQLite sessions with
  `ENVIRONMENT=testing`; everything else fails closed (`503`), including requests without a database session.
- **Direct-write prevention:** `exacerbalert_backend` has `INSERT`, `UPDATE`, `DELETE` and `TRUNCATE` revoked on all
  clinical tables, `clinician_patient_assignments`, `audit_events` and `auth.users`. All mutations go through
  `SECURITY DEFINER` gateways guarded by `auth_internal.verify_actor_claim` (signature, issuer, audience, action and
  resource binding, ≤ 300 s lifetime, single-use JTI, actor account state). Role updates additionally bind the
  requested role.
- **Application-layer patient authorization:** clinical endpoints enforce per-patient access through
  `require_authoritative_user`, `verify_patient_access` and `get_active_patient_assignments`, backed by
  `public.clinician_patient_assignments`. Token claims are never used for patient access.
- **Database-level clinical read scope (known limitation):** the RLS `SELECT` policies for `exacerbalert_backend`
  on `patients`, `sensor_measurements`, `clinical_assessments`, `exacerbations`, `predictions`, `alerts` and
  `clinician_patient_assignments` use `USING (true)`. Clinical reads are therefore not partitioned per patient at
  the PostgreSQL row level.
- **Credential compromise impact:** an attacker holding the `exacerbalert_backend` credentials can read all rows in
  those tables, but cannot write directly, cannot read `auth.users` or `auth_internal.*`, and cannot call write
  gateways without a valid actor claim. Database-enforced per-patient read isolation would need a separate design.
- **Audit log:** `audit_events.ip_address` stores the client address as received by the backend (not pseudonymized,
  despite the comment in the Phase 3B migration). Behind a proxy it records the proxy address unless Uvicorn runs
  with `--proxy-headers` and a trusted `--forwarded-allow-ips`.

## 9. Not Yet Implemented

- **Prediction ingestion and alert generation.** The `predictions` and `alerts` tables are read-only to the backend
  and are not populated by it yet. Planned: a protected `record_prediction` gateway, an administrator-triggered
  inference endpoint that scores the shared feature table with the approved model artifact, and alert creation.
  This depends on a final model trained on real data and on agreed risk-tier and alert-level definitions.
- **Alert resolution** (`resolved` status) has no endpoint yet.
- **Role changes do not revoke clinical assignments** automatically; this is a pending policy decision.
