"""Getting an analysable working tree onto disk -- safely, cheaply, and without leaking.

Every analysis starts here, and everything this module does exists to protect one of three
things:

**The token.** A GitHub App installation token is a live credential with write access to
somebody's repository. It reaches ``git`` inside the clone URL and *nowhere else*: it is
never written to ``.git/config`` (:meth:`GitRepo.clone` strips it immediately), never
logged, and every error path this module raises is passed through
:func:`codelens_analyzer.security.redaction.redact_secrets` **and** the literal-secret
scrubber, so a token cannot survive into ``analysis_jobs.error`` or a structlog line.

**The disk.** A clone is reused across analyses of the same repository -- fetching a few
new objects instead of re-downloading a 400 MB history on every ``synchronize`` webhook --
and its size is checked against ``settings.max_repo_size_mb`` *before* anything is parsed.
An oversized repository is a :class:`~app.core.errors.PermanentError`: retrying will not
make it smaller.

**The process.** Nothing here executes repository code (ADR-0013). ``git clone`` runs with
``--no-checkout`` first so no checkout filter or hook fires before the safety config is in
place, and file discovery goes through :class:`~codelens_analyzer.security.limits.SafeWalk`,
which never follows a symlink out of the tree.

Concurrency note: the persistent clone directory is keyed by repository id, so two workers
analysing two commits of the *same* repository would fight over one working tree. The
Celery layer prevents that with ``JobLock`` on ``repository_id + head_sha``; callers that
cannot take that lock should pass ``ephemeral=True`` and pay for a fresh shallow clone.
"""

from __future__ import annotations

import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING

from app.core.config import settings
from app.core.errors import PermanentError, TransientError
from app.core.logging import get_logger
from codelens_analyzer.git.repo import (
    CloneError,
    GitError,
    GitRepo,
    authenticated_url,
    remove_tree,
    sanitize_url,
    scrub_secrets,
)
from codelens_analyzer.security.limits import (
    RepoLimits,
    RepoTooLargeError,
    SafeWalk,
    SecurityLimitError,
    TooManyFilesError,
)
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from app.models.repository import Repository
    from codelens_analyzer.models import DiscoveredFile

__all__ = [
    "DEFAULT_CLONE_DEPTH",
    "PR_CLONE_DEPTH",
    "CloneHandle",
    "cleanup_stale_clones",
    "clone_or_fetch",
    "discover_files",
    "disk_free_bytes",
    "repo_limits",
]

logger = get_logger(__name__)

#: Depth used for the first clone of a repository. One commit is enough to parse the head
#: tree; :meth:`GitRepo.ensure_commits` deepens on demand when a pull request needs the
#: merge base, which is far cheaper than unshallowing every repository up front.
DEFAULT_CLONE_DEPTH = 1

#: Depth used when the caller already knows it needs history (a pull-request analysis has
#: a base sha). Still bounded -- ``ensure_commits`` deepens further if the base is older.
PR_CLONE_DEPTH = 50

#: Name of the working tree inside a repository's clone directory. Keeping the checkout one
#: level down leaves room for sibling scratch state without polluting the git worktree.
_WORKTREE_DIRNAME = "repo"


# ======================================================================================
# Limits
# ======================================================================================


def repo_limits(
    *,
    max_repo_size_mb: int | None = None,
    max_file_size_kb: int | None = None,
    max_files: int | None = None,
    allowed_languages: frozenset[str] | None = None,
) -> RepoLimits:
    """Build the analyzer's :class:`RepoLimits` from application settings.

    The analyzer deliberately knows nothing about ``app.core.config``; this is the one
    place the two are joined, so a deployment can retune ingestion entirely through
    environment variables (build-contract section 13.1).

    Args:
        max_repo_size_mb: Override for ``settings.max_repo_size_mb``.
        max_file_size_kb: Override for ``settings.max_file_size_kb``.
        max_files: Override for ``settings.max_files_per_repo``.
        allowed_languages: Restrict discovery to these analyzer language values.

    Returns:
        The limits to apply to walks and per-file checks.
    """
    return RepoLimits(
        max_repo_size_mb=(
            settings.max_repo_size_mb if max_repo_size_mb is None else int(max_repo_size_mb)
        ),
        max_file_size_kb=(
            settings.max_file_size_kb if max_file_size_kb is None else int(max_file_size_kb)
        ),
        max_files=settings.max_files_per_repo if max_files is None else int(max_files),
        allowed_languages=allowed_languages,
    )


