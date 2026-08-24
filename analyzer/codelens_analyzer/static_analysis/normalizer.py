from __future__ import annotations

# Normalisation, de-duplication and diff-scoping for external tool output.
#
# Six tools, six severity vocabularies ("ERROR", 2, "moderate", "high", nothing at all)
# and six ways of naming a rule. This module is the single place where those become the
# `Severity` and `FindingCategory` values from build-contract section 2, so nothing
# downstream — risk engine, ML features, GitHub publisher — ever branches on tool identity.
#
# It also owns the two functions that decide what a reviewer actually sees:
#
#   * `finding_fingerprint` / `dedupe` — the same issue reported by ruff and semgrep, or
#     by two batches of the same run, must collapse into one comment. The fingerprint is
#     deliberately *line-insensitive*: inserting an import at the top of a file shifts
#     every line number, and a shifted duplicate is still a duplicate.
#   * `filter_to_changed_lines` — a pull-request review may only comment on lines the pull
#     request touched. A repository with 4 000 pre-existing lint violations must produce
#     zero noise; only the handful introduced by the diff (plus a small context window
#     around it) survive.
import hashlib
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..languages import normalize_path
from ..models import DiffResult
from .base import CATEGORIES, SEVERITY_ORDER, ToolFinding

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "CATEGORIES",
    "DEFAULT_CATEGORY",
    "DEFAULT_SEVERITY",
    "RULE_CATEGORY_MAP",
    "SEVERITY_MAP",
    "SEVERITY_ORDER",
    "changed_lines_from_diff",
    "dedupe",
    "filter_to_changed_lines",
    "finding_fingerprint",
    "group_by_path",
    "max_severity",
    "merge",
    "normalize_message",
    "severity_at_least",
    "severity_rank",
    "sort_findings",
    "summarize",
    "to_category",
    "to_severity",
]

#: Severity used when a tool reports something unrecognised.
DEFAULT_SEVERITY = "medium"

#: Category used when a rule cannot be classified more precisely.
DEFAULT_CATEGORY = "lint"

# Category values (mirrors app.models.enums.FindingCategory).
_SECURITY = "security"
_LINT = "lint"
_TYPE_ERROR = "type_error"
_COMPLEXITY = "complexity"
_PERFORMANCE = "performance"
_DOCUMENTATION = "documentation"
_ARCHITECTURE = "architecture"
_DUPLICATION = "duplication"
_VULNERABLE_DEPENDENCY = "vulnerable_dependency"


# ---------------------------------------------------------------------------
# Severity
# ---------------------------------------------------------------------------

#: Per-tool raw severity -> canonical severity. Keys are lowercased before lookup.
SEVERITY_MAP: dict[str, dict[str, str]] = {
    "ruff": {
        "error": "high",
        "warning": "medium",
        "convention": "low",
        "refactor": "low",
        "info": "info",
    },
    "mypy": {
        "error": "medium",
        "warning": "low",
        "note": "info",
    },
    "semgrep": {
        "error": "high",
        "warning": "medium",
        "info": "low",
        "inventory": "info",
        "experiment": "info",
    },
    "eslint": {
        "2": "high",
        "1": "medium",
        "0": "info",
        "error": "high",
        "warn": "medium",
        "warning": "medium",
        "off": "info",
    },
    "npm-audit": {
        "critical": "critical",
        "high": "high",
        "moderate": "medium",
        "medium": "medium",
        "low": "low",
        "info": "info",
    },
    "pip-audit": {
        "critical": "critical",
        "high": "high",
        "moderate": "medium",
        "medium": "medium",
        "low": "low",
        "unknown": "high",
    },
}


def severity_rank(severity: str) -> int:
    """Return the ordinal of ``severity`` in :data:`SEVERITY_ORDER` (higher is worse)."""
    try:
        return SEVERITY_ORDER.index(severity)
    except ValueError:
        return SEVERITY_ORDER.index(DEFAULT_SEVERITY)


def severity_at_least(severity: str, minimum: str) -> bool:
    """True when ``severity`` is at least as urgent as ``minimum``.

    Used by the publisher to honour ``settings.min_severity_to_publish``.
    """
    return severity_rank(severity) >= severity_rank(minimum)


