"""Data access for :class:`~app.models.organization.Organization` -- the tenant root.

Every other repository-scoped query in the application ultimately filters on an
``organization_id`` obtained here (ADR-0014), so this module is the one place
allowed to create a tenant out of thin air: when a GitHub App installation
arrives for an account CodeLens has never seen, there is no logged-in user to
attribute it to.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import func, select

from app.core.logging import get_logger
from app.models.organization import Organization
from app.repositories.base import BaseRepo

__all__ = ["OrganizationRepo", "slugify"]

logger = get_logger(__name__)

_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")
_SLUG_MAX_LENGTH = 64
#: Suffixes tried when a slug is already taken, before falling back to a uuid tail.
_SLUG_MAX_ATTEMPTS = 50


def slugify(value: str, *, fallback: str = "org") -> str:
    """Reduce ``value`` to a lowercase, hyphenated, URL-safe slug.

    Args:
        value: Free text, typically an organization or GitHub account name.
        fallback: Slug to use when ``value`` contains no usable characters.

    Returns:
        A slug of at most 64 characters, never empty and never starting or
        ending with a hyphen.

    """
    slug = _SLUG_STRIP_RE.sub("-", str(value or "").strip().casefold()).strip("-")
    slug = slug[:_SLUG_MAX_LENGTH].strip("-")
    return slug or fallback


class OrganizationRepo(BaseRepo[Organization]):
    """Data access for tenants.

    Note:
        "Repository" here means the data-access pattern.  Git repositories are
        handled by :class:`~app.repositories.repository.RepositoryRepo`.

    """

    model = Organization

    def get_by_slug(self, slug: str) -> Organization | None:
        """Fetch the organization with this slug.

        Args:
            slug: The URL slug, matched case-insensitively.

        Returns:
            The organization, or ``None``.

        """
        normalized = str(slug or "").strip().casefold()
        if not normalized:
            return None
        stmt = select(Organization).where(func.lower(Organization.slug) == normalized).limit(1)
        return self.db.execute(stmt).scalars().first()

    def get_by_github_login(self, github_login: str) -> Organization | None:
        """Fetch the organization linked to a GitHub account login.

        Args:
            github_login: The GitHub user or org login, matched
                case-insensitively (GitHub logins are case-preserving but
                case-insensitive).

        Returns:
            The organization, or ``None``.

        """
        normalized = str(github_login or "").strip().casefold()
        if not normalized:
            return None
        stmt = (
            select(Organization).where(func.lower(Organization.github_login) == normalized).limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_or_create_for_github_account(
        self,
        login: str,
        account_id: int,
        *,
        name: str | None = None,
    ) -> Organization:
        """Return the tenant that owns a GitHub account, creating it if needed.

        Called from the installation webhook, where no CodeLens user exists yet:
        a GitHub App can be installed on an account that has never signed into
        the dashboard, and the installation still has to land somewhere.  The
        numeric ``account_id`` is recorded in ``settings["github_account_id"]``
        because it is GitHub's only stable identifier for the account -- a login
        can be renamed.

        Args:
            login: GitHub account login (``payload["installation"]["account"]["login"]``).
            account_id: Numeric GitHub account id.
            name: Display name; defaults to ``login``.

        Returns:
            The existing or newly created organization.  Flushed, not committed.

        Raises:
            ValueError: If ``login`` is empty.

        """
        normalized = str(login or "").strip()
        if not normalized:
            raise ValueError("login must not be empty")

        existing = self.get_by_github_login(normalized)
        if existing is not None:
            if account_id and existing.settings.get("github_account_id") != int(account_id):
                # JSONB columns are plain dicts here, so rebind the attribute to
                # make the change visible to the unit of work.
                existing.settings = {**existing.settings, "github_account_id": int(account_id)}
                self.db.flush()
            return existing

        organization = self.create(
            name=name or normalized,
            slug=self.ensure_unique_slug(normalized),
            github_login=normalized,
            plan="free",
            settings={"github_account_id": int(account_id)} if account_id else {},
        )
        logger.info(
            "organization_created_for_github_account",
            organization_id=str(organization.id),
            github_login=normalized,
        )
        return organization

    def ensure_unique_slug(self, value: str) -> str:
        """Return a slug derived from ``value`` that no organization holds yet.

        Args:
            value: Free text to slugify.

        Returns:
            ``slugify(value)`` when free, otherwise ``"<slug>-2"``,
            ``"<slug>-3"``, ... and finally ``"<slug>-<uuid8>"``.

        """
        base = slugify(value)
        if self.get_by_slug(base) is None:
            return base
        for suffix in range(2, _SLUG_MAX_ATTEMPTS + 2):
            candidate = f"{base[: _SLUG_MAX_LENGTH - 6]}-{suffix}"
            if self.get_by_slug(candidate) is None:
                return candidate
        return f"{base[: _SLUG_MAX_LENGTH - 9]}-{uuid.uuid4().hex[:8]}"

    def create_for_user(
        self,
        name: str,
        *,
        plan: str = "free",
        settings: dict[str, Any] | None = None,
    ) -> Organization:
        """Create the personal organization allocated at user registration.

        Args:
            name: Display name for the tenant.
            plan: Billing plan identifier.
            settings: Optional initial settings blob.

        Returns:
            The new organization, flushed.

        """
        return self.create(
            name=name,
            slug=self.ensure_unique_slug(name),
            plan=plan,
            settings=dict(settings or {}),
        )

    def link_github_login(self, organization: Organization, github_login: str) -> Organization:
        """Attach a GitHub account login to an existing organization.

        Args:
            organization: The tenant to link.
            github_login: GitHub account login.

        Returns:
            The updated organization.

        """
        return self.update(organization, github_login=str(github_login).strip() or None)
