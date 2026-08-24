from __future__ import annotations

# Test discovery and test-to-target linking for the CodeLens analyzer.
#
# "This PR changes `calculate_draft` and nothing tests it" is one of the product's core
# findings, and it is only credible if the link between a test and the code it exercises is
# itself credible. That link is built here from four independent kinds of evidence, each
# carrying its own confidence so the risk engine can weigh them:
#
#   0.90  imports  — the test file imports the symbol *and* calls it
#   0.85  calls    — a test symbol calls a repository symbol whose name is unambiguous
#   0.80  naming   — `test_calculate_draft` -> `calculate_draft`, `TestUserService` ->
#                    `UserService`, `user.service.spec.ts` -> `user.service.ts`
#   0.70  mirror   — `tests/services/test_draft.py` <-> `services/draft.py`,
#                    `__tests__/UserCard.test.tsx` <-> `UserCard.tsx`
#
# Links derived from a whole *file* rather than from one test case use `MODULE_SCOPE`
# (`"<module>"`) as `test_qualified_name`; `TestLink.test_path` identifies the file, whose
# graph node id is `file::{test_path}`.
#
# Everything works on `ParsedFile`s only — no filesystem access, no test execution, ever.
import logging
import re
from collections.abc import Callable, Iterable, Sequence

from ..languages import is_generated_path, is_test_path, normalize_path
from ..models import ParsedFile, ParsedSymbol, TestLink
from .calls import MODULE_SCOPE, callee_tail
from .imports import imported_name_map
from .symbols import is_public_name, language_family

logger = logging.getLogger(__name__)

__all__ = [
    "CONFIDENCE_CALLS",
    "CONFIDENCE_IMPORTS",
    "CONFIDENCE_MIRROR",
    "CONFIDENCE_NAMING",
    "MODULE_SCOPE",
    "coverage_by_symbol",
    "detect_test_symbols",
    "is_test_case",
    "link_tests_to_targets",
    "test_framework_of",
    "untested_symbols",
]

#: Confidence assigned to a test that imports *and* calls its target.
CONFIDENCE_IMPORTS = 0.9

#: Confidence assigned to a direct call from a test symbol to an unambiguous symbol.
CONFIDENCE_CALLS = 0.85

#: Confidence assigned to a naming-convention match.
CONFIDENCE_NAMING = 0.8

#: Confidence assigned to a directory-mirroring match.
CONFIDENCE_MIRROR = 0.7

#: Symbol types that can be the target of a ``TESTS`` relationship.
_TESTABLE_TYPES: frozenset[str] = frozenset({"function", "method", "class"})

#: Symbol types that can be a test symbol.
_TEST_SYMBOL_TYPES: frozenset[str] = frozenset({"function", "method", "class"})

#: Dunder and accessor names that never warrant a dedicated test.
_UNTESTABLE_NAMES: frozenset[str] = frozenset(
    {
        "__init__",
        "__repr__",
        "__str__",
        "__eq__",
        "__hash__",
        "__len__",
        "__iter__",
        "__enter__",
        "__exit__",
        "__post_init__",
        "constructor",
        "render",
        "ngOnInit",
        "componentDidMount",
    }
)

#: Base classes that make a class a test case.
_TESTCASE_BASES: tuple[str, ...] = ("TestCase", "AsyncTestCase", "IsolatedAsyncioTestCase")

#: Import module -> test framework.
_FRAMEWORK_BY_MODULE: dict[str, str] = {
    "pytest": "pytest",
    "_pytest": "pytest",
    "pytest_asyncio": "pytest",
    "unittest": "unittest",
    "unittest.mock": "unittest",
    "vitest": "vitest",
    "jest": "jest",
    "@jest/globals": "jest",
    "jest-mock": "jest",
    "ts-jest": "jest",
    "mocha": "mocha",
    "chai": "mocha",
}

#: Receiver of a call that betrays the framework in use (``vi.fn()``, ``jest.mock()``).
_FRAMEWORK_BY_RECEIVER: dict[str, str] = {"vi": "vitest", "jest": "jest", "jasmine": "jest"}

#: Bare calls that mark a file as using a JS test runner.
_JS_TEST_GLOBALS: frozenset[str] = frozenset(
    {"describe", "it", "test", "expect", "beforeEach", "afterEach", "beforeAll", "afterAll"}
)