def to_severity(tool: str, raw: Any, default: str = DEFAULT_SEVERITY) -> str:
    """Map a tool-native severity onto a canonical :data:`SEVERITY_ORDER` value.

    Args:
        tool: Tool name (``"eslint"``, ``"semgrep"``, ...).
        raw: Whatever the tool reported — a string, an int (eslint), or ``None``.
        default: Value returned when nothing matches.

    Returns:
        One of ``"info"``, ``"low"``, ``"medium"``, ``"high"``, ``"critical"``.
    """
    if raw is None:
        return default
    key = str(raw).strip().lower()
    if not key:
        return default
    mapped = SEVERITY_MAP.get(tool, {}).get(key)
    if mapped is not None:
        return mapped
    if key in SEVERITY_ORDER:
        return key
    return default


def max_severity(findings: Iterable[ToolFinding], default: str = "info") -> str:
    """Return the highest severity among ``findings``."""
    best = default
    for finding in findings:
        if severity_rank(finding.severity) > severity_rank(best):
            best = finding.severity
    return best


# ---------------------------------------------------------------------------
# Category
# ---------------------------------------------------------------------------

#: Per-tool rule identifier -> category.
#:
#: ``ruff`` keys are rule *prefixes*: lookup strips trailing digits one at a time, so
#: ``E902`` tries ``E902``, ``E90``, ``E9`` then ``E`` — and never strips letters, so
#: ``SIM102`` can never fall through to the bandit (``S``) security bucket.
#:
#: ``eslint`` keys are either a full rule id or a plugin namespace (``security/``).
RULE_CATEGORY_MAP: dict[str, dict[str, str]] = {
    "ruff": {
        # security (flake8-bandit)
        "S": _SECURITY,
        # correctness / style
        "F": _LINT,
        "E": _LINT,
        "W": _LINT,
        "B": _LINT,
        "A": _LINT,
        "N": _LINT,
        "Q": _LINT,
        "G": _LINT,
        "I": _LINT,
        "T10": _LINT,
        "T20": _LINT,
        "TD": _LINT,
        "FIX": _LINT,
        "ERA": _LINT,
        "EM": _LINT,
        "EXE": _LINT,
        "FA": _LINT,
        "FBT": _LINT,
        "FLY": _LINT,
        "FURB": _LINT,
        "ICN": _LINT,
        "INT": _LINT,
        "ISC": _LINT,
        "LOG": _LINT,
        "PGH": _LINT,
        "PIE": _LINT,
        "PT": _LINT,
        "PTH": _LINT,
        "PYI": _LINT,
        "RET": _LINT,
        "RSE": _LINT,
        "RUF": _LINT,
        "SIM": _LINT,
        "SLOT": _LINT,
        "TRY": _LINT,
        "UP": _LINT,
        "YTT": _LINT,
        "COM": _LINT,
        "DJ": _LINT,
        "DTZ": _LINT,
        "BLE": _LINT,
        "ASYNC": _LINT,
        "NPY": _LINT,
        "PD": _LINT,
        "AIR": _LINT,
        "PLC": _LINT,
        "PLE": _LINT,
        "PLW": _LINT,
        # typing
        "ANN": _TYPE_ERROR,
        "TC": _TYPE_ERROR,
        "TCH": _TYPE_ERROR,
        # complexity
        "C90": _COMPLEXITY,
        "PLR": _COMPLEXITY,
        # performance
        "PERF": _PERFORMANCE,
        "C4": _PERFORMANCE,
        # documentation
        "D": _DOCUMENTATION,
        "DOC": _DOCUMENTATION,
        # architecture / boundaries
        "TID": _ARCHITECTURE,
        "INP": _ARCHITECTURE,
        "SLF": _ARCHITECTURE,
        "ARG": _LINT,
    },
    "eslint": {
        "security": _SECURITY,
        "no-secrets": _SECURITY,
        "no-eval": _SECURITY,
        "no-implied-eval": _SECURITY,
        "no-new-func": _SECURITY,
        "no-script-url": _SECURITY,
        "xss": _SECURITY,
        "@typescript-eslint": _TYPE_ERROR,
        "complexity": _COMPLEXITY,
        "max-depth": _COMPLEXITY,
        "max-lines": _COMPLEXITY,
        "max-lines-per-function": _COMPLEXITY,
        "max-nested-callbacks": _COMPLEXITY,
        "max-params": _COMPLEXITY,
        "max-statements": _COMPLEXITY,
        "import": _ARCHITECTURE,
        "boundaries": _ARCHITECTURE,
        "jsdoc": _DOCUMENTATION,
        "valid-jsdoc": _DOCUMENTATION,
        "require-jsdoc": _DOCUMENTATION,
        "sonarjs": _DUPLICATION,
        "react-hooks": _LINT,
    },
    "semgrep": {
        "security": _SECURITY,
        "vuln": _SECURITY,
        "secrets": _SECURITY,
        "correctness": _LINT,
        "best-practice": _LINT,
        "maintainability": _LINT,
        "portability": _LINT,
        "performance": _PERFORMANCE,
        "compatibility": _LINT,
    },
    "mypy": {},
    "npm-audit": {},
    "pip-audit": {},
}

