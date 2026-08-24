# CodeLens AI — Database

PostgreSQL 16. SQLAlchemy 2.0 (sync, shared by the API and the Celery workers — `ADR-0005`).
Migrations with Alembic. 19 tables, ~295 columns.

Verified against a live PostgreSQL 16 instance: **19 tables, 295 columns, 48 indexes,
36 foreign keys, 15 unique constraints.**

---

## 1. Conventions

| Concern | Choice | Rationale |
|---|---|---|
| Primary keys | `uuid` (UUIDv4), client-generated | Non-enumerable in URLs; lets a worker build 50k symbols *and* their edges in one pass with no round-trip for generated ids (`ADR-0015`) |
| Timestamps | `timestamptz`, `created_at` / `updated_at` | Always UTC; `server_default now()` |
| Enums | `VARCHAR` via `sa.Enum(..., native_enum=False)` | Stores the lowercase *value*; avoids PostgreSQL enum types, which make Alembic migrations painful |
| JSON | `jsonb` | Indexable, and used for genuinely open-ended payloads only |
| Deletes | `ON DELETE CASCADE` down the ownership chain | A deleted repository takes its versions, symbols and edges with it |
| Naming | `uq_*` / `ix_*` named explicitly | Keeps Alembic autogenerate stable |

---

## 2. Entity model

```mermaid
erDiagram
    organizations ||--o{ users : has
    organizations ||--o{ github_installations : has
    organizations ||--o{ repositories : owns
    github_installations ||--o{ repositories : covers

    repositories ||--o{ repository_versions : "indexed as"
    repositories ||--o{ pull_requests : has
    repositories ||--o{ analysis_jobs : schedules
    repositories ||--o{ conversations : scopes

    repository_versions ||--o{ files : contains
    repository_versions ||--o{ symbols : contains
    repository_versions ||--o{ relationships : contains

    files ||--o{ symbols : declares
    files ||--|| file_metrics : measured_by
    symbols ||--|| symbol_metrics : measured_by
    symbols ||--o{ relationships : "source of"

    pull_requests ||--o{ pr_analyses : "analysed as"
    pr_analyses ||--o{ findings : produces
    analysis_jobs ||--o| pr_analyses : produces

    conversations ||--o{ messages : contains
    risk_profiles ||--o{ repositories : configures
```

Three ownership chains matter:

1. **Tenancy** — `organizations → repositories → everything`. Every repository-scoped query
   filters on `organization_id`, directly or by joining `repositories` (`ADR-0014`).
2. **Versioning** — `repositories → repository_versions → files → symbols → relationships`.
   A version is one commit's complete indexed snapshot. Nothing mutates in place; a new commit
   creates a new version, which is what makes historical comparison possible.
3. **Review** — `pull_requests → pr_analyses → findings`. One analysis per `head_sha`.

---

## 3. Tables

### Tenancy

**`organizations`** — `name`, `slug` (unique), `github_login`, `plan`, `settings`
**`users`** — `organization_id`, `email` (unique), `hashed_password`, `role`, `github_user_id`
**`github_installations`** — `installation_id` (unique, from GitHub), `account_login`,
`permissions`, `repository_selection`, `suspended_at`. Only the installation id is stored;
access tokens are minted on demand and cached in Redis, never persisted (`ADR-0012`).

### Repository and code model

**`repositories`** — `organization_id`, `github_repo_id`, `full_name`, `default_branch`,
`analysis_enabled`, `last_indexed_sha`, `risk_profile_id`.
`UNIQUE(organization_id, github_repo_id)`.

**`repository_versions`** — `repository_id`, `commit_sha`, `branch`, `status`, `is_baseline`,
`file_count`, `symbol_count`, `relationship_count`, `indexed_at`.
`UNIQUE(repository_id, commit_sha)` — this is what makes re-indexing the same commit a no-op.

**`files`** — `repository_version_id`, `path`, `language`, `content_hash`, `loc`, `is_test`,
`is_generated`, `is_vendored`. `UNIQUE(repository_version_id, path)`.

**`symbols`** — the core row. `repository_version_id` (denormalised so scoping never needs a
join), `file_id`, `name`, `qualified_name`, `type`, `signature`, `start_line`, `end_line`,
`start_byte`, `end_byte`, `parent_symbol_id`, `decorators`, `parameters`, `return_type`,
`is_exported`, `is_test`, `body_fingerprint`.

`body_fingerprint` is a SHA-256 of the symbol body with comments stripped, string contents
blanked and whitespace collapsed. It is how the diff engine separates *reformatting* from
*logic change* from *signature change*.

**`relationships`** — the dependency graph. `source_symbol_id`, `target_symbol_id` (nullable),
`target_name`, `type`, `resolved`, `confidence`, `line`.

Two design points worth stating explicitly:

- **Edge direction is dependent → dependency.** "What breaks if I change X" is a traversal of
  X's *predecessors*.
- **Unresolved edges are kept**, with `target_symbol_id = NULL` and `target_name` set. Dropping
  them would make the graph look more confident than it is; keeping them lets the resolution
  rate be measured and lets findings degrade their confidence honestly.

