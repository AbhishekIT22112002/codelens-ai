"""OpenTelemetry tracing (optional).

Tracing is entirely opt-in: it is skipped unless ``OTEL_ENABLED=true``, and every OTel
import is guarded so the application starts normally when the SDK is not installed
(the packages are deliberately absent from ``requirements.txt``). Nothing in this module
may raise into the application's startup path.

Install the exporters listed at the bottom of ``requirements.txt`` and set
``OTEL_EXPORTER_OTLP_ENDPOINT`` to enable it.
"""

from __future__ import annotations

from typing import Any, Final

from app.core.config import settings
from app.core.logging import get_logger

__all__ = ["instrumented", "setup_telemetry", "shutdown_telemetry"]

logger = get_logger(__name__)

#: Default OTLP/HTTP traces path appended when the configured endpoint omits it.
_TRACES_PATH: Final[str] = "/v1/traces"

_state: dict[str, Any] = {"configured": False, "provider": None}


def instrumented() -> bool:
    """True when tracing was successfully configured in this process."""
    return bool(_state["configured"])


def _resolve_endpoint() -> str | None:
    """Normalise the configured OTLP endpoint to a full traces URL."""
    endpoint = settings.otel_exporter_otlp_endpoint
    if not endpoint:
        return None
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith(_TRACES_PATH):
        return endpoint
    return f"{endpoint}{_TRACES_PATH}"


def setup_telemetry(app: Any = None) -> bool:
    """Configure the tracer provider and auto-instrumentation.

    Args:
        app: The FastAPI application to instrument. May be ``None`` (Celery workers).

    Returns:
        ``True`` when tracing is active, ``False`` when it was disabled or unavailable.
        Never raises.
    """
    if not settings.otel_enabled:
        logger.debug("telemetry_disabled")
        return False
    if _state["configured"]:
        _instrument_fastapi(app)
        return True

    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        logger.warning(
            "telemetry_packages_missing",
            error=str(exc),
            hint="pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http",
        )
        return False

    try:
        resource = Resource.create(
            {
                "service.name": settings.app_name.replace(" ", "-").lower(),
                "service.version": _service_version(),
                "deployment.environment": settings.environment,
            }
        )
        provider = TracerProvider(resource=resource)
        endpoint = _resolve_endpoint()
        exporter = OTLPSpanExporter(endpoint=endpoint) if endpoint else OTLPSpanExporter()
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _state["provider"] = provider
        _state["configured"] = True
    except Exception as exc:  # pragma: no cover - depends on the environment
        logger.warning("telemetry_setup_failed", error=str(exc))
        return False

    _instrument_fastapi(app)
    _instrument_sqlalchemy()
    _instrument_celery()
    _instrument_requests()
    _instrument_httpx()

    logger.info("telemetry_configured", endpoint=_resolve_endpoint() or "otlp-default")
    return True


def _service_version() -> str:
    """Best-effort application version for the OTel resource."""
    try:
        from app import __version__

        return __version__
    except Exception:  # pragma: no cover - defensive
        return "0.0.0"


def _instrument_fastapi(app: Any) -> None:
    """Instrument the FastAPI application, if one was supplied."""
    if app is None:
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="/health,/health/ready,/metrics")
    except ImportError as exc:
        logger.debug("telemetry_fastapi_instrumentation_missing", error=str(exc))
    except Exception as exc:  # pragma: no cover - idempotency / version drift
        logger.warning("telemetry_fastapi_instrumentation_failed", error=str(exc))


def _instrument_sqlalchemy() -> None:
    """Instrument the shared SQLAlchemy engine."""
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        from app.core.db import engine

        SQLAlchemyInstrumentor().instrument(engine=engine, enable_commenter=True)
    except ImportError as exc:
        logger.debug("telemetry_sqlalchemy_instrumentation_missing", error=str(exc))
    except Exception as exc:  # pragma: no cover
        logger.warning("telemetry_sqlalchemy_instrumentation_failed", error=str(exc))


def _instrument_celery() -> None:
    """Instrument Celery task publish/consume spans."""
    try:
        from opentelemetry.instrumentation.celery import CeleryInstrumentor

        CeleryInstrumentor().instrument()
    except ImportError as exc:
        logger.debug("telemetry_celery_instrumentation_missing", error=str(exc))
    except Exception as exc:  # pragma: no cover
        logger.warning("telemetry_celery_instrumentation_failed", error=str(exc))


def _instrument_requests() -> None:
    """Instrument the ``requests`` library (used by some third-party SDKs)."""
    try:
        from opentelemetry.instrumentation.requests import RequestsInstrumentor

        RequestsInstrumentor().instrument()
    except ImportError as exc:
        logger.debug("telemetry_requests_instrumentation_missing", error=str(exc))
    except Exception as exc:  # pragma: no cover
        logger.warning("telemetry_requests_instrumentation_failed", error=str(exc))


def _instrument_httpx() -> None:
    """Instrument httpx — the GitHub and LLM clients."""
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()
    except ImportError as exc:
        logger.debug("telemetry_httpx_instrumentation_missing", error=str(exc))
    except Exception as exc:  # pragma: no cover
        logger.warning("telemetry_httpx_instrumentation_failed", error=str(exc))


def shutdown_telemetry() -> None:
    """Flush and shut down the tracer provider. Safe to call unconditionally."""
    provider = _state.get("provider")
    if provider is None:
        return
    try:
        provider.shutdown()
    except Exception as exc:  # pragma: no cover - best effort
        logger.warning("telemetry_shutdown_failed", error=str(exc))
    finally:
        _state["provider"] = None
        _state["configured"] = False
