# CodeLens AI — production infrastructure

Terraform for running CodeLens on **AWS**: managed PostgreSQL, managed Redis, the
`api` / `worker` / `beat` containers on ECS Fargate, the dashboard behind the same
TLS-terminating load balancer, and every credential in Secrets Manager.

The point of this directory is to make good on **build-contract section 13.1**:
going from `docker compose up` to a hosted deployment is a **configuration change
and nothing else**. No Python changes. No TypeScript changes. No new settings
field. The compose stack runs PostgreSQL, Redis, Qdrant and Ollama as containers;
this stack points the same images at managed equivalents and a hosted LLM.

```
compose service        this stack                              variable it feeds
---------------------  --------------------------------------  --------------------------
postgres               RDS PostgreSQL 16, rds.force_ssl=1      DATABASE_URL
redis                  ElastiCache Redis, TLS + AUTH token     REDIS_URL, CELERY_BROKER_URL,
                                                               CELERY_RESULT_BACKEND
qdrant                 Qdrant Cloud (yours — see below)        QDRANT_URL, QDRANT_API_KEY
ollama                 Gemini                                  LLM_PROVIDER, GEMINI_API_KEY
api / worker / beat    three ECS Fargate services, one image   (all of the above)
web                    ECS Fargate service, same load balancer VITE_API_URL
proxy (nginx)          Application Load Balancer + ACM         —
prometheus + grafana   not provisioned — OTLP export instead   OTEL_EXPORTER_OTLP_ENDPOINT
```

**Verified:** `outputs.tf` accounts for all **59** variables in
`.env.production.example` exactly once — 47 as plain container environment, 5 as
Terraform-owned secrets, 6 as operator-owned secrets, and `VITE_API_URL` as a
build-time argument. No variable is unaccounted for, none is claimed twice, and
`terraform output -raw production_env_file` renders them in the template's own
order so the two files can be diffed line for line.

---

## Why AWS

One provider, committed to, because a coherent single-provider stack beats three
half-written ones.

- **The design docs already point here.** `reference/operations.md` section 3 (private
  codelens-docs repo) names RDS,
  ElastiCache and Qdrant Cloud as the hosted targets, and `.env.production.example`
  repeats them. AWS is the path already documented, not a new one.
- **ECS Fargate, not Kubernetes.** `reference/architecture.md` section 11 lists
  "no Kubernetes" as a deliberate non-goal, and `ADR-0006` calls out ECS as the
  natural migration for the Celery topology. Fargate runs the existing images with
  no orchestration layer to learn: `api`, `worker` and `beat` become three services
  that differ only by `command`, exactly as in `docker-compose.yml`.
- **Everything the app needs has a first-party managed service** — Postgres,
  Redis, secrets, TLS, DNS, a registry — so there is one console, one IAM model
  and one bill. The single exception is Qdrant, which has no AWS-native equivalent;
  see below.
- **Cost is legible and small.** No control-plane fee, no minimum cluster: the
  default configuration is four small Fargate services and two `t4g.micro`
  instances.

GCP would have been an equally defensible choice (Cloud Run + Cloud SQL +
Memorystore). It was not chosen because it would have meant contradicting the
service names already written into the repository's own operations documentation.

---

## What this provisions

| Area | Resources |
|---|---|
| **Network** | VPC, public + private subnets across 2 AZs (3 optional), internet gateway, NAT gateway(s), route tables, free S3 gateway endpoint, optional ECR/Secrets Manager/Logs interface endpoints, five security groups |
| **PostgreSQL** | RDS PostgreSQL 16 (`db.t4g.micro`), gp3 storage with autoscaling, encryption at rest, automated backups, a parameter group setting **`rds.force_ssl = 1`** and logging slow queries, private subnets only |
| **Redis** | ElastiCache replication group, cluster mode **disabled** (so the 16 logical databases stay available), **in-transit encryption + AUTH token**, `maxmemory-policy = noeviction`, private subnets only |
| **Containers** | ECR repositories for `backend` and `web` with scan-on-push and a keep-last-N lifecycle policy; ECS cluster with `FARGATE` and `FARGATE_SPOT`; services for `api`, `worker`, `beat` and `web`; a registered-but-unrun `migrate` task definition; CPU target-tracking autoscaling for `api` and `worker` |
| **Edge** | Internet-facing ALB, ACM certificate requested and DNS-validated (or bring your own), HTTP→HTTPS redirect, TLS 1.3 policy, two target groups, listener rules mirroring `infrastructure/nginx/nginx.conf`, Route 53 alias record |
| **Secrets** | 11 Secrets Manager secrets — one per environment variable — plus a generated `SECRET_KEY`, RDS master password and Redis AUTH token |
| **IAM** | A task execution role (ECR pull, secret reads scoped to exactly these 11 ARNs, log writes) and a task role that grants nothing beyond optional ECS Exec |
| **Logs** | One CloudWatch log group per service, retention configurable |

