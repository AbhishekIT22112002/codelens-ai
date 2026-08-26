export const meta = {
  name: 'codelens-ci-terraform-readme',
  description: 'CodeLens AI: GitHub Actions CI, production Terraform, and the root README',
  whenToUse: 'Step 5 of the build resume plan. Run only after the frontend is complete, so CI lints real files and the README documents what actually exists.',
  phases: [
    { title: 'CI + infrastructure' },
    { title: 'README' },
  ],
}

const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'

// ---------------------------------------------------------------------------
// Every number and command in the preamble below was verified by running it on
// 2026-08-26, not copied from an earlier handoff. Two prior sessions recorded
// figures that turned out to be impossible, so agents are told to re-measure
// rather than quote.
//
// Peak concurrency 2 (user asked for a maximum of 5). Agents are thunks so each
// `parallel()` is a real barrier.
// ---------------------------------------------------------------------------

const PREAMBLE = `You are finishing the build of **CodeLens AI** — a GitHub App that analyses Pull Requests
for bugs, dependency risk and missing tests. The application code is **complete and green**;
what is missing is continuous integration, production infrastructure-as-code, and the
front-door README.

Repository root: ${ROOT}

BEFORE WRITING ANYTHING you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md — NORMATIVE. Section 0 (global conventions),
     section 1 (repository layout — it dictates where your files go), section 13 (services,
     ports, env) and **section 13.1 (environment portability)**, which is the whole basis of
     the production story.
  2. ${ROOT}/docs/engineering/BUILD-STATUS.md — the verified state of every component.
  3. ${ROOT}/Makefile — the single source of truth for how this project is linted, typechecked
     and tested. CI must run these same gates, not reinvent them.
  4. ${ROOT}/docker-compose.yml and ${ROOT}/.env.example and ${ROOT}/.env.production.example.

## Verified facts — do NOT re-derive these, and do NOT contradict them

Each was checked by running it on 2026-08-26.

**Gates, and their real commands.** All four suites are green right now:

| Suite | Command | Result |
|---|---|---|
| backend | \`cd backend && pytest -q\` | **463 passed** |
| analyzer | \`cd analyzer && pytest -q\` | **205 passed, 6 skipped** |
| ml | \`cd ml && pytest -q\` | **48 passed** |
| frontend | \`cd frontend && npm run test -- --run\` | vitest — **count it yourself, it just grew** |

\`ruff check\` is clean on backend (app+tests), analyzer (codelens_analyzer+tests) and ml
(codelens_ml+tests). \`ruff format --check\` is clean on all three: 145 / 57 / 10 files.
\`mypy\` is clean on all three: 130 / 50 / 8 source files.

**\`ruff format --check\` is a SEPARATE gate from \`ruff check\`, and \`make lint\` only runs the
latter.** CI must run both. This is not pedantry: ml/ had 5 unformatted files that no gate
was catching precisely because of this gap.

**Python 3.11 in CI — not 3.12.** Contract section 0: the container runs \`python:3.12-slim\`
but all code must also run on 3.11 "because CI and local verification use 3.11". Every
package now declares \`requires-python = ">=3.11"\` and pins ruff \`target-version = "py311"\`
and mypy \`python_version = "3.11"\` to enforce that floor. Do not raise it.

**Node 22.** \`frontend/Dockerfile\` builds on \`node:22-alpine\`; \`package.json\` declares
\`engines.node >= 20.11.0\`. Use 22 so CI matches the image.

**The backend test suite needs PostgreSQL and NOTHING ELSE.** This was measured, not
assumed: 463 tests pass with \`REDIS_URL\` pointed at a dead port and \`QDRANT_URL\` empty.
\`backend/tests/conftest.py\` sets \`LLM_PROVIDER=mock\`, \`EMBEDDING_PROVIDER=hash\`,
\`QDRANT_URL=""\`, blank GitHub App credentials and \`OTEL_ENABLED=false\` itself, and only
\`setdefault\`s \`REDIS_URL\`. So CI needs exactly one service container:
\`postgres:16-alpine\`. **Do not add redis or qdrant services** — they would be dead weight
that slows every run.

**You MUST override \`CODELENS_TEST_DATABASE_URL\` in CI.** Its default is
\`postgresql+psycopg://codelens:codelens@localhost:55432/codelens_test\` — port **55432**,
which is a workaround for native PostgreSQL 15 and 18 owning 5432/5433 on the maintainer's
Windows machine. A CI runner has no such collision, so a service container on **5432** plus
an explicit \`CODELENS_TEST_DATABASE_URL\` is correct. Getting this wrong is a silent
connection failure, not an obvious error. conftest creates the \`codelens_test\` database
itself, so CI does not need to.

**\`analyzer\` and \`ml\` tests need no services at all.** \`backend/tests/conftest.py\` puts
\`analyzer/\` on \`sys.path\` itself, so pytest needs no PYTHONPATH — but a direct
\`uvicorn\` / \`alembic\` / \`python -m app...\` invocation does need
\`PYTHONPATH=${ROOT}/analyzer\`, or \`/health/ready\` reports the analyzer unavailable and
answers 503.

**semgrep and pip-audit are deliberately NOT in \`requirements.txt\`.** semgrep needs
PyJWT 2.13 while the API pins 2.10.1, so \`backend/Dockerfile\` installs them into isolated
virtualenvs at \`/opt/tools/*\`. If you add a security job, install them in their own step or
their own venv — never \`pip install semgrep\` alongside the API dependencies, and do not
move them into requirements.txt.

**The backend Docker build context is the repository ROOT**, with
\`dockerfile: backend/Dockerfile\`, so that \`analyzer/\` and \`ml/\` can be installed into the
image. A \`docker build backend/\` will fail.

**Optional compose services live behind profiles:** \`ollama\`, \`prometheus\`, \`grafana\`,
\`proxy\`. A production deployment simply never enables them. The default services are
\`api, worker, beat, postgres, redis, qdrant, web\`.

## Hard rules

- Write ONLY the files assigned to you. A sibling agent may be writing next to you.
- COMPLETE and WORKING. No TODOs, no placeholder values that would break on first run.
- Never invent a command, a filename, a make target, an env var or a test count. If you need
  one, read it out of the repository. If you cannot verify it, say so in your report rather
  than guessing.
- Never commit a secret, a real credential or a real account id. Placeholders only.

Return a plain-text list of the absolute paths you created, plus anything the next agent
needs to know.`

