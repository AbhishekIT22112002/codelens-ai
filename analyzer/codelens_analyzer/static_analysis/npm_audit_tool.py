from __future__ import annotations

# `npm audit` adapter — known-vulnerable npm dependencies, without ever installing them.
#
# This is the cheapest high-signal check CodeLens performs. A pull request that bumps a
# lockfile can pull in a dozen transitive packages, and "one of them has a critical
# advisory" is exactly the kind of thing a human reviewer never notices and a tool always
# does.
#
# Safety: `--package-lock-only` is the whole ballgame
# --------------------------------------------------
# A plain `npm audit` builds the dependency tree from `node_modules`, and will happily run
# an install to get there — which means executing the analysed repository's install
# lifecycle scripts. That is remote code execution by another name and is forbidden
# (ADR-0013). `--package-lock-only` makes npm build the tree *from the lockfile alone*: no
# `node_modules`, no tarball fetch, no `preinstall`/`postinstall`, no build scripts. It is
# the flag that makes this adapter safe, and it is asserted by the test suite. As defence
# in depth `env_for` also sets `npm_config_ignore_scripts=true`, so even a future npm that
# decided to install something could not run a script from it.
#
# The one thing `npm audit` *does* need is the network: it POSTs the dependency tree to the
# registry's bulk-advisory endpoint. Hence `requires_network = True`, and a registry that
# cannot be reached becomes a `skipped_reason`, never an error — an unreachable advisory
# database says nothing about the pull request.
#
# Repository-controlled configuration
# ----------------------------------
# npm reads a project-level `.npmrc`, and the analysed repository owns that file. A hostile
# one could point `registry=` at an attacker-controlled host, which would leak the
# dependency tree and could return fabricated advisories. npm's configuration precedence
# puts *environment* variables above the project `.npmrc`, so `env_for` pins
# `npm_config_registry` (overridable by the operator via `CODELENS_NPM_REGISTRY`). The
# stripped `SAFE_ENV` means nothing else from the worker's environment — proxy settings,
# tokens — reaches npm either.
#
# Monorepos
# ---------
# `accepts_paths` is False: npm audit consumes a manifest, not a file list, and its working
# directory must be the lockfile's directory. A repository may hold several
# (`/package-lock.json`, `webapp/package-lock.json`, `services/api/…`), so `run()`
# discovers every lockfile and audits each one in its own directory, then merges the
# results into a single `ToolRun`. Findings always carry the *repository-relative* lockfile
# path, whatever working directory was used to produce them.
import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar

from ..languages import DEFAULT_IGNORE_DIRS, normalize_path
from .base import StaticTool, ToolFinding, ToolRun, build_safe_env, parse_json_bytes
from .normalizer import to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "ALTERNATE_LOCKFILES",
    "DEFAULT_REGISTRY",
    "LOCKFILE_NAMES",
    "MAX_LOCKFILES",
    "MAX_LOCKFILE_DEPTH",
    "REGISTRY_ENV_VAR",
    "NpmAuditTool",
    "discover_lockfiles",
    "locate_manifests",
]

#: Lockfiles ``npm audit --package-lock-only`` can read, in npm's own preference order.
LOCKFILE_NAMES: tuple[str, ...] = ("npm-shrinkwrap.json", "package-lock.json")

#: Lockfiles from other package managers. npm cannot audit these, but naming them in the
#: skip reason turns a silent "the tool did nothing" into an actionable message.
ALTERNATE_LOCKFILES: tuple[str, ...] = ("bun.lockb", "pnpm-lock.yaml", "yarn.lock")

#: Registry pinned in the child environment so a repository ``.npmrc`` cannot redirect it.
DEFAULT_REGISTRY = "https://registry.npmjs.org/"

#: Operator override for :data:`DEFAULT_REGISTRY`, read from the *worker's* environment.
REGISTRY_ENV_VAR = "CODELENS_NPM_REGISTRY"

#: Most lockfiles audited in one run. A repository with more workspaces than this is far
#: more likely to be a pathological tree than a real project.
MAX_LOCKFILES = 8

