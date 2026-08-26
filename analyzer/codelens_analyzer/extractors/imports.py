from __future__ import annotations

# Import normalisation for the CodeLens analyzer.
#
# Parsers emit one `ParsedImport` per *statement* (`from a import b, c` is a single
# object). Every consumer downstream — the import resolver, the call resolver, the test
# linker and the dependency-risk engine — wants one record per *imported name*, plus a
# reliable answer to "which local identifier does this binding introduce?".
#
# `ImportSpec` is that flattened record and `imported_name_map` is the binding table the
# call resolver keys off: seeing `svc.calculate()` it looks up `svc`, finds the spec that
# introduced it and resolves the call to the right module.
#
# Module specifiers are normalised, never rewritten: a relative import keeps its dots and
# its level so the resolver can walk the package tree itself.
import logging
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TypedDict

from ..languages import normalize_path
from ..models import ParsedFile
from .symbols import language_family

logger = logging.getLogger(__name__)

__all__ = [
    "NODE_BUILTIN_MODULES",
    "ImportSpec",
    "expand_imports",
    "external_dependencies",
    "imported_name_map",
    "is_relative_specifier",
    "normalize_imports",
    "package_name",
]

#: Node.js built-in modules, used to keep `require("fs")` out of the dependency report.
NODE_BUILTIN_MODULES: frozenset[str] = frozenset(
    {
        "assert",
        "async_hooks",
        "buffer",
        "child_process",
        "cluster",
        "console",
        "constants",
        "crypto",
        "dgram",
        "diagnostics_channel",
        "dns",
        "domain",
        "events",
        "fs",
        "http",
        "http2",
        "https",
        "inspector",
        "module",
        "net",
        "os",
        "path",
        "perf_hooks",
        "process",
        "punycode",
        "querystring",
        "readline",
        "repl",
        "stream",
        "string_decoder",
        "sys",
        "timers",
        "tls",
        "trace_events",
        "tty",
        "url",
        "util",
        "v8",
        "vm",
        "wasi",
        "worker_threads",
        "zlib",
    }
)

#: Prefixes that mark a bundler path alias rather than a published package.
_ALIAS_PREFIXES: tuple[str, ...] = ("@/", "~/", "#", "~", "@~")


def _is_identifier(text: str) -> bool:
    """True when ``text`` is a plain identifier (no dots, slashes or punctuation)."""
    return (
        bool(text)
        and (text[0].isalpha() or text[0] in "_$")
        and all(char.isalnum() or char in "_$" for char in text)
    )


# ---------------------------------------------------------------------------
# ImportSpec
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ImportSpec:
    """One imported name, flattened out of a :class:`ParsedImport` statement.

    ``from app.services import draft as d`` yields a single spec with
    ``module="app.services"``, ``imported_name="draft"``, ``alias="d"``; ``import os``
    yields ``module="os"`` with ``imported_name=None``.

    Attributes:
        module: The module specifier exactly as written, minus leading relative dots for
            Python (which are carried by :attr:`level` instead).
        imported_name: The name taken from the module, ``"*"`` for a namespace import, or
            ``None`` for a whole-module / side-effect import.
        alias: The local rebinding (``as`` clause), if any.
        is_relative: True for ``from .x import y`` and ``import "./x"``.
        level: Number of leading dots on a relative Python import (0 when absolute).
        line: 1-based line of the import statement.
        is_type_only: True for TypeScript ``import type`` / ``export type`` forms.
        raw: The original statement text, kept for evidence in findings.
        from_path: Repository-relative path of the importing file.
    """

    module: str
    imported_name: str | None = None
    alias: str | None = None
    is_relative: bool = False
    level: int = 0
    line: int = 0
    is_type_only: bool = False
    raw: str = ""
    from_path: str = ""

    @property
    def is_namespace(self) -> bool:
        """True for ``import * as ns`` / ``from x import *``."""
        return self.imported_name == "*"

    @property
    def is_module_import(self) -> bool:
        """True when the whole module is imported rather than a name from it."""
        return self.imported_name is None

    @property
    def target_name(self) -> str:
        """The name being imported *from the module's point of view*.

        For ``from a import b`` this is ``"b"``; for ``import a.b`` it is ``"a.b"``.
        """
        if self.imported_name and self.imported_name != "*":
            return self.imported_name
        return self.module

    @property
    def local_name(self) -> str | None:
        """The identifier this import binds in the importing module, if any.

        ``import os.path`` binds ``os``; ``import os.path as p`` binds ``p``;
        ``import "./styles.css"`` binds nothing and returns ``None``.
        """
        if self.imported_name and self.imported_name != "*":
            return self.alias or self.imported_name
        if self.alias:
            return self.alias
        head = self.module.split(".", 1)[0].strip()
        return head if _is_identifier(head) else None

    @property
    def qualified_target(self) -> str:
        """``"{module}.{imported_name}"`` — the dotted path of the imported object."""
        if self.imported_name and self.imported_name != "*":
            return f"{self.module}.{self.imported_name}" if self.module else self.imported_name
        return self.module


