from __future__ import annotations

# The mypy adapter: type errors, which are the closest a static tool gets to a real bug.
#
# Where ruff says "this is untidy", mypy says "this call cannot work": a wrong argument
# type, a misspelled attribute, a function that returns the wrong thing. Those are the
# findings a reviewer thanks CodeLens for, so mypy earns its much larger time budget.
#
# The hard part is running mypy against a repository whose dependencies are *not*
# installed — CodeLens only ever has a git clone, never a built virtualenv, because
# building one would mean running the repository's own `setup.py`/`pip install` (contract
# section 0 forbids exactly that). Four flags make that possible:
#
#   * `--ignore-missing-imports` — an import mypy cannot resolve becomes `Any` instead of
#     an error. Without it every third-party import in the repository would be reported.
#   * `--no-site-packages` — mypy does not look into *our* site-packages either, so the
#     analyzer's own dependencies can never be mistaken for the analysed project's and no
#     third-party stub package is loaded from disk. Only mypy's bundled typeshed (the
#     stdlib stubs) is used.
#   * `--follow-imports=silent` — imported modules are still parsed for type information,
#     but errors *inside* them are not reported, so a pull request is never blamed for a
#     pre-existing error in a file it did not touch.
#   * `--no-incremental` — no previous run's cache is *read*, so the same commit always
#     produces the same findings. It does not stop mypy *writing* one (measured: mypy 1.14
#     still fills ~1 MB of typeshed cache), which is why `MYPY_CACHE_DIR` in `env_for` is
#     load-bearing rather than decorative: without it a `.mypy_cache/` appears inside the
#     analysed clone.
#
# Safety (contract section 0: never execute repository code)
# ---------------------------------------------------------
# mypy is a type checker: it parses source into its own AST and never imports the module it
# analyses. There is, however, exactly one code-execution path in mypy — the `plugins =`
# setting of a configuration file, which mypy imports and runs. A pull request could
# therefore ship a `mypy.ini` pointing at a plugin inside the repository. `--config-file=`
# (an empty value, which mypy accepts as "discover nothing") closes that door: by default
# no repository-owned configuration is read at all, so no repository-owned plugin can run.
# `MypyTool(respect_repo_config=True)` opts back in and must only ever be used inside the
# sandboxed worker container.
#
# Two more flags earn their place by making mypy survive real repositories:
#
#   * `--explicit-package-bases` — without it mypy derives a module's name by walking *up*
#     out of the repository until it runs out of `__init__.py` files, which for a clone
#     nested inside another Python tree produces "Source file found twice under different
#     module names" and a total failure (this is reproducible on this repository's own
#     `analyzer/tests/fixtures/sample_repo` fixture). With it, the working directory — the
#     repository root — is the only package base.
#   * `--exclude` — mypy has no built-in notion of vendored code, and with no config file
#     it has no `exclude` setting either, so a whole-repository scan would happily type
#     check `node_modules/` and `vendor/`. The pattern is built from the analyzer's shared
#     `DEFAULT_IGNORE_DIRS`.
#
# Output is JSON Lines — one object per line, `{file, line, column, message, hint, code,
# severity}` — so it is read with `iter_json_objects`, never with a regex. Exit codes are
# `0` clean, `1` type errors found (a successful run), `2` mypy itself failed; the third is
# what `classify_failure` triages.
import logging
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

from ..languages import DEFAULT_IGNORE_DIRS, is_generated_path, is_vendored_path
from .base import StaticTool, ToolFinding, build_safe_env, iter_json_objects, relative_path
from .normalizer import to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "MYPY_DOCS_URL",
    "MYPY_HIGH_SEVERITY_CODES",
    "MypyTool",
]

#: Argument used when the whole repository is scanned (no changed-file list).
_WHOLE_REPOSITORY = "."

#: Documentation anchor for a mypy error code. mypy publishes one anchor per code, so a
#: reviewer can always be sent somewhere that explains the error class.
MYPY_DOCS_URL = "https://mypy.readthedocs.io/en/stable/_refs.html#code-{code}"

#: Error codes promoted from ``medium`` to ``high``.
#:
#: ``SEVERITY_MAP["mypy"]`` maps every ``error`` to ``medium``, which is right for the long
#: tail (``no-untyped-def``, ``var-annotated``, ``type-arg``). These five, though, describe
#: a call that cannot succeed at runtime — a wrong argument type, a missing argument, an
#: attribute that does not exist, a wrong return value, an impossible assignment — and they
#: are the ones worth blocking a pull request over.
MYPY_HIGH_SEVERITY_CODES: frozenset[str] = frozenset(
    {
        "arg-type",
        "assignment",
        "attr-defined",
        "call-arg",
        "return-value",
    }
)

