from __future__ import annotations

# The ruff adapter: fast, deterministic Python lint findings.
#
# ruff is the highest signal-per-millisecond analysis CodeLens has. It covers eight hundred
# rules borrowed from pyflakes, pycodestyle, bugbear, bandit, pyupgrade and pylint, and it
# scans a whole repository in the time mypy needs to load typeshed. CodeLens reimplements
# none of that: this module only decides *how to run ruff safely* and *what each of its
# rule codes means* in the vocabulary of build-contract section 2.
#
# Why this module owns a severity table
# -------------------------------------
# ruff's JSON has no severity field — every diagnostic is just a rule code. A reviewer,
# though, has to be able to tell "undefined name" (the pull request is broken) from "line
# too long" (a nit). `RUFF_SEVERITY_CLASSES` therefore maps a rule *prefix* onto the
# pylint-style class (`error` / `warning` / `convention` / `refactor`) that
# `normalizer.SEVERITY_MAP["ruff"]` already knows how to translate, so the canonical
# severities and categories keep living in exactly one place — the normalizer.
#
# Safety (contract section 0: never execute repository code)
# ---------------------------------------------------------
#   * ruff is a parser, not an interpreter. It never imports the module it lints, so no
#     analysed code runs and none of the repository's dependencies need to be installed.
#   * `--no-cache` stops ruff writing a `.ruff_cache/` into the analysed clone; the
#     `RUFF_CACHE_DIR` override in `env_for` is the belt to that braces.
#   * `--force-exclude` makes ruff honour the repository's own `exclude`/`extend-exclude`
#     settings even for paths named explicitly on the command line, which is the only way
#     a changed-file list can respect them.
#   * `--output-format json` is parsed structurally (`parse_json_bytes`), never by regex.
#   * `--` terminates the option list, so a file called `-x.py` can never become a flag.
#   * No network access, no package installation, no subprocess of its own.
#   * ruff *does* read the repository's `pyproject.toml` / `ruff.toml` / `.ruff.toml`.
#     That is declarative TOML with no plugin mechanism, so unlike eslint's JavaScript
#     config or mypy's `plugins =` setting it offers no code-execution escape hatch.
#
# Exit codes are three distinct outcomes: `0` clean, `1` violations found (a *successful*
# run — see `success_returncodes`), `2` ruff itself failed. Only the third is a problem,
# and `classify_failure` turns the repository's own fault (a broken `[tool.ruff]` section)
# into a skip reason rather than an alarming error.
import logging
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

from ..languages import is_generated_path, is_vendored_path
from .base import StaticTool, ToolFinding, build_safe_env, parse_json_bytes, relative_path
from .normalizer import prefix_lookup, to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "RUFF_SEVERITY_CLASSES",
    "RuffTool",
]

#: Argument used when the whole repository is scanned (no changed-file list).
_WHOLE_REPOSITORY = "."

#: Severity class assumed for a rule whose prefix is not listed below. Most ruff rules are
#: warnings, and medium is the honest default for an unclassified lint violation.
_DEFAULT_SEVERITY_CLASS = "warning"

#: Severity class used when ruff reports no rule code at all. That happens for exactly one
#: kind of diagnostic — a syntax error, where `code` is `null` and the message starts with
#: ``SyntaxError:`` — and a file the parser rejects is always worth surfacing loudly.
_SYNTAX_ERROR_SEVERITY_CLASS = "error"

#: Rule prefix -> pylint-style severity class, resolved with
#: :func:`~codelens_analyzer.static_analysis.normalizer.prefix_lookup`, which strips digits
#: from the right (``E902`` -> ``E90`` -> ``E9``) but never strips letters — so ``SIM102``
#: can never fall through to the flake8-bandit ``S`` family. Only the non-default classes
#: are listed; everything else is a ``warning``.
RUFF_SEVERITY_CLASSES: dict[str, str] = {
    # Genuine breakage: the file does not parse, a name is undefined, pylint's own error
    # family, or flake8-bandit found a dangerous construct.
    "E9": "error",
    "F7": "error",
    "F82": "error",
    "PLE": "error",
    "S": "error",
    # Style conventions: nothing is broken, the shape is merely unidiomatic.
    "ANN": "convention",
    "COM": "convention",
    "D": "convention",
    "DOC": "convention",
    "EM": "convention",
    "ERA": "convention",
    "FIX": "convention",
    "I": "convention",
    "ICN": "convention",
    "N": "convention",
    "Q": "convention",
    "TD": "convention",
    # Refactoring suggestions: the code works, a simpler form exists.
    "C4": "refactor",
    "C90": "refactor",
    "FURB": "refactor",
    "PIE": "refactor",
    "PLR": "refactor",
    "RET": "refactor",
    "RSE": "refactor",
    "SIM": "refactor",
    "UP": "refactor",
}

