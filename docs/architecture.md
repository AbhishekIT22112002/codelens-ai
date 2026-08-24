# CodeLens AI — Architecture

CodeLens is a GitHub App that reads a repository's structure and automatically reviews pull
requests for breaking changes, dependency risk, security issues and missing tests.

The one-sentence version of the design:

> **Deterministic intelligence first, AI second.** A dependency graph built from real syntax
> trees decides *what is true*; the language model only decides *how to explain it*.

That ordering is the whole architecture. Everything below follows from it.

---

## 1. The problem being solved

A reviewer looking at a diff can see what changed. They cannot see:

- which modules call the function that changed,
- which HTTP endpoints sit downstream of it,
- which tests exercise it,
- whether this file has a history of breaking,
- whether the change alters a signature that other code depends on.

Answering those requires a model of the *whole repository*, not the diff. CodeLens maintains
that model and consults it on every pull request.

---

## 2. System overview

```mermaid
flowchart TB
    GH[GitHub] -->|webhook: pull_request.*| API
    API[FastAPI gateway] -->|verify sig, dedupe, enqueue| REDIS[(Redis)]
    API --> PG[(PostgreSQL)]
    REDIS --> W[Celery workers]

    subgraph Engine["codelens_analyzer (pure Python, no framework)"]
        TS[Tree-sitter parsers] --> SYM[Symbol extraction]
        SYM --> RES[Import + call resolution]
        RES --> GRAPH[Dependency graph]
        GIT[Git diff + history] --> GRAPH
        SA[Ruff / mypy / Semgrep / ESLint / audits]
    end

    W --> Engine
    W --> PG
    W --> QD[(Qdrant)]

    Engine --> SIG[AnalysisSignals]
    SIG --> RISK[Risk engine + rules]
    RISK --> EV[Evidence bundle]
    QD --> EV
    EV --> LLM[LLM: explain + prioritise]
    LLM --> FILTER[Finding filter]
    RISK --> FILTER
    FILTER -->|only high-confidence| GH2[GitHub check run + review]
    FILTER --> PG

    PG --> WEB[React dashboard]
```

The **GitHub pull request is the primary interface**. The dashboard is the secondary surface
for deeper investigation: the architecture graph, the code explorer, impact analysis and the
repository-aware assistant.

---

## 3. Components

| Component | Package | Responsibility |
|---|---|---|
| API gateway | `backend/app/api` | HTTP, auth, tenant scoping, webhook intake, SSE progress |
| Data access | `backend/app/repositories` | All SQL, including the recursive graph traversal |
| Domain services | `backend/app/services` | GitHub, analysis orchestration, risk, AI |
| Workers | `backend/app/workers` | Celery tasks, locking, idempotency, retries |
| Analysis engine | `analyzer/codelens_analyzer` | Parsing, resolution, graph, git, metrics, static analysis |
| ML | `ml/codelens_ml` | Defect-probability model (optional, additive) |
| Dashboard | `frontend/src` | React + TypeScript UI |

The analysis engine is an **independently installable package with no dependency on the web
application** (`ADR-0002`). It knows nothing about FastAPI, SQLAlchemy or HTTP. That boundary
is what would let a CLI or a VS Code extension reuse it unchanged, and it is enforced by the
engine's own tests, which run with the backend absent.

---

## 4. The analysis engine

### 4.1 Parsing

Tree-sitter, with one `LanguageParser` per language (Python, JavaScript, TypeScript, TSX)
normalising into a single `ParsedFile` model (`ADR-0004`). Tree-sitter is chosen because it:

- produces a usable tree for **syntactically broken files** — PR branches are often mid-refactor;
- needs **no project setup**, so we never install the analysed repository's dependencies
  (which is also a security property, `ADR-0013`);
- gives **byte-accurate spans**, which become GitHub comment positions and editor jumps.

The cost is that we get a *syntactic*, not semantic, view. There is no type checker, so call
resolution is heuristic — and that is handled explicitly, next.

### 4.2 Resolution and confidence

Turning the text `svc.calculate(x)` into an edge to `DraftService.calculate` is the hardest
correctness problem in the system. The resolver tries an ordered list of strategies and
**every edge carries the confidence of the strategy that produced it**:

| Strategy | Confidence | Basis |
|---|---|---|
| `same_file` | 1.00 | The symbol is defined in this file, in scope |
| `import_alias` | 0.95 | The name was imported from a file we resolved, which exports it |
| self/`this` method | 0.90 | Enclosing class (or a repo-local base class) defines it |
| module attribute | 0.85 | Receiver matches an imported module alias |
| instantiation | 0.80 | Callee is a known class name |
| inferred receiver | 0.75 | Intra-file `svc = UserService()` then `svc.method()` |
| `unique_name` | 0.60 | Exactly one symbol with that name exists repo-wide |
| ambiguous | — | Several candidates: recorded unresolved, with the name kept |