# ======================================================================================
# Clone handle
# ======================================================================================


@dataclass(slots=True)
class CloneHandle:
    """A checked-out working tree, plus the knowledge of whether to delete it.

    Use it as a context manager::

        with clone_or_fetch(repository, head_sha, token, base_sha=base) as clone:
            analysis = analyze_repository(clone.root)

    On exit an *ephemeral* clone is removed and a *persistent* one is left in place for the
    next analysis of the same repository. Nothing here holds a git process open, so the
    handle is cheap to pass around.

    Attributes:
        repo: The open :class:`~codelens_analyzer.git.repo.GitRepo`.
        root: Absolute path of the working tree -- the ``root`` every other module in this
            package takes.
        head_sha: The commit actually checked out.
        ephemeral: Whether :meth:`cleanup` should delete the tree.
        reused: True when an existing clone was fetched into rather than re-cloned.
        size_bytes: On-disk size measured after the fetch/clone.
        workspace: Directory to delete for an ephemeral clone (the parent of ``root``).
        missing_commits: Shas that could not be made available locally. Non-empty means the
            diff will fall back to a two-dot comparison or fail loudly, never silently.
    """

    repo: GitRepo
    root: Path
    head_sha: str
    ephemeral: bool = False
    reused: bool = False
    size_bytes: int = 0
    workspace: Path | None = None
    missing_commits: list[str] = field(default_factory=list)

    def source(self, path: str, *, sha: str | None = None) -> str | None:
        """Read one repository file as text, or ``None`` when it cannot be read.

        Reads out of git rather than off the working tree, so the content is exactly the
        revision being analysed even if something else moved ``HEAD``. Shaped to be passed
        straight to :func:`codelens_analyzer.api.chunk_repository` as its ``source_lookup``.

        Args:
            path: Repository-relative POSIX path.
            sha: Revision to read from; defaults to the checked-out head.

        Returns:
            The decoded file text, or ``None``.
        """
        try:
            raw = self.repo.file_content(
                path, sha or self.head_sha, max_bytes=settings.max_file_size_bytes
            )
        except GitError as exc:
            logger.debug("clone.source_read_failed", path=path, error=_safe(exc))
            return None
        if raw is None:
            return None
        return raw.decode("utf-8", "replace")

    def cleanup(self) -> None:
        """Delete the working tree when this handle owns it.

        Two things decide this. ``ephemeral`` says whether this handle owns a temporary
        workspace; ``settings.retain_clones`` says whether a PERSISTENT clone is allowed
        to outlive the analysis at all.

        Retention is off by default. Keeping the tree makes the next webhook far cheaper
        -- a fetch of a few objects instead of a full clone -- but it also means a copy
        of the customer's source sits on the analysis host indefinitely, which is the
        one thing this product promises not to do. The hourly sweep was never a good
        enough answer: it leaves an hour-wide window and says nothing about a host that
        is imaged or snapshotted in between.
        """
        if not self.ephemeral and settings.retain_clones:
            logger.debug("clone.retained", root=str(self.root))
            return
        target = self.workspace if self.ephemeral else self.root
        removed = remove_tree(target)
        if removed and not self.ephemeral:
            # The persistent layout is ``clone_path/<repository id>/repo``, so removing
            # the worktree leaves its parent standing -- one empty directory per
            # repository that nothing ever reclaims. No bytes, but the count only grows.
            # ``rmdir`` succeeds only while the directory is empty, which keeps this
            # honest if anything is ever stored beside the worktree.
            with suppress(OSError):
                target.parent.rmdir()
        logger.info("clone.removed", root=str(target), removed=removed)

    def __enter__(self) -> CloneHandle:
        """Enter a context that cleans up an ephemeral clone on exit."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Delete the working tree when this handle owns it."""
        self.cleanup()


# ======================================================================================
# Clone / fetch
# ======================================================================================


def _safe(value: object, *secrets: str | None) -> str:
    """Render ``value`` as a message that can never carry a credential.

    Two passes on purpose: :func:`scrub_secrets` removes the literal token we know about
    (including inside a URL), and :func:`redact_secrets` removes anything else that *looks*
    like a credential -- a PEM block, an ``Authorization`` header, another service's key
    echoed back by git.
    """
    return redact_secrets(scrub_secrets(value, *secrets))


