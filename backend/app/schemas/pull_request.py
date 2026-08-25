from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import AnalysisStatus, ChangeType, PullRequestStatus, RiskLevel
from app.schemas.analysis import PRAnalysisRead
from app.schemas.finding import FindingRead

__all__ = ["ChangedFileRead", "PullRequestBase", "PullRequestDetail", "PullRequestRead"]


class PullRequestBase(BaseModel):
    """Every field of a pull request except ``changed_files``.

    ``changed_files`` is the one field whose *type* differs between the list and detail
    responses: the ``pull_requests`` table stores a count, and the detail response widens
    it to the list of touched files. Declaring it in each concrete model rather than
    overriding it in a subclass keeps both models honestly typed — a subclass that
    redefines an inherited field with an incompatible type is a Liskov violation that
    Pydantic permits and mypy, correctly, does not.

    ``risk_score``, ``risk_level``, ``findings_count`` and ``analysis_status`` are
    denormalised from the newest ``pr_analyses`` row so list views can render the risk
    column without a second round trip; they stay ``None``/``0`` when no analysis exists.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    github_pr_id: int
    number: int
    title: str
    body: str | None = None
    author_login: str | None = None
    author_avatar_url: str | None = None
    base_ref: str
    head_ref: str
    base_sha: str
    head_sha: str
    status: PullRequestStatus = PullRequestStatus.OPEN
    is_draft: bool = False
    additions: int = 0
    deletions: int = 0
    html_url: str
    opened_at: datetime | None = None
    closed_at: datetime | None = None
    merged_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    risk_score: float | None = None
    risk_level: RiskLevel | None = None
    analysis_status: AnalysisStatus | None = None
    findings_count: int = 0


class PullRequestRead(PullRequestBase):
    """A pull request tracked by CodeLens, as it appears in a list view.

    ``changed_files`` is the integer column on ``pull_requests`` — the number of files the
    diff touches. The detail response replaces it with the files themselves.
    """

    changed_files: int = 0


class ChangedFileRead(BaseModel):
    """One file touched by a pull request, with the symbols the diff affected."""

    model_config = ConfigDict(from_attributes=True)

    path: str
    change_type: ChangeType
    additions: int = 0
    deletions: int = 0
    is_test: bool = False
    changed_symbols: list[str] = Field(default_factory=list)
    old_path: str | None = Field(
        default=None,
        description="Previous path, set only when change_type is 'renamed'.",
    )


class PullRequestDetail(PullRequestBase):
    """``GET /pull-requests/{id}`` — a pull request with its analysis payload.

    Carries every field of :class:`PullRequestRead` except ``changed_files``, which is
    widened here from the integer column on ``pull_requests`` to the list of touched
    files. Build instances with :meth:`from_pull_request` rather than ``model_validate``
    so the ORM's integer value is never fed into the list field.
    """

    latest_analysis: PRAnalysisRead | None = None
    findings: list[FindingRead] = Field(default_factory=list)
    changed_files: list[ChangedFileRead] = Field(default_factory=list)

    @classmethod
    def from_pull_request(
        cls,
        pull_request: Any,
        *,
        latest_analysis: PRAnalysisRead | None = None,
        findings: Sequence[FindingRead] | None = None,
        changed_files: Iterable[ChangedFileRead] | None = None,
    ) -> PullRequestDetail:
        """Build a detail response from a ``PullRequest`` ORM row.

        Args:
            pull_request: The SQLAlchemy ``PullRequest`` instance (or any object exposing
                the same attributes).
            latest_analysis: Newest completed analysis for the head commit, if any.
            findings: Findings attached to ``latest_analysis``.
            changed_files: Per-file diff summary for the head commit.

        Returns:
            A fully populated :class:`PullRequestDetail`.
        """
        base = PullRequestBase.model_validate(pull_request).model_dump()
        return cls(
            **base,
            latest_analysis=latest_analysis,
            findings=list(findings or []),
            changed_files=list(changed_files or []),
        )
