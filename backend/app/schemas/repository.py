from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import Language, RiskLevel
from app.schemas.analysis import PRAnalysisRead
from app.schemas.version import RepositoryVersionRead

__all__ = [
    "HealthPoint",
    "HighRiskModule",
    "HotspotRead",
    "RepositoryCreate",
    "RepositoryDetail",
    "RepositoryHealth",
    "RepositoryRead",
    "RepositoryStats",
    "RepositoryUpdate",
]

_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_CLONE_URL_PREFIXES = ("https://", "http://", "git://", "ssh://", "git@")


class RepositoryCreate(BaseModel):
    """Body of ``POST /repositories``.

    Exactly one of ``full_name`` (connect through the GitHub App installation) or
    ``clone_url`` (connect a public repository directly) must be supplied.
    """

    model_config = ConfigDict(from_attributes=True)

    full_name: str | None = Field(
        default=None,
        max_length=255,
        description='GitHub "owner/name", e.g. "octocat/hello-world".',
    )
    clone_url: str | None = Field(
        default=None,
        max_length=1024,
        description="Publicly reachable clone URL, used when no installation exists.",
    )
    installation_id: UUID | None = Field(
        default=None,
        description="CodeLens id of the github_installations row to use.",
    )
    default_branch: str | None = Field(default=None, max_length=255)
    analysis_enabled: bool = True

    @field_validator("full_name", "clone_url", "default_branch", mode="before")
    @classmethod
    def _strip_optional(cls, value: Any) -> Any:
        """Trim whitespace and normalise empty strings to ``None``."""
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("full_name")
    @classmethod
    def _check_full_name(cls, value: str | None) -> str | None:
        """Ensure the value looks like ``owner/name``."""
        if value is not None and not _FULL_NAME_RE.match(value):
            raise ValueError("full_name must look like 'owner/name'")
        return value

    @field_validator("clone_url")
    @classmethod
    def _check_clone_url(cls, value: str | None) -> str | None:
        """Ensure the clone URL uses a scheme we can hand to git."""
        if value is not None and not value.startswith(_CLONE_URL_PREFIXES):
            raise ValueError("clone_url must start with https://, http://, git://, ssh:// or git@")
        return value

    @model_validator(mode="after")
    def _exactly_one_source(self) -> RepositoryCreate:
        """Require exactly one of ``full_name`` / ``clone_url``."""
        if bool(self.full_name) == bool(self.clone_url):
            raise ValueError("provide exactly one of 'full_name' or 'clone_url'")
        return self


class RepositoryRead(BaseModel):
    """A repository connected to CodeLens."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    installation_id: UUID | None = None
    github_repo_id: int
    full_name: str
    name: str
    owner: str
    default_branch: str = "main"
    is_private: bool = False
    clone_url: str
    html_url: str
    primary_language: str | None = None
    is_active: bool = True
    analysis_enabled: bool = True
    last_indexed_at: datetime | None = None
    last_indexed_sha: str | None = None
    risk_profile_id: UUID | None = None

    #: Open pull requests on this repository.
    #:
    #: Served from the LIST endpoint as well as the detail one, deliberately. Both the
    #: dashboard and the repositories page show this per row, and without it here every
    #: client is forced into one `pull-requests?page_size=1` request per repository just
    #: to read `total` -- 48 requests on a realistic account, against a 120/minute rate
    #: limit. The list endpoint answers it with a single grouped aggregate instead.
    open_pr_count: int = 0
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class RepositoryUpdate(BaseModel):
    """Body of ``PATCH /repositories/{id}``.

    Apply with ``model_dump(exclude_unset=True)`` so an omitted key is left untouched while
    an explicit ``null`` clears the column.
    """

    model_config = ConfigDict(from_attributes=True)

    analysis_enabled: bool | None = None
    risk_profile_id: UUID | None = None
    settings: dict[str, Any] | None = None


class RepositoryStats(BaseModel):
    """Aggregate counts for the latest indexed version of a repository."""

    model_config = ConfigDict(from_attributes=True)

    files: int = 0
    symbols: int = 0
    relationships: int = 0
    languages: dict[str, int] = Field(
        default_factory=dict,
        description="File count per language value.",
    )
    loc: int = 0


class RepositoryDetail(RepositoryRead):
    """``GET /repositories/{id}`` — a repository plus its dashboard summary."""

    latest_version: RepositoryVersionRead | None = None
    stats: RepositoryStats = Field(default_factory=RepositoryStats)
    last_analysis: PRAnalysisRead | None = None


class HotspotRead(BaseModel):
    """A file that combines high complexity, high churn and high centrality."""

    model_config = ConfigDict(from_attributes=True)

    file_id: UUID | None = None
    path: str
    language: Language = Language.UNKNOWN
    hotspot_score: float = 0.0
    complexity: int = 0
    loc: int = 0
    fan_in: int = 0
    fan_out: int = 0
    commit_count: int = 0
    churn_30d: int = 0
    churn_90d: int = 0
    author_count: int = 0
    last_modified_at: datetime | None = None
    risk_level: RiskLevel | None = None


class HighRiskModule(BaseModel):
    """A module/file flagged on the repository health page, with a short rationale."""

    model_config = ConfigDict(from_attributes=True)

    path: str
    risk_score: float = 0.0
    complexity: int = 0
    fan_in: int = 0
    churn_30d: int = 0
    reason: str | None = None


class HealthPoint(BaseModel):
    """One sample in the repository health trend series."""

    model_config = ConfigDict(from_attributes=True)

    date: datetime
    health_score: float = 0.0
    risk_score: float = 0.0
    pr_count: int = 0


class RepositoryHealth(BaseModel):
    """``GET /repositories/{id}/health`` — the repository health scorecard.

    All scores are ``0..100``; higher is better for ``health_score``, ``security_score``
    and ``test_score``, and worse for ``risk_score`` and ``complexity_score``.
    """

    model_config = ConfigDict(from_attributes=True)

    repository_id: UUID | None = None
    health_score: float = Field(default=0.0, ge=0.0, le=100.0)

    #: Components with no evidence behind them, excluded from ``health_score``.
    #:
    #: ``risk`` and ``security`` are computed from recent pull request analyses, so a
    #: repository that has been indexed but never had a pull request reviewed has no
    #: value for either. They are named here rather than reported as 0 and 100, which
    #: read as a perfect score for the absence of data.
    unmeasured: list[str] = Field(default_factory=list)
    risk_score: float = Field(default=0.0, ge=0.0, le=100.0)
    complexity_score: float = Field(default=0.0, ge=0.0, le=100.0)
    security_score: float = Field(default=0.0, ge=0.0, le=100.0)
    test_score: float = Field(default=0.0, ge=0.0, le=100.0)
    hotspot_count: int = 0
    files: int = 0
    symbols: int = 0
    dependencies: int = 0
    high_risk_modules: list[HighRiskModule] = Field(default_factory=list)
    trend: list[HealthPoint] = Field(default_factory=list)
