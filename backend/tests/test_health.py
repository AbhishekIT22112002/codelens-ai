"""Probes and metrics: ``GET /health``, ``GET /health/ready`` and ``GET /metrics``.

These three endpoints are the ones the *infrastructure* consumes, so their contract is
with ``docker-compose.yml``, ``backend/Dockerfile``, nginx and Prometheus rather than
with the frontend — and breaking them fails in ways no feature test would catch.

The test that earns its keep hardest is
:func:`test_health_never_touches_the_database`. ``worker`` and ``beat`` declare
``depends_on: {api: {condition: service_healthy}}``, and the image ``HEALTHCHECK`` curls
``http://127.0.0.1:8000/health``. If a future edit ever adds a database round-trip to the
liveness probe, a slow PostgreSQL stops being a degradation and becomes a total outage:
the API never reports healthy, the workers never start, and Docker restarts a perfectly
functional container in a loop. The test makes every path into the database explode and
then asserts the probe still answers 200.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import health as health_module
from app.core import db as db_module
from app.core.db import get_db
from app.main import app
from app.schemas.health import ComponentHealth, HealthResponse, ReadinessResponse

#: The probes are mounted three times: at the root (what the container curls), under the
#: versioned prefix, and under the unversioned compatibility prefix.
HEALTH_PATHS = ("/health", "/api/v1/health", "/api/health")
READY_PATHS = ("/health/ready", "/api/v1/health/ready", "/api/health/ready")

#: Every component ``_probe_all`` reports, and whether its failure means "not ready".
EXPECTED_COMPONENTS = {
    "postgres": True,
    "redis": True,
    "analyzer": True,
    "qdrant": False,
    "llm": False,
}


def _explode(*_args: Any, **_kwargs: Any) -> Any:
    """Stand-in for anything that must not be called during a liveness probe."""
    raise AssertionError("GET /health reached the database")


# ================================================================== liveness ==


def test_health_returns_the_documented_body(client: TestClient) -> None:
    """``GET /health`` answers 200 with a complete :class:`HealthResponse`."""
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert body["version"]
    assert body["uptime_seconds"] >= 0.0

    # The declared response model is the contract, so validate against it rather than
    # spot-checking keys: an added-but-undeclared field would slip past a key check.
    parsed = HealthResponse.model_validate(body)
    assert parsed.status == "ok"
    assert parsed.ts.tzinfo is not None


@pytest.mark.parametrize("path", HEALTH_PATHS)
def test_health_is_mounted_at_the_root_and_under_both_prefixes(
    client: TestClient,
    path: str,
) -> None:
    """The root mount is what the container healthcheck and nginx use; all three exist."""
    response = client.get(path)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_never_touches_the_database(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Liveness stays 200 with every route into PostgreSQL sabotaged.

    Three independent paths are broken at once — the session factory, the request
    dependency, and the engine's own ``connect`` — so the assertion holds no matter how
    a future regression would have reached the database.
    """
    monkeypatch.setattr(db_module, "SessionLocal", _explode)
    monkeypatch.setattr(db_module, "check_database", _explode)
    monkeypatch.setattr(db_module.engine, "connect", _explode)
    app.dependency_overrides[get_db] = _explode

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_needs_no_authentication(client: TestClient) -> None:
    """A probe that needs a credential is a probe that fails during a credential outage."""
    response = client.get("/health", headers={"Authorization": "Bearer not-a-real-token"})

    assert response.status_code == 200


# ================================================================= readiness ==


