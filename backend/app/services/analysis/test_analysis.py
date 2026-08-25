"""Which tests relate to the changed code -- and which changed code nothing tests.

**This module infers linkage. It does not measure coverage.** CodeLens never executes a
repository's test suite (ADR-0013), so it cannot know which lines a test actually exercised.
What it *can* know, from parsing alone, is that a test file imports a symbol and calls it,
or that ``tests/test_draft.py::test_calculate`` is named after ``draft.py::calculate``. That
is a strong, useful signal -- and it is a different claim from "83% covered".

Everything user-facing here therefore says **related tests**. The one number that looks like
a percentage, :attr:`TestAnalysis.coverage_ratio`, is the fraction of *changed declarations
that have at least one related test*, and every string that renders it says so. Calling it
"coverage" in the UI would be a lie a reviewer could act on, and the moment CodeLens is
caught lying about tests it stops being trusted about anything.

Two sources of linkage, in order of confidence:

1. **``tests`` edges from the dependency graph.** Written at index time by
   :func:`codelens_analyzer.graph.builder.add_test_edges` from
   ``extractors.tests.link_tests_to_targets``: a test that imports and calls the symbol.
   Edges point test -> code under test, so the tests of a symbol are the sources of its
   incoming ``tests`` edges.
2. **Naming and path heuristics**, consulted only for declarations the graph could not
   link, and bounded to :data:`MAX_HEURISTIC_LOOKUPS` lookups so one enormous pull request
   cannot turn this into a table scan.

Declarations a pull request *adds* are handled too, and they matter most: a brand-new
function with no test is the single most actionable thing this analysis can report. They
have no row in the baseline index -- they did not exist when it was built -- so they are
picked up from the diff instead, and can only ever be linked by the naming heuristic.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.core.logging import get_logger
from app.models.enums import RelationshipType, SymbolType
from app.repositories.relationship import RelationshipRepo
from app.repositories.symbol import SymbolRepo, symbol_node_id

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from sqlalchemy.orm import Session

    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol
    from app.services.analysis.diff_analysis import DiffAnalysis

__all__ = [
    "MAX_HEURISTIC_LOOKUPS",
    "MAX_SUGGESTIONS",
    "UNTESTABLE_SYMBOL_TYPES",
    "RelatedTest",
    "TestAnalysis",
    "UncoveredSymbol",
    "analyse_tests",
    "suggest_test_names",
]

logger = get_logger(__name__)

#: Declarations that nobody writes a unit test for. Excluding them keeps the ratio honest:
#: counting every module and every re-exported constant as "untested" would drown the
#: functions that genuinely need a test.
UNTESTABLE_SYMBOL_TYPES: frozenset[SymbolType] = frozenset(
    {
        SymbolType.MODULE,
        SymbolType.VARIABLE,
        SymbolType.CONSTANT,
        SymbolType.TYPE_ALIAS,
        SymbolType.PROPERTY,
    }
)

#: How many declarations may fall back to the naming heuristic. The graph handles the rest,
#: and the rule layer never emits more than 25 missing-test findings anyway, so a higher cap
#: would buy nothing but query time on a 400-file pull request.
MAX_HEURISTIC_LOOKUPS = 25

#: Cap on the human-readable suggestions returned. A reviewer acts on three; a wall of
#: thirty is noise (ADR-0009).
MAX_SUGGESTIONS = 10

#: Test-symbol name shapes recognised by the heuristic, as format templates over the
#: snake_cased short name of the declaration under test.
_TEST_NAME_TEMPLATES: tuple[str, ...] = ("test_{name}", "{name}_test", "test{name}", "{name}test")

_WORD_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")


# ======================================================================================
# Value objects
# ======================================================================================


@dataclass(slots=True)
class RelatedTest:
    """One test believed to exercise a changed declaration.

    Attributes:
        test_qualified_name: Qualified name of the test declaration.
        test_file_path: Repository-relative path of the test file.
        target_qualified_name: The changed declaration it relates to.
        confidence: ``0..1``. Graph-derived links carry the resolver's own confidence;
            heuristic links are capped well below it, because a name match is a guess.
        source: ``"graph"`` (a ``tests`` edge) or ``"naming"`` (a name/path heuristic).
        test_symbol_id: Primary key of the test declaration, when it is known.
    """

    test_qualified_name: str
    test_file_path: str
    target_qualified_name: str
    confidence: float = 1.0
    source: str = "graph"
    test_symbol_id: uuid.UUID | None = None


@dataclass(slots=True)
class UncoveredSymbol:
    """A changed declaration with no related test, located for the finding renderer.

    Field names match what :func:`app.services.risk.rules.missing_test_findings` looks for
    when it resolves a symbol's file and line, so this list can be passed straight through.
    """

    qualified_name: str
    file_path: str
    start_line: int | None = None
    symbol_type: str = ""

    @property
    def node_id(self) -> str:
        """Graph node id of the declaration."""
        return symbol_node_id(self.file_path, self.qualified_name)


@dataclass(slots=True)
class TestAnalysis:
    """Inferred test linkage for one pull request.

    Attributes:
        tests_affected: Distinct test declarations related to the changed code.
        tests_changed: Test files this pull request itself touched.
        covered_symbols: Qualified names of changed declarations with at least one related
            test.
        uncovered_symbols: Qualified names of changed declarations with none.
        coverage_ratio: ``len(covered) / len(considered)`` -- the fraction of changed
            declarations that have a related test. **Inferred linkage, not measured
            coverage** (ADR-0013); every rendering of it must say so.
        related_test_files: Repository-relative paths of the test files involved.
        suggestions: Human-readable next steps, capped at :data:`MAX_SUGGESTIONS`.
        related_tests: The individual links, with their provenance and confidence.
        missing_tests: The uncovered declarations, located for the finding renderer.
        considered: How many changed declarations were eligible for a test at all.
    """

    tests_affected: int = 0
    tests_changed: int = 0
    covered_symbols: list[str] = field(default_factory=list)
    uncovered_symbols: list[str] = field(default_factory=list)
    coverage_ratio: float = 0.0
    related_test_files: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    related_tests: list[RelatedTest] = field(default_factory=list)
    missing_tests: list[UncoveredSymbol] = field(default_factory=list)
    considered: int = 0

    @property
    def has_related_tests(self) -> bool:
        """True when at least one changed declaration has a related test."""
        return bool(self.covered_symbols)

    def summary_sentence(self) -> str:
        """Render the linkage as a sentence that never overclaims.

        Returns:
            A sentence phrased in terms of *related tests*, safe to put in a check-run
            summary or a review comment.
        """
        if not self.considered:
            return "No testable declarations changed, so no tests were expected."
        covered = len(self.covered_symbols)
        percent = round(self.coverage_ratio * 100)
        return (
            f"{covered} of {self.considered} changed declarations have a related test "
            f"({percent}% by inferred linkage, not measured coverage); "
            f"{self.tests_changed} test file(s) changed in this pull request."
        )

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serialisable summary for ``pr_analyses.signals``."""
        return {
            "tests_affected": self.tests_affected,
            "tests_changed": self.tests_changed,
            "related_test_files": list(self.related_test_files),
            "inferred_linkage_ratio": round(self.coverage_ratio, 4),
            "covered_symbols": len(self.covered_symbols),
            "uncovered_symbols": len(self.uncovered_symbols),
            "considered": self.considered,
        }


