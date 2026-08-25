"""The CodeLens data-access layer -- one class per aggregate.

**Naming.** "Repository" here is the *data-access pattern*, not a Git
repository.  Git repositories are the :class:`~app.models.repository.Repository`
model, served by :class:`~app.repositories.repository.RepositoryRepo`.  Every
class in this package is a ``*Repo`` that wraps a
:class:`~sqlalchemy.orm.Session` and owns the SQL for one aggregate.

**Contract.** Nothing here commits.  Writes ``flush()`` so ids and defaults
materialise inside the caller's transaction; committing is the job of whoever
opened the session -- :func:`app.core.db.get_db` for HTTP requests,
:func:`app.core.db.session_scope` for Celery workers.  That is what lets a
service compose several of these into one atomic unit of work.

**Tenant isolation.** Every repository-scoped lookup takes an explicit
``organization_id`` and filters on it, and reports a foreign tenant's row as
*absent* rather than *forbidden*, so ids cannot be probed (ADR-0014).

Typical use::

    from app.repositories import RepositoryRepo, VersionRepo

    repository = RepositoryRepo(db).get_or_404_for_org(repository_id, org_id)
    baseline = VersionRepo(db).baseline(repository.id)
"""

# ruff: noqa: RUF022 - __all__ below is grouped by role and listed in dependency
# order, matching app/models/__init__.py; alphabetising it would hide that structure.

from __future__ import annotations

from app.repositories.base import (
    DEFAULT_BULK_CHUNK_SIZE,
    LIKE_ESCAPE_CHAR,
    MAX_STORED_ERROR_LENGTH,
    BaseRepo,
    FilterSpec,
    ModelT,
    OrderSpec,
    chunked,
    escape_like,
    redact_error,
)
from app.repositories.conversation import ConversationRepo
from app.repositories.file import FileRepo
from app.repositories.finding import FindingRepo
from app.repositories.impact import ImpactRepo
from app.repositories.installation import (
    InstallationRepo,
    as_mapping,
    parse_github_timestamp,
)
from app.repositories.job import DEFAULT_LOCK_TTL_SECONDS, JobRepo
from app.repositories.metrics import DEFAULT_HIGH_COMPLEXITY, HotspotRow, MetricsRepo
from app.repositories.organization import OrganizationRepo, slugify
from app.repositories.pr_analysis import PRAnalysisRepo
from app.repositories.pull_request import PullRequestRepo
from app.repositories.relationship import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_NODE_LIMIT,
    MAX_NODE_LIMIT,
    MAX_TRAVERSAL_DEPTH,
    EdgeRow,
    RelationshipRepo,
    TraversalRow,
)
from app.repositories.repository import RepositoryRepo
from app.repositories.risk_profile import RiskProfileRepo
from app.repositories.symbol import NODE_ID_SEPARATOR, SymbolRepo, symbol_node_id
from app.repositories.user import UserRepo
from app.repositories.version import DEFAULT_VERSIONS_KEPT, VersionRepo
from app.repositories.webhook_event import WebhookEventRepo

__all__ = [
    # Base plumbing
    "DEFAULT_BULK_CHUNK_SIZE",
    "LIKE_ESCAPE_CHAR",
    "MAX_STORED_ERROR_LENGTH",
    "BaseRepo",
    "FilterSpec",
    "ModelT",
    "OrderSpec",
    "chunked",
    "escape_like",
    "redact_error",
    # Data-access repositories, in dependency order
    "OrganizationRepo",
    "UserRepo",
    "InstallationRepo",
    "RepositoryRepo",
    "VersionRepo",
    "FileRepo",
    "SymbolRepo",
    "RelationshipRepo",
    "MetricsRepo",
    "PullRequestRepo",
    "PRAnalysisRepo",
    "FindingRepo",
    "JobRepo",
    "WebhookEventRepo",
    "ConversationRepo",
    "ImpactRepo",
    "RiskProfileRepo",
    # Row shapes returned by the non-ORM queries
    "EdgeRow",
    "HotspotRow",
    "TraversalRow",
    # Shared helpers and tuning constants
    "DEFAULT_HIGH_COMPLEXITY",
    "DEFAULT_LOCK_TTL_SECONDS",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_NODE_LIMIT",
    "DEFAULT_VERSIONS_KEPT",
    "MAX_NODE_LIMIT",
    "MAX_TRAVERSAL_DEPTH",
    "NODE_ID_SEPARATOR",
    "as_mapping",
    "parse_github_timestamp",
    "slugify",
    "symbol_node_id",
]
