"""The code-intelligence reads: graph, symbols, file tree, file content, symbol detail.

Three properties here are worth more than every happy path in the file.

**Edge direction.** A dependency edge runs from the *dependent* to the *dependency*
(caller -> callee). Every product answer that matters — "what breaks if I change this?" —
is a walk over a node's **predecessors**. Reverse the traversal and the API still returns
a plausible-looking graph of exactly the wrong symbols, which is why
:func:`test_graph_edges_run_from_dependent_to_dependency` and its two direction tests
assert the orientation explicitly rather than merely counting nodes.

**Bounds.** `depth` and `limit` are hard-capped, and a response that hit a cap must say
so. A silently partial graph is worse than no graph: the user reads "nothing else depends
on this" off a picture that was simply cut short.

**`?path=` is attacker-controlled.** ``GET /repositories/{id}/files/content`` takes an
untrusted path and reads a file off the API container's filesystem. The traversal tests
below are run twice — once against the ordinary deployment where the API has no clone at
all, and once (:func:`test_traversal_is_refused_even_with_a_readable_clone`) against a
**real git checkout with a real secret file planted one directory above it**, because a
guard that is only ever exercised with nothing behind it proves nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.v1.graph import DEFAULT_GRAPH_NODES, MAX_GRAPH_DEPTH, MAX_GRAPH_NODES
from app.models import File, Organization, Repository, RepositoryVersion, Symbol
from app.models.enums import RelationshipType, SymbolType
from app.repositories import symbol_node_id
from app.schemas.common import Page
from app.schemas.file import FileContent, FileTreeNode
from app.schemas.graph import GraphResponse
from app.schemas.symbol import SymbolDetail, SymbolRead
from tests import factories

#: The factory's default ``parameters`` value is a list of dicts, but the column carries
#: the analyzer's ``list[str]`` and ``SymbolRead.parameters`` is typed ``list[str]``.
#: Every symbol built here therefore passes a production-shaped, *non-empty* list — an
#: empty list is falsy and the factory substitutes its own default for it.
PARAMETERS: list[str] = ["value: int"]

SERVICE_PATH = "src/payments/service.py"
API_PATH = "src/payments/api.py"
TEST_PATH = "tests/test_payments.py"


@dataclass(frozen=True)
class Seeded:
    """The little dependency graph every test in this module reads.

    Edges, all pointing dependent -> dependency::

        do_checkout      --calls--> charge_card
        checkout_handler --calls--> do_checkout        (an api_endpoint, two hops out)
        test_charge_card --tests--> charge_card
        charge_card      --calls--> settle_ledger      (the root's own dependency)
        do_checkout      --calls--> "requests.post"    (unresolved: no target symbol)

    ``settle_ledger`` is the one that catches a reversed traversal: it is reachable
    *forwards* from ``charge_card`` and must never appear in its blast radius.
    """

    version: RepositoryVersion
    service_file: File
    api_file: File
    test_file: File
    charge_card: Symbol
    do_checkout: Symbol
    checkout_handler: Symbol
    test_charge_card: Symbol
    settle_ledger: Symbol

    def node_id(self, symbol: Symbol, path: str) -> str:
        """Return the analyzer node id the API speaks for ``symbol``."""
        return symbol_node_id(path, symbol.qualified_name)

    @property
    def ids(self) -> dict[str, str]:
        """Node id per short name, so assertions read like the graph looks."""
        return {
            "charge_card": self.node_id(self.charge_card, SERVICE_PATH),
            "settle_ledger": self.node_id(self.settle_ledger, SERVICE_PATH),
            "do_checkout": self.node_id(self.do_checkout, API_PATH),
            "checkout_handler": self.node_id(self.checkout_handler, API_PATH),
            "test_charge_card": self.node_id(self.test_charge_card, TEST_PATH),
        }


@pytest.fixture()
def seeded(db_session: Session, repository_version: RepositoryVersion) -> Seeded:
    """Populate ``repository_version`` with files, symbols and resolved edges."""
    service_file = factories.make_file(db_session, version=repository_version, path=SERVICE_PATH)
    api_file = factories.make_file(db_session, version=repository_version, path=API_PATH)
    test_file = factories.make_file(
        db_session, version=repository_version, path=TEST_PATH, is_test=True
    )

    charge_card = factories.make_symbol(
        db_session,
        version=repository_version,
        file=service_file,
        name="charge_card",
        qualified_name="src.payments.service.charge_card",
        docstring="Charge a card in minor units.",
        parameters=PARAMETERS,
    )
    settle_ledger = factories.make_symbol(
        db_session,
        version=repository_version,
        file=service_file,
        name="settle_ledger",
        qualified_name="src.payments.service.settle_ledger",
        parameters=PARAMETERS,
    )
    do_checkout = factories.make_symbol(
        db_session,
        version=repository_version,
        file=api_file,
        name="do_checkout",
        qualified_name="src.payments.api.do_checkout",
        parameters=PARAMETERS,
    )
    checkout_handler = factories.make_symbol(
        db_session,
        version=repository_version,
        file=api_file,
        name="checkout_handler",
        qualified_name="POST /checkout",
        type=SymbolType.API_ENDPOINT,
        parameters=PARAMETERS,
    )
    test_charge_card = factories.make_symbol(
        db_session,
        version=repository_version,
        file=test_file,
        name="test_charge_card",
        qualified_name="tests.test_payments.test_charge_card",
        is_test=True,
        parameters=PARAMETERS,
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
    # An unresolved edge (a third-party call). It has no node to point at and must never
    # be rendered as a dangling edge.
    factories.make_relationship(
        db_session,
        version=repository_version,
        source_symbol=do_checkout,
        target_symbol=None,
        target_name="post",
        target_module="requests",
    )
    db_session.flush()

    return Seeded(
        version=repository_version,
        service_file=service_file,
        api_file=api_file,
        test_file=test_file,
        charge_card=charge_card,
        do_checkout=do_checkout,
        checkout_handler=checkout_handler,
        test_charge_card=test_charge_card,
        settle_ledger=settle_ledger,
    )


@pytest.fixture()
def bare_repository(db_session: Session, org: Organization) -> Repository:
    """A repository of the caller's own organization that has never been indexed."""
    return factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/never-indexed",
        github_repo_id=555_555,
    )


