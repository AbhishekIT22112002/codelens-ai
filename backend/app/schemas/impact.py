from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import RelationshipType, RiskLevel
from app.schemas.graph import GraphNodeRead, GraphResponse
from app.schemas.symbol import EndpointRead, SymbolRead

__all__ = ["ImpactAnalysisRead", "ImpactAnalysisRequest", "ImpactAnalysisResult"]


class ImpactAnalysisRequest(BaseModel):
    """Body of ``POST /impact-analysis`` and ``POST /repositories/{id}/impact-analysis``.

    Identify the root either by ``symbol_id`` or by ``qualified_name``; at least one is
    required.
    """

    model_config = ConfigDict(from_attributes=True)

    repository_id: UUID
    symbol_id: UUID | None = None
    qualified_name: str | None = Field(default=None, max_length=512)
    max_depth: int = Field(default=5, ge=1, le=10)
    relationship_types: list[RelationshipType] | None = None

    @model_validator(mode="after")
    def _require_a_root(self) -> ImpactAnalysisRequest:
        """Require at least one way of locating the root symbol."""
        if self.symbol_id is None and not (self.qualified_name or "").strip():
            raise ValueError("provide either 'symbol_id' or 'qualified_name'")
        return self


class ImpactAnalysisResult(BaseModel):
    """The blast radius of one symbol: what breaks if it changes.

    ``dependents`` are the symbols that (transitively) depend on the root; ``dependencies``
    are what the root itself relies on. ``graph`` is the renderable sub-graph containing
    both directions.
    """

    model_config = ConfigDict(from_attributes=True)

    root: GraphNodeRead
    direct_dependents: int = 0
    indirect_dependents: int = 0
    files_affected: int = 0
    apis_affected: int = 0
    tests_affected: int = 0
    max_depth: int = 0
    blast_radius: int = 0
    risk_level: RiskLevel = RiskLevel.LOW
    dependents: list[GraphNodeRead] = Field(default_factory=list)
    dependencies: list[GraphNodeRead] = Field(default_factory=list)
    endpoints: list[EndpointRead] = Field(default_factory=list)
    tests: list[SymbolRead] = Field(default_factory=list)
    cycles: list[list[str]] = Field(default_factory=list)
    graph: GraphResponse = Field(default_factory=GraphResponse)


class ImpactAnalysisRead(BaseModel):
    """A persisted ``impact_analyses`` row, used for history and caching."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    repository_version_id: UUID
    root_symbol_id: UUID | None = None
    root_qualified_name: str
    direct_dependents: int = 0
    indirect_dependents: int = 0
    max_depth: int = 0
    files_affected: int = 0
    apis_affected: int = 0
    tests_affected: int = 0
    blast_radius: int = 0
    risk_level: RiskLevel = RiskLevel.LOW
    graph: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
