from __future__ import annotations

# Call-site resolution: textual callee -> concrete symbol, with a confidence.
#
# Precision beats recall here. A wrong edge poisons impact analysis (and therefore the
# risk score and the PR review), while a missing edge only costs a little recall. Every
# strategy therefore either proves its target or declines, and the confidence it carries
# is fixed by `STRATEGY_CONFIDENCE` below rather than invented per call site.
#
# Strategies, tried in this order (first match wins):
#
#   1.00 local             the same file declares the callee, in scope — nested function
#                          scope first, then the enclosing class, then module level.
#   0.95 imported-name     the file imports the callee by name from a file we resolved,
#                          and that file declares/exports it (barrel re-exports followed).
#   0.90 self-method       the receiver is `self`/`this`/`super` and the enclosing class
#                          (or a base class reachable inside the repository) declares it.
#   0.88 receiver-class    the receiver names a class we resolved and that class declares
#                          the member (a static / class-method call).
#   0.85 module-attr       the receiver is an imported module alias and the target module
#                          exports the callee.
#   0.80 instantiation     the resolved target is a class rather than a function — the
#                          call constructs it. Any higher-confidence strategy is capped
#                          to this value when its target turns out to be class-like.
#   0.75 inferred-receiver the receiver is a local variable whose class is known from an
#                          intra-file assignment (`svc = UserService()`), annotation or
#                          constructor-injection parameter. Never cross-file inference.
#   0.60 unique-global     exactly one symbol with that bare name exists repository-wide.
#   0.60 heuristic         a guess we can justify but not prove (a default export matched
#                          by file position rather than by name).
#   0.35 ambiguous         several candidates: no target is chosen. The candidate node ids
#                          travel in `Resolution.strategy` so the graph can record an
#                          unresolved edge that still names what it might have hit.
#   0.00 external          the callee resolves to an import we classified as external
#                          (stdlib or a package) — deliberately not a repository edge.
#   0.00 unresolved        nothing matched.
#
# `models.Resolution` documents a smaller strategy vocabulary; `STRATEGY_ALIASES` maps
# every strategy above onto it for consumers that want the fixed set.
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from ..languages import normalize_path
from ..models import ParsedCall, ParsedFile, ParsedImport, ParsedSymbol, Resolution, node_id
from .import_resolver import ImportResolver
from .symbol_index import (
    CALLABLE_SYMBOL_TYPES,
    CLASS_LIKE_SYMBOL_TYPES,
    SymbolIndex,
    bare_name,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AMBIGUOUS_PREFIX",
    "MAX_AMBIGUOUS_CANDIDATES",
    "STRATEGY_ALIASES",
    "STRATEGY_CONFIDENCE",
    "CallResolver",
    "ResolverStats",
    "canonical_strategy",
    "format_ambiguous",
    "parse_ambiguous",
    "strategy_key",
]

#: Confidence attached to every strategy this module can emit. Single source of truth:
#: nothing in the resolver invents a confidence value, it only looks one up here.
STRATEGY_CONFIDENCE: dict[str, float] = {
    "local": 1.0,
    "imported-name": 0.95,
    "self-method": 0.9,
    "receiver-class": 0.88,
    "module-attr": 0.85,
    "instantiation": 0.8,
    "inferred-receiver": 0.75,
    "unique-global": 0.6,
    "heuristic": 0.6,
    "ambiguous": 0.35,
    "external": 0.0,
    "unresolved": 0.0,
}

#: Mapping onto the strategy vocabulary documented by ``models.Resolution``, for
#: consumers (the graph builder, the API) that prefer the smaller fixed set.
STRATEGY_ALIASES: dict[str, str] = {
    "local": "same_file",
    "imported-name": "import_alias",
    "self-method": "exact",
    "receiver-class": "exact",
    "module-attr": "import_alias",
    "instantiation": "exact",
    "inferred-receiver": "heuristic",
    "unique-global": "unique_name",
    "heuristic": "heuristic",
    "ambiguous": "heuristic",
    "external": "unresolved",
    "unresolved": "unresolved",
}

#: Prefix of the encoded ambiguous strategy string.
AMBIGUOUS_PREFIX = "ambiguous"

#: How many candidate node ids an ambiguous resolution carries.
MAX_AMBIGUOUS_CANDIDATES = 5

#: Confidence at which a class-like target is recorded (a constructor call).
_INSTANTIATION_CONFIDENCE = STRATEGY_CONFIDENCE["instantiation"]

#: Receiver expressions that mean "the current instance".
_SELF_NAMES: frozenset[str] = frozenset({"self", "this", "cls", "super"})

_PYTHON_LANGUAGES: frozenset[str] = frozenset({"python"})

#: Symbol types a ``CALLS`` edge may point at.
_TARGET_TYPES: frozenset[str] = (
    CALLABLE_SYMBOL_TYPES | CLASS_LIKE_SYMBOL_TYPES | frozenset({"variable", "constant"})
)