### Details worth knowing

- **TLS is enforced server-side, not just requested.** `rds.force_ssl = 1` means a
  plaintext PostgreSQL connection is refused even if a client forgets `sslmode`.
  Redis has no plaintext port at all once `transit_encryption_enabled` is set.
- **Query strings survive.** `DATABASE_URL` ends in `?sslmode=require` and each
  Redis URL ends in `?ssl_cert_reqs=required`. They are assembled once, stored, and
  injected verbatim — nothing parses and rebuilds them, which section 13.1 forbids.
- **`pool_pre_ping` and `pool_recycle=1800` are already in the application**
  (`backend/app/core/db.py`), which is what makes a managed database dropping idle
  connections a non-event. Nothing here needs to configure it.
- **The ALB idle timeout defaults to 120s, not 60s.** `GET /api/v1/jobs/{id}/events`
  is an SSE stream heartbeated at roughly 60s intervals; the ALB default would race
  the heartbeat and cut live progress. uvicorn's `--timeout-keep-alive` is derived
  as `idle_timeout + 5` so the target never closes a connection the ALB still
  considers usable.
- **`/metrics` is blocked at the load balancer** with a fixed 403 unless you set
  `metrics_allowed_cidrs`. The app still serves it (`PROMETHEUS_ENABLED=true`); the
  edge decides who may reach it.
- **`beat` is a singleton, structurally.** No autoscaling, `desired_count = 1`, and
  `deployment_minimum_healthy_percent = 0` / `maximum_percent = 100` so a deploy
  stops the old scheduler before starting the new one. Two beats would double-fire
  `codelens.reap_stale_jobs` and `codelens.cleanup_clones`.
- **Migrations are a separate task, not part of the api command.** Compose can get
  away with `alembic upgrade head && uvicorn ...` because it runs one api
  container. Here the api runs two or more and they would race, so `migrate` is a
  registered task definition you run once per deploy. The
  `run_migrations_command` output prints the command filled in.

---

## What this does **NOT** provision — deliberately

**The optional compose profiles are absent by design, not by omission.** Section
13.1 puts them behind profiles precisely so a production deployment never enables
them:

| Compose service | Profile | Why it is not here |
|---|---|---|
| `ollama` | `ollama` | A local-model convenience for developing without an API key. Production uses a hosted LLM selected by `LLM_PROVIDER`; `var.llm_provider` rejects `ollama` with an explanatory error rather than letting you point at a service that does not exist. |
| `prometheus` | `observability` | Self-hosting a scraper for four Fargate tasks is the wrong shape. Set `otel_exporter_otlp_endpoint` and the app exports to a managed collector (Grafana Cloud, Honeycomb, Datadog OTLP); `/metrics` remains available to an allow-listed scraper. |
| `grafana` | `observability` | Same reason — dashboards belong to the managed collector. `infrastructure/monitoring/grafana/` stays useful for local work. |
| `proxy` (nginx) | `proxy` | The ALB *is* the reverse proxy. Its listener rules reproduce `nginx.conf`'s routing table; `nginx.conf` remains the local single-origin topology. |

Also intentionally out of scope:

- **The Qdrant cluster itself.** Qdrant Cloud is third-party SaaS with no
  AWS-native resource, and the official `qdrant-cloud` Terraform provider is not
  adopted here — this stack pins exactly one cloud provider. You create the cluster
  in the Qdrant Cloud console (a one-time, two-minute action), pass its HTTPS
  endpoint as `qdrant_url`, and put its key in the `qdrant-api-key` secret. From
  the application's point of view the result is identical: an `https://` endpoint
  plus `QDRANT_API_KEY`. Self-hosting Qdrant on ECS would need EFS, an internal
  ALB and a private certificate to run *worse* than the managed cluster.
- **CI/CD.** No CodePipeline, CodeBuild or OIDC deploy role. Images are built and
  pushed by `.github/workflows/`; this stack owns the runtime, not the pipeline.
- **WAF, CloudFront, ALB access logs, VPC flow logs.** All reasonable next steps;
  all currently unnecessary cost and configuration surface for a single-origin app
  behind bearer auth. Named here so their absence reads as a decision.
- **A bastion / VPC-connected shell.** Set `enable_execute_command = true` and use
  `aws ecs execute-command` into a running task instead of running an EC2 instance
  to hold an SSH key.
- **An S3 bucket for ML models.** `DefectPredictor.predict` returns `None` when no
  model is present and the risk engine uses the deterministic score alone
  (contract section 15), so the model ships inside the image or not at all.
- **The Terraform state backend.** See `versions.tf`: the S3 backend block is
  written out and commented, with the bucket/table creation commands, because a
  first `terraform init` must not fail against a bucket that does not exist.

---

## Roughly what it costs

Approximate **us-east-1 on-demand list prices**, rounded, for the default
configuration (2 `api` + 1 `worker` + 1 `beat` + 2 `web` tasks, single-AZ
database, one NAT gateway). These are estimates for orientation, **not a quote** —
run your own numbers in the AWS Pricing Calculator, and expect data transfer and
CloudWatch ingestion to vary with traffic.

| Line item | Monthly |
|---|---|
| ECS Fargate task-hours (0.5+1+0.25+0.5 vCPU across 6 tasks) | ~$100 |
| NAT gateway (hourly + modest data processing) | ~$35 |
| Application Load Balancer (hourly + a few LCUs) | ~$25 |
| RDS `db.t4g.micro`, single-AZ, 20 GB gp3 | ~$14 |
| ElastiCache `cache.t4g.micro`, 1 node | ~$12 |
| Public IPv4 addresses (NAT EIP + ALB nodes) | ~$11 |
| CloudWatch Logs ingestion + storage | ~$5 |
| Secrets Manager, 11 secrets at $0.40 | ~$4 |
| ECR storage, Route 53 zone, misc. data transfer | ~$4 |
| **AWS total** | **~$200–230** |

Plus, outside this stack:

- **Qdrant Cloud** — a free 1 GB cluster is enough to demo; small paid clusters
  start around $25–30/month.
- **Gemini** — usage-based. The rates this stack passes through are
  `LLM_COST_PER_1K_INPUT` / `_OUTPUT`, and the application records actual spend per
  analysis on `pr_analyses.llm_cost_usd`, so the real number is measured rather
  than guessed.
- **ACM certificates** are free.

**The three levers that actually move the bill**, in order:

1. **Fargate task-hours.** `api.desired_count = 1` and `web.desired_count = 1`
   saves ~$27/month and gives up rolling-deploy headroom.
   `worker.use_fargate_spot = true` cuts the worker by roughly 70% (~$25/month);
   it is safe here because analysis jobs hold a Redis lock, are keyed by an
   idempotency hash, and are re-queued by `codelens.reap_stale_jobs` when a task
   disappears mid-flight.
2. **The NAT gateway.** ~$35/month of pure fixed cost, unavoidable while workers
   clone arbitrary git remotes from private subnets. `create_vpc_interface_endpoints
   = true` does *not* help at this scale: four interface endpoints cost more than
   the NAT data processing they displace. The free S3 gateway endpoint is always
   created, which is the one that genuinely pays for itself (ECR layers).
3. **The load balancer.** ~$25/month fixed. Nothing to do about it while you want
   TLS and a stable hostname.