#: Directory depth below the repository root that is searched for lockfiles.
MAX_LOCKFILE_DEPTH = 4

#: ``https://github.com/advisories/GHSA-xxxx-yyyy-zzzz`` -> the identifier.
_GHSA_RE = re.compile(r"GHSA(?:-[23456789cfghjmpqrvwx]{4}){3}", re.IGNORECASE)

#: ``CVE-2024-12345``.
_CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.IGNORECASE)

#: A ``"name": {`` or ``"node_modules/@scope/name": {`` key in a lockfile.
_LOCK_ENTRY_RE = re.compile(r'^\s*"([^"]+)"\s*:\s*\{')

#: npm error codes that mean "the advisory database was unreachable".
_OFFLINE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "EAI_AGAIN",
        "ECONNREFUSED",
        "ECONNRESET",
        "ENETUNREACH",
        "ENOAUDIT",
        "ENOTFOUND",
        "EPROXY",
        "ERR_SOCKET_TIMEOUT",
        "ETIMEDOUT",
        "FETCH_ERROR",
    }
)

#: stderr fragments that mean the same thing when npm gave us no structured error code.
_OFFLINE_MARKERS: tuple[str, ...] = (
    "connect econnrefused",
    "getaddrinfo",
    "network",
    "proxy",
    "request to https://registry",
    "socket hang up",
    "unable to get local issuer",
    "unable to resolve",
)

#: Largest lockfile read when mapping a package name to a line number.
_MAX_LOCKFILE_BYTES = 16 * 1024 * 1024

#: Line cap for the same index, so a minified single-line lockfile stays cheap.
_MAX_LOCKFILE_LINES = 400_000

#: Most ``effects`` / ``nodes`` / dependency paths retained as finding evidence.
_MAX_EVIDENCE_ITEMS = 20


# ---------------------------------------------------------------------------
# Lockfile discovery
# ---------------------------------------------------------------------------


def discover_lockfiles(root: Path, *, limit: int = MAX_LOCKFILES) -> list[str]:
    """Return the repository-relative POSIX paths of every npm lockfile under ``root``.

    The walk is bounded — :data:`MAX_LOCKFILE_DEPTH` levels,
    :data:`~codelens_analyzer.languages.DEFAULT_IGNORE_DIRS` pruned, symlinks never
    followed, ``limit`` results — because it runs on untrusted trees. Results are ordered
    shallowest-first so a repository's primary lockfile is audited before its workspaces,
    and a directory holding both ``npm-shrinkwrap.json`` and ``package-lock.json`` yields
    only the shrinkwrap, which is the one npm itself prefers.

    Args:
        root: Repository root.
        limit: Maximum number of lockfiles to return.

    Returns:
        Repository-relative POSIX paths, e.g. ``["webapp/package-lock.json"]``.
    """
    found: list[tuple[int, str]] = []
    queue: list[tuple[Path, int]] = [(Path(root), 0)]
    while queue and len(found) < limit:
        directory, depth = queue.pop(0)
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as exc:
            logger.debug("cannot scan %s for lockfiles: %s", directory, exc)
            continue
        subdirectories: list[Path] = []
        names: set[str] = set()
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_LOCKFILE_DEPTH and entry.name.lower() not in DEFAULT_IGNORE_DIRS:
                        subdirectories.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    names.add(entry.name)
            except OSError:  # pragma: no cover - racing deletion
                continue
        for candidate in LOCKFILE_NAMES:
            if candidate in names:
                relative = os.path.relpath(str(directory / candidate), str(root))
                found.append((depth, normalize_path(relative)))
                break
        queue.extend((child, depth + 1) for child in subdirectories)
    found.sort(key=lambda item: (item[0], item[1]))
    return [path for _, path in found[:limit]]