# ======================================================================================
# Naming helpers
# ======================================================================================


def _short_name(qualified_name: str) -> str:
    """Last segment of a qualified name (``"a.b.calculate"`` -> ``"calculate"``)."""
    text = str(qualified_name or "")
    for separator in (".", "/", "#", ":"):
        if separator in text:
            text = text.rsplit(separator, 1)[-1]
    return text or str(qualified_name or "")


def _snake(name: str) -> str:
    """Convert an identifier to a ``lower_snake_case`` fragment usable in a test name."""
    spaced = _CAMEL_RE.sub("_", str(name))
    return _WORD_RE.sub("_", spaced.lower()).strip("_") or "symbol"


def suggest_test_names(qualified_name: str) -> list[str]:
    """Return the test function names a reviewer would expect for a declaration.

    Args:
        qualified_name: The declaration that needs a test.

    Returns:
        Two names: the happy path and the failure path. Deliberately opinionated -- a
        suggestion a reviewer can paste is worth more than a paragraph of advice.
    """
    stem = _snake(_short_name(qualified_name))
    return [f"test_{stem}_happy_path", f"test_{stem}_handles_invalid_input"]


def _name_candidates(qualified_name: str) -> tuple[str, ...]:
    """Return the test-symbol names that would plausibly cover a declaration."""
    stem = _snake(_short_name(qualified_name))
    compact = stem.replace("_", "")
    return tuple(
        dict.fromkeys(
            template.format(name=value)
            for value in (stem, compact)
            for template in _TEST_NAME_TEMPLATES
        )
    )


