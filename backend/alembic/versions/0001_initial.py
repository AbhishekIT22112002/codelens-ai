"""Initial CodeLens AI schema.

Creates the complete database as of the first release — 19 tables, 295 columns,
48 non-primary-key indexes, 36 foreign keys and 15 unique constraints — in
foreign-key-safe creation order.  ``downgrade()`` drops every one of them in exact
reverse order, leaving an empty schema.

This file was produced by ``alembic revision --autogenerate`` against an empty
PostgreSQL 16 database and then reviewed and reformatted.  It is therefore a faithful
rendering of ``app.models``, not a hand transcription of the build contract; running
``alembic revision --autogenerate`` again against a database at this revision produces
an empty migration, which is the test that the two still agree.

Two schema-wide conventions are visible throughout:

* **Enums are ``VARCHAR(48)``**, declared as
  ``sa.Enum(X, native_enum=False, length=48, validate_strings=True)``.  No PostgreSQL
  ``CREATE TYPE`` is issued here and none is dropped on the way down, so adding a member
  to a Python enum needs no migration at all.  (``validate_strings`` is a Python-side
  input check and ``create_constraint`` defaults to ``False``, so neither appears in the
  emitted DDL — the column is a plain ``VARCHAR(48)``.)
* **Deletes cascade down the ownership chain** (``ondelete="CASCADE"``) and are nulled
  out across it (``ondelete="SET NULL"``), so deleting an organization or a repository
  version takes its dependent rows with it without orphaning cross-references.

Revision ID: 0001_initial
Revises:
Create Date: 2026-08-25 21:08:02.128076

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Revision identifiers, used by Alembic.
revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create all 19 tables, grouped by foreign-key dependency level.

    Tables in a level reference only tables from a lower level (plus themselves, for
    the two self-referential trees: ``repository_versions.parent_version_id`` and
    ``symbols.parent_symbol_id``), which is what makes this order replayable against
    an empty database.
    """
    # ---- level 0: no foreign keys ------------------------------------------------------------
    op.create_table(
        "organizations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("github_login", sa.String(), nullable=True),
        sa.Column("plan", sa.String(), nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
        sa.UniqueConstraint("github_login", name="uq_organizations_github_login"),
        sa.UniqueConstraint("slug", name="uq_organizations_slug"),
    )
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("delivery_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=True),
        sa.Column("installation_id", sa.BigInteger(), nullable=True),
        sa.Column("repository_full_name", sa.String(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("processed", sa.Boolean(), nullable=False),
        sa.Column("processing_error", sa.Text(), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_events")),
        sa.UniqueConstraint("delivery_id", name="uq_webhook_events_delivery_id"),
    )
    op.create_index(
        "ix_webhook_events_delivery_id", "webhook_events", ["delivery_id"], unique=False
    )
    op.create_index("ix_webhook_events_event_type", "webhook_events", ["event_type"], unique=False)

    # ---- level 1: -> organizations -----------------------------------------------------------
    op.create_table(
        "github_installations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("account_login", sa.String(), nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("account_type", sa.String(), nullable=False),
        sa.Column("target_type", sa.String(), nullable=False),
        sa.Column("permissions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("events", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("repository_selection", sa.String(), nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_github_installations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_github_installations")),
        sa.UniqueConstraint("installation_id", name="uq_github_installations_installation_id"),
    )
    op.create_index(
        "ix_github_installations_installation_id",
        "github_installations",
        ["installation_id"],
        unique=False,
    )
    op.create_table(
        "risk_profiles",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("weights", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("thresholds", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_risk_profiles_organization_id_organizations"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_risk_profiles")),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("hashed_password", sa.String(), nullable=True),
        sa.Column("full_name", sa.String(), nullable=True),
        sa.Column(
            "role",
            sa.Enum("owner", "admin", "member", name="userrole", native_enum=False, length=48),
            nullable=False,
        ),
        sa.Column("github_user_id", sa.BigInteger(), nullable=True),
        sa.Column("github_login", sa.String(), nullable=True),
        sa.Column("avatar_url", sa.String(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_users_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.UniqueConstraint("github_user_id", name="uq_users_github_user_id"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=False)

    # ---- level 2: -> organizations, github_installations, risk_profiles ----------------------
    op.create_table(
        "repositories",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("installation_id", sa.UUID(), nullable=True),
        sa.Column("github_repo_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("default_branch", sa.String(), nullable=False),
        sa.Column("is_private", sa.Boolean(), nullable=False),
        sa.Column("clone_url", sa.String(), nullable=False),
        sa.Column("html_url", sa.String(), nullable=False),
        sa.Column("primary_language", sa.String(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("analysis_enabled", sa.Boolean(), nullable=False),
        sa.Column("last_indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_indexed_sha", sa.String(), nullable=True),
        sa.Column("risk_profile_id", sa.UUID(), nullable=True),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["github_installations.id"],
            name=op.f("fk_repositories_installation_id_github_installations"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_repositories_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["risk_profile_id"],
            ["risk_profiles.id"],
            name=op.f("fk_repositories_risk_profile_id_risk_profiles"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repositories")),
        sa.UniqueConstraint(
            "organization_id",
            "github_repo_id",
            name="uq_repositories_organization_id_github_repo_id",
        ),
    )
    op.create_index("ix_repositories_full_name", "repositories", ["full_name"], unique=False)

    # ---- level 3: -> repositories, users -----------------------------------------------------
    op.create_table(
        "conversations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_conversations_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_conversations_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversations")),
    )
    op.create_index(
        "ix_conversations_repository_id", "conversations", ["repository_id"], unique=False
    )
    op.create_table(
        "pull_requests",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("github_pr_id", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("author_login", sa.String(), nullable=True),
        sa.Column("author_avatar_url", sa.String(), nullable=True),
        sa.Column("base_ref", sa.String(), nullable=False),
        sa.Column("head_ref", sa.String(), nullable=False),
        sa.Column("base_sha", sa.String(length=40), nullable=False),
        sa.Column("head_sha", sa.String(length=40), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "open", "closed", "merged", name="pullrequeststatus", native_enum=False, length=48
            ),
            nullable=False,
        ),
        sa.Column("is_draft", sa.Boolean(), nullable=False),
        sa.Column("additions", sa.Integer(), nullable=False),
        sa.Column("deletions", sa.Integer(), nullable=False),
        sa.Column("changed_files", sa.Integer(), nullable=False),
        sa.Column("html_url", sa.String(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("merged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_pull_requests_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pull_requests")),
        sa.UniqueConstraint(
            "repository_id", "github_pr_id", name="uq_pull_requests_repository_id_github_pr_id"
        ),
    )
    op.create_index("ix_pull_requests_number", "pull_requests", ["number"], unique=False)
    op.create_index(
        "ix_pull_requests_repository_id", "pull_requests", ["repository_id"], unique=False
    )
    op.create_table(
        "repository_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("branch", sa.String(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "indexing",
                "indexed",
                "failed",
                name="repositoryversionstatus",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("is_baseline", sa.Boolean(), nullable=False),
        sa.Column("parent_version_id", sa.UUID(), nullable=True),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("symbol_count", sa.Integer(), nullable=False),
        sa.Column("relationship_count", sa.Integer(), nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["parent_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_repository_versions_parent_version_id_repository_versions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_repository_versions_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repository_versions")),
        sa.UniqueConstraint(
            "repository_id", "commit_sha", name="uq_repository_versions_repository_id_commit_sha"
        ),
    )
    op.create_index(
        "ix_repository_versions_commit_sha", "repository_versions", ["commit_sha"], unique=False
    )

    # ---- level 4: -> repositories, pull_requests, repository_versions, conversations ---------
    op.create_table(
        "analysis_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("pull_request_id", sa.UUID(), nullable=True),
        sa.Column("repository_version_id", sa.UUID(), nullable=True),
        sa.Column(
            "job_type",
            sa.Enum(
                "repository_index",
                "pull_request_analysis",
                name="jobtype",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "cloning",
                "diffing",
                "parsing",
                "graph_building",
                "indexing",
                "static_analysis",
                "risk_analysis",
                "ai_reasoning",
                "publishing",
                "completed",
                "failed",
                "cancelled",
                "dead_letter",
                name="jobstatus",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("base_sha", sa.String(length=40), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("celery_task_id", sa.String(), nullable=True),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(), nullable=True),
        sa.Column("stages", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("error_type", sa.String(), nullable=True),
        sa.Column("locked_by", sa.String(), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lock_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["pull_request_id"],
            ["pull_requests.id"],
            name=op.f("fk_analysis_jobs_pull_request_id_pull_requests"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_analysis_jobs_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repository_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_analysis_jobs_repository_version_id_repository_versions"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analysis_jobs")),
        sa.UniqueConstraint("idempotency_key", name="uq_analysis_jobs_idempotency_key"),
    )
    op.create_index(
        "ix_analysis_jobs_idempotency_key", "analysis_jobs", ["idempotency_key"], unique=False
    )
    op.create_index(
        "ix_analysis_jobs_repository_id", "analysis_jobs", ["repository_id"], unique=False
    )
    op.create_index("ix_analysis_jobs_status", "analysis_jobs", ["status"], unique=False)
    op.create_table(
        "files",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_version_id", sa.UUID(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column(
            "language",
            sa.Enum(
                "python",
                "javascript",
                "typescript",
                "tsx",
                "jsx",
                "json",
                "yaml",
                "markdown",
                "html",
                "css",
                "shell",
                "sql",
                "unknown",
                name="language",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("loc", sa.Integer(), nullable=False),
        sa.Column("is_test", sa.Boolean(), nullable=False),
        sa.Column("is_generated", sa.Boolean(), nullable=False),
        sa.Column("is_vendored", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["repository_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_files_repository_version_id_repository_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_files")),
        sa.UniqueConstraint(
            "repository_version_id", "path", name="uq_files_repository_version_id_path"
        ),
    )
    op.create_index("ix_files_path", "files", ["path"], unique=False)
    op.create_table(
        "messages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "user", "assistant", "system", name="messagerole", native_enum=False, length=48
            ),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_messages_conversation_id_conversations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_messages")),
    )
    op.create_index("ix_messages_conversation_id", "messages", ["conversation_id"], unique=False)

    # ---- level 5: -> files, analysis_jobs ----------------------------------------------------
    op.create_table(
        "file_metrics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("file_id", sa.UUID(), nullable=False),
        sa.Column("loc", sa.Integer(), nullable=False),
        sa.Column("complexity", sa.Integer(), nullable=False),
        sa.Column("fan_in", sa.Integer(), nullable=False),
        sa.Column("fan_out", sa.Integer(), nullable=False),
        sa.Column("commit_count", sa.Integer(), nullable=False),
        sa.Column("churn_30d", sa.Integer(), nullable=False),
        sa.Column("churn_90d", sa.Integer(), nullable=False),
        sa.Column("author_count", sa.Integer(), nullable=False),
        sa.Column("last_modified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hotspot_score", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name=op.f("fk_file_metrics_file_id_files"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_file_metrics")),
        sa.UniqueConstraint("file_id", name="uq_file_metrics_file_id"),
    )
    op.create_table(
        "pr_analyses",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("pull_request_id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("analysis_job_id", sa.UUID(), nullable=True),
        sa.Column("base_sha", sa.String(), nullable=False),
        sa.Column("head_sha", sa.String(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "running",
                "completed",
                "failed",
                name="analysisstatus",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("risk_score", sa.Float(), nullable=True),
        sa.Column(
            "risk_level",
            sa.Enum(
                "low", "medium", "high", "critical", name="risklevel", native_enum=False, length=48
            ),
            nullable=True,
        ),
        sa.Column("risk_breakdown", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("ml_defect_probability", sa.Float(), nullable=True),
        sa.Column("blast_radius", sa.Integer(), nullable=False),
        sa.Column("files_changed", sa.Integer(), nullable=False),
        sa.Column("symbols_changed", sa.Integer(), nullable=False),
        sa.Column("symbols_affected", sa.Integer(), nullable=False),
        sa.Column("apis_affected", sa.Integer(), nullable=False),
        sa.Column("tests_affected", sa.Integer(), nullable=False),
        sa.Column("findings_count", sa.Integer(), nullable=False),
        sa.Column("published_findings_count", sa.Integer(), nullable=False),
        sa.Column("summary_markdown", sa.Text(), nullable=True),
        sa.Column("impact_graph", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("signals", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("llm_model", sa.String(), nullable=True),
        sa.Column("llm_tokens_in", sa.Integer(), nullable=False),
        sa.Column("llm_tokens_out", sa.Integer(), nullable=False),
        sa.Column("llm_cost_usd", sa.Float(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("check_run_id", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["analysis_job_id"],
            ["analysis_jobs.id"],
            name=op.f("fk_pr_analyses_analysis_job_id_analysis_jobs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["pull_request_id"],
            ["pull_requests.id"],
            name=op.f("fk_pr_analyses_pull_request_id_pull_requests"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_pr_analyses_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pr_analyses")),
        sa.UniqueConstraint(
            "pull_request_id", "head_sha", name="uq_pr_analyses_pull_request_id_head_sha"
        ),
    )
    op.create_index(
        "ix_pr_analyses_pull_request_id", "pr_analyses", ["pull_request_id"], unique=False
    )
    op.create_index("ix_pr_analyses_repository_id", "pr_analyses", ["repository_id"], unique=False)
    op.create_table(
        "symbols",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_version_id", sa.UUID(), nullable=False),
        sa.Column("file_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("qualified_name", sa.String(), nullable=False),
        sa.Column(
            "type",
            sa.Enum(
                "function",
                "method",
                "class",
                "interface",
                "variable",
                "constant",
                "module",
                "property",
                "type_alias",
                "enum",
                "api_endpoint",
                name="symboltype",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column(
            "language",
            sa.Enum(
                "python",
                "javascript",
                "typescript",
                "tsx",
                "jsx",
                "json",
                "yaml",
                "markdown",
                "html",
                "css",
                "shell",
                "sql",
                "unknown",
                name="language",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("start_byte", sa.Integer(), nullable=False),
        sa.Column("end_byte", sa.Integer(), nullable=False),
        sa.Column("parent_symbol_id", sa.UUID(), nullable=True),
        sa.Column("docstring", sa.Text(), nullable=True),
        sa.Column("is_exported", sa.Boolean(), nullable=False),
        sa.Column("is_test", sa.Boolean(), nullable=False),
        sa.Column("is_async", sa.Boolean(), nullable=False),
        sa.Column("decorators", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("parameters", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("return_type", sa.String(), nullable=True),
        sa.Column("body_fingerprint", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["file_id"], ["files.id"], name=op.f("fk_symbols_file_id_files"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["parent_symbol_id"],
            ["symbols.id"],
            name=op.f("fk_symbols_parent_symbol_id_symbols"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["repository_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_symbols_repository_version_id_repository_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_symbols")),
    )
    op.create_index("ix_symbols_file_id", "symbols", ["file_id"], unique=False)
    op.create_index("ix_symbols_name", "symbols", ["name"], unique=False)
    op.create_index("ix_symbols_qualified_name", "symbols", ["qualified_name"], unique=False)
    op.create_index(
        "ix_symbols_repository_version_id", "symbols", ["repository_version_id"], unique=False
    )
    op.create_index(
        "ix_symbols_repository_version_id_name",
        "symbols",
        ["repository_version_id", "name"],
        unique=False,
    )
    op.create_index(
        "ix_symbols_repository_version_id_qualified_name",
        "symbols",
        ["repository_version_id", "qualified_name"],
        unique=False,
    )

    # ---- level 6: -> pr_analyses, symbols ----------------------------------------------------
    op.create_table(
        "findings",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("pr_analysis_id", sa.UUID(), nullable=False),
        sa.Column("pull_request_id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("symbol_id", sa.UUID(), nullable=True),
        sa.Column("file_path", sa.String(), nullable=False),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("end_line", sa.Integer(), nullable=True),
        sa.Column(
            "severity",
            sa.Enum(
                "info",
                "low",
                "medium",
                "high",
                "critical",
                name="severity",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column(
            "category",
            sa.Enum(
                "breaking_change",
                "missing_test",
                "dependency_risk",
                "complexity",
                "security",
                "lint",
                "type_error",
                "performance",
                "architecture",
                "documentation",
                "duplication",
                "vulnerable_dependency",
                "other",
                name="findingcategory",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Enum(
                "graph_analysis",
                "static_analysis",
                "test_analysis",
                "risk_engine",
                "llm",
                "ml",
                name="findingsource",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "published",
                "suppressed",
                "resolved",
                name="findingstatus",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("suggested_action", sa.Text(), nullable=True),
        sa.Column("suggested_tests", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("rule_id", sa.String(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("github_comment_id", sa.BigInteger(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["pr_analysis_id"],
            ["pr_analyses.id"],
            name=op.f("fk_findings_pr_analysis_id_pr_analyses"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["pull_request_id"],
            ["pull_requests.id"],
            name=op.f("fk_findings_pull_request_id_pull_requests"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_findings_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["symbol_id"],
            ["symbols.id"],
            name=op.f("fk_findings_symbol_id_symbols"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_findings")),
        sa.UniqueConstraint(
            "pr_analysis_id", "dedupe_key", name="uq_findings_pr_analysis_id_dedupe_key"
        ),
    )
    op.create_index("ix_findings_category", "findings", ["category"], unique=False)
    op.create_index("ix_findings_dedupe_key", "findings", ["dedupe_key"], unique=False)
    op.create_index("ix_findings_pr_analysis_id", "findings", ["pr_analysis_id"], unique=False)
    op.create_index("ix_findings_pull_request_id", "findings", ["pull_request_id"], unique=False)
    op.create_index("ix_findings_repository_id", "findings", ["repository_id"], unique=False)
    op.create_index("ix_findings_severity", "findings", ["severity"], unique=False)
    op.create_table(
        "impact_analyses",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("repository_version_id", sa.UUID(), nullable=False),
        sa.Column("root_symbol_id", sa.UUID(), nullable=True),
        sa.Column("root_qualified_name", sa.String(), nullable=False),
        sa.Column("direct_dependents", sa.Integer(), nullable=False),
        sa.Column("indirect_dependents", sa.Integer(), nullable=False),
        sa.Column("max_depth", sa.Integer(), nullable=False),
        sa.Column("files_affected", sa.Integer(), nullable=False),
        sa.Column("apis_affected", sa.Integer(), nullable=False),
        sa.Column("tests_affected", sa.Integer(), nullable=False),
        sa.Column("blast_radius", sa.Integer(), nullable=False),
        sa.Column(
            "risk_level",
            sa.Enum(
                "low", "medium", "high", "critical", name="risklevel", native_enum=False, length=48
            ),
            nullable=False,
        ),
        sa.Column("graph", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_impact_analyses_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repository_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_impact_analyses_repository_version_id_repository_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["root_symbol_id"],
            ["symbols.id"],
            name=op.f("fk_impact_analyses_root_symbol_id_symbols"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_impact_analyses")),
    )
    op.create_index(
        "ix_impact_analyses_repository_id", "impact_analyses", ["repository_id"], unique=False
    )
    op.create_table(
        "relationships",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_version_id", sa.UUID(), nullable=False),
        sa.Column("source_symbol_id", sa.UUID(), nullable=False),
        sa.Column("target_symbol_id", sa.UUID(), nullable=True),
        sa.Column("target_name", sa.String(), nullable=True),
        sa.Column("target_module", sa.String(), nullable=True),
        sa.Column(
            "type",
            sa.Enum(
                "imports",
                "calls",
                "extends",
                "implements",
                "defines",
                "exposes",
                "uses",
                "tests",
                name="relationshiptype",
                native_enum=False,
                length=48,
            ),
            nullable=False,
        ),
        sa.Column("resolved", sa.Boolean(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("source_file_id", sa.UUID(), nullable=True),
        sa.Column("target_file_id", sa.UUID(), nullable=True),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["repository_version_id"],
            ["repository_versions.id"],
            name=op.f("fk_relationships_repository_version_id_repository_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_file_id"],
            ["files.id"],
            name=op.f("fk_relationships_source_file_id_files"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_symbol_id"],
            ["symbols.id"],
            name=op.f("fk_relationships_source_symbol_id_symbols"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_file_id"],
            ["files.id"],
            name=op.f("fk_relationships_target_file_id_files"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["target_symbol_id"],
            ["symbols.id"],
            name=op.f("fk_relationships_target_symbol_id_symbols"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_relationships")),
    )
    op.create_index(
        "ix_relationships_repository_version_id",
        "relationships",
        ["repository_version_id"],
        unique=False,
    )
    op.create_index(
        "ix_relationships_source_symbol_id", "relationships", ["source_symbol_id"], unique=False
    )
    op.create_index(
        "ix_relationships_target_symbol_id", "relationships", ["target_symbol_id"], unique=False
    )
    op.create_index("ix_relationships_type", "relationships", ["type"], unique=False)
    op.create_table(
        "symbol_metrics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("symbol_id", sa.UUID(), nullable=False),
        sa.Column("cyclomatic_complexity", sa.Integer(), nullable=False),
        sa.Column("cognitive_complexity", sa.Integer(), nullable=False),
        sa.Column("loc", sa.Integer(), nullable=False),
        sa.Column("parameter_count", sa.Integer(), nullable=False),
        sa.Column("max_nesting_depth", sa.Integer(), nullable=False),
        sa.Column("fan_in", sa.Integer(), nullable=False),
        sa.Column("fan_out", sa.Integer(), nullable=False),
        sa.Column("instability", sa.Float(), nullable=False),
        sa.Column("maintainability_index", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["symbol_id"],
            ["symbols.id"],
            name=op.f("fk_symbol_metrics_symbol_id_symbols"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_symbol_metrics")),
        sa.UniqueConstraint("symbol_id", name="uq_symbol_metrics_symbol_id"),
    )


def downgrade() -> None:
    """Drop all 19 tables in the exact reverse of :func:`upgrade`, emptying the schema.

    The highest dependency level goes first, so no table is ever dropped while another
    still references it.  Indexes are dropped explicitly ahead of their table to mirror
    ``upgrade()`` exactly; PostgreSQL would drop them with the table regardless.
    """
    # ---- level 6 -----------------------------------------------------------------------------
    op.drop_table("symbol_metrics")
    op.drop_index("ix_relationships_type", table_name="relationships")
    op.drop_index("ix_relationships_target_symbol_id", table_name="relationships")
    op.drop_index("ix_relationships_source_symbol_id", table_name="relationships")
    op.drop_index("ix_relationships_repository_version_id", table_name="relationships")
    op.drop_table("relationships")
    op.drop_index("ix_impact_analyses_repository_id", table_name="impact_analyses")
    op.drop_table("impact_analyses")
    op.drop_index("ix_findings_severity", table_name="findings")
    op.drop_index("ix_findings_repository_id", table_name="findings")
    op.drop_index("ix_findings_pull_request_id", table_name="findings")
    op.drop_index("ix_findings_pr_analysis_id", table_name="findings")
    op.drop_index("ix_findings_dedupe_key", table_name="findings")
    op.drop_index("ix_findings_category", table_name="findings")
    op.drop_table("findings")

    # ---- level 5 -----------------------------------------------------------------------------
    op.drop_index("ix_symbols_repository_version_id_qualified_name", table_name="symbols")
    op.drop_index("ix_symbols_repository_version_id_name", table_name="symbols")
    op.drop_index("ix_symbols_repository_version_id", table_name="symbols")
    op.drop_index("ix_symbols_qualified_name", table_name="symbols")
    op.drop_index("ix_symbols_name", table_name="symbols")
    op.drop_index("ix_symbols_file_id", table_name="symbols")
    op.drop_table("symbols")
    op.drop_index("ix_pr_analyses_repository_id", table_name="pr_analyses")
    op.drop_index("ix_pr_analyses_pull_request_id", table_name="pr_analyses")
    op.drop_table("pr_analyses")
    op.drop_table("file_metrics")

    # ---- level 4 -----------------------------------------------------------------------------
    op.drop_index("ix_messages_conversation_id", table_name="messages")
    op.drop_table("messages")
    op.drop_index("ix_files_path", table_name="files")
    op.drop_table("files")
    op.drop_index("ix_analysis_jobs_status", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_repository_id", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_idempotency_key", table_name="analysis_jobs")
    op.drop_table("analysis_jobs")

    # ---- level 3 -----------------------------------------------------------------------------
    op.drop_index("ix_repository_versions_commit_sha", table_name="repository_versions")
    op.drop_table("repository_versions")
    op.drop_index("ix_pull_requests_repository_id", table_name="pull_requests")
    op.drop_index("ix_pull_requests_number", table_name="pull_requests")
    op.drop_table("pull_requests")
    op.drop_index("ix_conversations_repository_id", table_name="conversations")
    op.drop_table("conversations")

    # ---- level 2 -----------------------------------------------------------------------------
    op.drop_index("ix_repositories_full_name", table_name="repositories")
    op.drop_table("repositories")

    # ---- level 1 -----------------------------------------------------------------------------
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
    op.drop_table("risk_profiles")
    op.drop_index("ix_github_installations_installation_id", table_name="github_installations")
    op.drop_table("github_installations")

    # ---- level 0 -----------------------------------------------------------------------------
    op.drop_index("ix_webhook_events_event_type", table_name="webhook_events")
    op.drop_index("ix_webhook_events_delivery_id", table_name="webhook_events")
    op.drop_table("webhook_events")
    op.drop_table("organizations")
