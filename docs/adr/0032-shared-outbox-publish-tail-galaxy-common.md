# ADR-0032: Shared transactional-outbox publish tail in galaxy_common

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory HLD stage), scope set by product-analyst (board m-1483)
- **Change:** `refactor-shared-outbox-sweeper` (roadmap #25)

## Context

The transactional-outbox ordering of AGENTS.md §2.4 — write the event row in the
same DSQL transaction as the state change, publish it right after commit through
the hub publish boundary, and let the scheduled sweeper recover anything left
unpublished — was implemented in `galaxy_common` for its **in-transaction** half
(`events.py`: `EventSpec`, envelope, `OutboxWriter`, `Publisher`, `HubPublisher`),
but its **post-commit tail** was re-implemented per component: eight services
carry `publish_rows`, product-catalog a single-row `publish_state_change`, and
service-catalog inlines the loop in its `HubEventSink`. Ten repositories each
re-implement the conditional `mark_outbox_published` UPDATE, and ten services
re-declare `OUTBOX_TABLE` wiring. The copies had already drifted: orchestration's
tail omits the `PublishFailures` metric the other nine emit (a blind spot for the
hub's existing alarm), service-catalog tolerates a `None` publisher while the
others assume non-null, and model-registry resolves its table from
`GALAXY_OUTBOX_TABLE`. Drift in this plumbing is a correctness risk because the
recovery contract (at-least-once, dedupe on `eventId`, publish failure never
fatal, sweeper republish, quarantine after 5) is relied on identically by every
component and by the specs that cover it (event-hub, py-common, each emitter's
"state changes are announced as events").

Constraints: behavior-preserving refactor (`skip_specs: true` — no spec deltas);
the event-hub **recovery sweeper** is already shared and is **not** moved (board
m-1483 D1); per-component M2M publisher identities stay per-component (ADR-0003;
m-1483 D4); no schema, contract, infra or deployable-unit changes.

## Decision

1. **One shared tail in a new `galaxy_common/outbox.py`**, importing from
   `events.py` (no cycle): `OutboxBinding` (frozen dataclass: `table`,
   `publisher: Callable[[], Publisher | None]` factory resolved per call,
   optional provider default; owns the single `OutboxWriter`) with
   `write(conn, spec, *, correlation_id)` and `publish(rows, *, provider=None)`;
   plus the shared conditional mark `mark_outbox_published(conn, row_id, table)`,
   composed through the validated SQL helper of ADR-0033.
2. **Canonical error semantics** (the eight-service `publish_rows` form wins),
   per row in write order: publisher `None` → warn + skip (sweeper publishes);
   `HubPublishError` → warn(`eventId`,`status`) + `PublishFailures` + continue;
   any other exception → warn(`eventId`,`error_type`) + `PublishFailures` +
   continue; on success the conditional mark runs in its **own** transaction
   (per-row, as today); marking failure → warn + absorb. The function never
   raises. It adds **no** idempotency layer: at-least-once with consumer dedupe
   on `eventId` and the conditional mark are the specified behavior.
3. **Convergence deltas (deliberate, additive):** orchestration gains the
   `PublishFailures` metric (same `Galaxy` namespace the hub alarm watches —
   blind-spot closure); service-catalog's `None`-publisher skip becomes uniform;
   product-catalog's single-row API delegates to `[row]`; model-registry's
   env-driven table resolution is preserved; tail logs go through the shared
   `setup_observability()` logger (`CorrelationFilter` + `RedactionFilter`),
   content unchanged (`eventId`/`status`/`error_type`, never the envelope).
4. **Per-service bindings stay; implementations go.** Each service keeps its
   `OUTBOX_TABLE` constant and exposes `OUTBOX = OutboxBinding(...)`, with
   `publish_rows`/`publish_state_change` kept as signature-identical shims so
   the ~25 call sites and all existing tests are untouched.
   `repository.mark_outbox_published` copies are **deleted** from all ten
   repositories (the shared tail marks rows itself); the ten duplicated
   conditional-mark tests — including the two injection-style cases (service-
   catalog `EVIL`, orchestration `hostile`) — move verbatim to py-common, where
   the contract is tested once. This relocation is the only permitted test edit.
5. **Unchanged by construction:** envelope building, in-transaction writes and
   the fail-closed `assert_no_secrets` guard, the event-hub sweeper and hub
   publish boundary, `event_sweep_state`, M2M token paths, table names and the
   `GALAXY_OUTBOX_TABLES` registry, all contracts and infra.

## Consequences

- **Positive:** the recovery contract is structurally identical across all ten
  emitters — drift becomes impossible, not merely unlikely; a future fix to the
  tail lands once; the orchestration alarm blind spot closes; the conditional-mark
  contract is tested once (plus the relocated injection cases) instead of ten
  times; per-service code shrinks to a logic-free binding that cannot drift.
- **Negative / risk:** a semantic defect in the shared tail is platform-wide.
  Mitigated by generalizing the proven canonical form verbatim, shipping the
  py-common error-matrix suite before any service switches, keeping every
  per-service suite green unchanged as a regression net, and migrating one
  service per commit group (reverts stay attributable). Ten `publish_rows` shim
  names remain per service — names without logic, an accepted trade against
  rewriting ~25 call sites on a behavior-preserving change.
- **Neutral:** no schema, contract, infra, IAM or cost change; no new resources;
  no spec deltas (`skip_specs`); the sweeper stays where the specs put it.

## Alternatives

- **Extend `events.py` with the tail instead of a new module** — rejected: mixes
  the in-transaction and post-commit lifecycles in a module every handler imports
  at envelope level, and bloats its test surface.
- **Keep per-service delegating stubs for `repository.mark_outbox_published`**
  (literal zero-test-edit) — rejected: the function would have no production
  caller; plumbing kept alive only by tests is exactly the vestige this refactor
  removes. The relocated scenarios preserve the assertions verbatim.
- **Rewrite all ~25 `publish_rows` call sites to `OUTBOX.publish(...)`** —
  rejected: wider diff, no behavioral gain on a behavior-preserving change.
- **Move the event-hub recovery sweeper into py-common** — rejected (m-1483 D1):
  inverts component ownership; event-hub owns TMF688 delivery, and the sweeper
  is already the single shared recovery path.
- **Extract the domain sweepers (confirm-by, charge-start, jeopardy) too** —
  rejected (m-1483 D1): no shared shape; would couple unrelated domains.
- **Add an idempotency/dedupe layer to the shared tail** — rejected: would change
  specified behavior (consumers dedupe on `eventId`; the conditional mark already
  makes publisher/sweeper races effect-free).