@pytest.fixture()
def probes_up(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Force both required infrastructure probes to succeed.

    Redis is not guaranteed to be running on the machine executing these tests, and a
    readiness test whose result depends on that is a coin flip. PostgreSQL is genuinely
    up (``db_engine`` skipped the run otherwise), but it is pinned here too so the two
    required components are asserted from a known state.
    """
    monkeypatch.setattr(health_module, "check_database", lambda: True)
    monkeypatch.setattr(health_module, "check_redis", lambda: True)
    yield


def test_readiness_reports_every_component(
    client: TestClient,
    probes_up: None,
) -> None:
    """``GET /health/ready`` lists all five components with their required flag."""
    response = client.get("/health/ready")

    assert response.status_code == 200
    parsed = ReadinessResponse.model_validate(response.json())

    reported = {component.name: component for component in parsed.components}
    assert set(reported) == set(EXPECTED_COMPONENTS)
    for name, required in EXPECTED_COMPONENTS.items():
        component: ComponentHealth = reported[name]
        assert component.required is required, name
        assert component.status in {"ok", "degraded", "unavailable", "error"}, name
        assert component.latency_ms is not None and component.latency_ms >= 0.0, name


def test_readiness_degrades_to_200_when_only_optional_components_are_down(
    client: TestClient,
    probes_up: None,
) -> None:
    """An unconfigured Qdrant degrades the answer but must not take the pod out of rotation.

    ``QDRANT_URL`` is unset for the whole suite, which is a *supported* configuration
    (build-contract section 15: semantic search falls back to keyword search). The
    aggregate must therefore be ``degraded`` — not ``error`` — and the status line 200.
    """
    response = client.get("/health/ready")

    assert response.status_code == 200
    parsed = ReadinessResponse.model_validate(response.json())
    assert parsed.status == "degraded"

    qdrant = next(item for item in parsed.components if item.name == "qdrant")
    assert qdrant.required is False
    assert qdrant.status == "degraded"
    assert "QDRANT_URL" in (qdrant.detail or "")

    # The LLM provider is the offline mock, which is a fully supported configuration.
    llm = next(item for item in parsed.components if item.name == "llm")
    assert llm.status == "ok"
    assert "provider=mock" in (llm.detail or "")


def test_readiness_returns_503_when_a_required_component_is_down(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database that cannot answer ``SELECT 1`` means "do not route traffic here"."""
    monkeypatch.setattr(health_module, "check_database", lambda: False)
    monkeypatch.setattr(health_module, "check_redis", lambda: True)

    response = client.get("/health/ready")

    assert response.status_code == 503
    parsed = ReadinessResponse.model_validate(response.json())
    assert parsed.status == "error"

    postgres = next(item for item in parsed.components if item.name == "postgres")
    assert postgres.required is True
    assert postgres.status == "unavailable"
    assert "DATABASE_URL" in (postgres.detail or "")


def test_readiness_never_raises_when_a_probe_explodes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe that throws is reported as an error component, never as a traceback.

    The detail names the exception *type* only: a probe message that quoted the exception
    text could echo a connection string, password and all, into an unauthenticated
    response.
    """

    def _boom() -> bool:
        raise RuntimeError("postgres://codelens:hunter2@db:5432/codelens is unreachable")

    monkeypatch.setattr(health_module, "check_redis", _boom)
    monkeypatch.setattr(health_module, "check_database", lambda: True)

    response = client.get("/health/ready")

    assert response.status_code == 503
    parsed = ReadinessResponse.model_validate(response.json())
    redis_component = next(item for item in parsed.components if item.name == "redis")
    assert redis_component.status == "error"
    assert redis_component.detail == "probe raised RuntimeError"
    assert "hunter2" not in response.text


@pytest.mark.parametrize("path", READY_PATHS)
def test_readiness_is_mounted_at_the_root_and_under_both_prefixes(
    client: TestClient,
    probes_up: None,
    path: str,
) -> None:
    """Readiness is reachable wherever an orchestrator is configured to look for it."""
    response = client.get(path)

    assert response.status_code == 200
    assert response.json()["components"]


# =================================================================== metrics ==


def test_metrics_is_served_at_the_root_in_prometheus_text(client: TestClient) -> None:
    """``GET /metrics`` answers the exposition format Prometheus scrapes.

    ``infrastructure/monitoring/prometheus.yml`` scrapes ``api:8000/metrics`` and nginx
    proxies ``= /metrics``, so the path is the root one — never the versioned one.
    """
    # Generate at least one request so the HTTP counter has a sample to render.
    client.get("/health")

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "# HELP codelens_http_requests_total" in body
    assert "# TYPE codelens_http_requests_total counter" in body


@pytest.mark.parametrize("path", ("/api/v1/metrics", "/api/metrics"))
def test_metrics_is_not_reachable_under_the_api_prefixes(
    client: TestClient,
    path: str,
) -> None:
    """The scrape target lives outside the API surface, and answers 404 inside it."""
    response = client.get(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_metrics_404s_when_prometheus_is_disabled(
    client: TestClient,
    settings_override: Any,
) -> None:
    """``PROMETHEUS_ENABLED=false`` removes the endpoint rather than emptying it.

    The 404 still arrives in the standard error envelope, because ``metrics_endpoint``
    raises ``HTTPException`` — a genuinely HTTP-level concern — and ``main.py``'s handler
    renders it the same way as every other failure.
    """
    settings_override(prometheus_enabled=False)

    response = client.get("/metrics")

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["status_code"] == 404
    assert "PROMETHEUS_ENABLED" in error["message"]


def test_probe_responses_carry_a_request_id(client: TestClient) -> None:
    """Every response is correlated, including the ones excluded from the access log."""
    response = client.get("/health")

    assert response.headers.get("X-Request-ID")
