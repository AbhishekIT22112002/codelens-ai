# CodeLens AI — Operations

How to run CodeLens locally, how to move it to managed infrastructure, and what to do when it
misbehaves.

---

## 1. Local development

### Prerequisites

Docker (with Compose v2) and roughly 4 GB of free RAM. Nothing else — no Python, Node,
PostgreSQL or API keys are required on the host.

```bash
cp .env.example .env
docker compose up -d          # postgres, redis, qdrant, api, worker, beat, web
```

| Service | URL |
|---|---|
| Dashboard | http://localhost:5173 |
| API + OpenAPI docs | http://localhost:8000 · http://localhost:8000/docs |
| Metrics | http://localhost:8000/metrics |
| Qdrant | http://localhost:6333/dashboard |

The API container runs `alembic upgrade head` before starting uvicorn, and the workers wait on
the API's health check, so the schema always exists before the first job runs.

```bash
make help        # every target, self-documented
make logs        # tail everything
make demo        # build → up → migrate → seed with a sample repository
make test        # backend + analyzer + frontend suites
```

### Optional profiles

Profiles keep the default startup lean. Nothing below is required.

```bash
docker compose --profile observability up -d   # Prometheus :9090, Grafana :3001
docker compose --profile proxy up -d           # nginx on :8080, single-origin like production
docker compose --profile ollama up -d          # local LLM on :11434
```

### Port collisions

Every published port is overridable in `.env` (`POSTGRES_PORT`, `REDIS_PORT`, `API_PORT`, …).
Only the *host* side moves; in-container hostnames are unaffected, so `DATABASE_URL` and
friends stay as they are.

> **A native PostgreSQL install is the usual culprit.** If you have PostgreSQL installed on
> the host, it already owns 5432 (and 5433 if you have two major versions). The container will
> appear to start fine while your client silently talks to the native server and fails with
> `password authentication failed for user "codelens"`. Set `POSTGRES_PORT=55432` and move on.

### A note on `.env` comments

A setting left **empty** must carry its comment on the line *above* it. Docker Compose's
env-file parser reads `VAR=   # note` as the literal value `# note` rather than an empty
string, which quietly turns `QDRANT_API_KEY=` into garbage. Non-empty values may keep inline
comments.

---

## 2. Running a real model locally

The default is `LLM_PROVIDER=mock`: fully offline, deterministic, and good enough to
demonstrate the whole pipeline. For real generation with no API key:

```bash
docker compose --profile ollama up -d
docker compose exec ollama ollama pull qwen2.5-coder:3b
# then set LLM_PROVIDER=ollama in .env and: docker compose restart api worker
```

Sizing: `qwen2.5-coder:3b` (~2 GB at Q4) fits entirely in 4 GB of VRAM. The 7B variant is
better but partially offloads to CPU on a 4 GB card. GPU passthrough needs the WSL2 backend
plus the NVIDIA Container Toolkit; without it Ollama runs on CPU, which works but is slow. If
passthrough is troublesome, run Ollama natively and set
`OLLAMA_BASE_URL=http://host.docker.internal:11434`.

To also generate embeddings locally, set `EMBEDDING_PROVIDER=ollama`. **`nomic-embed-text`
emits 768 dimensions, not 384** — set `EMBEDDING_DIMENSION=768` and recreate the Qdrant
collection, because a collection's vector width is fixed at creation. `QdrantStore` detects
the mismatch and refuses to write rather than corrupting the index.

---

## 3. Local → hosted

The containers are a development convenience. In production the same image runs against
managed services, and **the swap is configuration only** (build-contract §13.1) — no hostname,
port or credential is hardcoded anywhere in the application.

| Local (compose) | Hosted (managed) | Variable |
|---|---|---|
| `postgres` container | RDS / Neon / Supabase | `DATABASE_URL` (add `?sslmode=require`) |
| `redis` container | Redis Cloud / ElastiCache | `REDIS_URL`, `CELERY_*` (`rediss://` scheme) |
| `qdrant` container | Qdrant Cloud | `QDRANT_URL` + `QDRANT_API_KEY` |
| `ollama` container | Gemini or OpenAI | `LLM_PROVIDER=gemini`, `GEMINI_API_KEY` |
| `prometheus`/`grafana` | Grafana Cloud / OTLP collector | `OTEL_EXPORTER_OTLP_ENDPOINT` |

Start from `.env.production.example`. The checklist that actually bites:

- [ ] `SECRET_KEY` regenerated (`openssl rand -hex 32`). Rotating it invalidates all sessions.
- [ ] `DEBUG=false`, `LOG_JSON=true`, `ENVIRONMENT=production`.
- [ ] `CORS_ORIGINS` set to the exact dashboard origin. Never `*`.
- [ ] `DATABASE_POOL_SIZE` small (≈5). Multiply by process count and stay under the provider's
      connection cap — this is the most common managed-Postgres outage.
- [ ] `GITHUB_OAUTH_REDIRECT_URI` matches the GitHub App registration exactly.
- [ ] GitHub private key mounted as a file, not inlined.
- [ ] `EMBEDDING_DIMENSION` matches the provider (Gemini `text-embedding-004` is 768) and the
      Qdrant collection was created at that width.
