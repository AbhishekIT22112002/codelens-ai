# CodeLens AI — Build Status / Handoff

**Last updated:** 2026-08-26 (session 4 — frontend done, Python gates fixed; CI/terraform/README in flight)
**Read this first** when resuming. Then read `build-contract.md` — it is the normative spec
that every agent codes against.

---

## TL;DR — where we are

**Everything except CI, Terraform and the README is built and verified.** The analyzer
engine, the whole backend, and the whole frontend are done, and every gate has been run by
hand rather than taken from an agent's report. `06-ci-terraform-readme.js` is the last
workflow, and it is running or done — check `.github/`, `infrastructure/terraform/` and
`README.md` before assuming otherwise.

The one thing left after that is a final read-through: nothing is known to be broken.

| Area | State |
|---|---|
| Build contract + 17 ADRs | ✅ Done |
| Docs (architecture, database, api, security, operations, github-app) | ✅ Done |
| Root scaffolding, docker-compose, Dockerfiles, nginx, Prometheus/Grafana | ✅ Done |
| `backend/app/core` (config, db, security, logging, errors, celery, metrics, rate limit) | ✅ Done |
| `backend/app/models` — 19 tables | ✅ Done, **verified against live PostgreSQL** |
| `backend/app/schemas` — **76** exports | ✅ Done |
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
| `backend/alembic` migrations | ✅ `0001_initial` — re-verified 2026-08-26: upgrade→downgrade→upgrade round-trips (20→1→20 tables), and `--autogenerate` produces an empty diff, so it matches the models exactly |
| `frontend/src` design system — 27 primitives | ✅ Done, typecheck + 15 tests green |
| `frontend/src` API layer | ✅ All 15 — the 13 missing files landed in `fb7f15c` |
| `frontend/src` shell, routing, hooks, all features | ✅ Done — 119 files, **147 tests**, typecheck + eslint + production build all green (`bf6b6bc`) |
| CI, terraform, README | 🟡 `06-ci-terraform-readme.js` written (`aec273d`) and launched — verify its output |
| Analyzer lint/format debt | ✅ Cleared in `1dae35d` — re-verified: `ruff check` passes, 57 files formatted |
| **`make lint` / `make typecheck` across all 4 packages** | ✅ Green as of 2026-08-26 — both were red for ml/ and analyzer/; see "The gates nobody had run" |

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
  **50** names, `app.schemas` exports **76**, `app.core.config.settings` loads. (The 46/73
  figures carried in two earlier handoffs had drifted — re-measure rather than quote.)
- **The app actually boots and serves** (first checked 2026-08-26; nothing had verified this
  before). `uvicorn app.main:app` with `PYTHONPATH=<root>/analyzer`:
  `/health` 200 with no DB round-trip; `/metrics` 200 at the **root**; `/openapi.json`
  **39 paths, 73 schemas, 42 operations, 0 duplicate operationIds**; startup logs
  `route_count: 93`. `/health/ready` returns 200 `"degraded"` — which is *correct*: postgres,
  redis, analyzer (`codelens_analyzer 0.1.0`) and the mock llm all ok, qdrant degraded but
  `required: false` with an accurate explanation. That is contract section 15 working.
  The config log redacts `secret_key` and the database password rather than printing them.
- **`docs/openapi.json` is byte-identical to what the live app serves** — compared field for
  field on 2026-08-26, so the frontend typed against an accurate contract. Regenerate and
  re-diff it after any route or schema change.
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

## Analyzer — complete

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

### Lint and format debt — cleared

The 39 `ruff check` errors and 20 unformatted files recorded here after session 2 were
fixed in `1dae35d`. **Re-verified independently on 2026-08-26**, not inherited from the
commit message:

```
cd analyzer && ../.venv/Scripts/python.exe -m ruff check .      → All checks passed!
cd analyzer && ../.venv/Scripts/python.exe -m ruff format --check .  → 57 files already formatted
```

This mattered because the planned CI job runs both gates, so it would have been red on its
first run. It is not. The remaining analyzer debt is test coverage, below.

Missing test modules — the suite covers languages, the Python parser, the JS/TS parser,
endpoints and security limits, but there is still **no** `test_resolver`, `test_graph`,
`test_metrics`, `test_tests_extractor`, `test_diff`, `test_static_analysis` or
`test_api_facade`. The engine is exercised indirectly through the facade tests, so this is
coverage debt rather than a correctness gap.

---

## Resume plan

Run these in order. Each script is self-contained and re-reads the contract.

```
1. Analyzer                 DONE  1efc568, lint cleared in 1dae35d
2. Backend services         DONE  03-backend-services.js + 03b-backend-completion.js (27f640b)
3. API layer + alembic      DONE  04-api-layer.js -> 4b9f0f1  (alembic + seed.py are in here)
4. Frontend                 DONE  05-frontend.js stopped mid-wave-1; finished by
                                  05b-frontend-completion.js (38018ed) -> fb7f15c, bf6b6bc
5. CI, terraform, README    06-ci-terraform-readme.js (aec273d) — LAUNCHED, verify its output
6. Verification & repair pass   — largely done as it went; see below
```

