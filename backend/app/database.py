"""SQLAlchemy database engine, session handling, and safe connectivity inspection."""

import logging
import threading
from typing import Any, Dict, Generator, Optional
from fastapi import HTTPException, status
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import declarative_base, sessionmaker, Session

from backend.app.config import settings
from backend.app.core.db_errors import describe_db_error, log_database_error

logger = logging.getLogger(__name__)

# Base class for SQLAlchemy declarative models
Base = declarative_base()

EXPECTED_RUNTIME_DB_ROLE = "exacerbalert_backend"

# Only these database dialects may be used by the runtime engine.
ALLOWED_DATABASE_DIALECTS = ("postgresql", "sqlite")


class RuntimeDatabaseIdentityError(RuntimeError):
    """Raised when the runtime database connection violates least-privilege role requirements."""


_engine: Optional[Engine] = None
_SessionFactory: Optional[sessionmaker] = None
# True only after the cached engine's runtime identity has been verified successfully.
_identity_verified: bool = False
_identity_lock = threading.Lock()


def reset_engine() -> None:
    """Dispose cached engine and reset session factory (primarily for isolated tests)."""
    global _engine, _SessionFactory, _identity_verified
    if _engine is not None:
        try:
            _engine.dispose()
        except Exception:
            pass
    _engine = None
    _SessionFactory = None
    _identity_verified = False


def is_runtime_identity_verified() -> bool:
    """Return True once the cached engine's runtime database identity has been verified."""
    return _identity_verified


def _session_dialect_name(db: Any) -> Optional[str]:
    """Best-effort dialect name of a session (None when it cannot be determined)."""
    if db is None:
        return None
    for resolve in (lambda: db.get_bind().dialect.name, lambda: db.bind.dialect.name):
        try:
            name = resolve()
            if isinstance(name, str):
                return name
        except Exception:
            continue
    return None


def is_test_database_fallback_allowed(db: Any) -> bool:
    """Test-only database fallbacks are permitted ONLY for SQLite sessions when ENVIRONMENT=testing."""
    return settings.ENVIRONMENT == "testing" and _session_dialect_name(db) == "sqlite"


def require_test_database_fallback(db: Any) -> None:
    """Fail closed (HTTP 503) unless a test-only database fallback is permitted for this session."""
    if not is_test_database_fallback_allowed(db):
        logger.error(
            "Refusing test-only database fallback: "
            f"environment={settings.ENVIRONMENT} dialect={_session_dialect_name(db) or 'unknown'}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "DATABASE_UNSUPPORTED",
                "message": "This operation requires the authoritative PostgreSQL database.",
            },
        )


def verify_runtime_database_identity(engine: Engine) -> Dict[str, Any]:
    """Verify PostgreSQL runtime connection uses restricted exacerbalert_backend role.

    SQLite (isolated test databases) has no role model and is accepted as-is. Every other dialect is
    rejected (fail closed).
    """
    dialect_name = engine.dialect.name
    if dialect_name == "sqlite":
        return {"verified": True, "dialect": dialect_name, "role": None}
    if dialect_name != "postgresql":
        raise RuntimeDatabaseIdentityError(
            f"Unsupported database dialect '{dialect_name}'. Permitted: {', '.join(ALLOWED_DATABASE_DIALECTS)}."
        )

    identity_sql = text("""
        SELECT
            current_user AS role_name,
            r.rolsuper AS is_superuser,
            r.rolbypassrls AS has_bypassrls,
            r.rolinherit AS has_inherit,
            pg_has_role(current_user, 'postgres', 'MEMBER') AS is_postgres_member,
            EXISTS (
                SELECT 1
                FROM pg_catalog.pg_auth_members m
                JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
                WHERE m.member = r.oid
                  AND (
                      parent.rolsuper
                      OR parent.rolbypassrls
                      OR parent.rolname IN ('postgres', 'supabase_admin')
                  )
            ) AS inherits_privileged_role
        FROM pg_catalog.pg_roles r
        WHERE r.rolname = current_user
    """)

    with engine.connect() as conn:
        row = conn.execute(identity_sql).fetchone()

    if row is None:
        raise RuntimeDatabaseIdentityError("Unable to resolve PostgreSQL runtime role identity.")

    if row.role_name != EXPECTED_RUNTIME_DB_ROLE:
        raise RuntimeDatabaseIdentityError(
            f"Runtime database connection must use '{EXPECTED_RUNTIME_DB_ROLE}', got '{row.role_name}'."
        )
    if bool(row.is_superuser):
        raise RuntimeDatabaseIdentityError("Runtime database role must not have SUPERUSER (rolsuper).")
    if bool(row.has_bypassrls):
        raise RuntimeDatabaseIdentityError("Runtime database role must not have BYPASSRLS (rolbypassrls).")
    if bool(row.is_postgres_member) or bool(row.inherits_privileged_role):
        raise RuntimeDatabaseIdentityError("Runtime database role must not inherit privileged role memberships.")

    return {
        "verified": True,
        "dialect": "postgresql",
        "role": row.role_name,
        "rolsuper": False,
        "rolbypassrls": False,
    }


