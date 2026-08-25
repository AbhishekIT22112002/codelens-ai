"""Repository question answering, and the conversations it produces.

This is the shortest path in the product from a URL parameter to a prompt full of source
code, which makes it the module where a mistake is most expensive. Four properties carry
the weight here.

**Another organization's conversation is 404, and its contents never appear.** A
conversation transcript *is* source code -- the assistant quotes real files with real line
ranges, and an answer that leaks cannot be retracted. The tenancy tests below therefore
assert more than the status code: they assert that the seeded file paths and code do not
appear anywhere in the response body.

**Citations are evidence, not model output.** They come from the chunks the retriever
actually returned and actually put in the prompt, so every ``file_path`` and line range
points at code that exists. The tests assert the citations match the *seeded* symbols.

**There is always an answer** (build-contract section 15). With no language model -- the
suite's default is ``LLM_PROVIDER=mock``, ADR-0011's offline provider -- the service
degrades to a retrieval-only answer and says so, flagged in ``X-CodeLens-Answer-Source``
and ``X-CodeLens-Degraded``. A provider that raises must degrade the same way. Neither is
allowed to become a 500.

**Nothing unredacted reaches a provider.** The last test seeds a ``ghp_``-style token into
an indexed symbol, asks about it, and asserts the token is absent from the prompt the
provider stub received -- and that the placeholder is present, so the assertion cannot pass
merely because retrieval found nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.assistant import (
    ASSISTANT_RATE_LIMIT_PER_MINUTE,
    MAX_CONVERSATION_LIMIT,
    MAX_MESSAGE_LIMIT,
)
from app.models import Conversation, Message, Organization, Repository, RepositoryVersion, User
from app.models.enums import MessageRole
from app.schemas.assistant import AssistantResponse, ConversationRead, MessageRead
from app.services.ai import assistant as assistant_module
from tests import factories
from tests.conftest import RecordingLLMProvider

API = "/api/v1"

#: A syntactically valid UUID that names no row.
ABSENT_ID = "00000000-0000-4000-8000-000000000000"

#: A GitHub personal-access token shape that ``redact_secrets`` recognises.
LEAKED_TOKEN = "ghp_TESTtoken0123456789abcdefGHIJKLMNop"

#: What ``redact_secrets`` puts in its place.
REDACTION_PLACEHOLDER = "***REDACTED***"


def _ask_url(repository: Repository) -> str:
    """URL of the repository's assistant endpoint."""
    return f"{API}/repositories/{repository.id}/assistant"


def _conversations_url(repository: Repository) -> str:
    """URL of the repository's conversation list."""
    return f"{API}/repositories/{repository.id}/conversations"


def _messages_url(conversation: Conversation) -> str:
    """URL of one conversation's transcript."""
    return f"{API}/conversations/{conversation.id}/messages"


@pytest.fixture()
def conversational_llm(
    monkeypatch: pytest.MonkeyPatch,
    stub_llm: RecordingLLMProvider,
) -> RecordingLLMProvider:
    """Make the offline mock count as a conversational provider for this test.

    ``_ask`` short-circuits to a retrieval-only answer for any provider named in
    ``_NON_CONVERSATIONAL_PROVIDERS`` -- which is exactly ``{"mock"}`` -- and never calls
    ``complete()``. That is the right production behaviour and the reason the degraded
    tests below need no setup at all, but it also means the *prompt-building* path is
    never exercised. Emptying the set routes the question through ``build_qa_prompt`` and
    into the recorder, so a test can assert on what a real provider would have received.

    Returns:
        The same recorder as :func:`stub_llm`.
    """
    monkeypatch.setattr(assistant_module, "_NON_CONVERSATIONAL_PROVIDERS", frozenset())
    return stub_llm


# ================================================================= asking ==


