from __future__ import annotations

# The eslint adapter: JavaScript and TypeScript findings, on the repository's own terms.
#
# eslint is the odd one out among CodeLens's tools. ruff and mypy are self-contained
# binaries that can lint any file anywhere; eslint is a *library* that lives inside the
# analysed project's `node_modules`, is configured by a JavaScript module the project owns,
# and is useless without the plugins that module imports. There is no way to run "CodeLens's
# eslint" over someone else's repository: `@typescript-eslint`, `eslint-plugin-react` and
# their peer-dependency graph would all have to match the project's.
#
# So this adapter's real job is *refusing to run*, correctly and cheaply. `precheck`
# answers "is there an eslint here at all?" from the filesystem alone — an eslint
# configuration, a `node_modules`, and eslint itself inside it — and returns a skip reason
# when any of the three is missing. That is a much better pull-request signal than an error,
# and it is the common case: most repositories CodeLens sees have no JavaScript at all.
#
# Safety (contract section 0: never execute repository code)
# ---------------------------------------------------------
#   * `--no-install` is **mandatory** and non-negotiable. Without it `npx` silently
#     downloads eslint (and, transitively, whatever the config asks for) from the network
#     the first time it is invoked. With it, npx refuses and exits non-zero instead, which
#     `classify_failure` turns into a skip reason. Nothing is ever installed.
#   * `-f json` is parsed structurally (`parse_json_bytes`), never by regex on prose.
#   * The subprocess inherits only `SAFE_ENV`, in which `NODE_OPTIONS` is forced empty, so
#     the analysed repository cannot inject a `--require ./evil.js` preload.
#   * No `--fix`: eslint never writes to the clone.
#   * `executes_repository_config = True`, because this is the one tool whose configuration
#     is *code*: eslint imports `eslint.config.js`, which then imports the project's
#     plugins. `StaticTool.run` logs that loudly on every run, and the sandboxed worker
#     container — not this module — is the enforcement boundary. It is also why eslint runs
#     only when the project already has its dependencies vendored on disk: whatever it
#     executes was already there, and CodeLens adds nothing to it.
#
# Exit codes get three distinct treatments. `0` is "eslint ran, everything clean". `1` is
# "eslint ran and found error-severity problems", which is a success *only* because the
# JSON then contains those problems — so `success_returncodes` is narrowed to `{0}`, and an
# exit `1` that produced no parsed findings is treated as a failure rather than silently
# reported as a clean run. That distinction is what catches `npx --no-install`'s own exit 1
# when eslint turns out not to be installed after all. `2` is eslint failing outright
# (unloadable config, missing plugin, no matching files), which `classify_failure` triages.
#
# One eslint quirk deserves its own note: a *parse error* is not a lint finding. It arrives
# as a message with `fatal: true` and no `ruleId`, meaning eslint could not read the file at
# all, so it is surfaced at high severity with `fatal` recorded in the evidence.
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

from ..languages import DEFAULT_IGNORE_DIRS, is_generated_path, is_vendored_path
from .base import StaticTool, ToolFinding, parse_json_bytes, relative_path
from .normalizer import DEFAULT_CATEGORY, to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "ESLINT_CONFIG_FILENAMES",
    "ESLINT_DOCS_URL",
    "EslintTool",
]

#: Argument used when the whole repository is scanned (no changed-file list).
_WHOLE_REPOSITORY = "."

#: Configuration file names eslint recognises, flat config (eslint >= 9) first, then the
#: legacy ``.eslintrc`` family (eslint <= 8, still overwhelmingly common). A
#: ``package.json`` holding an ``eslintConfig`` key counts too — see
#: :func:`_package_json_declares_eslint`.
ESLINT_CONFIG_FILENAMES: tuple[str, ...] = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    "eslint.config.mts",
    "eslint.config.cts",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.mjs",
    ".eslintrc.json",
    ".eslintrc.yaml",
    ".eslintrc.yml",
    ".eslintrc",
)

#: Documentation link for a *core* eslint rule. Plugin rules (``plugin/rule``) live in
#: their own repositories and have no predictable URL, so they get none.
ESLINT_DOCS_URL = "https://eslint.org/docs/latest/rules/{rule}"

