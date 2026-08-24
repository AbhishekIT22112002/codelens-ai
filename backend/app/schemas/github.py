from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "GitHubRepositorySummary",
    "InstallCallbackQuery",
    "InstallUrlResponse",
    "InstallationRead",
    "WebhookAck",
]


class InstallationRead(BaseModel):
    """A GitHub App installation linked to a CodeLens organization."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    installation_id: int
    account_login: str
    account_id: int
    account_type: str
    target_type: str
    permissions: dict[str, str] = Field(default_factory=dict)
    events: list[str] = Field(default_factory=list)
    repository_selection: str = "selected"
    suspended_at: datetime | None = None
    deleted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class InstallUrlResponse(BaseModel):
    """Response of ``GET /github/install``: where to send the browser."""

    model_config = ConfigDict(from_attributes=True)

    url: str


class InstallCallbackQuery(BaseModel):
    """Query string GitHub appends when redirecting back to ``GET /github/callback``."""

    model_config = ConfigDict(from_attributes=True)

    code: str | None = Field(default=None, description="OAuth exchange code, when present.")
    state: str | None = Field(default=None, description="Opaque CSRF/state value we issued.")
    installation_id: int | None = None
    setup_action: str | None = Field(
        default=None,
        description='Either "install", "update" or "request".',
    )


class WebhookAck(BaseModel):
    """Fast acknowledgement returned by ``POST /webhooks/github``.

    The webhook never performs analysis inline; it records the delivery and, when the
    event is actionable, enqueues a job whose id is echoed back here.
    """

    model_config = ConfigDict(from_attributes=True)

    status: str = "accepted"
    job_id: UUID | None = None
    event: str | None = None
    delivery_id: str | None = None
    detail: str | None = None


class GitHubRepositorySummary(BaseModel):
    """A repository as reported by the GitHub API during installation sync.

    ``id`` is the GitHub repository id (not a CodeLens UUID); ``is_connected`` reports
    whether CodeLens already tracks this repository for the caller's organization.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    full_name: str
    name: str
    owner: str
    private: bool = False
    default_branch: str = "main"
    html_url: str
    language: str | None = None
    description: str | None = None
    updated_at: datetime | None = None
    is_connected: bool = False
