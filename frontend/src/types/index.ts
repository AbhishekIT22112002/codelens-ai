/**
 * Wire types for the CodeLens API.
 *
 * Written by hand from `docs/openapi.json` (the OpenAPI document emitted by the running
 * FastAPI app) and the Pydantic models in `backend/app/schemas/`. Treat this file as the
 * single source of truth for response shapes: every field is **snake_case, exactly as
 * the API spells it**. Never camelCase an API field.
 *
 * ## Optionality rule (read this before you `!`-assert anything)
 *
 * A property is required here **iff** it appears in the OpenAPI schema's `required`
 * array. Everything else is declared optional, because a Pydantic field with a default
 * is not advertised as required. In practice FastAPI serialises defaults too, so most
 * optional-but-non-nullable fields *are* present — but you must still narrow them:
 *
 * ```ts
 * const items = page?.items ?? [];
 * const score = analysis.risk_score ?? 0;
 * const nodes = graph.nodes ?? [];
 * ```
 *
 * `?: T | null` means the API can send an explicit `null` (the column is nullable).
 * `?: T` means the field has a server-side default and is never `null`.
 *
 * Enum unions use the **values** from `backend/app/models/enums.py`, never the Python
 * member names.
 */

/* ========================================================================== */
/* Scalars                                                                    */
/* ========================================================================== */

/** A UUID primary key, serialised as a string (e.g. `"9f1c…"`). */
export type UUID = string;

/** A timezone-aware UTC timestamp, serialised as ISO-8601. */
export type ISODateTime = string;

/**
 * A known string union that still accepts forward-compatible values.
 *
 * Keeps editor autocomplete for the documented members while typing an unexpected value
 * from a newer backend as `string` rather than a compile error.
 */
export type Loose<T extends string> = T | (string & {});

/* ========================================================================== */
/* Enums — mirror of app/models/enums.py (VALUES, not member names)           */
/* ========================================================================== */

/** Role of a user inside their organization. */
export type UserRole = "owner" | "admin" | "member";

/** Source languages the analyzer can detect. */
export type Language =
  | "python"
  | "javascript"
  | "typescript"
  | "tsx"
  | "jsx"
  | "json"
  | "yaml"
  | "markdown"
  | "html"
  | "css"
  | "shell"
  | "sql"
  | "unknown";

/** Normalised kind of a code symbol across all supported languages. */
export type SymbolType =
  | "function"
  | "method"
  | "class"
  | "interface"
  | "variable"
  | "constant"
  | "module"
  | "property"
  | "type_alias"
  | "enum"
  | "api_endpoint";

/** Edge kind in the repository dependency graph. */
export type RelationshipType =
  | "imports"
  | "calls"
  | "extends"
  | "implements"
  | "defines"
  | "exposes"
  | "uses"
  | "tests";

/** Indexing lifecycle of a single commit snapshot of a repository. */
export type RepositoryVersionStatus = "pending" | "indexing" | "indexed" | "failed";

/** Kind of background analysis job. */
export type JobType = "repository_index" | "pull_request_analysis";

/**
 * State-machine states of an analysis job.
 *
 * The non-terminal states double as pipeline stage markers, which is what the SSE
 * progress stream reports. `JOB_STAGES` in `@/lib/constants` orders them.
 */
export type JobStatus =
  | "queued"
  | "cloning"
  | "diffing"
  | "parsing"
  | "graph_building"
  | "indexing"
  | "static_analysis"
  | "risk_analysis"
  | "ai_reasoning"
  | "publishing"
  | "completed"
  | "failed"
  | "cancelled"
  | "dead_letter";

/** GitHub pull-request state, with `merged` split out from `closed`. */
export type PullRequestStatus = "open" | "closed" | "merged";

/** Lifecycle of a single PR analysis run. */
export type AnalysisStatus = "pending" | "running" | "completed" | "failed";

/** Severity of a finding, ordered info < low < medium < high < critical. */
export type Severity = "info" | "low" | "medium" | "high" | "critical";

/** Bucketed risk score: 0–30 low, 31–60 medium, 61–80 high, 81–100 critical. */
export type RiskLevel = "low" | "medium" | "high" | "critical";

/** What kind of problem a finding describes. */
export type FindingCategory =
  | "breaking_change"
  | "missing_test"
  | "dependency_risk"
  | "complexity"
  | "security"
  | "lint"
  | "type_error"
  | "performance"
  | "architecture"
  | "documentation"
  | "duplication"
  | "vulnerable_dependency"
  | "other";

/** Which subsystem produced a finding. */
export type FindingSource =
  | "graph_analysis"
  | "static_analysis"
  | "test_analysis"
  | "risk_engine"
  | "llm"
  | "ml";

