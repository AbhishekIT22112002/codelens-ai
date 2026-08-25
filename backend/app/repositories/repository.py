"""Data access for :class:`~app.models.repository.Repository` -- connected Git repositories.

This module is the tenant boundary in practice.  ADR-0014 makes organization
scoping structural rather than conventional, so **every** public method here
takes an ``organization_id`` and filters on it, and a repository that belongs to
another tenant is reported as *absent* rather than *forbidden* -- returning 403
would confirm the id exists and let an attacker enumerate other customers.

The one exception is :meth:`RepositoryRepo.stats`, which takes an already-resolved
``repository_id``; it accepts an optional ``organization_id`` so a caller that has
not yet verified ownership can still be safe.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, func, or_, select

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE
from app.models.enums import RepositoryVersionStatus
from app.models.file import File
from app.models.github_installation import GitHubInstallation
from app.models.relationship import Relationship
from app.models.repository import Repository
from app.models.repository_version import RepositoryVersion
from app.models.symbol import Symbol
from app.repositories.base import LIKE_ESCAPE_CHAR, BaseRepo, escape_like
from app.repositories.installation import as_mapping
from app.repositories.version import VersionRepo

__all__ = ["RepositoryRepo"]

logger = get_logger(__name__)

#: Shape returned by :meth:`RepositoryRepo.stats` when nothing is indexed yet.
_EMPTY_STATS: dict[str, Any] = {
    "files": 0,
    "symbols": 0,
    "relationships": 0,
    "loc": 0,
    "languages": {},
}


class RepositoryRepo(BaseRepo[Repository]):
    """Data access for Git repositories, always scoped to one organization.

    Note:
        "Repo" in this class name means the data-access pattern; the *rows* it
        manages are Git repositories.  ``RepositoryRepo`` is therefore the one
        place in the package where both senses of the word meet.

    """

    model = Repository

    # ------------------------------------------------------------------ reads --

    def get_for_org(
        self,
        repository_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> Repository | None:
        """Fetch one repository, scoped to its tenant.

        This is the lookup ``app.api.deps.get_repository_for_user`` is built on:
        an id from a URL is only ever resolved together with the caller's
        organization.

        Args:
            repository_id: The repository id from the request.
            organization_id: The caller's organization.

        Returns:
            The repository, or ``None`` when it does not exist *or* belongs to
            another organization -- the two are deliberately indistinguishable.

        """
        stmt = (
            select(Repository)
            .where(
                Repository.id == repository_id,
                Repository.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_or_404_for_org(
        self,
        repository_id: uuid.UUID,
        organization_id: uuid.UUID,
        *,
        detail: str | None = None,
    ) -> Repository:
        """Fetch one repository for a tenant or raise :class:`NotFoundError`.

        Args:
            repository_id: The repository id from the request.
            organization_id: The caller's organization.
            detail: Optional message override.

        Returns:
            The repository.

        Raises:
            NotFoundError: When the repository does not exist or is owned by
                another organization (404, never 403 -- see the module docstring).

        """
        repository = self.get_for_org(repository_id, organization_id)
        if repository is None:
            raise NotFoundError(
                detail or "Repository not found",
                details={"resource": "Repository", "id": str(repository_id)},
            )
        return repository

    def get_by_github_id(
        self,
        organization_id: uuid.UUID,
        github_repo_id: int,
    ) -> Repository | None:
        """Fetch a repository by GitHub's numeric id within a tenant.

        ``(organization_id, github_repo_id)`` is the table's unique key, and the
        numeric id is stable across renames -- prefer it over ``full_name``
        whenever a webhook supplies it.

        Args:
            organization_id: The owning organization.
            github_repo_id: GitHub's numeric repository id.

        Returns:
            The repository, or ``None``.

        """
        if not github_repo_id:
            return None
        stmt = (
            select(Repository)
            .where(
                Repository.organization_id == organization_id,
                Repository.github_repo_id == int(github_repo_id),
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_by_full_name(
        self,
        organization_id: uuid.UUID,
        full_name: str,
    ) -> Repository | None:
        """Fetch a repository by ``"owner/name"`` within a tenant.

        Args:
            organization_id: The owning organization.
            full_name: GitHub full name, matched case-insensitively.

        Returns:
            The repository, or ``None``.

        """
        normalized = str(full_name or "").strip().casefold()
        if not normalized:
            return None
        stmt = (
            select(Repository)
            .where(
                Repository.organization_id == organization_id,
                func.lower(Repository.full_name) == normalized,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_org(
        self,
        organization_id: uuid.UUID,
        *,
        q: str | None = None,
        page: int = DEFAULT_PAGE,
        page_size: int = DEFAULT_PAGE_SIZE,
        is_active: bool | None = True,
        analysis_enabled: bool | None = None,
        installation_id: uuid.UUID | None = None,
    ) -> tuple[list[Repository], int]:
        """Return one page of a tenant's repositories plus the total count.

        Args:
            organization_id: The tenant to list.
            q: Optional case-insensitive substring matched against ``full_name``
                and ``name``.  ``LIKE`` metacharacters in ``q`` are escaped.
            page: 1-based page number.
            page_size: Rows per page (clamped to ``1..100``).
            is_active: Filter on ``is_active``; pass ``None`` for both.
            analysis_enabled: Filter on ``analysis_enabled``; ``None`` for both.
            installation_id: Restrict to one GitHub App installation
                (the ``github_installations.id`` UUID).

        Returns:
            ``(rows, total)``, ordered by ``full_name``.

        """
        stmt = self.for_org(organization_id)
        if is_active is not None:
            stmt = stmt.where(Repository.is_active.is_(is_active))
        if analysis_enabled is not None:
            stmt = stmt.where(Repository.analysis_enabled.is_(analysis_enabled))
        if installation_id is not None:
            stmt = stmt.where(Repository.installation_id == installation_id)
        term = str(q or "").strip()
        if term:
            pattern = f"%{escape_like(term)}%"
            stmt = stmt.where(
                or_(
                    Repository.full_name.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
                    Repository.name.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
                )
            )
        stmt = stmt.order_by(Repository.full_name.asc())
        return self.paginate(stmt, page, page_size)

    def for_org(self, organization_id: uuid.UUID) -> Select[tuple[Repository]]:
        """Return ``select(Repository)`` pre-filtered to one organization.

        Subclasses of this module's callers build on this so the tenant filter
        can never be forgotten halfway through composing a query.

        Args:
            organization_id: The tenant to scope to.

        Returns:
            A tenant-scoped statement.

        """
        return select(Repository).where(Repository.organization_id == organization_id)

    def count_for_org(self, organization_id: uuid.UUID, *, is_active: bool | None = True) -> int:
        """Count a tenant's repositories.

        Args:
            organization_id: The tenant to count.
            is_active: Filter on ``is_active``; ``None`` counts both.

        Returns:
            The number of repositories.

        """
        stmt = (
            select(func.count())
            .select_from(Repository)
            .where(Repository.organization_id == organization_id)
        )
        if is_active is not None:
            stmt = stmt.where(Repository.is_active.is_(is_active))
        return int(self.db.execute(stmt).scalar_one() or 0)

    # ----------------------------------------------------------------- writes --

    def upsert_from_github(
        self,
        organization_id: uuid.UUID,
        installation: GitHubInstallation | None,
        payload: Mapping[str, Any],
    ) -> tuple[Repository, bool]:
        """Create or refresh a repository from a GitHub API/webhook object.

        Matched first on GitHub's numeric id (stable across renames) and then on
        ``full_name``, so a renamed repository updates in place instead of
        duplicating.  Locally-managed columns -- ``analysis_enabled``,
        ``risk_profile_id``, ``settings``, ``last_indexed_*`` -- are never
        touched here; only what GitHub owns is refreshed.

        Args:
            organization_id: Tenant that will own the repository.
            installation: The installation granting access, or ``None`` for a
                repository connected from a public clone URL.
            payload: A GitHub repository object (from the REST API or the
                ``repository`` block of a webhook).

        Returns:
            ``(repository, created)``.

        Raises:
            ValueError: If the payload has neither an ``id`` nor a ``full_name``.

        """
        github_repo_id = int(payload.get("id") or 0)
        full_name = str(payload.get("full_name") or "").strip()
        if not github_repo_id and not full_name:
            raise ValueError("payload must contain a repository id or full_name")

        owner_block = as_mapping(payload.get("owner"))
        owner = str(owner_block.get("login") or payload.get("owner") or "")
        name = str(payload.get("name") or "")
        if full_name and (not owner or not name) and "/" in full_name:
            owner, _, name = full_name.partition("/")
        if not full_name and owner and name:
            full_name = f"{owner}/{name}"

        fields: dict[str, Any] = {
            "full_name": full_name,
            "name": name,
            "owner": owner,
            "default_branch": str(payload.get("default_branch") or "main"),
            "is_private": bool(payload.get("private", False)),
            "clone_url": str(payload.get("clone_url") or f"https://github.com/{full_name}.git"),
            "html_url": str(payload.get("html_url") or f"https://github.com/{full_name}"),
            "primary_language": payload.get("language") or None,
        }
        if installation is not None:
            fields["installation_id"] = installation.id

        existing = self.get_by_github_id(organization_id, github_repo_id)
        if existing is None and full_name:
            existing = self.get_by_full_name(organization_id, full_name)
        if existing is not None:
            if github_repo_id and existing.github_repo_id != github_repo_id:
                fields["github_repo_id"] = github_repo_id
            self.update(existing, **fields)
            return existing, False

        repository = self.create(
            organization_id=organization_id,
            github_repo_id=github_repo_id,
            **fields,
        )
        logger.info(
            "repository_connected",
            repository_id=str(repository.id),
            organization_id=str(organization_id),
            full_name=full_name,
        )
        return repository, True

    def set_last_indexed(
        self,
        repository: Repository,
        sha: str,
        at: datetime | None = None,
    ) -> Repository:
        """Record the commit of the most recent successful index.

        ``last_indexed_sha`` is the default baseline for incremental pull-request
        analysis (ADR-0016), so it must only be advanced once a version has
        actually reached ``INDEXED``.

        Args:
            repository: The repository that was indexed.
            sha: The indexed commit sha.
            at: Completion timestamp; defaults to now (UTC).

        Returns:
            The updated repository.

        """
        return self.update(
            repository,
            last_indexed_sha=str(sha),
            last_indexed_at=at or datetime.now(tz=UTC),
        )

    def set_active(self, repository: Repository, *, is_active: bool) -> Repository:
        """Connect or disconnect a repository without deleting its history.

        Args:
            repository: The repository to change.
            is_active: ``False`` hides it from the dashboard and stops analysis.

        Returns:
            The updated repository.

        """
        return self.update(repository, is_active=is_active)

    def apply_settings(
        self,
        repository: Repository,
        settings: Mapping[str, Any],
        *,
        replace: bool = False,
    ) -> Repository:
        """Merge (or replace) the repository's JSONB settings blob.

        The attribute is rebound rather than mutated in place, because plain
        ``dict`` JSONB values are not change-tracked by the unit of work.

        Args:
            repository: The repository to change.
            settings: Keys to write.
            replace: ``True`` discards the existing keys instead of merging.

        Returns:
            The updated repository.

        """
        merged = dict(settings) if replace else {**repository.settings, **dict(settings)}
        return self.update(repository, settings=merged)

    # ------------------------------------------------------------------ stats --

    def stats(
        self,
        repository_id: uuid.UUID,
        *,
        organization_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Summarise the latest **indexed** version of a repository.

        Feeds ``RepositoryStats`` on ``GET /repositories/{id}``.  Everything is
        computed from the latest version whose status is ``INDEXED`` -- a
        half-finished or failed index never shows up in the dashboard counts.

        Args:
            repository_id: The repository to summarise.  Callers that reached
                this id through :meth:`get_for_org` have already proved
                ownership.
            organization_id: When given, the query is additionally joined to
                ``repositories`` and filtered on the tenant, so an unverified id
                cannot leak another organization's counts.

        Returns:
            ``{"files": int, "symbols": int, "relationships": int, "loc": int,
            "languages": {language_value: file_count}}`` -- all zeros and an
            empty mapping when the repository has never been indexed.

        """
        version = VersionRepo(self.db).latest_indexed(
            repository_id,
            organization_id=organization_id,
        )
        if version is None:
            return dict(_EMPTY_STATS)

        file_totals = self.db.execute(
            select(
                func.count(File.id),
                func.coalesce(func.sum(File.loc), 0),
            ).where(File.repository_version_id == version.id)
        ).one()

        languages = {
            str(getattr(language, "value", language)): int(count)
            for language, count in self.db.execute(
                select(File.language, func.count(File.id))
                .where(File.repository_version_id == version.id)
                .group_by(File.language)
                .order_by(func.count(File.id).desc())
            ).all()
        }

        symbol_count = int(
            self.db.execute(
                select(func.count(Symbol.id)).where(Symbol.repository_version_id == version.id)
            ).scalar_one()
            or 0
        )
        relationship_count = int(
            self.db.execute(
                select(func.count(Relationship.id)).where(
                    Relationship.repository_version_id == version.id
                )
            ).scalar_one()
            or 0
        )

        return {
            "files": int(file_totals[0] or 0),
            "symbols": symbol_count,
            "relationships": relationship_count,
            "loc": int(file_totals[1] or 0),
            "languages": languages,
        }

    def indexed_version_ids(self, repository_id: uuid.UUID) -> list[uuid.UUID]:
        """Return the ids of every fully indexed version, newest first.

        Args:
            repository_id: The repository to inspect.

        Returns:
            Version ids ordered by ``indexed_at`` descending.

        """
        stmt = (
            select(RepositoryVersion.id)
            .where(
                RepositoryVersion.repository_id == repository_id,
                RepositoryVersion.status == RepositoryVersionStatus.INDEXED,
            )
            .order_by(RepositoryVersion.indexed_at.desc().nulls_last())
        )
        return list(self.db.execute(stmt).scalars().all())
