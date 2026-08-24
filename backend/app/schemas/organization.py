from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["OrganizationRead", "OrganizationUpdate"]


class OrganizationRead(BaseModel):
    """A tenant. Every repository, user and analysis belongs to exactly one."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    github_login: str | None = None
    plan: str = "free"
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class OrganizationUpdate(BaseModel):
    """Mutable organization fields. Apply with ``model_dump(exclude_unset=True)``."""

    model_config = ConfigDict(from_attributes=True)

    name: str | None = Field(default=None, min_length=1, max_length=200)
    plan: str | None = Field(default=None, max_length=48)
    settings: dict[str, Any] | None = None