**`symbol_metrics`** / **`file_metrics`** — complexity, LOC, fan-in/out, instability,
maintainability; plus churn, author count and `hotspot_score` at the file level.

### Review

**`pull_requests`** — `github_pr_id`, `number`, `base_sha`, `head_sha`, `status`, counts.
`UNIQUE(repository_id, github_pr_id)`.

**`pr_analyses`** — one row per analysed commit: `risk_score`, `risk_level`, `risk_breakdown`,
`ml_defect_probability`, `blast_radius`, the affected counts, `summary_markdown`,
`impact_graph`, `signals`, `llm_tokens_*`, `llm_cost_usd`, `duration_ms`, `check_run_id`.
`UNIQUE(pull_request_id, head_sha)` — the idempotency backstop (`ADR-0007`).

**`findings`** — `severity`, `confidence`, `category`, `source`, `status`, `title`, `message`,
`explanation`, `evidence` (jsonb), `suggested_action`, `dedupe_key`, `github_comment_id`.
`UNIQUE(pr_analysis_id, dedupe_key)`.

Findings that the filter rejects are **stored with `status = SUPPRESSED`**, not discarded.
That is what turns "is the bot noisy?" from an opinion into a query (`ADR-0009`).

### Operations

**`analysis_jobs`** — `job_type`, `status`, `idempotency_key` (unique), `commit_sha`,
`base_sha`, `attempt`, `max_attempts`, `stage`, `stages` (jsonb timeline), `locked_by`,
`lock_expires_at`, timings. The durable record behind every Celery task.

**`webhook_events`** — `delivery_id` (unique), `event_type`, `payload`, `processed`.
GitHub's at-least-once delivery becomes effectively-once because a repeat `delivery_id`
short-circuits on the unique violation.

**`impact_analyses`**, **`risk_profiles`**, **`conversations`**, **`messages`**.

---

## 4. The recursive traversal

Impact analysis is a bounded reverse walk of `relationships`, done in the database rather
than by pulling the graph into Python:

```sql
WITH RECURSIVE impact AS (
    -- seed: the symbols the pull request changed
    SELECT r.source_symbol_id AS symbol_id,
           1                  AS depth,
           ARRAY[r.target_symbol_id, r.source_symbol_id] AS path
    FROM   relationships r
    WHERE  r.repository_version_id = :version_id
      AND  r.target_symbol_id = ANY(:changed_symbol_ids)
      AND  r.type = ANY(:relationship_types)

    UNION ALL

    -- step: whoever depends on something already impacted
    SELECT r.source_symbol_id,
           i.depth + 1,
           i.path || r.source_symbol_id
    FROM   relationships r
    JOIN   impact i ON r.target_symbol_id = i.symbol_id
    WHERE  r.repository_version_id = :version_id
      AND  i.depth < :max_depth
      AND  NOT r.source_symbol_id = ANY(i.path)   -- cycle guard
)
SELECT symbol_id, MIN(depth) AS depth
FROM   impact
GROUP  BY symbol_id
LIMIT  :limit;
```

Three details carry the weight:

- **`NOT ... = ANY(path)`** — real codebases contain cycles. Without the path check this
  recurses until the depth limit on every cycle, wasting most of the work.
- **`MIN(depth)`** — a symbol reachable by several routes should report its *shortest* distance
  from the change; that is what the UI colours by.
- **`repository_version_id` on both arms** — the tenant/version filter is applied at every
  step, not just the seed, so a traversal can never wander into another snapshot.

Supporting indexes: `(repository_version_id, type)`, `(source_symbol_id)`, `(target_symbol_id)`.

---

## 5. Write path and volume

A single indexing run inserts on the order of 20k files, 200k symbols and 500k edges. It is
therefore a **bulk path, not an ORM path**:

1. Client-side `uuid4` for every row, so nothing needs `RETURNING`.
2. `session.execute(insert(Model), rows)` in chunks of ~1000.
3. Insert order follows the FK chain: files → symbols → relationships → metrics.
4. A `node_id → uuid` map (`"path::qualified_name"`) is built in memory and used to wire edges
   without a single lookup query. That string is the same id the analyzer, the API and the
   React graph all use.

The whole version is written in one transaction: a version is either fully indexed or not
present, never half-there.

---

## 6. Retention

`repository_versions` are pruned to the most recent few per repository (plus the baseline);
dropping a version cascades to its files, symbols, relationships and metrics, and the same
version id is used to delete the matching Qdrant points so the vector store cannot drift out
of sync with the database.

---

## 7. Migrations

```bash
make migrate                      # alembic upgrade head
make revision m="add xyz"         # autogenerate
```

Autogenerate is reliable here because enums are `VARCHAR`-backed and every constraint is
explicitly named. Review generated migrations before committing — autogenerate does not
detect renames, and it will happily emit a drop-and-create.

The API container runs `alembic upgrade head` before starting uvicorn, and the workers wait on
the API's health check, so the schema is guaranteed to exist before the first worker session.