- [ ] `CLONE_DIR` points at a writable ephemeral volume with room for the largest allowed clone.
- [ ] Profiles `ollama`, `observability`, `proxy` are **not** enabled.

Scale the API and workers independently. Workers are the expensive tier; the `analysis` and
`indexing` queues can be scaled separately so a slow full index never starves PR reviews.

---

## 4. Job lifecycle

```
QUEUED → CLONING → DIFFING → PARSING → GRAPH_BUILDING → STATIC_ANALYSIS
       → RISK_ANALYSIS → AI_REASONING → PUBLISHING → COMPLETED
                                                   ↘ FAILED → (retry) → DEAD_LETTER
```

Progress streams to the dashboard over SSE at `GET /api/v1/jobs/{id}/events`, with polling as
a fallback. Each transition is recorded in `analysis_jobs.stages` with a timestamp, so a slow
stage is visible after the fact, not just live.

Non-essential stages (static analysis, AI, publishing) record their error into
`pr_analyses.signals["stage_errors"]` and the analysis continues with what it has. Only
clone, diff and impact failures fail the job outright.

---

## 5. Runbook

### Jobs stuck in `QUEUED`

Workers are not consuming. Check `docker compose ps worker` and `make logs`; confirm
`CELERY_BROKER_URL` matches what the API writes to. `reap_stale_jobs` re-queues anything past
its lock expiry every 60 seconds, so a transient worker outage self-heals.

### Jobs stuck mid-stage

A worker died holding the Redis lock. The lock has a TTL and `reap_stale_jobs` re-queues the
job when it expires. If a job is genuinely wedged, `POST /api/v1/jobs/{id}/retry` mints a
fresh attempt.

### Everything is `DEAD_LETTER`

Attempts were exhausted. Read `analysis_jobs.error` and `error_type` — the classification
(`TransientError` vs `PermanentError`) tells you whether retrying can ever help. Common
permanent causes: repository too large, GitHub App lacking `contents: read`, a base SHA that
no longer exists after a force-push.

### `github_not_configured` (503)

The GitHub App block in `.env` is empty. This is a *supported* mode — repositories connected
from a public clone URL still index and analyse; only webhooks, check runs and PR comments are
unavailable. See [`github-app.md`](github-app.md).

### Webhooks not arriving

Check the App's Recent Deliveries page. A 401 means `GITHUB_WEBHOOK_SECRET` disagrees with the
App's configured secret. Verification **fails closed**: with no secret set, every delivery is
rejected.

### Semantic search returns nothing

Qdrant is unreachable or the collection is empty. Retrieval degrades to symbol and keyword
search rather than erroring, so this shows up as *worse answers*, not an outage. Check
`GET /health/ready` and re-index.

### Vector dimension mismatch

Logged explicitly by `QdrantStore.ensure_collection`, naming both widths. Either revert
`EMBEDDING_DIMENSION` or drop and recreate the collection and re-index.

### Analyses are slow

Check the `codelens_analysis_duration_seconds` histogram by stage. Usual causes: a first-time
baseline index of a large repository (expected — subsequent PRs are incremental), a slow LLM
(watch `codelens_llm_latency_seconds`; local Ollama on CPU is the usual answer), or static
analysis timing out.

### LLM cost climbing

`codelens_llm_cost_usd_total` by model. The levers, in order of effect: `LLM_MAX_TOKENS`, the
context budget in `ContextBuilder`, and `FINDING_CONFIDENCE_THRESHOLD` (fewer candidates
surviving means fewer follow-up calls). Incremental analysis already keeps prompt size tied to
diff size rather than repository size.

### Disk filling up

Cloned repositories under `CLONE_DIR`. `cleanup_clones` runs hourly with age and total-size
budgets; if it is not keeping up, lower `MAX_REPO_SIZE_MB` or give the volume more room.

---

## 6. What to watch

Ops signals: `analysis_duration` (p50/p95 by stage), `queue_latency`, `jobs_in_flight`,
`worker_failures`, `parse_errors` by language, HTTP error rate.

Product signals, which matter just as much:

- **LLM cost per PR** — the unit economics.
- **Published vs suppressed findings** — the precision of the filter. If the suppressed share
  collapses, the gate is too loose and the bot is about to become noisy.
- **Resolution rate** — the fraction of graph edges resolved to a concrete symbol. It is the
  single best proxy for whether impact analysis can be trusted on a given repository.

The Grafana dashboard at `infrastructure/monitoring/grafana/dashboards/codelens-overview.json`
is provisioned automatically under the `observability` profile.

---

## 7. Backup and recovery

PostgreSQL is the only stateful component that matters. Everything else is rebuildable:

- **Qdrant** — regenerate by re-indexing; it holds no source of truth.
- **Redis** — queues and caches only. Losing it loses in-flight tasks, which `reap_stale_jobs`
  re-queues from the durable `analysis_jobs` rows.
- **Clones** — ephemeral by design.

So: back up PostgreSQL, and treat the rest as cache.