#: Raw severity mypy uses for a real error (as opposed to ``note``/``warning``).
_ERROR_SEVERITY = "error"

#: Prose signatures that turn an exit-2 failure into a skip reason. Findings are always
#: parsed structurally; a *failure*, by contrast, is only ever described in prose, so
#: phrase matching is the only signal :meth:`MypyTool.classify_failure` has. Anything
#: unrecognised deliberately stays an error.
_FAILURE_SIGNATURES: tuple[tuple[str, str], ...] = (
    (
        "found twice under different module names",
        "the repository's layout maps one file to two module names; mypy cannot run on it",
    ),
    (
        "duplicate module named",
        "the repository contains duplicate module names; mypy cannot run on it",
    ),
    ("no .py[i] files in directory", "no Python files to type check"),
    ("cannot find config file", "the repository's mypy configuration file could not be read"),
    (
        "unrecognized arguments",
        "the installed mypy is too old for CodeLens (it rejects --output json)",
    ),
    ("is not a valid python package name", "a changed file is not a valid Python module"),
)


def _build_exclude_pattern(names: frozenset[str]) -> str:
    """Return a mypy ``--exclude`` regex matching any of ``names`` as a path segment.

    Sorted so the command line is deterministic (identical input yields an identical argv,
    which keeps logs and tests stable), and every name is escaped because the ignore list
    contains dots (``.venv``, ``.mypy_cache``).
    """
    alternatives = "|".join(re.escape(name) for name in sorted(names))
    return f"(^|/)({alternatives})/"


#: Directories never type checked, built from the analyzer's shared ignore list.
_EXCLUDE_PATTERN = _build_exclude_pattern(DEFAULT_IGNORE_DIRS)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """Return a stripped string, or ``None`` for anything empty or non-textual."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _column_to_1_based(value: Any) -> int | None:
    """Convert mypy's **0-based** column to the 1-based column ``ToolFinding`` documents.

    mypy is the odd one out here: ruff and eslint both report 1-based columns, and the
    GitHub review API expects 1-based positions, so the conversion has to happen at the
    adapter boundary. ``0`` is mypy's column for a whole-definition error and would be
    silently dropped by ``ToolFinding`` as non-positive if it were passed through.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        column = int(value)
    except (TypeError, ValueError):
        return None
    return column + 1 if column >= 0 else None


