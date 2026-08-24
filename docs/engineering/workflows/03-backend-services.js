export const meta = {
  name: 'codelens-backend-services',
  description: 'CodeLens AI phase 3: data-access layer, GitHub App integration, analysis orchestration, risk engine, AI/RAG layer, Celery workers',
  phases: [
    { title: 'Data + providers' },
    { title: 'Domain services' },
    { title: 'Orchestration' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const APP = ROOT + '/backend/app'

const PREAMBLE = `You are building the backend of **CodeLens AI** — a GitHub App that analyses Pull Requests
for bugs, dependency risk and missing tests. Deterministic analysis first, LLM second.

Repository root: ${ROOT}
Backend package: ${APP}  (importable as \`app\`, working directory \`${ROOT}/backend\`)

BEFORE WRITING ANY CODE you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md  — NORMATIVE. Sections 2-9 and 13.1 and 15.
  2. The files you will build on. They are ALREADY WRITTEN — read them, do not guess:
       ${APP}/models/       (all 19 tables + enums; read enums.py and the models you touch)
       ${APP}/schemas/      (all Pydantic request/response models)
       ${APP}/core/         (config, db, security, errors, logging, metrics, celery_app,
                             rate_limit, deps, pagination)
  3. ${ROOT}/docs/decisions/   — the ADRs. They explain WHY; respect them.

ALREADY-VERIFIED FACTS (do not re-derive):
- \`app.models\` exports 46 names and defines exactly 19 tables. \`app.schemas\` exports 73.
- \`from app.core.config import settings\` works; \`settings.api_v1_prefix == "/api/v1"\`.
- \`app.core.db\` provides \`engine\`, \`SessionLocal\`, \`get_db()\` (FastAPI dependency) and
  \`session_scope()\` (context manager for workers).
- \`app.core.errors\` provides CodeLensError + NotFoundError, PermissionDeniedError,
  AuthError, ValidationError, ConflictError, RateLimitError, ExternalServiceError,
  AnalysisError, TransientError, PermanentError.
- \`app.core.logging.get_logger(__name__)\` returns a structlog logger.
- Python must run on **3.11 and 3.12**: no PEP 695 syntax, no typing.override.

THE ANALYZER PACKAGE (\`codelens_analyzer\`) is a separate installed package that is
ALREADY BUILT. Read its real code at ${ROOT}/analyzer/codelens_analyzer/ before using it —
in particular \`models.py\`, \`api.py\`, \`graph/model.py\`, \`graph/traversal.py\`,
\`git/diff.py\`, \`static_analysis/runner.py\` and \`embeddings/chunking.py\`.
Its headline entry points are \`analyze_repository(root, ...) -> RepositoryAnalysis\`,
\`analyze_changed(...)\`, \`GitRepo\`, \`diff()\`, \`diff_symbols()\`, \`classify_change()\`,
\`build_graph_from_records(nodes, edges)\`, \`bfs_dependents/bfs_dependencies\`,
\`run_tools()\` and \`chunk_symbols()\`. Never import \`app.*\` from the analyzer.

HARD RULES
- Write ONLY the files assigned to you. Other agents are writing sibling modules right now.
- COMPLETE, WORKING code. No TODOs, no \`pass\` stubs, no NotImplementedError except where
  the contract says a component is optional.
- \`from __future__ import annotations\` first line of every module. Full type hints.
  Docstrings on every public class and function. Line length <= 100.
- **Tenant isolation is a security requirement (ADR-0014).** Every repository-scoped query
  filters by organization_id. Never trust an id from the request.
- **Never execute analysed repository code (ADR-0013).**
- Secrets (GitHub tokens, API keys) must never reach a log line or an exception message.
  Use \`codelens_analyzer.security.redaction.redact_secrets\` where text may contain them.
- Prometheus metrics from \`app.core.metrics\` must be recorded on the paths the contract
  names (analysis duration, queue latency, LLM latency/tokens/cost, parse errors,
  findings emitted, worker failures).

Return a plain-text list of the absolute file paths you created, then notes for downstream
agents about anything you named differently from this brief.`

phase('Data + providers')

const dataAccess = await agent(`${PREAMBLE}

YOUR ASSIGNMENT: the entire data-access layer. Every other backend agent imports from you,
so you run FIRST and alone. Get the names exactly right.

Create ${APP}/repositories/ with: __init__.py, base.py, organization.py, user.py,
installation.py, repository.py, version.py, file.py, symbol.py, relationship.py,
metrics.py, pull_request.py, pr_analysis.py, finding.py, job.py, webhook_event.py,
conversation.py, impact.py, risk_profile.py

(NOTE: this package is the *data-access* layer — "repository pattern". It is unrelated to
git repositories, which are the \`Repository\` model. The contract calls this out; keep the
docstrings unambiguous.)

base.py:
- \`ModelT = TypeVar("ModelT", bound=Base)\`
- \`class BaseRepo(Generic[ModelT])\` with \`model: type[ModelT]\` class attribute and
  \`__init__(self, db: Session)\`. Methods: \`get(id) -> ModelT | None\`,
  \`get_or_404(id, *, detail=None) -> ModelT\` (raises NotFoundError),
  \`list(*, filters=None, order_by=None, limit=None, offset=None) -> list[ModelT]\`,
  \`count(*, filters=None) -> int\`, \`create(**kwargs) -> ModelT\`,
  \`create_many(rows: list[dict]) -> list[ModelT]\`, \`update(obj, **kwargs) -> ModelT\`,
  \`delete(obj) -> None\`, \`exists(**kwargs) -> bool\`,
  \`paginate(stmt, page, page_size) -> tuple[list[ModelT], int]\`.
  Use SQLAlchemy 2.0 \`select()\` style throughout. \`flush()\` but do NOT \`commit()\` —
  transaction control belongs to the caller (\`get_db\` / \`session_scope\`). Document that.

Per-repo requirements (each subclasses BaseRepo):
- OrganizationRepo: get_by_slug, get_or_create_for_github_account(login, account_id).
- UserRepo: get_by_email, get_by_github_id, create_with_password(...), touch_last_login.
- InstallationRepo: get_by_installation_id(int), upsert_from_webhook(payload) ->
  (installation, created), mark_suspended, mark_deleted, list_for_organization.
- RepositoryRepo: **every method takes organization_id**. get_for_org(id, organization_id)
  -> Repository | None ; get_by_github_id(org_id, github_repo_id) ;
  get_by_full_name(org_id, full_name) ; list_for_org(org_id, *, q, page, page_size) ->
  (rows, total) ; upsert_from_github(org_id, installation, payload) ;
  set_last_indexed(repo, sha, at) ; stats(repository_id) -> dict with files/symbols/
  relationships/loc/languages computed from the latest indexed version.
- VersionRepo: get_by_sha(repository_id, sha), latest_indexed(repository_id),
  baseline(repository_id) (latest INDEXED version on the default branch),
  create_pending(repository_id, sha, branch), mark(status, **fields),
  set_counts(version, files, symbols, relationships), prune_old(repository_id, keep=5)
  -> list of deleted version ids (used to clean Qdrant too).
- FileRepo: bulk_insert(version_id, rows: list[dict]) using
  \`session.execute(insert(File), rows)\` for speed; by_path(version_id, path);
  tree(version_id) -> list[File]; paths(version_id) -> dict[str, UUID]
  (path -> file id, needed to wire symbols); test_files(version_id).
- SymbolRepo: bulk_insert(version_id, rows) (must handle 50k+ rows efficiently — chunk at
  1000 and use \`insert().returning()\` only when ids are needed; prefer client-side uuid4
  so no returning is required, per ADR-0015);
  by_qualified_name(version_id, file_path, qualified_name);
  id_map(version_id) -> dict[str, UUID] keyed by the analyzer node id
  \`f"{file_path}::{qualified_name}"\` — this is the join key between the analyzer and the
  database, so name it clearly; search(version_id, q, *, types, limit) with an ILIKE
  prefix/substring ranking; get_with_file(symbol_id); for_files(version_id, paths);
  changed_symbols(version_id, paths, line_ranges).
- RelationshipRepo: bulk_insert(version_id, rows);
  **dependents(version_id, symbol_ids, max_depth, types, limit)** and
  **dependencies(...)** implemented with a PostgreSQL \`WITH RECURSIVE\` CTE returning
  (symbol_id, depth, path) — this is the graph-traversal showcase, write it carefully and
  document the SQL. Guard depth and row count. Also: edges_for_version(version_id, types)
  -> list of lightweight tuples for rebuilding the in-memory graph;
  fan_in_out(version_id) -> dict[UUID, tuple[int,int]]; unresolved_count(version_id).
- MetricsRepo: bulk_insert_symbol_metrics, bulk_insert_file_metrics,
  for_symbols(symbol_ids), hotspots(version_id, limit), aggregate(version_id) -> dict
  (avg/max complexity, total loc, high-complexity count).
- PullRequestRepo: upsert_from_webhook(repository, payload) -> (pr, created);
  get_for_org(pr_id, organization_id); list_for_repository(repository_id, *, status, page,
  page_size); mark_closed/merged; open_count(repository_id).
- PRAnalysisRepo: get_by_head_sha(pull_request_id, head_sha); create_pending(...);
  latest_for_pr(pull_request_id); complete(analysis, **fields);
  fail(analysis, error); history(repository_id, limit) (for the risk trend chart).
- FindingRepo: bulk_insert(rows); for_analysis(pr_analysis_id, *, status, min_severity);
  mark_published(finding, github_comment_id); counts_by_severity(pr_analysis_id) ->
  dict[str,int]; suppressed(pr_analysis_id); existing_dedupe_keys(pr_analysis_id) -> set.
- JobRepo: get_by_idempotency_key(key); create_job(...); transition(job, status, *, stage,
  progress, error) writing an entry into \`stages\` JSONB with a UTC timestamp so the SSE
  stream and the UI can show a timeline; claim(job, worker_id, ttl) -> bool (optimistic
  UPDATE ... WHERE status IN (...) AND locked_by IS NULL, returning rowcount);
  release(job); stale(older_than) -> list[AnalysisJob]; recent_for_repository(...).
- WebhookEventRepo: seen(delivery_id) -> bool; record(delivery_id, event_type, action,
  payload, ...) -> (event, created) handling the unique violation as "already seen";
  mark_processed(event, error=None).
- ConversationRepo: get_or_create(repository_id, user_id, conversation_id);
  add_message(conversation, role, content, citations, tokens_in, tokens_out, model);
  history(conversation_id, limit) -> list[Message] (chronological).
- ImpactRepo: record(...) ; recent(repository_id, limit).
- RiskProfileRepo: default_for_organization(org_id) returning the org profile, else the
  global default, else None (the engine falls back to DEFAULT_WEIGHTS).

__init__.py re-exports every repo class with __all__.`, { label: 'data-access', phase: 'Data + providers' })

phase('Domain services')

const githubSvc = () => agent(`${PREAMBLE}

The data-access layer is written; here is its report:
${String(dataAccess).slice(0, 3500)}

YOUR ASSIGNMENT: the GitHub App integration (ADR-0012). Create ONLY:
- ${APP}/services/__init__.py
- ${APP}/services/github/__init__.py
- ${APP}/services/github/app_auth.py
- ${APP}/services/github/client.py
- ${APP}/services/github/webhook.py
- ${APP}/services/github/checks.py
- ${APP}/services/github/review.py
- ${APP}/services/github/installation_sync.py
- ${APP}/services/github/markdown.py

app_auth.py:
- \`class GitHubAppAuth\`: \`app_jwt() -> str\` — PyJWT RS256, iat backdated 60s for clock
  skew, exp +9 minutes (GitHub's max is 10), iss = app id.
  \`installation_token(installation_id: int) -> InstallationToken\` — POST
  /app/installations/{id}/access_tokens, cached in Redis under
  \`codelens:ghtoken:{installation_id}\` with a TTL of (expires_at - now - 60s).
  \`@dataclass InstallationToken(token, expires_at, permissions, repository_selection)\`.
  \`is_configured() -> bool\`. If not configured, raise \`ExternalServiceError\` with
  code \`github_not_configured\` and status 503 (contract section 15).
  The token value must never be logged.

client.py:
- \`class GitHubClient\` wrapping \`httpx.Client\` (sync — the workers are sync, ADR-0005).
  Constructor takes a token and optional base_url from settings. Sets Accept
  \`application/vnd.github+json\`, \`X-GitHub-Api-Version: 2022-11-28\`, a User-Agent, and
  a 30s timeout. Context-manager support.
- Retry with tenacity: 3 attempts, exponential backoff + jitter, retry ONLY on
  httpx.TransportError / 5xx / 429. On 429 or 403-with-\`x-ratelimit-remaining: 0\`, sleep
  until \`x-ratelimit-reset\` (capped at 60s) then retry once. Raise
  \`ExternalServiceError\` on final failure, with the response body truncated and scrubbed.
- Methods: get_repo(owner, name), list_installation_repositories() (paginated),
  get_pull_request(owner, name, number), list_pull_requests(owner, name, state),
  get_pr_files(owner, name, number) (paginated, capped),
  compare(owner, name, base, head), get_file_content(owner, name, path, ref) -> bytes|None,
  list_commits(owner, name, sha, per_page),
  create_check_run(...), update_check_run(...),
  create_review(owner, name, number, *, body, event, comments),
  create_issue_comment(owner, name, number, body),
  list_review_comments(owner, name, number),
  get_installation_repositories(),
  \`paginate(url, params)\` generator honouring the Link header.
- \`clone_url_with_token(repo_full_name, token) -> str\` producing
  \`https://x-access-token:{token}@github.com/{full_name}.git\`, with a docstring warning
  that the result must never be logged.

webhook.py:
- \`verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool\`
  using \`hmac.compare_digest\` on the \`sha256=\` hex digest. Constant-time, and returns
  False (never raises) on a malformed header. If no secret is configured, return False
  and log an error — fail closed.
- \`@dataclass WebhookEvent(delivery_id, event_type, action, installation_id, payload,
  repository_full_name)\` and \`parse_event(headers, body) -> WebhookEvent\`.
- \`handle_event(db: Session, event: WebhookEvent) -> AnalysisJob | None\` — the dispatcher.
  Records the delivery via WebhookEventRepo (returning None immediately if already seen —
  idempotency, ADR-0007). Handles:
    installation (created / deleted / suspend / unsuspend),
    installation_repositories (added / removed),
    pull_request (opened, synchronize, reopened -> create job; closed -> mark status),
    push to the default branch -> enqueue a baseline re-index,
    ping -> no-op.
  For PR events it upserts the Repository and PullRequest rows and calls
  \`app.workers.idempotency.get_or_create_job(...)\`. IMPORTANT: it must NOT call
  \`.delay()\` itself — return the job and let the API layer enqueue after commit, so a
  task can never observe an uncommitted row. Document that ordering rule.
  Skip draft PRs unless \`repository.settings.get("analyze_drafts")\` is true.

checks.py:
- \`class CheckRunPublisher(client, repository)\`:
  \`start(pr, head_sha) -> int\` creates a check run named "CodeLens AI" with
  status in_progress and returns its id;
  \`complete(check_run_id, pr_analysis, findings)\` sets conclusion
  (success | neutral | failure — failure only for CRITICAL, neutral for HIGH, per a
  documented policy), a title like "Risk: HIGH (76/100)", a summary built by markdown.py,
  and up to 50 \`annotations\` (GitHub's per-request cap) derived from findings;
  \`fail(check_run_id, message)\` for analysis errors.

review.py:
- \`class ReviewPublisher(client, repository)\`:
  \`publish(pr, pr_analysis, findings) -> PublishResult\`.
  Posts ONE review containing the summary body plus inline comments, using
  POST /pulls/{n}/reviews with \`event="COMMENT"\` and a \`comments\` array
  (path + line + side="RIGHT" + body). Never \`REQUEST_CHANGES\` — CodeLens advises, it
  does not block.
  Findings whose line is not in the PR diff cannot be commented on inline; GitHub rejects
  the whole review if any position is invalid, so validate every comment against the set
  of changed lines FIRST and demote invalid ones into the summary body. This is a real
  failure mode — handle it explicitly.
  Update, rather than duplicate, on re-analysis: look up existing CodeLens comments by a
  hidden marker \`<!-- codelens:{dedupe_key} -->\` embedded in each body, and skip ones
  already posted. \`@dataclass PublishResult(review_id, posted, skipped, demoted, errors)\`.

markdown.py — pure functions, fully unit-testable, no I/O:
- \`render_summary(pr_analysis, findings, repository, dashboard_url) -> str\` producing the
  PR summary comment from contract/spec section 35: a "## CodeLens Analysis" heading,
  a risk line with an emoji, a risk-breakdown table, Changes / Impact / Findings sections,
  a Recommendation, and a footer linking to the dashboard. Use collapsible
  \`<details>\` blocks for long lists.
- \`render_finding(finding) -> str\` — the inline comment body from spec section 34:
  a severity emoji + title, the explanation, an \`Evidence\` bullet list, a suggested
  action, and \`Confidence: 96%\`. Ends with the hidden dedupe marker.
- \`render_check_summary(...)\`, \`severity_emoji(sev)\`, \`risk_emoji(level)\`,
  \`progress_bar(score)\`. Escape/limit user-controlled text; cap the whole body at 65000
  chars (GitHub's limit) with a truncation notice.

installation_sync.py:
- \`sync_installation_repositories(db, installation) -> list[Repository]\` — lists the
  installation's repos, upserts them under the installation's organization, deactivates
  repositories no longer covered, and returns the live set.`, { label: 'github-service', phase: 'Domain services' })

const riskSvc = () => agent(`${PREAMBLE}

The data-access layer is written; here is its report:
${String(dataAccess).slice(0, 2500)}

YOUR ASSIGNMENT: the deterministic risk engine and rule-based findings. This runs BEFORE
the LLM and is the product's source of truth (ADR-0008).

Create ONLY:
- ${APP}/services/risk/__init__.py
- ${APP}/services/risk/weights.py
- ${APP}/services/risk/engine.py
- ${APP}/services/risk/rules.py
- ${APP}/services/ml/__init__.py
- ${APP}/services/ml/predictor.py

weights.py:
- \`DEFAULT_WEIGHTS: dict[str, float]\` exactly as the spec requires:
  dependency_impact 0.25, complexity 0.20, change_size 0.15, historical_churn 0.15,
  test_coverage 0.15, security 0.10. Assert they sum to 1.0 at import time.
- \`DEFAULT_THRESHOLDS = {"low": 30, "medium": 60, "high": 80}\`
- \`level_for_score(score: float, thresholds=None) -> RiskLevel\` implementing
  0-30 LOW, 31-60 MEDIUM, 61-80 HIGH, 81-100 CRITICAL.
- \`load_weights(db, repository) -> tuple[dict[str,float], dict[str,int]]\` resolving the
  repository's risk_profile, then the organization default, then DEFAULT_*. Normalise any
  custom weights to sum to 1.0 and log if they did not.
- \`SATURATION: dict[str, float]\` — the value of each raw signal that maps to a component
  score of 100 (e.g. indirect_dependents 60, lines changed 800, complexity 40). Document
  each choice; these are the tuning knobs.

engine.py — \`class RiskEngine\`:
- \`score(signals: AnalysisSignals, weights, thresholds, *, ml_probability: float | None
  = None) -> RiskBreakdown\` (the Pydantic model in app.schemas.analysis).
- Each of the six components is computed by its own small, individually testable method
  returning 0..100, using **log-scaled saturation** (\`100 * log1p(x) / log1p(SAT)\`,
  clamped) rather than a linear ratio, so one enormous PR does not flatten the scale.
  Document that choice.
    * dependency_impact — indirect+direct dependents, APIs affected (weighted higher),
      blast radius, max fan-in, cycles touched.
    * complexity — max and average cyclomatic complexity of changed symbols, plus
      complexity_delta (a change that *raises* complexity scores higher than one that
      merely touches complex code).
    * change_size — lines added+removed, files changed, symbols changed.
    * historical_churn — churn_score and hotspot_score of the touched files.
    * test_coverage — INVERTED: high coverage lowers risk. Uses test_coverage_ratio,
      tests_changed vs symbols_changed, and missing_test_symbols. A PR that changes code
      and adds no tests must score materially higher.
    * security — security_findings weighted by severity, critical findings, vulnerable
      dependencies. Any critical security finding forces a floor of 60 on this component.
- \`explanations\`: every component gets a one-sentence human explanation naming the actual
  numbers ("17 indirect dependents across 7 files, 2 API endpoints affected").
- Blend with ML when available: \`final = 0.7 * deterministic + 0.3 * (ml_probability*100)\`
  ONLY when ml_probability is not None; record both in the breakdown. Never let the ML
  model move the score by more than 20 points from the deterministic value — document
  that guard rail and why (the deterministic score must stay explainable).
- Hard overrides applied after weighting, each recorded in \`explanations\`:
  a breaking signature change with unupdated callers sets a floor of HIGH; a deleted
  exported symbol with live dependents sets a floor of HIGH.

rules.py — deterministic findings that need no LLM. Each returns
\`list[FindingCreate]\` (app.schemas.finding) with source=GRAPH_ANALYSIS/TEST_ANALYSIS/
RISK_ENGINE, an explicit confidence, and \`evidence\` naming real files and lines:
- \`breaking_change_findings(signals, impact, diff)\` — THE headline rule. For each
  SignatureChange that is_breaking, find callers from the impact graph, determine which
  caller files the PR also modified, and emit a HIGH finding when callers were NOT
  updated: "calculateDraft() changed its signature. CodeLens found 4 callers; 3 were
  updated, but FinalizeVoyage() still uses the old signature." confidence 0.95 when every
  caller is resolved, scaled down by the minimum edge confidence otherwise.
- \`deleted_symbol_findings(...)\` — exported symbol removed while dependents remain.
- \`missing_test_findings(signals, test_analysis)\` — changed non-trivial symbols with no
  associated test and no test file touched. MEDIUM, confidence 0.85.
- \`complexity_findings(...)\` — a changed symbol whose cyclomatic complexity crosses a
  threshold (>15) or increased by >5 in this PR.
- \`cycle_findings(...)\` — the PR introduces or extends a dependency cycle.
- \`hotspot_findings(...)\` — the PR touches a file in the top decile of hotspot score.
- \`security_findings_from_tools(tool_findings)\` — normalise Semgrep/audit results,
  keeping only those on changed lines.
- \`run_all_rules(...) -> list[FindingCreate]\` composing them, each wrapped so one failing
  rule cannot abort the analysis.

predictor.py:
- \`class DefectPredictor\` wrapping \`codelens_ml.predict.DefectPredictor\` behind a
  try/ImportError. \`predict(signals) -> float | None\` converting AnalysisSignals to the
  \`codelens_ml.features.features_from_signals\` dict. Returns None when the package or a
  trained model is absent (contract section 15) — must NEVER raise. Cached module-level
  singleton with \`reload()\`.`, { label: 'risk-engine', phase: 'Domain services' })

const aiCore = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the AI provider layer — the swappable foundation under the RAG pipeline.
Read contract sections 8 and 15, and ADR-0008 / ADR-0011 before starting.

Create ONLY:
- ${APP}/services/ai/__init__.py
- ${APP}/services/ai/llm.py
- ${APP}/services/ai/embeddings.py
- ${APP}/services/ai/vector_store.py
- ${APP}/services/ai/prompts.py

llm.py:
- \`@dataclass LLMResponse\`: text, model, tokens_in, tokens_out, cost_usd, latency_ms,
  provider, finish_reason, raw. Property \`total_tokens\`.
- \`@dataclass LLMMessage\`: role ("system"|"user"|"assistant"), content.
- \`class LLMProvider(Protocol)\`: \`name\`, \`available: bool\`,
  \`complete(messages, *, max_tokens, temperature, json_schema=None) -> LLMResponse\`.
- Implementations, all sharing one tenacity retry policy (3 attempts, exponential backoff
  with jitter, retry ONLY on timeout / 429 / 5xx) and all recording
  \`LLM_LATENCY\`, \`LLM_TOKENS\` and \`LLM_COST\` metrics:
  * \`MockLLMProvider\` — deterministic and offline. Given a json_schema it returns a
    valid instance of that schema synthesised from the EVIDENCE IN THE PROMPT: it parses
    the evidence block and emits findings mirroring the real signals (breaking change,
    missing test), with plausible confidences. Given no schema it returns a templated
    markdown summary. Zero cost. This is what makes the whole product demoable with no
    keys — make the output genuinely useful, not lorem ipsum.
  * \`OpenAIProvider\` — POST {base_url or https://api.openai.com/v1}/chat/completions,
    \`response_format={"type":"json_schema", "json_schema": {...,"strict":true}}\` when a
    schema is given. Reads usage.prompt_tokens / completion_tokens.
  * \`AnthropicProvider\` — POST https://api.anthropic.com/v1/messages with
    \`anthropic-version: 2023-06-01\`; system prompt goes in the top-level \`system\`
    field, not in messages. Forces JSON via a tool definition whose input_schema is the
    schema. Reads usage.input_tokens / output_tokens.
  * \`GeminiProvider\` — POST {gemini_base_url}/models/{model}:generateContent?key=…,
    body \`{contents:[{role,parts:[{text}]}], systemInstruction, generationConfig:
    {responseMimeType:"application/json", responseSchema, temperature, maxOutputTokens}}\`.
    Gemini roles are "user"/"model" (not "assistant") — map them. Reads
    usageMetadata.promptTokenCount / candidatesTokenCount. This is the intended hosted
    provider (contract 13.1).
  * \`OllamaProvider\` — POST {ollama_base_url}/api/chat with
    \`{model, messages, stream:false, format:<json schema or "json">, keep_alive,
    options:{temperature, num_ctx, num_predict}}\`. Tokens from prompt_eval_count /
    eval_count; cost 0.0. Uses a longer timeout (local models are slow to first token)
    and does NOT retry on timeout as aggressively.
- \`get_llm_provider(name=None) -> LLMProvider\` — cached factory driven by
  \`settings.llm_provider\`. A missing key or an unreachable endpoint logs ONE warning and
  returns MockLLMProvider; it never raises (contract section 15).
- \`complete_json(provider, messages, schema, *, max_tokens, temperature) -> tuple[dict,
  LLMResponse]\` — the function everything else calls. Strips markdown code fences,
  extracts the first balanced JSON object if the model wrapped it in prose, validates
  against the schema, and on failure retries ONCE with a repair message quoting the
  validation error before giving up and raising \`ExternalServiceError\`.
- All prompt text passed to a provider must first go through
  \`codelens_analyzer.security.redaction.redact_secrets\`.

embeddings.py:
- \`class Embedder(Protocol)\`: \`name\`, \`dimension\`, \`embed(texts: list[str]) ->
  list[list[float]]\`, \`embed_one(text) -> list[float]\`.
- \`HashingEmbedder\` — DEFAULT and fully offline. Deterministic: lowercase, tokenise on
  identifier boundaries (split camelCase and snake_case — that matters for code), hash
  each token and each character 3-gram into \`dimension\` buckets with a signed hash,
  apply sublinear tf scaling, then L2-normalise. Must be genuinely useful for
  code retrieval, not random.
- \`SentenceTransformerEmbedder\` — lazy import inside try/ImportError; loads the model
  once; falls back to HashingEmbedder if unavailable.
- \`OpenAIEmbedder\` (POST /v1/embeddings, batched),
  \`GeminiEmbedder\` (POST …:batchEmbedContents, 768-dim),
  \`OllamaEmbedder\` (POST /api/embed with \`{model, input:[...]}\`, 768-dim for
  nomic-embed-text).
- \`get_embedder() -> Embedder\` cached; falls back to HashingEmbedder on any failure and
  logs once. Records the EMBEDDING_LATENCY metric. Every implementation must batch by
  \`settings.embedding_batch_size\` and tolerate a partial batch failure by falling back
  for that batch only.

vector_store.py:
- \`class QdrantStore\` wrapping qdrant_client. \`available\` property.
  \`ensure_collection(dimension)\` — creates the collection with COSINE distance if
  missing; if it exists with a DIFFERENT vector size, log an explicit error naming both
  sizes and set \`self._disabled = True\` rather than corrupting it (contract section 15 —
  this is the nomic-embed-text/text-embedding-004 768-vs-384 trap). Creates payload
  indexes on organization_id, repository_id, repository_version_id and language.
  \`upsert(chunks: list[CodeChunk], vectors, *, organization_id, repository_id,
  repository_version_id, commit_sha)\` batching at 256 points.
  \`search(vector, *, organization_id, repository_version_id, limit, language=None,
  file_path=None, score_threshold=None) -> list[VectorHit]\` — the organization filter is
  MANDATORY and enforced in code, not left to callers (ADR-0014). Add an assertion.
  \`delete_version(repository_version_id)\`, \`delete_repository(repository_id)\`,
  \`count(repository_version_id)\`, \`health() -> bool\`.
  Every method degrades to a no-op / empty list with a warning when Qdrant is unreachable.
- \`@dataclass VectorHit\`: id, score, file_path, qualified_name, start_line, end_line,
  language, symbol_type, text, payload.

prompts.py — all prompt text lives here, nowhere else:
- \`SYSTEM_PR_REVIEWER\` — establishes the core principle: you are given VERIFIED evidence
  from static analysis and a dependency graph; you may only report issues supported by
  that evidence; you must never invent callers, files or line numbers; prefer reporting
  nothing over reporting something uncertain; confidence must reflect evidence strength.
- \`SYSTEM_CODE_ASSISTANT\` — answers questions about the repository using only the
  retrieved context, always citing file and line ranges, and saying "I don't see that in
  the indexed code" when the context does not contain the answer.
- \`SYSTEM_SUMMARISER\`.
- Builders returning \`list[LLMMessage]\`: \`build_findings_prompt(context)\`,
  \`build_summary_prompt(context)\`, \`build_qa_prompt(question, context, history)\`,
  \`build_test_suggestion_prompt(context)\`.
- \`FEW_SHOT_FINDINGS\` — two worked examples: one where the evidence supports a breaking
  change (emit it, high confidence) and one where it is ambiguous (emit nothing). Teaching
  the model to stay silent is the single highest-leverage thing in this file.
- \`render_evidence_block(context) -> str\` — a compact, stable, token-efficient rendering
  of changed symbols, resolved callers with file:line, existing tests, tool findings and
  churn. Deterministic ordering so prompts are cacheable and diffable.`,
  { label: 'ai-providers', phase: 'Domain services' })

phase('Orchestration')

const aiRag = () => agent(`${PREAMBLE}

The provider layer (llm.py / embeddings.py / vector_store.py / prompts.py) is being written
by another agent against the brief in contract section 8. Read those files if they exist
before you finish; code against the names in the contract regardless.

YOUR ASSIGNMENT: the RAG pipeline and the finding filter. Create ONLY:
- ${APP}/services/ai/chunking.py
- ${APP}/services/ai/retrieval.py
- ${APP}/services/ai/context.py
- ${APP}/services/ai/findings.py
- ${APP}/services/ai/summary.py
- ${APP}/services/ai/filter.py
- ${APP}/services/ai/assistant.py

chunking.py — thin backend adapter over
\`codelens_analyzer.embeddings.chunking.chunk_symbols\`: builds the source lookup from the
clone, produces chunks for a version, and provides
\`index_version_chunks(db, version, root, embedder, store) -> int\` (chunk -> embed ->
upsert), reporting progress and recording metrics.

retrieval.py — \`class HybridRetriever(db, embedder, store)\`:
- \`retrieve(query, *, organization_id, version, k=12, language=None) ->
  list[RetrievedChunk]\` combining THREE strategies and fusing them:
    1. exact/prefix symbol search via SymbolRepo.search (highest precision for
       identifiers — "where is calculate_draft" must find the symbol, not vibes);
    2. vector search via QdrantStore.search;
    3. graph expansion — for the top symbol hits, pull their direct callers/callees so the
       model sees how a symbol is used, not just its definition.
  Fuse with **reciprocal rank fusion** (score = sum 1/(60+rank)), documented, with
  per-strategy weights. Deduplicate by symbol node id. Return
  \`@dataclass RetrievedChunk(node_id, file_path, qualified_name, start_line, end_line,
  language, text, score, strategies: list[str], symbol_type)\`.
- \`retrieve_for_pr(...)\` — the PR variant: seeds from changed symbols instead of a query.
- \`classify_query(question) -> QueryKind\` ("symbol_lookup" | "architecture" | "howto" |
  "impact" | "general") used to weight the strategies; a simple, documented, rule-based
  classifier — do NOT spend an LLM call on this.

context.py — \`class ContextBuilder\`:
- \`build_pr_context(db, pr_analysis, signals, impact, diff, tool_findings, retrieved)
  -> PromptContext\` and \`build_qa_context(question, retrieved, history) -> PromptContext\`.
- \`@dataclass PromptContext\`: system, sections (ordered list of (title, body)),
  evidence: dict, citations: list[Citation], token_estimate.
- **Token budgeting is the point of this module.** Given
  \`settings.llm_max_tokens\` and a model context budget, fill sections by priority:
  changed symbol signatures > unresolved-caller evidence > tool findings on changed lines >
  test coverage > retrieved snippets > churn. Truncate snippets from the middle
  (\`truncate_middle\`) keeping the signature line, and drop whole low-priority sections
  before truncating high-priority ones. Report what was dropped in
  \`evidence["context_truncated"]\` so cost/quality regressions are visible.
- Every snippet carries its file path and line range so citations are exact.
- Run every rendered section through \`redact_secrets\`.

findings.py:
- \`generate_findings(provider, context) -> tuple[list[LLMFinding], LLMResponse]\` using
  \`complete_json\` with \`LLMFindingList.json_schema()\`. Post-validate EVERY finding
  against the evidence: the referenced file must be one of the PR's changed files, the
  line must fall inside that file's changed ranges (or the finding is demoted to
  file-level), and each \`evidence\` string must correspond to something in
  \`context.evidence\`. Drop findings that fail — do not repair them. Log the drop rate.
- \`generate_suggested_tests(provider, context) -> list[str]\`.

summary.py — \`generate_pr_summary(provider, context, pr_analysis, signals) -> tuple[str,
LLMResponse]\` producing the markdown of spec section 35. On any LLM failure, fall back to
a fully deterministic template built from the signals so a summary is ALWAYS produced.

filter.py — \`class FindingFilter\` implementing ADR-0009 exactly, in this order:
  1. confidence gate (settings.finding_confidence_threshold)
  2. evidence validation
  3. changed-line scope (\`filter_to_changed_lines\`, context 3)
  4. dedupe by \`Finding.compute_dedupe_key\`, keeping the highest severity x confidence
  5. severity gate (settings.min_severity_to_publish)
  6. cap at settings.max_inline_comments, ranked by severity x confidence
- \`apply(candidates, *, changed_lines, existing_keys) -> FilterResult\` where
  \`@dataclass FilterResult(publish: list, suppress: list, reasons: dict[str, str],
  stats: dict[str, int])\`. EVERY dropped finding is returned with a reason and persisted
  with status SUPPRESSED — never silently discarded (that is how we measure precision).
- \`merge_rule_and_llm_findings(rule_findings, llm_findings)\` — rule findings win on
  conflict because they are deterministic; the LLM's explanation is merged into the rule
  finding's \`explanation\` field when they describe the same issue.

assistant.py — \`answer_question(db, repository, version, question, *, organization_id,
user, conversation_id) -> AssistantResponse\`: load history, classify, retrieve, build
context, call the LLM, extract citations (from the retrieved chunks, never from model
output), persist the exchange via ConversationRepo, and return the schema object with
tokens and timing. Falls back to a retrieval-only answer listing the most relevant symbols
when the LLM is unavailable.`, { label: 'ai-rag', phase: 'Orchestration' })

const analysisSvc = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: analysis orchestration — the state machine that turns a webhook into a
finished PR analysis. This is the spine of the product (spec sections 21-25, ADR-0016).

Create ONLY:
- ${APP}/services/analysis/__init__.py
- ${APP}/services/analysis/ingestion.py
- ${APP}/services/analysis/indexer.py
- ${APP}/services/analysis/diff_analysis.py
- ${APP}/services/analysis/impact.py
- ${APP}/services/analysis/test_analysis.py
- ${APP}/services/analysis/static_analysis.py
- ${APP}/services/analysis/signals.py
- ${APP}/services/analysis/orchestrator.py

ingestion.py:
- \`clone_or_fetch(repository, sha, token, *, base_sha=None) -> CloneHandle\` — resolves
  the clone directory under \`settings.clone_dir\` keyed by repository id, reuses an
  existing clone by fetching rather than re-cloning, guarantees both shas are present
  (\`GitRepo.ensure_commits\`), enforces \`settings.max_repo_size_mb\`, and returns a
  context-manager handle that cleans up on exit when the clone is ephemeral.
  Token scrubbing on every error path.
- \`discover_files(root, limits) -> list[DiscoveredFile]\` delegating to
  \`codelens_analyzer.security.limits.SafeWalk\`.

indexer.py — \`index_version(db, version, root, *, progress=None) -> IndexStats\`:
  runs \`analyze_repository\`, then persists in ONE transaction, in dependency order:
  files -> symbols -> relationships -> symbol_metrics -> file_metrics.
  Build the \`node_id -> file_id\` and \`node_id -> symbol_id\` maps client-side (uuid4,
  ADR-0015) so no round-trips are needed. Unresolved edges are stored with
  \`target_symbol_id=NULL\` and \`target_name\` set — never dropped.
  Then chunk + embed + upsert to Qdrant (best-effort; a Qdrant failure must not fail the
  index). Update version counts and status, and \`repository.last_indexed_*\`.
  Must handle 20k files / 200k symbols without loading everything twice — stream and
  batch, and say so in the docstring.

diff_analysis.py — \`analyse_diff(repo, base_sha, head_sha, *, base_files, root) ->
DiffAnalysis\`:
  \`@dataclass DiffAnalysis(diff: DiffResult, changed_files, changed_symbols:
  list[SymbolChange], head_files: dict[str, ParsedFile], changed_lines: dict[str,set[int]],
  test_files_changed: list[str], signature_changes: list[SignatureChange],
  deleted_public_symbols: list[str])\`.
  Re-parse ONLY changed files at head (ADR-0016) via \`analyze_changed\`, compare against
  the baseline's parsed symbols using \`classify_change\`, and derive the breaking-change
  list. Handle renames and deletions.

impact.py — \`compute_impact(db, version, changed_node_ids, *, max_depth=5, limit=2000) ->
ImpactResult\`:
  Resolve node ids to symbol ids, run \`RelationshipRepo.dependents\` (the recursive CTE),
  then enrich: which dependents are API endpoints, which are tests, which files they live
  in, and the depth of each. Rebuild a small in-memory graph with
  \`build_graph_from_records\` for cycle detection and for the \`GraphResponse\` the UI
  renders, marking changed nodes \`is_changed\` and impacted nodes \`is_impacted\` with
  their \`depth\`. Compute blast_radius = direct + indirect + apis*2 + tests. Also expose
  \`compute_impact_for_symbol(...)\` for the interactive /impact-analysis endpoint,
  returning the \`ImpactAnalysisResult\` schema, and persist via ImpactRepo.

test_analysis.py — \`analyse_tests(db, version, changed_symbols, diff) -> TestAnalysis\`:
  \`@dataclass TestAnalysis(tests_affected, tests_changed, covered_symbols,
  uncovered_symbols, coverage_ratio, related_test_files, suggestions)\`.
  Uses the TESTS relationships built at index time plus the naming/path heuristics.
  IMPORTANT: this is *inferred* linkage, not measured coverage (ADR-0013) — the docstring
  and every user-facing string must say "related tests", never "coverage %", except where
  the ratio is explicitly labelled as inferred.

static_analysis.py — \`run_static_analysis(root, changed_paths, *, languages, timeout) ->
StaticAnalysisResult\` delegating to \`codelens_analyzer.static_analysis.runner.run_tools\`,
then filtering to changed lines and normalising each ToolFinding into a FindingCreate.
Record which tools were skipped and why into the result so it can be stored in
\`pr_analyses.signals["tools_skipped"]\` (contract section 15).

signals.py — \`build_signals(...) -> AnalysisSignals\` exactly as the dataclass is defined
in contract section 8, assembled from the diff, impact, metrics, churn, tests and static
analysis. This is the ONLY input to the risk engine — keep it a pure function of its
arguments so it is trivially testable, and give every field a source comment.

orchestrator.py — the state machine. Two entry points, both taking \`(db, job)\`:
- \`run_repository_index(db, job) -> RepositoryVersion\`
  QUEUED -> CLONING -> PARSING -> GRAPH_BUILDING -> INDEXING -> COMPLETED
- \`run_pull_request_analysis(db, job) -> PRAnalysis\`
  QUEUED -> CLONING -> DIFFING -> PARSING -> GRAPH_BUILDING -> STATIC_ANALYSIS ->
  RISK_ANALYSIS -> AI_REASONING -> PUBLISHING -> COMPLETED
  Steps: ensure a baseline index exists (index it first if not, ADR-0016); clone/fetch;
  diff; impact; static analysis; test analysis; build signals; risk score; rule findings;
  retrieve + build context; LLM findings + summary; merge; filter; persist findings;
  publish check run + review; complete the PRAnalysis row with counts, cost and duration.
- Every stage transition goes through \`JobRepo.transition\` so progress streams to the UI.
- Each stage is individually wrapped: a failure in a NON-ESSENTIAL stage (static analysis,
  AI, publishing) is recorded in \`pr_analyses.signals["stage_errors"]\` and the analysis
  continues with what it has. A failure in an ESSENTIAL stage (clone, diff, impact) fails
  the job. Classify every exception as TransientError (retry) or PermanentError (dead
  letter) — this drives the Celery retry policy. Document the classification table.
- Record ANALYSIS_DURATION, FILES_PROCESSED and FINDINGS_EMITTED metrics.`,
  { label: 'analysis-orchestrator', phase: 'Orchestration' })

const workers = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the Celery worker layer — reliability engineering (spec sections 39-40,
ADR-0006, ADR-0007). Create ONLY:
- ${APP}/workers/__init__.py
- ${APP}/workers/tasks.py
- ${APP}/workers/locking.py
- ${APP}/workers/idempotency.py
- ${APP}/workers/maintenance.py

idempotency.py:
- \`build_idempotency_key(job_type, repository_id, commit_sha, base_sha=None) -> str\` —
  sha256 hex (64 chars) over a canonical, separator-escaped string. Deterministic and
  stable across processes; unit-testable.
- \`get_or_create_job(db, *, job_type, repository, commit_sha, base_sha=None,
  pull_request=None, force=False, max_attempts=3) -> tuple[AnalysisJob, bool]\`.
  Looks up by idempotency key; if a job exists and is terminal-successful and not
  \`force\`, return it with created=False. If it exists and FAILED, reset it for retry.
  \`force=True\` mints a distinct key by appending a counter so history is preserved.
  Handle the concurrent-insert race: catch IntegrityError, roll back to a savepoint and
  re-select. Document that the CALLER must commit before enqueuing the task.

locking.py:
- \`class JobLock\` — a Redis distributed lock. \`acquire()\` uses SET NX PX with a random
  owner token; \`release()\` uses a Lua compare-and-delete so a lock whose TTL expired and
  was re-acquired by another worker is never released by the first; \`extend()\` refreshes
  the TTL (call it between stages of a long analysis). Context-manager support, and
  \`LockNotAcquired\` when someone else holds it. Key format
  \`codelens:lock:analysis:{repository_id}:{head_sha}\`. Degrades to a no-op lock with a
  loud warning if Redis is unavailable — availability beats mutual exclusion here, and the
  idempotency key still prevents duplicate *results*.

tasks.py — the six tasks named in contract section 9. Shared decorator config:
\`bind=True, acks_late=True, reject_on_worker_lost=True, autoretry_for=(TransientError,),
retry_backoff=True, retry_backoff_max=600, retry_jitter=True, max_retries=3,
soft_time_limit=settings.analysis_timeout_seconds,
time_limit=settings.analysis_timeout_seconds + 60\`.
- \`codelens.index_repository(job_id)\` (queue indexing)
- \`codelens.analyze_pull_request(job_id)\` (queue analysis)
- \`codelens.publish_review(pr_analysis_id)\` (queue publish)
- \`codelens.sync_installation(installation_id)\` (queue default)
- \`codelens.reap_stale_jobs()\` and \`codelens.cleanup_clones()\` (beat)
Every task body:
  * opens \`session_scope()\`; never holds a session across a network call it can avoid;
  * records queue latency (now - job.queued_at) into QUEUE_LATENCY on first execution;
  * increments/decrements JOBS_IN_FLIGHT;
  * claims the job via \`JobRepo.claim\` and returns early if another worker holds it;
  * takes the JobLock;
  * increments \`attempt\` and, when attempts are exhausted, transitions to DEAD_LETTER
    with the error recorded — never an infinite retry;
  * catches SoftTimeLimitExceeded and marks the job FAILED with a clear timeout message;
  * increments WORKER_FAILURES on failure;
  * binds \`job_id\` / \`repository_id\` into the structlog context so every log line in
    the task is correlated.

maintenance.py:
- \`reap_stale_jobs(db, *, stale_after_seconds=1800)\` — jobs stuck in a non-terminal
  status past their lock expiry are re-queued (if attempts remain) or dead-lettered.
- \`cleanup_clones(*, max_age_hours=6, max_total_gb=20)\` — remove clone directories not
  touched recently, oldest first, until under the size budget. Windows-safe rmtree.
- \`prune_old_versions(db, keep=5)\` — drop superseded repository_versions and their
  Qdrant points.
Each returns a small stats dict that the task logs.`, { label: 'workers', phase: 'Orchestration' })

const w1 = await parallel([githubSvc, riskSvc, aiCore])
const w2 = await parallel([aiRag, analysisSvc, workers])

log('Backend services complete')
return { dataAccess: String(dataAccess).slice(0, 800), wave1: w1.length, wave2: w2.length }
