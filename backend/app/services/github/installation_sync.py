"""Reconciling a GitHub App installation's repository list with our own.

Webhook payloads describe repositories sparsely — an id, a name and a private flag — so an
``installation`` or ``installation_repositories`` delivery cannot fill in a default branch
or a clone URL. This module is the authoritative refresh: it asks
``GET /installation/repositories`` (which is scoped to whatever installation minted the
token, and is therefore already the tenant boundary), upserts every repository it returns
under that installation's organization, and deactivates the ones that dropped out of the
installation's selection.

Deactivating rather than deleting is deliberate: a repository removed from an installation
keeps its versions, symbols, analyses and findings, so the dashboard history stays intact
and re-adding it later just flips the flag back.

Nothing here commits — the caller owns the transaction (``app.core.db.session_scope`` in
the ``codelens.sync_installation`` task, ``get_db`` behind
``POST /github/installations/{id}/sync``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.repositories.repository import RepositoryRepo
from app.services.github.app_auth import GitHubAppAuth

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.github_installation import GitHubInstallation
    from app.models.repository import Repository
    from app.services.github.client import GitHubClient

__all__ = ["sync_installation_repositories"]

logger = get_logger(__name__)


def sync_installation_repositories(
    db: Session,
    installation: GitHubInstallation,
    *,
    client: GitHubClient | None = None,
    auth: GitHubAppAuth | None = None,
) -> list[Repository]:
    """Reconcile one installation's repositories and return the live set.

    Args:
        db: An open session owned by the caller. Not committed here.
        installation: The installation to sync. Its ``organization_id`` is the tenant
            every repository is written under — the id is never taken from the payload,
            which is what keeps a shared installation from leaking across tenants
            (ADR-0014).
        client: An authenticated client to reuse. When omitted, one is minted for this
            installation and closed before returning.
        auth: The :class:`~app.services.github.app_auth.GitHubAppAuth` used to mint that
            client. Defaults to a fresh instance built from settings.

    Returns:
        The repositories the installation currently covers, ordered by full name. Empty
        when the installation has been uninstalled.

    Raises:
        ExternalServiceError: When the GitHub App is not configured
            (``github_not_configured``, 503) or GitHub refused the request. The caller
            decides whether that is fatal; nothing has been written when it is raised
            before the first upsert.

    """
    if installation.deleted_at is not None:
        logger.info(
            "installation_sync_skipped_deleted",
            installation_id=installation.installation_id,
        )
        return []

    owns_client = client is None
    active_client = client or (auth or GitHubAppAuth()).installation_client(
        installation.installation_id
    )
    try:
        payloads = active_client.list_installation_repositories()
    finally:
        if owns_client:
            active_client.close()

    repositories = RepositoryRepo(db)
    organization_id = installation.organization_id
    live: list[Repository] = []
    seen_github_ids: set[int] = set()
    created_count = 0

    for payload in payloads:
        github_repo_id = _optional_int(payload.get("id"))
        if github_repo_id is None and not payload.get("full_name"):
            continue
        repository, created = repositories.upsert_from_github(
            organization_id,
            installation,
            payload,
        )
        # The installation covers it, so it is connected again. A user's own opt-out lives
        # in ``analysis_enabled``, which this never touches.
        if not repository.is_active:
            repositories.set_active(repository, is_active=True)
        live.append(repository)
        created_count += int(created)
        if github_repo_id is not None:
            seen_github_ids.add(github_repo_id)
        else:
            seen_github_ids.add(repository.github_repo_id)

    deactivated = _deactivate_uncovered(repositories, installation, seen_github_ids)

    logger.info(
        "installation_sync_completed",
        installation_id=installation.installation_id,
        organization_id=str(organization_id),
        account_login=installation.account_login,
        repository_selection=installation.repository_selection,
        total=len(live),
        created=created_count,
        deactivated=deactivated,
    )
    live.sort(key=lambda repository: repository.full_name.lower())
    return live


def _deactivate_uncovered(
    repositories: RepositoryRepo,
    installation: GitHubInstallation,
    seen_github_ids: set[int],
) -> int:
    """Deactivate this installation's repositories that GitHub no longer lists.

    Scoped to ``(organization_id, installation_id)``, so a repository connected from a
    public clone URL — or one belonging to a second installation in the same organization
    — is never touched.

    Args:
        repositories: The repository data-access repository.
        installation: The installation being synced.
        seen_github_ids: GitHub ids the sync just confirmed.

    Returns:
        How many repositories were deactivated.

    """
    stale = [
        repository
        for repository in repositories.list(
            filters={
                "organization_id": installation.organization_id,
                "installation_id": installation.id,
                "is_active": True,
            }
        )
        if repository.github_repo_id not in seen_github_ids
    ]
    for repository in stale:
        repositories.set_active(repository, is_active=False)
        logger.info(
            "repository_deactivated",
            repository=repository.full_name,
            repository_id=str(repository.id),
            reason="not_covered_by_installation",
            installation_id=installation.installation_id,
        )
    return len(stale)


def _optional_int(value: Any) -> int | None:
    """Parse a positive int, returning ``None`` for anything else."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None
