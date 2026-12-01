"""SQLAlchemy database engine, session handling, and safe connectivity inspection."""

import logging
from typing import Any, Dict, Generator, Optional
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import declarative_base, sessionmaker, Session

from backend.app.config import settings
from backend.app.core.db_errors import describe_db_error, log_database_error

logger = logging.getLogger(__name__)

# Base class for SQLAlchemy declarative models
Base = declarative_base()

EXPECTED_RUNTIME_DB_ROLE = "exacerbalert_backend"


class RuntimeDatabaseIdentityError(RuntimeError):
    """Raised when the runtime database connection violates least-privilege role requirements."""


_engine: Optional[Engine] = None
_SessionFactory: Optional[sessionmaker] = None


def reset_engine() -> None:
    """Dispose cached engine and reset session factory (primarily for isolated tests)."""
    global _engine, _SessionFactory
    if _engine is not None:
        try:
            _engine.dispose()
        except Exception:
            pass
    _engine = None
    _SessionFactory = None


def verify_runtime_database_identity(engine: Engine) -> Dict[str, Any]:
    """Verify PostgreSQL runtime connection uses restricted exacerbalert_backend role."""
    if engine.dialect.name != "postgresql":
        return {"verified": True, "dialect": engine.dialect.name, "role": None}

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


def get_engine() -> Optional[Engine]:
    """Retrieve or lazily initialize the SQLAlchemy engine."""
    global _engine, _SessionFactory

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
        if settings.ENVIRONMENT != "testing":
            try:
                identity = verify_runtime_database_identity(candidate_engine)
                logger.info(f"Verified PostgreSQL runtime role: {identity.get('role')}")
            except RuntimeDatabaseIdentityError:
                candidate_engine.dispose()
                raise
            except Exception as exc:
                # Connectivity errors during lazy engine creation are handled by callers/verify_database
                logger.warning(
                    "PostgreSQL runtime identity check deferred due to connection error: "
                    f"{describe_db_error(exc).log_summary()}"
                )

        _engine = candidate_engine
        _SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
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
    """FastAPI dependency for yielding database sessions."""
    factory = get_session_factory()
    if factory is None:
        yield None
        return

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
        if settings.ENVIRONMENT != "testing":
            verify_runtime_database_identity(engine)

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
