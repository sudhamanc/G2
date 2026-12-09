# ADR-0006: The fulfillment-pattern DSL is an immutable, versioned data contract gated by content-hash dry runs

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-service-catalog, HLD stage)
- **Change:** add-service-catalog

## Context

Fulfillment patterns are the interface between the catalog (this change) and the
orchestration plan builder (change 6). Plans for in-flight orders may run for
over a year (AGENTS.md §2.2) and must keep resolving the exact pattern version
they were built from. Publication must be safe without executing anything.

## Decision

1. A pattern version is a **distinct, immutable-once-published** resource. Content
   (the validated step graph) is stored as a `jsonb` document plus promoted typed
   columns for every filter/sort field (service spec id, version, state). Published
   and retired versions are **never deleted** and stay readable by id forever; a
   plan stores the pattern version id.
2. The DSL (step kinds call-system, wait-for-event, per-site-fan-out, manual-task,
   approval, timer, compensation; retry/timeout/jeopardy/PONR policies) is validated by
   one pure validation module at save time. The same module expands the graph for
   dry run; orchestration will later import the **same expansion function**
   (shared via `galaxy_common` or a library) so preview and real plan building cannot drift.
3. **Publication gate:** each successful dry run records a SHA-256 hash of the canonical
   pattern content. Publish requires a successful dry-run record whose hash equals the
   current content hash. Any content edit changes the hash and so invalidates it.
4. The DSL carries a `dslVersion` field so later step kinds (for example `subPattern`)
   are additive.
5. Dry run is side-effect-free by construction: it takes no outbound client, no hub
   publisher and no outbox writer (dependency-injected out), and tests assert this.

## Consequences

- Orchestration depends on a stable, versioned document shape; breaking DSL changes need a
  new `dslVersion` and an OpenSpec change.
- Dry-run preview fidelity is guaranteed by shared code, not by convention.
- Storing the full document per version costs storage but keeps reads simple and
  versions self-contained (no cross-version references).

## Alternatives

- **Normalized step rows only:** rejected; plan building wants the whole graph atomically and
  versions are small (tens of steps).
- **Dry-run flag without content hash (timestamp ordering):** rejected; racy and cannot prove
  "exact content".
- **Executing a real trial run in `test`:** rejected; side effects and a dependency on
  orchestration/integration-hub that do not exist yet.
