# ExacerbAlert Backend Service — Phase 1 Foundation

Production-structured Python FastAPI backend service for the **ExacerbAlert COPD Context-Aware Healthcare System**.

## 1. Architecture Overview

- **Framework:** FastAPI 0.115+
- **Database:** Supabase PostgreSQL (Port 5432 / 6543)
- **ORM:** SQLAlchemy 2.0 (Synchronous)
- **Database Driver:** `psycopg` (v3)
- **Configuration:** Pydantic Settings (Environment-based)
- **API Prefix:** `/api/v1`
- **Default Port:** `8000`
- **Allowed Frontend Origin:** `http://localhost:5173` (React 18 + Vite)

---

## 2. Directory Layout

```text
backend/
├── app/
│   ├── __init__.py
│   ├── main.py                     # Application entry point and lifespan manager
│   ├── config.py                   # Pydantic Settings configuration
│   ├── database.py                 # SQLAlchemy engine, session generator, metadata verifier
│   ├── models.py                   # Verified declarative models for all 6 tables
│   ├── api/
│   │   ├── __init__.py
│   │   └── routes/
│   │       ├── __init__.py
│   │       └── health.py           # Health checks (/health and /api/v1/health)
│   └── core/
│       ├── __init__.py
│       └── exceptions.py           # Centralized exception handlers
├── tests/
│   ├── __init__.py
│   ├── conftest.py                 # Pytest fixtures and TestClient setup
│   └── test_health.py              # Health, CORS, Swagger, and schema tests
├── .env.example                    # Template environment variables (placeholders only)
├── .gitignore                      # Git ignore protection for .env and caches
├── requirements.txt                # Pinned production and test dependencies
└── README.md                       # This documentation
```

---

## 3. Verified Database Schema

The backend maps strictly to the existing 6 Supabase PostgreSQL tables:

1. **`patients`**: Participant master records (`participant_id`, `country`, `created_at`).
2. **`sensor_measurements`**: 8 sensor streams (BRI, EI, MI, PEI, PRVI, SHRI, SII, SQI) with JSONB `measurements` and `validity_flags`.
3. **`clinical_assessments`**: Periodic visits (T1 to T5) with JSONB `clinical_data` and `source_record_id`.
4. **`exacerbations`**: Exacerbation events (Moderate, Severe) with JSONB `event_data` and `source_event_id`.
5. **`predictions`**: Forward risk predictions (`risk_probability` 0–1, `prediction_horizon_days > 0`).
6. **`alerts`**: Risk alerts (pending, acknowledged, resolved) linked to patients and predictions.

> [!IMPORTANT]
> **Database Safety Guarantee:**
> - `Base.metadata.create_all()` is **never** executed.
> - Migrations are **never** auto-generated or applied.
> - Existing tables, constraints, records, and JSONB structures are **never** altered or deleted.

---

## 4. Setup and Installation

### Step 1: Install Dependencies

```bash
pip install -r backend/requirements.txt
```

### Step 2: Configure Environment

Copy `.env.example` to `.env`:

```bash
cp backend/.env.example backend/.env
```

Edit `backend/.env` to configure your runtime database connection using the **restricted `exacerbalert_backend` role** (`NOSUPERUSER`, `NOBYPASSRLS`, `NOINHERIT`):