def base_url(repository: Repository) -> str:
    """Return the repository-scoped URL prefix every route here hangs off."""
    return f"/api/v1/repositories/{repository.id}"


def node_ids(payload: dict[str, Any]) -> set[str]:
    """Return the ids of the nodes in a graph response."""
    return {node["id"] for node in payload["nodes"]}


def error_of(response: Any) -> dict[str, Any]:
    """Return the ``error`` object of a failure envelope."""
    body = response.json()
    assert "error" in body, body
    return dict(body["error"])


# ================================================================== graph shape ==


def test_graph_returns_nodes_edges_and_stats(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The whole-graph slice validates as ``GraphResponse`` and reports its real size."""
    response = authed_client.get(f"{base_url(repository)}/graph")

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    assert node_ids(response.json()) == set(seeded.ids.values())

    charge = next(node for node in graph.nodes if node.id == seeded.ids["charge_card"])
    assert charge.label == "charge_card"
    assert charge.qualified_name == "src.payments.service.charge_card"
    assert charge.file_path == SERVICE_PATH
    assert charge.language == "python"

    assert graph.stats["total_nodes"] == 5
    assert graph.stats["total_edges"] == 5
    assert graph.stats["node_count"] == 5
    assert graph.stats["node_limit"] == DEFAULT_GRAPH_NODES
    assert graph.stats["indexed"] == 1
    # Every seeded symbol carries an edge, so this slice is the whole graph.
    assert graph.truncated is False


def test_graph_edges_run_from_dependent_to_dependency(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`source` is the caller and `target` is the callee — the whole product's axis.

    ``do_checkout`` calls ``charge_card``. The edge must therefore leave ``do_checkout``
    and arrive at ``charge_card``. Flipping this inverts the impact feature while every
    node count in every other test stays identical, so it is asserted on its own.
    """
    response = authed_client.get(f"{base_url(repository)}/graph")

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    calls = {
        (edge.source, edge.target)
        for edge in graph.edges
        if edge.type == RelationshipType.CALLS.value
    }
    ids = seeded.ids

    assert (ids["do_checkout"], ids["charge_card"]) in calls
    assert (ids["charge_card"], ids["do_checkout"]) not in calls
    assert (ids["checkout_handler"], ids["do_checkout"]) in calls
    assert (ids["charge_card"], ids["settle_ledger"]) in calls

    tests_edge = next(edge for edge in graph.edges if edge.type == RelationshipType.TESTS.value)
    assert tests_edge.source == ids["test_charge_card"]
    assert tests_edge.target == ids["charge_card"]


def test_graph_never_returns_a_dangling_edge(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Both endpoints of every edge are nodes in the same response.

    The snapshot holds an unresolved ``requests.post`` edge with no target symbol; a
    renderer handed that would draw an arrow into nothing.
    """
    response = authed_client.get(f"{base_url(repository)}/graph")

    graph = GraphResponse.model_validate(response.json())
    returned = node_ids(response.json())
    assert graph.edges
    for edge in graph.edges:
        assert edge.source in returned
        assert edge.target in returned
    # Four resolved edges of the five seeded; the unresolved one is dropped.
    assert len(graph.edges) == 4


def test_graph_direction_in_walks_predecessors(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`direction=in` answers "what breaks?": the root's callers, never its callees."""
    response = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "in", "depth": 2},
    )

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    ids = seeded.ids
    assert node_ids(response.json()) == {
        ids["charge_card"],
        ids["do_checkout"],
        ids["test_charge_card"],
        ids["checkout_handler"],
    }
    assert ids["settle_ledger"] not in node_ids(response.json())

    by_id = {node.id: node for node in graph.nodes}
    assert by_id[ids["charge_card"]].is_changed is True
    assert by_id[ids["charge_card"]].is_impacted is False
    assert by_id[ids["do_checkout"]].is_impacted is True
    assert by_id[ids["do_checkout"]].depth == 1
    assert by_id[ids["checkout_handler"]].depth == 2


