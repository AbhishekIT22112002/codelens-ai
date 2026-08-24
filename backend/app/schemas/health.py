from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["ComponentHealth", "ComponentStatus", "HealthResponse", "ReadinessResponse"]

ComponentStatus = Literal["ok", "degraded", "unavailable", "error"]


class HealthResponse(BaseModel):
    """``GET /health`` — cheap liveness probe; touches no external dependency."""

    model_config = ConfigDict(from_attributes=True)

    status: Literal["ok"] = "ok"
    version: str = "0.1.0"
    environment: str = "development"
    uptime_seconds: float = 0.0
    ts: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))


class ComponentHealth(BaseModel):
    """Result of probing a single dependency (database, redis, qdrant, github, llm)."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    status: ComponentStatus = "ok"
    latency_ms: float | None = None
    detail: str | None = None
    required: bool = True


class ReadinessResponse(BaseModel):
    """``GET /health/ready`` — aggregate readiness across every probed component.

    ``status`` is ``"ok"`` only when every required component is ``"ok"``; a failing
    optional component (qdrant, the LLM provider, the GitHub App) yields ``"degraded"``
    rather than ``"error"``, matching the graceful-degradation contract.
    """

    model_config = ConfigDict(from_attributes=True)

    status: ComponentStatus = "ok"
    components: list[ComponentHealth] = Field(default_factory=list)
    ts: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))
