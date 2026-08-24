from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import Language, SymbolType

__all__ = [
    "EndpointRead",
    "SymbolDetail",
    "SymbolMetricsRead",
    "SymbolQuery",
    "SymbolRead",
]


class SymbolRead(BaseModel):
    """A single extracted symbol (function, class, method, endpoint, ...).

    ``file_path`` is denormalised from the owning ``files`` row for convenience; it is
    ``None`` when the caller did not join the file table.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_version_id: UUID
    file_id: UUID
    name: str
    qualified_name: str
    type: SymbolType
    language: Language
    signature: str | None = None
    start_line: int = 0
    end_line: int = 0
    start_byte: int = 0
    end_byte: int = 0
    parent_symbol_id: UUID | None = None
    docstring: str | None = None
    is_exported: bool = True
    is_test: bool = False
    is_async: bool = False
    decorators: list[str] = Field(default_factory=list)
    parameters: list[str] = Field(default_factory=list)
    return_type: str | None = None
    body_fingerprint: str | None = None
    created_at: datetime
    file_path: str | None = None


class SymbolMetricsRead(BaseModel):
    """Static complexity and coupling metrics computed for one symbol."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    symbol_id: UUID
    cyclomatic_complexity: int = 0
    cognitive_complexity: int = 0
    loc: int = 0
    parameter_count: int = 0
    max_nesting_depth: int = 0
    fan_in: int = 0
    fan_out: int = 0
    instability: float = 0.0
    maintainability_index: float = 0.0
    created_at: datetime


class EndpointRead(BaseModel):
    """An HTTP route exposed by the repository, linked to its handler symbol."""

    model_config = ConfigDict(from_attributes=True)

    method: str
    path: str
    handler_qualified_name: str
    framework: str
    file_path: str
    line: int = 0
    symbol_id: UUID | None = None


class SymbolDetail(SymbolRead):
    """A symbol enriched with its metrics, neighbourhood and source text."""

    metrics: SymbolMetricsRead | None = None
    callers: list[SymbolRead] = Field(default_factory=list)
    callees: list[SymbolRead] = Field(default_factory=list)
    imports: list[SymbolRead] = Field(default_factory=list)
    endpoints: list[EndpointRead] = Field(default_factory=list)
    tests: list[SymbolRead] = Field(default_factory=list)
    source: str | None = None


class SymbolQuery(BaseModel):
    """Query parameters for ``GET /repositories/{id}/symbols``."""

    model_config = ConfigDict(from_attributes=True)

    q: str | None = Field(default=None, max_length=200, description="Name/qualified-name filter.")
    type: SymbolType | None = None
    file: str | None = Field(default=None, max_length=1024, description="Exact file path.")
    limit: int = Field(default=100, ge=1, le=500)
