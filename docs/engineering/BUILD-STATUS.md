# CodeLens AI — Build Status / Handoff

**Last updated:** 2026-08-25 (end of session 1)
**Read this first** when resuming. Then read `build-contract.md` — it is the normative spec
that every agent codes against.

---

## TL;DR — where we are

The foundation, the docs and most of the code-intelligence engine are done and **verified
against real infrastructure**. The backend services, the API layer and the whole frontend are
not written yet. Three prepared workflow scripts are sitting in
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
| `analyzer/` engine | 🟡 **~80%** — 38 modules; list of gaps below |
| `backend/app/repositories`, `services`, `api`, `workers` | ❌ Not started |
| `backend/alembic` migrations | ❌ Not started |
| `frontend/src` app code | ❌ Not started (7 scaffold files only) |
| Backend tests, CI, terraform, README, seed script | ❌ Not started |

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
- **Analyzer test suite:** `122 passed, 6 skipped`.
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

## Analyzer gaps (the only partially-built area)

38 of ~48 modules exist. `analyzer/codelens_analyzer/` is **missing**:

- `git/history.py` — churn, co-change, author stats, commit features, defect density
- `static_analysis/__init__.py`, `ruff_tool.py`, `mypy_tool.py`, `semgrep_tool.py`,
  `eslint_tool.py`, `npm_audit_tool.py`, `pip_audit_tool.py`, `runner.py`
  (`base.py` and `normalizer.py` **do** exist)
- `api.py` — the `parse_source` / `parse_file` / `analyze_repository` / `analyze_changed`
  facade
- `__init__.py` still only re-exports `models` + `languages`; it needs the facade re-export
- Tests: `test_js_ts_parser`, `test_resolver`, `test_graph`, `test_metrics`,
  `test_endpoints`, `test_tests_extractor`, `test_diff`, `test_static_analysis`,
  `test_api_facade` (only `test_languages`, `test_python_parser`, `test_security_limits` exist)

Everything else — parsers (py/js/ts/tsx), extractors, resolver, graph, metrics, security,
embeddings/chunking, git/repo, git/diff — is written.

---

## Resume plan

Run these in order. Each script is self-contained and re-reads the contract.

```
1. Finish the analyzer      docs/engineering/workflows/02-analyzer-engine.js   (partial re-run)
2. Backend services         docs/engineering/workflows/03-backend-services.js  (never run)
3. Frontend                 docs/engineering/workflows/05-frontend.js          (never run)
4. API layer + alembic + tests   — workflow not written yet
5. CI, terraform, README, seed   — workflow not written yet
6. Verification & repair pass
```

Invoke with `Workflow({scriptPath: "<abs path to the .js>"})`.

**Important — two things to fix before re-running #1:**

- `02-analyzer-engine.js` still has the eager-agent bug: `const x = agent(...)` **starts the
  agent immediately**, so its `parallel()` "waves" are not barriers and all 9 agents ran at
  once. Convert each to `const x = () => agent(...)` and pass the thunks to `parallel()` —
  scripts 03 and 05 have already been fixed this way.
- Trim it to only the missing modules listed above, or it will rewrite finished work.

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