#: Directory names dropped when mirroring a test path onto a source path.
_TEST_DIR_NAMES: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "__test__",
        "spec",
        "specs",
        "e2e",
        "integration",
        "integration_tests",
        "integration-tests",
        "unit",
        "testing",
        "cypress",
        "playwright",
    }
)

#: Suffixes and prefixes that turn a source file name into a test file name.
_TEST_NAME_SUFFIXES: tuple[str, ...] = (
    ".test",
    ".spec",
    "_test",
    "-test",
    "_spec",
    "-spec",
    ".cy",
    ".e2e",
)
_TEST_NAME_PREFIXES: tuple[str, ...] = ("test_", "test-", "test.", "spec_", "spec-")

_PYTHON_SOURCE_EXTENSIONS: frozenset[str] = frozenset({".py", ".pyi"})
_JS_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"}
)

_WORD_SPLIT_RE = re.compile(r"[_\-.]+")

#: Caps that keep a pathological repository from producing millions of links.
_MAX_LINKS_PER_TEST_FILE = 250
_MAX_TARGETS_PER_FILE_MATCH = 40


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _is_test_file(parsed: ParsedFile) -> bool:
    """True when a parsed file holds test code."""
    return bool(parsed.is_test or is_test_path(parsed.path))


def _basename(path: str) -> str:
    return normalize_path(path).rsplit("/", 1)[-1]


def _split_extension(name: str) -> tuple[str, str]:
    """Split a file name into ``(stem, extension)`` with the extension lowercased."""
    if "." not in name:
        return name, ""
    stem, _, suffix = name.rpartition(".")
    return stem, "." + suffix.lower()


def _source_family(extension: str) -> str:
    """Return the source family (``"python"`` / ``"js"``) implied by an extension."""
    if extension in _PYTHON_SOURCE_EXTENSIONS:
        return "python"
    if extension in _JS_SOURCE_EXTENSIONS:
        return "js"
    return "other"


def _strip_test_markers(stem: str) -> str:
    """Remove ``test``/``spec`` decoration from a file stem.

    ``test_draft`` -> ``draft``, ``user.service.spec`` -> ``user.service``,
    ``UserCard.test`` -> ``UserCard``.
    """
    text = stem
    lowered = text.lower()
    for prefix in _TEST_NAME_PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix) :]
            lowered = text.lower()
            break
    changed = True
    while changed:
        changed = False
        lowered = text.lower()
        for suffix in _TEST_NAME_SUFFIXES:
            if lowered.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)]
                changed = True
                break
    return text


def _non_test_directories(path: str) -> tuple[str, ...]:
    """Return the directory segments of ``path`` with test directories removed."""
    parts = normalize_path(path).split("/")[:-1]
    return tuple(part for part in parts if part.lower() not in _TEST_DIR_NAMES)


def _suffix_overlap(left: Sequence[str], right: Sequence[str]) -> int:
    """Length of the longest common suffix of two directory tuples."""
    count = 0
    for a, b in zip(reversed(list(left)), reversed(list(right))):
        if a.lower() != b.lower():
            break
        count += 1
    return count


# ---------------------------------------------------------------------------
# Test symbol detection
# ---------------------------------------------------------------------------


def is_test_case(symbol: ParsedSymbol, language: str) -> bool:
    """True when a symbol is an executable test case rather than a test helper.

    Recognises ``test_*`` functions and ``Test*`` classes (pytest / unittest) and
    ``*test*`` / ``*spec*`` declarations in JavaScript and TypeScript.

    Args:
        symbol: The symbol to classify.
        language: Analyzer language value of the declaring file.

    Returns:
        True for a test case.
    """
    name = (symbol.name or "").strip()
    if not name:
        return False
    lowered = name.lower()
    if language_family(language) == "python":
        if symbol.symbol_type == "class":
            return name.startswith("Test")
        return lowered == "test" or lowered.startswith("test_")
    if symbol.symbol_type == "class":
        return lowered.startswith("test") or lowered.endswith(("test", "spec"))
    words = {word for word in _WORD_SPLIT_RE.split(lowered) if word}
    return bool(words & {"test", "tests", "spec", "specs"}) or lowered.startswith("test")