def _is_test_symbol(symbol: Symbol) -> bool:
    """Decide whether a symbol is test code, trusting the file when the symbol is silent."""
    if bool(getattr(symbol, "is_test", False)):
        return True
    return bool(getattr(getattr(symbol, "file", None), "is_test", False))


def _file_path(symbol: Symbol) -> str:
    """Return the repository-relative path of the file declaring ``symbol``."""
    return str(getattr(getattr(symbol, "file", None), "path", "") or "")


def _testable(symbol: Symbol) -> bool:
    """Decide whether a changed declaration is something a test could reasonably cover."""
    if _is_test_symbol(symbol):
        return False
    return symbol.type not in UNTESTABLE_SYMBOL_TYPES


# ======================================================================================
# Analysis
# ======================================================================================


def _graph_links(
    db: Session,
    version_id: uuid.UUID,
    targets: dict[uuid.UUID, Symbol],
) -> tuple[dict[uuid.UUID, list[RelatedTest]], set[uuid.UUID]]:
    """Resolve the ``tests`` edges pointing at the changed declarations.

    Returns:
        ``(links_by_target_id, test_symbol_ids)``. Edges are read in one batched query and
        the test declarations behind them in a second, so the cost is two round trips
        regardless of how many declarations changed.
    """
    links: dict[uuid.UUID, list[RelatedTest]] = {}
    if not targets:
        return links, set()

    edges = RelationshipRepo(db).direct_edges_for_symbols(
        version_id, list(targets), types=[RelationshipType.TESTS]
    )
    relevant = [
        edge
        for edge in edges
        if edge.target_symbol_id in targets and edge.source_symbol_id not in targets
    ]
    if not relevant:
        return links, set()

    test_symbols = {
        symbol.id: symbol
        for symbol in SymbolRepo(db).by_ids(
            [edge.source_symbol_id for edge in relevant], version_id=version_id, with_file=True
        )
    }
    seen: set[uuid.UUID] = set()
    for edge in relevant:
        if edge.target_symbol_id is None:
            continue
        test_symbol = test_symbols.get(edge.source_symbol_id)
        target = targets.get(edge.target_symbol_id)
        if test_symbol is None or target is None:
            continue
        seen.add(test_symbol.id)
        links.setdefault(target.id, []).append(
            RelatedTest(
                test_qualified_name=str(test_symbol.qualified_name),
                test_file_path=_file_path(test_symbol),
                target_qualified_name=str(target.qualified_name),
                confidence=float(edge.confidence or 0.0),
                source="graph",
                test_symbol_id=test_symbol.id,
            )
        )
    return links, seen


