# ADR-0003: PostgreSQL as the dependency-graph store, not Neo4j

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The core intelligence layer is a directed graph of symbols and their relationships (CALLS,
IMPORTS, EXTENDS, IMPLEMENTS, TESTS, ...). Impact analysis is a bounded reverse traversal from a
changed symbol. A graph database is the obvious reflex.

## Decision

Store the graph in PostgreSQL as a `relationships` table (`source_symbol_id`,
`target_symbol_id`, `type`, `confidence`, `repository_version_id`) and traverse it with
`WITH RECURSIVE` CTEs, with an in-process NetworkX graph used inside a single analysis run.

## Consequences

- The graph is *always* consistent with the rest of the record: the same transaction that writes
  symbols writes edges, and a repository version is atomically indexed or not.
- Every traversal is naturally tenant-scoped, because the recursive CTE joins the same
  `repository_version_id` the rest of the query already filters on.
- One datastore to back up, migrate, monitor and secure.
- Traversals deeper than ~6 hops on very large repositories will be slower than a native graph
  engine. We bound depth (default 5) and node count (default 2000) — which the product wants
  anyway, since a "blast radius" of 50,000 nodes is not a useful answer for a reviewer.

## Alternatives considered

- **Neo4j** — better raw traversal ergonomics and performance, but it would be a *second* source
  of truth that must be kept in sync with the relational data (repository, version, file, PR,
  finding). Dual-write consistency is a real cost, and the graph is meaningless without that
  relational context. Revisit if traversal latency, not correctness, becomes the bottleneck.
- **In-memory only** — rebuilding the graph per request is fine for one repo, not for many, and
  loses the ability to query historical versions.
