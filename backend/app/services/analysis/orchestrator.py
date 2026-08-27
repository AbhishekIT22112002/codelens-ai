"""The analysis state machine: a webhook in, a finished review out.

This is the spine of the product. Everything else in ``app/services`` does one job well;
this module owns the *order* the jobs run in, what happens when one of them fails, and how
far a failure is allowed to propagate.

Two entry points, both taking ``(db, job)``::

    run_repository_index(db, job)
        QUEUED -> CLONING -> PARSING -> GRAPH_BUILDING -> INDEXING -> COMPLETED

    run_pull_request_analysis(db, job)
        QUEUED -> CLONING -> DIFFING -> PARSING -> GRAPH_BUILDING -> STATIC_ANALYSIS
              -> RISK_ANALYSIS -> AI_REASONING -> PUBLISHING -> COMPLETED

Essential and non-essential stages
---------------------------------
A pull-request analysis is worth shipping long before it is complete. The clone, the diff
and the impact traversal are **essential**: without them there is nothing to say. Static
analysis, the LLM pass and publishing to GitHub are **non-essential**: each is wrapped, a
failure is recorded in ``pr_analyses.signals["stage_errors"]``, and the analysis continues
with what it has. A reviewer who gets a risk score and six deterministic findings but no
model prose has been served; one who gets nothing because semgrep segfaulted has not.

Exception classification
------------------------
Celery declares ``autoretry_for=(TransientError,)``, so which class an exception is mapped
to decides whether the job is retried or dead-lettered. The table is normative:

===========================================  ===============  =========================
Exception                                    Classified as    Why
===========================================  ===============  =========================
``TransientError`` (and subclasses)          transient        already says so
``ExternalServiceError``, ``RateLimitError`` transient        GitHub/LLM will recover
``TimeoutError``, ``ConnectionError``        transient        network
``OSError`` (disk, clone directory)          transient        usually space or a lock
``sqlalchemy.exc.OperationalError``/DBAPI    transient        connection dropped
``PermanentError`` (and subclasses)          permanent        already says so
``NotFoundError``, ``PermissionDeniedError`` permanent        the row/grant is gone
``AuthError``, ``ValidationError``           permanent        credentials or input
``ConflictError``                            permanent        idempotency collision
``TypeError``/``AttributeError``/``KeyError``permanent        a bug; retrying repeats it
``IndexError``/``ValueError``/``NotImplem.`` permanent        likewise
anything else                                transient        unknown, so give it a retry
===========================================  ===============  =========================

Transactions
------------
Unlike every other service in this package, the orchestrator **commits** -- at stage
boundaries only. Two reasons, both load-bearing:

* progress has to be *visible*. ``GET /jobs/{id}/events`` streams from ``analysis_jobs``,
  and a stage transition inside an uncommitted transaction is invisible to the API process.
* a ten-minute index must not hold one transaction open. Committing at boundaries keeps
  PostgreSQL's snapshot young and lets each stage's work survive a later failure -- persisted
  findings should not evaporate because publishing timed out.

Within a stage nothing commits, so a failure part-way through the indexer still leaves no
half-written snapshot behind.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy.exc import DBAPIError, OperationalError

from app.core.config import settings
from app.core.errors import (
    AuthError,
    CodeLensError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    PermanentError,
    PermissionDeniedError,
    RateLimitError,
    TransientError,
    ValidationError,
)
from app.core.logging import get_logger
from app.core.metrics import FILES_PROCESSED, WORKER_FAILURES
from app.models.enums import (
    FindingStatus,
    JobStatus,
    RepositoryVersionStatus,
)
from app.repositories.base import redact_error
from app.repositories.finding import FindingRepo
from app.repositories.job import JobRepo
from app.repositories.metrics import MetricsRepo
from app.repositories.pr_analysis import PRAnalysisRepo
from app.repositories.pull_request import PullRequestRepo
from app.repositories.repository import RepositoryRepo
from app.repositories.symbol import SymbolRepo
from app.repositories.version import VersionRepo
from app.services.analysis.diff_analysis import DiffAnalysis, analyse_diff
from app.services.analysis.impact import ImpactResult, compute_impact
from app.services.analysis.indexer import index_version, is_synthetic_declaration
from app.services.analysis.ingestion import CloneHandle, clone_or_fetch, repo_limits
from app.services.analysis.signals import (
    AnalysisSignals,
    ChangedSymbolMetric,
    build_signals,
)
from app.services.analysis.static_analysis import StaticAnalysisResult, run_static_analysis
from app.services.analysis.test_analysis import TestAnalysis, analyse_tests
from app.services.ml import predict_defect_probability
from app.services.risk import FindingScope, RiskEngine, load_weights, run_all_rules
from codelens_analyzer import analyze_repository
from codelens_analyzer.models import ParsedFile
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from sqlalchemy.orm import Session

    from app.models.analysis_job import AnalysisJob
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion
    from app.schemas.analysis import RiskBreakdown
    from app.schemas.finding import FindingCreate

__all__ = [
    "ESSENTIAL_STAGES",
    "INDEX_PROGRESS",
    "PR_PROGRESS",
    "StageErrors",
    "classify_exception",
    "run_pull_request_analysis",
    "run_repository_index",
]

logger = get_logger(__name__)

T = TypeVar("T")

#: Progress percentages reported as each pull-request stage *starts*. The UI renders a
#: monotonic bar, so these only ever increase.
PR_PROGRESS: dict[JobStatus, int] = {
    JobStatus.CLONING: 5,
    JobStatus.DIFFING: 20,
    JobStatus.PARSING: 30,
    JobStatus.GRAPH_BUILDING: 45,
    JobStatus.STATIC_ANALYSIS: 60,
    JobStatus.RISK_ANALYSIS: 70,
    JobStatus.AI_REASONING: 82,
    JobStatus.PUBLISHING: 94,
}

#: Progress percentages for the repository-index job.
INDEX_PROGRESS: dict[JobStatus, int] = {
    JobStatus.CLONING: 5,
    JobStatus.PARSING: 25,
    JobStatus.GRAPH_BUILDING: 55,
    JobStatus.INDEXING: 75,
}

#: Stages whose failure fails the whole job. Everything else degrades (see the module
#: docstring): the analysis is recorded with what it has and the reason is stored on
#: ``pr_analyses.signals["stage_errors"]``.
ESSENTIAL_STAGES: frozenset[str] = frozenset({"clone", "diff", "impact", "risk", "persist"})

#: Exceptions that are always worth another attempt.
_TRANSIENT: tuple[type[BaseException], ...] = (
    TransientError,
    ExternalServiceError,
    RateLimitError,
    TimeoutError,
    ConnectionError,
    OperationalError,
    DBAPIError,
    OSError,
)

#: Exceptions that will never succeed on retry -- bad input, missing grants, or a bug.
_PERMANENT: tuple[type[BaseException], ...] = (
    PermanentError,
    NotFoundError,
    PermissionDeniedError,
    AuthError,
    ValidationError,
    ConflictError,
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    ValueError,
    NotImplementedError,
)

#: How many symbols the retriever is seeded with. Beyond a couple of dozen the prompt is
#: budget-bound anyway, and the fusion cost grows with no gain in answer quality.
_MAX_RETRIEVAL_SEEDS = 24

#: Chunks retrieved for the review prompt.
_RETRIEVAL_K = 12


# ======================================================================================
# Failure classification
# ======================================================================================


def classify_exception(exc: BaseException) -> CodeLensError:
    """Map any exception onto :class:`TransientError` or :class:`PermanentError`.

    This is the single decision that drives Celery's retry policy, so it is written down
    once, here, rather than guessed at each ``raise`` site. See the table in the module
    docstring for the full mapping.

    Args:
        exc: The exception that escaped a stage.

    Returns:
        A :class:`~app.core.errors.TransientError` (retry with backoff) or a
        :class:`~app.core.errors.PermanentError` (dead-letter), carrying a redacted message
        and the original type in ``details``.
    """
    if isinstance(exc, (TransientError, PermanentError)):
        return exc

    message = redact_error(exc) or type(exc).__name__
    details = {"exception": type(exc).__name__}

    # Permanent wins on a tie: `ValidationError` is also a `CodeLensError`, and an
    # `OSError` subclass that is really a bug should not be retried three times.
    if isinstance(exc, _PERMANENT):
        return PermanentError(message, code="analysis_failed", details=details)
    if isinstance(exc, _TRANSIENT):
        return TransientError(message, code="analysis_retryable", details=details)
    return TransientError(message, code="analysis_retryable", details=details)


@dataclass(slots=True)
class StageErrors:
    """Non-fatal stage failures, collected for ``pr_analyses.signals["stage_errors"]``.

    Attributes:
        entries: ``stage name -> redacted reason``, in the order the stages ran.
    """

    entries: dict[str, str] = field(default_factory=dict)

    def record(self, stage: str, exc: BaseException) -> None:
        """Record one non-essential stage failure."""
        self.entries[stage] = redact_error(exc) or type(exc).__name__

    def note(self, stage: str, message: str) -> None:
        """Record a non-exceptional degradation (a missing baseline, a skipped tool)."""
        self.entries[stage] = redact_secrets(message)[:500]

    def as_payload(self) -> dict[str, str]:
        """Return the JSON-serialisable mapping stored on the analysis."""
        return dict(self.entries)

    def __bool__(self) -> bool:
        """True when at least one stage degraded."""
        return bool(self.entries)


def _optional(
    stage: str,
    errors: StageErrors,
    default: T,
    work: Callable[[], T],
    **context: Any,
) -> T:
    """Run a non-essential stage, degrading to ``default`` on any failure.

    Args:
        stage: Stage name, used as the key in ``signals["stage_errors"]``.
        errors: The collector to record a failure in.
        default: What the analysis proceeds with when the stage fails.
        work: The stage itself.
        **context: Extra structured-log fields.

    Returns:
        The stage's result, or ``default``.
    """
    try:
        return work()
    except Exception as exc:  # noqa: BLE001 - the whole point: isolate a non-essential stage
        errors.record(stage, exc)
        WORKER_FAILURES.labels(task=f"analysis.{stage}").inc()
        logger.warning("analysis.stage_degraded", stage=stage, **context, exc_info=True)
        return default


# ======================================================================================
# Shared plumbing
# ======================================================================================


def _stage(
    db: Session,
    job: AnalysisJob,
    status: JobStatus,
    progress: Mapping[JobStatus, int],
    **fields: Any,
) -> AnalysisJob:
    """Move the job to ``status``, then commit so the SSE stream can see it.

    Every transition goes through :meth:`app.repositories.job.JobRepo.transition`, which
    keeps the stage timeline, stamps ``started_at`` on the first move out of ``QUEUED`` and
    observes ``QUEUE_LATENCY`` / ``ANALYSIS_DURATION`` / ``JOBS_IN_FLIGHT`` for free.
    """
    updated = JobRepo(db).transition(job, status, progress=progress.get(status), **fields)
    db.commit()
    return updated


def _installation_token(repository: Repository) -> str | None:
    """Mint an installation token for ``repository``, or ``None`` for an unauthenticated clone.

    A public repository connected from a clone URL has no installation, and a deployment
    with no GitHub App credentials has none either (build-contract section 15). Both are
    normal: the clone simply proceeds without a credential.

    The returned string is a live secret. It goes straight into ``git clone`` and is never
    logged, stored or put into an exception -- see ``app.services.analysis.ingestion``.
    """
    installation = getattr(repository, "installation", None)
    installation_id = getattr(installation, "installation_id", None)
    if not installation_id:
        return None
    try:
        from app.services.github import get_app_auth

        return get_app_auth().installation_token(int(installation_id)).token
    except Exception as exc:  # noqa: BLE001 - an unauthenticated clone is better than none
        logger.warning(
            "analysis.installation_token_failed",
            repository_id=str(repository.id),
            error=redact_error(exc),
        )
        return None


def _fail_job(db: Session, job: AnalysisJob, error: CodeLensError) -> None:
    """Move a job to ``FAILED`` (or ``DEAD_LETTER`` when its retries are spent)."""
    exhausted = isinstance(error, PermanentError) or job.attempt >= max(job.max_attempts - 1, 0)
    status = JobStatus.DEAD_LETTER if exhausted else JobStatus.FAILED
    WORKER_FAILURES.labels(task=f"analysis.{job.job_type.value}").inc()
    JobRepo(db).transition(job, status, error=error, error_type=type(error).__name__)
    db.commit()


# ======================================================================================
# Repository index
# ======================================================================================


def run_repository_index(db: Session, job: AnalysisJob) -> RepositoryVersion:
    """Index one commit of a repository end to end.

    ``QUEUED -> CLONING -> PARSING -> GRAPH_BUILDING -> INDEXING -> COMPLETED``. The three
    middle stages are driven by the indexer's own progress callback, so the bar moves while
    a 20 000-file repository is being parsed instead of jumping at the end.

    Args:
        db: An open session. This function commits at stage boundaries (see the module
            docstring); the caller still owns opening and closing it.
        job: The ``repository_index`` job to execute. Its ``commit_sha`` names the revision.

    Returns:
        The ``INDEXED`` :class:`~app.models.repository_version.RepositoryVersion`.

    Raises:
        TransientError: Something that may work on the next attempt (network, disk, a
            dropped database connection). Celery retries with backoff.
        PermanentError: Something that will not (an oversized repository, a missing row, a
            bug). Celery dead-letters the job.
    """
    repositories = RepositoryRepo(db)
    versions = VersionRepo(db)
    repository = repositories.get(job.repository_id)
    if repository is None:
        error = PermanentError(
            f"repository {job.repository_id} no longer exists", code="repository_not_found"
        )
        _fail_job(db, job, error)
        raise error

    version = versions.create_pending(
        repository.id,
        job.commit_sha,
        branch=repository.default_branch,
        is_baseline=True,
    )
    JobRepo(db).transition(
        job,
        JobStatus.CLONING,
        progress=INDEX_PROGRESS[JobStatus.CLONING],
        repository_version_id=version.id,
    )
    db.commit()

    handle: CloneHandle | None = None
    try:
        token = _installation_token(repository)
        handle = clone_or_fetch(repository, job.commit_sha, token, depth=None)
        _stage(db, job, JobStatus.PARSING, INDEX_PROGRESS)

        stats = index_version(
            db,
            version,
            handle.root,
            repo=handle.repo,
            progress=_index_progress(db, job),
        )
        db.commit()
        versions.set_baseline(version)
        _stage(db, job, JobStatus.COMPLETED, INDEX_PROGRESS)
        logger.info(
            "index_job.completed",
            job_id=str(job.id),
            repository_id=str(repository.id),
            repository_version_id=str(version.id),
            **stats.to_dict(),
        )
        return version
    except Exception as exc:
        db.rollback()
        failure: CodeLensError = classify_exception(exc)
        versions.mark(version, RepositoryVersionStatus.FAILED, error=failure)
        _fail_job(db, job, failure)
        raise failure from exc
    finally:
        if handle is not None:
            handle.cleanup()


def _index_progress(db: Session, job: AnalysisJob) -> Callable[[str, int, int], None]:
    """Return a progress callback that maps analyzer stages onto job statuses.

    The analyzer reports ``discover / parse / ... / graph / metrics / cycles`` and the
    indexer adds ``persist / history / embed``. Those are folded onto the three job statuses
    the contract names, so the UI shows PARSING -> GRAPH_BUILDING -> INDEXING with a real
    percentage underneath rather than a single spinner.

    The transition is flushed, not committed: it happens inside ``index_version``'s row
    writes, and committing there would publish a half-written snapshot.
    """
    stage_status = {
        "graph": JobStatus.GRAPH_BUILDING,
        "persist": JobStatus.INDEXING,
    }
    jobs = JobRepo(db)
    seen: set[str] = set()

    def report(stage: str, done: int, total: int) -> None:
        """Fold one analyzer/indexer stage report onto a job status and a percentage."""
        percent = INDEX_PROGRESS[JobStatus.PARSING] + int(50 * done / max(total, 1))
        status = stage_status.get(stage)
        if status is not None and stage not in seen:
            seen.add(stage)
            jobs.transition(job, status, stage=stage, progress=percent)
            return
        jobs.update(job, progress=min(percent, 99), stage=stage)

    return report


# ======================================================================================
# Pull-request analysis
# ======================================================================================


@dataclass(slots=True)
class _PRContext:
    """Everything one pull-request analysis accumulates as it runs."""

    repository: Repository
    pull_request: PullRequest
    analysis: PRAnalysis
    baseline: RepositoryVersion | None = None
    errors: StageErrors = field(default_factory=StageErrors)
    diff: DiffAnalysis | None = None
    impact: ImpactResult | None = None
    tests: TestAnalysis | None = None
    static: StaticAnalysisResult | None = None
    signals: AnalysisSignals | None = None
    breakdown: RiskBreakdown | None = None
    ml_probability: float | None = None
    findings: list[FindingCreate] = field(default_factory=list)
    stored: list[Finding] = field(default_factory=list)
    published: int = 0
    summary_markdown: str | None = None
    llm_model: str | None = None
    llm_tokens_in: int = 0
    llm_tokens_out: int = 0
    llm_cost_usd: float = 0.0
    check_run_id: int | None = None

    def require_baseline(self) -> RepositoryVersion:
        """Return the baseline snapshot, or fail loudly.

        Every stage after ``_ensure_baseline`` needs it, and a ``None`` reaching a
        traversal would produce a silently empty impact rather than an error.
        """
        if self.baseline is None:  # pragma: no cover - _ensure_baseline always sets it
            raise PermanentError("the analysis has no indexed baseline", code="baseline_missing")
        return self.baseline

    @property
    def scope(self) -> FindingScope:
        """The three ids every finding this analysis produces must carry."""
        return FindingScope(
            pr_analysis_id=self.analysis.id,
            pull_request_id=self.pull_request.id,
            repository_id=self.repository.id,
        )


def run_pull_request_analysis(db: Session, job: AnalysisJob) -> PRAnalysis:
    """Analyse one pull request end to end and publish the result to GitHub.

    ``QUEUED -> CLONING -> DIFFING -> PARSING -> GRAPH_BUILDING -> STATIC_ANALYSIS ->
    RISK_ANALYSIS -> AI_REASONING -> PUBLISHING -> COMPLETED``.

    The analysis is *incremental* (ADR-0016): the repository's baseline index supplies the
    whole dependency graph, only the diff's files are re-parsed at head, and the traversal
    then sees the entire repository. When there is no baseline yet, one is built first --
    the pull request's own base commit is indexed, which is both the correct comparison
    point and a baseline the next pull request will reuse.

    Args:
        db: An open session. This function commits at stage boundaries.
        job: The ``pull_request_analysis`` job. Its ``commit_sha`` is the head and its
            ``base_sha`` the base.

    Returns:
        The completed :class:`~app.models.pr_analysis.PRAnalysis` row.

    Raises:
        TransientError: An essential stage failed for a reason that may not recur.
        PermanentError: An essential stage failed for a reason that will.
    """
    started = time.perf_counter()
    context = _prepare(db, job)
    handle: CloneHandle | None = None

    try:
        _stage(db, job, JobStatus.CLONING, PR_PROGRESS)
        token = _installation_token(context.repository)
        handle = _clone_for_pr(context, job, token)
        _ensure_baseline(db, job, context, handle)

        _stage(db, job, JobStatus.DIFFING, PR_PROGRESS)
        context.diff = _run_diff(db, context, handle, job)

        _stage(db, job, JobStatus.PARSING, PR_PROGRESS)
        changed_metrics = _changed_symbol_metrics(db, context, handle)
        FILES_PROCESSED.inc(len(context.diff.changed_files))

        _stage(db, job, JobStatus.GRAPH_BUILDING, PR_PROGRESS)
        context.impact = compute_impact(
            db, context.require_baseline(), context.diff.changed_node_ids
        )

        _stage(db, job, JobStatus.STATIC_ANALYSIS, PR_PROGRESS)
        context.static = _run_static(context, handle)

        _stage(db, job, JobStatus.RISK_ANALYSIS, PR_PROGRESS)
        _run_risk(db, context, changed_metrics, handle)

        _stage(db, job, JobStatus.AI_REASONING, PR_PROGRESS)
        _run_ai(db, context)

        _persist_findings(db, context)
        db.commit()

        # Store the analysis BEFORE publishing it.
        #
        # These two used to be the other way round, and the review GitHub received was
        # rendered from an analysis whose scores had not been written yet: every comment
        # said "Risk: not scored", "0 files changed" and "0 symbols affected" while the
        # database held 34.22, 2 and 10. The findings list looked right because it is
        # passed to the renderer directly rather than read off the analysis, which is
        # what made the bug survive -- the part of the comment people read was correct.
        #
        # _publish's own docstring already assumed this order: "Non-essential: the
        # analysis is already stored."
        analysis = _complete(db, context, started)
        context.analysis = analysis

        _stage(db, job, JobStatus.PUBLISHING, PR_PROGRESS)
        _publish(db, context)

        # The check run id is only known once publish has started the check run, so it
        # is the one field that genuinely cannot be written before publishing.
        if context.check_run_id and analysis.check_run_id != context.check_run_id:
            PRAnalysisRepo(db).set_check_run(analysis, int(context.check_run_id))
            db.commit()

        _stage(db, job, JobStatus.COMPLETED, PR_PROGRESS)
        return analysis
    except Exception as exc:
        db.rollback()
        error = classify_exception(exc)
        PRAnalysisRepo(db).fail(
            context.analysis,
            error,
            signals={"stage_errors": context.errors.as_payload()},
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        _mark_check_failed(context, error)
        _fail_job(db, job, error)
        raise error from exc
    finally:
        if handle is not None:
            handle.cleanup()


# -- stage helpers ---------------------------------------------------------------------


def _prepare(db: Session, job: AnalysisJob) -> _PRContext:
    """Resolve the job's rows and open (or resume) the ``pr_analyses`` record."""
    repository = RepositoryRepo(db).get(job.repository_id)
    pull_request = PullRequestRepo(db).get(job.pull_request_id) if job.pull_request_id else None
    if repository is None or pull_request is None:
        error = PermanentError(
            "the pull request or its repository no longer exists",
            code="pull_request_not_found",
            details={"job_id": str(job.id)},
        )
        _fail_job(db, job, error)
        raise error

    analysis = PRAnalysisRepo(db).create_pending(
        pull_request,
        base_sha=job.base_sha or pull_request.base_sha,
        head_sha=job.commit_sha or pull_request.head_sha,
        analysis_job_id=job.id,
    )
    PRAnalysisRepo(db).mark_running(analysis)
    db.commit()
    return _PRContext(
        repository=repository,
        pull_request=pull_request,
        analysis=analysis,
    )


