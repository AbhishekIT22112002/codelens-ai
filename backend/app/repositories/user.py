"""Data access for :class:`~app.models.user.User` -- dashboard identities.

A user is always owned by exactly one organization, so every lookup that comes
from an authenticated request should be narrowed with ``organization_id``.  The
two global lookups here -- :meth:`UserRepo.get_by_email` and
:meth:`UserRepo.get_by_github_id` -- exist only for the login and OAuth flows,
which run *before* a tenant is known; both columns are globally unique.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.core.security import hash_password
from app.models.enums import UserRole
from app.models.user import User
from app.repositories.base import BaseRepo

__all__ = ["UserRepo"]


class UserRepo(BaseRepo[User]):
    """Data access for dashboard users."""

    model = User

    def get_by_email(self, email: str) -> User | None:
        """Fetch a user by email address, case-insensitively.

        Used by the login and registration flows, which have no tenant context
        yet -- ``users.email`` is globally unique.

        Args:
            email: The email address to look up.

        Returns:
            The user, or ``None``.

        """
        normalized = str(email or "").strip().casefold()
        if not normalized:
            return None
        stmt = select(User).where(func.lower(User.email) == normalized).limit(1)
        return self.db.execute(stmt).scalars().first()

    def get_by_github_id(self, github_user_id: int) -> User | None:
        """Fetch a user by their numeric GitHub account id.

        Args:
            github_user_id: GitHub's stable numeric user id (not the login,
                which can be renamed).

        Returns:
            The user, or ``None``.

        """
        if not github_user_id:
            return None
        stmt = select(User).where(User.github_user_id == int(github_user_id)).limit(1)
        return self.db.execute(stmt).scalars().first()

    def get_for_organization(
        self,
        user_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> User | None:
        """Fetch a user by id, scoped to their tenant.

        Args:
            user_id: The user's primary key.
            organization_id: The caller's organization.

        Returns:
            The user, or ``None`` when they do not exist *or* belong to another
            organization -- the two cases are deliberately indistinguishable
            (ADR-0014).

        """
        stmt = (
            select(User).where(User.id == user_id, User.organization_id == organization_id).limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_organization(self, organization_id: uuid.UUID) -> list[User]:
        """Return every user in a tenant, oldest first.

        Args:
            organization_id: The tenant to list.

        Returns:
            The organization's users.

        """
        stmt = (
            select(User)
            .where(User.organization_id == organization_id)
            .order_by(User.created_at.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def create_with_password(
        self,
        *,
        organization_id: uuid.UUID,
        email: str,
        password: str,
        full_name: str | None = None,
        role: UserRole = UserRole.MEMBER,
        is_active: bool = True,
    ) -> User:
        """Create a local (email + password) account.

        The plaintext password is hashed with bcrypt here and is never stored,
        logged or echoed back -- ``password`` must not appear in any log line or
        exception message raised above this call.

        Args:
            organization_id: Tenant the user belongs to.
            email: Login email; stored trimmed, matched case-insensitively.
            password: Plaintext password, hashed immediately.
            full_name: Optional display name.
            role: Role inside the organization.
            is_active: Whether the account may sign in.

        Returns:
            The new user, flushed.

        Raises:
            ValueError: If ``email`` or ``password`` is empty.

        """
        normalized_email = str(email or "").strip()
        if not normalized_email:
            raise ValueError("email must not be empty")
        if not password:
            raise ValueError("password must not be empty")

        return self.create(
            organization_id=organization_id,
            email=normalized_email,
            hashed_password=hash_password(password),
            full_name=(full_name or "").strip() or None,
            role=role,
            is_active=is_active,
        )

    def create_from_github(
        self,
        *,
        organization_id: uuid.UUID,
        email: str,
        github_user_id: int,
        github_login: str,
        full_name: str | None = None,
        avatar_url: str | None = None,
        role: UserRole = UserRole.MEMBER,
    ) -> User:
        """Create an account provisioned through the GitHub OAuth flow.

        ``hashed_password`` stays ``NULL``: CodeLens never invents a password for
        an OAuth identity, and never stores a GitHub token either (ADR-0012).

        Args:
            organization_id: Tenant the user belongs to.
            email: Email reported by GitHub.
            github_user_id: GitHub's numeric user id.
            github_login: GitHub login.
            full_name: Optional display name.
            avatar_url: Optional avatar URL.
            role: Role inside the organization.

        Returns:
            The new user, flushed.

        """
        return self.create(
            organization_id=organization_id,
            email=str(email or "").strip(),
            hashed_password=None,
            github_user_id=int(github_user_id),
            github_login=str(github_login or "").strip() or None,
            full_name=(full_name or "").strip() or None,
            avatar_url=avatar_url,
            role=role,
            is_active=True,
        )

    def link_github_account(
        self,
        user: User,
        *,
        github_user_id: int,
        github_login: str | None = None,
        avatar_url: str | None = None,
    ) -> User:
        """Attach a GitHub identity to an existing local account.

        Args:
            user: The account to link.
            github_user_id: GitHub's numeric user id.
            github_login: GitHub login, if known.
            avatar_url: Avatar URL, if known.

        Returns:
            The updated user.

        """
        return self.update(
            user,
            github_user_id=int(github_user_id),
            github_login=(github_login or user.github_login),
            avatar_url=(avatar_url or user.avatar_url),
        )

    def touch_last_login(self, user: User, *, at: datetime | None = None) -> User:
        """Record a successful sign-in.

        Args:
            user: The user who just authenticated.
            at: Timestamp to record; defaults to now (UTC).

        Returns:
            The updated user.

        """
        return self.update(user, last_login_at=at or datetime.now(tz=UTC))

    def set_active(self, user: User, *, is_active: bool) -> User:
        """Enable or disable an account.

        Args:
            user: The account to change.
            is_active: ``False`` blocks sign-in without deleting history.

        Returns:
            The updated user.

        """
        return self.update(user, is_active=is_active)
