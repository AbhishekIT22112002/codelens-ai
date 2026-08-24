"""Password hashing, JWT access tokens, symmetric secret encryption and OAuth state.

* Passwords use ``bcrypt`` directly (no passlib). Inputs longer than bcrypt's 72-byte
  limit are pre-hashed with SHA-256 so long passwords are neither silently truncated
  nor rejected.
* Access tokens are HS256 JWTs signed with ``settings.secret_key``.
* Third-party secrets stored in the database (installation tokens, provider keys) are
  encrypted with Fernet using a key derived from ``settings.secret_key``.
* GitHub OAuth uses a short-lived signed ``state`` token for CSRF protection.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any, Final

import bcrypt
import jwt
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings
from app.core.errors import AuthError, CodeLensError
from app.core.logging import get_logger

__all__ = [
    "OAUTH_STATE_TTL_SECONDS",
    "TOKEN_TYPE_ACCESS",
    "TOKEN_TYPE_STATE",
    "create_access_token",
    "decode_token",
    "decrypt_secret",
    "encrypt_secret",
    "generate_state_token",
    "hash_password",
    "random_token",
    "verify_password",
    "verify_state_token",
]

logger = get_logger(__name__)

#: bcrypt silently truncates anything past this many bytes.
BCRYPT_MAX_BYTES: Final[int] = 72
#: Cost factor for new password hashes.
BCRYPT_ROUNDS: Final[int] = 12
#: Lifetime of the GitHub OAuth CSRF ``state`` token.
OAUTH_STATE_TTL_SECONDS: Final[int] = 600

TOKEN_TYPE_ACCESS: Final[str] = "access"
TOKEN_TYPE_STATE: Final[str] = "oauth_state"

_ISSUER: Final[str] = "codelens"


# ---------------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------------


def _prepare_password(password: str) -> bytes:
    """Return password bytes that always fit bcrypt's 72-byte input limit.

    Passwords longer than the limit are SHA-256 digested and base64-encoded (44 bytes),
    which preserves entropy from the full input instead of truncating it.
    """
    raw = password.encode("utf-8")
    if len(raw) > BCRYPT_MAX_BYTES:
        raw = base64.b64encode(hashlib.sha256(raw).digest())
    return raw


def hash_password(password: str) -> str:
    """Hash a plaintext password with bcrypt.

    Args:
        password: The plaintext password.

    Returns:
        The bcrypt hash, as an ASCII string suitable for ``users.hashed_password``.
    """
    if not password:
        raise ValueError("password must not be empty")
    hashed = bcrypt.hashpw(_prepare_password(password), bcrypt.gensalt(rounds=BCRYPT_ROUNDS))
    return hashed.decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Check a plaintext password against a stored bcrypt hash.

    Returns ``False`` (never raises) for malformed or empty hashes so that callers can
    treat "no password set" and "wrong password" identically.
    """
    if not plain_password or not hashed_password:
        return False
    try:
        return bcrypt.checkpw(_prepare_password(plain_password), hashed_password.encode("utf-8"))
    except (ValueError, TypeError):
        logger.warning("password_hash_malformed")
        return False


# ---------------------------------------------------------------------------------
# JWT access tokens
# ---------------------------------------------------------------------------------


def _coerce_expires_delta(value: timedelta | int | float | None) -> timedelta | None:
    """Accept a ``timedelta`` or a number of seconds."""
    if value is None or isinstance(value, timedelta):
        return value
    return timedelta(seconds=float(value))


