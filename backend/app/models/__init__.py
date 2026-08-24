"""SQLAlchemy model layer for CodeLens AI.

Importing this package is what registers every mapped class with
``Base.registry``.  Alembic's ``env.py``, ``app.core.db`` and the workers all
rely on that side effect, so the imports below are deliberately eager and
deliberately ordered: enums first, then the declarative base, then the models in
foreign-key dependency order.  Keeping that order means a module never has to
import a sibling model at runtime — cross-model references are expressed as
string table names in ``ForeignKey`` and as ``TYPE_CHECKING``-only annotations
resolved from the declarative registry.
"""

from __future__ import annotations

# ruff: noqa: I001 - the import order below is dependency order, not alphabetical.

from app.models.enums import (
    RISK_LEVEL_ORDER,
    SEVERITY_ORDER,
    AnalysisStatus,
    ChangeType,
    FindingCategory,
    FindingSource,
    FindingStatus,
    JobStatus,
    JobType,
    Language,
    MessageRole,
    PullRequestStatus,
    RelationshipType,
    RepositoryVersionStatus,
    RiskLevel,
    Severity,
    SymbolType,
    UserRole,
    risk_level_at_least,
    sa_enum,
    severity_at_least,
)

from app.models.base import (
    NAMING_CONVENTION,
    Base,
    CreatedAtMixin,
    ReprMixin,
    TimestampMixin,
    UUIDMixin,
    metadata,
)

from app.models.organization import Organization
from app.models.user import User
from app.models.github_installation import GitHubInstallation
from app.models.risk_profile import RiskProfile
from app.models.repository import Repository
from app.models.repository_version import RepositoryVersion
from app.models.file import File
from app.models.symbol import Symbol
from app.models.relationship import Relationship
from app.models.metrics import FileMetrics, SymbolMetrics
from app.models.pull_request import PullRequest
from app.models.analysis_job import (
    RETRYABLE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    AnalysisJob,
)
from app.models.pr_analysis import PRAnalysis
from app.models.finding import DEDUPE_LINE_BUCKET, Finding
from app.models.webhook_event import WebhookEvent
from app.models.impact_analysis import ImpactAnalysis
from app.models.conversation import Conversation, Message

__all__ = [
    # Declarative base + mixins
    "NAMING_CONVENTION",
    "Base",
    "CreatedAtMixin",
    "ReprMixin",
    "TimestampMixin",
    "UUIDMixin",
    "metadata",
    # Enums
    "AnalysisStatus",
    "ChangeType",
    "FindingCategory",
    "FindingSource",
    "FindingStatus",
    "JobStatus",
    "JobType",
    "Language",
    "MessageRole",
    "PullRequestStatus",
    "RelationshipType",
    "RepositoryVersionStatus",
    "RiskLevel",
    "Severity",
    "SymbolType",
    "UserRole",
    # Enum helpers
    "DEDUPE_LINE_BUCKET",
    "RETRYABLE_JOB_STATUSES",
    "RISK_LEVEL_ORDER",
    "SEVERITY_ORDER",
    "TERMINAL_JOB_STATUSES",
    "risk_level_at_least",
    "sa_enum",
    "severity_at_least",
    # Models, in foreign-key dependency order
    "Organization",
    "User",
    "GitHubInstallation",
    "RiskProfile",
    "Repository",
    "RepositoryVersion",
    "File",
    "Symbol",
    "Relationship",
    "SymbolMetrics",
    "FileMetrics",
    "PullRequest",
    "AnalysisJob",
    "PRAnalysis",
    "Finding",
    "WebhookEvent",
    "ImpactAnalysis",
    "Conversation",
    "Message",
]
