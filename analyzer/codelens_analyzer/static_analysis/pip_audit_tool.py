from __future__ import annotations

# `pip-audit` adapter — known-vulnerable Python dependencies, from requirements files only.
#
# pip-audit checks a set of Python packages against PyPI's advisory database (and OSV
# behind it). It is the Python half of the dependency-risk signal, the counterpart to
# `npm audit`, and like it the value is in the transitive tree: nobody notices that a
# pinned `requirements.txt` bump quietly pulled in a package with a deserialisation CVE.
#
# Safety: which flags do the work
# ------------------------------
# * `--requirement <file>` — pip-audit is pointed at a *requirements file*, never at the
#   project. `pip-audit .` (or `--project-path`) would make pip-audit build the analysed
#   repository to discover its dependencies, executing `setup.py` / PEP 517 build hooks
#   from an untrusted repository. That is exactly what ADR-0013 forbids, so a project that
#   only declares dependencies in `pyproject.toml` / `poetry.lock` is reported as *skipped*
#   with that reason rather than audited unsafely. `precheck` detects and names it.
# * `--skip-editable` — always passed. An `-e .` line in a requirements file is the same
#   trap by another route: resolving it would build the analysed repository. Editable
#   requirements are skipped instead.
# * `--no-deps` — passed whenever every requirement in the file is pinned with `==`
#   (`_requirements_are_pinned`). Then pip-audit performs *no dependency resolution at
#   all*: it reads the pinned names and versions and queries the advisory database. A
#   fully-pinned file (pip-compile / `pip freeze` output) already *is* the full tree, so
#   this costs nothing and removes pip from the loop entirely. When the file is not fully
#   pinned we fall back to pip-audit's resolver, which shells out to
#   `pip install --dry-run --report` — that never installs anything, but pip may build
#   metadata for an sdist *dependency* in the process, so the guarantee is weaker. That
#   trade-off is logged when it happens.
# * `--fix` is NEVER passed. It would rewrite the analysed repository's requirements file.
#
# Network
# -------
# The advisory database is remote and there is no offline mode, so `requires_network` is
# True. Every network failure becomes `skipped_reason="offline"` — a pull request must not
# be blamed for CodeLens' inability to reach PyPI.
#
# Isolated virtualenv
# -------------------
# Like semgrep, pip-audit lives in its own virtualenv at `/opt/tools/pip-audit` in the
# backend image, so a CLI's transitive pins can never be forced onto the application's
# dependency graph. `executable` therefore resolves `PIP_AUDIT_BIN` ->
# `/opt/tools/pip-audit/bin/pip-audit` -> `PATH` -> `python -m pip_audit`.
import logging
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar

from ..languages import DEFAULT_IGNORE_DIRS, normalize_path
from .base import StaticTool, ToolFinding, ToolRun, build_safe_env, parse_json_bytes
from .normalizer import to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "MAX_REQUIREMENTS_DEPTH",
    "MAX_REQUIREMENTS_FILES",
    "PIP_AUDIT_BIN_ENV_VAR",
    "PROJECT_MANIFESTS",
    "PipAuditTool",
    "discover_requirements",
    "is_requirements_path",
]

#: Environment variable that overrides the pip-audit executable.
PIP_AUDIT_BIN_ENV_VAR = "PIP_AUDIT_BIN"

#: pip-audit entry points inside the image's isolated virtualenv, tried before ``PATH``.
_ISOLATED_BINARIES: tuple[str, ...] = ("/opt/tools/pip-audit/bin/pip-audit",)

#: Dependency declarations pip-audit could only read by *building* the project. Named in
#: the skip reason so the gap is explicit instead of looking like a tool that did nothing.
PROJECT_MANIFESTS: tuple[str, ...] = (
    "Pipfile",
    "Pipfile.lock",
    "pdm.lock",
    "poetry.lock",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "uv.lock",
)

#: Most requirements files audited in one run.
MAX_REQUIREMENTS_FILES = 12

#: Directory depth below the repository root that is searched for requirements files.
MAX_REQUIREMENTS_DEPTH = 4

#: Directory names whose ``.txt`` children count as requirements files.
_REQUIREMENTS_DIRS: frozenset[str] = frozenset({"requirements", "requirements.d", "reqs"})

