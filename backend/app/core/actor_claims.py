"""Database-Enforced Actor Claims Service.

Provides cryptographically signed, short-lived, transaction-local actor claims (EA-ACTOR-CLAIM)
using HMAC-SHA256 for database write operations.
"""

import base64
from contextlib import contextmanager
import hmac
import hashlib
import json
import time
from typing import Any, Dict, Optional, Tuple, Union
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

try:
    from backend.app.config import settings
except ImportError:
    from app.config import settings


def base64url_encode(data: bytes) -> str:
    """Encode bytes into canonical unpadded Base64URL string."""
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def base64url_decode(data: str) -> bytes:
    """Decode unpadded Base64URL string into bytes."""
    rem = len(data) % 4
    if rem == 1:
        raise ValueError("Invalid Base64URL string length (modulo 4 cannot be 1)")
    if rem > 0:
        data += "=" * (4 - rem)
    return base64.urlsafe_b64decode(data.encode("ascii"))


class ActorClaimConfigurationError(RuntimeError):
    """Raised when an actor claim cannot be issued because no signing secret is configured (fail closed)."""


def issue_actor_claim(
    actor_id: Union[str, uuid.UUID],
    role: str,
    action: str,
    res_type: str,
    res_id: str,
    extra_claims: Optional[Dict[str, Any]] = None,
    custom_lifetime: Optional[int] = None,
    custom_kid: Optional[str] = None,
    custom_secret: Optional[str] = None,
    custom_iat: Optional[int] = None,
    custom_jti: Optional[Union[str, uuid.UUID]] = None,
) -> str:
    """Issue a canonical HMAC-SHA256 actor claim token for PostgreSQL verification.

    Args:
        actor_id: Authenticated user UUID string or UUID instance.
        role: User role ('clinician' or 'administrator').
        action: Expected action ('CREATE_ASSIGNMENT', 'REVOKE_ASSIGNMENT', 'ACKNOWLEDGE_ALERT').
        res_type: Target resource type ('ASSIGNMENT', 'ALERT').
        res_id: Target resource identifier.
        extra_claims: Optional supplementary payload claims (e.g. clinician_id, patient_id).
        custom_lifetime: Token lifespan in seconds (defaults to settings.ACTOR_CLAIM_LIFETIME_SECONDS).
        custom_kid: Signing key identifier (defaults to settings.ACTOR_CLAIM_ACTIVE_KID).
        custom_secret: Signing secret bytes or string (defaults to settings.ACTOR_CLAIM_SECRET_KEY).
        custom_iat: Custom issued-at epoch (useful for testing clock edge cases).
        custom_jti: Custom UUID (useful for testing replay detection).

    Returns:
        Canonical 3-part token: header_b64.payload_b64.sig_b64
    """
    secret = custom_secret if custom_secret is not None else settings.ACTOR_CLAIM_SECRET_KEY
    if not secret:
        # Never proceed to a write without a signing secret (e.g. ACTOR_CLAIM_ENABLED=false in testing).
        raise ActorClaimConfigurationError(
            "Actor claim signing secret is not configured; refusing to issue an actor claim."
        )
    if isinstance(secret, str):
        secret_bytes = secret.encode("utf-8")
    else:
        secret_bytes = secret

    if len(secret_bytes) < 32:
        raise ValueError("Actor claim secret must be at least 32 bytes (256 bits)")

    kid = custom_kid or settings.ACTOR_CLAIM_ACTIVE_KID
    lifetime = custom_lifetime if custom_lifetime is not None else settings.ACTOR_CLAIM_LIFETIME_SECONDS

    iat = custom_iat if custom_iat is not None else int(time.time())
    exp = iat + lifetime
    jti = str(custom_jti) if custom_jti is not None else str(uuid.uuid4())

    header = {
        "alg": "HS256",
        "typ": "EA-ACTOR-CLAIM",
        "kid": str(kid),
    }

    payload: Dict[str, Any] = {
        "v": "1",
        "iss": settings.ACTOR_CLAIM_ISSUER,
        "aud": settings.ACTOR_CLAIM_AUDIENCE,
        "sub": str(actor_id),
        "role": str(role),
        "act": str(action),
        "res_type": str(res_type),
        "res_id": str(res_id),
        "iat": iat,
        "exp": exp,
        "jti": jti,
    }

    if extra_claims:
        for k, v in extra_claims.items():
            payload[k] = str(v) if isinstance(v, (int, uuid.UUID)) else v

    # Canonical serialization
    header_json = json.dumps(header, separators=(",", ":"), sort_keys=True)
    payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)

    header_b64 = base64url_encode(header_json.encode("utf-8"))
    payload_b64 = base64url_encode(payload_json.encode("utf-8"))

    signing_input = f"{header_b64}.{payload_b64}".encode("utf-8")
    signature = hmac.new(secret_bytes, signing_input, hashlib.sha256).digest()
    sig_b64 = base64url_encode(signature)

    return f"{header_b64}.{payload_b64}.{sig_b64}"


def parse_actor_claim(token: str) -> Tuple[Dict[str, Any], Dict[str, Any], bytes]:
    """Parse and decode an actor claim token without verifying the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid token format; expected 3 period-separated parts")
    header = json.loads(base64url_decode(parts[0]).decode("utf-8"))
    payload = json.loads(base64url_decode(parts[1]).decode("utf-8"))
    signature = base64url_decode(parts[2])
    return header, payload, signature


def set_transaction_actor_claim(db: Session, token: str) -> None:
    """Set the transaction-local app.actor_claims setting in PostgreSQL.

    Uses is_local=true so the setting is strictly cleared when the transaction ends.
    """
    db.execute(
        text("SELECT set_config('app.actor_claims', :token, true)"),
        {"token": token},
    )


@contextmanager
def actor_claim_scope(db: Session, token: str):
    """Context manager for scoping an actor claim strictly to a transaction block."""
    set_transaction_actor_claim(db, token)
    try:
        yield token
    finally:
        try:
            db.execute(text("SELECT set_config('app.actor_claims', '', true)"))
        except Exception:
            pass
