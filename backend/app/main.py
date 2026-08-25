"""FastAPI application factory and ASGI entry point.

``uvicorn app.main:app`` is what ``backend/Dockerfile`` and the ``api`` service in
``docker-compose.yml`` run, so the module-level :data:`app` is part of the deployment
contract and must keep its name.

What this module assembles
--------------------------

**Three route mounts, one router.** :data:`app.api.router.api_router` is mounted at
``settings.api_v1_prefix`` (``/api/v1``, documented) and again at ``/api``
(``include_in_schema=False``) as build-contract section 5 requires. The health probes are
mounted a third time at the application **root**, because ``backend/Dockerfile``'s
``HEALTHCHECK`` and the ``api`` service healthcheck both curl
``http://127.0.0.1:8000/health`` -- unversioned. ``/metrics`` is likewise served from the
root: ``infrastructure/monitoring/prometheus.yml`` scrapes ``api:8000/metrics``.

**A startup path that cannot fail on a missing dependency.** ``worker`` and ``beat``
declare ``depends_on: {api: {condition: service_healthy}}``. An API that refused to boot
because PostgreSQL, Redis or Qdrant was down would therefore deadlock the whole stack --
so the lifespan opens **no** connection, resolves **no** DNS name and warms **nothing**.
It configures logging, starts optional tracing, logs the resolved configuration with
secrets redacted, and yields. Dependency status is reported by ``GET /health/ready``,
which is the endpoint that exists to answer that question.

**One error envelope, everywhere.** Every failure -- domain error, validation error,
``HTTPException``, or an unhandled crash -- is rendered as::

    {"error": {"code", "message", "status_code", "details", "request_id"}}

matching :meth:`app.core.errors.CodeLensError.to_dict` and ``docs/api.md`` section 1.
The catch-all handler deliberately returns nothing about the exception itself: no
traceback, no SQL, no ``repr``. The traceback goes to the log, correlated by
``request_id``, which is also echoed in the ``X-Request-ID`` response header.

Middleware order is documented at :func:`_build_middleware`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware, GZipResponder
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.api.router import OPENAPI_TAGS, TAG_HEALTH, api_router
from app.api.v1 import health as health_routes
from app.core.config import settings
from app.core.db import dispose_engine
from app.core.deps import close_clients
from app.core.errors import CodeLensError
from app.core.logging import (
    bind_request_context,
    clear_request_context,
    configure_logging,
    get_logger,
)
from app.core.metrics import record_http_request, render_metrics
from app.core.rate_limit import RateLimitStatus, get_rate_limiter
from app.core.telemetry import setup_telemetry, shutdown_telemetry
from app.schemas.common import ErrorDetail, ErrorResponse

__all__ = [
    "AccessLogMiddleware",
    "ErrorEnvelope",
    "PrometheusMiddleware",
    "RateLimitMiddleware",
    "RequestContextMiddleware",
    "SelectiveGZipMiddleware",
    "ServerErrorEnvelopeMiddleware",
    "app",
    "create_app",
]

logger = get_logger(__name__)


# ======================================================================================
# Constants
# ======================================================================================

#: Correlation-id header, read from the client (nginx sets it) and echoed on the way out.
REQUEST_ID_HEADER: Final[str] = "X-Request-ID"

#: Upper bound on an inbound correlation id. A client-supplied header goes into every log
#: line, so it is length-capped and character-filtered before it is trusted with that.
MAX_REQUEST_ID_LENGTH: Final[int] = 128

#: Unversioned compatibility mount required by build-contract section 5.
COMPAT_API_PREFIX: Final[str] = "/api"

#: Prometheus label used when a request matched no route. Without it, every 404 would
#: mint a new ``path`` label value and the metric would grow without bound.
UNMATCHED_ROUTE: Final[str] = "<unmatched>"

#: Paths whose responses are never gzipped, keyed by media type. Compressing an SSE
#: stream is not merely wasteful: Starlette's ``GZipResponder`` writes each chunk into a
#: ``GzipFile`` without flushing, so frames sit in the compressor's buffer instead of
#: reaching the browser, and ``GET /jobs/{job_id}/events`` silently stops being live.
NON_COMPRESSIBLE_MEDIA_TYPES: Final[frozenset[str]] = frozenset({"text/event-stream"})

#: Compress only responses worth compressing; below this a gzip header costs more than it
#: saves. Graph and symbol payloads are far above it.
GZIP_MINIMUM_SIZE: Final[int] = 1024

#: zlib level 6 is the usual latency/ratio knee; 9 costs measurably more CPU for ~1%.
GZIP_COMPRESS_LEVEL: Final[int] = 6

#: Prefix-relative routes exempt from the global limiter, expanded across every mount by
#: :func:`_mounted`.
#:
#: * the probes -- throttling them turns a traffic spike into a restart loop;
#: * ``/webhooks/github`` -- GitHub retries a throttled delivery a handful of times and
#:   then drops it forever. The handler is already protected by HMAC verification and by
#:   ``delivery_id`` de-duplication.
#: * ``/openapi.json`` -- the generated schema, served at the root and under both API
#:   mounts (see :func:`_register_routes`); it is static, cheap and read by tooling.
#:
#: These are matched as **whole paths**, never as suffixes. ``endswith("/health")`` would
#: also catch ``GET /repositories/{repository_id}/health`` -- the dashboard scorecard,
#: which is a real query against a real snapshot and exactly the sort of endpoint the
#: limiter exists to protect.
RATE_LIMIT_EXEMPT_ROUTES: Final[tuple[str, ...]] = (
    "/health",
    "/health/ready",
    "/webhooks/github",
    "/openapi.json",
)

#: Root-only paths exempt from the limiter: the scrape target and the human-facing
#: documentation UIs. These are never mounted under a prefix, so they are not expanded.
RATE_LIMIT_EXEMPT_ROOT_PATHS: Final[frozenset[str]] = frozenset(
    {"/metrics", "/docs", "/redoc", "/docs/oauth2-redirect", "/favicon.ico"}
)

#: How long the limiter stays switched off after Redis is seen to be unreachable. The
#: limiter already fails open, but it fails open *after* a socket timeout; without this
#: cooldown a Redis outage would add that timeout to every single request.
RATE_LIMIT_COOLDOWN_SECONDS: Final[float] = 30.0

#: Rate-limit window. ``settings.rate_limit_per_minute`` names the unit.
RATE_LIMIT_WINDOW_SECONDS: Final[int] = 60

#: Deadline for one limiter check. A healthy Redis answers in well under a millisecond;
#: anything approaching this means the server is gone, and the request must not sit
#: through the client's multi-second socket timeout to find that out.
RATE_LIMIT_CHECK_TIMEOUT_SECONDS: Final[float] = 1.5

#: Dedicated pool for the limiter's synchronous Redis call.
#:
#: Deliberately **not** Starlette's request threadpool: every ``def`` endpoint in this
#: application runs there, so letting a wedged Redis park threads in it would let a cache
#: outage starve the database endpoints. Small on purpose -- the cooldown means only a
#: brief burst of checks is ever in flight against an unreachable server, and a check
#: abandoned on timeout finishes on its own and frees its worker.
#:
#: ``shutdown`` is never called: the pool lives for the life of the *process*, not of an
#: application instance, exactly like ``app.api.v1.health._PROBE_POOL``. Tearing it down
#: in the lifespan would break every application built afterwards in the same process --
#: a shut-down executor rejects ``submit`` forever -- which is precisely what a test
#: suite that opens a second ``TestClient`` does.
_LIMITER_POOL: Final[ThreadPoolExecutor] = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="rate-limit"
)

#: Requests whose access log is suppressed: probes and scrapes arrive every few seconds
#: and would otherwise be the overwhelming majority of the log stream. nginx does the
#: same for these locations. They are still counted in Prometheus. Whole-path matched,
#: for the same reason as the limiter exemptions above.
QUIET_LOG_ROUTES: Final[tuple[str, ...]] = ("/health", "/health/ready")
QUIET_LOG_ROOT_PATHS: Final[frozenset[str]] = frozenset({"/metrics"})

#: Substrings that mark a settings field as a secret. Matched against the field *name*.
SECRET_NAME_MARKERS: Final[tuple[str, ...]] = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "private_key",
    "credential",
)

#: Fields whose name matches :data:`SECRET_NAME_MARKERS` but which hold a filesystem path
#: rather than a secret. Redacting these hides exactly the information an operator needs
#: to work out why a key failed to load.
SECRET_NAME_EXEMPT_SUFFIXES: Final[tuple[str, ...]] = ("_path", "_minutes", "_seconds")

#: Replacement written in place of a configured secret.
REDACTED: Final[str] = "***redacted***"

#: Prose rendered at the top of ``/docs`` and ``/redoc``.
API_DESCRIPTION: Final[str] = """
CodeLens AI indexes a repository's structure -- symbols, files and the dependency graph
between them -- and reviews Pull Requests for breaking changes, dependency risk, missing
tests and security issues.

