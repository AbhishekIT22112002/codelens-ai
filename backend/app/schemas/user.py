from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.enums import UserRole

__all__ = ["UserRead", "UserUpdate"]


class UserRead(BaseModel):
    """A user account as exposed by the API (never carries ``hashed_password``)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    email: EmailStr
    full_name: str | None = None
    role: UserRole = UserRole.MEMBER
    github_user_id: int | None = None
    github_login: str | None = None
    avatar_url: str | None = None
    is_active: bool = True
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class UserUpdate(BaseModel):
    """Mutable user fields. Apply with ``model_dump(exclude_unset=True)``."""

    model_config = ConfigDict(from_attributes=True)

    full_name: str | None = Field(default=None, max_length=200)
    avatar_url: str | None = Field(default=None, max_length=1024)
    role: UserRole | None = None
    is_active: bool | None = None
