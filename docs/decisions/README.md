# Architecture Decision Records

Numbered, immutable records of the decisions that shape CodeLens. A reversal is a new ADR
that supersedes an old one; accepted ADRs are not edited.

| ADR | Title |
| --- | ----- |
| [0001](ADR-0001-record-architecture-decisions.md) | Record architecture decisions |
| [0002](ADR-0002-monorepo-with-independently-installable-python-packages.md) | Monorepo with independently installable Python packages |
| [0003](ADR-0003-postgresql-as-the-dependency-graph-store-not-neo4j.md) | PostgreSQL as the dependency-graph store, not Neo4j |
| [0004](ADR-0004-tree-sitter-as-the-parsing-layer.md) | Tree-sitter as the parsing layer |
| [0005](ADR-0005-synchronous-sqlalchemy-shared-by-the-api-and-the-workers.md) | Synchronous SQLAlchemy shared by the API and the workers |
| [0006](ADR-0006-celery-over-redis-for-asynchronous-analysis.md) | Celery over Redis for asynchronous analysis |
| [0007](ADR-0007-idempotency-keyed-on-job-type-repository-head-sha-base-sha.md) | Idempotency keyed on (job type, repository, head SHA, base SHA) |
| [0008](ADR-0008-deterministic-analysis-first-llm-second.md) | Deterministic analysis first, LLM second |
| [0009](ADR-0009-confidence-gated-finding-filter-before-anything-reaches-github.md) | Confidence-gated finding filter before anything reaches GitHub |
| [0010](ADR-0010-qdrant-for-semantic-retrieval-with-hybrid-search.md) | Qdrant for semantic retrieval, with hybrid search |
| [0011](ADR-0011-pluggable-llm-and-embedding-providers-offline-mock-by-default.md) | Pluggable LLM and embedding providers, offline mock by default |
| [0012](ADR-0012-github-app-installation-auth-not-stored-user-tokens.md) | GitHub App installation auth, not stored user tokens |
| [0013](ADR-0013-never-execute-code-from-an-analysed-repository.md) | Never execute code from an analysed repository |
| [0014](ADR-0014-multi-tenancy-by-organization-scoping-in-a-shared-schema.md) | Multi-tenancy by organization scoping in a shared schema |
| [0015](ADR-0015-uuid-primary-keys.md) | UUID primary keys |
| [0016](ADR-0016-incremental-pr-analysis-against-a-baseline-index.md) | Incremental PR analysis against a baseline index |
