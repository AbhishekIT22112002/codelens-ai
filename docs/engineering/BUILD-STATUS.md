# CodeLens AI — Build Status / Handoff

**Last updated:** 2026-08-25 (session 2, paused mid-workflow-03)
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
| `backend/app/repositories` — 19 modules | ✅ Done, imports clean, ruff clean |
| `backend/app/services` — github / risk / ai / ml | 🟡 Written, `github` unverified — see below |
| `backend/app/services` — ai/rag, orchestrator | ❌ Not started |
| `backend/app/workers` | ❌ Not started |
| `backend/app/api` | ❌ Not started |
| `backend/alembic` migrations | ❌ Not started |
| `frontend/src` app code | ❌ Not started (7 scaffold files only) |
| Backend tests, CI, terraform, README, seed script | ❌ Not started |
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

## Resuming workflow 03

The run was killed when the Claude Code process restarted, **not** by a failure. What is on
disk is committed in `fd548f6` and verified: every package imports and `ruff check` is clean.

Agent-by-agent state:

| Agent | Result recorded? | Files on disk | Action on resume |
|---|---|---|---|
| `data-access` | yes | 19 repos | skip — done |
| `risk-engine` | yes | `services/risk` + `services/ml` | skip — done |
| `ai-providers` | yes | `services/ai` | skip — done |
| `github-service` | **no** — killed mid-self-verification | `services/github`, 8 files | re-verify, do not rewrite blind |
| `ai-rag` | never started | — | run |
| `analysis-orchestrator` | never started | — | run |
| `workers` | never started | — | run |

**`resumeFromRunId` is same-session only, so it is useless from a new session.** Run ID
`wf_4519cc16-d5d` only works if the process that launched it is still alive. From a fresh
session, do NOT re-run `03-backend-services.js` as-is — it would rewrite the four finished
areas. Instead trim it to:

  * one agent that *verifies* `services/github` against contract sections 5-7 and fixes what
    it finds (the files are complete-looking but never passed their own check), and
  * the existing wave 2 — `aiRag`, `analysisSvc`, `workers` — unchanged.

Keep the thunk form (`const x = () => agent(...)`) so `parallel()` stays a real barrier, and
keep peak concurrency at 5 or below.



Steps 2 and 3 are ordered that way because the API layer imports the services; step 4 is
independent of both and could run at any point after the contract is fixed.

Invoke with `Workflow({scriptPath: "<abs path to the .js>"})`.

**Step 1 is done — do not re-run `02-analyzer-engine.js`.** It would overwrite finished
work. It is kept only for reference, and still carries the eager-agent bug described below.

**The eager-agent bug, for any script you write next:** `const x = agent(...)` **starts the
agent immediately**, so a later `parallel([x, y, z])` is not a barrier and every agent runs
at once. Write `const x = () => agent(...)` and pass the thunks. Scripts 03, 04 and 05 are
already correct; `02-analyzer-engine.js` is not.

**Agent concurrency: maximum 5** (user instruction). Scripts 03 and 05 are already shaped as
waves of 3/2/3/3.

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