def detect_test_symbols(parsed: ParsedFile) -> list[ParsedSymbol]:
    """Return the symbols of a file that are test code, flagging them ``is_test``.

    Every callable declared inside a test file counts — a fixture or a factory helper is
    test code too, and the ``symbols.is_test`` column is what keeps such symbols out of the
    "untested public API" report. Outside test files, only ``unittest.TestCase`` subclasses
    (and their ``test_*`` methods) are recognised, so a production class called
    ``TestTubeRack`` is never mistaken for a test.

    Args:
        parsed: The parsed file. Matching symbols are mutated to set ``is_test=True``.

    Returns:
        The test symbols, in source order.
    """
    if not parsed.symbols:
        return []

    in_test_file = _is_test_file(parsed)
    testcase_classes = {
        inheritance.child_qualified_name
        for inheritance in parsed.inheritance or ()
        if inheritance is not None
        and any(base in (inheritance.base_name or "") for base in _TESTCASE_BASES)
    }

    found: list[ParsedSymbol] = []
    for symbol in parsed.symbols:
        if symbol is None:
            continue
        is_test_symbol = False
        if in_test_file and symbol.symbol_type in _TEST_SYMBOL_TYPES:
            is_test_symbol = True
        elif symbol.qualified_name in testcase_classes:
            is_test_symbol = True
        elif (symbol.parent_qualified_name or "") in testcase_classes:
            is_test_symbol = True
        elif symbol.is_test:
            is_test_symbol = True

        if is_test_symbol:
            symbol.is_test = True
            found.append(symbol)
    return found


def test_framework_of(parsed: ParsedFile) -> str | None:
    """Identify the test framework a file is written against.

    Args:
        parsed: The parsed file.

    Returns:
        ``"pytest"``, ``"unittest"``, ``"jest"``, ``"vitest"``, ``"mocha"`` — or ``None``
        when the file shows no test-framework evidence at all. The JavaScript fallback is a
        heuristic: a test file using bare ``describe``/``it``/``expect`` with no framework
        import is reported as ``"jest"``, the ecosystem default.
    """
    for statement in parsed.imports or ():
        if statement is None:
            continue
        module = (statement.module or "").strip()
        framework = _FRAMEWORK_BY_MODULE.get(module)
        if framework is None:
            head = module.split(".", 1)[0].split("/", 1)[0]
            framework = _FRAMEWORK_BY_MODULE.get(head)
        if framework is not None:
            return framework

    receivers = {(call.receiver or "").strip() for call in parsed.calls or () if call is not None}
    for receiver, framework in _FRAMEWORK_BY_RECEIVER.items():
        if receiver in receivers:
            return framework

    callees = {
        callee_tail(call.callee) for call in parsed.calls or () if call is not None and call.callee
    }
    family = language_family(parsed.language)
    if family == "python":
        if any(base in callees for base in ("assertEqual", "assertTrue", "assertRaises")):
            return "unittest"
        if _is_test_file(parsed) and any(
            (symbol.name or "").startswith("test_") for symbol in parsed.symbols or ()
        ):
            return "pytest"
        return None
    if family == "js" and _is_test_file(parsed) and callees & _JS_TEST_GLOBALS:
        return "jest"
    return None


# ---------------------------------------------------------------------------
# Linking
# ---------------------------------------------------------------------------


class _RepositoryIndex:
    """Lookup tables over the non-test files of a repository."""

    def __init__(self, files: Iterable[ParsedFile]) -> None:
        self.by_name: dict[str, list[tuple[str, ParsedSymbol]]] = {}
        self.by_qualified: dict[str, tuple[str, ParsedSymbol]] = {}
        self.exported_by_path: dict[str, list[ParsedSymbol]] = {}
        self.paths_by_stem: dict[tuple[str, str], list[str]] = {}

        for parsed in files or ():
            if parsed is None or _is_test_file(parsed):
                continue
            path = normalize_path(parsed.path)
            if not path or is_generated_path(path):
                continue
            stem, extension = _split_extension(_basename(path))
            family = _source_family(extension)
            if family != "other":
                self.paths_by_stem.setdefault((family, stem.lower()), []).append(path)

            exported: list[ParsedSymbol] = []
            for symbol in parsed.symbols or ():
                if symbol is None or symbol.is_test:
                    continue
                name = (symbol.name or "").strip()
                if name:
                    self.by_name.setdefault(name, []).append((path, symbol))
                if symbol.qualified_name:
                    self.by_qualified.setdefault(symbol.qualified_name, (path, symbol))
                if (
                    symbol.is_exported
                    and symbol.symbol_type in _TESTABLE_TYPES
                    and is_public_name(name, parsed.language)
                ):
                    exported.append(symbol)
            if exported:
                self.exported_by_path[path] = exported

    def unique_by_name(self, name: str) -> tuple[str, ParsedSymbol] | None:
        """Return the only symbol with this name, or ``None`` when absent/ambiguous."""
        candidates = self.by_name.get(name or "")
        if candidates and len(candidates) == 1:
            return candidates[0]
        return None

    def candidates_by_name(self, name: str) -> list[tuple[str, ParsedSymbol]]:
        """Return every symbol declared with this bare name."""
        return list(self.by_name.get(name or "", ()))


