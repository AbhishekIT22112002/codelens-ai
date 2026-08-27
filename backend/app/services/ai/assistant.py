"""The repository assistant: answering questions about one indexed commit.

This is the RAG pipeline's read path, assembled end to end — classify, retrieve, budget,
ask, cite, persist. Everything hard has already been solved by the modules underneath it,
so the value of this one is in the two rules it enforces at the seam.

**Citations come from retrieval, never from the model.** The answer text is the model's;
the ``citations`` array is built from the chunks that were actually retrieved and
actually placed in the prompt. A model that invents ``billing/tax.py:88`` in its prose is
merely wrong, and a reader can check it. A model that is allowed to *populate the
citation list* has been handed the product's credibility, and a fabricated citation looks
exactly like a real one in the UI.

**There is always an answer.** With no provider configured, an unreachable one, or the
offline mock — which reasons over pull-request evidence records and has nothing useful to
say about a free-form question — the function degrades to a retrieval-only answer that
lists what the index actually contains, with exact line ranges. That is a genuinely
useful response to "where is ``calculate_draft``", and it is honest about being one
(build-contract §15).

Tenancy is checked here as well as in the API layer (ADR-0014). The assistant is the
shortest path in the product from a request parameter to a prompt full of source code,
and a repository resolved for the wrong organisation would leak that code in a form no
subsequent check can retract.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final
from uuid import UUID

from app.core.errors import PermissionDeniedError, ValidationError
from app.core.logging import get_logger
from app.models.enums import MessageRole
from app.repositories.conversation import ConversationRepo
from app.schemas.assistant import AssistantResponse, Citation
from app.services.ai.context import ContextBuilder
from app.services.ai.hydration import hydrate
from app.services.ai.llm import get_llm_provider
from app.services.ai.prompts import build_qa_prompt
from app.services.ai.retrieval import HybridRetriever, QueryKind, classify_query
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.conversation import Conversation
    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion
    from app.models.user import User
    from app.services.ai.context import PromptContext
    from app.services.ai.llm import LLMProvider
    from app.services.ai.retrieval import RetrievedChunk

__all__ = [
    "DEFAULT_CONTEXT_SYMBOLS",
    "MAX_HISTORY_TURNS",
    "MAX_QUESTION_CHARS",
    "MIN_ANSWER_CHARS",
    "NOT_IN_INDEX",
    "answer_question",
    "retrieval_only_answer",
]

logger = get_logger(__name__)

#: Chunks retrieved for one question by default. Matches
#: ``AssistantRequest.max_context_symbols``.
DEFAULT_CONTEXT_SYMBOLS: Final[int] = 12

#: Prior turns replayed into the prompt. Ten is two or three follow-ups deep, which is as
#: far as a code question usually runs before it becomes a different question.
MAX_HISTORY_TURNS: Final[int] = 10

#: Longest question accepted, matching ``AssistantRequest.question``.
MAX_QUESTION_CHARS: Final[int] = 4_000

#: Shortest model response accepted as an answer. Below this it is a refusal token or a
#: truncated first chunk, and the retrieval-only answer is strictly better.
MIN_ANSWER_CHARS: Final[int] = 24

#: The exact sentence ``SYSTEM_CODE_ASSISTANT`` requires when the context cannot answer.
#: Repeated verbatim in the fallback so both paths speak with one voice.
NOT_IN_INDEX: Final[str] = "I don't see that in the indexed code."

#: Providers whose output is not meaningful for free-form questions. The mock reasons
#: over pull-request evidence records; asked "how does auth work" it would answer with a
#: PR summary of an empty diff, which is worse than saying what was retrieved.
_NON_CONVERSATIONAL_PROVIDERS: Final[frozenset[str]] = frozenset({"mock"})


def answer_question(
    db: Session,
    repository: Repository,
    version: RepositoryVersion,
    question: str,
    *,
    organization_id: UUID,
    user: User | None = None,
    conversation_id: UUID | None = None,
    provider: LLMProvider | None = None,
    retriever: HybridRetriever | None = None,
    max_context_symbols: int = DEFAULT_CONTEXT_SYMBOLS,
) -> AssistantResponse:
    """Answer one question about a repository, grounded in its indexed code.

    The conversation is persisted as two turns — the question and the answer — inside the
    caller's transaction. Nothing here commits; the API layer owns that boundary, so a
    failed response never leaves a half-written thread behind.

    Args:
        db: An open session.
        repository: The repository being asked about, already resolved for the caller.
        version: The indexed snapshot to search — normally the latest indexed version.
        question: The user's question, verbatim.
        organization_id: The caller's organisation. Checked against ``repository``
            (ADR-0014).
        user: The asker, or ``None`` for a system/anonymous thread.
        conversation_id: An existing conversation to continue. An id belonging to another
            repository silently starts a new conversation rather than leaking one.
        provider: LLM provider; ``None`` uses
            :func:`~app.services.ai.llm.get_llm_provider`.
        retriever: Retriever; ``None`` builds a :class:`HybridRetriever` on this session.
        max_context_symbols: Chunks retrieved and offered to the context builder.

    Returns:
        An :class:`~app.schemas.assistant.AssistantResponse` carrying the answer, the
        citations that back it, the ids of the conversation and the persisted assistant
        message, and the token and timing figures for this exchange.

    Raises:
        PermissionDeniedError: ``repository`` belongs to another organisation.
        ValidationError: The question is empty or longer than
            :data:`MAX_QUESTION_CHARS`.
    """
    started = time.perf_counter()
    text = _validated_question(question)
    if repository.organization_id != organization_id:
        logger.warning(
            "assistant.tenant_mismatch",
            repository_id=str(repository.id),
            organization_id=str(organization_id),
        )
        raise PermissionDeniedError("This repository belongs to another organization.")

    conversations = ConversationRepo(db)
    conversation = conversations.get_or_create(
        repository.id,
        user_id=user.id if user is not None else None,
        conversation_id=conversation_id,
        title=text,
    )
    history = conversations.history(conversation.id, limit=MAX_HISTORY_TURNS)

    kind = classify_query(text)
    engine = retriever or HybridRetriever(db)
    retrieved = engine.retrieve(
        text,
        organization_id=organization_id,
        version=version,
        k=max(1, int(max_context_symbols)),
        kind=kind,
    )

    # Re-read the source for the chunks about to be shown to the model.
    #
    # The vector store holds where each chunk came from, not what it said -- see
    # Settings.store_chunk_text. Hydration happens HERE, after ranking, so only the
    # handful of chunks that survive are fetched rather than everything retrieval
    # considered. A chunk that cannot be re-read keeps an empty text and the prompt
    # builder simply cites it without quoting.
    hydrate(retrieved, repository)

    context = ContextBuilder().build_qa_context(text, retrieved, history)
    answer, model, tokens_in, tokens_out = _ask(
        provider or get_llm_provider(),
        text,
        context,
        history,
        retrieved,
        kind,
    )

    return _persist(
        conversations,
        conversation,
        question=text,
        answer=answer,
        citations=context.citations,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        took_ms=int((time.perf_counter() - started) * 1000),
        kind=kind,
        retrieved=len(retrieved),
    )


# ============================================================================ the call ===


def _ask(
    provider: LLMProvider,
    question: str,
    context: PromptContext,
    history: Sequence[object],
    retrieved: Sequence[RetrievedChunk],
    kind: QueryKind,
) -> tuple[str, str, int, int]:
    """Run the completion, falling back to a retrieval-only answer.

    Returns:
        ``(answer, model, tokens_in, tokens_out)``.
    """
    name = getattr(provider, "name", "llm")
    if not getattr(provider, "available", False) or name in _NON_CONVERSATIONAL_PROVIDERS:
        logger.info("assistant.retrieval_only", provider=name, reason="provider_not_conversational")
        return retrieval_only_answer(question, retrieved, kind), name, 0, 0

    try:
        response = provider.complete(build_qa_prompt(question, context, history))
    except Exception as exc:  # noqa: BLE001 - an assistant answer is never allowed to fail
        logger.warning(
            "assistant.provider_failed",
            provider=name,
            error=redact_secrets(str(exc))[:200],
        )
        return retrieval_only_answer(question, retrieved, kind), name, 0, 0

    answer = redact_secrets(str(response.text or "")).strip()
    if len(answer) < MIN_ANSWER_CHARS or response.provider in _NON_CONVERSATIONAL_PROVIDERS:
        logger.info(
            "assistant.retrieval_only",
            provider=response.provider,
            characters=len(answer),
            reason="degraded_response",
        )
        return (
            retrieval_only_answer(question, retrieved, kind),
            response.model,
            response.tokens_in,
            response.tokens_out,
        )
    return answer, response.model, response.tokens_in, response.tokens_out


def retrieval_only_answer(
    question: str,
    retrieved: Sequence[RetrievedChunk],
    kind: QueryKind = QueryKind.GENERAL,
) -> str:
    """Answer using retrieval alone, with no model involved.

    Used whenever the LLM is unavailable, mocked or unusable. It says what the index
    contains and where, which is a complete answer to a lookup question and an honest
    partial answer to anything else — and every line of it is a fact the retriever
    produced.

    Args:
        question: The user's question, used only to phrase the reply.
        retrieved: The chunks the retriever returned, best first.
        kind: The question's classification, which decides the framing.

    Returns:
        Markdown, already secret-redacted.
    """
    del question  # the retrieved set is the answer; the question is not restated
    if not retrieved:
        return (
            f"{NOT_IN_INDEX}\n\n"
            "Nothing in this repository's index matched that. Try naming a symbol, a "
            "class or a file path exactly as it appears in the code."
        )

    lead = {
        QueryKind.SYMBOL_LOOKUP: "Here is what the index has under that name:",
        QueryKind.IMPACT: "Here is what the dependency graph connects to that:",
        QueryKind.ARCHITECTURE: "The most relevant parts of the index are:",
        QueryKind.HOWTO: "The closest existing code in the index is:",
        QueryKind.GENERAL: "The most relevant code in the index is:",
    }[kind]

    lines: list[str] = [
        "No language model is available, so this is a retrieval-only answer: "
        "the code below is what the index holds, not an explanation of it.",
        "",
        lead,
        "",
    ]
    for chunk in retrieved[:10]:
        label = chunk.qualified_name or chunk.file_path
        kindly = f" [{chunk.symbol_type}]" if chunk.symbol_type else ""
        via = f" — via {', '.join(chunk.strategies)}" if chunk.strategies else ""
        lines.append(f"- `{chunk.citation}` **{label}**{kindly}{via}")

    best = retrieved[0]
    if best.signature:
        lines.extend(["", f"`{best.citation}`", "```", best.signature.strip(), "```"])
    return redact_secrets("\n".join(lines))


# ========================================================================= persistence ===


def _persist(
    conversations: ConversationRepo,
    conversation: Conversation,
    *,
    question: str,
    answer: str,
    citations: Sequence[Citation],
    model: str,
    tokens_in: int,
    tokens_out: int,
    took_ms: int,
    kind: QueryKind,
    retrieved: int,
) -> AssistantResponse:
    """Write both turns and build the response object."""
    payload = [citation.model_dump(mode="json") for citation in citations]
    conversations.add_message(conversation, MessageRole.USER, question)
    message = conversations.add_message(
        conversation,
        MessageRole.ASSISTANT,
        answer,
        citations=payload,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=model,
    )

    logger.info(
        "assistant.answered",
        repository_id=str(conversation.repository_id),
        conversation_id=str(conversation.id),
        message_id=str(message.id),
        kind=kind.value,
        retrieved=retrieved,
        citations=len(payload),
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        took_ms=took_ms,
    )
    return AssistantResponse(
        answer=answer,
        citations=list(citations),
        conversation_id=conversation.id,
        message_id=message.id,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        took_ms=took_ms,
    )


def _validated_question(question: str) -> str:
    """Trim and bound the question.

    Raises:
        ValidationError: The question is empty or too long.
    """
    text = str(question or "").strip()
    if not text:
        raise ValidationError("A question is required.")
    if len(text) > MAX_QUESTION_CHARS:
        raise ValidationError(f"A question may be at most {MAX_QUESTION_CHARS} characters.")
    return text
