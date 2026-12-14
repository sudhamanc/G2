# Design: refactor-shared-outbox-sweeper

## Context

See `proposal.md` — Why for motivation. The current state, verified against the code
(2026-12-14):

- **The outbox *recovery* sweeper is already shared.** It exists exactly once, in
  `services/event-hub/src/event_hub/sweeper.py` (scheduled Lambda, iterates the
  `GALAXY_OUTBOX_TABLES` registry, quarantine after 5 attempts). It is the correct
  home per AGENTS.md §2.4 and is **not moved** (board m-1483, D1).
- **The per-component publish tail is duplicated and has drifted.** Ten emitters —
  product-ordering, service-ordering, orchestration, inventory-sync, party-account,
  billing-bridge, project-management, product-catalog, service-catalog,
  model-registry — each carry a post-commit publish loop. Eight use `publish_rows`,
  product-catalog uses a single-row `publish_state_change`, and service-catalog
  inlines the loop inside its `HubEventSink` (a `TransitionSink`/`UnitListener`).
  All ten repositories re-implement the conditional `mark_outbox_published`
  UPDATE (`UPDATE <table> SET published_at = now() WHERE id = %s AND published_at
  IS NULL`; seven via a `_MARK_OUTBOX_PUBLISHED` constant, three inline), and all
  ten re-declare `OUTBOX_TABLE` wiring. Observed drift: **orchestration's tail does
  not record the `PublishFailures` metric** (the other nine do — a real alarm blind
  spot, since the hub alarm watches that metric in the `Galaxy` namespace);
  **service-catalog tolerates a `None` publisher** (skip-with-log) while the others
  assume a publisher is always present; **model-registry resolves its table name
  from `GALAXY_OUTBOX_TABLE`** (env, set by the stack) while the others hard-code
  the constant.
- **`galaxy_common` already owns the in-transaction half**: `events.py` provides
  `EventSpec`, the CloudEvents envelope, the `Publisher` protocol, `HubPublisher`
  (hub publish boundary, ADR-0001) and `OutboxWriter` (same-transaction insert with
  the fail-closed `assert_no_secrets` guard). `db.py` provides `Executor`,
  `ConnectionProvider` and the OCC-retrying `transaction()`. The post-commit tail
  is the only missing piece.
- **SQL safety gap (AGENTS.md §8.4).** Nine repositories build SQL with
  f-strings: column-list interpolation (`f"SELECT {_COLUMNS} FROM …"`) across
  product-ordering, service-ordering, orchestration, inventory-sync, billing-bridge,
  service-catalog, integration-hub and product-catalog; project-management adds an
  `ORDER BY {order_by}` interpolation in its shared `_paged_query` plus
  f-string-built INSERT column/value lists; integration-hub additionally
  interpolates a runtime-joined `WHERE {where}` fragment (today fixed literals).
  Values are bound parameters and identifiers are module constants, so nothing is
  injectable today — the pattern is fragile and duplicated, not broken. Note the
  SQL set and the emitter set differ: **integration-hub is SQL-hardening-only** (no
  outbox tail), and **party-account and model-registry carry no f-string SQL**.
- **Check infrastructure.** The repository has no GitHub Actions; checks run through
  `npm run check` → `scripts/workspace-tasks.mjs` (per-workspace lint/typecheck/
  test) and a bare root `uv run pytest` that collects every cross-cutting tree under
  `tests/` (contract, security, integration, …). Any new repository-wide guard must
  plug into one of those two, not into new CI infrastructure.
- Constraints: behavior preservation is the contract (no API, event-envelope, TMF
  event type, schema, UI, agent or contract change — `skip_specs: true`, proposal
  Capabilities); `galaxy_common` is the sanctioned home (it already owns the outbox
  writer, envelope and DSQL access); no new deployable unit, no new AWS resource.

## Goals / Non-Goals

**Goals:**

- One shared implementation of the post-commit publish tail (publish → conditional
  mark → absorb-and-log failures → sweeper recovers) in `galaxy_common`, with
  per-component wiring reduced to an irreducible, logic-free binding.
- The recovery contract (at-least-once, consumer dedupe on `eventId`, publish
  failure never fatal, sweeper republish, quarantine after 5) structurally
  identical in all ten emitters — drift becomes impossible, not just unlikely.
- Converge the observed deviations onto the canonical semantics (metric emitted
  everywhere; `None`-publisher handled uniformly) — each convergence is additive
  observability or already-specified behavior, never a behavior regression.
- One validated SQL-composition helper in `galaxy_common.db` (column lists, table
  names, ORDER BY terms) plus a repository guard that fails the build on
  f-string/concatenation-built SQL outside the helper.
- Existing per-service test suites stay green at every migration step; the only
  permitted test edits are the mechanical relocation of the ten duplicated
  conditional-mark tests (scenarios move verbatim to py-common).

**Non-Goals:**

- Moving, re-implementing or altering the event-hub recovery sweeper, the hub
  publish boundary, or `event_sweep_state` bookkeeping (m-1483 D1).
- Touching domain sweepers: inventory-sync confirm-by/deadline polling,
  billing-bridge charge-start polling, orchestration jeopardy raise/re-invoke —
  service-specific business logic, not outbox plumbing (m-1483 D1).
- The per-component `m2m.py` token providers (m-1483 D4; each has a distinct
  client/audience/secret path per ADR-0003) — recorded follow-up.
