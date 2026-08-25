from __future__ import annotations

# The external-tool layer of the CodeLens analyzer.
#
# CodeLens does not reimplement linters. The parsers, the resolver and the graph are its
# own; everything an ecosystem already does better is *delegated* to the tool that does it,
# run in a locked-down subprocess, and normalised into the one `ToolFinding` vocabulary the
# rest of the product speaks. This subpackage is that delegation layer, in three tiers:
#
#   base.py        the sandbox — `StaticTool`, the argv/timeout/output-cap machinery and
#                  `SAFE_ENV`. Every subprocess in the analyzer is spawned here, shell-less,
#                  stdin-less and environment-stripped. Nothing else shells out to a tool.
#   normalizer.py  six severity vocabularies and six rule-naming schemes collapsed into the
#                  `Severity` / `FindingCategory` values of build-contract section 2, then
#                  de-duplicated and scoped to the lines the pull request actually touched.
#   *_tool.py      one adapter per tool, each owning only two opinions: how to invoke it
#                  *safely* and what its output means. Six of them —
#
#                    ruff        Python lint (fastest, highest signal per millisecond)
#                    mypy        Python type errors (the closest a static tool gets to a bug)
#                    semgrep     semantic security patterns, from an offline ruleset
#                    eslint      JS/TS lint, using the repository's own eslint or none
#                    npm audit   vulnerable npm dependencies, from the lockfile alone
#                    pip-audit   vulnerable Python dependencies, from requirements files
#
#   runner.py      the budget — which tools are worth starting for a given diff, how long
#                  each may take against a shared deadline, and a full accounting so that
#                  nothing ever vanishes silently.
#
# Typical use from the analysis orchestrator::
#
#     from codelens_analyzer.static_analysis import run_tools_on_diff
#
#     result = run_tools_on_diff(root, changed_paths, diff_text, deadline=120.0)
#     for finding in result.findings:        # already deduped, severity-sorted, diff-scoped
#         ...
#     result.skipped                          # every tool not run, with a reason
#
# Two invariants hold across the whole subpackage and are asserted by the test suite:
#
#   * **Repository code is never executed** (contract section 0 / ADR-0013). Each adapter
#     is invoked with the flags that forbid it — `npm audit --package-lock-only`,
#     `pip-audit --requirement`, `npx --no-install` — and a tool that cannot be run that
#     way reports a skip reason instead of running unsafely.
#   * **Nothing here raises.** A missing binary, an unparseable output, a blown deadline
#     and an outright crash inside an adapter are all just differently-shaped `ToolRun`s.
#     An analysis that fails because one linter was unhappy is worse than useless.
#
# Importing this package is cheap and dependency-free: the adapters are pure standard
# library and only reach for their tool at call time, so a missing ruff or a missing node
# is a *result*, never an ImportError.
import logging

