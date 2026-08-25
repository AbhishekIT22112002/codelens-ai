"""Blast radius: ``POST /impact-analysis`` and ``POST /repositories/{id}/impact-analysis``.

This is the endpoint the product is built around, and it is one computation exposed at two
URLs. Two things therefore have to hold, and each has a test named after it.

**One implementation.** Both routes must answer identically for the same input.
:func:`test_both_route_shapes_return_an_identical_result` compares the two responses
byte for byte, because the failure mode is not a crash — it is the two shapes drifting
until the dashboard and the pull-request comment quietly disagree about the same symbol.

**Predecessors, not successors.** A dependency edge runs from the dependent to the
dependency, so "what breaks if I change X" is a walk *backwards*. Invert it and the
response is still well-formed, still populated, still plausible — and answers the opposite
question. The seeded graph gives ``charge_card`` both callers and a callee for exactly
this reason: :func:`test_blast_radius_excludes_the_roots_own_dependency` fails loudly on a
reversed traversal that every count-based assertion would sail through.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1 import impact as impact_routes
from app.models import (
    File,
    ImpactAnalysis,
    Organization,
    Repository,
    RepositoryVersion,
    Symbol,
)
from app.models.enums import RelationshipType, RiskLevel, SymbolType
from app.repositories import symbol_node_id
from app.schemas.impact import ImpactAnalysisResult
from tests import factories

#: The factory's default ``parameters`` is a list of dicts; the column and
#: ``SymbolRead.parameters`` both carry the analyzer's ``list[str]``. Non-empty, because
#: an empty list is falsy and the factory substitutes its own default for it.
PARAMETERS: list[str] = ["value: int"]

SERVICE_PATH = "src/payments/service.py"
API_PATH = "src/payments/api.py"
TEST_PATH = "tests/test_payments.py"

COLLECTION_URL = "/api/v1/impact-analysis"


@dataclass(frozen=True)
class Seeded:
    """The graph every test here traverses. Every edge runs dependent -> dependency.

    ::

        do_checkout      --calls--> charge_card      (direct dependent)
        test_charge_card --tests--> charge_card      (direct dependent, a test)
        checkout_handler --calls--> do_checkout      (indirect dependent, an endpoint)
        charge_card      --calls--> settle_ledger    (a DEPENDENCY, never a dependent)
    """

    version: RepositoryVersion
    charge_card: Symbol
    settle_ledger: Symbol
    do_checkout: Symbol
    checkout_handler: Symbol
    test_charge_card: Symbol

    @property
    def root_node_id(self) -> str:
        """The analyzer node id of ``charge_card``."""
        return symbol_node_id(SERVICE_PATH, self.charge_card.qualified_name)

    @property
    def ids(self) -> dict[str, str]:
        """Node id per short name, so assertions read like the graph looks."""
        return {
            "charge_card": self.root_node_id,
            "settle_ledger": symbol_node_id(SERVICE_PATH, self.settle_ledger.qualified_name),
            "do_checkout": symbol_node_id(API_PATH, self.do_checkout.qualified_name),
            "checkout_handler": symbol_node_id(API_PATH, self.checkout_handler.qualified_name),
            "test_charge_card": symbol_node_id(TEST_PATH, self.test_charge_card.qualified_name),
        }


@pytest.fixture()
def seeded(db_session: Session, repository_version: RepositoryVersion) -> Seeded:
    """Populate ``repository_version`` with the two-hop graph described on :class:`Seeded`."""
    service_file = factories.make_file(db_session, version=repository_version, path=SERVICE_PATH)
    api_file = factories.make_file(db_session, version=repository_version, path=API_PATH)
    test_file = factories.make_file(
        db_session, version=repository_version, path=TEST_PATH, is_test=True
    )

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

    charge_card = symbol(service_file, "charge_card", "src.payments.service.charge_card")
    settle_ledger = symbol(service_file, "settle_ledger", "src.payments.service.settle_ledger")
    do_checkout = symbol(api_file, "do_checkout", "src.payments.api.do_checkout")
    checkout_handler = symbol(
        api_file, "checkout_handler", "POST /checkout", type=SymbolType.API_ENDPOINT
    )
    test_charge_card = symbol(
        test_file,
        "test_charge_card",
        "tests.test_payments.test_charge_card",
        is_test=True,
    )

    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=do_checkout,
        target_symbol=charge_card,
    )
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=checkout_handler,
        target_symbol=do_checkout,
    )
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=test_charge_card,
        target_symbol=charge_card,
        type=RelationshipType.TESTS,
    )
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=charge_card,
        target_symbol=settle_ledger,
    )
    db_session.flush()

    return Seeded(
        version=repository_version,
        charge_card=charge_card,
        settle_ledger=settle_ledger,
        do_checkout=do_checkout,
        checkout_handler=checkout_handler,
        test_charge_card=test_charge_card,
    )


@pytest.fixture()
def bare_repository(db_session: Session, org: Organization) -> Repository:
    """A repository of the caller's own organization that has never been indexed."""
    return factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/never-indexed",
        github_repo_id=557_557,
    )