def _clone_for_pr(context: _PRContext, job: AnalysisJob, token: str | None) -> CloneHandle:
    """Clone (or fetch into) a working tree with both the base and the head available."""
    return clone_or_fetch(
        context.repository,
        job.commit_sha or context.pull_request.head_sha,
        token,
        base_sha=job.base_sha or context.pull_request.base_sha,
    )


def _ensure_baseline(
    db: Session,
    job: AnalysisJob,
    context: _PRContext,
    handle: CloneHandle,
) -> None:
    """Make sure an indexed baseline exists, building one from the base commit if not.

    ADR-0016: a pull request is analysed *against* an indexed snapshot of the repository.
    Without one there is no graph, so no impact, so no product. Rather than enqueueing a
    dependency and waiting, the base commit is indexed inline here -- it is the correct
    comparison point for this pull request, it is already in the clone, and the next pull
    request inherits it.
    """
    versions = VersionRepo(db)
    baseline = versions.baseline(context.repository.id) or versions.latest_indexed(
        context.repository.id
    )
    if baseline is not None:
        context.baseline = baseline
        return

    base_sha = job.base_sha or context.pull_request.base_sha
    logger.info(
        "pr_analysis.building_baseline",
        repository_id=str(context.repository.id),
        base_sha=base_sha[:12],
    )
    context.errors.note(
        "baseline", f"no indexed baseline; indexed {base_sha[:12]} inline for this analysis"
    )
    version = versions.create_pending(
        context.repository.id,
        base_sha,
        branch=context.repository.default_branch,
        is_baseline=True,
    )
    handle.repo.checkout(base_sha, timeout=settings.clone_timeout_seconds)
    index_version(db, version, handle.root, repo=handle.repo)
    versions.set_baseline(version)
    db.commit()
    handle.repo.checkout(handle.head_sha, timeout=settings.clone_timeout_seconds)
    context.baseline = version