- Any change to event envelope shape, TMF event type names, outbox table schema,
  retry/quarantine policy, contracts (`contracts/openapi`, `contracts/asyncapi`),
  infra (`infra/` — no CDK change: table names and env wiring stay as they are).
- The event-hub **demo** publisher (`event_hub/demo/publisher.py`) — demo
  scaffolding with its own `demo_outbox`, not a platform emitter; left as-is.
- Splitting the two halves into separate changes (roadmap #25 bundles them; the
  proposal notes they are separable — the migration plan below keeps them as
  separate phases within this one change so the bundling costs nothing).

## Decisions

Adopted scope per board m-1483 (product-analyst D1–D4) — adopted in-thread with
verification evidence. Two ADRs record the significant decisions:
**ADR-0032** (shared outbox publish tail) and **ADR-0033** (validated SQL
composition + repository guard).

### D-H1 — One shared tail in a new `galaxy_common/outbox.py`, bound per component via `OutboxBinding`

A new module `galaxy_common/outbox.py` (imports from `events.py` only — no cycle;
`events.py` keeps owning envelope + in-transaction writer, the new module owns the
post-commit phase) provides:

- `OutboxBinding` — frozen dataclass holding the three irreducible per-component
  configuration values: `table: str` (the registry key, e.g. `product_ordering_outbox`),
  `publisher: Callable[[], Publisher | None]` (a **factory**, resolved per publish
  call — service tests swap the `deps` seam between calls, and service-catalog's
  publisher may be `None`), and an optional `provider_default: ConnectionProvider | None`.
  It owns the single `OutboxWriter(table)` instance.
- `OutboxBinding.write(conn, spec, *, correlation_id) -> OutboxRow` — thin pass-through
  to the owned writer (centralizes the `OutboxWriter` wiring D1 calls for; identical
  fail-closed `assert_no_secrets` semantics, unchanged).
- `OutboxBinding.publish(rows, *, provider=None) -> None` — the tail, with the
  canonical error semantics of D-H2. Never raises.
- The shared conditional mark lives here too: `mark_outbox_published(conn, row_id,
  table)` composing `UPDATE {table} SET published_at = now() WHERE id = %s AND
  published_at IS NULL` through the D-H4 safe-SQL helper (table validated; `row_id`
  bound). The event-hub sweeper keeps its own copy of this statement — it is the
  recovery owner and out of scope (D-H6); the statements are textually identical.

Why a new module rather than extending `events.py`: `events.py` is imported at the
envelope level by every handler path; splitting the post-commit lifecycle phase
keeps the two phases' tests independent and both modules focused. Alternatives
rejected: extend `events.py` (bloats a module ten services import; mixes the
in-transaction and post-commit lifecycles); a per-service mixin/base class
(re-introduces the duplication).

### D-H2 — Error semantics converge on the canonical shape (the 8-service `publish_rows` form wins)

The shared tail, per row, in write order:

1. Resolve the publisher (factory call). `None` → warn-log "no hub publisher
   configured; the sweeper will publish", skip the row (service-catalog's current
   behavior, made uniform; the other nine never hit this in production).
2. `publisher.publish(row.envelope)`.
   - `HubPublishError` → warn-log (`eventId`, `status`) + `PublishFailures` metric
     + continue to the next row.
   - any other exception → warn-log (`eventId`, `error_type`) + `PublishFailures`
     metric + continue.
3. On success: the conditional mark in **its own** `db.transaction(work,
   provider=…)` — one small transaction per row, exactly as today (batching the
   marks would change the OCC/race shape; behavior preservation wins). Marking
   failure → warn-log + absorb (the sweeper republishes; consumers dedupe).
4. The function never raises; the API response is unaffected (the state change
   already committed).

Consequences of convergence, each deliberate:

- **orchestration gains the `PublishFailures` metric** (its tail today logs only).
  This closes a real alarm blind spot: the hub sweeper's alarm watches
  `PublishFailures`, and every Galaxy Python Lambda sets
  `POWERTOOLS_METRICS_NAMESPACE=Galaxy` (`infra/lib/constructs/galaxy-python-function.ts`),
  so the shared module's metric lands in the same namespace and the existing alarm
  picks it up with no infra change. Additive observability, not a behavior change.
- **product-catalog's single-row `publish_state_change`** becomes a shim delegating
  to the sequence API (`[row]`); signature preserved.
- **service-catalog's `None`-publisher skip** becomes uniform tail behavior; its
  `HubEventSink` lifecycle (pending accumulation, `attempt_started`/`aborted`
  clearing, publish-on-`committed()` in write order) stays service-specific glue
  whose `_publish` body delegates to `OUTBOX.publish([row])`.
- **model-registry's env-driven table** is preserved: `outbox_table()` stays; the
  binding receives the resolved constant (import-time resolution today, unchanged).
- **Log text converges** to the shared module's wording (no test asserts exact tail
  log text — verified; project-management's suite asserts behavior only). Tail logs
  go through `setup_observability()`'s logger, so `CorrelationFilter` stamps
  `correlation_id` on every record (AGENTS.md §8.5) and `RedactionFilter` applies
  (§8.6). Log content stays minimal — `eventId`/`status`/`error_type`, never the
  envelope or payload.

