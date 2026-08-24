"""Offset pagination for SQLAlchemy 2.0 statements.

The API's ``Page[T]`` envelope (build-contract §5) needs both the rows for the requested
page and the unfiltered total. :func:`paginate` produces exactly that with two queries:
a windowed ``SELECT`` and a ``SELECT count(*)`` over the statement as a subquery, so
joins, ``DISTINCT`` and ``GROUP BY`` are all counted correctly.

Example::

    stmt = select(Repository).where(Repository.organization_id == org_id)
    items, total = paginate(stmt, page, page_size, session=db)
    return Page.build(
        items=[RepositoryRead.model_validate(r) for r in items],
        total=total,
        page=page,
        page_size=page_size,
    )
"""

from __future__ import annotations

import math
from typing import Any, Final, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Query, Session

__all__ = [
    "DEFAULT_PAGE",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "count_statement",
    "normalize_page_params",
    "page_count",
    "paginate",
    "paginate_query",
]

T = TypeVar("T")

#: First page number (pagination is 1-based).
DEFAULT_PAGE: Final[int] = 1
#: Default rows per page.
DEFAULT_PAGE_SIZE: Final[int] = 20
#: Hard upper bound on ``page_size``, enforced server-side.
MAX_PAGE_SIZE: Final[int] = 100


def normalize_page_params(page: int, page_size: int) -> tuple[int, int]:
    """Clamp user-supplied pagination parameters into the allowed range.

    Args:
        page: Requested 1-based page number.
        page_size: Requested rows per page.

    Returns:
        ``(page, page_size)`` with ``page >= 1`` and ``1 <= page_size <= MAX_PAGE_SIZE``.
    """
    safe_page = max(int(page or DEFAULT_PAGE), 1)
    safe_size = int(page_size or DEFAULT_PAGE_SIZE)
    safe_size = min(max(safe_size, 1), MAX_PAGE_SIZE)
    return safe_page, safe_size


def page_count(total: int, page_size: int) -> int:
    """Number of pages needed for ``total`` rows (``0`` when there are none)."""
    if total <= 0 or page_size <= 0:
        return 0
    return math.ceil(total / page_size)


def count_statement(statement: Select[Any]) -> Select[tuple[int]]:
    """Build a ``SELECT count(*)`` over ``statement`` treated as a subquery."""
    inner = statement.order_by(None).limit(None).offset(None)
    return select(func.count()).select_from(inner.subquery())


def paginate(
    query: Select[Any] | Query[T],
    page: int = DEFAULT_PAGE,
    page_size: int = DEFAULT_PAGE_SIZE,
    *,
    session: Session | None = None,
    scalars: bool = True,
    unique: bool = True,
) -> tuple[list[Any], int]:
    """Return one page of results plus the total row count.

    Args:
        query: A SQLAlchemy 2.0 ``select()`` statement (``session`` is then required),
            or a legacy ORM :class:`~sqlalchemy.orm.Query`, which carries its own
            session.
        page: 1-based page number; clamped to at least 1.
        page_size: Rows per page; clamped to ``1..MAX_PAGE_SIZE``.
        session: Session used to execute a ``select()`` statement.
        scalars: Return ORM entities (``True``, the default) instead of ``Row`` tuples.
            Set to ``False`` for multi-column selects.
        unique: De-duplicate rows before returning them — required by SQLAlchemy when
            the statement uses joined eager loading.

    Returns:
        ``(items, total)``. ``total`` ignores ``page``/``page_size``.

    Raises:
        TypeError: A ``select()`` statement was passed without a ``session``.
    """
    safe_page, safe_size = normalize_page_params(page, page_size)
    offset = (safe_page - 1) * safe_size

    if isinstance(query, Select):
        if session is None:
            raise TypeError(
                "paginate() requires session=<Session> when paginating a select() statement"
            )
        total = int(session.execute(count_statement(query)).scalar_one() or 0)
        result = session.execute(query.offset(offset).limit(safe_size))
        if scalars:
            scalar_result = result.scalars()
            rows = scalar_result.unique().all() if unique else scalar_result.all()
        else:
            rows = result.unique().all() if unique else result.all()
        return list(rows), total

    # Legacy ORM Query: self-executing, so no session argument is needed.
    total = int(query.order_by(None).count())
    items = query.offset(offset).limit(safe_size).all()
    return list(items), total


def paginate_query(
    session: Session,
    statement: Select[Any],
    page: int = DEFAULT_PAGE,
    page_size: int = DEFAULT_PAGE_SIZE,
    *,
    scalars: bool = True,
    unique: bool = True,
) -> tuple[list[Any], int]:
    """Session-first alias for :func:`paginate` — convenient inside repository classes.

    Args:
        session: The active SQLAlchemy session.
        statement: The ``select()`` statement to paginate.
        page: 1-based page number.
        page_size: Rows per page.
        scalars: Return ORM entities instead of ``Row`` tuples.
        unique: De-duplicate rows before returning them.

    Returns:
        ``(items, total)``.
    """
    return paginate(
        statement,
        page,
        page_size,
        session=session,
        scalars=scalars,
        unique=unique,
    )