_MAX_INHERITANCE_DEPTH = 8
_MAX_REEXPORT_DEPTH = 2
_MAX_SOURCE_LINES = 20_000
_MAX_SOURCE_LINE_LENGTH = 400

_IDENTIFIER_CHAIN_RE = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
_TRAILING_IDENTIFIER_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*$")

# -- intra-file receiver typing -------------------------------------------------------

_PY_CONSTRUCTOR_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s*(?::\s*(?P<annotation>[^=]+?)\s*)?=\s*(?:await\s+)?"
    r"([A-Za-z_][\w.]*)\s*\("
)
_PY_ANNOTATION_RE = re.compile(r"(?<![\w.\"'])([A-Za-z_][\w.]*)\s*:\s*([A-Z][A-Za-z0-9_.\[\]]*)")
_JS_CONSTRUCTOR_RE = re.compile(
    r"^\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*[^=]+?\s*)?=\s*(?:await\s+)?"
    r"new\s+([A-Za-z_$][\w$.]*)\s*\("
)
_JS_MEMBER_CONSTRUCTOR_RE = re.compile(
    r"^\s*(this\.[A-Za-z_$][\w$]*)\s*=\s*(?:await\s+)?new\s+([A-Za-z_$][\w$.]*)\s*\("
)
_JS_ANNOTATION_RE = re.compile(
    r"^\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*:\s*([A-Z][\w$.]*)"
)
_TS_INJECTED_PARAM_RE = re.compile(
    r"(?:private|public|protected)\s+(?:readonly\s+)?([A-Za-z_$][\w$]*)\s*:\s*([A-Z][\w$.]*)"
)
_GENERIC_WRAPPER_RE = re.compile(
    r"^(?:Optional|Annotated|Final|ClassVar|Awaitable|Coroutine)\[([A-Za-z_][\w.]*)"
)
_SIMPLE_TYPE_RE = re.compile(r"^[A-Za-z_$][\w$.]*$")


# ---------------------------------------------------------------------------
# Strategy helpers
# ---------------------------------------------------------------------------


def format_ambiguous(candidates: Iterable[str]) -> str:
    """Encode candidate node ids into an ``ambiguous`` strategy string.

    The graph records the edge as unresolved, but keeping the candidates on the
    resolution lets a reviewer (or a later LLM pass) see what the call *might* have hit.
    """
    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    shown = unique[:MAX_AMBIGUOUS_CANDIDATES]
    if not shown:
        return AMBIGUOUS_PREFIX
    return f"{AMBIGUOUS_PREFIX}:{len(unique)}:{'|'.join(shown)}"


def parse_ambiguous(strategy: str) -> list[str]:
    """Return the candidate node ids encoded in an ambiguous strategy string."""
    if not strategy.startswith(AMBIGUOUS_PREFIX + ":"):
        return []
    parts = strategy.split(":", 2)
    if len(parts) < 3:
        return []
    return [candidate for candidate in parts[2].split("|") if candidate]


def strategy_key(strategy: str) -> str:
    """Normalise a strategy string to its bare name (drops the ambiguous payload)."""
    if strategy.startswith(AMBIGUOUS_PREFIX):
        return AMBIGUOUS_PREFIX
    return strategy


def canonical_strategy(strategy: str) -> str:
    """Map a strategy onto the ``models.Resolution`` vocabulary."""
    return STRATEGY_ALIASES.get(strategy_key(strategy), "heuristic")


# ---------------------------------------------------------------------------
# Per-file import environment
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _ImportEnv:
    """What names a file's import statements bring into scope.

    Attributes:
        named: local binding -> ``(import, name as written in the source module)``.
        modules: local binding -> the import that binds a whole module/namespace.
    """

    named: dict[str, tuple[ParsedImport, str]] = field(default_factory=dict)
    modules: dict[str, ParsedImport] = field(default_factory=dict)

    def binding_import(self, binding: str) -> ParsedImport | None:
        """Return the import that introduced ``binding``, whatever its shape."""
        module = self.modules.get(binding)
        if module is not None:
            return module
        entry = self.named.get(binding)
        return entry[0] if entry is not None else None


