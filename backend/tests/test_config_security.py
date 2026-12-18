"""Security tests for environment and actor-claim configuration (Stage 1 / S1, SEC-01 part 1).

Every test builds an isolated ``Settings`` instance with ``_env_file=None`` (except the explicit
``.env.example`` template test) and clears the relevant process environment variables, so neither
developer ``.env`` files nor CI-provided variables influence the outcome. Secrets used here are
generated per test run and never printed.
"""

import secrets
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from backend.app.config import (
    ALLOWED_ENVIRONMENTS,
    TESTING_ONLY_ACTOR_CLAIM_SECRET,
    EnvironmentName,
    Settings,
)

ENV_EXAMPLE_PATH = Path(__file__).resolve().parent.parent / ".env.example"

ISOLATED_ENV_VARS = (
    "ENVIRONMENT",
    "ACTOR_CLAIM_SECRET_KEY",
    "ACTOR_CLAIM_ACTIVE_KID",
    "ACTOR_CLAIM_LIFETIME_SECONDS",
    "ACTOR_CLAIM_ENABLED",
    "DEV_TOKEN_ENDPOINT_ENABLED",
)

NON_TESTING_ENVIRONMENTS = ("development", "staging", "production")


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove process-level overrides (conftest sets ENVIRONMENT=testing; CI sets a test secret)."""
    for name in ISOLATED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def strong_secret() -> str:
    """Generate a fresh, random secret of at least 32 bytes for this test only."""
    return secrets.token_urlsafe(48)


def build_settings(**overrides) -> Settings:
    """Construct Settings without reading any .env file."""
    return Settings(_env_file=None, **overrides)


# ==============================================================================
# 1. ENVIRONMENT allow-list and fail-closed default
# ==============================================================================


def test_allowed_environments_match_declared_type() -> None:
    assert set(ALLOWED_ENVIRONMENTS) == {"development", "testing", "staging", "production"}
    assert set(get_args(EnvironmentName)) == set(ALLOWED_ENVIRONMENTS)


def test_environment_defaults_to_production_when_unset() -> None:
    cfg = build_settings(ACTOR_CLAIM_SECRET_KEY=strong_secret())
    assert cfg.ENVIRONMENT == "production"


def test_unset_environment_without_secret_fails_closed() -> None:
    """With nothing configured, the production default must refuse to start without a secret."""
    with pytest.raises(ValidationError) as exc:
        build_settings()
    assert "ACTOR_CLAIM_SECRET_KEY must be configured" in str(exc.value)


@pytest.mark.parametrize("environment", ALLOWED_ENVIRONMENTS)
def test_each_allowed_environment_is_accepted(environment: str) -> None:
    cfg = build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_SECRET_KEY=strong_secret())
    assert cfg.ENVIRONMENT == environment


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Production", "production"),
        ("  staging  ", "staging"),
        ("DEVELOPMENT", "development"),
        ("Testing\n", "testing"),
    ],
)
def test_environment_is_normalized_before_validation(raw: str, expected: str) -> None:
    cfg = build_settings(ENVIRONMENT=raw, ACTOR_CLAIM_SECRET_KEY=strong_secret())
    assert cfg.ENVIRONMENT == expected


@pytest.mark.parametrize(
    "invalid",
    ["test", "prod", "dev", "local", "qa", "", "   ", "production;", "develop ment"],
)
def test_unknown_environment_values_are_rejected(invalid: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT=invalid, ACTOR_CLAIM_SECRET_KEY=strong_secret())
    assert any(err["loc"] == ("ENVIRONMENT",) for err in exc.value.errors())


def test_environment_read_from_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("ACTOR_CLAIM_SECRET_KEY", strong_secret())
    assert build_settings().ENVIRONMENT == "staging"


def test_invalid_environment_from_process_environment_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("ACTOR_CLAIM_SECRET_KEY", strong_secret())
    with pytest.raises(ValidationError):
        build_settings()


# ==============================================================================
# 2. Testing-only fallback secret
# ==============================================================================


def test_fallback_secret_is_applied_only_in_testing() -> None:
    cfg = build_settings(ENVIRONMENT="testing")
    assert cfg.ACTOR_CLAIM_SECRET_KEY == TESTING_ONLY_ACTOR_CLAIM_SECRET


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_missing_secret_fails_closed_outside_testing(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT=environment)
    message = str(exc.value)
    assert "ACTOR_CLAIM_SECRET_KEY must be configured" in message
    assert f"ENVIRONMENT={environment}" in message


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_empty_secret_fails_closed_outside_testing(environment: str) -> None:
    with pytest.raises(ValidationError):
        build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_SECRET_KEY="")


def test_fallback_secret_not_applied_when_actor_claims_disabled() -> None:
    """Disabling actor claims (permitted only in testing) must not silently inject the test secret."""
    cfg = build_settings(ENVIRONMENT="testing", ACTOR_CLAIM_ENABLED=False)
    assert cfg.ACTOR_CLAIM_SECRET_KEY is None


# ==============================================================================
# 3. Rejection of the publicly known testing-only secret
# ==============================================================================


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_known_test_secret_rejected_outside_testing(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_SECRET_KEY=TESTING_ONLY_ACTOR_CLAIM_SECRET)
    assert "publicly known testing-only secret" in str(exc.value)


@pytest.mark.parametrize("padded", [f" {TESTING_ONLY_ACTOR_CLAIM_SECRET}", f"{TESTING_ONLY_ACTOR_CLAIM_SECRET}\n"])
def test_known_test_secret_rejected_with_surrounding_whitespace(padded: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT="production", ACTOR_CLAIM_SECRET_KEY=padded)
    assert "publicly known testing-only secret" in str(exc.value)


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_known_test_secret_rejected_even_when_actor_claims_disabled(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(
            ENVIRONMENT=environment,
            ACTOR_CLAIM_ENABLED=False,
            ACTOR_CLAIM_SECRET_KEY=TESTING_ONLY_ACTOR_CLAIM_SECRET,
        )
    assert "publicly known testing-only secret" in str(exc.value)


def test_known_test_secret_rejected_from_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ACTOR_CLAIM_SECRET_KEY", TESTING_ONLY_ACTOR_CLAIM_SECRET)
    with pytest.raises(ValidationError):
        build_settings()


def test_known_test_secret_accepted_in_testing() -> None:
    """CI explicitly provides the testing-only secret with ENVIRONMENT=testing."""
    cfg = build_settings(ENVIRONMENT="testing", ACTOR_CLAIM_SECRET_KEY=TESTING_ONLY_ACTOR_CLAIM_SECRET)
    assert cfg.ACTOR_CLAIM_SECRET_KEY == TESTING_ONLY_ACTOR_CLAIM_SECRET


# ==============================================================================
# 4. Existing secret-strength and claim-parameter rules are preserved
# ==============================================================================


@pytest.mark.parametrize("environment", ALLOWED_ENVIRONMENTS)
def test_strong_secret_accepted_and_preserved(environment: str) -> None:
    secret = strong_secret()
    cfg = build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_SECRET_KEY=secret)
    assert cfg.ACTOR_CLAIM_SECRET_KEY == secret


@pytest.mark.parametrize("environment", ALLOWED_ENVIRONMENTS)
def test_short_secret_rejected_in_every_environment(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_SECRET_KEY="x" * 31)
    assert "at least 32 bytes" in str(exc.value)


def test_empty_active_kid_rejected() -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT="production", ACTOR_CLAIM_SECRET_KEY=strong_secret(), ACTOR_CLAIM_ACTIVE_KID="  ")
    assert "ACTOR_CLAIM_ACTIVE_KID" in str(exc.value)


@pytest.mark.parametrize("lifetime", [4, 301])
def test_claim_lifetime_bounds_enforced(lifetime: int) -> None:
    with pytest.raises(ValidationError):
        build_settings(
            ENVIRONMENT="production",
            ACTOR_CLAIM_SECRET_KEY=strong_secret(),
            ACTOR_CLAIM_LIFETIME_SECONDS=lifetime,
        )


# ==============================================================================
# 5. Secret material never appears in validation errors
# ==============================================================================


def test_short_secret_value_not_echoed_in_validation_error() -> None:
    short = secrets.token_hex(8)  # 16 bytes: rejected for length
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT="production", ACTOR_CLAIM_SECRET_KEY=short)
    assert short not in str(exc.value)
    assert short not in repr(exc.value)


def test_strong_secret_not_echoed_when_other_settings_invalid() -> None:
    secret = strong_secret()
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT="production", ACTOR_CLAIM_SECRET_KEY=secret, ACTOR_CLAIM_ACTIVE_KID="")
    assert secret not in str(exc.value)
    assert secret not in repr(exc.value)


def test_strong_secret_not_echoed_when_environment_invalid() -> None:
    secret = strong_secret()
    with pytest.raises(ValidationError) as exc:
        build_settings(ENVIRONMENT="prod", ACTOR_CLAIM_SECRET_KEY=secret)
    assert secret not in str(exc.value)


# ==============================================================================
# 6. .env.example template is fail-closed
# ==============================================================================


def _read_template() -> dict:
    values = {}
    for line in ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def test_env_example_declares_required_settings() -> None:
    values = _read_template()
    assert values.get("ENVIRONMENT") == "production"
    for key in ("ACTOR_CLAIM_SECRET_KEY", "ACTOR_CLAIM_ACTIVE_KID", "ACTOR_CLAIM_LIFETIME_SECONDS", "ACTOR_CLAIM_ENABLED"):
        assert key in values, f"{key} missing from backend/.env.example"
    assert values.get("DEV_TOKEN_ENDPOINT_ENABLED") == "false"


def test_env_example_contains_no_secret_material() -> None:
    values = _read_template()
    assert values["ACTOR_CLAIM_SECRET_KEY"] == ""
    assert TESTING_ONLY_ACTOR_CLAIM_SECRET not in ENV_EXAMPLE_PATH.read_text(encoding="utf-8")


def test_env_example_copied_verbatim_fails_closed() -> None:
    """Copying the template to .env without filling in the secret must refuse to start."""
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=ENV_EXAMPLE_PATH)
    assert "ACTOR_CLAIM_SECRET_KEY must be configured" in str(exc.value)


# ==============================================================================
# 7. Test-suite runtime settings remain in testing mode
# ==============================================================================


def test_module_settings_loaded_in_testing_mode() -> None:
    """conftest.py sets ENVIRONMENT=testing before import; the shared settings must reflect it."""
    from backend.app.config import settings

    assert settings.ENVIRONMENT == "testing"
    assert settings.ACTOR_CLAIM_SECRET_KEY


# ==============================================================================
# 8. Development token endpoint opt-in (S2, SEC-01 part 2)
# ==============================================================================


def test_dev_token_endpoint_disabled_by_default() -> None:
    cfg = build_settings(ENVIRONMENT="development", ACTOR_CLAIM_SECRET_KEY=strong_secret())
    assert cfg.DEV_TOKEN_ENDPOINT_ENABLED is False
    assert cfg.dev_token_endpoint_active is False


def test_dev_token_endpoint_active_only_with_development_opt_in() -> None:
    cfg = build_settings(
        ENVIRONMENT="development",
        DEV_TOKEN_ENDPOINT_ENABLED=True,
        ACTOR_CLAIM_SECRET_KEY=strong_secret(),
    )
    assert cfg.dev_token_endpoint_active is True


def test_dev_token_opt_in_has_no_effect_in_testing() -> None:
    cfg = build_settings(ENVIRONMENT="testing", DEV_TOKEN_ENDPOINT_ENABLED=True)
    assert cfg.dev_token_endpoint_active is False


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_dev_token_opt_in_rejected_in_staging_and_production(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(
            ENVIRONMENT=environment,
            DEV_TOKEN_ENDPOINT_ENABLED=True,
            ACTOR_CLAIM_SECRET_KEY=strong_secret(),
        )
    assert "DEV_TOKEN_ENDPOINT_ENABLED must not be true" in str(exc.value)


def test_dev_token_opt_in_rejected_from_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DEV_TOKEN_ENDPOINT_ENABLED", "true")
    monkeypatch.setenv("ACTOR_CLAIM_SECRET_KEY", strong_secret())
    with pytest.raises(ValidationError):
        build_settings()


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_dev_token_opt_out_accepted_in_staging_and_production(environment: str) -> None:
    cfg = build_settings(
        ENVIRONMENT=environment,
        DEV_TOKEN_ENDPOINT_ENABLED=False,
        ACTOR_CLAIM_SECRET_KEY=strong_secret(),
    )
    assert cfg.dev_token_endpoint_active is False


# ==============================================================================
# 9. ACTOR_CLAIM_ENABLED=false is permitted only in testing (S2 review item)
# ==============================================================================


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_actor_claims_cannot_be_disabled_outside_testing(environment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(
            ENVIRONMENT=environment,
            ACTOR_CLAIM_ENABLED=False,
            ACTOR_CLAIM_SECRET_KEY=strong_secret(),
        )
    assert "ACTOR_CLAIM_ENABLED=false is permitted only when ENVIRONMENT=testing" in str(exc.value)


@pytest.mark.parametrize("environment", NON_TESTING_ENVIRONMENTS)
def test_actor_claims_disabled_without_secret_rejected_outside_testing(environment: str) -> None:
    with pytest.raises(ValidationError):
        build_settings(ENVIRONMENT=environment, ACTOR_CLAIM_ENABLED=False)


def test_actor_claims_disabled_from_process_environment_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ACTOR_CLAIM_ENABLED", "false")
    monkeypatch.setenv("ACTOR_CLAIM_SECRET_KEY", strong_secret())
    with pytest.raises(ValidationError):
        build_settings()


def test_actor_claims_may_be_disabled_in_testing() -> None:
    cfg = build_settings(ENVIRONMENT="testing", ACTOR_CLAIM_ENABLED=False)
    assert cfg.ACTOR_CLAIM_ENABLED is False