Unresolved references are **never dropped**. They are stored with `target_symbol_id = NULL`
and `target_name` set, so the graph is honest about what it does not know, and the overall
resolution rate is logged as a quality metric.

This is why findings can say "3 of 4 callers were updated" rather than "this might break
things".

### 4.3 The dependency graph

Nodes are symbols and files, addressed by a stable id used all the way to the browser:

```
services/draft.py::DraftService.calculate     # symbol
file::services/draft.py                        # file
```

**Edge direction is the load-bearing convention:** an edge runs **from the dependent to the
dependency** (caller → callee, importer → imported, subclass → superclass). Therefore:

- *"What breaks if I change X?"* → traverse **predecessors** of X (reverse).
- *"What does X rely on?"* → traverse **successors**.

Relationship types: `IMPORTS, CALLS, EXTENDS, IMPLEMENTS, DEFINES, EXPOSES, USES, TESTS`.

### 4.4 Storage

The graph lives in PostgreSQL as a `relationships` table and is traversed with a
`WITH RECURSIVE` CTE (`ADR-0003`). Neo4j was rejected — not because it is worse at graphs, but
because the graph is meaningless without the relational context around it (repository,
version, file, PR, finding), and a second datastore would mean dual-write consistency for no
correctness gain at this scale. Traversals are bounded (depth 5, 2000 nodes) by default,
which the product wants anyway: a blast radius of 50,000 nodes is not a useful answer.

---

## 5. The pull-request pipeline

```
webhook → verify HMAC → dedupe delivery → upsert PR → get_or_create_job → 200 OK
                                                              │
                                                     enqueue after commit
                                                              ▼
  CLONING → DIFFING → PARSING → GRAPH_BUILDING → STATIC_ANALYSIS
          → RISK_ANALYSIS → AI_REASONING → PUBLISHING → COMPLETED
```

The webhook handler does no analysis. It returns in milliseconds and hands off to Celery
(`ADR-0006`). Note the ordering rule: the job row is **committed before** the task is
enqueued, so a worker can never pick up a job that does not yet exist.

### 5.1 Incremental analysis

Each repository keeps an indexed **baseline** version of its default branch. A PR analysis
re-parses **only the changed files** and splices them into the baseline graph (`ADR-0016`):

```
Bad:   PR changes 4 files → re-analyse 500,000 lines
Good:  merge-base diff → changed files → re-parse those → reuse the rest of the graph
```

Cost scales with the diff, not the repository — while impact analysis still sees the whole
codebase, which is exactly what makes the caller analysis possible.

Diffs are computed against `merge_base(base, head)`, matching what GitHub displays. Diffing
against the raw base tip produces phantom changes whenever the base branch has advanced.

### 5.2 From diff to signals

`classify_change(old, new)` compares each symbol's old and new form and classifies it as
added / removed / **signature_changed** / body_changed / moved. A change is *breaking* when an
exported symbol is removed, a required parameter is added, a parameter is removed or
reordered, the return type changes, or a public symbol becomes private.

Body comparison uses a **fingerprint** — the body with comments stripped, string contents
blanked and whitespace collapsed — so reformatting and message edits are not mistaken for
logic changes.

All of this collapses into one dataclass, `AnalysisSignals`, which is the *only* input to the
risk engine. Keeping that boundary pure makes the scoring trivially testable.

### 5.3 Risk scoring

Six weighted components, configurable per organisation:

| Component | Weight | Signal |
|---|---:|---|
| Dependency impact | 25% | direct/indirect dependents, APIs affected, blast radius, fan-in, cycles |
| Complexity | 20% | max/avg cyclomatic complexity of changed symbols, and its *delta* |
| Change size | 15% | lines added/removed, files, symbols |
| Historical churn | 15% | churn and hotspot score of touched files |
| Test coverage | 15% | inverted — related tests, tests changed, untested changed symbols |
| Security | 10% | severity-weighted tool findings, vulnerable dependencies |

Components use **log-scaled saturation** rather than linear ratios, so one enormous PR does
not flatten the scale. Bands: `0–30 LOW · 31–60 MEDIUM · 61–80 HIGH · 81–100 CRITICAL`.

Two guard rails keep the score explainable:

- A breaking signature change with un-updated callers sets a **floor** of HIGH.
- When the ML model is present, it blends at 30% but may never move the final score by more
  than 20 points from the deterministic value.

### 5.4 Where the LLM sits

The model receives an **evidence bundle**, never raw hope: changed signatures, resolved
callers with `file:line`, existing tests, tool findings on changed lines, churn. It returns
**structured JSON against a schema**, and every finding is validated back against that
bundle — the referenced file must be one the PR touched, the line must fall in a changed
range, and each evidence string must correspond to something real. Findings that fail are
dropped, not repaired (`ADR-0008`).

Because the facts come from the parser, citations are exact and hallucinated callers are
structurally impossible.

### 5.5 The finding filter

Nothing reaches GitHub without passing, in order (`ADR-0009`):

