"""Data access for :class:`~app.models.pr_analysis.PRAnalysis`.

One row per ``(pull_request, head_sha)`` -- the unique constraint on that pair is
the database half of the idempotency story (ADR-0007), so even if two workers
somehow run for the same commit only one analysis can exist for it.  The API
half is :meth:`PRAnalysisRepo.get_by_head_sha`, which every caller should try
before starting work.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, select

from app.core.logging import get_logger
from app.core.metrics import record_llm_usage
from app.models.enums import AnalysisStatus
from app.models.pr_analysis import PRAnalysis
from app.models.pull_request import PullRequest
from app.models.repository import Repository
from app.repositories.base import BaseRepo, redact_error

__all__ = ["DEFAULT_HISTORY_LIMIT", "PRAnalysisRepo"]

logger = get_logger(__name__)

#: Default number of analyses returned by :meth:`PRAnalysisRepo.history`.
DEFAULT_HISTORY_LIMIT = 30


class PRAnalysisRepo(BaseRepo[PRAnalysis]):
    """Data access for pull-request analysis results."""

    model = PRAnalysis

    # ------------------------------------------------------------------ reads --

    def get_by_head_sha(
        self,
        pull_request_id: uuid.UUID,
        head_sha: str,
    ) -> PRAnalysis | None:
        """Fetch the analysis of one pull-request revision.

        The idempotency check: a redelivered webhook, a manual re-run, and a
        retried Celery task all land here first and reuse the existing row
        instead of producing a second review of the same commit.

        Args:
            pull_request_id: The pull request.
            head_sha: The head commit that was (or is being) analysed.

        Returns:
            The analysis, or ``None``.

        """
        normalized = str(head_sha or "").strip()
        if not normalized:
            return None
        stmt = (
            select(PRAnalysis)
            .where(
                PRAnalysis.pull_request_id == pull_request_id,
                PRAnalysis.head_sha == normalized,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_for_org(
        self,
        pr_analysis_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> PRAnalysis | None:
        """Fetch one analysis, scoped to its tenant.

        Args:
            pr_analysis_id: The analysis id from the request.
            organization_id: The caller's organization.

        Returns:
            The analysis, or ``None`` when it does not exist or belongs to
            another organization (ADR-0014).

        """
        stmt = (
            select(PRAnalysis)
            .join(Repository, Repository.id == PRAnalysis.repository_id)
            .where(
                PRAnalysis.id == pr_analysis_id,
                Repository.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def latest_for_pr(self, pull_request_id: uuid.UUID) -> PRAnalysis | None:
        """Return the most recent analysis of a pull request.

        Args:
            pull_request_id: The pull request to inspect.

        Returns:
            The newest analysis by creation time, or ``None``.

        """
        stmt = (
            select(PRAnalysis)
            .where(PRAnalysis.pull_request_id == pull_request_id)
            .order_by(PRAnalysis.created_at.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_pr(self, pull_request_id: uuid.UUID) -> list[PRAnalysis]:
        """Return every analysis of a pull request, newest first.

        Args:
            pull_request_id: The pull request to inspect.

        Returns:
            One analysis per head commit that was reviewed.

        """
        stmt = (
            select(PRAnalysis)
            .where(PRAnalysis.pull_request_id == pull_request_id)
            .order_by(PRAnalysis.created_at.desc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def history(
        self,
        repository_id: uuid.UUID,
        limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> list[PRAnalysis]:
        """Return a repository's recent completed analyses, oldest first.

        Powers the risk trend chart, which is why only ``COMPLETED`` rows with a
        real ``risk_score`` are returned -- a failed or in-flight analysis has no
        score to plot -- and why the result is reversed into chronological order
        ready for a time series.

        Args:
            repository_id: The repository to chart.
            limit: How many recent analyses to include.

        Returns:
            Up to ``limit`` completed analyses, oldest first.

        """
        stmt = (
            select(PRAnalysis)
            .where(
                PRAnalysis.repository_id == repository_id,
                PRAnalysis.status == AnalysisStatus.COMPLETED,
                PRAnalysis.risk_score.is_not(None),
            )
            .order_by(PRAnalysis.completed_at.desc().nulls_last(), PRAnalysis.created_at.desc())
            .limit(max(int(limit), 1))
        )
        rows = list(self.db.execute(stmt).scalars().all())
        rows.reverse()
        return rows

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[PRAnalysis]]:
        """Return ``select(PRAnalysis)`` filtered to one repository.

        Args:
            repository_id: The repository to scope to.

        Returns:
            A scoped statement, newest first.

        """
        return (
            select(PRAnalysis)
            .where(PRAnalysis.repository_id == repository_id)
            .order_by(PRAnalysis.created_at.desc())
        )

    # ----------------------------------------------------------------- writes --

    def create_pending(
        self,
        pull_request: PullRequest | None = None,
        *,
        pull_request_id: uuid.UUID | None = None,
        repository_id: uuid.UUID | None = None,
        base_sha: str | None = None,
        head_sha: str | None = None,
        analysis_job_id: uuid.UUID | None = None,
    ) -> PRAnalysis:
        """Create (or return) the ``PENDING`` analysis for a PR revision.

        Idempotent on ``(pull_request_id, head_sha)``: an existing row is
        returned untouched, with its ``analysis_job_id`` attached if it did not
        have one, so a retried job resumes rather than colliding with the unique
        constraint.

        Pass the :class:`~app.models.pull_request.PullRequest` for the common
        case and everything else is derived from it; the explicit keyword form
        exists for callers that only hold ids.

        Args:
            pull_request: The pull request being analysed.
            pull_request_id: Its id, if ``pull_request`` is not available.
            repository_id: The repository id, if not derivable.
            base_sha: Commit the diff is taken against; defaults to the PR's.
            head_sha: Commit being analysed; defaults to the PR's.
            analysis_job_id: The job driving this analysis.

        Returns:
            The pending (or pre-existing) analysis, flushed.

        Raises:
            ValueError: If the pull request, repository or head sha cannot be
                determined.

        """
        resolved_pr_id = pull_request_id or (pull_request.id if pull_request else None)
        resolved_repo_id = repository_id or (pull_request.repository_id if pull_request else None)
        resolved_head = str(head_sha or (pull_request.head_sha if pull_request else "") or "")
        resolved_base = str(base_sha or (pull_request.base_sha if pull_request else "") or "")
        if resolved_pr_id is None or resolved_repo_id is None:
            raise ValueError("create_pending needs a pull request (or its ids)")
        if not resolved_head:
            raise ValueError("create_pending needs a head_sha")

        existing = self.get_by_head_sha(resolved_pr_id, resolved_head)
        if existing is not None:
            if analysis_job_id is not None and existing.analysis_job_id != analysis_job_id:
                self.update(existing, analysis_job_id=analysis_job_id)
            return existing

        return self.create(
            pull_request_id=resolved_pr_id,
            repository_id=resolved_repo_id,
            analysis_job_id=analysis_job_id,
            base_sha=resolved_base,
            head_sha=resolved_head,
            status=AnalysisStatus.PENDING,
        )

    def mark_running(self, analysis: PRAnalysis) -> PRAnalysis:
        """Move an analysis into the ``RUNNING`` state.

        Args:
            analysis: The analysis that just started.

        Returns:
            The updated analysis.

        """
        return self.update(analysis, status=AnalysisStatus.RUNNING, error=None)

    def complete(self, analysis: PRAnalysis, **fields: Any) -> PRAnalysis:
        """Finish an analysis successfully and store its results.

        Sets ``status=COMPLETED`` and stamps ``completed_at`` (unless supplied),
        clears any earlier error, and records LLM spend on the Prometheus
        counters when ``llm_model`` and token counts are present -- so the cost
        of a run is observable without querying the database.

        Args:
            analysis: The analysis to finish.
            **fields: Result columns -- ``risk_score``, ``risk_level``,
                ``risk_breakdown``, ``blast_radius``, ``files_changed``,
                ``symbols_changed``, ``symbols_affected``, ``apis_affected``,
                ``tests_affected``, ``findings_count``,
                ``published_findings_count``, ``summary_markdown``,
                ``impact_graph``, ``signals``, ``llm_model``, ``llm_tokens_in``,
                ``llm_tokens_out``, ``llm_cost_usd``, ``duration_ms``,
                ``check_run_id``, ...

        Returns:
            The completed analysis.

        """
        values = dict(fields)
        values.setdefault("completed_at", datetime.now(tz=UTC))
        values.setdefault("error", None)
        updated = self.update(analysis, status=AnalysisStatus.COMPLETED, **values)

        model = updated.llm_model
        if model and (updated.llm_tokens_in or updated.llm_tokens_out or updated.llm_cost_usd):
            record_llm_usage(
                model,
                tokens_in=int(updated.llm_tokens_in or 0),
                tokens_out=int(updated.llm_tokens_out or 0),
                cost_usd=float(updated.llm_cost_usd or 0.0),
            )
        logger.info(
            "pr_analysis_completed",
            pr_analysis_id=str(updated.id),
            repository_id=str(updated.repository_id),
            risk_score=updated.risk_score,
            findings=updated.findings_count,
        )
        return updated

    def fail(self, analysis: PRAnalysis, error: Any, **fields: Any) -> PRAnalysis:
        """Mark an analysis failed, recording a redacted error.

        The message is rendered straight back to the dashboard, so it is passed
        through :func:`~app.repositories.base.redact_error` first: analysis
        failures routinely quote a tokenised clone URL or an upstream response
        body, and neither may reach a user or a log line.

        Args:
            analysis: The analysis that failed.
            error: The exception or message.
            **fields: Any partial results worth keeping (``signals``,
                ``duration_ms``, ...).

        Returns:
            The failed analysis.

        """
        values = dict(fields)
        values.setdefault("completed_at", datetime.now(tz=UTC))
        updated = self.update(
            analysis,
            status=AnalysisStatus.FAILED,
            error=redact_error(error),
            **values,
        )
        logger.warning(
            "pr_analysis_failed",
            pr_analysis_id=str(updated.id),
            repository_id=str(updated.repository_id),
            error=updated.error,
        )
        return updated

    def set_check_run(self, analysis: PRAnalysis, check_run_id: int) -> PRAnalysis:
        """Record the GitHub check run this analysis publishes into.

        Args:
            analysis: The analysis being published.
            check_run_id: GitHub's numeric check-run id.

        Returns:
            The updated analysis.

        """
        return self.update(analysis, check_run_id=int(check_run_id))
