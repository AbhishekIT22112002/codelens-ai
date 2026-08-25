"""Assistant routes: repository question answering and the conversations it produces.

Three endpoints (build-contract section 5)::

    POST /repositories/{repository_id}/assistant     AssistantResponse
    GET  /repositories/{repository_id}/conversations list[ConversationRead]
    GET  /conversations/{conversation_id}/messages   list[MessageRead]

**This is the shortest path in the product from a URL parameter to a prompt full of
source code**, which makes it the place where a tenancy mistake is most expensive: a
conversation contains the repository's code, and code that leaks into an answer cannot be
retracted. Every id here is therefore resolved by an ``app.api.deps`` dependency that
filters on the caller's organization in SQL, and a foreign id answers 404, not 403
(ADR-0014). :func:`app.services.ai.assistant.answer_question` re-checks the tenant a
second time, on purpose.

**Citations are evidence, not model output.** They are built from the chunks the retriever
actually returned and actually placed in the prompt, so every ``file_path`` and line range
in a response is real and checkable (ADR-0008).

**There is always an answer** (build-contract section 15). With ``LLM_PROVIDER=mock`` (the
ADR-0011 default), a provider that is configured but unreachable, or no Qdrant at all, the
service degrades to a retrieval-only answer assembled from what the index actually holds,
and says so in its first sentence. The routes below add two response headers so a client
can detect that without parsing prose:

``X-CodeLens-Answer-Source``
    ``llm`` when a model produced the prose, ``retrieval`` when it did not.
``X-CodeLens-Degraded``
    Comma-separated subsystems running in degraded mode (``llm_provider``,
    ``vector_search``). Absent when nothing is degraded.

**Synchronous on purpose.** :func:`~app.services.ai.assistant.answer_question` is a
``def`` that holds the session for the whole exchange -- it persists both turns of the
conversation inside the caller's transaction -- so these routes are ``def`` too and
Starlette runs them in a threadpool (build-contract section 0). Declaring them
``async def`` would block the event loop for the length of an LLM call.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import (
    ConversationDep,
    CurrentUser,
    OrgDep,
    RepoDep,
    SessionDep,
    get_current_active_user,
)
from app.core.config import settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.rate_limit import rate_limit
from app.repositories import ConversationRepo, VersionRepo
from app.schemas.assistant import (
    AssistantRequest,
    AssistantResponse,
    ConversationRead,
    MessageRead,
)
from app.services.ai.assistant import answer_question

__all__ = [
    "ASSISTANT_RATE_LIMIT_PER_MINUTE",
    "DEFAULT_CONVERSATION_LIMIT",
    "DEFAULT_MESSAGE_LIMIT",
    "MAX_CONVERSATION_LIMIT",
    "MAX_MESSAGE_LIMIT",
    "router",
]

logger = get_logger(__name__)

router = APIRouter()

#: Questions one caller may ask per minute. Tighter than the global limit because a
#: question is the only request in the product that can spend money at a hosted provider,
#: and because each one runs a retrieval pass over the index.
ASSISTANT_RATE_LIMIT_PER_MINUTE: Final[int] = 30

#: Conversations returned by ``GET /repositories/{id}/conversations`` by default.
DEFAULT_CONVERSATION_LIMIT: Final[int] = 50

#: Hard cap on ``?limit=`` for the conversation list. Each row costs one count query, so
#: the ceiling is deliberately low.
MAX_CONVERSATION_LIMIT: Final[int] = 100

#: Turns returned by ``GET /conversations/{id}/messages`` by default.
DEFAULT_MESSAGE_LIMIT: Final[int] = 100

#: Hard cap on ``?limit=`` for a message history.
MAX_MESSAGE_LIMIT: Final[int] = 500

_REPO_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"description": "No such repository, or it belongs to another organization."}
}
_CONVERSATION_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"description": "No such conversation, or it belongs to another organization."}
}


def _degraded_subsystems(response: AssistantResponse) -> list[str]:
    """Name the subsystems that answered in degraded mode, for the response headers.

    ``llm_provider`` is reported when the configured provider is the offline mock
    (ADR-0011's default) or when no model was actually consulted -- the assistant reports
    zero tokens in *and* out exactly when it fell back to a retrieval-only answer, whether
    because the provider is non-conversational or because the call failed.
    ``vector_search`` is reported when no Qdrant endpoint is configured, in which case
    retrieval ran on symbol and keyword search alone (build-contract section 15).

    Args:
        response: The answer the service produced.

    Returns:
        Subsystem names, ordered and de-duplicated. Empty when nothing is degraded.
    """
    degraded: list[str] = []
    used_model = bool(response.tokens_in or response.tokens_out)
    if settings.llm_provider.strip().lower() == "mock" or not used_model:
        degraded.append("llm_provider")
    if not settings.qdrant_configured:
        degraded.append("vector_search")
    return degraded


def _apply_degradation_headers(http_response: Response, answer: AssistantResponse) -> None:
    """Stamp ``X-CodeLens-Answer-Source`` and ``X-CodeLens-Degraded`` onto the response."""
    degraded = _degraded_subsystems(answer)
    used_model = bool(answer.tokens_in or answer.tokens_out)
    http_response.headers["X-CodeLens-Answer-Source"] = "llm" if used_model else "retrieval"
    if degraded:
        http_response.headers["X-CodeLens-Degraded"] = ",".join(degraded)


@router.post(
    "/repositories/{repository_id}/assistant",
    response_model=AssistantResponse,
    summary="Ask a question about a repository",
    dependencies=[
        # Order matters: authenticating first publishes ``request.state.user``, so the
        # limiter buckets per user rather than per client IP.
        Depends(get_current_active_user),
        Depends(
            rate_limit(
                limit=ASSISTANT_RATE_LIMIT_PER_MINUTE,
                window=60,
                scope="assistant",
            )
        ),
    ],
    responses={
        404: {
            "description": (
                "No such repository, it belongs to another organization, or it has no "
                "indexed snapshot to search yet."
            )
        },
        429: {"description": "Too many questions; see the `X-RateLimit-*` headers."},
    },
)
def ask_assistant(
    repository: RepoDep,
    organization: OrgDep,
    user: CurrentUser,
    db: SessionDep,
    http_response: Response,
    body: AssistantRequest,
) -> AssistantResponse:
    """Answer a question about the repository's indexed code, with real citations.

    Retrieval-augmented generation over the **latest indexed snapshot**: the question is
    classified, the hybrid retriever (symbol search + vector search + graph expansion,
    fused by reciprocal rank) selects the code that bears on it, the context builder
    spends a token budget on the best of it, and the model explains it. ``citations`` come
    from the retrieval layer, never from model output, so every file path and line range
    in the response points at code that genuinely exists (ADR-0008).

    Both turns of the exchange are persisted. Omit ``conversation_id`` to start a new
    thread -- the response echoes the id that was created. A ``conversation_id`` belonging
    to a different repository silently starts a new thread instead of joining that one.

    **Bounds.** ``question`` is capped at 4000 characters and ``max_context_symbols`` at
    50 chunks by :class:`~app.schemas.assistant.AssistantRequest`; this endpoint is
    additionally limited to 30 questions per minute per caller.

    **Degraded modes never fail** (build-contract section 15). With no language model
    configured or reachable, the answer is assembled from the retrieved chunks alone and
    opens by saying so; with no Qdrant, retrieval falls back to symbol and keyword search.
    Both cases are flagged in the ``X-CodeLens-Answer-Source`` and ``X-CodeLens-Degraded``
    response headers. A repository that has never been indexed is the one case that is a
    404, because there is nothing to retrieve from: run
    ``POST /repositories/{repository_id}/analyze`` first.

    Requires: any active member of the organization that owns the repository. Another
    organization's repository answers 404, not 403 (ADR-0014).
    """
    version = VersionRepo(db).latest_indexed(repository.id, organization_id=organization.id)
    if version is None:
        raise NotFoundError(
            "This repository has no indexed snapshot yet. Run an analysis first.",
            details={
                "resource": "RepositoryVersion",
                "repository_id": str(repository.id),
                "hint": "POST /repositories/{repository_id}/analyze",
            },
        )

    answer = answer_question(
        db,
        repository,
        version,
        body.question,
        organization_id=organization.id,
        user=user,
        conversation_id=body.conversation_id,
        max_context_symbols=body.max_context_symbols,
    )
    # The service writes both turns into this transaction and never commits; the HTTP
    # layer owns that boundary, so a failed answer leaves no half-written thread behind.
    db.commit()

    _apply_degradation_headers(http_response, answer)
    logger.info(
        "api.assistant_answered",
        repository_id=str(repository.id),
        conversation_id=str(answer.conversation_id),
        message_id=str(answer.message_id),
        version_id=str(version.id),
        citations=len(answer.citations),
        model=answer.model,
        tokens_in=answer.tokens_in,
        tokens_out=answer.tokens_out,
        took_ms=answer.took_ms,
        user_id=str(user.id),
    )
    return answer


@router.get(
    "/repositories/{repository_id}/conversations",
    response_model=list[ConversationRead],
    summary="List a repository's assistant conversations",
    responses=_REPO_NOT_FOUND,
)
def list_conversations(
    repository: RepoDep,
    user: CurrentUser,
    db: SessionDep,
    mine: Annotated[
        bool,
        Query(description="Return only the threads this user started."),
    ] = False,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_CONVERSATION_LIMIT, description="Maximum conversations."),
    ] = DEFAULT_CONVERSATION_LIMIT,
) -> list[ConversationRead]:
    """List the assistant threads opened against one repository, most recent first.

    Scoping is **organization-wide by default, not per-user**: colleagues sharing a
    repository are meant to read each other's threads, and ``conversations.user_id`` is
    nullable because a thread can be opened by a webhook-driven analysis with no human
    author. Pass ``?mine=true`` for the caller's own threads only.

    ``message_count`` is counted per row rather than stored, which is why ``limit`` is
    capped at 100.

    Requires: any active member of the organization that owns the repository.
    """
    conversations = ConversationRepo(db)
    rows = conversations.list_for_repository(
        repository.id,
        user_id=user.id if mine else None,
        limit=limit,
    )
    return [
        ConversationRead.model_validate(conversation).model_copy(
            update={"message_count": conversations.message_count(conversation.id)}
        )
        for conversation in rows
    ]


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[MessageRead],
    summary="Read one conversation's messages",
    responses=_CONVERSATION_NOT_FOUND,
)
def list_conversation_messages(
    conversation: ConversationDep,
    db: SessionDep,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_MESSAGE_LIMIT, description="Most recent turns to return."),
    ] = DEFAULT_MESSAGE_LIMIT,
) -> list[MessageRead]:
    """Return a conversation's turns, oldest first.

    The window is taken from the *end* of the thread -- the newest ``limit`` turns -- and
    returned in chronological order, which is both how a transcript reads and the order an
    LLM message list has to be in. Assistant turns carry the ``citations`` that were
    actually retrieved for them, so a past answer stays checkable long after the index has
    moved on.

    Requires: any active member of the organization that owns the conversation's
    repository. A conversation belonging to another organization answers 404, not 403 --
    this response contains source code, so "absent" and "forbidden" are deliberately
    indistinguishable (ADR-0014).
    """
    messages = ConversationRepo(db).history(conversation.id, limit=limit)
    return [MessageRead.model_validate(message) for message in messages]