def _baseline_parsed_files(
    db: Session,
    baseline: RepositoryVersion,
    paths: Sequence[str],
) -> dict[str, ParsedFile]:
    """Rebuild the base revision's parses for the diff's files, straight from the index.

    This is what makes ADR-0016's "reuse the baseline" concrete. ``diff_symbols`` compares
    declarations, and every attribute it reads -- name, qualified name, span, signature,
    parameters, export visibility, body fingerprint -- is already in ``symbols``. So the
    base side of the comparison costs one query instead of a second checkout and a second
    parse of the whole repository.

    Only the diff's files are rebuilt: nothing else can contribute a symbol change.

    The indexer's **synthesised** module and endpoint rows are stripped
    (:func:`app.services.analysis.indexer.is_synthetic_declaration`). They exist so that
    file-level graph edges have a symbol to start from; a head parse has no equivalent, so
    leaving them in would make every changed file look like it had lost a declaration and
    would emit a false "exported symbol deleted" finding for each one.
    """
    if not paths:
        return {}
    from app.services.ai.chunking import parsed_files_from_db

    wanted = set(paths)
    rebuilt: dict[str, ParsedFile] = {}
    for parsed in parsed_files_from_db(db, baseline):
        if parsed.path not in wanted:
            continue
        parsed.symbols = [
            symbol for symbol in parsed.symbols if not is_synthetic_declaration(parsed.path, symbol)
        ]
        rebuilt[parsed.path] = parsed
    return rebuilt


