# ADR-0013: Never execute code from an analysed repository

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

CodeLens clones arbitrary, potentially hostile repositories into its workers. Almost every
convenient analysis technique — installing dependencies, running the test suite, importing a
module, invoking the project's own build — is arbitrary remote code execution by another name.

## Decision

Analysis is **parse-only**. Concretely:

- Tree-sitter parses source text; nothing is imported or evaluated.
- Clones use `--no-checkout`/explicit checkout with `core.hooksPath` disabled, so no git hook runs.
- Static-analysis tools run in `--no-install` / `--package-lock-only` / `--no-site-packages`
  modes; `npm install` and `pip install` are never invoked on repository content.
- Subprocesses run with a stripped environment, no shell, a hard timeout, and process-group kill.
- `SafeWalk` refuses to follow symlinks and asserts every resolved path stays under the clone
  root, defeating path traversal and symlink escape.
- Repository size, file size, file count and path depth are capped (archive-bomb protection).
- Cloned working trees are removed after analysis and on a scheduled sweep.

## Consequences

- A malicious repository cannot execute code in a worker, so workers can share a host.
- We forfeit anything requiring execution: real coverage runs, runtime tracing, dependency
  resolution. Coverage is therefore inferred from test-to-symbol linkage (ADR-0008) and reported
  as such, never as a measured percentage.
- Some linters are less accurate without installed dependencies. Accepted.

## Alternatives considered

- **Run tests in a sandbox (gVisor/Firecracker/ephemeral container)** — strictly more capability
  and the natural V3 step, but a large operational surface and a real escape risk to manage.