def scoped_url(repository: Repository) -> str:
    """URL of the repository-scoped form of the endpoint."""
    return f"/api/v1/repositories/{repository.id}/impact-analysis"


def request_body(repository: Repository, **fields: Any) -> dict[str, Any]:
    """Build a valid impact request for ``repository``."""
    body: dict[str, Any] = {"repository_id": str(repository.id)}
    body.update(fields)
    return body


def error_of(response: Any) -> dict[str, Any]:
    """Return the ``error`` object of a failure envelope."""
    body = response.json()
    assert "error" in body, body
    return dict(body["error"])


def node_ids(nodes: Any) -> set[str]:
    """Return the ids of a list of graph nodes."""
    return {node.id for node in nodes}


# ================================================ one computation, two URL shapes ==


def test_both_route_shapes_return_an_identical_result(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The body-scoped and path-scoped routes are the same computation, not two.

    Compared as whole documents: a drift in one counter, one node, one flag is a drift in
    the answer, whichever of the two the caller happens to use.
    """
    body = request_body(repository, symbol_id=str(seeded.charge_card.id), max_depth=5)

    from_collection = authed_client.post(COLLECTION_URL, json=body)
    from_repository = authed_client.post(scoped_url(repository), json=body)

    assert from_collection.status_code == 200
    assert from_repository.status_code == 200
    assert from_collection.json() == from_repository.json()


def test_both_route_shapes_agree_when_the_root_is_a_qualified_name(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The shared implementation covers name-based roots too, not only ids."""
    body = request_body(repository, qualified_name="charge_card")

    from_collection = authed_client.post(COLLECTION_URL, json=body)
    from_repository = authed_client.post(scoped_url(repository), json=body)

    assert from_collection.status_code == 200
    assert from_collection.json() == from_repository.json()


# ============================================================ the blast radius ==


def test_blast_radius_contains_the_transitive_dependents(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Everything that (transitively) calls the root is in, at its true depth."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    ids = seeded.ids

    assert result.root.id == ids["charge_card"]
    assert result.root.is_changed is True
    assert node_ids(result.dependents) == {
        ids["do_checkout"],
        ids["test_charge_card"],
        ids["checkout_handler"],
    }

    by_id = {node.id: node for node in result.dependents}
    assert by_id[ids["do_checkout"]].depth == 1
    assert by_id[ids["test_charge_card"]].depth == 1
    assert by_id[ids["checkout_handler"]].depth == 2
    assert all(node.is_impacted for node in result.dependents)

    assert result.direct_dependents == 2
    assert result.indirect_dependents == 1
    assert result.max_depth == 2


def test_blast_radius_excludes_the_roots_own_dependency(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """``settle_ledger`` is what the root *calls*, so changing the root cannot break it.

    It is reported under `dependencies` — the "can I refactor this?" half of the question
    — and must never appear under `dependents`. This is the assertion that fails when the
    recursive walk is pointed the wrong way down the edges; every count in the test above
    would still look reasonable.
    """
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    ids = seeded.ids

    assert ids["settle_ledger"] not in node_ids(result.dependents)
    assert node_ids(result.dependencies) == {ids["settle_ledger"]}
    assert ids["do_checkout"] not in node_ids(result.dependencies)


def test_the_mirror_root_reverses_both_lists(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Asking about ``settle_ledger`` puts ``charge_card`` on the other side of the answer.

    The same two symbols, the same one edge, opposite roles — which is only true if the
    two traversals really are each other's mirror.
    """
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.settle_ledger.id))
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    ids = seeded.ids

    assert ids["charge_card"] in node_ids(result.dependents)
    assert ids["charge_card"] not in node_ids(result.dependencies)
    assert result.dependencies == []


def test_impact_counts_files_endpoints_and_tests(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The composite is ``direct + indirect + apis * 2 + tests``, with a risk band."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    result = ImpactAnalysisResult.model_validate(response.json())
    assert result.files_affected == 2
    assert result.apis_affected == 1
    assert result.tests_affected == 1
    # 2 direct + 1 indirect + 1 endpoint counted twice + 1 test.
    assert result.blast_radius == 6
    assert isinstance(result.risk_level, RiskLevel)


def test_impact_projects_the_affected_endpoints_and_tests(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """An affected route is rendered with its verb and path; a covering test by name."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    result = ImpactAnalysisResult.model_validate(response.json())
    assert len(result.endpoints) == 1
    endpoint = result.endpoints[0]
    assert endpoint.method == "POST"
    assert endpoint.path == "/checkout"
    assert endpoint.symbol_id == seeded.checkout_handler.id
    assert endpoint.file_path == API_PATH

    assert [test.name for test in result.tests] == ["test_charge_card"]
    assert result.tests[0].file_path == TEST_PATH


def test_impact_graph_is_renderable(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`graph` carries the root plus every dependent, flagged and depth-stamped."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    result = ImpactAnalysisResult.model_validate(response.json())
    graph = result.graph
    ids = seeded.ids

    assert node_ids(graph.nodes) == {
        ids["charge_card"],
        ids["do_checkout"],
        ids["test_charge_card"],
        ids["checkout_handler"],
    }
    changed = [node for node in graph.nodes if node.is_changed]
    assert [node.id for node in changed] == [ids["charge_card"]]
    assert changed[0].depth == 0

    # Edges still run dependent -> dependency inside the rendered sub-graph.
    assert (ids["do_checkout"], ids["charge_card"]) in {
        (edge.source, edge.target) for edge in graph.edges
    }
    returned = node_ids(graph.nodes)
    for edge in graph.edges:
        assert edge.source in returned
        assert edge.target in returned
    assert graph.cycles == []


# ==================================================================== bounds ==


def test_impact_max_depth_bounds_the_walk(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`max_depth=1` stops at the direct dependents; the endpoint two hops out is not reached."""
    response = authed_client.post(
        COLLECTION_URL,
        json=request_body(repository, symbol_id=str(seeded.charge_card.id), max_depth=1),
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    assert seeded.ids["checkout_handler"] not in node_ids(result.dependents)
    assert result.direct_dependents == 2
    assert result.indirect_dependents == 0
    assert result.max_depth == 1
    assert result.apis_affected == 0
    # 2 direct + 0 indirect + 0 endpoints + 1 test.
    assert result.blast_radius == 3


def test_impact_reports_truncation_when_the_node_budget_is_hit(
    authed_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A walk cut short by the node budget says so, so every count reads as a lower bound.

    The production budget is 2 000 symbols per direction, which no fixture is going to
    reach; it is lowered here so the flag is exercised rather than assumed.
    """
    monkeypatch.setattr(impact_routes, "IMPACT_NODE_LIMIT", 1)

    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    assert result.graph.truncated is True
    assert len(result.dependents) == 1


def test_impact_is_not_flagged_truncated_when_the_walk_completed(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The counterpart: a complete walk must not cry truncation."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    result = ImpactAnalysisResult.model_validate(response.json())
    assert result.graph.truncated is False


@pytest.mark.parametrize("max_depth", [0, -1, 11, 500])
def test_impact_rejects_an_out_of_range_max_depth(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    max_depth: int,
) -> None:
    """`max_depth` is fixed at 1..10; an unbounded walk is a denial of service on ourselves."""
    response = authed_client.post(
        COLLECTION_URL,
        json=request_body(repository, symbol_id=str(seeded.charge_card.id), max_depth=max_depth),
    )

    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "validation_error"
    assert any(detail["loc"][-1] == "max_depth" for detail in error["details"])


def test_impact_restricts_the_walk_to_the_requested_edge_types(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`relationship_types` narrows the traversal, dropping the covering test with its edge."""
    response = authed_client.post(
        COLLECTION_URL,
        json=request_body(
            repository,
            symbol_id=str(seeded.charge_card.id),
            relationship_types=[RelationshipType.CALLS.value],
        ),
    )

    assert response.status_code == 200
    result = ImpactAnalysisResult.model_validate(response.json())
    assert seeded.ids["test_charge_card"] not in node_ids(result.dependents)
    assert seeded.ids["do_checkout"] in node_ids(result.dependents)
    assert result.tests_affected == 0


# =============================================================== root lookup ==


def test_impact_accepts_a_full_node_id_as_the_root(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A ``path::Qualified.name`` node id is what disambiguates two files' ``Config.load``."""
    by_node_id = authed_client.post(
        COLLECTION_URL, json=request_body(repository, qualified_name=seeded.root_node_id)
    )
    by_symbol_id = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert by_node_id.status_code == 200
    assert by_node_id.json() == by_symbol_id.json()


def test_impact_unknown_symbol_id_is_404(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A symbol id that names nothing in this snapshot is absent, not a blast radius of zero.

    The service returns an empty root rather than raising so a worker can carry on; an
    interactive request asked about a specific symbol, and "we could not find it" is a 404.
    """
    missing = uuid.uuid4()

    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(missing))
    )

    assert response.status_code == 404
    error = error_of(response)
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "Symbol"
    assert error["details"]["symbol_id"] == str(missing)


def test_impact_unknown_qualified_name_is_404(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The same answer for a name that matches nothing."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, qualified_name="no_such_symbol")
    )

    assert response.status_code == 404
    assert error_of(response)["details"]["qualified_name"] == "no_such_symbol"


def test_impact_symbol_id_from_another_snapshot_is_404(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
    other_repository: Repository,
) -> None:
    """A real symbol id belonging to another tenant's snapshot resolves to nothing.

    The root lookup is scoped to the version, so this is indistinguishable from an id that
    never existed — no oracle for "does this UUID exist somewhere?".
    """
    foreign_version = factories.make_repository_version(
        db_session, repository=other_repository, branch=other_repository.default_branch
    )
    foreign_file = factories.make_file(
        db_session, version=foreign_version, path="src/hammer/forge.py"
    )
    foreign_symbol = factories.make_symbol(
        db_session,
        version=foreign_version,
        file=foreign_file,
        name="forge_hammer",
        qualified_name="src.hammer.forge.forge_hammer",
        parameters=PARAMETERS,
    )
    db_session.flush()

    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(foreign_symbol.id))
    )

    assert response.status_code == 404
    assert error_of(response)["details"]["resource"] == "Symbol"


# ============================================================ request validation ==


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({}, "repository_id"),
        ({"symbol_id": str(uuid.uuid4())}, "repository_id"),
        ({"repository_id": "not-a-uuid", "qualified_name": "x"}, "repository_id"),
        ({"repository_id": str(uuid.uuid4())}, None),
        ({"repository_id": str(uuid.uuid4()), "qualified_name": "   "}, None),
        ({"repository_id": str(uuid.uuid4()), "qualified_name": "a" * 513}, "qualified_name"),
    ],
    ids=["empty", "no-repo", "bad-uuid", "no-root", "blank-root", "long-name"],
)
def test_impact_rejects_a_malformed_body(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    body: dict[str, Any],
    field: str | None,
) -> None:
    """The schema is enforced before any traversal runs — including "name a root somehow"."""
    response = authed_client.post(COLLECTION_URL, json=body)

    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "validation_error"
    if field is not None:
        assert any(detail["loc"][-1] == field for detail in error["details"])


def test_impact_rejects_a_malformed_body_on_the_scoped_route_too(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Naming no root is a 422 on the path-scoped form as well."""
    response = authed_client.post(scoped_url(repository), json=request_body(repository))

    assert response.status_code == 422
    assert error_of(response)["code"] == "validation_error"


def test_scoped_route_rejects_a_body_naming_a_different_repository(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    bare_repository: Repository,
) -> None:
    """A body that contradicts the path is a client bug, refused rather than guessed at."""
    response = authed_client.post(
        scoped_url(repository),
        json=request_body(bare_repository, symbol_id=str(seeded.charge_card.id)),
    )

    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "repository_id_mismatch"
    assert error["details"]["path_repository_id"] == str(repository.id)
    assert error["details"]["body_repository_id"] == str(bare_repository.id)


@pytest.mark.parametrize("shape", ["collection", "scoped"])
def test_impact_of_an_unindexed_repository_is_404(
    authed_client: TestClient,
    bare_repository: Repository,
    shape: str,
) -> None:
    """Both shapes agree that a never-analysed repository has no blast radius to report."""
    url = COLLECTION_URL if shape == "collection" else scoped_url(bare_repository)

    response = authed_client.post(
        url, json=request_body(bare_repository, qualified_name="charge_card")
    )

    assert response.status_code == 404
    assert error_of(response)["code"] == "repository_not_indexed"


# ================================================================ persistence ==


def test_impact_persists_the_analysis(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The walk is recorded so the page can be reopened without recomputing it."""
    response = authed_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert response.status_code == 200
    stored = (
        db_session.execute(
            select(ImpactAnalysis).where(ImpactAnalysis.repository_id == repository.id)
        )
        .scalars()
        .all()
    )
    assert len(stored) == 1
    record = stored[0]
    assert record.repository_version_id == seeded.version.id
    assert record.root_symbol_id == seeded.charge_card.id
    assert record.root_qualified_name == seeded.charge_card.qualified_name
    assert record.blast_radius == 6
    assert record.graph["nodes"]


# =================================================================== tenancy ==


def test_collection_route_is_scoped_to_the_callers_organization(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`repository_id` in the body is resolved against the caller's tenant, and 404s if foreign.

    The body is the only thing naming the repository here, which makes this the easiest
    place in the API to leak another organization's graph.
    """
    response = other_org_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    assert response.status_code == 404
    error = error_of(response)
    assert error["code"] == "not_found"


def test_scoped_route_is_scoped_to_the_callers_organization(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The path-scoped form is guarded by the same dependency, with the same 404."""
    response = other_org_client.post(
        scoped_url(repository),
        json=request_body(repository, symbol_id=str(seeded.charge_card.id)),
    )

    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"


def test_a_foreign_symbol_id_cannot_be_traversed_from_the_attackers_own_repository(
    other_org_client: TestClient,
    db_session: Session,
    other_repository: Repository,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Holding a real symbol id from another tenant buys nothing.

    The attacker names a repository they genuinely own, so the tenant check passes — and
    the root lookup, scoped to *their* snapshot, still finds nothing.
    """
    factories.make_repository_version(
        db_session, repository=other_repository, branch=other_repository.default_branch
    )
    db_session.flush()

    response = other_org_client.post(
        COLLECTION_URL,
        json=request_body(other_repository, symbol_id=str(seeded.charge_card.id)),
    )

    assert response.status_code == 404
    assert error_of(response)["details"]["resource"] == "Symbol"


def test_no_impact_row_is_written_for_a_foreign_tenants_request(
    other_org_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A refused request leaves no trace in ``impact_analyses``."""
    other_org_client.post(
        COLLECTION_URL, json=request_body(repository, symbol_id=str(seeded.charge_card.id))
    )

    stored = (
        db_session.execute(
            select(ImpactAnalysis).where(ImpactAnalysis.repository_id == repository.id)
        )
        .scalars()
        .all()
    )
    assert stored == []