```env
# Direct connection (Port 5432):
DATABASE_URL=postgresql+psycopg://exacerbalert_backend:<backend-role-password>@db.<project-ref>.supabase.co:5432/postgres

# Supabase Session / Transaction Pooler (Port 5432 / 6543):
DATABASE_URL=postgresql+psycopg://exacerbalert_backend.<project-ref>:<backend-role-password>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

Do **not** configure `postgres` as the FastAPI runtime `DATABASE_URL`; startup identity verification fails closed if a PostgreSQL runtime connection is not `exacerbalert_backend`.

### Database Role, Migrations & Signing-Key Provisioning

1. **Operator-applied migrations (privileged `postgres` role):** Phase 3B (`database/migrations/phase_3b/`) and Phase 3C (`database/migrations/phase_3c/`) SQL migrations must be deliberately applied by an authorized database operator connected as `postgres`. Migrations are never auto-applied at runtime.
2. **Operator-controlled `exacerbalert_backend` password provisioning:** Migration `20261125_000_provision_backend_role.sql` creates `exacerbalert_backend` without embedding any password. After applying migrations, an authorized operator must set the login password out-of-band (never committed to source control):
   ```sql
   ALTER ROLE exacerbalert_backend WITH PASSWORD '<strong-generated-password>';
   ```
3. **Separate signing-key provisioner connection (`PROVISIONER_DATABASE_URL`):** `scripts/provision_signing_key.py` requires `PROVISIONER_DATABASE_URL` (connected as `postgres`) to write into `auth_internal.signing_keys`. The FastAPI application runtime never reads `PROVISIONER_DATABASE_URL`.
4. **Production actor-claim secrets:** Production deployments (`ENVIRONMENT=production`) require `ACTOR_CLAIM_SECRET_KEY` (at least 32 bytes, provisioned via secret manager/env) and `ACTOR_CLAIM_ACTIVE_KID`.

If `DATABASE_URL` is unset in non-production environments, the health check reports `database.status: "unconfigured"`, while clinical and authoritative auth routes fail closed with `503 AUTH_STATUS_UNAVAILABLE` outside `ENVIRONMENT=testing`.

---

## 5. Running the Application

### Development Server:

Run from the repository root:

```bash
python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
```

Or run directly from inside the `backend` folder:

```bash
cd backend
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

The server binds to:
- **API Base:** `http://localhost:8000`
- **Swagger Documentation:** `http://localhost:8000/docs`
- **ReDoc Documentation:** `http://localhost:8000/redoc`
- **Health Check:** `http://localhost:8000/health`
- **Versioned Health Check:** `http://localhost:8000/api/v1/health`

---

## 6. Running the Automated Test Suite

Execute pytest from the repository root (automated PostgreSQL CI runs strictly against disposable local/CI PostgreSQL 16 databases, never production Supabase):

```bash
pytest backend/tests -v
```

All acceptance criteria tests verify:
- FastAPI startup
- `/health` status and response payload
- `/docs` Swagger availability
- CORS permission for `http://localhost:5173`
- Database safe metadata inspection
- Schema integrity of all 6 SQLAlchemy models

---

## 7. Database Read-Access Threat Model

- **Direct-write prevention:** `exacerbalert_backend` has `INSERT`, `UPDATE`, `DELETE`, and `TRUNCATE` revoked on all clinical tables, `clinician_patient_assignments`, `audit_events`, and `auth.users`. All mutations flow through `SECURITY DEFINER` gateway functions guarded by `auth_internal.verify_actor_claim`.
- **Application-layer patient authorization:** FastAPI enforces per-patient access on clinical endpoints via `require_authoritative_user`, `verify_patient_access`, and `get_active_patient_assignments` backed by `public.clinician_patient_assignments`.
- **Database-level clinical read scope (known limitation):** Existing RLS `SELECT` policies for `exacerbalert_backend` on `patients`, `sensor_measurements`, `clinical_assessments`, `exacerbations`, `predictions`, `alerts`, and `clinician_patient_assignments` use `USING (true)`. Consequently, clinical reads are not independently partitioned per-patient at the PostgreSQL row level.
- **Credential compromise impact:** An attacker who obtains the `exacerbalert_backend` database credentials can read all rows in those clinical tables and assignment records directly, though direct table writes and direct `SELECT` access to `auth.users` and `auth_internal.signing_keys` remain denied. Database-enforced per-patient read isolation (e.g., transaction-scoped actor claims on read RPCs or RLS session bindings) would require a separate future design proposal.
