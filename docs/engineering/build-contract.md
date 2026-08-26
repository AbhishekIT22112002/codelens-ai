# CodeLens AI — Build Contract (normative)

This document is the **single source of truth** for module paths, names, signatures, enum
values, and database columns. Every file in the repository must conform to it. If code and
this document disagree, the code is wrong.

Product spec: `product/requirements-source.md` in the private internal-docs repository
(https://github.com/AbhishekIT22112002/codelens-docs) — section 1..58 of the second half,
"GitHub PR Risk & Code Intelligence Platform". The first half of that document is a
superseded earlier plan kept for provenance.

---

## 0. Global conventions

- **Python**: targets 3.12 (containers run `python:3.12-slim`) but **all code must also run
  on 3.11**, because CI and local verification use 3.11. Therefore: do **not** use PEP 695
  syntax (`class Page[T]`, `type X = ...`), `typing.override`, or any other 3.12-only
  feature. Use `Generic[T]` / `TypeVar` and `typing_extensions` where needed.
  Line length 100. Full type hints. `from __future__ import annotations`
  at the top of every module.
- **SQLAlchemy 2.0 sync** everywhere (API + workers share the same models and session
  factory). FastAPI endpoints that touch the DB are declared with `def` (not `async def`)
  so Starlette runs them in a threadpool. Endpoints that only do async I/O (httpx, LLM)
  may be `async def` but must not hold a `Session`.
- **IDs**: `uuid.UUID` primary keys, `default=uuid.uuid4`, column type
  `sqlalchemy.dialects.postgresql.UUID(as_uuid=True)`.
- **Enums**: declared in `app/models/enums.py` as `class X(str, Enum)`. Persisted with
  `sa.Enum(X, native_enum=False, length=48, validate_strings=True)` so Alembic never needs
  to manage PostgreSQL enum types.
- **Timestamps**: `created_at` / `updated_at`, `DateTime(timezone=True)`,
  `server_default=sa.func.now()`, `onupdate=sa.func.now()` for `updated_at`. All datetimes
  are timezone-aware UTC.
- **JSON**: use `sqlalchemy.dialects.postgresql.JSONB`.
- **Money/score floats**: `sa.Float`. Risk scores are `0..100` floats. Confidence is `0..1`.
- **Logging**: `structlog`. Get a logger with `from app.core.logging import get_logger` then
  `logger = get_logger(__name__)`.
- **Errors**: raise subclasses of `app.core.errors.CodeLensError`. FastAPI exception
  handlers registered in `app/main.py` map them to RFC-7807-ish JSON.
- **Never execute repository code.** Analysis is parse-only. Static-analysis tools are
  invoked as sandboxed subprocesses with `--no-install`-style flags, timeouts, and no
  network. No `npm install`, no `pip install`, no build scripts from the analyzed repo.
- **TypeScript**: strict mode. React function components. Named exports for hooks/utils,
  default export for page components.

---

## 1. Repository layout (authoritative)

```
codelens/
├── README.md
├── Makefile
├── docker-compose.yml
├── .env.example
├── .gitignore
├── .dockerignore
├── .github/workflows/{ci.yml,codeql.yml}
├── docs/
│   ├── engineering/build-contract.md      (this file)
│   ├── architecture.md
│   ├── api.md
│   ├── database.md
│   ├── security.md
│   ├── operations.md
│   ├── github-app.md
│   └── decisions/ADR-0001..ADR-0012*.md
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── requirements-dev.txt
│   ├── pyproject.toml            (tooling config only: ruff/mypy/pytest)
│   ├── alembic.ini
│   ├── alembic/{env.py,script.py.mako,versions/}
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py
│   │   ├── core/
│   │   ├── models/
│   │   ├── schemas/
│   │   ├── api/
│   │   ├── repositories/         (data-access layer, NOT git repos)
│   │   ├── services/
│   │   └── workers/
│   └── tests/
├── analyzer/
│   ├── pyproject.toml            (installable package `codelens-analyzer`)
│   ├── codelens_analyzer/
│   └── tests/
├── ml/
│   ├── pyproject.toml            (installable package `codelens-ml`)
│   ├── codelens_ml/
│   └── tests/
├── frontend/
│   ├── Dockerfile
│   ├── package.json
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── tailwind.config.js
│   ├── index.html
│   └── src/
└── infrastructure/
    ├── nginx/nginx.conf
    ├── monitoring/{prometheus.yml,grafana/...}
    └── terraform/
```

The backend Docker build context is the **repository root** (`dockerfile: backend/Dockerfile`)
so that `analyzer/` and `ml/` can be installed into the image.

---

## 2. Enums — `app/models/enums.py`

Exact member names (values are the lowercase/uppercase strings shown):

```python
class UserRole(str, Enum):        OWNER="owner"; ADMIN="admin"; MEMBER="member"

class Language(str, Enum):
    PYTHON="python"; JAVASCRIPT="javascript"; TYPESCRIPT="typescript"
    TSX="tsx"; JSX="jsx"; JSON="json"; YAML="yaml"; MARKDOWN="markdown"
    HTML="html"; CSS="css"; SHELL="shell"; SQL="sql"; UNKNOWN="unknown"

class SymbolType(str, Enum):
    FUNCTION="function"; METHOD="method"; CLASS="class"; INTERFACE="interface"
    VARIABLE="variable"; CONSTANT="constant"; MODULE="module"; PROPERTY="property"
    TYPE_ALIAS="type_alias"; ENUM="enum"; API_ENDPOINT="api_endpoint"

class RelationshipType(str, Enum):
    IMPORTS="imports"; CALLS="calls"; EXTENDS="extends"; IMPLEMENTS="implements"
    DEFINES="defines"; EXPOSES="exposes"; USES="uses"; TESTS="tests"

class RepositoryVersionStatus(str, Enum):
    PENDING="pending"; INDEXING="indexing"; INDEXED="indexed"; FAILED="failed"

class JobType(str, Enum):
    REPOSITORY_INDEX="repository_index"; PULL_REQUEST_ANALYSIS="pull_request_analysis"

class JobStatus(str, Enum):
    QUEUED="queued"; CLONING="cloning"; DIFFING="diffing"; PARSING="parsing"
    GRAPH_BUILDING="graph_building"; INDEXING="indexing"
    STATIC_ANALYSIS="static_analysis"; RISK_ANALYSIS="risk_analysis"
    AI_REASONING="ai_reasoning"; PUBLISHING="publishing"
    COMPLETED="completed"; FAILED="failed"; CANCELLED="cancelled"
    DEAD_LETTER="dead_letter"

class PullRequestStatus(str, Enum):  OPEN="open"; CLOSED="closed"; MERGED="merged"

class AnalysisStatus(str, Enum):
    PENDING="pending"; RUNNING="running"; COMPLETED="completed"; FAILED="failed"

class Severity(str, Enum):
    INFO="info"; LOW="low"; MEDIUM="medium"; HIGH="high"; CRITICAL="critical"

class RiskLevel(str, Enum):
    LOW="low"; MEDIUM="medium"; HIGH="high"; CRITICAL="critical"

class FindingCategory(str, Enum):
    BREAKING_CHANGE="breaking_change"; MISSING_TEST="missing_test"
    DEPENDENCY_RISK="dependency_risk"; COMPLEXITY="complexity"; SECURITY="security"
    LINT="lint"; TYPE_ERROR="type_error"; PERFORMANCE="performance"
    ARCHITECTURE="architecture"; DOCUMENTATION="documentation"
    DUPLICATION="duplication"; VULNERABLE_DEPENDENCY="vulnerable_dependency"
    OTHER="other"

class FindingSource(str, Enum):
    GRAPH_ANALYSIS="graph_analysis"; STATIC_ANALYSIS="static_analysis"
    TEST_ANALYSIS="test_analysis"; RISK_ENGINE="risk_engine"; LLM="llm"; ML="ml"

class FindingStatus(str, Enum):
    PENDING="pending"; PUBLISHED="published"; SUPPRESSED="suppressed"
    RESOLVED="resolved"

class ChangeType(str, Enum):
    ADDED="added"; MODIFIED="modified"; DELETED="deleted"; RENAMED="renamed"

class MessageRole(str, Enum): USER="user"; ASSISTANT="assistant"; SYSTEM="system"
```

`RiskLevel` thresholds (`app/services/risk/weights.py::level_for_score`):
`0–30 LOW`, `31–60 MEDIUM`, `61–80 HIGH`, `81–100 CRITICAL`.

---

## 3. Database schema — `app/models/`

One module per aggregate; every module re-exported from `app/models/__init__.py`.
`app/models/base.py` defines:

```python
class Base(DeclarativeBase): ...
class UUIDMixin:       id: Mapped[uuid.UUID]
class TimestampMixin:  created_at, updated_at
```

Tables (`__tablename__` in bold). All FKs are `ondelete="CASCADE"` unless noted.

**organizations** — `id, name, slug(unique), github_login(unique,null), plan(str,default="free"), settings(JSONB,default={}), created_at, updated_at`

**users** — `id, organization_id(FK organizations), email(unique,index), hashed_password(null), full_name(null), role(UserRole,default MEMBER), github_user_id(BigInt,null,unique), github_login(null), avatar_url(null), is_active(bool,default True), last_login_at(null), created_at, updated_at`

**github_installations** — `id, organization_id(FK organizations), installation_id(BigInt,unique,index), account_login, account_id(BigInt), account_type, target_type, permissions(JSONB), events(JSONB), repository_selection(str), suspended_at(null), deleted_at(null), created_at, updated_at`

**repositories** — `id, organization_id(FK), installation_id(FK github_installations, null, ondelete SET NULL), github_repo_id(BigInt), full_name(index), name, owner, default_branch(default "main"), is_private(bool), clone_url, html_url, primary_language(null), is_active(bool,default True), analysis_enabled(bool,default True), last_indexed_at(null), last_indexed_sha(null), risk_profile_id(FK risk_profiles,null,SET NULL), settings(JSONB,default={}), created_at, updated_at` — `UniqueConstraint(organization_id, github_repo_id)`

**repository_versions** — `id, repository_id(FK), commit_sha(String(40),index), branch(null), status(RepositoryVersionStatus), is_baseline(bool,default False), parent_version_id(self FK,null,SET NULL), file_count(int,default 0), symbol_count(int,default 0), relationship_count(int,default 0), indexed_at(null), duration_ms(int,null), error(Text,null), created_at, updated_at` — `UniqueConstraint(repository_id, commit_sha)`

**files** — `id, repository_version_id(FK), path(index), language(Language), content_hash(String(64)), size_bytes(int), loc(int), is_test(bool), is_generated(bool), is_vendored(bool), created_at` — `UniqueConstraint(repository_version_id, path)`

**symbols** — `id, repository_version_id(FK,index), file_id(FK files,index), name(index), qualified_name(index), type(SymbolType), language(Language), signature(Text,null), start_line, end_line, start_byte, end_byte, parent_symbol_id(self FK,null,SET NULL), docstring(Text,null), is_exported(bool), is_test(bool), is_async(bool,default False), decorators(JSONB,default=[]), parameters(JSONB,default=[]), return_type(null), body_fingerprint(String(64),null), created_at` — index `(repository_version_id, name)`, `(repository_version_id, qualified_name)`

**relationships** — `id, repository_version_id(FK,index), source_symbol_id(FK symbols,index), target_symbol_id(FK symbols,null,index,SET NULL), target_name(null), target_module(null), type(RelationshipType,index), resolved(bool), confidence(Float,default 1.0), source_file_id(FK files,null,SET NULL), target_file_id(FK files,null,SET NULL), line(int,null), created_at`

**symbol_metrics** — `id, symbol_id(FK symbols,unique), cyclomatic_complexity(int), cognitive_complexity(int), loc(int), parameter_count(int), max_nesting_depth(int), fan_in(int), fan_out(int), instability(Float), maintainability_index(Float), created_at`

**file_metrics** — `id, file_id(FK files,unique), loc(int), complexity(int), fan_in(int), fan_out(int), commit_count(int,default 0), churn_30d(int,default 0), churn_90d(int,default 0), author_count(int,default 0), last_modified_at(null), hotspot_score(Float,default 0.0), created_at`

**pull_requests** — `id, repository_id(FK,index), github_pr_id(BigInt), number(int,index), title, body(Text,null), author_login(null), author_avatar_url(null), base_ref, head_ref, base_sha(String(40)), head_sha(String(40)), status(PullRequestStatus), is_draft(bool), additions(int), deletions(int), changed_files(int), html_url, opened_at(null), closed_at(null), merged_at(null), created_at, updated_at` — `UniqueConstraint(repository_id, github_pr_id)`

**pr_analyses** — `id, pull_request_id(FK,index), repository_id(FK,index), analysis_job_id(FK analysis_jobs,null,SET NULL), base_sha, head_sha, status(AnalysisStatus), risk_score(Float,null), risk_level(RiskLevel,null), risk_breakdown(JSONB,default={}), ml_defect_probability(Float,null), blast_radius(int,default 0), files_changed(int,default 0), symbols_changed(int,default 0), symbols_affected(int,default 0), apis_affected(int,default 0), tests_affected(int,default 0), findings_count(int,default 0), published_findings_count(int,default 0), summary_markdown(Text,null), impact_graph(JSONB,default={}), signals(JSONB,default={}), llm_model(null), llm_tokens_in(int,default 0), llm_tokens_out(int,default 0), llm_cost_usd(Float,default 0.0), duration_ms(int,null), check_run_id(BigInt,null), error(Text,null), created_at, completed_at(null), updated_at` — `UniqueConstraint(pull_request_id, head_sha)`

**findings** — `id, pr_analysis_id(FK,index), pull_request_id(FK,index), repository_id(FK,index), symbol_id(FK symbols,null,SET NULL), file_path, line(int,null), end_line(int,null), severity(Severity,index), confidence(Float), category(FindingCategory,index), source(FindingSource), status(FindingStatus,default PENDING), title, message(Text), explanation(Text,null), evidence(JSONB,default=[]), suggested_action(Text,null), suggested_tests(JSONB,default=[]), rule_id(null), dedupe_key(String(64),index), github_comment_id(BigInt,null), published_at(null), created_at` — `UniqueConstraint(pr_analysis_id, dedupe_key)`

**analysis_jobs** — `id, repository_id(FK,index), pull_request_id(FK,null,SET NULL), repository_version_id(FK,null,SET NULL), job_type(JobType), status(JobStatus,index), idempotency_key(String(128),unique,index), commit_sha(String(40)), base_sha(String(40),null), attempt(int,default 0), max_attempts(int,default 3), celery_task_id(null), progress(int,default 0), stage(null), stages(JSONB,default=[]), error(Text,null), error_type(null), locked_by(null), locked_at(null), lock_expires_at(null), queued_at(null), started_at(null), completed_at(null), duration_ms(int,null), created_at, updated_at`

**webhook_events** — `id, delivery_id(String(128),unique,index), event_type(index), action(null), installation_id(BigInt,null), repository_full_name(null), payload(JSONB), processed(bool,default False), processing_error(Text,null), received_at, processed_at(null)`

**impact_analyses** — `id, repository_id(FK,index), repository_version_id(FK), root_symbol_id(FK symbols,null,SET NULL), root_qualified_name, direct_dependents(int), indirect_dependents(int), max_depth(int), files_affected(int), apis_affected(int), tests_affected(int), blast_radius(int), risk_level(RiskLevel), graph(JSONB), created_at`

**risk_profiles** — `id, organization_id(FK,null,SET NULL), name, is_default(bool), weights(JSONB), thresholds(JSONB), created_at, updated_at`

**conversations** — `id, repository_id(FK,index), user_id(FK users,null,SET NULL), title, created_at, updated_at`

**messages** — `id, conversation_id(FK,index), role(MessageRole), content(Text), citations(JSONB,default=[]), tokens_in(int,default 0), tokens_out(int,default 0), model(null), created_at`

**Tenant isolation rule:** every data-access function that reads repository-scoped data
takes `organization_id: uuid.UUID` and filters on it (directly or by joining
`repositories`). No endpoint may accept a `repository_id` without verifying it belongs to
the caller's organization — use `app.api.deps.get_repository_for_user`.

---

## 4. `app/core/`

- `config.py` — `class Settings(BaseSettings)` (pydantic-settings v2,
  `model_config = SettingsConfigDict(env_file=".env", extra="ignore")`) and a cached
  `get_settings() -> Settings`. Module-level `settings = get_settings()`.
  Fields (env var = UPPER name):
  `app_name, environment("development"), debug(bool), api_v1_prefix("/api/v1"),
  secret_key, access_token_expire_minutes(60*24), algorithm("HS256"),
  database_url, database_pool_size(10), database_max_overflow(20),
  redis_url, celery_broker_url, celery_result_backend,
  qdrant_url, qdrant_api_key(None), qdrant_collection("codelens_symbols"),
  github_app_id, github_app_private_key, github_app_private_key_path,
  github_webhook_secret, github_client_id, github_client_secret,
  github_api_url("https://api.github.com"), github_oauth_redirect_uri,
  llm_provider("mock"), llm_model("gpt-4o-mini"), llm_api_key(None),
  llm_base_url(None), llm_max_tokens(2048), llm_temperature(0.1),
  llm_timeout_seconds(60), llm_cost_per_1k_input, llm_cost_per_1k_output,
  ollama_base_url("http://ollama:11434"), ollama_model("qwen2.5-coder:3b"),
  ollama_embedding_model("nomic-embed-text"), ollama_keep_alive("10m"),
  ollama_num_ctx(8192),
  gemini_api_key(None), gemini_model("gemini-2.0-flash"),
  gemini_embedding_model("text-embedding-004"),
  gemini_base_url("https://generativelanguage.googleapis.com/v1beta"),
  embedding_provider("hash"), embedding_model("all-MiniLM-L6-v2"),
  embedding_dimension(384), embedding_batch_size(32),
  clone_dir("/tmp/codelens/repos"), max_repo_size_mb(500),
  max_file_size_kb(1024), max_files_per_repo(20000),
  analysis_timeout_seconds(900), clone_timeout_seconds(300),
  static_analysis_timeout_seconds(120),
  finding_confidence_threshold(0.7), max_inline_comments(15),
  min_severity_to_publish("medium"),
  rate_limit_per_minute(120), cors_origins(list[str]),
  frontend_url("http://localhost:5173"),
  otel_enabled(False), otel_exporter_otlp_endpoint(None),
  prometheus_enabled(True), log_level("INFO"), log_json(True)`
  Property `github_private_key_pem -> str | None` resolves key from value or path.
- `db.py` — `engine`, `SessionLocal = sessionmaker(...)`, `get_db()` FastAPI dependency
  (generator), and `session_scope()` contextmanager for workers.
- `security.py` — `hash_password(str)->str`, `verify_password(str,str)->bool` (using the
  `bcrypt` package directly, no passlib), `create_access_token(subject, extra=None)->str`,
  `decode_token(token)->dict`, `encrypt_secret/decrypt_secret` (Fernet from
  `secret_key`-derived key).
- `logging.py` — `configure_logging()`, `get_logger(name)`, `bind_request_context(...)`.
- `errors.py` — `CodeLensError(message, *, status_code=500, code="internal_error", details=None)`
  and subclasses `NotFoundError(404)`, `PermissionDeniedError(403)`, `AuthError(401)`,
  `ValidationError(422)`, `ConflictError(409)`, `RateLimitError(429)`,
  `ExternalServiceError(502)`, `AnalysisError(500)`.
- `celery_app.py` — `celery_app = Celery("codelens", broker=..., backend=...)`, task routes
  to queues `analysis`, `indexing`, `publish`, `default`; `task_acks_late=True`,
  `worker_prefetch_multiplier=1`, `task_track_started=True`.
- `rate_limit.py` — Redis fixed-window limiter, `RateLimiter.check(key, limit, window)`.
- `metrics.py` — Prometheus collectors:
  `ANALYSIS_DURATION(Histogram, labels=["job_type","status"])`,
  `QUEUE_LATENCY(Histogram)`, `FILES_PROCESSED(Counter)`, `PARSE_ERRORS(Counter, ["language"])`,
  `EMBEDDING_LATENCY(Histogram)`, `LLM_LATENCY(Histogram, ["model"])`,
  `LLM_TOKENS(Counter, ["model","direction"])`, `LLM_COST(Counter, ["model"])`,
  `WORKER_FAILURES(Counter, ["task"])`, `FINDINGS_EMITTED(Counter, ["severity","source"])`,
  `HTTP_REQUESTS(Counter,["method","path","status"])`, `JOBS_IN_FLIGHT(Gauge)`.
- `telemetry.py` — `setup_telemetry(app)` guarded by `settings.otel_enabled`; must
  no-op cleanly when OTel packages are absent.
- `deps.py` — shared non-HTTP dependencies (redis client factory, qdrant client factory).

## 5. `app/api/`

- `app/api/router.py` — `api_router = APIRouter()` including every v1 module.
- `app/api/deps.py` — `get_current_user`, `get_current_active_user`, `get_organization`,
  `get_repository_for_user(repository_id, ...) -> Repository`, `require_role(...)`,
  `get_pull_request_for_user`.
- Route modules under `app/api/v1/`: `auth.py, github.py, webhooks.py, repositories.py,
  pull_requests.py, analysis.py, jobs.py, graph.py, search.py, impact.py, assistant.py,
  health.py`.
- Mounted in `main.py` at `settings.api_v1_prefix` (`/api/v1`) and additionally at `/api`
  with `include_in_schema=False` for compatibility with the spec's URLs.

Endpoints (path is relative to the prefix):

```
POST   /auth/register            -> TokenResponse
POST   /auth/login               -> TokenResponse         (JSON body, not form)
POST   /auth/logout              -> {"status":"ok"}
GET    /auth/me                  -> UserRead

GET    /github/install           -> {"url": ...}          (302-able install URL)
GET    /github/callback          -> RedirectResponse to frontend
GET    /github/installations     -> list[InstallationRead]
POST   /github/installations/{installation_id}/sync -> list[RepositoryRead]
POST   /webhooks/github          -> {"status": "...", "job_id": ...}

GET    /repositories                    -> Page[RepositoryRead]
POST   /repositories                    -> RepositoryRead        (connect by full_name)
GET    /repositories/{id}               -> RepositoryDetail
PATCH  /repositories/{id}               -> RepositoryRead
DELETE /repositories/{id}               -> 204
GET    /repositories/{id}/health        -> RepositoryHealth
GET    /repositories/{id}/hotspots      -> list[HotspotRead]

POST   /repositories/{id}/analyze       -> JobRead            (202)
GET    /repositories/{id}/analysis      -> RepositoryVersionRead | 404
GET    /jobs/{job_id}                   -> JobRead
GET    /jobs/{job_id}/events            -> text/event-stream   (SSE progress)
POST   /jobs/{job_id}/retry             -> JobRead
GET    /repositories/{id}/jobs          -> Page[JobRead]

GET    /repositories/{id}/graph         -> GraphResponse   (?depth&root&types&limit)
GET    /repositories/{id}/symbols       -> Page[SymbolRead] (?q&type&file&limit)
GET    /repositories/{id}/files         -> list[FileTreeNode]
GET    /repositories/{id}/files/content -> FileContent      (?path)
GET    /repositories/{id}/symbols/{symbol_id} -> SymbolDetail
GET    /repositories/{id}/dependencies  -> GraphResponse

GET    /repositories/{id}/search        -> SearchResponse    (?q&kind=symbol|file)
POST   /repositories/{id}/semantic-search -> SearchResponse

POST   /impact-analysis                 -> ImpactAnalysisResult
POST   /repositories/{id}/impact-analysis -> ImpactAnalysisResult

GET    /repositories/{id}/pull-requests -> Page[PullRequestRead]
GET    /pull-requests/{id}              -> PullRequestDetail
POST   /pull-requests/{id}/analyze      -> JobRead (202)
GET    /pull-requests/{id}/risk         -> PRAnalysisRead
GET    /pull-requests/{id}/findings     -> list[FindingRead]

POST   /repositories/{id}/assistant     -> AssistantResponse
GET    /repositories/{id}/conversations -> list[ConversationRead]
GET    /conversations/{id}/messages     -> list[MessageRead]

GET    /health                          -> {"status":"ok",...}
GET    /health/ready                    -> component checks
GET    /metrics                         -> Prometheus text (mounted in main.py, no prefix)
```

Pagination: `Page[T]` = `{items: list[T], total: int, page: int, page_size: int, pages: int}`;
query params `page` (1-based, default 1) and `page_size` (default 20, max 100).

## 6. `app/schemas/`

Pydantic v2, `model_config = ConfigDict(from_attributes=True)`. Files:
`common.py (Page, ErrorResponse)`, `auth.py`, `user.py`, `organization.py`,
`repository.py`, `version.py`, `symbol.py`, `graph.py`, `pull_request.py`,
`finding.py`, `analysis.py (JobRead, PRAnalysisRead, RiskBreakdown)`,
`impact.py`, `search.py`, `assistant.py`, `github.py`, `health.py`.

Key shapes:

```python
class RiskBreakdown(BaseModel):
    dependency_impact: float; complexity: float; change_size: float
    historical_churn: float; test_coverage: float; security: float
    weights: dict[str, float]; total: float; level: RiskLevel
    explanations: dict[str, str]

class GraphNodeRead(BaseModel):
    id: str; label: str; qualified_name: str; type: SymbolType | str
    file_path: str; language: str; loc: int = 0; complexity: int = 0
    fan_in: int = 0; fan_out: int = 0; is_changed: bool = False
    is_impacted: bool = False; depth: int = 0; risk: float = 0.0

class GraphEdgeRead(BaseModel):
    id: str; source: str; target: str; type: RelationshipType | str
    confidence: float = 1.0; line: int | None = None

class GraphResponse(BaseModel):
    nodes: list[GraphNodeRead]; edges: list[GraphEdgeRead]
    stats: dict[str, int|float]; truncated: bool = False; cycles: list[list[str]] = []

class ImpactAnalysisRequest(BaseModel):
    repository_id: UUID; symbol_id: UUID | None = None
    qualified_name: str | None = None; max_depth: int = 5
    relationship_types: list[RelationshipType] | None = None

class ImpactAnalysisResult(BaseModel):
    root: GraphNodeRead; direct_dependents: int; indirect_dependents: int
    files_affected: int; apis_affected: int; tests_affected: int
    max_depth: int; blast_radius: int; risk_level: RiskLevel
    dependents: list[GraphNodeRead]; dependencies: list[GraphNodeRead]
    endpoints: list[EndpointRead]; tests: list[SymbolRead]
    cycles: list[list[str]]; graph: GraphResponse
```

## 7. `app/repositories/` (data access)

One module per aggregate, each exposing a class with a `Session` constructor arg:
`OrganizationRepo, UserRepo, InstallationRepo, RepositoryRepo, VersionRepo, FileRepo,
SymbolRepo, RelationshipRepo, MetricsRepo, PullRequestRepo, PRAnalysisRepo, FindingRepo,
JobRepo, WebhookEventRepo, ConversationRepo, ImpactRepo, RiskProfileRepo`.
File names: `organization.py, user.py, installation.py, repository.py, version.py,
file.py, symbol.py, relationship.py, metrics.py, pull_request.py, pr_analysis.py,
finding.py, job.py, webhook_event.py, conversation.py, impact.py, risk_profile.py`
plus `base.py` with `class BaseRepo(Generic[ModelT])` providing
`get, get_or_404, list, create, update, delete, count`.

`SymbolRepo` must provide `bulk_insert_symbols(...)`, `by_qualified_name(...)`,
`search(...)`, and `RelationshipRepo.dependents(symbol_ids, depth)` /
`.dependencies(symbol_ids, depth)` implemented with a **PostgreSQL recursive CTE**
(`WITH RECURSIVE`) — this is the graph-traversal showcase.

## 8. `app/services/`

```
services/github/
  app_auth.py        GitHubAppAuth.app_jwt() ; .installation_token(installation_id) -> InstallationToken (cached in Redis until exp-60s)
  client.py          GitHubClient(token) — httpx.Client wrapper: get_repo, list_installation_repos,
                     get_pull_request, list_pull_requests, get_compare(base,head), get_pr_files,
                     create_check_run, update_check_run, create_review, create_review_comment,
                     list_review_comments, get_file_content, get_commits
  webhook.py         verify_signature(secret, body: bytes, signature: str) -> bool
                     parse_event(headers, body) -> WebhookEvent
                     handle_event(db, event) -> AnalysisJob | None
  checks.py          CheckRunPublisher.start(...), .complete(pr_analysis, findings)
  review.py          ReviewPublisher.publish(pr_analysis, findings) -> posts summary + inline comments
  installation_sync.py  sync_installation_repositories(db, installation) -> list[Repository]

services/analysis/
  orchestrator.py    run_repository_index(db, job) / run_pull_request_analysis(db, job)  — the state machine
  ingestion.py       clone_or_fetch(repository, sha, token) -> Path ; discover_files(root) -> list[DiscoveredFile]
  indexer.py         index_version(db, version, root) -> IndexResult  (parse -> symbols -> relationships -> metrics -> embeddings)
  diff_analysis.py   analyse_diff(root, base_sha, head_sha) -> DiffAnalysis ; changed_symbols(...)
  impact.py          compute_impact(db, version, symbol_ids, max_depth) -> ImpactAnalysisResult
  test_analysis.py   analyse_tests(db, version, changed_symbols, diff) -> TestAnalysis
  static_analysis.py run_static_analysis(root, changed_paths) -> list[ToolFinding]
  signals.py         build_signals(...) -> AnalysisSignals   (input to the risk engine)

services/risk/
  weights.py         DEFAULT_WEIGHTS dict, level_for_score(score) -> RiskLevel, load_weights(db, repository)
  engine.py          RiskEngine.score(signals, weights) -> RiskBreakdown
  rules.py           deterministic rule findings (breaking change, missing test, cycle, hotspot, complexity spike)

services/ai/
  llm.py             LLMResponse dataclass; class LLMProvider(Protocol);
                     MockLLMProvider, OpenAIProvider, AnthropicProvider, GeminiProvider,
                     OllamaProvider; get_llm_provider()
  embeddings.py      class Embedder(Protocol); HashingEmbedder, SentenceTransformerEmbedder,
                     OpenAIEmbedder, GeminiEmbedder, OllamaEmbedder; get_embedder()
  vector_store.py    QdrantStore.ensure_collection(), .upsert(chunks), .search(query_vector, filters, limit), .delete_version(...)
  chunking.py        chunk_symbols(parsed_files) -> list[CodeChunk]
  retrieval.py       HybridRetriever.retrieve(query, repository_version, k) -> list[RetrievedChunk]
                     (symbol search + vector search + graph expansion + reciprocal-rank fusion)
  context.py         ContextBuilder.build_pr_context(...) / .build_qa_context(...) -> PromptContext (token-budgeted)
  prompts.py         SYSTEM_* and template functions returning messages
  findings.py        generate_findings(context) -> list[LLMFinding]  (strict JSON schema, validated)
  summary.py         generate_pr_summary(context) -> str (markdown)
  filter.py          FindingFilter.apply(findings, ...) -> list[Finding]  (confidence -> dedupe -> severity -> evidence validation -> cap)
  assistant.py       answer_question(db, repository, question, conversation) -> AssistantResponse

services/ml/
  predictor.py       DefectPredictor.load() / .predict(features) -> float | None  (graceful no-model)
```

`AnalysisSignals` (dataclass in `services/analysis/signals.py`) — the *only* input to the
risk engine:

```python
@dataclass
class AnalysisSignals:
    files_changed: int; lines_added: int; lines_removed: int
    symbols_changed: int; symbols_affected: int
    direct_dependents: int; indirect_dependents: int
    apis_affected: int; tests_affected: int; tests_changed: int
    max_complexity: int; avg_complexity: float; complexity_delta: int
    max_fan_in: int; cycles_touched: int
    churn_score: float; hotspot_score: float
    test_coverage_ratio: float; missing_test_symbols: list[str]
    security_findings: int; critical_security_findings: int
    vulnerable_dependencies: int
    signature_changes: list[SignatureChange]
    deleted_public_symbols: list[str]
    blast_radius: int
```

## 9. `app/workers/`

- `app/workers/__init__.py` imports the task modules so Celery autodiscovers them.
- `tasks.py` — Celery tasks. Names are explicit:
  - `codelens.index_repository(job_id: str)` — queue `indexing`
  - `codelens.analyze_pull_request(job_id: str)` — queue `analysis`
  - `codelens.publish_review(pr_analysis_id: str)` — queue `publish`
  - `codelens.sync_installation(installation_id: str)` — queue `default`
  - `codelens.reap_stale_jobs()` — beat, every 60s
  - `codelens.cleanup_clones()` — beat, hourly
- Every task: `bind=True`, `autoretry_for=(TransientError,)`, `retry_backoff=True`,
  `retry_backoff_max=600`, `retry_jitter=True`, `max_retries=3`, `acks_late=True`,
  `soft_time_limit=settings.analysis_timeout_seconds`.
- `locking.py` — `JobLock(redis, key, ttl)` context manager (SET NX PX), used to prevent
  two workers processing the same `repository_id + head_sha`.
- `idempotency.py` — `build_idempotency_key(job_type, repository_id, sha, base_sha=None) -> str`
  (sha256 hex, 64 chars). `get_or_create_job(...)` returns `(job, created: bool)`.

---

## 10. `analyzer/codelens_analyzer/`

Package name `codelens_analyzer`. No dependency on `app.*` — it must be usable standalone.

```
__init__.py            exports the dataclasses + parse_file + build_graph
models.py              dataclasses below
languages.py           detect_language(path) -> str ; LANGUAGE_EXTENSIONS ; is_test_path(path)
                       is_generated_path(path) ; is_vendored_path(path)
parsers/
  base.py              class LanguageParser(ABC): language: str; parse(source: bytes, path: str) -> ParsedFile
                       + get_ts_language(name) tree-sitter loader with version-compat shim
                       + node_text(node, source), walk(node), first_child_of_type(...)
  registry.py          get_parser(language: str) -> LanguageParser | None ; SUPPORTED_LANGUAGES
  python_parser.py     PythonParser
  javascript_parser.py JavaScriptParser  (handles .js/.jsx/.mjs/.cjs)
  typescript_parser.py TypeScriptParser  (subclasses JavaScriptParser; .ts/.tsx)
extractors/
  symbols.py           qualified_name(parts) ; normalize_symbols(parsed) ; body_fingerprint(text)
  imports.py           normalize_imports(parsed) ; ImportSpec
  calls.py             normalize_calls(parsed)
  endpoints.py         detect_endpoints(parsed_file) -> list[ParsedEndpoint]
                       frameworks: fastapi, flask, django-urls, express, nestjs, next-app-router
  tests.py             detect_test_symbols(parsed_file) ; link_tests_to_targets(files) -> list[TestLink]
resolver/
  import_resolver.py   ImportResolver(files: list[ParsedFile], roots: list[str])
                       .resolve(import_spec, from_path) -> str | None   (module path -> repo file path)
  call_resolver.py     CallResolver(symbol_index, import_graph).resolve(call, file) -> Resolution
                       Resolution(target_qualified_name, confidence, target_path)
graph/
  model.py             GraphNode, GraphEdge, DependencyGraph (networkx.MultiDiGraph inside)
  builder.py           build_graph(files, resolutions) -> DependencyGraph
  traversal.py         bfs_dependents(graph, node_id, max_depth) -> list[TraversalHit]
                       bfs_dependencies(...) ; shortest_paths(...) ; subgraph(...)
  cycle_detection.py   find_cycles(graph, limit=50) -> list[list[str]]
  metrics.py           fan_in_out(graph) ; instability(graph) ; centrality(graph)
git/
  repo.py              GitRepo.clone(url, dest, token, depth) ; .fetch_sha(sha) ; .checkout(sha)
                       .file_content(sha, path) ; .list_files(sha) ; .merge_base(a, b)
  diff.py              diff(repo, base_sha, head_sha) -> DiffResult  (uses GitPython)
                       parse_patch(patch: str) -> (added_lines, removed_lines)
  history.py           file_churn(repo, path, since_days) ; co_change(repo, since_days)
                       commit_features(repo, sha) ; author_stats(repo, path)
metrics/
  loc.py               count_loc(source: str, language) -> LocCounts(code, comment, blank, total)
  complexity.py        cyclomatic_complexity(node, language) ; cognitive_complexity(...)
                       max_nesting_depth(...) ; maintainability_index(...)
  coupling.py          coupling_metrics(graph) -> dict[str, CouplingMetrics]
  hotspots.py          hotspot_score(complexity, churn, fan_in, defects) -> float
static_analysis/
  base.py              ToolFinding dataclass; class StaticTool(ABC): name, languages,
                       is_available() -> bool, run(root, paths, timeout) -> list[ToolFinding]
  ruff_tool.py mypy_tool.py semgrep_tool.py eslint_tool.py
  npm_audit_tool.py pip_audit_tool.py
  runner.py            run_tools(root, paths, tools=None, timeout=...) -> list[ToolFinding]
  normalizer.py        to_severity(tool, raw) -> str ; to_category(tool, rule_id) -> str
security/
  limits.py            RepoLimits ; check_repo_size(root) ; check_file(path) ; SafeWalk
  redaction.py         redact_secrets(text) -> str
```

Analyzer dataclasses (`models.py`) — exact field names:

```python
@dataclass(slots=True) class SourceSpan:
    start_line:int; end_line:int; start_byte:int; end_byte:int

@dataclass(slots=True) class ParsedSymbol:
    name:str; qualified_name:str; symbol_type:str; span:SourceSpan
    language:str; signature:str|None=None; parent_qualified_name:str|None=None
    docstring:str|None=None; decorators:list[str]=field(default_factory=list)
    parameters:list[str]=field(default_factory=list); return_type:str|None=None
    is_exported:bool=True; is_async:bool=False; is_test:bool=False
    body_fingerprint:str|None=None

@dataclass(slots=True) class ParsedImport:
    module:str; names:list[tuple[str,str|None]]=...   # (imported_name, alias)
    alias:str|None=None; is_relative:bool=False; level:int=0
    line:int=0; raw:str=""; is_type_only:bool=False

@dataclass(slots=True) class ParsedCall:
    callee:str; receiver:str|None=None; enclosing_qualified_name:str|None=None
    line:int=0; argument_count:int=0; is_method:bool=False

@dataclass(slots=True) class ParsedInheritance:
    child_qualified_name:str; base_name:str; kind:str="extends"; line:int=0

@dataclass(slots=True) class ParsedEndpoint:
    method:str; path:str; handler_qualified_name:str; framework:str; line:int=0

@dataclass(slots=True) class ParsedFile:
    path:str; language:str; content_hash:str; size_bytes:int
    loc:int; is_test:bool=False
    symbols:list[ParsedSymbol]=...; imports:list[ParsedImport]=...
    calls:list[ParsedCall]=...; inheritance:list[ParsedInheritance]=...
    endpoints:list[ParsedEndpoint]=...; parse_errors:list[str]=...

@dataclass(slots=True) class FileDiff:
    path:str; change_type:str; old_path:str|None=None
    added_lines:set[int]=...; removed_lines:set[int]=...
    additions:int=0; deletions:int=0; is_binary:bool=False; patch:str=""

@dataclass(slots=True) class DiffResult:
    base_sha:str; head_sha:str; files:list[FileDiff]=...
    additions:int=0; deletions:int=0
```

Top-level convenience API in `codelens_analyzer/__init__.py`:

```python
def parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile
def parse_file(path: Path, root: Path) -> ParsedFile | None
def analyze_repository(root: Path, paths: list[str] | None = None) -> RepositoryAnalysis
# RepositoryAnalysis(files: list[ParsedFile], graph: DependencyGraph,
#                    metrics: dict[str, SymbolMetrics], cycles: list[list[str]])
```

Node IDs in the graph are `f"{file_path}::{qualified_name}"` for symbols and
`f"file::{file_path}"` for file nodes. This exact format is used by the API and frontend.

---

## 11. `ml/codelens_ml/`

```
features.py     FEATURE_NAMES: list[str]; build_feature_frame(records) -> pandas.DataFrame
dataset.py      build_dataset_from_git(repo_path, since_days) -> pandas.DataFrame
                label_bug_inducing(repo) using SZZ-lite (revert/fix commit heuristics)
train.py        train(df, out_dir) -> TrainingReport  (XGBoost + sklearn split + metrics)
evaluate.py     evaluate(model, df) -> dict  (AUC, PR-AUC, Brier, calibration)
predict.py      DefectPredictor.load(path) ; .predict_one(features: dict) -> float
registry.py     MODEL_DIR, latest_model_path()
cli.py          `python -m codelens_ml.cli train --repo ... --out ...`
```

Feature order is fixed by `FEATURE_NAMES` and must match between training and inference:
`["lines_added","lines_removed","files_changed","symbols_changed","max_complexity",
"avg_complexity","fan_in","fan_out","dependency_count","churn_30d","churn_90d",
"author_count","test_ratio","blast_radius","is_weekend","hour_of_day","entropy"]`

---

## 12. Frontend — `frontend/src/`

```
main.tsx  App.tsx  index.css  vite-env.d.ts
app/{router.tsx,providers.tsx,query-client.ts}
api/{client.ts,endpoints.ts,types.ts, + one module per domain}
components/ui/{button,card,badge,input,select,tabs,dialog,dropdown-menu,table,skeleton,
               toast,tooltip,progress,separator,scroll-area,avatar,alert,sheet,command}.tsx
components/{layout/AppShell.tsx,layout/Sidebar.tsx,layout/TopBar.tsx,
            common/{EmptyState,ErrorState,LoadingState,RiskBadge,SeverityBadge,
                    ScoreRing,StatCard,CodeSnippet,Markdown}.tsx}
features/repositories/  features/pull-requests/  features/architecture/
features/code-explorer/ features/impact/ features/assistant/ features/health/
pages/{DashboardPage,LoginPage,RepositoriesPage,RepositoryPage,PullRequestsPage,
       PullRequestPage,ArchitecturePage,CodeExplorerPage,ImpactPage,AssistantPage,
       SettingsPage,NotFoundPage}.tsx
hooks/{useRepositories,usePullRequests,useJobPolling,useGraph,useImpact,useAssistant,
       useDebounce,useTheme}.ts
stores/{authStore,uiStore,graphStore,explorerStore}.ts
lib/{utils.ts,format.ts,risk.ts,graph-layout.ts,constants.ts}
types/index.ts
```

- `api/client.ts` exports a configured `axios` instance with base URL
  `import.meta.env.VITE_API_URL ?? "/api/v1"`, a bearer-token request interceptor reading
  from `authStore`, and a 401 response interceptor that clears auth and redirects.
- `types/index.ts` mirrors the Pydantic schemas exactly (same field names, snake_case).
  Do **not** camelCase API fields.
- Path alias `@/` -> `src/`, configured in both `vite.config.ts` and `tsconfig.json`.
- Tailwind v3 with CSS variables for theming (light + dark), shadcn-style tokens
  (`--background`, `--foreground`, `--primary`, `--muted`, `--border`, `--ring`, ...).
- React Flow package is `@xyflow/react` (v12): `import { ReactFlow, ... } from "@xyflow/react"`
  and `import "@xyflow/react/dist/style.css"`.
- Monaco via `@monaco-editor/react`.
- Server state via TanStack Query v5 (`useQuery({queryKey, queryFn})` object form only).
- Router: `react-router-dom` v6 with `createBrowserRouter`.

Routes: `/login`, `/` (dashboard), `/repositories`, `/repositories/:repoId`,
`/repositories/:repoId/pulls`, `/repositories/:repoId/pulls/:prId`,
`/repositories/:repoId/architecture`, `/repositories/:repoId/code`,
`/repositories/:repoId/impact`, `/repositories/:repoId/assistant`, `/settings`, `*`.

---

## 13. Services, ports, env

| Service     | Container       | Port (host) |
|-------------|-----------------|-------------|
| postgres    | codelens-db     | 5432        |
| redis       | codelens-redis  | 6379        |
| qdrant      | codelens-qdrant | 6333, 6334  |
| api         | codelens-api    | 8000        |
| worker      | codelens-worker | –           |
| beat        | codelens-beat   | –           |
| frontend    | codelens-web    | 5173        |
| nginx       | codelens-proxy  | 8080        |
| prometheus  | codelens-prom   | 9090        |
| grafana     | codelens-grafana| 3001        |
| ollama      | codelens-ollama | 11434       | (profile `ollama`, optional)

`DATABASE_URL=postgresql+psycopg://codelens:codelens@postgres:5432/codelens`
(driver: **psycopg 3**, package `psycopg[binary]`).
`REDIS_URL=redis://redis:6379/0`, `CELERY_BROKER_URL=redis://redis:6379/1`,
`CELERY_RESULT_BACKEND=redis://redis:6379/2`, `QDRANT_URL=http://qdrant:6333`.

### 13.1 Environment portability (mandatory)

These containers exist **only for local development**. In production the same code runs against
managed services — a managed PostgreSQL, Redis Cloud, hosted Qdrant — and a hosted LLM
(Gemini or OpenAI) instead of Ollama. That swap must be **configuration-only**, so:

- **No hostname, port, credential or URL may be hardcoded in Python or TypeScript.** Every
  backing service is reached through exactly one settings field, which comes from an env var.
  `localhost`, `postgres`, `redis`, `qdrant` and `ollama` may appear only in
  `docker-compose.yml`, `.env.example` and defaults in `config.py`.
- **TLS-capable URL handling.** Managed providers are TLS-only. The code must accept, unchanged:
  `rediss://…` (Redis Cloud, including `?ssl_cert_reqs=required`),
  `postgresql+psycopg://…?sslmode=require` (and `channel_binding`), and an `https://` Qdrant URL
  with `QDRANT_API_KEY`. Do not strip or rewrite query parameters when parsing these URLs; hand
  them to the driver intact.
- **Connection resilience.** `pool_pre_ping=True` and a bounded `pool_recycle` (1800s) are
  required, because managed databases drop idle connections.
- Ship `.env.production.example` alongside `.env.example`, showing the managed-service shape
  with placeholder values and no secrets.
- Optional services (`ollama`, `prometheus`, `grafana`, `proxy`) live behind compose
  **profiles**, so a production deployment simply never enables them.

---

## 14. Pinned dependency versions

Backend (`backend/requirements.txt`): `fastapi==0.115.6`, `uvicorn[standard]==0.34.0`,
`pydantic==2.10.4`, `pydantic-settings==2.7.0`, `sqlalchemy==2.0.36`,
`alembic==1.14.0`, `psycopg[binary]==3.2.3`, `redis==5.2.1`, `celery==5.4.0`,
`httpx==0.28.1`, `pyjwt[crypto]==2.10.1`, `bcrypt==4.2.1`, `cryptography==44.0.0`,
`structlog==24.4.0`, `prometheus-client==0.21.1`, `python-multipart==0.0.20`,
`qdrant-client==1.12.2`, `tenacity==9.0.0`, `email-validator==2.2.0`,
`sse-starlette==2.2.1`, `orjson==3.10.13`, `GitPython==3.1.43`.

Analyzer (`analyzer/pyproject.toml` deps): `tree-sitter==0.23.2`,
`tree-sitter-python==0.23.6`, `tree-sitter-javascript==0.23.1`,
`tree-sitter-typescript==0.23.2`, `networkx==3.4.2`, `GitPython==3.1.43`.

ML: `scikit-learn==1.6.0`, `xgboost==2.1.3`, `pandas==2.2.3`, `numpy==2.2.1`,
`joblib==1.4.2`.

Frontend: `react@^18.3.1`, `react-dom@^18.3.1`, `typescript@~5.6.3`, `vite@^6.0.5`,
`@vitejs/plugin-react@^4.3.4`, `tailwindcss@^3.4.17`, `@xyflow/react@^12.3.6`,
`@monaco-editor/react@^4.6.0`, `@tanstack/react-query@^5.62.11`, `zustand@^5.0.2`,
`react-router-dom@^6.28.1`, `axios@^1.7.9`, `recharts@^2.15.0`,
`lucide-react@^0.469.0`, `clsx@^2.1.1`, `tailwind-merge@^2.6.0`,
`class-variance-authority@^0.7.1`, `tailwindcss-animate@^1.0.7`,
`@radix-ui/react-*` as needed, `date-fns@^4.1.0`, `vitest@^2.1.8`,
`@testing-library/react@^16.1.0`, `jsdom@^25.0.1`.

---

## 15. Graceful degradation (must-have)

The whole system must run end-to-end with **no external API keys**:

- `LLM_PROVIDER=mock` → `MockLLMProvider` produces deterministic, evidence-derived
  structured findings and summaries. Never raise on a missing key; fall back to mock and
  log a warning.
- `EMBEDDING_PROVIDER=hash` → `HashingEmbedder` (deterministic hashed n-gram vectors of
  `settings.embedding_dimension`), so semantic search works offline.
- `LLM_PROVIDER=ollama` → `OllamaProvider`, the recommended way to run this project with a
  real model and no API key. It talks to Ollama's **native** `POST /api/chat` (not the
  OpenAI-compatible shim) because that endpoint accepts a JSON Schema in its `format`
  field, which is how we force valid structured findings. Request body:
  `{model, messages, stream: false, format: <json schema>, keep_alive, options:
  {temperature, num_ctx, num_predict}}`. Report `prompt_eval_count`/`eval_count` as
  tokens in/out and a cost of 0.0. On connection failure, log a warning and fall back to
  `MockLLMProvider` for that call rather than failing the analysis.
  `EMBEDDING_PROVIDER=ollama` → `OllamaEmbedder` using `POST /api/embed`
  (`{model, input: [...]}`), batched by `embedding_batch_size`.
  **Dimension warning:** `nomic-embed-text` emits 768 dimensions, not the 384 default. A
  Qdrant collection's vector size is fixed at creation, so `QdrantStore.ensure_collection`
  must compare the configured dimension against the existing collection and, on mismatch,
  log an explicit error telling the operator to recreate the collection — never silently
  upsert vectors of the wrong width.
  Ollama runs as a **profile-gated** compose service (`profiles: ["ollama"]`, port 11434,
  a named `ollamadata` volume, and a commented-out `deploy.resources.reservations.devices`
  GPU block) so the default `docker compose up` stays lightweight.
