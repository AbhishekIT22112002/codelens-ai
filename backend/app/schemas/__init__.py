"""Pydantic v2 request/response models for the CodeLens API.

Every read model sets ``model_config = ConfigDict(from_attributes=True)`` so it can be
built directly from a SQLAlchemy row, and every field name matches the corresponding
database column exactly — the frontend types in ``frontend/src/types/index.ts`` mirror
these models one-to-one.
"""

from __future__ import annotations

from app.schemas.analysis import (
    AnalyzeRequest,
    JobEvent,
    JobRead,
    PRAnalysisRead,
    RiskBreakdown,
    SignalsRead,
    SignatureChangeRead,
)
from app.schemas.assistant import (
    AssistantRequest,
    AssistantResponse,
    Citation,
    ConversationRead,
    MessageRead,
)
from app.schemas.auth import (
    LoginRequest,
    RegisterRequest,
    TokenResponse,
    validate_password_strength,
)
from app.schemas.common import (
    ErrorDetail,
    ErrorResponse,
    Message,
    Page,
    PaginationParams,
    TimestampedModel,
)
from app.schemas.file import FileContent, FileRead, FileTreeNode
from app.schemas.finding import (
    FindingCreate,
    FindingRead,
    LLMFinding,
    LLMFindingList,
    coerce_category,
    coerce_severity,
)
from app.schemas.github import (
    GitHubRepositorySummary,
    InstallationRead,
    InstallCallbackQuery,
    InstallUrlResponse,
    WebhookAck,
)
from app.schemas.graph import GraphEdgeRead, GraphNodeRead, GraphQuery, GraphResponse
from app.schemas.health import (
    ComponentHealth,
    ComponentStatus,
    HealthResponse,
    ReadinessResponse,
)
from app.schemas.impact import (
    ImpactAnalysisRead,
    ImpactAnalysisRequest,
    ImpactAnalysisResult,
)
from app.schemas.organization import OrganizationRead, OrganizationUpdate
from app.schemas.pull_request import ChangedFileRead, PullRequestDetail, PullRequestRead
from app.schemas.repository import (
    HealthPoint,
    HighRiskModule,
    HotspotRead,
    RepositoryCreate,
    RepositoryDetail,
    RepositoryHealth,
    RepositoryRead,
    RepositoryStats,
    RepositoryUpdate,
)
from app.schemas.search import (
    SearchHit,
    SearchKind,
    SearchMode,
    SearchQuery,
    SearchResponse,
    SemanticSearchRequest,
)
from app.schemas.symbol import (
    EndpointRead,
    SymbolDetail,
    SymbolMetricsRead,
    SymbolQuery,
    SymbolRead,
)
from app.schemas.user import UserRead, UserUpdate
from app.schemas.version import IndexResultRead, RepositoryVersionRead

__all__ = [
    "AnalyzeRequest",
    "AssistantRequest",
    "AssistantResponse",
    "ChangedFileRead",
    "Citation",
    "ComponentHealth",
    "ComponentStatus",
    "ConversationRead",
    "EndpointRead",
    "ErrorDetail",
    "ErrorResponse",
    "FileContent",
    "FileRead",
    "FileTreeNode",
    "FindingCreate",
    "FindingRead",
    "GitHubRepositorySummary",
    "GraphEdgeRead",
    "GraphNodeRead",
    "GraphQuery",
    "GraphResponse",
    "HealthPoint",
    "HealthResponse",
    "HighRiskModule",
    "HotspotRead",
    "ImpactAnalysisRead",
    "ImpactAnalysisRequest",
    "ImpactAnalysisResult",
    "IndexResultRead",
    "InstallCallbackQuery",
    "InstallUrlResponse",
    "InstallationRead",
    "JobEvent",
    "JobRead",
    "LLMFinding",
    "LLMFindingList",
    "LoginRequest",
    "Message",
    "MessageRead",
    "OrganizationRead",
    "OrganizationUpdate",
    "PRAnalysisRead",
    "Page",
    "PaginationParams",
    "PullRequestDetail",
    "PullRequestRead",
    "ReadinessResponse",
    "RegisterRequest",
    "RepositoryCreate",
    "RepositoryDetail",
    "RepositoryHealth",
    "RepositoryRead",
    "RepositoryStats",
    "RepositoryUpdate",
    "RepositoryVersionRead",
    "RiskBreakdown",
    "SearchHit",
    "SearchKind",
    "SearchMode",
    "SearchQuery",
    "SearchResponse",
    "SemanticSearchRequest",
    "SignalsRead",
    "SignatureChangeRead",
    "SymbolDetail",
    "SymbolMetricsRead",
    "SymbolQuery",
    "SymbolRead",
    "TimestampedModel",
    "TokenResponse",
    "UserRead",
    "UserUpdate",
    "WebhookAck",
    "coerce_category",
    "coerce_severity",
    "validate_password_strength",
]