#: Prose signatures that identify an exit-2 failure the *repository* caused. Findings are
#: always parsed structurally, but a failure is only ever described in prose on stderr, so
#: phrase matching is the only signal available to :meth:`RuffTool.classify_failure`.
#: Anything unrecognised deliberately stays an error.
_FAILURE_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("unknown rule selector", "the repository's ruff configuration selects an unknown rule"),
    ("cause: failed to parse", "the repository's ruff configuration could not be parsed"),
    ("toml parse error", "the repository's ruff configuration could not be parsed"),
    ("unknown field", "the repository's ruff configuration contains an unknown setting"),
    ("no python files found", "no Python files to check"),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _severity_class(code: str) -> str:
    """Return the pylint-style severity class ``SEVERITY_MAP["ruff"]`` expects."""
    if not code:
        return _SYNTAX_ERROR_SEVERITY_CLASS
    return prefix_lookup(RUFF_SEVERITY_CLASSES, code) or _DEFAULT_SEVERITY_CLASS


def _member(container: Any, key: str) -> Any:
    """Return ``container[key]`` when ``container`` is a mapping, else ``None``.

    ruff nests positions in ``location``/``end_location`` objects that are ``null`` for
    some diagnostics; this keeps every access a total function.
    """
    return container.get(key) if isinstance(container, Mapping) else None