def _build_env(parsed: ParsedFile) -> _ImportEnv:
    """Derive the import environment of a parsed file."""
    env = _ImportEnv()
    for imp in parsed.imports:
        module = (imp.module or "").strip()
        names = list(imp.names or ())
        for raw_name, alias in names:
            name = (raw_name or "").strip()
            binding = (alias or name).strip()
            if not binding:
                continue
            if name in ("*", "**"):
                env.modules.setdefault(binding, imp)
                continue
            env.named.setdefault(binding, (imp, name))

        alias = (imp.alias or "").strip()
        if alias:
            env.modules.setdefault(alias, imp)
            if not names:
                # `import x as y` (Python) and `import y from "x"` (JS default) collapse
                # to the same shape in ParsedImport; register both readings.
                env.named.setdefault(alias, (imp, "default"))
        elif not names and module and not module.startswith("."):
            top = module.split(".", 1)[0].strip()
            if top:
                env.modules.setdefault(top, imp)
            env.modules.setdefault(module, imp)
    return env


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ResolverStats:
    """Counters describing one `resolve_all` pass.

    ``resolution_rate`` is a headline quality metric for the whole product: it is logged
    on every indexing run and stored on the repository version.
    """

    total: int = 0
    resolved: int = 0
    unresolved: int = 0
    external: int = 0
    ambiguous: int = 0
    duplicate_keys: int = 0
    confidence_sum: float = 0.0
    by_strategy: dict[str, int] = field(default_factory=dict)

    def record(self, resolution: Resolution) -> None:
        """Fold one resolution into the counters."""
        key = strategy_key(resolution.strategy)
        self.total += 1
        self.by_strategy[key] = self.by_strategy.get(key, 0) + 1
        if resolution.resolved:
            self.resolved += 1
            self.confidence_sum += resolution.confidence
        else:
            self.unresolved += 1
        if key == "external":
            self.external += 1
        elif key == AMBIGUOUS_PREFIX:
            self.ambiguous += 1

    @property
    def resolution_rate(self) -> float:
        """Fraction of call sites that were resolved to a concrete symbol."""
        return self.resolved / self.total if self.total else 0.0

    @property
    def mean_confidence(self) -> float:
        """Mean confidence across resolved call sites."""
        return self.confidence_sum / self.resolved if self.resolved else 0.0

    def as_dict(self) -> dict[str, int | float]:
        """Return a JSON-serialisable view (suitable for ``pr_analyses.signals``)."""
        data: dict[str, int | float] = {
            "total": self.total,
            "resolved": self.resolved,
            "unresolved": self.unresolved,
            "external": self.external,
            "ambiguous": self.ambiguous,
            "duplicate_keys": self.duplicate_keys,
            "resolution_rate": round(self.resolution_rate, 4),
            "mean_confidence": round(self.mean_confidence, 4),
        }
        for name, count in sorted(self.by_strategy.items()):
            data[f"strategy_{name}"] = count
        return data


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------