#: ``requirements.txt``, ``requirements-dev.txt``, ``requirements_prod.txt``, ...
_REQUIREMENTS_NAME_RE = re.compile(r"^requirements[\w.\-]*\.txt$", re.IGNORECASE)

#: A requirement's distribution name at the start of a requirements line.
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

#: PEP 503 name normalisation: runs of ``-``, ``_`` and ``.`` collapse to a single ``-``.
_NAME_SEPARATOR_RE = re.compile(r"[-_.]+")

#: A nested ``-r other.txt`` / ``--requirement other.txt`` include.
_INCLUDE_RE = re.compile(r"^\s*(?:-r|--requirement)[=\s]+(\S+)")

#: Descriptions that mean "this is not merely a denial of service" — the families that turn
#: a dependency bump into remote code execution, so the finding is promoted to critical.
_CRITICAL_DESCRIPTION_RE = re.compile(
    r"(?i)\b("
    r"remote code execution|arbitrary code execution|arbitrary code|code execution"
    r"|code injection|command injection|command execution|os command"
    r"|deserialization|deserialisation|unsafe deserialization|unpickl|pickle\.loads"
    r"|yaml\.load|unsafe yaml|sandbox escape|template injection|rce"
    r")\b"
)

#: stderr fragments that mean pip-audit could not reach the advisory database.
_OFFLINE_MARKERS: tuple[str, ...] = (
    "connection aborted",
    "connection error",
    "connection refused",
    "connection reset",
    "connectionerror",
    "failed to establish a new connection",
    "getaddrinfo failed",
    "max retries exceeded",
    "name or service not known",
    "network is unreachable",
    "newconnectionerror",
    "nodename nor servname",
    "read timed out",
    "readtimeout",
    "service unavailable",
    "temporary failure in name resolution",
    "temporary failure resolving",
    "timed out",
    "unable to fetch",
    "urlopen error",
)

#: Fragments that mean the requirements file itself blocked the audit.
_UNPINNED_MARKERS: tuple[str, ...] = (
    "could not be pinned",
    "is not pinned",
    "not pinned to an exact version",
    "requires all requirements are pinned",
)

#: Largest requirements file read for pinning analysis or line indexing.
_MAX_REQUIREMENTS_BYTES = 2 * 1024 * 1024

#: How deep ``-r other.txt`` includes are followed when checking for exact pins.
_MAX_INCLUDE_DEPTH = 3

#: Longest advisory description kept in a finding message.
_MAX_SUMMARY_CHARS = 240


# ---------------------------------------------------------------------------
# Requirements-file discovery
# ---------------------------------------------------------------------------


def is_requirements_path(path: str) -> bool:
    """True when ``path`` looks like a pip requirements file.

    Matches ``requirements*.txt`` anywhere, plus any ``.txt`` inside a ``requirements/``
    (or ``requirements.d/``, ``reqs/``) directory — the two layouts real projects use.
    """
    normalized = normalize_path(path)
    if not normalized:
        return False
    parts = normalized.split("/")
    name = parts[-1]
    if _REQUIREMENTS_NAME_RE.match(name):
        return True
    if len(parts) >= 2 and parts[-2].lower() in _REQUIREMENTS_DIRS:
        return name.lower().endswith(".txt")
    return False


def discover_requirements(root: Path, *, limit: int = MAX_REQUIREMENTS_FILES) -> list[str]:
    """Return the repository-relative POSIX paths of the requirements files under ``root``.

    The walk is bounded — :data:`MAX_REQUIREMENTS_DEPTH` levels,
    :data:`~codelens_analyzer.languages.DEFAULT_IGNORE_DIRS` pruned (which is what keeps a
    checked-in ``.venv`` out of the results), symlinks never followed, ``limit`` results —
    because it runs on untrusted trees. Results are ordered shallowest-first.

    Args:
        root: Repository root.
        limit: Maximum number of requirements files to return.

    Returns:
        Repository-relative POSIX paths, e.g. ``["backend/requirements.txt"]``.
    """
    found: list[tuple[int, str]] = []
    queue: list[tuple[Path, int]] = [(Path(root), 0)]
    while queue and len(found) < limit:
        directory, depth = queue.pop(0)
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as exc:
            logger.debug("cannot scan %s for requirements files: %s", directory, exc)
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if (
                        depth < MAX_REQUIREMENTS_DEPTH
                        and entry.name.lower() not in DEFAULT_IGNORE_DIRS
                    ):
                        queue.append((Path(entry.path), depth + 1))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:  # pragma: no cover - racing deletion
                continue
            relative = normalize_path(os.path.relpath(entry.path, str(root)))
            if is_requirements_path(relative):
                found.append((depth, relative))
    found.sort(key=lambda item: (item[0], item[1]))
    return [path for _, path in found[:limit]]