**Do not re-run 02, 03, 04 or 05.** Each would overwrite finished work. `05b` is safe to
re-read as the worked example of trimming a killed script, alongside `03b`.

### Step 6 — what has already been verified

Rather than a single pass at the end, each gate was run as the work landed. As of
2026-08-26 every one of these was executed by hand, not reported by an agent:

| Gate | Result |
|---|---|
| `backend` pytest | 463 passed |
| `analyzer` pytest | 205 passed, 6 skipped |
| `ml` pytest | 48 passed |
| `frontend` vitest | **147 passed** across 8 files |
| `ruff check` × 3 packages | clean |
| `ruff format --check` × 3 | clean — 145 / 57 / 10 files |
| `mypy` × 3 packages | clean — 130 / 50 / 8 files |
| `npm run typecheck` | clean on both tsconfigs |
| `npm run lint` | 0 errors (4 pre-existing warnings, see below) |
| `npm run build` | succeeds in ~52s, correctly code-split |
| alembic up/down/up | round-trips 20 -> 1 -> 20 tables |
| alembic `--autogenerate` | empty diff, so the migration matches the models |

What is left for a final pass is a **read-through**, not a repair: nothing is known to be
broken.

## The gates nobody had run

`make lint` and `make typecheck` cover four packages. Before 2026-08-26 only the backend
half had ever been executed, and **both gates were red** — which would have made CI fail on
its first run. Fixed in `a87d319` and `60d0786`; the detail is in those commit messages, but
the transferable lessons:

1. **`analyzer/` had no `[tool.mypy]` section at all**, so mypy ran under bare defaults and
   reported 18 errors. Half were configuration artefacts — networkx ships no stubs, and the
   process-tree kill helpers branch on `os.name`, which mypy cannot narrow the way it
   narrows `sys.platform`, so a Windows run flags POSIX calls that are unreachable there.
   The config now pins `platform = "linux"`, the deployment target, so local and CI agree.
2. **Nine were real type errors**, including a signature that contradicted its own
   docstring and a guard on the wrong variable. A package with no type-checker config is
   not a package that type-checks.
3. **ml/'s ruff debt was config drift, not code debt.** backend/ deliberately ignores
   UP038; ml/ did not, so 8 of its 11 errors were a pattern the project had already decided
   to keep. Before "fixing" lint findings in one package, diff its config against its
   siblings.
4. **`ruff format --check` is a separate gate from `ruff check`, and `make lint` only runs
   the latter.** That gap is exactly why ml/ carried 5 unformatted files nobody saw. CI runs
   both.
5. **ml/ declared `requires-python = ">=3.12"`** while the contract requires 3.11, so
   `pip install -e ml` — which `make install` runs — failed outright on the mandated
   interpreter. All three packages now pin the 3.11 floor in `requires-python`, ruff's
   `target-version` and mypy's `python_version`, so 3.12-only syntax is rejected locally
   instead of in CI.

### The 4 frontend eslint warnings are deliberate

`npm run lint` is `eslint .` with no `--max-warnings`, so it exits 0. The four
`react-refresh/only-export-components` warnings are in `sheet.tsx`, `tabs.tsx` and
`toast.tsx`, which export a variants helper beside the component — the shadcn idiom. **Do
not add `--max-warnings 0`**: it would turn CI red over a style nobody has agreed to
enforce.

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

## Frontend — complete and verified

`05-frontend.js` was **stopped deliberately** part-way through wave 1. Its three agents all
started and none recorded a result, so nothing they wrote was self-verified by its author.
Two of them had in fact finished (all 27 UI primitives); `api-layer` had written only 2 of
its 15 files.

The recovery was the same shape as `03b`: **check what the killed agents actually left on
disk, verify it yourself, then run only what never started.**
`05b-frontend-completion.js` (`38018ed`) dropped both UI agents, cut `api-layer` to its 13
remaining files and told it to read the two that had landed rather than regenerate them,
and ran waves 2 and 3 byte-identical. 9 agents, 0 errors, ~2h, peak concurrency 3.

Delivered: **119 assigned files, all of them.** A set-difference of assigned against on-disk
is empty, and the only files on disk it does not cover are the pre-existing primitives, the
`lib/` helpers, `types/index.ts` and `api/endpoints.ts`.

| Gate | Result |
|---|---|
| `npm run typecheck` | clean on `tsconfig.app.json` and `tsconfig.node.json` |
| `npm run lint` | 0 errors, 4 pre-existing warnings |
| `npm run test` | **147 passed** across 8 files |
| `npm run build` | succeeds in ~52s |

**`npm run build` exiting 0 does not mean the bundle runs**, and taking it as proof was a
mistake made here once already — see "The bundle that passed every gate and could not
boot" below. `npm run verify` now chains all five checks including
`npm run check:boot`, which is the only one that evaluates the built entry.

