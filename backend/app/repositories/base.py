"""Generic base class for CodeLens' data-access ("repository pattern") layer.

**Naming note.** This package implements the *repository pattern*: one class per
aggregate that owns every SQL statement touching that aggregate.  It has nothing
to do with Git repositories, which are modelled by
:class:`app.models.repository.Repository` and served by
:class:`app.repositories.repository.RepositoryRepo`.  Wherever both meanings
could apply, the docstrings in this package say *data-access repository* for the
pattern and *Git repository* for the model.

**Transaction ownership.** Nothing in this package calls ``Session.commit()``.
Writes call :meth:`~sqlalchemy.orm.Session.flush` so that client- and
server-side defaults are materialised and new rows become visible to later
statements in the same transaction, but the decision to commit belongs to
whoever opened the session -- :func:`app.core.db.get_db` for HTTP requests,
:func:`app.core.db.session_scope` for Celery workers.  That is what lets a
service compose several data-access repositories into one atomic unit of work,
and it is why a failed analysis leaves no half-written index behind.

**Tenant isolation.** :class:`BaseRepo` is deliberately tenant-agnostic; it
knows nothing about organizations.  Every repository-scoped subclass takes an
explicit ``organization_id`` and filters on it (ADR-0014).  Never hand an id
that came from an HTTP request to a bare :class:`BaseRepo` method without first
resolving it through an organization-scoped lookup such as
:meth:`~app.repositories.repository.RepositoryRepo.get_for_org`.
"""

from __future__ import annotations

import builtins
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Generic, TypeVar

from sqlalchemy import Select, Uuid, asc, desc, func, inspect as sa_inspect, select
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.sql.elements import ColumnElement, UnaryExpression

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE, paginate_query
from app.models.base import Base

__all__ = [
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
]

logger = get_logger(__name__)

#: Rows per ``executemany`` batch in every ``bulk_insert``.  Large enough that
#: 50k symbols cost ~50 round-trips, small enough that one statement's parameter
#: list stays well inside PostgreSQL's 65535-parameter ceiling.
DEFAULT_BULK_CHUNK_SIZE = 1000

ModelT = TypeVar("ModelT", bound=Base)

#: Anything a caller may pass as ``filters``: one boolean SQL expression, a
#: sequence of them (AND-ed), or a ``{column_name: value}`` mapping.
FilterSpec = ColumnElement[bool] | Sequence[ColumnElement[bool]] | Mapping[str, Any]

#: Anything a caller may pass as ``order_by``: a mapped column, an explicit
#: ``asc()``/``desc()`` expression, a column name, a ``"-column"`` string for
#: descending order, or a sequence of any of those.
OrderSpec = str | ColumnElement[Any] | UnaryExpression[Any] | Sequence[Any]

#: Escape character paired with every ``ILIKE``/``LIKE`` built by this package.
LIKE_ESCAPE_CHAR = "\\"