def _run_diff(
    db: Session,
    context: _PRContext,
    handle: CloneHandle,
    job: AnalysisJob,
) -> DiffAnalysis:
    """Diff base against head and classify every declaration the diff touched.

    Two passes over the diff: the first is cheap and only produces the changed file list,
    which is then used to fetch exactly those files' baseline parses; the second is the real
    analysis. That is deliberately cheaper than loading the whole baseline into memory for a
    four-file pull request.
    """
    base_sha = job.base_sha or context.pull_request.base_sha
    head_sha = handle.head_sha
    limits = repo_limits()

    probe = analyse_diff(
        handle.repo, base_sha, head_sha, base_files={}, root=handle.root, limits=limits
    )
    base_files = _baseline_parsed_files(
        db, context.require_baseline(), [*probe.changed_files, *probe.deleted_files]
    )
    return analyse_diff(
        handle.repo,
        base_sha,
        head_sha,
        base_files=base_files,
        root=handle.root,
        limits=limits,
    )


def _changed_symbol_metrics(
    db: Session,
    context: _PRContext,
    handle: CloneHandle,
) -> list[ChangedSymbolMetric]:
    """Measure the changed declarations at head, against the baseline's own measurements.

    The head revision is never indexed (ADR-0016), so its complexity has to be computed
    here. ``analyze_repository`` is called with ``paths=`` restricted to the changed files:
    the walk then skips hashing entirely and only those files are parsed, so the cost is
    the diff's size, not the repository's. The base-side numbers come from the baseline's
    ``symbol_metrics`` rows, which is what makes ``complexity_delta`` a real measurement
    rather than a guess.

    Non-essential: without it the complexity component scores zero and everything else in
    the analysis still works.
    """
    diff = context.diff
    if diff is None or not diff.changed_files:
        return []

    def measure() -> list[ChangedSymbolMetric]:
        """Parse the changed files at head and join them against the baseline's metrics."""
        head = analyze_repository(
            handle.root,
            paths=list(diff.changed_files),
            limits=repo_limits(),
            build_graph=False,
            detect_endpoints=False,
            link_tests=False,
        )
        baseline = context.require_baseline()
        baseline_complexity = _baseline_complexity(db, baseline, diff.changed_files)
        changed = {change.node_id: change for change in diff.changed_symbols}
        fan_in = _baseline_fan_in(db, baseline, diff.changed_files)

        metrics: list[ChangedSymbolMetric] = []
        for node_id, metric in head.metrics.items():
            change = changed.get(node_id)
            if change is None:
                continue
            path, _, qualified_name = node_id.partition("::")
            metrics.append(
                ChangedSymbolMetric(
                    qualified_name=qualified_name,
                    file_path=path,
                    line=_start_line(head.files, path, qualified_name),
                    complexity=int(metric.cyclomatic_complexity),
                    complexity_before=int(baseline_complexity.get(node_id, 0)),
                    fan_in=int(fan_in.get(node_id, 0)),
                    symbol_type=_symbol_type_of(head.files, path, qualified_name),
                    change_type=diff.change_type_for(change).value,
                    is_test=path in set(diff.test_files_changed),
                )
            )
        return metrics

    return _optional(
        "metrics", context.errors, [], measure, pr_analysis_id=str(context.analysis.id)
    )


