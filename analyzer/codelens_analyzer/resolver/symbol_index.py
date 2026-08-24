from __future__ import annotations

# Repository-wide symbol index.
#
# The index is the lookup substrate every resolution strategy is built on: it turns the
# flat `list[ParsedFile]` produced by the parsers into the handful of dictionaries the
# import and call resolvers need, all of them O(1).
#
# Two conventions are load bearing:
#
#   * a *qualified name* is file-local ("DraftService.calculate"); global identity is the
#     pair ``(file_path, qualified_name)``, rendered as ``models.node_id``;
#   * a *bare name* is the last dotted segment ("calculate") and is deliberately
#     ambiguous — `candidates()` returns every declaration that carries it, and
#     `unique_candidate()` is the only sanctioned way to act on a bare name.
#
# The index never raises on malformed input: symbols with empty names are skipped and
# counted, because a single broken parse must not abort a repository scan.
import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator

from ..languages import normalize_path
from ..models import ParsedFile, ParsedSymbol

logger = logging.getLogger(__name__)

__all__ = [
    "CALLABLE_SYMBOL_TYPES",
    "CLASS_LIKE_SYMBOL_TYPES",
    "VALUE_SYMBOL_TYPES",
    "SymbolIndex",
    "bare_name",
    "parent_scope",
]

#: Symbol types that behave like a class: they own members and can be instantiated or
#: extended. ``type_alias`` is included because TypeScript code frequently extends one.
CLASS_LIKE_SYMBOL_TYPES: frozenset[str] = frozenset(
    {"class", "interface", "enum", "type_alias"}
)

#: Symbol types that can appear on the target side of a ``CALLS`` edge.
CALLABLE_SYMBOL_TYPES: frozenset[str] = frozenset({"function", "method", "api_endpoint"})

#: Symbol types that hold a value rather than behaviour. They are indexed (a call can
#: legitimately target a callable stored in a constant) but never win a tie-break.
VALUE_SYMBOL_TYPES: frozenset[str] = frozenset({"variable", "constant", "property"})

#: Tie-break weight used when two declarations in one file share an exported name.
#: Higher wins; ties keep the declaration seen first, so the result is deterministic.
_EXPORT_PRECEDENCE: dict[str, int] = {
    "class": 40,
    "interface": 38,
    "enum": 36,
    "function": 34,
    "api_endpoint": 33,
    "type_alias": 30,
    "method": 20,
    "property": 18,
    "constant": 12,
    "variable": 10,
    "module": 5,
}

_DEFAULT_PRECEDENCE = 15


def bare_name(qualified_name: str) -> str:
    """Return the last segment of a qualified name.

    Handles both the dotted Python form (``"Service.run"`` -> ``"run"``) and the
    slash/dot mixture JavaScript and TypeScript parsers may emit
    (``"components/Card.render"`` -> ``"render"``).
    """
    tail = qualified_name.rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[-1]


def parent_scope(qualified_name: str) -> str | None:
    """Return the enclosing scope of a qualified name, or ``None`` at module level.

    ``"Service.run"`` -> ``"Service"``; ``"run"`` -> ``None``.
    """
    if "." not in qualified_name:
        return None
    head = qualified_name.rsplit(".", 1)[0]
    return head or None


