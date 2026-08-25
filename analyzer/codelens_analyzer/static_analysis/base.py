from __future__ import annotations

# Foundation for every static-analysis tool CodeLens shells out to.
#
# CodeLens does not reimplement linters. It *runs* the ecosystem's best tools in a
# locked-down subprocess, normalises their wildly different JSON shapes into one
# `ToolFinding`, and correlates the result with the dependency graph and the diff. This
# module owns the "locked-down subprocess" half of that sentence.
#
# Safety model
# ------------
# Analysed repositories are untrusted: anyone can open a pull request. Therefore every
# execution here is:
#
#   * **parse-only** — every concrete tool is invoked with flags that forbid installing
#     packages or running project code (documented per tool in its own module, and
#     summarised by the `executes_repository_config` / `requires_network` class flags);
#   * **environment-stripped** — `SAFE_ENV` keeps PATH/HOME/SYSTEMROOT/LANG and nothing
#     else, so `PYTHONPATH`, `PYTHONSTARTUP`, `NODE_OPTIONS`, proxy variables and CI
#     secrets never reach the child;
#   * **stdin-less** — `stdin=DEVNULL`, so nothing can block waiting for a prompt;
#   * **shell-less** — `shell=False` with an argv list, so a filename can never be
#     interpreted as a command;
#   * **time-boxed** — on timeout the whole *process group* is killed, not just the direct
#     child, because `npx`/`python -m` spawn grandchildren that would otherwise survive;
#   * **non-raising** — `run()` always returns a `ToolRun`. A missing binary, a crash, a
#     timeout, unparseable output: each becomes a recorded reason, never an exception that
#     aborts a whole PR analysis.
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from ..languages import detect_language, normalize_path
from ..security.redaction import redact_mapping, redact_secrets

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "CATEGORIES",
    "MAX_OUTPUT_BYTES",
    "MAX_PATHS_PER_BATCH",
    "SAFE_ENV",
    "SEVERITY_ORDER",
    "StaticTool",
    "ToolFinding",
    "ToolRun",
    "build_safe_env",
    "clear_tool_caches",
    "iter_json_objects",
    "parse_json_bytes",
    "relative_path",
]

#: Canonical severities, ordered from least to most urgent. Mirrors
#: ``app.models.enums.Severity`` values.
SEVERITY_ORDER: tuple[str, ...] = ("info", "low", "medium", "high", "critical")

#: Canonical finding categories — ``app.models.enums.FindingCategory`` values.
CATEGORIES: frozenset[str] = frozenset(
    {
        "architecture",
        "breaking_change",
        "complexity",
        "dependency_risk",
        "documentation",
        "duplication",
        "lint",
        "missing_test",
        "other",
        "performance",
        "security",
        "type_error",
        "vulnerable_dependency",
    }
)

#: Maximum number of file paths appended to a single command line. Windows caps a command
#: line at 32 767 characters and Linux at ``MAX_ARG_STRLEN``/``ARG_MAX``; 200 paths keeps
#: every platform comfortably inside its limit even with long nested paths.
MAX_PATHS_PER_BATCH = 200

#: Largest stdout/stderr payload that will be parsed (48 MiB). Beyond that a tool has
#: almost certainly gone haywire, and buffering more risks the worker's memory.
MAX_OUTPUT_BYTES = 48 * 1024 * 1024

#: Environment variables inherited by tool subprocesses. Everything else is dropped.
_ENV_PASSTHROUGH: tuple[str, ...] = ("PATH", "HOME", "SYSTEMROOT", "LANG")

#: Additional variables Windows needs before a process can start at all (and that npm
#: needs to locate its own configuration). Ignored on POSIX.
_WINDOWS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "APPDATA",
    "COMSPEC",
    "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS",
    "PATHEXT",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "USERPROFILE",
)