def _resolve_by_module(
    candidates: list[tuple[str, ParsedSymbol]], module: str
) -> tuple[str, ParsedSymbol] | None:
    """Pick the candidate whose file path best matches an import specifier."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    tail = [
        part
        for part in re.split(r"[./\\]+", (module or "").strip())
        if part and part not in ("", "..")
    ]
    if not tail:
        return None
    best: tuple[int, tuple[str, ParsedSymbol]] | None = None
    for path, symbol in candidates:
        path_parts = [part.lower() for part in normalize_path(path).split("/")]
        score = sum(1 for part in tail if part.lower() in path_parts)
        if best is None or score > best[0]:
            best = (score, (path, symbol))
    if best is None or best[0] == 0:
        return None
    return best[1]


def _lookup_external(
    name: str, index_lookup: Callable[[str], list[str]] | None
) -> str | None:
    """Resolve a bare name through the caller-supplied repository index."""
    if index_lookup is None or not name:
        return None
    try:
        matches = list(index_lookup(name) or ())
    except Exception:
        logger.exception("index_lookup(%r) failed", name)
        return None
    return matches[0] if len(matches) == 1 else None


def _naming_targets(symbol: ParsedSymbol, language: str) -> list[str]:
    """Derive candidate target names from a test symbol's name.

    ``test_calculate_draft_rounds_up`` yields ``calculate_draft_rounds_up``,
    ``calculate_draft_rounds``, ``calculate_draft`` and ``calculate`` (longest first);
    ``TestUserService`` yields ``UserService``.
    """
    name = (symbol.name or "").strip()
    if not name:
        return []

    if symbol.symbol_type == "class":
        if name.startswith("Test") and len(name) > 4:
            return [name[4:]]
        if name.endswith("Test") and len(name) > 4:
            return [name[:-4]]
        if name.endswith("Spec") and len(name) > 4:
            return [name[:-4]]
        return []

    base = name
    lowered = base.lower()
    if lowered.startswith("test_"):
        base = base[5:]
    elif lowered.startswith("test") and len(base) > 4 and base[4].isupper():
        base = base[4:]
    elif lowered.endswith("_test"):
        base = base[:-5]
    else:
        return []
    if not base:
        return []

    if language_family(language) == "python" and "_" in base:
        words = base.split("_")
        return ["_".join(words[:count]) for count in range(len(words), 0, -1)]
    return [base]


def _file_naming_matches(test_path: str, index: _RepositoryIndex) -> list[str]:
    """Return source paths whose file name matches the test file's name."""
    stem, extension = _split_extension(_basename(test_path))
    family = _source_family(extension)
    if family == "other":
        return []
    source_stem = _strip_test_markers(stem)
    if not source_stem or source_stem.lower() == stem.lower():
        return []
    return list(index.paths_by_stem.get((family, source_stem.lower()), ()))


def _best_mirror(test_path: str, candidates: list[str]) -> list[str]:
    """Choose the candidate source paths that best mirror a test path's directories."""
    if not candidates:
        return []
    test_dirs = _non_test_directories(test_path)
    scored = [
        (_suffix_overlap(test_dirs, _non_test_directories(path)), path) for path in candidates
    ]
    best_score = max(score for score, _ in scored)
    return sorted(path for score, path in scored if score == best_score)


