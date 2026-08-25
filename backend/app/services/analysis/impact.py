"""Blast radius: what else breaks if this changes.

This is the question the whole product exists to answer, and it is answered in two halves.

**The reach** comes from PostgreSQL. ``RelationshipRepo.dependents`` is a ``WITH RECURSIVE``
walk *backwards* along the dependency edges -- an edge points from the dependent to its
dependency, so callers are found by following edges in reverse. Doing it in SQL rather than
in Python is what makes a 200 000-edge repository answerable in one round trip, with the
snapshot id on every hop so a traversal can never wander into another tenant's data
(ADR-0003, ADR-0014).

**The meaning** comes from a small in-memory graph built on top of the result. The recursive
CTE returns ids and depths; it cannot tell you that three of the reached symbols are HTTP
endpoints, that two are tests, or that the change sits inside an import cycle. So the
reached neighbourhood -- and only that neighbourhood, typically a few hundred nodes -- is
rebuilt with :func:`codelens_analyzer.graph.build_graph_from_records`, annotated for the
renderer, and scanned for cycles.

The composite the risk engine consumes is::

    blast_radius = direct + indirect + apis * 2 + tests

Endpoints are counted twice because breaking one is externally visible: it is somebody
else's outage, not merely somebody else's failing build. Tests count once -- they *are* the
work a change creates, but a failing test is a warning, not an incident.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.models.enums import RelationshipType, RiskLevel, SymbolType
from app.repositories.impact import ImpactRepo
from app.repositories.metrics import MetricsRepo
from app.repositories.relationship import (
    DEFAULT_NODE_LIMIT,
    MAX_TRAVERSAL_DEPTH,
    RelationshipRepo,
)
from app.repositories.symbol import SymbolRepo, symbol_node_id
from app.schemas.graph import GraphEdgeRead, GraphNodeRead, GraphResponse
from app.schemas.impact import ImpactAnalysisResult
from app.schemas.symbol import EndpointRead, SymbolRead
from app.services.risk.weights import level_for_score
from codelens_analyzer.graph.builder import build_graph_from_records
from codelens_analyzer.graph.cycle_detection import find_cycles

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from sqlalchemy.orm import Session

    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol

__all__ = [
    "API_WEIGHT",
    "DEFAULT_MAX_DEPTH",
    "IMPACT_EDGE_TYPES",
    "MAX_CYCLES",
    "TEST_WEIGHT",
    "ImpactResult",
    "ImpactedSymbol",
    "blast_radius",
    "compute_impact",
    "compute_impact_for_symbol",
]

logger = get_logger(__name__)

#: Default traversal depth. Five hops is what a reviewer can still follow in their head,
#: and matches ``ImpactAnalysisRequest.max_depth``.
DEFAULT_MAX_DEPTH = 5

#: How much an affected API endpoint contributes to the blast radius, relative to an
#: ordinary symbol. Breaking a route is externally visible; breaking a helper is not.
API_WEIGHT = 2

#: How much an affected test contributes. One: a red test is the work the change creates.
TEST_WEIGHT = 1

#: Cap on the cycles reported for one impact analysis. Cycle enumeration is exponential in
#: the worst case, and nobody reads more than a handful.
MAX_CYCLES = 25

#: Edge types an impact traversal follows: every relationship except ``defines``.
#:
#: ``defines`` is *containment*, not dependency -- it points from the module (or the class)
#: to the declaration inside it. Following it backwards would report a symbol's own
#: declaring module as one of its dependents, inflating ``direct_dependents``,
#: ``files_affected`` and the blast radius with something that cannot break. The analyzer
#: excludes the same edge types from its coupling metrics for exactly this reason (see
#: ``codelens_analyzer.api._merge_graph_coupling``), so the two agree.
IMPACT_EDGE_TYPES: tuple[RelationshipType, ...] = tuple(
    edge for edge in RelationshipType if edge is not RelationshipType.DEFINES
)

#: Blast-radius values that map onto each risk band. Deliberately *not* the risk score:
#: this is a coarse label for the impact view, and the pull-request verdict always comes
#: from ``RiskEngine.score`` over the full signal bundle.
_BLAST_RADIUS_SATURATION = 200.0


# ======================================================================================
# Results
# ======================================================================================


@dataclass(slots=True)
class ImpactedSymbol:
    """One symbol reached by the traversal, with the facts the UI and the rules need.

    Attributes:
        symbol_id: Primary key of the reached symbol.
        node_id: Its graph node id (``"{file_path}::{qualified_name}"``).
        qualified_name: Dotted/slashed name.
        name: Short display name.
        file_path: Repository-relative POSIX path.
        symbol_type: ``app.models.enums.SymbolType`` value.
        language: ``app.models.enums.Language`` value.
        line: 1-based declaration line.
        depth: Hops from the nearest changed symbol (``1`` is a direct dependent).
        is_test: The symbol, or the file declaring it, is test code.
        is_endpoint: The symbol is an HTTP route.
        path_node_ids: Node ids of the walk that reached it, seed first -- this is what
            lets the UI answer "*why* is this affected?".
    """

    symbol_id: uuid.UUID
    node_id: str
    qualified_name: str
    name: str
    file_path: str
    symbol_type: str
    language: str
    line: int = 0
    depth: int = 1
    is_test: bool = False
    is_endpoint: bool = False
    path_node_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ImpactResult:
    """The complete answer to "what does this change reach?".

    Attributes:
        repository_version_id: The snapshot that was traversed.
        changed_node_ids: The seeds that resolved to a symbol in this snapshot.
        unresolved_node_ids: Seeds with no symbol here -- a declaration added by this pull
            request, or one the baseline never indexed. Reported rather than dropped so a
            caller can tell "nothing depends on it" from "we could not look it up".
        changed_symbol_ids: Symbol ids of the resolved seeds.
        impacted: Every reached symbol, shallowest first.
        direct_dependents: Symbols one hop away.
        indirect_dependents: Symbols two or more hops away.
        symbols_affected: ``direct + indirect``.
        files_affected: Distinct files containing a reached symbol.
        apis_affected: Reached symbols that are HTTP endpoints.
        tests_affected: Reached symbols that are tests.
        max_depth_reached: Depth of the deepest hit.
        blast_radius: The weighted composite the risk engine consumes.
        cycles: Dependency cycles inside the impacted neighbourhood, as node-id lists.
        graph: The renderable sub-graph, with ``is_changed`` / ``is_impacted`` / ``depth``
            already set on every node.
        truncated: True when the node cap stopped the traversal, so every count above is a
            lower bound.
    """

    repository_version_id: uuid.UUID
    changed_node_ids: list[str] = field(default_factory=list)
    unresolved_node_ids: list[str] = field(default_factory=list)
    changed_symbol_ids: list[uuid.UUID] = field(default_factory=list)
    impacted: list[ImpactedSymbol] = field(default_factory=list)
    direct_dependents: int = 0
    indirect_dependents: int = 0
    symbols_affected: int = 0
    files_affected: list[str] = field(default_factory=list)
    apis_affected: int = 0
    tests_affected: int = 0
    max_depth_reached: int = 0
    blast_radius: int = 0
    cycles: list[list[str]] = field(default_factory=list)
    graph: GraphResponse = field(default_factory=GraphResponse)
    truncated: bool = False

    @property
    def risk_level(self) -> RiskLevel:
        """A coarse band for the impact view, derived from :attr:`blast_radius` alone."""
        scaled = min(100.0, 100.0 * self.blast_radius / _BLAST_RADIUS_SATURATION)
        return level_for_score(scaled)

    @property
    def impacted_node_ids(self) -> list[str]:
        """Node ids of every reached symbol, in traversal order."""
        return [item.node_id for item in self.impacted]

    def dependents_of(self, node_id: str) -> list[ImpactedSymbol]:
        """Return the reached symbols whose walk started at ``node_id``."""
        return [item for item in self.impacted if item.path_node_ids[:1] == [node_id]]

    def caller_counts(self) -> dict[str, int]:
        """Return ``qualified_name -> direct dependents``, for the signature changes.

        Only depth-1 hits count: "four callers were not updated" is a statement about
        call sites, not about everything transitively downstream.
        """
        counts: dict[str, int] = {}
        for item in self.impacted:
            if item.depth != 1 or not item.path_node_ids:
                continue
            seed = item.path_node_ids[0]
            qualified = seed.partition("::")[2] or seed
            counts[qualified] = counts.get(qualified, 0) + 1
        return counts

    def unupdated_caller_counts(self, changed_files: Iterable[str]) -> dict[str, int]:
        """Return ``qualified_name -> direct dependents living in untouched files``.

        These are the callers that will actually break: a caller inside the diff has, at
        worst, been updated by the same pull request.
        """
        touched = {str(path) for path in changed_files}
        counts: dict[str, int] = {}
        for item in self.impacted:
            if item.depth != 1 or not item.path_node_ids or item.file_path in touched:
                continue
            seed = item.path_node_ids[0]
            qualified = seed.partition("::")[2] or seed
            counts[qualified] = counts.get(qualified, 0) + 1
        return counts

    def to_graph_payload(self) -> dict[str, Any]:
        """Return the JSONB payload stored in ``pr_analyses.impact_graph``."""
        return self.graph.model_dump(mode="json")


def blast_radius(direct: int, indirect: int, apis: int, tests: int) -> int:
    """Combine the traversal counters into the single number the risk engine consumes.

    ``direct + indirect + apis * API_WEIGHT + tests * TEST_WEIGHT``. Endpoints and tests
    are counted *in addition to* their membership in the dependent counts: they are already
    dependents, and the extra weight is the premium for what they represent.

    Args:
        direct: Symbols one hop from a changed symbol.
        indirect: Symbols two or more hops away.
        apis: Affected symbols that are HTTP endpoints.
        tests: Affected symbols that are tests.

    Returns:
        A non-negative integer.
    """
    total = max(int(direct), 0) + max(int(indirect), 0)
    total += max(int(apis), 0) * API_WEIGHT
    total += max(int(tests), 0) * TEST_WEIGHT
    return total


# ======================================================================================
# Internals
# ======================================================================================


def _symbol_file_path(symbol: Symbol) -> str:
    """Return the repository-relative path of the file declaring ``symbol``."""
    file = getattr(symbol, "file", None)
    return str(getattr(file, "path", "") or "")


def _enum_value(value: Any) -> str:
    """Render an enum member (or a bare string) as its string value."""
    return str(getattr(value, "value", value) or "")


def _is_test(symbol: Symbol) -> bool:
    """Decide whether a symbol is test code, trusting the file when the symbol is silent."""
    if bool(getattr(symbol, "is_test", False)):
        return True
    file = getattr(symbol, "file", None)
    return bool(getattr(file, "is_test", False))


def _node_ids_of(symbols: Sequence[Symbol]) -> dict[uuid.UUID, str]:
    """Return ``symbol_id -> node_id`` for a batch of loaded symbols."""
    return {
        symbol.id: symbol_node_id(_symbol_file_path(symbol), symbol.qualified_name)
        for symbol in symbols
    }


def _graph_node(
    symbol: Symbol,
    node_id: str,
    *,
    is_changed: bool,
    is_impacted: bool,
    depth: int,
    fan_in: int = 0,
    fan_out: int = 0,
    complexity: int = 0,
    loc: int = 0,
) -> GraphNodeRead:
    """Project one symbol row onto the node shape the frontend renders."""
    return GraphNodeRead(
        id=node_id,
        label=str(symbol.name),
        qualified_name=str(symbol.qualified_name),
        type=_enum_value(symbol.type),
        file_path=_symbol_file_path(symbol),
        language=_enum_value(symbol.language),
        loc=loc,
        complexity=complexity,
        fan_in=fan_in,
        fan_out=fan_out,
        is_changed=is_changed,
        is_impacted=is_impacted,
        depth=depth,
    )


def _edges_between(
    db: Session,
    version_id: uuid.UUID,
    symbol_ids: Sequence[uuid.UUID],
    node_ids: Mapping[uuid.UUID, str],
    *,
    types: Sequence[RelationshipType] | None,
    limit: int,
) -> list[GraphEdgeRead]:
    """Return the edges whose endpoints are both inside the impacted neighbourhood.

    Edges that leave the neighbourhood are dropped rather than dangling: a renderer given
    an edge to a node it was never sent draws a ghost, and an unresolved edge to an
    ``external::`` placeholder adds nothing to a blast-radius picture.
    """
    if not symbol_ids:
        return []
    rows = RelationshipRepo(db).direct_edges_for_symbols(
        version_id, symbol_ids, types=types, limit=limit
    )
    edges: list[GraphEdgeRead] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        source = node_ids.get(row.source_symbol_id)
        target = node_ids.get(row.target_symbol_id) if row.target_symbol_id else None
        if source is None or target is None:
            continue
        edge_type = _enum_value(row.type)
        key = (source, target, edge_type)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            GraphEdgeRead(
                id=f"{source}|{edge_type}|{target}",
                source=source,
                target=target,
                type=edge_type,
                confidence=float(row.confidence or 0.0),
                line=row.line,
            )
        )
    return edges


def _cycles_in(nodes: Sequence[GraphNodeRead], edges: Sequence[GraphEdgeRead]) -> list[list[str]]:
    """Find dependency cycles inside the impacted neighbourhood.

    Rebuilds the small sub-graph in memory rather than asking SQL: cycle enumeration is a
    graph algorithm, and the neighbourhood is bounded by the traversal's node cap, so this
    costs a few hundred nodes at most. A failure here is logged and reported as "no
    cycles" -- a missing cycle list must never fail an analysis.
    """
    if not edges:
        return []
    try:
        graph = build_graph_from_records(
            [node.model_dump(mode="json") for node in nodes],
            [edge.model_dump(mode="json") for edge in edges],
        )
        return [list(cycle) for cycle in find_cycles(graph, limit=MAX_CYCLES)]
    except Exception:  # noqa: BLE001 - a cycle report is a nice-to-have, never load-bearing
        logger.warning("impact.cycle_detection_failed", nodes=len(nodes), exc_info=True)
        return []


# ======================================================================================
# Pull-request impact
# ======================================================================================


def compute_impact(
    db: Session,
    version: RepositoryVersion,
    changed_node_ids: Sequence[str],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    limit: int = DEFAULT_NODE_LIMIT,
    types: Sequence[RelationshipType] | None = None,
    min_confidence: float = 0.0,
) -> ImpactResult:
    """Trace everything that depends on a set of changed declarations.

    Args:
        db: An open session. Nothing here commits.
        version: The snapshot to traverse -- normally the repository's baseline index,
            which is what makes an incremental pull-request analysis see the *whole*
            repository's dependencies (ADR-0016).
        changed_node_ids: Graph node ids of the changed declarations
            (``"{file_path}::{qualified_name}"``), from ``DiffAnalysis.changed_node_ids``.
        max_depth: Hops to follow, clamped to ``1..MAX_TRAVERSAL_DEPTH``.
        limit: Maximum distinct symbols returned by the traversal.
        types: Restrict the walk to these relationship kinds. ``None`` uses
            :data:`IMPACT_EDGE_TYPES` -- every kind except containment.
        min_confidence: Ignore edges the resolver was less sure about than this, so a
            speculative name match cannot inflate somebody's blast radius.

    Returns:
        A fully populated :class:`ImpactResult`. An empty seed set, or seeds that resolve
        to nothing in this snapshot, yields a zeroed result rather than an error: "this
        pull request only adds new code" is a valid, common answer.
    """
    version_id = version.id
    symbols = SymbolRepo(db)
    wanted = [str(node_id).strip() for node_id in changed_node_ids if str(node_id).strip()]

    id_map = symbols.id_map(version_id) if wanted else {}
    seed_ids: list[uuid.UUID] = []
    resolved: list[str] = []
    unresolved: list[str] = []
    for node_id in dict.fromkeys(wanted):
        symbol_id = id_map.get(node_id)
        if symbol_id is None:
            unresolved.append(node_id)
            continue
        resolved.append(node_id)
        seed_ids.append(symbol_id)

    result = ImpactResult(
        repository_version_id=version_id,
        changed_node_ids=resolved,
        unresolved_node_ids=unresolved,
        changed_symbol_ids=seed_ids,
    )
    if not seed_ids:
        logger.info(
            "impact.no_seeds",
            repository_version_id=str(version_id),
            requested=len(wanted),
            unresolved=len(unresolved),
        )
        return result

    depth_cap = min(max(int(max_depth), 1), MAX_TRAVERSAL_DEPTH)
    edge_types = list(types) if types is not None else list(IMPACT_EDGE_TYPES)
    rows = RelationshipRepo(db).dependents(
        version_id,
        seed_ids,
        max_depth=depth_cap,
        types=edge_types,
        limit=limit,
        min_confidence=min_confidence,
    )
    result.truncated = len(rows) >= limit

    # One batched fetch for the seeds and every reached symbol; the traversal returns bare
    # ids, and everything below needs names, files and types.
    seed_set = set(seed_ids)
    reached_ids = [row.symbol_id for row in rows if row.symbol_id not in seed_set]
    loaded = symbols.by_ids([*seed_ids, *reached_ids], version_id=version_id, with_file=True)
    by_id: dict[uuid.UUID, Symbol] = {symbol.id: symbol for symbol in loaded}
    node_ids = _node_ids_of(loaded)

    impacted: list[ImpactedSymbol] = []
    files: dict[str, None] = {}
    apis = 0
    tests = 0
    direct = 0
    indirect = 0
    for row in rows:
        symbol = by_id.get(row.symbol_id)
        if symbol is None or row.symbol_id in seed_set:
            continue
        file_path = _symbol_file_path(symbol)
        is_endpoint = symbol.type == SymbolType.API_ENDPOINT
        is_test = _is_test(symbol)
        apis += int(is_endpoint)
        tests += int(is_test)
        if row.depth <= 1:
            direct += 1
        else:
            indirect += 1
        if file_path:
            files.setdefault(file_path, None)
        impacted.append(
            ImpactedSymbol(
                symbol_id=row.symbol_id,
                node_id=node_ids.get(row.symbol_id, ""),
                qualified_name=str(symbol.qualified_name),
                name=str(symbol.name),
                file_path=file_path,
                symbol_type=_enum_value(symbol.type),
                language=_enum_value(symbol.language),
                line=int(symbol.start_line or 0),
                depth=int(row.depth),
                is_test=is_test,
                is_endpoint=is_endpoint,
                path_node_ids=[node_ids.get(step, "") for step in row.path if step in node_ids],
            )
        )

    result.impacted = impacted
    result.direct_dependents = direct
    result.indirect_dependents = indirect
    result.symbols_affected = direct + indirect
    result.files_affected = sorted(files)
    result.apis_affected = apis
    result.tests_affected = tests
    result.max_depth_reached = max((item.depth for item in impacted), default=0)
    result.blast_radius = blast_radius(direct, indirect, apis, tests)

    result.graph = _render_graph(
        db,
        version_id,
        seed_ids=seed_ids,
        impacted=impacted,
        by_id=by_id,
        node_ids=node_ids,
        types=edge_types,
        limit=limit,
        truncated=result.truncated,
    )
    result.cycles = list(result.graph.cycles)

    logger.info(
        "impact.computed",
        repository_version_id=str(version_id),
        seeds=len(seed_ids),
        unresolved=len(unresolved),
        direct=direct,
        indirect=indirect,
        apis=apis,
        tests=tests,
        files=len(result.files_affected),
        blast_radius=result.blast_radius,
        truncated=result.truncated,
    )
    return result


def _render_graph(
    db: Session,
    version_id: uuid.UUID,
    *,
    seed_ids: Sequence[uuid.UUID],
    impacted: Sequence[ImpactedSymbol],
    by_id: Mapping[uuid.UUID, Symbol],
    node_ids: Mapping[uuid.UUID, str],
    types: Sequence[RelationshipType] | None,
    limit: int,
    truncated: bool,
) -> GraphResponse:
    """Build the renderable sub-graph for one impact analysis.

    Changed nodes are marked ``is_changed`` at depth 0 and reached nodes ``is_impacted``
    with their depth, which is exactly what ``GraphNodeRead`` promises the frontend.
    Complexity and fan-in/fan-out come from ``symbol_metrics`` in one batched read, so the
    picture carries weight as well as shape.
    """
    all_ids = [*seed_ids, *(item.symbol_id for item in impacted)]
    metrics = MetricsRepo(db).by_symbol_id(all_ids)

    nodes: list[GraphNodeRead] = []
    for symbol_id in seed_ids:
        symbol = by_id.get(symbol_id)
        if symbol is None:
            continue
        metric = metrics.get(symbol_id)
        nodes.append(
            _graph_node(
                symbol,
                node_ids.get(symbol_id, ""),
                is_changed=True,
                is_impacted=False,
                depth=0,
                fan_in=int(getattr(metric, "fan_in", 0) or 0),
                fan_out=int(getattr(metric, "fan_out", 0) or 0),
                complexity=int(getattr(metric, "cyclomatic_complexity", 0) or 0),
                loc=int(getattr(metric, "loc", 0) or 0),
            )
        )
    for item in impacted:
        symbol = by_id.get(item.symbol_id)
        if symbol is None:
            continue
        metric = metrics.get(item.symbol_id)
        nodes.append(
            _graph_node(
                symbol,
                item.node_id,
                is_changed=False,
                is_impacted=True,
                depth=item.depth,
                fan_in=int(getattr(metric, "fan_in", 0) or 0),
                fan_out=int(getattr(metric, "fan_out", 0) or 0),
                complexity=int(getattr(metric, "cyclomatic_complexity", 0) or 0),
                loc=int(getattr(metric, "loc", 0) or 0),
            )
        )

    edges = _edges_between(db, version_id, all_ids, node_ids, types=types, limit=limit * 4)
    cycles = _cycles_in(nodes, edges)
    return GraphResponse(
        nodes=nodes,
        edges=edges,
        stats={
            "nodes": len(nodes),
            "edges": len(edges),
            "changed": len(seed_ids),
            "impacted": len(impacted),
            "cycles": len(cycles),
        },
        truncated=truncated,
        cycles=cycles,
    )


# ======================================================================================
# Interactive impact (POST /impact-analysis)
# ======================================================================================


def _symbol_read(symbol: Symbol) -> SymbolRead:
    """Project one symbol row onto :class:`~app.schemas.symbol.SymbolRead`.

    ``file_path`` is not a column, so it is attached here from the eagerly loaded file
    rather than costing the caller an N+1 lookup.
    """
    return SymbolRead.model_validate(symbol).model_copy(
        update={"file_path": _symbol_file_path(symbol)}
    )


def _endpoint_reads(impacted: Sequence[ImpactedSymbol]) -> list[EndpointRead]:
    """Project the affected HTTP routes onto the endpoint schema.

    Endpoint symbols are stored with ``qualified_name = "{METHOD} {route}"`` by the
    indexer, which is what the analyzer's endpoint nodes are labelled with, so the method
    and the route are recovered by splitting on the first space.
    """
    endpoints: list[EndpointRead] = []
    for item in impacted:
        if not item.is_endpoint:
            continue
        method, _, route = item.qualified_name.partition(" ")
        endpoints.append(
            EndpointRead(
                method=(method or "ANY").upper(),
                path=route or item.qualified_name,
                handler_qualified_name=item.qualified_name,
                framework="",
                file_path=item.file_path,
                line=item.line,
                symbol_id=item.symbol_id,
            )
        )
    return endpoints


def _resolve_root(
    db: Session,
    version_id: uuid.UUID,
    *,
    symbol_id: uuid.UUID | None,
    qualified_name: str | None,
) -> Symbol | None:
    """Find the symbol an interactive impact analysis should start from.

    Accepts a symbol id (always scoped to ``version_id``, so an id from another snapshot or
    another tenant resolves to nothing) or a qualified name, optionally in full
    ``path::name`` node-id form.
    """
    symbols = SymbolRepo(db)
    if symbol_id is not None:
        found = symbols.by_ids([symbol_id], version_id=version_id, with_file=True)
        if found:
            return found[0]
        return None

    name = str(qualified_name or "").strip()
    if not name:
        return None
    if "::" in name:
        direct = symbols.by_node_id(version_id, name)
        if direct is not None:
            return direct
        name = name.partition("::")[2]
    matches = symbols.search(version_id, name, limit=1)
    return matches[0] if matches else None


def compute_impact_for_symbol(
    db: Session,
    version: RepositoryVersion,
    *,
    symbol_id: uuid.UUID | None = None,
    qualified_name: str | None = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
    relationship_types: Sequence[RelationshipType] | None = None,
    limit: int = DEFAULT_NODE_LIMIT,
    persist: bool = True,
) -> ImpactAnalysisResult:
    """Answer "what breaks if I change this symbol?" for the interactive impact view.

    Backs ``POST /impact-analysis`` and ``POST /repositories/{id}/impact-analysis``. Unlike
    :func:`compute_impact` -- which starts from a diff -- this starts from one symbol the
    user picked, and also reports what that symbol *depends on*, because the question
    behind the question is usually "can I safely refactor this?".

    Args:
        db: An open session. Nothing here commits; the caller owns the transaction.
        version: The snapshot to traverse. The caller must already have resolved it for the
            requesting organization (ADR-0014 -- this function never resolves a tenant).
        symbol_id: The symbol to start from. Scoped to ``version`` on lookup, so an id from
            another snapshot resolves to nothing rather than leaking.
        qualified_name: Alternative to ``symbol_id``; a bare name or a full node id.
        max_depth: Hops to follow.
        relationship_types: Restrict the walk to these edge kinds. ``None`` uses
            :data:`IMPACT_EDGE_TYPES`.
        limit: Maximum distinct symbols per direction.
        persist: Record the analysis in ``impact_analyses`` so the page can be reopened
            without recomputing the walk.

    Returns:
        A fully populated :class:`~app.schemas.impact.ImpactAnalysisResult`. When the symbol
        cannot be found, the result carries an empty root and zeroed counters rather than
        raising -- the endpoint layer decides whether that is a 404.
    """
    root = _resolve_root(db, version.id, symbol_id=symbol_id, qualified_name=qualified_name)
    if root is None:
        logger.info(
            "impact.root_not_found",
            repository_version_id=str(version.id),
            symbol_id=str(symbol_id) if symbol_id else None,
            qualified_name=qualified_name,
        )
        return ImpactAnalysisResult(
            root=GraphNodeRead(
                id="",
                label=str(qualified_name or ""),
                qualified_name=str(qualified_name or ""),
                type=SymbolType.FUNCTION,
                file_path="",
                language="unknown",
            )
        )

    root_node_id = symbol_node_id(_symbol_file_path(root), root.qualified_name)
    impact = compute_impact(
        db,
        version,
        [root_node_id],
        max_depth=max_depth,
        limit=limit,
        types=relationship_types,
    )

    dependency_rows = RelationshipRepo(db).dependencies(
        version.id,
        [root.id],
        max_depth=max_depth,
        types=list(relationship_types) if relationship_types else list(IMPACT_EDGE_TYPES),
        limit=limit,
    )
    dependency_symbols = SymbolRepo(db).by_ids(
        [row.symbol_id for row in dependency_rows], version_id=version.id, with_file=True
    )
    dependency_nodes = _node_ids_of(dependency_symbols)
    depth_by_id = {row.symbol_id: int(row.depth) for row in dependency_rows}

    metrics = MetricsRepo(db).by_symbol_id([root.id, *depth_by_id])
    root_metric = metrics.get(root.id)
    root_node = _graph_node(
        root,
        root_node_id,
        is_changed=True,
        is_impacted=False,
        depth=0,
        fan_in=int(getattr(root_metric, "fan_in", 0) or 0),
        fan_out=int(getattr(root_metric, "fan_out", 0) or 0),
        complexity=int(getattr(root_metric, "cyclomatic_complexity", 0) or 0),
        loc=int(getattr(root_metric, "loc", 0) or 0),
    )

    dependents = [node for node in impact.graph.nodes if node.is_impacted]
    dependencies = [
        _graph_node(
            symbol,
            dependency_nodes.get(symbol.id, ""),
            is_changed=False,
            is_impacted=False,
            depth=depth_by_id.get(symbol.id, 1),
            fan_in=int(getattr(metrics.get(symbol.id), "fan_in", 0) or 0),
            fan_out=int(getattr(metrics.get(symbol.id), "fan_out", 0) or 0),
            complexity=int(getattr(metrics.get(symbol.id), "cyclomatic_complexity", 0) or 0),
            loc=int(getattr(metrics.get(symbol.id), "loc", 0) or 0),
        )
        for symbol in dependency_symbols
    ]

    affected_tests = SymbolRepo(db).by_ids(
        [item.symbol_id for item in impact.impacted if item.is_test],
        version_id=version.id,
        with_file=True,
    )
    result = ImpactAnalysisResult(
        root=root_node,
        direct_dependents=impact.direct_dependents,
        indirect_dependents=impact.indirect_dependents,
        files_affected=len(impact.files_affected),
        apis_affected=impact.apis_affected,
        tests_affected=impact.tests_affected,
        max_depth=impact.max_depth_reached,
        blast_radius=impact.blast_radius,
        risk_level=impact.risk_level,
        dependents=dependents,
        dependencies=dependencies,
        endpoints=_endpoint_reads(impact.impacted),
        tests=[_symbol_read(symbol) for symbol in affected_tests],
        cycles=impact.cycles,
        graph=impact.graph,
    )

    if persist:
        ImpactRepo(db).record(
            repository_id=version.repository_id,
            repository_version_id=version.id,
            root_qualified_name=str(root.qualified_name),
            root_symbol_id=root.id,
            direct_dependents=result.direct_dependents,
            indirect_dependents=result.indirect_dependents,
            max_depth=result.max_depth,
            files_affected=result.files_affected,
            apis_affected=result.apis_affected,
            tests_affected=result.tests_affected,
            blast_radius=result.blast_radius,
            risk_level=result.risk_level,
            graph=result.graph.model_dump(mode="json"),
        )
    return result
