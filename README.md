# CodeLens AI

CodeLens is a GitHub App that reviews pull requests against a model of the **whole
repository** rather than the diff. It parses every file with tree-sitter, resolves imports and
calls into a symbol-level dependency graph, and answers the question a diff cannot: *what else
breaks if this change is wrong?* Only then does a language model get involved — to explain and
prioritise evidence that was already established deterministically.

The **GitHub pull request is the primary interface.** CodeLens posts a check run and exactly
one review, inline on the lines that matter, and a developer never has to leave the PR. The
**dashboard is the secondary surface**, for the questions a PR comment cannot hold: the
architecture graph, blast-radius analysis for an arbitrary symbol, a code explorer, and a
repository-aware assistant that cites the symbols it answers from.

Two commitments follow from that ordering, and everything else here is downstream of them:

- **The graph decides what is true; the LLM only decides how to say it.**
  ([ADR-0008](docs/decisions/ADR-0008-deterministic-analysis-first-llm-second.md))
- **CodeLens advises, it never blocks.** Only a `critical` finding concludes the check run as
  `failure`; `high` is `neutral`. A tool that blocks merges on its own false positives loses
  the argument once and is then uninstalled.
  ([ADR-0009](docs/decisions/ADR-0009-confidence-gated-finding-filter-before-anything-reaches-github.md))