#: Tools whose every finding has a fixed category.
_FIXED_CATEGORY: dict[str, str] = {
    "mypy": _TYPE_ERROR,
    "npm-audit": _VULNERABLE_DEPENDENCY,
    "pip-audit": _VULNERABLE_DEPENDENCY,
}

_RULE_SPLIT_RE = re.compile(r"^([A-Za-z_]+)(\d*)")


def prefix_lookup(table: Mapping[str, str], rule_id: str, default: str | None = None) -> str | None:
    """Resolve ``rule_id`` against a table of alphabetic-prefix keys.

    Digits are stripped from the right one at a time (``E902`` -> ``E90`` -> ``E9`` ->
    ``E``); letters are never stripped, so ``SIM102`` cannot be misread as the bandit
    ``S`` (security) family. Returns ``default`` when nothing matches.
    """
    if not rule_id:
        return default
    match = _RULE_SPLIT_RE.match(rule_id.strip())
    if match is None:
        return default
    letters, digits = match.group(1), match.group(2)
    for cut in range(len(digits), -1, -1):
        found = table.get(letters + digits[:cut])
        if found is not None:
            return found
    return default


def _eslint_category(rule_id: str) -> str:
    """Classify an eslint rule id (``plugin/rule`` or a core rule name)."""
    table = RULE_CATEGORY_MAP["eslint"]
    direct = table.get(rule_id)
    if direct is not None:
        return direct
    namespace = rule_id.split("/", 1)[0] if "/" in rule_id else ""
    if namespace:
        found = table.get(namespace)
        if found is not None:
            return found
    tail = rule_id.rsplit("/", 1)[-1]
    if tail.startswith("no-unsafe-") or tail in {"no-explicit-any", "no-implicit-any"}:
        return _TYPE_ERROR
    if tail.startswith(("max-", "complexity")):
        return _COMPLEXITY
    return DEFAULT_CATEGORY


def _semgrep_category(rule_id: str, raw: Mapping[str, Any] | None) -> str:
    """Classify a semgrep result from its metadata, falling back to its rule id."""
    metadata: Mapping[str, Any] = {}
    if raw:
        extra = raw.get("extra")
        if isinstance(extra, Mapping):
            candidate = extra.get("metadata")
            if isinstance(candidate, Mapping):
                metadata = candidate
        elif isinstance(raw.get("metadata"), Mapping):
            metadata = raw["metadata"]

    if metadata.get("cwe") or metadata.get("owasp") or metadata.get("vulnerability_class"):
        return _SECURITY
    category = metadata.get("category")
    if isinstance(category, str):
        found = RULE_CATEGORY_MAP["semgrep"].get(category.strip().lower())
        if found is not None:
            return found
    lowered = rule_id.lower()
    for token, mapped in RULE_CATEGORY_MAP["semgrep"].items():
        if token in lowered:
            return mapped
    return DEFAULT_CATEGORY


