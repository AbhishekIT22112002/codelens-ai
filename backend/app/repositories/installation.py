"""Data access for :class:`~app.models.github_installation.GitHubInstallation`.

CodeLens stores no long-lived GitHub credential (ADR-0012): the numeric
``installation_id`` recorded here is enough to mint a short-lived installation
access token on demand.  Nothing in this module may ever write a token, a
private key or a webhook secret into a column, a log line or an exception.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.models.github_installation import GitHubInstallation
from app.repositories.base import BaseRepo
from app.repositories.organization import OrganizationRepo

__all__ = ["InstallationRepo", "as_mapping", "parse_github_timestamp"]

logger = get_logger(__name__)


def parse_github_timestamp(value: Any) -> datetime | None:
    """Parse a GitHub ISO-8601 timestamp into a timezone-aware UTC datetime.

    GitHub emits ``"2026-08-25T10:31:00Z"``; :meth:`datetime.fromisoformat` only
    learned to accept the trailing ``Z`` in Python 3.11, and webhook payloads
    also carry plain integers (Unix seconds) in a few places, so both forms are
    handled here.  Shared by every module in this package that ingests a GitHub
    payload.

    Args:
        value: An ISO-8601 string, a Unix timestamp, an existing ``datetime``,
            or ``None``.

    Returns:
        A timezone-aware UTC ``datetime``, or ``None`` when the value is absent
        or unparseable.

    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def as_mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, otherwise an empty one.

    GitHub payloads nest objects that are sometimes ``null`` (``pull_request.head``
    on a deleted branch, ``repository.owner`` on a sparse webhook), so every
    nested lookup in this package goes through here rather than repeating an
    ``isinstance`` dance at each call site.  Shared by the modules that ingest a
    GitHub payload.

    Args:
        value: A candidate nested object from a GitHub payload.

    Returns:
        The mapping, or ``{}``.

    """
    return value if isinstance(value, Mapping) else {}


def _installation_object(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``installation`` object from a webhook body, or the body itself.

    Callers hand this module either the whole webhook payload (which nests the
    installation under ``"installation"``) or the installation object on its own
    (which is what ``GET /app/installations`` returns).  Both are accepted.
    """
    nested = payload.get("installation")
    return nested if isinstance(nested, Mapping) else payload


