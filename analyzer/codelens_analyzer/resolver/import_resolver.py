from __future__ import annotations

# Module-specifier -> repository file resolution.
#
# The resolver only ever answers "which file in *this* repository does this import
# statement point at?". It never touches the network, never runs a package manager and
# never executes analysed code: every answer is a lookup in the set of repo-relative
# paths handed to the constructor.
#
# Confidence table (module-level `IMPORT_STRATEGY_CONFIDENCE`, auditable):
#
#   relative_import 0.98  ``from .service import x`` / ``import "./service"`` — the
#                         importing file's own directory pins the answer exactly.
#   exact           0.90  an absolute Python module matched under exactly one source root.
#   import_alias    0.85  a tsconfig ``paths`` entry, a ``baseUrl`` prefix, or the near
#                         universal ``@/`` -> ``src/`` convention.
#   heuristic       0.60  several source roots matched (best-ranked wins) or the module
#                         was found by a unique path-suffix search.
#   external        0.00  Python stdlib or a package that is not in the repository —
#                         `resolve()` returns None, `resolve_detailed()` says why.
#   unresolved      0.00  looks internal but no file matched (typically a deleted file).
#
# `resolve()` returns `Resolution(target_qualified_name="", target_path=<file>, ...)`:
# an import points at a *file*, not at a symbol, and the empty string distinguishes that
# from `None`, which `models.Resolution` reserves for "nothing found".
import configparser
import json
import logging
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from ..languages import normalize_path
from ..models import ParsedFile, ParsedImport, Resolution

logger = logging.getLogger(__name__)

__all__ = [
    "CONVENTIONAL_ALIAS_ROOTS",
    "IMPORT_STRATEGY_CONFIDENCE",
    "JS_EXTENSION_LADDER",
    "PYTHON_MODULE_SUFFIXES",
    "ImportResolver",
    "build_file_import_graph",
    "load_python_package_roots",
    "load_tsconfig_paths",
]

#: Confidence attached to each import-resolution strategy. Single source of truth.
IMPORT_STRATEGY_CONFIDENCE: dict[str, float] = {
    "relative_import": 0.98,
    "exact": 0.90,
    "import_alias": 0.85,
    "heuristic": 0.60,
    "external": 0.0,
    "unresolved": 0.0,
}

_PYTHON_LANGUAGES: frozenset[str] = frozenset({"python"})
_JS_LANGUAGES: frozenset[str] = frozenset({"javascript", "typescript", "tsx", "jsx"})

#: Suffixes tried, in order, when mapping a Python module path onto a file.
PYTHON_MODULE_SUFFIXES: tuple[str, ...] = (".py", "/__init__.py", ".pyi", "/__init__.pyi")

#: Extension ladder for JavaScript/TypeScript module specifiers, in resolution order.
JS_EXTENSION_LADDER: tuple[str, ...] = (
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".d.ts",
    ".vue",
    ".svelte",
    ".json",
)

#: Directory names probed for ``@/``-style aliases when no tsconfig declares them.
CONVENTIONAL_ALIAS_ROOTS: tuple[str, ...] = (
    "src",
    "app",
    "frontend/src",
    "client/src",
    "web/src",
    "packages/src",
    "",
)

#: Directories that are conventionally a Python source root when they exist.
_CONVENTIONAL_PYTHON_ROOTS: tuple[str, ...] = (
    "src",
    "backend",
    "app",
    "lib",
    "server",
    "python",
    "services",
)

#: JS extensions whose TypeScript sibling should be tried first (the TS ESM convention of
#: importing ``./foo.js`` from ``./foo.ts``).
_JS_TO_TS_SIBLINGS: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx", ".ts"),
    ".mjs": (".mts", ".ts"),
    ".cjs": (".cts", ".ts"),
}

_KNOWN_JS_EXTENSIONS: frozenset[str] = frozenset(JS_EXTENSION_LADDER)

#: Names of TypeScript/JavaScript project configs worth reading for path aliases.
_TSCONFIG_FILENAMES: tuple[str, ...] = (
    "tsconfig.json",
    "tsconfig.base.json",
    "tsconfig.app.json",
    "jsconfig.json",
)

#: Directories searched (relative to the repository root) for those configs.
_TSCONFIG_SEARCH_DIRS: tuple[str, ...] = (
    ".",
    "frontend",
    "web",
    "client",
    "ui",
    "site",
    "app",
    "src",
)

#: Directories whose immediate children are also searched (monorepo layouts).
_TSCONFIG_MONOREPO_DIRS: tuple[str, ...] = ("packages", "apps", "libs", "modules")

