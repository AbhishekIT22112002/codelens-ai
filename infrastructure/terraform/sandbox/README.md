# CodeLens AI — sandbox deployment

The whole application on **one small EC2 instance**, for end-to-end testing
against a real GitHub App. Roughly **$34 for 27 days**.

This is not the production stack. `../` deploys ECS Fargate + RDS + ElastiCache +
ALB, which is the right shape for real traffic and the wrong shape for a credit
that expires — see [Why not the production stack](#why-not-the-production-stack).

---

## Account safety

Two AWS accounts exist on this machine. Only one of them may ever be used here.

| Account | Identity | Status |
|---|---|---|
| `113892880337` | `anand-admin` | **Work. Never used by this project.** |
| `913771848281` | `personal-account-iam` | This stack's target. |

The work account is unreachable from this directory by three independent
mechanisms, not by carefulness:

1. **`aws_profile` defaults to `codelens-personal`**, never `default` — and a
   `validation` block rejects `"default"` outright. The `default` profile on this
   machine resolves to the work account.
2. **`allowed_account_ids = ["913771848281"]`** on the provider. Terraform calls
   `sts:GetCallerIdentity` during plan and aborts before creating anything if the
   answer is any other account.
3. **`./sandbox.sh preflight`** runs before every subcommand and prints the
   account and ARN, exiting non-zero with a loud message if it sees
   `113892880337`.

`terraform.tfvars.example` pins the same values. Nothing here reads `AWS_PROFILE`
from your shell.

---

## One-time setup

### 1. AWS credentials

Terraform needs an access key; a console password cannot drive it. In the
console for account `913771848281`:

> IAM → Users → `personal-account-iam` → **Security credentials** →
> **Create access key** → *Command Line Interface (CLI)* → Create

Then, locally — this writes to a **named profile**, leaving your work `default`
profile untouched:

```bash
aws configure set aws_access_key_id     AKIA...  --profile codelens-personal
aws configure set aws_secret_access_key ...      --profile codelens-personal
aws configure set region                us-east-1 --profile codelens-personal
```

Verify:

```bash
./sandbox.sh preflight
# account 913771848281  (arn:aws:iam::913771848281:user/personal-account-iam) ...
```

### 2. Terraform

Installed at `C:\Users\abhis\tools\terraform.exe` (v1.16.0). `sandbox.sh` finds
it there automatically if it is not on `PATH`.

---

## Deploy

```bash
./sandbox.sh init
./sandbox.sh apply
```

`apply` packages the repository with `git archive` first, so **what deploys is
what is committed** — uncommitted changes are listed and skipped.

Terraform finishes in ~2 minutes, but the instance keeps working: first boot
installs Docker and Caddy and then builds both images, which takes **20–35
minutes** on a t3.medium.

```bash
./sandbox.sh status          # poll /opt/codelens/STATUS
./sandbox.sh bootstrap-log   # the full boot log if something looks stuck
```

`status` walks through: `installing-packages` → `installing-caddy` →
`fetching-source` → `rendering-env` → `building-backend-image` →
`building-frontend-image` → `starting-services` → `waiting-for-health` →
`ready`.

---

## The GitHub App

The App cannot be created before the deployment, because its webhook and
callback URLs are this stack's Elastic IP. Once `status` says `ready`:

```bash
python create-github-app.py --url "$(./sandbox.sh outputs -raw dashboard_url)" --reload
```

That opens a browser, you press **Create GitHub App**, and the script writes the
App ID, client id, client secret, webhook secret and private key straight into
SSM Parameter Store. Nothing is transcribed by hand.

It creates a **public** App, so it can be installed on **any** repository or
organisation — not only ones you own. Pass `--private` to restrict it.
Permissions are exactly the set in `SETUP.md` §3.1: contents read, metadata read,
pull requests write, checks write, statuses read.

Then add the LLM key and apply everything:

```bash
./sandbox.sh set-secret NAME=GEMINI_API_KEY VALUE=AIza...
./sandbox.sh reload
./sandbox.sh secrets          # shows what is set, prints no values
```

Until `GEMINI_API_KEY` is set the app runs on `MockLLMProvider` — the full
pipeline works, the findings are placeholders.

Install the App on a repository, open a pull request, and watch:

```bash
./sandbox.sh logs worker
```

---

## Day-to-day

| Command | What it does |
|---|---|
| `./sandbox.sh status` | Boot progress and `docker compose ps` |
| `./sandbox.sh logs [service]` | Last 200 log lines |
| `./sandbox.sh set-secret NAME=X VALUE=Y` | Write a SecureString to SSM |
| `./sandbox.sh set-secret NAME=X FILE=k.pem` | Same, from a file |
| `./sandbox.sh secrets` | Which credentials are set (no values) |
| `./sandbox.sh reload` | Re-render `.env` from SSM, restart. No rebuild. |
| `./sandbox.sh redeploy` | Ship new code, rebuild, restart. Volumes survive. |
| `./sandbox.sh exec '<cmd>'` | Run one command on the box via SSM |
| `./sandbox.sh stop` / `start` | Pause / resume compute billing |
| `./sandbox.sh destroy` | Delete everything |

There is no `Makefile` because `make` is not installed on this machine.

Shell access is **SSM Session Manager**, so port 22 is closed by default.
`./sandbox.sh shell` needs the plugin: `winget install Amazon.SessionManagerPlugin`.
Without it, `./sandbox.sh exec '<command>'` still works — it uses
`ssm send-command`, which needs no plugin.

---

## Cost

27 days, us-east-1 list prices, at the defaults:

| Item | Cost |
|---|---|
| `t3.medium` (2 vCPU / 4 GiB) | $26.96 |
| 50 GiB gp3 root volume | $3.60 |
| 1 public IPv4 address | $3.24 |
| S3, SSM Parameter Store, Budgets | ~$0.05 |
| **Total** | **~$34** of the $139 credit |

`terraform output cost_estimate_27_days` recomputes this for whatever
`instance_type` is actually set.

An AWS Budget is created at $139 with alerts at 40%, 75% and a forecast-to-100%
trigger, emailed directly (no SNS subscription to confirm). 40% is already far
above what this stack should spend, so that first alert means something is wrong.

`./sandbox.sh stop` halts compute. The volume (~$0.11/day) and the Elastic IP
(~$0.12/day) keep charging, and the IP is deliberately retained so the GitHub
App's URLs stay valid across a stop.

---

## How it fits together

```
                      internet
                         │  :80 :443  (nothing else is open)
                    ┌────▼─────┐
                    │  Caddy   │  host process, Let's Encrypt
                    └────┬─────┘
       /api/* /health ───┤──── everything else
                         │
   ┌─────────────────────▼──────────────────────┐
   │  docker compose  (the repo's own file)     │
   │                                            │
   │   api :8000 ◄── worker ── beat             │
   │      │                                     │
   │   postgres    redis    qdrant              │  all bound to 127.0.0.1
   │   :5432       :6379    :6333               │
   └────────────────────────────────────────────┘
```

Three things are worth knowing:

**Nothing in the application changed.** `docker-compose.yml` is used unmodified.
The data services are bound to loopback purely by setting `POSTGRES_PORT`,
`REDIS_PORT` and friends to `127.0.0.1:5432` etc. — the compose file already
writes every published port as `"${VAR:-default}:N"`, so an interface prefix is
all it takes. `docker-compose.sandbox.yml` overlays only memory ceilings and
worker concurrency.

**Secrets never enter Terraform state or S3.** The GitHub App credentials and the
Gemini key live in SSM Parameter Store, declared with `ignore_changes` so a later
`apply` cannot revert them. `render-env.sh` on the instance decrypts them into
`.env` at boot and on every `reload`. The private key is base64-encoded on one
line, which `Settings.github_private_key_pem` explicitly supports.

**Code reaches the box through S3, not git.** `git archive` → `source.zip` →
bucket → instance. The instance therefore holds no GitHub credential, and you
deploy your working tree's HEAD rather than whatever was last pushed.

---

## TLS and the hostname

By default the site is `https://<elastic-ip>.sslip.io`. sslip.io resolves any
`1-2-3-4.sslip.io` to `1.2.3.4`, so there is nothing to register and no DNS to
manage, and Caddy can complete an ACME http-01 challenge immediately.

**The caveat:** sslip.io is *not* on the Public Suffix List, so Let's Encrypt
counts every `*.sslip.io` name on the internet against one shared limit of 50
certificates per week. Issuance usually succeeds; it can fail for reasons that
have nothing to do with this stack.

Two mitigations are already in place:

- `http://<elastic-ip>/` is served unconditionally, so the box is reachable for
  debugging even with no certificate.
- The hostname is one variable. For a guaranteed certificate use a name whose
  parent *is* on the Public Suffix List — `duckdns.org` is free and takes two
  minutes:

  ```hcl
  # terraform.tfvars
  site_hostname = "yourname.duckdns.org"   # A record -> terraform output public_ip
  ```

  ```bash
  ./sandbox.sh apply && ./sandbox.sh redeploy
  ```

  A domain you already own works identically. If you change the hostname after
  creating the GitHub App, update the App's webhook and callback URLs to match.

---

## Why not the production stack

`../main.tf` at its own cheapest settings, for the same 27 days:

| Component | Cost |
|---|---|
| NAT gateway | $29.16 |
| Application Load Balancer | ~$20 |
| RDS `db.t4g.micro` + 20 GiB | $13.30 |
| ElastiCache `cache.t4g.micro` | $10.37 |
| Fargate: api, worker, beat, web | ~$64 |
| Secrets Manager (11 secrets) | $4.40 |
| CloudWatch Logs, ECR | ~$5 |
| **Total** | **~$146** |

That is the entire credit, spent on a test, and it also requires a registered
domain for ACM. The sandbox trades away multi-AZ, autoscaling, managed backups
and zero-downtime deploys — none of which a 1–2 user test needs — for a bill
that is roughly a quarter of the size.

The production stack is untouched and still correct. Nothing in this directory
imports it, and the two have completely separate state.

---

## Troubleshooting

**`preflight` says the wrong account.** The `codelens-personal` profile is
missing or wrong. Re-run the three `aws configure set` commands. Never set
`AWS_PROFILE=default` here.

**`send-command failed`.** The instance registers with SSM a couple of minutes
after boot. Wait, then retry.

**Status stuck on `building-backend-image`.** Expected for 15–25 minutes; the
backend image installs a venv plus isolated venvs for semgrep and pip-audit.
`./sandbox.sh bootstrap-log` shows live progress.

**Site not reachable over HTTPS.** Check `http://<public_ip>/health` first — if
that answers, the app is fine and the certificate is the problem. See
[TLS and the hostname](#tls-and-the-hostname).

**Webhooks deliver but nothing happens.** `./sandbox.sh secrets` — a
`GITHUB_WEBHOOK_SECRET` of `NOT SET` means every delivery is rejected 401 by
design. Set it, then `./sandbox.sh reload`.

**Worker keeps restarting.** Almost certainly the 1 GiB memory ceiling on a large
repository. Raise `worker`'s `mem_limit` in the overlay *and* the instance size
together — raising the limit alone just moves the OOM from the container to the
host.
