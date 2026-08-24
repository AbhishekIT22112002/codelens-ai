# ADR-0016: Incremental PR analysis against a baseline index

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

Analysing a 500,000-line repository takes minutes. A pull request that touches four files must not
pay that cost, and `pull_request.synchronize` can fire many times an hour on an active PR.

## Decision

Each repository keeps an indexed **baseline** `repository_version` for its default branch. A PR
analysis:

1. computes the diff against `merge_base(base, head)` — matching what GitHub displays;
2. re-parses **only** the changed files at the head SHA;
3. splices those symbols into the baseline graph, replacing the previous versions of those files;
4. traverses the graph for impact and recomputes metrics only for touched and impacted nodes;
5. runs static analysis only on changed paths, and filters findings to changed lines.

The baseline is refreshed on pushes to the default branch, not per PR.

## Consequences

- PR analysis cost scales with the size of the diff, not the size of the repository.
- Impact analysis still sees the whole repository, because the untouched part of the graph is
  reused rather than discarded — this is what makes "3 of 4 callers were updated" possible.
- The baseline can be stale relative to the PR's actual merge base. We diff against the merge base
  and re-resolve edges for changed files, which bounds the error; a full re-index on the default
  branch corrects it.
- A repository with no baseline yet must be fully indexed first; the PR job enqueues that
  dependency and waits.

## Alternatives considered

- **Full re-index per PR** — always correct, unusably slow and expensive.
- **Diff-only analysis with no repository graph** — fast, but it cannot answer "what else does this
  break?", which is the entire product.