def test_graph_direction_out_walks_successors(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`direction=out` answers "what does this rely on?" — the mirror image."""
    response = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "out", "depth": 2},
    )

    assert response.status_code == 200
    ids = seeded.ids
    assert node_ids(response.json()) == {ids["charge_card"], ids["settle_ledger"]}

    graph = GraphResponse.model_validate(response.json())
    # A dependency is not "impacted" by a change to the root.
    assert all(node.is_impacted is False for node in graph.nodes)


def test_dependencies_endpoint_is_the_forward_direction(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`/dependencies` is `/graph?direction=out` with the direction taken away."""
    forward = authed_client.get(
        f"{base_url(repository)}/dependencies", params={"root": "charge_card", "depth": 2}
    )
    equivalent = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "out", "depth": 2},
    )

    assert forward.status_code == 200
    assert node_ids(forward.json()) == node_ids(equivalent.json())
    assert node_ids(forward.json()) == {
        seeded.ids["charge_card"],
        seeded.ids["settle_ledger"],
    }


def test_graph_depth_bounds_the_walk(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`depth=1` stops at the direct callers; `depth=2` reaches the endpoint behind them."""
    shallow = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "in", "depth": 1},
    )
    deeper = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "in", "depth": 2},
    )

    assert shallow.status_code == 200
    assert seeded.ids["checkout_handler"] not in node_ids(shallow.json())
    assert seeded.ids["do_checkout"] in node_ids(shallow.json())
    assert shallow.json()["stats"]["depth_limit"] == 1
    assert shallow.json()["stats"]["max_depth"] == 1

    assert seeded.ids["checkout_handler"] in node_ids(deeper.json())
    assert deeper.json()["stats"]["max_depth"] == 2


def test_graph_restricts_edges_to_the_requested_types(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`types=calls` drops the `tests` edge, and with it the test that only rides on it."""
    response = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "in", "depth": 2, "types": ["calls"]},
    )

    assert response.status_code == 200
    reached = node_ids(response.json())
    assert seeded.ids["do_checkout"] in reached
    assert seeded.ids["test_charge_card"] not in reached
    graph = GraphResponse.model_validate(response.json())
    assert {edge.type for edge in graph.edges} == {RelationshipType.CALLS.value}


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("depth", 0),
        ("depth", MAX_GRAPH_DEPTH + 1),
        ("depth", 999),
        ("limit", 0),
        ("limit", MAX_GRAPH_NODES + 1),
        ("limit", 1_000_000),
        ("direction", "sideways"),
    ],
)
def test_graph_rejects_out_of_range_bounds(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    parameter: str,
    value: object,
) -> None:
    """An over-cap `depth` or `limit` is refused, not clamped and quietly honoured.

    ``?limit=1000000`` on a large repository is one request that becomes a table scan and
    a payload nobody can render, so the ceiling is enforced at the edge.
    """
    response = authed_client.get(f"{base_url(repository)}/graph", params={parameter: value})

    assert response.status_code == 422
    error = error_of(response)
    assert error["code"] == "validation_error"
    assert any(detail["loc"] == ["query", parameter] for detail in error["details"])


