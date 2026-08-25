# CodeLens AI — Build Status / Handoff

**Last updated:** 2026-08-25 (session 3 — backend done, frontend part-built)
**Read this first** when resuming. Then read `build-contract.md` — it is the normative spec
that every agent codes against.

---

## TL;DR — where we are

The foundation, the docs and the **whole code-intelligence engine** are done and **verified
against real infrastructure**. The backend services, the API layer and the whole frontend are
not written yet. Four prepared workflow scripts are sitting in
`docs/engineering/workflows/` ready to run.

| Area | State |
|---|---|
| Build contract + 17 ADRs | ✅ Done |
| Docs (architecture, database, api, security, operations, github-app) | ✅ Done |
| Root scaffolding, docker-compose, Dockerfiles, nginx, Prometheus/Grafana | ✅ Done |
| `backend/app/core` (config, db, security, logging, errors, celery, metrics, rate limit) | ✅ Done |
| `backend/app/models` — 19 tables | ✅ Done, **verified against live PostgreSQL** |
| `backend/app/schemas` — 73 exports | ✅ Done |
| `ml/codelens_ml` — full package | ✅ Done |
| `frontend/` build scaffold (vite, tailwind, tsconfig, index.css, lib/*) | ✅ Done, `npm install` OK (484 pkgs) |
| `analyzer/` engine | ✅ **Done** — 48 modules, 5 test modules, **205 passed / 6 skipped** |
| `backend/app/repositories` — 19 modules, 42 exports | ✅ Done |
| `backend/app/services` — github 43 / risk 43 / ai 57 / analysis 57 / ml 4 | ✅ Done |
| `backend/app/workers` — 13 exports, 6 Celery tasks | ✅ Done |
| **Whole backend: ruff clean, 111 files formatted, all packages import** | ✅ Verified |
| `backend/app/api` — 12 route modules, 42 endpoints | ✅ Done |
| `backend/app/main.py`, alembic, `app/scripts/seed.py` | ✅ Done |
| Backend tests — 15 modules | ✅ **463 passed**, mypy clean over 130 files |
| `backend/alembic` migrations | ❌ Not started |
| `frontend/src` design system — 27 primitives | ✅ Done, typecheck + 15 tests green |
| `frontend/src` API layer | 🟡 2 of 15 files — see "Resuming the frontend" |
| `frontend/src` shell, routing, hooks, all features | ❌ Not started |
| CI, terraform, README | ❌ Not started — no workflow written yet |
| Analyzer lint/format debt | ⚠️ 39 `ruff check` errors, 20 files unformatted — see below |

---

## Git remote and account

This project lives **only in the personal GitHub account**:

```
origin  git@github.com-personal:AbhishekIT22112002/codelens-ai.git   (private)
```

`github.com-personal` is an **SSH host alias, not a domain**. `~/.ssh/config` defines two
aliases that both resolve to github.com but present different keys:

| Alias | Key | Authenticates as |
|---|---|---|
| `github.com-personal` | `~/.ssh/id_ed25519_personal` | AbhishekIT22112002 |
| `github.com-work` | `~/.ssh/id_ed25519` | abhishekanand-tech |
| `github.com` (bare) | `~/.ssh/id_ed25519` | abhishekanand-tech (default) |

`IdentitiesOnly yes` is set on each, so SSH cannot silently fall back to the wrong key and
push as the wrong account.

Commits are authored as
`Abhishek Anand <101055692+AbhishekIT22112002@users.noreply.github.com>` — set locally on this
repo, so no real email appears in history.

> **`gh` defaults to the work account.** Before running any `gh` command against this project
> (creating a PR, an issue, a release), switch first:
> ```bash
> gh auth switch --user AbhishekIT22112002    # personal — use this for CodeLens
> gh auth switch --user abhishekanand-tech    # back to work
> ```
> Plain `git push` is unaffected — it goes over the SSH alias, not through `gh`.

## Verified facts (do not re-derive)

These were checked by actually running them, not assumed:

- **Database:** `Base.metadata.create_all()` against PostgreSQL 16 produces
  **19 tables, 295 columns, 48 indexes, 36 FKs, 15 unique constraints.** `app.models` exports
  46 names, `app.schemas` exports 73, `app.core.config.settings` loads.
- **tree-sitter 0.23.2 API** (all four grammars load): `Language(tsp.language())`,
  `Parser(L)`, `Query(L, src).captures(root)` returns `dict[str, list[Node]]`,
  `node.text` is **bytes**, `root.has_error` is a **property**, `QueryCursor` does **not**
  exist. `tree_sitter_typescript` exposes `language_typescript()` / `language_tsx()` only.
- **Analyzer test suite:** `205 passed, 6 skipped` (session 2; was 122 in session 1, but
  see the `loc.py` note below — that earlier figure could not have been real).
- **`static_analysis` facade:** 71 exports, all resolvable; `available_tools()` finds
  ruff / mypy / eslint / npm-audit locally. semgrep and pip-audit are absent on this
  machine by design — they live in isolated venvs at `/opt/tools/*` inside the image.
- **Parsers produce correct output** on real code — verified by hand for Python
  (qualified names, signatures, receivers, enclosing scopes, body fingerprints) and
  JavaScript (ESM + CommonJS imports, arrow-function exports, async, `extends`).
- **Dependency resolution:** `requirements.txt` + `requirements-analysis.txt` co-resolve on
  Linux/Python 3.12.
- **Docker:** daemon works; `postgres:16-alpine`, `redis:7-alpine`, `qdrant/qdrant:v1.12.4`,
  `nginx:1.27-alpine`, `python:3.12-slim`, `node:22-alpine` are pulled;
  postgres + redis + qdrant containers run healthy.

### Local environment gotchas

1. **Native PostgreSQL 15 and 18 are installed on this machine** and own host ports 5432 and
   5433. The container appears healthy while your client silently hits the native server and
   fails with `password authentication failed for user "codelens"`. `.env` therefore sets
   `POSTGRES_PORT=55432`. Do not stop the native services.
2. **Verify with Python 3.11**, not the default 3.14 — tree-sitter has no 3.14 wheels. A ready
   venv with every pinned dependency is at `.venv/` (`py -3.11` built it).
3. **`.env` empty values need their comment on the line above.** Docker Compose reads
   `VAR=   # note` as the literal value `# note`. This was a real bug; already fixed in
   `.env.example`, keep the rule.

---

## Analyzer — complete, with known lint debt

The engine is finished and green: **48 modules**, 5 test modules,
**205 passed / 6 skipped** on Python 3.11. `git/history.py`, all six static-analysis
adapters, `runner.py`, the `static_analysis/` package facade and `api.py` all landed in
commit `1efc568`, along with the `extractors/` and `git/` facades and the lazy facade
re-export in `__init__.py`.

Two things found and fixed while verifying, worth knowing:

1. **`metrics/loc.py` was committed syntactically invalid.** Its `count_loc` docstring
   embedded a bare `"""value"""` inside a `"""`-delimited docstring, which terminated the
   docstring early (`SyntaxError` at line 495 of the `5948479` version). The quotes are now
   escaped, so the example survives *and* the module parses. **The "122 passed" figure in
   the session-1 handoff was therefore recorded against a tree that could not import
   `loc.py`** — treat any earlier unverified claim with the same suspicion.
2. **`static_analysis/` had no `__init__.py`**, so it was an implicit namespace package —
   it imported, but exported nothing and broke the house pattern every other subpackage
   follows. It now re-exports all 71 public names.

### Outstanding: lint and format debt

`ruff` is clean on the newest modules but **not on the tree as a whole**. From
`cd analyzer && ../.venv/Scripts/python.exe -m ruff check .`:

| Count | Rule | Nature |
|---|---|---|
| 10 | E501 | lines over 100 chars |
| 4 | SIM114 | `if`/`elif` branches that could combine |
| 4 | RUF100 | unused `# noqa: SLF001` (SLF is not in the select list) |
| 4 | I001 | unsorted import blocks |
| 3 | SIM110 | `for` loop that is an `any()`/`all()` |
| 3 | SIM102 | collapsible nested `if` |
| 2 each | SIM105, RUF023, RUF015, RUF002 | mostly mechanical |
| 1 each | SIM103, C416, B905 | mechanical |

39 errors total, 15 auto-fixable. Separately `ruff format --check .` wants to reformat
**20 files**. None of this breaks anything today, but the planned CI job runs both, so it
has to be cleared before step 5 or CI is red on its first run. Fix it in one dedicated pass
(`ruff check --fix` then `ruff format`, then re-run pytest) rather than by hand.

Missing test modules — the suite covers languages, the Python parser, the JS/TS parser,
endpoints and security limits, but there is still **no** `test_resolver`, `test_graph`,
`test_metrics`, `test_tests_extractor`, `test_diff`, `test_static_analysis` or
`test_api_facade`. The engine is exercised indirectly through the facade tests, so this is
coverage debt rather than a correctness gap.

---

## Resume plan

Run these in order. Each script is self-contained and re-reads the contract.

```
1. Analyzer                 DONE (1efc568, lint cleared in 1dae35d)
2. Backend services         03-backend-services.js  PARTIAL — see "Resuming workflow 03"
3. API layer + alembic      docs/engineering/workflows/04-api-layer.js   (never run)
4. Frontend                 docs/engineering/workflows/05-frontend.js    (never run)
5. CI, terraform, README    — workflow not written yet
   (alembic + seed.py are inside 04, not here)
6. Verification & repair pass
```

## Backend — complete and verified

Workflow 03 was killed by a process restart; `03b-backend-completion.js` (commit `27f640b`)
finished the remainder and is the template for any future trim: verify what a killed agent
left behind, then run only what never started.

Verified independently, not taken from agent reports:

- Every package imports with `PYTHONPATH=<root>/analyzer` set — 42 / 43 / 43 / 57 / 57 / 4 / 13
  exports for repositories, github, risk, ai, analysis, ml, workers.
- All six Celery tasks register on a **cold** loader boot (`import_default_modules()` with
  `app.workers` not pre-imported) with `acks_late`, `max_retries=3` and the contract's
  timeouts. Both beat entries resolve.
- `ruff check backend/app` passes and all 111 files are formatted. This included clearing
  two violations in `app/models` that predated the services work.

### Two real bugs the GitHub verification pass caught

Worth recording because both were silent failures that tests would not have surfaced:

1. **`checks.py` — check-run annotation title could exceed GitHub's 255-char cap**, 422-ing
   the whole request and stranding the run in `in_progress`. `markdown.sanitize(text, limit)`
   caps the *input* it keeps, then defuses `@mention` autolinking by inserting an HTML
   comment at each mention site — so the output can be far longer than the limit requested.
   Reproduced: a 239-char title of `"@a @a @a …"` rendered to **662 characters**. Now
   hard-clamped after sanitising. Finding titles come from analysed repositories and from an
   LLM, so this input is attacker-influenced.
2. **`client.py` — a rate-limited 403 was reported as "file does not exist".**
   `get_file_content` passes `allow_status=(403, 404)`, and `request()` returns an allowed
   status *before* its rate-limit branch, so a throttled 403 never retried. Under throttling
   the analysis silently narrowed. A rate-limited 403 now raises; a genuine refusal still
   returns `None`.

**Stale numbers, now corrected:** `app.models` exports **50** (not 46) and `app.schemas`
**76** (not 73). The older figures were in both handoffs and in the workflow preambles, and
had drifted. Re-measure rather than quoting these.

## API layer — complete and verified

Workflow 04: 13 agents, 0 errors, ~2h28m. Verified independently, not taken from the
agent's report:

| Gate | Result |
|---|---|
| `pytest` (backend) | **463 passed**, 0 failed, 0 skipped |
| `ruff check` / `format` | clean over 145 files |
| `mypy app` | clean over 130 files |
| Routes | 93 entries; 40 paths each under `/api/v1` and `/api` |
| Root paths | `/health`, `/health/ready`, `/metrics`, `/docs`, `/redoc`, `/openapi.json` |
| OpenAPI | 39 paths, 73 component schemas, 0 duplicate operationIds |
| Analyzer suite | unregressed — 205 passed, 6 skipped |

### The defect worth remembering

`GET /repositories/{id}/symbols` returned **500 against real seeded data**. The analyzer
emits `ParsedSymbol.parameters` as `list[str]` — each parameter's source text, e.g.
`"voyage_id: UUID"` — and `SymbolRead.parameters` matches. But `seed.py` and
`tests/factories.py` both wrote `[{"name": ..., "type": ...}]` dicts, so
`SymbolRead.model_validate` raised mid-serialisation and the whole page failed.

**Why 462 tests missed it:** every symbol test passed `parameters=` explicitly and none
exercised the factory default. The generic lesson is that a fixture default which no test
asserts against is not covered — it is just a second, unverified source of truth. There is
now a regression test that deliberately takes the default, and `SymbolSpec.parameters` is
typed `tuple[str, ...]` so mypy guards it.

### Known, deliberate rough edges

- **`codelens_analyzer` is not installed into `.venv`.** `tests/conftest.py` puts it on
  `sys.path` itself so pytest needs no setup, and the Docker image pip-installs it, but any
  direct `python` / `uvicorn` / `alembic` run from `backend/` needs
  `PYTHONPATH=<root>/analyzer` or `/health/ready` reports the analyzer component
  unavailable and answers 503. `pip install -e analyzer` would remove the footgun.
- **Keyword search fallback matches single terms only.** With `QDRANT_URL` unset,
  semantic search correctly degrades to `mode: "keyword"` per contract section 15, but a
  multi-word phrase returns 0 hits because the query is not split into terms. Honest
  degradation, not a bug — worth improving.

`docs/openapi.json` is generated from the running app and committed, so the frontend agents
type against the real wire format rather than prose.

---

## Resuming the frontend

`05-frontend.js` was **stopped deliberately** part-way through wave 1, not killed by a
failure. Its three agents (`ui-primitives-1`, `ui-primitives-2`, `api-layer`) all started
and **none recorded a result**, so nothing they wrote was ever self-verified by its author.
I verified it instead — `tsc --noEmit` clean on both tsconfigs, vitest 15/15, eslint 0
errors — and committed it as `1ae9142`.

State of wave 1:

| Agent | Assigned | Delivered | Verdict |
|---|---|---|---|
| `ui-primitives-1` | 14 components | all 14 | complete |
| `ui-primitives-2` | 13 components | all 13 | complete |
| `api-layer` | 15 files | **2** | `types/index.ts`, `api/endpoints.ts` only |

A set-difference of assigned vs on-disk components came back empty both ways, so the two UI
agents genuinely finished — they were only killed before their reporting step.

**The 13 api-layer files still missing:** `client.ts`, `auth.ts`, `repositories.ts`,
`analysis.ts`, `pullRequests.ts`, `graph.ts`, `search.ts`, `impact.ts`, `assistant.ts`,
`github.ts`, `index.ts`, `app/query-client.ts`, `app/query-keys.ts`. The two that landed
end cleanly and typecheck, so build on them rather than regenerating.

**Do NOT re-run `05-frontend.js` as-is** — wave 1 would rewrite 29 finished files. Trim it
the way `03b-backend-completion.js` was trimmed: drop `ui1`/`ui2`, cut `apiLayer` down to
the 13 remaining files, then run waves 2 and 3 unchanged. Keep the thunk form so
`parallel()` stays a real barrier, and peak concurrency at or below 5.

One agent left a scratch `frontend/tsconfig.uicheck.json` behind (it typechecked its own 14
files in isolation while siblings were still writing). Removed. Worth a glance for similar
leftovers after any killed run — the cleanup step is the one that does not happen.

---

## Notes carried forward from completed agents

- `make seed` runs `python -m app.scripts.seed` — **`backend/app/scripts/seed.py` must still
  be created**, and must be idempotent (`make demo` chains build → up → migrate → seed).
- `GET /health` must **not** require a DB round-trip; it is the container healthcheck, and
  `worker`/`beat` depend on `api: service_healthy`. Put component probes in `/health/ready`.
- `/metrics` mounts at the **root**, not under `/api/v1` (Prometheus scrapes `api:8000/metrics`).
- nginx disables buffering only for `^/api/(v[0-9]+/)?jobs/<id>/events`; keep that SSE path
  stable and send a heartbeat at least every ~60s.
- Compose service names are `api, worker, beat, postgres, redis, qdrant, web` — the Makefile's
  `WEB_SVC` was `frontend` and has been corrected to `web`.
- semgrep and pip-audit are installed into **isolated virtualenvs** at `/opt/tools/*` in the
  Dockerfile, because semgrep needs PyJWT 2.13 while the API pins 2.10.1. Do not move them
  into `requirements.txt`.
- The analyzer's graph edge direction is **dependent → dependency**, so "what breaks if I
  change X" is a traversal of X's *predecessors*. Node ids are `"path::qualified_name"` and
  `"file::path"`.

---

## Quick commands

```bash
# infra
docker compose up -d postgres redis qdrant
docker compose ps

# analyzer tests (Python 3.11 venv)
cd analyzer && ../.venv/Scripts/python.exe -m pytest -q

# schema smoke test
cd backend && DATABASE_URL='postgresql+psycopg://codelens:codelens@localhost:55432/codelens' \
  SECRET_KEY=dev-secret-key-please-change-000000 \
  ../.venv/Scripts/python.exe -c "from app.core.db import engine; from app.models import Base; Base.metadata.create_all(engine); print('ok')"
```