def link_tests_to_targets(
    files: list[ParsedFile],
    index_lookup: Callable[[str], list[str]] | None = None,
) -> list[TestLink]:
    """Infer ``TESTS`` relationships between test code and the symbols it exercises.

    Four strategies contribute, and a pair keeps the highest confidence any of them
    produced:

    1. **imports** (0.9) — the test file imports a repository symbol and calls it. The
       link is attributed to the test symbol containing the call.
    2. **calls** (0.85) — a test symbol calls a repository symbol whose bare name is
       unique across the repository.
    3. **naming** (0.8) — ``test_calculate_draft`` -> ``calculate_draft``,
       ``TestUserService`` -> ``UserService``, ``user.service.spec.ts`` ->
       ``user.service.ts`` (linking to that file's exported symbols).
    4. **mirroring** (0.7) — ``tests/services/test_draft.py`` <-> ``services/draft.py``,
       ``__tests__/UserCard.test.tsx`` <-> ``UserCard.tsx``.

    Args:
        files: Every parsed file of the repository version; test and source files are
            separated internally.
        index_lookup: Optional resolver from a bare symbol name to candidate qualified
            names, used when the target is not among ``files`` (for example an incremental
            analysis that only parsed the changed files). A name is only accepted when the
            lookup returns exactly one match.

    Returns:
        De-duplicated :class:`TestLink` objects ordered by descending confidence. Links
        derived from a whole file use ``test_qualified_name == "<module>"``.
    """
    index = _RepositoryIndex(files)
    best: dict[tuple[str, str, str], float] = {}

    def record(test_path: str, test_name: str, target: str, confidence: float) -> None:
        if not target or not test_path:
            return
        key = (test_path, test_name or MODULE_SCOPE, target)
        if confidence > best.get(key, 0.0):
            best[key] = confidence

    for parsed in files or ():
        if parsed is None or not _is_test_file(parsed):
            continue
        test_path = normalize_path(parsed.path)
        if not test_path:
            continue
        before = len(best)
        try:
            _link_one_file(parsed, test_path, index, index_lookup, record)
        except Exception:
            logger.exception("test linking failed for %s", test_path)
        if len(best) - before > _MAX_LINKS_PER_TEST_FILE:
            logger.warning(
                "test file %s produced %d links; downstream consumers should sample",
                test_path,
                len(best) - before,
            )

    links = [
        TestLink(
            test_qualified_name=test_name,
            target_qualified_name=target,
            confidence=confidence,
            test_path=test_path,
        )
        for (test_path, test_name, target), confidence in best.items()
    ]
    links.sort(
        key=lambda link: (
            -link.confidence,
            link.test_path,
            link.test_qualified_name,
            link.target_qualified_name,
        )
    )
    return links


def _link_one_file(
    parsed: ParsedFile,
    test_path: str,
    index: _RepositoryIndex,
    index_lookup: Callable[[str], list[str]] | None,
    record: Callable[[str, str, str, float], None],
) -> None:
    """Apply every linking strategy to a single test file."""
    language = parsed.language or ""
    test_symbols = detect_test_symbols(parsed)

    # Which enclosing test symbol references which identifier.
    references: dict[str, set[str]] = {}
    for call in parsed.calls or ():
        if call is None or not call.callee:
            continue
        enclosing = call.enclosing_qualified_name or MODULE_SCOPE
        for token in {call.callee, callee_tail(call.callee), (call.receiver or "").split(".")[0]}:
            token = (token or "").strip()
            if token:
                references.setdefault(token, set()).add(enclosing)

    # 1. imports + call of the imported name.
    for local_name, spec in imported_name_map(parsed).items():
        holders = references.get(local_name)
        if not holders:
            continue
        imported = spec.imported_name if spec.imported_name not in (None, "*") else local_name
        candidates = index.candidates_by_name(imported or local_name)
        chosen = _resolve_by_module(candidates, spec.module)
        target = chosen[1].qualified_name if chosen else None
        if target is None:
            target = _lookup_external(imported or local_name, index_lookup)
        if not target:
            continue
        for holder in holders:
            record(test_path, holder, target, CONFIDENCE_IMPORTS)

    # 2. direct, unambiguous calls from test code.
    for call in parsed.calls or ():
        if call is None or not call.callee:
            continue
        enclosing = call.enclosing_qualified_name or MODULE_SCOPE
        for token in (call.callee, callee_tail(call.callee)):
            match = index.unique_by_name((token or "").strip())
            if match is not None:
                record(test_path, enclosing, match[1].qualified_name, CONFIDENCE_CALLS)
                break

    # 3a. naming conventions on the test symbol itself.
    for symbol in test_symbols:
        for candidate in _naming_targets(symbol, language):
            match = index.unique_by_name(candidate)
            target = match[1].qualified_name if match else _lookup_external(
                candidate, index_lookup
            )
            if target:
                record(test_path, symbol.qualified_name, target, CONFIDENCE_NAMING)
                break

    # 3b/4. file-level naming and directory mirroring.
    naming_paths = _best_mirror(test_path, _file_naming_matches(test_path, index))
    for source_path in naming_paths:
        for symbol in index.exported_by_path.get(source_path, ())[:_MAX_TARGETS_PER_FILE_MATCH]:
            record(test_path, MODULE_SCOPE, symbol.qualified_name, CONFIDENCE_NAMING)

    for source_path in _mirror_candidates(test_path, index):
        if source_path in naming_paths:
            continue
        for symbol in index.exported_by_path.get(source_path, ())[:_MAX_TARGETS_PER_FILE_MATCH]:
            record(test_path, MODULE_SCOPE, symbol.qualified_name, CONFIDENCE_MIRROR)