def locate_manifests(root: Path, names: Sequence[str], *, limit: int = 3) -> list[str]:
    """Return the repository-relative paths of the first ``names`` found under ``root``.

    A bounded sibling of :func:`discover_lockfiles`, used to build an accurate skip reason:
    a repository whose npm project lives in ``webapp/`` should be told it is missing a
    lockfile, not that it is not a JavaScript project at all.
    """
    wanted = set(names)
    found: list[str] = []
    queue: list[tuple[Path, int]] = [(Path(root), 0)]
    while queue and len(found) < limit:
        directory, depth = queue.pop(0)
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_LOCKFILE_DEPTH and entry.name.lower() not in DEFAULT_IGNORE_DIRS:
                        queue.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False) and entry.name in wanted:
                    relative = normalize_path(os.path.relpath(entry.path, str(root)))
                    if relative not in found:
                        found.append(relative)
            except OSError:  # pragma: no cover - racing deletion
                continue
    return found[:limit]


def _parent_dir(path: str) -> str:
    """Return the POSIX parent directory of ``path``; the empty string at the root."""
    normalized = normalize_path(path)
    return normalized.rsplit("/", 1)[0] if "/" in normalized else ""


def _scope_to_changed(lockfiles: Sequence[str], paths: Sequence[str] | None) -> list[str]:
    """Narrow ``lockfiles`` to the workspaces a pull request actually touched.

    In a monorepo, a change under ``webapp/`` says nothing about ``services/api/``, and
    auditing every workspace on every pull request costs a registry round trip each. When
    none of the changed files sits in a workspace that owns a lockfile, every lockfile is
    kept — a repository-wide scan is the safer default.
    """
    if not paths:
        return list(lockfiles)
    directories = {_parent_dir(path) for path in paths}
    scoped = [lockfile for lockfile in lockfiles if _parent_dir(lockfile) in directories]
    return scoped or list(lockfiles)


def _lockfile_line_index(path: Path) -> dict[str, int]:
    """Map each package name in a lockfile to the line its entry starts on.

    npm's JSON report says nothing about *where* in the lockfile a package lives, but a
    review comment is far more useful on the line that introduced the dependency than on
    line 1. Both lockfile shapes are handled: v1's bare ``"express": {`` keys and v2/v3's
    ``"node_modules/express": {`` paths, including nested
    ``node_modules/a/node_modules/b`` (the last segment wins).

    Returns an empty mapping for an unreadable or implausibly large lockfile; the caller
    then falls back to line 1.
    """
    index: dict[str, int] = {}
    try:
        if path.stat().st_size > _MAX_LOCKFILE_BYTES:
            logger.debug("lockfile %s is too large to index", path)
            return index
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for number, line in enumerate(handle, start=1):
                if number > _MAX_LOCKFILE_LINES:
                    break
                match = _LOCK_ENTRY_RE.match(line)
                if match is None:
                    continue
                key = match.group(1)
                if "node_modules/" in key:
                    key = key.rsplit("node_modules/", 1)[1]
                if not key or key.startswith("."):
                    continue
                index.setdefault(key, number)
    except OSError as exc:
        logger.debug("cannot index lockfile %s: %s", path, exc)
    return index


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


def _canonical_id(token: str) -> str:
    """Normalise an advisory id to its published casing.

    GitHub publishes ``GHSA-`` with a lowercase base32 suffix and MITRE publishes ``CVE-``
    entirely uppercase. Getting this right matters because the id becomes
    :attr:`ToolFinding.rule_id`, which feeds the de-duplication fingerprint and is what a
    reviewer pastes into an advisory search.
    """
    if token[:5].upper() == "GHSA-":
        return "GHSA-" + token[5:].lower()
    return token.upper()


def _advisory_ids(*texts: Any) -> list[str]:
    """Extract the GHSA and CVE identifiers named anywhere in ``texts``, GHSA first."""
    ids: list[str] = []
    for pattern in (_GHSA_RE, _CVE_RE):
        for text in texts:
            for chunk in _as_str_list(text):
                for match in pattern.finditer(chunk):
                    token = _canonical_id(match.group(0))
                    if token not in ids:
                        ids.append(token)
    return ids