class CallResolver:
    """Resolves call sites to the symbols they invoke.

    Args:
        index: The repository :class:`~codelens_analyzer.resolver.symbol_index.SymbolIndex`.
        import_resolver: Resolves the module specifiers the call sites depend on.
        files: Repo-relative path -> parsed file. An iterable of
            :class:`~codelens_analyzer.models.ParsedFile` is also accepted.
        sources: Optional path -> source text. When supplied, a cheap line-based scan
            builds the intra-file "variable -> class" map that powers the
            ``inferred-receiver`` strategy. The text is only ever pattern-matched; the
            analyzer never executes repository code.
        max_inheritance_depth: How far ``self``-method lookup walks the EXTENDS chain.
    """

    __slots__ = (
        "_bases",
        "_env_cache",
        "_max_inheritance_depth",
        "_sources",
        "_var_types",
        "files",
        "import_resolver",
        "index",
    )

    def __init__(
        self,
        index: SymbolIndex,
        import_resolver: ImportResolver,
        files: Mapping[str, ParsedFile] | Iterable[ParsedFile],
        *,
        sources: Mapping[str, str | bytes] | None = None,
        max_inheritance_depth: int = _MAX_INHERITANCE_DEPTH,
    ) -> None:
        self.index = index
        self.import_resolver = import_resolver
        self.files: dict[str, ParsedFile] = _as_file_map(files)
        self._env_cache: dict[str, _ImportEnv] = {}
        self._bases: dict[str, dict[str, list[str]]] = {}
        self._var_types: dict[str, dict[str, str]] = {}
        self._sources: dict[str, str] = {}
        self._max_inheritance_depth = max(1, int(max_inheritance_depth))
        for path, text in (sources or {}).items():
            self.add_source(path, text)

    # -- sources ----------------------------------------------------------

    def add_source(self, path: str, source: str | bytes) -> None:
        """Register the source text of a file for intra-file receiver typing."""
        normalized = normalize_path(path)
        if isinstance(source, bytes):
            text = source.decode("utf-8", "replace")
        else:
            text = source
        self._sources[normalized] = text
        self._var_types.pop(normalized, None)

    def learn_assignments(self, path: str, source: str | bytes) -> int:
        """Register a source text and return how many variable types were learned."""
        self.add_source(path, source)
        return len(self._variable_types(normalize_path(path)))

    # -- public API -------------------------------------------------------

    def resolve(self, call: ParsedCall, from_path: str, language: str) -> Resolution:
        """Resolve one call site.

        Returns:
            A :class:`~codelens_analyzer.models.Resolution`. Never ``None`` and never
            raises: an unresolvable call comes back as
            ``Resolution.unresolved(strategy=...)`` with the strategy explaining why.
        """
        path = normalize_path(from_path)
        try:
            return self._resolve(call, path, language)
        except Exception as exc:  # pragma: no cover - defensive: never abort a scan
            logger.warning("call resolution failed for %r in %s: %s", call.callee, path, exc)
            return Resolution.unresolved("unresolved")

    def resolve_all(
        self, files: Iterable[ParsedFile] | None = None
    ) -> tuple[dict[str, Resolution], ResolverStats]:
        """Resolve every call site in ``files`` (all known files when omitted).

        Returns:
            ``(resolutions, stats)`` where the dictionary is keyed by
            ``"{from_path}::{enclosing or '<module>'}::{callee}::{line}"``. When two call
            sites collide on that key the more confident resolution is kept and the
            collision is counted in ``stats.duplicate_keys``.
        """
        parsed_files = list(files) if files is not None else list(self.files.values())
        resolutions: dict[str, Resolution] = {}
        duplicates = 0

        for parsed in parsed_files:
            path = normalize_path(parsed.path)
            for call in parsed.calls:
                resolution = self.resolve(call, path, parsed.language)
                enclosing = (call.enclosing_qualified_name or "").strip() or "<module>"
                key = f"{path}::{enclosing}::{call.callee}::{call.line}"
                existing = resolutions.get(key)
                if existing is None:
                    resolutions[key] = resolution
                    continue
                duplicates += 1
                if resolution.confidence > existing.confidence:
                    resolutions[key] = resolution

        stats = ResolverStats(duplicate_keys=duplicates)
        for resolution in resolutions.values():
            stats.record(resolution)

        logger.info(
            "call resolution: %d/%d resolved (%.1f%%), mean confidence %.2f, "
            "%d external, %d ambiguous across %d files",
            stats.resolved,
            stats.total,
            stats.resolution_rate * 100.0,
            stats.mean_confidence,
            stats.external,
            stats.ambiguous,
            len(parsed_files),
        )
        return resolutions, stats

    # -- resolution pipeline ----------------------------------------------

    def _resolve(self, call: ParsedCall, path: str, language: str) -> Resolution:
        """Run the ordered strategies for one call site."""
        name, receiver, has_receiver = _split_call(call)
        if not name:
            return Resolution.unresolved("unresolved")
        enclosing = (call.enclosing_qualified_name or "").strip() or None

        precise = self._resolve_precise(path, language, name, receiver, has_receiver, enclosing)
        if precise is not None:
            return precise

        if self._is_external_reference(path, language, name, receiver):
            return Resolution.unresolved("external")

        return self._resolve_by_name(name)

    def _resolve_precise(
        self,
        path: str,
        language: str,
        name: str,
        receiver: str | None,
        has_receiver: bool,
        enclosing: str | None,
    ) -> Resolution | None:
        """Try every strategy that can *prove* its target. ``None`` when none can."""
        env = self._env(path)

        if not has_receiver:
            symbol = self._lookup_in_scope(path, name, enclosing)
            if symbol is not None:
                return self._finalize(path, symbol, "local")
            return self._resolve_imported_name(path, language, env, name)

        if receiver is None:
            return None  # a computed receiver such as `factory().run()`

        parts = [part for part in receiver.split(".") if part]
        root = parts[0] if parts else ""

        if root in _SELF_NAMES:
            if len(parts) == 1:
                return self._resolve_self_method(path, name, enclosing, from_super=root == "super")
            return self._resolve_inferred_receiver(path, language, env, receiver, name)

        hit = self._resolve_receiver_class(path, language, env, receiver, name)
        if hit is not None:
            return hit
        hit = self._resolve_module_attr(path, language, env, receiver, name)
        if hit is not None:
            return hit
        return self._resolve_inferred_receiver(path, language, env, receiver, name)

    def _resolve_by_name(self, name: str) -> Resolution:
        """Last resort: a repository-wide bare-name lookup."""
        candidates = self.index.candidates(name)
        if not candidates:
            return Resolution.unresolved("unresolved")
        if len(candidates) == 1 and self._is_target(candidates[0][1]):
            return self._finalize(candidates[0][0], candidates[0][1], "unique-global")

        callable_hits = [pair for pair in candidates if self._is_target(pair[1])]
        if len(callable_hits) == 1:
            return self._finalize(callable_hits[0][0], callable_hits[0][1], "unique-global")
        if not callable_hits:
            return Resolution.unresolved("unresolved")

        ranked = sorted(callable_hits, key=lambda pair: (pair[0], pair[1].qualified_name))
        strategy = format_ambiguous(
            node_id(file_path, symbol.qualified_name) for file_path, symbol in ranked
        )
        return Resolution(
            target_qualified_name=None,
            target_path=None,
            confidence=STRATEGY_CONFIDENCE[AMBIGUOUS_PREFIX],
            strategy=strategy,
        )

    # -- strategy: local ---------------------------------------------------

    def _lookup_in_scope(self, path: str, name: str, enclosing: str | None) -> ParsedSymbol | None:
        """Find ``name`` declared in ``path``, nearest scope first."""
        scopes: list[str] = []
        if enclosing:
            scopes.append(f"{enclosing}.{name}")
            enclosing_class = self._enclosing_class(path, enclosing)
            if enclosing_class:
                scopes.append(f"{enclosing_class}.{name}")
        scopes.append(name)

        for qualified in scopes:
            symbol = self.index.lookup(path, qualified)
            if symbol is not None and self._is_target(symbol):
                return symbol
        return None

    def _enclosing_class(self, path: str, enclosing: str) -> str | None:
        """Return the innermost class-like scope containing ``enclosing``."""
        parts = enclosing.split(".")
        for size in range(len(parts), 0, -1):
            candidate = ".".join(parts[:size])
            symbol = self.index.lookup(path, candidate)
            if symbol is not None and symbol.symbol_type in CLASS_LIKE_SYMBOL_TYPES:
                return candidate
        return None

    # -- strategy: imported-name -------------------------------------------

    def _resolve_imported_name(
        self, path: str, language: str, env: _ImportEnv, name: str
    ) -> Resolution | None:
        """Resolve a bare callee that the file imported by name."""
        entry = env.named.get(name)
        if entry is None:
            return None
        imp, original = entry
        target = self.import_resolver.resolve_detailed(imp, path, language).target_path
        if not target:
            return None

        symbol = self._lookup_member(target, original, language)
        if symbol is not None:
            return self._finalize(target, symbol, "imported-name")

        if original in ("default", "*"):
            fallback = self._default_export(target, name)
            if fallback is not None:
                return self._finalize(target, fallback, "heuristic")

        hop = self._follow_reexport(target, original, language, _MAX_REEXPORT_DEPTH)
        if hop is not None:
            return self._finalize(hop[0], hop[1], "imported-name")
        return None

    def _lookup_member(self, target: str, name: str, language: str) -> ParsedSymbol | None:
        """Return the member ``target`` exposes as ``name``, if it is callable."""
        symbol = self.index.lookup_exported(target, name)
        if symbol is None and language in _PYTHON_LANGUAGES:
            # Python has no export keyword: a module-level declaration is importable
            # whether or not the parser flagged it as exported.
            symbol = self.index.lookup(target, name)
        if symbol is not None and self._is_target(symbol):
            return symbol
        return None

    def _default_export(self, target: str, binding: str) -> ParsedSymbol | None:
        """Guess the default export of ``target`` (JS/TS files have no name for it)."""
        exports = self.index.exports(target)
        named = exports.get(binding)
        if named is not None and self._is_target(named):
            return named
        usable = [symbol for symbol in exports.values() if self._is_target(symbol)]
        unique = {symbol.qualified_name: symbol for symbol in usable}
        if len(unique) == 1:
            return next(iter(unique.values()))
        return None

    def _follow_reexport(
        self, target: str, name: str, language: str, depth: int
    ) -> tuple[str, ParsedSymbol] | None:
        """Follow ``__init__.py`` / ``index.ts`` barrels that re-export ``name``."""
        if depth <= 0:
            return None
        parsed = self.files.get(target)
        if parsed is None:
            return None
        entry = self._env(target).named.get(name)
        if entry is None:
            return None
        imp, original = entry
        hop = self.import_resolver.resolve_detailed(imp, target, parsed.language).target_path
        if not hop or hop == target:
            return None
        symbol = self._lookup_member(hop, original, parsed.language or language)
        if symbol is not None:
            return hop, symbol
        return self._follow_reexport(hop, original, language, depth - 1)

    # -- strategy: self-method ---------------------------------------------

    def _resolve_self_method(
        self, path: str, name: str, enclosing: str | None, *, from_super: bool
    ) -> Resolution | None:
        """Resolve ``self.method()`` against the enclosing class and its bases."""
        if not enclosing:
            return None
        enclosing_class = self._enclosing_class(path, enclosing)
        if not enclosing_class:
            return None
        found = self._member_in_hierarchy(path, enclosing_class, name, skip_own=from_super)
        if found is None:
            return None
        return self._finalize(found[0], found[1], "self-method")

    def _member_in_hierarchy(
        self, path: str, class_name: str, member: str, *, skip_own: bool = False
    ) -> tuple[str, ParsedSymbol] | None:
        """Breadth-first search for ``member`` in a class and its in-repository bases."""
        queue: list[tuple[str, str, int]] = [(path, class_name, 0)]
        visited: set[tuple[str, str]] = set()

        while queue:
            current_path, current_class, depth = queue.pop(0)
            key = (current_path, current_class)
            if key in visited or depth > self._max_inheritance_depth:
                continue
            visited.add(key)

            if not (skip_own and depth == 0):
                symbol = self.index.method_of(current_path, current_class, member)
                if symbol is not None and self._is_target(symbol):
                    return current_path, symbol

            for base in self._base_names(current_path, current_class):
                resolved = self._resolve_class_expression(
                    current_path, base, allow_unique=True
                )
                if resolved is not None:
                    queue.append((resolved[0], resolved[1], depth + 1))
        return None

    def _base_names(self, path: str, class_name: str) -> list[str]:
        """Return the declared base names of a class in one file."""
        table = self._bases.get(path)
        if table is None:
            table = {}
            parsed = self.files.get(path)
            for edge in parsed.inheritance if parsed is not None else ():
                base = (edge.base_name or "").strip()
                if base:
                    table.setdefault(edge.child_qualified_name, []).append(base)
            self._bases[path] = table
        return table.get(class_name, [])

    # -- strategy: receiver-class / module-attr ----------------------------

    def _resolve_receiver_class(
        self, path: str, language: str, env: _ImportEnv, receiver: str, name: str
    ) -> Resolution | None:
        """Resolve ``SomeClass.method()`` where the receiver names a class."""
        resolved = self._resolve_class_expression(
            path, receiver, allow_unique=False, language=language, env=env
        )
        if resolved is None:
            return None
        target_path, class_name, origin = resolved
        found = self._member_in_hierarchy(target_path, class_name, name)
        if found is None:
            return None
        strategy = "local" if origin == "local" and found[0] == path else "receiver-class"
        return self._finalize(found[0], found[1], strategy)

    def _resolve_module_attr(
        self, path: str, language: str, env: _ImportEnv, receiver: str, name: str
    ) -> Resolution | None:
        """Resolve ``module.callee()`` where the receiver is an imported module alias."""
        found = self._lookup_module_member(path, language, env, receiver, name)
        if found is None:
            return None
        return self._finalize(found[0], found[1], "module-attr")

    def _lookup_module_member(
        self, path: str, language: str, env: _ImportEnv, receiver: str, member: str
    ) -> tuple[str, ParsedSymbol] | None:
        """Find ``member`` inside the module the receiver expression names."""
        parts = [part for part in receiver.split(".") if part]
        if not parts:
            return None

        for size in range(len(parts), 0, -1):
            binding = ".".join(parts[:size])
            remainder = parts[size:]
            module_path, remainder = self._module_file(path, language, env, binding, remainder)
            if module_path is None:
                continue
            target = self._descend_modules(module_path, remainder)
            if target is None:
                continue
            symbol = self._lookup_member(target, member, language)
            if symbol is not None:
                return target, symbol
        return None

    def _module_file(
        self,
        path: str,
        language: str,
        env: _ImportEnv,
        binding: str,
        remainder: list[str],
    ) -> tuple[str | None, list[str]]:
        """Return the file a module binding points at, plus the unconsumed attributes."""
        imp = env.modules.get(binding)
        if imp is not None:
            module_parts = [part for part in (imp.module or "").split(".") if part]
            if not imp.alias and module_parts and module_parts[0] == binding:
                # `import a.b.c` binds `a`; the receiver spells out `a.b.c`.
                tail = module_parts[1:]
                if tail:
                    if remainder[: len(tail)] == tail:
                        remainder = remainder[len(tail) :]
                    else:
                        return None, remainder
            resolved = self.import_resolver.resolve_detailed(imp, path, language)
            return resolved.target_path, remainder

        entry = env.named.get(binding)
        if entry is None:
            return None, remainder
        imp, original = entry
        module_target = self.import_resolver.resolve_detailed(imp, path, language).target_path
        submodule = self.import_resolver.resolve_name(imp, original, path, language)
        if submodule is None or not submodule.target_path:
            return None, remainder
        if submodule.target_path == module_target:
            # `from pkg import helper` where helper is a symbol, not a submodule.
            return None, remainder
        return submodule.target_path, remainder

    def _descend_modules(self, target: str, parts: list[str]) -> str | None:
        """Walk ``pkg.sub.sub`` attribute chains down into Python package files."""
        current = target
        for part in parts:
            if not current.endswith(("__init__.py", "__init__.pyi")):
                return None
            package_dir = current.rsplit("/", 1)[0] if "/" in current else ""
            nxt: str | None = None
            for suffix in (".py", "/__init__.py", ".pyi", "/__init__.pyi"):
                candidate = f"{package_dir}/{part}{suffix}" if package_dir else f"{part}{suffix}"
                if self.import_resolver.has_file(candidate):
                    nxt = candidate
                    break
            if nxt is None:
                return None
            current = nxt
        return current

    def _resolve_class_expression(
        self,
        path: str,
        expression: str,
        *,
        allow_unique: bool,
        language: str | None = None,
        env: _ImportEnv | None = None,
    ) -> tuple[str, str, str] | None:
        """Resolve a dotted class expression to ``(file, qualified_name, origin)``.

        ``origin`` is ``"local"``, ``"imported"`` or ``"unique"`` — the caller uses it to
        pick the strategy (and therefore the confidence) it reports.
        """
        expression = expression.strip()
        if not expression or not _IDENTIFIER_CHAIN_RE.match(expression):
            return None

        symbol = self.index.lookup(path, expression)
        if symbol is not None and symbol.symbol_type in CLASS_LIKE_SYMBOL_TYPES:
            return path, expression, "local"

        parsed = self.files.get(path)
        resolved_language = language or (parsed.language if parsed is not None else "")
        environment = env if env is not None else self._env(path)

        if "." not in expression:
            entry = environment.named.get(expression)
            if entry is not None:
                imp, original = entry
                target = self.import_resolver.resolve_detailed(
                    imp, path, resolved_language
                ).target_path
                if target:
                    imported = self.index.lookup_exported(target, original)
                    if imported is None and resolved_language in _PYTHON_LANGUAGES:
                        imported = self.index.lookup(target, original)
                    if imported is not None and imported.symbol_type in CLASS_LIKE_SYMBOL_TYPES:
                        return target, imported.qualified_name, "imported"
        else:
            head, _, last = expression.rpartition(".")
            found = self._lookup_module_member(path, resolved_language, environment, head, last)
            if found is not None and found[1].symbol_type in CLASS_LIKE_SYMBOL_TYPES:
                return found[0], found[1].qualified_name, "imported"

        if allow_unique:
            unique = self.index.unique_class(bare_name(expression))
            if unique is not None:
                return unique[0], unique[1].qualified_name, "unique"
        return None

    # -- strategy: inferred-receiver ---------------------------------------

    def _resolve_inferred_receiver(
        self, path: str, language: str, env: _ImportEnv, receiver: str, name: str
    ) -> Resolution | None:
        """Resolve ``svc.method()`` using the intra-file variable -> class map."""
        types = self._variable_types(path)
        class_expression = types.get(receiver)
        if class_expression is None:
            return None
        resolved = self._resolve_class_expression(
            path, class_expression, allow_unique=True, language=language, env=env
        )
        if resolved is None:
            return None
        found = self._member_in_hierarchy(resolved[0], resolved[1], name)
        if found is None:
            return None
        return self._finalize(found[0], found[1], "inferred-receiver")

    def _variable_types(self, path: str) -> dict[str, str]:
        """Return (and cache) the ``variable expression -> class expression`` map."""
        cached = self._var_types.get(path)
        if cached is not None:
            return cached

        parsed = self.files.get(path)
        language = parsed.language if parsed is not None else ""
        mapping: dict[str, str] = {}
        conflicting: set[str] = set()

        def offer(variable: str, class_expression: str) -> None:
            cleaned = _clean_type_expression(class_expression)
            if not variable or not cleaned or variable == cleaned:
                return
            if variable in conflicting:
                return
            previous = mapping.get(variable)
            if previous is not None and previous != cleaned:
                # Two different types for one name: refuse to guess.
                conflicting.add(variable)
                mapping.pop(variable, None)
                return
            mapping[variable] = cleaned

        source = self._sources.get(path)
        if source:
            for variable, class_expression in _scan_assignments(source, language):
                offer(variable, class_expression)

        for symbol in self.index.by_file.get(path, ()):
            if symbol.symbol_type in ("variable", "constant", "property") and symbol.return_type:
                offer(symbol.name, symbol.return_type)

        self._var_types[path] = mapping
        return mapping

    # -- shared helpers ----------------------------------------------------

    def _env(self, path: str) -> _ImportEnv:
        """Return (and cache) the import environment of a file."""
        cached = self._env_cache.get(path)
        if cached is not None:
            return cached
        parsed = self.files.get(path)
        env = _build_env(parsed) if parsed is not None else _ImportEnv()
        self._env_cache[path] = env
        return env

    def _is_external_reference(
        self, path: str, language: str, name: str, receiver: str | None
    ) -> bool:
        """True when the callee (or its receiver) comes from an external module."""
        binding = receiver.split(".", 1)[0] if receiver else name
        if not binding or binding in _SELF_NAMES:
            return False
        imp = self._env(path).binding_import(binding)
        if imp is None:
            return False
        return self.import_resolver.is_external(imp, path, language)

    @staticmethod
    def _is_target(symbol: ParsedSymbol) -> bool:
        """True when a symbol may sit on the target side of a CALLS edge."""
        return symbol.symbol_type in _TARGET_TYPES

    @staticmethod
    def _finalize(path: str, symbol: ParsedSymbol, strategy: str) -> Resolution:
        """Build the resolution, downgrading class targets to ``instantiation``."""
        confidence = STRATEGY_CONFIDENCE.get(strategy, 0.5)
        if symbol.symbol_type in CLASS_LIKE_SYMBOL_TYPES and confidence > _INSTANTIATION_CONFIDENCE:
            strategy = "instantiation"
            confidence = _INSTANTIATION_CONFIDENCE
        return Resolution(
            target_qualified_name=symbol.qualified_name,
            target_path=path,
            confidence=confidence,
            strategy=strategy,
        )


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _as_file_map(
    files: Mapping[str, ParsedFile] | Iterable[ParsedFile],
) -> dict[str, ParsedFile]:
    """Normalise the ``files`` argument into a path -> ParsedFile mapping."""
    if isinstance(files, Mapping):
        return {normalize_path(path): parsed for path, parsed in files.items()}
    return {normalize_path(parsed.path): parsed for parsed in files}


