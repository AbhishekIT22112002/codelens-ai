"""The :class:`Organization` aggregate root — CodeLens' tenant boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.models.github_installation import GitHubInstallation
    from app.models.repository import Repository
    from app.models.risk_profile import RiskProfile
    from app.models.user import User

__all__ = ["Organization"]


class Organization(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A tenant.

    Every repository-scoped query in the application must be filtered by
    ``organization_id`` (directly, or by joining ``repositories``).  An
    organization is created on user registration and is later linked to a
    GitHub account or org via ``github_login``.
    """

    __tablename__ = "organizations"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_organizations_slug"),
        UniqueConstraint("github_login", name="uq_organizations_github_login"),
    )
    __repr_fields__ = ("slug", "name")

    name: Mapped[str] = mapped_column(nullable=False)
    slug: Mapped[str] = mapped_column(nullable=False)
    github_login: Mapped[str | None] = mapped_column(nullable=True)
    plan: Mapped[str] = mapped_column(nullable=False, default="free")
    settings: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)

    users: Mapped[list[User]] = relationship(
        back_populates="organization",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
    installations: Mapped[list[GitHubInstallation]] = relationship(
        back_populates="organization",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
    repositories: Mapped[list[Repository]] = relationship(
        back_populates="organization",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    risk_profiles: Mapped[list[RiskProfile]] = relationship(
        back_populates="organization",
        passive_deletes=True,
        lazy="selectin",
    )