#: How many directory levels below the repository root are searched for a configuration.
#: Zero would miss the very common monorepo shape (``packages/web/.eslintrc.json``), and
#: eslint's own legacy resolution walks up from each linted file, so a configuration one or
#: two levels down is genuinely usable when the run happens from the root.
_CONFIG_SEARCH_DEPTH = 2

#: Hard cap on directories inspected while looking for a configuration, so a repository
#: with tens of thousands of top-level directories cannot turn a precheck into a scan.
_MAX_CONFIG_DIRS = 256

#: Largest ``package.json`` that will be decoded while looking for an ``eslintConfig`` key.
_MAX_PACKAGE_JSON_BYTES = 4 * 1024 * 1024

#: Severity reported for a ``fatal: true`` message (a parse error, not a lint violation).
_FATAL_SEVERITY = "high"

#: Prose signatures that turn a non-zero exit into a skip reason. Findings are always
#: parsed structurally; a *failure* is only ever described in prose, so phrase matching is
#: the only signal :meth:`EslintTool.classify_failure` has. Anything unrecognised
#: deliberately stays an error. npx's own refusals come first, because they are the ones
#: that must never be mistaken for "eslint ran and found nothing".
_FAILURE_SIGNATURES: tuple[tuple[str, str], ...] = (
    (
        "canceled due to missing packages",
        "eslint is not installed in the repository and --no-install forbids downloading it",
    ),
    (
        "could not determine executable to run",
        "eslint is not installed in the repository and --no-install forbids downloading it",
    ),
    (
        "npm error 404",
        "eslint is not installed in the repository and --no-install forbids downloading it",
    ),
    (
        "failed to load plugin",
        "the repository's eslint configuration needs a plugin that is not installed",
    ),
    (
        "cannot find module",
        "the repository's eslint configuration needs a module that is not installed",
    ),
    (
        "couldn't find a configuration file",
        "the repository has no usable eslint configuration",
    ),
    (
        "could not find config file",
        "the repository has no usable eslint configuration",
    ),
    (
        "no files matching the pattern",
        "the repository's eslint configuration ignores every changed file",
    ),
    (
        "all files matched by",
        "the repository's eslint configuration ignores every changed file",
    ),
    (
        "invalid option",
        "the installed eslint does not understand CodeLens's command line",
    ),
    (
        "oops! something went wrong",
        "eslint could not load the repository's configuration",
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """Return a stripped string, or ``None`` for anything empty or non-textual."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _records(payload: Any) -> list[dict[str, Any]]:
    """Return the per-file result objects of a decoded eslint payload."""
    if not isinstance(payload, list):
        return []
    return [record for record in payload if isinstance(record, dict)]


def _messages(record: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """Return ``record[key]`` as a list of message objects, tolerating anything else."""
    value = record.get(key)
    if not isinstance(value, list):
        return []
    return [message for message in value if isinstance(message, dict)]


def _package_json_declares_eslint(path: Path) -> bool:
    """True when ``package.json`` carries an ``eslintConfig`` key.

    Reading is size-capped and every failure (unreadable, not JSON, not an object) is
    answered with False, because this only ever decides whether eslint is worth starting.
    """
    try:
        if path.stat().st_size > _MAX_PACKAGE_JSON_BYTES:
            return False
        payload = parse_json_bytes(path.read_bytes())
    except OSError as exc:
        logger.debug("eslint: could not read %s: %s", path, exc)
        return False
    return isinstance(payload, Mapping) and "eslintConfig" in payload


def _child_directories(directory: Path) -> list[Path]:
    """Return the searchable sub-directories of ``directory``, sorted for determinism."""
    try:
        children = [child for child in directory.iterdir() if child.is_dir()]
    except OSError as exc:  # unreadable directory, a symlink loop, a permission wall
        logger.debug("eslint: could not list %s: %s", directory, exc)
        return []
    return sorted(
        child
        for child in children
        if child.name not in DEFAULT_IGNORE_DIRS and not child.name.startswith(".")
    )


def _find_eslint_config(root: Path) -> str | None:
    """Return the repository-relative path of the first eslint configuration found.

    The root is checked first, then up to :data:`_CONFIG_SEARCH_DEPTH` levels below it,
    breadth-first and capped at :data:`_MAX_CONFIG_DIRS` directories. Returns ``None`` when
    the repository has no eslint configuration at all, which is the signal ``precheck``
    needs.
    """
    queue: list[tuple[Path, int]] = [(root, 0)]
    inspected = 0
    while queue:
        directory, depth = queue.pop(0)
        inspected += 1
        if inspected > _MAX_CONFIG_DIRS:
            logger.debug("eslint: stopped config search after %d directories", _MAX_CONFIG_DIRS)
            break

        for name in ESLINT_CONFIG_FILENAMES:
            candidate = directory / name
            if candidate.is_file():
                return relative_path(root, str(candidate))

        package_json = directory / "package.json"
        if package_json.is_file() and _package_json_declares_eslint(package_json):
            return relative_path(root, str(package_json))

        if depth < _CONFIG_SEARCH_DEPTH:
            queue.extend((child, depth + 1) for child in _child_directories(directory))
    return None


def _rule_url(rule_id: str) -> str | None:
    """Return the documentation URL for a *core* eslint rule, or ``None``.

    A rule id containing ``/`` belongs to a plugin (``@typescript-eslint/no-explicit-any``,
    ``import/no-cycle``) whose documentation lives wherever that plugin decided, so no URL
    is guessed for it.
    """
    if not rule_id or "/" in rule_id:
        return None
    return ESLINT_DOCS_URL.format(rule=rule_id)


def _cli_pattern(path: str) -> str:
    """Return ``path`` in a form eslint cannot mistake for an option.

    eslint's option parser has no documented ``--`` terminator (unlike ruff and mypy), so a
    file named ``-r.js`` is prefixed with ``./`` instead, which every eslint version accepts
    as an ordinary pattern.
    """
    return f"./{path}" if path.startswith("-") else path


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class EslintTool(StaticTool):
    """Run the repository's own eslint through ``npx --no-install`` and normalise its JSON.

    The tool declares :attr:`executes_repository_config`, because an eslint configuration is
    JavaScript that eslint imports. It is therefore only ever started when the repository
    already contains both a configuration and an installed eslint (see :meth:`precheck`) —
    CodeLens contributes no new code to what runs, and never installs anything.
    """

    name: ClassVar[str] = "eslint"
    languages: ClassVar[frozenset[str]] = frozenset({"javascript", "jsx", "typescript", "tsx"})
    binary: ClassVar[str] = "npx"
    python_module: ClassVar[str | None] = None
    #: Node startup plus a TypeScript program is slow; eslint gets mypy's budget.
    default_timeout: ClassVar[int] = 300
    accepts_paths: ClassVar[bool] = True
    #: Deliberately *not* ``{0, 1}``: eslint exits 1 only when it reports at least one
    #: error-severity problem, so an exit 1 whose JSON contains nothing means eslint never
    #: ran (usually ``npx --no-install`` refusing to download it). Narrowing this routes
    #: that case through :meth:`classify_failure` instead of reporting a clean run.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0})
    #: eslint imports the analysed repository's configuration and plugins.
    executes_repository_config: ClassVar[bool] = True
    requires_network: ClassVar[bool] = False

    # -- selection ---------------------------------------------------------

    def precheck(self, root: Path) -> str | None:
        """Return a skip reason unless this repository can actually run eslint.

        Three things have to be true, and each failure is a normal, expected state rather
        than an error:

        1. an eslint configuration exists (otherwise the project does not use eslint);
        2. ``node_modules/`` exists at the root, since that is where ``npx`` resolves from
           when it runs with the repository root as its working directory;
        3. eslint itself is inside it — ``--no-install`` means npx will not fetch it, and
           finding out by starting a process wastes a second and produces a worse message.
        """
        config = _find_eslint_config(root)
        if config is None:
            return "the repository has no eslint configuration"

        node_modules = root / "node_modules"
        if not node_modules.is_dir():
            return "the repository has no node_modules; eslint's plugins are not installed"

        installed = (node_modules / "eslint" / "package.json").is_file() or any(
            (node_modules / ".bin" / name).is_file()
            for name in ("eslint", "eslint.cmd", "eslint.ps1")
        )
        if not installed:
            return "eslint is not installed in the repository's node_modules"

        logger.debug("eslint: using configuration %s", config)
        return None

    def select_paths(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Filter to existing JS/TS files, minus vendored and generated ones.

        Bundles and minified assets matter here more than anywhere else: a single
        ``*.min.js`` can produce thousands of meaningless findings and dwarf the rest of the
        analysis.
        """
        selected = super().select_paths(root, paths)
        return [
            path for path in selected if not (is_vendored_path(path) or is_generated_path(path))
        ]

    # -- execution ---------------------------------------------------------

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Return ``npx --no-install eslint -f json <paths>``.

        ``--no-install`` comes before the command name because that is where npx accepts
        it; putting it after ``eslint`` would hand it to eslint instead and lose the
        guarantee that nothing is downloaded.
        """
        prefix = self.executable()
        if prefix is None:  # pragma: no cover - run() checks availability first
            return []
        targets = [_cli_pattern(path) for path in paths] if paths else [_WHOLE_REPOSITORY]
        return [*prefix, "--no-install", "eslint", "-f", "json", *targets]

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Convert eslint's JSON report into :class:`~.base.ToolFinding` objects.

        The report is an array of per-file results, each with a ``messages`` array and
        (eslint >= 8.8) a ``suppressedMessages`` array holding the violations that inline
        ``eslint-disable`` comments silenced. Files with no messages contribute nothing.
        """
        findings: list[ToolFinding] = []
        for record in _records(parse_json_bytes(stdout)):
            path = relative_path(root, str(record.get("filePath") or ""))
            if not path:
                logger.debug("eslint: skipping a file result without a path")
                continue
            raw_suppressed = record.get("suppressedMessages")
            suppressed = (
                len(_messages(record, "suppressedMessages"))
                if isinstance(raw_suppressed, list)
                else None
            )
            for message in _messages(record, "messages"):
                finding = self._to_finding(message, path, suppressed)
                if finding is not None:
                    findings.append(finding)
        return findings

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn npx's and eslint's expected failures into skip reasons.

        The most important case is ``npx --no-install`` refusing to download eslint: it
        exits 1, which for any other linter would mean "found problems", so without this it
        would be indistinguishable from a clean run. Unrecognised failures return ``None``
        and stay errors.
        """
        text = b"\n".join((stderr, stdout)).decode("utf-8", "replace").lower()
        for needle, reason in _FAILURE_SIGNATURES:
            if needle in text:
                return reason
        return None

    # -- internals ---------------------------------------------------------

    def _to_finding(
        self,
        message: Mapping[str, Any],
        path: str,
        suppressed: int | None,
    ) -> ToolFinding | None:
        """Project one eslint message onto a :class:`~.base.ToolFinding`.

        A ``fatal: true`` message is eslint reporting that it could not parse the file at
        all; it carries no ``ruleId``, so it is surfaced at high severity in the default
        ``lint`` category with ``fatal`` recorded in the evidence.

        Args:
            message: One entry of a file result's ``messages`` array.
            path: Repository-relative path of the file the message belongs to.
            suppressed: How many violations inline ``eslint-disable`` comments silenced in
                that file, or ``None`` when the report has no ``suppressedMessages`` array
                (eslint < 8.8), which is not the same fact as "none were suppressed".
        """
        text = _text(message.get("message"))
        if text is None:
            logger.debug("eslint: skipping a message without text in %s", path)
            return None

        fatal = bool(message.get("fatal"))
        rule_id = (_text(message.get("ruleId")) or "").strip()
        raw_severity = message.get("severity")
        fix = message.get("fix")
        evidence: dict[str, Any] = {
            "rule_id": rule_id,
            "severity": raw_severity,
            "message_id": _text(message.get("messageId")),
            "node_type": _text(message.get("nodeType")),
            "fatal": fatal,
            "fix_available": isinstance(fix, Mapping),
            "suggestion_count": len(_messages(message, "suggestions")),
            "end_column": message.get("endColumn"),
        }
        if suppressed is not None:
            evidence["suppressed_messages"] = suppressed
        return ToolFinding(
            tool=self.name,
            rule_id=rule_id,
            severity=_FATAL_SEVERITY if fatal else to_severity(self.name, raw_severity),
            category=DEFAULT_CATEGORY if fatal else to_category(self.name, rule_id, message),
            path=path,
            line=message.get("line"),
            end_line=message.get("endLine"),
            column=message.get("column"),
            message=text,
            url=None if fatal else _rule_url(rule_id),
            raw=evidence,
        )
