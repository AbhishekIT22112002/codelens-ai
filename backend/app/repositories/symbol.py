"""Data access for :class:`~app.models.symbol.Symbol` -- the nodes of the graph.

**The join key.** The analyzer knows nothing about the database: it identifies a
symbol by the string ``f"{file_path}::{qualified_name}"`` (see
``codelens_analyzer.models.node_id``), and so do the API's ``GraphNodeRead.id``
and the frontend.  The database identifies the same symbol by a UUID primary
key.  :func:`symbol_node_id` builds that string and
:meth:`SymbolRepo.id_map` returns the ``node id -> symbol id`` mapping, which is
**the** bridge between the two worlds -- the indexer, the impact service and the
retriever all cross it.  The format is duplicated here rather than imported so
that ``app.repositories`` stays importable without the analyzer installed; the
two definitions must stay identical.

**Scale.** A large repository yields 50k-200k symbols per snapshot, so
:meth:`SymbolRepo.bulk_insert` skips the ORM, batches ``executemany`` inserts and
never asks for ``RETURNING``: ids are generated client-side with ``uuid4``
(ADR-0015), which lets the caller wire relationships in the same pass.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import Select, case, func, insert, or_, select
from sqlalchemy.orm import joinedload

from app.core.logging import get_logger
from app.models.enums import Language, SymbolType
from app.models.file import File
from app.models.symbol import Symbol
from app.repositories.base import (
    DEFAULT_BULK_CHUNK_SIZE,
    LIKE_ESCAPE_CHAR,
    BaseRepo,
    chunked,
    escape_like,
)

__all__ = ["NODE_ID_SEPARATOR", "SymbolRepo", "symbol_node_id"]

logger = get_logger(__name__)

#: Separator between the file path and the qualified name in a graph node id.
#: Must match ``codelens_analyzer.models.NODE_ID_SEPARATOR``.
NODE_ID_SEPARATOR = "::"

#: Default cap on :meth:`SymbolRepo.search` results.
DEFAULT_SEARCH_LIMIT = 25
#: Hard cap on :meth:`SymbolRepo.search` results, whatever the caller asks for.
MAX_SEARCH_LIMIT = 200

#: Column defaults applied to every bulk-inserted symbol row.
_SYMBOL_DEFAULTS: dict[str, Any] = {
    "signature": None,
    "start_line": 0,
    "end_line": 0,
    "start_byte": 0,
    "end_byte": 0,
    "parent_symbol_id": None,
    "docstring": None,
    "is_exported": True,
    "is_test": False,
    "is_async": False,
    "decorators": [],
    "parameters": [],
    "return_type": None,
    "body_fingerprint": None,
}


def symbol_node_id(file_path: str, qualified_name: str) -> str:
    """Build the graph node id shared by the analyzer, the API and the frontend.

    Args:
        file_path: Repository-relative path, forward slashes.
        qualified_name: Language-normalised dotted name of the symbol.

    Returns:
        ``"services/draft.py::DraftService.calculate"`` -- the exact string
        produced by ``codelens_analyzer.models.node_id``.

    """
    return f"{file_path}{NODE_ID_SEPARATOR}{qualified_name}"


class SymbolRepo(BaseRepo[Symbol]):
    """Data access for the symbols of a repository version."""

    model = Symbol

    # ----------------------------------------------------------------- writes --

    def bulk_insert(
        self,
        version_id: uuid.UUID,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> int:
        """Insert many symbol rows for one snapshot.

        Built for 50k+ rows: the ORM is bypassed, rows go out in
        ``executemany`` batches of ``chunk_size``, and **no** ``RETURNING``
        clause is used.  Per ADR-0015 the caller generates ``id`` client-side
        (or lets this method do it) and keeps its own ``node id -> uuid`` map, so
        relationships and metrics can be built in the same pass without a second
        round-trip to discover generated keys.

        Every row is normalised: ``repository_version_id`` is forced to
        ``version_id``, ``type`` and ``language`` are coerced to enum members,
        and absent optional columns get their defaults.

        Args:
            version_id: The snapshot these symbols belong to.
            rows: One mapping per symbol.  ``file_id``, ``name`` and
                ``qualified_name`` are required.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The number of rows inserted.

        Raises:
            ValueError: If a row is missing ``file_id``, ``name`` or
                ``qualified_name``.

        """
        prepared = [self._prepare_row(version_id, row) for row in rows]
        if not prepared:
            return 0
        for batch in chunked(prepared, chunk_size):
            self.db.execute(insert(Symbol), list(batch))
        self.db.flush()
        logger.debug(
            "symbols_bulk_inserted",
            repository_version_id=str(version_id),
            count=len(prepared),
        )
        return len(prepared)

    def _prepare_row(self, version_id: uuid.UUID, row: Mapping[str, Any]) -> dict[str, Any]:
        """Normalise one caller-supplied symbol mapping into an insertable row."""
        prepared = {**_SYMBOL_DEFAULTS, **dict(row)}
        if not prepared.get("file_id"):
            raise ValueError("every symbol row must carry a 'file_id'")
        name = str(prepared.get("name") or "").strip()
        qualified_name = str(prepared.get("qualified_name") or "").strip() or name
        if not name:
            raise ValueError("every symbol row must carry a non-empty 'name'")
        prepared["name"] = name
        prepared["qualified_name"] = qualified_name
        prepared["repository_version_id"] = version_id
        prepared.setdefault("id", uuid.uuid4())
        prepared["type"] = _coerce_symbol_type(prepared.get("type"))
        prepared["language"] = _coerce_language(prepared.get("language"))
        return prepared

    # ------------------------------------------------------------------ reads --

    def for_version(self, version_id: uuid.UUID) -> Select[tuple[Symbol]]:
        """Return ``select(Symbol)`` filtered to one snapshot.

        Args:
            version_id: The snapshot to scope to.

        Returns:
            A scoped statement.

        """
        return select(Symbol).where(Symbol.repository_version_id == version_id)

    def by_qualified_name(
        self,
        version_id: uuid.UUID,
        file_path: str,
        qualified_name: str,
    ) -> Symbol | None:
        """Fetch one symbol by the pair that identifies it inside a snapshot.

        ``qualified_name`` alone is not unique -- two files can both define
        ``Config.load`` -- which is exactly why the graph node id carries the
        file path too.

        Args:
            version_id: The snapshot to look in.
            file_path: Repository-relative path of the defining file.
            qualified_name: The symbol's qualified name.

        Returns:
            The symbol, or ``None``.

        """
        path = str(file_path or "").strip()
        qname = str(qualified_name or "").strip()
        if not path or not qname:
            return None
        stmt = (
            select(Symbol)
            .join(File, File.id == Symbol.file_id)
            .where(
                Symbol.repository_version_id == version_id,
                Symbol.qualified_name == qname,
                File.path == path,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def by_node_id(self, version_id: uuid.UUID, node_id: str) -> Symbol | None:
        """Fetch one symbol from its graph node id.

        Args:
            version_id: The snapshot to look in.
            node_id: ``"{file_path}::{qualified_name}"``.

        Returns:
            The symbol, or ``None`` when the id is malformed or unknown.

        """
        path, separator, qualified_name = str(node_id or "").partition(NODE_ID_SEPARATOR)
        if not separator:
            return None
        return self.by_qualified_name(version_id, path, qualified_name)

    def id_map(self, version_id: uuid.UUID) -> dict[str, uuid.UUID]:
        """Return the snapshot's ``node id -> symbol id`` map.

        This is **the join key between the analyzer and the database**: the
        analyzer emits graph nodes and metrics keyed by
        ``f"{file_path}::{qualified_name}"``, and every one of them has to be
        turned into a ``symbols.id`` before it can be persisted or traversed.

        Only three columns are fetched, so building the map for a 200k-symbol
        snapshot stays a single streamed query.

        Args:
            version_id: The snapshot to map.

        Returns:
            ``{"path/to/file.py::Qualified.Name": symbol_id}``.  A duplicate node
            id (possible only if the analyzer emitted one) keeps the first row
            seen and is logged.

        """
        rows = self.db.execute(
            select(File.path, Symbol.qualified_name, Symbol.id)
            .join(File, File.id == Symbol.file_id)
            .where(Symbol.repository_version_id == version_id)
        ).all()
        mapping: dict[str, uuid.UUID] = {}
        duplicates = 0
        for path, qualified_name, symbol_id in rows:
            key = symbol_node_id(str(path), str(qualified_name))
            if key in mapping:
                duplicates += 1
                continue
            mapping[key] = symbol_id
        if duplicates:
            logger.warning(
                "symbol_node_id_collisions",
                repository_version_id=str(version_id),
                duplicates=duplicates,
            )
        return mapping

    def node_id_map(self, version_id: uuid.UUID) -> dict[uuid.UUID, str]:
        """Return the inverse of :meth:`id_map` -- ``symbol id -> node id``.

        Used when rendering a ``GraphResponse``: traversals come back as symbol
        ids and the API has to hand the frontend node id strings.

        Args:
            version_id: The snapshot to map.

        Returns:
            ``{symbol_id: "path/to/file.py::Qualified.Name"}``.

        """
        rows = self.db.execute(
            select(Symbol.id, File.path, Symbol.qualified_name)
            .join(File, File.id == Symbol.file_id)
            .where(Symbol.repository_version_id == version_id)
        ).all()
        return {
            symbol_id: symbol_node_id(str(path), str(qualified_name))
            for symbol_id, path, qualified_name in rows
        }

    def search(
        self,
        version_id: uuid.UUID,
        q: str,
        *,
        types: Sequence[SymbolType | str] | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        file_path: str | None = None,
    ) -> list[Symbol]:
        """Rank symbols of a snapshot against a search term.

        Ranking is deliberately lexical and deterministic, because "where is
        ``calculate_draft``" must return the symbol itself, not something
        semantically adjacent.  Matches are ordered by a five-level rank:

        0. exact ``name`` match
        1. exact ``qualified_name`` match
        2. ``name`` prefix match
        3. ``qualified_name`` prefix match
        4. ``name`` or ``qualified_name`` substring match

        Ties break on the shorter name first, then alphabetically, so
        ``get`` outranks ``get_or_create_thing`` for the query ``"get"``.
        ``LIKE`` metacharacters in ``q`` are escaped, and comparisons run on
        ``lower()`` of both sides so the ranking is case-insensitive on
        PostgreSQL and SQLite alike.

        Args:
            version_id: The snapshot to search.
            q: The search term.  Empty terms return ``[]``.
            types: Restrict to these symbol types.
            limit: Maximum rows (clamped to ``1..200``).
            file_path: Restrict to symbols defined in this file.

        Returns:
            The ranked symbols, best first, with their file eagerly loaded.

        """
        term = str(q or "").strip()
        if not term:
            return []
        capped = min(max(int(limit), 1), MAX_SEARCH_LIMIT)

        lowered = term.casefold()
        escaped = escape_like(lowered)
        prefix_pattern = f"{escaped}%"
        substring_pattern = f"%{escaped}%"

        name_lower = func.lower(Symbol.name)
        qname_lower = func.lower(Symbol.qualified_name)
        rank = case(
            (name_lower == lowered, 0),
            (qname_lower == lowered, 1),
            (name_lower.like(prefix_pattern, escape=LIKE_ESCAPE_CHAR), 2),
            (qname_lower.like(prefix_pattern, escape=LIKE_ESCAPE_CHAR), 3),
            (name_lower.like(substring_pattern, escape=LIKE_ESCAPE_CHAR), 4),
            else_=5,
        )

        stmt = (
            select(Symbol)
            .join(File, File.id == Symbol.file_id)
            .options(joinedload(Symbol.file))
            .where(
                Symbol.repository_version_id == version_id,
                or_(
                    name_lower.like(substring_pattern, escape=LIKE_ESCAPE_CHAR),
                    qname_lower.like(substring_pattern, escape=LIKE_ESCAPE_CHAR),
                ),
            )
        )
        symbol_types = _coerce_symbol_types(types)
        if symbol_types:
            stmt = stmt.where(Symbol.type.in_(symbol_types))
        if file_path:
            stmt = stmt.where(File.path == str(file_path).strip())

        stmt = stmt.order_by(
            rank.asc(),
            func.length(Symbol.name).asc(),
            Symbol.name.asc(),
        ).limit(capped)
        return list(self.db.execute(stmt).scalars().unique().all())

    def get_with_file(self, symbol_id: uuid.UUID) -> Symbol | None:
        """Fetch one symbol with its file (and metrics) already loaded.

        Saves the N+1 the symbol-detail endpoint would otherwise issue while
        rendering ``SymbolDetail``.

        Args:
            symbol_id: The symbol's primary key.

        Returns:
            The symbol with ``file`` and ``metrics`` populated, or ``None``.

        """
        stmt = (
            select(Symbol)
            .options(joinedload(Symbol.file), joinedload(Symbol.metrics))
            .where(Symbol.id == symbol_id)
            .limit(1)
        )
        return self.db.execute(stmt).scalars().unique().first()

    def by_ids(
        self,
        symbol_ids: Iterable[uuid.UUID],
        *,
        version_id: uuid.UUID | None = None,
        with_file: bool = True,
    ) -> list[Symbol]:
        """Fetch many symbols by id in one query.

        The natural companion to a graph traversal, which returns bare ids that
        then have to be turned into nodes.

        Args:
            symbol_ids: Ids to fetch; duplicates are collapsed.
            version_id: Optional snapshot filter, so a stale id from another
                snapshot can never leak into a response.
            with_file: Eagerly load each symbol's file.

        Returns:
            The matching symbols (database order is not guaranteed).

        """
        wanted = list(dict.fromkeys(symbol_ids))
        if not wanted:
            return []
        stmt = select(Symbol).where(Symbol.id.in_(wanted))
        if version_id is not None:
            stmt = stmt.where(Symbol.repository_version_id == version_id)
        if with_file:
            stmt = stmt.options(joinedload(Symbol.file))
        return list(self.db.execute(stmt).scalars().unique().all())

    def for_files(self, version_id: uuid.UUID, paths: Iterable[str]) -> list[Symbol]:
        """Return every symbol defined in the given files of a snapshot.

        Args:
            version_id: The snapshot to look in.
            paths: Repository-relative file paths.

        Returns:
            The symbols, ordered by file path then start line.  Empty when
            ``paths`` is empty.

        """
        wanted = [str(p).strip() for p in paths if str(p).strip()]
        if not wanted:
            return []
        stmt = (
            select(Symbol)
            .join(File, File.id == Symbol.file_id)
            .options(joinedload(Symbol.file))
            .where(
                Symbol.repository_version_id == version_id,
                File.path.in_(wanted),
            )
            .order_by(File.path.asc(), Symbol.start_line.asc())
        )
        return list(self.db.execute(stmt).scalars().unique().all())

    def changed_symbols(
        self,
        version_id: uuid.UUID,
        paths: Iterable[str],
        line_ranges: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
    ) -> list[Symbol]:
        """Return the symbols a diff actually touched.

        A symbol is "touched" when its ``[start_line, end_line]`` span overlaps
        at least one changed line of its file.  This is what turns "12 files
        changed" into "4 functions changed", which is the unit the impact
        traversal and the risk engine work in.

        ``line_ranges`` accepts whatever the diff layer has to hand: a mapping of
        file path to a set/list of individual line numbers (as produced by
        ``DiffAnalysis.changed_lines``), or to a list of ``(start, end)``
        tuples.  Individual line numbers are folded into contiguous ranges first,
        so a 400-line diff becomes a handful of SQL predicates instead of 400.

        Args:
            version_id: The snapshot whose symbols to inspect (normally the head
                snapshot).
            paths: The changed file paths.
            line_ranges: Optional ``{path: lines-or-ranges}``.  When omitted, or
                when a path has no entry, every symbol in that file is returned.
            limit: Optional cap on the number of rows.

        Returns:
            The touched symbols, ordered by file path then start line.

        """
        wanted = [str(p).strip() for p in paths if str(p).strip()]
        if not wanted:
            return []
        ranges = _normalise_line_ranges(line_ranges)

        clauses = []
        for path in wanted:
            path_ranges = ranges.get(path)
            if not path_ranges:
                clauses.append(File.path == path)
                continue
            overlaps = [
                (Symbol.start_line <= int(end)) & (Symbol.end_line >= int(start))
                for start, end in path_ranges
            ]
            clauses.append((File.path == path) & or_(*overlaps))

        stmt = (
            select(Symbol)
            .join(File, File.id == Symbol.file_id)
            .options(joinedload(Symbol.file))
            .where(Symbol.repository_version_id == version_id, or_(*clauses))
            .order_by(File.path.asc(), Symbol.start_line.asc())
        )
        if limit is not None:
            stmt = stmt.limit(int(limit))
        return list(self.db.execute(stmt).scalars().unique().all())

    def endpoints(self, version_id: uuid.UUID) -> list[Symbol]:
        """Return the snapshot's API endpoint symbols.

        Endpoints are the symbols whose breakage is externally visible, so they
        are weighted heavily in blast radius and risk.

        Args:
            version_id: The snapshot to inspect.

        Returns:
            Symbols of type ``API_ENDPOINT``, with their file loaded.

        """
        stmt = (
            select(Symbol)
            .options(joinedload(Symbol.file))
            .where(
                Symbol.repository_version_id == version_id,
                Symbol.type == SymbolType.API_ENDPOINT,
            )
            .order_by(Symbol.qualified_name.asc())
        )
        return list(self.db.execute(stmt).scalars().unique().all())

    def count_for_version(self, version_id: uuid.UUID) -> int:
        """Return how many symbols a snapshot holds.

        Args:
            version_id: The snapshot to count.

        Returns:
            The symbol count.

        """
        stmt = select(func.count(Symbol.id)).where(Symbol.repository_version_id == version_id)
        return int(self.db.execute(stmt).scalar_one() or 0)


def _normalise_line_ranges(
    line_ranges: Mapping[str, Any] | None,
) -> dict[str, list[tuple[int, int]]]:
    """Fold per-file changed lines into a compact list of inclusive ranges.

    Accepts ``{path: {1, 2, 3, 90}}`` or ``{path: [(1, 3), (90, 90)]}`` and always
    returns the latter, merging adjacent numbers so the generated SQL stays small.
    """
    if not line_ranges:
        return {}
    normalised: dict[str, list[tuple[int, int]]] = {}
    for raw_path, raw_value in line_ranges.items():
        path = str(raw_path).strip()
        if not path or raw_value is None:
            continue
        ranges = _fold_ranges(raw_value)
        if ranges:
            normalised[path] = ranges
    return normalised


def _fold_ranges(value: Any) -> list[tuple[int, int]]:
    """Turn a set of line numbers, or a list of pairs, into merged ranges."""
    pairs: list[tuple[int, int]] = []
    singles: list[int] = []
    for item in value:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            start, end = int(item[0]), int(item[1])
            pairs.append((min(start, end), max(start, end)))
        else:
            try:
                singles.append(int(item))
            except (TypeError, ValueError):
                continue
    for line in sorted(set(singles)):
        if pairs and pairs[-1][1] >= line - 1 and pairs[-1][0] <= line:
            pairs[-1] = (pairs[-1][0], max(pairs[-1][1], line))
        else:
            pairs.append((line, line))

    if not pairs:
        return []
    pairs.sort()
    merged: list[tuple[int, int]] = [pairs[0]]
    for start, end in pairs[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end + 1:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _coerce_symbol_type(value: Any) -> SymbolType:
    """Coerce a symbol-type string or enum member into :class:`SymbolType`."""
    if isinstance(value, SymbolType):
        return value
    try:
        return SymbolType(str(value).strip().casefold())
    except (ValueError, AttributeError):
        return SymbolType.FUNCTION


def _coerce_symbol_types(
    values: Sequence[SymbolType | str] | None,
) -> list[SymbolType]:
    """Coerce a sequence of symbol-type filters, dropping anything unknown."""
    if not values:
        return []
    coerced: list[SymbolType] = []
    for value in values:
        if isinstance(value, SymbolType):
            coerced.append(value)
            continue
        try:
            coerced.append(SymbolType(str(value).strip().casefold()))
        except ValueError:
            logger.debug("symbol_search_unknown_type_filter", value=str(value))
    return coerced


def _coerce_language(value: Any) -> Language:
    """Coerce a language string or enum member into :class:`Language`."""
    if isinstance(value, Language):
        return value
    if value is None:
        return Language.UNKNOWN
    try:
        return Language(str(value).strip().casefold())
    except ValueError:
        return Language.UNKNOWN
