"""Data access for :class:`~app.models.conversation.Conversation` and ``Message``.

The repository assistant is scoped to one Git repository, which is also how
tenant isolation is enforced: a conversation is only ever reached through a
repository the caller's organization owns, and
:meth:`ConversationRepo.get_or_create` refuses to hand back a conversation that
belongs to a different repository even when its id is guessed correctly.

``Message.citations`` is the audit trail for an answer: retrieval references the
assistant pulled from the index, never anything the model claimed on its own.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, select

from app.core.logging import get_logger
from app.models.conversation import Conversation, Message
from app.models.enums import MessageRole
from app.models.repository import Repository
from app.repositories.base import BaseRepo

__all__ = ["DEFAULT_HISTORY_LIMIT", "ConversationRepo"]

logger = get_logger(__name__)

#: Default number of past turns :meth:`ConversationRepo.history` returns.
DEFAULT_HISTORY_LIMIT = 20

#: Fallback title for a conversation started without one.
_DEFAULT_TITLE = "New conversation"
#: Longest auto-generated title derived from the first question.
_TITLE_MAX_LENGTH = 80


class ConversationRepo(BaseRepo[Conversation]):
    """Data access for assistant conversations and their messages."""

    model = Conversation

    # ------------------------------------------------------------------ reads --

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[Conversation]]:
        """Return ``select(Conversation)`` filtered to one repository.

        Args:
            repository_id: The repository to scope to.

        Returns:
            A scoped statement, most recently updated first.

        """
        return (
            select(Conversation)
            .where(Conversation.repository_id == repository_id)
            .order_by(Conversation.updated_at.desc())
        )

    def get_for_org(
        self,
        conversation_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> Conversation | None:
        """Fetch one conversation, scoped to its tenant.

        Args:
            conversation_id: The conversation id from the request.
            organization_id: The caller's organization.

        Returns:
            The conversation, or ``None`` when it does not exist or belongs to
            another organization (ADR-0014).

        """
        stmt = (
            select(Conversation)
            .join(Repository, Repository.id == Conversation.repository_id)
            .where(
                Conversation.id == conversation_id,
                Repository.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def list_for_repository(
        self,
        repository_id: uuid.UUID,
        *,
        user_id: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[Conversation]:
        """Return a repository's conversations, most recently updated first.

        Args:
            repository_id: The repository to list.
            user_id: Restrict to conversations started by one user.
            limit: Maximum rows.

        Returns:
            The matching conversations.

        """
        stmt = self.for_repository(repository_id)
        if user_id is not None:
            stmt = stmt.where(Conversation.user_id == user_id)
        stmt = stmt.limit(max(int(limit), 1))
        return list(self.db.execute(stmt).scalars().unique().all())

    def history(
        self,
        conversation_id: uuid.UUID,
        limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> list[Message]:
        """Return the last ``limit`` turns of a conversation, chronologically.

        The window is taken from the *end* -- the newest turns are the ones worth
        spending prompt budget on -- but returned oldest-first, because that is
        the order an LLM message list has to be in.

        Args:
            conversation_id: The conversation to read.
            limit: How many recent turns to include.

        Returns:
            Messages ordered oldest to newest.

        """
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(max(int(limit), 1))
        )
        rows = list(self.db.execute(stmt).scalars().all())
        rows.reverse()
        return rows

    # ----------------------------------------------------------------- writes --

    def get_or_create(
        self,
        repository_id: uuid.UUID,
        user_id: uuid.UUID | None = None,
        conversation_id: uuid.UUID | None = None,
        *,
        title: str | None = None,
    ) -> Conversation:
        """Resume a conversation, or start a new one.

        When ``conversation_id`` is supplied it is looked up **together with**
        ``repository_id``: a valid id for another repository resolves to nothing
        and a fresh conversation is started instead, so a guessed id can never
        attach a question to someone else's codebase.

        Args:
            repository_id: The repository the conversation is about.
            user_id: The asker, or ``None`` for an anonymous/system thread.
            conversation_id: An existing conversation to continue.
            title: Title for a newly created conversation; the first question
                makes a good one and is trimmed to 80 characters.

        Returns:
            The resumed or newly created conversation, flushed.

        """
        if conversation_id is not None:
            stmt = (
                select(Conversation)
                .where(
                    Conversation.id == conversation_id,
                    Conversation.repository_id == repository_id,
                )
                .limit(1)
            )
            existing = self.db.execute(stmt).scalars().first()
            if existing is not None:
                return existing
            logger.info(
                "conversation_not_found_starting_new",
                repository_id=str(repository_id),
                requested_conversation_id=str(conversation_id),
            )

        return self.create(
            repository_id=repository_id,
            user_id=user_id,
            title=_normalise_title(title),
        )

    def add_message(
        self,
        conversation: Conversation,
        role: MessageRole | str,
        content: str,
        citations: Sequence[Any] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        model: str | None = None,
    ) -> Message:
        """Append one turn to a conversation.

        ``created_at`` is assigned here, in Python, and forced to be strictly
        greater than the conversation's newest message.  The column's server
        default is PostgreSQL's ``now()``, which returns the *transaction* start
        time -- so a question and its answer, persisted together in one
        transaction as the assistant does, would receive **identical**
        timestamps and their order would then depend on a random UUID.  Getting
        that wrong feeds the model a conversation in which the answer precedes
        the question, so the ordering is made explicit rather than left to the
        clock.

        Writing a message also touches the conversation's ``updated_at`` (the
        conversation list is ordered by it) and, for the first user turn, gives
        an untitled conversation a title derived from the question.

        Args:
            conversation: The conversation to append to.
            role: ``user``, ``assistant`` or ``system``.
            content: The message text.
            citations: Retrieval references backing the answer -- dicts of
                ``{file_path, qualified_name, start_line, end_line, score}``.
                Always derived from what was actually retrieved, never from what
                the model said it used.
            tokens_in: Prompt tokens spent on this turn.
            tokens_out: Completion tokens produced.
            model: Model identifier that produced the turn.

        Returns:
            The new message, flushed.

        """
        message_role = MessageRole(role)
        message = Message(
            conversation_id=conversation.id,
            role=message_role,
            content=str(content),
            citations=list(citations or []),
            tokens_in=int(tokens_in or 0),
            tokens_out=int(tokens_out or 0),
            model=model,
            created_at=self._next_message_timestamp(conversation.id),
        )
        self.db.add(message)

        if message_role is MessageRole.USER and conversation.title == _DEFAULT_TITLE:
            conversation.title = _normalise_title(content)
        # Touch the parent explicitly: adding a child row does not mark the
        # conversation dirty, so its ``updated_at`` (which the conversation list
        # is ordered by) would otherwise never move.
        conversation.updated_at = datetime.now(tz=UTC)
        self.db.flush()
        return message

    def _next_message_timestamp(self, conversation_id: uuid.UUID) -> datetime:
        """Return a timestamp strictly after the conversation's newest message.

        Normally just "now"; when the previous turn was written in the same
        transaction (or the same microsecond) the value is nudged forward so the
        ordering of a thread is always total and always matches insertion order.
        """
        now = datetime.now(tz=UTC)
        latest = self.db.execute(
            select(func.max(Message.created_at)).where(Message.conversation_id == conversation_id)
        ).scalar()
        if latest is None:
            return now
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=UTC)
        return max(now, latest + timedelta(microseconds=1))

    def rename(self, conversation: Conversation, title: str) -> Conversation:
        """Give a conversation a new title.

        Args:
            conversation: The conversation to rename.
            title: The new title, trimmed to 80 characters.

        Returns:
            The updated conversation.

        """
        return self.update(conversation, title=_normalise_title(title))

    def message_count(self, conversation_id: uuid.UUID) -> int:
        """Return how many turns a conversation holds.

        Args:
            conversation_id: The conversation to count.

        Returns:
            The message count.

        """
        stmt = select(func.count(Message.id)).where(Message.conversation_id == conversation_id)
        return int(self.db.execute(stmt).scalar_one() or 0)


def _normalise_title(value: str | None) -> str:
    """Trim a title to one clean line of at most 80 characters."""
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return _DEFAULT_TITLE
    if len(text) <= _TITLE_MAX_LENGTH:
        return text
    return f"{text[: _TITLE_MAX_LENGTH - 1].rstrip()}…"
