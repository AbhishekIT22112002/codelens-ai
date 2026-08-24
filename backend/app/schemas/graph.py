from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import RelationshipType, SymbolType

__all__ = ["GraphEdgeRead", "GraphNodeRead", "GraphQuery", "GraphResponse"]


class GraphNodeRead(BaseModel):
    """A node in the dependency graph.

    ``id`` uses the analyzer's canonical node id format: ``"{file_path}::{qualified_name}"``
    for symbols and ``"file::{file_path}"`` for file nodes.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    label: str
    qualified_name: str
    type: SymbolType | str
    file_path: str
    language: str
    loc: int = 0
    complexity: int = 0
    fan_in: int = 0
    fan_out: int = 0
    is_changed: bool = False
    is_impacted: bool = False
    depth: int = 0
    risk: float = 0.0


class GraphEdgeRead(BaseModel):
    """A directed relationship between two graph nodes."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    source: str
    target: str
    type: RelationshipType | str
    confidence: float = 1.0
    line: int | None = None


class GraphResponse(BaseModel):
    """A (possibly truncated) slice of the dependency graph.

    ``stats`` carries counters such as ``node_count``, ``edge_count``, ``max_depth`` and
    ``cycle_count``. ``truncated`` is ``True`` when ``limit`` cut the traversal short.
    """

    model_config = ConfigDict(from_attributes=True)

    nodes: list[GraphNodeRead] = Field(default_factory=list)
    edges: list[GraphEdgeRead] = Field(default_factory=list)
    stats: dict[str, int | float] = Field(default_factory=dict)
    truncated: bool = False
    cycles: list[list[str]] = Field(default_factory=list)


class GraphQuery(BaseModel):
    """Query parameters for ``GET /repositories/{id}/graph`` and ``/dependencies``."""

    model_config = ConfigDict(from_attributes=True)

    root: str | None = Field(
        default=None,
        max_length=1024,
        description="Node id or qualified name to expand from; whole graph when omitted.",
    )
    depth: int = Field(default=2, ge=1, le=10, description="Maximum traversal depth.")
    types: list[RelationshipType] | None = Field(
        default=None,
        description="Restrict edges to these relationship types.",
    )
    limit: int = Field(default=500, ge=1, le=5000, description="Maximum number of nodes.")
    direction: Literal["in", "out", "both"] = Field(
        default="both",
        description='"in" = dependents, "out" = dependencies, "both" = neighbourhood.',
    )
    include_files: bool = Field(
        default=False,
        description="Include file-level nodes alongside symbol nodes.",
    )