#: Variables forced on every child process.
_ENV_OVERRIDES: dict[str, str] = {
    "CI": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "NO_COLOR": "1",
    "NODE_OPTIONS": "",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONIOENCODING": "utf-8",
    "TERM": "dumb",
}

#: Characters that `cmd.exe` treats as operators. Windows runs `.cmd`/`.bat` shims (npx,
#: eslint) through the command interpreter even with ``shell=False``, so any argument
#: containing one of these could inject a command. Such paths are refused.
_WINDOWS_BATCH_UNSAFE = re.compile(r"[&|<>^\"%\n\r\x00]")

#: Seconds allowed for a ``--version`` probe.
_VERSION_TIMEOUT = 20.0

#: Seconds given to a killed process group to actually die.
_KILL_GRACE = 5.0


def build_safe_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build the stripped environment handed to every tool subprocess.

    Only :data:`_ENV_PASSTHROUGH` (plus the Windows essentials) survives from the parent
    environment; :data:`_ENV_OVERRIDES` is then forced on top. In particular
    ``PYTHONPATH``, ``PYTHONSTARTUP``, ``NODE_PATH``, ``*_PROXY``, ``GITHUB_TOKEN`` and
    every other inherited secret are absent, so a tool can neither import repository code
    through a path override nor exfiltrate a credential.

    Args:
        extra: Tool-specific variables to add last (they win over the overrides).

    Returns:
        A fresh dictionary — callers may mutate it freely.
    """
    env: dict[str, str] = {}
    names = _ENV_PASSTHROUGH + (_WINDOWS_ENV_PASSTHROUGH if os.name == "nt" else ())
    for name in names:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    env.update(_ENV_OVERRIDES)
    if extra:
        env.update(extra)
    return env


#: The shared, immutable-by-convention safe environment. Use :func:`build_safe_env` when
#: a tool needs additions.
SAFE_ENV: dict[str, str] = build_safe_env()


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ToolFinding:
    """One normalised issue reported by an external analysis tool.

    Every tool's native output is projected onto this shape, so the risk engine, the
    de-duplicator and the GitHub publisher only ever deal with one structure.

    Attributes:
        tool: Tool name (``"ruff"``, ``"mypy"``, ``"semgrep"``, ``"eslint"``,
            ``"npm-audit"``, ``"pip-audit"``).
        rule_id: Tool-native rule identifier (``"F401"``, ``"attr-defined"``,
            ``"GHSA-xxxx-yyyy"``). Empty when the tool reported no rule.
        severity: A :data:`SEVERITY_ORDER` value.
        category: A ``FindingCategory`` value (contract section 2).
        path: Repository-relative POSIX path.
        line: 1-based start line, or ``None`` for a file-level finding.
        end_line: 1-based inclusive end line, if the tool reported a range.
        column: 1-based start column, if known.
        message: Human-readable description; already secret-redacted.
        url: Documentation link for the rule or advisory.
        fingerprint: Stable, line-insensitive identity used for de-duplication; filled in
            by :func:`codelens_analyzer.static_analysis.normalizer.finding_fingerprint`.
        raw: The tool's original record, kept as finding evidence.
    """

    tool: str
    rule_id: str
    severity: str
    category: str
    path: str
    line: int | None = None
    end_line: int | None = None
    column: int | None = None
    message: str = ""
    url: str | None = None
    fingerprint: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalise the path, clamp the enums and scrub secrets out of the message."""
        self.tool = (self.tool or "unknown").strip()
        self.rule_id = (self.rule_id or "").strip()
        self.severity = self.severity if self.severity in SEVERITY_ORDER else "medium"
        self.category = self.category if self.category in CATEGORIES else "other"
        self.path = normalize_path(self.path or "")
        self.line = _positive_or_none(self.line)
        self.end_line = _positive_or_none(self.end_line)
        self.column = _positive_or_none(self.column)
        if self.end_line is not None and self.line is not None and self.end_line < self.line:
            self.end_line = self.line
        self.message = redact_secrets((self.message or "").strip())
        if not isinstance(self.raw, dict):
            self.raw = {}

    @property
    def severity_rank(self) -> int:
        """Index of :attr:`severity` in :data:`SEVERITY_ORDER` (higher is worse)."""
        try:
            return SEVERITY_ORDER.index(self.severity)
        except ValueError:  # pragma: no cover - severity is clamped in __post_init__
            return 0

    @property
    def location(self) -> str:
        """``path:line`` (or just ``path`` for a file-level finding), for logs and titles."""
        return f"{self.path}:{self.line}" if self.line else self.path

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation, suitable for a JSONB column."""
        return asdict(self)


@dataclass(slots=True)
class ToolRun:
    """The outcome of running one tool over one repository.

    A run is *never* an error condition for the caller: an unavailable binary, a skipped
    precondition and a crashed process are all representable, and the analysis continues
    with whatever the other tools produced (contract section 15, graceful degradation).

    Attributes:
        tool: Tool name.
        findings: Normalised findings, possibly empty.
        available: False when the binary/module could not be located at all.
        duration_ms: Wall-clock duration of the whole run, including batching.
        returncode: Exit status of the last executed batch, if any.
        error: Failure description when the tool ran but misbehaved.
        skipped_reason: Why the tool did not run (no lockfile, no config, offline, ...).
        files_scanned: Number of files handed to the tool (``0`` when it scanned the
            whole repository on its own).
    """

    tool: str
    findings: list[ToolFinding] = field(default_factory=list)
    available: bool = True
    duration_ms: int = 0
    returncode: int | None = None
    error: str | None = None
    skipped_reason: str | None = None
    files_scanned: int = 0

    @property
    def skipped(self) -> bool:
        """True when the tool produced no verdict at all."""
        return not self.available or self.skipped_reason is not None

    @property
    def ok(self) -> bool:
        """True when the tool ran to completion without an execution error."""
        return self.available and self.skipped_reason is None and self.error is None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary (findings are counted, not inlined)."""
        return {
            "tool": self.tool,
            "findings": len(self.findings),
            "available": self.available,
            "duration_ms": self.duration_ms,
            "returncode": self.returncode,
            "error": self.error,
            "skipped_reason": self.skipped_reason,
            "files_scanned": self.files_scanned,
        }