def _verify_identity_locked(engine: Engine) -> None:
    """Verify runtime identity once per engine. Caller must hold _identity_lock.

    Raises RuntimeDatabaseIdentityError on a wrong identity (fail closed) and propagates connection errors
    unchanged; the verified flag is set ONLY after a successful verification.
    """
    global _identity_verified
    if _identity_verified:
        return
    identity = verify_runtime_database_identity(engine)
    _identity_verified = True
    if identity.get("role"):
        logger.info(f"Verified PostgreSQL runtime role: {identity.get('role')}")


def ensure_runtime_identity_verified(engine: Engine) -> None:
    """Guarantee the engine's runtime identity is verified before it is used for a request.

    - Wrong identity: the engine is discarded and RuntimeDatabaseIdentityError is raised (fail closed).
    - Database unreachable: the original error is raised and nothing is marked verified.
    """
    if _identity_verified:
        return
    with _identity_lock:
        try:
            _verify_identity_locked(engine)
        except RuntimeDatabaseIdentityError:
            if engine is _engine:
                reset_engine()
            else:
                engine.dispose()
            raise


def get_engine() -> Optional[Engine]:
    """Retrieve or lazily initialize the SQLAlchemy engine."""
    global _engine, _SessionFactory, _identity_verified

    # Check settings, and reload from environment if not yet populated
    db_url = settings.DATABASE_URL
    if not db_url:
        from backend.app.config import Settings
        db_url = Settings().DATABASE_URL

    if not db_url:
        logger.warning("DATABASE_URL is not configured. Database operations will be disabled.")
        return None

    if _engine is not None:
        return _engine

    # Normalize PostgreSQL URL to use the psycopg driver if needed
    normalized_url = db_url
    if normalized_url.startswith("postgresql://"):
        normalized_url = normalized_url.replace("postgresql://", "postgresql+psycopg://", 1)
    elif normalized_url.startswith("postgres://"):
        normalized_url = normalized_url.replace("postgres://", "postgresql+psycopg://", 1)

    connect_args: Dict[str, Any] = {
        "connect_timeout": settings.DB_CONNECT_TIMEOUT,
        "prepare_threshold": None,  # Required for PgBouncer transaction pooling in psycopg3
    }

    try:
        candidate_engine = create_engine(
            normalized_url,
            connect_args=connect_args,
            pool_pre_ping=settings.DB_POOL_PRE_PING,
            pool_recycle=settings.DB_POOL_RECYCLE,
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            # Never render bound parameters (client IP, user agent, identifiers) in exception text or logs.
            hide_parameters=True,
        )

        dialect_name = getattr(getattr(candidate_engine, "dialect", None), "name", None)
        if dialect_name not in ALLOWED_DATABASE_DIALECTS:
            candidate_engine.dispose()
            raise RuntimeDatabaseIdentityError(
                f"Unsupported database dialect '{dialect_name}'. Permitted: {', '.join(ALLOWED_DATABASE_DIALECTS)}."
            )

        # Identity is verified in every environment (no testing exemption). A wrong identity fails closed;
        # a connection error leaves the engine UNVERIFIED and every request re-attempts verification via
        # ensure_runtime_identity_verified() before any session is handed out.
        verified = False
        with _identity_lock:
            try:
                identity = verify_runtime_database_identity(candidate_engine)
                verified = True
                if identity.get("role"):
                    logger.info(f"Verified PostgreSQL runtime role: {identity.get('role')}")
            except RuntimeDatabaseIdentityError:
                candidate_engine.dispose()
                raise
            except Exception as exc:
                logger.warning(
                    "Runtime database identity verification deferred due to connection error: "
                    f"{describe_db_error(exc).log_summary()}"
                )

            _engine = candidate_engine
            _SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
            _identity_verified = verified
        logger.info("SQLAlchemy engine initialized with psycopg driver.")
        return _engine
    except RuntimeDatabaseIdentityError:
        raise
    except Exception as exc:
        logger.error(f"Failed to initialize database engine: {describe_db_error(exc).log_summary()}")
        return None


