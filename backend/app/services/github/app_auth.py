"""GitHub App authentication — short-lived JWTs and installation access tokens.

CodeLens ships as a GitHub App and stores **no** long-lived GitHub credential (ADR-0012).
Every call against a customer's repository is authenticated like this:

1. Sign an RS256 JWT with the App private key. It proves "I am app 123456" and nothing
   else — it can list installations and mint tokens, but cannot read a repository.
2. Exchange that JWT for an *installation access token* scoped to one installation. The
   token lives about an hour and is cached in Redis under
   ``codelens:ghtoken:{installation_id}`` until shortly before it expires.
3. Use that token as the bearer for :class:`~app.services.github.client.GitHubClient`.

The database therefore only ever holds the numeric installation id: a database compromise
yields no repository access.

**Secrets never reach a log line.** The private key, the JWT and the installation token are
never logged, never put in an exception message and never rendered by ``repr``.
:class:`InstallationToken` overrides ``__repr__`` for exactly that reason, and every error
body that leaves this module is scrubbed with
:func:`codelens_analyzer.security.redaction.redact_secrets`.

**Graceful degradation.** When ``GITHUB_APP_ID`` or the private key is missing, every
method raises :class:`~app.core.errors.ExternalServiceError` with
``code="github_not_configured"`` and HTTP 503 (build contract section 15). The rest of the
product keeps working: repositories can still be connected from a public clone URL.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final

import httpx
import jwt

from app.core.config import settings
from app.core.errors import ExternalServiceError
from app.core.logging import get_logger
from app.services.github.client import (
    ACCEPT_JSON,
    API_VERSION_HEADER,
    GITHUB_API_VERSION,
    GitHubClient,
    redact_secrets,
    user_agent,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import redis

__all__ = [
    "JWT_CLOCK_SKEW_SECONDS",
    "JWT_TTL_SECONDS",
    "TOKEN_CACHE_MARGIN_SECONDS",
    "TOKEN_CACHE_PREFIX",
    "GitHubAppAuth",
    "InstallationToken",
    "get_app_auth",
]

logger = get_logger(__name__)

#: Lifetime of the App JWT. GitHub rejects anything more than 10 minutes in the future, so
#: 9 minutes leaves a full minute of head-room for a slow request.
JWT_TTL_SECONDS: Final[int] = 9 * 60

#: The ``iat`` claim is backdated by this much. GitHub rejects a JWT whose ``iat`` is in
#: *its* future, and a client clock running a few seconds fast is extremely common.
JWT_CLOCK_SKEW_SECONDS: Final[int] = 60

#: Redis key prefix for cached installation tokens.
TOKEN_CACHE_PREFIX: Final[str] = "codelens:ghtoken:"

#: A cached token is treated as expired this many seconds early, so a token can never
#: expire midway through a long clone.
TOKEN_CACHE_MARGIN_SECONDS: Final[int] = 60

#: Timeout for the token-minting request. Short: it is on the critical path of every job.
TOKEN_REQUEST_TIMEOUT_SECONDS: Final[float] = 15.0

#: Truncation applied to an upstream error body before it is attached to an exception.
_MAX_ERROR_BODY_CHARS: Final[int] = 400


@dataclass(frozen=True, slots=True, repr=False)
class InstallationToken:
    """A short-lived installation access token.

    Attributes:
        token: The bearer token. **Never log or format this value.**
        expires_at: Timezone-aware UTC expiry, as reported by GitHub.
        permissions: Permissions the token actually carries, e.g.
            ``{"contents": "read", "pull_requests": "write"}``. Worth checking before
            blaming a 403 on something else.
        repository_selection: ``"all"`` or ``"selected"``.

    """

    token: str
    expires_at: datetime
    permissions: dict[str, str] = field(default_factory=dict)
    repository_selection: str = "all"

    def __repr__(self) -> str:
        """Return a representation with the token redacted."""
        return (
            "InstallationToken(token='***REDACTED***', "
            f"expires_at={self.expires_at.isoformat()!r}, "
            f"repository_selection={self.repository_selection!r}, "
            f"permissions={sorted(self.permissions)!r})"
        )

    def __str__(self) -> str:
        """Return the redacted representation (never the token itself)."""
        return self.__repr__()

    @property
    def expires_in(self) -> float:
        """Seconds until the token expires; negative once it has."""
        return (self.expires_at - datetime.now(tz=UTC)).total_seconds()

    def is_expired(self, *, margin: float = 0.0) -> bool:
        """Return ``True`` when the token expires within ``margin`` seconds.

        Args:
            margin: Safety window in seconds.

        Returns:
            ``True`` when the token must be re-minted.

        """
        return self.expires_in <= float(margin)

    def has_permission(self, name: str, level: str = "read") -> bool:
        """Return ``True`` when the token grants at least ``level`` on ``name``.

        Args:
            name: Permission name as GitHub spells it, e.g. ``"pull_requests"``.
            level: ``"read"`` or ``"write"``.

        Returns:
            ``True`` when the grant is sufficient.

        """
        granted = str(self.permissions.get(name, "")).strip().lower()
        if not granted:
            return False
        return granted == "write" or str(level).strip().lower() == "read"

    def to_json(self) -> str:
        """Serialise the token for the Redis cache."""
        return json.dumps(
            {
                "token": self.token,
                "expires_at": self.expires_at.isoformat(),
                "permissions": dict(self.permissions),
                "repository_selection": self.repository_selection,
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: str) -> InstallationToken | None:
        """Rebuild a token from its cached JSON, or ``None`` when it is unusable.

        Args:
            raw: The cached JSON string.

        Returns:
            The token, or ``None`` when the payload is malformed — a corrupt cache entry
            must cause a re-mint, never an exception.

        """
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        token = str(data.get("token") or "")
        expires_at = _parse_timestamp(data.get("expires_at"))
        if not token or expires_at is None:
            return None
        permissions = data.get("permissions")
        return cls(
            token=token,
            expires_at=expires_at,
            permissions={str(k): str(v) for k, v in permissions.items()}
            if isinstance(permissions, dict)
            else {},
            repository_selection=str(data.get("repository_selection") or "all"),
        )


class GitHubAppAuth:
    """Mints and caches the credentials a GitHub App needs.

    The object is cheap and stateless apart from its Redis handle, so constructing one per
    task is fine; :func:`get_app_auth` returns a process-wide instance for convenience.

    Args:
        app_id: GitHub App id. Defaults to ``settings.github_app_id``.
        private_key: PEM private key. Defaults to ``settings.github_private_key_pem``,
            which resolves either the inline value or the mounted key file.
        api_url: REST API root. Defaults to ``settings.github_api_url`` so GitHub
            Enterprise Server works with no code change (build contract section 13.1).
        redis_client: Cache handle. Defaults to the shared client from
            ``app.core.deps.get_redis`` on first use.
        jwt_ttl_seconds: Lifetime of the signed JWT.
        timeout: Timeout for the token-minting request.

    """

    def __init__(
        self,
        *,
        app_id: str | None = None,
        private_key: str | None = None,
        api_url: str | None = None,
        redis_client: redis.Redis | None = None,
        jwt_ttl_seconds: int = JWT_TTL_SECONDS,
        timeout: float = TOKEN_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._app_id = str(app_id if app_id is not None else settings.github_app_id).strip()
        self._private_key = (
            private_key if private_key is not None else settings.github_private_key_pem
        )
        self._api_url = str(api_url or settings.github_api_url).rstrip("/")
        self._redis = redis_client
        self._redis_resolved = redis_client is not None
        self._jwt_ttl_seconds = int(jwt_ttl_seconds)
        self._timeout = float(timeout)

    # ------------------------------------------------------------- configuration --

    def is_configured(self) -> bool:
        """Return ``True`` when an app id and a private key are both available."""
        return bool(self._app_id and self._private_key)

    def _require_configured(self) -> None:
        """Raise the documented 503 when the App credentials are missing.

        Raises:
            ExternalServiceError: ``code="github_not_configured"``, status 503. The
                message deliberately names the two environment variables, because "the
                key file is not mounted inside the container" is the single most common
                setup failure (``docs/github-app.md`` section 8).

        """
        if self.is_configured():
            return
        raise ExternalServiceError(
            "The GitHub App is not configured. Set GITHUB_APP_ID and either "
            "GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_PATH.",
            service="github",
            status_code=503,
            code="github_not_configured",
        )

    # ---------------------------------------------------------------------- jwt --

    def app_jwt(self) -> str:
        """Return a freshly signed App JWT.

        The ``iat`` claim is backdated by :data:`JWT_CLOCK_SKEW_SECONDS` and ``exp`` is
        :data:`JWT_TTL_SECONDS` in the future, which keeps the token inside GitHub's
        10-minute ceiling even when the local clock drifts.

        Returns:
            The encoded JWT. **Never log this value.**

        Raises:
            ExternalServiceError: When the App is not configured (503,
                ``github_not_configured``) or the private key cannot sign (503,
                ``github_key_invalid``). Neither message contains any key material.

        """
        self._require_configured()
        private_key = self._private_key or ""
        now = int(time.time())
        payload = {
            "iat": now - JWT_CLOCK_SKEW_SECONDS,
            "exp": now + self._jwt_ttl_seconds,
            "iss": self._app_id,
        }
        try:
            return jwt.encode(payload, private_key, algorithm="RS256")
        except Exception as exc:  # noqa: BLE001 - the cause is never safe to surface
            # The exception text from cryptography can quote the key material, so only
            # the exception *type* is reported.
            logger.error("github_app_jwt_signing_failed", error_type=type(exc).__name__)
            raise ExternalServiceError(
                "The GitHub App private key could not be used to sign a JWT. "
                "Check that it is an unencrypted PEM issued for this App.",
                service="github",
                status_code=503,
                code="github_key_invalid",
            ) from None

    # -------------------------------------------------------- installation token --

    def installation_token(self, installation_id: int) -> InstallationToken:
        """Return a valid installation access token, from cache when possible.

        Args:
            installation_id: GitHub's numeric installation id (``installation.id`` in a
                webhook payload), not the CodeLens ``github_installations.id`` UUID.

        Returns:
            A token valid for at least :data:`TOKEN_CACHE_MARGIN_SECONDS`.

        Raises:
            ValueError: If ``installation_id`` is not a positive integer.
            ExternalServiceError: When the App is not configured, or GitHub refused to
                mint a token. ``retryable=True`` marks the transport failures that are
                worth another attempt.

        """
        self._require_configured()
        target = _coerce_installation_id(installation_id)

        cached = self._read_cache(target)
        if cached is not None and not cached.is_expired(margin=TOKEN_CACHE_MARGIN_SECONDS):
            logger.debug(
                "github_installation_token_cache_hit",
                installation_id=target,
                expires_in=int(cached.expires_in),
            )
            return cached

        token = self._mint_installation_token(target)
        self._write_cache(target, token)
        return token

    def installation_client(self, installation_id: int) -> GitHubClient:
        """Return a :class:`GitHubClient` authenticated for one installation.

        The caller owns the client and must close it — use it as a context manager::

            with auth.installation_client(installation.installation_id) as client:
                client.get_repo(owner, name)

        Args:
            installation_id: GitHub's numeric installation id.

        Returns:
            A ready-to-use client.

        Raises:
            ExternalServiceError: Propagated from :meth:`installation_token`.

        """
        token = self.installation_token(installation_id)
        return GitHubClient(token.token, base_url=self._api_url)

    def invalidate(self, installation_id: int) -> None:
        """Drop any cached token for an installation.

        Call this after a 401 from GitHub: the cached token was revoked early (the App was
        suspended, the key rotated, or the installation's permissions changed), and the
        next request must mint a fresh one.

        Args:
            installation_id: GitHub's numeric installation id.

        """
        client = self._get_redis()
        if client is None:
            return
        try:
            client.delete(_cache_key(_coerce_installation_id(installation_id)))
        except Exception as exc:  # noqa: BLE001 - a cache miss is always survivable
            logger.warning("github_token_cache_delete_failed", error=str(exc))

    # ------------------------------------------------------------------ internals --

    def _mint_installation_token(self, installation_id: int) -> InstallationToken:
        """POST ``/app/installations/{id}/access_tokens`` and parse the response."""
        url = f"{self._api_url}/app/installations/{installation_id}/access_tokens"
        headers = {
            "Authorization": f"Bearer {self.app_jwt()}",
            "Accept": ACCEPT_JSON,
            API_VERSION_HEADER: GITHUB_API_VERSION,
            "User-Agent": user_agent(),
        }
        try:
            response = httpx.post(url, headers=headers, timeout=self._timeout)
        except httpx.HTTPError as exc:
            logger.warning(
                "github_installation_token_unreachable",
                installation_id=installation_id,
                error_type=type(exc).__name__,
            )
            raise ExternalServiceError(
                "Could not reach GitHub to mint an installation access token.",
                service="github",
                code="github_unavailable",
                retryable=True,
                details={"installation_id": installation_id},
            ) from exc

        if response.status_code != httpx.codes.CREATED:
            raise self._token_error(installation_id, response)

        try:
            payload = response.json()
        except ValueError as exc:
            raise ExternalServiceError(
                "GitHub returned a malformed installation-token response.",
                service="github",
                code="github_bad_response",
                details={"installation_id": installation_id},
            ) from exc

        token = str(payload.get("token") or "") if isinstance(payload, dict) else ""
        if not token:
            raise ExternalServiceError(
                "GitHub returned an installation-token response with no token.",
                service="github",
                code="github_bad_response",
                details={"installation_id": installation_id},
            )
        expires_at = _parse_timestamp(payload.get("expires_at")) or (
            datetime.now(tz=UTC) + timedelta(hours=1)
        )
        raw_permissions = payload.get("permissions")
        minted = InstallationToken(
            token=token,
            expires_at=expires_at,
            permissions={str(k): str(v) for k, v in raw_permissions.items()}
            if isinstance(raw_permissions, dict)
            else {},
            repository_selection=str(payload.get("repository_selection") or "all"),
        )
        logger.info(
            "github_installation_token_minted",
            installation_id=installation_id,
            expires_at=minted.expires_at.isoformat(),
            repository_selection=minted.repository_selection,
            permissions=sorted(minted.permissions),
        )
        return minted

    def _token_error(self, installation_id: int, response: httpx.Response) -> ExternalServiceError:
        """Build the error raised when GitHub refuses to mint a token."""
        body = redact_secrets((response.text or "")[:2000])[:_MAX_ERROR_BODY_CHARS]
        status = response.status_code
        code = "github_installation_gone" if status in (404, 410) else "github_token_refused"
        logger.warning(
            "github_installation_token_refused",
            installation_id=installation_id,
            status=status,
            body=body,
        )
        return ExternalServiceError(
            f"GitHub refused to mint an installation access token (HTTP {status}).",
            service="github",
            code=code,
            retryable=status >= 500,
            details={"installation_id": installation_id, "status": status, "body": body},
        )

    def _get_redis(self) -> redis.Redis | None:
        """Return the Redis handle, resolving the shared client on first use."""
        if not self._redis_resolved:
            self._redis_resolved = True
            try:
                from app.core.deps import get_redis

                self._redis = get_redis()
            except Exception as exc:  # noqa: BLE001 - caching is strictly optional
                logger.warning("github_token_cache_unavailable", error=str(exc))
                self._redis = None
        return self._redis

    def _read_cache(self, installation_id: int) -> InstallationToken | None:
        """Read a cached token, tolerating any cache failure."""
        client = self._get_redis()
        if client is None:
            return None
        try:
            raw = client.get(_cache_key(installation_id))
        except Exception as exc:  # noqa: BLE001 - never fail a job over the cache
            logger.warning("github_token_cache_read_failed", error=str(exc))
            return None
        if isinstance(raw, bytes):  # pragma: no cover - decode_responses is on by default
            text = raw.decode("utf-8", "replace")
        elif isinstance(raw, str):
            text = raw
        else:  # pragma: no cover - a cache miss, or an async client handed to us
            return None
        return InstallationToken.from_json(text) if text else None

    def _write_cache(self, installation_id: int, token: InstallationToken) -> None:
        """Cache a token until :data:`TOKEN_CACHE_MARGIN_SECONDS` before it expires."""
        client = self._get_redis()
        if client is None:
            return
        ttl = int(token.expires_in - TOKEN_CACHE_MARGIN_SECONDS)
        if ttl <= 0:
            return
        try:
            client.set(_cache_key(installation_id), token.to_json(), ex=ttl)
        except Exception as exc:  # noqa: BLE001 - never fail a job over the cache
            logger.warning("github_token_cache_write_failed", error=str(exc))


def _cache_key(installation_id: int) -> str:
    """Return the Redis key holding one installation's token."""
    return f"{TOKEN_CACHE_PREFIX}{installation_id}"


def _coerce_installation_id(value: Any) -> int:
    """Coerce and validate a numeric GitHub installation id.

    Args:
        value: The candidate id.

    Returns:
        The id as a positive ``int``.

    Raises:
        ValueError: When the value is not a positive integer. Guards against a webhook
            with a missing ``installation`` block silently minting a token for id ``0``.

    """
    try:
        installation_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"installation_id must be an integer, got {value!r}") from exc
    if installation_id <= 0:
        raise ValueError("installation_id must be a positive integer")
    return installation_id


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse GitHub's ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@lru_cache(maxsize=1)
def get_app_auth() -> GitHubAppAuth:
    """Return the process-wide :class:`GitHubAppAuth` instance.

    Cached because it is constructed from settings that never change within a process.
    Tests that need different credentials should instantiate :class:`GitHubAppAuth`
    directly rather than clearing this cache.
    """
    return GitHubAppAuth()