class SymbolIndex:
    """Every declaration in a repository, indexed for constant-time resolution.

    Attributes:
        by_file: Repo-relative path -> declarations in that file, in parse order.
        by_qualified: ``(file_path, qualified_name)`` -> declaration. Global identity.
        by_name: Bare name -> ``[(file_path, symbol), ...]`` across the whole repository.
        exported_by_file: File -> exported (module-level) name -> declaration.
        classes_by_name: Bare name -> class-like declarations, same shape as ``by_name``.
        functions_by_name: Bare name -> callable declarations, same shape as ``by_name``.

    The name-keyed dictionaries are ``defaultdict(list)`` instances, so read them with
    ``.get(name, ())`` rather than ``[name]`` — or, better, use the accessor methods,
    which add the defensive behaviour (missing keys, ambiguity handling, member lookup).
    """

    __slots__ = (
        "_class_members",
        "_duplicate_qualified",
        "_member_by_name",
        "_skipped_symbols",
        "by_file",
        "by_name",
        "by_qualified",
        "classes_by_name",
        "exported_by_file",
        "functions_by_name",
    )

    def __init__(self, files: Iterable[ParsedFile] | None = None) -> None:
        """Build an index over ``files`` (an empty index when ``files`` is ``None``)."""
        self.by_file: dict[str, list[ParsedSymbol]] = {}
        self.by_qualified: dict[tuple[str, str], ParsedSymbol] = {}
        self.by_name: dict[str, list[tuple[str, ParsedSymbol]]] = defaultdict(list)
        self.exported_by_file: dict[str, dict[str, ParsedSymbol]] = {}
        self.classes_by_name: dict[str, list[tuple[str, ParsedSymbol]]] = defaultdict(list)
        self.functions_by_name: dict[str, list[tuple[str, ParsedSymbol]]] = defaultdict(list)
        self._class_members: dict[tuple[str, str], list[ParsedSymbol]] = defaultdict(list)
        self._member_by_name: dict[tuple[str, str, str], ParsedSymbol] = {}
        self._duplicate_qualified = 0
        self._skipped_symbols = 0

        for parsed in files or ():
            self.add_file(parsed)

    # -- construction -----------------------------------------------------

    def add_file(self, parsed: ParsedFile) -> None:
        """Index one parsed file. Re-indexing the same path replaces its entries."""
        path = normalize_path(parsed.path)
        if path in self.by_file:
            self.remove_file(path)

        symbols: list[ParsedSymbol] = []
        exported: dict[str, ParsedSymbol] = {}
        self.by_file[path] = symbols
        self.exported_by_file[path] = exported

        for symbol in parsed.symbols:
            if not isinstance(symbol, ParsedSymbol):  # defensive: tolerate bad input
                self._skipped_symbols += 1
                continue
            qualified = (symbol.qualified_name or symbol.name or "").strip()
            if not qualified:
                self._skipped_symbols += 1
                continue

            symbols.append(symbol)
            key = (path, qualified)
            if key in self.by_qualified:
                self._duplicate_qualified += 1
                if not self._outranks(symbol, self.by_qualified[key]):
                    continue
            self.by_qualified[key] = symbol

            name = (symbol.name or bare_name(qualified)).strip()
            if name:
                self.by_name[name].append((path, symbol))
                if symbol.symbol_type in CLASS_LIKE_SYMBOL_TYPES:
                    self.classes_by_name[name].append((path, symbol))
                elif symbol.symbol_type in CALLABLE_SYMBOL_TYPES:
                    self.functions_by_name[name].append((path, symbol))

            self._index_membership(path, symbol, qualified)
            self._index_export(exported, symbol, qualified, name)

    def remove_file(self, file_path: str) -> None:
        """Drop every entry belonging to ``file_path``. Unknown paths are ignored."""
        path = normalize_path(file_path)
        symbols = self.by_file.pop(path, None)
        if symbols is None:
            return
        self.exported_by_file.pop(path, None)

        for symbol in symbols:
            qualified = symbol.qualified_name or symbol.name
            self.by_qualified.pop((path, qualified), None)
            name = symbol.name or bare_name(qualified)
            for bucket in (self.by_name, self.classes_by_name, self.functions_by_name):
                entries = bucket.get(name)
                if not entries:
                    continue
                remaining = [pair for pair in entries if pair[0] != path]
                if remaining:
                    bucket[name] = remaining
                else:
                    bucket.pop(name, None)

        for member_key in [key for key in self._class_members if key[0] == path]:
            del self._class_members[member_key]
        for name_key in [key for key in self._member_by_name if key[0] == path]:
            del self._member_by_name[name_key]

    def _index_membership(self, path: str, symbol: ParsedSymbol, qualified: str) -> None:
        """Record ``symbol`` as a member of its enclosing class-like scope, if any."""
        parent = (symbol.parent_qualified_name or "").strip() or parent_scope(qualified)
        if not parent:
            return
        self._class_members[(path, parent)].append(symbol)
        member = (symbol.name or bare_name(qualified)).strip()
        if member:
            self._member_by_name.setdefault((path, parent, member), symbol)

    def _index_export(
        self,
        exported: dict[str, ParsedSymbol],
        symbol: ParsedSymbol,
        qualified: str,
        name: str,
    ) -> None:
        """Record a module-level declaration under every name it can be imported by."""
        if not symbol.is_exported:
            return
        if (symbol.parent_qualified_name or "").strip():
            return
        if parent_scope(qualified) is not None:
            return
        keys = (name, qualified) if qualified != name else (name,)
        for key in keys:
            if not key:
                continue
            current = exported.get(key)
            if current is None or self._outranks(symbol, current):
                exported[key] = symbol

    @staticmethod
    def _outranks(candidate: ParsedSymbol, incumbent: ParsedSymbol) -> bool:
        """True when ``candidate`` is a better representative of a name than ``incumbent``."""
        new = _EXPORT_PRECEDENCE.get(candidate.symbol_type, _DEFAULT_PRECEDENCE)
        old = _EXPORT_PRECEDENCE.get(incumbent.symbol_type, _DEFAULT_PRECEDENCE)
        return new > old

    # -- lookup -----------------------------------------------------------

    def lookup(self, file_path: str, qualified_name: str) -> ParsedSymbol | None:
        """Return the declaration of ``qualified_name`` inside ``file_path``."""
        if not qualified_name:
            return None
        return self.by_qualified.get((normalize_path(file_path), qualified_name))

    def lookup_exported(self, file_path: str, name: str) -> ParsedSymbol | None:
        """Return the module-level declaration ``file_path`` exports as ``name``."""
        if not name:
            return None
        return self.exported_by_file.get(normalize_path(file_path), {}).get(name)

    def exports(self, file_path: str) -> dict[str, ParsedSymbol]:
        """Return the export table of ``file_path`` (empty dict when unknown)."""
        return self.exported_by_file.get(normalize_path(file_path), {})

    def candidates(self, name: str) -> list[tuple[str, ParsedSymbol]]:
        """Return every ``(file_path, symbol)`` declaring the bare ``name``."""
        if not name:
            return []
        return list(self.by_name.get(name, ()))

    def unique_candidate(self, name: str) -> tuple[str, ParsedSymbol] | None:
        """Return the only declaration of ``name`` in the repository, or ``None``.

        ``None`` is returned both when nothing matches and when several declarations
        match — the caller must never guess between them.
        """
        entries = self.by_name.get(name)
        if entries is None or len(entries) != 1:
            return None
        return entries[0]

    def unique_class(self, name: str) -> tuple[str, ParsedSymbol] | None:
        """Return the only class-like declaration of ``name``, or ``None``."""
        entries = self.classes_by_name.get(name)
        if entries is None or len(entries) != 1:
            return None
        return entries[0]

    def unique_function(self, name: str) -> tuple[str, ParsedSymbol] | None:
        """Return the only callable declaration of ``name``, or ``None``."""
        entries = self.functions_by_name.get(name)
        if entries is None or len(entries) != 1:
            return None
        return entries[0]

    def methods_of(self, file_path: str, class_name: str) -> list[ParsedSymbol]:
        """Return the members declared directly inside ``class_name`` in ``file_path``.

        Membership comes from :attr:`ParsedSymbol.parent_qualified_name` when the parser
        set it, and from the dotted qualified name otherwise, so both parser styles work.
        """
        if not class_name:
            return []
        return list(self._class_members.get((normalize_path(file_path), class_name), ()))

    def method_of(self, file_path: str, class_name: str, member: str) -> ParsedSymbol | None:
        """Return one named member of a class, or ``None``."""
        if not class_name or not member:
            return None
        return self._member_by_name.get((normalize_path(file_path), class_name, member))

    def is_class(self, file_path: str, qualified_name: str) -> bool:
        """True when ``qualified_name`` names a class-like declaration in ``file_path``."""
        symbol = self.lookup(file_path, qualified_name)
        return symbol is not None and symbol.symbol_type in CLASS_LIKE_SYMBOL_TYPES

    def files(self) -> list[str]:
        """Return every indexed file path."""
        return list(self.by_file)

    def iter_symbols(self) -> Iterator[tuple[str, ParsedSymbol]]:
        """Yield ``(file_path, symbol)`` for every indexed declaration."""
        for path, symbols in self.by_file.items():
            for symbol in symbols:
                yield path, symbol

    # -- reporting --------------------------------------------------------

    def stats(self) -> dict[str, int | float]:
        """Return counters describing the index (surfaced on indexing jobs)."""
        symbol_count = sum(len(symbols) for symbols in self.by_file.values())
        exported = sum(len(names) for names in self.exported_by_file.values())
        ambiguous = sum(1 for entries in self.by_name.values() if len(entries) > 1)
        unique_names = len(self.by_name)
        methods = sum(len(members) for members in self._class_members.values())
        return {
            "files": len(self.by_file),
            "symbols": symbol_count,
            "exported_symbols": exported,
            "unique_names": unique_names,
            "ambiguous_names": ambiguous,
            "ambiguous_name_ratio": (ambiguous / unique_names) if unique_names else 0.0,
            "classes": sum(len(entries) for entries in self.classes_by_name.values()),
            "functions": sum(len(entries) for entries in self.functions_by_name.values()),
            "class_members": methods,
            "duplicate_qualified_names": self._duplicate_qualified,
            "skipped_symbols": self._skipped_symbols,
        }

    def __len__(self) -> int:
        """Number of indexed declarations."""
        return sum(len(symbols) for symbols in self.by_file.values())

    def __contains__(self, key: object) -> bool:
        """Support ``(file_path, qualified_name) in index``."""
        if isinstance(key, tuple) and len(key) == 2:
            return (normalize_path(str(key[0])), str(key[1])) in self.by_qualified
        return False

    def __repr__(self) -> str:
        """Compact developer representation."""
        return f"SymbolIndex(files={len(self.by_file)}, symbols={len(self)})"
