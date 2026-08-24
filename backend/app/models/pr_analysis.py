"""The :class:`PRAnalysis` model — the result of analysing one PR revision."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ForeignKey, Index, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin
from app.models.enums import AnalysisStatus, RiskLevel, sa_enum

if TYPE_CHECKING:
    from app.models.analysis_job import AnalysisJob
    from app.models.finding import Finding
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository

__all__ = ["PRAnalysis"]


class PRAnalysis(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """Everything CodeLens concluded about one ``(pull_request, head_sha)``.

    The unique constraint on ``(pull_request_id, head_sha)`` is the second half
    of the idempotency story: even if two jobs somehow run for the same commit,
    only one analysis row can exist for it.

    ``risk_breakdown`` is the serialised ``RiskBreakdown`` schema (per-component
    scores, the weights used, and per-component explanations).  ``signals`` is
    the serialised ``AnalysisSignals`` dataclass — the only input the risk
    engine consumed — plus operational notes such as ``tools_skipped``.
    ``impact_graph`` holds the trimmed ``GraphResponse`` rendered by the PR
    page's blast-radius view.

    ``llm_*`` columns record what the AI stage actually cost so LLM spend can be
    attributed per repository.
    """

    __tablename__ = "pr_analyses"
    __table_args__ = (
        UniqueConstraint(
            "pull_request_id",
            "head_sha",
            name="uq_pr_analyses_pull_request_id_head_sha",
        ),
        Index("ix_pr_analyses_pull_request_id", "pull_request_id"),
        Index("ix_pr_analyses_repository_id", "repository_id"),
    )
    __repr_fields__ = ("head_sha", "status", "risk_score")

    pull_request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_requests.id", ondelete="CASCADE"),
        nullable=False,
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    analysis_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("analysis_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    base_sha: Mapped[str] = mapped_column(nullable=False)
    head_sha: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[AnalysisStatus] = mapped_column(
        sa_enum(AnalysisStatus),
        nullable=False,
        default=AnalysisStatus.PENDING,
    )
    risk_score: Mapped[float | None] = mapped_column(nullable=True)
    risk_level: Mapped[RiskLevel | None] = mapped_column(sa_enum(RiskLevel), nullable=True)
    risk_breakdown: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    ml_defect_probability: Mapped[float | None] = mapped_column(nullable=True)
    blast_radius: Mapped[int] = mapped_column(nullable=False, default=0)
    files_changed: Mapped[int] = mapped_column(nullable=False, default=0)
    symbols_changed: Mapped[int] = mapped_column(nullable=False, default=0)
    symbols_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    apis_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    tests_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    findings_count: Mapped[int] = mapped_column(nullable=False, default=0)
    published_findings_count: Mapped[int] = mapped_column(nullable=False, default=0)
    summary_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    impact_graph: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    signals: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    llm_model: Mapped[str | None] = mapped_column(nullable=True)
    llm_tokens_in: Mapped[int] = mapped_column(nullable=False, default=0)
    llm_tokens_out: Mapped[int] = mapped_column(nullable=False, default=0)
    llm_cost_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)
    duration_ms: Mapped[int | None] = mapped_column(nullable=True)
    check_run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    pull_request: Mapped[PullRequest] = relationship(back_populates="analyses")
    repository: Mapped[Repository] = relationship(back_populates="pr_analyses")
    analysis_job: Mapped[AnalysisJob | None] = relationship(back_populates="pr_analyses")
    findings: Mapped[list[Finding]] = relationship(
        back_populates="pr_analysis",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