@dataclass(slots=True)
class _Execution:
    """Internal result of one subprocess invocation."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _positive_or_none(value: Any) -> int | None:
    """Coerce a tool-reported line/column to a positive int, or ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def relative_path(root: str | os.PathLike[str], raw: str) -> str:
    """Convert a tool-reported path into a repository-relative POSIX path.

    Tools disagree about this: ruff prints absolute paths, mypy relative ones, eslint
    absolute ones, semgrep relative ones. The database, the diff and the GitHub review API
    all need the relative POSIX form, so every tool funnels through here.
    """
    if not raw:
        return ""
    candidate = raw.strip().strip('"')
    path = Path(candidate)
    if path.is_absolute():
        try:
            candidate = os.path.relpath(str(path), str(root))
        except ValueError:  # pragma: no cover - different drive on Windows
            candidate = path.name
    return normalize_path(candidate)


def parse_json_bytes(data: bytes) -> Any | None:
    """Decode a JSON document, tolerating leading/trailing noise.

    Node and npm happily print warnings around their JSON output, so a strict
    ``json.loads`` is not enough. Returns ``None`` when nothing parseable is present.
    """
    if not data:
        return None
    text = data.decode("utf-8", "replace").strip()
    if not text:
        return None
    with contextlib.suppress(ValueError):
        return json.loads(text)
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            with contextlib.suppress(ValueError):
                return json.loads(text[start : end + 1])
    logger.debug("could not decode JSON payload of %d bytes", len(data))
    return None