Going the other way, a genuinely production-grade posture costs roughly
$80–100/month more: `db_multi_az = true` (+~$14), `redis_num_cache_clusters = 2`
(+~$12), `single_nat_gateway = false` (+~$35), higher `min_capacity` on `api` and
`worker`.

---

## Before `terraform apply`

**Prerequisites you must have:**

1. An AWS account and credentials with permission to create VPC, RDS,
   ElastiCache, ECS, ECR, ELB, ACM, Route 53, IAM, Secrets Manager and CloudWatch
   Logs resources. Export them however you normally do (`AWS_PROFILE`, SSO,
   `AWS_ACCESS_KEY_ID`).
2. Terraform **≥ 1.9**.
3. A **domain** you control and, unless you bring your own certificate, a
   **Route 53 hosted zone** for it.
4. A **Qdrant Cloud cluster** — its HTTPS endpoint is a required variable.

**Variables you must set** (everything else has a default):

```hcl
aws_region      = "…"   # no default: a deliberate choice
domain_name     = "…"   # drives TLS, FRONTEND_URL, CORS_ORIGINS, the OAuth callback
route53_zone_id = "…"   # or set acm_certificate_arn instead
qdrant_url      = "…"   # https:// endpoint of your Qdrant Cloud cluster
```

Copy `terraform.tfvars.example` to `terraform.tfvars` and fill those in. The
repository's `.gitignore` already ignores `*.tfvars` while keeping
`*.tfvars.example`, so your real file stays local. It contains no credentials by
design — every secret lives in Secrets Manager.

**Read this before the first apply:** Terraform state will contain the generated
`SECRET_KEY`, the RDS master password and the Redis AUTH token in plaintext.
Follow the remote-backend instructions in `versions.tf` (encrypted, versioned,
locked S3 bucket) before this stack matters to anyone.

> Note for whoever maintains the repo: `.gitignore` currently ignores
> `.terraform.lock.hcl`. Terraform's own guidance is to **commit** the dependency
> lock file so every apply resolves the same provider builds. Changing that is a
> root-level decision, so it was left alone here.

---

## First apply, end to end

```bash
cd infrastructure/terraform
cp terraform.tfvars.example terraform.tfvars      # then edit it

terraform init
terraform plan -out=tfplan
terraform apply tfplan
```

The apply will wait on `aws_acm_certificate_validation` until DNS validation
completes; with a Route 53 zone that is usually a couple of minutes.

Then, in order:

**1. Build and push both images.** The backend build context is the **repository
root** — `docker build backend/` fails, because `analyzer/` and `ml/` are
installed into the image from sibling directories.

```bash
eval "$(terraform output -json ecr_repository_urls | \
  python -c 'import json,sys;d=json.load(sys.stdin);print("\n".join(f"{k.upper()}_REPO={v}" for k,v in d.items()))')"

aws ecr get-login-password --region <REGION> | \
  docker login --username AWS --password-stdin "${BACKEND_REPO%%/*}"

docker build -f backend/Dockerfile -t "$BACKEND_REPO:latest" .
docker build --build-arg VITE_API_URL=/api/v1 -t "$WEB_REPO:latest" ./frontend
docker push "$BACKEND_REPO:latest"
docker push "$WEB_REPO:latest"
```

**2. Fill in the six third-party secrets** (next section). Skip any feature you do
not want yet — each one degrades in a documented way rather than breaking.

**3. Run the migrations.**

```bash
terraform output -raw run_migrations_command     # prints the command, filled in
```

Watch it with `aws logs tail "$(terraform output -json log_groups | python -c \
'import json,sys;print(json.load(sys.stdin)["migrate"])')" --follow`.

**4. Roll the services** so they pick up the pushed image and the filled secrets.

```bash
for svc in $(terraform output -json service_names | python -c \
  'import json,sys;print(" ".join(json.load(sys.stdin).values()))'); do
  aws ecs update-service --cluster "$(terraform output -raw ecs_cluster_name)" \
    --service "$svc" --force-new-deployment
done
```

**5. Check it.**

