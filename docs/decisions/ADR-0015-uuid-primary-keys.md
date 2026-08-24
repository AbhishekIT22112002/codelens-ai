# ADR-0015: UUID primary keys

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

Identifiers appear in URLs, in webhook-driven inserts, and in bulk writes of tens of thousands of
symbols and edges per indexing run.

## Decision

UUIDv4 primary keys on every table, stored as native PostgreSQL `uuid`.

## Consequences

- Ids are non-enumerable, so a tenant cannot probe for another tenant's repositories by counting
  up (complementing ADR-0014).
- Workers can generate ids before insert, which makes bulk-inserting symbols and their
  relationships a single pass with no round-trip to fetch generated keys.
- Ids are stable across environments, so a fixture or an exported analysis can be reloaded
  anywhere.
- Random uuids fragment B-tree index inserts more than sequential integers, and 16 bytes is wider
  than 8. At our write volumes this is measurable but not material; if it becomes so, UUIDv7
  restores time-ordered locality without changing the column type.

## Alternatives considered

- **bigserial** — faster and denser, but enumerable in URLs and requires a round-trip before
  dependent rows can be written.