def iter_json_objects(data: bytes) -> Iterator[dict[str, Any]]:
    """Yield the JSON objects of a JSON-Lines payload (mypy's ``--output json``).

    Non-JSON lines — banners, tracebacks, progress noise — are skipped silently rather
    than aborting the parse.
    """
    if not data:
        return
    for line in data.decode("utf-8", "replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped[0] not in "{[":
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, dict):
            yield payload
        elif isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    yield item


def _batches(items: Sequence[str], size: int) -> Iterator[list[str]]:
    """Split ``items`` into chunks of at most ``size`` elements."""
    step = max(1, size)
    for index in range(0, len(items), step):
        yield list(items[index : index + step])


@lru_cache(maxsize=64)
def _which(binary: str) -> str | None:
    """Cached :func:`shutil.which` — availability probes happen once per process."""
    if not binary:
        return None
    return shutil.which(binary)


@lru_cache(maxsize=64)
def _module_available(module: str) -> bool:
    """True when ``module`` is importable by the interpreter that would run it.

    ``importlib.util.find_spec`` is authoritative here (tools are launched with
    ``sys.executable -m <module>``) and costs no subprocess, which matters because
    availability is probed for every tool on every analysis.
    """
    if not module:
        return False
    try:
        import importlib.util

        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError) as exc:
        logger.debug("find_spec(%s) failed: %s", module, exc)
        return False


def clear_tool_caches() -> None:
    """Forget cached availability probes (used by tests and after a PATH change)."""
    _which.cache_clear()
    _module_available.cache_clear()


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Kill a timed-out child *and everything it spawned*.

    ``npx``, ``python -m`` and ``semgrep`` all fork helpers; killing only the direct child
    would leave those helpers holding CPU and file handles for the rest of the worker's
    life. On POSIX the child is started in its own session so the whole group can be
    signalled; on Windows ``taskkill /T`` walks the process tree.
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            # Fixed argv, no shell, no untrusted input.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=_KILL_GRACE,
                shell=False,
                check=False,
            )
    else:
        import signal

        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(os.getpgid(process.pid), sig)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1.0)
                return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        process.kill()


def _windows_batch_args_are_safe(argv: Sequence[str]) -> bool:
    """True when every argument is safe to pass to a Windows ``.cmd``/``.bat`` shim.

    Windows routes batch shims through ``cmd.exe`` even with ``shell=False``, so a file
    named ``a&calc.js`` inside an analysed repository would execute a command. Rather than
    quote-escape (which ``cmd.exe`` makes unreliable), such a run is refused outright.
    """
    return not any(_WINDOWS_BATCH_UNSAFE.search(arg) for arg in argv[1:])


def _execute(
    argv: Sequence[str],
    cwd: Path,
    timeout: float,
    env: dict[str, str],
) -> _Execution:
    """Run ``argv`` in a sandboxed subprocess and capture its raw output.

    This is deliberately equivalent to
    ``subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True, text=False,
    env=env, shell=False)`` with one addition: because ``subprocess.run`` can only kill the
    direct child on timeout, the process is started via ``Popen`` in its own process
    group/session so the entire tree can be reaped instead.
    """
    if (
        os.name == "nt"
        and argv
        and argv[0].lower().endswith((".cmd", ".bat"))
        and not _windows_batch_args_are_safe(argv)
    ):
        return _Execution(
            returncode=-1,
            error="refusing to invoke a Windows batch shim with shell-metacharacter arguments",
        )

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        # argv list + shell=False: nothing here is interpreted by a shell.
        process = subprocess.Popen(list(argv), **popen_kwargs)
    except FileNotFoundError:
        return _Execution(returncode=127, error=f"executable not found: {argv[0]}")
    except (OSError, ValueError) as exc:
        return _Execution(returncode=-1, error=f"could not start {argv[0]}: {exc}")

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(process)
        stdout, stderr = b"", b""
        with contextlib.suppress(subprocess.TimeoutExpired, ValueError, OSError):
            stdout, stderr = process.communicate(timeout=_KILL_GRACE)
        return _Execution(
            returncode=process.returncode if process.returncode is not None else -1,
            stdout=stdout or b"",
            stderr=stderr or b"",
            timed_out=True,
            error=f"timed out after {timeout:.0f}s",
        )
    except (OSError, ValueError) as exc:  # pragma: no cover - platform dependent
        _terminate_process_tree(process)
        return _Execution(returncode=-1, error=f"failed while reading output: {exc}")

    return _Execution(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=stdout or b"",
        stderr=stderr or b"",
    )


