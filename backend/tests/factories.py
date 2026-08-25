"""Model builders for the test suite.

One ``make_*`` function per table. Each takes the test's :class:`~sqlalchemy.orm.Session`
as its first positional argument, fills every ``NOT NULL`` column with a sane default,
``flush()``es so the row's id and server defaults materialise, and returns the persisted
model. Nothing here commits — the session fixture owns the transaction and rolls it back.

Three rules make these safe to call repeatedly inside one test:

* **Unique natural keys per call.** Emails, slugs, ``full_name``s, GitHub numeric ids,
  commit SHAs and PR numbers are all drawn from a process-wide counter, so
  ``make_repository(db, organization=org)`` twice never trips
  ``uq_repositories_organization_id_github_repo_id``.
* **Real enum members**, imported from ``app.models.enums`` — never bare strings, which
  would pass ``sa_enum(...)``'s ``validate_strings`` check only by accident.
* **Explicit over clever.** These are plain functions, not ``factory_boy`` factories
  (``factory-boy`` is not in ``requirements-dev.txt``): what a test gets is exactly what
  it reads here, with no meta-class indirection in between.

Passwords are hashed with the real :func:`app.core.security.hash_password`, so a factory
user can genuinely sign in through ``POST /auth/login``. bcrypt at cost 12 costs roughly
300 ms per call, so the hash of :data:`DEFAULT_PASSWORD` is computed **once** per process
and reused; pass ``password=`` only when a test needs a different one.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models import (
    AnalysisJob,
    AnalysisStatus,
    Conversation,
    File,
    FileMetrics,
    Finding,
    FindingCategory,
    FindingSource,
    FindingStatus,
    GitHubInstallation,
    ImpactAnalysis,
    JobStatus,
    JobType,
    Language,
    Message,
    MessageRole,
    Organization,
    PRAnalysis,
    PullRequest,
    PullRequestStatus,
    Relationship,
    RelationshipType,
    Repository,
    RepositoryVersion,
    RepositoryVersionStatus,
    RiskLevel,
    RiskProfile,
    Severity,
    Symbol,
    SymbolMetrics,
    SymbolType,
    User,
    UserRole,
    WebhookEvent,
)
from app.workers.idempotency import build_idempotency_key

__all__ = [
    "DEFAULT_PASSWORD",
    "default_password_hash",
    "fake_sha",
    "make_analysis_job",
    "make_conversation",
    "make_file",
    "make_file_metrics",
    "make_finding",
    "make_impact_analysis",
    "make_installation",
    "make_message",
    "make_organization",
    "make_pr_analysis",
    "make_pull_request",
    "make_relationship",
    "make_repository",
    "make_repository_version",
    "make_risk_profile",
    "make_symbol",
    "make_symbol_metrics",
    "make_user",
    "make_webhook_event",
    "next_seq",
    "unique",
]

#: The password every factory user is created with, and the one ``auth_headers``-style
#: fixtures assume when they sign a user in through the real login endpoint.
DEFAULT_PASSWORD = "test-password-123"

#: Monotonic sequence shared by every builder, so two calls in one test never collide.
_SEQUENCE = itertools.count(1)

_DEFAULT_PASSWORD_HASH: str | None = None


def next_seq() -> int:
    """Return the next value of the process-wide uniqueness counter."""
    return next(_SEQUENCE)


def unique(prefix: str) -> str:
    """Return ``<prefix>-<n>`` using the shared counter.

    Args:
        prefix: Human-readable stem, e.g. ``"acme"`` or ``"user"``.

    Returns:
        A string that has not been returned before in this process.
    """
    return f"{prefix}-{next_seq()}"


def fake_sha(seed: int | None = None) -> str:
    """Return a plausible 40-character lowercase hex commit SHA.

    Args:
        seed: Optional value mixed into the digest so a test can reproduce a SHA.
            ``None`` draws from the shared counter.

    Returns:
        Exactly 40 hex characters, which is what ``String(40)`` columns expect.
    """
    value = next_seq() if seed is None else seed
    return f"{value:040x}"[-40:]


def default_password_hash() -> str:
    """Return the bcrypt hash of :data:`DEFAULT_PASSWORD`, computed once per process.

    bcrypt at cost 12 takes roughly 300 ms; a suite that hashes it per fixture would
    spend most of its wall clock inside ``bcrypt``.
    """
    global _DEFAULT_PASSWORD_HASH
    if _DEFAULT_PASSWORD_HASH is None:
        _DEFAULT_PASSWORD_HASH = hash_password(DEFAULT_PASSWORD)
    return _DEFAULT_PASSWORD_HASH


def _persist(db: Session, instance: Any) -> Any:
    """Add ``instance`` to the session and flush so its id and defaults exist."""
    db.add(instance)
    db.flush()
    return instance


# ====================================================================== tenancy ==


def make_organization(
    db: Session,
    *,
    name: str | None = None,
    slug: str | None = None,
    github_login: str | None = None,
    plan: str = "free",
    settings: dict[str, Any] | None = None,
) -> Organization:
    """Create an organization — the tenant every other row hangs off.

    Args:
        db: The test session.
        name: Display name. Defaults to a unique ``"Org N"``.
        slug: URL slug. Defaults to a unique ``"org-n"``.
        github_login: Linked GitHub account login. ``None`` leaves it unlinked;
            the column is unique, so pass a distinct value per organization.
        plan: Billing plan identifier.
        settings: Initial settings blob.

    Returns:
        The flushed organization.
    """
    seq = next_seq()
    return _persist(
        db,
        Organization(
            name=name or f"Org {seq}",
            slug=slug or f"org-{seq}",
            github_login=github_login,
            plan=plan,
            settings=dict(settings or {}),
        ),
    )


def make_user(
    db: Session,
    *,
    organization: Organization,
    email: str | None = None,
    password: str | None = None,
    full_name: str | None = None,
    role: UserRole = UserRole.MEMBER,
    is_active: bool = True,
    github_user_id: int | None = None,
    github_login: str | None = None,
    avatar_url: str | None = None,
    last_login_at: datetime | None = None,
) -> User:
    """Create a user inside ``organization``.

    Args:
        db: The test session.
        organization: The tenant the user belongs to.
        email: Login email. Defaults to a unique ``user-n@example.com``.
            ``.test`` / ``.invalid`` / ``.localhost`` domains are rejected by
            ``EmailStr`` (email-validator calls them special-use), and a user row
            carrying one makes ``GET /auth/me`` fail its response-model validation
            with a 500 — so factory emails always use ``example.com``.
        password: Plaintext password. ``None`` uses :data:`DEFAULT_PASSWORD` and its
            cached hash; any other value is hashed on the spot (slow, ~300 ms).
        full_name: Display name.
        role: Role inside the organization. Defaults to the *least* privileged
            (``MEMBER``) so authorization failures show up rather than being masked.
        is_active: Whether the account may sign in.
        github_user_id: GitHub numeric user id (unique column — leave ``None`` unless
            the test needs it).
        github_login: GitHub login handle.
        avatar_url: Avatar URL.
        last_login_at: Timestamp of the previous sign-in.

    Returns:
        The flushed user, with a real bcrypt hash in ``hashed_password``.
    """
    seq = next_seq()
    hashed = default_password_hash() if password is None else hash_password(password)
    return _persist(
        db,
        User(
            organization_id=organization.id,
            email=email or f"user-{seq}@example.com",
            hashed_password=hashed,
            full_name=full_name if full_name is not None else f"Test User {seq}",
            role=role,
            is_active=is_active,
            github_user_id=github_user_id,
            github_login=github_login,
            avatar_url=avatar_url,
            last_login_at=last_login_at,
        ),
    )


def make_installation(
    db: Session,
    *,
    organization: Organization,
    installation_id: int | None = None,
    account_login: str | None = None,
    account_id: int | None = None,
    account_type: str = "Organization",
    target_type: str = "Organization",
    permissions: dict[str, Any] | None = None,
    events: list[Any] | None = None,
    repository_selection: str = "all",
    suspended_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> GitHubInstallation:
    """Create a GitHub App installation record for ``organization``.

    Args:
        db: The test session.
        organization: Owning tenant.
        installation_id: GitHub's numeric installation id. Unique per organization.
        account_login: The account the App is installed on.
        account_id: GitHub's numeric account id.
        account_type: ``"Organization"`` or ``"User"``.
        target_type: Installation target type.
        permissions: Granted permissions, e.g. ``{"contents": "read"}``.
        events: Subscribed webhook events.
        repository_selection: ``"all"`` or ``"selected"``.
        suspended_at: When the installation was suspended, if it was.
        deleted_at: When the installation was removed, if it was.

    Returns:
        The flushed installation.
    """
    seq = next_seq()
    return _persist(
        db,
        GitHubInstallation(
            organization_id=organization.id,
            installation_id=installation_id if installation_id is not None else 100_000 + seq,
            account_login=account_login or f"acct-{seq}",
            account_id=account_id if account_id is not None else 200_000 + seq,
            account_type=account_type,
            target_type=target_type,
            permissions=dict(
                permissions or {"contents": "read", "pull_requests": "write", "checks": "write"}
            ),
            events=list(events or ["pull_request", "push"]),
            repository_selection=repository_selection,
            suspended_at=suspended_at,
            deleted_at=deleted_at,
        ),
    )


# =================================================================== repository ==


def make_repository(
    db: Session,
    *,
    organization: Organization,
    installation: GitHubInstallation | None = None,
    full_name: str | None = None,
    github_repo_id: int | None = None,
    default_branch: str = "main",
    is_private: bool = False,
    primary_language: str | None = "python",
    is_active: bool = True,
    analysis_enabled: bool = True,
    last_indexed_at: datetime | None = None,
    last_indexed_sha: str | None = None,
    risk_profile: RiskProfile | None = None,
    settings: dict[str, Any] | None = None,
) -> Repository:
    """Create a connected Git repository owned by ``organization``.

    Args:
        db: The test session.
        organization: Owning tenant — this is what tenancy tests key off.
        installation: The installation granting access, or ``None`` for a repository
            connected from a public clone URL.
        full_name: ``owner/name``. Defaults to a unique ``"octo-org/repo-n"``.
            ``owner``, ``name``, ``clone_url`` and ``html_url`` are derived from it.
        github_repo_id: GitHub's numeric repository id; unique within the organization.
        default_branch: Default branch name.
        is_private: Whether the repository is private on GitHub.
        primary_language: Detected primary language.
        is_active: Whether the repository is connected.
        analysis_enabled: Whether webhooks trigger analysis.
        last_indexed_at: Timestamp of the last successful index.
        last_indexed_sha: Commit of the last successful index.
        risk_profile: Optional risk profile override.
        settings: Per-repository settings blob.

    Returns:
        The flushed repository.
    """
    seq = next_seq()
    resolved_full_name = full_name or f"octo-org/repo-{seq}"
    owner, _, name = resolved_full_name.partition("/")
    return _persist(
        db,
        Repository(
            organization_id=organization.id,
            installation_id=installation.id if installation is not None else None,
            github_repo_id=github_repo_id if github_repo_id is not None else 300_000 + seq,
            full_name=resolved_full_name,
            name=name or resolved_full_name,
            owner=owner or "octo-org",
            default_branch=default_branch,
            is_private=is_private,
            clone_url=f"https://github.com/{resolved_full_name}.git",
            html_url=f"https://github.com/{resolved_full_name}",
            primary_language=primary_language,
            is_active=is_active,
            analysis_enabled=analysis_enabled,
            last_indexed_at=last_indexed_at,
            last_indexed_sha=last_indexed_sha,
            risk_profile_id=risk_profile.id if risk_profile is not None else None,
            settings=dict(settings or {}),
        ),
    )


def make_repository_version(
    db: Session,
    *,
    repository: Repository,
    commit_sha: str | None = None,
    branch: str | None = "main",
    status: RepositoryVersionStatus = RepositoryVersionStatus.INDEXED,
    is_baseline: bool = True,
    parent_version: RepositoryVersion | None = None,
    file_count: int = 0,
    symbol_count: int = 0,
    relationship_count: int = 0,
    indexed_at: datetime | None = None,
    duration_ms: int | None = 1234,
    error: str | None = None,
) -> RepositoryVersion:
    """Create an indexed snapshot of ``repository`` at one commit.

    Defaults to an ``INDEXED`` baseline, which is what most read endpoints look for.

    Args:
        db: The test session.
        repository: The repository this snapshot belongs to.
        commit_sha: 40-hex commit SHA; unique per repository.
        branch: Branch the snapshot was taken from.
        status: Indexing lifecycle state.
        is_baseline: Whether this is the default-branch baseline PRs compare against.
        parent_version: Baseline this snapshot was derived from.
        file_count: Denormalised file count.
        symbol_count: Denormalised symbol count.
        relationship_count: Denormalised edge count.
        indexed_at: Completion timestamp; defaults to "now" for an ``INDEXED`` version.
        duration_ms: Wall-clock indexing duration.
        error: Failure message, for a ``FAILED`` version.

    Returns:
        The flushed version.
    """
    resolved_indexed_at = indexed_at
    if resolved_indexed_at is None and status is RepositoryVersionStatus.INDEXED:
        resolved_indexed_at = datetime.now(UTC)
    return _persist(
        db,
        RepositoryVersion(
            repository_id=repository.id,
            commit_sha=commit_sha or fake_sha(),
            branch=branch,
            status=status,
            is_baseline=is_baseline,
            parent_version_id=parent_version.id if parent_version is not None else None,
            file_count=file_count,
            symbol_count=symbol_count,
            relationship_count=relationship_count,
            indexed_at=resolved_indexed_at,
            duration_ms=duration_ms,
            error=error,
        ),
    )


# ========================================================================= code ==


def make_file(
    db: Session,
    *,
    version: RepositoryVersion,
    path: str | None = None,
    language: Language = Language.PYTHON,
    content_hash: str | None = None,
    size_bytes: int = 2048,
    loc: int = 80,
    is_test: bool = False,
    is_generated: bool = False,
    is_vendored: bool = False,
) -> File:
    """Create a source file inside ``version``.

    Args:
        db: The test session.
        version: The snapshot the file belongs to.
        path: Repository-relative path; unique per version.
        language: Detected language.
        content_hash: sha256 of the contents (64 hex chars).
        size_bytes: File size.
        loc: Lines of code.
        is_test: Whether the file is a test file.
        is_generated: Whether the file is generated.
        is_vendored: Whether the file is vendored.

    Returns:
        The flushed file.
    """
    seq = next_seq()
    return _persist(
        db,
        File(
            repository_version_id=version.id,
            path=path or f"src/module_{seq}.py",
            language=language,
            content_hash=content_hash or f"{seq:064x}"[-64:],
            size_bytes=size_bytes,
            loc=loc,
            is_test=is_test,
            is_generated=is_generated,
            is_vendored=is_vendored,
        ),
    )


def make_symbol(
    db: Session,
    *,
    version: RepositoryVersion,
    file: File,
    name: str | None = None,
    qualified_name: str | None = None,
    type: SymbolType = SymbolType.FUNCTION,
    language: Language = Language.PYTHON,
    signature: str | None = None,
    start_line: int = 10,
    end_line: int = 24,
    start_byte: int = 120,
    end_byte: int = 640,
    parent_symbol: Symbol | None = None,
    docstring: str | None = None,
    is_exported: bool = True,
    is_test: bool = False,
    is_async: bool = False,
    decorators: list[Any] | None = None,
    parameters: list[Any] | None = None,
    return_type: str | None = None,
    body_fingerprint: str | None = None,
) -> Symbol:
    """Create a code symbol inside ``file``.

    Args:
        db: The test session.
        version: The snapshot the symbol belongs to.
        file: The file that defines it (must belong to ``version``).
        name: Bare symbol name; defaults to a unique ``"handler_n"``.
        qualified_name: Fully qualified name; derived from ``file.path`` and ``name``.
        type: Symbol kind.
        language: Source language.
        signature: Rendered signature, used by breaking-change detection.
        start_line: First line.
        end_line: Last line.
        start_byte: Byte offset of the first character.
        end_byte: Byte offset past the last character.
        parent_symbol: Enclosing symbol, for methods and nested definitions.
        docstring: Docstring text.
        is_exported: Whether the symbol is part of the module's public surface.
        is_test: Whether the symbol is a test.
        is_async: Whether the symbol is ``async``.
        decorators: Decorator names.
        parameters: Parameter source texts, e.g. ``["value: int"]`` -- the shape the
            analyzer emits and ``SymbolRead.parameters`` (``list[str]``) reads back.
        return_type: Declared return type.
        body_fingerprint: Hash of the body, used to detect body-only changes.

    Returns:
        The flushed symbol.
    """
    seq = next_seq()
    resolved_name = name or f"handler_{seq}"
    module = file.path.removesuffix(".py").replace("/", ".")
    return _persist(
        db,
        Symbol(
            repository_version_id=version.id,
            file_id=file.id,
            name=resolved_name,
            qualified_name=qualified_name or f"{module}.{resolved_name}",
            type=type,
            language=language,
            signature=signature if signature is not None else f"{resolved_name}(value: int) -> int",
            start_line=start_line,
            end_line=end_line,
            start_byte=start_byte,
            end_byte=end_byte,
            parent_symbol_id=parent_symbol.id if parent_symbol is not None else None,
            docstring=docstring,
            is_exported=is_exported,
            is_test=is_test,
            is_async=is_async,
            decorators=list(decorators or []),
            parameters=list(parameters or ["value: int"]),
            return_type=return_type,
            body_fingerprint=body_fingerprint or f"{seq:064x}"[-64:],
        ),
    )


def make_relationship(
    db: Session,
    *,
    version: RepositoryVersion,
    source_symbol: Symbol,
    target_symbol: Symbol | None = None,
    type: RelationshipType = RelationshipType.CALLS,
    target_name: str | None = None,
    target_module: str | None = None,
    resolved: bool | None = None,
    confidence: float = 1.0,
    source_file: File | None = None,
    target_file: File | None = None,
    line: int | None = 12,
) -> Relationship:
    """Create a dependency-graph edge from ``source_symbol``.

    Args:
        db: The test session.
        version: The snapshot the edge belongs to.
        source_symbol: Edge tail.
        target_symbol: Edge head; ``None`` for an unresolved edge.
        type: Edge kind.
        target_name: Textual target, used when ``target_symbol`` is ``None``.
        target_module: Module the target lives in.
        resolved: Whether the edge points at a known symbol. Derived from
            ``target_symbol`` when omitted.
        confidence: Resolver confidence, ``0..1``.
        source_file: Tail's file; derived from ``source_symbol`` when omitted.
        target_file: Head's file; derived from ``target_symbol`` when omitted.
        line: Line the reference appears on.

    Returns:
        The flushed relationship.
    """
    return _persist(
        db,
        Relationship(
            repository_version_id=version.id,
            source_symbol_id=source_symbol.id,
            target_symbol_id=target_symbol.id if target_symbol is not None else None,
            target_name=(
                target_name
                if target_name is not None
                else (target_symbol.name if target_symbol is not None else "unknown_target")
            ),
            target_module=target_module,
            type=type,
            resolved=resolved if resolved is not None else target_symbol is not None,
            confidence=confidence,
            source_file_id=(source_file.id if source_file is not None else source_symbol.file_id),
            target_file_id=(
                target_file.id
                if target_file is not None
                else (target_symbol.file_id if target_symbol is not None else None)
            ),
            line=line,
        ),
    )


def make_file_metrics(
    db: Session,
    *,
    file: File,
    loc: int = 80,
    complexity: int = 7,
    fan_in: int = 3,
    fan_out: int = 4,
    commit_count: int = 20,
    churn_30d: int = 9,
    churn_90d: int = 25,
    author_count: int = 3,
    last_modified_at: datetime | None = None,
    hotspot_score: float = 42.5,
) -> FileMetrics:
    """Create churn/complexity metrics for ``file`` (what ``/hotspots`` reads).

    Args:
        db: The test session.
        file: The file the metrics describe.
        loc: Lines of code.
        complexity: Aggregate cyclomatic complexity.
        fan_in: Incoming dependency count.
        fan_out: Outgoing dependency count.
        commit_count: Commits touching the file.
        churn_30d: Lines changed in the last 30 days.
        churn_90d: Lines changed in the last 90 days.
        author_count: Distinct authors.
        last_modified_at: Timestamp of the last change; defaults to "now".
        hotspot_score: Combined churn x complexity score.

    Returns:
        The flushed metrics row.
    """
    return _persist(
        db,
        FileMetrics(
            file_id=file.id,
            loc=loc,
            complexity=complexity,
            fan_in=fan_in,
            fan_out=fan_out,
            commit_count=commit_count,
            churn_30d=churn_30d,
            churn_90d=churn_90d,
            author_count=author_count,
            last_modified_at=last_modified_at or datetime.now(UTC),
            hotspot_score=hotspot_score,
        ),
    )


def make_symbol_metrics(
    db: Session,
    *,
    symbol: Symbol,
    cyclomatic_complexity: int = 6,
    cognitive_complexity: int = 8,
    loc: int = 15,
    parameter_count: int = 2,
    max_nesting_depth: int = 3,
    fan_in: int = 2,
    fan_out: int = 3,
    instability: float = 0.6,
    maintainability_index: float = 71.0,
) -> SymbolMetrics:
    """Create complexity metrics for ``symbol``.

    Args:
        db: The test session.
        symbol: The symbol the metrics describe.
        cyclomatic_complexity: McCabe complexity.
        cognitive_complexity: Cognitive complexity.
        loc: Lines of code in the body.
        parameter_count: Number of parameters.
        max_nesting_depth: Deepest nesting level.
        fan_in: Callers.
        fan_out: Callees.
        instability: ``fan_out / (fan_in + fan_out)``.
        maintainability_index: Maintainability index, ``0..100``.

    Returns:
        The flushed metrics row.
    """
    return _persist(
        db,
        SymbolMetrics(
            symbol_id=symbol.id,
            cyclomatic_complexity=cyclomatic_complexity,
            cognitive_complexity=cognitive_complexity,
            loc=loc,
            parameter_count=parameter_count,
            max_nesting_depth=max_nesting_depth,
            fan_in=fan_in,
            fan_out=fan_out,
            instability=instability,
            maintainability_index=maintainability_index,
        ),
    )


# ================================================================ pull requests ==


def make_pull_request(
    db: Session,
    *,
    repository: Repository,
    number: int | None = None,
    github_pr_id: int | None = None,
    title: str | None = None,
    body: str | None = "Adds a thing and changes another.",
    author_login: str = "octocat",
    base_ref: str = "main",
    head_ref: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    status: PullRequestStatus = PullRequestStatus.OPEN,
    is_draft: bool = False,
    additions: int = 42,
    deletions: int = 7,
    changed_files: int = 3,
    opened_at: datetime | None = None,
    closed_at: datetime | None = None,
    merged_at: datetime | None = None,
) -> PullRequest:
    """Create a pull request on ``repository``.

    Args:
        db: The test session.
        repository: The repository the PR targets.
        number: PR number; unique per repository.
        github_pr_id: GitHub's numeric PR id; unique per repository.
        title: PR title.
        body: PR description.
        author_login: GitHub login of the author.
        base_ref: Base branch.
        head_ref: Head branch; defaults to a unique ``"feature/branch-n"``.
        base_sha: Base commit SHA (40 hex).
        head_sha: Head commit SHA (40 hex).
        status: ``OPEN``, ``CLOSED`` or ``MERGED``.
        is_draft: Whether the PR is a draft.
        additions: Lines added.
        deletions: Lines removed.
        changed_files: Files touched.
        opened_at: GitHub's own "opened" timestamp; defaults to an hour ago.
        closed_at: When the PR closed.
        merged_at: When the PR merged.

    Returns:
        The flushed pull request.
    """
    seq = next_seq()
    resolved_number = number if number is not None else seq
    return _persist(
        db,
        PullRequest(
            repository_id=repository.id,
            github_pr_id=github_pr_id if github_pr_id is not None else 400_000 + seq,
            number=resolved_number,
            title=title or f"Refactor the widget pipeline ({seq})",
            body=body,
            author_login=author_login,
            author_avatar_url=f"https://avatars.example.test/{author_login}.png",
            base_ref=base_ref,
            head_ref=head_ref or f"feature/branch-{seq}",
            base_sha=base_sha or fake_sha(),
            head_sha=head_sha or fake_sha(),
            status=status,
            is_draft=is_draft,
            additions=additions,
            deletions=deletions,
            changed_files=changed_files,
            html_url=f"{repository.html_url}/pull/{resolved_number}",
            opened_at=opened_at or datetime.now(UTC) - timedelta(hours=1),
            closed_at=closed_at,
            merged_at=merged_at,
        ),
    )


def make_pr_analysis(
    db: Session,
    *,
    pull_request: PullRequest,
    repository: Repository | None = None,
    analysis_job: AnalysisJob | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    status: AnalysisStatus = AnalysisStatus.COMPLETED,
    risk_score: float | None = 62.5,
    risk_level: RiskLevel | None = RiskLevel.HIGH,
    risk_breakdown: dict[str, Any] | None = None,
    blast_radius: int = 12,
    files_changed: int = 3,
    symbols_changed: int = 5,
    symbols_affected: int = 12,
    apis_affected: int = 1,
    tests_affected: int = 2,
    findings_count: int = 0,
    published_findings_count: int = 0,
    summary_markdown: str | None = "## CodeLens AI\n\nOne breaking change detected.",
    signals: dict[str, Any] | None = None,
    llm_model: str | None = "mock",
    duration_ms: int | None = 4200,
    completed_at: datetime | None = None,
) -> PRAnalysis:
    """Create one analysis run of ``pull_request``.

    Args:
        db: The test session.
        pull_request: The PR that was analysed.
        repository: Owning repository; taken from ``pull_request`` when omitted.
        analysis_job: The job that produced this run.
        base_sha: Baseline commit; taken from ``pull_request`` when omitted.
        head_sha: Head commit; taken from ``pull_request`` when omitted.
        status: Run lifecycle state.
        risk_score: Composite risk, ``0..100``.
        risk_level: Bucketed risk level.
        risk_breakdown: Per-factor contributions.
        blast_radius: Number of symbols reachable from the change.
        files_changed: Files touched.
        symbols_changed: Symbols touched.
        symbols_affected: Symbols downstream of the change.
        apis_affected: Public API symbols affected.
        tests_affected: Tests covering affected symbols.
        findings_count: Findings produced.
        published_findings_count: Findings actually posted to GitHub.
        summary_markdown: The rendered PR summary.
        signals: Raw signal blob, e.g. ``{"tools_skipped": [...]}``.
        llm_model: Model that produced the reasoning.
        duration_ms: Wall-clock duration.
        completed_at: Completion timestamp; defaults to "now" when completed.

    Returns:
        The flushed analysis.
    """
    resolved_completed_at = completed_at
    if resolved_completed_at is None and status is AnalysisStatus.COMPLETED:
        resolved_completed_at = datetime.now(UTC)
    return _persist(
        db,
        PRAnalysis(
            pull_request_id=pull_request.id,
            repository_id=(repository.id if repository is not None else pull_request.repository_id),
            analysis_job_id=analysis_job.id if analysis_job is not None else None,
            base_sha=base_sha or pull_request.base_sha,
            head_sha=head_sha or pull_request.head_sha,
            status=status,
            risk_score=risk_score,
            risk_level=risk_level,
            risk_breakdown=dict(risk_breakdown or {"blast_radius": 20.0, "missing_tests": 15.0}),
            blast_radius=blast_radius,
            files_changed=files_changed,
            symbols_changed=symbols_changed,
            symbols_affected=symbols_affected,
            apis_affected=apis_affected,
            tests_affected=tests_affected,
            findings_count=findings_count,
            published_findings_count=published_findings_count,
            summary_markdown=summary_markdown,
            impact_graph={},
            signals=dict(signals or {}),
            llm_model=llm_model,
            llm_tokens_in=0,
            llm_tokens_out=0,
            llm_cost_usd=0.0,
            duration_ms=duration_ms,
            completed_at=resolved_completed_at,
        ),
    )


def make_finding(
    db: Session,
    *,
    pr_analysis: PRAnalysis,
    pull_request: PullRequest | None = None,
    repository: Repository | None = None,
    symbol: Symbol | None = None,
    file_path: str = "src/service.py",
    line: int | None = 42,
    end_line: int | None = None,
    severity: Severity = Severity.HIGH,
    confidence: float = 0.9,
    category: FindingCategory = FindingCategory.BREAKING_CHANGE,
    source: FindingSource = FindingSource.GRAPH_ANALYSIS,
    status: FindingStatus = FindingStatus.PENDING,
    title: str | None = None,
    message: str = "The signature changed and two callers were not updated.",
    explanation: str | None = None,
    evidence: list[Any] | None = None,
    suggested_action: str | None = "Update the remaining callers.",
    suggested_tests: list[Any] | None = None,
    rule_id: str | None = None,
    dedupe_key: str | None = None,
    published_at: datetime | None = None,
) -> Finding:
    """Create a finding attached to ``pr_analysis``.

    Args:
        db: The test session.
        pr_analysis: The run that produced it.
        pull_request: The PR; taken from ``pr_analysis`` when omitted.
        repository: The repository; taken from ``pr_analysis`` when omitted.
        symbol: The symbol the finding is about.
        file_path: File the finding points at.
        line: Start line.
        end_line: End line.
        severity: Finding severity.
        confidence: Confidence, ``0..1``.
        category: What kind of problem it describes.
        source: Which subsystem produced it.
        status: Publication lifecycle state.
        title: Short headline; defaults to a unique one.
        message: The body of the finding.
        explanation: Longer reasoning.
        evidence: Structured evidence records.
        suggested_action: Remediation hint.
        suggested_tests: Suggested test names.
        rule_id: Static-analysis rule id.
        dedupe_key: 64-char dedupe key; generated when omitted.
        published_at: When it was posted to GitHub.

    Returns:
        The flushed finding.
    """
    seq = next_seq()
    return _persist(
        db,
        Finding(
            pr_analysis_id=pr_analysis.id,
            pull_request_id=(
                pull_request.id if pull_request is not None else pr_analysis.pull_request_id
            ),
            repository_id=(repository.id if repository is not None else pr_analysis.repository_id),
            symbol_id=symbol.id if symbol is not None else None,
            file_path=file_path,
            line=line,
            end_line=end_line,
            severity=severity,
            confidence=confidence,
            category=category,
            source=source,
            status=status,
            title=title or f"Breaking change in handler_{seq}",
            message=message,
            explanation=explanation,
            evidence=list(evidence or []),
            suggested_action=suggested_action,
            suggested_tests=list(suggested_tests or []),
            rule_id=rule_id,
            dedupe_key=dedupe_key or f"{seq:064x}"[-64:],
            published_at=published_at,
        ),
    )


# ========================================================================= jobs ==


def make_analysis_job(
    db: Session,
    *,
    repository: Repository,
    job_type: JobType = JobType.REPOSITORY_INDEX,
    status: JobStatus = JobStatus.QUEUED,
    commit_sha: str | None = None,
    base_sha: str | None = None,
    pull_request: PullRequest | None = None,
    repository_version: RepositoryVersion | None = None,
    idempotency_key: str | None = None,
    attempt: int = 0,
    max_attempts: int = 3,
    celery_task_id: str | None = None,
    progress: int = 0,
    stage: str | None = None,
    stages: list[Any] | None = None,
    error: str | None = None,
    error_type: str | None = None,
    queued_at: datetime | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    duration_ms: int | None = None,
) -> AnalysisJob:
    """Create a background analysis job for ``repository``.

    ``idempotency_key`` is computed with the **real**
    :func:`app.workers.idempotency.build_idempotency_key`, so a job built here collides
    with ``get_or_create_job`` exactly as a production row would — which is what makes
    "re-requesting the same commit returns the existing job" testable.

    Args:
        db: The test session.
        repository: The repository the job runs against.
        job_type: ``REPOSITORY_INDEX`` or ``PULL_REQUEST_ANALYSIS``.
        status: Job state.
        commit_sha: Head commit; random when omitted (or the PR's head SHA).
        base_sha: Baseline commit, for a PR analysis.
        pull_request: The PR being analysed, for a ``PULL_REQUEST_ANALYSIS`` job.
        repository_version: The snapshot the job produced or targets.
        idempotency_key: Override the derived key (for collision tests).
        attempt: Attempts made so far.
        max_attempts: Retry budget.
        celery_task_id: The dispatched Celery task id.
        progress: Percentage complete, ``0..100``.
        stage: Current pipeline stage name.
        stages: Append-only stage records.
        error: Failure message.
        error_type: Failure class name.
        queued_at: Enqueue timestamp; defaults to "now".
        started_at: Pickup timestamp.
        completed_at: Completion timestamp.
        duration_ms: Wall-clock duration.

    Returns:
        The flushed job.
    """
    resolved_sha = commit_sha or (pull_request.head_sha if pull_request is not None else fake_sha())
    resolved_base = base_sha or (pull_request.base_sha if pull_request is not None else None)
    return _persist(
        db,
        AnalysisJob(
            repository_id=repository.id,
            pull_request_id=pull_request.id if pull_request is not None else None,
            repository_version_id=(
                repository_version.id if repository_version is not None else None
            ),
            job_type=job_type,
            status=status,
            idempotency_key=idempotency_key
            or build_idempotency_key(job_type, repository.id, resolved_sha, resolved_base),
            commit_sha=resolved_sha,
            base_sha=resolved_base,
            attempt=attempt,
            max_attempts=max_attempts,
            celery_task_id=celery_task_id,
            progress=progress,
            stage=stage,
            stages=list(stages or []),
            error=error,
            error_type=error_type,
            queued_at=queued_at or datetime.now(UTC),
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
        ),
    )


def make_webhook_event(
    db: Session,
    *,
    delivery_id: str | None = None,
    event_type: str = "pull_request",
    action: str | None = "opened",
    installation_id: int | None = None,
    repository_full_name: str | None = None,
    payload: dict[str, Any] | None = None,
    processed: bool = False,
    processing_error: str | None = None,
    received_at: datetime | None = None,
    processed_at: datetime | None = None,
) -> WebhookEvent:
    """Create a recorded GitHub webhook delivery.

    Args:
        db: The test session.
        delivery_id: GitHub's ``X-GitHub-Delivery`` id; unique, and what makes
            redelivery idempotent.
        event_type: ``X-GitHub-Event`` value.
        action: The payload's ``action`` field.
        installation_id: GitHub's numeric installation id.
        repository_full_name: ``owner/name`` from the payload.
        payload: The raw delivery body.
        processed: Whether the delivery was handled.
        processing_error: Why handling failed, if it did.
        received_at: Arrival timestamp; defaults to "now".
        processed_at: Completion timestamp.

    Returns:
        The flushed webhook event.
    """
    return _persist(
        db,
        WebhookEvent(
            delivery_id=delivery_id or str(uuid.uuid4()),
            event_type=event_type,
            action=action,
            installation_id=installation_id,
            repository_full_name=repository_full_name,
            payload=dict(payload or {}),
            processed=processed,
            processing_error=processing_error,
            received_at=received_at or datetime.now(UTC),
            processed_at=processed_at,
        ),
    )


# ============================================================ impact / profiles ==


def make_impact_analysis(
    db: Session,
    *,
    repository: Repository,
    repository_version: RepositoryVersion,
    root_symbol: Symbol | None = None,
    root_qualified_name: str | None = None,
    direct_dependents: int = 4,
    indirect_dependents: int = 9,
    max_depth: int = 3,
    files_affected: int = 5,
    apis_affected: int = 1,
    tests_affected: int = 2,
    blast_radius: int = 13,
    risk_level: RiskLevel = RiskLevel.MEDIUM,
    graph: dict[str, Any] | None = None,
) -> ImpactAnalysis:
    """Create a cached blast-radius computation.

    Args:
        db: The test session.
        repository: Owning repository.
        repository_version: The snapshot traversed.
        root_symbol: The symbol the traversal started from.
        root_qualified_name: Its qualified name; derived from ``root_symbol``.
        direct_dependents: Symbols depending on the root directly.
        indirect_dependents: Symbols depending on it transitively.
        max_depth: Deepest level reached.
        files_affected: Distinct files touched.
        apis_affected: Public API symbols touched.
        tests_affected: Tests reached.
        blast_radius: Total affected symbols.
        graph: The serialised subgraph.

    Returns:
        The flushed impact analysis.
    """
    return _persist(
        db,
        ImpactAnalysis(
            repository_id=repository.id,
            repository_version_id=repository_version.id,
            root_symbol_id=root_symbol.id if root_symbol is not None else None,
            root_qualified_name=(
                root_qualified_name
                if root_qualified_name is not None
                else (root_symbol.qualified_name if root_symbol is not None else "pkg.root")
            ),
            direct_dependents=direct_dependents,
            indirect_dependents=indirect_dependents,
            max_depth=max_depth,
            files_affected=files_affected,
            apis_affected=apis_affected,
            tests_affected=tests_affected,
            blast_radius=blast_radius,
            risk_level=risk_level,
            graph=dict(graph or {"nodes": [], "edges": []}),
        ),
    )


def make_risk_profile(
    db: Session,
    *,
    organization: Organization | None = None,
    name: str | None = None,
    is_default: bool = False,
    weights: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> RiskProfile:
    """Create a risk-scoring profile.

    Args:
        db: The test session.
        organization: Owning tenant, or ``None`` for the built-in global profile.
        name: Profile name.
        is_default: Whether it is the default for its scope.
        weights: Per-factor weights.
        thresholds: Score-to-level cut-offs.

    Returns:
        The flushed risk profile.
    """
    return _persist(
        db,
        RiskProfile(
            organization_id=organization.id if organization is not None else None,
            name=name or unique("profile"),
            is_default=is_default,
            weights=dict(weights or {}),
            thresholds=dict(thresholds or {}),
        ),
    )


# ==================================================================== assistant ==


def make_conversation(
    db: Session,
    *,
    repository: Repository,
    user: User | None = None,
    title: str | None = None,
) -> Conversation:
    """Create an assistant conversation scoped to ``repository``.

    ``user`` is nullable on purpose: a conversation can be opened by a webhook-driven
    analysis with no human author, and ``get_conversation_for_user`` scopes by
    organization rather than by user.

    Args:
        db: The test session.
        repository: The repository the conversation is about.
        user: The human who started it, if any.
        title: Conversation title.

    Returns:
        The flushed conversation.
    """
    return _persist(
        db,
        Conversation(
            repository_id=repository.id,
            user_id=user.id if user is not None else None,
            title=title or unique("How does auth work?"),
        ),
    )


def make_message(
    db: Session,
    *,
    conversation: Conversation,
    role: MessageRole = MessageRole.USER,
    content: str = "Where is the token verified?",
    citations: list[Any] | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    model: str | None = None,
) -> Message:
    """Create one turn inside ``conversation``.

    Args:
        db: The test session.
        conversation: The thread the message belongs to.
        role: ``USER``, ``ASSISTANT`` or ``SYSTEM``.
        content: Message text.
        citations: Retrieved chunks cited by an assistant turn.
        tokens_in: Prompt tokens billed.
        tokens_out: Completion tokens billed.
        model: Model that produced an assistant turn.

    Returns:
        The flushed message.
    """
    return _persist(
        db,
        Message(
            conversation_id=conversation.id,
            role=role,
            content=content,
            citations=list(citations or []),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
        ),
    )