def _project_manifests(root: Path) -> list[str]:
    """Return the non-requirements dependency declarations sitting at ``root``."""
    present: list[str] = []
    for name in PROJECT_MANIFESTS:
        try:
            if (root / name).is_file():
                present.append(name)
        except OSError:  # pragma: no cover - permissions
            continue
    return present


def _read_requirements(path: Path) -> list[str] | None:
    """Read a requirements file's lines, or ``None`` when it cannot be read safely."""
    try:
        if path.stat().st_size > _MAX_REQUIREMENTS_BYTES:
            logger.debug("requirements file %s is implausibly large; not parsed", path)
            return None
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.debug("cannot read requirements file %s: %s", path, exc)
        return None


def _strip_comment(line: str) -> str:
    """Remove a trailing ``#`` comment and surrounding whitespace from a line."""
    without_continuation = line.rstrip().removesuffix("\\").rstrip()
    index = without_continuation.find("#")
    if index == 0:
        return ""
    if index > 0 and without_continuation[index - 1].isspace():
        return without_continuation[:index].strip()
    return without_continuation.strip()


def _requirements_are_pinned(path: Path, *, depth: int = 0, seen: set[Path] | None = None) -> bool:
    """True when every requirement in ``path`` is pinned to an exact ``==`` version.

    That is the precondition for ``--no-deps``, which is the strongest safety posture this
    adapter has (see the module comment). ``-r other.txt`` includes are followed up to
    :data:`_MAX_INCLUDE_DEPTH`; an editable requirement, an unreadable file or a loose
    specifier all answer False, because in each case pip-audit would have to resolve.
    """
    resolved = path.resolve()
    visited = seen if seen is not None else set()
    if resolved in visited or depth > _MAX_INCLUDE_DEPTH:
        return False
    visited.add(resolved)

    lines = _read_requirements(path)
    if lines is None:
        return False

    saw_requirement = False
    for raw in lines:
        line = _strip_comment(raw)
        if not line:
            continue
        if line.startswith("-"):
            include = _INCLUDE_RE.match(line)
            if include is not None:
                nested = (path.parent / include.group(1)).resolve()
                if not _requirements_are_pinned(nested, depth=depth + 1, seen=visited):
                    return False
                saw_requirement = True
                continue
            if line.startswith(("-e", "--editable")):
                return False
            continue  # --index-url, --hash, -c constraints: not requirements
        if line.startswith(("http://", "https://", "git+", "file:", ".", "/")):
            return False  # a direct URL or local path: pip must resolve it
        if "==" not in line:
            return False
        saw_requirement = True
    return saw_requirement


def _requirements_line_index(path: Path) -> dict[str, int]:
    """Map each PEP-503-normalised distribution name in a requirements file to its line.

    pip-audit reports a package, not a location. Resolving the line means a review comment
    lands on the requirement the pull request actually changed, which is also what lets
    ``filter_to_changed_lines`` keep exactly the new dependencies and drop the pre-existing
    ones.
    """
    index: dict[str, int] = {}
    lines = _read_requirements(path)
    if lines is None:
        return index
    for number, raw in enumerate(lines, start=1):
        line = _strip_comment(raw)
        if not line or line.startswith("-"):
            continue
        match = _REQUIREMENT_NAME_RE.match(line)
        if match is None:
            continue
        index.setdefault(_normalize_name(match.group(1)), number)
    return index


def _normalize_name(name: str) -> str:
    """Normalise a distribution name per PEP 503 so lookups always agree."""
    return _NAME_SEPARATOR_RE.sub("-", name.strip()).lower()