def test_a_question_is_answered_with_citations_from_the_index(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    source_file: Any,
) -> None:
    """The answer is grounded: every citation names a symbol that was actually seeded."""
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card` defined?"},
    )

    assert response.status_code == 200
    answer = AssistantResponse.model_validate(response.json())
    assert answer.answer.strip() != ""
    assert answer.citations, "a seeded symbol must produce at least one citation"

    cited = {citation.symbol for citation in answer.citations}
    assert "src.payments.service.charge_card" in cited
    charge_card = next(
        citation
        for citation in answer.citations
        if citation.symbol == "src.payments.service.charge_card"
    )
    assert charge_card.file_path == source_file.path
    assert charge_card.start_line == symbols[0].start_line
    assert charge_card.end_line == symbols[0].end_line


def test_asking_persists_both_turns_of_the_exchange(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    db_session: Session,
    user: User,
) -> None:
    """The question and the answer are written into the caller's transaction, in order."""
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card` defined?"},
    )

    answer = AssistantResponse.model_validate(response.json())
    conversation = db_session.get(Conversation, answer.conversation_id)
    assert conversation is not None
    assert conversation.repository_id == repository.id
    assert conversation.user_id == user.id

    turns = list(
        db_session.execute(
            select(Message)
            .where(Message.conversation_id == answer.conversation_id)
            .order_by(Message.created_at.asc())
        )
        .scalars()
        .all()
    )
    assert [turn.role for turn in turns] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert turns[0].content == "Where is `charge_card` defined?"
    assert turns[1].id == answer.message_id
    assert turns[1].citations, "the assistant turn keeps the citations it was given"


def test_a_second_question_continues_the_same_conversation(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    db_session: Session,
) -> None:
    """Passing ``conversation_id`` appends to the thread instead of starting a new one."""
    first = AssistantResponse.model_validate(
        authed_client.post(
            _ask_url(repository),
            json={"question": "Where is `charge_card` defined?"},
        ).json()
    )

    second = AssistantResponse.model_validate(
        authed_client.post(
            _ask_url(repository),
            json={
                "question": "And who calls `charge_card`?",
                "conversation_id": str(first.conversation_id),
            },
        ).json()
    )

    assert second.conversation_id == first.conversation_id
    assert second.message_id != first.message_id
    count = db_session.execute(
        select(Message).where(Message.conversation_id == first.conversation_id)
    ).scalars()
    assert len(list(count)) == 4


def test_a_repository_that_has_never_been_indexed_is_404(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """There is nothing to retrieve from, and inventing an answer would be worse."""
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "How does billing work?"},
    )

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["details"]["resource"] == "RepositoryVersion"
    assert "analyze" in error["details"]["hint"]


