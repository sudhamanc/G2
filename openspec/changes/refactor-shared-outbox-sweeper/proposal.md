# Proposal

## Why

The transactional-outbox event-publish tail — write the event row in the same
transaction as the state change, publish it right after commit through the hub
publish boundary, then conditionally mark it published so the scheduled sweeper
can recover anything left unpublished — is re-implemented almost verbatim in
every event-emitting component. Ten components each carry their own
post-commit publish loop, their own conditional `mark_outbox_published` UPDATE,
and their own outbox-table wiring, and the copies have already drifted in shape:
eight use `publish_rows`, product-catalog uses `publish_state_change`, and
service-catalog inlines the loop. Drift in this plumbing is a correctness risk:
the recovery contract (the sweeper republishes; consumers dedupe on `eventId`;
a publish failure is never fatal) must be identical everywhere it is relied on.

Separately, the data-access layer assembles SQL statements with f-strings —
`f"SELECT {_COLUMNS} FROM …"` column-list statements across nine repositories,
and project-management's `f"… ORDER BY {order_by} …"` — which violates the SQL
safety rule in AGENTS.md §8.4 ("parameterized SQL only. Never build SQL with
f-strings or concatenation") and is the SQL-safety gap flagged by the
2026-12-09 review. Values are already bound parameters and identifiers are
module constants, so there is no injection today, but the pattern is fragile (a
request-derived sort field reaching `order_by` would become one) and duplicated.

## What Changes

- **Shared outbox publish tail in `galaxy_common`.** Add one shared module that
  owns the post-commit publish ordering (publish each committed outbox row via
  the hub publish boundary, conditionally mark it published, and on any failure
  absorb, log and metric it so the scheduled sweeper recovers the row) and the
  conditional "mark published" UPDATE. Every event-emitting component switches
  to this shared implementation and deletes its local `publish_rows` /
  `publish_state_change` / inline loop and its `mark_outbox_published` copy.
- **Shared outbox-table wiring.** Centralize per-component outbox-table name
  resolution and the `OutboxWriter` wiring so the table names stay exactly the
  registry the platform sweeper iterates (`GALAXY_OUTBOX_TABLES`). No outbox
  table schema changes.
- **Safe SQL composition in `galaxy_common.db`.** Add a helper that composes
  statements from validated constant identifiers (column lists, table names,
  sort clauses) without f-strings, validating every identifier against a strict
  allow-list pattern before interpolation. Migrate the nine repositories'
  f-string-built column-list statements — including project-management's
  `order_by` — onto the helper, and add a repository check that rejects
  f-string- or concatenation-built SQL outside the helper.
- No change to any API contract, event envelope, TMF event type name, database
  schema, UI, agent, MCP tool or simulator.

**BREAKING:** none — internal-only refactor; all externally observable behavior
is preserved.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- None. This is a pure hygiene refactor: no spec-level observable behavior
  changes. The event-recovery and outbox contracts are already specified and
  remain true after the refactor — event-hub's *"The outbox sweeper republishes
  unpublished events"* and *"Consumers are idempotent on event id"*, py-common's
  *"State change and event commit atomically via the outbox"* and *"Event
  envelope follows the platform event convention"*, and each emitting
  component's *"…state changes are announced as events"*. No spec text mandates
  the per-component duplication being removed. This change therefore sets
  `skip_specs: true` in `.openspec.yaml`, per the OpenSpec CLI guidance for pure
  refactors (specs describe behavior; if behavior does not change, no spec
  changes). No requirement is invented to satisfy validation.

## Impact

- **Components (AGENTS.md §2.1):** `packages/py-common` (the shared library
  gains the outbox publish tail and the safe-SQL helper); the ten event-emitting
  components switch to it — product-catalog (TMF620), service-catalog (TMF633),
  product-ordering (TMF622/679), service-ordering (TMF641), orchestration
  (TMF701), inventory-sync (TMF637/638/639), party-account (TMF629/632/666),
  billing-bridge (TMF678 shapes), project-management (TMF701/697/646) and
  model-registry (internal). The event-hub (TMF688) recovery sweeper is unchanged.
- **Contracts:** none. No OpenAPI or AsyncAPI file changes — envelopes, TMF
  event type names (`ProductOrderStateChangeEvent`,
  `InventoryUpdateStateChangeEvent`, `BillingInstructionStateChangeEvent`, …)
  and the `correlationid`/`orderid` extensions are emitted identically.
- **Events:** every existing outbox event is still emitted with the same type
  name and correlation semantics; sweeper recovery and consumer dedupe on
  `eventId` are unchanged.
- **Data tables:** no schema change. Each component's `*_outbox` table is kept;
  the shared code operates on the same names listed in `GALAXY_OUTBOX_TABLES`.
- **UIs:** none. **Agents / MCP tools:** none. **Simulators:** none.
- **Tests:** existing per-service tests must keep passing (behavior preserved);
  new library-level contract tests for the shared outbox publisher and the
  safe-SQL helper; a lint/CI guard against f-string-built SQL.

## Out of scope

- The platform outbox **recovery sweeper** itself (scheduled republish +
  quarantine after 5 attempts). It is already centralized in event-hub and is
  the correct home per AGENTS.md §2.4 — it is not duplicated per service and is
  not moved.
- Each component's **domain** sweepers (inventory-sync confirm-by/deadline
  polling, billing-bridge charge-start polling, orchestration jeopardy
  raise/re-invoke). These are service-specific business logic, not outbox
  plumbing.
- The M2M token provider (`m2m.py`) duplication. It is adjacent to the publish
  boundary but each component has a distinct client, audience and secret path;
  it is noted as a follow-up, not folded into this change.
- Any change to event envelope shape, TMF event type names, outbox table schema,
  or the retry/quarantine policy.
- Building CPQ, Cosmos, OSO or NRM themselves (simulate and integrate only).

## Assumptions

- **Scope reading of "outbox sweeper + event-publish code":** the recovery
  sweeper is already shared in event-hub; what is actually duplicated and
  drift-prone is the per-component *publish tail* (`publish_rows` /
  `publish_state_change` / inline loop + `mark_outbox_published` + outbox-table
  wiring). This change extracts that tail into `galaxy_common` and leaves
  event-hub's sweeper as the single recovery path. Downstream agents should not
  go looking for a per-service outbox sweeper to move.
- SQL values are already bound parameters and identifiers are module constants,
  so the SQL work is hardening + centralization (closing the §8.4 gap and
  removing the fragile `order_by` f-string), not fixing a live injection.
- The per-service migration is mechanical and behavior-preserving; the existing
  test suite is the safety net and can be parallelized across components within
  this one change. The two halves (shared outbox publisher; SQL-safety
  hardening) are separable, but the roadmap bundles them as change #25.
- `galaxy_common` is the correct home — it already owns the outbox writer, the
  event envelope and DSQL access — so no new deployable unit is introduced.

## Demo story

This is an internal hygiene change, so the demo is the platform running
unchanged but with less drift risk: place an order and watch the same
state-change events flow through the same outbox → publish → sweeper-recovery
path, now backed by one shared library implementation across every component
instead of ten near-identical copies. On the SQL side, a reviewer sees every
statement composed by a validating helper (no f-string-built SQL) and a CI guard
that proves the rule holds. The showcase point is confidence: the event-recovery
and SQL-safety guarantees are now structurally impossible to diverge between
components.