1. confidence gate (default 0.70)
2. evidence validation
3. changed-line scope (±3 lines of context)
4. deduplication by `dedupe_key`
5. severity gate (default `medium`)
6. cap at 15 inline comments, ranked by severity × confidence

Everything filtered out is **persisted with `status = SUPPRESSED` and a reason**, and shown in
the dashboard. That is deliberate: it is the only way to measure precision instead of guessing
at it, and it is why the bot stays worth listening to.

---

## 6. Retrieval and the assistant

Semantic retrieval is **hybrid** (`ADR-0010`): exact symbol lookup, vector search over Qdrant,
and graph expansion of the top hits, fused with reciprocal rank fusion. Pure vector search
fails on two things this product needs constantly — exact identifiers, and neighbours that are
relevant *structurally* rather than textually.

Every Qdrant payload carries `organization_id`, `repository_id` and `repository_version_id`,
and every search filters on them in code, not by caller convention.

---

## 7. Reliability

| Concern | Mechanism |
|---|---|
| Duplicate webhooks | `delivery_id` uniqueness + `idempotency_key` = SHA-256(job type, repo, head SHA, base SHA) |
| Two workers, one PR | Redis `SET NX PX` lock with an owner token and Lua compare-and-delete release |
| Worker crash | `acks_late` + `reject_on_worker_lost`; `reap_stale_jobs` re-queues past lock expiry |
| Transient failure | Exponential backoff with jitter, 3 attempts, then `DEAD_LETTER` — never infinite retry |
| Hung analysis | Celery soft/hard time limits; per-subprocess timeouts with process-group kill |
| Partial failure | Non-essential stages (static analysis, AI, publishing) record the error and continue; only clone/diff/impact failures fail the job |

Every exception is classified as `TransientError` (retry) or `PermanentError` (dead-letter);
that classification is what drives the retry policy rather than blanket retries.

---

## 8. Security

The system clones untrusted repositories into shared workers, so the central rule is
absolute: **CodeLens parses code, it never executes it** (`ADR-0013`).

- No `npm install`, no `pip install`, no build scripts, no imports of analysed code.
- Git hooks disabled on clone; subprocesses run with no shell, a stripped environment, and a
  hard timeout.
- `SafeWalk` refuses to follow symlinks and asserts every resolved path stays under the clone
  root — defeating path traversal and symlink escape.
- Repository size, file size, file count and path depth are capped (archive-bomb protection).
- GitHub tokens are short-lived installation tokens (`ADR-0012`), scrubbed from every log line
  and error message.
- Secret patterns are redacted from anything sent to an LLM.
- Tenant isolation is structural: handlers resolve `repository_id` through the caller's
  organisation and return **404, not 403**, for a foreign id, so ids cannot be probed
  (`ADR-0014`).

---

## 9. Observability

Prometheus metrics cover the things that actually degrade: `analysis_duration`,
`queue_latency`, `jobs_in_flight`, `worker_failures`, `parse_errors` by language,
`llm_latency`, `llm_tokens`, `llm_cost`, `findings_emitted` by severity. Logs are structured
(structlog) and correlated by `job_id` / `request_id`. OpenTelemetry is wired but optional and
no-ops cleanly when the packages are absent.

Two of these are product metrics, not ops metrics: **LLM cost per PR** and the ratio of
published to suppressed findings.

---

## 10. Running with nothing configured

The whole stack runs end-to-end with no API keys at all. `LLM_PROVIDER=mock` synthesises
structured findings from the same evidence bundle a real model would get;
`EMBEDDING_PROVIDER=hash` gives deterministic offline embeddings; a missing Qdrant degrades
retrieval to symbol search; missing linters are reported as skipped; a missing ML model simply
leaves the deterministic score alone (`ADR-0011`).

For a real model with no API key, `LLM_PROVIDER=ollama` runs a local `qwen2.5-coder` in a
profile-gated container. For hosted deployments, `LLM_PROVIDER=gemini` (or `openai`) is a pure
configuration change — as is swapping the containers for managed PostgreSQL, Redis Cloud and
Qdrant Cloud. No hostname or credential is hardcoded anywhere in the application
(see build-contract §13.1).

---

## 11. Deliberate non-goals

No autonomous code modification, no custom LLM, no IDE replacement, no Kubernetes, no
twenty-language support, no graph database, no real-time collaborative editing. The objective
is depth in a few places that matter — parsing, the graph, impact, risk, and the production
engineering around them — rather than breadth.

---

## Further reading

- [`decisions/`](decisions/) — 16 ADRs covering every choice above
- [`database.md`](database.md) — schema and the recursive traversal query
- [`api.md`](api.md) — endpoint reference
- [`security.md`](security.md) — threat model and controls
- [`operations.md`](operations.md) — local vs hosted configuration, runbooks
- [`github-app.md`](github-app.md) — creating and installing the GitHub App
- [`engineering/build-contract.md`](engineering/build-contract.md) — the normative module contract