phase('CI + infrastructure')

const ci = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: continuous integration.

Create ONLY:
- ${ROOT}/.github/workflows/ci.yml
- ${ROOT}/.github/workflows/docker.yml
- ${ROOT}/.github/dependabot.yml
- ${ROOT}/.github/pull_request_template.md

\`ci.yml\` — runs on push to \`main\` and on every pull request. Cancel superseded runs with
a \`concurrency\` group keyed on the ref. Jobs:

1. \`python\` — one job, \`ubuntu-latest\`, **Python 3.11**, with a \`postgres:16-alpine\`
   service container (user/password/db \`codelens\`, a health check with
   \`pg_isready\`, port 5432). Steps: checkout; setup-python with \`cache: pip\`;
   install \`backend/requirements.txt\`, \`backend/requirements-dev.txt\`,
   \`backend/requirements-analysis.txt\` and \`pip install -e analyzer -e ml\`; then, as
   separate named steps so a failure is legible:
     ruff check (backend, analyzer, ml)
     ruff format --check (backend, analyzer, ml)
     mypy (backend/app, analyzer/codelens_analyzer, ml/codelens_ml)
     pytest backend, analyzer, ml
   Set \`CODELENS_TEST_DATABASE_URL\` to the service container on **5432** (see the verified
   facts) and \`SECRET_KEY\` to a throwaway value at the job level.

2. \`frontend\` — \`ubuntu-latest\`, **Node 22**, \`cache: npm\` keyed on
   \`frontend/package-lock.json\`. Use the scripts \`package.json\` already defines rather
   than open-coding the tools, so CI and a developer's local run cannot drift:
   \`npm ci\`, \`npm run lint\`, \`npm run typecheck\` (it already covers **both** tsconfigs),
   \`npm run test\` (already \`vitest run\`), \`npm run build\`. Upload the built \`dist/\` as an
   artifact.
   Note \`npm run lint\` is \`eslint .\` with no \`--max-warnings\`, so it exits 0 on warnings.
   There are currently 4, all \`react-refresh/only-export-components\` in shadcn-style
   primitives that export a variants helper beside the component — that is the idiom, not
   a defect. **Do not add \`--max-warnings 0\`**: it would turn CI red on day one over a
   stylistic rule nobody has agreed to enforce.

3. \`migrations\` — same Postgres service; runs \`alembic upgrade head\` then
   \`alembic downgrade base\` then \`alembic upgrade head\` again, proving the migrations are
   reversible. Needs \`PYTHONPATH\` including \`analyzer\` (see the verified facts).

4. \`security\` — \`pip-audit\` over the backend requirements and \`npm audit --audit-level=high\`
   for the frontend. Install pip-audit in its **own** step, isolated from the API
   dependencies. Mark this job \`continue-on-error: true\` — a newly published advisory
   should surface without blocking an unrelated PR — and say so in a comment so the choice
   is not mistaken for an oversight.

5. \`ci\` — a final gate job with \`needs: [python, frontend, migrations]\` that fails if any
   dependency failed, so branch protection has a single required check to point at.

Pin every action to a major version tag (\`actions/checkout@v4\`, \`actions/setup-python@v5\`,
\`actions/setup-node@v4\`, \`actions/upload-artifact@v4\`). Give each job a \`timeout-minutes\`.

\`docker.yml\` — builds both images on push to \`main\` and on tags, using buildx with GitHub
Actions layer caching. **The backend build context is the repository root** with
\`file: backend/Dockerfile\`; the frontend context is \`frontend/\`. Build only — do not push
anywhere, and do not reference a registry account that does not exist. Add a comment saying
what to uncomment to publish to GHCR.

\`dependabot.yml\` — weekly updates for pip (\`/backend\`), npm (\`/frontend\`),
github-actions (\`/\`) and docker. Group minor and patch updates so the noise is bearable.

\`pull_request_template.md\` — short and genuinely useful for this project: what changed, why,
which gates were run locally, and a reminder that \`make lint typecheck test\` must pass.

Before you report, re-read your own YAML and check the things CI most often gets wrong here:
the Postgres port, the Python version, both tsconfigs, and \`ruff format --check\` actually
being present.`, { label: 'ci', phase: 'CI + infrastructure' })

