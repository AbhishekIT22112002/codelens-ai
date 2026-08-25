"""Liveness and readiness probes.

Two endpoints with deliberately different costs, and the difference matters
operationally:

``GET /health`` — **liveness.**
    Answers "is this process alive and serving?" and *nothing else*. It performs **no
    database round-trip, no Redis command and no outbound HTTP call**. This is the
    container healthcheck, and ``docker-compose.yml`` declares ``worker`` and ``beat``
    with ``depends_on: {api: {condition: service_healthy}}``. If this endpoint ever
    touched PostgreSQL, a slow or restarting database would fail the API's healthcheck,
    which would in turn stop the workers from starting — turning a degraded database
    into a *completely* dead stack. Docker would also keep restarting a perfectly
    healthy API container. **Do not add a dependency check here.** Put it in
    ``/health/ready``, which exists precisely for that.

``GET /health/ready`` — **readiness.**
    Probes every backing service and reports each one individually. Failures are
    reported, never raised: one hung dependency must not hang the probe, so each check
    runs in a worker thread with its own :data:`PROBE_TIMEOUT_SECONDS` deadline and a
    timed-out probe is recorded as ``unavailable`` rather than being waited on.

Required vs optional follows build-contract section 15. PostgreSQL and Redis are
required (nothing works without them) and so is the analyzer package (no indexing and
no pull-request analysis without a parser). Qdrant and the LLM provider are optional by
design: vector search falls back to keyword search and the LLM falls back to the
deterministic mock provider, so their absence degrades the answer rather than breaking
it.

``GET /metrics`` is **not** here. Prometheus text is mounted at the application root in
``app.main``, outside ``settings.api_v1_prefix``.
"""

from __future__ import annotations

import concurrent.futures
import importlib
import time
from collections.abc import Callable
from typing import Final

from fastapi import APIRouter, Response, status

from app import __version__
from app.core.config import settings
from app.core.db import check_database
from app.core.deps import check_qdrant, check_redis
from app.core.logging import get_logger
from app.schemas.health import (
    ComponentHealth,
    ComponentStatus,
    HealthResponse,
    ReadinessResponse,
)

__all__ = ["PROBE_TIMEOUT_SECONDS", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Per-component deadline. Short on purpose: a readiness probe that waits 30s on a hung
#: Qdrant is itself an outage, because orchestrators time the probe out and cycle the pod.
PROBE_TIMEOUT_SECONDS: Final[float] = 2.5

#: Wall-clock reference for ``uptime_seconds``. ``monotonic`` rather than ``time()`` so a
#: clock adjustment cannot make the reported uptime jump or go negative.
_PROCESS_STARTED_AT: Final[float] = time.monotonic()

#: Probes run off the request thread so a blocked one can be abandoned. The pool is
#: module-level (not per request) so a readiness poll every few seconds does not churn
#: threads, and it is deliberately wider than the number of probes: if one dependency
#: wedges and keeps its worker forever, the remaining probes still have somewhere to run.
#: ``shutdown`` is never called — the pool lives for the life of the process.
_PROBE_POOL: Final[concurrent.futures.ThreadPoolExecutor] = concurrent.futures.ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="health-probe"
)

#: A probe returns ``(status, detail)``. It must not raise; the runner catches anyway.
ProbeResult = tuple[ComponentStatus, str | None]
Probe = Callable[[], ProbeResult]


# ================================================================== liveness ==


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness probe",
    responses={200: {"description": "The process is alive and serving requests."}},
)
async def health() -> HealthResponse:
    """Report that this API process is alive.

    Requires: no authentication — this is an infrastructure probe, and a probe that
    needs a credential is a probe that fails during a credential outage.

    Deliberately touches **nothing**: no database, no Redis, no network. It answers
    "is this process alive?", which is the only question a liveness probe may ask.
    Container orchestration depends on it (``worker`` and ``beat`` wait for
    ``api: service_healthy``), so making it depend on PostgreSQL would let a slow
    database take down the entire stack. Dependency status belongs in
    ``GET /health/ready``.

    Declared ``async def`` because it holds no session and does no blocking work: it
    answers from the event loop with no threadpool hop, which is exactly what a probe
    hit every few seconds should cost. It also means a wedged event loop shows up as a
    failed liveness check rather than being masked by a threadpool.

    Returns:
        The application name's status, version, environment and process uptime.
    """
    return HealthResponse(
        status="ok",
        version=__version__,
        environment=settings.environment,
        uptime_seconds=round(time.monotonic() - _PROCESS_STARTED_AT, 3),
    )