def to_category(tool: str, rule_id: str | None, raw: Mapping[str, Any] | None = None) -> str:
    """Map a tool-native rule identifier onto a ``FindingCategory`` value.

    Args:
        tool: Tool name.
        rule_id: The tool's rule identifier, if any.
        raw: The tool's original record; consulted for tools that carry the classification
            in metadata rather than in the rule name (semgrep's ``metadata.category`` and
            ``metadata.cwe``).

    Returns:
        A ``FindingCategory`` value; ``"lint"`` when nothing more specific is known.
    """
    fixed = _FIXED_CATEGORY.get(tool)
    if fixed is not None:
        return fixed

    identifier = (rule_id or "").strip()
    if tool == "semgrep":
        return _semgrep_category(identifier, raw)
    if tool == "eslint":
        return _eslint_category(identifier) if identifier else DEFAULT_CATEGORY
    if tool == "ruff":
        found = prefix_lookup(RULE_CATEGORY_MAP["ruff"], identifier, DEFAULT_CATEGORY)
        return found if found in CATEGORIES else DEFAULT_CATEGORY

    table = RULE_CATEGORY_MAP.get(tool)
    if table:
        found = prefix_lookup(table, identifier, DEFAULT_CATEGORY)
        if found in CATEGORIES:
            return found
    return DEFAULT_CATEGORY


# ---------------------------------------------------------------------------
# Fingerprinting and de-duplication
# ---------------------------------------------------------------------------

#: Embedded line references, stripped so a shifted finding keeps its identity.
_LINE_REFERENCE_RE = re.compile(r"(?i)\b(?:line|row|col|column)s?\s*[:#]?\s*\d+")

#: `path:12:5` style positions inside a message.
_POSITION_RE = re.compile(r":\d+(?::\d+)?(?=\D|$)")

#: Hex blobs / long digit runs (temporary names, ids) that vary between runs.
_VOLATILE_TOKEN_RE = re.compile(r"\b(?:0x[0-9a-f]+|[0-9a-f]{16,})\b", re.IGNORECASE)

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_message(message: str) -> str:
    """Reduce a tool message to a stable, line-insensitive form.

    Case, whitespace, embedded line/column references and volatile hex ids are removed;
    everything else — including counts and identifier names — is preserved, so two
    genuinely different violations of the same rule in the same file stay distinct.
    """
    if not message:
        return ""
    text = message.strip().lower()
    text = _LINE_REFERENCE_RE.sub("line", text)
    text = _POSITION_RE.sub("", text)
    text = _VOLATILE_TOKEN_RE.sub("#", text)
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip(" .;:")


def finding_fingerprint(f: ToolFinding) -> str:
    """Return the stable de-duplication key for a finding (64 hex characters).

    The key is ``sha256(tool | rule_id | path | normalised message)``. The line number is
    deliberately **not** part of it: adding an import shifts every line in a file, and the
    same violation reported one line lower is still the same violation. Callers that need
    positional identity should compare :attr:`ToolFinding.line` themselves.

    The width matches the ``findings.dedupe_key`` column (``String(64)``).
    """
    payload = "\x00".join(
        (
            f.tool or "",
            f.rule_id or "",
            normalize_path(f.path or ""),
            normalize_message(f.message),
        )
    )
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def dedupe(findings: Sequence[ToolFinding]) -> list[ToolFinding]:
    """Collapse findings that share a fingerprint, keeping the most severe one.

    Order is stable: the surviving finding stays at the position of the *first* occurrence,
    so a caller that already sorted by file keeps that ordering. Missing fingerprints are
    computed on the fly.
    """
    index: dict[str, int] = {}
    result: list[ToolFinding] = []
    for finding in findings:
        key = finding.fingerprint or finding_fingerprint(finding)
        finding.fingerprint = key
        position = index.get(key)
        if position is None:
            index[key] = len(result)
            result.append(finding)
            continue
        incumbent = result[position]
        if severity_rank(finding.severity) > severity_rank(incumbent.severity):
            result[position] = finding
    return result


def merge(*groups: Sequence[ToolFinding]) -> list[ToolFinding]:
    """Concatenate several finding lists, de-duplicate and sort them."""
    combined: list[ToolFinding] = []
    for group in groups:
        combined.extend(group)
    return sort_findings(dedupe(combined))


# ---------------------------------------------------------------------------
# Diff scoping
# ---------------------------------------------------------------------------