def _text(value: Any) -> str | None:
    """Return a stripped string, or ``None`` for anything empty or non-textual."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _diagnostics(payload: Any) -> list[dict[str, Any]]:
    """Return the diagnostic records of a decoded ruff payload.

    ``--output-format json`` emits a bare array; a mapping carrying a ``diagnostics`` list
    is accepted too, so a future ruff that wraps the array in an envelope degrades to
    "parsed" rather than to "silently zero findings".
    """
    if isinstance(payload, list):
        records: Any = payload
    elif isinstance(payload, Mapping):
        candidate = payload.get("diagnostics")
        records = candidate if isinstance(candidate, list) else []
    else:
        return []
    return [record for record in records if isinstance(record, dict)]


def _evidence(item: Mapping[str, Any], severity_class: str) -> dict[str, Any]:
    """Return the compact raw record kept as finding evidence.

    ruff's ``fix`` object carries the full replacement text of every edit, which for an
    import-sorting fix is the entire rewritten import block. Storing that would bloat the
    ``findings.raw`` JSONB column for no reviewer benefit, so only the facts a reviewer
    acts on survive: whether a fix exists, how safe ruff considers it, and the row a
    ``# noqa`` would have to be attached to.
    """
    fix = item.get("fix")
    fix_map = fix if isinstance(fix, Mapping) else None
    evidence: dict[str, Any] = {
        "code": str(item.get("code") or ""),
        "severity_class": severity_class,
        "fix_available": fix_map is not None,
        "fix_applicability": _text(_member(fix_map, "applicability")),
        "fix_message": _text(_member(fix_map, "message")),
        "noqa_row": _member(item, "noqa_row"),
        "end_column": _member(item.get("end_location"), "column"),
    }
    cell = item.get("cell")
    if cell is not None:
        # Only set for Jupyter notebooks, where the row is relative to this cell.
        evidence["cell"] = cell
    return evidence


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class RuffTool(StaticTool):
    """Run ``ruff check`` over Python files and normalise its JSON diagnostics.

    ruff needs no project configuration, no virtualenv and none of the analysed
    repository's dependencies, so unlike :class:`~.eslint_tool.EslintTool` it has no
    precondition to test: :meth:`~.base.StaticTool.precheck` is deliberately not
    overridden. The only reasons this tool stays silent are "ruff is not installed"
    (handled by :meth:`~.base.StaticTool.is_available`) and "the changed set holds no
    Python files" (handled by :meth:`select_paths`).
    """

    name: ClassVar[str] = "ruff"
    languages: ClassVar[frozenset[str]] = frozenset({"python"})
    binary: ClassVar[str] = "ruff"
    python_module: ClassVar[str | None] = "ruff"
    default_timeout: ClassVar[int] = 120
    accepts_paths: ClassVar[bool] = True
    #: ``1`` means "violations found", which is a successful run, not a failure.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0, 1})
    executes_repository_config: ClassVar[bool] = False
    requires_network: ClassVar[bool] = False

    # -- selection ---------------------------------------------------------

    def select_paths(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Filter to existing Python files, minus vendored and generated ones.

        ``--force-exclude`` already applies the repository's own excludes, but a repository
        without a ruff configuration has none, and linting checked-in dependencies or
        generated protobuf stubs produces findings nobody can act on.
        """
        selected = super().select_paths(root, paths)
        return [
            path for path in selected if not (is_vendored_path(path) or is_generated_path(path))
        ]

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the sandboxed environment, with ruff's cache pointed outside the repo.

        ``--no-cache`` should make this unnecessary; setting ``RUFF_CACHE_DIR`` as well
        means that even a ruff release which changes its caching default cannot write into
        the analysed clone. The path is per-process, so concurrent workers never share one,
        and it is never created — nothing is written under ``--no-cache``.
        """
        cache_dir = os.path.join(tempfile.gettempdir(), f"codelens-ruff-cache-{os.getpid()}")
        return build_safe_env({"RUFF_CACHE_DIR": cache_dir})

    # -- execution ---------------------------------------------------------

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Return ``ruff check --output-format json --no-cache --force-exclude -- <paths>``.

        With no paths (a whole-repository scan) ruff is pointed at ``.`` — it runs with the
        repository root as its working directory, so that is the whole clone.
        """
        prefix = self.executable()
        if prefix is None:  # pragma: no cover - run() checks availability first
            return []
        targets = list(paths) if paths else [_WHOLE_REPOSITORY]
        return [
            *prefix,
            "check",
            "--output-format",
            "json",
            "--no-cache",
            "--force-exclude",
            "--",
            *targets,
        ]

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Convert ruff's JSON array into :class:`~.base.ToolFinding` objects.

        Every diagnostic is a mapping with ``code``, ``message``, ``filename``,
        ``location``, ``end_location``, ``url``, ``fix`` and ``noqa_row``. ``code`` is
        ``null`` for a syntax error, and ``fix``/``url``/``noqa_row`` are ``null`` whenever
        ruff has nothing to offer, so every field is read defensively. A payload that is
        truncated, empty or not JSON at all yields ``[]``.
        """
        findings: list[ToolFinding] = []
        for item in _diagnostics(parse_json_bytes(stdout)):
            finding = self._to_finding(item, root)
            if finding is not None:
                findings.append(finding)
        return findings

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn an exit ``2`` caused by the repository's own settings into a skip reason.

        A pull request whose ``[tool.ruff]`` section is broken should read as "ruff was
        skipped: the repository's ruff configuration could not be parsed", not as a
        CodeLens error. Unrecognised failures return ``None`` and stay errors.
        """
        text = b"\n".join((stderr, stdout)).decode("utf-8", "replace").lower()
        for needle, reason in _FAILURE_SIGNATURES:
            if needle in text:
                return reason
        return None

    # -- internals ---------------------------------------------------------

    def _to_finding(self, item: Mapping[str, Any], root: Path) -> ToolFinding | None:
        """Project one ruff diagnostic onto a :class:`~.base.ToolFinding`."""
        path = relative_path(root, str(item.get("filename") or ""))
        message = _text(item.get("message"))
        if not path or message is None:
            logger.debug("ruff: skipping a diagnostic without a path or a message")
            return None

        code = str(item.get("code") or "").strip()
        severity_class = _severity_class(code)
        location = item.get("location")
        return ToolFinding(
            tool=self.name,
            rule_id=code,
            severity=to_severity(self.name, severity_class),
            category=to_category(self.name, code, item),
            path=path,
            line=_member(location, "row"),
            end_line=_member(item.get("end_location"), "row"),
            column=_member(location, "column"),
            message=message,
            url=_text(item.get("url")),
            raw=_evidence(item, severity_class),
        )