def _summarise_stderr(stderr: bytes, limit: int = 400) -> str:
    """Return a short, redacted, single-line excerpt of a tool's stderr."""
    text = stderr.decode("utf-8", "replace").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = " | ".join(lines[-3:])
    if len(joined) > limit:
        joined = joined[:limit] + "…"
    return redact_secrets(joined)


# ---------------------------------------------------------------------------
# The tool contract
# ---------------------------------------------------------------------------


class StaticTool(ABC):
    """Base class for an external static-analysis tool.

    Subclasses declare *what* to run (:meth:`build_command`) and *how to read the result*
    (:meth:`parse_output`); everything else — availability probing, path selection,
    batching, sandboxing, timeouts, failure classification, fingerprinting — is handled
    here so that every tool behaves identically under failure.

    Class attributes:
        name: Stable tool name used in findings, logs and ``signals["tools_skipped"]``.
        languages: Analyzer language values the tool can say something about.
        binary: Executable looked up on ``PATH``.
        default_timeout: Per-run wall-clock budget in seconds.
        python_module: Fallback module for ``python -m <module>`` invocation.
        accepts_paths: False for whole-project tools (``npm audit``).
        batch_size: Maximum paths per command line.
        success_returncodes: Exit codes that mean "ran fine" (most linters use ``1`` for
            "issues found").
        executes_repository_config: True when the tool must load configuration owned by
            the analysed repository (eslint). Such tools are logged loudly; the container
            sandbox is the enforcement boundary.
        requires_network: True when the tool needs an advisory database or rule registry.
    """

    name: ClassVar[str] = ""
    languages: ClassVar[frozenset[str]] = frozenset()
    binary: ClassVar[str] = ""
    default_timeout: ClassVar[int] = 120
    python_module: ClassVar[str | None] = None
    accepts_paths: ClassVar[bool] = True
    batch_size: ClassVar[int] = MAX_PATHS_PER_BATCH
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0, 1})
    executes_repository_config: ClassVar[bool] = False
    requires_network: ClassVar[bool] = False

    def __init__(self) -> None:
        """Initialise per-instance caches. Instances are cheap and not thread-safe."""
        self._available: bool | None = None
        self._version: str | None = None
        self._version_probed = False
        self._scanned_override: int | None = None

    def __repr__(self) -> str:
        """Return ``ToolClass(name='ruff')``."""
        return f"{type(self).__name__}(name={self.name!r})"

    # -- availability ------------------------------------------------------

    def executable(self) -> list[str] | None:
        """Return the argv prefix that launches the tool, or ``None`` when unavailable.

        The real binary on ``PATH`` wins; ``python -m <module>`` is the fallback, which is
        what makes the Python tools work inside the backend image where they are installed
        as libraries rather than onto ``PATH``.
        """
        found = _which(self.binary) if self.binary else None
        if found:
            return [found]
        if self.python_module and _module_available(self.python_module):
            return [sys.executable, "-m", self.python_module]
        return None

    def is_available(self) -> bool:
        """True when the tool can actually be executed. Cached per instance.

        Never raises: a missing tool is a normal, expected state (contract section 15).
        """
        if self._available is None:
            self._available = self.executable() is not None
            if not self._available:
                logger.debug("static tool %s is not available", self.name)
        return self._available

    def version(self) -> str | None:
        """Return the tool's reported version string, or ``None``.

        Runs ``<tool> --version`` in the same sandbox as a real analysis. The result is
        cached, and any failure degrades to ``None``.
        """
        if self._version_probed:
            return self._version
        self._version_probed = True
        prefix = self.executable()
        if prefix is None:
            return None
        result = _execute(
            [*prefix, "--version"],
            cwd=Path.cwd(),
            timeout=_VERSION_TIMEOUT,
            env=SAFE_ENV,
        )
        if result.returncode != 0 and not result.stdout:
            return None
        text = (result.stdout or result.stderr).decode("utf-8", "replace").strip()
        self._version = text.splitlines()[0].strip() if text else None
        return self._version

    # -- selection ---------------------------------------------------------

    def precheck(self, root: Path) -> str | None:
        """Return a skip reason when the repository cannot be analysed by this tool.

        Called once per run, before any subprocess starts. The default accepts everything;
        lockfile- and config-dependent tools override it.
        """
        return None

    def select_paths(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Filter ``paths`` down to the files this tool should be given.

        Paths that no longer exist are dropped — a pull request's changed-file list
        contains deletions and renames, and handing a missing file to ruff or eslint turns
        a clean run into an error.
        """
        selected: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            candidate = normalize_path(raw)
            if not candidate or candidate in seen:
                continue
            if detect_language(candidate) not in self.languages:
                continue
            if not (root / candidate).is_file():
                continue
            seen.add(candidate)
            selected.append(candidate)
        return selected

    def matches_paths(self, paths: Sequence[str] | None) -> bool:
        """True when at least one of ``paths`` is relevant to this tool."""
        if not paths:
            return True
        return any(detect_language(normalize_path(path)) in self.languages for path in paths)

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the environment for this tool's subprocesses (a copy of :data:`SAFE_ENV`)."""
        return dict(SAFE_ENV)

    # -- execution contract ------------------------------------------------

    @abstractmethod
    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Return the argv for one batch.

        Args:
            root: Repository root; the command runs with this as its working directory.
            paths: Repository-relative POSIX paths for this batch (possibly empty when
                :attr:`accepts_paths` is False).

        Returns:
            A complete argv list, or an empty list to skip the batch.
        """

    @abstractmethod
    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Convert one batch's raw output into normalised findings.

        Implementations must parse *structured* output (JSON / JSON-Lines) — never prose —
        and must tolerate truncated or empty payloads by returning ``[]``.
        """

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Translate a non-success exit into a skip reason, if it is an expected one.

        Returning a string turns "the tool failed" into "the tool was skipped because ..."
        (no network, no ruleset), which is a much better signal on a pull request than an
        error. Returning ``None`` records a real error.
        """
        return None

    # -- the run loop ------------------------------------------------------

    def run(
        self,
        root: Path,
        paths: Sequence[str] | None = None,
        *,
        timeout: float | None = None,
    ) -> ToolRun:
        """Execute the tool over ``root`` and return a :class:`ToolRun`.

        Args:
            root: Repository root (the clone directory).
            paths: Repository-relative paths to restrict the scan to. ``None`` scans the
                whole repository.
            timeout: Wall-clock budget in seconds for the *entire* run, shared across
                batches. Defaults to :attr:`default_timeout`.

        Returns:
            A :class:`ToolRun`. This method never raises: every failure mode is recorded
            on the result so one broken tool cannot fail a pull-request analysis.
        """
        started = time.perf_counter()
        root_path = Path(root)
        budget = float(timeout if timeout is not None else self.default_timeout)
        self._scanned_override = None

        def finish(
            findings: list[ToolFinding] | None = None,
            *,
            available: bool = True,
            returncode: int | None = None,
            error: str | None = None,
            skipped_reason: str | None = None,
            files_scanned: int = 0,
        ) -> ToolRun:
            duration_ms = int((time.perf_counter() - started) * 1000)
            return ToolRun(
                tool=self.name,
                findings=findings or [],
                available=available,
                duration_ms=duration_ms,
                returncode=returncode,
                error=error,
                skipped_reason=skipped_reason,
                files_scanned=(
                    self._scanned_override if self._scanned_override is not None else files_scanned
                ),
            )

        if budget <= 0:
            return finish(skipped_reason="no time budget left")
        if not self.is_available():
            missing = self.binary or self.python_module or self.name
            return finish(available=False, skipped_reason=f"{missing} not installed")
        if not root_path.is_dir():
            return finish(error=f"repository root does not exist: {root_path}")

        try:
            reason = self.precheck(root_path)
        except OSError as exc:
            return finish(error=f"precheck failed: {exc}")
        if reason:
            logger.debug("%s skipped: %s", self.name, reason)
            return finish(skipped_reason=reason)

        selected: list[str] = []
        if paths is not None and self.accepts_paths:
            try:
                selected = self.select_paths(root_path, paths)
            except OSError as exc:  # pragma: no cover - filesystem race
                return finish(error=f"path selection failed: {exc}")
            if not selected:
                return finish(skipped_reason="no matching files in the changed set")

        if self.executes_repository_config:
            logger.warning(
                "%s loads configuration from the analysed repository; "
                "it must only run inside the sandboxed worker container",
                self.name,
            )

        batches = list(_batches(selected, self.batch_size)) if selected else [[]]
        findings: list[ToolFinding] = []
        last_returncode: int | None = None
        error: str | None = None
        skipped_reason: str | None = None

        for batch in batches:
            remaining = budget - (time.perf_counter() - started)
            if remaining <= 0.5:
                error = error or f"timed out after {budget:.0f}s"
                break

            try:
                argv = self.build_command(root_path, batch)
            except (OSError, ValueError) as exc:
                error = f"could not build command: {exc}"
                break
            if not argv:
                continue

            logger.debug(
                "running %s: %s", self.name, redact_secrets(shlex.join(str(part) for part in argv))
            )
            result = _execute(argv, root_path, remaining, self.env_for(root_path))
            last_returncode = result.returncode

            if result.timed_out:
                error = result.error
                break
            if result.error and not result.stdout:
                error = result.error
                continue

            if len(result.stdout) > MAX_OUTPUT_BYTES:
                error = f"output exceeded {MAX_OUTPUT_BYTES} bytes; refusing to parse"
                break

            try:
                batch_findings = self.parse_output(
                    result.stdout, result.stderr, result.returncode, root_path
                )
            except Exception:  # a parser bug must never kill a repository scan
                logger.exception("%s: failed to parse output", self.name)
                error = "could not parse tool output"
                continue

            if batch_findings:
                findings.extend(batch_findings)
            elif result.returncode not in self.success_returncodes:
                reason = self.classify_failure(result.stdout, result.stderr, result.returncode)
                if reason:
                    skipped_reason = reason
                    break
                detail = _summarise_stderr(result.stderr)
                error = f"exited with {result.returncode}" + (f": {detail}" if detail else "")

        if skipped_reason:
            return finish(skipped_reason=skipped_reason, returncode=last_returncode)

        return finish(
            self._finalize(findings),
            returncode=last_returncode,
            error=error,
            files_scanned=len(selected),
        )

    def _finalize(self, findings: list[ToolFinding]) -> list[ToolFinding]:
        """Attach fingerprints and scrub secrets out of the retained raw evidence."""
        # Imported lazily: `normalizer` depends on this module for `ToolFinding`, so a
        # module-level import here would be circular.
        from .normalizer import finding_fingerprint

        for finding in findings:
            if not finding.fingerprint:
                finding.fingerprint = finding_fingerprint(finding)
            if finding.raw:
                finding.raw = redact_mapping(finding.raw)
        return findings