# ---------------------------------------------------------------------------
# Advisory parsing helpers
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, else an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _as_str_list(value: Any) -> list[str]:
    """Coerce a scalar-or-list advisory field into a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list | tuple)):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _advisory_url(identifier: str) -> str | None:
    """Return the canonical advisory page for a GHSA / CVE / PYSEC / OSV identifier.

    Casing is preserved as each database publishes it — GitHub's suffix is lowercase,
    MITRE's and OSV's identifiers are uppercase — so the links resolve without a redirect.
    """
    token = identifier.strip()
    upper = token.upper()
    if upper.startswith("GHSA-"):
        return f"https://github.com/advisories/GHSA-{token[5:].lower()}"
    if upper.startswith("CVE-"):
        return f"https://nvd.nist.gov/vuln/detail/{upper}"
    if upper.startswith(("PYSEC-", "OSV-", "GO-", "RUSTSEC-")):
        return f"https://osv.dev/vulnerability/{upper}"
    return None


def _summarise(description: str) -> str:
    """Reduce an advisory description to a single, bounded clause for a finding message."""
    text = " ".join(description.split())
    if not text:
        return ""
    sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    if len(sentence) > _MAX_SUMMARY_CHARS:
        sentence = sentence[:_MAX_SUMMARY_CHARS].rstrip() + "…"
    return sentence


def _resolve_program(value: str) -> str | None:
    """Resolve an executable override to a usable path, or ``None``."""
    candidate = value.strip().strip('"')
    if not candidate:
        return None
    if any(separator in candidate for separator in ("/", "\\")):
        path = Path(candidate)
        return str(path) if path.is_file() else None
    return shutil.which(candidate)


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class PipAuditTool(StaticTool):
    """Audit each ``requirements*.txt`` in a repository with ``pip-audit --format json``.

    One invocation per requirements file, so one unreadable or unresolvable file cannot
    hide the findings of its siblings. The base class's batching machinery does the work:
    :attr:`batch_size` is 1 and :meth:`select_paths` keeps only requirements files, so each
    "batch" is exactly one file.

    Example:
        >>> run = PipAuditTool().run(Path("/srv/clone"))     # doctest: +SKIP
        >>> run.findings[0].rule_id, run.findings[0].path    # doctest: +SKIP
        ('GHSA-h4gh-qq45-vh27', 'backend/requirements.txt')
    """

    name: ClassVar[str] = "pip-audit"
    languages: ClassVar[frozenset[str]] = frozenset({"python"})
    binary: ClassVar[str] = "pip-audit"
    python_module: ClassVar[str | None] = "pip_audit"
    default_timeout: ClassVar[int] = 240
    accepts_paths: ClassVar[bool] = True
    #: One requirements file per invocation.
    batch_size: ClassVar[int] = 1
    #: Only ``0`` is a clean run. pip-audit exits ``1`` both when it finds vulnerabilities
    #: (which yields findings and never reaches :meth:`classify_failure`) and when the
    #: audit itself failed, so treating ``1`` as success would hide an unreachable
    #: advisory database.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0})
    executes_repository_config: ClassVar[bool] = False
    #: The advisory database is remote; pip-audit has no offline mode.
    requires_network: ClassVar[bool] = True

    def __init__(self) -> None:
        """Initialise the adapter. The audited requirements file is set per batch."""
        super().__init__()
        self._requirement: str | None = None

    # -- availability ------------------------------------------------------

    def executable(self) -> list[str] | None:
        """Resolve the pip-audit entry point.

        Order: ``PIP_AUDIT_BIN`` (operator override), the image's isolated virtualenv at
        ``/opt/tools/pip-audit/bin/pip-audit``, ``PATH``, then ``python -m pip_audit``. The
        isolated virtualenv comes before ``PATH`` for the same reason as semgrep's: the
        CLI's transitive pins are deliberately kept out of the application environment, so
        it must be discoverable even when the application venv leads ``PATH``.
        """
        override = os.environ.get(PIP_AUDIT_BIN_ENV_VAR, "")
        if override.strip():
            resolved = _resolve_program(override)
            if resolved:
                return [resolved]
            logger.warning(
                "%s=%r does not resolve to an executable; falling back to PATH",
                PIP_AUDIT_BIN_ENV_VAR,
                override,
            )
        for candidate in _ISOLATED_BINARIES:
            if os.path.isfile(candidate):
                return [candidate]
        return super().executable()

    # -- selection ---------------------------------------------------------

    def precheck(self, root: Path) -> str | None:
        """Skip repositories that declare dependencies in a way pip-audit cannot read safely.

        A ``pyproject.toml``/``poetry.lock``-only project is *not* audited: reaching those
        dependencies means building the analysed repository, which ADR-0013 forbids. Saying
        so explicitly is far better than an empty result.
        """
        if discover_requirements(root, limit=1):
            return None
        manifests = _project_manifests(root)
        if manifests:
            return (
                f"no requirements*.txt (found {', '.join(manifests)}; auditing it would "
                "require building the project)"
            )
        return "no Python requirements file"

    def select_paths(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Keep only existing requirements files from ``paths``.

        The base implementation filters by :attr:`languages`, and a ``requirements.txt`` has
        no language — it is neither Python source nor recognised data. So the filter is
        replaced by :func:`is_requirements_path`.
        """
        selected: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            candidate = normalize_path(raw)
            if not candidate or candidate in seen:
                continue
            if not is_requirements_path(candidate):
                continue
            try:
                if not (root / candidate).is_file():
                    continue
            except OSError:  # pragma: no cover - permissions
                continue
            seen.add(candidate)
            selected.append(candidate)
            if len(selected) >= MAX_REQUIREMENTS_FILES:
                break
        return selected

    def matches_paths(self, paths: Sequence[str] | None) -> bool:
        """True when the changed set touches a requirements file.

        A dependency audit is only interesting on a pull request that moved a dependency
        declaration; the base implementation would fire for any changed ``.py`` file.
        """
        if not paths:
            return True
        return any(is_requirements_path(path) for path in paths)

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the sandboxed environment with pip's own configuration neutralised.

        ``PIP_CONFIG_FILE=os.devnull`` is pip's documented way to ignore every
        configuration file, so neither a user-level ``pip.conf`` nor anything shipped with
        the analysed repository can redirect the index or inject options.
        """
        return build_safe_env(
            {
                "PIP_CONFIG_FILE": os.devnull,
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_INPUT": "1",
                "PYTHONWARNINGS": "ignore",
            }
        )

    # -- execution ---------------------------------------------------------

    def run(
        self,
        root: Path,
        paths: Sequence[str] | None = None,
        *,
        timeout: float | None = None,
    ) -> ToolRun:
        """Audit the repository's requirements files.

        ``paths is None`` means "scan everything", which for this tool means *discover* the
        requirements files rather than scan nothing — that is the only reason this override
        exists. With an explicit ``paths`` the base behaviour is kept: only the requirements
        files the pull request actually touched are audited, because findings on an
        untouched manifest would be filtered out downstream anyway.
        """
        root_path = Path(root)
        if paths is None and root_path.is_dir():
            try:
                paths = discover_requirements(root_path)
            except OSError as exc:  # pragma: no cover - filesystem race
                logger.debug("requirements discovery failed under %s: %s", root_path, exc)
                paths = []
        return super().run(root_path, paths, timeout=timeout)

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Build ``pip-audit --format json --progress-spinner off … --requirement <file>``.

        ``--fix`` is never present: it would rewrite the analysed repository.
        ``--skip-editable`` is always present, so an ``-e .`` line can never cause the
        repository to be built. ``--no-deps`` is added when the file is fully pinned, which
        removes pip from the loop entirely.
        """
        prefix = self.executable()
        if prefix is None or not paths:
            return []
        requirement = normalize_path(paths[0])
        self._requirement = requirement
        argv = [
            *prefix,
            "--format",
            "json",
            "--progress-spinner",
            "off",
            "--skip-editable",
        ]
        if _requirements_are_pinned(root / requirement):
            argv.append("--no-deps")
        else:
            logger.info(
                "%s: %s is not fully pinned, so pip-audit must resolve it "
                "(pip --dry-run; still never installs)",
                self.name,
                requirement,
            )
        argv.extend(["--requirement", requirement])
        return argv

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Parse pip-audit's JSON: the modern ``{"dependencies": [...]}`` and the old flat list."""
        payload = parse_json_bytes(stdout)
        if isinstance(payload, Mapping):
            dependencies = payload.get("dependencies")
        elif isinstance(payload, list):
            # pip-audit < 2.0 emitted the dependency array at the top level.
            dependencies = payload
        else:
            return []
        if not isinstance(dependencies, list):
            return []

        requirement = self._requirement_path(root)
        line_index = self._line_index_for(root, requirement)

        findings: list[ToolFinding] = []
        for item in dependencies:
            findings.extend(self._findings_for(_as_mapping(item), requirement, line_index))
        return findings

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn an unreachable advisory database or an unresolvable file into a skip."""
        text = stderr.decode("utf-8", "replace").lower()
        if not text.strip():
            return None
        if any(marker in text for marker in _OFFLINE_MARKERS):
            return "offline"
        if any(marker in text for marker in _UNPINNED_MARKERS):
            return "requirements are not pinned to exact versions"
        if "no such file" in text or "cannot find" in text:
            return "requirements file is unreadable"
        return None

    # -- internals ---------------------------------------------------------

    def _requirement_path(self, root: Path) -> str:
        """Return the repository-relative requirements file the current batch audited.

        :meth:`build_command` sets this per batch. When :meth:`parse_output` is called
        directly — unit tests replaying recorded pip-audit output — it is recovered from
        ``root``, falling back to ``requirements.txt``.
        """
        if self._requirement:
            return self._requirement
        discovered = discover_requirements(root, limit=1)
        return discovered[0] if discovered else "requirements.txt"

    def _line_index_for(self, root: Path, requirement: str) -> dict[str, int]:
        """Build the package -> line map for ``requirement``, tolerating a missing file."""
        for candidate in (root / requirement, root / PurePosixPath(requirement).name):
            try:
                if candidate.is_file():
                    return _requirements_line_index(candidate)
            except OSError:  # pragma: no cover - permissions
                continue
        return {}

    def _findings_for(
        self,
        dependency: Mapping[str, Any],
        requirement: str,
        line_index: Mapping[str, int],
    ) -> list[ToolFinding]:
        """Project one ``dependencies[]`` entry onto zero or more findings."""
        name = str(dependency.get("name") or "").strip()
        if not name:
            return []
        skip_reason = dependency.get("skip_reason")
        vulns = dependency.get("vulns")
        if not isinstance(vulns, list) or not vulns:
            if skip_reason:
                logger.debug("pip-audit skipped %s: %s", name, skip_reason)
            return []

        version = str(dependency.get("version") or "").strip()
        line = line_index.get(_normalize_name(name))

        findings: list[ToolFinding] = []
        for entry in vulns:
            record = _as_mapping(entry)
            aliases = _as_str_list(record.get("aliases"))
            identifier = str(record.get("id") or "").strip() or (aliases[0] if aliases else "")
            if not identifier:
                continue
            description = str(record.get("description") or "").strip()
            fix_versions = _as_str_list(record.get("fix_versions"))
            # pip-audit reports no severity at all, so the canonical "unknown" mapping in
            # SEVERITY_MAP["pip-audit"] supplies the floor (high — a known-exploitable
            # dependency is not a nit), and the advisory text promotes the families that
            # mean remote code execution.
            severity = to_severity(self.name, "unknown")
            promoted = bool(_CRITICAL_DESCRIPTION_RE.search(description))
            if promoted:
                severity = "critical"

            descriptor = f"{name} {version}".strip()
            summary = _summarise(description)
            message = f"{descriptor}: {identifier}"
            if summary:
                message = f"{message} — {summary}"

            url = _advisory_url(identifier)
            if url is None:
                for alias in aliases:
                    url = _advisory_url(alias)
                    if url is not None:
                        break

            findings.append(
                ToolFinding(
                    tool=self.name,
                    rule_id=identifier,
                    severity=severity,
                    # `to_category` maps every pip-audit finding to
                    # "vulnerable_dependency".
                    category=to_category(self.name, identifier),
                    path=requirement,
                    # None when the package is not named in this file (it came in through a
                    # `-r` include or as a resolved transitive dependency); a file-level
                    # finding still survives diff scoping.
                    line=line,
                    message=message,
                    url=url,
                    raw={
                        "package": name,
                        "installed_version": version,
                        "vulnerability_id": identifier,
                        "aliases": aliases,
                        "fix_versions": fix_versions,
                        "fix_available": bool(fix_versions),
                        "promoted_to_critical": promoted,
                        "requirements_file": requirement,
                        "description": description[: _MAX_SUMMARY_CHARS * 4],
                    },
                )
            )
        return findings
