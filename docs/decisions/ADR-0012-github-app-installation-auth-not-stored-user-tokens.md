# ADR-0012: GitHub App installation auth, not stored user tokens

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

CodeLens needs to read repository contents, read pull requests, and write check runs and review
comments — on repositories it does not own.

## Decision

Ship a GitHub App. Authenticate by signing a short-lived RS256 JWT with the app private key,
exchanging it for an installation access token scoped to one installation, and caching that token
in Redis until shortly before expiry. Persist only the installation id, account and granted
permissions. User OAuth is used solely to identify the human logging into the dashboard.

## Consequences

- Tokens are short-lived (~1 hour) and per-installation; a database compromise does not yield
  long-lived repository credentials.
- Permissions are declared once and visible to the installing organisation; access is revoked by
  uninstalling, with no orphaned tokens.
- Rate limits scale per installation rather than per user.
- Analysis is not tied to any individual's account, so it keeps working when that person leaves.
- More moving parts than a personal access token: private key management, JWT clock skew, token
  refresh, and webhook signature verification.
- Tokens must be scrubbed from clone URLs before any log line or error message.

## Alternatives considered

- **Stored user OAuth tokens** — simplest, but stores long-lived broad-scope credentials and acts
  as a specific user.
- **Deploy keys / PATs** — per-repository manual setup; no webhook or check-run story.