# ================================================================= readiness ==


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe with per-component status",
    responses={
        200: {"description": "Every required component answered (`ok` or `degraded`)."},
        503: {"description": "A required component is unavailable; do not route traffic here."},
    },
)
def readiness(response: Response) -> ReadinessResponse:
    """Probe every backing service and report each one separately.

    Requires: no authentication — same reasoning as ``GET /health``.

    Components probed: **postgres** and **redis** (required), the **analyzer** package
    import (required — without it nothing can be parsed), **qdrant** and the **llm**
    provider (optional; build-contract section 15 makes both degrade rather than fail).

    Aggregation rule, matching :class:`~app.schemas.health.ReadinessResponse`:

    * every component ``ok``                → ``status="ok"``, **HTTP 200**
    * only optional components unhealthy    → ``status="degraded"``, **HTTP 200**
    * any required component unhealthy      → ``status="error"``, **HTTP 503**

    The 503 is what makes this usable as a Kubernetes ``readinessProbe``: a pod that
    cannot reach its database should stop receiving traffic. Nothing here raises — the
    body is always a complete :class:`ReadinessResponse`, only the status line changes.

    Declared ``def`` (threadpool) because the probes are blocking synchronous calls into
    the database driver, Redis and Qdrant. It holds no ``Session``: ``check_database``
    opens and closes its own connection, so a hung probe cannot pin a pooled session.

    Returns:
        Per-component status, latency and detail, plus the aggregate status.
    """
    components = _probe_all()
    overall = _aggregate(components)

    if overall == "error":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        logger.warning(
            "readiness_not_ready",
            components={item.name: item.status for item in components},
        )

    return ReadinessResponse(status=overall, components=components)


# =================================================================== probing ==


def _probe_all() -> list[ComponentHealth]:
    """Run every probe concurrently under a shared deadline.

    Returns:
        One :class:`~app.schemas.health.ComponentHealth` per component, in a stable
        order so the response is diffable between polls.
    """
    specs: tuple[tuple[str, Probe, bool], ...] = (
        ("postgres", _probe_postgres, True),
        ("redis", _probe_redis, True),
        ("analyzer", _probe_analyzer, True),
        ("qdrant", _probe_qdrant, False),
        ("llm", _probe_llm, False),
    )

    started = time.perf_counter()
    futures = {name: _PROBE_POOL.submit(_timed, probe) for name, probe, _ in specs}

    results: list[ComponentHealth] = []
    for name, _, required in specs:
        # One shared deadline rather than one per probe: five probes that each take
        # PROBE_TIMEOUT_SECONDS must not add up to five times the budget.
        remaining = PROBE_TIMEOUT_SECONDS - (time.perf_counter() - started)
        results.append(_collect(name, futures[name], required=required, timeout=remaining))
    return results


def _timed(probe: Probe) -> tuple[ComponentStatus, str | None, float]:
    """Run one probe in a worker thread, measuring it and swallowing every failure.

    Args:
        probe: The check to run.

    Returns:
        ``(status, detail, latency_ms)``. An unexpected exception becomes ``"error"``
        with the exception type in ``detail`` — never a traceback and never a message
        that might quote a connection string.
    """
    started = time.perf_counter()
    try:
        component_status, detail = probe()
    except Exception as exc:  # noqa: BLE001 - a probe must never raise out of here
        logger.warning("health_probe_failed", error_type=type(exc).__name__)
        return "error", f"probe raised {type(exc).__name__}", _elapsed_ms(started)
    return component_status, detail, _elapsed_ms(started)


def _collect(
    name: str,
    future: concurrent.futures.Future[tuple[ComponentStatus, str | None, float]],
    *,
    required: bool,
    timeout: float,
) -> ComponentHealth:
    """Turn a probe future into a component result, treating a timeout as unavailable.

    A timed-out future is **not** waited on and **not** cancelled-and-joined: the worker
    thread may be blocked inside a socket read that no signal will interrupt, and the
    point of the deadline is that the probe returns anyway. The thread is reclaimed when
    its socket timeout finally fires.

    Args:
        name: Component name.
        future: The submitted probe.
        required: Whether a failure here means "not ready" rather than "degraded".
        timeout: Seconds still left in the shared budget; values <= 0 mean "already up".

    Returns:
        The component's health.
    """
    try:
        component_status, detail, latency_ms = future.result(timeout=max(timeout, 0.0))
    except concurrent.futures.TimeoutError:
        logger.warning("health_probe_timeout", component=name, timeout=PROBE_TIMEOUT_SECONDS)
        return ComponentHealth(
            name=name,
            status="unavailable",
            latency_ms=round(PROBE_TIMEOUT_SECONDS * 1000, 2),
            detail=f"did not answer within {PROBE_TIMEOUT_SECONDS:g}s",
            required=required,
        )
    return ComponentHealth(
        name=name,
        status=component_status,
        latency_ms=round(latency_ms, 2),
        detail=detail,
        required=required,
    )


