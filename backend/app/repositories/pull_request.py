"""Data access for :class:`~app.models.pull_request.PullRequest`.

A pull request row is a mirror of GitHub's, kept in sync from webhooks.  The
column that matters most is ``head_sha``: it moves on every
``pull_request.synchronize`` delivery, and each distinct ``(pull_request,
head_sha)`` pair gets exactly one
:class:`~app.models.pr_analysis.PRAnalysis`.  That pairing is what makes
webhook redelivery a no-op instead of a duplicate review (ADR-0007).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, func, select

from app.core.logging import get_logger
from app.core.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE
from app.models.enums import PullRequestStatus
from app.models.pull_request import PullRequest
from app.models.repository import Repository
from app.repositories.base import BaseRepo
from app.repositories.installation import as_mapping, parse_github_timestamp

__all__ = ["PullRequestRepo"]

logger = get_logger(__name__)


class PullRequestRepo(BaseRepo[PullRequest]):
    """Data access for mirrored GitHub pull requests."""

    model = PullRequest

    # ------------------------------------------------------------------ reads --

    def open_counts_for(self, repository_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
        """Count open pull requests for many repositories in one query.

        Returns a mapping of repository id to count, omitting repositories with none --
        callers should treat a missing key as zero.

        Exists so the repository list endpoint can fill ``open_pr_count`` for a whole
        page at once. The alternative, which is what clients did before, is one request
        per repository purely to read a total.
        """
        if not repository_ids:
            return {}

        rows = self.db.execute(
            select(PullRequest.repository_id, func.count(PullRequest.id))
            .where(
                PullRequest.repository_id.in_(list(repository_ids)),
                PullRequest.status == PullRequestStatus.OPEN,
            )
            .group_by(PullRequest.repository_id)
        ).all()
        return {repository_id: int(count) for repository_id, count in rows}

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[PullRequest]]:
        """Return ``select(PullRequest)`` filtered to one repository.

        Args:
            repository_id: The repository whose pull requests to select.

        Returns:
            A scoped statement.

        """
        return select(PullRequest).where(PullRequest.repository_id == repository_id)

    def get_for_org(
        self,
        pull_request_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> PullRequest | None:
        """Fetch one pull request, scoped to its tenant.

        Pull requests are only reachable through their repository, so tenant
        isolation is enforced by joining ``repositories`` -- never by trusting
        the id in the URL (ADR-0014).

        Args:
            pull_request_id: The id from the request.
            organization_id: The caller's organization.

        Returns:
            The pull request, or ``None`` when it does not exist or belongs to
            another organization.

        """
        stmt = (
            select(PullRequest)
            .join(Repository, Repository.id == PullRequest.repository_id)
            .where(
                PullRequest.id == pull_request_id,
                Repository.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_by_github_id(
        self,
        repository_id: uuid.UUID,
        github_pr_id: int,
    ) -> PullRequest | None:
        """Fetch a pull request by GitHub's numeric id within a repository.

        Args:
            repository_id: The repository the PR belongs to.
            github_pr_id: GitHub's numeric pull-request id (not the number).

        Returns:
            The pull request, or ``None``.

        """
        if not github_pr_id:
            return None
        stmt = (
            select(PullRequest)
            .where(
                PullRequest.repository_id == repository_id,
                PullRequest.github_pr_id == int(github_pr_id),
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_by_number(self, repository_id: uuid.UUID, number: int) -> PullRequest | None:
        """Fetch a pull request by its human-facing number (``#142``).

        Args:
            repository_id: The repository the PR belongs to.
            number: The pull-request number shown in the GitHub UI.

        Returns:
            The pull request, or ``None``.

        """
        stmt = (
            select(PullRequest)
            .where(
                PullRequest.repository_id == repository_id,
                PullRequest.number == int(number),
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_repository(
        self,
        repository_id: uuid.UUID,
        *,
        status: PullRequestStatus | str | None = None,
        page: int = DEFAULT_PAGE,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[PullRequest], int]:
        """Return one page of a repository's pull requests plus the total.

        Args:
            repository_id: The repository to list.
            status: Optional status filter (``open``/``closed``/``merged``).
            page: 1-based page number.
            page_size: Rows per page.

        Returns:
            ``(rows, total)``, newest first by GitHub's ``opened_at`` and then by
            PR number so ordering stays stable when timestamps tie.

        """
        stmt = self.for_repository(repository_id)
        if status is not None:
            stmt = stmt.where(PullRequest.status == PullRequestStatus(status))
        stmt = stmt.order_by(
            PullRequest.opened_at.desc().nulls_last(),
            PullRequest.number.desc(),
        )
        return self.paginate(stmt, page, page_size)

    def open_count(self, repository_id: uuid.UUID) -> int:
        """Count the repository's open pull requests.

        Args:
            repository_id: The repository to count.

        Returns:
            The number of pull requests in the ``open`` state.

        """
        stmt = select(func.count(PullRequest.id)).where(
            PullRequest.repository_id == repository_id,
            PullRequest.status == PullRequestStatus.OPEN,
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    # ----------------------------------------------------------------- writes --

    def upsert_from_webhook(
        self,
        repository: Repository,
        payload: Mapping[str, Any],
    ) -> tuple[PullRequest, bool]:
        """Create or refresh a pull request from a GitHub payload.

        Accepts either the full webhook body (which nests the PR under
        ``"pull_request"``) or the pull-request object itself, so the same call
        works for a webhook and for a REST backfill.

        Matching is on GitHub's numeric id, falling back to the PR number, so a
        redelivered ``synchronize`` updates the existing row and advances
        ``head_sha`` instead of inserting a rival PR.  ``status`` is derived from
        GitHub's ``state`` plus ``merged``, because GitHub reports a merged PR as
        simply "closed".

        Args:
            repository: The repository the pull request belongs to.
            payload: The webhook body, or its ``pull_request`` object.

        Returns:
            ``(pull_request, created)``.

        Raises:
            ValueError: If the payload carries neither an id nor a number.

        """
        data = _pull_request_object(payload)
        github_pr_id = int(data.get("id") or 0)
        number = int(data.get("number") or 0)
        if not github_pr_id and not number:
            raise ValueError("payload does not contain a pull request id or number")

        base = as_mapping(data.get("base"))
        head = as_mapping(data.get("head"))
        user = as_mapping(data.get("user"))
        merged_at = parse_github_timestamp(data.get("merged_at"))
        closed_at = parse_github_timestamp(data.get("closed_at"))

        fields: dict[str, Any] = {
            "number": number,
            "title": str(data.get("title") or ""),
            "body": data.get("body") or None,
            "author_login": user.get("login") or None,
            "author_avatar_url": user.get("avatar_url") or None,
            "base_ref": str(base.get("ref") or data.get("base_ref") or ""),
            "head_ref": str(head.get("ref") or data.get("head_ref") or ""),
            "base_sha": str(base.get("sha") or data.get("base_sha") or ""),
            "head_sha": str(head.get("sha") or data.get("head_sha") or ""),
            "status": _derive_status(data, merged_at),
            "is_draft": bool(data.get("draft", False)),
            "additions": int(data.get("additions") or 0),
            "deletions": int(data.get("deletions") or 0),
            "changed_files": int(data.get("changed_files") or 0),
            "html_url": str(data.get("html_url") or ""),
            "opened_at": parse_github_timestamp(data.get("created_at")),
            "closed_at": closed_at,
            "merged_at": merged_at,
        }

        existing = self.get_by_github_id(repository.id, github_pr_id)
        if existing is None and number:
            existing = self.get_by_number(repository.id, number)
        if existing is not None:
            if github_pr_id and existing.github_pr_id != github_pr_id:
                fields["github_pr_id"] = github_pr_id
            self.update(existing, **fields)
            return existing, False

        pull_request = self.create(
            repository_id=repository.id,
            github_pr_id=github_pr_id,
            **fields,
        )
        logger.info(
            "pull_request_recorded",
            repository_id=str(repository.id),
            pull_request_id=str(pull_request.id),
            number=number,
        )
        return pull_request, True

    def mark_closed(
        self,
        pull_request: PullRequest,
        *,
        at: datetime | None = None,
    ) -> PullRequest:
        """Mark a pull request closed without merging.

        Args:
            pull_request: The pull request to close.
            at: Close timestamp; defaults to now (UTC).

        Returns:
            The updated pull request.

        """
        return self.update(
            pull_request,
            status=PullRequestStatus.CLOSED,
            closed_at=at or pull_request.closed_at or datetime.now(tz=UTC),
        )

    def mark_merged(
        self,
        pull_request: PullRequest,
        *,
        at: datetime | None = None,
    ) -> PullRequest:
        """Mark a pull request merged.

        ``merged`` is tracked separately from ``closed`` because a merged PR is
        the one whose risk score turned out to matter -- it is the training
        signal for the defect model and the input to the risk trend chart.

        Args:
            pull_request: The pull request to mark.
            at: Merge timestamp; defaults to now (UTC).

        Returns:
            The updated pull request.

        """
        merged_at = at or pull_request.merged_at or datetime.now(tz=UTC)
        return self.update(
            pull_request,
            status=PullRequestStatus.MERGED,
            merged_at=merged_at,
            closed_at=pull_request.closed_at or merged_at,
        )

    def set_head_sha(self, pull_request: PullRequest, head_sha: str) -> PullRequest:
        """Advance the pull request's head commit.

        Args:
            pull_request: The pull request being synchronised.
            head_sha: The new head commit sha.

        Returns:
            The updated pull request.

        """
        return self.update(pull_request, head_sha=str(head_sha).strip())


def _pull_request_object(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``pull_request`` object from a webhook body, or the body itself."""
    nested = payload.get("pull_request")
    return nested if isinstance(nested, Mapping) else payload


def _derive_status(data: Mapping[str, Any], merged_at: datetime | None) -> PullRequestStatus:
    """Map GitHub's ``state`` + ``merged`` onto :class:`PullRequestStatus`.

    GitHub reports a merged pull request as ``state="closed"`` with
    ``merged=true``, so the two have to be read together; CodeLens keeps them
    apart because "merged" and "abandoned" mean very different things for risk.
    """
    if data.get("merged") or merged_at is not None:
        return PullRequestStatus.MERGED
    state = str(data.get("state") or "open").strip().casefold()
    if state == "closed":
        return PullRequestStatus.CLOSED
    return PullRequestStatus.OPEN
