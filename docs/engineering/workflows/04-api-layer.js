export const meta = {
  name: 'api-layer',
  description: 'Build the CodeLens FastAPI layer: deps, 12 v1 route modules, main.py, alembic migrations, the seed script, and the backend test suite',
  phases: [
    { title: 'Foundations' },
    { title: 'Routes' },
    { title: 'Wire up' },
    { title: 'Backend tests' },
    { title: 'Verify + repair' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const BE = ROOT + '/backend'
const APP = BE + '/app'
const API = APP + '/api'
const BTESTS = BE + '/tests'
const PY = ROOT + '/.venv/Scripts/python.exe'
const DBURL = 'postgresql+psycopg://codelens:codelens@localhost:55432/codelens'

const PREAMBLE = `You are building the **HTTP layer** of CodeLens AI — a GitHub App that analyses Pull
Requests for bugs, dependency risk and missing tests.

Repository root: ${ROOT}
Backend package: ${APP}

BEFORE WRITING ANY CODE you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md — NORMATIVE. **Section 5 is your spec** and
     lists every endpoint, its path and its exact response model. Sections 0 (conventions),
     4 (core), 6 (schemas), 7 (repositories), 8 (services) and 15 (graceful degradation)
     are binding too.
  2. ${ROOT}/docs/api.md — the API reference the frontend is written against.
  3. ${APP}/schemas/__init__.py and the schema modules you return — **76 schemas already
     exist. Use them. Never invent a response model that is already defined.**
  4. ${APP}/core/ — config, db, deps, security, errors, logging, metrics, pagination,
     rate_limit, celery_app, telemetry. All written. Read them.
  5. ${APP}/repositories/ and ${APP}/services/ — the data-access and service layers.
     **Both are COMPLETE and verified as of this run.** Export counts, so you can tell at
     a glance whether you are importing the right thing:
       app.repositories        42   19 repo classes over a generic BaseRepo
       app.services.github     43   App auth, REST client, webhooks, checks, review
       app.services.risk       43   scoring engine, rules, weights
       app.services.ai         57   providers + RAG pipeline + finding filter + assistant
       app.services.analysis   57   ingestion, indexer, diff, impact, signals, orchestrator
       app.services.ml          4   model predictor
       app.workers             13   six Celery tasks, locking, idempotency, maintenance
     **Read the real signatures of every function you call.** Where this brief and the
     real code disagree, THE REAL CODE WINS — follow it and note the discrepancy in your
     report.
  6. ${APP}/models/ — 19 tables, 50 exports, verified against live PostgreSQL.

THE TWO ENTRY POINTS YOUR ROUTES ENQUEUE (do not reimplement them):
  app.services.analysis.orchestrator.run_repository_index(db, job)
  app.services.analysis.orchestrator.run_pull_request_analysis(db, job)
Routes never call these directly — they create a job through
\`app.workers.idempotency.get_or_create_job\`, commit, then dispatch the matching Celery
task from \`app.workers.tasks\`. Read both modules before writing an enqueue path.

IMPORTING THE ANALYZER: \`codelens_analyzer\` is a sibling package, not installed into the
backend. When you verify by running Python from \`${ROOT}/backend\`, set
\`PYTHONPATH=${ROOT}/analyzer\` or the import fails.

HARD RULES
- Write ONLY the files assigned to you. Sibling agents are writing other route modules
  right now. Do NOT edit, reformat or "improve" a file that is not on your list.
- COMPLETE, WORKING code. No TODOs, no placeholder bodies, no \`pass\` stubs, no
  \`raise NotImplementedError\`.
- Python must run on **3.11 and 3.12**. No PEP 695 syntax (\`class Page[T]\`,
  \`type X = ...\`), no \`typing.override\`. Use \`Generic[T]\`/\`TypeVar\`.
  \`from __future__ import annotations\` as the first statement of every module.
- **SQLAlchemy 2.0 sync.** An endpoint that touches the DB is declared \`def\`, NOT
  \`async def\`, so Starlette runs it in a threadpool. An endpoint that only does async
  I/O (httpx, an LLM call) may be \`async def\` but must NOT hold a \`Session\`.
- Logging: \`from app.core.logging import get_logger\` then \`logger = get_logger(__name__)\`.
  structlog, not stdlib logging (that rule is inverted from the analyzer package).
- Errors: raise subclasses of \`app.core.errors.CodeLensError\`. Do not raise bare
  \`HTTPException\` for domain errors — the handlers in \`main.py\` map CodeLensError to
  RFC-7807-ish JSON. Use \`HTTPException\` only for genuinely HTTP-level concerns.
- Line length 100. Full type hints. Docstrings on every route explaining what it does and
  which permission it requires — FastAPI renders them into the OpenAPI description.
- **Multi-tenancy is not optional.** Every read and write is scoped to the caller's
  organization. A user must never be able to reach another organization's repository,
  pull request, job, symbol or conversation by guessing a UUID. Route through the
  \`get_*_for_user\` dependencies, never a bare \`session.get(Model, id)\`.
- Pagination: \`Page[T]\` = \`{items, total, page, page_size, pages}\`; query params
  \`page\` (1-based, default 1) and \`page_size\` (default 20, max 100). Use the existing
  helper in \`app/core/pagination.py\` — read it first.
- Graceful degradation (contract section 15): a missing optional dependency (Qdrant, the
  LLM provider, GitHub credentials) must produce a degraded-but-honest response, never a
  500. Read section 15 and honour it.

VERIFY YOUR OWN WORK before reporting. Use the Python 3.11 venv at \`${PY}\`.
At minimum:
    cd ${BE} && ${PY} -c "import <your_module>"
and for route modules, mount them on a bare FastAPI app and confirm the routes register
with the expected paths and response models. Local PostgreSQL runs on port **55432**
(native Postgres owns 5432/5433 — do not touch those services); the DSN is
\`${DBURL}\`.

Return a plain-text list of the absolute file paths you created, the exact route paths you
registered, what you verified and how, plus notes downstream agents need.`

// ===========================================================================
// PHASE 1 — shared dependencies and the migration, both independent
// ===========================================================================
phase('Foundations')

const deps = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the shared API dependency layer. **Every route agent codes against your
signatures, so they must be exactly right and you must report them verbatim.** Create ONLY:
- ${API}/__init__.py
- ${API}/deps.py
- ${API}/v1/__init__.py

READ FIRST: ${APP}/core/deps.py (there is ALREADY a core deps module — read it and do not
duplicate what it provides; \`api/deps.py\` builds the auth/tenancy layer on top of it),
${APP}/core/security.py, ${APP}/core/config.py, ${APP}/core/errors.py,
${APP}/core/rate_limit.py, ${APP}/repositories/, ${APP}/models/user.py,
${APP}/models/organization.py, ${APP}/models/enums.py.

Provide, per contract section 5:
- \`get_current_user\` — decodes the bearer JWT via \`app.core.security\`, loads the User,
  raises the right CodeLensError on a missing/expired/invalid token. Use
  \`OAuth2PasswordBearer\`/\`HTTPBearer\` with \`auto_error=False\` so you control the error
  shape.
- \`get_current_active_user\` — plus the is_active check.
- \`get_organization\` — the caller's organization, resolved from the user.
- \`get_repository_for_user(repository_id, ...) -> Repository\` — loads a repository AND
  asserts it belongs to the caller's organization. **404, not 403, when it belongs to
  someone else** — leaking existence is an information disclosure. Document that choice.
- \`get_pull_request_for_user(pull_request_id, ...) -> PullRequest\` — same rule, via its
  repository's organization.
- \`require_role(*roles)\` — a dependency FACTORY returning a callable, checked against the
  user's role enum.
- Add \`get_job_for_user\` and \`get_conversation_for_user\` on the same pattern — the
  jobs and assistant routes need them and they belong here, not duplicated per module.
- Typed \`Annotated\` aliases so route signatures stay readable, e.g.
  \`CurrentUser = Annotated[User, Depends(get_current_active_user)]\`,
  \`SessionDep\`, \`RepoDep\`, \`PRDep\`, \`OrgDep\`. Export them all in a sorted \`__all__\`.

\`api/v1/__init__.py\` stays an empty-but-documented package marker (router.py is written
by a later agent — do NOT create it).

VERIFY: import the module, and instantiate a tiny FastAPI app with one route per dependency
to prove the signatures resolve (FastAPI validates dependency signatures at route
registration, so a mounted app that starts is real proof).

**In your report, list every exported name with its FULL signature and return type.**
Four route agents start the moment you finish and will code against exactly that list.`, { label: 'api-deps', phase: 'Foundations' })

const alembic = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the database migration setup. Create ONLY:
- ${BE}/alembic.ini
- ${BE}/alembic/env.py
- ${BE}/alembic/script.py.mako
- ${BE}/alembic/versions/0001_initial.py

READ FIRST: ${APP}/core/config.py (how the DSN is assembled — env var names, the
\`settings\` object), ${APP}/core/db.py (the engine and \`Base\`), every module in
${APP}/models/, and ${ROOT}/docs/database.md.

**These are the VERIFIED facts about the schema — your migration must reproduce them
exactly:** \`Base.metadata.create_all()\` against PostgreSQL 16 produces
**19 tables, 295 columns, 48 indexes, 36 foreign keys, 15 unique constraints.**

alembic.ini: minimal, \`script_location = alembic\`, no hardcoded URL (env.py reads
\`settings\`), and a \`file_template\` that produces readable revision filenames.

env.py:
- Read the URL from \`app.core.config.settings\`, NOT from alembic.ini, so one source of
  truth. Allow an \`ALEMBIC_DATABASE_URL\` env override for CI.
- \`target_metadata = Base.metadata\` with every model module imported (import
  \`app.models\` — its \`__init__\` already pulls all 19 in) so autogenerate sees them all.
- Support offline and online modes.
- \`compare_type=True\` and \`compare_server_default=True\` so future autogenerate diffs
  are trustworthy.
- \`render_as_batch=False\` (PostgreSQL only).
- Enums are \`sa.Enum(X, native_enum=False, length=48, validate_strings=True)\` — i.e.
  VARCHAR + CHECK, never a PostgreSQL enum type. Make sure env.py does not try to manage
  native enum types, and say so in a comment.

versions/0001_initial.py:
- The complete initial schema: all 19 tables with every column, index, FK, unique
  constraint and check constraint, in **FK-safe creation order**, with a \`downgrade()\`
  that drops them in exact reverse order.
- Do NOT hand-write this from the contract. **GENERATE it** against a live database and
  then read it back and clean it up:
    cd ${BE} && docker compose -f ${ROOT}/docker-compose.yml up -d postgres
    DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m alembic revision --autogenerate -m "initial schema"
  (against an EMPTY database — drop and recreate the \`public\` schema first if it already
  has tables from an earlier \`create_all()\`, or autogenerate will emit an empty
  migration. That is the single most likely way this task goes wrong.)
- Rename the generated file to \`0001_initial.py\` with \`revision = "0001_initial"\`,
  \`down_revision = None\`.

VERIFY — this is the acceptance test, actually run it:
    cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m alembic upgrade head
    then count the objects and confirm 19 tables / 295 columns / 48 indexes / 36 FKs /
    15 unique constraints;
    then \`alembic downgrade base\` and confirm 0 tables remain;
    then \`alembic upgrade head\` again (idempotency);
    finally \`alembic revision --autogenerate -m check\` and confirm the generated
    migration body is EMPTY — that proves the migration and the models agree. Delete that
    throwaway file afterwards.
Report the real counts you measured.`, { label: 'alembic', phase: 'Foundations' })

const foundations = await parallel([deps, alembic])
log(`Foundations done (${foundations.filter(Boolean).length}/2)`)

const DEPS_NOTES = String(foundations[0] || '(no report — read app/api/deps.py directly)').slice(0, 5000)

const ROUTE_PREAMBLE = `${PREAMBLE}

=== THE SHARED DEPENDENCY LAYER (just written — code against exactly this) ===
${DEPS_NOTES}

=== ROUTE MODULE CONVENTIONS (all route agents follow these) ===
- One \`router = APIRouter()\` per module, NO prefix and NO tags in the module — the
  prefix and tags are applied centrally in \`app/api/router.py\` by a later agent.
  Declare paths relative to the module's resource, exactly as contract section 5 writes
  them (e.g. \`@router.get("/repositories/{repository_id}")\`).
- Explicit \`response_model=\` on every route, taken from ${APP}/schemas. Explicit
  \`status_code=\` where it is not 200 (201 for creates, 202 for accepted jobs,
  204 for deletes).
- \`summary=\` and a docstring on every route.
- \`responses={404: ..., 403: ...}\` where meaningful, so the OpenAPI doc the frontend
  reads is honest.
- Path parameter names must match the contract's paths character for character — the
  frontend and \`docs/api.md\` are already written against them.
- Validate query params with \`Query(...)\` including bounds (\`ge\`, \`le\`, \`max_length\`).
- Do the work in the service layer. A route body should read as: resolve dependencies,
  call one service function, return. If you find yourself writing business logic in a
  route, it belongs in \`app/services/\` — put it there only if you own that file,
  otherwise call what exists and note the gap in your report.
- Never return an ORM object directly; always the Pydantic schema.`

// ===========================================================================
// PHASE 2 — the twelve v1 route modules, four agents
// ===========================================================================
phase('Routes')

const routesAuth = () => agent(`${ROUTE_PREAMBLE}

YOUR ASSIGNMENT: authentication, GitHub App integration, webhooks and health. Create ONLY:
- ${API}/v1/auth.py
- ${API}/v1/github.py
- ${API}/v1/webhooks.py
- ${API}/v1/health.py

READ FIRST: ${APP}/services/ (the GitHub service and any auth service — real signatures),
${APP}/core/security.py, ${APP}/schemas/auth.py, ${APP}/schemas/github.py,
${APP}/schemas/health.py, ${APP}/models/{user,organization,github_installation,webhook_event}.py,
${ROOT}/docs/github-app.md and ${ROOT}/docs/security.md.

auth.py:
  POST /auth/register  -> TokenResponse   (creates the user AND their organization;
                          reject a duplicate email with a clean domain error)
  POST /auth/login     -> TokenResponse   (**JSON body, not an OAuth2 form** — the contract
                          is explicit. Use a Pydantic body model.)
  POST /auth/logout    -> {"status":"ok"}
  GET  /auth/me        -> UserRead
  Passwords hash through \`app.core.security\`. Never log an email, a password or a token.
  Login must take the same time for an unknown email as for a wrong password (hash a dummy)
  — a timing side channel is a real user-enumeration vector. Comment that.

github.py:
  GET  /github/install  -> {"url": ...}   (the GitHub App installation URL, built from
                           settings; include a signed \`state\` to prevent CSRF on callback)
  GET  /github/callback -> RedirectResponse to the frontend (validate \`state\`; exchange
                           the installation id; never echo the code back)
  GET  /github/installations -> list[InstallationRead]
  POST /github/installations/{installation_id}/sync -> list[RepositoryRead]
  When GitHub credentials are not configured, return an honest degraded response per
  contract section 15 rather than a 500.

webhooks.py:
  POST /webhooks/github -> {"status": "...", "job_id": ...}
  This is the highest-risk endpoint in the product. It must:
  - Read the RAW body and verify \`X-Hub-Signature-256\` with \`hmac.compare_digest\`
    BEFORE parsing or trusting anything. Reject with 401 on mismatch. **Never** verify
    against a re-serialised body.
  - Be idempotent on \`X-GitHub-Delivery\`: persist a WebhookEvent row and return the
    existing result on a duplicate delivery. GitHub retries; double-analysing a PR is a
    real bug and a cost leak.
  - Handle \`ping\`, \`installation\`, \`installation_repositories\`, \`pull_request\`
    (opened/synchronize/reopened/closed), \`push\`, and \`check_suite\` if the service layer
    supports it; acknowledge an unknown event type with 200 and a "ignored" status rather
    than erroring — an unhandled type must not make GitHub disable the webhook.
  - Enqueue work via the service/Celery layer and return fast. Do NOT analyse inline.
    GitHub times out at 10s.
  - Be \`async def\` (it does no DB work of its own beyond the idempotency record — if it
    does, make it \`def\`; read the service signatures and decide, then justify it).

health.py:
  GET /health       -> {"status":"ok",...}  **NO database round-trip.** This is the
                       container healthcheck and \`worker\`/\`beat\` depend on
                       \`api: service_healthy\`. If this touches the DB, a slow DB takes
                       down the whole compose stack. Comment that constraint loudly.
  GET /health/ready -> component checks (postgres, redis, qdrant, the LLM provider, the
                       analyzer import), each with status + latency_ms + an optional
                       detail, and an overall status. Individual failures degrade the
                       overall status but must never raise. Give it a short per-component
                       timeout so one hung dependency cannot hang the probe.
  \`/metrics\` is NOT here — it mounts at the ROOT in main.py, not under /api/v1.`, { label: 'routes-auth-github', phase: 'Routes' })

const routesRepos = () => agent(`${ROUTE_PREAMBLE}

YOUR ASSIGNMENT: repositories, analysis and jobs — including the SSE stream. Create ONLY:
- ${API}/v1/repositories.py
- ${API}/v1/analysis.py
- ${API}/v1/jobs.py

READ FIRST: ${APP}/services/ (the analysis orchestrator and repository service — real
signatures), ${APP}/repositories/, ${APP}/core/pagination.py, ${APP}/core/celery_app.py,
${APP}/schemas/{repository,analysis,common}.py,
${APP}/models/{repository,repository_version,analysis_job,metrics}.py, and
${ROOT}/docs/operations.md.

repositories.py:
  GET    /repositories                -> Page[RepositoryRead]  (?page&page_size, plus any
                                         filter the schema supports — read it)
  POST   /repositories                -> RepositoryRead (201) — connect by \`full_name\`
  GET    /repositories/{id}            -> RepositoryDetail
  PATCH  /repositories/{id}            -> RepositoryRead
  DELETE /repositories/{id}            -> 204
  GET    /repositories/{id}/health     -> RepositoryHealth
  GET    /repositories/{id}/hotspots   -> list[HotspotRead]

analysis.py:
  POST /repositories/{id}/analyze  -> JobRead, **status 202**
  GET  /repositories/{id}/analysis -> RepositoryVersionRead, 404 when never analysed
  The POST is **idempotent on (job_type, repository, head_sha, base_sha)** per ADR-0007:
  an identical in-flight or recently-completed request returns the EXISTING job rather
  than enqueuing a duplicate. Read the orchestrator to find the real idempotency helper
  and use it — do not re-implement the key. Say in the docstring what happens on a repeat.

jobs.py:
  GET  /jobs/{job_id}              -> JobRead
  POST /jobs/{job_id}/retry        -> JobRead
  GET  /repositories/{id}/jobs     -> Page[JobRead]
  GET  /jobs/{job_id}/events       -> **text/event-stream** (SSE progress)

  The SSE endpoint is load-bearing infrastructure — get it exactly right:
  - nginx disables proxy buffering ONLY for \`^/api/(v[0-9]+/)?jobs/<id>/events\`
    (read ${ROOT}/infrastructure/nginx/nginx.conf and confirm). **Keep that path stable.**
  - Send a heartbeat comment (\`: ping\`) at least every ~60s or nginx and intermediate
    proxies will drop the connection. Make the interval a named constant well under 60s.
  - Emit \`event:\`/\`data:\` frames with a JSON payload; include the job status, progress
    percentage and the current stage. Send a terminal event and CLOSE the stream when the
    job reaches a terminal state — never leak an open generator.
  - Use \`StreamingResponse\` with \`media_type="text/event-stream"\` and the headers
    \`Cache-Control: no-cache\`, \`X-Accel-Buffering: no\`, \`Connection: keep-alive\`.
  - **Do NOT hold a SQLAlchemy Session open for the life of the stream.** Open a short
    session per poll and close it — a long-lived streaming connection pinning a pool
    connection will exhaust the pool under a handful of viewers. This is the single most
    important design constraint in this file; comment it.
  - Detect client disconnect (\`await request.is_disconnected()\`) and stop promptly.
  - Authorise the job against the caller's organization BEFORE opening the stream.`, { label: 'routes-repos-jobs', phase: 'Routes' })

const routesGraph = () => agent(`${ROUTE_PREAMBLE}

YOUR ASSIGNMENT: the code-intelligence read APIs — graph, symbols, files, search, impact.
Create ONLY:
- ${API}/v1/graph.py
- ${API}/v1/search.py
- ${API}/v1/impact.py

READ FIRST: ${APP}/services/ (graph, search and impact services — real signatures),
${APP}/repositories/, ${APP}/schemas/{graph,search,symbol,file,impact}.py,
${APP}/models/{symbol,relationship,file,impact_analysis}.py, and
${ROOT}/docs/architecture.md. Also read ${ROOT}/analyzer/codelens_analyzer/graph/ so you
understand what you are exposing.

**The single most important fact:** the dependency graph's edge direction is
**dependent -> dependency**. Node ids are \`"path::qualified_name"\` for symbols and
\`"file::path"\` for files. So "what breaks if I change X" is a traversal of X's
**PREDECESSORS**, not its successors. Get this backwards and the product's headline
feature is silently wrong. Comment the direction wherever it matters.

graph.py:
  GET /repositories/{id}/graph               -> GraphResponse  (?root&depth&types&limit)
  GET /repositories/{id}/symbols             -> Page[SymbolRead] (?q&type&file&limit)
  GET /repositories/{id}/files               -> list[FileTreeNode]
  GET /repositories/{id}/files/content       -> FileContent (?path)
  GET /repositories/{id}/symbols/{symbol_id} -> SymbolDetail
  GET /repositories/{id}/dependencies        -> GraphResponse
  - \`depth\` and \`limit\` MUST be bounded (\`Query(..., ge=1, le=...)\`) — an unbounded
    traversal on a large repository is a trivial DoS against your own API. Pick sane caps,
    and when the result is truncated say so IN the response so the frontend can tell the
    user "showing N of M" rather than silently lying.
  - \`files/content\`: the \`path\` query param is **untrusted input**. Reject absolute
    paths, \`..\` segments, and anything that resolves outside the repository root, and
    return 404 (not 403) for a path that is not an indexed file of THIS repository. Path
    traversal here would read arbitrary files off the API container. Write the guard as a
    small named function with a docstring so it is obviously auditable.
  - \`symbols\`: \`q\` is a substring/prefix filter — parameterise it, never format it into
    SQL, and cap \`max_length\`.

search.py:
  GET  /repositories/{id}/search          -> SearchResponse (?q&kind=symbol|file)
  POST /repositories/{id}/semantic-search -> SearchResponse
  - The lexical search is Postgres-backed and always available.
  - Semantic search needs Qdrant + an embedding provider. Per ADR-0010 it is hybrid
    search. Per contract section 15, when Qdrant or the embedding provider is unavailable
    it must **fall back to lexical search and say so in the response** (a flag/notice
    field — read SearchResponse for the real field), never 500. Test that path.

impact.py:
  POST /impact-analysis                     -> ImpactAnalysisResult
  POST /repositories/{id}/impact-analysis   -> ImpactAnalysisResult
  Both shapes exist because \`docs/api.md\` documents both; the un-scoped one takes the
  repository id in the body. Share one implementation between them — do not duplicate the
  logic; the second route should delegate to the first's handler function.
  This is the "what breaks if I change X" endpoint. Bound the traversal, report the
  blast radius with the affected symbols, files, endpoints and tests, and include the
  confidence and the reasons the service returns.`, { label: 'routes-graph-search', phase: 'Routes' })

const routesPrs = () => agent(`${ROUTE_PREAMBLE}

YOUR ASSIGNMENT: pull requests, findings and the AI assistant. Create ONLY:
- ${API}/v1/pull_requests.py
- ${API}/v1/assistant.py

READ FIRST: ${APP}/services/ (the PR/risk services and the AI/RAG service — real
signatures), ${APP}/repositories/, ${APP}/schemas/{pull_request,finding,assistant}.py,
${APP}/models/{pull_request,pr_analysis,finding,risk_profile,conversation}.py, and
${ROOT}/docs/api.md.

pull_requests.py:
  GET  /repositories/{id}/pull-requests -> Page[PullRequestRead]
  GET  /pull-requests/{id}              -> PullRequestDetail
  POST /pull-requests/{id}/analyze      -> JobRead, **status 202**
  GET  /pull-requests/{id}/risk         -> PRAnalysisRead
  GET  /pull-requests/{id}/findings     -> list[FindingRead]
  - Note the path segment is \`pull-requests\` (hyphen) — match it exactly.
  - The analyze POST is idempotent on (job_type, repository, head_sha, base_sha) per
    ADR-0007, same as the repository analyze route. Reuse the orchestrator's real
    idempotency helper.
  - \`findings\`: per ADR-0009 a **confidence-gated filter** runs before anything reaches
    GitHub. Expose the filter as bounded query params (min_confidence, severity,
    category) with the ADR's default as the default, so the dashboard shows the same set
    the PR comment would. Read the ADR and the service, and document the default in the
    docstring.
  - \`risk\` returns 404 when the PR has never been analysed — do not fabricate a zero
    score, which would read as "this PR is safe".

assistant.py:
  POST /repositories/{id}/assistant     -> AssistantResponse
  GET  /repositories/{id}/conversations -> list[ConversationRead]
  GET  /conversations/{id}/messages     -> list[MessageRead]
  - This is the RAG endpoint. It may be \`async def\` (LLM I/O) but then it must NOT hold
    a Session across the await — read the service layer and structure it so the DB work
    and the LLM work are separated. If the service is sync, make the route \`def\`.
  - Per ADR-0011 the LLM provider is pluggable and defaults to an offline mock. Per
    contract section 15, when no real provider is configured the endpoint must return a
    useful degraded answer built from the retrieved context (and flag it), never a 500.
  - Every prompt goes through the analyzer's secret redaction before it leaves the
    process — confirm the service already does that and say so in your report; if it does
    NOT, flag it prominently as a security gap rather than fixing someone else's file.
  - Conversations are organization-scoped: \`get_conversation_for_user\`, never a bare
    lookup by id. A conversation contains source code, so a cross-tenant leak here is the
    worst-case bug in the product.
  - Bound the request: cap the question length and the number of retrieved chunks.`, { label: 'routes-prs-assistant', phase: 'Routes' })

const routes = await parallel([routesAuth, routesRepos, routesGraph, routesPrs])
log(`Route modules done (${routes.filter(Boolean).length}/4)`)

const ROUTE_NOTES = routes
  .map((r, i) => `--- ${['auth+github+webhooks+health', 'repositories+analysis+jobs', 'graph+search+impact', 'pull_requests+assistant'][i]} ---\n${String(r || 'NO REPORT').slice(0, 2200)}`)
  .join('\n\n')

// ===========================================================================
// PHASE 3 — assemble the app, and the seed script
// ===========================================================================
phase('Wire up')

const wireUp = () => agent(`${PREAMBLE}

=== WHAT THE FOUR ROUTE AGENTS JUST REPORTED (their real route paths) ===
${ROUTE_NOTES}

YOUR ASSIGNMENT: assemble the application. Create ONLY:
- ${API}/router.py
- ${APP}/main.py

**READ every file in ${API}/v1/ first** — four agents just wrote twelve modules and their
real router variables, paths and response models are your contract.

router.py:
- \`api_router = APIRouter()\` including every v1 module with its correct prefix and tags,
  so the resulting paths match contract section 5 EXACTLY. Verify each one.
- Group tags sensibly (Auth, GitHub, Webhooks, Repositories, Analysis, Jobs, Graph,
  Search, Impact, Pull Requests, Assistant, Health) — they become the OpenAPI navigation.

main.py:
- \`create_app() -> FastAPI\` plus a module-level \`app = create_app()\` (uvicorn targets
  \`app.main:app\`; the Dockerfile and docker-compose already assume that — check them).
- Mount \`api_router\` at \`settings.api_v1_prefix\` (\`/api/v1\`) **and additionally at
  \`/api\` with \`include_in_schema=False\`** for compatibility with the spec's URLs, per
  contract section 5.
- **\`/metrics\` mounts at the ROOT**, not under /api/v1 — Prometheus scrapes
  \`api:8000/metrics\`. Use the existing \`app/core/metrics.py\`; read it first.
- Exception handlers mapping \`CodeLensError\` and its subclasses to RFC-7807-ish JSON, a
  handler for \`RequestValidationError\` in the same envelope shape, and a catch-all 500
  handler that logs with the request id and returns NO internal detail (no traceback, no
  SQL, no exception repr) to the client.
- Middleware, ordered deliberately (outermost first) and commented as to why: request-id +
  structlog contextvars binding, access logging with duration, Prometheus instrumentation,
  CORS from \`settings\` (never \`allow_origins=["*"]\` together with credentials), GZip,
  and the rate limiter from \`app/core/rate_limit.py\`.
- Lifespan: initialise logging and telemetry, log the resolved config with secrets
  REDACTED, and warm nothing that requires a network call — the app must start when
  Postgres, Redis and Qdrant are all down and only report unhealthy on \`/health/ready\`.
  That is a hard requirement: \`worker\` and \`beat\` depend on \`api: service_healthy\`,
  so an api that refuses to start over a missing optional dependency deadlocks the stack.
- OpenAPI metadata: title, version, description, and \`servers\`.

VERIFY, and paste the real output into your report:
    cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -c "from app.main import app; rs=sorted((sorted(r.methods or []), r.path) for r in app.routes if hasattr(r,'methods')); print(len(rs)); [print(m, p) for m, p in rs]"
Then check that printed list against contract section 5 line by line and confirm in your
report that every documented endpoint exists at the documented path under BOTH \`/api/v1\`
and \`/api\`. Name any endpoint from the contract that is missing — do not paper over it.`, { label: 'router+main', phase: 'Wire up' })

const seed = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the demo seed script. Create ONLY:
- ${APP}/scripts/__init__.py
- ${APP}/scripts/seed.py

\`make seed\` runs \`python -m app.scripts.seed\`, and \`make demo\` chains
build -> up -> migrate -> seed. **Read ${ROOT}/Makefile first** and confirm the exact
invocation and any flags it passes.

READ FIRST: ${APP}/models/ (all 19 tables), ${APP}/repositories/, ${APP}/core/{config,db,security}.py,
${APP}/models/enums.py.

Requirements:
- **Idempotent.** Running it twice must not duplicate rows or fail. Use get-or-create keyed
  on natural keys (email, full_name, provider ids), inside one transaction per entity
  group, and report created-vs-existing counts at the end. This is explicitly called out
  in the handoff notes as a must.
- Seeds a coherent demo dataset that makes every dashboard screen non-empty: an
  organization, an admin user (credentials printed once, from env with a documented
  default), a viewer user, two repositories, a repository version with files and symbols
  and relationships, symbol metrics, hotspots, a risk profile, three pull requests in
  different states, a PR analysis with findings across several severities and categories,
  a completed analysis job and a failed one, and one conversation with messages.
- Data must satisfy every FK and CHECK constraint and use the real enum values from
  \`app/models/enums.py\` — read them, do not guess strings.
- Deterministic: seed the RNG so repeated runs produce the same demo data.
- \`--reset\` flag that deletes only the seeded rows (in FK-safe order) before inserting,
  and a \`--quiet\` flag. \`argparse\`, with \`main() -> int\` and
  \`if __name__ == "__main__": raise SystemExit(main())\`.
- Refuses to run against a database whose URL does not look like a dev/local one unless
  \`--force\` is passed. Seeding a production database by accident must be hard.

VERIFY, actually running it:
    cd ${BE} && docker compose -f ${ROOT}/docker-compose.yml up -d postgres
    cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m alembic upgrade head
    cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m app.scripts.seed
    then run it a SECOND time and confirm no duplicates and no errors (that is the
    idempotency proof), then query the row counts per table and paste them into your
    report.`, { label: 'seed-script', phase: 'Wire up' })

const wired = await parallel([wireUp, seed])
log(`App assembled (${wired.filter(Boolean).length}/2)`)

const MAIN_NOTES = String(wired[0] || '(no report — read app/main.py and app/api/router.py)').slice(0, 4500)

const TEST_PREAMBLE = `${PREAMBLE}

=== THE SHARED DEPENDENCY LAYER ===
${DEPS_NOTES}

=== THE ASSEMBLED APP AND ITS REAL ROUTE TABLE ===
${MAIN_NOTES}

=== BACKEND TEST CONVENTIONS ===
The backend test suite lives at ${BTESTS}. It did not exist before this build.
Read ${BE}/pyproject.toml for the pytest configuration (testpaths, markers, asyncio mode)
before writing anything, and read ${BE}/requirements-dev.txt for what is available
(pytest, pytest-asyncio, httpx, faker, factory-boy — check).

- Test the app through \`fastapi.testclient.TestClient\` (or httpx ASGITransport) against
  the REAL \`app.main:app\`, with the DB session dependency overridden to a transactional
  test session. Do not mock the router.
- **PostgreSQL is required** — the models use JSONB and postgresql.UUID, so SQLite is not
  an option. Use a dedicated test database on the local container:
  \`postgresql+psycopg://codelens:codelens@localhost:55432/codelens_test\`
  (native Postgres owns 5432/5433 on this machine; 55432 is the container). Create the
  database if absent in a session fixture, run \`Base.metadata.create_all\` (or
  \`alembic upgrade head\`) once per session, and wrap EACH test in a transaction that is
  rolled back afterwards so tests are order-independent.
  If the database is genuinely unreachable, \`pytest.skip\` the whole module with a clear
  reason — the suite must not hard-fail on a machine with no Docker. Put that guard in a
  single shared fixture, not copy-pasted per file.
- No network. Stub the GitHub client and the LLM/embedding providers at their provider
  seam (per ADR-0011 there is already an offline mock provider — USE IT rather than
  inventing a mock). Assert on the provider being called with redacted input where that
  matters.
- Factories/fixtures for the common objects (organization, user + auth headers, repository,
  pull request, job, symbols) live in \`${BTESTS}/conftest.py\` and \`${BTESTS}/factories.py\`
  — the conftest agent owns those files; every other test module imports from them and
  must NOT redefine them.
- Real assertions: exact status codes, the response JSON shape against the declared
  schema, and the DB side effects. Never \`assert response.status_code != 500\`.
- **Every protected endpoint gets a tenancy test**: a user from organization B must get
  404 for organization A's resource. This is the security property that matters most, and
  it is easy to leave untested.
- Name files \`test_<module>.py\` mirroring the route modules. \`from __future__ import
  annotations\` first. Line length 100.`

// ===========================================================================
// PHASE 4 — the backend test suite
// ===========================================================================
phase('Backend tests')

const testConftest = await agent(`${TEST_PREAMBLE}

YOUR ASSIGNMENT: the test harness that the other three test agents build on. You run FIRST
and ALONE, so get the fixture names right and report them verbatim. Create ONLY:
- ${BTESTS}/__init__.py
- ${BTESTS}/conftest.py
- ${BTESTS}/factories.py
- ${BTESTS}/test_health.py
- ${BTESTS}/test_auth.py

conftest.py must provide, at minimum:
- \`db_engine\` (session) — creates the \`codelens_test\` database if missing, builds the
  schema once, and \`pytest.skip\`s the whole run with a precise reason when PostgreSQL at
  port 55432 is unreachable.
- \`db_session\` (function) — a Session inside a transaction that is ROLLED BACK after each
  test, using the SAVEPOINT/\`join_transaction_mode\` pattern so a service-level
  \`commit()\` does not escape the test's outer transaction. Get this right: it is what
  makes the suite order-independent, and the naive version silently leaks committed rows.
- \`client\` (function) — a TestClient on \`app.main:app\` with the DB dependency overridden
  to \`db_session\`, dependency overrides cleared afterwards.
- \`org\`, \`user\`, \`admin_user\`, \`other_org\`, \`other_org_user\` — the tenancy pair every
  other module needs.
- \`auth_headers\` / \`auth_headers_for(user)\` — real JWTs minted through
  \`app.core.security\`, not hand-rolled.
- \`authed_client\`, \`other_org_client\`.
- \`repository\`, \`pull_request\`, \`analysis_job\`, \`repository_version\` — persisted
  fixtures built from the factories.
- \`stub_github\`, \`stub_llm\` — autouse-able provider stubs so no test can reach the
  network; plus a \`no_network\` autouse guard that fails any non-loopback socket connect.
- \`settings_override\` — a helper to patch \`app.core.config.settings\` fields safely.

factories.py: small, explicit builder functions (or factory-boy factories if it is in
requirements-dev.txt) for every model a test needs, with sane defaults, unique natural
keys per call, and real enum values from \`app/models/enums.py\`.

test_health.py:
- \`GET /health\` returns 200 with the documented body **and does not touch the database**
  — prove it by pointing the app at a broken DSN (or patching the engine to raise) and
  asserting \`/health\` still returns 200. That is the container-healthcheck contract and
  the compose stack deadlocks without it, so this test earns its keep.
- \`GET /health/ready\` returns per-component status; with a dependency stubbed down, the
  overall status degrades but the response is still 200-or-503 (assert what main.py
  actually does) and never a traceback.
- \`GET /metrics\` is served at the ROOT and returns Prometheus text, and is NOT reachable
  under \`/api/v1/metrics\`.

test_auth.py:
- register: success, duplicate email, weak/invalid payload; the created org is linked.
- login: success returns a usable token, wrong password and unknown email return the SAME
  status and message shape (no user enumeration), and an inactive user is rejected.
- \`/auth/me\`: works with the token, 401 with none, 401 with a malformed token, 401 with
  an expired token (mint one with a past exp).
- logout returns ok.
- a token signed with the WRONG secret is rejected.
- No password or token value appears in any response body.

**In your report, list every fixture name with its signature and what it yields.** Three
test agents start the moment you finish and will import exactly those names.`, { label: 'test-harness', phase: 'Backend tests' })

const HARNESS_NOTES = String(testConftest || '(no report — read backend/tests/conftest.py)').slice(0, 5000)
const TP2 = `${TEST_PREAMBLE}

=== THE TEST HARNESS (just written — import these fixtures, do NOT redefine them) ===
${HARNESS_NOTES}`

const testRepos = () => agent(`${TP2}

YOUR ASSIGNMENT: create ONLY
- ${BTESTS}/test_repositories.py
- ${BTESTS}/test_analysis.py
- ${BTESTS}/test_jobs.py

Read ${API}/v1/{repositories,analysis,jobs}.py first and test what they really do.

test_repositories.py: list (pagination — page/page_size bounds, \`page_size=101\` rejected,
the \`pages\`/\`total\` maths correct across two pages), create by full_name (201, duplicate,
malformed name), get detail, patch, delete (204 then 404), health, hotspots. Plus the
tenancy test on every \`{id}\` route: other-org user gets 404, not 403.

test_analysis.py: POST analyze returns **202** with a JobRead; **calling it twice returns
the SAME job id** (ADR-0007 idempotency) and enqueues only one task — assert the task
dispatch was called once by stubbing the Celery send; GET analysis returns 404 before any
analysis and the version afterwards; tenancy.

test_jobs.py: get job, retry (and retry of a non-failed job behaves as the route
documents), list jobs for a repository with pagination, tenancy on all three.
Then the **SSE endpoint**, which deserves real tests:
- responds with \`content-type: text/event-stream\` and the \`X-Accel-Buffering: no\` and
  \`Cache-Control: no-cache\` headers;
- streams at least one progress frame with parseable JSON, then a terminal frame, and
  then CLOSES when the job is in a terminal state (use TestClient's streaming support and
  a hard timeout so a hung stream fails the test instead of hanging the suite);
- a heartbeat/comment frame is emitted on the documented interval — patch the interval
  constant to something tiny rather than sleeping for a minute;
- returns 404 for another org's job BEFORE streaming anything;
- **does not hold a DB session open for the stream's lifetime** — assert it via the
  session/connection accounting you can reach (e.g. the engine pool's checkedout count
  during streaming, or by instrumenting the session factory). If you genuinely cannot
  observe it, say so in your report rather than writing a test that pretends to check it.`, { label: 'test-repos-jobs', phase: 'Backend tests' })

const testGraph = () => agent(`${TP2}

YOUR ASSIGNMENT: create ONLY
- ${BTESTS}/test_graph.py
- ${BTESTS}/test_search.py
- ${BTESTS}/test_impact.py

Read ${API}/v1/{graph,search,impact}.py first and test what they really do. Seed symbols,
files and relationships through the factories so the graph queries have real data.

test_graph.py: graph response shape with nodes and edges; **edge direction is
dependent -> dependency** — assert it explicitly with a named test, because the impact
feature depends on it; \`depth\` and \`limit\` bounds enforced (over-cap value rejected) and
a truncated result flagged as truncated in the response; symbols pagination + \`q\`/\`type\`/
\`file\` filters; the file tree; symbol detail; 404 for a symbol belonging to another
repository. **And the path-traversal tests on \`files/content\`**, which are the important
ones: \`?path=../../etc/passwd\`, an absolute path, a URL-encoded \`..%2f\`, a path with a
NUL byte, a valid-looking path that is not an indexed file of this repository, and a
symlink-ish path — every one must be rejected/404 and none may return file contents from
outside the repository. Also the happy path returning a real indexed file.

test_search.py: lexical search returns matches for a seeded symbol name and honours
\`kind=symbol|file\`; an empty \`q\` and an over-long \`q\` are rejected; special characters
(\`%\`, \`_\`, quotes) are treated as literals, not SQL wildcards/injection — assert the
result set, which is the only real proof; semantic search works with the stub embedding
provider; and with Qdrant/embeddings stubbed UNAVAILABLE it **falls back to lexical and
flags the fallback in the response** rather than 500 (contract section 15). Tenancy.

test_impact.py: POST both route shapes (\`/impact-analysis\` and
\`/repositories/{id}/impact-analysis\`) and assert they return the SAME result for the same
input — that is the shared-implementation guarantee; the blast radius contains the
transitive callers of the changed symbol and NOT its callees (again: predecessors, not
successors — this is the test that catches a reversed traversal); the traversal is bounded
and reports truncation; an unknown symbol id gives 404; a malformed body gives 422;
tenancy on both shapes.`, { label: 'test-graph-search', phase: 'Backend tests' })

const testPrs = () => agent(`${TP2}

YOUR ASSIGNMENT: create ONLY
- ${BTESTS}/test_pull_requests.py
- ${BTESTS}/test_assistant.py
- ${BTESTS}/test_webhooks.py
- ${BTESTS}/test_github.py

Read ${API}/v1/{pull_requests,assistant,webhooks,github}.py first.

test_pull_requests.py: list for a repository with pagination; detail; analyze returns
**202** and is idempotent on the same (repo, head_sha, base_sha) — same job id, one
dispatch; risk returns 404 before analysis (it must NOT fabricate a zero score, which
would read as "safe") and the analysis afterwards; findings filtered by the
**confidence gate** (ADR-0009) — assert the documented default excludes a low-confidence
finding and that an explicit lower \`min_confidence\` includes it, plus severity and
category filters; tenancy on every route.

test_assistant.py: a question returns an answer with citations/sources from the seeded
symbols; conversation history is created and listed; messages of another org's
conversation give 404 (a conversation contains source code — this is the worst-case leak,
so make the test unmissable); with NO LLM provider configured it returns a **degraded but
useful** answer flagged as degraded, not a 500 (contract section 15); an over-long question
is rejected; and the prompt handed to the provider stub has secrets REDACTED — seed a fake
\`ghp_\`-style token into an indexed file, ask about it, and assert the token does not
appear in what the provider received. That last one is the test that proves the redaction
path is actually wired.

test_webhooks.py — the highest-risk endpoint, test it hard:
- a correctly HMAC-signed \`pull_request.opened\` delivery is accepted and enqueues one job;
- a WRONG signature is rejected (401) and enqueues NOTHING;
- a MISSING signature header is rejected;
- the signature is verified against the RAW body: send a body whose JSON re-serialises
  differently (extra whitespace, key order) and confirm it is still accepted when signed
  correctly, and rejected when the signature was computed over the re-serialised form;
- **idempotency on \`X-GitHub-Delivery\`**: the same delivery id twice returns the same
  result and enqueues exactly ONE job (GitHub retries; double-analysis is a real cost leak);
- \`ping\` returns 200;
- an UNKNOWN event type returns 200 with an "ignored" status (a 4xx/5xx would make GitHub
  disable the webhook — that is why this test matters);
- \`installation\` and \`installation_repositories\` are handled;
- a malformed/empty JSON body with a valid signature does not 500.

test_github.py: install URL contains a signed \`state\`; callback rejects a missing or
tampered \`state\`; installations list; installation sync returns repositories using the
stubbed GitHub client; and with GitHub credentials absent the routes degrade honestly per
contract section 15 rather than 500.`, { label: 'test-prs-webhooks', phase: 'Backend tests' })

const btests = await parallel([testRepos, testGraph, testPrs])
log(`Backend tests written (${btests.filter(Boolean).length}/3)`)

// ===========================================================================
// PHASE 5 — run it all for real and repair until green
// ===========================================================================
phase('Verify + repair')

const VERIFY_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['passed', 'failed', 'errors', 'skipped', 'all_green', 'routes_ok', 'summary', 'remaining'],
  properties: {
    passed: { type: 'integer', description: 'pytest passed count' },
    failed: { type: 'integer', description: 'pytest failed count' },
    errors: { type: 'integer', description: 'pytest error count' },
    skipped: { type: 'integer', description: 'pytest skipped count' },
    all_green: { type: 'boolean', description: 'true only when failed==0 and errors==0' },
    routes_ok: { type: 'boolean', description: 'true only when every endpoint in build-contract section 5 exists at its documented path' },
    summary: { type: 'string', description: 'what you fixed, plus the final pytest summary line verbatim' },
    remaining: { type: 'string', description: 'what is still broken and why, or "none"' },
  },
}

const repairBrief = (round) => `${PREAMBLE}

YOUR ASSIGNMENT: repair round ${round}. The API layer, the migration, the seed script and
the backend test suite were just written by 10 agents that could not see each other's code.
Make the whole thing actually work.

FIRST bring the infrastructure up (it is needed for every step below):
    docker compose -f ${ROOT}/docker-compose.yml up -d postgres redis qdrant
    docker compose -f ${ROOT}/docker-compose.yml ps
PostgreSQL is on host port **55432** — native Postgres owns 5432 and 5433 on this machine
and must not be touched. If Docker's daemon is not running, start it and say so.

Then, in order, and FIX what each step reveals:

1. The app imports and every route registers:
   cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -c "from app.main import app; rs=sorted((sorted(r.methods or []), r.path) for r in app.routes if hasattr(r,'methods')); print(len(rs)); [print(m,p) for m,p in rs]"
2. The route table matches **build-contract.md section 5** endpoint for endpoint, under
   both \`/api/v1\` and \`/api\`, and \`/metrics\` is at the ROOT. Set \`routes_ok\`
   truthfully and name every missing or misnamed endpoint in \`summary\`.
3. Migrations round-trip:
   cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m alembic upgrade head
   then downgrade base, then upgrade head again; then \`alembic revision --autogenerate -m check\`
   must produce an EMPTY migration (models and migration agree). Delete that throwaway file.
4. The seed script runs, and runs TWICE with no duplicates and no error.
5. The suite:
   cd ${BE} && DATABASE_URL='${DBURL}' SECRET_KEY=dev-secret-key-please-change-000000 ${PY} -m pytest -q
   Fix every failure and every collection error.
6. The app starts for real and answers:
   start uvicorn on a free port in the background, then curl \`/health\`, \`/health/ready\`,
   \`/metrics\` and \`/api/v1/openapi.json\`, confirm the OpenAPI document generates without
   error, and shut it down. A schema that cannot be generated means a broken response
   model somewhere.
7. Quality gates on the files this build touched (do NOT reformat the whole package):
   cd ${BE} && ${PY} -m ruff check app tests
   cd ${BE} && ${PY} -m ruff format --check app tests
   cd ${BE} && ${PY} -m mypy app        (read pyproject.toml for the configured strictness;
                                         fix real type errors, do not add blanket ignores)

Rules for deciding what to change:
- A test encoding a WRONG expectation about a real signature or route -> fix the TEST.
- A test revealing a genuine defect -> fix the CODE. That is why the tests exist.
- Contradictory conventions between sibling agents -> reconcile them, keeping the version
  that matches build-contract.md.
- NEVER delete or \`xfail\` a test, and never weaken an assertion, to get green. If
  something truly cannot run in this environment, convert it to a documented CONDITIONAL
  \`pytest.skip\` with a precise reason.
- Do NOT regress the analyzer: \`cd ${ROOT}/analyzer && ${PY} -m pytest -q\` must still pass.
- Never widen a tenancy check or drop a signature verification to make a test pass. If a
  security test fails, the code is wrong.

Report the REAL numbers. Paste the actual pytest summary line into \`summary\`. If failures
remain, list them precisely in \`remaining\` so the next round can continue.`

let verify = await agent(repairBrief(1), {
  label: 'repair-round-1', phase: 'Verify + repair', schema: VERIFY_SCHEMA, effort: 'high',
})
log(`Round 1: ${verify ? verify.passed : '?'} passed, ${verify ? verify.failed : '?'} failed, ${verify ? verify.errors : '?'} errors, routes_ok=${verify ? verify.routes_ok : '?'}`)

let round = 1
while (verify && !(verify.all_green && verify.routes_ok) && round < 4) {
  round += 1
  log(`Not green — repair round ${round}. Outstanding: ${String(verify.remaining).slice(0, 300)}`)
  verify = await agent(`${repairBrief(round)}

=== WHAT THE PREVIOUS ROUND REPORTED ===
Result: ${verify.passed} passed, ${verify.failed} failed, ${verify.errors} errors, ${verify.skipped} skipped, routes_ok=${verify.routes_ok}
What it did: ${verify.summary}
STILL OUTSTANDING (start here): ${verify.remaining}

Do not re-do work that is already done. Go straight at the outstanding items.`, {
    label: `repair-round-${round}`, phase: 'Verify + repair', schema: VERIFY_SCHEMA, effort: 'high',
  })
  log(`Round ${round}: ${verify ? verify.passed : '?'} passed, ${verify ? verify.failed : '?'} failed, ${verify ? verify.errors : '?'} errors, routes_ok=${verify ? verify.routes_ok : '?'}`)
}

if (verify && !(verify.all_green && verify.routes_ok)) {
  log(`WARNING: API layer not fully green after ${round} rounds — see "remaining"`)
}

return {
  apiLayerComplete: Boolean(verify && verify.all_green && verify.routes_ok),
  repairRounds: round,
  pytest: verify ? {
    passed: verify.passed, failed: verify.failed, errors: verify.errors, skipped: verify.skipped,
    routes_ok: verify.routes_ok, summary: verify.summary, remaining: verify.remaining,
  } : null,
  agentReports: {
    foundations: foundations.map((r, i) => `[${['api-deps', 'alembic'][i]}] ${String(r || 'NO REPORT').slice(0, 800)}`),
    routes: routes.map((r, i) => `[${['routes-auth-github', 'routes-repos-jobs', 'routes-graph-search', 'routes-prs-assistant'][i]}] ${String(r || 'NO REPORT').slice(0, 700)}`),
    wireUp: wired.map((r, i) => `[${['router+main', 'seed-script'][i]}] ${String(r || 'NO REPORT').slice(0, 900)}`),
    testHarness: String(testConftest || 'NO REPORT').slice(0, 800),
    tests: btests.map((r, i) => `[${['test-repos-jobs', 'test-graph-search', 'test-prs-webhooks'][i]}] ${String(r || 'NO REPORT').slice(0, 600)}`),
  },
}