def _clone_root(repository: Repository) -> Path:
    """Return the persistent clone directory for one repository.

    Keyed by the repository's UUID rather than its ``full_name``: a rename must not orphan
    the clone, and a hostile ``owner/name`` must not be able to escape ``clone_dir``.
    """
    return settings.clone_path / str(repository.id) / _WORKTREE_DIRNAME


def _open_existing(
    root: Path,
    *,
    secrets: tuple[str, ...],
    fetch_url: str | None,
) -> GitRepo | None:
    """Open an existing clone, or return ``None`` when there is nothing usable there.

    A directory that is not a healthy git repository is *deleted*, not nursed: a torn
    working tree is not worth debugging inside a worker, and re-cloning is a bounded,
    well-understood cost.
    """
    if not (root / ".git").exists():
        return None
    try:
        repo = GitRepo(
            root,
            default_timeout=settings.clone_timeout_seconds,
            secrets=secrets,
            owns_directory=True,
            fetch_url=fetch_url,
        )
        repo.head_sha  # noqa: B018 - a cheap liveness probe on the object database
    except (GitError, OSError) as exc:
        logger.warning("clone.reopen_failed", root=str(root), error=_safe(exc, *secrets))
        remove_tree(root)
        return None
    return repo


def _enforce_size(repo: GitRepo, limits: RepoLimits, *, secrets: tuple[str, ...]) -> int:
    """Measure the clone and refuse to analyse it when it exceeds the configured ceiling.

    Raises:
        PermanentError: The checkout is larger than ``settings.max_repo_size_mb``. Retrying
            cannot help, so this must not be classified as transient.
    """
    size = repo.repo_size_bytes()
    if limits.max_repo_size_bytes and size > limits.max_repo_size_bytes:
        remove_tree(repo.path)
        raise PermanentError(
            f"repository checkout is {size // (1024 * 1024)} MB, above the "
            f"{limits.max_repo_size_mb} MB limit",
            code="repository_too_large",
            details={"size_bytes": size, "limit_bytes": limits.max_repo_size_bytes},
        )
    logger.debug("clone.size_ok", path=_safe(str(repo.path), *secrets), size_bytes=size)
    return size


