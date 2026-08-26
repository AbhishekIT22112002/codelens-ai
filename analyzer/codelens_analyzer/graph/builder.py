from __future__ import annotations

# Dependency-graph construction — the heart of CodeLens' deterministic intelligence.
#
# `build_graph` turns a list of `ParsedFile`s (plus, optionally, the resolver's
# `Resolution` map) into a `DependencyGraph`. Everything the risk engine, the impact
# analyser and the API answer with is derived from the graph this module produces.
#
# Edges always point FROM the dependent TO the dependency — see the convention block at
# the top of `graph/model.py`. Relationship types emitted here:
#
#   defines     file    -> every symbol it declares; class -> its nested members
#   imports     file    -> imported file, and file -> imported symbol when the imported
#                          name resolves to a declaration
#   calls       enclosing symbol (or the file, for module-level code) -> callee symbol
#   extends     subclass -> superclass          (from ParsedInheritance.kind)
#   implements  class    -> interface
#   exposes     endpoint node -> its handler symbol
#   uses        symbol  -> a named reference that could only be matched heuristically
#   tests       test symbol -> code under test  (via `add_test_edges`)
#
# Nothing is ever dropped: a target that cannot be resolved becomes an
# `external::<module_or_name>` node and the edge is stored with `resolved=False`,
# `confidence` from the resolver and `attrs["target_name"]` holding the raw text (which
# the backend persists in `relationships.target_name`).
#
# ---------------------------------------------------------------------------
# Resolution keys
# ---------------------------------------------------------------------------
#
# `resolutions` is keyed by strings produced by `call_key` / `import_key` /
# `inheritance_key` below — import those from the resolver rather than formatting keys by
# hand. Lookup is tolerant: the most specific key is tried first and progressively looser
# ones afterwards (line dropped, then enclosing scope dropped), so a resolver that keys
# calls without a line number still integrates cleanly.
#
# ---------------------------------------------------------------------------
# Standalone mode
# ---------------------------------------------------------------------------
#
# `build_graph(files)` with no resolutions must still produce a useful graph, so this
# module carries a deliberately small built-in resolver: exact same-file matches, import
# bindings collected from the import pass, module-path lookup (dotted Python modules and
# relative JS/TS specifiers) and finally a repository-wide unique-short-name match, which
# is emitted as a low-confidence `uses` edge rather than a fabricated `calls` edge.
import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

from ..languages import normalize_path
from ..models import (
    ParsedCall,
    ParsedEndpoint,
    ParsedFile,
    ParsedImport,
    ParsedInheritance,
    ParsedSymbol,
    Resolution,
    TestLink,
    file_node_id,
    node_id,
)
from .model import (
    DependencyGraph,
    GraphEdge,
    GraphNode,
    external_node_id,
)

logger = logging.getLogger(__name__)

__all__ = [
    "IGNORED_EXTERNAL_CALLEES",
    "SOURCE_EXTENSIONS",
    "add_test_edges",
    "build_graph",
    "build_graph_from_records",
    "call_key",
    "import_key",
    "inheritance_key",
]

#: File extensions whose stem participates in module-path resolution.
SOURCE_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".pyi",
    ".pyw",
    ".tsx",
    ".ts",
    ".mts",
    ".cts",
    ".jsx",
    ".js",
    ".mjs",
    ".cjs",
)

#: Base names that make a directory importable as a package/module by its directory name.
_PACKAGE_STEMS: frozenset[str] = frozenset({"__init__", "index", "mod"})

#: Callees that are never worth an `external::` node. Filtered only at the very last step
#: of the resolution ladder, so a repository symbol named ``print`` still gets an edge.
IGNORED_EXTERNAL_CALLEES: frozenset[str] = frozenset(
    {
        # Python builtins
        "abs",
        "all",
        "any",
        "bool",
        "bytes",
        "callable",
        "chr",
        "dict",
        "dir",
        "enumerate",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "hasattr",
        "hash",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "map",
        "max",
        "min",
        "next",
        "object",
        "ord",
        "print",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
        # JavaScript / TypeScript globals and ubiquitous host calls
        "Array",
        "Boolean",
        "Number",
        "Object",
        "String",
        "Symbol",
        "Promise",
        "Error",
        "Map",
        "Set",
        "WeakMap",
        "WeakSet",
        "Date",
        "RegExp",
        "JSON",
        "Math",
        "parseInt",
        "parseFloat",
        "isNaN",
        "encodeURIComponent",
        "decodeURIComponent",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
        "structuredClone",
        "console.log",
        "console.warn",
        "console.error",
        "console.info",
        "console.debug",
        "JSON.parse",
        "JSON.stringify",
        "Object.keys",
        "Object.values",
        "Object.entries",
        "Object.assign",
        "Array.isArray",
        "Array.from",
        "Promise.all",
        "Promise.resolve",
        "Promise.reject",
    }
)