Initial JS payload after the chunking fix: `index` 329 kB + `vendor` 809 kB +
`vendor-charts` 255 kB + `vendor-graph` 124 kB ≈ **1.52 MB raw, ~405 kB gzipped**. Monaco
(4.4 MB) is genuinely lazy and `ArchitecturePage`, `CodeExplorerPage`, `AssistantPage` and
`ImpactGraphPreview` each get their own chunk. Recharts is still eager because
`RepositoryPage` is not a lazy route and renders the trend chart — a deliberate trade, not
an oversight, but the obvious next win if the initial payload matters.

### The bundle that passed every gate and could not boot

Reported by the user on 2026-08-26: the dashboard sat on "Loading CodeLens AI…" forever.
`npm run lint`, `npm run typecheck`, `npm run test` (147 passing) and `npm run build` were
**all green** on that exact tree. None of them loads the built bundle, so none of them
could see it.

`main.tsx` removes the `#app-boot` placeholder before rendering, so the placeholder still
being visible meant module evaluation threw before that line. It did:

    TypeError: Cannot read properties of undefined (reading 'forwardRef')
        at createSlot (vendor-radix-*.js)

`manualChunks` in `vite.config.ts` had split React, Radix and the catch-all into a
**three-way cycle between chunks**:

    vendor-react -> vendor       (react-router imports @remix-run/router)
    vendor       -> vendor-radix (cmdk imports @radix-ui/react-dialog)
    vendor-radix -> vendor-react (every primitive imports React)

ES modules in a cycle are entered before their imports finish initialising, so whichever
chunk evaluated first saw `React` as `undefined`. Rollup does not warn about circular
*chunk* imports and `vite build` exits 0. Fixed by collapsing that interdependent set into
one `vendor` chunk — a chunk cannot cycle with itself — which costs nothing because the
entry eagerly imported all of them anyway.

**A second, separate bug surfaced while fixing the first.** The entry was statically
importing `vendor-monaco`, so all **4.4 MB of Monaco was in the initial payload** despite
`CodeExplorerPage` being correctly lazy. Cause: Vite's `__vitePreload` helper is a *virtual*
module with no `node_modules/` path, so `packageNameFromId` returned `undefined`, and Rollup
was free to place it — it put the helper inside `vendor-monaco`. The entry calls that helper
for each lazy route, so it had to import the chunk to reach it. Pinning the helper to
`vendor` cut the initial payload from ~5.97 MB to ~1.52 MB.

**The lesson, and the guard.** A build that compiles is not a build that runs, and every
gate this project had tested the source rather than the artifact.
`frontend/scripts/check-bundle-boots.mjs` now evaluates the real built entry under jsdom and
fails unless the app mounts. It runs in `npm run verify` and as a required CI step, and it
takes an optional dist path so the artifact pulled out of the web image with `docker cp`
— which bakes a different `VITE_API_URL` and so is not byte-identical — can be checked too.
Both the container's bundle and a local build pass it.

### Worth knowing about what was built

- **`components/common/Markdown.tsx` is the trust boundary for model output.** It renders
  `AssistantResponse.answer`, `Message.content`, `PRAnalysis.summary_markdown` and
  `Finding.explanation`, any of which may quote an untrusted pull request. It never uses
  `dangerouslySetInnerHTML` — both matches in the tree are comments saying so — and builds
  React elements instead, so raw HTML renders as literal text. It also allowlists link
  schemes, rejecting `javascript:`, `data:` and entity-encoded variants
  (`&#106;avascript:`) and showing the reason in a `title` rather than hiding the link. If
  you touch this file, keep those properties and keep its tests.
- **`api/client.ts` exports `AUTH_STORAGE_KEY` (`"codelens-auth"`) and the persisted
  envelope shape on purpose.** The request interceptor reads the bearer token straight out
  of localStorage rather than importing the Zustand store, because importing it would be a
  circular import. That makes the key and the shape a contract between `client.ts` and
  `stores/authStore.ts` — do not rename either side alone.
- `JOB_STREAM_STALL_TIMEOUT_MS` is 75s, just above the server's ~60s SSE heartbeat, so a
  dropped connection is distinguishable from a quiet job.
- The 15 hardcoded hex colours in `lib/constants.ts` are GitHub linguist **language**
  colours. They are identity, not theme — a developer recognises Python by that specific
  blue — so they are deliberately exempt from the no-hardcoded-colour rule.
- No TODOs, no placeholders, and no `any` in the whole of `frontend/src`.

### Line endings in the working copy

Some agents wrote CRLF files directly. `.gitattributes` has `* text=auto eol=lf`, so the
**index is pure LF** (verified: 0 CR bytes in every committed blob) and a fresh clone gets
LF. But ~19 frontend files plus the 20 ADRs and `.env.example`, which predate this session,
still hold CRLF in this working copy, and `git checkout-index -f -a` will not rewrite them
because git's stat cache considers them current. This affects nothing — `git status` is
clean, the Python formatters pass, and the frontend has no format gate — so it was left
alone rather than churned. Do not read it as a bug.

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
