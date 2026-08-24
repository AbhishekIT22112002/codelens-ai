"""The :class:`User` model — dashboard identity, local or GitHub-linked."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin
from app.models.enums import UserRole, sa_enum

if TYPE_CHECKING:
    from app.models.conversation import Conversation
    from app.models.organization import Organization

__all__ = ["User"]


class User(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A person who can sign into the dashboard.

    ``hashed_password`` is ``NULL`` for accounts provisioned purely through the
    GitHub OAuth flow; ``github_user_id`` is ``NULL`` for accounts created with
    email + password.  Exactly one of the two is always populated.
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_users_email"),
        UniqueConstraint("github_user_id", name="uq_users_github_user_id"),
        Index("ix_users_email", "email"),
    )
    __repr_fields__ = ("email", "role")

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    email: Mapped[str] = mapped_column(nullable=False)
    hashed_password: Mapped[str | None] = mapped_column(nullable=True)
    full_name: Mapped[str | None] = mapped_column(nullable=True)
    role: Mapped[UserRole] = mapped_column(
        sa_enum(UserRole),
        nullable=False,
        default=UserRole.MEMBER,
    )
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    github_login: Mapped[str | None] = mapped_column(nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(nullable=True)

    organization: Mapped[Organization] = relationship(back_populates="users")
    conversations: Mapped[list[Conversation]] = relationship(
        back_populates="user",
        passive_deletes=True,
    )