# Confidence assigned by the built-in fallback resolver. Anything the real resolver
# produces overrides these, because its Resolution is consulted first.
_CONF_DEFINES = 1.0
_CONF_RELATIVE_IMPORT = 0.85
_CONF_MODULE_IMPORT = 0.7
_CONF_IMPORTED_SYMBOL = 0.8
_CONF_SAME_FILE_CALL = 0.6
_CONF_IMPORT_BINDING = 0.65
_CONF_IMPORT_MODULE_CALL = 0.5
_CONF_UNIQUE_NAME = 0.4
_CONF_INHERITANCE_HEURISTIC = 0.5
_CONF_UNRESOLVED = 0.0

#: Cap on how many imported names of a single statement get their own symbol-level edge.
_MAX_IMPORTED_NAMES = 64


# ---------------------------------------------------------------------------
# Resolution keys
# ---------------------------------------------------------------------------


def call_key(file_path: str, call: ParsedCall) -> str:
    """Return the canonical ``resolutions`` key for one call site.

    Format: ``"call::{file_path}::{enclosing_qualified_name}::{callee}::{line}"``.
    """
    enclosing = call.enclosing_qualified_name or ""
    return f"call::{file_path}::{enclosing}::{call.callee}::{call.line}"


def import_key(file_path: str, imported: ParsedImport, name: str | None = None) -> str:
    """Return the canonical ``resolutions`` key for an import.

    Format: ``"import::{file_path}::{module}::{name}::{line}"``. ``name`` is the specific
    imported symbol (``from a import b`` -> ``"b"``); pass ``None`` for the module itself.
    """
    return f"import::{file_path}::{imported.module}::{name or ''}::{imported.line}"


def inheritance_key(file_path: str, inheritance: ParsedInheritance) -> str:
    """Return the canonical ``resolutions`` key for a base-class reference.

    Format: ``"extends::{file_path}::{child_qualified_name}::{base_name}"``.
    """
    child = inheritance.child_qualified_name
    return f"extends::{file_path}::{child}::{inheritance.base_name}"


def _call_key_candidates(file_path: str, call: ParsedCall) -> tuple[str, ...]:
    """Return ``resolutions`` keys for a call, most specific first."""
    enclosing = call.enclosing_qualified_name or ""
    return (
        f"call::{file_path}::{enclosing}::{call.callee}::{call.line}",
        f"call::{file_path}::{enclosing}::{call.callee}",
        f"call::{file_path}::{call.callee}::{call.line}",
        f"call::{file_path}::{call.callee}",
        f"{file_path}::{enclosing}::{call.callee}::{call.line}",
        f"{file_path}::{call.callee}::{call.line}",
        f"{file_path}::{call.callee}",
    )


def _import_key_candidates(
    file_path: str, imported: ParsedImport, name: str | None
) -> tuple[str, ...]:
    """Return ``resolutions`` keys for an import, most specific first."""
    label = name or ""
    return (
        f"import::{file_path}::{imported.module}::{label}::{imported.line}",
        f"import::{file_path}::{imported.module}::{label}",
        f"import::{file_path}::{imported.module}::{imported.line}",
        f"import::{file_path}::{imported.module}",
        f"{file_path}::{imported.module}::{label}",
        f"{file_path}::{imported.module}",
    )


def _inheritance_key_candidates(file_path: str, inheritance: ParsedInheritance) -> tuple[str, ...]:
    """Return ``resolutions`` keys for an inheritance reference, most specific first."""
    child = inheritance.child_qualified_name
    return (
        f"extends::{file_path}::{child}::{inheritance.base_name}::{inheritance.line}",
        f"extends::{file_path}::{child}::{inheritance.base_name}",
        f"inherits::{file_path}::{child}::{inheritance.base_name}",
        f"{file_path}::{child}::{inheritance.base_name}",
        f"{file_path}::{inheritance.base_name}",
    )