Idempotency: the tail keeps at-least-once semantics — it adds **no** idempotency
layer of its own. Idempotency is consumer-side (dedupe on `eventId`, envelope `id`
== row id) and the conditional mark makes publisher/sweeper races effect-free.
Adding a dedupe layer here would change specified behavior (event-hub:
"Consumers are idempotent on event id").

### D-H3 — Per-service bindings stay; the duplicated *implementations* go; names and signatures preserved

Each emitting service keeps, in its `events.py`: the `OUTBOX_TABLE` constant (the
registry key — asserted by existing tests), a module-level `OUTBOX =
OutboxBinding(table=OUTBOX_TABLE, publisher=deps.get_publisher)`, and its
`publish_rows(rows, *, provider)` / `publish_state_change(row, *, provider)` as
**signature-identical two-line shims** delegating to `OUTBOX.publish(...)`. The
~25 production call sites (`accept.py`, `writes.py`, `projection.py`,
`plan_builder.py`, …) and all their tests are untouched.

`repository.mark_outbox_published` and its SQL constant are **deleted from all ten
repositories** — after the switch, the shared tail marks rows itself, so the
repository copies have no production caller left; keeping two-line delegations
whose only callers would be tests is exactly the vestigial plumbing this refactor
exists to remove. The duplicated conditional-mark tests (one per service, ~11 call
sites, including service-catalog's `EVIL` and orchestration's `hostile`
injection-style cases and service-catalog `test_guards.py`'s combined assertion)
move **verbatim** to the py-common suite, where the contract is tested once. This
is the only permitted per-service test edit; every other existing test passes with
zero edits (see Migration Plan). Alternative rejected: keep delegating repository
functions for literal zero-test-edit compliance — rejected as dead code sustained
by tests (the scenarios are preserved, relocated, and strengthened by testing the
shared implementation every service actually calls).

### D-H4 — Validated SQL composition helper in `galaxy_common.db`

Additions to `galaxy_common/db.py` (the handoff's named home; the public surface
lives there):

- `SQL_IDENTIFIER_RE = ^[a-z_][a-z0-9_]*$` — the same identifier family already
  used by `events._TABLE_NAME_RE` and the sweeper's `TABLE_NAME_RE`.
- `safe_identifier(name)` — validated pass-through; **raises `ValueError` on any
  mismatch (fail closed)**.
- `column_list(*columns)` — validated, `, `-joined column list.
- `order_by_clause(*terms)` — validated ORDER BY terms: bare identifier or
  identifier + optional `ASC`/`DESC` (covers project-management's
  `"generated_at DESC"`), comma-joined.
- `select_from(columns, table, *, where=None, order_by=None)` — composes a SELECT
  from validated identifiers; `where`/`order_by` arrive as sequences of fixed
  module-constant fragments joined with `AND`/`, ` inside the helper.

Semantics, stated honestly: the helper's **runtime** validation covers the
identifier surface (columns, tables, ORDER BY terms) — the surface that would
become an injection vector if a request-derived value ever reached it (project-
management's `order_by` is the one place a step in that direction was possible;
after migration, a dynamic or malformed sort term is rejected at composition
time). WHERE/SET fragments stay fixed literals with `%s`-bound values; the
guarantee that they never become dynamic is **structural** — the D-H5 guard
rejects f-string/concatenation-built SQL everywhere outside the helper, so a
fragment can only ever be a plain literal or module constant. The shared outbox
mark (D-H1) itself composes through this helper — the helper is dogfooded from
day one. Alternative rejected: an ORM/query-builder layer — far beyond a hygiene
refactor's scope and risk budget.

### D-H5 — Repository guard: a pytest AST check in the existing check flow (no new CI infra)

A new cross-cutting pytest tree (e.g. `tests/repo/`, collected by the bare root
`uv run pytest` and therefore by the existing `npm run check` flow) scans
production sources — `services/*/src`, `packages/*/src`, `simulators/*/src` — and
fails on any f-string (`JoinedStr`), `+` concatenation (`BinOp`), `str.format()`
or `%`-formatting whose literal content is SQL-shaped (contains/starts with SQL
keywords such as `SELECT`, `INSERT INTO`, `UPDATE … SET`, `DELETE FROM`,
`ORDER BY`, `WHERE`, `FROM … VALUES`), outside an explicit allow-list. Details
fixed at LLD: exact keyword heuristic, `tests/` exclusion (fixtures legitimately
contain hostile SQL strings — the moved injection tests are in tests), and per-node
failure messages naming file/line.

Allow-list policy — small, explicit, commented, cannot silently grow:

- the helper module itself (`galaxy_common/db.py`);
- `services/event-hub/src/event_hub/sweeper.py` — its two `{table}` interpolations
  are regex-validated per D9/T-7 and the sweeper is out of scope (m-1483 D1);
  migrating them to the helper is a noted optional follow-up, not this change.

Rationale for pytest over a ruff rule or a standalone script: ruff has no custom
rules; the repository has no GitHub Actions to wire; the root pytest invocation is
already the cross-cutting check home (tests/security, tests/contract exist
alongside) and gives per-file failure messages. Alternative rejected: a bespoke
lint script in `scripts/` — acceptable but adds a second check mechanism for no
gain.

### D-H6 — What stays service-specific, and why

- **Domain sweepers** (inventory-sync confirm-by/deadline polling,
  billing-bridge charge-start polling, orchestration jeopardy raise/re-invoke):
  business logic with no shared shape; extracting them would couple unrelated
  domains (m-1483 D1, adopted).
- **EventSpec construction** per service (`create_event_spec`, `state_change_spec`,
  …): the TMF event type, payload shape and subject semantics are domain data
  (e.g. product-catalog's subject = specification **version** id with no
  `orderid`; product-ordering's events are all order-scoped). This is the
  component's TMF contract surface, not plumbing.
- **Per-component `m2m.py`** (m-1483 D4): distinct client/audience/secret path per
  ADR-0003; the binding consumes each component's publisher factory and never
  touches token acquisition.
- **event-hub recovery sweeper + hub publish boundary**: the single recovery path
  and the single publish entry; unchanged (D1).
- **service-catalog's `HubEventSink` lifecycle**: the `TransitionSink`/
  `UnitListener` glue (pending rows cleared on abort/retry, published on commit)
  is service-specific orchestration of *when* the tail runs; only the tail body
  moves.
- **event-hub demo publisher**: demo scaffolding, not a platform emitter.

### D-H7 — Migration shape: py-common first, canonical emitters first, deviants last, guard last

Phase order A → B → C → D with one service (or repository) per commit group and
per-service suites green at every step (Migration Plan). Deviants go last so the
shared tail is proven across the six canonical emitters before the three
structurally-different ones (product-catalog single-row, model-registry
env-table, service-catalog sink) adopt it. The SQL phase follows the outbox phase
(different repository sets, single-concern commits each). The guard lands last
(D), after the nine repositories are migrated, so it is green on arrival; an
alternative of landing it at the start of phase C with a shrinking allow-list of
not-yet-migrated files is acceptable to the delivery planner but not required.

## Risks / Trade-offs

- **[A semantic bug in the shared tail now affects all ten emitters at once
  (concentration risk)]** → Mitigation: the tail is a near-verbatim generalization
  of the eight-service canonical form; the canonical py-common test suite covers
  the full error matrix (hub error, unexpected exception, `None` publisher,
  marking failure, per-row isolation, write order) *before* any service switches;
  every per-service suite stays green unchanged as a second net; roll-forward per
  commit group makes any regression attributable to exactly one service.
- **[A per-service suite accidentally passes while the migration broke call-site
  wiring]** → Mitigation: the suites exercise `events.publish_rows` through the
  real domain modules (accept/write/projection flows), not just the function in
  isolation; the shim keeps the exact signature, so a mis-wired binding fails
  loud at import/call time, not silently.
- **[Deleting `repository.mark_outbox_published` breaks a test nobody inventoried]**
  → Mitigation: the full test inventory was taken during design (one conditional-mark
  test per service, ~11 call sites, including the two injection-style cases and
  service-catalog's combined guard test); the LLD re-verifies with a grep before
  the first deletion commit, and the guard phase re-runs every suite.
- **[The guard produces false positives (SQL-shaped strings that are not SQL) or is
  bypassed by indirect construction]** → Mitigation: the heuristic requires
  SQL-shaped literal content; `tests/` is excluded; the allow-list is explicit and
  commented. A determined bypass (helper-built from runtime pieces) is out of the
  guard's stated contract — the helper's fail-closed identifier validation is the
  runtime backstop, and code review owns the residual. The guard's purpose is to
  make the §8.4 rule structurally visible and regression-proof, not to be an
  un-bypassable sandbox.
- **[Convergence changes observability shape (orchestration now emits
  `PublishFailures`; log wording unifies)]** → Accepted, deliberate: the metric is
  the platform-standard one in the `Galaxy` namespace the existing hub alarm
  already watches (blind-spot closure is a fix, not a regression); no test asserts
  exact log text; alarms/dashboards keyed on metric name + namespace are unaffected.
- **[Ten migration commit groups in one branch lengthen the change and risk
  merge conflicts with the parallel wave]** → Mitigation: one service per commit
  group keeps each diff small and reviewable; the per-service files touched
  (`events.py`, `repository.py`, one test file) are disjoint across services;
  py-common's additions are new modules/symbols, not edits of hot lines.
- **[Trade-off: shims keep ten `publish_rows` names alive]** → The names are
  bindings, not implementations; there is no logic left in them to drift. The
  alternative (rewriting ~25 call sites) buys nothing behaviorally and widens the
  diff on a behavior-preserving change.

## Migration Plan

No schema, contract, infra or data migration — code-only, single branch
(`change/refactor-shared-outbox-sweeper`), deployed to dev only after the factory
gate. Rollback = revert the commit groups (each is independently revertible;
nothing persisted changes shape). Phases:

- **Phase A — py-common core (1 commit group).** Add `galaxy_common/outbox.py`
  (`OutboxBinding`, tail, shared mark) and the `galaxy_common.db` SQL-composition
  helper; migrate `OutboxWriter`'s own INSERT to the helper; add the canonical
  py-common test suite (error matrix + the ten relocated conditional-mark
  scenarios verbatim, including both injection-style cases). py-common suite
  green; no service touched.
- **Phase B — outbox migration, one service per commit group (10 groups),
  canonical first, deviants last:** product-ordering → service-ordering →
  orchestration (metric convergence visible here) → inventory-sync → party-account
  → billing-bridge → project-management (largest suite) → product-catalog
  (single-row shim) → model-registry (env-table) → service-catalog (sink `_publish`
  delegation). Per group: add the `OUTBOX` binding, reduce `publish_rows`/
  `publish_state_change` to shims, delete the repository mark copy + SQL constant,
  delete the relocated duplicate test (scenario already lives in py-common from
  Phase A — the suite is green *before* the deletion within the same group).
  Per group: `uv run pytest` for that service green, zero non-relocated test edits.
- **Phase C — SQL migration, one repository per commit group (9 groups):**
  column-list-only repositories first (product-catalog — 2 statements; then
  product-ordering, service-ordering, orchestration, inventory-sync,
  billing-bridge, service-catalog), then the two composition-heavy cases last
  (integration-hub's `WHERE {where}` fragment joining, project-management's
  `_paged_query` ORDER BY + INSERT lists). Behavior identical: generated SQL text
  must be byte-for-byte the same shape (values stay `%s`-bound); repository tests
  green per group.
- **Phase D — guard (1 commit group).** Add `tests/repo/` guard with allow-list =
  {helper module, event-hub sweeper}; root `uv run pytest` + `npm run check` green;
  deliberately reintroducing one f-string SQL makes it fail (demonstrated in the
  test report).
- **Exit:** every spec scenario unchanged (no spec deltas — `skip_specs`); all
  service suites, py-common suite, contract suites and the guard green; coverage
  threshold on changed packages (py-common gains the relocated + new tests).

## Open Questions

Deferrable — none changes the approach, the specs or the task breakdown:

1. Whether to migrate the event-hub sweeper's two `{table}` interpolations to the
   helper as a **follow-up** change (allow-listed here per D1; would shrink the
   allow-list to the helper alone).
2. Whether per-service write helpers switch to `OUTBOX.write(...)` in their Phase B
   group or stay on `OutboxWriter(table=OUTBOX_TABLE)` (cosmetic; both are
   behavior-identical — the binding owns the same writer).
3. Final guard tree name/location (`tests/repo/` vs extending an existing
   cross-cutting tree) and the exact SQL-shape heuristic.

## High-level design

No runtime architecture changes: this refactor moves code between an existing
library and existing services. The diagrams below make the before/after ownership
and the unchanged recovery path explicit.

### Component view

```mermaid
flowchart TB
    subgraph EM["Event-emitting components (10) — MODIFIED: tail bodies → shims, repository mark copies deleted"]
        PO["product-ordering"]
        SO["service-ordering"]
        ORCH["orchestration"]
        INV["inventory-sync"]
        PA["party-account"]
        BB["billing-bridge"]
        PM["project-management"]
        PC["product-catalog"]
        SC["service-catalog (HubEventSink glue stays)"]
        MR["model-registry (env-driven table)"]
    end

    subgraph PYC["packages/py-common (galaxy_common) — MODIFIED"]
        OUTBOX["outbox.py — NEW: OutboxBinding + publish tail + shared conditional mark"]
        DB["db.py — MODIFIED: validated SQL-composition helper (NEW symbols); OutboxWriter INSERT migrated"]
        EV["events.py — existing: EventSpec, envelope, OutboxWriter, Publisher, HubPublisher"]
        OBS["observability.py — existing: CorrelationFilter + RedactionFilter logger"]
    end

    subgraph HUB["event-hub — UNCHANGED (m-1483 D1)"]
        SW["recovery sweeper — scheduled Lambda, GALAXY_OUTBOX_TABLES registry, quarantine after 5"]
        BND["hub publish boundary — validate rules 0–6 → PutEvents (ADR-0001)"]
    end

    DSQL[("Aurora DSQL — per-component *_outbox tables (schema unchanged) + domain tables")]
    EB["EventBridge custom bus"]
    CONS["Consumers — projections, Studio, read models (dedupe on eventId)"]
    M2M["per-component m2m.py — UNCHANGED (D4): distinct client/audience/secret each"]
    GUARD["tests/repo SQL-safety guard — NEW pytest check (root uv run pytest / npm run check)"]

    PO & SO & ORCH & INV & PA & BB & PM & PC & SC & MR -->|"in-transaction write (unchanged)"| EV
    PO & SO & ORCH & INV & PA & BB & PM & PC & MR -->|"post-commit publish via shim"| OUTBOX
    SC -->|"sink.committed() → _publish delegates"| OUTBOX
    OUTBOX -->|"table validated + composed via helper"| DB
    OUTBOX -->|"correlation-stamped, redacted logs"| OBS
    OUTBOX -->|"envelope + Bearer token"| BND
    OUTBOX -.->|"PublishFailures metric, namespace Galaxy (all 10 now)"| EB
    EV -->|"INSERT (same tx as state change)"| DSQL
    OUTBOX -->|"conditional UPDATE published_at"| DSQL
    M2M -.->|"token"| BND
    BND --> EB --> CONS
    SW -->|"scan registry tables, republish, sweep-state bookkeeping"| DSQL
    SW --> BND
    GUARD -.->|"fails f-string/concat SQL outside helper + sweeper allow-list"| EM
    GUARD -.-> PYC
```

New: `galaxy_common/outbox.py`, the `galaxy_common.db` helper symbols, the
`tests/repo` guard, and the per-service `OUTBOX` bindings. Everything else is
existing and unchanged in behavior; the event-hub sweeper, hub boundary, envelopes,
tables, M2M identities and infra are untouched.

### Responsibilities and TMF mapping

No TMF surface is added, removed or changed. The mapping records who does what in
this change and which TMF events each emitter's tail carries (all unchanged —
authoritative lists live in `contracts/asyncapi/<component>.yaml`).

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `packages/py-common` | **Owns the shared post-commit publish tail** (`OutboxBinding`, canonical error semantics, conditional mark) and the validated SQL-composition helper; owns the relocated conditional-mark contract tests | none (library; implements AGENTS.md §2.4 outbox ordering) | py-common (planned-baseline spec; no delta — `skip_specs`) |
| event-hub | Unchanged: recovery sweeper (registry scan, republish, quarantine after 5), hub publish boundary, `event_sweep_state` | TMF688 hub/listener (delivery) | `event-hub` |
| product-ordering | Binding + shim; deletes tail copy + mark copy | TMF622 ProductOrder / CancelProductOrder state-change events | `product-ordering` |
| service-ordering | Binding + shim; deletes tail copy + mark copy | TMF641 ServiceOrder + DecompositionFailed events | `service-ordering` |
| orchestration | Binding + shim; deletes tail copy + mark copy; **gains `PublishFailures` metric** (convergence) | TMF701 plan/item + order rollup events | `orchestration` |
| inventory-sync | Binding + shim; deletes tail copy + mark copy (domain confirm-by sweeper stays) | TMF637/638/639 InventoryUpdate + type state-change events | `inventory-sync` |
| party-account | Binding + shim; deletes tail copy + mark copy | TMF629/632/666 party sync events | `party-account` |
| billing-bridge | Binding + shim; deletes tail copy + mark copy (charge-start sweeper stays) | TMF678-shape BillingInstruction state-change events | `billing-bridge` |
| project-management | Binding + shim; deletes tail copy + mark copy; SQL migration incl. `_paged_query` ORDER BY | TMF701/697/646 + customerProject events | `project-management` |
| product-catalog | Binding + single-row shim; deletes tail copy + mark copy | TMF620 ProductSpecificationStateChangeEvent | `product-catalog` |
| service-catalog | `HubEventSink` lifecycle glue stays; `_publish` delegates to shared tail; deletes mark copy | TMF633 spec/pattern/rule state-change events | `service-catalog`, `fulfillment-patterns` |
| model-registry | Binding with env-resolved table; deletes tail copy + mark copy | internal (ModelProfileStateChange, AgentModelBindingChange) | `model-registry` |
| integration-hub | **SQL hardening only** (no outbox tail); `WHERE {where}` fragment migration | TMF652/640 southbound (untouched) | `integration-hub` |

### Key flows

The orchestration **plan coordinator and plan-item durable executions are not
part of this change** — orchestration appears only as an emitter; `plan_builder.py`
keeps calling `events.publish_rows(...)`, which is now a shim. No durable-execution
step design changes.

**1. Sync path (unchanged behavior — every emitter, request-driven):**

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller (CPQ / UI / agent tool)
    participant H as Service handler (Lambda, correlation active)
    participant D as Aurora DSQL (domain table + *_outbox, one tx)
    participant B as OutboxBinding.publish (galaxy_common.outbox)
    participant P as HubPublisher (per-component M2M token, unchanged)
    participant HB as event-hub publish boundary
    participant EB as EventBridge bus
    participant CO as Consumer (dedupe on eventId)

    C->>H: command (sync REST or async queue)
    H->>D: BEGIN — state change + OutboxWriter.write(row) (assert_no_secrets first)
    D-->>H: COMMIT (atomic; row id == envelope eventId)
    H->>B: publish([row], provider=deps.get_provider())
    B->>P: publish(envelope)
    P->>HB: POST GALAXY_HUB_PUBLISH_URL (Bearer)
    HB->>EB: validate rules 0–6 → PutEvents
    HB-->>P: 2xx
    B->>D: own tx — UPDATE <table> SET published_at=now() WHERE id=%s AND published_at IS NULL
    B-->>H: return (never raises)
    H-->>C: 2xx (response unaffected by publish outcome)
    EB-->>CO: CloudEvents envelope (type=galaxy.<component>.<EventType>)
```

**2. Async recovery path (event-hub sweeper — UNCHANGED, shown for completeness):**

```mermaid
sequenceDiagram
    autonumber
    participant SC as EventBridge Scheduler (rate 1 min)
    participant SW as event-hub sweeper (unchanged)
    participant D as DSQL — *_outbox tables per GALAXY_OUTBOX_TABLES
    participant HB as hub publish boundary
    participant EB as EventBridge bus

    SC->>SW: scheduled run
    loop each registered table (per-table containment)
        SW->>D: eligible rows: published_at IS NULL AND created_at < now()-delay, not quarantined, LIMIT 100
        loop each row
            SW->>HB: re-validate (rules 0–6 + secrets guard, RS-03) + publish
            alt success
                SW->>D: conditional mark published; delete event_sweep_state row
            else failure
                SW->>D: event_sweep_state attempts+1 (quarantine after 5 consecutive)
            end
        end
    end
    HB->>EB: accepted envelopes reach consumers
```

**3. Failure path (the shared tail's error semantics — D-H2):**

```mermaid
sequenceDiagram
    autonumber
    participant H as Service handler (row already committed)
    participant B as OutboxBinding.publish (shared tail)
    participant P as HubPublisher
    participant D as DSQL (component *_outbox)
    participant SW as event-hub sweeper (next run)
    participant CO as Consumer

    H->>B: publish([row])
    alt HubPublishError (hub 400/5xx)
        B->>B: warn-log (eventId, status) + PublishFailures metric → next row
    else unexpected exception
        B->>B: warn-log (eventId, error_type) + PublishFailures metric → next row
    else publisher factory returns None
        B->>B: warn-log "no hub publisher configured; the sweeper will publish" → skip row
    else publish succeeded
        B->>D: own tx — conditional mark published_at
        alt marking fails (OCC exhausted, connection loss)
            B->>B: warn-log; absorb (row stays unpublished)
        end
    end
    Note over B: function never raises; one failing row never blocks later rows
    SW->>D: next sweep — row still unpublished → republish
    Note over CO: double publish (publish ok, mark lost) is effect-free — dedupe on eventId
```

**4. SQL-composition path (build-time, for completeness):** repository code calls
`galaxy_common.db` helpers (`column_list`, `order_by_clause`, `select_from`, the
shared mark) with module-constant identifiers; the helper validates each
identifier against `SQL_IDENTIFIER_RE` and **raises `ValueError` fail-closed** on
anything else — so a request-derived value reaching a sort field or column list
errors at composition time instead of ever reaching SQL text. The `tests/repo`
guard rejects f-string/concatenation-built SQL outside the helper (and the
allow-listed sweeper) at check time.

### Events

**Produced: none new; none changed.** Every outbox event keeps its exact type
name, envelope shape, `source`, `subject` and `correlationid`/`orderid`
extensions — the authoritative lists are the unchanged `contracts/asyncapi/*.yaml`
files (e.g. product-ordering's four `ProductOrder*`/`CancelProductOrder*` events,
product-catalog's `ProductSpecificationStateChangeEvent`, inventory-sync's
`InventoryUpdateStateChangeEvent`, billing-bridge's
`BillingInstructionStateChangeEvent`, model-registry's
`ModelProfileStateChangeEvent`/`AgentModelBindingChangeEvent`, …). The tail only
changes *who runs the publish loop*, not *what is published*: envelopes are built
by the unchanged `build_envelope`/`OutboxWriter` path before commit.

**Consumed: none new.** The tail does not consume events. The sweeper (unchanged)
remains the only republisher; consumers keep deduping on `eventId`.

One observable delta, additive: orchestration's publish failures now emit the
`PublishFailures` custom metric like the other nine (D-H2) — no event contract
impact.

### Data ownership

| Data | Owner | Change in this refactor |
|---|---|---|
| `*_outbox` tables (one per emitting component) | each component (schema from py-common `OUTBOX_DDL`; names are the `GALAXY_OUTBOX_TABLES` registry) | **none** — no schema change; the shared tail writes only `published_at` on the owning component's table, via the same conditional UPDATE |
| `event_sweep_state` (attempt bookkeeping, quarantine) | event-hub | none |
| domain tables (orders, plans, specs, …) | each component | none (SQL composition hardened; statements semantically identical) |
| outbox DDL + envelope convention | py-common | unchanged (Phase A adds the tail module *around* it, not inside it) |

No read models or projections change; UIs keep reading event-fed projections
exactly as before.

### Integration

- **Systems touched:** none new. The only integration edge the tail uses is the
  existing hub publish boundary (`POST GALAXY_HUB_PUBLISH_URL`, Bearer token from
  the component's unchanged `m2m.py` — ADR-0001/0003). Transport, auth, timeouts
  and retry layering are identical.
- **Simulators:** no simulator behavior changes; the demo path (order → events →
  sweeper recovery) runs on the same wires.
- **System registry / onboarding:** untouched.
- **Infra:** no CDK change — `GALAXY_OUTBOX_TABLES`, `GALAXY_OUTBOX_TABLE`
  (model-registry), `GALAXY_HUB_PUBLISH_URL` and `POWERTOOLS_METRICS_NAMESPACE`
  env wiring all stay as deployed.

### Agents and MCP

**None.** No MCP tool, AgentCore Gateway surface, ADK agent, model profile or
eval set changes. Agents that place orders or inspect plans observe identical
events and identical API responses.

### Security

Trust boundaries and deltas for the security reviewer's threat model:

- **SQL injection surface (the point of the hardening):** all interpolated SQL
  identifiers (tables, columns, ORDER BY terms) are module constants or
  CDK-managed env values — never request-derived. The helper validates every
  identifier against `SQL_IDENTIFIER_RE` and fails closed (`ValueError`); the
  guard makes f-string/concatenation-built SQL a build failure outside the
  helper. Project-management's `ORDER BY {order_by}` was the one construct a
  step away from request-derived (callers pass constants today); after migration
  a dynamic sort term cannot compose at all. Values remain `%s`-bound everywhere.
  The two existing injection-style tests (service-catalog `EVIL`, orchestration
  `hostile` row ids) move verbatim to py-common and now guard the *shared* mark.
- **Concentration (new surface):** one shared tail is now the publish path for
  all ten components — a semantic defect there is platform-wide. Mitigations:
  canonical-form generalization, the pre-migration py-common error-matrix suite,
  unchanged per-service suites as regression nets, per-service commit groups.
- **Guard allow-list integrity:** the allow-list (helper module + event-hub
  sweeper) must stay explicit and commented; widening it is a review-visible
  diff, never a silent config.
- **Logging:** tail logs carry `eventId`, `status`/`error_type` only — never the
  envelope or payload (no secrets, no PII); the shared logger runs
  `CorrelationFilter` (every record carries `correlation_id`, §8.5) and
  `RedactionFilter` (§8.6). In-transaction behavior is unchanged:
  `assert_no_secrets` still runs **before** any row is written (fail closed).
- **Auth/secrets:** no change — publisher tokens stay in each component's
  `m2m.py` → Secrets Manager; no new credential paths, no new network egress
  (the hub URL is the existing env-configured boundary); SSRF posture unchanged
  (the tail calls only the configured hub publish URL, never user input).
- **Recovery integrity:** sweeper re-validation at the hub boundary (RS-03,
  defense in depth) and quarantine-after-5 are unchanged; the refactor cannot
  weaken them because it does not touch them.

### NFRs

- **Latency:** unchanged. Publishing is already post-commit on the request path;
  per-row cost stays one hub HTTP publish + one small conditional-UPDATE
  transaction (per-row marking preserved — no batching change). No new network
  hops, no new serialization.
- **Showcase volumes:** unchanged — demo-scale order traffic; the sweeper's
  `LIMIT 100`/run, delay and quarantine policy are untouched.
- **Availability:** publish failure never fails a request (unchanged);
  at-least-once delivery with consumer dedupe on `eventId` (unchanged); the
  sweeper remains the single recovery path with per-table containment (unchanged).
- **Idle cost:** **zero new resources** — no new Lambdas, schedulers, queues or
  tables; the shared code runs inside the existing ten services' Lambdas; the
  event-hub sweeper (existing `rate(1 minute)` Lambda) is unchanged. Nothing in
  this change introduces or increases an hourly charge.
- **Observability:** `PublishFailures` metric name + `Galaxy` namespace unchanged
  (existing hub alarm keeps working; orchestration's blind spot closes);
  correlation ids on every tail log line (strengthened — previously depended on
  each service's logger setup).

### AWS fit

- **Services used:** none new. Code-only change inside existing us-east-2 Lambda
  functions (`galaxy_common` ships within each service bundle) and the existing
  check flow.
- **AGENTS.md §7 conformance:** us-east-2 only (no new resources anywhere); no
  VPC/NAT-bound services; no cross-Region features; Free-plan friendly (no MSK/
  Kinesis/Neptune/MemoryDB — nothing messaging-related is added at all); no
  always-on compute added (the one scheduled Lambda is pre-existing and unchanged).
- **Cost:** no resource additions → no cost delta; tags unaffected (no new
  resources to tag).
- **IAM:** no role or policy changes (no new invocation edges — the tail calls the
  same hub boundary the per-service tails called).

## Detailed design

<!-- Owned by technical-designer: contract-free (no contracts/ change), DSQL DDL
     (none — no schema change), the py-common module/test layout, the guard's exact
     AST heuristic and tree location, per-commit-group diffs. -->

### For detailed design

Questions this HLD leaves to the technical designer (none reopens a spec or the
approach):

1. Exact helper API surface in `galaxy_common.db`: signatures for
   `safe_identifier`/`column_list`/`order_by_clause`/`select_from`; whether
   WHERE/SET fragment joining gets its own helper or rides `select_from`; error
   types/messages (must be `ValueError`-family, fail closed, and must not echo
   the rejected value into logs).
2. `OutboxBinding` details: dataclass vs small class; `publish()` argument
   defaults (`provider=None`); whether `write()` is exposed or services keep
   `OutboxWriter` (Open Question 2); re-exports in `galaxy_common/__init__.py`.
3. py-common test layout: new `test_common_outbox.py` (error matrix: hub error,
   unexpected exception, `None` publisher, marking failure, per-row isolation,
   write order, metric emission) + the ten relocated conditional-mark scenarios
   verbatim (both injection-style cases included); FakeDSQL/fake-publisher reuse
   from `galaxy_common.testing`.
4. Exact pre-deletion verification: grep inventory of `mark_outbox_published`
   callers/tests per service (design inventory: ~11 test call sites across 10
   services incl. service-catalog `test_guards.py:417` combined test) and the
   per-group deletion order so each service's suite is green within the group.
5. Guard implementation: AST node patterns (`JoinedStr`, `BinOp(Add)`,
   `.format` calls, `%`-format), the SQL-shape heuristic, source scope
   (`services/*/src`, `packages/*/src`, `simulators/*/src`; `tests/` excluded),
   allow-list encoding (explicit file list + rationale comments), and the
   negative test proving the guard fails on a reintroduced f-string.
6. Phase C migration mechanics per repository: generated-SQL byte-shape equality
   check strategy (e.g. assert-once tests on composed statements), handling of
   integration-hub's `_SYSTEM_LIST_ORDER`/`_LIST_LIMIT_OFFSET` concatenation and
   project-management's `_paged_query`/INSERT column-value constants.
7. Whether the `OutboxWriter` INSERT migration to the helper (Phase A) needs any
   `events.py` public-surface change (it should not — internal composition only).