/** Publication lifecycle of a finding. */
export type FindingStatus = "pending" | "published" | "suppressed" | "resolved";

/** How a file or symbol changed between two commits. */
export type ChangeType = "added" | "modified" | "deleted" | "renamed";

/** Author role of a message in an assistant conversation. */
export type MessageRole = "user" | "assistant" | "system";

/* -------------------------------------------------------------------------- */
/* Non-enum literal unions used by the API                                     */
/* -------------------------------------------------------------------------- */

/** Result kind returned by search. `chunk` only ever comes from semantic search. */
export type SearchKind = "symbol" | "file" | "chunk";

/** Which retrieval path actually served a search response. */
export type SearchMode = "keyword" | "semantic" | "hybrid";

/** Traversal direction for `GET /repositories/{id}/graph`. */
export type GraphDirection = "in" | "out" | "both";

/** Node kind in the repository file tree. */
export type FileTreeNodeType = "file" | "dir";

/** Health of one probed dependency in `GET /health/ready`. */
export type ComponentStatus = "ok" | "degraded" | "unavailable" | "error";

/* ========================================================================== */
/* Envelopes                                                                  */
/* ========================================================================== */

/**
 * Envelope for every paginated list response (`Page[T]`, contract section 5).
 *
 * `pages` is the number of pages needed to hold `total`; it is `0` when empty.
 */
export interface Page<T> {
  items?: T[];
  total?: number;
  page?: number;
  page_size?: number;
  pages?: number;
}

/** Generic status envelope from endpoints that return no resource (e.g. logout). */
export interface StatusMessage {
  status?: string;
  message?: string | null;
}

/** A single field-level validation error, mirroring FastAPI/Pydantic. */
export interface ApiErrorDetail {
  loc?: (string | number)[];
  msg: string;
  type?: string | null;
}

/** The contents of a failure, produced by the exception handlers in `app/main.py`. */
export interface ApiErrorBody {
  /** Machine-readable code, e.g. `"not_found"`, `"token_expired"`. */
  code?: string;
  message: string;
  status_code?: number;
  details?: ApiErrorDetail[] | Record<string, unknown> | null;
  request_id?: string | null;
}

/** The literal JSON body of every error response: one `error` key. */
export interface ApiError {
  error: ApiErrorBody;
}

/* ========================================================================== */
/* Auth, users, organizations                                                 */
/* ========================================================================== */

