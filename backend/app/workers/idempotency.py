"""Effectively-once analysis: the idempotency key and ``get_or_create_job`` (ADR-0007).

GitHub's webhook delivery guarantee is *at least* once. It redelivers on timeouts,
``pull_request.synchronize`` fires on every push, users click "Re-analyse", and Celery
redelivers tasks that were acknowledged late (ADR-0006). Every one of those paths can ask
for an analysis of code that has already been analysed, and each duplicate costs LLM
budget and posts the same comments onto the same pull request again -- precisely the
"noisy bot" failure mode the product exists to avoid (ADR-0009).

The defence is a content-addressed key. :func:`build_idempotency_key` hashes
``(job_type, repository_id, commit_sha, base_sha)`` into 64 hex characters, and
``analysis_jobs.idempotency_key`` carries a unique constraint over it. Asking twice for
the same analysis of the same commits therefore *cannot* produce two job rows, no matter
how many API processes are handling the duplicate deliveries at once: whoever loses the
insert race catches the ``IntegrityError``, rolls back to a savepoint and re-selects the
winner's row.

Three properties are load-bearing, and each is tested:

* **Determinism.** The key is a pure function of its inputs -- no clock, no PID, no
  ``hash()`` (whose salt changes per process). Two API workers handling the same delivery
  must compute the same 64 characters.
* **Injectivity.** Fields are escaped before they are joined, so a repository id ending in
  ``|`` cannot forge the key of a different ``(commit, base)`` pair.
* **Auditability.** ``force=True`` does not mutate the finished job. It mints a *distinct*
  key by appending a counter, so a re-run is a new row and the history of what CodeLens
  said about a commit stays intact.

**Transaction ordering -- the rule callers must follow.** Nothing here commits, and
nothing here dispatches. The caller commits *first* and enqueues *after*::

    job, created = get_or_create_job(db, job_type=..., repository=repo, commit_sha=sha)
    db.commit()  # the row is now durable
    if created:
        analyze_pull_request.delay(str(job.id))

Redis is faster than a PostgreSQL commit. A task dispatched before the commit can start,
look for its job row, and not find it -- producing a job that is queued forever and a
webhook that appears to have done nothing.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.exc import IntegrityError

from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.models.analysis_job import AnalysisJob
from app.models.enums import JobStatus, JobType
from app.repositories.job import JobRepo

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "FORCE_DISCRIMINATOR_PREFIX",
    "KEY_ESCAPE_CHAR",
    "KEY_SEPARATOR",
    "MAX_FORCE_VARIANTS",
    "RESUMABLE_JOB_STATUSES",
    "build_idempotency_key",
    "canonical_key_payload",
    "get_or_create_job",
]

logger = get_logger(__name__)

#: Field separator inside the canonical payload. Printable on purpose -- a hashed string
#: that a human can reproduce by hand is a debuggable one.
KEY_SEPARATOR: Final[str] = "|"

#: Escape character applied to :data:`KEY_SEPARATOR` and to itself, so the join is
#: injective: distinct field tuples always produce distinct payloads.
KEY_ESCAPE_CHAR: Final[str] = "\\"

#: Prefix of the discriminator appended by ``force=True``.
FORCE_DISCRIMINATOR_PREFIX: Final[str] = "force"

#: Upper bound on forced re-runs of one ``(job_type, repository, sha, base)`` tuple.
#: Reaching it means something is dispatching in a loop; failing loudly beats spinning.
MAX_FORCE_VARIANTS: Final[int] = 1000

#: Retry budget for a newly minted job, matching ``analysis_jobs.max_attempts``.
DEFAULT_MAX_ATTEMPTS: Final[int] = 3

#: Statuses from which an existing job is simply handed back: it is queued or already
#: mid-flight, so the right answer to "analyse this again" is "it is being analysed".
RESUMABLE_JOB_STATUSES: Final[frozenset[JobStatus]] = frozenset(
    {
        JobStatus.QUEUED,
        JobStatus.CLONING,
        JobStatus.DIFFING,
        JobStatus.PARSING,
        JobStatus.GRAPH_BUILDING,
        JobStatus.INDEXING,
        JobStatus.STATIC_ANALYSIS,
        JobStatus.RISK_ANALYSIS,
        JobStatus.AI_REASONING,
        JobStatus.PUBLISHING,
    }
)


# ----------------------------------------------------------------------- the key ----


def _escape(value: str) -> str:
    """Escape the separator and the escape character inside one field."""
    return value.replace(KEY_ESCAPE_CHAR, KEY_ESCAPE_CHAR * 2).replace(
        KEY_SEPARATOR, KEY_ESCAPE_CHAR + KEY_SEPARATOR
    )


def _normalize_job_type(value: JobType | str) -> str:
    """Return the canonical ``JobType`` value string for ``value``."""
    if isinstance(value, JobType):
        return value.value
    try:
        return JobType(str(value).strip().lower()).value
    except ValueError:
        # Unknown types still hash deterministically rather than raising here; the
        # database's enum validation is the place that rejects them.
        return str(value).strip().lower()


def _normalize_uuid(value: Any) -> str:
    """Return a canonical lower-case UUID string, or the stripped input if unparseable."""
    if isinstance(value, uuid.UUID):
        return str(value)
    text = str(value or "").strip()
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return text.lower()


def _normalize_sha(value: str | None) -> str:
    """Return a commit SHA in the canonical form used by the key (lower-case, stripped)."""
    return str(value or "").strip().lower()


def canonical_key_payload(
    job_type: JobType | str,
    repository_id: uuid.UUID | str,
    commit_sha: str,
    base_sha: str | None = None,
    *,
    discriminator: str | None = None,
) -> str:
    """Return the exact string :func:`build_idempotency_key` hashes.

    Exposed because a hash you cannot reproduce by hand is a hash you cannot debug: when
    two deliveries unexpectedly collapse (or unexpectedly do not), this shows why.

    Args:
        job_type: ``repository_index`` or ``pull_request_analysis``.
        repository_id: The repository the job runs against.
        commit_sha: The head commit being analysed.
        base_sha: The baseline commit, for a pull-request analysis.
        discriminator: Extra field that deliberately splits an otherwise identical
            key -- used by ``force=True``.

    Returns:
        The escaped, separator-joined payload.
    """
    fields = (
        _normalize_job_type(job_type),
        _normalize_uuid(repository_id),
        _normalize_sha(commit_sha),
        _normalize_sha(base_sha),
        str(discriminator or "").strip(),
    )
    return KEY_SEPARATOR.join(_escape(field) for field in fields)


def build_idempotency_key(
    job_type: JobType | str,
    repository_id: uuid.UUID | str,
    commit_sha: str,
    base_sha: str | None = None,
    *,
    discriminator: str | None = None,
) -> str:
    """Return the 64-character sha256 idempotency key for one analysis.

    Deterministic and stable across processes and Python runs: no clock, no PID and no
    ``hash()`` participate, only :func:`hashlib.sha256` over
    :func:`canonical_key_payload`. Inputs are normalised first (SHAs lower-cased, UUIDs
    canonicalised), so ``"ABC123"`` and ``"abc123"`` name the same analysis.

    Args:
        job_type: ``repository_index`` or ``pull_request_analysis``.
        repository_id: The repository the job runs against.
        commit_sha: The head commit being analysed.
        base_sha: The baseline commit, for a pull-request analysis. ``None`` for an index.
        discriminator: Extra field that deliberately splits an otherwise identical key.
            :func:`get_or_create_job` uses ``"force:1"``, ``"force:2"``, ... so a forced
            re-run becomes a new row instead of overwriting an audited one.

    Returns:
        64 lower-case hex characters -- comfortably inside
        ``analysis_jobs.idempotency_key`` (``String(128)``).
    """
    payload = canonical_key_payload(
        job_type,
        repository_id,
        commit_sha,
        base_sha,
        discriminator=discriminator,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ get or create ----


def _resolve_id(primary: Any, fallback: Any, *, field: str, required: bool = False) -> Any:
    """Resolve an id from either an ORM instance or a raw id, preferring ``primary``.

    Callers reach this function from two directions: the webhook dispatcher already holds
    ids, while the API and the orchestrator hold loaded model instances. Both are accepted
    so neither has to re-query.

    Args:
        primary: An ORM instance, a ``UUID``, a string, or ``None``.
        fallback: The raw ``*_id`` keyword, used when ``primary`` is ``None``.
        field: Name used in the error message.
        required: Raise when nothing resolves.

    Returns:
        A :class:`uuid.UUID`, or ``None`` when optional and absent.

    Raises:
        ValidationError: When ``required`` and nothing was supplied, or when the value is
            not a UUID.
    """
    candidate = primary if primary is not None else fallback
    if candidate is None:
        if required:
            raise ValidationError(f"{field} is required to build an idempotency key.")
        return None

    # An ORM instance (Repository, PullRequest, ...) contributes its primary key.
    candidate = getattr(candidate, "id", candidate)
    if isinstance(candidate, uuid.UUID):
        return candidate
    try:
        return uuid.UUID(str(candidate).strip())
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"{field} must be a UUID, got {candidate!r}.") from exc


def _mint_forced_key(
    jobs: JobRepo,
    job_type: JobType | str,
    repository_id: uuid.UUID,
    commit_sha: str,
    base_sha: str | None,
) -> str:
    """Return an unused key for a forced re-run of an already-analysed commit.

    Counts upward through ``force:1``, ``force:2``, ... until a key with no row behind it
    is found, which keeps every previous run of this commit on disk and readable.

    Args:
        jobs: The job data-access repository.
        job_type: The job type being forced.
        repository_id: The repository.
        commit_sha: The head commit.
        base_sha: The baseline commit, when there is one.

    Returns:
        A key that had no job row at the time of the call. The unique constraint, not
        this loop, is what ultimately guarantees uniqueness.

    Raises:
        ValidationError: When :data:`MAX_FORCE_VARIANTS` re-runs already exist.
    """
    for counter in range(1, MAX_FORCE_VARIANTS + 1):
        key = build_idempotency_key(
            job_type,
            repository_id,
            commit_sha,
            base_sha,
            discriminator=f"{FORCE_DISCRIMINATOR_PREFIX}:{counter}",
        )
        if jobs.get_by_idempotency_key(key) is None:
            return key
    raise ValidationError(
        f"Refusing to force a {MAX_FORCE_VARIANTS + 1}th re-analysis of "
        f"{commit_sha[:12]}; something is dispatching in a loop."
    )


def _reset_for_retry(
    jobs: JobRepo,
    job: AnalysisJob,
    *,
    max_attempts: int,
) -> AnalysisJob:
    """Send a failed job back to ``QUEUED`` with enough budget to actually run again.

    A job whose attempts are exhausted would otherwise be requeued straight into a
    dead-letter on its next execution, so the budget is topped up to ``attempt + 1`` at
    minimum. The attempt counter itself is *not* reset: the history of how many times this
    analysis has been tried is exactly what makes the dead-letter decision meaningful.

    Args:
        jobs: The job data-access repository.
        job: The failed job.
        max_attempts: Retry budget requested by the caller.

    Returns:
        The requeued job.
    """
    budget = max(int(max_attempts), int(job.attempt or 0) + 1, int(job.max_attempts or 0))
    job.locked_by = None
    job.locked_at = None
    job.lock_expires_at = None
    updated = jobs.transition(
        job,
        JobStatus.QUEUED,
        stage="requeued_after_failure",
        progress=0,
        max_attempts=budget,
        error_type=None,
        started_at=None,
        completed_at=None,
        duration_ms=None,
    )
    logger.info(
        "job_reset_for_retry",
        job_id=str(updated.id),
        repository_id=str(updated.repository_id),
        attempt=updated.attempt,
        max_attempts=updated.max_attempts,
    )
    return updated


def get_or_create_job(
    db: Session,
    *,
    job_type: JobType | str,
    commit_sha: str,
    repository: Any = None,
    repository_id: uuid.UUID | str | None = None,
    base_sha: str | None = None,
    pull_request: Any = None,
    pull_request_id: uuid.UUID | str | None = None,
    repository_version_id: uuid.UUID | str | None = None,
    force: bool = False,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> tuple[AnalysisJob, bool]:
    """Find the job for this analysis, or create it.

    The heart of ADR-0007. Behaviour by what is already on disk:

    ===========================  ==================================================
    Existing row                 Result
    ===========================  ==================================================
    none                         a new ``QUEUED`` job, ``created=True``
    queued or mid-flight         that job, ``created=False`` -- do not re-dispatch
    ``COMPLETED``                that job, ``created=False`` -- the answer exists
    ``CANCELLED``/``DEAD_LETTER``that job, ``created=False`` -- needs explicit force
    ``FAILED``                   reset to ``QUEUED``, ``created=True`` -- retry it
    any, with ``force=True``     a brand new job under a ``force:N`` key
    ===========================  ==================================================

    ``created=True`` means *"you own dispatching this"*. A reset failure returns ``True``
    for exactly that reason: the row is old but the work is new.

    The concurrent-insert race is handled rather than avoided. Two API processes handling
    the same redelivered webhook both find no row and both insert; the loser's ``INSERT``
    violates ``uq_analysis_jobs_idempotency_key``, so it rolls back to a ``SAVEPOINT``
    (leaving the caller's outer transaction intact) and re-selects the winner's row.

    Args:
        db: An open session owned by the caller. **Not committed here.**
        job_type: ``repository_index`` or ``pull_request_analysis``.
        commit_sha: Head commit to analyse.
        repository: The :class:`~app.models.repository.Repository` -- or its id. Required
            unless ``repository_id`` is given.
        repository_id: The repository id, when the caller does not hold the model.
        base_sha: Baseline commit, for a pull-request analysis.
        pull_request: The :class:`~app.models.pull_request.PullRequest` -- or its id.
        pull_request_id: The pull-request id, when the caller does not hold the model.
        repository_version_id: An existing snapshot to attach the job to.
        force: Mint a distinct key so a finished analysis is re-run without mutating the
            audited original.
        max_attempts: Retry budget before the job is dead-lettered.

    Returns:
        ``(job, created)``. **The caller must commit before enqueuing the Celery task** --
        see the module docstring for why the reverse order races.

    Raises:
        ValidationError: When no repository was supplied, when an id is not a UUID, or
            when :data:`MAX_FORCE_VARIANTS` forced re-runs already exist.
    """
    resolved_repository_id = _resolve_id(
        repository,
        repository_id,
        field="repository_id",
        required=True,
    )
    resolved_pull_request_id = _resolve_id(pull_request, pull_request_id, field="pull_request_id")
    resolved_version_id = _resolve_id(None, repository_version_id, field="repository_version_id")
    head = _normalize_sha(commit_sha)
    base = _normalize_sha(base_sha) or None
    if not head:
        raise ValidationError("commit_sha is required to build an idempotency key.")

    jobs = JobRepo(db)

    if force:
        key = _mint_forced_key(jobs, job_type, resolved_repository_id, head, base)
    else:
        key = build_idempotency_key(job_type, resolved_repository_id, head, base)
        existing = jobs.get_by_idempotency_key(key)
        if existing is not None:
            return _handle_existing(jobs, existing, max_attempts=max_attempts)

    return _insert_job(
        db,
        jobs,
        key=key,
        job_type=job_type,
        repository_id=resolved_repository_id,
        commit_sha=head,
        base_sha=base,
        pull_request_id=resolved_pull_request_id,
        repository_version_id=resolved_version_id,
        max_attempts=max_attempts,
        forced=force,
    )


def _handle_existing(
    jobs: JobRepo,
    job: AnalysisJob,
    *,
    max_attempts: int,
) -> tuple[AnalysisJob, bool]:
    """Decide what an already-existing job means for this request.

    Args:
        jobs: The job data-access repository.
        job: The row found under the idempotency key.
        max_attempts: Retry budget requested by the caller.

    Returns:
        ``(job, created)`` -- ``created=True`` only when a failed job was reset and
        therefore needs dispatching again.
    """
    if job.status is JobStatus.FAILED:
        return _reset_for_retry(jobs, job, max_attempts=max_attempts), True

    logger.info(
        "job_deduplicated",
        job_id=str(job.id),
        repository_id=str(job.repository_id),
        job_type=job.job_type.value,
        status=job.status.value,
        commit_sha=job.commit_sha,
        in_flight=job.status in RESUMABLE_JOB_STATUSES,
    )
    return job, False


def _insert_job(
    db: Session,
    jobs: JobRepo,
    *,
    key: str,
    job_type: JobType | str,
    repository_id: uuid.UUID,
    commit_sha: str,
    base_sha: str | None,
    pull_request_id: uuid.UUID | None,
    repository_version_id: uuid.UUID | None,
    max_attempts: int,
    forced: bool,
) -> tuple[AnalysisJob, bool]:
    """Insert the job, surviving a concurrent insert of the same key.

    The ``INSERT`` runs inside a ``SAVEPOINT``: when the unique constraint fires, only the
    savepoint is rolled back, so the caller's outer transaction -- which may already hold
    an upserted repository and pull request -- is untouched and the re-select can run on
    the same connection.

    Args:
        db: The caller's session.
        jobs: The job data-access repository.
        key: The idempotency key to insert under.
        job_type: The job type.
        repository_id: The repository.
        commit_sha: Head commit.
        base_sha: Baseline commit, when there is one.
        pull_request_id: The pull request, when analysing one.
        repository_version_id: The snapshot, when one already exists.
        max_attempts: Retry budget.
        forced: Whether this row came from ``force=True`` (logged, not stored).

    Returns:
        ``(job, created)``. ``created=False`` when another transaction won the race.

    Raises:
        IntegrityError: Re-raised when the violation was *not* the idempotency key --
            a missing repository, for instance, is a real error and must not be
            swallowed as a race.
    """
    try:
        with db.begin_nested():
            job = jobs.create_job(
                repository_id=repository_id,
                job_type=job_type,
                commit_sha=commit_sha,
                idempotency_key=key,
                base_sha=base_sha,
                pull_request_id=pull_request_id,
                repository_version_id=repository_version_id,
                max_attempts=max(int(max_attempts), 1),
            )
    except IntegrityError:
        winner = jobs.get_by_idempotency_key(key)
        if winner is None:
            raise
        logger.info(
            "job_insert_lost_race",
            job_id=str(winner.id),
            repository_id=str(winner.repository_id),
            status=winner.status.value,
        )
        return _handle_existing(jobs, winner, max_attempts=max_attempts)

    logger.info(
        "job_created",
        job_id=str(job.id),
        repository_id=str(job.repository_id),
        job_type=job.job_type.value,
        commit_sha=job.commit_sha,
        base_sha=job.base_sha,
        forced=forced,
    )
    return job, True
