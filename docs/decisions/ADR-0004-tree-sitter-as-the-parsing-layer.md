# ADR-0004: Tree-sitter as the parsing layer

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

We must extract functions, classes, imports, calls and inheritance from Python, JavaScript and
TypeScript, with exact source positions, from code that may not compile and whose dependencies
are not installed.

## Decision

Use Tree-sitter with the official Python bindings and the `tree-sitter-{python,javascript,
typescript}` grammar packages. One `LanguageParser` subclass per language, all normalising into
a single `ParsedFile` / `ParsedSymbol` model.

## Consequences

- **Error tolerance**: Tree-sitter produces a usable tree for syntactically broken files, which
  matters because PR branches are frequently mid-refactor.
- **No project setup**: we never install the analysed repository's dependencies, which is both a
  security property (ADR-0013) and a speed property.
- Byte-accurate spans give us GitHub inline comment positions and Monaco navigation for free.
- Incremental re-parsing is available for the changed-file path.
- We only get a *syntactic* view. There is no type checker, so call resolution is heuristic and
  every edge carries a confidence score (ADR-0008). Full semantic accuracy would need per-language
  toolchains (mypy, tsc) which we instead run as optional external tools.
- The Python binding's API changed across 0.20–0.23; the loader in `parsers/base.py` keeps a
  compatibility shim and degrades to "language unavailable" rather than crashing.

## Alternatives considered

- **Per-language native tooling** (Python `ast`, TypeScript compiler API) — highest fidelity, but
  three toolchains, two languages of implementation, and a hard dependency on the target repo's
  own TypeScript version.
- **Regex/ctags** — fast to write, wrong often enough to destroy trust in the risk score.
- **LSP servers** — excellent semantics, but they want a fully installed project and are heavy to
  operate per-repository in a worker pool.
