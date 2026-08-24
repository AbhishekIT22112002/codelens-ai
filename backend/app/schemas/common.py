from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ErrorDetail",
    "ErrorResponse",
    "Message",
    "Page",
    "PaginationParams",
    "TimestampedModel",
]

T = TypeVar("T")


class TimestampedModel(BaseModel):
    """Base read model for rows that carry ``created_at`` / ``updated_at``."""

    model_config = ConfigDict(from_attributes=True)

    created_at: datetime
    updated_at: datetime


class Message(BaseModel):
    """Generic status envelope used by endpoints that return no resource."""

    model_config = ConfigDict(from_attributes=True)

    status: str = "ok"
    message: str | None = None


class ErrorDetail(BaseModel):
    """A single field-level error, mirroring FastAPI/Pydantic validation errors."""

    model_config = ConfigDict(from_attributes=True)

    loc: list[str | int] = Field(default_factory=list)
    msg: str
    type: str | None = None


class ErrorResponse(BaseModel):
    """RFC-7807-ish error body produced by the exception handlers in ``app.main``."""

    model_config = ConfigDict(from_attributes=True)

    code: str = "internal_error"
    message: str
    status_code: int = 500
    details: list[ErrorDetail] | dict[str, Any] | None = None
    request_id: str | None = None


# The build contract fixes this declaration as ``Page(BaseModel, Generic[T])``; PEP 695
# type parameters (UP046) would change the public shape downstream agents code against.
class Page(BaseModel, Generic[T]):  # noqa: UP046
    """Envelope for every paginated list response.

    ``pages`` is the number of pages required to hold ``total`` items; it is ``0`` when
    there are no items at all.
    """

    model_config = ConfigDict(from_attributes=True)

    items: list[T] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1)
    pages: int = Field(default=0, ge=0)

    @classmethod
    def create(
        cls,
        items: Sequence[T],
        total: int,
        page: int,
        page_size: int,
    ) -> Page[T]:
        """Build a page envelope, deriving ``pages`` from ``total`` and ``page_size``.

        Args:
            items: The rows belonging to the requested page.
            total: Total number of rows matching the query, across all pages.
            page: 1-based page number that was requested.
            page_size: Maximum number of rows per page.

        Returns:
            A populated :class:`Page` instance.
        """
        safe_page_size = max(1, int(page_size))
        safe_total = max(0, int(total))
        safe_page = max(1, int(page))
        pages = (safe_total + safe_page_size - 1) // safe_page_size
        return cls(
            items=list(items),
            total=safe_total,
            page=safe_page,
            page_size=safe_page_size,
            pages=pages,
        )

    @classmethod
    def build(
        cls,
        items: Sequence[T],
        total: int,
        page: int,
        page_size: int,
    ) -> Page[T]:
        """Alias for :meth:`create`, kept for call sites that spell it ``build``."""
        return cls.create(items=items, total=total, page=page, page_size=page_size)


class PaginationParams(BaseModel):
    """Standard pagination query parameters, usable as a FastAPI dependency.

    Example:
        ``def list_things(pagination: PaginationParams = Depends()) -> Page[Thing]: ...``
    """

    model_config = ConfigDict(from_attributes=True)

    page: int = Field(default=1, ge=1, description="1-based page number.")
    page_size: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Number of items per page (maximum 100).",
    )

    @property
    def offset(self) -> int:
        """SQL ``OFFSET`` implied by the requested page."""
        return (self.page - 1) * self.page_size

    @property
    def limit(self) -> int:
        """SQL ``LIMIT`` implied by the requested page size."""
        return self.page_size