def escape_like(term: str) -> str:
    """Escape ``%``, ``_`` and the escape character itself for a ``LIKE`` pattern.

    Search terms reach us straight from a query string, and an unescaped ``%``
    turns a prefix search into a full scan that matches everything.  Always pair
    the result with ``.ilike(pattern, escape=LIKE_ESCAPE_CHAR)``.

    Args:
        term: Raw user input.

    Returns:
        The term with every ``LIKE`` metacharacter escaped.

    """
    return (
        str(term)
        .replace(LIKE_ESCAPE_CHAR, LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{LIKE_ESCAPE_CHAR}_")
    )


#: Longest error text this package will persist, so a runaway traceback cannot
#: bloat a ``TEXT`` column or a JSONB stage timeline.
MAX_STORED_ERROR_LENGTH = 4000

try:  # pragma: no cover - exercised implicitly wherever the analyzer is installed
    from codelens_analyzer.security.redaction import redact_secrets as _analyzer_redact
except ImportError:  # pragma: no cover - the analyzer is an optional install
    _analyzer_redact = None

_redact_secrets: Callable[[str], str] | None = _analyzer_redact

#: Last-resort patterns used when ``codelens_analyzer`` is not importable.  The
#: analyzer's redactor is far more thorough; this only has to guarantee that the
#: credentials CodeLens itself handles never reach a column or a log line.
_FALLBACK_SECRET_RE = re.compile(
    r"""(
        gh[pousr]_[A-Za-z0-9]{16,}                      # GitHub tokens
      | github_pat_[A-Za-z0-9_]{20,}                    # fine-grained PATs
      | x-access-token:[^@\s/]+                         # tokenised clone URLs
      | //[^/\s:@]+:[^@\s/]+@                           # any URL userinfo
      | -----BEGIN[A-Z ]*PRIVATE\ KEY-----.*?-----END[A-Z ]*PRIVATE\ KEY-----
      | (?i:bearer)\s+[A-Za-z0-9._\-]{12,}              # bearer tokens
      | (?i:api[_-]?key|token|secret|password)\s*[=:]\s*["']?[A-Za-z0-9._\-]{8,}
    )""",
    re.VERBOSE | re.DOTALL,
)


def redact_error(text: Any, *, max_length: int = MAX_STORED_ERROR_LENGTH) -> str | None:
    """Strip credentials out of an error message before it is persisted.

    Error text written to ``analysis_jobs.error``, ``repository_versions.error``
    and ``pr_analyses.error`` is rendered straight back to the dashboard, so a
    tokenised clone URL or an ``Authorization`` header echoed by an upstream
    client must never survive the trip.  Redaction is delegated to
    :func:`codelens_analyzer.security.redaction.redact_secrets` when the analyzer
    package is installed, and falls back to a conservative built-in pattern set
    otherwise, so this module stays importable on its own.

    Args:
        text: Any exception, string, or ``None``.
        max_length: Truncate the redacted text to this many characters.

    Returns:
        The redacted, length-capped text, or ``None`` when ``text`` is ``None``.

    """
    if text is None:
        return None
    raw = str(text)
    redacted = raw
    if _redact_secrets is not None:
        try:
            redacted = _redact_secrets(raw)
        except Exception:  # pragma: no cover - never fail a write over redaction
            logger.warning("redaction_failed_using_fallback")
            redacted = raw
    redacted = _FALLBACK_SECRET_RE.sub("[REDACTED]", redacted)
    if len(redacted) > max_length:
        return f"{redacted[: max_length - 15]}... [truncated]"
    return redacted


def chunked(rows: Sequence[Any], size: int = DEFAULT_BULK_CHUNK_SIZE) -> Iterable[Sequence[Any]]:
    """Yield ``rows`` in consecutive slices of at most ``size`` items.

    Args:
        rows: The sequence to split.  Only slices are materialised, never a copy
            of the whole sequence.
        size: Maximum slice length; values below 1 are treated as 1.

    Yields:
        Consecutive, non-empty slices of ``rows``.

    """
    step = max(int(size), 1)
    for start in range(0, len(rows), step):
        yield rows[start : start + step]


class BaseRepo(Generic[ModelT]):
    """CRUD and query plumbing shared by every data-access repository.

    Subclasses set the :attr:`model` class attribute and add the queries their
    aggregate needs.  Every statement is built in the SQLAlchemy 2.0 ``select()``
    style so that statements compose: a subclass can hand a partially-built
    statement to :meth:`paginate` or narrow one with :meth:`apply_filters`.

    Attributes:
        model: The mapped class this data-access repository owns.
        db: The caller's session.  Never committed here -- see the module
            docstring.

    """

    #: The mapped class handled by this data-access repository.
    model: type[ModelT]

    # Note: this class defines a method called ``list``, which shadows the
    # builtin *as a type name* inside the class body.  Return annotations here
    # therefore say ``builtins.list`` explicitly; the method bodies are
    # unaffected, since class attributes are not in a method's lexical scope.

    def __init__(self, db: Session) -> None:
        """Bind the data-access repository to a session.

        Args:
            db: An open SQLAlchemy session owned by the caller.

        Raises:
            TypeError: If the subclass did not declare :attr:`model`.

        """
        if getattr(type(self), "model", None) is None:
            raise TypeError(f"{type(self).__name__} must declare a 'model' class attribute")
        self.db = db

    # ------------------------------------------------------------------ reads --

    def base_select(self) -> Select[tuple[ModelT]]:
        """Return ``select(self.model)`` -- the starting point of every query."""
        return select(self.model)

    def get(self, id: uuid.UUID | str) -> ModelT | None:
        """Fetch one row by primary key.

        Uses :meth:`~sqlalchemy.orm.Session.get`, so an object already in the
        identity map is returned without a round-trip.

        A string that is not a valid UUID resolves to ``None`` rather than
        reaching the driver: ids arrive from URLs, and PostgreSQL answers
        ``SELECT ... WHERE id = 'banana'`` with a ``DataError``, which would turn
        a typo'd link into a 500 instead of the 404 it is.

        Args:
            id: Primary key, as a ``UUID`` or its string form.

        Returns:
            The row, or ``None`` when the id is malformed or no row has it.

        """
        key = _coerce_pk(self.model, id)
        if key is _UNPARSEABLE_PK:
            return None
        return self.db.get(self.model, key)

    def get_or_404(self, id: uuid.UUID | str, *, detail: str | None = None) -> ModelT:
        """Fetch one row by primary key or raise.

        Args:
            id: Primary key, as a ``UUID`` or its string form.
            detail: Message for the raised error.  Defaults to
                ``"<Model> not found"``.

        Returns:
            The row.

        Raises:
            NotFoundError: When no row has that primary key.  The HTTP layer
                renders it as a 404 -- which is also what a *foreign* tenant's id
                must produce, so ids cannot be probed (ADR-0014).

        """
        obj = self.get(id)
        if obj is None:
            raise NotFoundError(
                detail or f"{self.model.__name__} not found",
                details={"resource": self.model.__name__, "id": str(id)},
            )
        return obj

    def list(
        self,
        *,
        filters: FilterSpec | None = None,
        order_by: OrderSpec | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> builtins.list[ModelT]:
        """Return the rows matching ``filters``.

        Args:
            filters: One boolean expression, a sequence of them (AND-ed), or a
                ``{column_name: value}`` mapping.
            order_by: Column, expression, ``"column"``/``"-column"`` string, or a
                sequence of those.
            limit: Maximum number of rows.
            offset: Rows to skip.

        Returns:
            The matching rows, in the requested order.

        """
        stmt = self.apply_order(self.apply_filters(self.base_select(), filters), order_by)
        if offset:
            stmt = stmt.offset(int(offset))
        if limit is not None:
            stmt = stmt.limit(int(limit))
        return list(self.db.execute(stmt).scalars().unique().all())

    def count(self, *, filters: FilterSpec | None = None) -> int:
        """Return the number of rows matching ``filters``.

        Args:
            filters: Same forms accepted by :meth:`list`.

        Returns:
            The row count.

        """
        stmt = self.apply_filters(select(func.count()).select_from(self.model), filters)
        return int(self.db.execute(stmt).scalar_one() or 0)

    def exists(self, **kwargs: Any) -> bool:
        """Return ``True`` when at least one row matches every keyword equality.

        Args:
            **kwargs: ``column_name=value`` pairs, AND-ed together.

        Returns:
            ``True`` if a matching row exists.

        """
        stmt = select(1).select_from(self.model).filter_by(**kwargs).limit(1)
        return self.db.execute(stmt).first() is not None

    def paginate(
        self,
        stmt: Select[Any],
        page: int = DEFAULT_PAGE,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[builtins.list[ModelT], int]:
        """Run ``stmt`` as one page and return ``(rows, total)``.

        ``total`` counts the *unpaginated* statement so the API's ``Page[T]``
        envelope can report how many pages exist.

        Args:
            stmt: Any ``select()`` statement, usually built by a subclass.
            page: 1-based page number; clamped to at least 1.
            page_size: Rows per page; clamped to ``1..MAX_PAGE_SIZE``.

        Returns:
            ``(rows, total)``.

        """
        rows, total = paginate_query(self.db, stmt, page, page_size)
        return list(rows), total

    # ----------------------------------------------------------------- writes --

    def create(self, **kwargs: Any) -> ModelT:
        """Insert one row.

        Args:
            **kwargs: Column values for the new row.

        Returns:
            The flushed instance, with its client-generated ``id`` and server
            defaults populated.  Not committed.

        """
        obj = self.model(**kwargs)
        self.db.add(obj)
        self.db.flush()
        return obj

    def create_many(self, rows: Sequence[Mapping[str, Any]]) -> builtins.list[ModelT]:
        """Insert several rows through the ORM and return the instances.

        Use this when the caller needs mapped objects back (to follow
        relationships, or to mutate them further).  For the tens of thousands of
        rows an indexing run writes, prefer the ``bulk_insert`` method on the
        aggregate's own data-access repository, which bypasses the ORM.

        Args:
            rows: One mapping of column values per row.

        Returns:
            The flushed instances, in input order.

        """
        objs = [self.model(**dict(row)) for row in rows]
        if not objs:
            return []
        self.db.add_all(objs)
        self.db.flush()
        return objs

    def update(self, obj: ModelT, **kwargs: Any) -> ModelT:
        """Apply ``kwargs`` to ``obj`` and flush.

        An unknown attribute name is logged and skipped rather than silently
        creating an instance attribute that would never be persisted.

        Args:
            obj: The instance to mutate.
            **kwargs: Column values to set.

        Returns:
            The same instance, flushed.

        """
        for key, value in kwargs.items():
            if hasattr(type(obj), key):
                setattr(obj, key, value)
            else:
                logger.warning(
                    "repo_update_unknown_attribute",
                    model=self.model.__name__,
                    attribute=key,
                )
        self.db.flush()
        return obj

    def delete(self, obj: ModelT) -> None:
        """Delete one row and flush, cascading through the ORM relationships.

        Args:
            obj: The instance to delete.

        """
        self.db.delete(obj)
        self.db.flush()

    # ---------------------------------------------------------------- helpers --

    def apply_filters(self, stmt: Select[Any], filters: FilterSpec | None) -> Select[Any]:
        """AND ``filters`` onto ``stmt``.

        Args:
            stmt: The statement to narrow.
            filters: One expression, a sequence of expressions, or a
                ``{column_name: value}`` mapping.  ``None`` is a no-op.

        Returns:
            The narrowed statement.

        Raises:
            AttributeError: If a mapping key does not name a column of
                :attr:`model`.

        """
        if filters is None:
            return stmt
        if isinstance(filters, Mapping):
            for key, value in filters.items():
                column = getattr(self.model, key)
                stmt = stmt.where(column.is_(None) if value is None else column == value)
            return stmt
        if isinstance(filters, Sequence) and not isinstance(filters, (str, bytes)):
            for clause in filters:
                stmt = stmt.where(clause)
            return stmt
        return stmt.where(filters)

    def apply_order(self, stmt: Select[Any], order_by: OrderSpec | None) -> Select[Any]:
        """Apply ``order_by`` to ``stmt``.

        Args:
            stmt: The statement to order.
            order_by: A mapped column, an ``asc()``/``desc()`` expression, a
                column name, a ``"-column"`` string for descending order, or a
                sequence of any of those.  ``None`` is a no-op.

        Returns:
            The ordered statement.

        Raises:
            AttributeError: If a string does not name a column of :attr:`model`.

        """
        if order_by is None:
            return stmt
        clauses = order_by if isinstance(order_by, (list, tuple)) else [order_by]
        for clause in clauses:
            stmt = stmt.order_by(self._order_clause(clause))
        return stmt

    def _order_clause(self, clause: Any) -> Any:
        """Turn one ``order_by`` element into a SQL ordering expression."""
        if isinstance(clause, str):
            name = clause[1:] if clause.startswith(("-", "+")) else clause
            column = getattr(self.model, name)
            return desc(column) if clause.startswith("-") else asc(column)
        return clause

    def column(self, name: str) -> InstrumentedAttribute[Any]:
        """Return the mapped attribute called ``name``.

        Args:
            name: Column/attribute name on :attr:`model`.

        Returns:
            The instrumented attribute, usable in a ``where()`` clause.

        Raises:
            AttributeError: If :attr:`model` has no such attribute.

        """
        return getattr(self.model, name)


#: Sentinel returned by :func:`_coerce_pk` for a string that cannot possibly be
#: this model's primary key.  Distinct from ``None``, which is a legal (if
#: useless) key value.
_UNPARSEABLE_PK: Any = object()


def _coerce_pk(model: type[Any], value: uuid.UUID | str) -> Any:
    """Coerce a primary-key value to the type the model's key column expects.

    Every CodeLens table is keyed on a UUID (ADR-0015), so a string key is
    parsed here.  When it does not parse, :data:`_UNPARSEABLE_PK` is returned
    instead of handing the raw string to the driver -- PostgreSQL would reject
    it with a ``DataError`` and a mistyped URL would surface as a 500.

    Models keyed on something other than a UUID pass their value through
    unchanged, so the helper stays correct if a non-UUID key is ever added.

    Args:
        model: The mapped class whose primary key is being addressed.
        value: The candidate key.

    Returns:
        A ``uuid.UUID``, the original value, or :data:`_UNPARSEABLE_PK`.

    """
    if isinstance(value, uuid.UUID):
        return value
    primary_key = sa_inspect(model).primary_key
    if len(primary_key) != 1 or not isinstance(primary_key[0].type, Uuid):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return _UNPARSEABLE_PK
