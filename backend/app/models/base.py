"""Declarative base, shared column mixins and the global type-annotation map.

Every model in :mod:`app.models` inherits from :class:`Base` and composes the
mixins declared here.  Keeping the ``type_annotation_map`` in one place means a
plain ``Mapped[dict[str, Any]]`` annotation always lands on PostgreSQL ``JSONB``
and a plain ``Mapped[datetime]`` always lands on a timezone-aware
``TIMESTAMPTZ`` column, with no per-column repetition.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, ClassVar

import sqlalchemy as sa
from sqlalchemy import DateTime, MetaData, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "CreatedAtMixin",
    "ReprMixin",
    "TimestampMixin",
    "UUIDMixin",
    "metadata",
]

#: Deterministic constraint/index names so that ``alembic revision --autogenerate``
#: produces stable diffs instead of database-generated identifiers.
NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Base(DeclarativeBase):
    """Declarative base shared by every CodeLens ORM model.

    ``type_annotation_map`` is merged over SQLAlchemy's built-in mapping, so
    ``bool``, ``int`` and ``float`` keep their defaults (``Boolean``,
    ``Integer``, ``Float``) while the entries below take precedence.
    """

    metadata = metadata

    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        datetime: DateTime(timezone=True),
        uuid.UUID: PGUUID(as_uuid=True),
        str: String,
    }


class UUIDMixin:
    """Adds a client-generated UUID primary key.

    The default is applied in Python (``uuid.uuid4``) rather than by the
    database so that workers can build an object graph and reference the id
    before the flush that inserts it.
    """

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        nullable=False,
        sort_order=-100,
    )


class CreatedAtMixin:
    """Adds an immutable, server-defaulted ``created_at`` timestamp.

    Used by append-only tables (files, symbols, relationships, findings,
    messages, ...) which the contract declares without an ``updated_at``.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
        sort_order=100,
    )


class TimestampMixin:
    """Adds ``created_at`` / ``updated_at``, both timezone-aware UTC."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
        sort_order=100,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
        nullable=False,
        sort_order=101,
    )


class ReprMixin:
    """Gives a model a helpful ``__repr__`` that never emits SQL.

    Subclasses set ``__repr_fields__`` to a small tuple of business-key column
    names; the primary key is always included first.  Attributes that are not
    currently loaded (expired, deferred, or simply not yet set on a transient
    object) render as ``<unloaded>`` instead of triggering a lazy load, which
    keeps ``repr()`` safe inside debuggers, logs and detached sessions.
    """

    __repr_fields__: ClassVar[tuple[str, ...]] = ()

    def __repr__(self) -> str:
        """Return ``<ClassName id=... field=...>`` without loading anything."""
        state = sa.inspect(self, raiseerr=False)
        loaded: dict[str, Any] = state.dict if state is not None else vars(self)
        parts: list[str] = []
        for name in ("id", *type(self).__repr_fields__):
            if name in loaded:
                parts.append(f"{name}={loaded[name]!r}")
            else:
                parts.append(f"{name}=<unloaded>")
        return f"<{type(self).__name__} {' '.join(parts)}>"