def _baseline_complexity(
    db: Session,
    baseline: RepositoryVersion,
    paths: Sequence[str],
) -> dict[str, int]:
    """Return ``node id -> cyclomatic complexity`` at the base revision, for ``paths``."""
    symbols = SymbolRepo(db).for_files(baseline.id, paths)
    if not symbols:
        return {}
    metrics = MetricsRepo(db).by_symbol_id([symbol.id for symbol in symbols])
    out: dict[str, int] = {}
    for symbol in symbols:
        metric = metrics.get(symbol.id)
        if metric is None:
            continue
        path = str(getattr(getattr(symbol, "file", None), "path", "") or "")
        out[f"{path}::{symbol.qualified_name}"] = int(metric.cyclomatic_complexity)
    return out


def _baseline_fan_in(
    db: Session,
    baseline: RepositoryVersion,
    paths: Sequence[str],
) -> dict[str, int]:
    """Return ``node id -> fan-in`` at the base revision, for the declarations in ``paths``."""
    symbols = SymbolRepo(db).for_files(baseline.id, paths)
    if not symbols:
        return {}
    metrics = MetricsRepo(db).by_symbol_id([symbol.id for symbol in symbols])
    out: dict[str, int] = {}
    for symbol in symbols:
        metric = metrics.get(symbol.id)
        if metric is None:
            continue
        path = str(getattr(getattr(symbol, "file", None), "path", "") or "")
        out[f"{path}::{symbol.qualified_name}"] = int(metric.fan_in)
    return out


