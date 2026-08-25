"""Data access for :class:`~app.models.relationship.Relationship` -- the graph edges.

CodeLens stores its dependency graph in PostgreSQL rather than in a graph
database (ADR-0003), which means impact analysis is a bounded ``WITH RECURSIVE``
walk of the ``relationships`` table.  :meth:`RelationshipRepo.dependents` and
:meth:`RelationshipRepo.dependencies` are that walk, and they are the reason the
relational store was the right call: the traversal is naturally tenant- and
snapshot-scoped, because it filters on the same ``repository_version_id`` the
rest of the query already carries, and it is always consistent with the files,
symbols and pull requests written in the same transaction.

**Edge direction.** An edge means *source depends on target*: ``source --CALLS-->
target``.  So the **dependents** of a symbol (who breaks if it changes) are found
by walking *backwards* along edges -- ``target_symbol_id -> source_symbol_id`` --
and its **dependencies** (what it relies on) by walking forwards.

**Bounds.** Both directions are guarded on three axes, because a "blast radius"
of 50,000 nodes is not a useful answer for a reviewer: maximum depth
(:data:`DEFAULT_MAX_DEPTH`, hard-capped at :data:`MAX_TRAVERSAL_DEPTH`), maximum
distinct nodes returned (:data:`DEFAULT_NODE_LIMIT`), and a hard cap on the rows
the CTE is allowed to materialise. Cycles -- which real codebases have -- are cut
by refusing to re-enter a node already on the current path.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, NamedTuple

import sqlalchemy as sa
from sqlalchemy import Select, cast, func, insert, or_, select
from sqlalchemy.orm import InstrumentedAttribute

from app.core.logging import get_logger
from app.models.enums import RelationshipType
from app.models.relationship import Relationship
from app.repositories.base import DEFAULT_BULK_CHUNK_SIZE, BaseRepo, chunked

__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_NODE_LIMIT",
    "MAX_NODE_LIMIT",
    "MAX_TRAVERSAL_DEPTH",
    "PATH_SEPARATOR",
    "EdgeRow",
    "RelationshipRepo",
    "TraversalRow",
]

logger = get_logger(__name__)

#: Default traversal depth (ADR-0003).  Five hops is what a reviewer can read.
DEFAULT_MAX_DEPTH = 5
#: Hard ceiling on depth, whatever a caller or query string asks for.
MAX_TRAVERSAL_DEPTH = 10
#: Default cap on distinct nodes returned from one traversal.
DEFAULT_NODE_LIMIT = 2000
#: Hard ceiling on distinct nodes returned.
MAX_NODE_LIMIT = 10000
#: How many raw CTE rows may be fetched per distinct node requested.  A node can
#: legitimately be reached by several paths; this bounds that fan-out without
#: truncating the shallow results that actually matter.
_ROW_FETCH_FACTOR = 5
#: Absolute ceiling on rows materialised by one traversal.
_MAX_TRAVERSAL_ROWS = 100_000

#: Separator between ids in a traversal path.  A ``>`` can never occur inside a
#: UUID's text form, which is what makes the substring cycle check exact.
PATH_SEPARATOR = ">"

#: Column defaults applied to every bulk-inserted relationship row.
_RELATIONSHIP_DEFAULTS: dict[str, Any] = {
    "target_symbol_id": None,
    "target_name": None,
    "target_module": None,
    "resolved": False,
    "confidence": 1.0,
    "source_file_id": None,
    "target_file_id": None,
    "line": None,
}


class TraversalRow(NamedTuple):
    """One node reached by a recursive graph walk.

    Attributes:
        symbol_id: The symbol that was reached.
        depth: Number of hops from the nearest seed (1 = a direct neighbour).
        path: Every symbol id on the shortest walk found, seed first, ending at
            :attr:`symbol_id`.  Rendering it is what lets the UI answer "*why*
            is this affected?".

    """

    symbol_id: uuid.UUID
    depth: int
    path: list[uuid.UUID]


class EdgeRow(NamedTuple):
    """A lightweight edge tuple for rebuilding the in-memory graph.

    Deliberately not an ORM object: a 200k-edge snapshot loaded as
    :class:`~app.models.relationship.Relationship` instances would cost hundreds
    of megabytes and an identity-map entry each, where these tuples cost almost
    nothing and feed ``codelens_analyzer.graph.build_graph_from_records`` directly.
    """

    id: uuid.UUID
    source_symbol_id: uuid.UUID
    target_symbol_id: uuid.UUID | None
    target_name: str | None
    target_module: str | None
    type: RelationshipType
    resolved: bool
    confidence: float
    line: int | None


class RelationshipRepo(BaseRepo[Relationship]):
    """Data access for dependency-graph edges, including recursive traversal."""

    model = Relationship

    # ----------------------------------------------------------------- writes --

    def bulk_insert(
        self,
        version_id: uuid.UUID,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> int:
        """Insert many edges for one snapshot.

        Like the other bulk inserts, this bypasses the ORM and batches
        ``executemany`` statements with client-side ``uuid4`` keys (ADR-0015).

        Unresolved edges are first-class: a row with ``target_symbol_id=None``
        but a ``target_name`` set is stored, not dropped, so third-party calls
        stay visible in the graph and a later indexing pass can upgrade them
        without re-parsing.  Such rows are forced to ``resolved=False`` here so
        the flag can never contradict the column.

        Args:
            version_id: The snapshot these edges belong to.
            rows: One mapping per edge; ``source_symbol_id`` and ``type`` are
                required.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The number of rows inserted.

        Raises:
            ValueError: If a row has no ``source_symbol_id``.

        """
        prepared = [self._prepare_row(version_id, row) for row in rows]
        if not prepared:
            return 0
        for batch in chunked(prepared, chunk_size):
            self.db.execute(insert(Relationship), list(batch))
        self.db.flush()
        logger.debug(
            "relationships_bulk_inserted",
            repository_version_id=str(version_id),
            count=len(prepared),
        )
        return len(prepared)

    def _prepare_row(self, version_id: uuid.UUID, row: Mapping[str, Any]) -> dict[str, Any]:
        """Normalise one caller-supplied edge mapping into an insertable row."""
        prepared = {**_RELATIONSHIP_DEFAULTS, **dict(row)}
        if not prepared.get("source_symbol_id"):
            raise ValueError("every relationship row must carry a 'source_symbol_id'")
        prepared["repository_version_id"] = version_id
        prepared.setdefault("id", uuid.uuid4())
        prepared["type"] = _coerce_relationship_type(prepared.get("type"))
        prepared["resolved"] = bool(prepared.get("target_symbol_id") is not None)
        prepared["confidence"] = max(0.0, min(float(prepared.get("confidence") or 0.0), 1.0))
        return prepared

    # -------------------------------------------------------------- traversal --

    def dependents(
        self,
        version_id: uuid.UUID,
        symbol_ids: Iterable[uuid.UUID],
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        types: Sequence[RelationshipType | str] | None = None,
        limit: int = DEFAULT_NODE_LIMIT,
        min_confidence: float = 0.0,
    ) -> list[TraversalRow]:
        """Walk *backwards* from the seeds: everything that would break.

        This is the blast-radius query behind ``POST /impact-analysis`` and
        behind every pull-request risk score.  See :meth:`_traverse` for the
        generated SQL.

        Args:
            version_id: Snapshot to traverse.  Scoping every hop to one snapshot
                is what keeps the walk tenant-safe and historically accurate.
            symbol_ids: Seed symbols -- normally the symbols a diff changed.
            max_depth: Hops to follow (1..:data:`MAX_TRAVERSAL_DEPTH`).
            types: Restrict to these edge kinds, e.g. ``[RelationshipType.CALLS,
                RelationshipType.IMPORTS]``.
            limit: Maximum distinct nodes returned (1..:data:`MAX_NODE_LIMIT`).
            min_confidence: Ignore edges the resolver was less sure about than
                this, to stop speculative name matches inflating blast radius.

        Returns:
            One :class:`TraversalRow` per reached symbol, shallowest first.  The
            seeds themselves are not included unless a cycle genuinely leads back
            to them.

        """
        return self._traverse(
            version_id,
            symbol_ids,
            direction="dependents",
            max_depth=max_depth,
            types=types,
            limit=limit,
            min_confidence=min_confidence,
        )

    def dependencies(
        self,
        version_id: uuid.UUID,
        symbol_ids: Iterable[uuid.UUID],
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        types: Sequence[RelationshipType | str] | None = None,
        limit: int = DEFAULT_NODE_LIMIT,
        min_confidence: float = 0.0,
    ) -> list[TraversalRow]:
        """Walk *forwards* from the seeds: everything they rely on.

        The mirror image of :meth:`dependents`, used to answer "what does this
        module actually need?" on the dependency view and to gather the context a
        reviewer (or the LLM) needs to understand a changed symbol.

        Args:
            version_id: Snapshot to traverse.
            symbol_ids: Seed symbols.
            max_depth: Hops to follow (1..:data:`MAX_TRAVERSAL_DEPTH`).
            types: Restrict to these edge kinds.
            limit: Maximum distinct nodes returned.
            min_confidence: Ignore edges below this resolver confidence.

        Returns:
            One :class:`TraversalRow` per reached symbol, shallowest first.

        """
        return self._traverse(
            version_id,
            symbol_ids,
            direction="dependencies",
            max_depth=max_depth,
            types=types,
            limit=limit,
            min_confidence=min_confidence,
        )

    def _traverse(
        self,
        version_id: uuid.UUID,
        symbol_ids: Iterable[uuid.UUID],
        *,
        direction: Literal["dependents", "dependencies"],
        max_depth: int,
        types: Sequence[RelationshipType | str] | None,
        limit: int,
        min_confidence: float,
    ) -> list[TraversalRow]:
        """Run the bounded recursive walk in one direction.

        The statement below is built with SQLAlchemy Core so that the filters
        compose and every value is bound, never interpolated.  It renders as::

            WITH RECURSIVE traverse(symbol_id, depth, path) AS (
                -- anchor: the seeds' direct neighbours, at depth 1
                SELECT r.<to_col>            AS symbol_id,
                       1                     AS depth,
                       CAST(r.<from_col> AS TEXT) || '>' ||
                       CAST(r.<to_col>   AS TEXT) AS path
                  FROM relationships r
                 WHERE r.repository_version_id = :version_id
                   AND r.<from_col> IN :seeds
                   AND r.<to_col> IS NOT NULL
                   AND r.confidence >= :min_confidence
                   AND r.type IN :types            -- omitted when unfiltered
                UNION ALL
                -- recursive step: one more hop out from everything found so far
                SELECT r.<to_col>,
                       t.depth + 1,
                       t.path || '>' || CAST(r.<to_col> AS TEXT)
                  FROM relationships r
                  JOIN traverse t ON r.<from_col> = t.symbol_id
                 WHERE r.repository_version_id = :version_id
                   AND r.<to_col> IS NOT NULL
                   AND t.depth < :max_depth
                   AND t.path NOT LIKE '%' || CAST(r.<to_col> AS TEXT) || '%'
                   AND r.confidence >= :min_confidence
                   AND r.type IN :types
            )
            SELECT symbol_id, depth, path
              FROM traverse
             ORDER BY depth, symbol_id
             LIMIT :row_cap;

        ``<from_col>``/``<to_col>`` are ``(target_symbol_id, source_symbol_id)``
        for ``dependents`` and ``(source_symbol_id, target_symbol_id)`` for
        ``dependencies`` -- the single switch that makes one query serve both
        directions.

        Three details earn their keep:

        * **Cycle guard.** ``path NOT LIKE '%' || id || '%'`` refuses to re-enter
          a node already on the current walk.  The check is exact rather than
          merely heuristic, because a UUID's 36-character text form contains no
          ``>`` and so can never straddle two entries in the path.  Without it,
          a mutually-recursive pair of functions would loop until the depth
          bound, multiplying rows at every level.
        * **Shortest path wins.** Rows arrive ordered by depth, so the Python
          pass below keeps the first row seen per symbol -- which is necessarily
          its shallowest -- and discards longer routes to the same node.
        * **Row cap.** ``LIMIT`` bounds what the database materialises even when
          the graph is pathological; the distinct-node ``limit`` is then applied
          while de-duplicating.

        Returns:
            Shallowest-first traversal rows, at most ``limit`` of them.

        """
        seeds = list(dict.fromkeys(symbol_ids))
        depth_cap = min(max(int(max_depth), 1), MAX_TRAVERSAL_DEPTH)
        node_cap = min(max(int(limit), 1), MAX_NODE_LIMIT)
        if not seeds:
            return []

        # The single switch that makes one query serve both directions.  Both
        # columns are annotated loosely because ``source_symbol_id`` is NOT NULL
        # while ``target_symbol_id`` is nullable, and the pair swaps roles.
        from_col: InstrumentedAttribute[Any]
        to_col: InstrumentedAttribute[Any]
        if direction == "dependents":
            from_col, to_col = Relationship.target_symbol_id, Relationship.source_symbol_id
        else:
            from_col, to_col = Relationship.source_symbol_id, Relationship.target_symbol_id

        edge_types = _coerce_relationship_types(types)
        confidence_floor = max(0.0, float(min_confidence))

        def edge_filters() -> list[Any]:
            """Filters applied identically to the anchor and the recursive step."""
            clauses: list[Any] = [
                Relationship.repository_version_id == version_id,
                to_col.is_not(None),
            ]
            if edge_types:
                clauses.append(Relationship.type.in_(edge_types))
            if confidence_floor > 0.0:
                clauses.append(Relationship.confidence >= confidence_floor)
            return clauses

        from_text = cast(from_col, sa.Text)
        to_text = cast(to_col, sa.Text)

        anchor = select(
            to_col.label("symbol_id"),
            sa.literal_column("1", type_=sa.Integer).label("depth"),
            (from_text + PATH_SEPARATOR + to_text).label("path"),
        ).where(from_col.in_(seeds), *edge_filters())
        traverse = anchor.cte("traverse", recursive=True)

        step = (
            select(
                to_col.label("symbol_id"),
                (traverse.c.depth + 1).label("depth"),
                (traverse.c.path + PATH_SEPARATOR + to_text).label("path"),
            )
            .select_from(Relationship)
            .join(traverse, from_col == traverse.c.symbol_id)
            .where(
                traverse.c.depth < depth_cap,
                ~traverse.c.path.contains(to_text),
                *edge_filters(),
            )
        )
        traverse = traverse.union_all(step)

        row_cap = min(node_cap * _ROW_FETCH_FACTOR, _MAX_TRAVERSAL_ROWS)
        statement = (
            select(traverse.c.symbol_id, traverse.c.depth, traverse.c.path)
            .order_by(traverse.c.depth.asc(), traverse.c.symbol_id.asc())
            .limit(row_cap)
        )

        rows = self.db.execute(statement).all()
        results: list[TraversalRow] = []
        seen: set[uuid.UUID] = set()
        for symbol_id, depth, path in rows:
            if symbol_id in seen:
                continue
            seen.add(symbol_id)
            results.append(TraversalRow(symbol_id, int(depth), _parse_path(path)))
            if len(results) >= node_cap:
                break

        if len(rows) >= row_cap:
            logger.warning(
                "graph_traversal_truncated",
                repository_version_id=str(version_id),
                direction=direction,
                seeds=len(seeds),
                max_depth=depth_cap,
                rows_fetched=len(rows),
                nodes_returned=len(results),
            )
        return results

    # ------------------------------------------------------------------ reads --

    def for_version(self, version_id: uuid.UUID) -> Select[tuple[Relationship]]:
        """Return ``select(Relationship)`` filtered to one snapshot.

        Args:
            version_id: The snapshot to scope to.

        Returns:
            A scoped statement.

        """
        return select(Relationship).where(Relationship.repository_version_id == version_id)

    def edges_for_version(
        self,
        version_id: uuid.UUID,
        types: Sequence[RelationshipType | str] | None = None,
        *,
        resolved_only: bool = False,
        limit: int | None = None,
    ) -> list[EdgeRow]:
        """Return the snapshot's edges as lightweight tuples.

        Feeds ``codelens_analyzer.graph.build_graph_from_records`` when a service
        needs a real in-memory graph -- cycle detection, centrality, the
        ``GraphResponse`` the UI renders -- without paying for ORM instances.

        Args:
            version_id: The snapshot to read.
            types: Restrict to these edge kinds.
            resolved_only: Drop edges whose target could not be resolved to a
                symbol in this snapshot.
            limit: Maximum rows.

        Returns:
            The edges as :class:`EdgeRow` tuples.

        """
        stmt = select(
            Relationship.id,
            Relationship.source_symbol_id,
            Relationship.target_symbol_id,
            Relationship.target_name,
            Relationship.target_module,
            Relationship.type,
            Relationship.resolved,
            Relationship.confidence,
            Relationship.line,
        ).where(Relationship.repository_version_id == version_id)

        edge_types = _coerce_relationship_types(types)
        if edge_types:
            stmt = stmt.where(Relationship.type.in_(edge_types))
        if resolved_only:
            stmt = stmt.where(Relationship.target_symbol_id.is_not(None))
        if limit is not None:
            stmt = stmt.limit(int(limit))

        return [EdgeRow(*row) for row in self.db.execute(stmt).all()]

    def fan_in_out(self, version_id: uuid.UUID) -> dict[uuid.UUID, tuple[int, int]]:
        """Return ``{symbol_id: (fan_in, fan_out)}`` for a whole snapshot.

        ``fan_in`` counts resolved edges arriving at a symbol (how many things
        depend on it) and ``fan_out`` counts edges leaving it (how many things it
        depends on).  Together they give ``instability = fan_out / (fan_in +
        fan_out)``, and a high ``fan_in`` on a changed symbol is the single
        strongest breaking-change signal the risk engine has.

        Computed as two grouped aggregates rather than by loading the edges,
        which keeps it linear in *distinct symbols* rather than in edges.

        Args:
            version_id: The snapshot to measure.

        Returns:
            A mapping for every symbol that has at least one edge.  Symbols with
            no edges are absent; treat a miss as ``(0, 0)``.

        """
        counts: dict[uuid.UUID, list[int]] = {}

        incoming = self.db.execute(
            select(Relationship.target_symbol_id, func.count(Relationship.id))
            .where(
                Relationship.repository_version_id == version_id,
                Relationship.target_symbol_id.is_not(None),
            )
            .group_by(Relationship.target_symbol_id)
        ).all()
        for symbol_id, count in incoming:
            counts.setdefault(symbol_id, [0, 0])[0] = int(count)

        outgoing = self.db.execute(
            select(Relationship.source_symbol_id, func.count(Relationship.id))
            .where(Relationship.repository_version_id == version_id)
            .group_by(Relationship.source_symbol_id)
        ).all()
        for symbol_id, count in outgoing:
            counts.setdefault(symbol_id, [0, 0])[1] = int(count)

        return {symbol_id: (pair[0], pair[1]) for symbol_id, pair in counts.items()}

    def unresolved_count(self, version_id: uuid.UUID) -> int:
        """Count edges whose target could not be resolved to a symbol.

        A high ratio usually means the resolver is missing a module-resolution
        rule (a path alias, a re-export barrel) rather than that the code really
        calls that much third-party API, so this number is worth surfacing.

        Args:
            version_id: The snapshot to inspect.

        Returns:
            The number of unresolved edges.

        """
        stmt = select(func.count(Relationship.id)).where(
            Relationship.repository_version_id == version_id,
            or_(
                Relationship.target_symbol_id.is_(None),
                Relationship.resolved.is_(False),
            ),
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    def count_for_version(self, version_id: uuid.UUID) -> int:
        """Return how many edges a snapshot holds.

        Args:
            version_id: The snapshot to count.

        Returns:
            The edge count.

        """
        stmt = select(func.count(Relationship.id)).where(
            Relationship.repository_version_id == version_id
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    def direct_edges_for_symbols(
        self,
        version_id: uuid.UUID,
        symbol_ids: Iterable[uuid.UUID],
        *,
        types: Sequence[RelationshipType | str] | None = None,
        limit: int | None = None,
    ) -> list[EdgeRow]:
        """Return every edge touching the given symbols, in either direction.

        The one-hop neighbourhood used to draw a focused graph view and to give
        the retriever the callers and callees of a symbol, so the model sees how
        code is *used*, not just how it is defined.

        Args:
            version_id: The snapshot to read.
            symbol_ids: The symbols of interest.
            types: Restrict to these edge kinds.
            limit: Maximum rows.

        Returns:
            The touching edges as :class:`EdgeRow` tuples.

        """
        wanted = list(dict.fromkeys(symbol_ids))
        if not wanted:
            return []
        stmt = select(
            Relationship.id,
            Relationship.source_symbol_id,
            Relationship.target_symbol_id,
            Relationship.target_name,
            Relationship.target_module,
            Relationship.type,
            Relationship.resolved,
            Relationship.confidence,
            Relationship.line,
        ).where(
            Relationship.repository_version_id == version_id,
            or_(
                Relationship.source_symbol_id.in_(wanted),
                Relationship.target_symbol_id.in_(wanted),
            ),
        )
        edge_types = _coerce_relationship_types(types)
        if edge_types:
            stmt = stmt.where(Relationship.type.in_(edge_types))
        if limit is not None:
            stmt = stmt.limit(int(limit))
        return [EdgeRow(*row) for row in self.db.execute(stmt).all()]


def _parse_path(raw: Any) -> list[uuid.UUID]:
    """Turn the CTE's ``"uuid>uuid>uuid"`` text column back into UUIDs.

    Malformed segments are skipped rather than raising: a traversal result is
    still useful without one hop of provenance, and a hard failure here would
    take down the whole impact analysis.
    """
    if not raw:
        return []
    parsed: list[uuid.UUID] = []
    for part in str(raw).split(PATH_SEPARATOR):
        token = part.strip()
        if not token:
            continue
        try:
            parsed.append(uuid.UUID(token))
        except ValueError:
            continue
    return parsed


def _coerce_relationship_type(value: Any) -> RelationshipType:
    """Coerce an edge-type string or enum member into :class:`RelationshipType`."""
    if isinstance(value, RelationshipType):
        return value
    try:
        return RelationshipType(str(value).strip().casefold())
    except (ValueError, AttributeError):
        return RelationshipType.USES


def _coerce_relationship_types(
    values: Sequence[RelationshipType | str] | None,
) -> list[RelationshipType]:
    """Coerce a sequence of edge-type filters, dropping anything unknown."""
    if not values:
        return []
    coerced: list[RelationshipType] = []
    for value in values:
        if isinstance(value, RelationshipType):
            coerced.append(value)
            continue
        try:
            coerced.append(RelationshipType(str(value).strip().casefold()))
        except ValueError:
            logger.debug("graph_unknown_relationship_type_filter", value=str(value))
    return coerced