from .base import (
    CATEGORIES,
    MAX_OUTPUT_BYTES,
    MAX_PATHS_PER_BATCH,
    SAFE_ENV,
    SEVERITY_ORDER,
    StaticTool,
    ToolFinding,
    ToolRun,
    build_safe_env,
    clear_tool_caches,
    iter_json_objects,
    parse_json_bytes,
    relative_path,
)
from .eslint_tool import ESLINT_CONFIG_FILENAMES, ESLINT_DOCS_URL, EslintTool
from .mypy_tool import MYPY_DOCS_URL, MYPY_HIGH_SEVERITY_CODES, MypyTool
from .normalizer import (
    DEFAULT_CATEGORY,
    DEFAULT_SEVERITY,
    RULE_CATEGORY_MAP,
    SEVERITY_MAP,
    changed_lines_from_diff,
    dedupe,
    filter_to_changed_lines,
    finding_fingerprint,
    group_by_path,
    max_severity,
    merge,
    normalize_message,
    severity_at_least,
    severity_rank,
    sort_findings,
    summarize,
    to_category,
    to_severity,
)
from .npm_audit_tool import (
    ALTERNATE_LOCKFILES,
    DEFAULT_REGISTRY,
    LOCKFILE_NAMES,
    MAX_LOCKFILE_DEPTH,
    MAX_LOCKFILES,
    REGISTRY_ENV_VAR,
    NpmAuditTool,
    discover_lockfiles,
    locate_manifests,
)
from .pip_audit_tool import (
    MAX_REQUIREMENTS_DEPTH,
    MAX_REQUIREMENTS_FILES,
    PIP_AUDIT_BIN_ENV_VAR,
    PROJECT_MANIFESTS,
    PipAuditTool,
    discover_requirements,
    is_requirements_path,
)
from .ruff_tool import RUFF_SEVERITY_CLASSES, RuffTool
from .runner import (
    ALL_TOOLS,
    DEADLINE_EXCEEDED,
    DEFAULT_DIFF_CONTEXT,
    DEFAULT_MAX_WORKERS,
    StaticAnalysisResult,
    available_tools,
    languages_in_paths,
    run_tools,
    run_tools_on_diff,
    tool_versions,
)
from .semgrep_tool import (
    BUNDLED_RULESET_DIR,
    INJECTION_CWE_IDS,
    REGISTRY_RULESET,
    RULESET_ENV_VAR,
    SEMGREP_BIN_ENV_VAR,
    SemgrepTool,
)

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "ALL_TOOLS",
    "ALTERNATE_LOCKFILES",
    "BUNDLED_RULESET_DIR",
    "CATEGORIES",
    "DEADLINE_EXCEEDED",
    "DEFAULT_CATEGORY",
    "DEFAULT_DIFF_CONTEXT",
    "DEFAULT_MAX_WORKERS",
    "DEFAULT_REGISTRY",
    "DEFAULT_SEVERITY",
    "ESLINT_CONFIG_FILENAMES",
    "ESLINT_DOCS_URL",
    "INJECTION_CWE_IDS",
    "LOCKFILE_NAMES",
    "MAX_LOCKFILES",
    "MAX_LOCKFILE_DEPTH",
    "MAX_OUTPUT_BYTES",
    "MAX_PATHS_PER_BATCH",
    "MAX_REQUIREMENTS_DEPTH",
    "MAX_REQUIREMENTS_FILES",
    "MYPY_DOCS_URL",
    "MYPY_HIGH_SEVERITY_CODES",
    "PIP_AUDIT_BIN_ENV_VAR",
    "PROJECT_MANIFESTS",
    "REGISTRY_ENV_VAR",
    "REGISTRY_RULESET",
    "RUFF_SEVERITY_CLASSES",
    "RULESET_ENV_VAR",
    "RULE_CATEGORY_MAP",
    "SAFE_ENV",
    "SEMGREP_BIN_ENV_VAR",
    "SEVERITY_MAP",
    "SEVERITY_ORDER",
    "EslintTool",
    "MypyTool",
    "NpmAuditTool",
    "PipAuditTool",
    "RuffTool",
    "SemgrepTool",
    "StaticAnalysisResult",
    "StaticTool",
    "ToolFinding",
    "ToolRun",
    "available_tools",
    "build_safe_env",
    "changed_lines_from_diff",
    "clear_tool_caches",
    "dedupe",
    "discover_lockfiles",
    "discover_requirements",
    "filter_to_changed_lines",
    "finding_fingerprint",
    "group_by_path",
    "is_requirements_path",
    "iter_json_objects",
    "languages_in_paths",
    "locate_manifests",
    "max_severity",
    "merge",
    "normalize_message",
    "parse_json_bytes",
    "relative_path",
    "run_tools",
    "run_tools_on_diff",
    "severity_at_least",
    "severity_rank",
    "sort_findings",
    "summarize",
    "to_category",
    "to_severity",
    "tool_versions",
]