def _start_line(files: Sequence[ParsedFile], path: str, qualified_name: str) -> int | None:
    """Find a declaration's 1-based line in a freshly parsed file set."""
    for parsed in files:
        if parsed.path != path:
            continue
        for symbol in parsed.symbols:
            if symbol.qualified_name == qualified_name:
                return int(symbol.span.start_line)
    return None


def _symbol_type_of(files: Sequence[ParsedFile], path: str, qualified_name: str) -> str:
    """Find a declaration's symbol type in a freshly parsed file set."""
    for parsed in files:
        if parsed.path != path:
            continue
        for symbol in parsed.symbols:
            if symbol.qualified_name == qualified_name:
                return str(symbol.symbol_type)
    return ""


def _run_static(context: _PRContext, handle: CloneHandle) -> StaticAnalysisResult:
    """Run the external tools over the diff. Non-essential: a broken tool costs its own output."""
    diff = context.diff
    if diff is None:
        return StaticAnalysisResult()
    return _optional(
        "static_analysis",
        context.errors,
        StaticAnalysisResult(),
        lambda: run_static_analysis(
            handle.root,
            diff.changed_files,
            changed_lines=diff.changed_lines,
            scope=context.scope,
        ),
        pr_analysis_id=str(context.analysis.id),
    )