def _npm_error(payload: Any, stderr: bytes) -> tuple[str, str]:
    """Return ``(code, detail)`` for an ``npm --json`` failure; either may be empty."""
    record = _as_mapping(_as_mapping(payload).get("error"))
    code = str(record.get("code") or "").strip().upper()
    detail = " ".join(
        str(record.get(key)) for key in ("summary", "detail") if record.get(key)
    ).strip()
    if not detail:
        detail = stderr.decode("utf-8", "replace").strip()
    return code, detail


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class NpmAuditTool(StaticTool):
    """Run ``npm audit --json --package-lock-only`` over every npm lockfile in a repository.

    One :class:`~codelens_analyzer.static_analysis.base.ToolFinding` is emitted per
    *advisory*, not per affected package: npm's ``vulnerabilities`` object lists every
    package in the blast radius, including ones affected only transitively, and commenting
    on all of them would report the same advisory a dozen times. Those transitively
    affected packages are recorded in the finding's ``raw["effects"]``, so the blast radius
    stays visible.

    Example:
        >>> run = NpmAuditTool().run(Path("/srv/clone"))   # doctest: +SKIP
        >>> run.findings[0].path                           # doctest: +SKIP
        'webapp/package-lock.json'
    """

    name: ClassVar[str] = "npm-audit"
    languages: ClassVar[frozenset[str]] = frozenset(
        {"javascript", "json", "jsx", "tsx", "typescript"}
    )
    binary: ClassVar[str] = "npm"
    python_module: ClassVar[str | None] = None
    default_timeout: ClassVar[int] = 180
    #: npm audit consumes a manifest, not a file list, and needs the lockfile's directory
    #: as its working directory — see :meth:`run`.
    accepts_paths: ClassVar[bool] = False
    #: Only ``0`` is a clean run. npm exits ``1`` both when it *finds* vulnerabilities
    #: (which yields findings and therefore never reaches :meth:`classify_failure`) and
    #: when the audit itself failed, so treating ``1`` as success would silently hide an
    #: unreachable registry.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0})
    executes_repository_config: ClassVar[bool] = False
    #: The bulk-advisory endpoint is a network call; npm has no offline audit mode.
    requires_network: ClassVar[bool] = True

    #: Minimum severity npm reports. ``low`` keeps everything and lets CodeLens' own
    #: severity gate decide what a reviewer eventually sees.
    audit_level: ClassVar[str] = "low"

    def __init__(self) -> None:
        """Initialise the adapter. Lockfile state is set per invocation by :meth:`run`."""
        super().__init__()
        self._lockfile: str | None = None

    # -- selection ---------------------------------------------------------

    def precheck(self, root: Path) -> str | None:
        """Skip the run unless an npm lockfile exists — that is what keeps it safe.

        Without ``package-lock.json`` / ``npm-shrinkwrap.json`` there is nothing for
        ``--package-lock-only`` to read, and npm would want to resolve the tree from the
        registry or from an install. Skipping is the only correct answer.
        """
        for name in LOCKFILE_NAMES:
            if (root / name).is_file():
                return None
        if discover_lockfiles(root, limit=1):
            return None
        alternates = locate_manifests(root, ALTERNATE_LOCKFILES)
        if alternates:
            return f"no npm lockfile (found {', '.join(alternates)}; npm audit cannot read it)"
        if locate_manifests(root, ("package.json",), limit=1):
            return "no package-lock.json or npm-shrinkwrap.json"
        return "no npm project"

    def matches_paths(self, paths: Sequence[str] | None) -> bool:
        """True when the changed set touches an npm manifest or lockfile.

        The base implementation keys off :attr:`languages`, which would fire for any
        changed ``.json`` or ``.ts`` file. A dependency audit is only interesting when a
        dependency declaration itself moved.
        """
        if not paths:
            return True
        wanted = {*LOCKFILE_NAMES, "package.json"}
        return any(normalize_path(path).rsplit("/", 1)[-1] in wanted for path in paths)

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the sandboxed environment with npm's configuration pinned.

        ``npm_config_*`` environment variables outrank the analysed repository's
        ``.npmrc``, so this is where a hostile ``registry=`` is neutralised.
        ``ignore_scripts`` is defence in depth behind ``--package-lock-only``.
        """
        registry = os.environ.get(REGISTRY_ENV_VAR, "").strip() or DEFAULT_REGISTRY
        return build_safe_env(
            {
                "npm_config_audit_level": self.audit_level,
                "npm_config_fund": "false",
                "npm_config_ignore_scripts": "true",
                "npm_config_progress": "false",
                "npm_config_registry": registry,
                "npm_config_update_notifier": "false",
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
        """Audit every npm lockfile under ``root`` and merge the results into one run.

        ``npm audit`` must execute *in* the directory that owns the lockfile, and the base
        class always uses the repository root as the working directory. So this override
        discovers the lockfiles, delegates one :meth:`StaticTool.run` per lockfile
        directory, and merges the outcomes — sharing ``timeout`` across them so a monorepo
        cannot exceed the caller's budget. When ``paths`` is given, only the workspaces it
        touches are audited (see :func:`_scope_to_changed`); ``paths`` is otherwise unused,
        because :attr:`accepts_paths` is False.

        Never raises: every failure mode ends up recorded on the returned
        :class:`~codelens_analyzer.static_analysis.base.ToolRun`.
        """
        started = time.perf_counter()
        root_path = Path(root)
        if not root_path.is_dir():
            self._lockfile = None
            return super().run(root_path, paths, timeout=timeout)

        try:
            lockfiles = discover_lockfiles(root_path)
        except OSError as exc:  # pragma: no cover - filesystem race
            logger.debug("lockfile discovery failed under %s: %s", root_path, exc)
            lockfiles = []

        if not lockfiles:
            # Let the base class produce the standard "not installed" or precheck result.
            self._lockfile = None
            return super().run(root_path, paths, timeout=timeout)

        selected = _scope_to_changed(lockfiles, paths)
        budget = float(timeout if timeout is not None else self.default_timeout)
        runs: list[ToolRun] = []
        audited = 0
        for lockfile in selected:
            remaining = budget - (time.perf_counter() - started)
            if remaining <= 0.5:
                runs.append(
                    ToolRun(
                        tool=self.name,
                        available=self.is_available(),
                        skipped_reason=f"no time budget left for {lockfile}",
                    )
                )
                continue
            self._lockfile = lockfile
            audited += 1
            runs.append(
                super().run(root_path / PurePosixPath(lockfile).parent, paths, timeout=remaining)
            )
        return self._merge(runs, started, audited)

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Build ``npm audit --json --package-lock-only --audit-level=low``.

        ``--package-lock-only`` is mandatory: it is the flag that guarantees no install, no
        ``node_modules`` read and no lifecycle script from the analysed repository.
        ``paths`` is always empty here (:attr:`accepts_paths` is False) — npm audits the
        manifest in its working directory.
        """
        prefix = self.executable()
        if prefix is None:
            return []
        return [
            *prefix,
            "audit",
            "--json",
            "--package-lock-only",
            f"--audit-level={self.audit_level}",
        ]

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Parse npm's audit report: the v7+ ``vulnerabilities`` map or v6 ``advisories``."""
        payload = parse_json_bytes(stdout)
        if not isinstance(payload, Mapping):
            return []

        lockfile = self._lockfile_path(root)
        line_index = self._line_index_for(root, lockfile)

        vulnerabilities = payload.get("vulnerabilities")
        if isinstance(vulnerabilities, Mapping):
            return self._parse_modern(vulnerabilities, lockfile, line_index)

        advisories = payload.get("advisories")
        if isinstance(advisories, Mapping):
            return self._parse_legacy(advisories, lockfile, line_index)

        if payload.get("error"):
            logger.debug("npm audit returned an error object; classify_failure will read it")
        return []

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn an unreachable registry (or a missing lockfile) into a skip, not an error."""
        payload = parse_json_bytes(stdout)
        code, detail = _npm_error(payload, stderr)
        if code in _OFFLINE_ERROR_CODES:
            return "offline: npm advisory registry unreachable"
        if code in {"ENOLOCK", "EPACKAGELOCK"}:
            return "no package-lock.json or npm-shrinkwrap.json"
        haystack = f"{code} {detail}".lower()
        if any(marker in haystack for marker in _OFFLINE_MARKERS):
            return "offline: npm advisory registry unreachable"
        return None

    # -- internals ---------------------------------------------------------

    def _merge(self, runs: Sequence[ToolRun], started: float, audited: int) -> ToolRun:
        """Fold the per-lockfile runs into one :class:`ToolRun`.

        The merged run is available when *any* lockfile could be audited, skipped only when
        *every* one was, and carries the union of the errors, so a partial monorepo failure
        stays visible instead of being swallowed by a successful sibling. ``audited`` is the
        number of lockfiles actually handed to npm, which becomes ``files_scanned``.
        """
        findings: list[ToolFinding] = []
        errors: list[str] = []
        reasons: list[str] = []
        returncode: int | None = None
        available = False
        for run in runs:
            findings.extend(run.findings)
            available = available or run.available
            if run.returncode is not None:
                returncode = run.returncode
            if run.error and run.error not in errors:
                errors.append(run.error)
            if run.skipped_reason and run.skipped_reason not in reasons:
                reasons.append(run.skipped_reason)
        produced = any(run.ok for run in runs)
        return ToolRun(
            tool=self.name,
            findings=findings,
            available=available,
            duration_ms=int((time.perf_counter() - started) * 1000),
            returncode=returncode,
            error="; ".join(errors) or None,
            skipped_reason=None if produced else ("; ".join(reasons) or None),
            files_scanned=audited,
        )

    def _lockfile_path(self, root: Path) -> str:
        """Return the repository-relative lockfile path the current findings belong to.

        :meth:`run` sets this per lockfile. When :meth:`parse_output` is called directly —
        unit tests replaying recorded npm output — it is recovered from ``root``, falling
        back to ``package-lock.json``.
        """
        if self._lockfile:
            return self._lockfile
        discovered = discover_lockfiles(root, limit=1)
        return discovered[0] if discovered else "package-lock.json"

    def _line_index_for(self, root: Path, lockfile: str) -> dict[str, int]:
        """Build the package -> line map for ``lockfile``, tolerating a missing file."""
        for candidate in (root / lockfile, root / PurePosixPath(lockfile).name):
            try:
                if candidate.is_file():
                    return _lockfile_line_index(candidate)
            except OSError:  # pragma: no cover - permissions
                continue
        return {}

    def _finding(
        self,
        *,
        package: str,
        rule_id: str,
        severity: Any,
        title: str,
        vulnerable_range: str,
        lockfile: str,
        line_index: Mapping[str, int],
        url: str | None,
        raw: dict[str, Any],
    ) -> ToolFinding:
        """Build one advisory finding against the lockfile.

        The fix version is deliberately kept out of :attr:`ToolFinding.message` and put in
        ``raw`` instead: the message feeds the de-duplication fingerprint, and a message
        that changes the day upstream ships a patch would resurrect an already-reported
        advisory as a brand-new finding.
        """
        descriptor = f"{package}@{vulnerable_range}" if vulnerable_range else package
        message = f"{descriptor} — {title}" if title else f"{descriptor} has a known advisory"
        return ToolFinding(
            tool=self.name,
            rule_id=rule_id,
            severity=to_severity(self.name, severity),
            # `to_category` maps every npm-audit finding to "vulnerable_dependency".
            category=to_category(self.name, rule_id),
            path=lockfile,
            # The lockfile line that declares the package when it can be located, so a
            # review comment lands on the dependency the pull request actually moved;
            # line 1 otherwise, which keeps the finding at the top of the file rather than
            # mislocated in the middle of it.
            line=line_index.get(package, 1),
            message=message,
            url=url,
            raw=raw,
        )

    def _parse_modern(
        self,
        vulnerabilities: Mapping[str, Any],
        lockfile: str,
        line_index: Mapping[str, int],
    ) -> list[ToolFinding]:
        """Parse the npm v7+ ``vulnerabilities`` object (``auditReportVersion: 2``)."""
        findings: list[ToolFinding] = []
        seen: set[tuple[str, str]] = set()
        for key, value in vulnerabilities.items():
            entry = _as_mapping(value)
            if not entry:
                continue
            package = str(entry.get("name") or key)
            entry_severity = entry.get("severity")
            entry_range = entry.get("range")
            effects = _as_str_list(entry.get("effects"))[:_MAX_EVIDENCE_ITEMS]
            nodes = _as_str_list(entry.get("nodes"))[:_MAX_EVIDENCE_ITEMS]
            fix_available = entry.get("fixAvailable")
            via = entry.get("via")
            for advisory in via if isinstance(via, list) else []:
                record = _as_mapping(advisory)
                if not record:
                    # A plain string in `via` names another package this one is vulnerable
                    # *through*. The advisory itself is reported on that package's own
                    # entry, so emitting it here as well would duplicate the finding.
                    continue
                advisory_package = str(record.get("name") or package)
                url = record.get("url") if isinstance(record.get("url"), str) else None
                ids = _advisory_ids(url, record.get("cwe"), record.get("title"))
                rule_id = ids[0] if ids else f"npm-{record.get('source') or advisory_package}"
                dedupe_key = (advisory_package, rule_id)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                cvss = _as_mapping(record.get("cvss"))
                findings.append(
                    self._finding(
                        package=advisory_package,
                        rule_id=rule_id,
                        severity=record.get("severity") or entry_severity,
                        title=str(record.get("title") or ""),
                        vulnerable_range=str(record.get("range") or entry_range or ""),
                        lockfile=lockfile,
                        line_index=line_index,
                        url=url,
                        raw={
                            "package": advisory_package,
                            "advisory_ids": ids,
                            "source": record.get("source"),
                            "npm_severity": record.get("severity") or entry_severity,
                            "vulnerable_range": record.get("range") or entry_range,
                            "cwe": _as_str_list(record.get("cwe")),
                            "cvss_score": cvss.get("score"),
                            "cvss_vector": cvss.get("vectorString"),
                            "fix_available": fix_available,
                            "is_direct": entry.get("isDirect"),
                            "effects": effects,
                            "nodes": nodes,
                            "lockfile": lockfile,
                            "audit_report_version": 2,
                        },
                    )
                )
        return findings

    def _parse_legacy(
        self,
        advisories: Mapping[str, Any],
        lockfile: str,
        line_index: Mapping[str, int],
    ) -> list[ToolFinding]:
        """Parse the npm v6 ``advisories`` object, still emitted by old CI images."""
        findings: list[ToolFinding] = []
        for key, value in advisories.items():
            record = _as_mapping(value)
            if not record:
                continue
            package = str(record.get("module_name") or key)
            url = record.get("url") if isinstance(record.get("url"), str) else None
            ids = _advisory_ids(url, record.get("cves"), record.get("cwe"))
            rule_id = ids[0] if ids else f"npm-{record.get('id') or key}"
            dependency_paths: list[str] = []
            reported = record.get("findings")
            for item in reported if isinstance(reported, list) else []:
                dependency_paths.extend(_as_str_list(_as_mapping(item).get("paths"))[:5])
            findings.append(
                self._finding(
                    package=package,
                    rule_id=rule_id,
                    severity=record.get("severity"),
                    title=str(record.get("title") or ""),
                    vulnerable_range=str(record.get("vulnerable_versions") or ""),
                    lockfile=lockfile,
                    line_index=line_index,
                    url=url,
                    raw={
                        "package": package,
                        "advisory_ids": ids,
                        "source": record.get("id"),
                        "npm_severity": record.get("severity"),
                        "vulnerable_range": record.get("vulnerable_versions"),
                        "patched_versions": record.get("patched_versions"),
                        "cwe": _as_str_list(record.get("cwe")),
                        "recommendation": record.get("recommendation"),
                        "fix_available": bool(record.get("patched_versions")),
                        "paths": dependency_paths[:_MAX_EVIDENCE_ITEMS],
                        "lockfile": lockfile,
                        "audit_report_version": 1,
                    },
                )
            )
        return findings