/** A user account as exposed by the API (never carries a password hash). */
export interface User {
  id: UUID;
  organization_id: UUID;
  email: string;
  full_name?: string | null;
  role?: UserRole;
  github_user_id?: number | null;
  github_login?: string | null;
  avatar_url?: string | null;
  is_active?: boolean;
  last_login_at?: ISODateTime | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

/** A tenant. Every repository, user and analysis belongs to exactly one. */
export interface Organization {
  id: UUID;
  name: string;
  slug: string;
  github_login?: string | null;
  plan?: string;
  settings?: Record<string, unknown>;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

/** Body of `POST /auth/register`. Creates a user and the organization owning them. */
export interface RegisterRequest {
  email: string;
  /** At least 8 characters, containing a letter and a digit. */
  password: string;
  full_name?: string | null;
  /** Derived from the email when omitted. */
  organization_name?: string | null;
}

/** Body of `POST /auth/login`. JSON, not an OAuth2 form post. */
export interface LoginRequest {
  email: string;
  password: string;
}

/** A bearer token plus the authenticated user. */
export interface TokenResponse {
  access_token: string;
  token_type?: string;
  /** Token lifetime in seconds. */
  expires_in: number;
  user: User;
}

/* ========================================================================== */
/* GitHub App                                                                 */
/* ========================================================================== */

/** A GitHub App installation linked to a CodeLens organization. */
export interface Installation {
  id: UUID;
  organization_id: UUID;
  /** The numeric GitHub installation id, not the CodeLens UUID. */
  installation_id: number;
  account_login: string;
  account_id: number;
  account_type: string;
  target_type: string;
  permissions?: Record<string, string>;
  events?: string[];
  repository_selection?: string;
  suspended_at?: ISODateTime | null;
  deleted_at?: ISODateTime | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

/** Where to send the browser to install the GitHub App. */
export interface InstallUrlResponse {
  url: string;
}

/**
 * A repository as reported by the GitHub API during installation sync.
 *
 * `id` is the GitHub repository id (not a CodeLens UUID); `is_connected` says whether
 * CodeLens already tracks it for the caller's organization.
 */
export interface GitHubRepositorySummary {
  id: number;
  full_name: string;
  name: string;
  owner: string;
  private?: boolean;
  default_branch?: string;
  html_url: string;
  language?: string | null;
  description?: string | null;
  updated_at?: ISODateTime | null;
  is_connected?: boolean;
}

/** Fast acknowledgement returned by `POST /webhooks/github`. */
export interface WebhookAck {
  status?: string;
  job_id?: UUID | null;
  event?: string | null;
  delivery_id?: string | null;
  detail?: string | null;
}

/* ========================================================================== */
/* Repositories                                                               */
/* ========================================================================== */

/** A repository connected to CodeLens. */
export interface Repository {
  id: UUID;
  organization_id: UUID;
  installation_id?: UUID | null;
  github_repo_id: number;
  full_name: string;
  name: string;
  owner: string;
  default_branch?: string;
  is_private?: boolean;
  clone_url: string;
  html_url: string;
  primary_language?: string | null;
  is_active?: boolean;
  analysis_enabled?: boolean;
  last_indexed_at?: ISODateTime | null;
  last_indexed_sha?: string | null;
  risk_profile_id?: UUID | null;
  settings?: Record<string, unknown>;
  created_at: ISODateTime;
  updated_at: ISODateTime;
  /** Open pull requests. Served by the list endpoint as well as the detail one. */
  open_pr_count?: number;
}

/** Aggregate counts for the latest indexed version of a repository. */
export interface RepositoryStats {
  files?: number;
  symbols?: number;
  relationships?: number;
  /** File count per `Language` value. */
  languages?: Partial<Record<Language, number>>;
  loc?: number;
}

/** `GET /repositories/{id}` — a repository plus its dashboard summary. */
export interface RepositoryDetail extends Repository {
  latest_version?: RepositoryVersion | null;
  stats?: RepositoryStats;
  open_pr_count?: number;
  last_analysis?: PRAnalysis | null;
}

/**
 * Body of `POST /repositories`.
 *
 * Exactly one of `full_name` (connect through the GitHub App installation) or
 * `clone_url` (connect a public repository directly) must be supplied.
 */
export interface RepositoryCreate {
  /** GitHub `"owner/name"`, e.g. `"octocat/hello-world"`. */
  full_name?: string | null;
  /** Publicly reachable clone URL, used when no installation exists. */
  clone_url?: string | null;
  /** CodeLens id of the `github_installations` row to use. */
  installation_id?: UUID | null;
  default_branch?: string | null;
  analysis_enabled?: boolean;
}

/**
 * Body of `PATCH /repositories/{id}`.
 *
 * Send only the keys you are changing: an omitted key is left untouched, while an
 * explicit `null` clears the column.
 */
export interface RepositoryUpdate {
  analysis_enabled?: boolean | null;
  risk_profile_id?: UUID | null;
  settings?: Record<string, unknown> | null;
}

/** A file that combines high complexity, high churn and high centrality. */
export interface Hotspot {
  file_id?: UUID | null;
  path: string;
  language?: Language;
  /** `0..100`. */
  hotspot_score?: number;
  complexity?: number;
  loc?: number;
  fan_in?: number;
  fan_out?: number;
  commit_count?: number;
  churn_30d?: number;
  churn_90d?: number;
  author_count?: number;
  last_modified_at?: ISODateTime | null;
  risk_level?: RiskLevel | null;
}

/** A module flagged on the repository health page, with a short rationale. */
export interface HighRiskModule {
  path: string;
  risk_score?: number;
  complexity?: number;
  fan_in?: number;
  churn_30d?: number;
  reason?: string | null;
}

/** One sample in the repository health trend series. */
export interface HealthPoint {
  date: ISODateTime;
  health_score?: number;
  risk_score?: number;
  pr_count?: number;
}

/**
 * `GET /repositories/{id}/health` — the repository health scorecard.
 *
 * All scores are `0..100`; higher is better for `health_score`, `security_score` and
 * `test_score`, and worse for `risk_score` and `complexity_score`.
 */
export interface RepositoryHealth {
  repository_id?: UUID | null;
  health_score?: number;
  risk_score?: number;
  complexity_score?: number;
  security_score?: number;
  test_score?: number;
  hotspot_count?: number;
  files?: number;
  symbols?: number;
  dependencies?: number;
  high_risk_modules?: HighRiskModule[];
  trend?: HealthPoint[];
}

/** One indexed snapshot of a repository, identified by `commit_sha`. */
export interface RepositoryVersion {
  id: UUID;
  repository_id: UUID;
  commit_sha: string;
  branch?: string | null;
  status?: RepositoryVersionStatus;
  is_baseline?: boolean;
  parent_version_id?: UUID | null;
  file_count?: number;
  symbol_count?: number;
  relationship_count?: number;
  indexed_at?: ISODateTime | null;
  duration_ms?: number | null;
  error?: string | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

/* ========================================================================== */
/* Files and symbols                                                          */
/* ========================================================================== */

/** A source file belonging to one indexed repository version. */
export interface FileRead {
  id: UUID;
  repository_version_id: UUID;
  path: string;
  language?: Language;
  content_hash: string;
  size_bytes?: number;
  loc?: number;
  is_test?: boolean;
  is_generated?: boolean;
  is_vendored?: boolean;
  created_at: ISODateTime;
}

/**
 * One node of the repository file tree.
 *
 * Directories carry `children`; files carry `language`, `size_bytes` and `loc`.
 */
export interface FileTreeNode {
  name: string;
  path: string;
  type: FileTreeNodeType;
  language?: Language | null;
  size_bytes?: number | null;
  loc?: number | null;
  children?: FileTreeNode[];
}

/**
 * `GET /repositories/{id}/files/content`.
 *
 * `truncated` is `true` when the file exceeded the server's size cap and only a prefix
 * of `content` was returned.
 */
export interface FileContent {
  path: string;
  language?: Language;
  content: string;
  sha: string;
  loc?: number;
  symbols?: Symbol[];
  truncated?: boolean;
}

/**
 * A single extracted symbol (function, class, method, endpoint, …).
 *
 * `file_path` is denormalised from the owning file row; it is `null` when the endpoint
 * did not join the file table.
 *
 * Named `Symbol` to match the API model. It shadows the global `Symbol` type inside any
 * module that imports it — import {@link CodeSymbol} instead if that ever matters.
 */
export interface Symbol {
  id: UUID;
  repository_version_id: UUID;
  file_id: UUID;
  name: string;
  qualified_name: string;
  type: SymbolType;
  language: Language;
  signature?: string | null;
  start_line?: number;
  end_line?: number;
  start_byte?: number;
  end_byte?: number;
  parent_symbol_id?: UUID | null;
  docstring?: string | null;
  is_exported?: boolean;
  is_test?: boolean;
  is_async?: boolean;
  decorators?: string[];
  parameters?: string[];
  return_type?: string | null;
  body_fingerprint?: string | null;
  created_at: ISODateTime;
  file_path?: string | null;
}

/** Alias for {@link Symbol} that does not shadow the global `Symbol` type. */
export type CodeSymbol = Symbol;

/** Static complexity and coupling metrics computed for one symbol. */
export interface SymbolMetrics {
  id: UUID;
  symbol_id: UUID;
  cyclomatic_complexity?: number;
  cognitive_complexity?: number;
  loc?: number;
  parameter_count?: number;
  max_nesting_depth?: number;
  fan_in?: number;
  fan_out?: number;
  /** Coupling instability, `0..1`. */
  instability?: number;
  maintainability_index?: number;
  created_at: ISODateTime;
}

/** An HTTP route exposed by the repository, linked to its handler symbol. */
export interface Endpoint {
  method: string;
  path: string;
  handler_qualified_name: string;
  /** Detecting framework, e.g. `"fastapi"`, `"express"`, `"next-app-router"`. */
  framework: string;
  file_path: string;
  line?: number;
  symbol_id?: UUID | null;
}

/** A symbol enriched with its metrics, neighbourhood and source text. */
export interface SymbolDetail extends Symbol {
  metrics?: SymbolMetrics | null;
  callers?: Symbol[];
  callees?: Symbol[];
  imports?: Symbol[];
  endpoints?: Endpoint[];
  tests?: Symbol[];
  source?: string | null;
}

/* ========================================================================== */
/* Dependency graph                                                           */
/* ========================================================================== */

/**
 * A node in the dependency graph.
 *
 * `id` uses the analyzer's canonical format: `"{file_path}::{qualified_name}"` for
 * symbols and `"file::{file_path}"` for file nodes.
 */
export interface GraphNode {
  id: string;
  label: string;
  qualified_name: string;
  type: Loose<SymbolType>;
  file_path: string;
  language: string;
  loc?: number;
  complexity?: number;
  fan_in?: number;
  fan_out?: number;
  is_changed?: boolean;
  is_impacted?: boolean;
  /** Hops from the traversal root; `0` for the root itself. */
  depth?: number;
  /** `0..100` risk contribution, used to tint the node. */
  risk?: number;
}

/** A directed relationship between two graph nodes. */
export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  type: Loose<RelationshipType>;
  /** Resolver confidence, `0..1`. Unresolved call edges score below `1`. */
  confidence?: number;
  line?: number | null;
}

/**
 * A (possibly truncated) slice of the dependency graph.
 *
 * `stats` carries counters such as `node_count`, `edge_count`, `max_depth` and
 * `cycle_count`. `truncated` is `true` when `limit` cut the traversal short. `cycles`
 * lists rings of node ids.
 */
export interface GraphResponse {
  nodes?: GraphNode[];
  edges?: GraphEdge[];
  stats?: Record<string, number>;
  truncated?: boolean;
  cycles?: string[][];
}

/* ========================================================================== */
/* Pull requests                                                              */
/* ========================================================================== */

/**
 * Every pull-request field except `changed_files`.
 *
 * `changed_files` is the one field whose *type* differs between the list and detail
 * responses — a count in {@link PullRequest}, the files themselves in
 * {@link PullRequestDetail} — so neither model extends the other.
 *
 * `risk_score`, `risk_level`, `analysis_status` and `findings_count` are denormalised
 * from the newest analysis so list views need no second round trip; they stay `null`/`0`
 * when no analysis exists.
 */
export interface PullRequestBase {
  id: UUID;
  repository_id: UUID;
  github_pr_id: number;
  number: number;
  title: string;
  body?: string | null;
  author_login?: string | null;
  author_avatar_url?: string | null;
  base_ref: string;
  head_ref: string;
  base_sha: string;
  head_sha: string;
  status?: PullRequestStatus;
  is_draft?: boolean;
  additions?: number;
  deletions?: number;
  html_url: string;
  opened_at?: ISODateTime | null;
  closed_at?: ISODateTime | null;
  merged_at?: ISODateTime | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
  risk_score?: number | null;
  risk_level?: RiskLevel | null;
  analysis_status?: AnalysisStatus | null;
  findings_count?: number;
}

/** A pull request as it appears in a list view. `changed_files` is a count. */
export interface PullRequest extends PullRequestBase {
  changed_files?: number;
}

/** One file touched by a pull request, with the symbols the diff affected. */
export interface ChangedFile {
  path: string;
  change_type: ChangeType;
  additions?: number;
  deletions?: number;
  is_test?: boolean;
  /** Qualified names of the symbols whose bodies the diff touched. */
  changed_symbols?: string[];
  /** Previous path, set only when `change_type` is `"renamed"`. */
  old_path?: string | null;
}

/**
 * `GET /pull-requests/{id}` — a pull request with its analysis payload.
 *
 * Note `changed_files` is the list of touched files here, **not** a count.
 */
export interface PullRequestDetail extends PullRequestBase {
  latest_analysis?: PRAnalysis | null;
  findings?: Finding[];
  changed_files?: ChangedFile[];
}

/* ========================================================================== */
/* Analysis, risk and findings                                                */
/* ========================================================================== */

/**
 * Explainable decomposition of a PR risk score.
 *
 * Every component is a `0..100` sub-score; `weights` holds the weight applied to each
 * component and `explanations` a one-line human rationale per component, both keyed by
 * the component name (see `RISK_FACTORS` in `@/lib/constants`).
 */
export interface RiskBreakdown {
  dependency_impact?: number;
  complexity?: number;
  change_size?: number;
  historical_churn?: number;
  test_coverage?: number;
  security?: number;
  weights?: Record<string, number>;
  total?: number;
  level?: RiskLevel;
  explanations?: Record<string, string>;
}

/** A public symbol whose signature changed between base and head. */
export interface SignatureChange {
  qualified_name?: string;
  file_path?: string | null;
  old_signature?: string | null;
  new_signature?: string | null;
  added_parameters?: string[];
  removed_parameters?: string[];
  return_type_changed?: boolean;
  is_breaking?: boolean;
  /** How many call sites reference the symbol. */
  caller_count?: number;
}

/**
 * The deterministic evidence bundle fed to the risk engine, persisted verbatim.
 *
 * The producer is allowed to grow new keys, so treat this as open-ended.
 */
export interface Signals {
  files_changed?: number;
  lines_added?: number;
  lines_removed?: number;
  symbols_changed?: number;
  symbols_affected?: number;
  direct_dependents?: number;
  indirect_dependents?: number;
  apis_affected?: number;
  tests_affected?: number;
  tests_changed?: number;
  max_complexity?: number;
  avg_complexity?: number;
  complexity_delta?: number;
  max_fan_in?: number;
  cycles_touched?: number;
  churn_score?: number;
  hotspot_score?: number;
  /** Ratio `0..1` of changed symbols that have a linked test. */
  test_coverage_ratio?: number;
  missing_test_symbols?: string[];
  security_findings?: number;
  critical_security_findings?: number;
  vulnerable_dependencies?: number;
  signature_changes?: SignatureChange[];
  deleted_public_symbols?: string[];
  blast_radius?: number;
  /** Static-analysis tools that were unavailable and therefore skipped. */
  tools_skipped?: string[];
}

/** The full result of analysing one pull-request head commit. */
export interface PRAnalysis {
  id: UUID;
  pull_request_id: UUID;
  repository_id: UUID;
  analysis_job_id?: UUID | null;
  base_sha: string;
  head_sha: string;
  status?: AnalysisStatus;
  /** `0..100`; `null` until the risk engine has run. */
  risk_score?: number | null;
  risk_level?: RiskLevel | null;
  risk_breakdown?: RiskBreakdown;
  /** ML defect probability `0..1`; `null` when no model is loaded. */
  ml_defect_probability?: number | null;
  blast_radius?: number;
  files_changed?: number;
  symbols_changed?: number;
  symbols_affected?: number;
  apis_affected?: number;
  tests_affected?: number;
  findings_count?: number;
  published_findings_count?: number;
  summary_markdown?: string | null;
  impact_graph?: Record<string, unknown>;
  signals?: Signals;
  llm_model?: string | null;
  llm_tokens_in?: number;
  llm_tokens_out?: number;
  llm_cost_usd?: number;
  duration_ms?: number | null;
  check_run_id?: number | null;
  error?: string | null;
  created_at: ISODateTime;
  completed_at?: ISODateTime | null;
  updated_at: ISODateTime;
  /** Counts of published findings keyed by severity value. */
  findings_summary?: Partial<Record<Severity, number>>;
}

/** A persisted finding as returned by the API. */
export interface Finding {
  id: UUID;
  pr_analysis_id: UUID;
  pull_request_id: UUID;
  repository_id: UUID;
  symbol_id?: UUID | null;
  file_path: string;
  line?: number | null;
  end_line?: number | null;
  severity: Severity;
  /** `0..1`. The publishing gate defaults to `>= 0.7`. */
  confidence?: number;
  category: FindingCategory;
  source: FindingSource;
  status?: FindingStatus;
  title: string;
  message: string;
  explanation?: string | null;
  /** Verbatim facts from the analysis context that support the finding. */
  evidence?: string[];
  suggested_action?: string | null;
  suggested_tests?: string[];
  /** Tool rule identifier, e.g. `"ruff:F401"`. */
  rule_id?: string | null;
  dedupe_key: string;
  github_comment_id?: number | null;
  published_at?: ISODateTime | null;
  created_at: ISODateTime;
}

/**
 * Body of `POST /repositories/{id}/analyze` and `POST /pull-requests/{id}/analyze`.
 *
 * Supply `sha` to pin an exact commit or `ref` to resolve a branch/tag; when both are
 * omitted the repository default branch (or the PR head) is used. `force` bypasses the
 * idempotency check and re-runs an already-completed analysis.
 */
export interface AnalyzeRequest {
  ref?: string | null;
  sha?: string | null;
  force?: boolean;
}

/** An asynchronous analysis job (repository index or pull-request analysis). */
export interface Job {
  id: UUID;
  job_type: JobType;
  status: JobStatus;
  /** `0..100`. */
  progress?: number;
  stage?: string | null;
  attempt?: number;
  max_attempts?: number;
  commit_sha: string;
  error?: string | null;
  queued_at?: ISODateTime | null;
  started_at?: ISODateTime | null;
  completed_at?: ISODateTime | null;
  duration_ms?: number | null;
  repository_id: UUID;
  pull_request_id?: UUID | null;
}

/**
 * One frame of `GET /jobs/{job_id}/events`.
 *
 * Carried by the named SSE events `progress`, `completed`, `failed` and `cancelled`.
 */
export interface JobEvent {
  job_id: UUID;
  status: JobStatus;
  stage?: string | null;
  progress?: number;
  message?: string | null;
  ts?: ISODateTime;
}

/**
 * The `error` frame of the job SSE stream: the job became unreadable, or the stream hit
 * its own duration cap. Clients should reconnect or fall back to polling.
 */
export interface JobStreamError {
  job_id?: UUID;
  code?: string;
  message?: string;
}

/* ========================================================================== */
/* Impact analysis                                                            */
/* ========================================================================== */

/**
 * Body of `POST /impact-analysis` and `POST /repositories/{id}/impact-analysis`.
 *
 * Identify the root either by `symbol_id` or by `qualified_name`; at least one is
 * required or the API answers 422.
 */
export interface ImpactRequest {
  repository_id: UUID;
  symbol_id?: UUID | null;
  qualified_name?: string | null;
  /** `1..10`, default `5`. */
  max_depth?: number;
  relationship_types?: RelationshipType[] | null;
}

/**
 * The blast radius of one symbol: what breaks if it changes.
 *
 * `dependents` are the symbols that (transitively) depend on the root; `dependencies`
 * are what the root itself relies on. `graph` is the renderable sub-graph covering both
 * directions.
 */
export interface ImpactResult {
  root: GraphNode;
  direct_dependents?: number;
  indirect_dependents?: number;
  files_affected?: number;
  apis_affected?: number;
  tests_affected?: number;
  max_depth?: number;
  blast_radius?: number;
  risk_level?: RiskLevel;
  dependents?: GraphNode[];
  dependencies?: GraphNode[];
  endpoints?: Endpoint[];
  tests?: Symbol[];
  cycles?: string[][];
  graph?: GraphResponse;
}

/**
 * A persisted `impact_analyses` row, used for history and caching.
 *
 * No endpoint returns this today; it exists so the shape has a name if one appears.
 */
export interface ImpactAnalysisRecord {
  id: UUID;
  repository_id: UUID;
  repository_version_id: UUID;
  root_symbol_id?: UUID | null;
  root_qualified_name: string;
  direct_dependents?: number;
  indirect_dependents?: number;
  max_depth?: number;
  files_affected?: number;
  apis_affected?: number;
  tests_affected?: number;
  blast_radius?: number;
  risk_level?: RiskLevel;
  graph?: Record<string, unknown>;
  created_at: ISODateTime;
}

/* ========================================================================== */
/* Search                                                                     */
/* ========================================================================== */

/**
 * One result row from keyword, semantic or hybrid search.
 *
 * `id` is stable per hit: the symbol/file UUID for database hits, or the vector-store
 * point id for chunk hits — so it is a `string`, not always a `UUID`.
 */
export interface SearchHit {
  id: string;
  kind: SearchKind;
  name: string;
  qualified_name?: string | null;
  file_path: string;
  language?: Language | null;
  symbol_type?: SymbolType | null;
  symbol_id?: UUID | null;
  start_line?: number | null;
  end_line?: number | null;
  score?: number;
  snippet?: string | null;
  /** Matched fragments, in document order, for client-side emphasis. */
  highlights?: string[];
}

/** Envelope returned by both the keyword and the semantic search endpoints. */
export interface SearchResponse {
  items?: SearchHit[];
  total?: number;
  took_ms?: number;
  /** Falls back to `"keyword"` when the vector store is unavailable. */
  mode?: SearchMode;
}

/** Body of `POST /repositories/{id}/semantic-search`. */
export interface SemanticSearchRequest {
  query: string;
  /** `1..100`, default `20`. */
  limit?: number;
  language?: Language | null;
  symbol_types?: SymbolType[] | null;
  path_prefix?: string | null;
  /** `0..1` relevance floor. */
  min_score?: number | null;
  /** Search a specific indexed version; latest indexed when omitted. */
  commit_sha?: string | null;
}

/* ========================================================================== */
/* Assistant                                                                  */
/* ========================================================================== */

/**
 * Body of `POST /repositories/{id}/assistant`.
 *
 * Omit `conversation_id` to start a new conversation; the response echoes the id that
 * was created.
 */
export interface AssistantRequest {
  question: string;
  conversation_id?: UUID | null;
  /** Upper bound on retrieved symbols placed in the prompt context, `1..50`. */
  max_context_symbols?: number;
}

/** A grounded source reference backing part of an assistant answer. */
export interface Citation {
  file_path: string;
  start_line?: number | null;
  end_line?: number | null;
  symbol?: string | null;
  snippet?: string | null;
  score?: number;
}

/** A repository-aware answer plus the evidence it was derived from. */
export interface AssistantResponse {
  /** Markdown-formatted answer. */
  answer: string;
  citations?: Citation[];
  conversation_id: UUID;
  message_id: UUID;
  model: string;
  tokens_in?: number;
  tokens_out?: number;
  took_ms?: number;
}

/** An assistant conversation scoped to a single repository. */
export interface Conversation {
  id: UUID;
  repository_id: UUID;
  user_id?: UUID | null;
  title: string;
  message_count?: number;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

/** One turn inside an assistant conversation. */
export interface Message {
  id: UUID;
  conversation_id: UUID;
  role: MessageRole;
  content: string;
  citations?: Citation[];
  tokens_in?: number;
  tokens_out?: number;
  model?: string | null;
  created_at: ISODateTime;
}

/* ========================================================================== */
/* Service health                                                             */
/* ========================================================================== */

/** `GET /health` — cheap liveness probe; touches no external dependency. */
export interface HealthResponse {
  status?: "ok";
  version?: string;
  environment?: string;
  uptime_seconds?: number;
  ts?: ISODateTime;
}

/** Result of probing a single dependency (database, redis, qdrant, github, llm). */
export interface ComponentHealth {
  name: string;
  status?: ComponentStatus;
  latency_ms?: number | null;
  detail?: string | null;
  required?: boolean;
}

/**
 * `GET /health/ready` — aggregate readiness.
 *
 * `status` is `"ok"` only when every required component is `"ok"`; a failing optional
 * component (qdrant, the LLM provider, the GitHub App) yields `"degraded"`.
 */
export interface ReadinessResponse {
  status?: ComponentStatus;
  components?: ComponentHealth[];
  ts?: ISODateTime;
}

/* ========================================================================== */
/* Query-parameter shapes                                                     */
/* ========================================================================== */

/** `page` is 1-based; `page_size` is capped at 100 by the server. */
export interface PaginationParams {
  page?: number;
  page_size?: number;
}

/** Query for `GET /repositories`. */
export interface RepositoryListParams extends PaginationParams {
  /** Case-insensitive substring of the name or full name. */
  q?: string;
  /** Filter on the automatic-analysis switch. Omit for both. */
  analysis_enabled?: boolean;
  /** Restrict to one GitHub App installation (the CodeLens UUID). */
  installation_id?: UUID;
  /** Include repositories that have been disconnected. */
  include_inactive?: boolean;
}

/** Query for `GET /repositories/{id}/hotspots`. */
export interface HotspotParams {
  /** `1..200`, default `20`. */
  limit?: number;
  /** `0..100`; ignore files scoring below this. */
  min_score?: number;
}

/** Query for `GET /repositories/{id}/jobs`. */
export interface JobListParams extends PaginationParams {
  status?: JobStatus;
  job_type?: JobType;
}

/** Query for `GET /repositories/{id}/pull-requests`. */
export interface PullRequestListParams extends PaginationParams {
  status?: PullRequestStatus;
}

/**
 * Query for `GET /repositories/{id}/graph` and `/dependencies`.
 *
 * `direction` is accepted by `/graph` only — `/dependencies` always walks outward.
 */
export interface GraphParams {
  /** Node id (`path::Qualified.name`), qualified name, or bare name to expand from. */
  root?: string;
  /** `1..10` hops from `root`, default `2`. */
  depth?: number;
  /** Restrict edges to these relationship types. */
  types?: RelationshipType[];
  /** `1..5000` symbol nodes, default `500`. */
  limit?: number;
  direction?: GraphDirection;
  /** Add `file::path` nodes and their containment edges. */
  include_files?: boolean;
}

/** Query for `GET /repositories/{id}/symbols`. */
export interface SymbolListParams extends PaginationParams {
  /** Case-insensitive name / qualified-name filter. */
  q?: string;
  type?: SymbolType;
  /** Exact repository-relative file path. */
  file?: string;
  /** `1..200` ranked candidate pool when `q` is given, default `100`. */
  limit?: number;
}

/** Query for `GET /repositories/{id}/search`. */
export interface SearchParams {
  q: string;
  /** Restrict to symbols or to files; both when omitted. Never `"chunk"` here. */
  kind?: Exclude<SearchKind, "chunk">;
  /** `1..100`, default `20`. */
  limit?: number;
}

/** Query for `GET /pull-requests/{id}/findings`. */
export interface FindingListParams {
  /** `0..1` inclusive floor, default `0.7`. Pass `0` to see what the filter dropped. */
  min_confidence?: number;
  /** Minimum severity; `"high"` returns high and critical. */
  severity?: Severity;
  category?: FindingCategory;
  /** Omit for every status, suppressed included. */
  status?: FindingStatus;
  /** `1..500`, default `200`. */
  limit?: number;
}

/** Query for `GET /repositories/{id}/conversations`. */
export interface ConversationListParams {
  /** Return only the threads this user started. */
  mine?: boolean;
  /** `1..100`, default `50`. */
  limit?: number;
}

/** Query for `GET /conversations/{id}/messages`. */
export interface MessageListParams {
  /** `1..500` most recent turns, default `100`. */
  limit?: number;
}

/** Query for `GET /github/installations`. */
export interface InstallationListParams {
  /** Include installations the App has been uninstalled from. */
  include_deleted?: boolean;
}