- `LLM_PROVIDER=gemini` → `GeminiProvider`, the intended **hosted** provider (see §13.1).
  Uses `POST {gemini_base_url}/models/{model}:generateContent?key=…` with
  `generationConfig: {responseMimeType: "application/json", responseSchema: <schema>,
  temperature, maxOutputTokens}` for structured findings, and reads
  `usageMetadata.promptTokenCount` / `candidatesTokenCount` for token accounting.
  `EMBEDDING_PROVIDER=gemini` → `GeminiEmbedder` via `:batchEmbedContents`
  (`text-embedding-004` is **768** dimensions — the same collection-width caveat applies).
- All four real providers share one retry policy (tenacity: 3 attempts, exponential backoff
  with jitter, retry only on timeout/429/5xx) and one `LLMResponse` shape, so swapping
  `LLM_PROVIDER` changes nothing else in the system.
- Missing Qdrant → vector search returns `[]`, retrieval falls back to symbol/keyword
  search; log a warning, never crash the request.
- Missing static-analysis binaries → `is_available()` returns False and the tool is
  skipped; record it in `pr_analyses.signals["tools_skipped"]`.
- Missing GitHub App credentials → webhook/install endpoints return a clear 503 with
  `code="github_not_configured"`; the rest of the product still works (repos can be
  connected from a public clone URL and analysed).
- Missing ML model → `DefectPredictor.predict` returns `None` and the risk engine uses the
  deterministic score alone.
