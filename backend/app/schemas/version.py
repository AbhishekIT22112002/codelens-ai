from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import RepositoryVersionStatus

__all__ = ["IndexResultRead", "RepositoryVersionRead"]


class RepositoryVersionRead(BaseModel):
    """One indexed snapshot of a repository, identified by ``commit_sha``."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    commit_sha: str
    branch: str | None = None
    status: RepositoryVersionStatus = RepositoryVersionStatus.PENDING
    is_baseline: bool = False
    parent_version_id: UUID | None = None
    file_count: int = 0
    symbol_count: int = 0
    relationship_count: int = 0
    indexed_at: datetime | None = None
    duration_ms: int | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class IndexResultRead(BaseModel):
    """Outcome of indexing a single repository version.

    Mirrors ``app.services.analysis.indexer.IndexResult`` so the worker's result can be
    surfaced verbatim on the job/version endpoints.
    """

    model_config = ConfigDict(from_attributes=True)

    repository_version_id: UUID
    commit_sha: str
    files_indexed: int = 0
    files_skipped: int = 0
    symbols_indexed: int = 0
    relationships_indexed: int = 0
    unresolved_relationships: int = 0
    endpoints_detected: int = 0
    chunks_embedded: int = 0
    cycles_detected: int = 0
    loc: int = 0
    languages: dict[str, int] = Field(default_factory=dict)
    parse_errors: list[str] = Field(default_factory=list)
    duration_ms: int = 0