_MAX_CACHE_ENTRIES = 200_000
_MAX_TSCONFIG_DEPTH = 3
_MAX_TSCONFIG_BYTES = 512 * 1024

_STDLIB_MODULES: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", ()))

#: Modules that behave like stdlib for our purposes but are not listed by CPython.
_PSEUDO_STDLIB: frozenset[str] = frozenset(
    {"__future__", "__main__", "setuptools", "pkg_resources"}
)

_LINE_COMMENT_RE = re.compile(r"//[^\n\r]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


# ---------------------------------------------------------------------------
# Path helpers (pure string maths — the filesystem is never touched)
# ---------------------------------------------------------------------------


def _dirname(path: str) -> str:
    """Return the POSIX directory of a repo-relative path (``""`` at the root)."""
    normalized = normalize_path(path)
    return normalized.rsplit("/", 1)[0] if "/" in normalized else ""


def _join_segments(base: str, *parts: str) -> str | None:
    """Join path fragments, collapsing ``.`` and ``..``.

    Returns ``None`` when the result would escape the repository root, which is the
    signal that the specifier cannot refer to a file we know about.
    """
    segments: list[str] = [segment for segment in base.split("/") if segment]
    for part in parts:
        for segment in part.replace("\\", "/").split("/"):
            if segment in ("", "."):
                continue
            if segment == "..":
                if not segments:
                    return None
                segments.pop()
            else:
                segments.append(segment)
    return "/".join(segments)


def _split_extension(path: str) -> tuple[str, str]:
    """Split a path into ``(stem, extension)`` understanding the compound ``.d.ts``."""
    lowered = path.lower()
    if lowered.endswith(".d.ts"):
        return path[: -len(".d.ts")], ".d.ts"
    head, _, tail = path.rpartition(".")
    if not head or "/" in tail:
        return path, ""
    return head, "." + tail


# ---------------------------------------------------------------------------
# Tolerant JSON (JSONC) reading
# ---------------------------------------------------------------------------


def _strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments and trailing commas from JSON-with-comments.

    String literals are protected, so a URL inside a value survives intact. This exists
    so the analyzer never needs a json5 dependency to read a ``tsconfig.json``.
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            end = index + 1
            while end < length:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == '"':
                    end += 1
                    break
                end += 1
            out.append(text[index:end])
            index = end
            continue
        if char == "/" and index + 1 < length:
            following = text[index + 1]
            if following == "/":
                match = _LINE_COMMENT_RE.match(text, index)
                index = match.end() if match else length
                continue
            if following == "*":
                match = _BLOCK_COMMENT_RE.match(text, index)
                index = match.end() if match else length
                continue
        out.append(char)
        index += 1
    return _TRAILING_COMMA_RE.sub(r"\1", "".join(out))


def _read_jsonc(path: Path) -> dict[str, object] | None:
    """Read a JSON-with-comments file, returning ``None`` on any failure."""
    try:
        if path.stat().st_size > _MAX_TSCONFIG_BYTES:
            logger.debug("tsconfig too large, skipping: %s", path)
            return None
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        logger.debug("cannot read %s: %s", path, exc)
        return None
    try:
        data = json.loads(_strip_jsonc(raw))
    except (ValueError, RecursionError) as exc:
        logger.debug("cannot parse %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Project configuration loading
# ---------------------------------------------------------------------------


def _compiler_options(root: Path, config_path: Path, depth: int = 0) -> dict[str, object]:
    """Return the effective ``compilerOptions`` of a tsconfig, following ``extends``."""
    data = _read_jsonc(config_path)
    if data is None:
        return {}

    options: dict[str, object] = {}
    extends = data.get("extends")
    if isinstance(extends, str) and depth < _MAX_TSCONFIG_DEPTH:
        candidate = extends if extends.endswith(".json") else extends + ".json"
        if candidate.startswith("."):
            parent = (config_path.parent / candidate).resolve()
            try:
                inside = parent.is_relative_to(root.resolve())
            except (OSError, ValueError):
                inside = False
            if inside and parent.is_file():
                options.update(_compiler_options(root, parent, depth + 1))

    own = data.get("compilerOptions")
    if isinstance(own, dict):
        options.update(own)
    return options


def _tsconfig_candidates(root: Path) -> list[Path]:
    """Return every tsconfig/jsconfig worth reading under ``root``."""
    directories: list[Path] = []
    for name in _TSCONFIG_SEARCH_DIRS:
        directories.append(root if name == "." else root / name)
    for name in _TSCONFIG_MONOREPO_DIRS:
        container = root / name
        try:
            if container.is_dir():
                directories.extend(sorted(child for child in container.iterdir() if child.is_dir()))
        except OSError:  # pragma: no cover - permission problems on odd checkouts
            continue

    candidates: list[Path] = []
    seen: set[str] = set()
    for directory in directories:
        for filename in _TSCONFIG_FILENAMES:
            path = directory / filename
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            try:
                if path.is_file():
                    candidates.append(path)
            except OSError:  # pragma: no cover - unreadable path
                continue
    return candidates


def load_tsconfig_paths(root: Path) -> dict[str, list[str]]:
    """Read TypeScript/JavaScript path aliases declared anywhere under ``root``.

    Every ``tsconfig.json`` / ``jsconfig.json`` found at the repository root, in the usual
    front-end directories and one level inside ``packages/``-style monorepo containers is
    read with a tolerant reader (comments and trailing commas are allowed) and its
    ``extends`` chain is followed for relative parents.

    Args:
        root: Absolute path to the repository working tree.

    Returns:
        ``{alias_pattern: [repo_relative_target, ...]}``. Targets are POSIX,
        repository-relative and keep their ``*`` wildcard, so ``"@/*"`` maps to
        ``["src/*"]``. A ``baseUrl`` without an explicit ``"*"`` entry is exposed as the
        synthetic pattern ``"*"``, matching TypeScript's own "non-relative imports are
        resolved against baseUrl" rule.
    """
    aliases: dict[str, list[str]] = {}
    try:
        resolved_root = root.resolve()
    except OSError:  # pragma: no cover - unusable root
        return aliases

    for config_path in _tsconfig_candidates(root):
        options = _compiler_options(root, config_path)
        if not options:
            continue
        try:
            relative_dir = config_path.parent.resolve().relative_to(resolved_root).as_posix()
        except ValueError:  # pragma: no cover - config outside the root
            continue
        base_dir = "" if relative_dir == "." else relative_dir

        base_url = options.get("baseUrl")
        base_prefix = base_dir
        if isinstance(base_url, str) and base_url.strip():
            joined = _join_segments(base_dir, base_url.strip())
            if joined is not None:
                base_prefix = joined

        raw_paths = options.get("paths")
        if isinstance(raw_paths, dict):
            for pattern, targets in raw_paths.items():
                if not isinstance(pattern, str) or not isinstance(targets, list | tuple):
                    continue
                bucket = aliases.setdefault(pattern, [])
                for target in targets:
                    if not isinstance(target, str):
                        continue
                    joined = _join_segments(base_prefix, target)
                    if joined is None:
                        continue
                    # `_join_segments` drops the wildcard's own segment marker, so keep it.
                    if target.rstrip("/").endswith("*") and not joined.endswith("*"):
                        joined = joined + "/*" if joined else "*"
                    if joined not in bucket:
                        bucket.append(joined)

        if isinstance(base_url, str) and base_url.strip():
            bucket = aliases.setdefault("*", [])
            synthetic = f"{base_prefix}/*" if base_prefix else "*"
            if synthetic not in bucket:
                bucket.append(synthetic)

    if aliases:
        logger.debug("loaded %d tsconfig path alias patterns from %s", len(aliases), root)
    return aliases


def _packages_from_pyproject(path: Path) -> list[str]:
    """Return source-root directories declared in a ``pyproject.toml``."""
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 is unsupported
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        logger.debug("cannot parse %s: %s", path, exc)
        return []

    roots: list[str] = []
    tool = data.get("tool") if isinstance(data, dict) else None
    tool = tool if isinstance(tool, dict) else {}

    poetry = tool.get("poetry")
    if isinstance(poetry, dict):
        for entry in poetry.get("packages", []) or []:
            if isinstance(entry, dict):
                from_dir = entry.get("from")
                if isinstance(from_dir, str) and from_dir.strip():
                    roots.append(from_dir.strip())

    setuptools = tool.get("setuptools")
    if isinstance(setuptools, dict):
        package_dir = setuptools.get("package-dir")
        if isinstance(package_dir, dict):
            for value in package_dir.values():
                if isinstance(value, str):
                    roots.append(value)
        find = setuptools.get("packages")
        find = find.get("find") if isinstance(find, dict) else None
        if isinstance(find, dict):
            for value in find.get("where", []) or []:
                if isinstance(value, str):
                    roots.append(value)

    hatch = tool.get("hatch")
    if isinstance(hatch, dict):
        build = hatch.get("build")
        targets = build.get("targets") if isinstance(build, dict) else None
        wheel = targets.get("wheel") if isinstance(targets, dict) else None
        if isinstance(wheel, dict):
            for value in wheel.get("packages", []) or []:
                if isinstance(value, str):
                    roots.append(_dirname(value))
    return roots


def _packages_from_setup_cfg(path: Path) -> list[str]:
    """Return source-root directories declared in a ``setup.cfg``."""
    parser = configparser.ConfigParser()
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error) as exc:
        logger.debug("cannot parse %s: %s", path, exc)
        return []

    roots: list[str] = []
    if parser.has_option("options", "package_dir"):
        for line in parser.get("options", "package_dir").splitlines():
            _, _, value = line.partition("=")
            if value.strip():
                roots.append(value.strip())
    if parser.has_option("options.packages.find", "where"):
        for line in parser.get("options.packages.find", "where").splitlines():
            if line.strip():
                roots.append(line.strip())
    return roots


def load_python_package_roots(root: Path) -> list[str]:
    """Return Python source roots declared by packaging metadata under ``root``.

    Reads ``pyproject.toml`` (poetry, setuptools and hatchling layouts) and ``setup.cfg``
    at the repository root and one level down, and returns the repo-relative directories
    they nominate as import roots (``src`` for the ubiquitous src-layout).
    """
    directories = [root]
    for name in ("backend", "python", "src", "server", "api", "service"):
        directories.append(root / name)

    found: list[str] = []
    for directory in directories:
        try:
            prefix = directory.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        prefix = "" if prefix == "." else prefix
        for filename, reader in (
            ("pyproject.toml", _packages_from_pyproject),
            ("setup.cfg", _packages_from_setup_cfg),
        ):
            path = directory / filename
            try:
                if not path.is_file():
                    continue
            except OSError:  # pragma: no cover - unreadable path
                continue
            for declared in reader(path):
                joined = _join_segments(prefix, declared)
                if joined is not None and joined not in found:
                    found.append(joined)
    return found


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------


class ImportResolver:
    """Maps import statements onto repository files.

    Args:
        files: Every repo-relative path in the repository (parseable or not). Paths are
            normalised to POSIX form, so a Windows checkout behaves identically.
        roots: Explicit Python source roots, highest priority first. When omitted they
            are detected from ``__init__.py`` chains plus the conventional ``src/``,
            ``backend/``, ``app/`` layout.
        tsconfig_paths: TypeScript path aliases as returned by :func:`load_tsconfig_paths`.
        package_roots: Extra Python source roots, typically from
            :func:`load_python_package_roots`.

    Resolutions are memoised on ``(language, importing directory, module, level)``; the
    resolver is called once per import per file, which is tens of thousands of times on a
    real repository.
    """

    __slots__ = (
        "_alias_patterns",
        "_basename_index",
        "_cache",
        "_dirs",
        "_files",
        "_python_roots",
        "_ranked_roots",
        "_tsconfig_paths",
    )

    def __init__(
        self,
        files: Iterable[str],
        *,
        roots: Sequence[str] | None = None,
        tsconfig_paths: dict[str, list[str]] | None = None,
        package_roots: Sequence[str] | None = None,
    ) -> None:
        self._files: set[str] = set()
        self._dirs: set[str] = set()
        for raw in files:
            if not raw:
                continue
            path = normalize_path(str(raw))
            if not path:
                continue
            self._files.add(path)
            directory = _dirname(path)
            while directory:
                if directory in self._dirs:
                    break
                self._dirs.add(directory)
                directory = _dirname(directory)

        self._tsconfig_paths: dict[str, list[str]] = {
            pattern: [normalize_path(target) for target in targets]
            for pattern, targets in (tsconfig_paths or {}).items()
        }
        # Longest literal prefix first so "@/components/*" beats "@/*".
        self._alias_patterns: list[str] = sorted(
            self._tsconfig_paths,
            key=lambda pattern: (-len(pattern.split("*", 1)[0]), pattern),
        )
        self._python_roots: list[str] = self._build_python_roots(roots, package_roots)
        self._ranked_roots: dict[str, list[str]] = {}
        self._basename_index: dict[str, list[str]] | None = None
        self._cache: dict[tuple[str, str, str, int], Resolution] = {}
        logger.debug(
            "ImportResolver ready: %d files, python roots=%s, %d alias patterns",
            len(self._files),
            self._python_roots,
            len(self._alias_patterns),
        )

    # -- construction helpers ---------------------------------------------

    @classmethod
    def from_repository(cls, root: Path, files: Iterable[str]) -> ImportResolver:
        """Build a resolver that also honours the repository's own project configs.

        Reads ``tsconfig.json``/``jsconfig.json`` aliases and the Python source roots
        declared in ``pyproject.toml``/``setup.cfg``. Any read failure degrades to the
        detection-only behaviour rather than raising.
        """
        return cls(
            files,
            tsconfig_paths=load_tsconfig_paths(root),
            package_roots=load_python_package_roots(root),
        )

    def _build_python_roots(
        self, roots: Sequence[str] | None, package_roots: Sequence[str] | None
    ) -> list[str]:
        """Return the ordered, de-duplicated list of Python source roots."""
        ordered: list[str] = []

        def add(value: str) -> None:
            candidate = normalize_path(value)
            if candidate not in ordered:
                ordered.append(candidate)

        for value in roots or ():
            add(value)
        for value in package_roots or ():
            add(value)
        for value in self._detect_package_roots():
            add(value)
        for value in _CONVENTIONAL_PYTHON_ROOTS:
            if value in self._dirs:
                add(value)
        add("")
        return ordered

    def _detect_package_roots(self) -> list[str]:
        """Infer source roots by walking ``__init__.py`` chains up to their top package."""
        package_dirs = {
            _dirname(path)
            for path in self._files
            if path.endswith("__init__.py") or path.endswith("__init__.pyi")
        }
        detected: set[str] = set()
        for directory in package_dirs:
            top = directory
            while True:
                parent = _dirname(top)
                if parent and parent in package_dirs:
                    top = parent
                    continue
                break
            detected.add(_dirname(top))
        # Deepest first: a root nested under another is the more specific answer.
        return sorted(detected, key=lambda value: (-value.count("/"), value))

    # -- public API --------------------------------------------------------

    @property
    def python_roots(self) -> list[str]:
        """The ordered Python source roots this resolver will try."""
        return list(self._python_roots)

    @property
    def alias_patterns(self) -> dict[str, list[str]]:
        """The TypeScript path aliases this resolver will try."""
        return {pattern: list(targets) for pattern, targets in self._tsconfig_paths.items()}

    def has_file(self, path: str) -> bool:
        """True when ``path`` is a known repository file."""
        return normalize_path(path) in self._files

    def resolve(self, imp: ParsedImport, from_path: str, language: str) -> Resolution | None:
        """Resolve an import to a repository file.

        Args:
            imp: The import statement, as extracted by a language parser.
            from_path: Repo-relative path of the file containing the import.
            language: Language of the importing file (``"python"``, ``"typescript"``, ...).

        Returns:
            A :class:`~codelens_analyzer.models.Resolution` whose ``target_path`` is the
            repo-relative file the import points at and whose ``target_qualified_name``
            is ``""`` (an import targets a file, not a symbol), or ``None`` when the
            module is external (stdlib, ``node_modules``) or simply not found. Use
            :meth:`resolve_detailed` when the reason matters.
        """
        resolution = self.resolve_detailed(imp, from_path, language)
        return resolution if resolution.target_path else None

    def resolve_detailed(self, imp: ParsedImport, from_path: str, language: str) -> Resolution:
        """Like :meth:`resolve` but always returns a Resolution, including failures.

        Failures carry strategy ``"external"`` (stdlib or third-party) or
        ``"unresolved"`` (looks internal, no matching file), never an exception.
        """
        path = normalize_path(from_path)
        module = (getattr(imp, "module", "") or "").strip()
        level = int(getattr(imp, "level", 0) or 0)
        if getattr(imp, "is_relative", False) and level <= 0:
            level = 1
        key = (language, _dirname(path), module, level)

        cached = self._cache.get(key)
        if cached is not None:
            return cached

        try:
            resolution = self._resolve_uncached(module, level, path, language)
        except Exception as exc:  # pragma: no cover - defensive: never abort a scan
            logger.warning("import resolution failed for %r in %s: %s", module, path, exc)
            resolution = Resolution.unresolved("unresolved")

        if len(self._cache) >= _MAX_CACHE_ENTRIES:
            logger.debug("import resolution cache full (%d entries); clearing", len(self._cache))
            self._cache.clear()
        self._cache[key] = resolution
        return resolution

    def resolve_name(
        self, imp: ParsedImport, name: str, from_path: str, language: str
    ) -> Resolution | None:
        """Resolve ``name`` imported *from* ``imp`` when it is itself a submodule.

        ``from package import submodule`` is indistinguishable from
        ``from module import symbol`` without looking at the filesystem. This method
        answers the first case: when the import names a package directory that contains
        ``<name>.py`` (or ``<name>/__init__.py``), that file is returned. Namespace
        packages (a directory with no ``__init__.py``) are handled too. Otherwise the
        plain module resolution is returned, so callers can use this unconditionally.
        """
        base = self.resolve_detailed(imp, from_path, language)
        fallback = base if base.target_path else None
        if not name or language not in _PYTHON_LANGUAGES:
            return fallback

        module = (getattr(imp, "module", "") or "").strip()
        level = int(getattr(imp, "level", 0) or 0)
        if getattr(imp, "is_relative", False) and level <= 0:
            level = 1

        target = base.target_path
        if target and target.endswith(("__init__.py", "__init__.pyi")):
            package_dir: str | None = _dirname(target)
        elif target:
            return fallback  # a plain module: `name` must be a symbol inside it
        else:
            package_dir = self._python_package_dir(module, level, normalize_path(from_path))
        if package_dir is None:
            return fallback

        strategy = base.strategy if target else ("relative_import" if level > 0 else "exact")
        for suffix in PYTHON_MODULE_SUFFIXES:
            candidate = _join_segments(package_dir, name + suffix)
            if candidate and candidate in self._files:
                return self._hit(candidate, strategy)
        return fallback

    def _python_package_dir(self, module: str, level: int, from_path: str) -> str | None:
        """Return the directory a Python module refers to, even without ``__init__.py``.

        This keeps namespace packages (PEP 420) working: ``from . import sibling`` in a
        directory that has no ``__init__.py`` still names a real directory.
        """
        parts = [part for part in module.split(".") if part]
        if level > 0:
            base = _dirname(from_path)
            segments = [segment for segment in base.split("/") if segment]
            ascend = level - 1
            if ascend > len(segments):
                return None
            package_dir = "/".join(segments[: len(segments) - ascend]) if ascend else base
            joined = _join_segments(package_dir, *parts) if parts else package_dir
            if joined is None:
                return None
            return joined if (joined in self._dirs or joined == "") else None

        if not parts or self.is_stdlib(module):
            return None
        stem = "/".join(parts)
        for root in self._ranked_python_roots(from_path):
            candidate = _join_segments(root, stem)
            if candidate and candidate in self._dirs:
                return candidate
        return None

    def is_external(self, imp: ParsedImport, from_path: str, language: str) -> bool:
        """True when the import points outside the repository (stdlib or a package)."""
        return self.resolve_detailed(imp, from_path, language).strategy == "external"

    @staticmethod
    def is_stdlib(module: str) -> bool:
        """True when ``module``'s top-level package ships with CPython."""
        top = (module or "").lstrip(".").split(".", 1)[0]
        if not top:
            return False
        return top in _STDLIB_MODULES or top in _PSEUDO_STDLIB

    def clear_cache(self) -> None:
        """Drop memoised resolutions (used by tests and long-lived workers)."""
        self._cache.clear()
        self._ranked_roots.clear()

    def stats(self) -> dict[str, int]:
        """Return counters describing the resolver's configuration and cache."""
        return {
            "files": len(self._files),
            "directories": len(self._dirs),
            "python_roots": len(self._python_roots),
            "alias_patterns": len(self._alias_patterns),
            "cached_resolutions": len(self._cache),
        }

    # -- dispatch ----------------------------------------------------------

    def _resolve_uncached(
        self, module: str, level: int, from_path: str, language: str
    ) -> Resolution:
        """Route to the language-specific strategy."""
        if language in _PYTHON_LANGUAGES:
            return self._resolve_python(module, level, from_path)
        if language in _JS_LANGUAGES:
            return self._resolve_js(module, from_path)
        logger.debug("no import strategy for language %r (%s)", language, from_path)
        return Resolution.unresolved("unresolved")

    @staticmethod
    def _hit(path: str, strategy: str) -> Resolution:
        """Build a successful resolution with the strategy's tabulated confidence."""
        return Resolution(
            target_qualified_name="",
            target_path=path,
            confidence=IMPORT_STRATEGY_CONFIDENCE.get(strategy, 0.5),
            strategy=strategy,
        )

    # -- Python ------------------------------------------------------------

    def _resolve_python(self, module: str, level: int, from_path: str) -> Resolution:
        """Resolve a Python import, relative first."""
        if level > 0:
            return self._resolve_python_relative(module, level, from_path)
        if not module:
            return Resolution.unresolved("unresolved")
        if self.is_stdlib(module):
            return Resolution.unresolved("external")
        return self._resolve_python_absolute(module, from_path)

    def _resolve_python_relative(self, module: str, level: int, from_path: str) -> Resolution:
        """Resolve ``from ..pkg import x`` against the importing file's package."""
        base = _dirname(from_path)
        segments = [segment for segment in base.split("/") if segment]
        ascend = level - 1
        if ascend > len(segments):
            logger.debug("relative import escapes the root: %s (level %d)", from_path, level)
            return Resolution.unresolved("unresolved")
        package_dir = "/".join(segments[: len(segments) - ascend]) if ascend else base

        parts = [part for part in module.split(".") if part]
        if not parts:
            for suffix in ("__init__.py", "__init__.pyi"):
                candidate = _join_segments(package_dir, suffix)
                if candidate and candidate in self._files:
                    return self._hit(candidate, "relative_import")
            return Resolution.unresolved("unresolved")

        stem = "/".join(parts)
        for suffix in PYTHON_MODULE_SUFFIXES:
            candidate = _join_segments(package_dir, stem + suffix)
            if candidate and candidate in self._files:
                return self._hit(candidate, "relative_import")
        return Resolution.unresolved("unresolved")

    def _resolve_python_absolute(self, module: str, from_path: str) -> Resolution:
        """Resolve an absolute Python module against every detected source root."""
        parts = [part for part in module.split(".") if part]
        if not parts:
            return Resolution.unresolved("unresolved")
        stem = "/".join(parts)

        matches: list[str] = []
        for root in self._ranked_python_roots(from_path):
            for suffix in PYTHON_MODULE_SUFFIXES:
                candidate = _join_segments(root, stem + suffix)
                if candidate and candidate in self._files and candidate not in matches:
                    matches.append(candidate)
                    break

        if len(matches) == 1:
            return self._hit(matches[0], "exact")
        if matches:
            logger.debug("module %r matched %d roots; using %s", module, len(matches), matches[0])
            return self._hit(matches[0], "heuristic")

        if len(parts) >= 2:
            suffix_hit = self._unique_suffix_match(stem)
            if suffix_hit is not None:
                return self._hit(suffix_hit, "heuristic")
        return Resolution.unresolved("external")

    def _ranked_python_roots(self, from_path: str) -> list[str]:
        """Order the source roots for one importing file, most plausible first.

        Roots that contain the importing file come first (longest, i.e. most specific,
        first) because a module resolved inside the importer's own tree is far more
        likely to be the real target than a same-named module elsewhere.
        """
        directory = _dirname(from_path)
        cached = self._ranked_roots.get(directory)
        if cached is not None:
            return cached

        owning: list[str] = []
        others: list[str] = []
        for root in self._python_roots:
            if root and (directory == root or directory.startswith(root + "/")):
                owning.append(root)
            else:
                others.append(root)
        owning.sort(key=len, reverse=True)
        ranked = owning + others
        self._ranked_roots[directory] = ranked
        return ranked

    def _unique_suffix_match(self, stem: str) -> str | None:
        """Return the single file whose path ends with ``stem`` + a module suffix."""
        if self._basename_index is None:
            index: dict[str, list[str]] = {}
            for path in self._files:
                if path.endswith((".py", ".pyi")):
                    index.setdefault(path.rsplit("/", 1)[-1], []).append(path)
            self._basename_index = index

        tail = stem.rsplit("/", 1)[-1]
        matches: list[str] = []
        for suffix in (".py", ".pyi"):
            for path in self._basename_index.get(tail + suffix, ()):
                if path == stem + suffix or path.endswith("/" + stem + suffix):
                    matches.append(path)
        for path in self._basename_index.get("__init__.py", ()):
            package = path[: -len("/__init__.py")] if "/" in path else ""
            if package == stem or package.endswith("/" + stem):
                matches.append(path)
        unique = sorted(set(matches))
        return unique[0] if len(unique) == 1 else None

    # -- JavaScript / TypeScript -------------------------------------------

    def _resolve_js(self, specifier: str, from_path: str) -> Resolution:
        """Resolve a JS/TS module specifier: relative, then aliases, then conventions."""
        if not specifier:
            return Resolution.unresolved("unresolved")

        if specifier.startswith("."):
            base = _dirname(from_path)
            joined = _join_segments(base, specifier)
            if joined is None:
                logger.debug("relative specifier escapes the root: %r in %s", specifier, from_path)
                return Resolution.unresolved("unresolved")
            hit = self._resolve_js_path(joined)
            if hit is not None:
                return self._hit(hit, "relative_import")
            return Resolution.unresolved("unresolved")

        if specifier.startswith("/"):
            hit = self._resolve_js_path(normalize_path(specifier))
            if hit is not None:
                return self._hit(hit, "import_alias")
            return Resolution.unresolved("external")

        alias_hit = self._resolve_js_alias(specifier)
        if alias_hit is not None:
            return self._hit(alias_hit, "import_alias")

        convention_hit = self._resolve_js_convention(specifier)
        if convention_hit is not None:
            return self._hit(convention_hit, "import_alias")

        return Resolution.unresolved("external")

    def _resolve_js_alias(self, specifier: str) -> str | None:
        """Match a bare specifier against the configured tsconfig ``paths`` patterns."""
        for pattern in self._alias_patterns:
            prefix, star, suffix = pattern.partition("*")
            if star:
                if not specifier.startswith(prefix) or not specifier.endswith(suffix):
                    continue
                end = len(specifier) - len(suffix)
                if end < len(prefix):
                    continue
                captured = specifier[len(prefix) : end]
            else:
                if specifier != pattern:
                    continue
                captured = ""
            for target in self._tsconfig_paths.get(pattern, ()):
                candidate = target.replace("*", captured) if "*" in target else target
                candidate = normalize_path(candidate)
                if not candidate:
                    continue
                hit = self._resolve_js_path(candidate)
                if hit is not None:
                    return hit
        return None

    def _resolve_js_convention(self, specifier: str) -> str | None:
        """Try the conventional ``@/`` and ``~/`` aliases when no tsconfig declares them."""
        if specifier[0] not in "@~":
            return None
        if specifier.startswith("@") and not specifier.startswith("@/"):
            return None  # a scoped npm package such as "@tanstack/react-query"
        remainder = specifier[2:] if len(specifier) > 2 else ""
        if not remainder:
            return None
        for root in CONVENTIONAL_ALIAS_ROOTS:
            joined = _join_segments(root, remainder)
            if not joined:
                continue
            hit = self._resolve_js_path(joined)
            if hit is not None:
                return hit
        return None

    def _resolve_js_path(self, path: str) -> str | None:
        """Apply the Node/TypeScript extension ladder to a repo-relative path."""
        if not path:
            return None
        stem, extension = _split_extension(path)
        if extension in _KNOWN_JS_EXTENSIONS:
            if path in self._files:
                return path
            for sibling in _JS_TO_TS_SIBLINGS.get(extension, ()):
                candidate = stem + sibling
                if candidate in self._files:
                    return candidate
            probe = stem
        else:
            probe = path

        for candidate_extension in JS_EXTENSION_LADDER:
            candidate = probe + candidate_extension
            if candidate in self._files:
                return candidate
        for candidate_extension in JS_EXTENSION_LADDER:
            candidate = f"{probe}/index{candidate_extension}"
            if candidate in self._files:
                return candidate
        return None


# ---------------------------------------------------------------------------
# File-level import graph
# ---------------------------------------------------------------------------


def build_file_import_graph(
    files: Iterable[ParsedFile], resolver: ImportResolver
) -> dict[str, set[str]]:
    """Build the file-to-file import graph of a repository.

    Args:
        files: Parsed files whose ``imports`` should be resolved.
        resolver: The :class:`ImportResolver` to resolve specifiers with.

    Returns:
        ``{importing_file: {imported_file, ...}}``. Every parsed file is present as a key
        even when it imports nothing internal, so callers can compute fan-out directly.
        Self-imports and external modules are omitted.
    """
    graph: dict[str, set[str]] = {}
    resolved = 0
    external = 0

    for parsed in files:
        path = normalize_path(parsed.path)
        targets = graph.setdefault(path, set())
        for imp in parsed.imports:
            resolution = resolver.resolve_detailed(imp, path, parsed.language)
            target = resolution.target_path
            if target and target != path:
                targets.add(target)
                resolved += 1
            elif not target:
                external += 1

            # `from package import submodule` adds an edge to the submodule too.
            if target and target.endswith(("__init__.py", "__init__.pyi")):
                for name, _alias in imp.names:
                    submodule = resolver.resolve_name(imp, name, path, parsed.language)
                    if submodule is None or not submodule.target_path:
                        continue
                    if submodule.target_path not in (path, target):
                        targets.add(submodule.target_path)
                        resolved += 1

    logger.info(
        "file import graph: %d files, %d internal edges, %d external imports",
        len(graph),
        resolved,
        external,
    )
    return graph