### Base URL

`/api/v1`. Every path below is also served, unversioned and undocumented, under `/api`.

### Authentication

`POST /auth/register` or `POST /auth/login` returns a JWT; send it as
`Authorization: Bearer <token>`. The only routes that do not need one are `/health*`,
`/auth/register`, `/auth/login` and `/webhooks/github` (which is HMAC-verified instead).

### Tenancy

Every resource is scoped to the caller's organization. An id belonging to another
organization answers **404, not 403** -- a 403 would confirm the id exists.

### Errors

Every failure has the same body:

```json
{"error": {"code": "not_found", "message": "Repository not found",
           "status_code": 404, "details": null, "request_id": "…"}}
```

`request_id` matches the `X-Request-ID` response header; quote it in a bug report and the
whole request can be pulled out of the logs.

### Pagination

`?page=1&page_size=20` (max 100), answering
`{items, total, page, page_size, pages}`.

### The asynchronous pattern

Analysis never runs inside a request. `POST /repositories/{id}/analyze` and
`POST /pull-requests/{id}/analyze` answer **202** with a job; follow it with
`GET /jobs/{job_id}/events` (server-sent events) or poll `GET /jobs/{job_id}`.
Re-requesting the same commit returns the **existing** job rather than duplicating work.

### Graceful degradation

The product runs with no external API keys. Without Qdrant, semantic search falls back to
keyword search; without an LLM key, the deterministic mock provider answers; without
GitHub App credentials, GitHub-specific endpoints answer `503 github_not_configured` and
everything else still works. Responses say so rather than pretending -- check
`GET /health/ready` for which components are live.
"""


# ======================================================================================
# Error envelope
# ======================================================================================


class ErrorEnvelope(BaseModel):
    """The literal JSON body of every error response.

    ``app.schemas.common.ErrorResponse`` describes the *contents* of the failure;
    :meth:`app.core.errors.CodeLensError.to_dict` and ``docs/api.md`` both nest those
    contents under an ``error`` key. This model is that one-key wrapper and exists only
    so the shape appears in the OpenAPI document; it invents no fields of its own.
    """

    error: ErrorResponse


#: Default OpenAPI responses. 422 is declared explicitly so the generated document shows
#: the envelope this application actually returns instead of FastAPI's stock
#: ``HTTPValidationError``, whose shape our handler overrides. Route-level ``responses``
#: entries win over these.
DEFAULT_ERROR_RESPONSES: Final[dict[int | str, dict[str, Any]]] = {
    422: {"model": ErrorEnvelope, "description": "The request failed validation."},
    500: {"model": ErrorEnvelope, "description": "Unexpected internal error."},
}

#: ``status -> error code`` for ``HTTPException``, which carries no code of its own.
HTTP_STATUS_CODES: Final[dict[int, str]] = {
    400: "bad_request",
    401: "unauthorized",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "external_service_error",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def _request_id_of(request: Request) -> str | None:
    """Return the correlation id bound to ``request``, if one was bound.

    Read from ``request.state`` rather than from the logging context var. When a failure
    escapes as far as Starlette's ``ServerErrorMiddleware`` -- which sits *outside*
    :class:`RequestContextMiddleware`, and therefore runs after it has cleared the
    context -- the context var is already empty. ``request.state`` is backed by the ASGI
    scope, so it survives.
    """
    value = getattr(request.state, "request_id", None)
    return str(value) if value else None


def _error_payload(
    *,
    code: str,
    message: str,
    status_code: int,
    details: Any = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Build the JSON body for one failure."""
    envelope = ErrorEnvelope(
        error=ErrorResponse(
            code=code,
            message=message,
            status_code=status_code,
            details=details,
            request_id=request_id,
        )
    )
    return envelope.model_dump(mode="json")


