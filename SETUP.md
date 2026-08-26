# CodeLens AI — Setup

Everything needed to run CodeLens, from an empty machine to a deployed stack: local
development, the credentials it needs and where to get each one, and production on AWS via
Terraform.

For what CodeLens *is* and what it does, see [`README.md`](README.md).

**Contents**

1. [Run it locally](#1-run-it-locally)
2. [Local gotchas that cost real time](#2-local-gotchas-that-cost-real-time)
3. [Credentials — what you need and where to get it](#3-credentials--what-you-need-and-where-to-get-it)
4. [Running a real LLM](#4-running-a-real-llm)
5. [Deploy to AWS with Terraform](#5-deploy-to-aws-with-terraform)
6. [Verifying a deployment](#6-verifying-a-deployment)
7. [Common commands](#7-common-commands)

---

## 1. Run it locally

**Prerequisites**

| Tool | Version | Notes |
|---|---|---|
| Docker + Compose v2 | any current | The only hard requirement for the containerised path |
| `make` | any | Not preinstalled on Windows — use Git Bash, WSL, or run the `docker compose` commands directly |
| Python | 3.11+ | Only for host-native development or running the test suites outside Docker |
| Node | 22+ | Only for host-native frontend work |

**One command**

```bash
make demo
```

That chains `build → up → migrate → seed`, and ends with a dashboard that has real data in
it: one organisation, two indexed repositories, three pull requests, one completed analysis
with findings across every severity, and an assistant conversation with citations.

When it finishes:

| | |
|---|---|
| Dashboard | http://localhost:5173 |
| API docs (Swagger) | http://localhost:8000/docs |
| OpenAPI document | http://localhost:8000/openapi.json |
| Health | http://localhost:8000/health · http://localhost:8000/health/ready |
| Metrics (Prometheus) | http://localhost:8000/metrics |

Seeded sign-in — both accounts, password `codelens-demo-1`:

- `admin@codelens.dev` — organisation owner
- `viewer@codelens.dev` — read-only member

**It boots with no credentials at all.** `LLM_PROVIDER=mock` and `EMBEDDING_PROVIDER=hash`
need no network and no keys, so everything in section 3 is optional until you want CodeLens
to analyse a *real* pull request.

**Step by step**, if you would rather not use `make`:

```bash
cp .env.example .env                       # `make up` does this for you if .env is missing
docker compose build
docker compose up -d                       # api, worker, beat, web, postgres, redis, qdrant
docker compose exec api alembic upgrade head
docker compose exec api python -m app.scripts.seed
docker compose ps                          # everything should be healthy
```

`docker compose down` stops it; named volumes survive. `make reset-db` is the destructive
reset.

### Optional services

These sit behind Compose **profiles**, so they never start unless asked:

```bash
docker compose --profile observability up -d   # Prometheus + Grafana
docker compose --profile ollama up -d          # local LLM (see section 4)
docker compose --profile proxy up -d           # nginx in front of api + web
```

---

## 2. Local gotchas that cost real time

Three things that look like bugs and are not.

**A native PostgreSQL will silently shadow the container.** If PostgreSQL is installed on
the host it owns ports 5432 and 5433. The container reports healthy while your client talks
to the *native* server and fails with `password authentication failed for user "codelens"`.
`.env` therefore ships `POSTGRES_PORT=55432`. Don't "fix" it back to 5432, and don't stop
the native service.

**In `.env`, a comment after an empty value becomes the value.** Compose reads

```dotenv
GITHUB_APP_ID=      # the App ID
```

as the literal string `# the App ID`. Put the comment on the line *above* an empty
variable. Non-empty values are fine — Compose strips a trailing comment there.

**Verify with Python 3.11, not the newest release you have.** tree-sitter does not publish
wheels for every version immediately, and the analyzer will not import without them. If you
run the suites on the host, use an interpreter you have confirmed has wheels available.

One more, if you are on Windows: the six analyzer tests that report as *skipped* are the
symlink-security suite, and they skip because creating a symlink needs developer mode
(`WinError 1314`). They run in CI on Linux. A skipped test is not a passing test — one of
those six was hiding a real bug. To exercise them locally, use a container:

```bash
docker run --rm -v "$(pwd -W)/analyzer:/work" -w /work codelens/backend:local \
  sh -c "pip install -q pytest pytest-asyncio && python -m pytest -q"
```

---

## 3. Credentials — what you need and where to get it

Nothing here is needed to explore the demo. You need it to analyse real pull requests.

### 3.1 The GitHub App

CodeLens authenticates as a **GitHub App installation**, never with a stored user token, so
there is no long-lived credential belonging to a person anywhere in the system.

**Create it** at Settings → Developer settings → GitHub Apps → *New GitHub App* (or, for an
org, `https://github.com/organizations/<org>/settings/apps`).

- **Homepage URL** — anything; `http://localhost:5173` is fine for development.
- **Callback URL** — `http://localhost:8000/api/v1/github/callback`
- **Webhook URL** — your tunnel URL (see below) plus `/api/v1/webhooks/github`
- **Webhook secret** — generate one and keep it: `openssl rand -hex 32`

**Repository permissions** — the minimum that lets CodeLens read code and write a review.
None of it grants write access to repository contents.

| Permission | Access | Why |
|---|---|---|
| Contents | Read-only | Clone the repository, read files at a commit |
| Metadata | Read-only | Mandatory; repository listing |
| Pull requests | Read & write | Read the diff; post the summary and inline comments |
| Checks | Read & write | Create and update the "CodeLens AI" check run |
| Commit statuses | Read-only | Correlate with other CI |

Organization → **Members: Read-only** (optional, maps installations to organisations).
Account → **Email addresses: Read-only** (optional, for the user profile).

**Subscribe to events:** `Pull request` (the core trigger — `opened`, `synchronize`,
`reopened`, `closed`), `Push` (refreshes the baseline index so PR analysis stays
incremental), `Installation`, `Installation repositories`.

**The private key** — on the App's settings page, *Generate a private key*. GitHub
downloads a `.pem` **once** and it cannot be retrieved again. Prefer mounting it as a file
over inlining the PEM:

```dotenv
GITHUB_APP_ID=123456                       # "App ID", top of the settings page
GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/codelens-github-app.pem
GITHUB_WEBHOOK_SECRET=<the secret you generated>
GITHUB_CLIENT_ID=Iv1.abc123...             # OAuth client id, same page
GITHUB_CLIENT_SECRET=<generate one on that page>
GITHUB_OAUTH_REDIRECT_URI=http://localhost:8000/api/v1/github/callback
```

Mount the key with a `docker-compose.override.yml`:

```yaml
services:
  api:
    secrets: [codelens-github-app]
  worker:
    secrets: [codelens-github-app]
secrets:
  codelens-github-app:
    file: ./secrets/github-app.pem
```

Then `docker compose restart api worker`.

For **GitHub Enterprise Server**, also set `GITHUB_API_URL=https://ghe.example.com/api/v3`.

**Receiving webhooks locally.** GitHub has to reach your machine, so put a tunnel in front
of it and point the App's webhook URL at the tunnel:

```bash
cloudflared tunnel --url http://localhost:8000
# or: ngrok http 8000
```

**Install and verify.** Install the App on a repository, then in the dashboard go to
Settings → Installations → *Sync*. The repository should appear and analysis should start.
If the check run never appears, look at `docker compose logs -f worker`.

### 3.2 LLM provider

Only one of these, and only if you want real findings rather than the mock provider.

```dotenv
# Hosted Google Gemini
LLM_PROVIDER=gemini
GEMINI_API_KEY=...            # https://aistudio.google.com/apikey
GEMINI_MODEL=gemini-2.0-flash

# Hosted OpenAI
LLM_PROVIDER=openai
LLM_API_KEY=sk-...            # https://platform.openai.com/api-keys
LLM_MODEL=gpt-4o-mini

# Local, no key, no network — see section 4
LLM_PROVIDER=ollama
```

### 3.3 Application secret

```bash
openssl rand -hex 32          # -> SECRET_KEY
```

`SECRET_KEY` signs JWTs and derives the key that encrypts stored secrets. Changing it
invalidates every existing session. The value in `.env.example` is a development
placeholder and must not survive into anything real.

### 3.4 The full list

Every variable is documented one-per-line in the templates:

- [`.env.example`](.env.example) — the local Compose shape, 79 variables. Boots as-is.
- [`.env.production.example`](.env.production.example) — the same application pointed at
  managed services, 59 variables. Placeholders only; never commit a filled-in copy.

---

## 4. Running a real LLM

`qwen2.5-coder:3b` is the sweet spot for a machine with a modest GPU — small enough to be
quick, good enough at code to be useful.

```bash
docker compose --profile ollama up -d
docker compose exec ollama ollama pull qwen2.5-coder:3b
docker compose exec ollama ollama pull nomic-embed-text     # embeddings, optional
```

Then in `.env`:

```dotenv
LLM_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5-coder:3b
EMBEDDING_PROVIDER=ollama
EMBEDDING_MODEL=nomic-embed-text
```

`docker compose restart api worker`. Check it took with
`curl localhost:8000/health/ready` — the `llm` component reports the active provider and
model.

Nothing about the application changes between providers. If a provider is unreachable
CodeLens logs a warning and falls back to the mock provider rather than failing the
analysis.

---

## 5. Deploy to AWS with Terraform

`infrastructure/terraform/` provisions the managed equivalents of the local Compose stack:
a VPC, an ALB with TLS, ECS Fargate services for `api` / `worker` / `beat`, RDS PostgreSQL,
ElastiCache Redis, and Secrets Manager. **Read
[`infrastructure/terraform/README.md`](infrastructure/terraform/README.md) first** — it has
the module-by-module detail, a cost estimate, and what it deliberately does not provision.

Moving from local to production is a **configuration-only** change: no hostname, port,
credential or URL is hardcoded anywhere in Python or TypeScript. Every backing service is
reached through exactly one settings field fed by an environment variable, and the code
accepts TLS URLs (`rediss://`, `?sslmode=require`, an `https://` Qdrant endpoint) intact.

**Before `terraform apply`**

1. AWS credentials with permission to create the above (`aws sts get-caller-identity` to
   confirm which account you are pointed at).
2. Terraform **≥ 1.9**.
3. A registered domain and an ACM certificate in the target region, if you want TLS on the
   ALB.
4. Copy and fill the variables:

```bash
cd infrastructure/terraform
cp terraform.tfvars.example terraform.tfvars   # fill in region, domain, sizing
```

5. Decide on state. The remote backend is present but **commented out**, so a first
   `terraform init` cannot fail against a bucket that does not exist yet. Create the bucket
   and uncomment it before anyone else runs this.

**Apply**

```bash
terraform init
terraform plan -out=tfplan       # read it
terraform apply tfplan
```

**Then fill in the secrets.** Terraform creates the Secrets Manager entries but cannot
invent their contents. `terraform output secrets_awaiting_a_real_value` lists exactly which
ones still hold a placeholder — the GitHub App private key, the webhook secret, and your LLM
provider key. Set each one, then force a new deployment so the tasks pick them up.

**Run the migrations** against the new database:

```bash
terraform output -raw run_migrations_command    # prints the exact `aws ecs run-task` to use
```

**Getting the environment.** `terraform output -raw production_env_file` renders the whole
environment in `.env.production.example` order — the mapping is one-to-one with that file,
59 variables on each side. Useful for auditing what the services actually received, or for
pointing a laptop at the managed services.

> This Terraform has **never been applied** against a real account. Its cross-references are
> verified and it is internally consistent; a `plan` against your account is not the same
> thing as a proven deploy. Read the plan carefully the first time.

---

## 6. Verifying a deployment

Local or hosted, the same four checks:

```bash
curl $BASE/health                 # 200, no database round-trip — this is the container healthcheck
curl $BASE/health/ready | jq      # per-component: postgres, redis, analyzer, qdrant, llm
curl $BASE/metrics | head         # Prometheus exposition, served at the ROOT
curl $BASE/openapi.json | jq '.paths | length'
```

`/health/ready` returning **`"degraded"` is often correct, not a fault.** Optional
components report `required: false` with a reason — with `QDRANT_URL` unset, semantic search
degrades to keyword search and says so. Only a `required: true` component reporting anything
other than `ok` is a real problem.

**Regenerating the OpenAPI document**, should you need a committed copy:

```bash
curl -s http://localhost:8000/openapi.json > openapi.json
```

---

## 7. Common commands

`make help` lists everything. The ones worth knowing:

```bash
make demo          # build -> up -> migrate -> seed, from nothing to a seeded dashboard
make up            # start the stack (creates .env from the template if missing)
make down          # stop it; named volumes are preserved
make ps            # container status
make logs          # tail everything, or: make logs SERVICE=worker
make migrate       # alembic upgrade head, inside the api container
make revision m="add findings table"
make seed          # idempotent; safe to re-run
make reset-db      # DESTRUCTIVE: drop, recreate, re-migrate

make test          # all four suites: backend, analyzer, ml, frontend
make lint          # ruff x3 + eslint
make typecheck     # mypy x3 + tsc on both tsconfigs
make fmt           # auto-fix and format

make psql          # interactive psql (needs a TTY)
make shell         # shell inside the api container
```

Frontend-only, from `frontend/`:

```bash
npm run verify     # lint + typecheck + test + build + boot check, in that order
npm run check:boot # evaluates the BUILT bundle and fails unless the app mounts
```

That last one exists because `vite build` exiting 0 does not mean the bundle runs — a
chunking bug once shipped a build that passed every other gate and then died on its first
evaluated line. Keep it in the chain.
