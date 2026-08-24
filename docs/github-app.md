# Setting up the CodeLens GitHub App

CodeLens integrates as a **GitHub App** rather than a bot user, so it authenticates per
installation with short-lived tokens and no long-lived credentials are ever stored
(`ADR-0012`).

> **You can skip this entirely to start with.** With the GitHub block in `.env` left empty,
> the install and webhook endpoints return `503 github_not_configured`, and everything else
> still works: connect a repository from a public clone URL, index it, explore the
> architecture graph, run impact analysis and ask the assistant. Only webhook-driven PR
> reviews, check runs and inline comments need the App.

---

## 1. Create the App

Go to **Settings → Developer settings → GitHub Apps → New GitHub App**
(or https://github.com/settings/apps/new).

| Field | Local development | Hosted |
|---|---|---|
| GitHub App name | `CodeLens AI (dev)` | `CodeLens AI` |
| Homepage URL | `http://localhost:5173` | `https://codelens.example.com` |
| Callback URL | `http://localhost:8000/api/v1/github/callback` | `https://codelens.example.com/api/v1/github/callback` |
| Request user authorization (OAuth) during installation | ✅ | ✅ |
| Webhook URL | your tunnel URL + `/api/v1/webhooks/github` | `https://codelens.example.com/api/v1/webhooks/github` |
| Webhook secret | generate one — `openssl rand -hex 32` | same, from your secret manager |
| Where can this be installed | Only on this account | Any account |

The callback URL must match `GITHUB_OAUTH_REDIRECT_URI` **exactly**, including scheme, port
and trailing path. A mismatch is the single most common setup failure.

---

## 2. Permissions

Request the minimum that lets CodeLens read code and write a review. Nothing here grants write
access to repository contents.

**Repository permissions**

| Permission | Access | Why |
|---|---|---|
| Contents | Read-only | Clone the repository and read files at a commit |
| Metadata | Read-only | Mandatory; repository listing |
| Pull requests | Read & write | Read the diff; post the summary and inline comments |
| Checks | Read & write | Create and update the "CodeLens AI" check run |
| Commit statuses | Read-only | Correlate with other CI |

**Organization permissions:** Members — Read-only (optional; used to map installations to
organisations).

**Account permissions:** Email addresses — Read-only (optional; used for the user profile).

---

## 3. Subscribe to events

- `Pull request` — the core trigger. `opened`, `synchronize` (fires on every push to an open
  PR — the most important one), `reopened`, `closed`.
- `Push` — refreshes the default-branch baseline index so PR analysis stays incremental.
- `Installation` — install / uninstall / suspend.
- `Installation repositories` — repositories added to or removed from the installation.

---

## 4. Generate a private key

On the App's settings page, **Generate a private key**. GitHub downloads a `.pem` once — it
cannot be retrieved again.

Prefer mounting it as a file over inlining it:

```dotenv
GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/codelens-github-app.pem
```

```yaml
# docker-compose.override.yml
services:
  api:
    volumes:
      - ./secrets/codelens-github-app.pem:/run/secrets/codelens-github-app.pem:ro
  worker:
    volumes:
      - ./secrets/codelens-github-app.pem:/run/secrets/codelens-github-app.pem:ro
```

If you must inline it, escape the newlines and quote it:

```dotenv
GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n-----END RSA PRIVATE KEY-----\n"
```

Never commit the key. `.gitignore` already excludes `*.pem` and every `.env` variant.

---

## 5. Configure CodeLens

```dotenv
GITHUB_APP_ID=123456                       # "App ID" on the settings page
GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/codelens-github-app.pem
GITHUB_WEBHOOK_SECRET=<the secret you generated>
GITHUB_CLIENT_ID=Iv1.abc123...             # OAuth client id, same page
GITHUB_CLIENT_SECRET=<generated client secret>
GITHUB_OAUTH_REDIRECT_URI=http://localhost:8000/api/v1/github/callback
```

Then `docker compose restart api worker`.

For **GitHub Enterprise Server**, also set
`GITHUB_API_URL=https://ghe.example.com/api/v3`.

---

## 6. Receiving webhooks locally

GitHub must reach your machine. Use any tunnel and point the App's webhook URL at it:

```bash
gh webhook forward --repo=<owner>/<repo> --events=pull_request \
    --url=http://localhost:8000/api/v1/webhooks/github
# or
cloudflared tunnel --url http://localhost:8000
ngrok http 8000
```

Update the App's **Webhook URL** whenever the tunnel URL changes.

---

## 7. Install and verify

1. **Install App** on the App's page; choose the repositories.
2. You are redirected to the callback; CodeLens stores the installation and syncs its
   repositories.
3. In the dashboard, **Repositories → Connect** now lists them.
4. Open a pull request that changes a function signature.
5. Within a minute the PR should show a **CodeLens AI** check run, a summary comment and — if
   any finding clears the confidence gate — inline comments.

Sanity checks:

```bash
curl localhost:8000/health/ready              # component status
curl localhost:8000/api/v1/github/installations -H "Authorization: Bearer <token>"
make logs                                     # webhook receipt and job progress
```

---

## 8. Troubleshooting

**Webhook returns 401.** `GITHUB_WEBHOOK_SECRET` does not match the App's configured secret.
Verification fails closed, so an unset secret rejects *everything*.

**Deliveries show 200 but nothing happens.** Expected in two cases: a duplicate `delivery_id`
(already processed — idempotency, `ADR-0007`), or a draft PR. Enable draft analysis per
repository with `settings.analyze_drafts = true`.

**`github_not_configured` (503).** The App block is empty or the private key could not be
read. Check that the mounted path exists *inside the container*.

**`Bad credentials` when cloning or commenting.** The App lacks `contents: read` or
`pull requests: write`, or the installation was suspended. Re-check permissions — note that
permission changes require each installation to **approve** them before they take effect.

**Inline comments missing, summary present.** Expected and deliberate. GitHub rejects an
entire review if any comment targets a line outside the diff, so CodeLens validates every
position first and demotes invalid ones into the summary body.

**Very few comments.** Also usually correct. The filter drops findings below 70% confidence or
below `medium` severity, and caps at 15 comments (`ADR-0009`). Everything dropped is visible
in the dashboard with its suppression reason — check there before lowering the thresholds.

---

## 9. Rotating credentials

Private keys and webhook secrets can both be rotated without downtime: add the new value,
restart the API and workers, then delete the old one from GitHub. Installation access tokens
are cached in Redis for under an hour and will simply be re-minted with the new key.
