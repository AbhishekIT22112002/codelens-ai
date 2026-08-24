# CodeLens AI — API

Base URL: `/api/v1` (also mounted at `/api` for compatibility).
Interactive reference: **`GET /docs`** (Swagger) and **`GET /redoc`**, generated from the
Pydantic models — those are authoritative for exact field types. This document covers the
things a schema cannot tell you: the auth flow, the async job pattern, and the conventions
every endpoint shares.

---

## 1. Conventions

**Authentication.** JWT bearer on every route except `/health*`, `/auth/register`,
`/auth/login` and `/webhooks/github`.

```http
Authorization: Bearer <access_token>
```

**Tenancy.** Every repository-scoped route resolves its id through the caller's organisation.
A repository belonging to another organisation returns **404, not 403** — a 403 would confirm
the resource exists (`ADR-0014`).

**Field naming.** `snake_case` everywhere, matching the database columns. The TypeScript
client mirrors these names exactly rather than camelCasing them.

**Pagination.** `?page=1&page_size=20` (max 100):

```json
{ "items": [...], "total": 137, "page": 1, "page_size": 20, "pages": 7 }
```

**Errors.** Every failure is the same shape:

```json
{ "error": { "code": "not_found", "message": "Repository not found", "details": null } }
```

| Status | `code` values |
|---|---|
| 400 / 422 | `validation_error` |
| 401 | `auth_error`, `token_expired` |
| 403 | `permission_denied` |
| 404 | `not_found` |
| 409 | `conflict` |
| 429 | `rate_limited` |
| 502 | `external_service_error`, `github_not_configured` |
| 500 | `internal_error`, `analysis_error` |

**Rate limiting.** Redis fixed-window, `RATE_LIMIT_PER_MINUTE` (default 120). Responses carry
`X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`.

---

## 2. Endpoints

### Auth

| Method | Path | Notes |
|---|---|---|
| POST | `/auth/register` | JSON body; creates the organisation and its first user |
| POST | `/auth/login` | JSON body (**not** form-encoded) → `TokenResponse` |
| POST | `/auth/logout` | |
| GET | `/auth/me` | Current user |

### GitHub

| Method | Path | Notes |
|---|---|---|
| GET | `/github/install` | Returns the App installation URL |
| GET | `/github/callback` | OAuth/installation callback; redirects to the dashboard |
| GET | `/github/installations` | Installations for the organisation |
| POST | `/github/installations/{id}/sync` | Re-sync the installation's repositories |
| POST | `/webhooks/github` | **Unauthenticated**; verified by HMAC signature instead |

All of these return `503 github_not_configured` when the App credentials are absent. That is a
supported mode, not a broken one — see [`github-app.md`](github-app.md).

### Repositories

| Method | Path | Notes |
|---|---|---|
| GET | `/repositories` | Paginated; `?q=` filter |
| POST | `/repositories` | Connect by `full_name` **or** `clone_url` (exactly one) |
| GET | `/repositories/{id}` | Detail: stats, latest version, last analysis |
| PATCH | `/repositories/{id}` | `analysis_enabled`, `risk_profile_id`, `settings` |
| DELETE | `/repositories/{id}` | 204; cascades to versions, symbols, edges |
| GET | `/repositories/{id}/health` | Health score, sub-scores, trend |
| GET | `/repositories/{id}/hotspots` | Ranked, with human-readable `reasons` |

### Analysis and jobs

| Method | Path | Notes |
|---|---|---|
| POST | `/repositories/{id}/analyze` | **202** + `JobRead`. `{"ref": "...", "force": false}` |
| GET | `/repositories/{id}/analysis` | Latest indexed version |
| GET | `/repositories/{id}/jobs` | Paginated job history |
| GET | `/jobs/{job_id}` | Poll a job |
| GET | `/jobs/{job_id}/events` | **SSE** progress stream |
| POST | `/jobs/{job_id}/retry` | New attempt for a failed job |

### Code intelligence

| Method | Path | Notes |
|---|---|---|
| GET | `/repositories/{id}/graph` | `?root=&depth=&types=&limit=` → `GraphResponse` |
| GET | `/repositories/{id}/dependencies` | Same shape, forward direction |
| GET | `/repositories/{id}/symbols` | `?q=&type=&file=` paginated |
| GET | `/repositories/{id}/symbols/{symbol_id}` | Detail: metrics, callers, callees, tests |
| GET | `/repositories/{id}/files` | Recursive file tree |
| GET | `/repositories/{id}/files/content?path=` | File source + its symbols |
| GET | `/repositories/{id}/search` | Symbol/file search |
| POST | `/repositories/{id}/semantic-search` | Hybrid vector + symbol + graph retrieval |

### Impact

| Method | Path |
|---|---|
| POST | `/impact-analysis` |
| POST | `/repositories/{id}/impact-analysis` |

```json
{ "repository_id": "…", "qualified_name": "DraftService.calculate_draft", "max_depth": 5 }
```

Returns direct/indirect dependents, affected endpoints and tests, `blast_radius`,
`risk_level`, detected cycles, and a `GraphResponse` ready to render.