def _run_risk(
    db: Session,
    context: _PRContext,
    changed_metrics: Sequence[ChangedSymbolMetric],
    handle: CloneHandle,
) -> None:
    """Build the signals bundle, score it, and run the deterministic rules.

    Essential. Everything the product actually stands behind is produced here (ADR-0008),
    and an analysis with no score is not worth publishing.
    """
    diff = context.diff
    impact = context.impact
    if diff is None or impact is None:  # pragma: no cover - the caller runs these first
        raise PermanentError(
            "risk scoring needs a diff and an impact analysis", code="analysis_out_of_order"
        )

    baseline = context.require_baseline()
    changed_symbols = SymbolRepo(db).changed_symbols(
        baseline.id, diff.changed_files, diff.changed_lines
    )
    context.tests = _optional(
        "tests",
        context.errors,
        TestAnalysis(tests_changed=len(diff.test_files_changed)),
        lambda: analyse_tests(db, context.require_baseline(), changed_symbols, diff),
        pr_analysis_id=str(context.analysis.id),
    )

    no_hotspots: dict[str, float] = {}
    hotspots = _optional(
        "hotspots",
        context.errors,
        no_hotspots,
        lambda: {
            row.path: float(row.hotspot_score)
            for row in MetricsRepo(db).hotspots(baseline.id, limit=1000)
        },
    )
    no_churn: dict[str, int] = {}
    churn = _optional(
        "churn",
        context.errors,
        no_churn,
        lambda: {
            row.path: int(row.commit_count)
            for row in MetricsRepo(db).hotspots(baseline.id, limit=5000)
        },
    )

    signals = build_signals(
        diff,
        impact=impact,
        tests=context.tests,
        static_analysis=context.static,
        changed_metrics=changed_metrics,
        churn=churn,
        hotspots=hotspots,
        caller_counts=impact.caller_counts(),
        unupdated_callers=impact.unupdated_caller_counts(diff.changed_files),
        cycles=impact.cycles,
    )
    context.signals = signals
    context.ml_probability = _optional(
        "ml", context.errors, None, lambda: predict_defect_probability(signals)
    )

    weights, thresholds = load_weights(db, context.repository)
    context.breakdown = RiskEngine().score(
        context.signals, weights, thresholds, ml_probability=context.ml_probability
    )
    context.findings = list(
        run_all_rules(
            context.scope,
            signals=signals,
            impact=impact,
            diff=diff,
            test_analysis=context.tests,
            changed_symbols=changed_metrics,
            cycles=impact.cycles,
            hotspots=hotspots,
            tool_findings=getattr(context.static, "tool_findings", ()),
        )
    )
    if context.static is not None:
        context.findings.extend(context.static.findings)
    logger.info(
        "pr_analysis.scored",
        pr_analysis_id=str(context.analysis.id),
        risk_score=context.breakdown.total,
        risk_level=context.breakdown.level.value,
        rule_findings=len(context.findings),
        ml_probability=context.ml_probability,
        clone_reused=handle.reused,
    )


def _run_ai(db: Session, context: _PRContext) -> None:
    """Retrieve context, ask the model for findings and a summary, merge and filter.

    Non-essential in full (ADR-0008): the deterministic review already exists, and the model
    is here to explain and to add what rules cannot see. Every step is inside one
    :func:`_optional` so a provider outage costs prose, not the analysis.
    """
    diff = context.diff
    signals = context.signals
    if diff is None or signals is None:  # pragma: no cover - guarded by the caller
        return

    def reason() -> None:
        """Retrieve, prompt, generate and merge -- the whole model pass, in one unit."""
        from app.services.ai.context import ContextBuilder
        from app.services.ai.filter import merge_rule_and_llm_findings
        from app.services.ai.findings import generate_findings, llm_findings_to_create
        from app.services.ai.llm import get_llm_provider
        from app.services.ai.retrieval import HybridRetriever
        from app.services.ai.summary import generate_pr_summary

        retrieved = HybridRetriever(db).retrieve_for_pr(
            organization_id=context.repository.organization_id,
            version=context.require_baseline(),
            changed_symbols=[
                change.qualified_name for change in diff.changed_symbols[:_MAX_RETRIEVAL_SEEDS]
            ],
            k=_RETRIEVAL_K,
        )
        prompt = ContextBuilder().build_pr_context(
            db,
            context.analysis,
            signals,
            impact=context.impact,
            diff=diff,
            tool_findings=getattr(context.static, "tool_findings", ()),
            retrieved=retrieved,
        )
        provider = get_llm_provider()

        llm_findings, findings_response = generate_findings(provider, prompt)
        summary, summary_response = generate_pr_summary(provider, prompt, context.analysis, signals)

        context.summary_markdown = summary
        context.llm_model = findings_response.model or summary_response.model
        context.llm_tokens_in = int(findings_response.tokens_in) + int(summary_response.tokens_in)
        context.llm_tokens_out = int(findings_response.tokens_out) + int(
            summary_response.tokens_out
        )
        context.llm_cost_usd = float(findings_response.cost_usd) + float(summary_response.cost_usd)
        context.findings = merge_rule_and_llm_findings(
            context.findings,
            llm_findings_to_create(llm_findings, context.scope),
        )

    _optional("ai", context.errors, None, reason, pr_analysis_id=str(context.analysis.id))
    if context.summary_markdown is None:
        context.summary_markdown = _deterministic_summary(context)


def _deterministic_summary(context: _PRContext) -> str:
    """Fall back to the rules-only summary when the model could not be reached."""
    try:
        from app.services.ai.summary import deterministic_pr_summary

        return deterministic_pr_summary(context.analysis, context.signals)
    except Exception:  # noqa: BLE001 - a summary is never allowed to fail an analysis
        logger.warning("pr_analysis.summary_fallback_failed", exc_info=True)
        return ""


def _persist_findings(db: Session, context: _PRContext) -> None:
    """Apply the ADR-0009 gate, then store every candidate -- published and suppressed alike.

    Suppressed findings are stored too, with ``status=SUPPRESSED``: the dashboard shows what
    was considered and why, which is the only way to tune the thresholds honestly.
    """
    diff = context.diff
    if diff is None:  # pragma: no cover - guarded by the caller
        return

    from app.services.ai.filter import FindingFilter

    existing = FindingRepo(db).existing_dedupe_keys(context.analysis.id)
    known_paths = _known_paths(db, context.require_baseline())
    result = FindingFilter().apply(
        context.findings,
        changed_lines=diff.changed_lines,
        existing_keys=existing,
        known_paths=known_paths,
    )

    rows = [{**finding.model_dump(), "status": FindingStatus.PENDING} for finding in result.publish]
    rows.extend(
        {**finding.model_dump(), "status": FindingStatus.SUPPRESSED} for finding in result.suppress
    )
    context.stored = FindingRepo(db).bulk_insert(rows)
    logger.info(
        "pr_analysis.findings_persisted",
        pr_analysis_id=str(context.analysis.id),
        candidates=result.total,
        published=len(result.publish),
        suppressed=len(result.suppress),
        stored=len(context.stored),
    )