def changed_lines_from_diff(diff: DiffResult) -> dict[str, set[int]]:
    """Project a :class:`~codelens_analyzer.models.DiffResult` onto the mapping expected
    by :func:`filter_to_changed_lines`.

    Deleted files are omitted (there is nothing left to comment on) and paths are
    normalised to repository-relative POSIX form.
    """
    changed: dict[str, set[int]] = {}
    for file_diff in diff.files:
        if file_diff.change_type == "deleted":
            continue
        path = normalize_path(file_diff.path)
        if not path:
            continue
        changed.setdefault(path, set()).update(file_diff.added_lines)
    return changed


def filter_to_changed_lines(
    findings: Sequence[ToolFinding],
    changed: Mapping[str, set[int]],
    *,
    context: int = 3,
) -> list[ToolFinding]:
    """Keep only the findings a pull request is allowed to comment on.

    This is the function that makes CodeLens usable on a real codebase. A mature
    repository has thousands of pre-existing lint violations; commenting on any of them
    would bury the three issues the pull request actually introduced. So a finding
    survives only when:

    * its file appears in ``changed``; **and**
    * it is a file-level finding (no line — a lockfile advisory, a module-level type
      error), **or** its ``line..end_line`` span comes within ``context`` lines of a line
      the diff added.

    Args:
        findings: Normalised findings from any number of tools.
        changed: Map of repository-relative POSIX path -> set of 1-based added line
            numbers (see :func:`changed_lines_from_diff`).
        context: Extra lines of slack around the touched region. Three lines catches the
            common case where an edit on line 40 breaks the function signature on line 38.

    Returns:
        A new list, in the input order.
    """
    if not findings:
        return []
    if not changed:
        return []

    normalized: dict[str, set[int]] = {}
    for path, lines in changed.items():
        key = normalize_path(path)
        if not key:
            continue
        normalized.setdefault(key, set()).update(int(line) for line in lines)

    slack = max(0, context)
    kept: list[ToolFinding] = []
    for finding in findings:
        touched = normalized.get(finding.path)
        if touched is None:
            continue
        if finding.line is None:
            kept.append(finding)
            continue
        if not touched:
            continue
        start = max(1, finding.line - slack)
        end = max(finding.end_line or finding.line, finding.line) + slack
        if _span_intersects(touched, start, end):
            kept.append(finding)
    return kept


def _span_intersects(lines: set[int], start: int, end: int) -> bool:
    """True when any member of ``lines`` falls inside the inclusive ``start..end`` span.

    Whichever side is smaller is the one iterated, so a finding that spans a whole 5 000
    line file costs the same as a one-line finding.
    """
    width = end - start + 1
    if width <= 0:
        return False
    if width <= len(lines):
        return any(line in lines for line in range(start, end + 1))
    return any(start <= line <= end for line in lines)


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------


def sort_findings(findings: Sequence[ToolFinding]) -> list[ToolFinding]:
    """Sort by descending severity, then path, then line — reviewer reading order."""
    return sorted(
        findings,
        key=lambda f: (-severity_rank(f.severity), f.path, f.line or 0, f.rule_id, f.tool),
    )


def group_by_path(findings: Sequence[ToolFinding]) -> dict[str, list[ToolFinding]]:
    """Group findings by repository-relative path, preserving input order per file."""
    grouped: dict[str, list[ToolFinding]] = {}
    for finding in findings:
        grouped.setdefault(finding.path, []).append(finding)
    return grouped


def summarize(findings: Sequence[ToolFinding]) -> dict[str, Any]:
    """Return counts by severity, category and tool — the shape stored in
    ``pr_analyses.signals["static_analysis"]``."""
    by_severity: dict[str, int] = {severity: 0 for severity in SEVERITY_ORDER}
    by_category: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    for finding in findings:
        by_severity[finding.severity] = by_severity.get(finding.severity, 0) + 1
        by_category[finding.category] = by_category.get(finding.category, 0) + 1
        by_tool[finding.tool] = by_tool.get(finding.tool, 0) + 1
    return {
        "total": len(findings),
        "by_severity": by_severity,
        "by_category": by_category,
        "by_tool": by_tool,
        "max_severity": max_severity(findings),
    }