def _error_response(
    *,
    code: str,
    message: str,
    status_code: int,
    details: Any = None,
    request_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Render one failure as a :class:`~fastapi.responses.JSONResponse`.

    ``X-Request-ID`` is set here as well as by the middleware, because responses produced
    by ``ServerErrorMiddleware`` never pass back through it.
    """
    response_headers = dict(headers or {})
    if request_id:
        response_headers.setdefault(REQUEST_ID_HEADER, request_id)
    return JSONResponse(
        status_code=status_code,
        content=_error_payload(
            code=code,
            message=message,
            status_code=status_code,
            details=details,
            request_id=request_id,
        ),
        headers=response_headers or None,
    )


def _validation_details(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """Convert pydantic/FastAPI validation errors into ``ErrorDetail`` dictionaries.

    Only ``loc``, ``msg`` and ``type`` are carried across. ``input`` and ``ctx`` are
    dropped on purpose: ``input`` echoes the caller's payload (which may hold the
    password they just failed to submit) and ``ctx`` can contain values that are not
    JSON-serialisable at all.
    """
    details: list[dict[str, Any]] = []
    for raw in errors:
        if not isinstance(raw, dict):
            details.append(ErrorDetail(msg=str(raw)).model_dump(mode="json"))
            continue
        location = [part for part in raw.get("loc", ()) if isinstance(part, (str, int))]
        detail = ErrorDetail(
            loc=location,
            msg=str(raw.get("msg", "Invalid value.")),
            type=str(raw["type"]) if raw.get("type") else None,
        )
        details.append(detail.model_dump(mode="json"))
    return details


# ======================================================================================
# Exception handlers
# ======================================================================================


async def codelens_error_handler(request: Request, exc: Exception) -> Response:
    """Render a :class:`~app.core.errors.CodeLensError` as the standard error envelope.

    The error's own ``status_code``, ``code``, ``details`` and ``headers`` are honoured,
    so ``AuthError`` keeps its ``WWW-Authenticate`` challenge and ``RateLimitError`` keeps
    its ``Retry-After`` / ``X-RateLimit-*`` headers.
    """
    error = exc if isinstance(exc, CodeLensError) else CodeLensError(str(exc))
    request_id = _request_id_of(request)
    context: dict[str, Any] = {
        "code": error.code,
        "status_code": error.status_code,
        "path": request.url.path,
        "method": request.method,
        "request_id": request_id,
    }
    if error.status_code >= 500:
        logger.error("request_failed", error=error.message, exc_info=error, **context)
    elif error.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        logger.warning("request_rate_limited", error=error.message, **context)
    elif error.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
        logger.warning("request_rejected", error=error.message, **context)
    else:
        logger.info("request_rejected", error=error.message, **context)

    return _error_response(
        code=error.code,
        message=error.message,
        status_code=error.status_code,
        details=error.details or None,
        request_id=request_id,
        headers=error.headers or None,
    )


async def validation_error_handler(request: Request, exc: Exception) -> Response:
    """Render a request-validation failure in the same envelope as every other error.

    FastAPI's default body is ``{"detail": [...]}``, which would make validation the one
    failure mode a client has to special-case. This restores the single shape.
    """
    errors: Sequence[Any] = exc.errors() if isinstance(exc, RequestValidationError) else ()
    request_id = _request_id_of(request)
    details = _validation_details(errors)
    logger.info(
        "request_validation_failed",
        path=request.url.path,
        method=request.method,
        error_count=len(details),
        errors=details,
        request_id=request_id,
    )
    return _error_response(
        code="validation_error",
        message="The request payload failed validation.",
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        details=details,
        request_id=request_id,
    )


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """Render an ``HTTPException`` -- including Starlette's own 404/405 -- in the envelope.

    ``HTTPException`` is reserved for genuinely HTTP-level concerns (an unmatched path, a
    method that does not exist); domain failures raise ``CodeLensError`` instead. Both
    reach the client looking identical, which is the point.
    """
    if isinstance(exc, StarletteHTTPException):
        status_code = exc.status_code
        detail = exc.detail
        headers = dict(exc.headers or {})
    else:  # pragma: no cover - defensive; the handler is registered for HTTPException
        status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
        detail = None
        headers = {}

    request_id = _request_id_of(request)
    code = HTTP_STATUS_CODES.get(status_code, "http_error")
    message = str(detail) if detail else _default_http_message(status_code)

    if status_code >= 500:
        logger.error(
            "http_exception",
            status_code=status_code,
            path=request.url.path,
            method=request.method,
            request_id=request_id,
        )
    else:
        logger.info(
            "http_exception",
            status_code=status_code,
            code=code,
            path=request.url.path,
            method=request.method,
            request_id=request_id,
        )

    return _error_response(
        code=code,
        message=message,
        status_code=status_code,
        request_id=request_id,
        headers=headers or None,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    """Last line of defence: log the crash, tell the client nothing about it.

    The response carries the error code, a fixed message and the ``request_id`` -- and
    nothing else. No traceback, no exception type, no ``repr``, no SQL. Each of those
    leaks implementation detail to an attacker; the traceback belongs in the log, where
    ``request_id`` ties it back to the client's copy of the failure.

    Reached two ways: normally from :class:`ServerErrorEnvelopeMiddleware`, which runs
    inside CORS so the 500 is decorated like every other response; and, as a backstop, as
    the ``Exception`` handler on Starlette's ``ServerErrorMiddleware`` for anything raised
    by the outer middleware themselves.

    The application is deliberately constructed with ``debug=False`` regardless of
    ``settings.debug``, because ``ServerErrorMiddleware`` returns a full interactive
    traceback page in debug mode *instead of* calling this handler.
    """
    request_id = _request_id_of(request)
    logger.error(
        "unhandled_exception",
        exc_info=exc,
        error_type=type(exc).__name__,
        path=request.url.path,
        method=request.method,
        request_id=request_id,
    )
    return _error_response(
        code="internal_error",
        message="An unexpected internal error occurred.",
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        request_id=request_id,
    )


def _default_http_message(status_code: int) -> str:
    """Human-readable fallback message for an ``HTTPException`` without a detail."""
    if status_code == status.HTTP_404_NOT_FOUND:
        return "The requested resource was not found."
    if status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        return "That method is not allowed on this resource."
    if status_code >= 500:
        return "An unexpected internal error occurred."
    return "The request could not be processed."


# ======================================================================================
# Middleware
# ======================================================================================


def _client_key(scope: Scope) -> str:
    """Best-effort caller identity for rate limiting: the client IP.

    Mirrors ``app.core.rate_limit._client_identity``'s IP branch. Middleware runs *before*
    routing, so no dependency has authenticated the caller yet and ``request.state.user``
    does not exist -- user-scoped budgets are applied per route with
    ``Depends(rate_limit(...))``, as ``auth.py`` and ``assistant.py`` already do.

    ``X-Forwarded-For`` is trusted because the deployment terminates at nginx, which
    overwrites it, and uvicorn runs with ``--forwarded-allow-ips``.
    """
    headers = Headers(scope=scope)
    forwarded = headers.get("x-forwarded-for")
    if forwarded:
        return f"ip:{forwarded.split(',')[0].strip()}"
    real_ip = headers.get("x-real-ip")
    if real_ip:
        return f"ip:{real_ip.strip()}"
    client = scope.get("client")
    if client:
        return f"ip:{client[0]}"
    return "ip:unknown"


def _route_template(scope: Scope) -> str:
    """Return the matched route's path template, for use as a metric label.

    Starlette writes the matched route into ``scope["route"]``, so this is only
    meaningful *after* the inner application has run. The template
    (``/api/v1/repositories/{repository_id}``) rather than the concrete path is what keeps
    the Prometheus label set finite.
    """
    route = scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return str(template) if template else UNMATCHED_ROUTE


def _sanitise_request_id(value: str | None) -> str | None:
    """Filter a client-supplied correlation id down to something safe to log.

    An unfiltered header would let a caller inject newlines into the log stream (log
    forging) or blow up an event with a megabyte of junk.
    """
    if not value:
        return None
    cleaned = "".join(ch for ch in value.strip() if ch.isalnum() or ch in "-_.:")
    return cleaned[:MAX_REQUEST_ID_LENGTH] or None


def _mounted(routes: tuple[str, ...], root_paths: frozenset[str] = frozenset()) -> frozenset[str]:
    """Expand prefix-relative routes across every mount, and add the root-only paths.

    ``("/health",)`` becomes ``{"/health", "/api/health", "/api/v1/health"}`` -- the three
    places :func:`_register_routes` actually serves it -- so an exemption holds under all
    of them without ever degenerating into suffix matching.

    Called from a middleware's ``__init__`` (which runs inside :func:`create_app`) rather
    than at import, so a test that builds an application with patched settings gets the
    prefixes that application really uses.
    """
    prefixes = {"", COMPAT_API_PREFIX, settings.api_v1_prefix}
    return frozenset(root_paths) | frozenset(
        f"{prefix}{route}" for prefix in prefixes for route in routes
    )


def _matches(path: str, exact: frozenset[str]) -> bool:
    """True when ``path`` -- with or without a trailing slash -- is in ``exact``."""
    return path in exact or (path.rstrip("/") or "/") in exact


class RequestContextMiddleware:
    """Bind a correlation id to the request, the logs and the response.

    Outermost middleware on purpose: every log line emitted by anything further in --
    the other middleware, the routes, the services, the exception handlers -- must carry
    the same ``request_id``, and that only holds if the binding happens first and is
    cleared last.
    """

    def __init__(self, app: ASGIApp, header: str = REQUEST_ID_HEADER) -> None:
        self.app = app
        self.header = header

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bind the context, run the application, echo the id, always unbind."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = _sanitise_request_id(Headers(scope=scope).get(self.header))
        request_id = bind_request_context(
            incoming,
            method=scope.get("method"),
            path=scope.get("path"),
        )
        scope.setdefault("state", {})["request_id"] = request_id
        header = self.header

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[header] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            clear_request_context()


class AccessLogMiddleware:
    """Log one structured line per served request, with its duration.

    Sits just inside the correlation id so every line carries ``request_id``, and outside
    everything else so the duration it reports is the duration the client experienced.
    Probes and metric scrapes are skipped -- at one probe every 15 seconds from three
    sources they would otherwise dominate the log.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.quiet_paths = _mounted(QUIET_LOG_ROUTES, QUIET_LOG_ROOT_PATHS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Time the request and log its method, path, status and duration."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        quiet = _matches(path, self.quiet_paths)
        started = time.perf_counter()
        seen: dict[str, int] = {"status": 0}

        async def send_with_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                seen["status"] = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        except Exception:
            # Routes cannot reach here -- ServerErrorEnvelopeMiddleware renders those as
            # a normal 500 response further in. This only fires when one of the
            # middleware between here and it raises, which is exactly the failure that
            # would otherwise leave no access-log line at all.
            if not quiet:
                logger.warning(
                    "http_request",
                    method=scope.get("method"),
                    path=path,
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    client=_client_key(scope),
                )
            raise

        if quiet:
            return
        logger.info(
            "http_request",
            method=scope.get("method"),
            path=path,
            route=_route_template(scope),
            status_code=seen["status"],
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            client=_client_key(scope),
        )


class PrometheusMiddleware:
    """Count and time every request on the collectors in ``app.core.metrics``.

    Labels use the matched **route template**, never the concrete path, so
    ``/api/v1/repositories/{repository_id}`` is one time series rather than one per
    repository. Requests that matched nothing collapse onto a single
    ``<unmatched>`` label for the same reason.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Observe the request unless it is the metrics scrape itself."""
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        seen: dict[str, int] = {"status": 0}

        async def send_with_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                seen["status"] = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        except Exception:
            self._record(scope, status.HTTP_500_INTERNAL_SERVER_ERROR, started)
            raise
        self._record(scope, seen["status"], started)

    @staticmethod
    def _record(scope: Scope, status_code: int, started: float) -> None:
        """Write one observation, swallowing any collector error."""
        try:
            record_http_request(
                method=str(scope.get("method", "GET")),
                path=_route_template(scope),
                status=status_code,
                duration_seconds=time.perf_counter() - started,
            )
        except Exception as exc:  # pragma: no cover - instrumentation is never fatal
            logger.warning("metrics_record_failed", error=str(exc))


class RateLimitMiddleware:
    """Apply the default per-client budget from ``app.core.rate_limit``.

    Innermost of the cross-cutting middleware, so a rejected request has still been
    counted, logged and given its CORS headers -- a 429 without
    ``Access-Control-Allow-Origin`` reaches the browser as an unexplained network error
    instead of as a 429.

    The limiter's Redis call is synchronous, so it runs off the event loop in a dedicated
    pool, under a deadline, and a failure trips a short cooldown. All three matter: the
    limiter fails open, but only *after* the client's socket timeout, so without the
    deadline the first request of every cooldown window would stall for seconds, and
    without the cooldown every request would. A cache outage must not become an API
    outage.

    Per-route budgets stack on top of this one. ``auth.py`` and ``assistant.py`` already
    declare their own tighter ``Depends(rate_limit(...))``.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        limit: int,
        window: int = RATE_LIMIT_WINDOW_SECONDS,
        cooldown: float = RATE_LIMIT_COOLDOWN_SECONDS,
        check_timeout: float = RATE_LIMIT_CHECK_TIMEOUT_SECONDS,
    ) -> None:
        self.app = app
        self.limit = limit
        self.window = window
        self.cooldown = cooldown
        self.check_timeout = check_timeout
        self.exempt_paths = _mounted(RATE_LIMIT_EXEMPT_ROUTES, RATE_LIMIT_EXEMPT_ROOT_PATHS)
        self._disabled_until = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Consume one unit of the caller's budget, or answer 429."""
        if scope["type"] != "http" or self.limit <= 0:
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET"))
        # OPTIONS is CORS preflight, answered by CORSMiddleware above us for cross-origin
        # calls; charging it would halve every browser client's real budget.
        if method == "OPTIONS" or _matches(path, self.exempt_paths):
            await self.app(scope, receive, send)
            return

        if time.monotonic() < self._disabled_until:
            # Cooling down after a Redis failure. The budget is not enforced, but the
            # ``X-RateLimit-*`` headers documented in docs/api.md are still emitted --
            # a client that suddenly stops seeing them cannot tell "no limit applies"
            # from "the header was dropped", and would have to guess.
            outcome = self._open_budget()
        else:
            outcome = await self._check(f"{_client_key(scope)}:http")
            if outcome.degraded:
                self._disabled_until = time.monotonic() + self.cooldown
                logger.warning(
                    "rate_limit_paused",
                    reason="backend_unavailable",
                    cooldown_seconds=self.cooldown,
                )

        headers = outcome.headers()
        if not outcome.allowed:
            response = _error_response(
                code="rate_limited",
                message=(
                    f"Rate limit of {self.limit} requests per {self.window}s exceeded. "
                    "Please retry later."
                ),
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                details={"limit": self.limit, "retry_after": outcome.retry_after},
                request_id=str(scope.get("state", {}).get("request_id") or "") or None,
                headers=headers,
            )
            await response(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                for name, value in headers.items():
                    mutable[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)

    async def _check(self, key: str) -> RateLimitStatus:
        """Consume one unit from ``key``'s window, under a deadline, off the event loop.

        A check that overruns :attr:`check_timeout` is abandoned rather than awaited: the
        worker thread finishes on its own when the Redis client's socket finally gives
        up, and in the meantime the request proceeds on an unenforced budget. That is the
        fail-open contract ``app.core.rate_limit`` already declares, applied to latency as
        well as to errors.
        """
        future: Future[RateLimitStatus] | None = None
        try:
            limiter = get_rate_limiter()
            future = _LIMITER_POOL.submit(limiter.check, key, self.limit, self.window)
            return await asyncio.wait_for(asyncio.wrap_future(future), self.check_timeout)
        except TimeoutError:
            logger.warning("rate_limit_check_timeout", timeout_seconds=self.check_timeout)
        except Exception as exc:  # RateLimiter.check swallows its own; this is the rest
            logger.warning("rate_limit_check_failed", error=str(exc))
        if future is not None:
            future.cancel()
        return self._open_budget()

    def _open_budget(self) -> RateLimitStatus:
        """An allowing status describing a full, unenforced budget."""
        return RateLimitStatus(
            allowed=True,
            remaining=self.limit,
            reset_at=datetime.fromtimestamp(time.time() + self.window, tz=UTC),
            limit=self.limit,
            degraded=True,
        )


class ServerErrorEnvelopeMiddleware:
    """Turn an unhandled exception into the standard 500 envelope, *inside* CORS.

    Starlette's own ``ServerErrorMiddleware`` is installed **outside** every user
    middleware, so a 500 it renders never passes back through ``CORSMiddleware`` and
    arrives at the browser with no ``Access-Control-Allow-Origin`` header. The browser
    then reports an opaque network failure and the dashboard cannot show the user what
    actually went wrong -- the one response where that matters most.

    Placing this innermost fixes that: the 500 is produced below CORS, gzip, the limiter,
    the metrics and the access log, so it is decorated, counted and logged exactly like
    any other response.

    The exception is **not** re-raised. :func:`unhandled_exception_handler` has already
    logged it with its traceback and correlation id, which is the observability path this
    application actually uses; re-raising would only duplicate that traceback through
    uvicorn. If the response has already started, there is nothing valid left to send and
    the exception is re-raised for ``ServerErrorMiddleware`` to abort the connection.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the application, converting any escape into a sanitised 500."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_tracking_start(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_tracking_start)
        except Exception as exc:
            if started:
                raise
            response = await unhandled_exception_handler(Request(scope, receive), exc)
            await response(scope, receive, send)


class _SelectiveGZipResponder(GZipResponder):
    """A :class:`~starlette.middleware.gzip.GZipResponder` that skips some media types.

    The base class already has a pass-through path for responses that set their own
    ``Content-Encoding``; declaring the response pre-encoded is how this reuses it
    without duplicating Starlette's compression logic.
    """

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int,
        compresslevel: int,
        excluded_media_types: frozenset[str],
    ) -> None:
        super().__init__(app, minimum_size, compresslevel=compresslevel)
        self._excluded_media_types = excluded_media_types

    async def send_with_gzip(self, message: Message) -> None:
        """Divert excluded media types onto the responder's pass-through path."""
        if message["type"] == "http.response.start" and not self.started:
            media_type = Headers(raw=message["headers"]).get("content-type", "")
            if media_type.split(";", 1)[0].strip().lower() in self._excluded_media_types:
                self.initial_message = message
                self.content_encoding_set = True
                return
        await super().send_with_gzip(message)


class SelectiveGZipMiddleware(GZipMiddleware):
    """GZip, except for streaming media types.

    Identical to :class:`~starlette.middleware.gzip.GZipMiddleware` apart from
    ``excluded_media_types``. See :data:`NON_COMPRESSIBLE_MEDIA_TYPES` for why
    ``text/event-stream`` has to be on that list.
    """

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int = GZIP_MINIMUM_SIZE,
        compresslevel: int = GZIP_COMPRESS_LEVEL,
        excluded_media_types: frozenset[str] = NON_COMPRESSIBLE_MEDIA_TYPES,
    ) -> None:
        super().__init__(app, minimum_size=minimum_size, compresslevel=compresslevel)
        self.excluded_media_types = frozenset(item.lower() for item in excluded_media_types)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Compress the response unless the client or the media type says otherwise."""
        if scope["type"] == "http" and "gzip" in Headers(scope=scope).get("accept-encoding", ""):
            responder = _SelectiveGZipResponder(
                self.app,
                self.minimum_size,
                self.compresslevel,
                self.excluded_media_types,
            )
            await responder(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _cors_middleware() -> Middleware | None:
    """Build the CORS middleware from settings, or ``None`` when no origin is allowed.

    ``allow_origins=["*"]`` and ``allow_credentials=True`` are mutually exclusive: the
    combination is rejected by every browser, and Starlette silently drops the wildcard
    when credentials are on, so a deployment that configured both would get *no* working
    CORS at all. If ``CORS_ORIGINS`` contains ``*`` this turns credentials off and says so
    in the log, rather than shipping a configuration that cannot work.
    """
    origins = [origin for origin in settings.cors_origins if origin]
    if not origins:
        logger.info("cors_disabled", reason="no_origins_configured")
        return None

    wildcard = "*" in origins
    if wildcard:
        logger.warning(
            "cors_wildcard_configured",
            detail="credentials disabled; browsers reject '*' together with credentials",
        )

    return Middleware(
        CORSMiddleware,
        allow_origins=["*"] if wildcard else origins,
        allow_credentials=not wildcard,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS", "HEAD"],
        allow_headers=[
            "Accept",
            "Accept-Language",
            "Authorization",
            "Content-Language",
            "Content-Type",
            "If-None-Match",
            REQUEST_ID_HEADER,
            "X-Requested-With",
        ],
        expose_headers=[
            REQUEST_ID_HEADER,
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "Retry-After",
            "ETag",
        ],
        max_age=600,
    )


def _build_middleware() -> list[Middleware]:
    """Assemble the middleware stack, **outermost first**.

    The list is passed to ``FastAPI(middleware=...)`` rather than built with
    ``add_middleware()`` precisely so it reads in execution order;
    ``add_middleware`` prepends, so the same stack written that way has to be read
    bottom-up.

    1. **Request context** -- binds ``request_id`` before anything can log, clears it
       after everything has. Everything below depends on it being outermost.
    2. **Access log** -- reports the duration the client actually experienced, which
       means it must enclose the work rather than sit next to it.
    3. **Prometheus** -- same reasoning, one layer in, so the histogram is not skewed by
       the cost of serialising a log line.
    4. **CORS** -- must enclose the rate limiter and the routes so that *error* responses
       (429, 401, 500) carry ``Access-Control-Allow-Origin`` too. It also answers
       preflights itself, which is why they never reach the limiter.
    5. **GZip** -- inside CORS (headers are added after compression, on the way out) and
       outside the router, so route responses are compressed while ``text/event-stream``
       is left alone.
    6. **Rate limit** -- so a throttled request is still counted, logged and
       CORS-decorated, and so the limiter never fires for a preflight.
    7. **Server-error envelope** -- innermost, because a 500 has to be produced *below*
       CORS to come back out through it. See
       :class:`ServerErrorEnvelopeMiddleware`.

    Starlette wraps the whole list in ``ServerErrorMiddleware`` (outside 1) and
    ``ExceptionMiddleware`` (inside 7); that is why the catch-all 500 handler reads its
    correlation id from the ASGI scope rather than from the logging context.
    """
    stack: list[Middleware] = [
        Middleware(RequestContextMiddleware),
        Middleware(AccessLogMiddleware),
    ]
    if settings.prometheus_enabled:
        stack.append(Middleware(PrometheusMiddleware))

    cors = _cors_middleware()
    if cors is not None:
        stack.append(cors)

    stack.append(Middleware(SelectiveGZipMiddleware))

    if settings.rate_limit_per_minute > 0:
        stack.append(
            Middleware(
                RateLimitMiddleware,
                limit=settings.rate_limit_per_minute,
                window=RATE_LIMIT_WINDOW_SECONDS,
            )
        )

    stack.append(Middleware(ServerErrorEnvelopeMiddleware))
    return stack


# ======================================================================================
# Configuration snapshot
# ======================================================================================


def _mask_url_credentials(url: str) -> str:
    """Replace the password in a URL's userinfo, keeping everything else readable.

    ``postgresql+psycopg://codelens:hunter2@db:5432/codelens`` becomes
    ``postgresql+psycopg://codelens:***redacted***@db:5432/codelens`` -- the host, port,
    database and query string all survive, because those are what an operator is reading
    the log line to check.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    if not parts.password:
        return url
    userinfo = f"{parts.username or ''}:{REDACTED}"
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, f"{userinfo}@{host}", parts.path, parts.query, parts.fragment))


