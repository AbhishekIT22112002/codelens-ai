from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import MessageRole

__all__ = [
    "AssistantRequest",
    "AssistantResponse",
    "Citation",
    "ConversationRead",
    "MessageRead",
]


class AssistantRequest(BaseModel):
    """Body of ``POST /repositories/{id}/assistant``.

    Omit ``conversation_id`` to start a new conversation; the response echoes the id that
    was created.
    """

    model_config = ConfigDict(from_attributes=True)

    question: str = Field(min_length=1, max_length=4000)
    conversation_id: UUID | None = None
    max_context_symbols: int = Field(
        default=12,
        ge=1,
        le=50,
        description="Upper bound on retrieved symbols placed in the prompt context.",
    )


class Citation(BaseModel):
    """A grounded source reference backing part of an assistant answer."""

    model_config = ConfigDict(from_attributes=True)

    file_path: str
    start_line: int | None = None
    end_line: int | None = None
    symbol: str | None = None
    snippet: str | None = None
    score: float = 0.0


class AssistantResponse(BaseModel):
    """A repository-aware answer plus the evidence it was derived from."""

    model_config = ConfigDict(from_attributes=True)

    answer: str = Field(description="Markdown-formatted answer.")
    citations: list[Citation] = Field(default_factory=list)
    conversation_id: UUID
    message_id: UUID
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    took_ms: int = 0


class ConversationRead(BaseModel):
    """An assistant conversation scoped to a single repository."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    user_id: UUID | None = None
    title: str
    message_count: int = 0
    created_at: datetime
    updated_at: datetime


class MessageRead(BaseModel):
    """One turn inside an assistant conversation."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    role: MessageRole
    content: str
    citations: list[Citation] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    model: str | None = None
    created_at: datetime
