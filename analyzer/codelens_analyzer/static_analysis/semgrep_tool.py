from __future__ import annotations

# semgrep adapter — the analyzer's semantic security scanner.
#
# ruff and eslint find style and correctness problems; semgrep is the only tool in the
# set that reasons about *dataflow-ish patterns* ("this request parameter reaches a raw
# SQL string", "this user value reaches `eval`"), which is where the security findings a
# reviewer actually cares about come from. It is therefore the highest-value tool here —
# and the most awkward one to run, for two reasons.
#
# Offline rulesets (the important part)
# ------------------------------------
# semgrep's usual invocation is `--config p/ci`, which **downloads** the ruleset from
# semgrep's registry on every scan. CodeLens must analyse a pull request with no outbound
# network at analysis time (ADR-0013, build-contract section 15), so a registry fetch is
# not an option: it would either fail the scan or silently turn every analysis into a
# network dependency on a third party. `resolve_ruleset` therefore tries, in order:
#
#   1. ``SEMGREP_RULES`` — an operator override. A path (file or directory) is used
#      directly; a registry shorthand (``p/…``, ``r/…``) is honoured as an explicit,
#      deliberate opt-in to a fetch by whoever set the variable.
#   2. :data:`BUNDLED_RULESET_DIR` — ``static_analysis/rulesets/``, a directory of YAML
#      rules shipped inside this package. This is the intended production path: rules are
#      vendored, reviewed and versioned with the code, and `--config <dir>` never touches
#      the network.
#   3. :data:`REGISTRY_RULESET` (``p/ci``) — **only** when semgrep's own rule cache is
#      already warm, i.e. somebody has run semgrep on this machine before and the rules
#      are on disk. Then `--config p/ci` resolves from that cache.
#   4. Nothing — the run is reported as ``skipped_reason="no offline ruleset"``. A skipped
#      tool is an honest signal on a pull request; a scan that quietly reached out to a
#      registry is not.
#
# The other two network calls semgrep makes on its own — metrics upload and the version
# check — are disabled twice over: by ``--metrics=off`` / ``--disable-version-check`` on
# the command line and by ``SEMGREP_SEND_METRICS=off`` /
# ``SEMGREP_ENABLE_VERSION_CHECK=0`` in the child environment, because a future semgrep
# release could rename either flag but is unlikely to break both mechanisms at once.
#
# Isolated virtualenv
# -------------------
# In the backend image semgrep lives in its **own** virtualenv at ``/opt/tools/semgrep``
# rather than in the application environment, because semgrep requires PyJWT 2.13 while
# the API pins ``pyjwt==2.10.1`` — installing both into one environment is unresolvable.
# semgrep is only ever executed as a subprocess and never imported, so the private
# virtualenv costs nothing. :meth:`SemgrepTool.executable` therefore resolves
# ``SEMGREP_BIN`` -> ``/opt/tools/semgrep/bin/semgrep`` -> ``PATH`` -> ``python -m
# semgrep``, so the adapter works in the container, in a developer venv and in CI without
# configuration.
#
# Safety
# ------
# semgrep is a parser and pattern matcher: it never imports, installs or executes the code
# it analyses, and no flag used here can change that. The one repository-controlled input
# it *could* pick up is a checked-in ``.semgrep.yml``; passing an explicit ``--config``
# means the analysed repository's rules are never loaded, so a hostile repository cannot
# define a rule that suppresses findings or, via a ruleset URL, exfiltrate anything.
import logging
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

from .base import StaticTool, ToolFinding, build_safe_env, parse_json_bytes, relative_path
from .normalizer import to_category, to_severity

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "BUNDLED_RULESET_DIR",
    "INJECTION_CWE_IDS",
    "REGISTRY_RULESET",
    "RULESET_ENV_VAR",
    "SEMGREP_BIN_ENV_VAR",
    "SemgrepTool",
]

#: Environment variable that overrides the ruleset (a path, or a ``p/…`` shorthand).
RULESET_ENV_VAR = "SEMGREP_RULES"

#: Environment variable that overrides the semgrep executable.
SEMGREP_BIN_ENV_VAR = "SEMGREP_BIN"

#: Directory of vendored YAML rules shipped with the analyzer. Preferred over anything
#: from the registry because ``--config <dir>`` is guaranteed network-free.
BUNDLED_RULESET_DIR: Path = Path(__file__).resolve().parent / "rulesets"

#: Registry ruleset used only when semgrep's rule cache is already populated.
REGISTRY_RULESET = "p/ci"

