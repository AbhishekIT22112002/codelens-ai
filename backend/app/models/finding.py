"""The :class:`Finding` model — one actionable issue attached to a PR."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin
from app.models.enums import (
    FindingCategory,
    FindingSource,
    FindingStatus,
    Severity,
    sa_enum,
)

if TYPE_CHECKING:
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository
    from app.models.symbol import Symbol

__all__ = ["DEDUPE_LINE_BUCKET", "Finding"]

#: Line numbers are bucketed to this granularity before hashing, so that a
#: finding which drifts by a few lines between two pushes still dedupes.
DEDUPE_LINE_BUCKET = 5

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")


class Finding(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """A single issue CodeLens is willing to show a human.

    Findings arrive from several producers (see
    :class:`~app.models.enums.FindingSource`) and are funnelled through
    ``app.services.ai.filter.FindingFilter`` before publication: confidence
    threshold, deduplication, severity floor, evidence validation, then a cap on
    inline comments.  ``status`` records where a finding stopped in that
    pipeline, and ``github_comment_id`` / ``published_at`` are only set once it
    actually reached GitHub.

    ``dedupe_key`` (see :meth:`compute_dedupe_key`) is unique per analysis, so
    two producers reporting the same problem at the same place collapse into one
    row rather than two comments.

    ``evidence`` is a list of concrete, checkable statements (for example
    ``"VoyageService calls calculateDraft() at services/voyage.py:88"``).  An
    LLM finding whose evidence cannot be validated against the dependency graph
    is suppressed rather than published.
    """

    __tablename__ = "findings"
    __table_args__ = (
        UniqueConstraint(
            "pr_analysis_id",
            "dedupe_key",
            name="uq_findings_pr_analysis_id_dedupe_key",
        ),
        Index("ix_findings_pr_analysis_id", "pr_analysis_id"),
        Index("ix_findings_pull_request_id", "pull_request_id"),
        Index("ix_findings_repository_id", "repository_id"),
        Index("ix_findings_severity", "severity"),
        Index("ix_findings_category", "category"),
        Index("ix_findings_dedupe_key", "dedupe_key"),
    )
    __repr_fields__ = ("severity", "category", "title")

    pr_analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pr_analyses.id", ondelete="CASCADE"),
        nullable=False,
    )
    pull_request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pull_requests.id", ondelete="CASCADE"),
        nullable=False,
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL"),
        nullable=True,
    )
    file_path: Mapped[str] = mapped_column(nullable=False)
    line: Mapped[int | None] = mapped_column(nullable=True)
    end_line: Mapped[int | None] = mapped_column(nullable=True)
    severity: Mapped[Severity] = mapped_column(sa_enum(Severity), nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False, default=0.0)
    category: Mapped[FindingCategory] = mapped_column(
        sa_enum(FindingCategory),
        nullable=False,
    )
    source: Mapped[FindingSource] = mapped_column(sa_enum(FindingSource), nullable=False)
    status: Mapped[FindingStatus] = mapped_column(
        sa_enum(FindingStatus),
        nullable=False,
        default=FindingStatus.PENDING,
    )
    title: Mapped[str] = mapped_column(nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    suggested_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    suggested_tests: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    rule_id: Mapped[str | None] = mapped_column(nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    github_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(nullable=True)

    pr_analysis: Mapped[PRAnalysis] = relationship(back_populates="findings")
    pull_request: Mapped[PullRequest] = relationship(back_populates="findings")
    repository: Mapped[Repository] = relationship(back_populates="findings")
    symbol: Mapped[Symbol | None] = relationship(back_populates="findings")

    @staticmethod
    def compute_dedupe_key(
        category: FindingCategory | str,
        file_path: str,
        line: int | None,
        title: str,
    ) -> str:
        """Return the stable 64-character sha256 identity of a finding.

        The key is deliberately fuzzy in two places so that the *same* problem
        reported twice collapses to one row:

        * ``line`` is floored to the nearest multiple of
          :data:`DEDUPE_LINE_BUCKET`, absorbing the small drift caused by edits
          above the finding.
        * ``title`` is lowercased and reduced to alphanumeric words, absorbing
          punctuation, backticks and casing differences between a rule-based
          title and the LLM's phrasing of the same thing.

        Args:
            category: Finding category, as an enum member or its string value.
            file_path: Repository-relative path the finding points at.
            line: 1-based line number, or ``None`` for a file-level finding.
            title: Short human-readable title of the finding.

        Returns:
            A lowercase hexadecimal sha256 digest, exactly 64 characters long.

        """
        category_value = category.value if isinstance(category, FindingCategory) else str(category)
        parts = (
            category_value.strip().lower(),
            _normalize_path(file_path),
            _bucket_line(line),
            _normalize_title(title),
        )
        digest = hashlib.sha256("\x1f".join(parts).encode("utf-8"))
        return digest.hexdigest()


def _normalize_path(file_path: str) -> str:
    """Normalise a path to forward slashes with no leading ``./``."""
    path = file_path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _bucket_line(line: int | None) -> str:
    """Floor a line number to the nearest :data:`DEDUPE_LINE_BUCKET` boundary."""
    if line is None or line < 0:
        return "-"
    return str((line // DEDUPE_LINE_BUCKET) * DEDUPE_LINE_BUCKET)


def _normalize_title(title: str) -> str:
    """Reduce a title to lowercase alphanumeric words joined by single spaces."""
    lowered = _WHITESPACE_RE.sub(" ", title).strip().casefold()
    return _NON_ALNUM_RE.sub(" ", lowered).strip()