def _mirror_candidates(test_path: str, index: _RepositoryIndex) -> list[str]:
    """Return source paths that mirror the test path's directory layout."""
    stem, extension = _split_extension(_basename(test_path))
    family = _source_family(extension)
    if family == "other":
        return []
    source_stem = _strip_test_markers(stem)
    if not source_stem:
        return []
    candidates = list(index.paths_by_stem.get((family, source_stem.lower()), ()))
    return _best_mirror(test_path, candidates)


# ---------------------------------------------------------------------------
# Coverage reporting
# ---------------------------------------------------------------------------


def coverage_by_symbol(
    files: Iterable[ParsedFile], links: Iterable[TestLink]
) -> dict[str, list[TestLink]]:
    """Group test links by the symbol they cover.

    Args:
        files: Parsed files of the repository version.
        links: Links produced by :func:`link_tests_to_targets`.

    Returns:
        ``{target_qualified_name: [links]}`` with each list ordered by descending
        confidence. Every non-test symbol declared in ``files`` is present, mapping to an
        empty list when nothing covers it, so the dictionary doubles as a coverage map.
    """
    coverage: dict[str, list[TestLink]] = {}
    for parsed in files or ():
        if parsed is None or _is_test_file(parsed):
            continue
        for symbol in parsed.symbols or ():
            if symbol is None or symbol.is_test or not symbol.qualified_name:
                continue
            coverage.setdefault(symbol.qualified_name, [])

    for link in links or ():
        if link is None or not link.target_qualified_name:
            continue
        coverage.setdefault(link.target_qualified_name, []).append(link)

    for entries in coverage.values():
        entries.sort(key=lambda link: (-link.confidence, link.test_path, link.test_qualified_name))
    return coverage


def untested_symbols(
    files: Iterable[ParsedFile],
    links: Iterable[TestLink],
    *,
    only_exported: bool = True,
    min_confidence: float = 0.0,
) -> list[tuple[str, ParsedSymbol]]:
    """Return the symbols no test appears to exercise.

    Trivial members (``__init__``, ``__repr__``, ``constructor``, ``render`` ...),
    generated files and test code itself are excluded, so the result is directly usable as
    the evidence for a ``missing_test`` finding.

    Args:
        files: Parsed files of the repository version.
        links: Links produced by :func:`link_tests_to_targets`.
        only_exported: Restrict the result to the public API (exported symbols with public
            names). Set False to include private helpers.
        min_confidence: Ignore links weaker than this, so a repository can demand strong
            evidence before considering a symbol covered.

    Returns:
        ``[(file_path, symbol), ...]`` ordered by path then source position.
    """
    covered = {
        link.target_qualified_name
        for link in links or ()
        if link is not None and link.confidence >= min_confidence
    }

    results: list[tuple[str, ParsedSymbol]] = []
    for parsed in files or ():
        if parsed is None or _is_test_file(parsed):
            continue
        path = normalize_path(parsed.path)
        if not path or is_generated_path(path):
            continue
        for symbol in parsed.symbols or ():
            if symbol is None or symbol.is_test:
                continue
            if symbol.symbol_type not in _TESTABLE_TYPES:
                continue
            name = (symbol.name or "").strip()
            if not name or name in _UNTESTABLE_NAMES:
                continue
            if only_exported and (
                not symbol.is_exported or not is_public_name(name, parsed.language)
            ):
                continue
            if symbol.qualified_name in covered:
                continue
            results.append((path, symbol))

    results.sort(key=lambda item: (item[0], item[1].span.start_line, item[1].qualified_name))
    return results