```bash
curl -fsS "$(terraform output -raw public_url)/health"          # shallow, no DB
curl -fsS "$(terraform output -raw public_url)/health/ready"     # per-component
```

`/health/ready` returns 200 with `status: "degraded"` when only optional
components (Qdrant, the LLM) are unhealthy, and 503 when a required one is. It is
the fastest way to see whether the database and Redis URLs actually work.

---

## Filling in the secrets

Terraform creates every secret. It knows the value of five of them; the other six
are created holding the literal string `REPLACE_ME` and then left alone
(`ignore_changes = [secret_string]`), so your value is never overwritten by a
later apply.

```bash
terraform output secrets_awaiting_a_real_value       # env var -> secret name

aws secretsmanager put-secret-value \
  --secret-id codelens-production/github-app-private-key \
  --secret-string "$(cat codelens-ai.2026-08-26.private-key.pem)"
```

Then force a new deployment (step 4 above) — ECS reads secrets at **task start**,
so a running task keeps the old value.

| Secret | Until you set it |
|---|---|
| `GITHUB_APP_PRIVATE_KEY` | `/github/*` answers **503 `github_not_configured`**. Repositories connected from a public clone URL still index and analyse — a supported mode, per contract section 15. |
| `GITHUB_WEBHOOK_SECRET` | Every delivery is rejected **401**. Verification fails closed by design (see the security reference in codelens-docs). |
| `GITHUB_CLIENT_SECRET` | The GitHub OAuth login flow cannot complete. Email/password auth is unaffected. |
| `GEMINI_API_KEY` | The Gemini call logs a warning and falls back to `MockLLMProvider` **for that call**; the analysis still completes with deterministic findings. |
| `LLM_API_KEY` | Only read by the `openai` / `anthropic` providers. Irrelevant while `llm_provider = "gemini"`. |
| `QDRANT_API_KEY` | Vector search returns nothing and retrieval degrades to keyword/symbol search, with a warning. Nothing crashes. |

Two notes on the GitHub key specifically:

- **Fargate cannot mount a secret as a file.** So `GITHUB_APP_PRIVATE_KEY_PATH` is
  set to `""` and the PEM arrives as an environment variable instead.
  `Settings.github_private_key_pem` accepts a literal PEM, a PEM with escaped
  `\n`, or base64 — which is exactly why this deployment needs no code change.
  `.env.production.example` suggests `/run/secrets/…`; that is the right shape for
  a platform with file secrets, and it is a deliberate divergence here.
- **`GITHUB_OAUTH_REDIRECT_URI` is derived** as
  `https://<domain_name>/api/v1/github/callback`. It must match the callback URL
  registered on the GitHub App **exactly**.

---

## Deploying a new version

```bash
docker build -f backend/Dockerfile -t "$BACKEND_REPO:$(git rev-parse --short HEAD)" .
docker push "$BACKEND_REPO:$(git rev-parse --short HEAD)"

terraform apply -var="image_tag=$(git rev-parse --short HEAD)"   # new task definitions
eval "$(terraform output -raw run_migrations_command)"           # if a revision was added
# the apply already rolled the services onto the new task definition
```

Pin a real tag. `image_tag = "latest"` is fine for the first apply and wrong
afterwards: with a mutable tag, a task restart can silently change the running
code, and Terraform sees no diff to tell you about it.

---

## Deliberate differences from `docker-compose.yml`

Each of these is a considered divergence, not drift:

| Compose | Here | Why |
|---|---|---|
| api runs `alembic upgrade head && uvicorn …` | separate `migrate` task definition | 2+ api tasks would race the migration |
| `CLONE_DIR=/tmp/codelens/repos` | same (**not** the `/var/lib/codelens/repos` in `.env.production.example`) | `backend/Dockerfile` creates and chowns `/tmp/codelens/repos` to uid 10001; `/var/lib` is root-owned, so the non-root container cannot create a directory there. Using the documented path needs a Dockerfile change. |
| `clones` named volume | Fargate ephemeral storage, 40 GiB on the worker | Clones are disposable; `codelens.cleanup_clones` sweeps them hourly |
| `beat` sets `healthcheck: disable: true` | no health check declared | ECS only monitors the health check in the **container definition**, never one baked into the image, so there is nothing to disable |
| `--timeout-keep-alive 65` | `alb_idle_timeout_seconds + 5` (125 by default) | Must exceed the load balancer's idle timeout, which is raised for SSE |
| worker `stop_grace_period: 60s` | `stopTimeout: 120` | Fargate's maximum, and a draining worker wants all of it |
| single Redis instance, dbs 0/1/2 | same indexes on ElastiCache (cluster mode disabled) | Keeps a `FLUSHDB` on the rate limiter from dropping queued work. Set `redis_db_indexes` all to `0` on a provider that exposes one database. |

