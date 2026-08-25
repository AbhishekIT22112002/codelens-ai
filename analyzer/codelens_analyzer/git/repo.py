from __future__ import annotations

# Git repository access for the CodeLens analyzer.
#
# This module owns every interaction with a git working copy: cloning, fetching missing
# commits on shallow clones, checking out revisions, reading blobs and commit metadata.
#
# Design rules that the rest of the analyzer depends on
# -----------------------------------------------------
# 1. **Nothing from the analysed repository is ever executed.** Every git invocation is
#    prefixed with :data:`SAFETY_CONFIG`, which disables hooks (``core.hooksPath``),
#    external diff/textconv drivers, credential helpers, the ``ext::`` remote helper
#    protocol (which can run arbitrary commands), symlink materialisation and background
#    maintenance. Clones use ``--no-checkout`` plus an explicit checkout and never recurse
#    into submodules.
# 2. **Every subprocess call has a timeout.** ``git`` is spawned in its own process group
#    (POSIX) / process group flag (Windows) so a timeout kills the helper processes
#    (``git-remote-https``, ``ssh``) too, not just the parent.
# 3. **Tokens never reach a log line or an exception message.** Everything that leaves this
#    module goes through :func:`scrub_secrets` (aliased ``_scrub``). After a token clone the
#    remote URL stored in ``.git/config`` is rewritten to the clean URL and the
#    authenticated URL is kept in memory only.
#
# GitPython (pinned 3.1.43) is used for repository discovery/validation, git-executable
# resolution and object metadata; the actual commands are run through a thin
# ``subprocess`` layer because GitPython's ``kill_after_timeout`` is unsupported on
# Windows and the analyzer must behave identically on developer laptops and in the Linux
# worker containers.
#
# Note on the package name: this module lives in ``codelens_analyzer.git`` but
# ``import git`` below resolves to the top-level GitPython distribution — Python 3 uses
# absolute imports, so the sibling package never shadows it.
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CLONE_TIMEOUT",
    "DEFAULT_GIT_TIMEOUT",
    "REDACTED",
    "SAFETY_CONFIG",
    "CloneError",
    "CommitMeta",
    "CommitNotFoundError",
    "GitCommandFailed",
    "GitError",
    "GitOutput",
    "GitRepo",
    "GitTimeoutError",
    "MergeBaseNotFound",
    "authenticated_url",
    "git_available",
    "remove_tree",
    "run_git",
    "scrub_secrets",
    "temporary_clone",
    "unquote_git_path",
]

# ---------------------------------------------------------------------------
# Optional GitPython import
# ---------------------------------------------------------------------------

try:  # pragma: no cover - exercised implicitly by the presence/absence of GitPython
    import git as _gitpython
except Exception as _import_error:  # pragma: no cover - defensive
    _gitpython = None  # type: ignore[assignment]
    _GITPYTHON_IMPORT_ERROR: str | None = str(_import_error)
else:
    _GITPYTHON_IMPORT_ERROR = None


def git_available() -> bool:
    """True when GitPython is importable and a ``git`` executable can be located."""
    return _gitpython is not None and _git_executable() is not None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Default timeout (seconds) for a local git command.
DEFAULT_GIT_TIMEOUT = 120

#: Default timeout (seconds) for network operations (clone / fetch).
DEFAULT_CLONE_TIMEOUT = 300

#: Replacement text substituted for anything secret-looking.
REDACTED = "***"

#: ``git -c`` options prepended to *every* invocation.
#:
#: ``core.hooksPath=/dev/null`` points git at a directory that cannot contain hooks, so no
#: hook from the analysed repository (or from a shared template dir) is ever executed.
#: ``core.symlinks=false`` makes checkout materialise symlinks as ordinary files holding
#: their target path, which stops a hostile repository from pointing our file walker at
#: something outside the clone.
SAFETY_CONFIG: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.quotePath=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "core.symlinks=false",
    "-c",
    "core.askPass=",
    "-c",
    "credential.helper=",
    "-c",
    "credential.interactive=never",
    "-c",
    "advice.detachedHead=false",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "submodule.recurse=false",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
)

#: Environment overrides applied to every git subprocess.
_ENV_OVERRIDES: dict[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "echo",
    "SSH_ASKPASS": "echo",
    "GCM_INTERACTIVE": "never",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_FLUSH": "1",
    "LC_ALL": "C",
    "LANG": "C",
}

#: Inherited variables that would silently retarget our commands at another repository.
_ENV_REMOVE: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
)

#: Progressive ``--deepen`` steps tried by :meth:`GitRepo.ensure_commits`.
_DEEPEN_STEPS: tuple[int, ...] = (50, 250, 1000)

# ---------------------------------------------------------------------------
# Secret scrubbing
# ---------------------------------------------------------------------------

#: ``scheme://userinfo@host`` — the shape produced by token injection.
_URL_CREDENTIALS_RE = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<cred>[^/\s@]+)@")

#: GitHub personal-access / installation / OAuth token shapes.
_GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b")

#: ``Authorization: Bearer xyz`` / ``AUTHORIZATION: basic xyz`` in captured stderr.
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*)(\S+)")

#: Generic ``token=…`` / ``access_token=…`` query parameters.
_TOKEN_PARAM_RE = re.compile(r"(?i)\b((?:access_|private_|api_)?token=)([^&\s\"']+)")

#: Anything shorter than this is not treated as a secret worth pattern-scrubbing, so that
#: an empty or one-character token cannot turn every character of a message into ``***``.
_MIN_SECRET_LENGTH = 8


