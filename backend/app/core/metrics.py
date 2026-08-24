"""Prometheus instrumentation.

All collectors use the ``codelens_`` prefix, ``_total`` on counters and ``_seconds`` on
latency histograms, so they can be scraped and graphed with a single naming convention.
``GET /metrics`` (mounted in ``app/main.py`` without the API prefix) renders
:func:`render_metrics`.

Collectors are created through :func:`_get_or_create`, which tolerates the module being
imported twice (``importlib.reload`` in tests, ``--reload`` in uvicorn) instead of
raising ``Duplicated timeseries``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final, TypeVar

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

__all__ = [
    "ANALYSIS_DURATION",
    "EMBEDDING_LATENCY",
    "FILES_PROCESSED",
    "FINDINGS_EMITTED",
    "HTTP_REQUESTS",
    "HTTP_REQUEST_DURATION",
    "JOBS_IN_FLIGHT",
    "LLM_COST",
    "LLM_LATENCY",
    "LLM_TOKENS",
    "PARSE_ERRORS",
    "QUEUE_LATENCY",
    "WORKER_FAILURES",
    "observe",
    "record_finding",
    "record_http_request",
    "record_llm_usage",
    "render_metrics",
]

CollectorT = TypeVar("CollectorT", Counter, Gauge, Histogram)

#: Buckets tuned for the analysis pipeline (sub-second to ~15 minutes).
DURATION_BUCKETS: Final[tuple[float, ...]] = (
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    900.0,
)
#: Buckets for queue wait time.
LATENCY_BUCKETS: Final[tuple[float, ...]] = (
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    300.0,
)
#: Buckets for fast in-process work (embedding a batch, serving an HTTP request).
FAST_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
#: Buckets for LLM round trips.
LLM_BUCKETS: Final[tuple[float, ...]] = (
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    30.0,
    60.0,
    120.0,
)


def _get_or_create(
    collector_cls: type[CollectorT],
    name: str,
    documentation: str,
    labelnames: tuple[str, ...] = (),
    **kwargs: Any,
) -> CollectorT:
    """Create a collector, or return the existing one if already registered."""
    try:
        return collector_cls(name, documentation, labelnames=labelnames, **kwargs)
    except ValueError:
        existing = REGISTRY._names_to_collectors.get(name)
        if existing is None:
            for suffix in ("_total", "_created", "_sum", "_count"):
                existing = REGISTRY._names_to_collectors.get(f"{name}{suffix}")
                if existing is not None:
                    break
        if existing is None:  # pragma: no cover - should be unreachable
            raise
        return existing  # type: ignore[return-value]


# ------------------------------------------------------------------- analysis ----

ANALYSIS_DURATION: Final[Histogram] = _get_or_create(
    Histogram,
    "codelens_analysis_duration_seconds",
    "End-to-end duration of an analysis job.",
    ("job_type", "status"),
    buckets=DURATION_BUCKETS,
)

QUEUE_LATENCY: Final[Histogram] = _get_or_create(
    Histogram,
    "codelens_queue_latency_seconds",
    "Time a job spent queued before a worker started it.",
    buckets=LATENCY_BUCKETS,
)

FILES_PROCESSED: Final[Counter] = _get_or_create(
    Counter,
    "codelens_files_processed_total",
    "Source files parsed and indexed.",
)

PARSE_ERRORS: Final[Counter] = _get_or_create(
    Counter,
    "codelens_parse_errors_total",
    "Files that failed to parse, by language.",
    ("language",),
)

JOBS_IN_FLIGHT: Final[Gauge] = _get_or_create(
    Gauge,
    "codelens_jobs_in_flight",
    "Analysis jobs currently being processed by a worker.",
)

WORKER_FAILURES: Final[Counter] = _get_or_create(
    Counter,
    "codelens_worker_failures_total",
    "Celery task failures, by task name.",
    ("task",),
)

FINDINGS_EMITTED: Final[Counter] = _get_or_create(
    Counter,
    "codelens_findings_emitted_total",
    "Findings produced, by severity and source.",
    ("severity", "source"),
)

# ------------------------------------------------------------------ ai / llm ----

EMBEDDING_LATENCY: Final[Histogram] = _get_or_create(
    Histogram,
    "codelens_embedding_latency_seconds",
    "Time to embed one batch of code chunks.",
    buckets=FAST_BUCKETS,
)

LLM_LATENCY: Final[Histogram] = _get_or_create(
    Histogram,
    "codelens_llm_latency_seconds",
    "LLM completion round-trip latency, by model.",
    ("model",),
    buckets=LLM_BUCKETS,
)

LLM_TOKENS: Final[Counter] = _get_or_create(
    Counter,
    "codelens_llm_tokens_total",
    "LLM tokens consumed, by model and direction (input/output).",
    ("model", "direction"),
)

LLM_COST: Final[Counter] = _get_or_create(
    Counter,
    "codelens_llm_cost_usd_total",
    "Estimated LLM spend in USD, by model.",
    ("model",),
)

# ----------------------------------------------------------------------- http ----

HTTP_REQUESTS: Final[Counter] = _get_or_create(
    Counter,
    "codelens_http_requests_total",
    "HTTP requests served, by method, route template and status code.",
    ("method", "path", "status"),
)

HTTP_REQUEST_DURATION: Final[Histogram] = _get_or_create(
    Histogram,
    "codelens_http_request_duration_seconds",
    "HTTP request latency, by method and route template.",
    ("method", "path"),
    buckets=FAST_BUCKETS,
)


# ------------------------------------------------------------------- helpers ----


@contextmanager
def observe(histogram: Histogram, **labels: str) -> Iterator[None]:
    """Time the enclosed block and record it on ``histogram``.

    The observation is made even when the block raises, so failed operations still show
    up in latency graphs.

    Args:
        histogram: The histogram to observe.
        **labels: Label values — required if (and only if) the histogram has labels.

    Example::

        with observe(LLM_LATENCY, model=settings.llm_model):
            response = provider.complete(messages)
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        target = histogram.labels(**labels) if labels else histogram
        target.observe(time.perf_counter() - start)


def record_http_request(method: str, path: str, status: int, duration_seconds: float) -> None:
    """Record one served HTTP request (counter + latency histogram)."""
    HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
    HTTP_REQUEST_DURATION.labels(method=method, path=path).observe(duration_seconds)


def record_llm_usage(
    model: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cost_usd: float = 0.0,
) -> None:
    """Record token consumption and estimated spend for one LLM call."""
    if tokens_in:
        LLM_TOKENS.labels(model=model, direction="input").inc(tokens_in)
    if tokens_out:
        LLM_TOKENS.labels(model=model, direction="output").inc(tokens_out)
    if cost_usd:
        LLM_COST.labels(model=model).inc(cost_usd)


def record_finding(severity: str, source: str) -> None:
    """Record one emitted finding."""
    FINDINGS_EMITTED.labels(severity=severity, source=source).inc()


def render_metrics() -> tuple[bytes, str]:
    """Render the metrics exposition.

    Honours ``PROMETHEUS_MULTIPROC_DIR`` so a multi-worker Gunicorn/uvicorn deployment
    aggregates across processes.

    Returns:
        ``(payload, content_type)`` ready to hand to a ``Response``.
    """
    registry: CollectorRegistry = REGISTRY
    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if multiproc_dir:
        try:
            from prometheus_client import multiprocess

            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
        except Exception:  # pragma: no cover - falls back to the default registry
            registry = REGISTRY
    return generate_latest(registry), CONTENT_TYPE_LATEST