class InstallationRepo(BaseRepo[GitHubInstallation]):
    """Data access for GitHub App installations."""

    model = GitHubInstallation

    def get_by_installation_id(self, installation_id: int) -> GitHubInstallation | None:
        """Fetch an installation by GitHub's numeric installation id.

        Args:
            installation_id: The value GitHub sends as
                ``payload["installation"]["id"]``.

        Returns:
            The installation, or ``None``.

        """
        if not installation_id:
            return None
        stmt = (
            select(GitHubInstallation)
            .where(GitHubInstallation.installation_id == int(installation_id))
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_for_org(
        self,
        installation_pk: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> GitHubInstallation | None:
        """Fetch an installation by CodeLens primary key, scoped to a tenant.

        Args:
            installation_pk: The ``github_installations.id`` UUID -- *not* the
                numeric GitHub installation id.
            organization_id: The caller's organization.

        Returns:
            The installation, or ``None`` when it does not exist or belongs to
            another organization (ADR-0014).

        """
        stmt = (
            select(GitHubInstallation)
            .where(
                GitHubInstallation.id == installation_pk,
                GitHubInstallation.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_organization(
        self,
        organization_id: uuid.UUID,
        *,
        include_deleted: bool = False,
    ) -> list[GitHubInstallation]:
        """Return a tenant's installations, newest first.

        Args:
            organization_id: The tenant to list.
            include_deleted: Include installations the app was uninstalled from.

        Returns:
            The matching installations.

        """
        stmt = select(GitHubInstallation).where(
            GitHubInstallation.organization_id == organization_id
        )
        if not include_deleted:
            stmt = stmt.where(GitHubInstallation.deleted_at.is_(None))
        stmt = stmt.order_by(GitHubInstallation.created_at.desc())
        return list(self.db.execute(stmt).scalars().all())

    def upsert_from_webhook(
        self,
        payload: Mapping[str, Any],
        *,
        organization_id: uuid.UUID | None = None,
        create_organization: bool = True,
    ) -> tuple[GitHubInstallation | None, bool]:
        """Create or refresh an installation from a GitHub payload.

        Idempotent by ``installation_id``, so a redelivered ``installation``
        webhook updates the existing row instead of failing on the unique
        constraint.  Re-installing after an uninstall clears ``deleted_at``.

        When the installation is new and no ``organization_id`` is supplied, the
        owning tenant is resolved (and created if necessary) from the payload's
        ``account`` block via
        :meth:`~app.repositories.organization.OrganizationRepo.get_or_create_for_github_account`
        -- an app can be installed by an account that has never signed in.

        Args:
            payload: The webhook body, or just its ``installation`` object.
            organization_id: Tenant to attach a *new* installation to.  Ignored
                for an installation that already exists.
            create_organization: Whether a tenant may be invented from the payload
                when the installation is new and ``organization_id`` is ``None``.
                Webhook callers pass ``False``; see below.

        Returns:
            ``(installation, created)`` -- ``created`` is ``True`` only when a
            new row was inserted.  ``installation`` is ``None`` only when the
            installation is new, no tenant was supplied, and
            ``create_organization`` is ``False``.

        Raises:
            ValueError: If the payload carries no installation id.

        """
        data = _installation_object(payload)
        raw_id = data.get("id")
        if not raw_id:
            raise ValueError("payload does not contain an installation id")
        installation_id = int(raw_id)

        account = as_mapping(data.get("account"))
        account_login = str(account.get("login") or data.get("account_login") or "")
        account_id = int(account.get("id") or data.get("account_id") or 0)
        account_type = str(account.get("type") or data.get("account_type") or "User")

        fields: dict[str, Any] = {
            "account_login": account_login,
            "account_id": account_id,
            "account_type": account_type,
            "target_type": str(data.get("target_type") or account_type),
            "permissions": dict(data.get("permissions") or {}),
            "events": list(data.get("events") or []),
            "repository_selection": str(data.get("repository_selection") or "all"),
            "suspended_at": parse_github_timestamp(data.get("suspended_at")),
        }

        existing = self.get_by_installation_id(installation_id)
        if existing is not None:
            # A re-install reuses the same installation id; un-delete it.
            fields["deleted_at"] = None
            self.update(existing, **fields)
            return existing, False

        if organization_id is None and not create_organization:
            # Nothing to attach this to, and guessing is worse than waiting.
            #
            # The installation webhook has no signed state, so the only tenant it can
            # name is one derived from the GitHub account -- which is a guess, and on a
            # real signup it is the wrong guess. GitHub delivers installation.created
            # before it redirects the browser, so the guess would land first and the
            # person who just installed the App would be sitting in their own
            # organisation looking at a screen asking them to install it.
            #
            # The browser callback arrives moments later carrying a signed state that
            # names the tenant for certain. Letting it do the creating is the whole fix;
            # this returns None and the caller logs it.
            return None, False

        if organization_id is None:
            organization = OrganizationRepo(self.db).get_or_create_for_github_account(
                account_login,
                account_id,
            )
            organization_id = organization.id

        created = self.create(
            organization_id=organization_id,
            installation_id=installation_id,
            **fields,
        )
        logger.info(
            "github_installation_created",
            installation_id=installation_id,
            organization_id=str(organization_id),
            account_login=account_login,
        )
        return created, True

    def mark_suspended(
        self,
        installation: GitHubInstallation,
        *,
        suspended: bool = True,
        at: datetime | None = None,
    ) -> GitHubInstallation:
        """Suspend or un-suspend an installation.

        A suspended installation stops being polled and stops accepting new
        analyses, but keeps every historical repository, version and finding.

        Args:
            installation: The installation to change.
            suspended: ``True`` to suspend, ``False`` to clear the suspension.
            at: Suspension timestamp; defaults to now (UTC).

        Returns:
            The updated installation.

        """
        value = (at or datetime.now(tz=UTC)) if suspended else None
        return self.update(installation, suspended_at=value)

    def mark_deleted(
        self,
        installation: GitHubInstallation,
        *,
        at: datetime | None = None,
    ) -> GitHubInstallation:
        """Soft-delete an installation the app was uninstalled from.

        The row is kept so that past analyses stay readable and so a
        re-installation can reuse it (see :meth:`upsert_from_webhook`).

        Args:
            installation: The installation to retire.
            at: Deletion timestamp; defaults to now (UTC).

        Returns:
            The updated installation.

        """
        return self.update(installation, deleted_at=at or datetime.now(tz=UTC))