def get_session_factory() -> Optional[sessionmaker]:
    """Retrieve the sessionmaker factory."""
    global _SessionFactory
    if _SessionFactory is None:
        get_engine()
    return _SessionFactory


def get_db() -> Generator[Optional[Session], None, None]:
    """FastAPI dependency for yielding database sessions.

    No session is handed out until the runtime database identity has been verified. A wrong identity fails
    closed (RuntimeDatabaseIdentityError); an unreachable database fails closed with HTTP 503.
    """
    factory = get_session_factory()
    if factory is None:
        yield None
        return

    engine = _engine
    if engine is not None:
        try:
            ensure_runtime_identity_verified(engine)
        except RuntimeDatabaseIdentityError:
            raise
        except Exception as exc:
            log_database_error(logger, "runtime_identity_verification", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "DATABASE_UNAVAILABLE",
                    "message": "The database is temporarily unavailable.",
                },
            ) from exc

    session: Session = factory()
    try:
        yield session
    finally:
        session.close()


def verify_database() -> Dict[str, Any]:
    """Safely verify connectivity and inspect existing metadata without altering any tables.

    CRITICAL SAFETY RULES:
    - Never calls Base.metadata.create_all()
    - Never executes DDL or migrations
    - Never alters, truncates, or seeds tables
    - Read-only metadata inspection and ping
    """
    db_url = settings.DATABASE_URL
    if not db_url:
        from backend.app.config import Settings
        db_url = Settings().DATABASE_URL

    if not db_url:
        return {
            "status": "unconfigured",
            "connected": False,
            "message": "DATABASE_URL is not set in environment. Set DATABASE_URL in backend/.env to connect to Supabase PostgreSQL.",
            "tables": [],
        }

    engine = get_engine()
    if engine is None:
        return {
            "status": "error",
            "connected": False,
            "message": "Could not create database engine.",
            "tables": [],
        }

    try:
        ensure_runtime_identity_verified(engine)

        with engine.connect() as connection:
            result = connection.execute(text("SELECT NOW() as db_time"))
            row = result.fetchone()
            db_time = str(row[0]) if row else None

            # Read-only metadata inspection using SQLAlchemy Inspector
            inspector = inspect(connection)
            table_names = inspector.get_table_names()

            return {
                "status": "connected",
                "connected": True,
                "database_time": db_time,
                "tables_count": len(table_names),
                "tables": sorted(table_names),
            }
    except RuntimeDatabaseIdentityError:
        raise
    except Exception as exc:
        log_database_error(logger, "verify_database", exc)
        # Generic, safe health payload: never expose driver messages (hosts, roles, SQL) to callers.
        return {
            "status": "error",
            "connected": False,
            "message": "Database connectivity check failed.",
            "error": "DATABASE_UNAVAILABLE",
            "tables": [],
        }