def _aggregate(components: list[ComponentHealth]) -> ComponentStatus:
    """Reduce per-component results to one overall status.

    Args:
        components: The probe results.

    Returns:
        ``"error"`` when any required component is unhealthy, ``"degraded"`` when only
        optional ones are, otherwise ``"ok"``.
    """
    if any(item.required and item.status != "ok" for item in components):
        return "error"
    if any(item.status != "ok" for item in components):
        return "degraded"
    return "ok"


def _elapsed_ms(started: float) -> float:
    """Milliseconds elapsed since a :func:`time.perf_counter` reading."""
    return (time.perf_counter() - started) * 1000.0


# ==================================================================== probes ==


def _probe_postgres() -> ProbeResult:
    """Check that the database answers ``SELECT 1``.

    Uses :func:`app.core.db.check_database`, which opens and closes its own connection
    and never raises.
    """
    if check_database():
        return "ok", None
    return "unavailable", "SELECT 1 failed; check DATABASE_URL and the database's health"


def _probe_redis() -> ProbeResult:
    """Check that Redis answers ``PING``.

    Redis is required: it is the Celery broker, the job lock and the installation-token
    cache, so losing it stops every analysis even though reads keep working.
    """
    if check_redis():
        return "ok", None
    return "unavailable", "PING failed; the Celery broker and job locks are unavailable"


def _probe_qdrant() -> ProbeResult:
    """Check the vector store, which is optional (build-contract section 15).

    An unset ``QDRANT_URL`` is a supported configuration, not a fault: retrieval falls
    back to symbol and keyword search. It is still reported as ``degraded`` so an
    operator who *meant* to configure it can see that they have not.
    """
    if not settings.qdrant_configured:
        return "degraded", "QDRANT_URL is not set; semantic search falls back to keyword search"
    if check_qdrant():
        return "ok", None
    return "unavailable", "configured but unreachable; semantic search falls back to keyword search"


def _probe_llm() -> ProbeResult:
    """Report the LLM provider's configuration without calling the model.

    Deliberately makes **no** completion request: a readiness probe polled every few
    seconds must not spend tokens, must not pay a cold-start on a local Ollama model,
    and must not take the multi-second latency of a hosted provider into the deadline.
    Configuration and reachability-by-construction are what this reports.

    ``get_llm_provider`` never raises — an unknown name or a missing key yields
    :class:`~app.services.ai.llm.MockLLMProvider` — so a provider that silently
    downgraded to the mock is surfaced here as ``degraded`` rather than passing as ok.
    """
    from app.services.ai.llm import get_llm_provider

    configured = (settings.llm_provider or "mock").strip().lower()
    provider = get_llm_provider()
    name = str(getattr(provider, "name", configured))
    model = str(getattr(provider, "model", settings.llm_model))

    if not bool(getattr(provider, "available", True)):
        return "degraded", f"provider {name!r} is not fully configured; falling back to mock"
    if name == "mock" and configured != "mock":
        return "degraded", f"provider {configured!r} could not be constructed; using mock"
    return "ok", f"provider={name} model={model}"


def _probe_analyzer() -> ProbeResult:
    """Check that the ``codelens_analyzer`` package can be imported.

    The analyzer is a sibling package installed into the image, not a backend module,
    so "the API starts but nothing can be parsed" is a real and otherwise silent failure
    mode — it only shows up when the first indexing job dies. Required, because without
    it neither indexing nor pull-request analysis can run.
    """
    try:
        module = importlib.import_module("codelens_analyzer")
    except ImportError as exc:
        return "unavailable", f"codelens_analyzer is not importable ({type(exc).__name__})"
    version = str(getattr(module, "__version__", "unknown"))
    return "ok", f"codelens_analyzer {version}"