---

## Layout

```
infrastructure/terraform/
├── versions.tf              terraform >= 1.9, provider pins, commented S3 backend
├── main.tf                  provider, the environment/secret wiring, ECR, ECS cluster,
│                            IAM, and the module graph
├── variables.tf             every input, documented and validated
├── outputs.tf               the 1:1 environment-variable mapping
├── terraform.tfvars.example placeholders only
└── modules/
    ├── network/             VPC, subnets, egress, endpoints, all five security groups
    ├── secrets/             Secrets Manager, one secret per environment variable
    ├── database/            RDS PostgreSQL 16 + rds.force_ssl, emits the psycopg DSN
    ├── cache/               ElastiCache Redis + TLS/AUTH, emits three rediss:// URLs
    ├── loadbalancer/        ALB, ACM, the routing table that mirrors nginx.conf
    └── ecs_service/         one Fargate task definition, optionally a service
                             (instantiated 5x: api, worker, beat, web, migrate)
```

`modules/ecs_service` exists because five things needed the same 150 lines with a
different `command`; the rest are split so each backing service's whole story —
resource, TLS posture, and the URL it emits — reads in one file.

---

## Teardown

```bash
terraform destroy
```

Three things will get in your way, all on purpose:

- **`enable_deletion_protection`** blocks the ALB and the RDS instance. Set it
  false, apply, then destroy.
- **The final RDS snapshot** is taken by default and survives the destroy. Set
  `db_skip_final_snapshot = true` if you truly want it gone.
- **Secrets Manager keeps deleted names reserved** for
  `secret_recovery_window_days` (7 by default), so a destroy/apply cycle inside
  that window fails with `already scheduled for deletion`. Set it to `0` if you
  are iterating.

ECR repositories are named per *project*, not per environment, so a destroy of one
environment can take a repository another still uses — hence
`ecr_force_delete = false`.

---

## Verification status — read this

**This code has not been applied against a real AWS account, and no Terraform
binary was available in the environment where it was written.** That means:

- `terraform init`, `terraform validate`, `terraform fmt` and `terraform plan`
  have **not** been run. Expect `terraform fmt` to reflow some alignment, and
  budget for the usual first-plan corrections (an argument renamed between
  provider versions, a Fargate cpu/memory pairing, an ELB name length).
- What **was** verified, mechanically, against this repository:
  - all 22 `.tf` files balance their braces, brackets and parentheses;
  - every `var.*` reference resolves to a declared variable, and every declared
    variable is used, in the root module and in all six child modules;
  - every `module.<name>.<output>` reference resolves to a real output, every
    module block passes only inputs the module declares, and no required input is
    missing;
  - every `local.*` reference resolves, with no unused locals;
  - the environment mapping is exact: **59 of 59** variables in
    `.env.production.example`, each accounted for once, with no extras.
- What was verified by reading the repository rather than assumed: the container
  commands and health checks come from `docker-compose.yml`; the writable clone
  path, the installed `curl`, the non-root uid and the `/app/backend` WORKDIR come
  from `backend/Dockerfile`; the `/healthz` endpoint and port 80 come from
  `frontend/Dockerfile`; the routing table comes from
  `infrastructure/nginx/nginx.conf`; the degradation behaviours come from
  `backend/app/api/v1/{github,webhooks,health}.py` and contract section 15.

Treat the first `terraform plan` as the real review. Nothing here claims to have
passed one.