def create_access_token(
    subject: str,
    expires_delta: timedelta | int | float | dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """Create a signed HS256 access token.

    Args:
        subject: The token subject — the user's UUID as a string.
        expires_delta: Custom lifetime. Defaults to
            ``settings.access_token_expire_minutes``. A plain number is interpreted as
            seconds. For compatibility with the shorter contract signature
            ``create_access_token(subject, extra)``, a ``dict`` passed positionally here
            is treated as ``extra``.
        extra: Additional claims merged into the payload (``role``, ``org``, ...).
            Reserved claims (``sub``, ``exp``, ``iat``, ``nbf``, ``jti``, ``type``)
            cannot be overridden.

    Returns:
        The encoded JWT.
    """
    if isinstance(expires_delta, dict):
        extra = expires_delta if extra is None else {**expires_delta, **extra}
        expires_delta = None

    delta = _coerce_expires_delta(expires_delta) or timedelta(
        minutes=settings.access_token_expire_minutes
    )
    now = datetime.now(UTC)
    payload: dict[str, Any] = {}
    if extra:
        reserved = {"sub", "exp", "iat", "nbf", "jti", "type", "iss"}
        payload.update({k: v for k, v in extra.items() if k not in reserved})
    payload.update(
        {
            "sub": str(subject),
            "iss": _ISSUER,
            "type": TOKEN_TYPE_ACCESS,
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int((now + delta).timestamp()),
            "jti": secrets.token_urlsafe(16),
        }
    )
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def decode_token(token: str, *, expected_type: str | None = TOKEN_TYPE_ACCESS) -> dict[str, Any]:
    """Decode and verify a JWT issued by :func:`create_access_token`.

    Args:
        token: The encoded JWT.
        expected_type: Require this ``type`` claim. Pass ``None`` to skip the check.

    Returns:
        The decoded claims.

    Raises:
        AuthError: The token is missing, malformed, expired or of the wrong type.
    """
    if not token:
        raise AuthError("Missing authentication token.", code="token_missing")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.algorithm],
            issuer=_ISSUER,
            options={"require": ["exp", "sub"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Authentication token has expired.", code="token_expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError("Authentication token is invalid.", code="token_invalid") from exc

    if expected_type is not None and claims.get("type") != expected_type:
        raise AuthError("Authentication token has the wrong type.", code="token_invalid")
    return claims


# ---------------------------------------------------------------------------------
# Symmetric encryption (Fernet)
# ---------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    """Fernet instance keyed by a SHA-256 digest of ``settings.secret_key``."""
    digest = hashlib.sha256(settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    """Encrypt a secret for storage at rest.

    Args:
        value: The plaintext secret.

    Returns:
        A URL-safe Fernet token.
    """
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str) -> str:
    """Decrypt a value produced by :func:`encrypt_secret`.

    Raises:
        CodeLensError: The ciphertext is corrupt or was encrypted with another key.
    """
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise CodeLensError(
            "Stored secret could not be decrypted.",
            code="decryption_failed",
        ) from exc


# ---------------------------------------------------------------------------------
# OAuth CSRF state
# ---------------------------------------------------------------------------------


def generate_state_token(
    payload: dict[str, Any] | None = None,
    *,
    ttl_seconds: int = OAUTH_STATE_TTL_SECONDS,
) -> str:
    """Create a signed, short-lived ``state`` token for the GitHub OAuth redirect.

    Args:
        payload: Optional data round-tripped through GitHub (for example
            ``{"redirect_to": "/repositories"}``).
        ttl_seconds: Token lifetime; defaults to 10 minutes.

    Returns:
        The encoded state token to place in the ``state`` query parameter.
    """
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "type": TOKEN_TYPE_STATE,
        "iss": _ISSUER,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
        "nonce": secrets.token_urlsafe(16),
    }
    if payload:
        reserved = set(claims)
        claims["data"] = {k: v for k, v in payload.items() if k not in reserved}
    return jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)


def verify_state_token(token: str) -> dict[str, Any]:
    """Verify a token created by :func:`generate_state_token`.

    Args:
        token: The ``state`` query parameter returned by GitHub.

    Returns:
        The ``data`` payload embedded in the token (empty dict when none was supplied).

    Raises:
        AuthError: The state token is missing, tampered with, expired or of the wrong
            type — treat this as a CSRF failure and abort the OAuth exchange.
    """
    if not token:
        raise AuthError("Missing OAuth state token.", code="state_missing")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.algorithm],
            issuer=_ISSUER,
            options={"require": ["exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("OAuth state token has expired.", code="state_expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError("OAuth state token is invalid.", code="state_invalid") from exc

    if claims.get("type") != TOKEN_TYPE_STATE:
        raise AuthError("OAuth state token is invalid.", code="state_invalid")
    data = claims.get("data")
    return dict(data) if isinstance(data, dict) else {}


def random_token(n_bytes: int = 32) -> str:
    """Return a cryptographically secure URL-safe random string."""
    return secrets.token_urlsafe(n_bytes)
