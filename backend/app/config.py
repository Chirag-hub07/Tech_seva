"""Application configuration management using Pydantic Settings."""

import hmac
import json
from pathlib import Path
from typing import Any, List, Literal, Optional, Union
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BACKEND_DIR.parent

# Permitted runtime environments. Any other value fails settings validation.
ALLOWED_ENVIRONMENTS = ("development", "testing", "staging", "production")
EnvironmentName = Literal["development", "testing", "staging", "production"]

# Publicly known actor-claim secret committed for automated test suites and CI.
# It is NOT a secret: it is only ever permitted when ENVIRONMENT=testing and is
# explicitly rejected in every other environment.
TESTING_ONLY_ACTOR_CLAIM_SECRET = "phase3c-test-secret-must-be-at-least-32-chars-long-exacerbalert"


class Settings(BaseSettings):
    """Centralized application settings loaded from environment variables."""

    # Project Information
    PROJECT_NAME: str = "ExacerbAlert Monitoring API"
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api/v1"
    ENVIRONMENT: EnvironmentName = Field(
        default="production",
        description=(
            "Runtime environment: development, testing, staging, production. "
            "Defaults to production (fail-closed) when unset."
        ),
    )

    # Server Configuration
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # CORS Allowed Origins
    # Defaults to the active Vite frontend dev origin (http://localhost:5173)
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
    ]

    # Database Configuration (Supabase PostgreSQL via psycopg)
    DATABASE_URL: Optional[str] = Field(
        default=None,
        description="PostgreSQL connection string using psycopg driver (e.g. postgresql+psycopg://...)",
    )
    DB_CONNECT_TIMEOUT: int = Field(default=15, description="Database connection timeout in seconds")
    DB_POOL_PRE_PING: bool = Field(default=True, description="Verify database connections before checkout")
    DB_POOL_RECYCLE: int = Field(default=3600, description="Recycle connections after 1 hour")
    DB_POOL_SIZE: int = Field(default=5, description="SQLAlchemy pool size")
    DB_MAX_OVERFLOW: int = Field(default=10, description="SQLAlchemy pool max overflow")

    # Supabase Authentication & Role-Based Access Control
    SUPABASE_URL: str = Field(
        default="https://odurqfhahaihiplienmz.supabase.co",
        description="Supabase project URL",
    )
    SUPABASE_JWKS_URL: Optional[str] = Field(
        default=None,
        description="Explicit JWKS endpoint URL; defaults to {SUPABASE_URL}/auth/v1/.well-known/jwks.json",
    )
    SUPABASE_JWT_AUDIENCE: str = Field(
        default="authenticated",
        description="Expected JWT audience claim for Supabase Auth",
    )
    SUPABASE_JWT_ISSUER: Optional[str] = Field(
        default=None,
        description="Expected JWT issuer claim; defaults to {SUPABASE_URL}/auth/v1",
    )
    AUTH_ENABLED: bool = Field(
        default=True,
        description="Enforce JWT authentication and RBAC on protected endpoints",
    )
    AUTH_ALGORITHMS: List[str] = Field(
        default=["ES256", "RS256"],
        description="Supported asymmetric JWT signing algorithms",
    )
    JWKS_CACHE_TTL_SECONDS: int = Field(
        default=3600,
        description="JWKS signing key cache TTL in seconds",
    )
    MAX_JWT_LIFETIME_SECONDS: int = Field(
        default=3600,
        description="Maximum allowed token lifespan in seconds (exp - iat)",
    )

    # Phase 3C Database Actor Claims & Write-Path Hardening
    ACTOR_CLAIM_SECRET_KEY: Optional[str] = Field(
        default=None,
        description="Shared secret key for HMAC-SHA256 database actor claims (min 32 bytes). In production, MUST be set via environment variable.",
    )
    ACTOR_CLAIM_ACTIVE_KID: str = Field(
        default="2026-v1",
        description="Active signing key identifier matching auth_internal.signing_keys.kid",
    )
    ACTOR_CLAIM_LIFETIME_SECONDS: int = Field(
        default=30,
        description="Actor claim lifetime in seconds (short-lived, 5s to 300s)",
    )
    ACTOR_CLAIM_ISSUER: str = Field(
        default="exacerbalert-backend",
        description="Expected actor claim issuer",
    )
    ACTOR_CLAIM_AUDIENCE: str = Field(
        default="exacerbalert-postgres",
        description="Expected actor claim audience",
    )
    ACTOR_CLAIM_ENABLED: bool = Field(
        default=True,
        description=(
            "Enforce database actor claims on write operations. "
            "May be disabled only when ENVIRONMENT=testing."
        ),
    )

    # Local development token issuance (POST /auth/token). Disabled by default.
    DEV_TOKEN_ENDPOINT_ENABLED: bool = Field(
        default=False,
        description=(
            "Explicit opt-in for the local development token endpoint and its in-process signing key. "
            "Effective only when ENVIRONMENT=development; rejected at startup in staging and production."
        ),
    )

    @property
    def dev_token_endpoint_active(self) -> bool:
        """True only when development token issuance is explicitly enabled in the development environment."""
        return self.ENVIRONMENT == "development" and self.DEV_TOKEN_ENDPOINT_ENABLED is True

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def normalize_environment(cls, value: Any) -> Any:
        """Normalize surrounding whitespace and letter case before strict allow-list validation."""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @model_validator(mode="after")
    def validate_actor_claim_configuration(self) -> "Settings":
        """Validate HMAC-SHA256 actor claim configuration and enforce fail-closed security."""
        is_testing = self.ENVIRONMENT == "testing"

        # The committed testing-only secret is public knowledge; reject it everywhere except testing,
        # regardless of ACTOR_CLAIM_ENABLED, so it can never sign claims in a real deployment.
        configured_secret = self.ACTOR_CLAIM_SECRET_KEY
        if configured_secret and not is_testing and hmac.compare_digest(
            configured_secret.strip().encode("utf-8"),
            TESTING_ONLY_ACTOR_CLAIM_SECRET.encode("utf-8"),
        ):
            raise ValueError(
                "CRITICAL SECURITY FAILURE: ACTOR_CLAIM_SECRET_KEY is the publicly known testing-only secret, "
                f"which is permitted only when ENVIRONMENT=testing (current ENVIRONMENT={self.ENVIRONMENT})."
            )

        # Development token issuance can never be enabled in staging or production.
        if self.DEV_TOKEN_ENDPOINT_ENABLED and self.ENVIRONMENT in ("staging", "production"):
            raise ValueError(
                "CRITICAL SECURITY FAILURE: DEV_TOKEN_ENDPOINT_ENABLED must not be true when "
                f"ENVIRONMENT={self.ENVIRONMENT}; development token issuance is permitted only in development."
            )

        # Every write route issues an actor claim, and PostgreSQL gateways always verify it. Disabling
        # actor claims outside testing would leave write paths without a signing secret, so fail closed.
        if not self.ACTOR_CLAIM_ENABLED and not is_testing:
            raise ValueError(
                "CRITICAL SECURITY FAILURE: ACTOR_CLAIM_ENABLED=false is permitted only when ENVIRONMENT=testing "
                f"(current ENVIRONMENT={self.ENVIRONMENT}); write operations require a configured actor-claim secret."
            )

        if self.ACTOR_CLAIM_ENABLED:
            secret = configured_secret
            # If secret is unset, the testing-only fallback secret is permitted ONLY when ENVIRONMENT=testing
            if not secret:
                if is_testing:
                    secret = TESTING_ONLY_ACTOR_CLAIM_SECRET
                    object.__setattr__(self, "ACTOR_CLAIM_SECRET_KEY", secret)
                else:
                    raise ValueError(
                        "CRITICAL SECURITY FAILURE: ACTOR_CLAIM_SECRET_KEY must be configured via environment variable "
                        f"when ACTOR_CLAIM_ENABLED is true (current ENVIRONMENT={self.ENVIRONMENT}; "
                        "the testing-only fallback secret is permitted only when ENVIRONMENT=testing)."
                    )

            if len(secret.encode("utf-8")) < 32:
                raise ValueError(
                    f"CRITICAL SECURITY FAILURE: ACTOR_CLAIM_SECRET_KEY must be at least 32 bytes (256 bits), got {len(secret.encode('utf-8'))} bytes."
                )

            if not self.ACTOR_CLAIM_ACTIVE_KID or not self.ACTOR_CLAIM_ACTIVE_KID.strip():
                raise ValueError(
                    "CRITICAL SECURITY FAILURE: ACTOR_CLAIM_ACTIVE_KID must be a non-empty string."
                )

            if not (5 <= self.ACTOR_CLAIM_LIFETIME_SECONDS <= 300):
                raise ValueError(
                    f"ACTOR_CLAIM_LIFETIME_SECONDS must be between 5 and 300 seconds, got {self.ACTOR_CLAIM_LIFETIME_SECONDS}."
                )

        return self

    @property
    def effective_jwks_url(self) -> str:
        """Resolve effective JWKS endpoint URL."""
        if self.SUPABASE_JWKS_URL:
            return self.SUPABASE_JWKS_URL
        base = self.SUPABASE_URL.rstrip("/")
        return f"{base}/auth/v1/.well-known/jwks.json"

    @property
    def effective_jwt_issuer(self) -> str:
        """Resolve expected JWT issuer claim."""
        if self.SUPABASE_JWT_ISSUER:
            return self.SUPABASE_JWT_ISSUER
        base = self.SUPABASE_URL.rstrip("/")
        return f"{base}/auth/v1"

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, value: Union[str, List[str]]) -> List[str]:
        """Parse CORS origins whether supplied as JSON string, comma-separated string, or list."""
        if isinstance(value, str):
            value = value.strip()
            if value.startswith("[") and value.endswith("]"):
                try:
                    return json.loads(value)
                except Exception:
                    pass
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    model_config = SettingsConfigDict(
        env_file=(
            ROOT_DIR / ".env",
            BACKEND_DIR / ".env",
            ".env",
            "backend/.env",
        ),
        env_file_encoding="utf-8",
        extra="ignore",
        # Never echo raw settings input (e.g. ACTOR_CLAIM_SECRET_KEY, DATABASE_URL) in validation errors.
        hide_input_in_errors=True,
    )


settings = Settings()