def _is_secret_field(name: str) -> bool:
    """True when a settings field name marks its value as a secret."""
    if name.endswith(SECRET_NAME_EXEMPT_SUFFIXES):
        return False
    return any(marker in name for marker in SECRET_NAME_MARKERS)


def redacted_settings() -> dict[str, Any]:
    """Return every setting with secrets replaced and URL passwords masked.

    Configured-but-secret values become ``***redacted***``; values that are *absent* stay
    ``None`` or ``""``. That distinction is the whole point of logging this: "the key is
    set and I am not showing it" and "there is no key" are different diagnoses, and a
    blanket redaction would make them indistinguishable.
    """
    snapshot: dict[str, Any] = {}
    for name, value in settings.model_dump().items():
        if value is None or value == "":
            snapshot[name] = value
        elif isinstance(value, str) and _is_secret_field(name):
            snapshot[name] = REDACTED
        elif isinstance(value, str) and "://" in value:
            snapshot[name] = _mask_url_credentials(value)
        else:
            snapshot[name] = value
    return snapshot


def _openapi_servers() -> list[dict[str, str]]:
    """Servers advertised in the OpenAPI document.

    A relative ``/`` always works and never bakes an environment into the schema. A second
    absolute entry is derived from ``GITHUB_OAUTH_REDIRECT_URI`` when it is set, because
    that setting already names this API's public origin -- build-contract section 13.1
    forbids hardcoding a host, and this keeps the derivation configuration-driven.
    """
    servers: list[dict[str, str]] = [
        {"url": "/", "description": "This deployment, relative to the host serving this document"}
    ]
    raw = settings.github_oauth_redirect_uri
    if raw:
        try:
            parts = urlsplit(raw)
        except ValueError:  # pragma: no cover - defensive
            return servers
        if parts.scheme and parts.netloc:
            servers.append(
                {
                    "url": f"{parts.scheme}://{parts.netloc}",
                    "description": "Public API origin (from GITHUB_OAUTH_REDIRECT_URI)",
                }
            )
    return servers