const terraform = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: production infrastructure-as-code.

Create ONLY files under ${ROOT}/infrastructure/terraform/ — the location the contract's
section 1 layout already reserves for it:
- main.tf, variables.tf, outputs.tf, versions.tf, terraform.tfvars.example, README.md
- modules/ as you see fit, if it genuinely clarifies rather than pads.

The design is dictated by **contract section 13.1**, which you must read first. The whole
point is that moving from local Docker to production is a **configuration-only** change:
the local compose stack runs PostgreSQL, Redis, Qdrant and Ollama as containers; production
runs the same application code against managed equivalents and a hosted LLM. Nothing in
Python or TypeScript may need to change.

So provision:
- a **managed PostgreSQL 16** instance, TLS required, and emit a
  \`postgresql+psycopg://…?sslmode=require\` URL;
- a **managed Redis**, TLS, emitting a \`rediss://…\` URL — the code must receive query
  parameters such as \`?ssl_cert_reqs=required\` intact, so do not strip or rebuild them;
- **Qdrant** reachable over \`https://\` with an API key;
- somewhere to run the \`api\`, \`worker\` and \`beat\` containers, with the api behind TLS;
- secret storage for \`SECRET_KEY\`, the GitHub App private key and webhook secret, and the
  LLM provider key;
- outputs that map **one-to-one onto the env vars in \`.env.production.example\`**. Read that
  file and make the mapping exact — that is what makes the swap configuration-only.

Choose ONE cloud provider and commit to it — a coherent single-provider stack beats three
half-written ones. State your choice and your reasoning in the module README. Do not invent
account ids, project names, regions or ARNs; everything environment-specific is a variable
with a placeholder in \`terraform.tfvars.example\`.

Pin the provider versions in \`versions.tf\` and require \`terraform >= 1.9\`. Use a remote
backend, but leave it commented with instructions — a first-time \`terraform init\` must not
fail against a bucket that does not exist.

The README must state plainly: what this provisions, roughly what it costs per month, what
you must set before \`terraform apply\`, and what is deliberately NOT here. \`ollama\`,
\`prometheus\`, \`grafana\` and \`proxy\` are local-only compose profiles and must NOT be
provisioned — say so, so their absence reads as a decision rather than an omission.

This code will not be applied against a real account during this build, so correctness is
judged on whether it is internally consistent, honestly documented, and faithful to section
13.1. Do not claim it has been validated.`, { label: 'terraform', phase: 'CI + infrastructure' })

