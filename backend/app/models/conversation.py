"""Repository assistant conversations and their messages."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    Base,
    CreatedAtMixin,
    ReprMixin,
    TimestampMixin,
    UUIDMixin,
)
from app.models.enums import MessageRole, sa_enum

if TYPE_CHECKING:
    from app.models.repository import Repository
    from app.models.user import User

__all__ = ["Conversation", "Message"]


class Conversation(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A repository-scoped question-and-answer thread with the AI assistant.

    ``user_id`` is nullable so a conversation survives the deletion of the user
    who started it; the repository scope is what enforces tenant isolation.
    """

    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_repository_id", "repository_id"),)
    __repr_fields__ = ("title",)

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(nullable=False)

    repository: Mapped[Repository] = relationship(back_populates="conversations")
    user: Mapped[User | None] = relationship(back_populates="conversations")
    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Message.created_at",
        lazy="selectin",
    )


class Message(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """One turn in a :class:`Conversation`.

    ``citations`` is a list of retrieval references (``{file_path,
    qualified_name, start_line, end_line, score}``) backing an assistant answer,
    so every claim in the UI can be traced to real source. ``tokens_in`` /
    ``tokens_out`` / ``model`` record the LLM spend for the turn.
    """

    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_conversation_id", "conversation_id"),)
    __repr_fields__ = ("role",)

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[MessageRole] = mapped_column(sa_enum(MessageRole), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    tokens_in: Mapped[int] = mapped_column(nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(nullable=True)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")