### Pull requests

| Method | Path | Notes |
|---|---|---|
| GET | `/repositories/{id}/pull-requests` | Paginated |
| GET | `/pull-requests/{id}` | Detail + latest analysis + findings + changed files |
| POST | `/pull-requests/{id}/analyze` | **202** + `JobRead` |
| GET | `/pull-requests/{id}/risk` | `PRAnalysisRead` incl. `risk_breakdown` |
| GET | `/pull-requests/{id}/findings` | Includes suppressed, with reasons |

### Assistant

| Method | Path |
|---|---|
| POST | `/repositories/{id}/assistant` |
| GET | `/repositories/{id}/conversations` |
| GET | `/conversations/{id}/messages` |

Responses always carry `citations` with `file_path`, `start_line`, `end_line` and a snippet.
Citations come from the retrieval layer, not from model output, so they are always real
(`ADR-0008`).

### Health

`GET /health` — cheap liveness, no database round-trip (it backs the container health check).
`GET /health/ready` — per-component status for PostgreSQL, Redis, Qdrant and the LLM provider.
`GET /metrics` — Prometheus text format, mounted at the **root**, not under `/api/v1`.

---

## 3. The async pattern

Analysis never happens inside a request. Anything expensive returns `202` with a job, and you
follow the job.

```
POST /api/v1/repositories/{id}/analyze   →  202  { "id": "job-uuid", "status": "queued", ... }
GET  /api/v1/jobs/{job-uuid}/events      →  text/event-stream
```

```
event: progress
data: {"job_id":"…","status":"parsing","stage":"parsing","progress":42,"message":"1,284 files"}

event: progress
data: {"job_id":"…","status":"graph_building","progress":61}

event: completed
data: {"job_id":"…","status":"completed","progress":100}
```

The stream emits a heartbeat comment roughly every 30s so proxies do not time it out, and it
closes on a terminal status. Clients that cannot use SSE should poll `GET /jobs/{id}` and stop
once `status` is `completed`, `failed`, `cancelled` or `dead_letter`.

Statuses: `queued → cloning → diffing → parsing → graph_building → indexing →
static_analysis → risk_analysis → ai_reasoning → publishing → completed`
(or `failed` → retry → `dead_letter`).

**Idempotency.** A job is identified by `sha256(job_type, repository_id, commit_sha,
base_sha)`. Re-requesting an analysis of the same commit returns the **existing** job rather
than creating a duplicate. Pass `"force": true` to mint a genuinely new one (`ADR-0007`).

---

## 4. Webhooks

`POST /api/v1/webhooks/github` is unauthenticated but **signature-verified**: the raw body is
HMAC-SHA256'd with `GITHUB_WEBHOOK_SECRET` and compared to `X-Hub-Signature-256` in constant
time. Verification fails closed — with no secret configured, every delivery is rejected.

The handler verifies, records the delivery (dropping repeats by `delivery_id`), upserts the
repository and pull request, creates the job, **commits**, and only then enqueues the Celery
task. That ordering matters: a worker must never be able to pick up a job row that has not
been committed yet.

Handled: `pull_request` (opened / synchronize / reopened / closed), `push` to the default
branch, `installation`, `installation_repositories`, `ping`.

---

## 5. Worked example

```bash
BASE=http://localhost:8000/api/v1

TOKEN=$(curl -s -X POST $BASE/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"email":"me@example.com","password":"a-good-password","full_name":"Me",
       "organization_name":"Acme"}' | jq -r .access_token)
AUTH="Authorization: Bearer $TOKEN"

REPO=$(curl -s -X POST $BASE/repositories -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"clone_url":"https://github.com/pallets/flask.git"}' | jq -r .id)

JOB=$(curl -s -X POST $BASE/repositories/$REPO/analyze -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{}' | jq -r .id)

curl -N -H "$AUTH" $BASE/jobs/$JOB/events        # watch it index

curl -s -H "$AUTH" "$BASE/repositories/$REPO/search?q=create_app" | jq '.items[0]'

curl -s -X POST $BASE/impact-analysis -H "$AUTH" -H 'Content-Type: application/json' \
  -d "{\"repository_id\":\"$REPO\",\"qualified_name\":\"Flask.dispatch_request\",\"max_depth\":4}" \
  | jq '{blast_radius, direct_dependents, indirect_dependents, risk_level}'

curl -s -X POST $BASE/repositories/$REPO/assistant -H "$AUTH" \
  -H 'Content-Type: application/json' \
  -d '{"question":"Where is request routing handled?"}' | jq '{answer, citations}'
```

---

## 6. Client notes

- The dashboard's generated client lives in `frontend/src/api/`; `endpoints.ts` is the single
  source of URL truth, and `types/index.ts` mirrors the Pydantic models field-for-field.
- Retry `429` and `5xx` with backoff; never retry `4xx`.
- Graph responses set `truncated: true` when a traversal hits its node cap. Surface that to the
  user and narrow the query — do not silently render a partial graph as if it were complete.