# ======================================================================================
# Lifespan
# ======================================================================================


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Start and stop the process without ever touching the network.

    **Nothing here may connect to anything.** ``docker-compose.yml`` declares ``worker``
    and ``beat`` with ``depends_on: {api: {condition: service_healthy}}``, so an API that
    refused to start -- or that hung -- because PostgreSQL, Redis or Qdrant was down would
    take the workers with it and deadlock the stack. The engine, the Redis client and the
    Qdrant client are all lazy by construction; this function keeps them that way and
    leaves reporting on them to ``GET /health/ready``.

    Startup configures logging, starts optional OpenTelemetry, and logs the resolved
    configuration with every secret redacted. Shutdown flushes traces and closes the
    connection pools, each step isolated so one failure cannot mask the next.
    """
    configure_logging()
    logger.info(
        "application_starting",
        version=__version__,
        environment=settings.environment,
        api_v1_prefix=settings.api_v1_prefix,
        compat_prefix=COMPAT_API_PREFIX,
        route_count=sum(1 for route in application.routes if hasattr(route, "methods")),
    )
    logger.info("configuration_resolved", config=redacted_settings())
    logger.info(
        "optional_dependencies",
        qdrant_configured=settings.qdrant_configured,
        github_app_configured=settings.github_app_configured,
        github_oauth_configured=settings.github_oauth_configured,
        github_webhooks_configured=settings.github_webhooks_configured,
        llm_provider=settings.llm_provider,
        embedding_provider=settings.embedding_provider,
        detail=(
            "Absent optional dependencies degrade behaviour but never block startup; "
            "see GET /health/ready."
        ),
    )
    setup_telemetry(application)

    try:
        yield
    finally:
        logger.info("application_stopping")
        for step, shutdown in (
            ("telemetry", shutdown_telemetry),
            ("clients", close_clients),
            ("database", dispose_engine),
        ):
            try:
                shutdown()
            except Exception as exc:  # pragma: no cover - shutdown is always best effort
                logger.warning("shutdown_step_failed", step=step, error=str(exc))
        logger.info("application_stopped")


# ======================================================================================
# Root-level endpoints
# ======================================================================================


def metrics_endpoint() -> Response:
    """Render the Prometheus exposition for this process.

    Requires: no authentication. Mounted at the application **root**, outside
    ``settings.api_v1_prefix``, because ``infrastructure/monitoring/prometheus.yml``
    scrapes ``api:8000/metrics`` and nginx proxies ``= /metrics`` straight through.

    Declared ``def`` rather than ``async def``: rendering the registry is synchronous CPU
    work that grows with the number of time series, so Starlette runs it in the threadpool
    instead of stalling the event loop mid-scrape. It holds no database session.

    Returns:
        The exposition in Prometheus text format.

    Raises:
        HTTPException: 404 when ``PROMETHEUS_ENABLED=false``. This is an HTTP-level
            concern -- the endpoint does not exist in that configuration -- not a domain
            error, which is why it is not a ``CodeLensError``.
    """
    if not settings.prometheus_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Metrics are disabled (PROMETHEUS_ENABLED=false).",
        )
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)


# ======================================================================================
# Application factory
# ======================================================================================


def _register_exception_handlers(application: FastAPI) -> None:
    """Register the four handlers that give every failure one shape.

    Starlette splits these internally: ``Exception`` goes to ``ServerErrorMiddleware``
    (outside all user middleware) and the other three to ``ExceptionMiddleware`` (inside
    them). In practice unhandled route exceptions are intercepted earlier, by
    :class:`ServerErrorEnvelopeMiddleware`; the ``Exception`` registration remains as the
    backstop for anything the outer middleware themselves raise, and is the reason the
    catch-all reads its correlation id from the ASGI scope rather than the log context.
    """
    application.add_exception_handler(CodeLensError, codelens_error_handler)
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)
    application.add_exception_handler(Exception, unhandled_exception_handler)


def _openapi_document(request: Request) -> JSONResponse:
    """Return the generated OpenAPI document.

    FastAPI serves the schema at the root (``/openapi.json``, which is what ``/docs`` and
    ``/redoc`` fetch). This handler re-serves the *same* document under each API mount so
    a client that only knows the documented base URL -- ``/api/v1`` -- can discover it
    without special-casing the root. The document is generated once by FastAPI and cached
    on the application, so the alias costs nothing after the first call.

    Requires no permission: the schema is public, exactly as ``/docs`` is.
    """
    return JSONResponse(request.app.openapi())


def _register_routes(application: FastAPI) -> None:
    """Mount the API router twice, the probes a third time, and ``/metrics`` at the root.

    * ``settings.api_v1_prefix`` (``/api/v1``) -- the documented, versioned mount.
    * ``/api`` -- the compatibility mount build-contract section 5 requires, hidden from
      the schema so the OpenAPI document lists each operation exactly once.
    * ``/health`` and ``/health/ready`` at the root -- the image ``HEALTHCHECK`` and the
      compose healthcheck both curl ``http://127.0.0.1:8000/health``, and nginx proxies
      ``location /health``. Without this mount the container never reports healthy and
      ``worker``/``beat``, which wait on ``api: service_healthy``, never start.
    * ``/metrics`` at the root -- Prometheus scrapes ``api:8000/metrics``.
    * ``/openapi.json`` under each API mount -- an alias for the root document, so
      ``GET {base_url}/openapi.json`` works for a client that only knows ``/api/v1``.
    """
    application.include_router(api_router, prefix=settings.api_v1_prefix)

    if settings.api_v1_prefix != COMPAT_API_PREFIX:
        application.include_router(
            api_router,
            prefix=COMPAT_API_PREFIX,
            include_in_schema=False,
        )

    application.include_router(
        health_routes.router,
        tags=[TAG_HEALTH],
        include_in_schema=False,
    )

    application.add_api_route(
        "/metrics",
        metrics_endpoint,
        methods=["GET"],
        name="metrics",
        summary="Prometheus metrics",
        response_class=Response,
        include_in_schema=False,
    )

    for prefix in dict.fromkeys((settings.api_v1_prefix, COMPAT_API_PREFIX)):
        application.add_api_route(
            f"{prefix}/openapi.json",
            _openapi_document,
            methods=["GET"],
            name=f"openapi_schema_{prefix.strip('/').replace('/', '_')}",
            summary="OpenAPI schema",
            response_class=JSONResponse,
            include_in_schema=False,
        )


def create_app() -> FastAPI:
    """Build the CodeLens ASGI application.

    A factory rather than a bare module-level constructor so tests can build an isolated
    instance (with patched settings) without re-importing the module, while
    ``uvicorn app.main:app`` still gets the singleton it expects.

    Returns:
        The configured :class:`~fastapi.FastAPI` application.
    """
    configure_logging()

    application = FastAPI(
        title=settings.app_name,
        version=__version__,
        summary="Pull-request risk analysis and code intelligence for GitHub repositories.",
        description=API_DESCRIPTION,
        openapi_tags=OPENAPI_TAGS,
        servers=_openapi_servers(),
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        swagger_ui_parameters={
            "docExpansion": "none",
            "defaultModelsExpandDepth": 0,
            "displayRequestDuration": True,
            "persistAuthorization": True,
            "tryItOutEnabled": True,
        },
        responses=DEFAULT_ERROR_RESPONSES,
        middleware=_build_middleware(),
        lifespan=lifespan,
        # Never True. Starlette's ServerErrorMiddleware returns an interactive traceback
        # page in debug mode *instead of* calling unhandled_exception_handler, which would
        # leak source, locals and SQL to whoever tripped the bug. settings.debug still
        # drives SQL echo in app.core.db, where it is safe.
        debug=False,
    )

    _register_exception_handlers(application)
    _register_routes(application)
    return application


#: The ASGI application. ``backend/Dockerfile`` and ``docker-compose.yml`` both run
#: ``uvicorn app.main:app``; this name is part of the deployment contract.
app: FastAPI = create_app()
