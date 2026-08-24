"""Every enumeration persisted by CodeLens, plus the SQLAlchemy adapter.

All enums are ``str`` enums so that they serialise straight to JSON and compare
equal to their wire value.  They are stored in PostgreSQL as ``VARCHAR(48)``
(never a native PG ``ENUM`` type) via :func:`sa_enum`, which keeps Alembic free
of enum-type lifecycle management and stores the lowercase *values* rather than
the uppercase member names.
"""

from __future__ import annotations

from enum import Enum
from typing import TypeVar

import sqlalchemy as sa

__all__ = [
    "RISK_LEVEL_ORDER",
    "SEVERITY_ORDER",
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
    "risk_level_at_least",
    "sa_enum",
    "severity_at_least",
]


class UserRole(str, Enum):
    """Role of a user inside their organization."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Language(str, Enum):
    """Source languages the analyzer can detect (a superset of what it parses)."""

    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    TSX = "tsx"
    JSX = "jsx"
    JSON = "json"
    YAML = "yaml"
    MARKDOWN = "markdown"
    HTML = "html"
    CSS = "css"
    SHELL = "shell"
    SQL = "sql"
    UNKNOWN = "unknown"


class SymbolType(str, Enum):
    """Normalised kind of a code symbol across all supported languages."""

    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    INTERFACE = "interface"
    VARIABLE = "variable"
    CONSTANT = "constant"
    MODULE = "module"
    PROPERTY = "property"
    TYPE_ALIAS = "type_alias"
    ENUM = "enum"
    API_ENDPOINT = "api_endpoint"


class RelationshipType(str, Enum):
    """Edge kind in the repository dependency graph."""

    IMPORTS = "imports"
    CALLS = "calls"
    EXTENDS = "extends"
    IMPLEMENTS = "implements"
    DEFINES = "defines"
    EXPOSES = "exposes"
    USES = "uses"
    TESTS = "tests"


class RepositoryVersionStatus(str, Enum):
    """Indexing lifecycle of a single commit snapshot of a repository."""

    PENDING = "pending"
    INDEXING = "indexing"
    INDEXED = "indexed"
    FAILED = "failed"


class JobType(str, Enum):
    """Kind of background analysis job."""

    REPOSITORY_INDEX = "repository_index"
    PULL_REQUEST_ANALYSIS = "pull_request_analysis"


class JobStatus(str, Enum):
    """State-machine states of an :class:`~app.models.analysis_job.AnalysisJob`.

    The non-terminal states double as pipeline stage markers so the SSE progress
    endpoint can report where a job currently is.
    """

    QUEUED = "queued"
    CLONING = "cloning"
    DIFFING = "diffing"
    PARSING = "parsing"
    GRAPH_BUILDING = "graph_building"
    INDEXING = "indexing"
    STATIC_ANALYSIS = "static_analysis"
    RISK_ANALYSIS = "risk_analysis"
    AI_REASONING = "ai_reasoning"
    PUBLISHING = "publishing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"


class PullRequestStatus(str, Enum):
    """GitHub pull-request state, with ``merged`` split out from ``closed``."""

    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class AnalysisStatus(str, Enum):
    """Lifecycle of a single PR analysis run."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class Severity(str, Enum):
    """Severity of a finding, ordered by :data:`SEVERITY_ORDER`."""

    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class RiskLevel(str, Enum):
    """Bucketed risk score: 0-30 low, 31-60 medium, 61-80 high, 81-100 critical."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FindingCategory(str, Enum):
    """What kind of problem a finding describes."""

    BREAKING_CHANGE = "breaking_change"
    MISSING_TEST = "missing_test"
    DEPENDENCY_RISK = "dependency_risk"
    COMPLEXITY = "complexity"
    SECURITY = "security"
    LINT = "lint"
    TYPE_ERROR = "type_error"
    PERFORMANCE = "performance"
    ARCHITECTURE = "architecture"
    DOCUMENTATION = "documentation"
    DUPLICATION = "duplication"
    VULNERABLE_DEPENDENCY = "vulnerable_dependency"
    OTHER = "other"


class FindingSource(str, Enum):
    """Which subsystem produced a finding."""

    GRAPH_ANALYSIS = "graph_analysis"
    STATIC_ANALYSIS = "static_analysis"
    TEST_ANALYSIS = "test_analysis"
    RISK_ENGINE = "risk_engine"
    LLM = "llm"
    ML = "ml"


class FindingStatus(str, Enum):
    """Publication lifecycle of a finding."""

    PENDING = "pending"
    PUBLISHED = "published"
    SUPPRESSED = "suppressed"
    RESOLVED = "resolved"


class ChangeType(str, Enum):
    """How a file or symbol changed between two commits."""

    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class MessageRole(str, Enum):
    """Author role of a message in an assistant conversation."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


_EnumT = TypeVar("_EnumT", bound=Enum)


def sa_enum(enum_cls: type[_EnumT]) -> sa.Enum:
    """Build the SQLAlchemy column type used for **every** enum column.

    ``native_enum=False`` stores the enum as ``VARCHAR(48)`` with no PostgreSQL
    ``CREATE TYPE`` involved, and ``values_callable`` makes the persisted text
    the member *value* (``"breaking_change"``) instead of the member *name*
    (``"BREAKING_CHANGE"``).

    Args:
        enum_cls: The ``enum.Enum`` subclass to persist.

    Returns:
        A fresh :class:`sqlalchemy.Enum` instance; call it once per column.

    """
    return sa.Enum(
        enum_cls,
        native_enum=False,
        length=48,
        validate_strings=True,
        values_callable=lambda e: [m.value for m in e],
    )


#: Total order over :class:`Severity`, lowest first.
SEVERITY_ORDER: dict[Severity, int] = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}

#: Total order over :class:`RiskLevel`, lowest first.
RISK_LEVEL_ORDER: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}


def severity_at_least(a: Severity | str, b: Severity | str) -> bool:
    """Return ``True`` when severity ``a`` is at least as severe as ``b``.

    Both arguments accept either a :class:`Severity` member or its string value,
    which lets callers pass ``settings.min_severity_to_publish`` directly.

    Args:
        a: Severity under test.
        b: Threshold severity.

    Returns:
        ``True`` if ``a >= b`` in the :data:`SEVERITY_ORDER` ranking.

    Raises:
        ValueError: If either argument is not a valid severity.

    """
    return SEVERITY_ORDER[Severity(a)] >= SEVERITY_ORDER[Severity(b)]


def risk_level_at_least(a: RiskLevel | str, b: RiskLevel | str) -> bool:
    """Return ``True`` when risk level ``a`` is at least as risky as ``b``.

    Args:
        a: Risk level under test.
        b: Threshold risk level.

    Returns:
        ``True`` if ``a >= b`` in the :data:`RISK_LEVEL_ORDER` ranking.

    Raises:
        ValueError: If either argument is not a valid risk level.

    """
    return RISK_LEVEL_ORDER[RiskLevel(a)] >= RISK_LEVEL_ORDER[RiskLevel(b)]
