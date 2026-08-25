export const meta = {
  name: 'backend-completion',
  description: 'Finish CodeLens phase 3: verify the GitHub service layer, then build the RAG pipeline, the analysis orchestrator and the Celery workers',
  phases: [
    { title: 'Verify GitHub layer' },
    { title: 'Orchestration' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const APP = ROOT + '/backend/app'
const PY = ROOT + '/.venv/Scripts/python.exe'

const PREAMBLE = `You are building the backend of **CodeLens AI** — a GitHub App that analyses Pull Requests
for bugs, dependency risk and missing tests. Deterministic analysis first, LLM second.

Repository root: ${ROOT}
Backend package: ${APP}  (importable as \`app\`, working directory \`${ROOT}/backend\`)

BEFORE WRITING ANY CODE you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md  — NORMATIVE. Sections 2-9 and 13.1 and 15.
  2. The files you will build on. They are ALREADY WRITTEN — read them, do not guess:
       ${APP}/models/         (all 19 tables + enums)
       ${APP}/schemas/        (all Pydantic request/response models)
       ${APP}/core/           (config, db, security, errors, logging, metrics, celery_app,
                               rate_limit, deps, pagination)
       ${APP}/repositories/   (19 modules — the data-access layer, ALREADY DONE)
       ${APP}/services/github/ (GitHub App integration, ALREADY DONE)
       ${APP}/services/risk/   (risk engine, rules, weights, ALREADY DONE)
       ${APP}/services/ai/     (llm.py, embeddings.py, vector_store.py, prompts.py — DONE)
       ${APP}/services/ml/     (predictor.py — ALREADY DONE)
  3. ${ROOT}/docs/decisions/   — the ADRs. They explain WHY; respect them.

ALREADY-VERIFIED FACTS (do not re-derive):
- \`app.models\` exports 46 names and defines exactly 19 tables. \`app.schemas\` exports 73.
- \`app.repositories\` exports 42 names. \`app.services.github\` exports 43,
  \`app.services.risk\` 43, \`app.services.ai\` 30, \`app.services.ml\` 4.
  **These all import cleanly and are ruff-clean — read their real signatures and code
  against them. Where this brief and the real code disagree, THE REAL CODE WINS.**
- \`from app.core.config import settings\` works; \`settings.api_v1_prefix == "/api/v1"\`.
- \`app.core.db\` provides \`engine\`, \`SessionLocal\`, \`get_db()\` (FastAPI dependency) and
  \`session_scope()\` (context manager for workers).
- \`app.core.errors\` provides CodeLensError + NotFoundError, PermissionDeniedError,
  AuthError, ValidationError, ConflictError, RateLimitError, ExternalServiceError,
  AnalysisError, TransientError, PermanentError.
- \`app.core.logging.get_logger(__name__)\` returns a structlog logger.
- Python must run on **3.11 and 3.12**: no PEP 695 syntax, no typing.override.

THE ANALYZER PACKAGE (\`codelens_analyzer\`) is a separate, FINISHED package (48 modules,
205 tests passing). Read its real code at ${ROOT}/analyzer/codelens_analyzer/ before using
it — in particular \`models.py\`, \`api.py\`, \`graph/model.py\`, \`graph/traversal.py\`,
\`git/diff.py\`, \`git/history.py\`, \`static_analysis/runner.py\` and
\`embeddings/chunking.py\`. Never import \`app.*\` from the analyzer.

**It is NOT on sys.path from the backend working directory.** Verify with
\`PYTHONPATH=${ROOT}/analyzer\` set, e.g.

    cd ${ROOT}/backend && PYTHONPATH=${ROOT}/analyzer DATABASE_URL='postgresql+psycopg://codelens:codelens@localhost:55432/codelens' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -c "import app.services.analysis"

Use \`${PY}\` explicitly — the default \`python\` on this machine is 3.14, which has no
tree-sitter wheels.

HARD RULES
- Write ONLY the files assigned to you. Other agents are writing sibling modules right now.
  Do NOT edit, reformat or "improve" any existing file that is not on your list.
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
- Match the house style of the existing modules: module docstring explaining the *why*,
  section banners, sorted \`__all__\` (ruff RUF022), keyword-only optional args.

VERIFY YOUR OWN WORK before reporting. At minimum every module you write must import, and
\`${PY} -m ruff check <your files>\` must be clean. Exercise anything with real logic.

Return a plain-text list of the absolute file paths you created, what you verified and how,
plus any notes downstream agents need (real signatures, discrepancies, gotchas).`

// ===========================================================================
// Phase 1 — verify the GitHub layer.
//
// Its eight modules were written by an agent that was killed by a process restart while it
// was still running its own verification, so the files exist and import but never passed
// their author's check. This runs ALONE and BEFORE wave 2 on purpose: the orchestrator
// wires publishing through these names, and a rename landing while it reads them would
// produce a mismatch that no test here would catch.
// ===========================================================================

phase('Verify GitHub layer')

const verifyGithub = await agent(`${PREAMBLE}

YOUR ASSIGNMENT IS VERIFICATION AND REPAIR, NOT AUTHORSHIP.

The eight modules in ${APP}/services/github/ are already written:
  __init__.py, app_auth.py, client.py, webhook.py, checks.py, review.py,
  installation_sync.py, markdown.py

They import cleanly and \`ruff check\` passes. But the agent that wrote them was killed by
a process restart **while it was running its own verification**, so nothing beyond import
and lint has ever been checked. Your job is to be the check that never ran.

**DO NOT REWRITE THESE FILES FROM SCRATCH.** Read them, verify them against the contract,
and fix what is actually wrong. A file that is correct should come back untouched.

**DO NOT RENAME ANY PUBLIC SYMBOL.** Three other agents start the moment you finish and
will code against exactly the names now in \`app.services.github.__all__\`. If a name is
genuinely wrong, keep it and say so in your report rather than breaking them.

Verify against build-contract sections 5-7 and ADR-0012. Specifically:

app_auth.py
- RS256 app JWT, \`iat\` backdated ~60s for clock skew, \`exp\` <= 10 minutes (GitHub
  rejects longer). Installation tokens cached until shortly before expiry and refreshed,
  never logged.
- The private key is read from settings; a PEM with escaped newlines must still parse.

client.py
- Every call authenticated as the *installation*, not the app, except the endpoints that
  require the app JWT.
- Rate limiting: honours \`X-RateLimit-Remaining\` / \`Retry-After\`, retries with backoff
  on 403 secondary limits and 5xx, and does NOT retry 4xx that will never succeed.
- Pagination is followed to completion. Timeouts set on every request.
- Tokens never appear in an exception message or a log line.

webhook.py
- **Signature verification uses \`hmac.compare_digest\` against the sha256 header.** A
  missing, malformed or wrong signature must be rejected. This is the security boundary of
  the whole product — check it first and check it carefully.
- Delivery ids are de-duplicated through WebhookEventRepo (replays are expected).
- Unknown event types are ignored gracefully, not treated as errors.

checks.py / review.py
- Check-run lifecycle (queued -> in_progress -> completed) with the right conclusion.
- Review comments only on lines the PR actually touched; a comment on an untouched line is
  a 422 from GitHub and must be handled explicitly rather than failing the publish.
- Re-analysis updates existing CodeLens comments via the hidden
  \`<!-- codelens:{dedupe_key} -->\` marker instead of duplicating them.

markdown.py
- Pure functions, no I/O. Body capped at 65000 chars with a truncation notice.
- User-controlled text escaped — a PR title containing markdown or HTML must not break out.

installation_sync.py
- Upserts under the installation's organization, deactivates repos no longer covered.

HOW TO VERIFY — actually run things, do not read-and-assume:
1. Import every module with PYTHONPATH set as shown above.
2. \`${PY} -m ruff check ${APP}/services/github\` and \`ruff format --check\`.
3. Write a throwaway script in your scratchpad that exercises the pure logic for real:
   markdown rendering (including a hostile PR title and an over-long body), the dedupe
   marker round-trip, signature verification with a correct signature, a wrong one, a
   missing header and a malformed header, and the JWT claim window. Delete it after, or
   leave it in your scratchpad — do NOT leave stray files in the repo.
4. Check every call into \`app.repositories\` against the real repo signatures.

Report: what you checked, what you found, what you changed (file + what was wrong), and
anything the orchestrator agent must know about these names and behaviours.`,
  { label: 'verify-github', phase: 'Verify GitHub layer' })

const GITHUB_NOTES = String(verifyGithub || '(no report)').slice(0, 4000)

// ===========================================================================
// Phase 2 — the three remaining service areas, concurrently.
// Peak concurrency 3, within the user's cap of 5.
// ===========================================================================

phase('Orchestration')

const aiRag = () => agent(`${PREAMBLE}

The provider layer is ALREADY WRITTEN at ${APP}/services/ai/ — \`llm.py\`,
\`embeddings.py\`, \`vector_store.py\` and \`prompts.py\` exist and export 30 names between
them. **Read them first and code against their real signatures.**

YOUR ASSIGNMENT: the RAG pipeline and the finding filter. Create ONLY:
- ${APP}/services/ai/chunking.py
- ${APP}/services/ai/retrieval.py
- ${APP}/services/ai/context.py
- ${APP}/services/ai/findings.py
- ${APP}/services/ai/summary.py
- ${APP}/services/ai/filter.py
- ${APP}/services/ai/assistant.py

You will also need to add your new names to the existing
${APP}/services/ai/__init__.py — that is the ONE existing file you may edit, and only to
extend its imports and \`__all__\`.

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

The GitHub layer has just been verified. Notes from that agent — treat these names and
behaviours as authoritative when you wire publishing:
${GITHUB_NOTES}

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

A sibling agent is writing ${APP}/services/ai/{chunking,retrieval,context,findings,summary,
filter,assistant}.py **right now**. Code against the names in this brief and in the
contract for those; do not edit them, and do not wait for them.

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

A sibling agent is writing ${APP}/services/analysis/orchestrator.py **right now**, which is
what your two big tasks call. Code against \`run_repository_index(db, job)\` and
\`run_pull_request_analysis(db, job)\` as named in this brief; import them inside the task
body rather than at module import time, so your modules import cleanly even while that file
is still being written.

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

const w2 = await parallel([aiRag, analysisSvc, workers])
log(`Orchestration wave done (${w2.filter(Boolean).length}/3 agents reported)`)

return {
  githubVerification: GITHUB_NOTES,
  waveReports: w2.map((r, i) =>
    `[${['ai-rag', 'analysis-orchestrator', 'workers'][i]}] ${String(r || 'NO REPORT').slice(0, 1200)}`),
}