def test_graph_flags_a_truncated_result_and_reports_the_real_size(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """When `limit` cuts the walk short the response says so, and says how big it really is.

    Without `truncated`, "no other symbol depends on this" and "we stopped looking" are
    the same response.
    """
    response = authed_client.get(
        f"{base_url(repository)}/graph",
        params={"root": "charge_card", "direction": "in", "depth": 2, "limit": 1},
    )

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    assert graph.truncated is True
    assert graph.stats["node_limit"] == 1
    assert graph.stats["total_nodes"] == 5
    assert graph.stats["total_edges"] == 5
    assert graph.stats["node_count"] < graph.stats["total_nodes"]


def test_graph_include_files_adds_file_nodes_and_containment_edges(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`include_files` adds `file::path` nodes, counted apart from the symbol budget."""
    response = authed_client.get(f"{base_url(repository)}/graph", params={"include_files": "true"})

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    returned = node_ids(response.json())
    assert f"file::{SERVICE_PATH}" in returned
    assert f"file::{API_PATH}" in returned

    file_node = next(node for node in graph.nodes if node.id == f"file::{SERVICE_PATH}")
    assert file_node.type == "file"
    assert file_node.label == "service.py"
    assert file_node.file_path == SERVICE_PATH

    defines = [edge for edge in graph.edges if edge.type == RelationshipType.DEFINES.value]
    assert defines
    # Containment points module -> declaration, the opposite way round from dependency.
    assert all(edge.source.startswith("file::") for edge in defines)
    assert graph.stats["file_node_count"] == 3
    assert graph.stats["symbol_node_count"] == 5


def test_graph_root_that_matches_nothing_is_404(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """An unknown `root` is a 404 naming the root, not an empty graph."""
    response = authed_client.get(
        f"{base_url(repository)}/graph", params={"root": "no_such_symbol_anywhere"}
    )

    assert response.status_code == 404
    error = error_of(response)
    assert error["code"] == "graph_root_not_found"
    assert error["details"]["root"] == "no_such_symbol_anywhere"


def test_graph_of_an_unindexed_repository_is_empty_rather_than_an_error(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """ "Never analysed" is an honest empty answer, and `stats.indexed` says which it is."""
    response = authed_client.get(f"{base_url(bare_repository)}/graph")

    assert response.status_code == 200
    graph = GraphResponse.model_validate(response.json())
    assert graph.nodes == []
    assert graph.edges == []
    assert graph.stats["indexed"] == 0
    assert graph.stats["total_nodes"] == 0


def test_graph_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A foreign tenant guessing the UUID gets the same 404 as for an id that never existed."""
    response = other_org_client.get(f"{base_url(repository)}/graph")

    assert response.status_code == 404
    assert error_of(response)["code"] == "not_found"


def test_dependencies_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The forward-direction route is scoped exactly like the main one."""
    response = other_org_client.get(f"{base_url(repository)}/dependencies")

    assert response.status_code == 404


# ===================================================================== symbols ==


def test_list_symbols_paginates(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The page envelope reports the unfiltered total and successive pages differ."""
    first = authed_client.get(f"{base_url(repository)}/symbols", params={"page_size": 2})
    second = authed_client.get(
        f"{base_url(repository)}/symbols", params={"page_size": 2, "page": 2}
    )

    assert first.status_code == 200
    page = Page[SymbolRead].model_validate(first.json())
    assert page.total == 5
    assert page.page == 1
    assert page.page_size == 2
    assert page.pages == 3
    assert len(page.items) == 2
    assert all(item.file_path for item in page.items)

    second_page = Page[SymbolRead].model_validate(second.json())
    assert second_page.page == 2
    assert {item.id for item in page.items}.isdisjoint({item.id for item in second_page.items})


def test_list_symbols_returns_parameters_as_source_strings(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`Symbol.parameters` holds parameter *source texts*, and they survive the wire.

    `codelens_analyzer` writes `["value: int"]` and `SymbolRead.parameters` is
    `list[str]`. A writer that stores `[{"name": ..., "type": ...}]` instead turns the
    whole page into a 500 at serialisation time — which is exactly what the demo seed and
    this module's own factory used to do. Every other test here passes `parameters=`
    explicitly, so this one deliberately takes the factory's *default* and reads it back.
    """
    factories.make_symbol(
        db_session,
        version=seeded.version,
        file=seeded.service_file,
        name="refund_card",
        qualified_name="src.payments.service.refund_card",
    )
    db_session.flush()

    response = authed_client.get(f"{base_url(repository)}/symbols", params={"q": "refund_card"})

    assert response.status_code == 200
    page = Page[SymbolRead].model_validate(response.json())
    assert [item.name for item in page.items] == ["refund_card"]
    assert page.items[0].parameters == ["value: int"]


def test_list_symbols_rejects_an_over_cap_page_size(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`page_size` is capped at 100 server-side and refused above it."""
    response = authed_client.get(f"{base_url(repository)}/symbols", params={"page_size": 101})

    assert response.status_code == 422
    assert error_of(response)["code"] == "validation_error"


def test_list_symbols_filters_by_q(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`q` is a ranked, case-insensitive name filter with the exact match first."""
    response = authed_client.get(f"{base_url(repository)}/symbols", params={"q": "CHARGE_CARD"})

    assert response.status_code == 200
    page = Page[SymbolRead].model_validate(response.json())
    names = [item.name for item in page.items]
    assert names[0] == "charge_card"
    assert "test_charge_card" in names
    assert "settle_ledger" not in names


def test_list_symbols_filters_by_type(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`type` restricts the page to one symbol kind."""
    response = authed_client.get(
        f"{base_url(repository)}/symbols", params={"type": SymbolType.API_ENDPOINT.value}
    )

    assert response.status_code == 200
    page = Page[SymbolRead].model_validate(response.json())
    assert [item.name for item in page.items] == ["checkout_handler"]
    assert page.total == 1


def test_list_symbols_filters_by_file(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`file` restricts the page to one exact repository-relative path."""
    response = authed_client.get(f"{base_url(repository)}/symbols", params={"file": API_PATH})

    assert response.status_code == 200
    page = Page[SymbolRead].model_validate(response.json())
    assert page.total == 2
    assert {item.name for item in page.items} == {"do_checkout", "checkout_handler"}
    assert all(item.file_path == API_PATH for item in page.items)


def test_list_symbols_of_an_unindexed_repository_is_an_empty_page(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """An empty page, not a 404: the repository exists, it has simply never been analysed."""
    response = authed_client.get(f"{base_url(bare_repository)}/symbols")

    assert response.status_code == 200
    page = Page[SymbolRead].model_validate(response.json())
    assert page.items == []
    assert page.total == 0
    assert page.pages == 0


def test_list_symbols_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Symbols are reachable only through a repository the caller's tenant owns."""
    response = other_org_client.get(f"{base_url(repository)}/symbols")

    assert response.status_code == 404


# =================================================================== file tree ==


def test_file_tree_nests_directories_and_sorts_them(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Flat paths fold into a tree: directories first, then names, with leaf metadata."""
    response = authed_client.get(f"{base_url(repository)}/files")

    assert response.status_code == 200
    roots = [FileTreeNode.model_validate(node) for node in response.json()]
    assert [node.name for node in roots] == ["src", "tests"]
    assert all(node.type == "dir" for node in roots)

    payments = roots[0].children[0]
    assert payments.name == "payments"
    assert payments.type == "dir"
    assert [child.name for child in payments.children] == ["api.py", "service.py"]

    service = payments.children[1]
    assert service.path == SERVICE_PATH
    assert service.type == "file"
    assert service.language is not None and service.language.value == "python"
    assert service.size_bytes == 2048
    assert service.loc == 80
    assert service.children == []


def test_file_tree_of_an_unindexed_repository_is_empty(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """No index, no tree — and still a 200 with a list the explorer can render."""
    response = authed_client.get(f"{base_url(bare_repository)}/files")

    assert response.status_code == 200
    assert response.json() == []


def test_file_tree_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The file tree is a tenant-scoped read like every other."""
    response = other_org_client.get(f"{base_url(repository)}/files")

    assert response.status_code == 404


# =============================================================== symbol detail ==


def test_symbol_detail_reports_its_neighbourhood(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`callers` are the predecessors and `callees` the successors — again, not the reverse."""
    response = authed_client.get(f"{base_url(repository)}/symbols/{seeded.charge_card.id}")

    assert response.status_code == 200
    detail = SymbolDetail.model_validate(response.json())
    assert detail.id == seeded.charge_card.id
    assert detail.qualified_name == "src.payments.service.charge_card"
    assert detail.file_path == SERVICE_PATH

    assert {caller.name for caller in detail.callers} == {"do_checkout", "test_charge_card"}
    assert {callee.name for callee in detail.callees} == {"settle_ledger"}
    assert {test.name for test in detail.tests} == {"test_charge_card"}
    # checkout_handler calls do_checkout, not charge_card, so it is two hops away and not
    # part of this symbol's one-hop neighbourhood.
    assert "checkout_handler" not in {caller.name for caller in detail.callers}


def test_symbol_detail_surfaces_the_endpoints_among_its_callers(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """An `api_endpoint` caller is projected onto `EndpointRead` with its verb and route."""
    response = authed_client.get(f"{base_url(repository)}/symbols/{seeded.do_checkout.id}")

    assert response.status_code == 200
    detail = SymbolDetail.model_validate(response.json())
    assert len(detail.endpoints) == 1
    endpoint = detail.endpoints[0]
    assert endpoint.method == "POST"
    assert endpoint.path == "/checkout"
    assert endpoint.symbol_id == seeded.checkout_handler.id


def test_symbol_detail_has_no_source_without_a_local_clone(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """Source lives in the clone, not PostgreSQL; with no clone every other field still fills."""
    response = authed_client.get(f"{base_url(repository)}/symbols/{seeded.charge_card.id}")

    detail = SymbolDetail.model_validate(response.json())
    assert detail.source is None
    assert detail.docstring == "Charge a card in minor units."


def test_symbol_detail_404_for_a_symbol_of_another_repository(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    seeded: Seeded,
    other_repository: Repository,
) -> None:
    """A real symbol id, requested under a repository that does not declare it, is absent.

    There is no ``get_symbol_for_user`` dependency, so the id from the URL is scoped
    through the already tenant-proven repository. This is the check that stops
    ``/repositories/<mine>/symbols/<yours>`` from being a cross-tenant read.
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

    response = authed_client.get(f"{base_url(repository)}/symbols/{foreign_symbol.id}")

    assert response.status_code == 404
    error = error_of(response)
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "Symbol"
    assert error["details"]["id"] == str(foreign_symbol.id)


def test_symbol_detail_404_for_an_unknown_symbol(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """An id that names nothing answers exactly like an id that names another tenant's row."""
    response = authed_client.get(
        f"{base_url(repository)}/symbols/00000000-0000-4000-8000-000000000000"
    )

    assert response.status_code == 404
    assert error_of(response)["details"]["resource"] == "Symbol"


def test_symbol_detail_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The foreign tenant cannot read a symbol even with both real ids in hand."""
    response = other_org_client.get(f"{base_url(repository)}/symbols/{seeded.charge_card.id}")

    assert response.status_code == 404


# ================================================================ file content ==


def test_file_content_returns_an_indexed_file_and_its_symbols(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """The metadata and declarations come from PostgreSQL even when no clone is reachable."""
    response = authed_client.get(
        f"{base_url(repository)}/files/content", params={"path": SERVICE_PATH}
    )

    assert response.status_code == 200
    content = FileContent.model_validate(response.json())
    assert content.path == SERVICE_PATH
    assert content.language.value == "python"
    assert content.loc == 80
    assert content.sha == seeded.service_file.content_hash
    assert {symbol.name for symbol in content.symbols} == {"charge_card", "settle_ledger"}
    # No clone on this host: honest degradation, not a 500 and not a lie about the body.
    assert content.content == ""
    assert content.truncated is True


def assert_refused(response: Any, reason: str | None) -> None:
    """Assert one ``?path=`` was refused without returning a byte of file content.

    404 rather than 403 on purpose: a rejected path and an absent path must look
    identical, or the endpoint becomes an oracle for what exists on the container's disk.
    ``reason`` is the ``details.reason`` the guard records, or ``None`` when the path is
    well-formed but simply names no indexed file.
    """
    assert response.status_code in (404, 422)
    body = response.json()
    assert "content" not in body
    assert "error" in body
    if response.status_code == 404:
        error = body["error"]
        assert error["code"] == "not_found"
        assert error["message"] == "File not found"
        assert error["details"]["resource"] == "File"
        if reason is not None:
            assert error["details"]["reason"] == reason


#: Paths sent as ordinary query values (the client percent-encodes them for us). Every
#: one must be refused.
TRAVERSAL_PATHS: list[tuple[str, str | None]] = [
    ("../../etc/passwd", "path_traversal"),
    ("src/payments/../../../etc/passwd", "path_traversal"),
    ("src/./payments/service.py", "path_traversal"),
    ("src//payments/service.py", "path_traversal"),
    ("..\\..\\Windows\\win.ini", "path_traversal"),
    ("/etc/passwd", "absolute_path"),
    ("/proc/self/environ", "absolute_path"),
    ("~/.ssh/id_rsa", "absolute_path"),
    # Backslashes normalise to slashes first, so a UNC path reads as an absolute one.
    ("\\\\attacker\\share\\payload", "absolute_path"),
    ("C:/Windows/System32/drivers/etc/hosts", "drive_letter"),
    ("src/payments/service.py\x00.txt", "control_characters"),
    ("src/payments/serv\nice.py", "control_characters"),
    ("a" * 1100, None),
    # Well-formed and plausible, but not a file this snapshot recorded.
    ("src/payments/secrets.py", None),
    # A symlink planted inside the checkout would still have to be an indexed file.
    ("src/payments/link_to_etc/passwd", None),
    (".env", None),
    (".git/config", None),
]

#: Paths written straight into the query string in their already-encoded wire form, so
#: the guard sees exactly what an attacker would send. Sending these through the client's
#: encoder would escape the ``%`` and defeat the point of the test.
ENCODED_TRAVERSAL_PATHS: list[tuple[str, str | None]] = [
    ("..%2f..%2fetc%2fpasswd", "path_traversal"),
    ("%2e%2e%2f%2e%2e%2fetc%2fshadow", "path_traversal"),
    ("%2e%2e%5c%2e%2e%5cWindows%5cwin.ini", "path_traversal"),
    ("%2fetc%2fpasswd", "absolute_path"),
    ("src%2fpayments%2fservice.py%00.txt", "control_characters"),
]


@pytest.mark.parametrize(("path", "reason"), TRAVERSAL_PATHS, ids=lambda value: str(value)[:40])
def test_file_content_refuses_a_path_outside_the_indexed_snapshot(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    path: str,
    reason: str | None,
) -> None:
    """A traversing, absolute, NUL-bearing or unknown path is a 404 that returns no bytes."""
    response = authed_client.get(f"{base_url(repository)}/files/content", params={"path": path})

    assert_refused(response, reason)


@pytest.mark.parametrize(
    ("encoded", "reason"), ENCODED_TRAVERSAL_PATHS, ids=lambda value: str(value)[:40]
)
def test_file_content_refuses_a_percent_encoded_traversal(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
    encoded: str,
    reason: str | None,
) -> None:
    """Percent-encoding does not smuggle a `..` past the guard.

    ASGI decodes the query string before the handler sees it, so ``..%2f..%2f`` arrives as
    ``../../``. The guard runs on the decoded value — which is the only place it can run
    and still be correct.
    """
    response = authed_client.get(f"{base_url(repository)}/files/content?path={encoded}")

    assert_refused(response, reason)


def test_file_content_rejects_an_empty_path(
    authed_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """`path` is required and may not be empty."""
    assert authed_client.get(f"{base_url(repository)}/files/content").status_code == 422
    assert (
        authed_client.get(f"{base_url(repository)}/files/content", params={"path": ""}).status_code
        == 422
    )


def test_file_content_of_an_unindexed_repository_is_404(
    authed_client: TestClient,
    bare_repository: Repository,
) -> None:
    """A single-item read of a never-analysed repository is a 404 that says why."""
    response = authed_client.get(
        f"{base_url(bare_repository)}/files/content", params={"path": SERVICE_PATH}
    )

    assert response.status_code == 404
    assert error_of(response)["code"] == "repository_not_indexed"


def test_file_content_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    seeded: Seeded,
) -> None:
    """A foreign tenant cannot read a file even by naming a path that really is indexed."""
    response = other_org_client.get(
        f"{base_url(repository)}/files/content", params={"path": SERVICE_PATH}
    )

    assert response.status_code == 404


# ============================== file content, against a real checkout on disk ==

SOURCE_TEXT = "def charge_card(amount: int) -> int:\n    return amount\n"
SECRET_TEXT = "root:x:0:0:the-file-that-must-not-be-served\n"


@dataclass(frozen=True)
class Clone:
    """A real git checkout laid out the way the indexer leaves one behind."""

    worktree: Path
    commit_sha: str
    secret: Path


@pytest.fixture()
def local_clone(
    tmp_path: Path,
    repository: Repository,
    settings_override: Any,
) -> Clone:
    """Build ``<clone_dir>/<repository id>/repo`` as a real git repository.

    A secret file is planted in ``<clone_dir>`` — *one level above* the checkout — so the
    traversal tests have something real to fail to reach. Without it they only prove that
    reading nothing returns nothing.
    """
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not on PATH, so a real checkout cannot be built.")

    clone_dir = tmp_path / "clones"
    worktree = clone_dir / str(repository.id) / "repo"
    (worktree / "src" / "payments").mkdir(parents=True)
    (worktree / "src" / "payments" / "service.py").write_text(SOURCE_TEXT, encoding="utf-8")
    (clone_dir / "outside-secret.txt").write_text(SECRET_TEXT, encoding="utf-8")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [git, *args],
            cwd=worktree,
            check=True,
            capture_output=True,
            text=True,
        )

    run("init", "--quiet", "--initial-branch", "main")
    run("config", "user.email", "suite@codelens.test")
    run("config", "user.name", "CodeLens Suite")
    run("config", "commit.gpgsign", "false")
    run("add", ".")
    run("commit", "--quiet", "--no-verify", "-m", "seed")
    commit_sha = run("rev-parse", "HEAD").stdout.strip()

    settings_override(clone_dir=str(clone_dir))
    return Clone(
        worktree=worktree,
        commit_sha=commit_sha,
        secret=clone_dir / "outside-secret.txt",
    )


@pytest.fixture()
def cloned_version(
    db_session: Session,
    repository: Repository,
    local_clone: Clone,
) -> RepositoryVersion:
    """An indexed snapshot pinned to the clone's real commit, with one file recorded."""
    version = factories.make_repository_version(
        db_session,
        repository=repository,
        commit_sha=local_clone.commit_sha,
        branch=repository.default_branch,
        file_count=1,
        symbol_count=1,
    )
    source_file = factories.make_file(
        db_session,
        version=version,
        path=SERVICE_PATH,
        size_bytes=len(SOURCE_TEXT.encode("utf-8")),
        loc=2,
    )
    factories.make_symbol(
        db_session,
        version=version,
        file=source_file,
        name="charge_card",
        qualified_name="src.payments.service.charge_card",
        start_line=1,
        end_line=2,
        parameters=["amount: int"],
    )
    db_session.flush()
    return version


def test_file_content_reads_the_indexed_revision_out_of_the_clone(
    authed_client: TestClient,
    repository: Repository,
    cloned_version: RepositoryVersion,
) -> None:
    """The happy path: a real file, read at the indexed commit, returned untruncated."""
    response = authed_client.get(
        f"{base_url(repository)}/files/content", params={"path": SERVICE_PATH}
    )

    assert response.status_code == 200
    content = FileContent.model_validate(response.json())
    assert content.content == SOURCE_TEXT
    assert content.truncated is False
    assert content.path == SERVICE_PATH
    assert [symbol.name for symbol in content.symbols] == ["charge_card"]


def test_symbol_detail_slices_source_out_of_the_clone(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    cloned_version: RepositoryVersion,
) -> None:
    """With a clone present, `source` is the declaration's own lines."""
    symbol = db_session.query(Symbol).filter_by(repository_version_id=cloned_version.id).one()

    response = authed_client.get(f"{base_url(repository)}/symbols/{symbol.id}")

    assert response.status_code == 200
    detail = SymbolDetail.model_validate(response.json())
    assert detail.source == SOURCE_TEXT.rstrip("\n")


@pytest.mark.parametrize(
    "path",
    [
        "../outside-secret.txt",
        "../../outside-secret.txt",
        "..%2foutside-secret.txt",
        "src/../../outside-secret.txt",
        "..\\outside-secret.txt",
    ],
    ids=lambda value: str(value)[:40],
)
def test_traversal_is_refused_even_with_a_readable_clone(
    authed_client: TestClient,
    repository: Repository,
    cloned_version: RepositoryVersion,
    local_clone: Clone,
    path: str,
) -> None:
    """The guard holds when there really is a filesystem, and a real secret, behind it.

    ``outside-secret.txt`` sits one directory above the checkout and is readable by this
    process — :func:`test_file_content_reads_the_indexed_revision_out_of_the_clone` proves
    the endpoint can read from that tree. Every escape attempt must still 404 without a
    byte of it appearing in the response.
    """
    assert local_clone.secret.read_text(encoding="utf-8") == SECRET_TEXT

    response = authed_client.get(f"{base_url(repository)}/files/content", params={"path": path})

    assert response.status_code == 404
    assert "the-file-that-must-not-be-served" not in response.text
    error = error_of(response)
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "File"