#: semgrep entry points inside the image's isolated virtualenv, tried before ``PATH``.
_ISOLATED_BINARIES: tuple[str, ...] = ("/opt/tools/semgrep/bin/semgrep",)

#: File extensions that make a directory a usable semgrep ruleset.
_RULE_SUFFIXES: frozenset[str] = frozenset({".yaml", ".yml"})

#: Registry shorthands accepted from :data:`RULESET_ENV_VAR`.
_REGISTRY_PREFIXES: tuple[str, ...] = ("p/", "r/", "s/")

#: CWE identifiers whose presence, together with ``metadata.confidence == HIGH``, promotes
#: a semgrep finding to ``critical``. These are the injection and deserialisation families:
#: the classes of bug that turn a pull request into remote code execution.
INJECTION_CWE_IDS: frozenset[int] = frozenset(
    {
        74,  # improper neutralisation of special elements (injection, generic)
        77,  # command injection
        78,  # OS command injection
        79,  # cross-site scripting
        88,  # argument injection
        89,  # SQL injection
        90,  # LDAP injection
        91,  # XML injection
        94,  # code injection
        95,  # eval injection
        96,  # static code injection
        97,  # server-side includes injection
        98,  # PHP remote file inclusion
        470,  # unsafe reflection
        502,  # deserialisation of untrusted data
        564,  # SQL injection via Hibernate
        611,  # XML external entity
        643,  # XPath injection
        917,  # expression-language injection
        1336,  # server-side template injection
    }
)

#: ``CWE-89: Improper Neutralization …`` -> ``89``.
_CWE_RE = re.compile(r"CWE[-\s]?(\d{1,5})", re.IGNORECASE)

#: stderr/``errors[]`` fragments that mean "the ruleset could not be obtained".
_REGISTRY_FAILURE_MARKERS: tuple[str, ...] = (
    "could not resolve host",
    "connection aborted",
    "connection error",
    "connection refused",
    "connection reset",
    "failed to download",
    "failed to resolve",
    "max retries exceeded",
    "name or service not known",
    "network is unreachable",
    "no such host",
    "proxy",
    "registry",
    "semgrep.dev",
    "ssl",
    "temporary failure in name resolution",
    "unable to download",
)

#: Fragments that mean "the ruleset we passed is unusable" (a configuration defect).
_CONFIG_FAILURE_MARKERS: tuple[str, ...] = (
    "invalid configuration",
    "invalid rule",
    "invalid yaml",
    "no config",
    "no rules",
    "rule must have",
    "unable to parse rule",
    "unknown language",
)

#: Fragments that mean "there was nothing for semgrep to look at".
_NO_TARGET_MARKERS: tuple[str, ...] = (
    "no files were analyzed",
    "no targets",
    "nothing to scan",
)

#: Largest source snippet retained as finding evidence, in characters.
_MAX_SNIPPET_CHARS = 400

#: Maximum directory entries examined when probing semgrep's rule cache.
_CACHE_PROBE_LIMIT = 512


# ---------------------------------------------------------------------------
# Ruleset resolution
# ---------------------------------------------------------------------------


def _looks_like_registry(value: str) -> bool:
    """True when ``value`` is a semgrep registry shorthand rather than a filesystem path."""
    return value.startswith(_REGISTRY_PREFIXES) or value.startswith(("http://", "https://"))


def _directory_holds_rules(directory: Path) -> bool:
    """True when ``directory`` contains at least one YAML rule file (recursively)."""
    try:
        if not directory.is_dir():
            return False
        for entry in directory.rglob("*"):
            if entry.is_file() and entry.suffix.lower() in _RULE_SUFFIXES:
                return True
    except OSError as exc:  # pragma: no cover - permissions / racing deletion
        logger.debug("could not inspect ruleset directory %s: %s", directory, exc)
    return False


def _rule_cache_directories() -> tuple[Path, ...]:
    """Return the directories semgrep may have cached registry rules in."""
    candidates: list[Path] = []
    try:
        home = Path.home()
    except (OSError, RuntimeError):  # pragma: no cover - HOME unset
        home = None
    if home is not None:
        candidates.append(home / ".semgrep" / "cache")
        candidates.append(home / ".cache" / "semgrep")
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        candidates.append(Path(xdg) / "semgrep")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / "semgrep" / "Cache")
    return tuple(candidates)