phase('README')

const readme = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the root ${ROOT}/README.md — the only file. This is the front door for a
project that is now essentially complete, so it has to be accurate and it has to earn
attention in the first fifteen lines.

**You are running last, deliberately, so that you can describe what actually exists rather
than what was planned.** Two sibling agents have just written \`.github/workflows/\` and
\`infrastructure/terraform/\`. READ what they produced and document the real thing. Also read
the frontend that landed earlier — \`frontend/src/\` — so the feature list matches shipped
routes rather than the contract's wish list.

**Measure, do not quote.** Earlier handoffs in this project recorded test counts that could
not have been real. Every number you print must come from a command you ran in this session:
suite counts, route counts, module counts, table counts. If you cannot run something, leave
the number out rather than inheriting it. Read \`${ROOT}/docs/openapi.json\` for the API
surface. The figures in the preamble above are current as of this run — re-check any you
intend to print.

Cover, in roughly this order:
- What CodeLens is, in two or three sentences, and the framing that matters: **the GitHub PR
  is the primary interface; the dashboard is the secondary, deeper-investigation surface.**
- A quickstart that works. \`make demo\` chains build → up → migrate → seed; say what a
  reader ends up with and how to reach it. Mention \`make help\`.
- Architecture — a compact diagram (a fenced ASCII block is fine and renders everywhere) plus
  a short table of the services and what each is for. The analyzer engine deserves real
  explanation: tree-sitter parsing, the symbol graph, and the fact that **edges run
  dependent → dependency**, so "what breaks if I change X" is a traversal of X's
  *predecessors*. Node ids are \`"path::qualified_name"\` and \`"file::path"\`.
- How risk scoring works, and where the ML model fits versus the deterministic signals.
- The repository layout, one line per top-level directory.
- Development: the gates (\`make lint\`, \`make typecheck\`, \`make test\`) and the real local
  gotchas, which are worth a short, clearly-labelled subsection because they cost real hours:
    * \`POSTGRES_PORT=55432\`, because native PostgreSQL 15 and 18 own 5432/5433 on Windows and
      the container looks healthy while your client silently talks to the native server;
    * verify with **Python 3.11**, not 3.14 — tree-sitter has no 3.14 wheels;
    * in \`.env\`, an empty value's explanatory comment must go on the line **above**, because
      Compose reads \`VAR=   # note\` as the literal string \`# note\`.
- Configuration: point at \`.env.example\` and \`.env.production.example\` and explain the
  local-Docker-to-managed-services story from contract 13.1 in a few lines. Do not paste the
  whole env table — link to it.
- Deployment: what the Terraform actually provisions, per what your sibling wrote.
- Graceful degradation: contract section 15. With \`QDRANT_URL\` unset semantic search
  degrades to keyword mode rather than failing — that is a designed behaviour and it makes
  the project easy to run, so say so.
- Honest limitations. A README that admits what is thin is more credible than one that does
  not. Two that are already known and should be listed: the keyword search fallback matches
  single terms only, so a multi-word phrase returns nothing; and the analyzer has no
  dedicated test module for the resolver, graph, metrics or diff layers — they are covered
  only indirectly through the facade tests.

Style: technical, dense, no marketing voice, no emoji headers, no "🚀 Features". Working
relative links. GitHub-flavoured markdown. **The repository is private**, so a CI status
badge will not render for anyone who cannot see the repo — either omit badges or note that
they require access. Do not add a licence claim; no LICENSE file exists.`,
  { label: 'readme', phase: 'README' })

const w1 = await parallel([ci, terraform])
log('CI and Terraform done')
const w2 = await parallel([readme])

log('CI, infrastructure and README complete')
return {
  infra: w1.filter(Boolean).length,
  readme: w2.filter(Boolean).length,
}