def test_asking_requires_authentication(client: TestClient, repository: Repository) -> None:
    """The rate-limit guard runs behind authentication, so an anonymous caller gets 401."""
    response = client.post(_ask_url(repository), json={"question": "Anything?"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"


# ============================================================== the bounds ==


def test_an_over_long_question_is_rejected(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """4000 characters is the cap; 4001 is a validation error, not a truncated prompt."""
    response = authed_client.post(_ask_url(repository), json={"question": "x" * 4001})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_an_empty_question_is_rejected(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """An empty string is not a question and must not reach the retriever."""
    response = authed_client.post(_ask_url(repository), json={"question": ""})

    assert response.status_code == 422


def test_max_context_symbols_is_bounded(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """The retrieval budget is capped at 50 chunks by the request schema."""
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card`?", "max_context_symbols": 51},
    )

    assert response.status_code == 422


def test_questions_are_rate_limited_per_caller(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
) -> None:
    """A question is the only request that can spend money, so it has its own budget."""
    body = {"question": "Where is `charge_card` defined?"}
    for _ in range(ASSISTANT_RATE_LIMIT_PER_MINUTE):
        assert authed_client.post(_ask_url(repository), json=body).status_code == 200

    refused = authed_client.post(_ask_url(repository), json=body)

    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"


# =========================================================== conversations ==


def test_conversations_are_listed_for_the_whole_organization(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    conversation: Conversation,
    db_session: Session,
    admin_user: User,
) -> None:
    """Colleagues sharing a repository are meant to read each other's threads."""
    colleagues = factories.make_conversation(
        db_session,
        repository=repository,
        user=admin_user,
        title="Why does refund_card retry?",
    )
    factories.make_message(db_session, conversation=colleagues)

    response = authed_client.get(_conversations_url(repository))

    assert response.status_code == 200
    rows = [ConversationRead.model_validate(item) for item in response.json()]
    assert {row.id for row in rows} == {conversation.id, colleagues.id}
    assert next(row for row in rows if row.id == colleagues.id).message_count == 1
    assert next(row for row in rows if row.id == conversation.id).message_count == 0


def test_the_mine_filter_narrows_to_the_callers_own_threads(
    authed_client: TestClient,
    repository: Repository,
    conversation: Conversation,
    db_session: Session,
    admin_user: User,
) -> None:
    """``?mine=true`` is the opt-in narrowing, not the default."""
    factories.make_conversation(db_session, repository=repository, user=admin_user)

    response = authed_client.get(_conversations_url(repository), params={"mine": True})

    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [str(conversation.id)]


def test_the_conversation_limit_is_bounded(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """``message_count`` costs a query per row, so the ceiling is enforced."""
    response = authed_client.get(
        _conversations_url(repository),
        params={"limit": MAX_CONVERSATION_LIMIT + 1},
    )

    assert response.status_code == 422


def test_messages_are_returned_oldest_first_with_their_citations(
    authed_client: TestClient,
    repository: Repository,
    conversation: Conversation,
    db_session: Session,
) -> None:
    """A transcript reads chronologically, and a past answer stays checkable."""
    written_at = datetime.now(UTC)
    question = factories.make_message(
        db_session,
        conversation=conversation,
        role=MessageRole.USER,
        content="Where is charge_card?",
    )
    answer = factories.make_message(
        db_session,
        conversation=conversation,
        role=MessageRole.ASSISTANT,
        content="It is in src/payments/service.py.",
        citations=[
            {
                "file_path": "src/payments/service.py",
                "start_line": 10,
                "end_line": 24,
                "symbol": "src.payments.service.charge_card",
                "score": 0.5,
            }
        ],
        model="mock",
    )
    # ``ConversationRepo.add_message`` nudges each turn's timestamp forward so a thread's
    # order is total; the factory writes rows directly, so the same is done by hand here.
    question.created_at = written_at
    answer.created_at = written_at + timedelta(milliseconds=1)
    db_session.flush()

    response = authed_client.get(_messages_url(conversation))

    assert response.status_code == 200
    turns = [MessageRead.model_validate(item) for item in response.json()]
    assert [turn.id for turn in turns] == [question.id, answer.id]
    assert turns[1].role is MessageRole.ASSISTANT
    assert turns[1].citations[0].file_path == "src/payments/service.py"
    assert turns[1].citations[0].start_line == 10


def test_the_message_limit_is_bounded(
    authed_client: TestClient,
    conversation: Conversation,
) -> None:
    """A transcript window is capped so one thread cannot return unbounded code."""
    response = authed_client.get(
        _messages_url(conversation),
        params={"limit": MAX_MESSAGE_LIMIT + 1},
    )

    assert response.status_code == 422


# ================================================================= tenancy ==


def test_messages_of_another_organizations_conversation_are_404_and_leak_nothing(
    authed_client: TestClient,
    other_org_client: TestClient,
    conversation: Conversation,
    db_session: Session,
) -> None:
    """The worst-case leak in the product: a transcript is source code.

    A conversation id is a bare UUID in a URL. If the tenant filter were missing, a
    member of any other organization could walk this endpoint and read another company's
    code, verbatim, with file paths and line numbers. So this test asserts far more than
    the status code: none of the seeded content may appear anywhere in the response.

    The owning tenant is driven against the *same* url first, and must see all of it.
    Without that half, a regression that made this endpoint return an empty transcript to
    everybody would satisfy every "must not appear" assertion below and look like a pass.
    """
    factories.make_message(
        db_session,
        conversation=conversation,
        role=MessageRole.ASSISTANT,
        content=(
            "`src/payments/ledger.py:88-104` settles balances with "
            "`SETTLEMENT_PRIVATE_SALT` before writing them."
        ),
        citations=[
            {
                "file_path": "src/payments/ledger.py",
                "start_line": 88,
                "end_line": 104,
                "symbol": "src.payments.ledger.settle",
                "snippet": "def settle(balance: int) -> int:",
                "score": 0.9,
            }
        ],
    )

    owner = authed_client.get(_messages_url(conversation))
    assert owner.status_code == 200
    assert "SETTLEMENT_PRIVATE_SALT" in owner.text
    assert "src/payments/ledger.py" in owner.text

    response = other_org_client.get(_messages_url(conversation))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["details"]["resource"] == "Conversation"
    body = response.text
    assert "ledger.py" not in body
    assert "SETTLEMENT_PRIVATE_SALT" not in body
    assert "settle" not in body


def test_an_absent_conversation_is_indistinguishable_from_a_foreign_one(
    authed_client: TestClient,
    other_org_client: TestClient,
    conversation: Conversation,
) -> None:
    """404-not-403: the endpoint cannot be walked to discover which ids exist."""
    absent = authed_client.get(f"{API}/conversations/{ABSENT_ID}/messages")
    foreign = other_org_client.get(_messages_url(conversation))

    assert absent.status_code == foreign.status_code == 404
    assert absent.json()["error"]["code"] == foreign.json()["error"]["code"]
    assert absent.json()["error"]["message"] == foreign.json()["error"]["message"]


def test_asking_about_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
) -> None:
    """A foreign tenant cannot turn a repository id into a prompt full of its code."""
    response = other_org_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card` defined?"},
    )

    assert response.status_code == 404
    assert "charge_card" not in response.text
    assert "payments" not in response.text


def test_asking_creates_no_conversation_for_a_foreign_tenant(
    other_org_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    db_session: Session,
) -> None:
    """A refused question must not leave a thread behind on the victim's repository."""
    other_org_client.post(_ask_url(repository), json={"question": "Anything at all?"})

    threads = db_session.execute(
        select(Conversation).where(Conversation.repository_id == repository.id)
    ).scalars()
    assert list(threads) == []


def test_listing_another_organizations_conversations_is_404(
    other_org_client: TestClient,
    repository: Repository,
    conversation: Conversation,
) -> None:
    """Even the *titles* are private -- a title is the first line of a question."""
    response = other_org_client.get(_conversations_url(repository))

    assert response.status_code == 404
    assert conversation.title not in response.text


# ================================================== graceful degradation ==


def test_with_no_language_model_the_answer_is_degraded_but_useful(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    stub_llm: RecordingLLMProvider,
) -> None:
    """Build-contract section 15: no provider is a degraded answer, never a 500.

    The suite runs on ADR-0011's offline mock, which is exactly the deployment mode the
    contract describes. The answer must still be *useful* -- it lists what the index
    actually holds, with exact line ranges -- and must say what it is, both in prose and
    in the two response headers a client can read without parsing prose.
    """
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card` defined?"},
    )

    assert response.status_code == 200
    assert response.headers["X-CodeLens-Answer-Source"] == "retrieval"
    degraded = response.headers["X-CodeLens-Degraded"].split(",")
    assert "llm_provider" in degraded
    assert "vector_search" in degraded, "no Qdrant is configured in the test environment"

    answer = AssistantResponse.model_validate(response.json())
    assert "No language model is available" in answer.answer
    assert "src/payments/service.py:10-24" in answer.answer
    assert answer.tokens_in == 0
    assert answer.tokens_out == 0
    assert stub_llm.calls == [], "the mock is not consulted for free-form questions"


def test_a_provider_that_raises_degrades_instead_of_failing(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    conversational_llm: RecordingLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable model is the common production failure, and it must not 500."""

    def _explode(*_: Any, **__: Any) -> Any:
        raise RuntimeError("connection refused talking to the model host")

    monkeypatch.setattr(conversational_llm, "complete", _explode)

    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `charge_card` defined?"},
    )

    assert response.status_code == 200
    assert response.headers["X-CodeLens-Answer-Source"] == "retrieval"
    answer = AssistantResponse.model_validate(response.json())
    assert "No language model is available" in answer.answer
    assert answer.citations, "retrieval still succeeded, so the citations are still real"


def test_a_question_matching_nothing_says_so_honestly(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
) -> None:
    """ "I don't see that in the indexed code" beats an invented answer."""
    response = authed_client.post(
        _ask_url(repository),
        json={"question": "Where is `quantum_flux_capacitor_reticulator` defined?"},
    )

    assert response.status_code == 200
    answer = AssistantResponse.model_validate(response.json())
    assert answer.citations == []
    assert assistant_module.NOT_IN_INDEX in answer.answer


def test_a_model_backed_answer_is_flagged_as_such(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    symbols: list[Any],
    conversational_llm: RecordingLLMProvider,
    settings_override: Any,
) -> None:
    """The header is not hard-coded: a real completion reports ``llm``, not ``retrieval``.

    ``_degraded_subsystems`` calls the provider degraded when ``LLM_PROVIDER`` *is* the
    offline mock, independently of whether a model answered -- so a deployment that names
    a real provider is what distinguishes the two flags, and that is what is simulated
    here.
    """
    settings_override(llm_provider="openai")
    conversational_llm.queue_response(
        "`charge_card` converts the amount to minor units and posts it to the ledger.",
        tokens_in=321,
        tokens_out=45,
    )

    response = authed_client.post(
        _ask_url(repository),
        json={"question": "What does `charge_card` do?"},
    )

    assert response.status_code == 200
    assert response.headers["X-CodeLens-Answer-Source"] == "llm"
    assert "llm_provider" not in response.headers.get("X-CodeLens-Degraded", "")
    answer = AssistantResponse.model_validate(response.json())
    assert answer.tokens_in == 321
    assert answer.tokens_out == 45
    assert answer.answer.startswith("`charge_card` converts")


# ================================================================ redaction ==


def test_the_prompt_handed_to_the_provider_has_secrets_redacted(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
    conversational_llm: RecordingLLMProvider,
    db_session: Session,
) -> None:
    """A credential in the indexed code must never reach a model provider.

    A cloned repository routinely contains real credentials -- a checked-in ``.env``, a
    fixture, a token in a docstring. The context builder runs every retrieved chunk
    through ``redact_secrets`` before it becomes a prompt, and this is the test that
    proves that path is actually wired rather than merely available.

    The recorder captures the messages *as the assistant built them*, before the base
    provider's own redaction pass, so a pass here means the context builder did the work
    and not a later safety net.
    """
    factories.make_symbol(
        db_session,
        version=repository_version,
        file=source_file,
        name="load_deploy_credentials",
        qualified_name="src.payments.service.load_deploy_credentials",
        docstring=f"Falls back to the hard-coded deploy token {LEAKED_TOKEN} in dev.",
    )
    conversational_llm.queue_response(
        "It reads a deploy token from the environment and caches it for the process."
    )

    response = authed_client.post(
        _ask_url(repository),
        json={"question": "What does `load_deploy_credentials` do?"},
    )

    assert response.status_code == 200
    assert conversational_llm.calls, "the provider must actually have been consulted"

    prompt = conversational_llm.last_prompt
    assert LEAKED_TOKEN not in prompt
    assert REDACTION_PLACEHOLDER in prompt, (
        "the docstring must have reached the prompt at all -- without this the assertion "
        "above would pass simply because retrieval returned nothing"
    )
    assert "load_deploy_credentials" in prompt


def test_a_redacted_secret_does_not_reach_the_response_or_the_transcript(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
    db_session: Session,
) -> None:
    """The citation snippets and the persisted turn are redacted too, not just the prompt."""
    factories.make_symbol(
        db_session,
        version=repository_version,
        file=source_file,
        name="load_deploy_credentials",
        qualified_name="src.payments.service.load_deploy_credentials",
        docstring=f"Falls back to the hard-coded deploy token {LEAKED_TOKEN} in dev.",
    )

    response = authed_client.post(
        _ask_url(repository),
        json={"question": "What does `load_deploy_credentials` do?"},
    )

    assert response.status_code == 200
    assert LEAKED_TOKEN not in response.text

    answer = AssistantResponse.model_validate(response.json())
    stored = db_session.get(Message, answer.message_id)
    assert stored is not None
    assert LEAKED_TOKEN not in stored.content
    assert LEAKED_TOKEN not in str(stored.citations)


def test_conversations_of_a_repository_are_scoped_to_that_repository(
    authed_client: TestClient,
    org: Organization,
    repository: Repository,
    conversation: Conversation,
    db_session: Session,
) -> None:
    """A second repository in the same tenant keeps its own threads."""
    sibling = factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/ledger",
        github_repo_id=555_099,
    )
    factories.make_conversation(db_session, repository=sibling, title="How does the ledger post?")

    response = authed_client.get(_conversations_url(repository))

    assert [item["id"] for item in response.json()] == [str(conversation.id)]