def _normalize_resolutions(
    resolutions: Mapping[str, Any] | None,
) -> dict[str, Resolution]:
    """Coerce a resolver output mapping into ``{key: Resolution}``.

    Values may be :class:`Resolution` instances or plain dicts; tuple keys are joined
    with ``"::"``. Malformed entries are skipped with a debug log rather than raising.
    """
    if not resolutions:
        return {}
    normalized: dict[str, Resolution] = {}
    for raw_key, raw_value in resolutions.items():
        key = (
            "::".join(str(part) for part in raw_key) if isinstance(raw_key, tuple) else str(raw_key)
        )
        if isinstance(raw_value, Resolution):
            normalized[key] = raw_value
            continue
        if isinstance(raw_value, Mapping):
            try:
                normalized[key] = Resolution(
                    target_qualified_name=raw_value.get("target_qualified_name"),
                    target_path=raw_value.get("target_path"),
                    confidence=float(raw_value.get("confidence", 0.0) or 0.0),
                    strategy=str(raw_value.get("strategy", "unresolved")),
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("ignoring malformed resolution for %s: %s", key, exc)
            continue
        logger.debug("ignoring resolution of unsupported type %s", type(raw_value).__name__)
    return normalized


def _lookup(resolutions: Mapping[str, Resolution], candidates: Iterable[str]) -> Resolution | None:
    """Return the first resolution matching any candidate key, or ``None``."""
    for key in candidates:
        found = resolutions.get(key)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------------------
# Symbol / module index
# ---------------------------------------------------------------------------


def _strip_extension(path: str) -> str:
    """Return ``path`` without its source-file extension."""
    lowered = path.lower()
    for extension in SOURCE_EXTENSIONS:
        if lowered.endswith(extension):
            return path[: -len(extension)]
    return path


def _short_name(name: str) -> str:
    """Return the last dotted/slashed component of a possibly qualified name."""
    tail = name.rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[-1] or name


def _posix_join(base: str, relative: str) -> str:
    """Join two POSIX path fragments, resolving ``.`` and ``..`` segments."""
    parts: list[str] = [part for part in base.split("/") if part not in ("", ".")]
    for part in relative.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


class _SymbolIndex:
    """Lookup tables over every parsed file, used by the built-in fallback resolver."""

    __slots__ = (
        "_by_module",
        "_by_name",
        "_by_stem",
        "_file_names",
        "_file_qnames",
        "files",
    )

    def __init__(self, files: Sequence[ParsedFile]) -> None:
        self.files: dict[str, ParsedFile] = {}
        self._file_qnames: dict[str, dict[str, str]] = {}
        self._file_names: dict[str, dict[str, str]] = {}
        self._by_name: dict[str, set[str]] = {}
        self._by_stem: dict[str, set[str]] = {}
        self._by_module: dict[str, set[str]] = {}
        for parsed in files:
            self._index_file(parsed)

    def _index_file(self, parsed: ParsedFile) -> None:
        """Register one file, its symbols and every module name it answers to."""
        path = parsed.path
        self.files[path] = parsed
        qnames: dict[str, str] = {}
        names: dict[str, str] = {}
        for symbol in parsed.symbols:
            identifier = node_id(path, symbol.qualified_name)
            qnames.setdefault(symbol.qualified_name, identifier)
            names.setdefault(symbol.name, identifier)
            self._by_name.setdefault(symbol.name, set()).add(identifier)
        self._file_qnames[path] = qnames
        self._file_names[path] = names
        for stem in self._stems(path):
            self._by_stem.setdefault(stem, set()).add(path)
        for module in self._module_names(path):
            self._by_module.setdefault(module, set()).add(path)

    @staticmethod
    def _stems(path: str) -> Iterator[str]:
        """Yield the extension-less path forms a relative import may spell."""
        stem = _strip_extension(path)
        yield stem
        head, _, tail = stem.rpartition("/")
        if tail.lower() in _PACKAGE_STEMS and head:
            yield head

    @staticmethod
    def _module_names(path: str) -> Iterator[str]:
        """Yield the dotted module names a Python-style import may spell for ``path``."""
        stem = _strip_extension(path)
        parts = [part for part in stem.split("/") if part]
        if parts and parts[-1].lower() in _PACKAGE_STEMS:
            parts = parts[:-1]
        if not parts:
            return
        for start in range(len(parts)):
            yield ".".join(parts[start:])

    # -- symbol lookups ---------------------------------------------------

    def in_file(self, path: str, name: str) -> str | None:
        """Return the node id of ``name`` inside ``path`` (qualified name, then short)."""
        qnames = self._file_qnames.get(path)
        if not qnames:
            return None
        found = qnames.get(name)
        if found is not None:
            return found
        return self._file_names.get(path, {}).get(_short_name(name))

    def unique_by_name(self, name: str) -> str | None:
        """Return the node id of ``name`` when exactly one symbol repository-wide has it."""
        candidates = self._by_name.get(_short_name(name))
        if candidates and len(candidates) == 1:
            return next(iter(candidates))
        return None

    def has_file(self, path: str) -> bool:
        """True when ``path`` was parsed."""
        return path in self.files

    # -- module lookups ---------------------------------------------------

    def resolve_module(
        self, module: str, from_path: str, *, is_relative: bool, level: int
    ) -> str | None:
        """Best-effort mapping of an import specifier onto a repository file path.

        Handles ``./x`` and ``../x`` specifiers, Python relative imports (``level``) and
        absolute dotted module names, requiring a *unique* match before answering.
        """
        specifier = (module or "").strip()
        relative = is_relative or level > 0 or specifier.startswith(".")
        if relative:
            resolved = self._resolve_relative(specifier, from_path, level)
            if resolved is not None:
                return resolved
        if not specifier:
            return None
        direct = _strip_extension(normalize_path(specifier))
        found = self._unique_stem(direct)
        if found is not None:
            return found
        return self._unique_module(specifier.replace("/", "."))

    def _resolve_relative(self, specifier: str, from_path: str, level: int) -> str | None:
        """Resolve a relative specifier against the importing file's directory."""
        directory = from_path.rpartition("/")[0]
        if specifier.startswith("./") or specifier.startswith("../"):
            return self._unique_stem(_strip_extension(_posix_join(directory, specifier)))
        if level <= 0:
            return None
        parts = [part for part in directory.split("/") if part]
        upwards = max(0, level - 1)
        base_parts = parts[: len(parts) - upwards] if upwards <= len(parts) else []
        tail = [part for part in specifier.lstrip(".").split(".") if part]
        return self._unique_stem("/".join([*base_parts, *tail]))

    def _unique_stem(self, stem: str) -> str | None:
        """Return the single file matching an extension-less path, or ``None``."""
        candidates = self._by_stem.get(stem)
        if candidates and len(candidates) == 1:
            return next(iter(candidates))
        return None

    def _unique_module(self, dotted: str) -> str | None:
        """Return the single file matching a dotted module name, or ``None``."""
        candidates = self._by_module.get(dotted)
        if candidates and len(candidates) == 1:
            return next(iter(candidates))
        return None


# ---------------------------------------------------------------------------
# Node construction
# ---------------------------------------------------------------------------


def _symbol_node(parsed: ParsedFile, symbol: ParsedSymbol) -> GraphNode:
    """Build the graph node for one parsed declaration."""
    attrs: dict[str, Any] = {"end_line": symbol.span.end_line}
    if symbol.is_async:
        attrs["is_async"] = True
    if symbol.parameters:
        attrs["parameter_count"] = len(symbol.parameters)
    if symbol.decorators:
        attrs["decorators"] = list(symbol.decorators)
    if symbol.parent_qualified_name:
        attrs["parent_qualified_name"] = symbol.parent_qualified_name
    return GraphNode(
        id=node_id(parsed.path, symbol.qualified_name),
        kind="symbol",
        name=symbol.name,
        qualified_name=symbol.qualified_name,
        file_path=parsed.path,
        symbol_type=symbol.symbol_type,
        language=symbol.language or parsed.language,
        is_test=bool(symbol.is_test or parsed.is_test),
        is_exported=symbol.is_exported,
        loc=symbol.span.line_count,
        complexity=1,
        line=symbol.span.start_line,
        attrs=attrs,
    )


def _file_node(parsed: ParsedFile) -> GraphNode:
    """Build the graph node for one parsed file."""
    return GraphNode(
        id=file_node_id(parsed.path),
        kind="file",
        name=parsed.path.rsplit("/", 1)[-1],
        qualified_name=parsed.path,
        file_path=parsed.path,
        symbol_type="module",
        language=parsed.language,
        is_test=parsed.is_test,
        is_exported=True,
        loc=parsed.loc,
        complexity=0,
        line=1,
        attrs={
            "symbol_count": len(parsed.symbols),
            "size_bytes": parsed.size_bytes,
            "content_hash": parsed.content_hash,
            "parse_errors": len(parsed.parse_errors),
        },
    )


def _endpoint_node(parsed: ParsedFile, endpoint: ParsedEndpoint) -> GraphNode:
    """Build the graph node representing an exposed HTTP route."""
    label = f"{(endpoint.method or 'ANY').upper()} {endpoint.path}"
    return GraphNode(
        id=node_id(parsed.path, label),
        kind="symbol",
        name=label,
        qualified_name=label,
        file_path=parsed.path,
        symbol_type="api_endpoint",
        language=parsed.language,
        is_test=parsed.is_test,
        is_exported=True,
        loc=1,
        complexity=1,
        line=endpoint.line,
        attrs={
            "framework": endpoint.framework,
            "http_method": (endpoint.method or "ANY").upper(),
            "route": endpoint.path,
            "handler": endpoint.handler_qualified_name,
        },
    )


# ---------------------------------------------------------------------------
# Graph building
# ---------------------------------------------------------------------------


def build_graph(
    files: list[ParsedFile],
    resolutions: dict[str, Resolution] | None = None,
    *,
    include_file_nodes: bool = True,
) -> DependencyGraph:
    """Build the dependency graph for a parsed repository.

    Args:
        files: Every parsed file of one repository version. Files whose parsing failed are
            welcome — they simply contribute a file node and no relationships.
        resolutions: Optional resolver output keyed by :func:`call_key`,
            :func:`import_key` and :func:`inheritance_key`. When omitted, the built-in
            fallback resolver (same-file, import bindings, module paths, unique names) is
            used on its own.
        include_file_nodes: When False the graph contains only symbol and external nodes;
            ``defines`` edges then link parent symbols to their members, and file-level
            ``imports`` edges are skipped because they have no source node.

    Returns:
        A :class:`DependencyGraph` whose edges point from dependent to dependency.
        Identical ``(source, target, type)`` edges are merged, keeping the maximum
        confidence and the first line.

    Note:
        A failure while processing one file is logged and skipped; a malformed file can
        never abort the build of a whole repository.
    """
    graph = DependencyGraph()
    parsed_files = [item for item in (files or []) if isinstance(item, ParsedFile)]
    index = _SymbolIndex(parsed_files)
    resolved = _normalize_resolutions(resolutions)

    for parsed in parsed_files:
        _guard(_add_nodes, parsed.path, graph, parsed, include_file_nodes)

    bindings: dict[str, dict[str, tuple[str, str | None]]] = {}
    for parsed in parsed_files:
        _guard(
            _add_import_edges,
            parsed.path,
            graph,
            parsed,
            index,
            resolved,
            bindings,
            include_file_nodes,
        )
    for parsed in parsed_files:
        _guard(
            _add_call_edges,
            parsed.path,
            graph,
            parsed,
            index,
            resolved,
            bindings,
            include_file_nodes,
        )
    for parsed in parsed_files:
        _guard(_add_inheritance_edges, parsed.path, graph, parsed, index, resolved, bindings)
    for parsed in parsed_files:
        _guard(_add_endpoint_edges, parsed.path, graph, parsed, index, include_file_nodes)

    logger.debug(
        "built dependency graph: %d nodes, %d edges from %d files",
        graph.node_count,
        graph.edge_count,
        len(parsed_files),
    )
    return graph


def _guard(function: Any, path: str, *args: Any) -> None:
    """Run one build step, containing any failure to the file that caused it."""
    try:
        function(*args)
    except Exception:
        logger.exception(
            "graph build step %s failed for %s", getattr(function, "__name__", "?"), path
        )


def _add_nodes(graph: DependencyGraph, parsed: ParsedFile, include_file_nodes: bool) -> None:
    """Add the file node, its symbol nodes and the ``defines`` edges between them."""
    file_id = file_node_id(parsed.path)
    if include_file_nodes:
        graph.add_node(_file_node(parsed))

    qname_to_id: dict[str, str] = {}
    for symbol in parsed.symbols:
        node = graph.add_node(_symbol_node(parsed, symbol))
        qname_to_id.setdefault(symbol.qualified_name, node.id)

    for symbol in parsed.symbols:
        symbol_id = node_id(parsed.path, symbol.qualified_name)
        if include_file_nodes:
            graph.add_edge(
                GraphEdge(
                    source=file_id,
                    target=symbol_id,
                    type="defines",
                    confidence=_CONF_DEFINES,
                    line=symbol.span.start_line,
                    resolved=True,
                    attrs={"strategy": "declaration"},
                )
            )
        parent = symbol.parent_qualified_name
        parent_id = qname_to_id.get(parent) if parent else None
        if parent_id is not None and parent_id != symbol_id:
            graph.add_edge(
                GraphEdge(
                    source=parent_id,
                    target=symbol_id,
                    type="defines",
                    confidence=_CONF_DEFINES,
                    line=symbol.span.start_line,
                    resolved=True,
                    attrs={"strategy": "declaration", "nested": True},
                )
            )


def _add_import_edges(
    graph: DependencyGraph,
    parsed: ParsedFile,
    index: _SymbolIndex,
    resolutions: Mapping[str, Resolution],
    bindings: dict[str, dict[str, tuple[str, str | None]]],
    include_file_nodes: bool,
) -> None:
    """Add ``imports`` edges and record the local name bindings they establish."""
    file_id = file_node_id(parsed.path)
    local_bindings = bindings.setdefault(parsed.path, {})

    for imported in parsed.imports:
        module = imported.module or ""
        module_resolution = _lookup(
            resolutions, _import_key_candidates(parsed.path, imported, None)
        )
        target_path: str | None = None
        confidence = _CONF_UNRESOLVED
        strategy = "unresolved"

        if module_resolution is not None and module_resolution.target_path:
            target_path = module_resolution.target_path
            confidence = module_resolution.confidence
            strategy = module_resolution.strategy
        else:
            fallback = index.resolve_module(
                module,
                parsed.path,
                is_relative=imported.is_relative,
                level=imported.level,
            )
            if fallback is not None:
                target_path = fallback
                relative = imported.is_relative or imported.level > 0
                confidence = _CONF_RELATIVE_IMPORT if relative else _CONF_MODULE_IMPORT
                strategy = "relative_import" if relative else "module_path"

        if target_path is not None:
            _bind_module(local_bindings, imported, target_path)
            if include_file_nodes and target_path != parsed.path:
                graph.add_edge(
                    GraphEdge(
                        source=file_id,
                        target=file_node_id(target_path),
                        type="imports",
                        confidence=confidence,
                        line=imported.line,
                        resolved=True,
                        attrs={
                            "strategy": strategy,
                            "module": module,
                            "type_only": imported.is_type_only,
                        },
                    )
                )
        elif include_file_nodes:
            raw = _external_module_name(module, parsed.path, imported)
            graph.add_edge(
                GraphEdge(
                    source=file_id,
                    target=external_node_id(raw),
                    type="imports",
                    confidence=(
                        module_resolution.confidence
                        if module_resolution is not None
                        else _CONF_UNRESOLVED
                    ),
                    line=imported.line,
                    resolved=False,
                    attrs={
                        "strategy": "unresolved",
                        "target_name": raw,
                        "target_module": module,
                        "type_only": imported.is_type_only,
                    },
                )
            )

        _add_imported_name_edges(
            graph,
            parsed,
            index,
            resolutions,
            local_bindings,
            imported,
            target_path,
            include_file_nodes,
        )


def _bind_module(
    local_bindings: dict[str, tuple[str, str | None]],
    imported: ParsedImport,
    target_path: str,
) -> None:
    """Record ``import x as y`` style bindings so calls through ``y`` can be resolved."""
    module = imported.module or ""
    alias = imported.alias or (module.rsplit(".", 1)[-1] if module else "")
    if alias:
        local_bindings.setdefault(alias, (target_path, None))


def _add_imported_name_edges(
    graph: DependencyGraph,
    parsed: ParsedFile,
    index: _SymbolIndex,
    resolutions: Mapping[str, Resolution],
    local_bindings: dict[str, tuple[str, str | None]],
    imported: ParsedImport,
    target_path: str | None,
    include_file_nodes: bool,
) -> None:
    """Link ``from module import name`` to the concrete declaration when possible."""
    file_id = file_node_id(parsed.path)
    for name, alias in list(imported.names)[:_MAX_IMPORTED_NAMES]:
        if not name or name == "*":
            continue
        resolution = _lookup(resolutions, _import_key_candidates(parsed.path, imported, name))
        symbol_id: str | None = None
        confidence = _CONF_IMPORTED_SYMBOL
        strategy = "imported_name"
        if resolution is not None and resolution.node_id is not None:
            symbol_id = resolution.node_id
            confidence = resolution.confidence
            strategy = resolution.strategy
        elif target_path is not None:
            symbol_id = index.in_file(target_path, name)

        if symbol_id is not None:
            local_bindings.setdefault(alias or name, (target_path or "", symbol_id))
            if include_file_nodes and symbol_id != file_id:
                graph.add_edge(
                    GraphEdge(
                        source=file_id,
                        target=symbol_id,
                        type="imports",
                        confidence=confidence,
                        line=imported.line,
                        resolved=True,
                        attrs={"strategy": strategy, "imported_name": name},
                    )
                )
        elif target_path is not None:
            local_bindings.setdefault(alias or name, (target_path, None))


def _external_module_name(module: str, from_path: str, imported: ParsedImport) -> str:
    """Return the label of the external node an unresolved import points at.

    Relative specifiers are anchored on the importing directory so that ``./utils`` in two
    different packages does not collapse into a single external node.
    """
    specifier = (module or "").strip()
    if not specifier:
        return f"{from_path}:relative-import"
    if imported.is_relative or imported.level > 0 or specifier.startswith("."):
        directory = from_path.rpartition("/")[0]
        if specifier.startswith("./") or specifier.startswith("../"):
            joined = _posix_join(directory, specifier)
            return joined or specifier
        upwards = max(0, imported.level - 1)
        parts = [part for part in directory.split("/") if part]
        base = parts[: len(parts) - upwards] if upwards <= len(parts) else []
        tail = [part for part in specifier.lstrip(".").split(".") if part]
        joined = "/".join([*base, *tail])
        return joined or specifier
    return specifier


def _add_call_edges(
    graph: DependencyGraph,
    parsed: ParsedFile,
    index: _SymbolIndex,
    resolutions: Mapping[str, Resolution],
    bindings: Mapping[str, dict[str, tuple[str, str | None]]],
    include_file_nodes: bool,
) -> None:
    """Add ``calls`` (and heuristic ``uses``) edges for every call site in the file."""
    file_id = file_node_id(parsed.path)
    local_bindings = bindings.get(parsed.path, {})

    for call in parsed.calls:
        callee = (call.callee or "").strip()
        if not callee:
            continue
        source_id = _call_source(graph, parsed, call, file_id, include_file_nodes)
        if source_id is None:
            continue

        target_id, edge_type, confidence, resolved, strategy = _resolve_call(
            parsed, call, callee, index, resolutions, local_bindings
        )
        if target_id is None:
            continue
        if target_id == source_id and edge_type == "calls":
            graph.update_node_attrs(source_id, recursive=True)
        attrs: dict[str, Any] = {"strategy": strategy, "callee": callee}
        if call.receiver:
            attrs["receiver"] = call.receiver
        if not resolved:
            attrs["target_name"] = callee
        graph.add_edge(
            GraphEdge(
                source=source_id,
                target=target_id,
                type=edge_type,
                confidence=confidence,
                line=call.line,
                resolved=resolved,
                attrs=attrs,
            )
        )


def _call_source(
    graph: DependencyGraph,
    parsed: ParsedFile,
    call: ParsedCall,
    file_id: str,
    include_file_nodes: bool,
) -> str | None:
    """Return the node the call originates from (enclosing symbol, else the file)."""
    enclosing = call.enclosing_qualified_name
    if enclosing:
        candidate = node_id(parsed.path, enclosing)
        if graph.has_node(candidate):
            return candidate
    return file_id if include_file_nodes else None


def _resolve_call(
    parsed: ParsedFile,
    call: ParsedCall,
    callee: str,
    index: _SymbolIndex,
    resolutions: Mapping[str, Resolution],
    local_bindings: Mapping[str, tuple[str, str | None]],
) -> tuple[str | None, str, float, bool, str]:
    """Resolve a call target through the ladder documented at the top of this module.

    Returns:
        ``(target_node_id, edge_type, confidence, resolved, strategy)``. ``target_node_id``
        is ``None`` only when the callee is a builtin that is not worth an external node.
    """
    resolution = _lookup(resolutions, _call_key_candidates(parsed.path, call))
    if resolution is not None and resolution.node_id is not None:
        return (resolution.node_id, "calls", resolution.confidence, True, resolution.strategy)

    same_file = index.in_file(parsed.path, callee)
    if same_file is not None:
        return (same_file, "calls", _CONF_SAME_FILE_CALL, True, "same_file")

    through_import = _resolve_through_bindings(callee, index, local_bindings)
    if through_import is not None:
        target_id, confidence, strategy = through_import
        return (target_id, "calls", confidence, True, strategy)

    unique = index.unique_by_name(callee)
    if unique is not None:
        return (unique, "uses", _CONF_UNIQUE_NAME, True, "unique_name")

    if callee in IGNORED_EXTERNAL_CALLEES or _short_name(callee) in IGNORED_EXTERNAL_CALLEES:
        return (None, "calls", _CONF_UNRESOLVED, False, "builtin")

    confidence = resolution.confidence if resolution is not None else _CONF_UNRESOLVED
    return (external_node_id(callee), "calls", confidence, False, "unresolved")


def _resolve_through_bindings(
    callee: str,
    index: _SymbolIndex,
    local_bindings: Mapping[str, tuple[str, str | None]],
) -> tuple[str, float, str] | None:
    """Resolve ``alias.member`` / ``alias`` against the file's import bindings."""
    if not local_bindings:
        return None
    head, _, rest = callee.partition(".")
    binding = local_bindings.get(head)
    if binding is None:
        return None
    target_path, symbol_id = binding
    if not rest:
        if symbol_id is not None:
            return (symbol_id, _CONF_IMPORT_BINDING, "import_alias")
        if target_path and index.has_file(target_path):
            return (file_node_id(target_path), _CONF_IMPORT_MODULE_CALL, "import_module")
        return None
    if target_path and index.has_file(target_path):
        member = index.in_file(target_path, rest) or index.in_file(target_path, callee)
        if member is not None:
            return (member, _CONF_IMPORT_BINDING, "import_member")
        return (file_node_id(target_path), _CONF_IMPORT_MODULE_CALL, "import_module")
    if symbol_id is not None:
        return (symbol_id, _CONF_IMPORT_MODULE_CALL, "import_alias")
    return None


def _add_inheritance_edges(
    graph: DependencyGraph,
    parsed: ParsedFile,
    index: _SymbolIndex,
    resolutions: Mapping[str, Resolution],
    bindings: Mapping[str, dict[str, tuple[str, str | None]]],
) -> None:
    """Add ``extends`` / ``implements`` edges from :class:`ParsedInheritance`."""
    local_bindings = bindings.get(parsed.path, {})
    for inheritance in parsed.inheritance:
        base_name = (inheritance.base_name or "").strip()
        if not base_name:
            continue
        source_id = node_id(parsed.path, inheritance.child_qualified_name)
        if not graph.has_node(source_id):
            logger.debug("inheritance source %s is not a known symbol", source_id)
            continue
        edge_type = inheritance.kind if inheritance.kind in ("extends", "implements") else "extends"

        resolution = _lookup(resolutions, _inheritance_key_candidates(parsed.path, inheritance))
        if resolution is not None and resolution.node_id is not None:
            target_id = resolution.node_id
            confidence = resolution.confidence
            strategy = resolution.strategy
            resolved = True
        else:
            # Keep the nullable result in its own name. Annotating `target_id` here as
            # `str | None` would make that the *declared* type on both branches, so the
            # join would stay nullable even though every path below assigns a str.
            candidate, confidence, strategy = _resolve_base(
                base_name, parsed, index, local_bindings
            )
            resolved = candidate is not None
            if candidate is None:
                target_id = external_node_id(base_name)
                confidence = _CONF_UNRESOLVED
                strategy = "unresolved"
            else:
                target_id = candidate

        if target_id == source_id:
            continue
        attrs: dict[str, Any] = {"strategy": strategy, "base_name": base_name}
        if not resolved:
            attrs["target_name"] = base_name
        graph.add_edge(
            GraphEdge(
                source=source_id,
                target=target_id,
                type=edge_type,
                confidence=confidence,
                line=inheritance.line,
                resolved=resolved,
                attrs=attrs,
            )
        )


def _resolve_base(
    base_name: str,
    parsed: ParsedFile,
    index: _SymbolIndex,
    local_bindings: Mapping[str, tuple[str, str | None]],
) -> tuple[str | None, float, str]:
    """Resolve a base-class name to a repository symbol, else ``(None, 0.0, ...)``."""
    same_file = index.in_file(parsed.path, base_name)
    if same_file is not None:
        return (same_file, _CONF_SAME_FILE_CALL, "same_file")
    through_import = _resolve_through_bindings(base_name, index, local_bindings)
    if through_import is not None:
        target_id, confidence, strategy = through_import
        return (target_id, confidence, strategy)
    unique = index.unique_by_name(base_name)
    if unique is not None:
        return (unique, _CONF_INHERITANCE_HEURISTIC, "unique_name")
    return (None, _CONF_UNRESOLVED, "unresolved")


def _add_endpoint_edges(
    graph: DependencyGraph,
    parsed: ParsedFile,
    index: _SymbolIndex,
    include_file_nodes: bool,
) -> None:
    """Add an ``api_endpoint`` node per route and an ``exposes`` edge to its handler."""
    file_id = file_node_id(parsed.path)
    for endpoint in parsed.endpoints:
        node = graph.add_node(_endpoint_node(parsed, endpoint))
        if include_file_nodes:
            graph.add_edge(
                GraphEdge(
                    source=file_id,
                    target=node.id,
                    type="defines",
                    confidence=_CONF_DEFINES,
                    line=endpoint.line,
                    resolved=True,
                    attrs={"strategy": "declaration"},
                )
            )
        handler = endpoint.handler_qualified_name or ""
        handler_id = index.in_file(parsed.path, handler) if handler else None
        if handler_id is None and handler:
            handler_id = index.unique_by_name(handler)
        resolved = handler_id is not None
        if handler_id is None:
            handler_id = external_node_id(handler or endpoint.path)
        if handler_id == node.id:
            continue
        if resolved:
            graph.update_node_attrs(
                handler_id,
                is_endpoint=True,
                http_method=(endpoint.method or "ANY").upper(),
                route=endpoint.path,
                framework=endpoint.framework,
            )
        graph.add_edge(
            GraphEdge(
                source=node.id,
                target=handler_id,
                type="exposes",
                confidence=1.0 if resolved else _CONF_UNRESOLVED,
                line=endpoint.line,
                resolved=resolved,
                attrs={
                    "strategy": "endpoint" if resolved else "unresolved",
                    "framework": endpoint.framework,
                    **({} if resolved else {"target_name": handler}),
                },
            )
        )


# ---------------------------------------------------------------------------
# Test relationships
# ---------------------------------------------------------------------------


def add_test_edges(graph: DependencyGraph, test_links: Iterable[TestLink]) -> int:
    """Add ``tests`` edges (test symbol -> code under test) to an existing graph.

    Test links come from ``extractors.tests.link_tests_to_targets`` and are applied after
    :func:`build_graph` because they need the whole repository's symbol table. The edge
    direction makes tests *dependents* of the code they cover, so
    ``bfs_dependents(changed_symbol)`` naturally reports the tests that must be re-run.

    Args:
        graph: The graph to extend, in place.
        test_links: Candidate links; unknown targets are skipped rather than invented.

    Returns:
        The number of edges added or merged.
    """
    by_qualified_name: dict[str, list[str]] = {}
    for node in graph.nodes():
        if node.kind == "symbol" and node.qualified_name:
            by_qualified_name.setdefault(node.qualified_name, []).append(node.id)

    def _lookup_symbol(qualified_name: str, path: str) -> str | None:
        if path:
            candidate = node_id(path, qualified_name)
            if graph.has_node(candidate):
                return candidate
        matches = by_qualified_name.get(qualified_name) or []
        return matches[0] if len(matches) == 1 else None

    added = 0
    for link in test_links or ():
        if not isinstance(link, TestLink):
            continue
        source_id = _lookup_symbol(link.test_qualified_name, link.test_path)
        target_id = _lookup_symbol(link.target_qualified_name, "")
        if source_id is None or target_id is None or source_id == target_id:
            logger.debug(
                "skipping unresolvable test link %s -> %s",
                link.test_qualified_name,
                link.target_qualified_name,
            )
            continue
        graph.add_edge(
            GraphEdge(
                source=source_id,
                target=target_id,
                type="tests",
                confidence=link.confidence,
                resolved=True,
                attrs={"strategy": "test_link"},
            )
        )
        added += 1
    return added


# ---------------------------------------------------------------------------
# Rebuilding from persisted rows
# ---------------------------------------------------------------------------


def build_graph_from_records(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> DependencyGraph:
    """Rebuild a :class:`DependencyGraph` from database rows or a stored JSON payload.

    This is the path the REST API uses: ``symbols`` / ``files`` rows become nodes and
    ``relationships`` rows become edges, with no re-parsing and no repository checkout.
    Field names are read liberally (``path``/``file_path``, ``type``/``symbol_type``,
    ``start_line``/``line``, ``source_id``/``source``), and a row whose target is missing
    but which carries ``target_name`` / ``target_module`` is attached to the matching
    ``external::`` node with ``resolved=False``.

    Args:
        nodes: Mappings describing nodes; see :meth:`GraphNode.from_dict`.
        edges: Mappings describing edges; see :meth:`GraphEdge.from_dict`.

    Returns:
        The rebuilt graph. Rows that cannot be interpreted are logged and skipped, so a
        single bad row never fails an API request.
    """
    graph = DependencyGraph()
    for record in nodes or ():
        if not isinstance(record, Mapping):
            logger.debug("skipping node record of type %s", type(record).__name__)
            continue
        try:
            node = GraphNode.from_dict(record)
        except Exception as exc:
            logger.warning("skipping malformed node record: %s", exc)
            continue
        if not node.id:
            logger.debug("skipping node record without an identity: %r", record)
            continue
        graph.add_node(node)

    for record in edges or ():
        if not isinstance(record, Mapping):
            logger.debug("skipping edge record of type %s", type(record).__name__)
            continue
        try:
            edge = GraphEdge.from_dict(record)
        except Exception as exc:
            logger.warning("skipping malformed edge record: %s", exc)
            continue
        if not edge.source or not edge.target:
            logger.debug("skipping edge record without endpoints: %r", record)
            continue
        graph.add_edge(edge)

    logger.debug(
        "rebuilt dependency graph from records: %d nodes, %d edges",
        graph.node_count,
        graph.edge_count,
    )
    return graph