def _heuristic_links(
    db: Session,
    version_id: uuid.UUID,
    unlinked: Sequence[Symbol],
) -> tuple[dict[uuid.UUID, list[RelatedTest]], set[uuid.UUID]]:
    """Look for tests *named after* the declarations the graph could not link.

    Bounded to :data:`MAX_HEURISTIC_LOOKUPS` declarations, one indexed lookup each. A match
    is recorded at low confidence on purpose: ``test_calculate`` probably tests
    ``calculate``, but "probably" is exactly the word, and the risk engine should treat it
    as weaker evidence than a resolved import-and-call edge.
    """
    links: dict[uuid.UUID, list[RelatedTest]] = {}
    matched: set[uuid.UUID] = set()
    if not unlinked:
        return links, matched

    symbols = SymbolRepo(db)
    for target in unlinked[:MAX_HEURISTIC_LOOKUPS]:
        wanted = _name_candidates(target.qualified_name)
        found: Symbol | None = None
        for candidate_name in wanted:
            for hit in symbols.search(version_id, candidate_name, limit=5):
                if hit.id == target.id or not _is_test_symbol(hit):
                    continue
                if _snake(hit.name) in wanted or _snake(_short_name(hit.qualified_name)) in wanted:
                    found = hit
                    break
            if found is not None:
                break
        if found is None:
            continue
        matched.add(found.id)
        links.setdefault(target.id, []).append(
            RelatedTest(
                test_qualified_name=str(found.qualified_name),
                test_file_path=_file_path(found),
                target_qualified_name=str(target.qualified_name),
                confidence=0.45,
                source="naming",
                test_symbol_id=found.id,
            )
        )
    if len(unlinked) > MAX_HEURISTIC_LOOKUPS:
        logger.debug(
            "tests.heuristic_capped",
            unlinked=len(unlinked),
            cap=MAX_HEURISTIC_LOOKUPS,
        )
    return links, matched


def _added_declarations(diff: DiffAnalysis | None, *, indexed: set[str]) -> list[UncoveredSymbol]:
    """Return the declarations this pull request *added*, as located candidates.

    Added declarations cannot appear in ``changed_symbols`` -- those rows come from the
    baseline snapshot, which predates them. Skipping them would silently exclude exactly
    the code most likely to be untested.

    Args:
        diff: The diff analysis, or ``None`` when one is not available.
        indexed: Qualified names already covered by the baseline-backed pass, so a symbol
            is never considered twice.

    Returns:
        One entry per added, non-test declaration, in diff order.
    """
    if diff is None:
        return []
    test_files = set(diff.test_files_changed)
    seen: set[str] = set()
    out: list[UncoveredSymbol] = []
    for change in diff.changed_symbols:
        if change.change_kind != "added" or change.file_path in test_files:
            continue
        name = str(change.qualified_name or "")
        if not name or name in indexed or name in seen:
            continue
        seen.add(name)
        parsed = diff.head_files.get(change.file_path)
        line = _declaration_line(parsed, name)
        out.append(
            UncoveredSymbol(qualified_name=name, file_path=change.file_path, start_line=line)
        )
    return out


def _declaration_line(parsed: object, qualified_name: str) -> int | None:
    """Find a declaration's 1-based line in a head parse, or ``None``."""
    for symbol in getattr(parsed, "symbols", ()) or ():
        if symbol.qualified_name == qualified_name:
            return int(symbol.span.start_line)
    return None


def _link_added(
    db: Session,
    version_id: uuid.UUID,
    added: Sequence[UncoveredSymbol],
) -> tuple[list[str], list[UncoveredSymbol]]:
    """Try to find a test named after each added declaration.

    Only the naming heuristic is available here: an added declaration has no row in the
    baseline snapshot, so it has no ``tests`` edge either.

    Returns:
        ``(covered qualified names, still-uncovered declarations)``.
    """
    covered: list[str] = []
    uncovered: list[UncoveredSymbol] = []
    if not added:
        return covered, uncovered

    symbols = SymbolRepo(db)
    for candidate in added[:MAX_HEURISTIC_LOOKUPS]:
        wanted = _name_candidates(candidate.qualified_name)
        matched = False
        for name in wanted:
            for hit in symbols.search(version_id, name, limit=5):
                if _is_test_symbol(hit) and _snake(hit.name) in wanted:
                    matched = True
                    break
            if matched:
                break
        if matched:
            covered.append(candidate.qualified_name)
        else:
            uncovered.append(candidate)
    uncovered.extend(added[MAX_HEURISTIC_LOOKUPS:])
    return covered, uncovered


