from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import Language, SymbolType

__all__ = [
    "SearchHit",
    "SearchKind",
    "SearchMode",
    "SearchQuery",
    "SearchResponse",
    "SemanticSearchRequest",
]

SearchKind = Literal["symbol", "file", "chunk"]
SearchMode = Literal["keyword", "semantic", "hybrid"]


class SearchHit(BaseModel):
    """One result row from keyword, semantic or hybrid search.

    ``id`` is stable per hit: the symbol/file UUID for database hits, or the vector-store
    point id for chunk hits.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: SearchKind
    name: str
    qualified_name: str | None = None
    file_path: str
    language: Language | None = None
    symbol_type: SymbolType | None = None
    symbol_id: UUID | None = None
    start_line: int | None = None
    end_line: int | None = None
    score: float = 0.0
    snippet: str | None = None
    highlights: list[str] = Field(
        default_factory=list,
        description="Matched fragments, in document order, for client-side emphasis.",
    )


class SearchResponse(BaseModel):
    """Envelope returned by both the keyword and the semantic search endpoints."""

    model_config = ConfigDict(from_attributes=True)

    items: list[SearchHit] = Field(default_factory=list)
    total: int = 0
    took_ms: int = 0
    mode: SearchMode = "keyword"


class SearchQuery(BaseModel):
    """Query parameters for ``GET /repositories/{id}/search``."""

    model_config = ConfigDict(from_attributes=True)

    q: str = Field(min_length=1, max_length=512)
    kind: SearchKind | None = Field(
        default=None,
        description="Restrict results to symbols or files; both when omitted.",
    )
    limit: int = Field(default=20, ge=1, le=100)


class SemanticSearchRequest(BaseModel):
    """Body of ``POST /repositories/{id}/semantic-search``.

    Falls back to keyword search (``mode="keyword"`` in the response) when the vector store
    is unavailable, per the graceful-degradation rules.
    """

    model_config = ConfigDict(from_attributes=True)

    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=20, ge=1, le=100)
    language: Language | None = None
    symbol_types: list[SymbolType] | None = None
    path_prefix: str | None = Field(default=None, max_length=1024)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    commit_sha: str | None = Field(
        default=None,
        min_length=7,
        max_length=40,
        description="Search a specific indexed version; latest indexed when omitted.",
    )