def _known_paths(db: Session, version: RepositoryVersion) -> list[str]:
    """Return every path the baseline index knows, for the filter's evidence check.

    Named as a helper rather than inlined because the distinction matters: the filter must
    be given the *whole* repository's file list, not the changed files. A breaking-change
    finding's best evidence is a caller in a file the diff never touched, and passing the
    changed set here would suppress exactly the findings this product exists to produce.
    """
    from app.repositories.file import FileRepo

    return list(FileRepo(db).paths(version.id))


def _publish(db: Session, context: _PRContext) -> None:
    """Publish the check run and the review. Non-essential: the analysis is already stored."""
    published = [
        finding for finding in context.stored if finding.status is not FindingStatus.SUPPRESSED
    ]

    def publish() -> None:
        """Post the review and complete the check run under one installation client."""
        from app.services.github import CheckRunPublisher, ReviewPublisher, get_app_auth

        installation = getattr(context.repository, "installation", None)
        installation_id = getattr(installation, "installation_id", None)
        if not installation_id:
            context.errors.note("publish", "repository has no GitHub App installation")
            return

        with get_app_auth().installation_client(int(installation_id)) as client:
            checks = CheckRunPublisher(client, context.repository)
            check_run_id = context.analysis.check_run_id or checks.start(
                context.pull_request, context.analysis.head_sha
            )
            context.check_run_id = int(check_run_id) or None

            review = ReviewPublisher(client, context.repository).publish(
                context.pull_request, context.analysis, published
            )
            context.published = review.posted
            for finding in published:
                comment_id = review.comment_ids.get(str(finding.dedupe_key))
                FindingRepo(db).mark_published(finding, comment_id)
            for message in review.errors:
                context.errors.note("review", message)

            if context.check_run_id:
                checks.complete(context.check_run_id, context.analysis, published)

    _optional("publish", context.errors, None, publish, pr_analysis_id=str(context.analysis.id))
    db.commit()


def _mark_check_failed(context: _PRContext, error: CodeLensError) -> None:
    """Conclude a started check run as ``neutral`` after the analysis failed.

    A CodeLens outage must never be the reason somebody cannot merge, and a check left in
    ``in_progress`` forever is exactly that. Best effort: if GitHub is the thing that broke,
    this will fail too, and that is fine.
    """
    check_run_id = context.analysis.check_run_id or context.check_run_id
    if not check_run_id:
        return
    try:
        from app.services.github import CheckRunPublisher, get_app_auth

        installation = getattr(context.repository, "installation", None)
        installation_id = getattr(installation, "installation_id", None)
        if not installation_id:
            return
        with get_app_auth().installation_client(int(installation_id)) as client:
            CheckRunPublisher(client, context.repository).fail(int(check_run_id), error.message)
    except Exception:  # noqa: BLE001 - a failed analysis must not fail twice
        logger.warning("pr_analysis.check_run_fail_failed", exc_info=True)


def _complete(db: Session, context: _PRContext, started: float) -> PRAnalysis:
    """Write the finished analysis row: counters, risk, cost and duration."""
    signals = context.signals or AnalysisSignals()
    breakdown = context.breakdown
    impact = context.impact
    diff = context.diff

    payload = signals.to_dict()
    payload["stage_errors"] = context.errors.as_payload()
    if context.static is not None:
        payload["static_analysis"] = context.static.summary()
    if context.tests is not None:
        payload["tests"] = context.tests.to_dict()

    published = [
        finding for finding in context.stored if finding.status is not FindingStatus.SUPPRESSED
    ]
    analysis = PRAnalysisRepo(db).complete(
        context.analysis,
        risk_score=breakdown.total if breakdown else None,
        risk_level=breakdown.level if breakdown else None,
        risk_breakdown=breakdown.model_dump(mode="json") if breakdown else {},
        ml_defect_probability=context.ml_probability,
        blast_radius=signals.blast_radius,
        files_changed=signals.files_changed,
        symbols_changed=signals.symbols_changed,
        symbols_affected=signals.symbols_affected,
        apis_affected=signals.apis_affected,
        tests_affected=signals.tests_affected,
        findings_count=len(context.stored),
        published_findings_count=len(published),
        summary_markdown=context.summary_markdown,
        impact_graph=impact.to_graph_payload() if impact else {},
        signals=payload,
        llm_model=context.llm_model,
        llm_tokens_in=context.llm_tokens_in,
        llm_tokens_out=context.llm_tokens_out,
        llm_cost_usd=context.llm_cost_usd,
        duration_ms=int((time.perf_counter() - started) * 1000),
        check_run_id=context.check_run_id or context.analysis.check_run_id,
    )
    db.commit()
    logger.info(
        "pr_analysis.completed",
        pr_analysis_id=str(analysis.id),
        repository_id=str(context.repository.id),
        number=context.pull_request.number,
        risk_score=analysis.risk_score,
        findings=analysis.findings_count,
        published=analysis.published_findings_count,
        posted_comments=context.published,
        files_changed=len(diff.changed_files) if diff else 0,
        degraded_stages=sorted(context.errors.entries),
        duration_ms=analysis.duration_ms,
    )
    return analysis
