"""Data access for :class:`~app.models.risk_profile.RiskProfile`.

A risk profile is a named set of weights and score thresholds for the risk
engine.  Resolution is deliberately three-tiered so the product works with no
configuration at all:

1. the organization's own default profile, if it has one;
2. otherwise the global built-in profile (``organization_id IS NULL`` and
   ``is_default``), if one has been seeded;
3. otherwise ``None`` -- and the engine falls back to
   ``app.services.risk.weights.DEFAULT_WEIGHTS``.

A repository may also pin a specific profile through ``repositories.risk_profile_id``;
that pin wins over everything here and is resolved by the caller.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Select, or_, select

from app.core.logging import get_logger
from app.models.risk_profile import RiskProfile
from app.repositories.base import BaseRepo

__all__ = ["RiskProfileRepo"]

logger = get_logger(__name__)


class RiskProfileRepo(BaseRepo[RiskProfile]):
    """Data access for risk-engine weight profiles."""

    model = RiskProfile

    def default_for_organization(
        self,
        organization_id: uuid.UUID | None,
    ) -> RiskProfile | None:
        """Resolve the profile a tenant's repositories should score against.

        Tries the organization's default first and falls back to the global
        built-in profile.  Returning ``None`` is a normal outcome, not an error:
        the risk engine then uses its own ``DEFAULT_WEIGHTS`` so a fresh
        installation scores pull requests without anyone configuring anything.

        Args:
            organization_id: The tenant to resolve for, or ``None`` to ask for
                the global profile directly.

        Returns:
            The organization profile, else the global default, else ``None``.

        """
        if organization_id is not None:
            stmt = (
                select(RiskProfile)
                .where(
                    RiskProfile.organization_id == organization_id,
                    RiskProfile.is_default.is_(True),
                )
                .order_by(RiskProfile.created_at.asc())
                .limit(1)
            )
            organization_profile = self.db.execute(stmt).scalars().first()
            if organization_profile is not None:
                return organization_profile

        return self.global_default()

    def global_default(self) -> RiskProfile | None:
        """Return the built-in profile shared by every tenant.

        Returns:
            The profile with ``organization_id IS NULL`` and ``is_default``, or
            ``None`` when none has been seeded.

        """
        stmt = (
            select(RiskProfile)
            .where(
                RiskProfile.organization_id.is_(None),
                RiskProfile.is_default.is_(True),
            )
            .order_by(RiskProfile.created_at.asc())
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def get_for_org(
        self,
        profile_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> RiskProfile | None:
        """Fetch one profile a tenant is allowed to use.

        A tenant may use its own profiles and the shared global ones, and
        nothing else -- otherwise pinning ``risk_profile_id`` on a repository
        would be a way to read another organization's configuration.

        Args:
            profile_id: The profile id from the request.
            organization_id: The caller's organization.

        Returns:
            The profile, or ``None`` when it does not exist or is not visible to
            this tenant (ADR-0014).

        """
        stmt = (
            select(RiskProfile)
            .where(
                RiskProfile.id == profile_id,
                or_(
                    RiskProfile.organization_id == organization_id,
                    RiskProfile.organization_id.is_(None),
                ),
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_organization(
        self,
        organization_id: uuid.UUID,
        *,
        include_global: bool = True,
    ) -> list[RiskProfile]:
        """Return the profiles a tenant may choose between.

        Args:
            organization_id: The tenant to list for.
            include_global: Include the shared built-in profiles.

        Returns:
            The visible profiles, the organization's own first.

        """
        stmt = self.visible_to(organization_id, include_global=include_global)
        stmt = stmt.order_by(
            RiskProfile.organization_id.is_(None).asc(),
            RiskProfile.is_default.desc(),
            RiskProfile.name.asc(),
        )
        return list(self.db.execute(stmt).scalars().all())

    def visible_to(
        self,
        organization_id: uuid.UUID,
        *,
        include_global: bool = True,
    ) -> Select[tuple[RiskProfile]]:
        """Return ``select(RiskProfile)`` restricted to what a tenant may see.

        Args:
            organization_id: The tenant to scope to.
            include_global: Include profiles with no organization.

        Returns:
            A scoped statement.

        """
        stmt = select(RiskProfile)
        if include_global:
            return stmt.where(
                or_(
                    RiskProfile.organization_id == organization_id,
                    RiskProfile.organization_id.is_(None),
                )
            )
        return stmt.where(RiskProfile.organization_id == organization_id)

    def create_profile(
        self,
        *,
        name: str,
        weights: Mapping[str, Any],
        thresholds: Mapping[str, Any] | None = None,
        organization_id: uuid.UUID | None = None,
        is_default: bool = False,
    ) -> RiskProfile:
        """Create a risk profile.

        Args:
            name: Display name.
            weights: Component weights, mirroring
                ``app.services.risk.weights.DEFAULT_WEIGHTS``.
            thresholds: Risk-level upper bounds on the 0-100 score.
            organization_id: Owning tenant, or ``None`` for a global profile.
            is_default: Make this the default within its scope.

        Returns:
            The new profile, flushed.

        """
        if is_default:
            self._clear_default(organization_id)
        return self.create(
            organization_id=organization_id,
            name=str(name),
            is_default=is_default,
            weights=dict(weights),
            thresholds=dict(thresholds or {}),
        )

    def set_default(self, profile: RiskProfile) -> RiskProfile:
        """Make ``profile`` the default within its own scope.

        Args:
            profile: The profile to promote.

        Returns:
            The updated profile.

        """
        self._clear_default(profile.organization_id, exclude_id=profile.id)
        return self.update(profile, is_default=True)

    def _clear_default(
        self,
        organization_id: uuid.UUID | None,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        """Un-default every other profile in the same scope."""
        stmt = select(RiskProfile).where(RiskProfile.is_default.is_(True))
        stmt = (
            stmt.where(RiskProfile.organization_id.is_(None))
            if organization_id is None
            else stmt.where(RiskProfile.organization_id == organization_id)
        )
        if exclude_id is not None:
            stmt = stmt.where(RiskProfile.id != exclude_id)
        for existing in self.db.execute(stmt).scalars():
            existing.is_default = False
