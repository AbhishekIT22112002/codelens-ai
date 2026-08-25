"""Keyword search and hybrid semantic search over an indexed repository.

Two properties carry this file.

**`q` is never SQL.** The lexical search builds a ranked ``LIKE`` over ``name`` and
``qualified_name``. ``%`` and ``_`` are wildcards to ``LIKE`` and a quote is a string
terminator to a careless query builder, so this module seeds symbols that contain each of
those characters and then asserts the **result set** — the only evidence that separates
"escaped correctly" from "happens not to have blown up". If ``_`` leaked through as a
wildcard, searching ``charge_card`` would also return ``chargeXcard``; if ``%`` leaked
through, searching ``%`` would return the entire repository.

**Degradation is visible, not silent.** Qdrant and an embedding provider are optional
(build-contract section 15, ADR-0010). With the vector store cold, ``POST
/semantic-search`` must still answer — from symbol, graph and path evidence — and must
report ``mode: "keyword"`` rather than dressing worse results up as ``"hybrid"``. A 500
there would take the whole search page down over a missing optional dependency.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.v1 import search as search_routes
from app.models import File, Organization, Repository, RepositoryVersion, Symbol
from app.models.enums import RelationshipType, SymbolType
from app.schemas.search import SearchResponse
from app.services.ai import retrieval as retrieval_module
from app.services.ai.vector_store import VectorHit
from tests import factories

#: The factory's default ``parameters`` is a list of dicts; the column and
#: ``SymbolRead.parameters`` both carry the analyzer's ``list[str]``. Non-empty, because
#: an empty list is falsy and the factory substitutes its own default for it.
PARAMETERS: list[str] = ["value: int"]

SERVICE_PATH = "src/payments/service.py"
API_PATH = "src/payments/api.py"
INVOICE_PATH = "src/billing/invoice.py"
TEST_PATH = "tests/test_payments.py"


@dataclass(frozen=True)
class Seeded:
    """The searchable snapshot every test here reads.

    The symbol names are chosen adversarially: ``charge_card`` and ``chargeXcard`` differ
    only where a ``LIKE`` wildcard would hide the difference, ``discount%rate`` carries a
    literal ``%``, and ``o'brien_report`` carries a quote.
    """

    version: RepositoryVersion
    charge_card: Symbol
    charge_x_card: Symbol
    discount_rate: Symbol
    obrien_report: Symbol
    render_invoice: Symbol
    invoice_file: File


@pytest.fixture()
def seeded(db_session: Session, repository_version: RepositoryVersion) -> Seeded:
    """Populate ``repository_version`` with files and deliberately awkward symbol names."""
    service_file = factories.make_file(db_session, version=repository_version, path=SERVICE_PATH)
    api_file = factories.make_file(db_session, version=repository_version, path=API_PATH)
    invoice_file = factories.make_file(db_session, version=repository_version, path=INVOICE_PATH)
    factories.make_file(db_session, version=repository_version, path=TEST_PATH, is_test=True)

    def symbol(file: File, name: str, qualified_name: str, **fields: Any) -> Symbol:
        return factories.make_symbol(
            db_session,
            version=repository_version,
            file=file,
            name=name,
            qualified_name=qualified_name,
            parameters=PARAMETERS,
            **fields,
        )

    charge_card = symbol(
        service_file,
        "charge_card",
        "src.payments.service.charge_card",
        docstring="Charge a card in minor units.",
    )
    charge_x_card = symbol(service_file, "chargeXcard", "src.payments.service.chargeXcard")
    discount_rate = symbol(service_file, "discount%rate", "src.payments.service.discount%rate")
    obrien_report = symbol(api_file, "o'brien_report", "src.payments.api.o'brien_report")
    render_invoice = symbol(invoice_file, "render_invoice", "src.billing.invoice.render_invoice")
    checkout = symbol(
        api_file,
        "checkout_handler",
        "POST /checkout",
        type=SymbolType.API_ENDPOINT,
    )
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=checkout,
        target_symbol=charge_card,
        type=RelationshipType.CALLS,
    )
    db_session.flush()

    return Seeded(
        version=repository_version,
        charge_card=charge_card,
        charge_x_card=charge_x_card,
        discount_rate=discount_rate,
        obrien_report=obrien_report,
        render_invoice=render_invoice,
        invoice_file=invoice_file,
    )


@pytest.fixture()
def bare_repository(db_session: Session, org: Organization) -> Repository:
    """A repository of the caller's own organization that has never been indexed."""
    return factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/never-indexed",
        github_repo_id=556_556,
    )