def _clean_expression(text: str | None) -> tuple[str, bool]:
    """Normalise a callee/receiver expression.

    Returns ``(expression, is_simple)``: optional chaining and TypeScript's non-null
    assertion are erased, and ``is_simple`` says whether what is left is a plain dotted
    identifier chain (anything else — a call, an index, a literal — cannot be resolved).
    """
    if not text:
        return "", False
    cleaned = text.strip().replace("?.", ".").replace("!", "")
    cleaned = cleaned.strip()
    return cleaned, bool(_IDENTIFIER_CHAIN_RE.match(cleaned))


def _split_call(call: ParsedCall) -> tuple[str, str | None, bool]:
    """Split a call site into ``(callee name, receiver, has_receiver)``.

    Parsers differ: some put the whole dotted expression in ``callee``, some split it
    across ``callee`` and ``receiver``. Both shapes are accepted. ``has_receiver`` stays
    ``True`` with ``receiver=None`` when the receiver exists but is a computed expression
    such as ``factory().run()``, so the caller knows not to treat the callee as a bare
    function name.
    """
    callee_text, callee_simple = _clean_expression(call.callee)
    receiver_text, receiver_simple = _clean_expression(call.receiver)
    has_receiver = bool((call.receiver or "").strip()) or bool(call.is_method)

    if callee_simple and "." in callee_text:
        head, _, tail = callee_text.rpartition(".")
        name = tail
        if not receiver_text:
            receiver_text, receiver_simple = head, True
            has_receiver = True
    elif callee_simple:
        name = callee_text
    else:
        match = _TRAILING_IDENTIFIER_RE.search(callee_text)
        name = match.group(1) if match else ""

    if receiver_text and receiver_text.rstrip("()") == "super":
        receiver_text, receiver_simple = "super", True

    receiver = receiver_text if (receiver_text and receiver_simple) else None
    if receiver is not None:
        has_receiver = True
    return name, receiver, has_receiver


