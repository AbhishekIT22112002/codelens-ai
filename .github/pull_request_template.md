# What changed

<!-- One short paragraph. What does this PR actually do? -->

# Why

<!-- The problem, the issue it closes, or the build-contract section it implements. -->

# Gates run locally

`make lint typecheck test` must pass before this merges. CI runs the same commands
plus `ruff format --check`, which `make lint` does **not** cover — so run `make fmt`
(or check the three packages) before pushing.

The backend suite needs PostgreSQL and nothing else. Locally that is the compose
container: `docker compose up -d postgres`, listening on **55432** (the native
PostgreSQL servers on 5432/5433 are a different database entirely). Redis and Qdrant
are not required — the suite pins `LLM_PROVIDER=mock`, `EMBEDDING_PROVIDER=hash` and
an empty `QDRANT_URL` itself.

- [ ] `make lint` — `ruff check` on backend / analyzer / ml, plus `eslint`
- [ ] `make fmt` — `ruff format` leaves nothing to change in any of the three
- [ ] `make typecheck` — `mypy` on all three, plus `tsc --noEmit` on **both** frontend tsconfigs
- [ ] `make test` — backend, analyzer and ml pytest, plus frontend vitest
- [ ] Migrations round-trip, if `backend/alembic/versions/` changed:
      `alembic upgrade head` → `alembic downgrade base` → `alembic upgrade head`,
      and `--autogenerate` produces an empty diff

# Contract and portability

- [ ] The build contract (`engineering/build-contract.md` in the private codelens-docs
      repository) still describes this code, or is updated alongside this PR
- [ ] No hostname, port, credential or URL is hardcoded in Python or TypeScript
      (section 13.1) — every backing service is reached through one settings field,
      so the local-Docker → managed-services swap stays configuration-only
- [ ] Dependency versions changed? Section 14 of the contract updated to match
- [ ] No secret, real credential, private key or account id is committed
- [ ] Analysed repository code is still never executed — parse-only, sandboxed
      subprocesses, no network

# Notes for the reviewer

<!-- What you want looked at closely, and anything deliberately left out of scope. -->