def _build_suggestions(uncovered: Sequence[UncoveredSymbol], tests_changed: int) -> list[str]:
    """Render the next steps a reviewer can act on, phrased as *related tests*."""
    if not uncovered:
        return []
    suggestions = [
        f"Add a test that exercises `{_short_name(item.qualified_name)}` "
        f"({item.file_path}:{item.start_line or '?'}) -- "
        f"for example `{suggest_test_names(item.qualified_name)[0]}`."
        for item in uncovered[:MAX_SUGGESTIONS]
    ]
    if not tests_changed:
        suggestions.insert(
            0,
            "This pull request changes no test file. Consider adding or updating the tests "
            "related to the declarations it touches.",
        )
    return suggestions[:MAX_SUGGESTIONS]


def analyse_tests(
    db: Session,
    version: RepositoryVersion,
    changed_symbols: Iterable[Symbol],
    diff: DiffAnalysis | None = None,
) -> TestAnalysis:
    """Work out which tests relate to the changed declarations, and which have none.

    Args:
        db: An open session. Nothing here commits.
        version: The snapshot whose ``tests`` edges and test files are consulted --
            normally the baseline index, which is where the linkage was built.
        changed_symbols: The declarations this pull request touched, as ``symbols`` rows
            (``SymbolRepo.changed_symbols``), with their files loaded.
        diff: The diff analysis, used only for ``tests_changed``. Optional so this function
            can be exercised without a clone.

    Returns:
        A :class:`TestAnalysis`. Every count is about *inferred* linkage: nothing in this
        pipeline runs a test (ADR-0013).
    """
    targets: dict[uuid.UUID, Symbol] = {
        symbol.id: symbol for symbol in changed_symbols if _testable(symbol)
    }
    tests_changed = len(getattr(diff, "test_files_changed", ()) or ()) if diff else 0
    added = _added_declarations(
        diff, indexed={symbol.qualified_name for symbol in targets.values()}
    )

    if not targets and not added:
        analysis = TestAnalysis(tests_changed=tests_changed)
        logger.info(
            "tests.analysed",
            repository_version_id=str(version.id),
            considered=0,
            tests_changed=tests_changed,
        )
        return analysis

    graph_links, graph_test_ids = _graph_links(db, version.id, targets)
    unlinked = [symbol for symbol_id, symbol in targets.items() if symbol_id not in graph_links]
    name_links, name_test_ids = _heuristic_links(db, version.id, unlinked)

    links: dict[uuid.UUID, list[RelatedTest]] = {**graph_links}
    for symbol_id, found in name_links.items():
        links.setdefault(symbol_id, []).extend(found)

    covered: list[str] = []
    uncovered: list[UncoveredSymbol] = []
    related: list[RelatedTest] = []
    files: dict[str, None] = {}
    for symbol_id, symbol in targets.items():
        linked = links.get(symbol_id) or []
        if linked:
            covered.append(str(symbol.qualified_name))
            related.extend(linked)
            for link in linked:
                if link.test_file_path:
                    files.setdefault(link.test_file_path, None)
            continue
        uncovered.append(
            UncoveredSymbol(
                qualified_name=str(symbol.qualified_name),
                file_path=_file_path(symbol),
                start_line=int(symbol.start_line or 0) or None,
                symbol_type=str(getattr(symbol.type, "value", symbol.type) or ""),
            )
        )

    added_covered, added_uncovered = _link_added(db, version.id, added)
    covered.extend(added_covered)
    uncovered.extend(added_uncovered)
    considered = len(targets) + len(added)
    analysis = TestAnalysis(
        tests_affected=len(graph_test_ids | name_test_ids),
        tests_changed=tests_changed,
        covered_symbols=covered,
        uncovered_symbols=[item.qualified_name for item in uncovered],
        coverage_ratio=(len(covered) / considered) if considered else 0.0,
        related_test_files=sorted(files),
        suggestions=_build_suggestions(uncovered, tests_changed),
        related_tests=related,
        missing_tests=uncovered,
        considered=considered,
    )
    logger.info(
        "tests.analysed",
        repository_version_id=str(version.id),
        considered=considered,
        related_tests=len(related),
        graph_links=len(graph_links),
        heuristic_links=len(name_links),
        uncovered=len(uncovered),
        added_declarations=len(added),
        tests_changed=tests_changed,
    )
    return analysis
