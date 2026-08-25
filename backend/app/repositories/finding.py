"""Data access for :class:`~app.models.finding.Finding` -- what a human actually sees.

Findings arrive from six different producers (graph analysis, static analysis,
test analysis, the risk engine, the LLM and the ML model) and are funnelled
through ``app.services.ai.filter.FindingFilter`` before anything reaches GitHub
(ADR-0009).  Two of those producers frequently spot the *same* problem, so the
``(pr_analysis_id, dedupe_key)`` unique constraint -- and
:meth:`FindingRepo.existing_dedupe_keys` -- are what stop one bug becoming two
review comments.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.logging import get_logger
from app.core.metrics import record_finding
from app.models.enums import (
    SEVERITY_ORDER,
    FindingCategory,
    FindingSource,
    FindingStatus,
    Severity,
)
from app.models.finding import Finding
from app.repositories.base import DEFAULT_BULK_CHUNK_SIZE, BaseRepo, chunked

__all__ = ["FindingRepo"]

logger = get_logger(__name__)

#: Column defaults applied to every bulk-inserted finding row.
_FINDING_DEFAULTS: dict[str, Any] = {
    "symbol_id": None,
    "line": None,
    "end_line": None,
    "confidence": 0.0,
    "status": FindingStatus.PENDING,
    "explanation": None,
    "evidence": [],
    "suggested_action": None,
    "suggested_tests": [],
    "rule_id": None,
    "github_comment_id": None,
    "published_at": None,
}


class FindingRepo(BaseRepo[Finding]):
    """Data access for pull-request findings."""

    model = Finding

    # ----------------------------------------------------------------- writes --

    def bulk_insert(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> list[Finding]:
        """Insert findings, collapsing duplicates, and return the stored rows.

        Deduplication happens twice, deliberately:

        1. **Within the batch**, in Python, on ``(pr_analysis_id, dedupe_key)`` --
           two producers reporting the same problem collapse before they reach
           the database, and the survivor is the one with the higher confidence.
        2. **Against the table**, on PostgreSQL, via ``ON CONFLICT DO NOTHING``
           -- so re-running an analysis for the same head commit tops up the
           findings instead of aborting the whole transaction on a unique
           violation.

        ``dedupe_key`` is computed with
        :meth:`~app.models.finding.Finding.compute_dedupe_key` for any row that
        did not supply one.  Every stored finding is counted on the
        ``FINDINGS_EMITTED`` Prometheus counter, labelled by severity and source.

        Args:
            rows: One mapping per finding.  ``pr_analysis_id``,
                ``pull_request_id``, ``repository_id``, ``file_path``, ``title``
                and ``message`` are required.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The findings now stored for the affected analyses and dedupe keys --
            including any that already existed, so a caller can publish straight
            from the result.

        Raises:
            ValueError: If a row is missing one of the required columns.

        """
        prepared = self._deduplicate([self._prepare_row(row) for row in rows])
        if not prepared:
            return []

        statement = self._insert_statement()
        for batch in chunked(prepared, chunk_size):
            self.db.execute(statement, list(batch))
        self.db.flush()

        for row in prepared:
            record_finding(
                severity=_enum_value(row["severity"]),
                source=_enum_value(row["source"]),
            )

        analysis_ids = {row["pr_analysis_id"] for row in prepared}
        dedupe_keys = {row["dedupe_key"] for row in prepared}
        stored = list(
            self.db.execute(
                select(Finding).where(
                    Finding.pr_analysis_id.in_(analysis_ids),
                    Finding.dedupe_key.in_(dedupe_keys),
                )
            )
            .scalars()
            .all()
        )
        logger.debug(
            "findings_bulk_inserted",
            submitted=len(rows),
            deduplicated=len(prepared),
            stored=len(stored),
        )
        return stored

    def _insert_statement(self) -> Any:
        """Return the INSERT to use, with ON CONFLICT DO NOTHING on PostgreSQL.

        SQLite (used by the unit-test suite) has no equivalent that composes
        cleanly with ``executemany``; the in-Python deduplication above plus
        :meth:`existing_dedupe_keys` cover the same ground there.
        """
        bind = self.db.get_bind()
        if getattr(bind.dialect, "name", "") == "postgresql":
            return pg_insert(Finding).on_conflict_do_nothing(
                index_elements=[Finding.pr_analysis_id, Finding.dedupe_key],
            )
        return insert(Finding)

    def _prepare_row(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Normalise one caller-supplied finding mapping into an insertable row."""
        prepared = {**_FINDING_DEFAULTS, **dict(row)}
        for required in ("pr_analysis_id", "pull_request_id", "repository_id"):
            if not prepared.get(required):
                raise ValueError(f"every finding row must carry a '{required}'")
        file_path = str(prepared.get("file_path") or "").strip()
        title = str(prepared.get("title") or "").strip()
        if not file_path:
            raise ValueError("every finding row must carry a 'file_path'")
        if not title:
            raise ValueError("every finding row must carry a 'title'")

        prepared["file_path"] = file_path
        prepared["title"] = title
        prepared["message"] = str(prepared.get("message") or title)
        prepared["severity"] = _coerce(Severity, prepared.get("severity"), Severity.INFO)
        prepared["category"] = _coerce(
            FindingCategory, prepared.get("category"), FindingCategory.OTHER
        )
        prepared["source"] = _coerce(
            FindingSource, prepared.get("source"), FindingSource.STATIC_ANALYSIS
        )
        prepared["status"] = _coerce(FindingStatus, prepared.get("status"), FindingStatus.PENDING)
        prepared["confidence"] = max(0.0, min(float(prepared.get("confidence") or 0.0), 1.0))
        prepared.setdefault("id", uuid.uuid4())
        if not prepared.get("dedupe_key"):
            prepared["dedupe_key"] = Finding.compute_dedupe_key(
                prepared["category"],
                file_path,
                prepared.get("line"),
                title,
            )
        return prepared

    @staticmethod
    def _deduplicate(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Collapse rows sharing ``(pr_analysis_id, dedupe_key)``, keeping the best.

        "Best" means the higher ``confidence``; ties keep the higher severity, so
        a deterministic rule finding is preferred over a hedged LLM restatement
        of the same problem.
        """
        best: dict[tuple[Any, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["pr_analysis_id"], row["dedupe_key"])
            incumbent = best.get(key)
            if incumbent is None or _finding_rank(row) > _finding_rank(incumbent):
                best[key] = dict(row)
        return list(best.values())

    def mark_published(self, finding: Finding, github_comment_id: int | None) -> Finding:
        """Record that a finding reached GitHub.

        Args:
            finding: The finding that was posted.
            github_comment_id: The comment/annotation id GitHub returned, or
                ``None`` when it was folded into the summary comment rather than
                posted inline.

        Returns:
            The updated finding.

        """
        return self.update(
            finding,
            status=FindingStatus.PUBLISHED,
            github_comment_id=int(github_comment_id) if github_comment_id else None,
            published_at=datetime.now(tz=UTC),
        )

    def mark_suppressed(self, finding: Finding, *, reason: str | None = None) -> Finding:
        """Record that a finding was filtered out before publication.

        Suppressed findings are kept rather than deleted: they are the audit
        trail for why the filter dropped something, and the raw material for
        tuning the confidence threshold.

        Args:
            finding: The finding that was dropped.
            reason: Short explanation, appended to ``evidence`` when given.

        Returns:
            The updated finding.

        """
        values: dict[str, Any] = {"status": FindingStatus.SUPPRESSED}
        if reason:
            values["evidence"] = [*list(finding.evidence or []), f"suppressed: {reason}"]
        return self.update(finding, **values)

    # ------------------------------------------------------------------ reads --

    def for_analysis(
        self,
        pr_analysis_id: uuid.UUID,
        *,
        status: FindingStatus | str | None = None,
        min_severity: Severity | str | None = None,
    ) -> list[Finding]:
        """Return an analysis' findings, most severe first.

        Ordering is by severity (critical first), then confidence, then file and
        line -- the order a reviewer wants to read them in, and the order the
        review publisher walks when it applies the inline-comment cap.

        Args:
            pr_analysis_id: The analysis to read.
            status: Optional status filter (``pending``, ``published``,
                ``suppressed``, ``resolved``).
            min_severity: Drop anything less severe than this.

        Returns:
            The matching findings.

        """
        stmt = select(Finding).where(Finding.pr_analysis_id == pr_analysis_id)
        if status is not None:
            stmt = stmt.where(Finding.status == FindingStatus(status))
        allowed = _severities_at_least(min_severity)
        if allowed is not None:
            stmt = stmt.where(Finding.severity.in_(allowed))
        stmt = stmt.order_by(
            _severity_rank().desc(),
            Finding.confidence.desc(),
            Finding.file_path.asc(),
            Finding.line.asc().nulls_first(),
        )
        return list(self.db.execute(stmt).scalars().all())

    def for_pull_request(
        self,
        pull_request_id: uuid.UUID,
        *,
        status: FindingStatus | str | None = None,
    ) -> list[Finding]:
        """Return every finding recorded against a pull request, most severe first.

        Args:
            pull_request_id: The pull request to read.
            status: Optional status filter.

        Returns:
            The matching findings across all of the PR's analyses.

        """
        stmt = select(Finding).where(Finding.pull_request_id == pull_request_id)
        if status is not None:
            stmt = stmt.where(Finding.status == FindingStatus(status))
        stmt = stmt.order_by(
            _severity_rank().desc(),
            Finding.created_at.desc(),
        )
        return list(self.db.execute(stmt).scalars().all())

    def suppressed(self, pr_analysis_id: uuid.UUID) -> list[Finding]:
        """Return the findings the filter dropped for one analysis.

        Args:
            pr_analysis_id: The analysis to inspect.

        Returns:
            The suppressed findings, most severe first.

        """
        return self.for_analysis(pr_analysis_id, status=FindingStatus.SUPPRESSED)

    def counts_by_severity(self, pr_analysis_id: uuid.UUID) -> dict[str, int]:
        """Return ``{severity value: count}`` for one analysis.

        Feeds the check-run conclusion, the PR summary header and
        ``PRAnalysisRead.findings_summary``.

        Args:
            pr_analysis_id: The analysis to summarise.

        Returns:
            Counts keyed by severity value.  Severities with no findings are
            omitted; treat a miss as ``0``.

        """
        rows = self.db.execute(
            select(Finding.severity, func.count(Finding.id))
            .where(Finding.pr_analysis_id == pr_analysis_id)
            .group_by(Finding.severity)
        ).all()
        return {_enum_value(severity): int(count) for severity, count in rows}

    def counts_by_severity_for_status(
        self,
        pr_analysis_id: uuid.UUID,
        status: FindingStatus | str,
    ) -> dict[str, int]:
        """Like :meth:`counts_by_severity`, restricted to one publication status.

        Args:
            pr_analysis_id: The analysis to summarise.
            status: The status to count (usually ``published``).

        Returns:
            Counts keyed by severity value.

        """
        rows = self.db.execute(
            select(Finding.severity, func.count(Finding.id))
            .where(
                Finding.pr_analysis_id == pr_analysis_id,
                Finding.status == FindingStatus(status),
            )
            .group_by(Finding.severity)
        ).all()
        return {_enum_value(severity): int(count) for severity, count in rows}

    def existing_dedupe_keys(self, pr_analysis_id: uuid.UUID) -> set[str]:
        """Return the dedupe keys already stored for an analysis.

        Callers use this to skip work entirely -- there is no point asking an LLM
        to explain a finding that is already on the pull request.

        Args:
            pr_analysis_id: The analysis to inspect.

        Returns:
            The set of stored ``dedupe_key`` values.

        """
        rows = self.db.execute(
            select(Finding.dedupe_key).where(Finding.pr_analysis_id == pr_analysis_id)
        ).scalars()
        return {str(key) for key in rows}

    def count_for_analysis(
        self,
        pr_analysis_id: uuid.UUID,
        *,
        status: FindingStatus | str | None = None,
    ) -> int:
        """Count an analysis' findings.

        Args:
            pr_analysis_id: The analysis to count.
            status: Optional status filter.

        Returns:
            The number of matching findings.

        """
        stmt = select(func.count(Finding.id)).where(Finding.pr_analysis_id == pr_analysis_id)
        if status is not None:
            stmt = stmt.where(Finding.status == FindingStatus(status))
        return int(self.db.execute(stmt).scalar_one() or 0)


def _severity_rank() -> Any:
    """Build the SQL CASE that orders ``findings.severity`` by real severity.

    The column stores a string, so ``ORDER BY severity`` would sort
    alphabetically -- putting ``critical`` below ``info``.  This maps each value
    onto :data:`~app.models.enums.SEVERITY_ORDER` instead.
    """
    return case(
        *[(Finding.severity == severity, rank) for severity, rank in SEVERITY_ORDER.items()],
        else_=-1,
    )


def _severities_at_least(minimum: Severity | str | None) -> list[Severity] | None:
    """Return every severity at least as severe as ``minimum``, or ``None``."""
    if minimum is None:
        return None
    floor = SEVERITY_ORDER[Severity(minimum)]
    return [severity for severity, rank in SEVERITY_ORDER.items() if rank >= floor]


def _finding_rank(row: Mapping[str, Any]) -> tuple[float, int]:
    """Rank a candidate row for in-batch deduplication: confidence, then severity."""
    severity = row.get("severity")
    severity_rank = SEVERITY_ORDER.get(severity, 0) if isinstance(severity, Severity) else 0
    return (float(row.get("confidence") or 0.0), severity_rank)


def _coerce(enum_cls: Any, value: Any, default: Any) -> Any:
    """Coerce a string or enum member into ``enum_cls``, falling back to ``default``."""
    if isinstance(value, enum_cls):
        return value
    if value is None:
        return default
    try:
        return enum_cls(str(value).strip().casefold())
    except ValueError:
        logger.debug("finding_unknown_enum_value", enum=enum_cls.__name__, value=str(value))
        return default


def _enum_value(value: Any) -> str:
    """Return an enum member's ``.value``, or the value itself if it is a string."""
    return str(getattr(value, "value", value))