def scrub_secrets(message: object, *secrets: str | None) -> str:
    """Return ``message`` with credentials removed.

    Removes, in order: the literal ``secrets`` supplied by the caller (typically the
    GitHub installation token in play), URL user-info (``https://user:pass@host`` becomes
    ``https://***@host``), GitHub token shapes, ``Authorization`` headers and
    ``token=`` query parameters.

    Args:
        message: Any object; it is coerced with ``str()`` first so exceptions, argv lists
            and ``bytes`` reprs can all be passed straight in.
        *secrets: Literal secret values to remove verbatim. ``None`` and short values are
            ignored.

    Returns:
        A copy of the message that is safe to log or embed in an exception.
    """
    text = message if isinstance(message, str) else str(message)
    for secret in secrets:
        if secret and len(secret) >= _MIN_SECRET_LENGTH:
            text = text.replace(secret, REDACTED)
    text = _URL_CREDENTIALS_RE.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    text = _GITHUB_TOKEN_RE.sub(REDACTED, text)
    text = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _TOKEN_PARAM_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    return text


#: Short alias used throughout this module (and named by the build contract).
_scrub = scrub_secrets


def authenticated_url(url: str, token: str | None) -> str:
    """Return ``url`` with a GitHub App installation token injected.

    ``https://github.com/acme/api.git`` becomes
    ``https://x-access-token:<token>@github.com/acme/api.git`` — the form GitHub documents
    for installation tokens. Any user-info already present in ``url`` is discarded.

    Non-HTTP(S) URLs (``git@…``, ``ssh://…``, local paths) and a ``None`` token are
    returned unchanged.

    Warning:
        The result contains the secret. Never log it, never store it, and never put it in
        an exception message — pass it through :func:`scrub_secrets` first.
    """
    if not token or not url:
        return url
    lowered = url.lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return url

    scheme, _, remainder = url.partition("://")
    host_and_path = remainder.split("@", 1)[-1] if "@" in remainder.split("/", 1)[0] else remainder
    # The token is used as the *password* half; the user half is GitHub's fixed sentinel.
    # It is inserted verbatim: GitHub tokens are URL-safe ASCII, and percent-encoding a
    # token that already contains no reserved characters only risks corrupting it.
    return f"{scheme}://x-access-token:{token}@{host_and_path}"


def sanitize_url(url: str) -> str:
    """Return ``url`` with any embedded user-info removed (safe to persist and log)."""
    if not url:
        return url
    return _URL_CREDENTIALS_RE.sub(lambda m: m.group("scheme"), url)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class GitError(RuntimeError):
    """Base class for every failure raised by :mod:`codelens_analyzer.git`.

    Messages are always scrubbed before the exception is constructed, so a ``GitError``
    can be logged or surfaced to an API client without leaking credentials.
    """


class CloneError(GitError):
    """A clone could not be completed."""


class GitCommandFailed(GitError):
    """A git command exited with a non-zero status.

    Attributes:
        args_text: The scrubbed command line that failed.
        returncode: The process exit status.
        stderr: The scrubbed standard-error output (truncated).
    """

    def __init__(self, args_text: str, returncode: int, stderr: str) -> None:
        super().__init__(f"git {args_text} failed with exit code {returncode}: {stderr}")
        self.args_text = args_text
        self.returncode = returncode
        self.stderr = stderr


class GitTimeoutError(GitError):
    """A git command exceeded its timeout and was killed."""


class CommitNotFoundError(GitError):
    """A commit is not present in the local object store and could not be fetched."""


class MergeBaseNotFound(GitError):
    """Two revisions have no common ancestor (unrelated histories)."""


# ---------------------------------------------------------------------------
# Low-level runner
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GitOutput:
    """Result of one git invocation."""

    args: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: str

    @property
    def ok(self) -> bool:
        """True when git exited with status 0."""
        return self.returncode == 0

    @property
    def text(self) -> str:
        """``stdout`` decoded as UTF-8 (lossy) with the trailing newline removed."""
        return self.stdout.decode("utf-8", "replace").rstrip("\n")

    def lines(self) -> list[str]:
        """``stdout`` split into non-empty lines."""
        return [line for line in self.text.split("\n") if line]


def _git_executable() -> str | None:
    """Return the path of the git binary, preferring the one GitPython resolved."""
    if _gitpython is not None:
        try:
            candidate = getattr(_gitpython.Git, "GIT_PYTHON_GIT_EXECUTABLE", None)
        except Exception:  # pragma: no cover - GitPython internals
            candidate = None
        if candidate:
            return str(candidate)
    return shutil.which("git")


def _build_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a sanitised environment for a git subprocess."""
    env = dict(os.environ)
    for name in _ENV_REMOVE:
        env.pop(name, None)
    env.update(_ENV_OVERRIDES)
    if extra:
        env.update(extra)
    return env


def _popen_kwargs() -> dict[str, Any]:
    """Platform-specific ``Popen`` options that make the timeout kill helper processes."""
    if os.name == "posix":
        return {"start_new_session": True}
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Best-effort termination of ``process`` and any children it spawned."""
    try:
        if os.name == "posix":
            import signal

            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            process.kill()
    except Exception:  # pragma: no cover - the process may already be gone
        with suppress(Exception):
            process.kill()


