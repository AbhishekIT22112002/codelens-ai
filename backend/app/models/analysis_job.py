"""The :class:`AnalysisJob` model — the durable state of a background job."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin
from app.models.enums import JobStatus, JobType, sa_enum

if TYPE_CHECKING:
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion

__all__ = ["RETRYABLE_JOB_STATUSES", "TERMINAL_JOB_STATUSES", "AnalysisJob"]

#: Statuses from which a job will never move again on its own.
TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.DEAD_LETTER,
    }
)

#: Statuses a job may be retried from, budget permitting.
RETRYABLE_JOB_STATUSES: frozenset[JobStatus] = frozenset({JobStatus.FAILED})


class AnalysisJob(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """One unit of queued work: index a repository, or analyse a pull request.

    The row — not the Celery task — is the source of truth for job state, so a
    worker crash never loses progress and the SSE endpoint can stream status
    without touching the broker.

    Reliability contract:

    * ``idempotency_key`` is the sha256 of ``(job_type, repository_id, sha,
      base_sha)`` produced by ``app.workers.idempotency.build_idempotency_key``.
      Its unique constraint is what makes duplicate GitHub webhook deliveries
      collapse onto a single job.
    * ``locked_by`` / ``locked_at`` / ``lock_expires_at`` mirror the Redis
      ``JobLock`` so ``codelens.reap_stale_jobs`` can find and requeue jobs
      whose worker died mid-flight.
    * ``attempt`` / ``max_attempts`` drive exponential backoff; a job that
      exhausts its attempts lands in :attr:`~app.models.enums.JobStatus.DEAD_LETTER`.
    * ``stages`` is an append-only list of ``{stage, status, started_at,
      finished_at}`` records that powers the progress UI.
    """

    __tablename__ = "analysis_jobs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_analysis_jobs_idempotency_key"),
        Index("ix_analysis_jobs_repository_id", "repository_id"),
        Index("ix_analysis_jobs_status", "status"),
        Index("ix_analysis_jobs_idempotency_key", "idempotency_key"),
    )
    __repr_fields__ = ("job_type", "status")

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    pull_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pull_requests.id", ondelete="SET NULL"),
        nullable=True,
    )
    repository_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_type: Mapped[JobType] = mapped_column(sa_enum(JobType), nullable=False)
    status: Mapped[JobStatus] = mapped_column(
        sa_enum(JobStatus),
        nullable=False,
        default=JobStatus.QUEUED,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    base_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    attempt: Mapped[int] = mapped_column(nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(nullable=False, default=3)
    celery_task_id: Mapped[str | None] = mapped_column(nullable=True)
    progress: Mapped[int] = mapped_column(nullable=False, default=0)
    stage: Mapped[str | None] = mapped_column(nullable=True)
    stages: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_type: Mapped[str | None] = mapped_column(nullable=True)
    locked_by: Mapped[str | None] = mapped_column(nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    lock_expires_at: Mapped[datetime | None] = mapped_column(nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(nullable=True)

    repository: Mapped[Repository] = relationship(back_populates="jobs")
    pull_request: Mapped[PullRequest | None] = relationship(back_populates="jobs")
    repository_version: Mapped[RepositoryVersion | None] = relationship(back_populates="jobs")
    pr_analyses: Mapped[list[PRAnalysis]] = relationship(
        back_populates="analysis_job",
        passive_deletes=True,
    )

    @hybrid_property
    def is_terminal(self) -> bool:
        """Return ``True`` when the job reached a state it will not leave."""
        return self.status in TERMINAL_JOB_STATUSES

    @is_terminal.inplace.expression
    @classmethod
    def _is_terminal_expression(cls) -> ColumnElement[bool]:
        """Return the SQL form of :attr:`is_terminal`, for ``where()`` clauses."""
        return cls.status.in_(sorted(TERMINAL_JOB_STATUSES, key=lambda s: s.value))

    @hybrid_property
    def can_retry(self) -> bool:
        """Return ``True`` when the job failed and still has attempts left."""
        return self.status in RETRYABLE_JOB_STATUSES and self.attempt < self.max_attempts

    @can_retry.inplace.expression
    @classmethod
    def _can_retry_expression(cls) -> ColumnElement[bool]:
        """Return the SQL form of :attr:`can_retry`, for ``where()`` clauses."""
        return cls.status.in_(sorted(RETRYABLE_JOB_STATUSES, key=lambda s: s.value)) & (
            cls.attempt < cls.max_attempts
        )