def search_url(repository: Repository) -> str:
    """URL of the keyword search for ``repository``."""
    return f"/api/v1/repositories/{repository.id}/search"


def semantic_url(repository: Repository) -> str:
    """URL of the semantic search for ``repository``."""
    return f"/api/v1/repositories/{repository.id}/semantic-search"


def names_of(response: Any) -> set[str]:
    """Return the ``name`` of every hit in a search response."""
    return {item["name"] for item in response.json()["items"]}


def error_of(response: Any) -> dict[str, Any]:
    """Return the ``error`` object of a failure envelope."""
    body = response.json()
    assert "error" in body, body
    return dict(body["error"])


# =============================================================== keyword search ==


def test_search_finds_a_seeded_symbol(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """An exact identifier ranks first, scored 1.0, and links back to its symbol row."""
    response = authed_client.get(search_url(repository), params={"q": "charge_card"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "keyword"
    assert result.took_ms >= 0
    assert result.total >= 1

    top = result.items[0]
    assert top.name == "charge_card"
    assert top.kind == "symbol"
    assert top.symbol_id == seeded.charge_card.id
    assert top.qualified_name == "src.payments.service.charge_card"
    assert top.file_path == SERVICE_PATH
    assert top.symbol_type is SymbolType.FUNCTION
    assert top.score == 1.0
    assert top.highlights == ["charge_card", "src.payments.service.charge_card"]


def test_search_is_case_insensitive(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Ranking runs on ``lower()`` of both sides, so the caller's casing does not matter."""
    response = authed_client.get(search_url(repository), params={"q": "CHARGE_CARD"})

    assert response.status_code == 200
    assert response.json()["items"][0]["name"] == "charge_card"


def test_search_kind_symbol_returns_only_symbols(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`kind=symbol` suppresses the path leg entirely."""
    response = authed_client.get(search_url(repository), params={"q": "payments", "kind": "symbol"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.items
    assert {item.kind for item in result.items} == {"symbol"}


def test_search_kind_file_returns_only_files(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`kind=file` searches paths, and a file hit carries no symbol identity."""
    response = authed_client.get(search_url(repository), params={"q": "payments", "kind": "file"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.items
    assert {item.kind for item in result.items} == {"file"}
    assert {item.file_path for item in result.items} == {SERVICE_PATH, API_PATH, TEST_PATH}
    assert all(item.symbol_id is None for item in result.items)
    assert all(item.qualified_name is None for item in result.items)


def test_search_without_kind_merges_both(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Omitting `kind` returns symbols and files in one score-ordered list."""
    response = authed_client.get(search_url(repository), params={"q": "payments"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert {item.kind for item in result.items} == {"symbol", "file"}
    scores = [item.score for item in result.items]
    assert scores == sorted(scores, reverse=True)


@pytest.mark.parametrize("params", [{}, {"q": ""}])
def test_search_rejects_a_missing_or_empty_q(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    params: dict[str, str],
) -> None:
    """`q` is required and must be at least one character."""
    response = authed_client.get(search_url(repository), params=params)

    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "validation_error"
    assert any(detail["loc"] == ["query", "q"] for detail in error["details"])


def test_search_rejects_an_over_long_q(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A 513-character term is refused at the edge rather than becoming a ``LIKE`` pattern."""
    response = authed_client.get(search_url(repository), params={"q": "a" * 513})

    assert response.status_code == 422
    assert error_of(response)["code"] == "validation_error"


def test_search_treats_percent_as_a_literal_not_a_wildcard(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Searching ``%`` returns the one symbol whose name contains ``%`` — not everything.

    This is the assertion, not the absence of an exception: an unescaped ``%`` would make
    the pattern ``%%%`` and match every row in the snapshot.
    """
    response = authed_client.get(search_url(repository), params={"q": "%"})

    assert response.status_code == 200
    assert names_of(response) == {"discount%rate"}


def test_search_treats_underscore_as_a_literal_not_a_wildcard(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """``charge_card`` must not also match ``chargeXcard``.

    ``_`` matches any single character in ``LIKE``. The two seeded names differ only at
    that position, so this is the smallest possible witness for the escape being applied.
    """
    response = authed_client.get(search_url(repository), params={"q": "charge_card"})

    assert response.status_code == 200
    names = names_of(response)
    assert "charge_card" in names
    assert "chargeXcard" not in names


def test_search_treats_a_quote_as_a_literal(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A term containing a single quote is a term, and it finds the symbol that has one."""
    response = authed_client.get(search_url(repository), params={"q": "o'brien"})

    assert response.status_code == 200
    assert names_of(response) == {"o'brien_report"}


@pytest.mark.parametrize(
    "injection",
    [
        "' OR 1=1 --",
        "'; DROP TABLE symbols; --",
        "\\%",
        "100%_",
        '" OR "1"="1',
    ],
    ids=lambda value: str(value)[:24],
)
def test_search_treats_an_injection_attempt_as_an_ordinary_term(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
    injection: str,
) -> None:
    """A hostile term matches nothing, changes nothing, and answers 200.

    The row count is re-read afterwards: a term that reached the parser could have
    dropped the table, and an empty result set would look identical.
    """
    response = authed_client.get(search_url(repository), params={"q": injection})

    assert response.status_code == 200
    assert response.json()["items"] == []
    surviving = (
        db_session.query(Symbol).filter(Symbol.repository_version_id == seeded.version.id).count()
    )
    assert surviving == 6


def test_search_limit_bounds_the_hits(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`limit` cuts the merged list; it does not change what was searched."""
    response = authed_client.get(search_url(repository), params={"q": "payments", "limit": 1})

    assert response.status_code == 200
    assert len(response.json()["items"]) == 1


@pytest.mark.parametrize("limit", [0, 101, 100_000])
def test_search_rejects_an_out_of_range_limit(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    limit: int,
) -> None:
    """The hit ceiling is enforced at the edge, not clamped silently."""
    response = authed_client.get(search_url(repository), params={"q": "payments", "limit": limit})

    assert response.status_code == 422
    assert error_of(response)["code"] == "validation_error"


def test_search_of_an_unindexed_repository_returns_no_hits(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """No index is an empty, honest answer rather than an error."""
    response = authed_client.get(search_url(bare_repository), params={"q": "charge_card"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.items == []
    assert result.total == 0
    assert result.mode == "keyword"


def test_search_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A foreign tenant cannot search a repository it does not own."""
    response = other_org_client.get(search_url(repository), params={"q": "charge_card"})

    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"


# ============================================================== semantic search ==


class FakeVectorStore:
    """A vector store that is up and returns whatever the test planted in it.

    Stands in for :class:`~app.services.ai.vector_store.QdrantStore` at the same seam the
    retriever resolves it from, so ``HybridRetriever`` — the fusion, the graph expansion,
    the tenant filter — all run for real; only Qdrant is gone.

    Attributes:
        calls: One dict per search, with the query vector and the filters it was given.
    """

    def __init__(self, hits: Sequence[VectorHit], *, available: bool = True) -> None:
        self._hits = list(hits)
        self.available = available
        self.disabled_reason: str | None = None if available else "qdrant_not_configured"
        self.calls: list[dict[str, Any]] = []

    def search(
        self,
        vector: Sequence[float],
        *,
        organization_id: UUID | str,
        repository_version_id: UUID | str,
        limit: int = 12,
        language: str | None = None,
        file_path: str | None = None,
        score_threshold: float | None = None,
    ) -> list[VectorHit]:
        """Record the call and return the planted hits."""
        self.calls.append(
            {
                "vector": list(vector),
                "organization_id": organization_id,
                "repository_version_id": repository_version_id,
                "limit": limit,
                "language": language,
            }
        )
        return list(self._hits) if self.available else []


def install_vector_store(
    monkeypatch: pytest.MonkeyPatch,
    store: FakeVectorStore,
) -> FakeVectorStore:
    """Point ``HybridRetriever`` at ``store`` for the rest of the test."""
    monkeypatch.setattr(retrieval_module, "get_vector_store", lambda: store)
    return store


def test_semantic_search_falls_back_to_lexical_when_the_vector_store_is_cold(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """With Qdrant unconfigured the request still answers, and says it went lexical.

    This is the default state of the suite (``QDRANT_URL`` is empty), and it is the state
    of every deployment that has not started a vector store yet. A 500 here would take
    the search page down over an optional dependency.
    """
    response = authed_client.post(semantic_url(repository), json={"query": "where is charge_card"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "keyword"
    assert result.items
    assert "charge_card" in {item.name for item in result.items}


def test_semantic_search_surfaces_a_path_match_when_the_vector_leg_is_down(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Path evidence replaces the missing vector leg: no symbol is called "invoice"...

    ...but ``src/billing/invoice.py`` is still the right answer, and the fallback finds it
    by reducing the question to its identifiers first.
    """
    response = authed_client.post(
        semantic_url(repository), json={"query": "where is the invoice module"}
    )

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "keyword"
    assert INVOICE_PATH in {item.file_path for item in result.items}


def test_semantic_search_reports_hybrid_when_the_vector_leg_contributes(
    authed_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    org: Organization,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """With a live vector store the mode becomes `hybrid` and chunk hits appear.

    The store also records what it was asked, which is how this asserts that the
    (deterministic, offline) embedder really ran and that the tenant and snapshot filters
    were passed down rather than assumed.
    """
    store = install_vector_store(
        monkeypatch,
        FakeVectorStore(
            [
                VectorHit(
                    id="chunk-1",
                    score=0.93,
                    file_path=INVOICE_PATH,
                    qualified_name="",
                    start_line=1,
                    end_line=20,
                    language="python",
                    symbol_type="module",
                    text="def render_invoice(order):\n    return total(order)",
                    payload={"signature": "render_invoice(order)"},
                )
            ]
        ),
    )

    response = authed_client.post(
        semantic_url(repository), json={"query": "how is an invoice rendered"}
    )

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "hybrid"

    chunks = [item for item in result.items if item.kind == "chunk"]
    assert len(chunks) == 1
    assert chunks[0].file_path == INVOICE_PATH
    assert chunks[0].snippet is not None and "render_invoice" in chunks[0].snippet

    assert store.calls, "the vector leg was never reached"
    call = store.calls[0]
    assert call["organization_id"] == org.id
    assert call["repository_version_id"] == seeded.version.id
    assert len(call["vector"]) > 0
    assert all(isinstance(value, float) for value in call["vector"])


def test_semantic_search_reports_keyword_when_the_store_is_up_but_silent(
    authed_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`hybrid` means the vector leg *contributed*, not merely that it was reachable."""
    install_vector_store(monkeypatch, FakeVectorStore([]))

    response = authed_client.post(semantic_url(repository), json={"query": "where is charge_card"})

    assert response.status_code == 200
    assert SearchResponse.model_validate(response.json()).mode == "keyword"


def test_semantic_search_survives_an_embedder_failure(
    authed_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A provider that raises degrades the vector leg, not the request."""
    install_vector_store(monkeypatch, FakeVectorStore([]))

    class BrokenEmbedder:
        """An embedding provider whose backend is down."""

        dimension = 8

        def embed(self, texts: list[str]) -> list[list[float]]:
            """Fail the way an unreachable provider does."""
            raise RuntimeError("embedding backend unreachable")

        def embed_one(self, text: str) -> list[float]:
            """Fail identically for the single-text form."""
            raise RuntimeError("embedding backend unreachable")

    monkeypatch.setattr(retrieval_module, "get_embedder", BrokenEmbedder)

    response = authed_client.post(semantic_url(repository), json={"query": "where is charge_card"})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "keyword"
    assert result.items


def test_semantic_search_survives_a_retriever_failure(
    authed_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Even a retriever that blows up entirely degrades to lexical rather than 500."""

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("retrieval subsystem is down")

    monkeypatch.setattr(search_routes, "HybridRetriever", explode)

    response = authed_client.post(
        semantic_url(repository), json={"query": "where is the invoice module"}
    )

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.mode == "keyword"
    # Path evidence is all that is left, and it is still a useful answer.
    assert INVOICE_PATH in {item.file_path for item in result.items}


def test_semantic_search_filters_by_path_prefix(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`path_prefix` confines the answer to one subtree, and really drops the rest."""
    query = "render_invoice or charge_card"
    unfiltered = authed_client.post(semantic_url(repository), json={"query": query})
    response = authed_client.post(
        semantic_url(repository), json={"query": query, "path_prefix": "src/billing"}
    )

    assert unfiltered.status_code == 200
    assert {item["file_path"] for item in unfiltered.json()["items"]} >= {
        SERVICE_PATH,
        INVOICE_PATH,
    }

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.items
    assert all(item.file_path.startswith("src/billing") for item in result.items)


def test_semantic_search_filters_by_symbol_type(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`symbol_types` restricts the fused hits, and file hits are dropped with them."""
    response = authed_client.post(
        semantic_url(repository),
        json={"query": "checkout", "symbol_types": [SymbolType.API_ENDPOINT.value]},
    )

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert result.items
    assert {item.symbol_type for item in result.items} == {SymbolType.API_ENDPOINT}


def test_semantic_search_min_score_drops_the_weaker_hits(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Scores are response-relative, so `min_score` compares against a best hit of 1.0."""
    unfiltered = authed_client.post(semantic_url(repository), json={"query": "charge_card"})
    filtered = authed_client.post(
        semantic_url(repository), json={"query": "charge_card", "min_score": 1.0}
    )

    assert unfiltered.status_code == 200
    assert filtered.status_code == 200
    strong = SearchResponse.model_validate(filtered.json())
    assert strong.items
    assert all(item.score >= 1.0 for item in strong.items)
    assert len(strong.items) < len(unfiltered.json()["items"])


def test_semantic_search_limit_bounds_the_hits(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`limit` bounds the fused list and `total` agrees with what was returned."""
    response = authed_client.post(semantic_url(repository), json={"query": "payments", "limit": 2})

    assert response.status_code == 200
    result = SearchResponse.model_validate(response.json())
    assert len(result.items) <= 2
    assert result.total == len(result.items)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": ""},
        {"query": "charge_card", "limit": 0},
        {"query": "charge_card", "limit": 101},
        {"query": "charge_card", "min_score": 1.5},
        {"query": "charge_card", "commit_sha": "abc"},
    ],
    ids=["missing", "empty", "limit-0", "limit-101", "min-score-1.5", "short-sha"],
)
def test_semantic_search_rejects_a_malformed_body(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    body: dict[str, Any],
) -> None:
    """The request schema is enforced before anything is retrieved."""
    response = authed_client.post(semantic_url(repository), json=body)

    assert response.status_code == 422
    assert error_of(response)["code"] == "validation_error"


def test_semantic_search_pins_to_an_indexed_commit(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A `commit_sha` of this repository's own indexed snapshot is honoured."""
    response = authed_client.post(
        semantic_url(repository),
        json={"query": "charge_card", "commit_sha": seeded.version.commit_sha},
    )

    assert response.status_code == 200
    assert response.json()["items"]


def test_semantic_search_with_an_unknown_commit_sha_is_404(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A commit that names no indexed snapshot of *this* repository is absent."""
    response = authed_client.post(
        semantic_url(repository),
        json={"query": "charge_card", "commit_sha": "f" * 40},
    )

    assert response.status_code == 404
    error = error_of(response)
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "RepositoryVersion"


def test_semantic_search_of_an_unindexed_repository_is_404(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """Unlike the keyword search, a semantic search needs a snapshot to run against."""
    response = authed_client.post(semantic_url(bare_repository), json={"query": "charge_card"})

    assert response.status_code == 404
    assert error_of(response)["code"] == "repository_not_indexed"


def test_semantic_search_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The tenancy check runs before any retrieval, and reports absence, not refusal."""
    response = other_org_client.post(semantic_url(repository), json={"query": "charge_card"})

    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"


def test_semantic_search_of_another_organizations_repository_never_reaches_the_store(
    other_org_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A foreign tenant's request is stopped before a single vector is searched."""
    store = install_vector_store(monkeypatch, FakeVectorStore([]))

    response = other_org_client.post(semantic_url(repository), json={"query": "charge_card"})

    assert response.status_code == 404
    assert store.calls == []