def _severity_for(raw_severity: str | None, code: str) -> str:
    """Map mypy's ``severity``/``code`` pair onto a canonical severity.

    ``note`` becomes ``info`` and ``warning`` becomes ``low`` through
    ``SEVERITY_MAP["mypy"]``; an ``error`` starts at ``medium`` and is promoted to ``high``
    when its code is one of :data:`MYPY_HIGH_SEVERITY_CODES`.
    """
    severity = to_severity("mypy", raw_severity)
    if (raw_severity or "").strip().lower() == _ERROR_SEVERITY and code in (
        MYPY_HIGH_SEVERITY_CODES
    ):
        return "high"
    return severity


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class MypyTool(StaticTool):
    """Run mypy over Python files and normalise its JSON-Lines output.

    The tool is invoked as ``python -m mypy`` — :attr:`binary` is deliberately empty so
    :meth:`~.base.StaticTool.executable` cannot pick up an unrelated ``mypy`` from
    ``PATH``. That matters: mypy assumes the code it checks targets the Python version of
    the interpreter running it, so a ``mypy`` belonging to some other environment would
    misparse modern syntax and report phantom errors.

    Like :class:`~.ruff_tool.RuffTool` there is no repository precondition to test, so
    :meth:`~.base.StaticTool.precheck` is not overridden: mypy needs neither a
    configuration file nor installed dependencies (see the module comment).

    Args:
        respect_repo_config: When True, mypy discovers the repository's own
            ``mypy.ini``/``pyproject.toml``. **This allows a repository-supplied mypy
            plugin to execute**, so it is off by default and must only be enabled inside
            the sandboxed worker container.
    """

    name: ClassVar[str] = "mypy"
    languages: ClassVar[frozenset[str]] = frozenset({"python"})
    #: Empty on purpose — see the class docstring; ``python_module`` is the only launcher.
    binary: ClassVar[str] = ""
    python_module: ClassVar[str | None] = "mypy"
    #: mypy is an order of magnitude slower than ruff: it parses every transitive import.
    default_timeout: ClassVar[int] = 300
    accepts_paths: ClassVar[bool] = True
    #: ``1`` means "type errors found", which is a successful run, not a failure.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0, 1})
    executes_repository_config: ClassVar[bool] = False
    requires_network: ClassVar[bool] = False

    def __init__(self, *, respect_repo_config: bool = False) -> None:
        """Initialise the adapter. See the class docstring for ``respect_repo_config``."""
        super().__init__()
        self.respect_repo_config = respect_repo_config

    # -- selection ---------------------------------------------------------

    def select_paths(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Filter to existing Python files, minus vendored and generated ones.

        Checked-in dependencies and generated stubs (protobuf, alembic revisions) are the
        two reliable sources of type errors nobody in the pull request can fix.
        """
        selected = super().select_paths(root, paths)
        return [
            path for path in selected if not (is_vendored_path(path) or is_generated_path(path))
        ]

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the sandboxed environment with the mypy cache pointed outside the repo.

        This is not a precaution but a requirement: mypy writes its typeshed cache even
        under ``--no-incremental``, so without the override a ``.mypy_cache/`` directory
        would appear inside the analysed clone — a write into untrusted territory that also
        shows up in the repository's own ``git status``. The path is per-process, so
        concurrent workers never share one, and it lives in the OS temporary directory
        where it is cleaned up with everything else there.
        """
        cache_dir = os.path.join(tempfile.gettempdir(), f"codelens-mypy-cache-{os.getpid()}")
        return build_safe_env({"MYPY_CACHE_DIR": cache_dir})

    # -- execution ---------------------------------------------------------

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Return the full ``python -m mypy`` argv for one batch.

        Every flag is justified in the module comment. ``--`` ends the option list so a
        file named ``-x.py`` can never be read as a flag, and an empty batch (a
        whole-repository scan) becomes ``.`` — mypy runs with the repository root as its
        working directory.
        """
        prefix = self.executable()
        if prefix is None:  # pragma: no cover - run() checks availability first
            return []
        argv = [
            *prefix,
            "--output",
            "json",
            "--no-error-summary",
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "--no-site-packages",
            "--explicit-package-bases",
            "--exclude",
            _EXCLUDE_PATTERN,
        ]
        if not self.respect_repo_config:
            # Empty value: mypy discovers no configuration file, so no repository-owned
            # `plugins =` entry can be imported and executed.
            argv.append("--config-file=")
        targets = list(paths) if paths else [_WHOLE_REPOSITORY]
        argv.append("--")
        argv.extend(targets)
        return argv

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Convert mypy's JSON-Lines output into :class:`~.base.ToolFinding` objects.

        Each line is ``{"file", "line", "column", "message", "hint", "code", "severity"}``.
        Records without a file or a message are dropped, and a fatal message mypy prints as
        prose (``"x.py: error: Source file found twice ..."``) is not JSON, so
        :func:`~.base.iter_json_objects` skips it and :meth:`classify_failure` picks it up
        instead.
        """
        findings: list[ToolFinding] = []
        for record in iter_json_objects(stdout):
            finding = self._to_finding(record, root)
            if finding is not None:
                findings.append(finding)
        return findings

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn mypy's expected exit-2 failures into skip reasons.

        The common ones are all properties of the analysed repository rather than of
        CodeLens: two files that resolve to the same module name, a directory with no
        Python files in it, an unreadable configuration file. Each reads far better on a
        pull request as "mypy was skipped because ..." than as an error. Unrecognised
        failures return ``None`` and stay errors.
        """
        text = b"\n".join((stderr, stdout)).decode("utf-8", "replace").lower()
        for needle, reason in _FAILURE_SIGNATURES:
            if needle in text:
                return reason
        return None

    # -- internals ---------------------------------------------------------

    def _to_finding(self, record: Mapping[str, Any], root: Path) -> ToolFinding | None:
        """Project one mypy JSON record onto a :class:`~.base.ToolFinding`."""
        path = relative_path(root, str(record.get("file") or ""))
        message = _text(record.get("message"))
        if not path or message is None:
            logger.debug("mypy: skipping a record without a path or a message")
            return None

        code = (_text(record.get("code")) or "").strip()
        raw_severity = _text(record.get("severity"))
        hint = _text(record.get("hint"))
        return ToolFinding(
            tool=self.name,
            rule_id=code,
            severity=_severity_for(raw_severity, code),
            # Every mypy finding is a `type_error`; the normalizer owns that decision.
            category=to_category(self.name, code, record),
            path=path,
            line=record.get("line"),
            end_line=None,
            column=_column_to_1_based(record.get("column")),
            message=message,
            url=MYPY_DOCS_URL.format(code=code) if code else None,
            raw={
                "code": code,
                "severity": raw_severity,
                "hint": hint,
            },
        )