# ---------------------------------------------------------------------------
# Expansion
# ---------------------------------------------------------------------------


def is_relative_specifier(module: str) -> bool:
    """True when a module specifier is repository-relative rather than a package.

    Covers Python (``.mod``, ``..pkg.mod``) and JavaScript/TypeScript (``./x``, ``../x``,
    ``/abs/x``) as well as bundler path aliases (``@/components``, ``~/lib``), which point
    inside the repository and must never be reported as external dependencies.
    """
    text = (module or "").strip()
    if not text:
        return False
    if text.startswith((".", "/")):
        return True
    return text.startswith(_ALIAS_PREFIXES)


def _name_pair(entry: object) -> tuple[str, str | None]:
    """Coerce a ``ParsedImport.names`` entry into ``(imported_name, alias)``."""
    if isinstance(entry, str):
        return entry.strip(), None
    if isinstance(entry, tuple | list):
        items = list(entry)
        name = str(items[0]).strip() if items and items[0] is not None else ""
        alias_raw = items[1] if len(items) > 1 else None
        alias = str(alias_raw).strip() if alias_raw else None
        return name, alias or None
    return "", None


class _StatementFields(TypedDict):
    """The :class:`ImportSpec` fields shared by every name in one import statement.

    A plain dict literal mixing ``bool``, ``int`` and ``str`` values infers as
    ``dict[str, object]``, and splatting that into ``ImportSpec(**common)`` discards which
    key carries which type. Naming the shape keeps the splat fully checked.
    """

    is_relative: bool
    level: int
    line: int
    is_type_only: bool
    raw: str
    from_path: str


def expand_imports(parsed: ParsedFile) -> list[ImportSpec]:
    """Flatten a file's import statements into one :class:`ImportSpec` per imported name.

    ``from a import b, c`` becomes two specs; ``import os``, ``import * as ns from "x"``
    and side-effect imports become a single spec each. Order follows the source.

    Args:
        parsed: The parsed file whose ``imports`` should be expanded.

    Returns:
        The expanded specs, each carrying ``from_path`` set to the file's path.
    """
    from_path = normalize_path(parsed.path)
    specs: list[ImportSpec] = []

    for statement in parsed.imports or ():
        if statement is None:
            continue
        module = (statement.module or "").strip()
        level = max(0, int(statement.level or 0))
        relative = bool(statement.is_relative or level > 0 or is_relative_specifier(module))
        common: _StatementFields = {
            "is_relative": relative,
            "level": level,
            "line": max(0, int(statement.line or 0)),
            "is_type_only": bool(statement.is_type_only),
            "raw": statement.raw or "",
            "from_path": from_path,
        }

        names = list(statement.names or ())
        if not names:
            specs.append(
                ImportSpec(
                    module=module,
                    imported_name=None,
                    alias=(statement.alias or "").strip() or None,
                    **common,
                )
            )
            continue

        for entry in names:
            name, alias = _name_pair(entry)
            if not name:
                continue
            if name == "*" and not alias:
                alias = (statement.alias or "").strip() or None
            specs.append(ImportSpec(module=module, imported_name=name, alias=alias, **common))

    return specs