def _clean_type_expression(text: str) -> str:
    """Reduce an annotation to a bare dotted class name, or ``""`` when unusable."""
    cleaned = text.strip().strip("'\"").strip()
    if not cleaned:
        return ""
    if cleaned.endswith("()"):
        cleaned = cleaned[:-2].strip()
    wrapper = _GENERIC_WRAPPER_RE.match(cleaned)
    if wrapper:
        cleaned = wrapper.group(1)
    elif "<" in cleaned:
        cleaned = cleaned.split("<", 1)[0].strip()
    if not _SIMPLE_TYPE_RE.match(cleaned):
        return ""
    if cleaned in ("None", "True", "False", "self", "this", "super"):
        return ""
    return cleaned


def _scan_assignments(source: str, language: str) -> list[tuple[str, str]]:
    """Extract ``(variable expression, class expression)`` pairs from source text.

    A deliberately shallow, line-oriented scan: constructor calls, variable annotations
    and TypeScript constructor-injection parameters. It is pattern matching only — no
    code from the analysed repository is ever executed — and everything it produces is
    verified against the symbol index before it can influence a resolution.
    """
    pairs: list[tuple[str, str]] = []
    is_python = language in _PYTHON_LANGUAGES

    for index, line in enumerate(source.splitlines()):
        if index >= _MAX_SOURCE_LINES:
            break
        if not line or len(line) > _MAX_SOURCE_LINE_LENGTH:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "*", "/*")):
            continue

        if is_python:
            match = _PY_CONSTRUCTOR_RE.match(line)
            if match:
                annotation = match.group("annotation")
                called = match.group(3)
                if annotation:
                    pairs.append((match.group(1), annotation))
                elif _looks_like_constructor(called):
                    pairs.append((match.group(1), called))
            for annotated in _PY_ANNOTATION_RE.finditer(line):
                pairs.append((annotated.group(1), annotated.group(2)))
            continue

        # An explicit annotation always beats the constructor on the same line, otherwise
        # `const svc: IUserService = new UserService()` would look like a type conflict.
        annotated_js = _JS_ANNOTATION_RE.match(line)
        if annotated_js:
            pairs.append((annotated_js.group(1), annotated_js.group(2)))
        else:
            match = _JS_CONSTRUCTOR_RE.match(line)
            if match:
                pairs.append((match.group(1), match.group(2)))
        member = _JS_MEMBER_CONSTRUCTOR_RE.match(line)
        if member:
            pairs.append((member.group(1), member.group(2)))
        for injected in _TS_INJECTED_PARAM_RE.finditer(line):
            pairs.append((injected.group(1), injected.group(2)))
            pairs.append((f"this.{injected.group(1)}", injected.group(2)))
    return pairs


def _looks_like_constructor(callee: str) -> bool:
    """True when a Python callee follows the ``ClassName(...)`` naming convention."""
    last = callee.rsplit(".", 1)[-1]
    return bool(last) and last[0].isupper()