It runs end-to-end with **no API keys at all** — `LLM_PROVIDER=mock` and
`EMBEDDING_PROVIDER=hash` are the defaults, and every optional backing service degrades
instead of failing. See [Graceful degradation](#graceful-degradation).

---

## Quickstart

Requires Docker (with Compose v2) and GNU `make`. From a clean checkout:

```bash
make demo
```

That chains `build` → `up` → `migrate` → `seed`, waiting for PostgreSQL in between. It takes a
few minutes on a cold Docker cache, and leaves you with:

- **seven containers** — `api`, `worker`, `beat`, `postgres`, `redis`, `qdrant`, `web`;
- a migrated database — **19 tables**;
- a seeded demo tenant that makes every screen show real data: one organization, two users, two
  indexed repositories (`voyage-api` in Python, `voyage-web` in TypeScript) with files, symbols,
  graph relationships and per-symbol/per-file metrics, three pull requests, one completed
  analysis carrying eight findings across every severity, a cached blast-radius analysis, and
  one cited assistant conversation.

| Where | URL |
|---|---|
| Dashboard | <http://localhost:5173> |
| API docs (Swagger UI) | <http://localhost:8000/docs> |
| OpenAPI document | <http://localhost:8000/openapi.json> |
| Prometheus metrics | <http://localhost:8000/metrics> |
| Liveness / readiness | <http://localhost:8000/health> · <http://localhost:8000/health/ready> |

Sign in with `admin@codelens.dev` / `codelens-demo-1`. Those are the seed script's own
documented defaults, overridable via `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD`;
[`seed.py`](backend/app/scripts/seed.py) refuses to run against a database that does not look
local unless you pass `--force`.

`make demo` is idempotent — every row is created through a natural-key upsert, so running it
again on a live stack changes nothing.

**`make help`** lists every target, grouped: stack lifecycle, database, host-native dev
servers, quality gates, housekeeping. `make down` stops everything and keeps the volumes.

Connecting a **real** GitHub App needs the webhook, App ID and private key configured; that is
a separate walkthrough in [`docs/github-app.md`](docs/github-app.md). Without it the rest of
the product still works — repositories can be connected from a public clone URL and analysed.

---

## Architecture

```
        GitHub                                                    Developer
          |                                                           |
          |  pull_request.opened / .synchronize                       |  browser
          |  (HMAC-verified webhook)                                  |
          v                                                           v
  +----------------------------------------------+         +--------------------+
  |  api      FastAPI, 39 documented paths       |<--------|  web   React SPA   |
  |           verify sig -> dedupe by delivery   |         |        dashboard   |
  |           id -> enqueue -> 202               |         +--------------------+
  +------+---------------------------------+-----+
         |                                 |
   Redis |  broker, job locks,             |  PostgreSQL
         |  installation tokens            |  graph, findings, jobs
         v                                 v
  +------------------------------------------------------------------+
  |  worker      Celery.  One state machine per job:                 |
  |                                                                  |
  |    clone -> diff -> parse -> graph -> static analysis             |
  |          -> risk -> AI reasoning -> publish                       |
  |                                                                  |
  |  +------------------------------------------------------------+  |
  |  | codelens_analyzer  -- knows nothing of FastAPI or SQLAlchemy|  |
  |  |                                                            |  |
  |  | tree-sitter parse -> symbol extraction -> import & call     |  |
  |  | resolution -> DependencyGraph  (edges: dependent -> dep.)   |  |
  |  | + git diff/history + metrics + 6 static-analysis adapters   |  |
  |  +------------------------------------------------------------+  |
  +--------------------------+--------------------------+------------+
                             |                          |
                             v                          v
                     AnalysisSignals             Qdrant  (optional)
                    the ONLY input to             hybrid retrieval;
                     the risk engine              degrades to keyword
                             |
                             v
              Risk engine    6 weighted components -> 0..100
                             |
                             +--- ML defect model (optional, capped at +/-20 pts)
                             |
                             v
              Finding filter    confidence -> dedupe -> severity
                                -> evidence validation -> cap
                             |
                             v
              GitHub check run  +  ONE review with inline comments
```

### Services

The default `docker compose up` starts seven services. Ports are host ports, and every one is
overridable from `.env` (`API_PORT`, `POSTGRES_PORT`, …).

| Service | Image / build | Port | What it is for |
|---|---|---|---|
| `api` | `backend/Dockerfile` | 8000 | HTTP, auth, tenant scoping, webhook intake, SSE job progress, `/metrics` |
| `worker` | same image | – | Celery consumer of the `analysis`, `indexing`, `publish` and `default` queues — where every analysis actually runs |
| `beat` | same image | – | Scheduler for the two periodic tasks: reap stale jobs (60s), sweep clone directories (hourly) |
| `postgres` | `postgres:16-alpine` | 5432 | System of record *and* the graph store — dependents/dependencies are `WITH RECURSIVE` CTEs, not a second database ([ADR-0003](docs/decisions/ADR-0003-postgresql-as-the-dependency-graph-store-not-neo4j.md)) |
| `redis` | `redis:7-alpine` | 6379 | Celery broker (db 1) and result backend (db 2); rate limiter, job locks and cached installation tokens (db 0) |
| `qdrant` | `qdrant/qdrant:v1.12.4` | 6333/6334 | Vector store for semantic retrieval. **Optional** — see degradation |
| `web` | `frontend/Dockerfile` | 5173 | The dashboard: nginx serving the built React bundle |

Three compose **profiles** hold everything a production deployment should never enable, so they
stay off unless you ask for them (`docker compose --profile observability up -d`):

| Profile | Services | Port |
|---|---|---|
| `proxy` | `nginx` — single-origin reverse proxy, mirrors the production routing table ([`nginx.conf`](infrastructure/nginx/nginx.conf)) | 8080 |
| `observability` | `prometheus`, `grafana` — with a provisioned overview dashboard | 9090, 3001 |
| `ollama` | `ollama` — run a real local model with no API key; `qwen2.5-coder:3b` is the sizing sweet spot | 11434 |

### The analyzer engine

[`analyzer/codelens_analyzer`](analyzer/codelens_analyzer) is an independently installable
package with **no dependency on the web application** — no FastAPI, no SQLAlchemy, no HTTP
([ADR-0002](docs/decisions/ADR-0002-monorepo-with-independently-installable-python-packages.md)).
50 Python files across 9 subpackages. It is the part worth understanding.

**Parsing.** tree-sitter, pinned at 0.23.2, for five languages: `python`, `javascript`,
`typescript`, `tsx`, `jsx`
([ADR-0004](docs/decisions/ADR-0004-tree-sitter-as-the-parsing-layer.md)). Error-tolerant by
construction, so a file that does not compile still yields symbols. Each `ParsedFile` carries
symbols, imports, calls, inheritance and HTTP endpoints; endpoint detection covers six
frameworks (`fastapi`, `flask`, `django-urls`, `express`, `nestjs`, `next-app-router`), which
is how an impact analysis can say *"this change reaches three public endpoints"*.

**Nothing from an analysed repository is ever executed.** No `npm install`, no `pip install`,
no build scripts. Static-analysis tools run as sandboxed subprocesses with timeouts and no
network ([ADR-0013](docs/decisions/ADR-0013-never-execute-code-from-an-analysed-repository.md)).

**The symbol graph.** Imports and calls are resolved to real definitions, and the result is a
`networkx` multi-digraph of symbols and files. Two conventions matter, because the API, the
frontend and every traversal depend on them:

- **Node ids** are `"path::qualified_name"` for a symbol and `"file::path"` for a file — for
  example `"app/services/risk/engine.py::RiskEngine.score"`.
- **Edges run dependent → dependency.** Read `A -> B` as *"A needs B"*:

  ```
  caller     -> callee            (calls)
  importer   -> imported          (imports)
  subclass   -> superclass        (extends / implements)
  file       -> symbol declared   (defines)
  endpoint   -> handler           (exposes)
  test       -> code under test   (tests)
  ```

The consequence is the single most important thing to know about this codebase:

> **"What breaks if I change X?" is a traversal of X's _predecessors_, not its successors.**
> That is `bfs_dependents()` — a *reverse* walk. `bfs_dependencies()` walks forwards and
> answers the different question, "what does X rely on?".

Every traversal in [`graph/traversal.py`](analyzer/codelens_analyzer/graph/traversal.py) is
multi-root (a PR changes several symbols at once), bounded by `max_depth` and `limit` with a
`truncated` flag rather than a silent partial answer, and ordered by `(depth, node id)` so two
runs of the same analysis produce identical output — which is what makes finding `dedupe_key`s
stable across re-analyses.

The engine also owns git diff and history (churn, co-change, author counts), the complexity and
hotspot metrics, and six static-analysis adapters behind one `StaticTool` interface: Ruff, mypy,
Semgrep, ESLint, `npm audit` and `pip-audit`. A tool whose binary is absent reports
`is_available() == False` and is skipped, and the skip is recorded in
`pr_analyses.signals["tools_skipped"]` rather than being silently dropped.

---

## How risk scoring works

Everything the engine knows about a pull request is funnelled into one dataclass,
`AnalysisSignals` — the *only* input to the risk engine. That is deliberate: the score is a pure
function of a named, inspectable evidence bundle, so a stored analysis can be re-scored later
from `pr_analyses.signals` without re-cloning anything.

Each raw count becomes a `0..100` sub-score through log-scaled saturation:

```
sub_score = 100 * log1p(x) / log1p(SATURATION[signal])
```

so the first few dependents move the number a lot and the hundredth barely at all. Signals that
are *already* normalised (churn, hotspot) pass through a clamp instead — log-scaling an existing
score would report a mid-ranked hotspot as near-worst. Every saturation point in
[`weights.py`](backend/app/services/risk/weights.py) is a documented human judgement, not a
fitted constant.

Six components are then combined with normative weights:

| Component | Weight | Reads, among others |
|---|---|---|
| `dependency_impact` | **0.25** | direct + indirect dependents, APIs affected, blast radius, max fan-in, cycles touched |
| `complexity` | 0.20 | max / average cyclomatic complexity, complexity delta |
| `change_size` | 0.15 | lines changed, files changed, symbols changed |
| `historical_churn` | 0.15 | churn score, hotspot score |
| `test_coverage` | 0.15 | missing-test symbols, coverage gap |
| `security` | 0.10 | severity-weighted findings, critical findings, vulnerable dependencies |

The ordering is the product's opinion: **what a change reaches matters more than how big it
is.** A three-line edit to a function forty modules depend on outranks a 600-line change to a
leaf file — which is the judgement a human reviewer makes and a line-count-based tool cannot.

Bands: **0–30 LOW · 31–60 MEDIUM · 61–80 HIGH · 81–100 CRITICAL**, each bound inclusive.
Weights and thresholds are overridable per organization or per repository through a risk
profile; a stored profile is untrusted input, so weights are re-normalised to sum to 1.0 and
thresholds forced into a strictly increasing order — a misconfigured profile degrades the
*tuning*, never the engine.

Two things then override the arithmetic, because some facts should not be weight-averaged away:
a **breaking signature change whose callers were not updated**, and a **deleted public symbol
that still has live dependents**. Each floors the score into HIGH.

Every step that moved the number writes a sentence into `RiskBreakdown.explanations` — the
component scores, the weighted total, the ML blend, each override, and the final banding. The
score is never a bare number.

### Where the ML model fits

[`ml/codelens_ml`](ml/codelens_ml) trains an XGBoost defect-probability model on 17 fixed
features (SZZ-lite labelling from git history). It is **additive and optional**, and its
influence is deliberately bounded:

- weight in the blend: **0.30**;
- hard cap on how far it may move the deterministic score: **±20 points**, at most one band.

So the model is allowed to *rank* — to separate two changes the rules score identically, or push
a borderline MEDIUM into HIGH — and never to *decide*. It cannot turn a LOW deterministic score
into a CRITICAL verdict nobody can justify to the PR author. When the rules and the model
disagree by more than the guard rail, the rules win and the disagreement is recorded in
`explanations`. With no model file present, `DefectPredictor.predict` returns `None` and the
deterministic score stands alone.

That bound exists because the deterministic score is explainable by construction — every point
traces to a named signal with a number attached — and a gradient-boosted tree ensemble is not
explainable in a PR comment.

### What actually reaches GitHub

Not every finding. The filter runs confidence → dedupe → severity → evidence validation → cap,
with defaults of `finding_confidence_threshold=0.7`, `min_severity_to_publish=medium` and
`max_inline_comments=15`.

Publishing then has two halves, and the awkward details are handled rather than hoped away:

- **A check run** — conclusion, title, summary, and file annotations GitHub renders in the
  Files-changed tab. Only `critical` concludes `failure`.
- **One review, not N comments.** A single `POST /pulls/{n}/reviews` carries the summary and
  every inline comment: one timeline entry, one notification. GitHub rejects an *entire* review
  with 422 if any one comment position is invalid — and CodeLens legitimately wants to comment
  on a caller the PR did **not** touch — so each comment's line is validated against the parsed
  patch first, and anything not inline-able is demoted into the summary body where it is still
  reported in full. Every comment carries a hidden `<!-- codelens:{dedupe_key} -->` marker, so
  re-analysing after a push adds what is new instead of repeating what is there.

---

## Repository layout

| Path | What lives there |
|---|---|
| [`backend/`](backend) | The FastAPI application and Celery workers — `app/{core,models,schemas,api,repositories,services,workers}`, Alembic migrations, the seed script, and 12 test modules |
| [`analyzer/`](analyzer) | `codelens-analyzer` — the standalone parsing / graph / metrics / static-analysis engine, installable and testable with the backend absent |
| [`ml/`](ml) | `codelens-ml` — defect-probability features, dataset building, training, evaluation and inference, plus a `python -m codelens_ml.cli` entry point |
| [`frontend/`](frontend) | The React 18 + TypeScript dashboard: Vite, Tailwind, TanStack Query, `@xyflow/react` for the graph, Monaco for code |
| [`infrastructure/`](infrastructure) | `nginx/` reverse-proxy config, `monitoring/` Prometheus + provisioned Grafana, and `terraform/` for production |
| [`docs/`](docs) | Architecture, API, database, security, operations and GitHub App guides; 16 ADRs; the generated `openapi.json`; and the normative build contract |
| [`.github/`](.github) | CI, image builds, Dependabot policy, PR template |
| [`Makefile`](Makefile) | The task runner, and the single source of truth for how this project is linted, typechecked and tested |
| [`docker-compose.yml`](docker-compose.yml) | The local stack: seven default services, three optional profiles |

The API surface is documented in [`docs/api.md`](docs/api.md) and pinned as a committed
[`docs/openapi.json`](docs/openapi.json) — **39 paths, 42 operations, 73 component schemas** —
generated from the running app so the frontend types against the real wire format rather than
prose. Regenerate and re-diff it after any route or schema change.

The one document that outranks all the others is
[`docs/engineering/build-contract.md`](docs/engineering/build-contract.md). It is normative:
module paths, signatures, enum values and database columns. If the code and the contract
disagree, the code is wrong.

---

## Development

```bash
make install      # backend + analyzer + ml (editable) + frontend deps
make lint         # ruff check x3, eslint
make typecheck    # mypy x3, tsc --noEmit on both tsconfigs
make test         # all four suites
```

All four suites are green. Verified by running them, on 2026-08-26:

| Suite | Command | Result |
|---|---|---|
| backend | `cd backend && pytest` | **463 passed** |
| analyzer | `cd analyzer && pytest` | **205 passed, 6 skipped** |
| ml | `cd ml && pytest` | **48 passed** |
| frontend | `cd frontend && npm run test` | **147 passed** across 8 files |

`ruff check` is clean on all three Python packages; `ruff format --check` reports
**145 / 57 / 10** files already formatted; `mypy` is clean over **130 / 50 / 8** source files;
`npm run typecheck` is clean on both tsconfigs. `npm run lint` exits 0 with 4
`react-refresh/only-export-components` warnings — those are shadcn-style primitives exporting a
variants helper beside the component, which is the idiom. **Do not add `--max-warnings 0`.**

`make test-backend` needs PostgreSQL reachable. `analyzer` and `ml` need nothing.

### CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the same commands the Makefile
defines, so a green run locally and a green run in CI mean the same thing. Four jobs — `python`
(3.11), `frontend` (Node 22), `migrations`, and an advisory-only `security` — behind one
required check named `ci`. Two differences from `make` are deliberate:

- **`ruff format --check` is a separate gate from `ruff check`, and `make lint` only runs the
  latter.** CI runs both. Not pedantry: `ml/` once carried five unformatted files that no gate
  was catching precisely because of that gap.
- **Python is 3.11, not the 3.12 the container runs.** Every package pins that floor
  (`requires-python = ">=3.11"`, ruff `target-version = "py311"`, mypy
  `python_version = "3.11"`) so 3.12-only syntax fails locally rather than in CI.

The `python` job uses exactly one service container, `postgres:16-alpine`, because that is all
the backend suite needs — measured, not assumed. `migrations` gets its own job and runs
`alembic upgrade → downgrade base → upgrade`, because a migration that cannot be reversed is
otherwise only discovered when you need it to be.
[`docker.yml`](.github/workflows/docker.yml) builds both images on `main` (build only, nothing
is pushed), and [`dependabot.yml`](.github/dependabot.yml) proposes grouped weekly bumps.

This repository is **private**, so a CI status badge would render as a broken image for anyone
without access; there is deliberately none here. Check runs are visible on the PR to anyone who
can see the repo.

### Local gotchas

These cost real hours. All of them are environmental, not bugs.

1. **`POSTGRES_PORT=55432`, not 5432.** If native PostgreSQL is installed on your machine it
   very likely owns 5432 (and 5433 for a second major version). The failure mode is nasty
   rather than obvious: `docker compose ps` shows the container **healthy** while your client is
   silently talking to the *native* server, and you get
   `password authentication failed for user "codelens"`. `.env.example` therefore ships
   `POSTGRES_PORT=55432`. Do not stop the native services; just leave the override in place.
   The backend test suite follows the same reasoning — `CODELENS_TEST_DATABASE_URL` defaults to
   port 55432, and CI overrides it to 5432 where no collision exists.

2. **Verify with Python 3.11, not 3.14.** tree-sitter has no 3.14 wheels, so the analyzer simply
   will not install. 3.11 is also the contract's floor and what CI enforces.

3. **In `.env`, an empty value's comment must go on the line _above_ it.** Docker Compose's
   env-file parser reads

   ```dotenv
   QDRANT_API_KEY=   # not needed locally
   ```

   as the literal string `# not needed locally`, not as empty. This was a real bug. Write it as:

   ```dotenv
   # not needed locally
   QDRANT_API_KEY=
   ```

4. **`make` is not preinstalled on Windows** — it is absent on the machine this was built on.
   Install it (`choco install make`, or use the one in MSYS2 / the Git-for-Windows SDK), or read
   the recipe you want out of the [`Makefile`](Makefile) and run it directly; every recipe is
   plain POSIX `sh`. Two related notes are in the Makefile header: interactive targets need a
   real TTY (`make psql TTY=winpty`), and Celery's prefork pool does not work natively on
   Windows (`make worker WORKER_OPTS=--pool=solo`).

One more, if you run anything outside pytest: `codelens_analyzer` is not installed into the
local venv. `backend/tests/conftest.py` puts `analyzer/` on `sys.path` itself, so pytest needs no
setup — but a direct `uvicorn`, `alembic` or `python -m app...` invocation from `backend/` needs
`PYTHONPATH=<repo>/analyzer`, or `/health/ready` reports the analyzer unavailable and answers
503. `pip install -e analyzer` removes the footgun.

---

## Configuration

Every backing service is reached through exactly one settings field, which comes from exactly
one environment variable. Two annotated templates, one variable per line with its purpose:

- [`.env.example`](.env.example) — **79 variables**, the local docker-compose shape. Copy it to
  `.env` (`make up` does this for you if `.env` is missing) and it boots as-is with no keys.
- [`.env.production.example`](.env.production.example) — **59 variables**, the same application
  pointed at managed services. Placeholders only; never commit a filled-in copy.

The gap between those two files is the whole production story, and it is
[contract §13.1](docs/engineering/build-contract.md):

> **The containers exist only for local development. Moving to managed services must be a
> configuration change and nothing else** — no Python edit, no TypeScript edit, no new settings
> field.

Which imposes three requirements the code already meets:

- **No hostname, port, credential or URL is hardcoded** anywhere in Python or TypeScript.
  `localhost`, `postgres`, `redis`, `qdrant` and `ollama` appear only in `docker-compose.yml`,
  the env templates, and as defaults in `config.py`.
- **TLS-capable URLs pass through intact.** `rediss://…?ssl_cert_reqs=required`,
  `postgresql+psycopg://…?sslmode=require`, and an `https://` Qdrant endpoint with
  `QDRANT_API_KEY` are all accepted unchanged. Nothing parses and rebuilds a URL, so no query
  parameter is ever silently dropped.
- **Managed databases drop idle connections**, so `pool_pre_ping=True` and
  `pool_recycle=1800` are non-negotiable, and already set in `backend/app/core/db.py`.

So the swap is: `postgres` container → RDS / Neon / Supabase; `redis` → Redis Cloud or
ElastiCache; `qdrant` → Qdrant Cloud; `ollama` → Gemini or OpenAI via `LLM_PROVIDER`;
`prometheus` + `grafana` → an OTLP endpoint. The optional profiles are simply never enabled.

---

## Deployment

[`infrastructure/terraform/`](infrastructure/terraform) is a committed-to AWS stack — 22 `.tf`
files, 6 modules, 91 root variables — that makes good on §13.1 in practice. Its own
[README](infrastructure/terraform/README.md) is the operational guide, including a costed
breakdown and a first-apply runbook.

| Area | What it provisions |
|---|---|
| Network | VPC, public + private subnets across 2 AZs, NAT gateway(s), a free S3 gateway endpoint, five security groups |
| PostgreSQL | RDS PostgreSQL 16, gp3 with autoscaling, encrypted, automated backups, and a parameter group setting **`rds.force_ssl = 1`** — plaintext is refused server-side, not merely discouraged |
| Redis | ElastiCache replication group, **cluster mode disabled** so the separate logical databases for broker / results / locks stay available, with in-transit encryption and an AUTH token |
| Containers | ECR repositories with scan-on-push; an ECS cluster; Fargate services for `api`, `worker`, `beat` and `web`; a registered-but-unrun `migrate` task definition; CPU target-tracking autoscaling for `api` and `worker` |
| Edge | Internet-facing ALB, DNS-validated ACM certificate, HTTP→HTTPS redirect, TLS 1.3, listener rules mirroring [`nginx.conf`](infrastructure/nginx/nginx.conf), Route 53 alias |
| Secrets | 11 Secrets Manager secrets — one per environment variable — plus a generated `SECRET_KEY`, the RDS master password and the Redis AUTH token |
| IAM / logs | A task execution role whose secret reads are scoped to exactly those ARNs; one CloudWatch log group per service |

`outputs.tf` maps **all 59** variables in `.env.production.example` exactly once — 47 as plain
container environment, 5 as Terraform-owned secrets, 6 as operator-owned secrets, and
`VITE_API_URL` as a build argument — so `terraform output -raw production_env_file` can be
diffed line-for-line against the template.

Four decisions in there are worth knowing before you read the code:

- **The ALB idle timeout defaults to 120s, not 60s**, because `GET /api/v1/jobs/{id}/events` is
  an SSE stream heartbeated at roughly 60s and the AWS default would race the heartbeat.
  uvicorn's `--timeout-keep-alive` is derived as `idle_timeout + 5`.
- **Migrations are a separate task, not part of the api command.** Compose can get away with
  `alembic upgrade head && uvicorn …` because it runs one api container; two would race.
- **`beat` is a structural singleton** — `desired_count = 1`, no autoscaling, and a deploy stops
  the old scheduler before starting the new one. Two beats would double-fire the periodic tasks.
- **`/metrics` is blocked at the load balancer** with a fixed 403 unless you set
  `metrics_allowed_cidrs`. The app still serves it; the edge decides who may reach it.

**Read this before trusting it:** the Terraform has **never been applied against a real AWS
account**, and no `terraform` binary was available where it was written — so `init`, `validate`,
`fmt` and `plan` have not been run. What *was* verified mechanically is cross-reference
integrity (every `var.*`, `local.*` and `module.*.<output>` resolves; no required module input is
missing; the 59-variable mapping is exact). Treat the first `terraform plan` as the real review,
and budget for the usual first-plan corrections. The verification-status section of its README is
honest about this; keep it that way.

---

## Graceful degradation

Contract §15: the whole system must run end-to-end with no external API keys. Nothing here is a
stub — each path is a designed behaviour with a logged warning, and it is the reason `make demo`
needs no signup.

| Missing | What happens |
|---|---|
| **`QDRANT_URL` unset** | Vector search returns nothing and retrieval falls back to symbol/keyword search. The response reports `mode: "keyword"` instead of `"hybrid"`, so a client can *tell the user* the answer is lexical. Nothing crashes. |
| **No LLM key** (`LLM_PROVIDER=mock`) | `MockLLMProvider` produces deterministic, evidence-derived structured findings and summaries. A missing key never raises — it falls back and warns. |
| `LLM_PROVIDER=ollama` | A real local model with no API key. Uses Ollama's **native** `/api/chat`, not the OpenAI-compatible shim, because only that endpoint accepts a JSON Schema in `format` — which is how valid structured findings are forced. On connection failure, warns and falls back to mock *for that call*. |
| **No embedding key** (`EMBEDDING_PROVIDER=hash`) | Deterministic hashed n-gram vectors, so semantic indexing works offline. |
| **A static-analysis binary absent** | `is_available()` returns False, the tool is skipped, and the skip is recorded in `pr_analyses.signals["tools_skipped"]`. |
| **No GitHub App credentials** | `/github/*` and the webhook endpoints return a clear 503 with `code="github_not_configured"`. Everything else works: repositories can be connected from a public clone URL and analysed. |
| **No ML model file** | `DefectPredictor.predict` returns `None` and the risk engine uses the deterministic score alone. |

`GET /health` is the container healthcheck and does no DB round-trip. `GET /health/ready` probes
each component and is the interesting one: it returns **200 with `status: "degraded"`** when only
optional components are unhealthy (Qdrant absent is the usual case) and 503 when a required one
is. Degraded-but-serving is a first-class state, not an error.

---

## Known limitations

Honest list. These are real, and none of them is hidden in a commit message.

- **The keyword search fallback matches single terms only.** With Qdrant absent, semantic search
  correctly degrades to `mode: "keyword"` — but ranking is exact / prefix / substring against a
  symbol's `name` and `qualified_name`, and the query is never split into terms. A multi-word
  phrase like `risk engine` is matched as one literal substring and therefore returns **0 hits**,
  because no symbol name contains a space. Honest degradation rather than a crash, but a phrase
  query looks like "no results" instead of "try one word".

- **The analyzer's test coverage is uneven.** Its 205 tests cover language detection, the Python
  parser, the JS/TS parser, endpoint extraction and the security limits. There is **no dedicated
  test module for the resolver, the graph, the metrics or the diff layers** — they are exercised
  only indirectly, through the facade tests. Those are among the most important modules in the
  repository (the resolver decides what an import *means*; the graph decides what "affected"
  *means*), so this is the coverage gap most worth closing. It is coverage debt rather than a
  known correctness gap: the layers run on every analysis the facade tests drive.

- **Five languages are parsed into the graph** — Python, JavaScript, TypeScript, TSX and JSX. A
  further seven file types are classified for inventory purposes (JSON, YAML, Markdown, HTML,
  CSS, shell, SQL), and everything else — Go, Java, Ruby, Rust, C# — resolves to `unknown` and
  contributes no symbols. A polyglot repository therefore gets a partial graph rather than an
  error, and CodeLens will under-report impact in the languages it cannot read.

- **The Terraform has never been applied.** See [Deployment](#deployment) — cross-references are
  verified, a `plan` is not.

- **The ML model ships untrained.** The pipeline (features, SZZ-lite labelling, training,
  evaluation, CLI) is complete and tested, but no model artefact is committed, so out of the box
  the deterministic score always stands alone. Training needs a repository with enough history to
  label.

- **`make` is not preinstalled on Windows**, and `make psql` / `make shell` need a real TTY
  there. See [Local gotchas](#local-gotchas).

---

## Further reading

| Document | What it covers |
|---|---|
| [`docs/engineering/build-contract.md`](docs/engineering/build-contract.md) | **Normative.** Module paths, signatures, enums, columns, ports, and the §13.1 portability rules |
| [`docs/architecture.md`](docs/architecture.md) | The design in full, with the deterministic-first rationale |
| [`docs/api.md`](docs/api.md) | Every endpoint, with pagination and error shapes |
| [`docs/database.md`](docs/database.md) | The 19 tables, and the recursive CTE traversal |
| [`docs/security.md`](docs/security.md) | Webhook verification, tenant isolation, secret handling, the untrusted-input boundaries |
| [`docs/operations.md`](docs/operations.md) | Running it: queues, retries, dead letters, metrics, hosted targets |
| [`docs/github-app.md`](docs/github-app.md) | Registering the App, permissions, events, local webhook delivery |
| [`docs/decisions/`](docs/decisions/README.md) | 16 ADRs — why PostgreSQL over Neo4j, tree-sitter over language servers, Celery over the alternatives, and why the LLM is second |
| [`docs/engineering/build-contract.md`](docs/engineering/build-contract.md) | The normative spec every module is coded against — enums, schema, routes, response shapes |
