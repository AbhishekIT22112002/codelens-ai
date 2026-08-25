"""Alembic migration environment for CodeLens AI.

Two rules make migrations here predictable:

1. **One source of truth for the URL.** The connection string comes from
   :data:`app.core.config.settings` (i.e. from ``DATABASE_URL``), never from
   ``alembic.ini``.  ``ALEMBIC_DATABASE_URL`` overrides it, which is how CI points a
   migration run at a throwaway database without rewriting any config file.
2. **One source of truth for the schema.** ``target_metadata`` is
   :attr:`app.models.Base.metadata`; importing :mod:`app.models` registers all 19
   tables on it, so ``--autogenerate`` sees the whole model layer.

Autogenerate is configured with ``compare_type`` and ``compare_server_default`` so that
a future diff is trustworthy rather than merely plausible, and with
``render_as_batch=False`` because the only supported backend is PostgreSQL 16 — batch
mode exists for SQLite's inability to ``ALTER TABLE``.

**Enums are never PostgreSQL enum types.** Every enum column is declared with
``sa.Enum(X, native_enum=False, length=48, validate_strings=True)`` (see
``app.models.enums.sa_enum``), which compiles to ``VARCHAR(48)``: no ``CREATE TYPE``, no
``DROP TYPE``, no ``ALTER TYPE ... ADD VALUE`` outside a transaction, and no
``postgresql.ENUM(..., create_type=False)`` dance in a migration.  Consequently this
environment deliberately installs **no** enum-type hooks: there is no ``include_object``
filter for ``pg_type`` entries and no custom renderer, because adding a member to a
Python enum is a pure application-level change that requires no DDL at all.  Keep it that
way — the moment one column becomes a native enum, every migration in this directory has
to start managing type lifecycles by hand.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from sqlalchemy import Connection, MetaData, create_engine, pool

from alembic import context

# Importing ``app.models`` is the side effect that populates ``Base.metadata`` with
# every mapped table; its ``__init__`` imports all 19 models in dependency order.
from app.core.config import settings
from app.models import Base

# Alembic Config object, providing access to alembic.ini.
config = context.config

# Configure stdlib logging for the CLI. Guarded because ``env.py`` is also imported by
# tests and by ``alembic.command`` callers that pass a Config with no backing file.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

#: The schema autogenerate compares the database against.
target_metadata: MetaData = Base.metadata

#: Shared between offline and online mode so both render identical DDL.
COMPARE_OPTIONS: dict[str, object] = {
    "compare_type": True,
    "compare_server_default": True,
    "render_as_batch": False,
    "include_schemas": False,
    "transaction_per_migration": True,
}


def get_database_url() -> str:
    """Return the SQLAlchemy URL migrations should run against.

    ``ALEMBIC_DATABASE_URL`` wins when set (CI, one-off maintenance against a replica);
    otherwise the application's own ``settings.sqlalchemy_url`` is used, so a migration
    can never be applied to a database the app is not configured to talk to.

    Returns:
        A SQLAlchemy URL with an explicit ``postgresql+psycopg`` driver.

    """
    override = os.environ.get("ALEMBIC_DATABASE_URL", "").strip()
    if not override:
        return settings.sqlalchemy_url
    for legacy_prefix in ("postgres://", "postgresql://"):
        if override.startswith(legacy_prefix):
            return "postgresql+psycopg://" + override[len(legacy_prefix) :]
    return override


def run_migrations_offline() -> None:
    """Emit the migration SQL to stdout without connecting to a database.

    Used by ``alembic upgrade head --sql`` to produce a reviewable script for a DBA to
    apply by hand.
    """
    context.configure(
        url=get_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **COMPARE_OPTIONS,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run every pending migration on an already-open connection.

    Args:
        connection: A live connection; the caller owns its lifecycle.

    """
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        **COMPARE_OPTIONS,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Connect to the configured database and run the pending migrations.

    ``NullPool`` is used because a migration process is short-lived and must not hold
    pooled connections open behind the application's own pool.
    """
    connectable = create_engine(
        get_database_url(),
        poolclass=pool.NullPool,
        future=True,
    )

    try:
        with connectable.connect() as connection:
            do_run_migrations(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