def normalize_imports(parsed: ParsedFile) -> list[ImportSpec]:
    """Return the file's imports as normalised :class:`ImportSpec` records.

    Contract-level alias of :func:`expand_imports`, kept because the build contract names
    this entry point.
    """
    return expand_imports(parsed)


def _binding_name(spec: ImportSpec, language: str) -> str | None:
    """Return the local identifier a spec introduces, honouring language conventions."""
    if spec.imported_name and spec.imported_name != "*":
        binding = spec.alias or spec.imported_name
        return binding if _is_identifier(binding) else None
    if spec.alias:
        return spec.alias if _is_identifier(spec.alias) else None
    if language_family(language) == "python":
        head = spec.module.split(".", 1)[0].strip()
        return head if _is_identifier(head) else None
    # A JS/TS statement with neither a name nor an alias is a side-effect import.
    return None


def imported_name_map(parsed: ParsedFile) -> dict[str, ImportSpec]:
    """Map every local binding introduced by the file's imports to its spec.

    This is the table the call resolver uses: ``svc.calculate()`` looks up ``"svc"`` and
    learns which module the receiver came from. When two statements bind the same name the
    later one wins, matching Python and JavaScript scoping.

    Args:
        parsed: The parsed file.

    Returns:
        ``{local_name: ImportSpec}``. Side-effect imports contribute nothing.
    """
    mapping: dict[str, ImportSpec] = {}
    language = parsed.language or ""
    for spec in expand_imports(parsed):
        binding = _binding_name(spec, language)
        if binding:
            mapping[binding] = spec
    return mapping


# ---------------------------------------------------------------------------
# Dependency accounting
# ---------------------------------------------------------------------------


def package_name(specifier: str, language: str) -> str | None:
    """Reduce a module specifier to the distributable package that provides it.

    ``app.services.draft`` -> ``app``; ``lodash/get`` -> ``lodash``;
    ``@scope/pkg/sub`` -> ``@scope/pkg``; ``node:fs`` -> ``fs``. Relative specifiers and
    bundler aliases return ``None`` because they resolve inside the repository.

    Args:
        specifier: The module specifier as written in the source.
        language: Analyzer language value of the importing file.

    Returns:
        The package name, or ``None`` when the specifier is not an external package.
    """
    text = (specifier or "").strip()
    if not text or is_relative_specifier(text):
        return None

    family = language_family(language)
    if family == "other":
        family = "js" if ("/" in text or text.startswith("@")) else "python"

    if family == "python":
        head = text.split(".", 1)[0].strip()
        return head or None

    if text.startswith("node:"):
        text = text[len("node:") :]
    segments = [segment for segment in text.split("/") if segment]
    if not segments:
        return None
    if segments[0].startswith("@"):
        if len(segments) < 2:
            return None
        return f"{segments[0]}/{segments[1]}"
    return segments[0]


def _is_standard_library(package: str, language: str) -> bool:
    """True when a package name belongs to the language's standard library."""
    family = language_family(language)
    if family == "python":
        return package in sys.stdlib_module_names
    if family == "js":
        return package in NODE_BUILTIN_MODULES
    return package in sys.stdlib_module_names or package in NODE_BUILTIN_MODULES


def external_dependencies(
    files: Iterable[ParsedFile], *, include_stdlib: bool = False
) -> dict[str, int]:
    """Count third-party package usage across a set of parsed files.

    One count is recorded per import *statement*, so ``from fastapi import APIRouter,
    Depends`` counts once. Relative imports and bundler aliases are skipped, standard
    library modules are skipped unless ``include_stdlib`` is set, and first-party packages
    are *not* filtered here — the caller knows the repository roots and can drop them.

    Args:
        files: Parsed files to scan.
        include_stdlib: Keep ``os``, ``fs`` and friends in the result.

    Returns:
        ``{package_name: import_count}`` ordered by descending count then name.
    """
    counts: Counter[str] = Counter()
    for parsed in files or ():
        if parsed is None:
            continue
        language = parsed.language or ""
        for statement in parsed.imports or ():
            if statement is None:
                continue
            if statement.is_relative or int(statement.level or 0) > 0:
                continue
            package = package_name(statement.module or "", language)
            if not package:
                continue
            if not include_stdlib and _is_standard_library(package, language):
                continue
            counts[package] += 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