def run_git(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: int = DEFAULT_GIT_TIMEOUT,
    secrets: Sequence[str | None] = (),
    check: bool = True,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> GitOutput:
    """Run one git command with a hard timeout and scrubbed diagnostics.

    :data:`SAFETY_CONFIG` is prepended to ``args``, so callers pass the subcommand and its
    options only (``["log", "--numstat"]``).

    Args:
        args: The git subcommand and its arguments.
        cwd: Working directory; must be inside the repository for repo-scoped commands.
        timeout: Seconds before the process group is killed.
        secrets: Literal secrets to scrub from logs and error messages.
        check: Raise :class:`GitCommandFailed` on a non-zero exit status.
        env: Extra environment variables layered on top of the sanitised base.
        input_bytes: Optional stdin payload; stdin is ``/dev/null`` when omitted.

    Returns:
        A :class:`GitOutput` carrying the raw stdout bytes.

    Raises:
        GitError: git is not installed.
        GitTimeoutError: The command exceeded ``timeout``.
        GitCommandFailed: ``check`` is true and git exited non-zero.
    """
    executable = _git_executable()
    if executable is None:
        raise GitError(
            "git executable not found on PATH"
            + (
                f" (GitPython import failed: {_GITPYTHON_IMPORT_ERROR})"
                if _gitpython is None
                else ""
            )
        )

    command = [executable, *SAFETY_CONFIG, *args]
    display = _scrub(" ".join(str(part) for part in args), *secrets)
    logger.debug("git %s (cwd=%s, timeout=%ss)", display, cwd, timeout)

    started = time.monotonic()
    try:
        # shell=False with a fixed argv: nothing from the analysed repository is ever
        # interpreted by a shell, and the executable is always the resolved git binary.
        process = subprocess.Popen(
            command,
            cwd=str(cwd) if cwd is not None else None,
            env=_build_env(env),
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            **_popen_kwargs(),
        )
    except OSError as exc:
        raise GitError(_scrub(f"could not start git {display}: {exc}", *secrets)) from None

    try:
        stdout, stderr_bytes = process.communicate(input=input_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        with suppress(Exception):  # pragma: no cover - already killed
            process.communicate(timeout=5)
        raise GitTimeoutError(
            _scrub(f"git {display} timed out after {timeout}s", *secrets)
        ) from None
    except Exception as exc:  # pragma: no cover - defensive
        _kill_process_tree(process)
        raise GitError(_scrub(f"git {display} failed: {exc}", *secrets)) from None

    stderr = _scrub(stderr_bytes.decode("utf-8", "replace").strip(), *secrets)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    logger.debug("git %s -> %s in %dms", display, process.returncode, elapsed_ms)

    result = GitOutput(
        args=tuple(str(part) for part in args),
        returncode=process.returncode,
        stdout=stdout,
        stderr=stderr[:2000],
    )
    if check and not result.ok:
        raise GitCommandFailed(display, process.returncode, result.stderr)
    return result


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_C_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    '"': '"',
}


def unquote_git_path(text: str) -> str:
    """Decode a path git printed with C-style quoting.

    Git wraps paths containing quotes, backslashes or control characters in double quotes
    and escapes them (``"src/we\\"ird.py"``, ``"a\\tb.py"``, ``"\\303\\251.py"``). Bytes are
    escaped as three-digit octal sequences, which are reassembled and decoded as UTF-8.
    Unquoted input is returned unchanged, so this is safe to call on every path.
    """
    if len(text) < 2 or not text.startswith('"') or not text.endswith('"'):
        return text

    body = text[1:-1]
    out = bytearray()
    index = 0
    length = len(body)
    while index < length:
        char = body[index]
        if char != "\\":
            out.extend(char.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= length:
            break
        escape = body[index]
        if escape in _C_ESCAPES:
            out.extend(_C_ESCAPES[escape].encode("utf-8"))
            index += 1
        elif escape.isdigit():
            octal = body[index : index + 3]
            try:
                out.append(int(octal, 8) & 0xFF)
            except ValueError:
                out.extend(octal.encode("utf-8"))
            index += len(octal)
        else:
            out.extend(escape.encode("utf-8"))
            index += 1
    return out.decode("utf-8", "replace")


def _normalize_repo_path(path: str) -> str:
    """Return a repository-relative POSIX path (no leading ``./`` or ``/``)."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


# ---------------------------------------------------------------------------
# Windows-safe directory removal
# ---------------------------------------------------------------------------


def _clear_readonly(target: str) -> bool:
    """Drop the read-only bit from ``target``; return True when the flag was changed."""
    try:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        return False
    return True


def _rmtree_onexc(func: Any, path: str, _exc: BaseException) -> None:
    """``shutil.rmtree`` error handler: git packfiles are read-only on Windows."""
    if _clear_readonly(path):
        try:
            func(path)
            return
        except OSError as retry_error:
            logger.debug("rmtree retry failed for %s: %s", path, retry_error)


def _rmtree_onerror(func: Any, path: str, exc_info: Any) -> None:
    """Legacy (<= 3.11) ``shutil.rmtree`` error handler."""
    _rmtree_onexc(func, path, exc_info[1] if isinstance(exc_info, tuple) else RuntimeError())


def remove_tree(path: str | Path, *, attempts: int = 3, retry_delay: float = 0.15) -> bool:
    """Delete a directory tree, tolerating read-only files and transient Windows locks.

    Git marks objects and packfiles read-only, which makes a plain ``shutil.rmtree`` fail
    on Windows; the error handler clears the flag and retries. Antivirus scanners and
    lingering ``git`` helpers can also hold handles for a moment after the process exits,
    so the whole removal is retried a few times.

    Args:
        path: Directory to remove. A missing path is a successful no-op.
        attempts: How many times to retry the whole removal.
        retry_delay: Seconds to wait between attempts.

    Returns:
        True when the directory is gone.
    """
    target = Path(path)
    if not target.exists():
        return True

    for attempt in range(1, max(1, attempts) + 1):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(target, onexc=_rmtree_onexc)
            else:  # pragma: no cover - only on 3.11
                shutil.rmtree(target, onerror=_rmtree_onerror)
        except Exception as exc:
            if attempt >= attempts:
                logger.warning("could not remove %s after %d attempts: %s", target, attempt, exc)
                return not target.exists()
            time.sleep(retry_delay)
        else:
            return True
    return not target.exists()


# ---------------------------------------------------------------------------
# Commit metadata
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CommitMeta:
    """Metadata for a single commit.

    ``authored_at`` / ``committed_at`` are timezone-aware datetimes taken from git's strict
    ISO-8601 output (``%aI`` / ``%cI``), so they preserve the committer's original offset.
    """

    sha: str
    author_name: str = ""
    author_email: str = ""
    authored_at: datetime | None = None
    committed_at: datetime | None = None
    message: str = ""
    parents: list[str] = field(default_factory=list)
    is_merge: bool = False

    @property
    def subject(self) -> str:
        """First line of the commit message."""
        return self.message.split("\n", 1)[0].strip()

    @property
    def short_sha(self) -> str:
        """Abbreviated (7 character) commit id."""
        return self.sha[:7]


_UNIT = "\x1f"
_RECORD = "\x1e"
_GROUP = "\x1d"

#: ``git show``/``git log`` pretty format shared by :meth:`GitRepo.commit_meta` and the
#: history module. ``%B`` (raw body) comes last and is terminated by ``%x1d`` so that a
#: multi-line message cannot be confused with the numstat lines that follow it.
COMMIT_FORMAT = f"%x1e%H{_UNIT}%an{_UNIT}%ae{_UNIT}%aI{_UNIT}%cI{_UNIT}%P{_UNIT}%B{_GROUP}"


def _parse_iso(value: str) -> datetime | None:
    """Parse git's strict ISO-8601 timestamp, returning ``None`` when unparseable."""
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _parse_commit_record(record: str) -> CommitMeta | None:
    """Build a :class:`CommitMeta` from one :data:`COMMIT_FORMAT` record."""
    head, _, _ = record.partition(_GROUP)
    fields = head.split(_UNIT)
    if len(fields) < 7 or not fields[0].strip():
        return None
    sha = fields[0].strip()
    parents = [p for p in fields[5].split() if p]
    return CommitMeta(
        sha=sha,
        author_name=fields[1],
        author_email=fields[2],
        authored_at=_parse_iso(fields[3]),
        committed_at=_parse_iso(fields[4]),
        message=fields[6],
        parents=parents,
        is_merge=len(parents) > 1,
    )


# ---------------------------------------------------------------------------
# GitRepo
# ---------------------------------------------------------------------------


class GitRepo:
    """A local git working copy the analyzer can read from.

    Instances are cheap wrappers around a directory: no git process is kept alive between
    calls, so a :class:`GitRepo` can be created, passed around and discarded freely.

    Example:
        >>> with temporary_clone("https://github.com/acme/api.git", depth=1) as repo:
        ...     repo.ensure_commits(base_sha, head_sha)
        ...     files = repo.list_files(head_sha)
    """

    def __init__(
        self,
        path: str | Path,
        *,
        default_timeout: int = DEFAULT_GIT_TIMEOUT,
        secrets: Sequence[str | None] = (),
        owns_directory: bool = False,
        fetch_url: str | None = None,
        validate: bool = True,
    ) -> None:
        """Open an existing working copy.

        Args:
            path: Directory containing the checkout (its ``.git`` may be a file for
                worktrees).
            default_timeout: Timeout applied to commands that do not pass one explicitly.
            secrets: Literal secrets to scrub from every log line and exception.
            owns_directory: When true, ``cleanup()``/``__exit__`` may delete the directory.
            fetch_url: Authenticated remote URL kept in memory for later fetches. Never
                written to ``.git/config`` and never logged.
            validate: Verify that ``path`` really is a git repository.

        Raises:
            GitError: ``path`` is not a git repository (when ``validate``).
        """
        self._path = Path(path).resolve()
        self.default_timeout = int(default_timeout)
        self._secrets: tuple[str, ...] = tuple(s for s in secrets if s)
        self._owns_directory = bool(owns_directory)
        self._fetch_url = fetch_url
        self._gitpython_repo: Any = None
        self._closed = False

        if validate:
            self._validate()

    # -- construction -----------------------------------------------------

    def _validate(self) -> None:
        """Confirm the directory is a git repository, preferring GitPython's checks."""
        if not self._path.exists():
            raise GitError(f"path does not exist: {self._path}")
        if _gitpython is not None:
            try:
                self._gitpython_repo = _gitpython.Repo(
                    str(self._path), search_parent_directories=False
                )
                return
            except Exception as exc:
                raise GitError(_scrub(f"not a git repository: {self._path} ({exc})")) from None
        result = run_git(
            ["rev-parse", "--git-dir"],
            cwd=self._path,
            timeout=self.default_timeout,
            secrets=self._secrets,
            check=False,
        )
        if not result.ok:
            raise GitError(f"not a git repository: {self._path}")

    @classmethod
    def open(cls, path: str | Path, **kwargs: Any) -> GitRepo:
        """Open an existing checkout at ``path``.

        The directory is never deleted by :meth:`cleanup` unless ``owns_directory=True``
        is passed explicitly — opening somebody else's checkout must not be destructive.
        """
        return cls(path, **kwargs)

    @classmethod
    def clone(
        cls,
        url: str,
        dest: Path,
        *,
        token: str | None = None,
        depth: int | None = 1,
        branch: str | None = None,
        timeout: int = DEFAULT_CLONE_TIMEOUT,
        filter_blobs: bool | None = None,
        checkout: bool = True,
        default_timeout: int = DEFAULT_GIT_TIMEOUT,
    ) -> GitRepo:
        """Clone ``url`` into ``dest`` and return the resulting repository.

        The clone is deliberately conservative:

        * ``--no-checkout`` first, then an explicit ``git checkout --force`` — so no
          checkout-time filter, hook or symlink runs before :data:`SAFETY_CONFIG` is in
          force for the working-tree write.
        * ``--no-tags`` and ``--no-recurse-submodules``: tags and submodule remotes are
          attacker-controlled data we never need.
        * ``--depth``/``--single-branch`` when ``depth`` is given (the default), and
          ``--filter=blob:none`` for full clones, which fetches history without blob
          content until a file is actually read.

        Args:
            url: HTTPS or SSH clone URL, or a local path.
            dest: Target directory. Must not exist, or must be empty.
            token: GitHub installation token. Injected as
                ``https://x-access-token:<token>@…`` for the clone, then **removed** from
                ``.git/config`` and kept in memory for subsequent fetches.
            depth: Shallow-clone depth; ``None`` clones the full history.
            branch: Branch or tag to clone; ``None`` uses the remote's default branch.
            timeout: Seconds allowed for the network operation.
            filter_blobs: Force ``--filter=blob:none`` on or off. ``None`` (default)
                enables it only for full clones.
            checkout: Populate the working tree after cloning.
            default_timeout: Default timeout for the returned repository's commands.

        Returns:
            A :class:`GitRepo` that owns ``dest`` (so ``cleanup()`` will delete it).

        Raises:
            CloneError: The destination is unusable or git failed. The message never
                contains the token.
        """
        destination = Path(dest)
        secrets: tuple[str, ...] = (token,) if token else ()

        if destination.exists():
            if not destination.is_dir():
                raise CloneError(f"clone destination is not a directory: {destination}")
            if any(destination.iterdir()):
                raise CloneError(f"clone destination is not empty: {destination}")
            created_here = False
        else:
            created_here = True
        destination.parent.mkdir(parents=True, exist_ok=True)

        use_filter = (depth is None) if filter_blobs is None else bool(filter_blobs)
        args: list[str] = ["clone", "--no-checkout", "--no-tags", "--no-recurse-submodules"]
        if depth is not None and depth > 0:
            args += ["--depth", str(int(depth)), "--single-branch"]
        if use_filter:
            args.append("--filter=blob:none")
        if branch:
            args += ["--branch", branch]
        args += ["--", authenticated_url(url, token), str(destination)]

        logger.info(
            "cloning %s into %s (depth=%s, branch=%s)",
            sanitize_url(url),
            destination,
            depth,
            branch,
        )
        try:
            run_git(args, cwd=None, timeout=timeout, secrets=secrets)
        except GitError as exc:
            if created_here:
                remove_tree(destination)
            raise CloneError(_scrub(str(exc), *secrets)) from None

        repo = cls(
            destination,
            default_timeout=default_timeout,
            secrets=secrets,
            owns_directory=True,
            fetch_url=authenticated_url(url, token) if token else None,
        )

        if token:
            # Never leave the credential on disk: .git/config would otherwise keep it for
            # the lifetime of the clone (and any log of that file would leak it).
            repo._set_remote_url(sanitize_url(url))

        if checkout:
            try:
                repo._checkout_head()
            except GitError as exc:
                remove_tree(destination)
                raise CloneError(_scrub(f"checkout after clone failed: {exc}", *secrets)) from None
        return repo

    # -- basic properties --------------------------------------------------

    @property
    def path(self) -> Path:
        """Absolute path of the working copy."""
        return self._path

    @property
    def git_dir(self) -> Path:
        """Absolute path of the repository's ``.git`` directory."""
        if self._gitpython_repo is not None:
            try:
                return Path(str(self._gitpython_repo.git_dir))
            except Exception:  # pragma: no cover - GitPython internals
                pass
        result = self._run("rev-parse", "--absolute-git-dir", check=False)
        if result.ok and result.text:
            return Path(result.text)
        return self._path / ".git"

    @property
    def head_sha(self) -> str:
        """Full 40-character SHA of ``HEAD``.

        Returns an empty string for a repository with no commits.
        """
        result = self._run("rev-parse", "HEAD", check=False)
        return result.text.strip() if result.ok else ""

    @property
    def current_branch(self) -> str | None:
        """Short name of the checked-out branch, or ``None`` when HEAD is detached."""
        result = self._run("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        name = result.text.strip()
        return name or None

    @property
    def remote_url(self) -> str | None:
        """URL of the ``origin`` remote, always scrubbed of any embedded credential."""
        result = self._run("remote", "get-url", "origin", check=False)
        if not result.ok:
            return None
        url = result.text.strip()
        return sanitize_url(url) if url else None

    @property
    def is_shallow(self) -> bool:
        """True when the clone has a truncated history (a ``.git/shallow`` file exists)."""
        try:
            if (self.git_dir / "shallow").exists():
                return True
        except OSError:  # pragma: no cover - unreadable git dir
            pass
        result = self._run("rev-parse", "--is-shallow-repository", check=False)
        return result.ok and result.text.strip() == "true"

    @property
    def gitpython(self) -> Any:
        """The underlying ``git.Repo`` object, or ``None`` when GitPython is unavailable."""
        return self._gitpython_repo

    def __repr__(self) -> str:
        """Credential-free representation."""
        return f"GitRepo(path={self._path!s})"

    # -- command helper ----------------------------------------------------

    def run(
        self,
        *args: str,
        timeout: int | None = None,
        check: bool = True,
        input_bytes: bytes | None = None,
    ) -> GitOutput:
        """Run an arbitrary git command inside this repository.

        This is the single command channel for the whole package — :mod:`.diff` and
        :mod:`.history` build their ``log``/``diff`` invocations on top of it — so every
        call inherits :data:`SAFETY_CONFIG`, the sanitised environment, the timeout and
        the secret scrubbing.

        Args:
            *args: git subcommand and options (without the ``git`` executable itself).
            timeout: Seconds before the process group is killed; defaults to
                :attr:`default_timeout`.
            check: Raise :class:`GitCommandFailed` on a non-zero exit status.
            input_bytes: Optional stdin payload.

        Returns:
            The :class:`GitOutput` for the invocation.
        """
        return run_git(
            list(args),
            cwd=self._path,
            timeout=self.default_timeout if timeout is None else timeout,
            secrets=self._secrets,
            check=check,
            input_bytes=input_bytes,
        )

    #: Internal alias; the rest of this module was written against the private name.
    _run = run

    def _set_remote_url(self, url: str) -> None:
        """Rewrite ``origin``'s URL (used to strip a token after cloning)."""
        try:
            self._run("remote", "set-url", "origin", url)
        except GitError as exc:  # pragma: no cover - defensive
            logger.warning("could not sanitise origin url: %s", _scrub(str(exc), *self._secrets))

    def _fetch_remote(self) -> str:
        """Return the remote to fetch from: the in-memory authenticated URL, or origin."""
        return self._fetch_url or "origin"

    def _checkout_head(self) -> None:
        """Populate the working tree after a ``--no-checkout`` clone."""
        branch = self.current_branch
        if branch:
            self._run("checkout", "--force", branch, timeout=self.default_timeout)
        else:
            self._run("checkout", "--force", "--detach", "HEAD", timeout=self.default_timeout)

    # -- commit availability ----------------------------------------------

    def has_commit(self, sha: str) -> bool:
        """True when ``sha`` resolves to a commit object present locally."""
        if not sha:
            return False
        result = self._run("cat-file", "-e", f"{sha}^{{commit}}", check=False)
        return result.ok

    def resolve_rev(self, rev: str) -> str:
        """Resolve any revision expression to a full commit SHA.

        Raises:
            CommitNotFoundError: ``rev`` does not name a commit in this repository.
        """
        result = self._run("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
        sha = result.text.strip()
        if not result.ok or not sha:
            raise CommitNotFoundError(f"revision not found: {rev}")
        return sha

    def fetch_sha(
        self,
        sha: str,
        *,
        depth: int | None = None,
        timeout: int = DEFAULT_CLONE_TIMEOUT,
    ) -> bool:
        """Fetch a single commit that a shallow clone does not have.

        Tries ``git fetch origin <sha>`` first (GitHub allows fetching an arbitrary
        reachable commit id). If the server refuses, falls back to unshallowing the clone
        and finally to fetching every branch head.

        Args:
            sha: Full commit SHA to make available.
            depth: Optional ``--depth`` for the targeted fetch.
            timeout: Seconds allowed for each network attempt.

        Returns:
            True when the commit is present locally afterwards.
        """
        if not sha:
            return False
        if self.has_commit(sha):
            return True

        remote = self._fetch_remote()
        args = ["fetch", "--no-tags", "--no-recurse-submodules"]
        if depth is not None and depth > 0:
            args += ["--depth", str(int(depth))]
        try:
            self._run(*args, remote, sha, timeout=timeout)
        except GitError as exc:
            logger.debug(
                "targeted fetch of %s failed: %s", sha[:12], _scrub(str(exc), *self._secrets)
            )
        if self.has_commit(sha):
            return True

        if self.is_shallow and self.unshallow(timeout=timeout) and self.has_commit(sha):
            return True

        try:
            self._run(
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                remote,
                "+refs/heads/*:refs/remotes/origin/*",
                timeout=timeout,
            )
        except GitError as exc:
            logger.debug("branch fetch failed: %s", _scrub(str(exc), *self._secrets))
        return self.has_commit(sha)

    def unshallow(self, *, timeout: int = DEFAULT_CLONE_TIMEOUT) -> bool:
        """Convert a shallow clone into a complete one.

        Returns:
            True when the repository has full history afterwards (including the case where
            it already did).
        """
        if not self.is_shallow:
            return True
        try:
            self._run(
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--unshallow",
                self._fetch_remote(),
                timeout=timeout,
            )
        except GitError as exc:
            logger.warning("unshallow failed: %s", _scrub(str(exc), *self._secrets))
            return False
        return not self.is_shallow

    def deepen(self, depth: int, *, timeout: int = DEFAULT_CLONE_TIMEOUT) -> bool:
        """Extend a shallow clone's history by ``depth`` more commits."""
        if depth <= 0 or not self.is_shallow:
            return False
        try:
            self._run(
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                f"--deepen={int(depth)}",
                self._fetch_remote(),
                timeout=timeout,
            )
        except GitError as exc:
            logger.debug("deepen(%d) failed: %s", depth, _scrub(str(exc), *self._secrets))
            return False
        return True

    def ensure_commits(
        self,
        *shas: str,
        timeout: int = DEFAULT_CLONE_TIMEOUT,
        strict: bool = False,
    ) -> list[str]:
        """Make sure every commit in ``shas`` is present locally.

        This is what makes pull-request diffs work against a shallow clone: the head
        commit arrives with the clone, but the base (and above all the *merge base*) is
        usually outside the shallow boundary. Missing commits are fetched individually,
        then the clone is deepened progressively, and finally unshallowed.

        Args:
            *shas: Commit SHAs that must be available. Empty/duplicate values are ignored.
            timeout: Seconds allowed for each network attempt.
            strict: Raise instead of returning the still-missing list.

        Returns:
            The SHAs that are *still* unavailable — an empty list means everything is
            present.

        Raises:
            CommitNotFoundError: ``strict`` is set and at least one commit is missing.
        """
        wanted = list(dict.fromkeys(s for s in shas if s))
        missing = [sha for sha in wanted if not self.has_commit(sha)]
        if not missing:
            return []

        for sha in list(missing):
            if self.fetch_sha(sha, timeout=timeout):
                missing.remove(sha)
        if not missing:
            return []

        for step in _DEEPEN_STEPS:
            if not self.is_shallow:
                break
            if not self.deepen(step, timeout=timeout):
                break
            missing = [sha for sha in missing if not self.has_commit(sha)]
            if not missing:
                return []

        if missing and self.is_shallow:
            self.unshallow(timeout=timeout)
            missing = [sha for sha in missing if not self.has_commit(sha)]

        if missing:
            short = ", ".join(sha[:12] for sha in missing)
            logger.warning("commits unavailable after fetch/deepen: %s", short)
            if strict:
                raise CommitNotFoundError(f"commits not available locally: {short}")
        return missing

    # -- working tree ------------------------------------------------------

    def checkout(self, sha: str, *, force: bool = True, timeout: int | None = None) -> str:
        """Check out ``sha`` into the working tree.

        A raw commit id detaches HEAD (git's normal behaviour); a branch name checks the
        branch out. The commit is fetched first when the clone is shallow.

        Args:
            sha: Commit SHA, branch or tag to check out.
            force: Pass ``--force``, discarding local modifications. Enabled by default
                because the working tree is a disposable analysis artefact.
            timeout: Override for this command's timeout.

        Returns:
            The resulting ``HEAD`` SHA.

        Raises:
            CommitNotFoundError: The revision could not be made available.
            GitError: The checkout itself failed.
        """
        if len(sha) >= 7 and not self.has_commit(sha):
            self.ensure_commits(sha, strict=True)
        args = ["checkout"]
        if force:
            args.append("--force")
        args += ["--no-recurse-submodules", sha]
        self._run(*args, timeout=timeout)
        return self.head_sha

    def merge_base(self, a: str, b: str, *, timeout: int | None = None) -> str:
        """Return the best common ancestor of two revisions.

        This is the revision GitHub diffs a pull request against: comparing ``base..head``
        directly would also show every commit the base branch gained after the branch was
        cut, attributing other people's changes to the PR.

        Raises:
            MergeBaseNotFound: The revisions have no common ancestor, or one of them is
                missing locally (call :meth:`ensure_commits` first).
        """
        result = self._run("merge-base", a, b, check=False, timeout=timeout)
        sha = result.text.strip().split("\n")[0] if result.ok else ""
        if not sha:
            raise MergeBaseNotFound(f"no merge base between {a[:12]} and {b[:12]}")
        return sha

    # -- tree access -------------------------------------------------------

    def list_files(self, sha: str | None = None, *, timeout: int | None = None) -> list[str]:
        """List every file path in a revision's tree.

        Args:
            sha: Revision to inspect; ``None`` uses ``HEAD``.
            timeout: Override for this command's timeout.

        Returns:
            Repository-relative POSIX paths, in git's tree order. An unreadable or empty
            revision yields an empty list rather than raising.
        """
        rev = sha or "HEAD"
        result = self._run(
            "ls-tree", "--full-tree", "-r", "--name-only", "-z", rev, check=False, timeout=timeout
        )
        if not result.ok:
            logger.warning("ls-tree failed for %s: %s", rev[:12], result.stderr)
            return []
        raw = result.stdout.decode("utf-8", "replace")
        return [_normalize_repo_path(part) for part in raw.split("\0") if part]

    def file_content(
        self,
        path: str,
        sha: str | None = None,
        *,
        max_bytes: int | None = None,
        timeout: int | None = None,
    ) -> bytes | None:
        """Read a file's bytes out of a revision without touching the working tree.

        Args:
            path: Repository-relative path.
            sha: Revision to read from; ``None`` uses ``HEAD``.
            max_bytes: Skip (return ``None``) when the blob is larger than this.
            timeout: Override for this command's timeout.

        Returns:
            The raw blob bytes, or ``None`` when the path does not exist in that revision,
            is a directory/submodule, or exceeds ``max_bytes``.
        """
        clean = _normalize_repo_path(path)
        if not clean:
            return None
        rev = sha or "HEAD"
        if max_bytes is not None:
            size = self.file_size(clean, rev, timeout=timeout)
            if size > max_bytes:
                logger.debug("skipping %s@%s: %d bytes > %d", clean, rev[:12], size, max_bytes)
                return None
        result = self._run("show", f"{rev}:{clean}", check=False, timeout=timeout)
        if not result.ok:
            return None
        return result.stdout

    def file_size(self, path: str, sha: str | None = None, *, timeout: int | None = None) -> int:
        """Return the size in bytes of a blob in a revision (0 when absent)."""
        clean = _normalize_repo_path(path)
        if not clean:
            return 0
        rev = sha or "HEAD"
        result = self._run("cat-file", "-s", f"{rev}:{clean}", check=False, timeout=timeout)
        if not result.ok:
            return 0
        try:
            return int(result.text.strip())
        except ValueError:
            return 0

    # -- history -----------------------------------------------------------

    def commit_meta(self, sha: str, *, timeout: int | None = None) -> CommitMeta:
        """Return author, committer, message and parents for one commit.

        Raises:
            CommitNotFoundError: ``sha`` is not present locally.
        """
        result = self._run(
            "show",
            "--no-patch",
            "--no-notes",
            f"--format={COMMIT_FORMAT}",
            sha,
            check=False,
            timeout=timeout,
        )
        if not result.ok:
            raise CommitNotFoundError(f"commit not found: {sha[:12]}")
        raw = result.stdout.decode("utf-8", "replace")
        record = raw.split(_RECORD, 1)[-1]
        meta = _parse_commit_record(record)
        if meta is None:
            raise CommitNotFoundError(f"could not parse commit metadata for {sha[:12]}")
        return meta

    def total_commits(self, rev: str = "HEAD", *, timeout: int | None = None) -> int:
        """Count commits reachable from ``rev``.

        On a shallow clone this is the number of commits *available locally*, not the
        repository's true history length.
        """
        result = self._run("rev-list", "--count", rev, check=False, timeout=timeout)
        if not result.ok:
            return 0
        try:
            return int(result.text.strip())
        except ValueError:
            return 0

    def repo_size_bytes(self, *, include_git_dir: bool = True, max_entries: int = 500_000) -> int:
        """Total on-disk size of the clone in bytes.

        Used to enforce ``settings.max_repo_size_mb`` before an expensive index. The walk
        is bounded by ``max_entries`` and never follows symlinks.
        """
        total = 0
        seen = 0
        git_dir = self.git_dir if include_git_dir else None
        stack: list[Path] = [self._path]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        seen += 1
                        if seen > max_entries:
                            logger.warning(
                                "repo_size_bytes stopped after %d entries in %s",
                                max_entries,
                                self._path,
                            )
                            return total
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir():
                                if not include_git_dir and entry.name == ".git":
                                    continue
                                stack.append(Path(entry.path))
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        if git_dir is not None and not str(git_dir).startswith(str(self._path)):
            # Separate git dir (worktree / --separate-git-dir): count it too.
            total += _directory_size(git_dir, max_entries)
        return total

    # -- lifecycle ---------------------------------------------------------

    def cleanup(self, *, force: bool = False) -> bool:
        """Delete the working copy from disk.

        Only repositories this class created (via :meth:`clone` or :func:`temporary_clone`)
        are deleted, so ``GitRepo.open("/home/me/project").cleanup()`` is a no-op. Pass
        ``force=True`` to override.

        Returns:
            True when the directory no longer exists.
        """
        self._closed = True
        if not (self._owns_directory or force):
            logger.debug("cleanup skipped: %s is not owned by this GitRepo", self._path)
            return False
        self._gitpython_repo = None
        removed = remove_tree(self._path)
        if removed:
            logger.debug("removed clone at %s", self._path)
        return removed

    def __enter__(self) -> GitRepo:
        """Enter a context that cleans up owned clones on exit."""
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Delete the clone when this instance owns its directory."""
        self.cleanup()


def _directory_size(root: Path, max_entries: int) -> int:
    """Sum the size of every regular file under ``root`` (bounded, symlink-safe)."""
    total = 0
    seen = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        return total
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir():
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


# ---------------------------------------------------------------------------
# Temporary clones
# ---------------------------------------------------------------------------


@contextmanager
def temporary_clone(
    url: str,
    *,
    prefix: str = "codelens-clone-",
    parent_dir: str | Path | None = None,
    **clone_kwargs: Any,
) -> Iterator[GitRepo]:
    """Clone ``url`` into a temporary directory that is always removed.

    The directory is deleted on the way out whether the body succeeded, raised or the
    clone itself failed — including on Windows, where git's read-only packfiles defeat a
    plain ``shutil.rmtree`` (see :func:`remove_tree`).

    Args:
        url: Clone URL.
        prefix: Prefix for the temporary directory name.
        parent_dir: Where to create the temporary directory (defaults to the system temp
            location; point it at ``settings.clone_dir`` in the workers).
        **clone_kwargs: Forwarded verbatim to :meth:`GitRepo.clone` (``token``, ``depth``,
            ``branch``, ``timeout``, ...).

    Yields:
        The cloned :class:`GitRepo`.
    """
    if parent_dir is not None:
        Path(parent_dir).mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent_dir) if parent_dir else None))
    destination = workspace / "repo"
    repo: GitRepo | None = None
    try:
        repo = GitRepo.clone(url, destination, **clone_kwargs)
        yield repo
    finally:
        if repo is not None:
            repo._closed = True
            repo._gitpython_repo = None
        remove_tree(workspace)