def clone_or_fetch(
    repository: Repository,
    sha: str,
    token: str | None = None,
    *,
    base_sha: str | None = None,
    ephemeral: bool = False,
    depth: int | None = None,
    limits: RepoLimits | None = None,
) -> CloneHandle:
    """Produce a working tree of ``repository`` checked out at ``sha``.

    Reuses the repository's persistent clone when there is one -- a ``git fetch`` of the new
    objects instead of a fresh clone -- and guarantees that both ``sha`` and ``base_sha``
    are present locally, deepening or unshallowing as required. That last part is what makes
    pull-request diffs work at all: a ``--depth 1`` clone has the head commit but almost
    never the merge base.

    Args:
        repository: The repository to check out. Supplies ``clone_url`` and the clone
            directory key.
        sha: The commit to check out (the head of the analysis).
        token: A GitHub App installation token, or ``None`` for a public repository. It is
            injected into the clone URL, stripped from ``.git/config`` immediately after the
            clone, and scrubbed from every message this function can emit.
        base_sha: A second commit that must also be available locally.
        ephemeral: Clone into a temporary directory that :meth:`CloneHandle.cleanup` deletes.
            Use this when the caller cannot hold the per-repository job lock.
        depth: Shallow-clone depth for a first clone. Defaults to
            :data:`DEFAULT_CLONE_DEPTH`, or :data:`PR_CLONE_DEPTH` when ``base_sha`` is set.
        limits: Size ceilings; :func:`repo_limits` when omitted.

    Returns:
        An open :class:`CloneHandle`.

    Raises:
        PermanentError: The repository has no clone URL, or the checkout exceeds
            ``settings.max_repo_size_mb`` -- neither improves on retry.
        TransientError: The clone, fetch or checkout failed for a reason that may not
            recur (network, rate limit, a torn working tree that was removed here).
    """
    clone_url = str(getattr(repository, "clone_url", "") or "").strip()
    if not clone_url:
        raise PermanentError(
            "repository has no clone URL",
            code="repository_not_clonable",
            details={"repository_id": str(repository.id)},
        )

    head = str(sha or "").strip()
    if not head:
        raise PermanentError("a commit sha is required to clone", code="invalid_commit_sha")

    secrets: tuple[str, ...] = (token,) if token else ()
    resolved_limits = limits or repo_limits()
    if depth is not None:
        resolved_depth = int(depth)
    else:
        resolved_depth = PR_CLONE_DEPTH if base_sha else DEFAULT_CLONE_DEPTH
    fetch_url = authenticated_url(clone_url, token) if token else None
    wanted = [value for value in (head, base_sha) if value]

    workspace: Path | None = None
    if ephemeral:
        settings.clone_path.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix="codelens-pr-", dir=str(settings.clone_path)))
        root = workspace / _WORKTREE_DIRNAME
        repo: GitRepo | None = None
    else:
        root = _clone_root(repository)
        repo = _open_existing(root, secrets=secrets, fetch_url=fetch_url)

    reused = repo is not None
    if repo is None:
        repo = _clone(clone_url, root, token=token, depth=resolved_depth, secrets=secrets)

    try:
        missing = _prepare(repo, wanted, head=head, secrets=secrets)
    except (GitError, OSError, TransientError) as first_failure:
        if not reused:
            if ephemeral and workspace is not None:
                remove_tree(workspace)
            raise _checkout_error(head, first_failure, secrets) from None
        # A reused clone that cannot serve the commit is stale or torn: throw it away and
        # pay for one fresh clone rather than wedging this repository until someone
        # notices. This is the only retry in the module, and it is bounded to one.
        logger.warning(
            "clone.stale_recloning",
            root=str(root),
            head_sha=head[:12],
            error=_safe(first_failure, *secrets),
        )
        remove_tree(root)
        reused = False
        repo = _clone(clone_url, root, token=token, depth=resolved_depth, secrets=secrets)
        try:
            missing = _prepare(repo, wanted, head=head, secrets=secrets)
        except (GitError, OSError, TransientError) as exc:
            raise _checkout_error(head, exc, secrets) from None

    size = _enforce_size(repo, resolved_limits, secrets=secrets)
    logger.info(
        "clone.ready",
        repository_id=str(repository.id),
        repository=repository.full_name,
        head_sha=head[:12],
        base_sha=(base_sha or "")[:12] or None,
        reused=reused,
        ephemeral=ephemeral,
        size_bytes=size,
        missing_commits=len(missing),
    )
    return CloneHandle(
        repo=repo,
        root=repo.path,
        head_sha=head,
        ephemeral=ephemeral,
        reused=reused,
        size_bytes=size,
        workspace=workspace,
        missing_commits=list(missing),
    )


def _clone(
    clone_url: str,
    root: Path,
    *,
    token: str | None,
    depth: int,
    secrets: tuple[str, ...],
) -> GitRepo:
    """Clone ``clone_url`` into ``root``, translating every failure into a retryable error."""
    try:
        return GitRepo.clone(
            clone_url,
            root,
            token=token,
            depth=depth,
            timeout=settings.clone_timeout_seconds,
            default_timeout=settings.clone_timeout_seconds,
        )
    except CloneError as exc:
        raise TransientError(
            f"could not clone {sanitize_url(clone_url)}: {_safe(exc, *secrets)}",
            code="clone_failed",
        ) from None
    except OSError as exc:  # pragma: no cover - filesystem dependent
        raise TransientError(
            f"could not write the clone directory: {_safe(exc, *secrets)}",
            code="clone_failed",
        ) from None


def _prepare(
    repo: GitRepo,
    wanted: list[str],
    *,
    head: str,
    secrets: tuple[str, ...],
) -> list[str]:
    """Fetch every wanted commit, check ``head`` out, and report what is still missing.

    Returns:
        The shas that could not be made available. ``head`` is never among them -- a
        missing head is raised, because there is nothing to analyse without it.

    Raises:
        TransientError: The head commit could not be fetched.
        GitError: The checkout itself failed.
    """
    missing = repo.ensure_commits(*wanted, timeout=settings.clone_timeout_seconds)
    if head in missing:
        raise TransientError(
            f"commit {head[:12]} is not available in the remote", code="commit_unavailable"
        )
    repo.checkout(head, timeout=settings.clone_timeout_seconds)
    if missing:
        logger.warning(
            "clone.commits_unavailable",
            head_sha=head[:12],
            missing=[value[:12] for value in missing],
        )
    return missing