def _registry_cache_is_warm() -> bool:
    """True when semgrep already has registry rules on disk.

    Only then may :data:`REGISTRY_RULESET` be used, because ``--config p/ci`` resolves
    from the cache instead of fetching. The probe is bounded to
    :data:`_CACHE_PROBE_LIMIT` entries so a pathological cache directory cannot stall a
    pull-request analysis.
    """
    for directory in _rule_cache_directories():
        examined = 0
        try:
            if not directory.is_dir():
                continue
            for entry in directory.rglob("*"):
                examined += 1
                if examined > _CACHE_PROBE_LIMIT:
                    break
                if entry.is_file() and entry.stat().st_size > 0:
                    logger.debug("semgrep rule cache looks warm: %s", directory)
                    return True
        except OSError as exc:  # pragma: no cover - permissions
            logger.debug("could not probe semgrep cache %s: %s", directory, exc)
    return False


def _resolve_program(value: str) -> str | None:
    """Resolve an executable override to an absolute path, or ``None``."""
    candidate = value.strip().strip('"')
    if not candidate:
        return None
    if any(sep in candidate for sep in ("/", "\\")):
        path = Path(candidate)
        if path.is_file():
            return str(path)
        return None
    return shutil.which(candidate)


# ---------------------------------------------------------------------------
# Result parsing helpers
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, else an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _as_str_list(value: Any) -> list[str]:
    """Coerce a semgrep metadata field that may be a scalar or a list into a list of str."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list | tuple)):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _cwe_ids(metadata: Mapping[str, Any]) -> list[int]:
    """Extract the numeric CWE ids named anywhere in ``metadata['cwe']``."""
    ids: list[int] = []
    for text in _as_str_list(metadata.get("cwe")):
        for match in _CWE_RE.finditer(text):
            try:
                ids.append(int(match.group(1)))
            except ValueError:  # pragma: no cover - the regex only matches digits
                continue
    return ids


def _documentation_url(check_id: str, metadata: Mapping[str, Any]) -> str | None:
    """Pick the most useful documentation link for a semgrep rule."""
    for key in ("source", "shortlink", "semgrep.dev/rule"):
        value = metadata.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    references = _as_str_list(metadata.get("references"))
    for reference in references:
        if reference.startswith(("http://", "https://")):
            return reference
    if check_id and "." in check_id and " " not in check_id:
        return f"https://semgrep.dev/r/{check_id}"
    return None


def _contains_any(text: str, markers: Sequence[str]) -> bool:
    """True when ``text`` (already lowercased) contains any of ``markers``."""
    return any(marker in text for marker in markers)


def _failure_text(stdout: bytes, stderr: bytes) -> str:
    """Return a lowercased blob of everything semgrep said about a failed scan.

    Both the structured ``errors[]`` array and raw stderr are used: semgrep reports rule
    and target problems in the JSON document, but a hard failure (bad flag, missing
    interpreter, unreachable registry) only ever reaches stderr.
    """
    parts: list[str] = []
    payload = parse_json_bytes(stdout)
    if isinstance(payload, Mapping):
        errors = payload.get("errors")
        if isinstance(errors, list):
            for error in errors:
                record = _as_mapping(error)
                for key in ("message", "long_msg", "short_msg", "type", "path"):
                    value = record.get(key)
                    if isinstance(value, str):
                        parts.append(value)
                if not record:
                    parts.append(str(error))
    parts.append(stderr.decode("utf-8", "replace"))
    return " ".join(parts).lower()


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


class SemgrepTool(StaticTool):
    """Run ``semgrep scan`` with a network-free ruleset and normalise its JSON output.

    The adapter is deliberately conservative about *when* it runs: :meth:`precheck`
    refuses the scan outright when no offline ruleset can be resolved, rather than letting
    semgrep fall back to a registry download. See the module comment for the full ordering.

    Example:
        >>> tool = SemgrepTool()
        >>> run = tool.run(Path("/srv/clone"), ["app/api/routes.py"])   # doctest: +SKIP
        >>> [f.rule_id for f in run.findings]                           # doctest: +SKIP
        ['python.django.security.injection.sql.sql-injection-db-cursor-execute']
    """

    name: ClassVar[str] = "semgrep"
    languages: ClassVar[frozenset[str]] = frozenset(
        {"javascript", "jsx", "python", "tsx", "typescript"}
    )
    binary: ClassVar[str] = "semgrep"
    python_module: ClassVar[str | None] = "semgrep"
    default_timeout: ClassVar[int] = 300
    accepts_paths: ClassVar[bool] = True
    #: 0 = clean, 1 = findings. 2/4/7/8 are semgrep's error codes and go through
    #: :meth:`classify_failure`.
    success_returncodes: ClassVar[frozenset[int]] = frozenset({0, 1})
    executes_repository_config: ClassVar[bool] = False
    #: False *by construction*: the ruleset is always local (or an already-cached registry
    #: ruleset), and metrics/version checks are disabled on the command line and in the env.
    requires_network: ClassVar[bool] = False

    #: Seconds semgrep may spend on one rule against one file. Bounds the pathological
    #: case (a huge minified file against a regex-heavy rule) without capping the run.
    rule_timeout: ClassVar[int] = 10

    def __init__(self) -> None:
        """Initialise the adapter. The resolved ruleset is recomputed on every run."""
        super().__init__()
        self._ruleset: str | None = None

    # -- availability ------------------------------------------------------

    def executable(self) -> list[str] | None:
        """Resolve the semgrep entry point.

        Order: ``SEMGREP_BIN`` (operator override), the image's isolated virtualenv at
        ``/opt/tools/semgrep/bin/semgrep``, ``PATH``, then ``python -m semgrep``. The
        isolated virtualenv comes before ``PATH`` deliberately: semgrep's dependency pins
        conflict with the application's (PyJWT 2.13 vs 2.10.1), so it is installed
        separately and must be found even when the application venv is first on ``PATH``.
        """
        override = os.environ.get(SEMGREP_BIN_ENV_VAR, "")
        if override.strip():
            resolved = _resolve_program(override)
            if resolved:
                return [resolved]
            logger.warning(
                "%s=%r does not resolve to an executable; falling back to PATH",
                SEMGREP_BIN_ENV_VAR,
                override,
            )
        for candidate in _ISOLATED_BINARIES:
            if os.path.isfile(candidate):
                return [candidate]
        return super().executable()

    # -- selection ---------------------------------------------------------

    def resolve_ruleset(self) -> str | None:
        """Return the ``--config`` value to scan with, or ``None`` when none is available.

        Returns:
            An absolute path to a bundled rule file/directory, a registry shorthand the
            operator opted into, :data:`REGISTRY_RULESET` when semgrep's rule cache is
            warm, or ``None`` — which makes :meth:`precheck` skip the run.
        """
        override = os.environ.get(RULESET_ENV_VAR, "").strip().strip('"')
        if override:
            if _looks_like_registry(override):
                logger.info(
                    "%s=%s is a registry ruleset; semgrep may fetch it (operator opt-in)",
                    RULESET_ENV_VAR,
                    override,
                )
                return override
            path = Path(override)
            if path.is_file() or _directory_holds_rules(path):
                return str(path.resolve())
            logger.warning("%s=%s is not a readable ruleset; ignoring", RULESET_ENV_VAR, override)

        if _directory_holds_rules(BUNDLED_RULESET_DIR):
            return str(BUNDLED_RULESET_DIR)

        if _registry_cache_is_warm():
            logger.debug("using %s from semgrep's warm rule cache", REGISTRY_RULESET)
            return REGISTRY_RULESET

        return None

    def precheck(self, root: Path) -> str | None:
        """Skip the run when no ruleset can be resolved without touching the registry."""
        self._ruleset = self.resolve_ruleset()
        if self._ruleset is None:
            return "no offline ruleset"
        return None

    def env_for(self, root: Path) -> dict[str, str]:
        """Return the sandboxed environment, with semgrep's phone-home features disabled.

        Belt and braces with ``--metrics=off`` / ``--disable-version-check``: a future
        semgrep release could rename a flag, but is unlikely to drop both mechanisms.
        """
        return build_safe_env(
            {
                "SEMGREP_SEND_METRICS": "off",
                "SEMGREP_ENABLE_VERSION_CHECK": "0",
                "SEMGREP_USER_AGENT_APPEND": "codelens",
            }
        )

    # -- execution ---------------------------------------------------------

    def build_command(self, root: Path, paths: Sequence[str]) -> list[str]:
        """Build ``semgrep scan --json --quiet --metrics=off … --config <ruleset> <paths>``.

        No flag here can install a package or execute analysed code: semgrep only parses.
        The explicit ``--config`` is also a safety property — it means a checked-in
        ``.semgrep.yml`` in the analysed repository is never loaded.
        """
        prefix = self.executable()
        if prefix is None:
            return []
        ruleset = self._ruleset or self.resolve_ruleset()
        if ruleset is None:
            logger.debug("semgrep: no ruleset available, skipping batch")
            return []
        self._ruleset = ruleset
        argv = [
            *prefix,
            "scan",
            "--json",
            "--quiet",
            "--metrics=off",
            "--disable-version-check",
            "--timeout",
            str(max(1, self.rule_timeout)),
            "--config",
            ruleset,
        ]
        argv.extend(paths if paths else ["."])
        return argv

    def parse_output(
        self,
        stdout: bytes,
        stderr: bytes,
        returncode: int,
        root: Path,
    ) -> list[ToolFinding]:
        """Convert semgrep's ``results[]`` array into normalised findings.

        ``errors[]`` is deliberately *not* turned into findings — a rule that failed to
        parse or a target semgrep could not read is a scan problem, not a problem with the
        pull request, so it is surfaced through :meth:`classify_failure` instead.
        """
        payload = parse_json_bytes(stdout)
        if not isinstance(payload, Mapping):
            return []

        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            logger.debug("semgrep reported %d scan error(s)", len(errors))

        results = payload.get("results")
        if not isinstance(results, list):
            return []

        findings: list[ToolFinding] = []
        for item in results:
            finding = self._to_finding(_as_mapping(item), root)
            if finding is not None:
                findings.append(finding)
        return findings

    def classify_failure(self, stdout: bytes, stderr: bytes, returncode: int) -> str | None:
        """Turn semgrep's error exits into a skip reason where that is the honest answer.

        A ruleset that could not be fetched, or a batch with nothing semgrep understands,
        is a *skip*. Anything else is a genuine error and is reported as one.
        """
        text = _failure_text(stdout, stderr)
        if not text.strip():
            if returncode == 8:
                return "no files semgrep can analyse"
            return None
        if _contains_any(text, _NO_TARGET_MARKERS) or returncode == 8:
            return "no files semgrep can analyse"
        if _contains_any(text, _REGISTRY_FAILURE_MARKERS):
            return "no offline ruleset"
        if _contains_any(text, _CONFIG_FAILURE_MARKERS):
            return "invalid semgrep ruleset"
        return None

    # -- internals ---------------------------------------------------------

    def _to_finding(self, item: Mapping[str, Any], root: Path) -> ToolFinding | None:
        """Project one semgrep result onto a :class:`ToolFinding`."""
        check_id = str(item.get("check_id") or "").strip()
        raw_path = item.get("path")
        path = relative_path(root, str(raw_path)) if isinstance(raw_path, str) else ""
        if not path:
            logger.debug("semgrep result without a path (%s); dropped", check_id or "?")
            return None

        start = _as_mapping(item.get("start"))
        end = _as_mapping(item.get("end"))
        extra = _as_mapping(item.get("extra"))
        metadata = _as_mapping(extra.get("metadata"))

        severity = to_severity(self.name, extra.get("severity"))
        cwe_ids = _cwe_ids(metadata)
        confidence = str(metadata.get("confidence") or "").strip().upper()
        promoted = confidence == "HIGH" and any(cwe in INJECTION_CWE_IDS for cwe in cwe_ids)
        if promoted:
            severity = "critical"

        message = str(extra.get("message") or "").strip()
        snippet = str(extra.get("lines") or "").strip()

        raw: dict[str, Any] = {
            "check_id": check_id,
            "semgrep_severity": extra.get("severity"),
            "category": metadata.get("category"),
            "confidence": metadata.get("confidence"),
            "cwe": _as_str_list(metadata.get("cwe")),
            "cwe_ids": cwe_ids,
            "owasp": _as_str_list(metadata.get("owasp")),
            "references": _as_str_list(metadata.get("references"))[:5],
            "technology": _as_str_list(metadata.get("technology")),
            "impact": metadata.get("impact"),
            "likelihood": metadata.get("likelihood"),
            "vulnerability_class": _as_str_list(metadata.get("vulnerability_class")),
            "promoted_to_critical": promoted,
            "fix": extra.get("fix"),
            "engine_kind": extra.get("engine_kind"),
        }
        if snippet:
            raw["lines"] = snippet[:_MAX_SNIPPET_CHARS]

        return ToolFinding(
            tool=self.name,
            rule_id=check_id,
            severity=severity,
            # `to_category` owns the semgrep metadata heuristics (cwe/owasp -> security);
            # it needs the whole result, not just the rule id.
            category=to_category(self.name, check_id, item),
            path=path,
            line=start.get("line"),
            end_line=end.get("line"),
            column=start.get("col"),
            message=message,
            url=_documentation_url(check_id, metadata),
            raw=raw,
        )