def _checkout_error(head: str, exc: BaseException, secrets: tuple[str, ...]) -> TransientError:
    """Wrap a clone/fetch/checkout failure as a retryable, credential-free error."""
    return TransientError(
        f"could not check out {head[:12]}: {_safe(exc, *secrets)}",
        code="checkout_failed",
    )


# ======================================================================================
# Discovery
# ======================================================================================


def discover_files(
    root: Path | str,
    limits: RepoLimits | None = None,
    *,
    compute_hash: bool = True,
    raise_on_limit: bool = False,
) -> list[DiscoveredFile]:
    """Walk a checkout and return the files worth indexing.

    A thin, policy-carrying wrapper over
    :class:`codelens_analyzer.security.limits.SafeWalk`: symlinks are never followed, every
    yielded path is verified to resolve inside ``root``, ignored directories and
    non-indexable files (binaries, lockfiles, minified bundles, vendored trees) are dropped,
    and each file is streamed once for its SHA-256 and line count.

    Args:
        root: The checkout to walk.
        limits: Ceilings to apply; :func:`repo_limits` when omitted.
        compute_hash: Stream each file to fill ``content_hash``. Disable for a fast
            path-only inventory.
        raise_on_limit: Raise when the file-count or LOC budget is exhausted instead of
            truncating. Off by default: a partial index of a huge repository is far more
            useful than no index at all.

    Returns:
        The discovered files, in deterministic (sorted) walk order.

    Raises:
        PermanentError: ``root`` is not a directory, or a limit tripped with
            ``raise_on_limit`` set. Neither is fixed by retrying.
    """
    walker = SafeWalk(
        Path(root),
        limits or repo_limits(),
        compute_hash=compute_hash,
        raise_on_limit=raise_on_limit,
    )
    try:
        files = list(walker.walk())
    except (RepoTooLargeError, TooManyFilesError) as exc:
        raise PermanentError(str(exc), code="repository_too_large") from None
    except SecurityLimitError as exc:
        raise PermanentError(str(exc), code="unsafe_repository") from None

    logger.info(
        "discovery.completed",
        root=str(root),
        files=len(files),
        skipped=getattr(walker.stats, "files_skipped", 0),
    )
    return files


# ======================================================================================
# Housekeeping
# ======================================================================================


def cleanup_stale_clones(*, max_age_seconds: float, keep: set[uuid.UUID] | None = None) -> int:
    """Delete clone directories that no active repository needs any more.

    Backs the ``codelens.cleanup_clones`` beat task. A directory is removed when its name is
    not a UUID (nothing this module wrote), when its repository id is not in ``keep``, or
    when nothing inside it has been touched for ``max_age_seconds``.

    Args:
        max_age_seconds: Idle time after which a clone is considered abandoned.
        keep: Repository ids whose clones must be preserved regardless of age.

    Returns:
        The number of directories removed.
    """
    base = settings.clone_path
    if not base.is_dir():
        return 0

    protected = keep or set()
    removed = 0
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        try:
            identifier: uuid.UUID | None = uuid.UUID(entry.name)
        except ValueError:
            identifier = None

        if identifier is not None and identifier in protected:
            continue
        try:
            age = _idle_seconds(entry)
        except OSError:  # pragma: no cover - filesystem dependent
            age = max_age_seconds + 1.0
        if identifier is not None and age < max_age_seconds:
            continue
        if remove_tree(entry):
            removed += 1
            logger.info("clone.pruned", path=str(entry), idle_seconds=round(age, 1))
    return removed


def _idle_seconds(path: Path) -> float:
    """Return how long ago anything under ``path`` was last modified, in seconds."""
    newest = path.stat().st_mtime
    for child in path.rglob("*"):
        try:
            newest = max(newest, child.stat().st_mtime)
        except OSError:  # pragma: no cover - races with another worker's cleanup
            continue
    return max(0.0, time.time() - newest)


def disk_free_bytes() -> int:
    """Return the free space of the filesystem holding ``settings.clone_dir``.

    Surfaced on the readiness probe: a worker with no disk cannot clone anything, and that
    is worth knowing *before* a job fails.
    """
    target = settings.clone_path
    target.mkdir(parents=True, exist_ok=True)
    return int(shutil.disk_usage(target).free)
