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

- `SQL_IDENTIFIER_RE = [a-z_][a-z0-9_]*` (matched with `re.Pattern.fullmatch`,
  never a `$` anchor — SEC-TM-1/m-1584: Python's `$` also matches before a
  trailing newline) — the same identifier family already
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

*Owned by technical-designer (2026-12-14). This section is the buildable spec for
Phases A–D. Every API below was verified against the delivered code on
2026-12-14 (the emitter tails, the ten repository marks, the nine-plus SQL
construction sites, the test inventory, and an AST audit of the guard heuristic —
evidence cited inline). Where this section refines the HLD's wording, the
refinement is called out and recorded on the board (decision thread on
m-1549).*

**Scope note — why the standard LLD subsections are mostly "none".** This change
is a `skip_specs` internal refactor of `galaxy_common` + service code:

- **Contracts:** none added or changed (`contracts/openapi/**`,
  `contracts/asyncapi/**` untouched — no operation, envelope, event type or
  header changes; there is no contract versioning note to make). The LLD gate is
  this section.
- **Data model / DDL:** none — no schema change, no migration files, no new
  indexes; the `*_outbox` tables and `event_sweep_state` are exactly as deployed.
- **Workflows / handlers / durable executions:** none — no Lambda handler,
  durable step, coordinator transition or invocation shape changes; the
  orchestration plan coordinator and plan-item executions are untouched (HLD ›
  Key flows).
- **MCP / agents / model profiles:** none.
- **UI:** none.
- **Integration / simulators:** none — no connector, mapping, registry or
  simulator change.

What follows specifies, in build order: the shared outbox module (§ A), the
`galaxy_common.db` SQL-composition helpers (§ B), the py-common test design
including the relocated conditional-mark scenarios (§ C), the Phase B per-service
migration (§ D), the Phase C SQL migration (§ E — with an audit-corrected group
set), the Phase D guard (§ F), the convergence deltas (§ G), and the
configuration / security / error-model / test-hook notes (§ H–§ I), then the
resolution of every "For detailed design" question (§ J).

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
### A. Shared outbox tail — `packages/py-common/src/galaxy_common/outbox.py` (Phase A)

**Module placement and imports.** New file `galaxy_common/outbox.py`. It imports
from `galaxy_common.db` (`transaction`, `Executor`, `ConnectionProvider`, and the
§ B composition helpers), `galaxy_common.events` (`EventSpec`, `OutboxRow`,
`OutboxWriter`, `Publisher`, `HubPublishError`) and `galaxy_common.observability`
(`setup_observability`). `events.py` never imports `outbox.py` — no cycle; the
in-transaction phase stays in `events.py`, the post-commit phase lives here
(HLD D-H1). `__all__ = ["OutboxBinding", "mark_outbox_published"]`.

**Module-level observability** (same pattern as every service `events.py`,
verified 2026-12-14):

```python
_observability = setup_observability()
_logger = _observability.logger      # CorrelationFilter + RedactionFilter attached
_metrics = _observability.metrics    # namespace = POWERTOOLS_METRICS_NAMESPACE (Galaxy in Lambda)
```

The `setup_observability()` logger stamps `correlation_id` on every record
(AGENTS.md §8.5) and applies `RedactionFilter` (§8.6). One extra `Observability`
object per process is harmless (services already construct one each; Powertools
Logger/Tracer/Metrics are cheap and Lambda-env aware).

#### A.1 `OutboxBinding` — exact API

```python
@dataclass(frozen=True)
class OutboxBinding:
    """One component's wiring of the shared outbox tail — the three irreducible
    per-component values and nothing else (no logic lives here to drift)."""

    table: str                                  # registry key, e.g. "product_ordering_outbox"
    publisher: Callable[[], Publisher | None]   # FACTORY, resolved per publish call
    provider_default: ConnectionProvider | None = None
    _writer: OutboxWriter = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Fail closed at construction — the same validation OutboxWriter.__init__
        # performs today (events.py:269-272), so a bad registry key can never
        # reach SQL text. Uses the § B helper (no value echoed into the message).
        safe_identifier(self.table)
        object.__setattr__(self, "_writer", OutboxWriter(self.table))

    def write(self, conn: Executor, spec: EventSpec, *, correlation_id: str) -> OutboxRow:
        """Thin pass-through to the owned writer: identical fail-closed
        ``assert_no_secrets`` semantics (runs BEFORE any row is written),
        identical envelope/row-id behavior. No new behavior."""
        return self._writer.write(conn, spec, correlation_id=correlation_id)

    def publish(self, rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None = None) -> None:
        """The canonical post-commit tail (§ A.2). Never raises."""
```

Design notes (resolving HLD "For detailed design" Q2):

- **Frozen dataclass** with one `field(init=False)` computed in `__post_init__`
  (a small mutable class was rejected — the binding is configuration, and
  frozen matches `EventSpec`/`RetryPolicy` style in py-common).
- **`publisher` is a factory**, resolved **per row inside `publish`** (HLD D-H2
  step 1). Every delivered `deps.get_publisher()` is a lazily cached module
  global (verified: product-ordering deps.py:80-92, service-catalog deps.py:120-131),
  so per-row resolution is a dict-free global read — zero cost, and it keeps the
  test seam (tests swap `deps.set_publisher(...)` between calls) working exactly
  as today.
- **`provider_default`** lets a binding carry its provider (service-catalog's
  sink, § D.10). Resolution in `publish`: `effective = provider if provider is not
  None else self.provider_default`. For the nine module-level bindings
  `provider_default` is `None`, so `effective=None` → `db.transaction` builds the
  env-default provider exactly as today's shims do — behavior identical.
- **`write()` is exposed** and the binding owns the single `OutboxWriter`
  instance (HLD D-H1). Phase B does **not** rewrite per-service write helpers:
  they keep `OutboxWriter(table=OUTBOX_TABLE).write(...)` (two `OutboxWriter`
  instances per process at most — both stateless beyond the validated table name;
  zero behavior difference). This answers HLD Open Question 2: cosmetic either
  way; the minimum-diff choice is chosen.
- **Invalid table fails at import time** (`ValueError` from `safe_identifier`),
  the same fail-closed moment `OutboxWriter.__init__` rejects it today.

#### A.2 `publish()` — canonical per-row-absorb algorithm (the contract)

Per row, **in write order**:

```python
def publish(self, rows, *, provider=None):
    effective = provider if provider is not None else self.provider_default
    for row in rows:
        publisher = self.publisher()                    # factory, per row
        if publisher is None:
            _logger.warning(
                "no hub publisher configured; the sweeper will publish",
                extra={"eventId": row.id},
            )
            continue                                     # skip row; NO metric
        try:
            publisher.publish(row.envelope)
        except HubPublishError as exc:
            _logger.warning(
                "hub publish failed; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "status": exc.status},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue
        except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
            _logger.warning(
                "hub publish errored; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue
        # publish succeeded → conditional mark in its OWN transaction (per row,
        # exactly as the eight canonical tails do today; batching the marks
        # would change the OCC/race shape — behavior preservation wins).
        def work(conn: Executor, row_id: str = row.id) -> None:
            mark_outbox_published(conn, row_id, self.table)
        try:
            db.transaction(work, provider=effective)
        except Exception as exc:  # noqa: BLE001 — marking is best-effort
            _logger.warning(
                "outbox publish marking failed; the sweeper will republish "
                "(consumers dedupe on eventId)",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
        # loop continues: one failing row never blocks later rows
```

The error-semantics matrix (normative — the py-common suite in § C pins every
row):

| Case | Log (WARNING, extras) | Metric | Row outcome |
|---|---|---|---|
| Publisher factory returns `None` | `"no hub publisher configured; the sweeper will publish"` `{eventId}` | — (none, per service-catalog's canonical form) | skip; sweeper publishes |
| `HubPublishError` from `publish` | `"hub publish failed; the outbox sweeper will recover the row"` `{eventId, status}` | `PublishFailures` +1 | continue to next row |
| Any other exception from `publish` | `"hub publish errored; the outbox sweeper will recover the row"` `{eventId, error_type}` | `PublishFailures` +1 | continue to next row |
| Publish succeeded | — | — | conditional mark in its own `db.transaction` (OCC retry unchanged) |
| Marking fails (any exception, incl. `OccExhaustedError`, connection loss) | `"outbox publish marking failed; the sweeper will republish (consumers dedupe on eventId)"` `{eventId, error_type}` | — | absorb; row stays unpublished; sweeper republishes |
| `rows` empty | — | — | no-op |

Hard properties (each pinned by a test in § C):

1. **Never raises** — every failure mode is absorbed; the API response is
   unaffected (the state change already committed).
2. **Per-row isolation** — a failing row never blocks later rows.
3. **No added idempotency layer.** The tail keeps at-least-once semantics:
   idempotency is consumer-side (dedupe on `eventId`; envelope `id` == row id)
   and the conditional mark makes publisher/sweeper races effect-free. Adding a
   dedupe layer here would change specified behavior (event-hub: "Consumers are
   idempotent on event id") — it is deliberately absent (HLD D-H2).
4. **Log content is minimal** — `eventId` / `status` / `error_type` only; never
   the envelope or payload (no secrets, no PII; `RedactionFilter` still applies).
5. **Marking is one small transaction per row** — the per-row `db.transaction`
   shape (and its jittered OCC retry) is exactly today's.

#### A.3 `mark_outbox_published(conn, row_id, table)` — the shared conditional mark

```python
def mark_outbox_published(conn: Executor, row_id: str, table: str) -> None:
    """The conditional mark, composed through the § B helper (dogfooded from
    day one). SQL text is byte-identical to the ten deleted repository copies:
    ``UPDATE <table> SET published_at = now() WHERE id = %s AND published_at
    IS NULL`` with ``row_id`` bound."""
    conn.execute(
        update_from(
            table,
            set_fragments=("published_at = now()",),
            where=("id = %s", "published_at IS NULL"),
        ),
        (row_id,),
    )
```

`table` is validated by `update_from` → `safe_identifier` on **every call**
(fail-closed `ValueError`); `row_id` is always a bound parameter — the two
injection-style tests (service-catalog `EVIL`, orchestration `hostile`) move
verbatim to py-common and now guard this shared statement (§ C.3). The
event-hub sweeper keeps its own copy of the statement (recovery owner, out of
scope per m-1483 D1); the texts are identical.

#### A.4 Re-exports (`galaxy_common/__init__.py`)

Add to the imports and `__all__`: `OutboxBinding`, `mark_outbox_published`
(from `galaxy_common.outbox`) and the § B helper names `safe_identifier`,
`column_list`, `order_by_clause`, `select_from`, `count_from`, `insert_into`,
`update_from` (from `galaxy_common.db`), per the module's curated-re-export
convention. Services may import from either the submodules (existing style) or
the package root.

### B. Validated SQL composition — additions to `galaxy_common/db.py` (Phase A)

The handoff's named home; the public surface lives in `db.py` (HLD D-H4,
ADR-0033). All additions are new symbols — nothing existing changes behavior.
Stdlib only (`re` is already imported); no new dependencies.

```python
SQL_IDENTIFIER_RE: Final = re.compile(r"[a-z_][a-z0-9_]*")
# The platform's existing identifier family — the same pattern as
# events._TABLE_NAME_RE and the sweeper's TABLE_NAME_RE (verified 2026-12-14:
# all three are ^[a-z_][a-z0-9_]*$). SEC-TM-1 (threat model / board m-1584):
# validation is pinned to re.Pattern.fullmatch — never re.match/re.search with
# a $ anchor, because Python's $ also matches immediately before a trailing
# newline ("…_outbox\n" would pass). The pattern therefore carries no $;
# fullmatch is the strict fail-closed form. Uppercase, dots, spaces, quotes,
# leading digits, semicolons and any non-identifier character are rejected.

def safe_identifier(name: str) -> str:
    """Validated pass-through. Raises ValueError unless `name` is a FULL
    match of SQL_IDENTIFIER_RE (re.Pattern.fullmatch — SEC-TM-1/m-1584) —
    fail closed. The message NEVER echoes the rejected value (a rejected value
    could be request-derived one day; echoing it into logs would be log
    injection). Example message: "invalid SQL identifier (must match
    SQL_IDENTIFIER_RE)"."""

def column_list(*columns: str) -> str:
    """Each column validated by safe_identifier; joined with ", ".
    ("id, service_order_id, state" — matches the existing constant text shape.)"""

def order_by_clause(*terms: str) -> str:
    """Each term: a bare identifier, or identifier + optional direction
    (``ASC``/``DESC``, matched case-insensitively; pattern
    ``^[a-z_][a-z0-9_]*( (ASC|DESC))?$`` case-folded). Joined with ", ".
    Verified against every real caller (2026-12-14): "created_at", "due_date",
    "generated_at DESC", "valid_for_start", "position", "version DESC",
    "order_item_id ASC", "system_of_record", "id", "created_at DESC"."""

def select_from(
    columns: Sequence[str],
    table: str,
    *,
    where: Sequence[str] | None = None,
    order_by: Sequence[str] | None = None,
    limit_offset: bool = False,
) -> str:
    """SELECT <column_list(columns)> FROM <table>
       [ WHERE <w1 AND w2 ...> ]
       [ ORDER BY <order_by_clause(order_by)> ]
       [ LIMIT %s OFFSET %s ]        (only when limit_offset=True)"""

def count_from(table: str, *, where: Sequence[str] | None = None) -> str:
    """SELECT COUNT(*) FROM <table>[ WHERE <w1 AND w2 ...>]
    (COUNT(*) is not an identifier — hence its own composer; the platform's
    paging helpers need exactly this shape.)"""

def insert_into(table: str, columns: Sequence[str]) -> str:
    """INSERT INTO <table> (<col, col, ...>) VALUES (%s, %s, ...)
    — one bound placeholder per column, generated from the column count."""

def update_from(
    table: str,
    *,
    set_fragments: Sequence[str],
    where: Sequence[str] | None = None,
) -> str:
    """UPDATE <table> SET <s1>, <s2>[ WHERE <w1 AND w2 ...>]
    (The shared outbox mark — § A.3 — is exactly
    ``update_from(table, set_fragments=("published_at = now()",),
    where=("id = %s", "published_at IS NULL"))``.)"""
```

**Semantics (normative):**

1. **Identifier validation is runtime and fail-closed.** `table`, every column
   and every ORDER BY term passes `SQL_IDENTIFIER_RE` (or the direction suffix
   pattern) before interpolation; anything else raises `ValueError` at
   composition time. This is the injection-reachable surface: after migration a
   request-derived value reaching a sort field, column list or table name
   errors before SQL text exists (project-management's `order_by` was the one
   construct a step away from that — HLD › Security).
2. **Clause fragments (`where`, `set_fragments`) are fixed literals**, joined
   with `AND` / `, ` **inside** the helper. They are *not* identifier-validated
   (they are clause text, not identifiers) — the guarantee they never become
   dynamic is **structural**: the § F guard rejects f-string/concat/format/%-built
   SQL outside the helper, so a fragment can only ever be a plain literal or a
   module constant at a call site. As defense in depth the helpers additionally
   reject fragments containing `;`, `--` or `/*` with `ValueError` (no current
   fragment contains any of them; this costs nothing and closes the
   statement-terminator/comment escape even against a determined bypass).
3. **Error messages never echo rejected values** (HLD Q1): `ValueError` family,
   messages name the helper and the rule, not the value. (The pre-existing
   `OutboxWriter.__init__` message is untouched — its test pins today's
   behavior; the binding validates via `safe_identifier` first anyway, § A.1.)
4. **`limit_offset` appends the literal `" LIMIT %s OFFSET %s"`** — values stay
   bound; this replaces every `_LIST_LIMIT_OFFSET`-style constant.
5. **Generated SQL is byte-identical** to the statements being migrated (same
   column order, same `", "`/`" AND "` joins, same placeholder shape) — § E
   pins this with golden assertions per repository group.

**Answer to HLD Q1 (WHERE/SET fragment joining):** it does **not** get its own
public helper — fragment joining rides inside `select_from` / `count_from` /
`update_from` (each takes `Sequence[str]` fragments and joins them internally).
A standalone `join_fragments` helper would invite call sites back into
`frag + ...` composition; keeping joining inside the statement composers is the
point of the exercise.

**Phase A also migrates `OutboxWriter`'s own INSERT** (`events.py:299-303`) to
`insert_into(self._table, ("id", "aggregate_id", "event_type", "payload"))` —
generated text identical (`INSERT INTO <t> (id, aggregate_id, event_type,
payload) VALUES (%s, %s, %s, %s)`). **No `events.py` public-surface change**
(answer to HLD Q7): `write()`'s signature, the `assert_no_secrets` ordering and
the `OutboxRow` return are untouched; only the statement composition inside
changes. `OutboxWriter.__init__` keeps its existing table validation and message.

**Why `db.py` and not a new `sqlsafe.py`:** the handoff names `galaxy_common.db`
as the home, `db.py` already owns the DSQL access conventions the helpers
protect, and the guard allow-list stays one entry. The module docstring gains a
paragraph on the composition rules (§8.4: values bound, identifiers validated,
no f-string-built SQL outside these helpers).

### C. py-common test design (Phase A) — the safety net lands BEFORE any service switches

Two new test files in `packages/py-common/tests/` (naming follows the existing
`test_common_events.py` convention):

#### C.1 `test_common_outbox.py` — the canonical error matrix

Fakes (answer to HLD Q3): `FakeExecutor` from `galaxy_common.testing` (records
`executed` / `committed` / `rolled_back`); a test-local `_RecordingProvider`
(`connect()` → `FakeExecutor`, optionally raising on `connect`/transaction to
drive the marking-failure case); `InMemoryPublisher` for success; two local
failure publishers raising `HubPublishError(500, "hub down")` and a bare
`RuntimeError`; a `_RecordingMetrics` stub monkeypatched onto
`galaxy_common.outbox._metrics` (Powertools `Metrics` is a no-op outside Lambda,
so the metric is asserted through the seam — the existing service tests never
asserted it either); `caplog` for log assertions (the pattern the service
`test_events.py` suites already use successfully with the Powertools logger).

Error-matrix cases (one test each; all pin § A.2's properties):

1. `test_publish_publishes_and_marks_rows_in_write_order` — two rows; publish
   order == write order; one mark transaction **per row**; each mark's SQL is
   the conditional UPDATE against the binding's table with the row id bound.
2. `test_hub_publish_error_is_absorbed_and_metriced` — row 1 raises
   `HubPublishError`; assert warn log (`eventId`, `status`), `PublishFailures`
   +1, row 2 still publishes and marks; function returns `None`.
3. `test_unexpected_publish_exception_is_absorbed_and_metriced` — same shape
   with `RuntimeError`; log carries `error_type` only (never the message
   payload), metric +1, loop continues.
4. `test_none_publisher_skips_without_metric` — factory returns `None`: warn
   log `"no hub publisher configured; the sweeper will publish"`, **no**
   `PublishFailures`, no mark, no raise (service-catalog's canonical form,
   made uniform).
5. `test_marking_failure_is_absorbed` — provider raises inside `db.transaction`
   (e.g. `OccExhaustedError`): warn log, row stays unmarked, **later rows
   still processed**, never raises.
6. `test_publish_never_raises_full_matrix` — parametrized over all failure
   modes above, asserting the function returns `None` in every case.
7. `test_empty_rows_is_noop` — no publisher call, no transaction, no log.
8. `test_publisher_factory_resolved_per_call` — set publisher A, publish;
   `deps`-style swap to B, publish again; each call uses the factory's current
   result (the test seam the services rely on).
9. `test_provider_argument_wins_over_provider_default` — binding carries a
   default provider; an explicit `provider=` argument is the one used for the
   mark transaction (and `None` falls back to the default).
10. `test_binding_rejects_invalid_table_at_construction` — `OutboxBinding(
    table="product_ordering_outbox; DROP TABLE x", ...)` raises `ValueError`
    at construction (fail closed, before any publish); the message does not
    echo the rejected value.
11. `test_write_passes_through_to_owned_writer` — `write()` delegates to the
    owned `OutboxWriter`: a secret-shaped envelope raises `SecretLeakError`
    and writes no row (the fail-closed `assert_no_secrets` ordering is
    preserved through the pass-through).
12. `test_tail_logs_carry_no_payload` — caplog over a full publish: the
    envelope JSON, `spec.event` body and any secret-shaped value never appear
    in log output (only `eventId`/`status`/`error_type` extras).

#### C.2 `test_sql_composition.py` — helper unit tests

- `safe_identifier`: accepts the registry table names and real column names;
  rejects uppercase, leading digits, spaces, dots, quotes, `;`, `--`, empty
  string, a **trailing newline** (`"product_ordering_outbox\n"` — the `$`
  anchor would accept it; `re.Pattern.fullmatch` rejects it, SEC-TM-1/m-1584),
  and the two hostile test strings; `ValueError` message does not
  contain the rejected value.
- `column_list`: `", "` join; per-column validation (a hostile column in the
  middle rejects the whole list).
- `order_by_clause`: bare identifier, `ASC`, `DESC`, lowercase direction;
  rejects `"created_at; DROP TABLE x"`, `"1=1"`, `"created_at DESC; --"`,
  dynamic-looking terms.
- `select_from` / `count_from` / `insert_into` / `update_from`: exact output
  shape with and without `where` / `order_by` / `limit_offset`; `insert_into`
  placeholder count == column count; fragment rejection of `;`, `--`, `/*`.
- **Byte-shape golden:** `select_from` over orchestration's real plan columns
  equals the legacy f-string statement text exactly
  (`"SELECT id, service_order_id, ... FROM orchestration_plan WHERE id = %s"`),
  and `update_from` reproduces the ten repository copies' mark text exactly.
  (The per-repository goldens of § E pin the rest.)

#### C.3 The relocated conditional-mark scenarios (verbatim from the ten services)

These move **verbatim** (same assertions, same hostile strings) from the ten
repository test files to `test_common_outbox.py`, retargeted at the shared
`mark_outbox_published(conn, row_id, table)`. Design-time inventory (grep
2026-12-14 — the complete set; the delivery planner re-verifies per group, § D.4):

| Source (service · test file · line) | Scenario |
|---|---|
| product-ordering · test_product_ordering_repository.py:462 | `test_mark_outbox_published_is_conditional` — canonical: SQL contains `published_at = now()` and `published_at IS NULL`, params == `(row_id,)` |
| service-ordering · test_repository.py:408 | canonical (same assertions) |
| orchestration · test_repository.py:417 | canonical |
| orchestration · test_repository.py:513 | **`hostile`** row id `"'; DROP TABLE orchestration_plan; --"` flows through the mark: bound as a param, SQL text unchanged |
| inventory-sync · test_repository.py:544 | canonical, incl. the second-call no-op assertion (`row-2` already published) |
| billing-bridge · test_repository.py:544 | canonical, double-call shape |
| party-account · test_repository.py:490 | canonical |
| model-registry · test_repository.py:350 | canonical (incl. the return-value line — the shared function returns `None` like the copies) |
| product-catalog · test_product_catalog_repository.py:361 | canonical |
| service-catalog · test_service_catalog_repository.py:197 | **`EVIL`** = `"x'; DROP TABLE service_catalog_spec; --"` in the hostile-ids list |
| service-catalog · test_guards.py:421 | combined `test_find_active_rule_and_mark_published` — the **mark portion** (`"published_at IS NULL" in sql`) relocates; the `find_active_rule` portion stays in service-catalog (its repository keeps that function) |
| project-management · test_repository.py:527 | canonical, incl. the re-mark no-op assertion (marking an already-published row matches no row) — **record correction (build-1 / m-1779):** the 2026-12-16 re-grep confirms this 12th call site; the design's "12 call sites / 10 services" count already included it |

Twelve call sites across ten services — matching the HLD's ~11 estimate. The
canonical scenario is parameterized over all ten registry table names so the
shared statement is pinned once per table; the two injection-style cases and
the combined-guard mark assertion are preserved individually.

### D. Phase B — outbox migration, one service per commit group (10 groups)

**Group order (HLD D-H7, canonical first / deviants last):**
product-ordering → service-ordering → orchestration → inventory-sync →
party-account → billing-bridge → project-management → product-catalog →
model-registry → service-catalog.

**The canonical per-service group (9 of the 10)** — two steps, one commit group,
suite green within the group:

*Step 1 — binding + shim (additive, behavior-identical):*

```python
# services/<svc>/src/<pkg>/events.py — add next to the existing OUTBOX_TABLE:
from galaxy_common.outbox import OutboxBinding
...
OUTBOX = OutboxBinding(table=OUTBOX_TABLE, publisher=deps.get_publisher)

def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """<the existing docstring, unchanged>"""
    OUTBOX.publish(rows, provider=provider)
```

The signature is **identical** (`rows`, keyword-only `provider`, `-> None`), so
the ~25 production call sites (`accept.py`, `writes.py`, `projection.py`,
`plan_builder.py`, `commands.py::_publish_outbox_rows`, the sink paths, …) and
all their tests are untouched (HLD D-H3). The per-service `_logger`/`_metrics`
and the `repository` import may become unused in `events.py` after the body
swap — remove them only if the linter says so (mechanical; no behavior).

*Step 2 — delete the copies (the relocated scenarios already live in py-common
since Phase A):*

- `repository.py`: delete `mark_outbox_published`, its `_MARK_OUTBOX_PUBLISHED`
  constant (seven services) or the inline statement (model-registry,
  party-account, project-management — the three inline variants, verified
  2026-12-14), and the `__all__` entry.
- tests: delete the duplicated conditional-mark test(s) inventoried in § C.3
  for that service (scenario preserved in py-common). This is the **only**
  permitted per-service test edit beyond the two combined-case line removals
  (service-catalog `test_guards.py`: drop the `repo.mark_outbox_published(db,
  "1")` line + its assert, keep `find_active_rule`; `test_service_catalog_
  repository.py`: drop the `EVIL` list entry; orchestration `test_repository.py`:
  drop the `hostile` line at :513, keep the rest of that test).

*Verification within the group:* `uv run pytest services/<svc>/tests -q` green;
`uv run ruff check services/<svc>` + `uv run mypy` (workspace config) clean for
touched files; `uv run pytest packages/py-common/tests -q` still green (untouched).

**D.1–D.9 per-service specifics** (all follow the canonical shape; only the
deltas are listed):

| # | Service | Deltas |
|---|---|---|
| 1 | product-ordering | None — canonical `publish_rows` (events.py:208-248). Mark copy: `_MARK_OUTBOX_PUBLISHED` constant (repository.py:214, 672-676). Test: test_product_ordering_repository.py:462. |
| 2 | service-ordering | None — canonical (events.py:288-…; repository.py:203, 737-741; test_repository.py:408). |
| 3 | orchestration | **Metric convergence lands here**: the tail today omits `PublishFailures` (events.py:300-340, verified 2026-12-14) — the shim gains it automatically (§ G). Repository mark at :277, :1202-1206; tests test_repository.py:417 + :513 hostile line. `commands.py::_publish_outbox_rows` keeps calling `events.publish_rows` (untouched). |
| 4 | inventory-sync | None — canonical (events.py:246-…; repository.py:264, 857-861; test_repository.py:544). Domain confirm-by sweeper untouched (m-1483 D1). |
| 5 | party-account | None — canonical (events.py:248-…; **inline** mark copy repository.py:792; test_repository.py:490). |
| 6 | billing-bridge | None — canonical (events.py:208-…; repository.py:258, 878-882; test_repository.py:544). Charge-start sweeper untouched. |
| 7 | project-management | None — canonical (events.py:498-…; **inline** mark copy; the largest suite). |
| 8 | product-catalog | **Single-row deviant**: `publish_state_change(row, *, provider)` (events.py:118-157) becomes `OUTBOX.publish([row], provider=provider)` — signature preserved, delegation only. Mark copy: repository.py:130, 471-475; test_product_catalog_repository.py:361. |
| 9 | model-registry | **Env-driven table deviant**: `OUTBOX_TABLE = outbox_table()` (events.py:64-73) stays exactly as is — import-time env resolution preserved (HLD D-H2); the binding receives the resolved constant. Mark copy: inline (repository.py:485-…); test_repository.py:350. |
| 10 | service-catalog | **Sink deviant (§ D.10 below).** Mark copy: repository.py:1070-1078; tests test_service_catalog_repository.py:197 (EVIL entry) + test_guards.py:421 (combined — mark line removed, rest kept). |

**D.10 — service-catalog: the sink owns its binding (refines HLD D-H2 wording).**
`HubEventSink` receives `publisher` and `provider` **as constructor parameters**
(events.py:124-135, verified 2026-12-14) — tests inject through that seam. A
module-level `OUTBOX` bound to `deps.get_publisher` would bypass the injected
seams and break the sink's tests. Therefore: **no module-level binding for
service-catalog**; instead the sink builds its own:

```python
# HubEventSink.__init__ — alongside the existing self._writer:
self._outbox = OutboxBinding(
    table=OUTBOX_TABLE, publisher=publisher, provider_default=provider
)

# HubEventSink._publish — the whole body becomes:
def _publish(self, row: OutboxRow) -> None:
    self._outbox.publish([row])
```

The sink's lifecycle glue (`TransitionSink`/`UnitListener`: `_pending`
accumulation, `attempt_started`/`aborted` clearing, publish-on-`committed()` in
write order, events.py:137-164) is **unchanged** — only the tail body moves
(HLD D-H6). The `None`-publisher skip, the metric and the marking semantics are
now the shared tail's (§ A.2) — service-catalog loses nothing; it *is* the
canonical `None` case. Same API, same semantics, seams preserved; the HLD's
"`_publish` body delegates to `OUTBOX.publish([row])`" is satisfied modulo the
binding's location (recorded on the board).

**D.4 — pre-deletion verification protocol (answer to HLD Q4).** Before each
group's Step 2, grep the service for `mark_outbox_published` and confirm the
hit set is exactly: `repository.py` (def + constant + `__all__`), the service's
test file(s) from § C.3, and nothing else. After Step 2 the only remaining hit
platform-wide is `services/event-hub/src/event_hub/sweeper.py` (its own
recovery copy — out of scope) and `galaxy_common/outbox.py`. The § C.3 table is
the design-time inventory (2026-12-14); a per-group re-grep catches anything
the parallel wave added.

**Rollback:** each group is an independently revertible commit (nothing
persisted changes shape); reverting a group restores that service's tail and
the py-common suite stays green (the relocated scenarios test the shared
module, not the service copies).

### E. Phase C — SQL migration (audit-corrected: **12** repository groups, not 9)

**E.0 — What the audit found (evidence, 2026-12-14).** The guard heuristic of
§ F was prototyped as a throwaway AST script and run over the whole production
tree (`services/*/src`, `packages/*/src`, `simulators/*/src`, repo Python 3.13)
*before* pinning this section. Results that correct the HLD's inventory:

1. **The guard's concatenation rule reaches three files the HLD's "nine
   repositories with f-string SQL" set does not contain.** The HLD counted
   f-string sites; §8.4's rule (and the proposal's guard wording) also covers
   *concatenation-built* SQL. Under the § F heuristic (f-string/`.format`/`%`
   always flagged when SQL-shaped; `+`-concatenation flagged when it carries a
   runtime-determined operand), these files carry flagged nodes beyond the nine:
   - **party-account** `repository.py` — 4 dynamic sites (the role/account
     list paging: `" WHERE " + join(...)`, `<dyn> ORDER BY <dyn> LIMIT %s
     OFFSET %s`, two filtered selects);
   - **model-registry** `repository.py` — 10 dynamic sites (filter paging ×3,
     the patch UPDATE `"... SET " + ", ".join(assignments) + ... WHERE id = %s`);
   - **identity-access** `audit_entries.py` — 3 dynamic sites (the ICA-09
     audit paging: `_AUDIT_COUNT_BASE + where`, `_SELECT_ALL_AUDIT + where +
     _AUDIT_ORDER_BY + _AUDIT_LIMIT_OFFSET`, the `where` builder).
   For the guard to be **green on arrival** with the two-entry allow-list (HLD
   D-H5 / ADR-0033), Phase C must migrate these too. They are small, the same
   mechanical pattern, and behavior-preserving — **Phase C is 12 groups**. This
   is recorded as an LLD decision on the board (reply in-thread on m-1549) for
   challenge; it adds scope inside the already-bundled SQL half, contradicts no
   spec (`skip_specs`), and shrinks rather than grows the guard's allow-list.
   A build-time re-audit on 2026-12-26 (committed baseline `a56c4409`, after
   Phase A, same § F.1 heuristic) confirms the 12-group set and finds further
   flagged files inside
   those groups plus two files outside the 12 repository groups — see § E.0.5
   (board m-3154, m-3173, m-3184). These are inventory/scope corrections to this
   section, not new decisions: the group order is unchanged and the allow-list
   stays the two entries.
2. **One false positive proves the regex needs care:** `simulators/inventory/
   store.py:141` builds the DynamoDB key `f"UPDATE#{update_id}"` — a bare
   `\bUPDATE\b` keyword flags it. The § F heuristic therefore requires
   `UPDATE <ident> SET` (never bare `UPDATE`), which removes it; the simulator
   needs no change and no allow-list entry.
3. **Per-file flagged-node inventory (re-audit 2026-12-26 against the
   committed baseline `a56c4409`, after Phase A; outermost construction nodes
   under § F.1):**
   billing-bridge `repository.py` 17 · identity-access `audit_entries.py` 3 ·
   integration-hub `repository.py` 18 · inventory-sync `repository.py` 33 ·
   model-registry `repository.py` 10 · notifications `repository.py` 1 ·
   orchestration `repository.py` 16 · party-account `repository.py` 4 ·
   product-catalog `repository.py` 10 · product-catalog `reference_data.py` 6 ·
   product-catalog `promotions.py` 4 · product-ordering `repository.py` 19 ·
   product-ordering `audit.py` 1 · project-management `repository.py` 6 ·
   project-management `domain/assignment.py` 3 · project-management
   `domain/checklists.py` 12 · service-catalog `repository.py` 20 ·
   service-catalog `reference_data.py` 6 · service-catalog `promotions.py` 4 ·
   service-ordering `repository.py` 7 · py-common `audit.py` 2 · **202
   actionable nodes**, plus **10 allow-listed nodes** (`galaxy_common/db.py` 8 +
   `event_hub/sweeper.py` 2) = **212 construction nodes** in the tree (the
   simulator false positive stays outside the tightened `UPDATE … SET` regex,
   § E.0.2; `events.py` is 0 after Phase A's `insert_into` migration). The
   2026-12-14 inventory's 134 (133 after the simulator false positive) was taken
   before the parallel wave added notifications (2026-12-16), the audit-trail
   writers (2026-12-17) and the catalog promotions/reference-data + PM
   assignment/checklist modules (2026-12-19); it also undercounted the F.1 nodes
   in several repository files (`product-catalog`/`service-catalog`
   `repository.py` 5/15 → 10/20, `integration-hub` 17 → 18, `inventory-sync`
   19 → 33, `orchestration` 15 → 16, `product-ordering` 15 → 19,
   `project-management` 5 → 6).
4. The nine HLD repositories also carry **dynamic paging-helper concatenation**
   (`select_sql + where + order_by + _LIST_LIMIT_OFFSET` shapes in orchestration
   `_list_page`, product-ordering/service-ordering/inventory-sync/billing-bridge/
   service-catalog list helpers, product-catalog's paged query) and
   **dynamic patch-UPDATE builders** (product-ordering `.format(sets=...)` at
   repository.py:663, :986, :1105; service-ordering :728; model-registry :236) —
   all inside the migration set, covered by patterns (b) and (c) below.
5. **Build-time re-audit (2026-12-26, committed baseline `a56c4409`, after
   Phase A) — scope
   gaps recorded for the delivery planner (board m-3154, m-3173, m-3184).** The
   § F.1 heuristic (module-constant map, text approximation, case-sensitive
   SQL-shape regex) was re-run over the production tree; every gap below falls
   under the existing E.1 patterns except where noted:
   - **product-catalog — joins group 1 (m-3154).** `reference_data.py` 6 nodes
     (140, 144, 175: f-string `SELECT`/`SELECT COUNT(*)` interpolating
     `_ENTRY_COLUMNS`/the list base; 291: `" WHERE " + " AND ".join(...)`; 293:
     `_COUNT_BASE + where`; 297: `_SELECT_LIST_BASE + where + _LIST_ORDER_BY +
     _LIST_LIMIT_OFFSET`) and `promotions.py` 4 nodes (170: `_SELECT_BASE =
     f"SELECT {_PROMOTION_COLUMNS} FROM product_promotion_request"`; 385: where
     builder; 387: `_COUNT_BASE + where`; 391: `_SELECT_BASE + where +
     _LIST_ORDER_BY + _LIST_LIMIT_OFFSET`). Migration: pattern (a) —
     `_ENTRY_COLUMNS`/`_PROMOTION_COLUMNS` become `tuple[str, ...]`;
     `_SELECT_ENTRY_BY_ID`, `_SELECT_ENTRY_BY_TYPE_CODE`, `_SELECT_LIST_BASE`
     and `_SELECT_BASE` compose through `select_from`; pattern (b) —
     `list_entries` and `list_promotion_requests` compose `count_from` +
     `select_from(..., order_by=..., limit_offset=True)` with the fixed
     `_LIST_CONDITIONS` fragments (`type`/`status`; `state`/`targetEnvironment`/
     `familyKey`), deleting `_COUNT_BASE`/`_SELECT_*_BASE`/`_LIST_ORDER_BY`/
     `_LIST_LIMIT_OFFSET`; `promotions.py:111` (`_SELECT_PROMOTION_BY_ID`, a
     statically-constant `+` of constants) stays per pattern (f). The group's
     files and tests must include both files (plus their existing test modules
     and § E.3 goldens).
   - **service-catalog — joins group 7 (m-3173).** `reference_data.py` 6 nodes
     (134, 138, 169 f-string `SELECT`s; 283 where builder; 285 `_COUNT_BASE +
     where`; 289 `_SELECT_LIST_BASE + where + _LIST_ORDER_BY + _LIST_LIMIT_OFFSET`)
     and `promotions.py` 4 nodes (198 `_SELECT_BASE` f-string; 420 where
     builder; 422 `_COUNT_BASE + where`; 426 `_SELECT_BASE + where +
     _LIST_ORDER_BY + _LIST_LIMIT_OFFSET`). Same patterns (a)/(b); the
     promotions `_LIST_CONDITIONS` carries four fixed conditions
     (`state`/`targetEnvironment`/`sourceType`/`familyKey`). Both files must be
     added to the group's files/tests; statically-constant concat sites stay
     per pattern (f).
   - **product-ordering — joins group 2.** `audit.py` 1 node (line 188:
     `f"SELECT 1 FROM {AUDIT_TABLE} WHERE entity_type = %s …"` passed as
     `fold_sql` to `AuditWriter.write_if_absent`). The literal column `1` is not
     an identifier, so `select_from` cannot express it directly; the group task
     settles the target (inline the fixed `audit_record` table literal — the
     statement is a fixed fold subquery, byte-identical with no interpolation —
     or route through a validated composer) and adds the file to the group.
   - **project-management — joins group 9 (m-3184).** `domain/assignment.py`
     3 nodes (625 where builder; 630 `"SELECT COUNT(*) FROM
     project_assignment_rule" + where_sql`; 637 `_SELECT_RULE + where_sql +
     " ORDER BY priority ASC LIMIT %s OFFSET %s"`) and `domain/checklists.py`
     12 nodes (four list helpers × three nodes: 290/295/302, 528/533/539,
     578/583/589, 835/840/847 — `where_sql` builder + COUNT concat + select +
     where + ORDER BY/LIMIT concat). Pattern (b): `count_from(table, where=…)` +
     `select_from(columns, table, where=…, order_by=…, limit_offset=True)` with
     the fixed `"column = %s"` literals as fragments; order-by terms
     `priority ASC`, `created_at ASC`, `accepted_at ASC` pass
     `order_by_clause` (case-insensitive direction, emitted as passed); the
     existing column tuples are the single source. The group's files/tests must
     include both domain modules.
   - **py-common — outside the 12 repository groups (needs a plan decision).**
     `audit.py` 2 nodes: line 390 `f"INSERT INTO {table} ({', '.
     join(self._columns)}) VALUES ({placeholders})"` (`AuditWriter.__init__`)
     composes byte-identically via `insert_into(table, self._columns)`; line 432
     `f"INSERT INTO {self._table} ({cols}) SELECT {placeholders} WHERE NOT
     EXISTS ({fold_sql})"` (`write_if_absent`) is an INSERT…SELECT shape the
     current composers do not express (caller-provided subquery) — needs a
     composer extension or an explicit decision. This touches the
     `galaxy_common` write scope (Phase A surface), so the planner must add a
     task (and tests) rather than fold it into a service group.
   - **notifications — outside the 12 repository groups (needs a plan decision).**
     `services/notifications/src/notifications/repository.py` 1 node (line 949:
     `"DELETE FROM " + table + " WHERE created_at < %s AND id IN (SELECT id
     FROM " + table + " WHERE created_at < %s LIMIT %s)"` in the retention
     sweep; `table` already passes `safe_identifier` and the
     `RETENTION_TABLES` whitelist). The guard's `+` rule flags the dynamic
     concatenation; needs a composer (`delete_from`-style) or an explicit
     allow-list decision, and a task/plan entry — notifications is a parallel
     wave component outside this change's 12 groups.

**E.1 — The migration patterns (all mechanical; generated SQL byte-identical):**

- **(a) Column-list f-string SELECTs → `select_from`.** The `_X_COLUMNS` string
  constants (comma-joined plain column names — verified for orchestration,
  service-catalog, inventory-sync, billing-bridge, integration-hub,
  product-ordering, service-ordering, product-catalog 2026-12-14: no aliases,
  no expressions) become `tuple[str, ...]` constants; each statement becomes one
  helper call:
  `_SELECT_SPEC = select_from(_SPEC_COLUMNS, "service_catalog_spec", where=("id = %s",))`.
  Where a constant bakes in a tail (`"... WHERE spec_id = %s ORDER BY position"`),
  the tail rides `where=` / `order_by=`. Column tuples reused by `_row_to_dict`
  (project-management already keeps them as tuples) are shared, not duplicated.
  The re-audit's additions use the same pattern — product-catalog/service-catalog
  `reference_data.py`/`promotions.py` (`_ENTRY_COLUMNS`/`_PROMOTION_COLUMNS` →
  tuples; SELECT constants via `select_from`) and project-management's
  `domain/assignment.py`/`domain/checklists.py` SELECT constants (their
  `_*_COLUMNS` tuples already exist). product-ordering `audit.py`'s `SELECT 1
  FROM {AUDIT_TABLE}` fold subquery is a variant (literal column `1`, not an
  identifier) — see § E.0.5.
- **(b) Paging helpers → `count_from` + `select_from(..., limit_offset=True)`.**
  The `where = " WHERE " + " AND ".join(clauses)` builder disappears (joining
  lives inside the helper); fragments are the fixed condition literals from the
  existing `_*_LIST_CONDITIONS` dicts (verified: integration-hub
  `_SYSTEM_LIST_CONDITIONS`/`_MAPPING_LIST_CONDITIONS`, orchestration
  `_PLAN_LIST_CONDITIONS`, identity-access `_AUDIT_CONDITIONS`, and the
  per-service equivalents — all fixed `"column = %s"` literals). project-
  management's `_paged_query` changes signature from
  `(select_sql, count_sql, where, order_by, ...)` to
  `(table, columns, where, order_by, offset, limit, ...)` — all 7 call sites
  pass single-table selects and plain `SELECT COUNT(*) FROM <table>` counts
  (verified 2026-12-14), so the helper shape covers every one; `order_by`
  arrives as a term string exactly as today (`"generated_at DESC"` et al.) and
  `order_by_clause` validates it.
  The re-audit's paging helpers use the same pattern: product-catalog and
  service-catalog `reference_data.py` (`list_entries`; ordering `created_at`)
  and `promotions.py` (`list_promotion_requests`; ordering `created_at DESC`),
  plus project-management `domain/assignment.py` (`list_rules`, ordering
  `priority ASC`) and `domain/checklists.py` (four list helpers; orderings
  `priority ASC`, `created_at ASC`, `accepted_at ASC`). `select_from` has no
  LIMIT-only form — the one LIMIT-only query keeps a fixed literal tail
  (pattern (g), m-3183).
- **(c) Dynamic patch-UPDATEs → `update_from`.** The `sets`/`assignments`
  fragments come from the fixed `_*_PATCHABLE_*_COLUMNS` dicts
  (`"column = %s"` literals) plus fixed extras (`"order_payload = %s"`,
  `"updated_at = now()"`); the builder becomes
  `update_from(table, set_fragments=(*sets, "updated_at = now()"), where=("id = %s",))`.
  The f-string `f"{column} = %s"` fragment builders are *not* SQL-shaped (no
  keyword) and stay — only the statement composition moves.
- **(d) integration-hub's `WHERE {where}` fragment joining** → the clauses go
  into `select_from(..., where=("deleted_at IS NULL", *clauses), order_by=...,
  limit_offset=True)` / `count_from(..., where=...)`; `_SYSTEM_LIST_ORDER`,
  `_LIST_LIMIT_OFFSET`, `_MAPPING_LIST_ORDER` constants are deleted (their text
  is regenerated by the helpers).
- **(e) project-management's INSERT f-strings → `insert_into`.**
  `insert_into("project_ra_item", _RA_ITEM_COLUMNS)` regenerates
  `(id, customer_project_id, ...) VALUES (%s, ... )` byte-identically (11
  columns ↔ 11 placeholders — verified against `_RA_INSERT_COLUMNS`/
  `_RA_INSERT_VALUES`, repository.py:861-870); the `_RA_INSERT_COLUMNS`/
  `_VALUES`/`_TASK_*` string constants are deleted; the existing column tuples
  (used by `_row_to_dict`) are the single source.
- **(f) Statically-constant concatenation is NOT migrated and NOT flagged.**
  `_SELECT_PROFILE + " WHERE id = %s"`-style sites (module constant + plain
  literal fragment — model-registry, party-account, project-management and
  others) are fixed SQL text: fully reviewable, request-uninfluencable, and
  outside the guard's stated contract (§ F). Normalizing them to helper calls
  is a **noted optional follow-up**, not this change — migrating them would
  roughly double the Phase C diff for zero safety gain (the HLD's
  behavior-preservation budget goes to the flagged nodes).
- **(g) LIMIT-only tail accepted (build finding m-3183).**
  project-management's `upcoming_appointments` (`repository.py:1615-1646`) is
  LIMIT-only (`SELECT … WHERE … ORDER BY valid_for_start LIMIT %s`). Because
  `select_from(..., limit_offset=True)` emits `" LIMIT %s OFFSET %s"` (wrong text
  and a missing OFFSET parameter), the migrated form is
  `select_from(_APPOINTMENT_COLUMNS, "project_appointment", where=where,
  order_by=("valid_for_start",)) + " LIMIT %s"`. Accepted for this change: the
  tail is a fixed literal with one bound value, the text is byte-identical to
  the captured pre-migration statement (§ E.3), and under § F.1 its text
  approximation (`<dyn> LIMIT %s`) contains no SQL keyword so the guard does not
  flag it. A `limit_only` option on `select_from` is a noted optional follow-up,
  not part of this change.

**E.2 — Group order (12) and group file scope (re-audit 2026-12-26):**

1. **product-catalog** — `repository.py` 10 · `reference_data.py` 6 ·
   `promotions.py` 4 (m-3154) → 20 nodes
2. **product-ordering** — `repository.py` 19 · `audit.py` 1 → 20 nodes
3. **service-ordering** — `repository.py` 7
4. **orchestration** — `repository.py` 16
5. **inventory-sync** — `repository.py` 33
6. **billing-bridge** — `repository.py` 17
7. **service-catalog** — `repository.py` 20 · `reference_data.py` 6 ·
   `promotions.py` 4 (m-3173) → 30 nodes
8. **integration-hub** — `repository.py` 18
9. **project-management** — `repository.py` 6 · `domain/assignment.py` 3 ·
   `domain/checklists.py` 12 (m-3184) → 21 nodes
10. **party-account** — `repository.py` 4
11. **model-registry** — `repository.py` 10
12. **identity-access** — `audit_entries.py` 3

(HLD order for the nine — column-list-only first, the two composition-heavy cases
last — then the three audit-found groups, smallest first.) Scope pending a plan
update (§ E.0.5): py-common `audit.py` (2) and notifications `repository.py` (1)
are outside these 12 repository groups. Every group's files list and test list
must cover the listed source files (plus the existing repository/service test
modules and the § E.3 goldens).

**E.3 — Byte-shape verification per group (answer to HLD Q6).** For every
migrated constant in the group:

1. **Before editing**, capture the generated SQL text (the fakedb
   `executed[-1][0]` or a one-liner printing the constant).
2. **Golden assertions**: add a small `# composed-statement goldens` section to
   the service's repository test file asserting each migrated constant `==` the
   captured text (exact string equality — this is the byte-identity proof, and
   it survives the migration as a regression pin).
3. Existing suite green per group (the fakedb `on(...)` substring patterns and
   the SQL-substring asserts keep matching because the text does not change);
   ruff/mypy clean for touched files.

For the re-audit's additional files (§ E.0.5) the same capture-before-edit /
golden protocol applies; each group's existing test suite (and the
reference_data/promotion/domain test modules) remains the regression net.

No behavior change is possible beyond text identity: values stay `%s`-bound,
parameter order and placeholders are unchanged, and the helpers only regenerate
the same statement text.

**Rollback:** per-group revert; goldens make any text drift visible at the
group's own commit, not later.

### F. Phase D — the repository guard: `tests/repo/test_no_fstring_sql.py`

**Tree and wiring (answer to HLD Q3 / Open Question 3).** One self-contained
file, `tests/repo/test_no_fstring_sql.py` (new `tests/repo/` tree alongside
`tests/security`, `tests/contract`). It is collected by the bare root
`uv run pytest` (root `pyproject.toml` `testpaths = ["services", "packages",
"tests"]` — verified 2026-12-14) and by `tests/run_all_pytest.py` (which
appends `ROOT/"tests"` as its own target), hence by the existing `npm run check`
flow. No new CI infrastructure (the repo has no GitHub Actions — HLD D-H5).
**Python version note for the implementer:** the guard must run under the repo
environment (uv, Python 3.13) like every other suite — the audit's first run on
a system Python (<3.10) hit `SyntaxError` on `match`/`type`-statement files
(e.g. party-account `sync.py`, service-catalog `common.py`); `uv run pytest`
never does.

**F.1 — Detection algorithm (prototyped and run against the tree; § E.0):**

1. **Scope:** every `*.py` under `services/*/src`, `packages/*/src`,
   `simulators/*/src` (skip `__pycache__`). `tests/` everywhere is excluded —
   fixtures legitimately contain hostile SQL strings (the relocated injection
   scenarios live there).
2. **Module constant map:** per file, `Name -> str` for module-level
   `Assign`/`AnnAssign` whose value is a string constant (so
   `f"SELECT {_COLUMNS} FROM t"` resolves its interpolated column constant).
3. **Flagged construction nodes:**
   - `JoinedStr` (f-strings) — **always**, when SQL-shaped;
   - `Call` to `.format` on a string-like receiver — **always**, when
     SQL-shaped;
   - `BinOp` `%` with a string-like left side — **always**, when SQL-shaped;
   - `BinOp` `+` chains — **only when at least one operand is not statically
     resolvable** (a `Name` outside the constant map, a `Call`, an attribute,
     a subscript, a non-str constant): the runtime-determined class, which is
     the injection-reachable one. Statically-constant concatenation of SQL
     literals is documented as outside the guard's contract (§ E.1(f)) — it is
     fixed text, reviewable, and cannot be request-influenced.
   - `Call` to `.join` on a list whose **any operand is not statically
     resolvable** (a `Name` outside the constant map, a `Call`, an attribute,
     a subscript, a non-str constant) — **when SQL-shaped** (SEC-TM-2/m-1585
     refinement: closes the bare-`"".join([...])` bypass shape; the SQL-shape
     test keeps fixed-literal non-SQL joins unflagged).
   Nested `+` chains count once (outermost node) to avoid double-reporting.
4. **Text approximation:** literals + constant-map-resolvable names +
   `<dyn>` holes for runtime pieces; the SQL-shape test runs on that text.
5. **SQL-shape heuristic (case-sensitive — production SQL is uppercase; the
   error-message f-strings that saturate service-catalog's repository are
   mixed-case and must NOT flag):** any of
   `SELECT\b` · `INSERT\s+INTO` · `DELETE\s+FROM` · `UPDATE\s+\S+\s+SET` ·
   `ORDER\s+BY` · `WHERE`. The `UPDATE` rule requires the `SET` tail — a bare
   `\bUPDATE\b` false-positives on the simulator's DynamoDB key
   `f"UPDATE#{id}"` (evidence: § E.0 item 2). Docstrings are plain `Constant`
   nodes, never construction nodes — they are not scanned.
6. **Failure output:** one `assert`-style failure per file listing every
   violation as `path:line [kind] snippet` plus the remediation pointer
   ("compose via `galaxy_common.db` helpers (`select_from`/`count_from`/
   `insert_into`/`update_from`/`column_list`/`order_by_clause`), or — only with
   a rationale comment and review — add the file to `ALLOWLIST`").

**Accepted residual (threat-model SEC-TM-2, board m-1585):** three construction
shapes evade the F.1 flagged-node kinds and are deliberately outside the
guard's regression-prevention contract: (1) lowercase SQL in f-strings (the
heuristic is case-sensitive; a deliberately-lowercase SQL fragment is not
flagged — the helper's runtime backstop is the mitigation), (2) a bare
`"".join([...])` whose operands are dynamic and whose literal fragments
individually look non-SQL (joins today appear only inside BinOps, which the
`+` rule catches; verified no bare-join SQL site exists), (3) indirect
construction (getattr-style). The helper is the runtime backstop for all
three; the guard exists to prevent regressions in the common shapes, not to be
a proof checker. Shape (2) is closed by the F.1 `.join` flagged-node kind
above (SEC-TM-2 refinement), narrowing the residual to shapes (1) and (3).

**F.2 — Allow-list (exactly two entries, explicit, commented, cannot silently
grow):**

```python
ALLOWLIST: dict[str, str] = {
    # The validated composition helper itself — the ONLY sanctioned
    # interpolation point (ADR-0033). Every identifier it interpolates is
    # regex-validated and fail-closed.
    "packages/py-common/src/galaxy_common/db.py": "the SQL-composition helper",
    # event-hub's recovery sweeper: its two `{table}` interpolations are
    # regex-validated (TABLE_NAME_RE, D9/T-7) and the sweeper is the recovery
    # owner — out of scope per board m-1483 D1. Migrating it to the helper is
    # a noted follow-up (would shrink this list to the helper alone).
    "services/event-hub/src/event_hub/sweeper.py": "regex-validated {table} interpolation; out of scope (m-1483 D1)",
}
```

Widening it is a review-visible diff — never a silent config (HLD › Security).

**F.3 — Guard self-tests (in the same file; the detector is a pure function
`find_violations(source: str) -> list[Violation]` so it is testable without
touching the tree):**

- **Synthetic positives (must flag):** `f"SELECT {cols} FROM t"`; an f-string
  referencing a module constant column list; `" WHERE " + " AND ".join(x)`;
  `"... SET " + ", ".join(assignments) + " WHERE id = %s"`;
  `"...".format(sets=...)`; `"... WHERE %s" % (x,)`; a multi-line f-string
  with constant parts.
- **Synthetic negatives (must NOT flag):** error-message f-strings
  (`f"Version {version} already exists"`); plain string literals containing
  SQL keywords; statically-constant concatenation (`_SELECT_X + " WHERE id = %s"`
  where `_SELECT_X` is a module constant); docstrings containing SQL; the
  DynamoDB key `f"UPDATE#{update_id}"`; `", ".join(...)` of non-SQL fragments;
  `%s` placeholders inside plain literals.
- **Tree test:** walk the scoped tree and assert zero violations — this *is*
  the build gate (root `uv run pytest`, `npm run check`).
- **Negative demonstration (HLD Phase D exit):** the synthetic positives prove
  a reintroduced f-string fails; the test report additionally records a
  one-off manual demo — a scratch file with one f-string SQL placed under
  `services/*/src`, guard run, failure observed, file deleted (never committed).

**F.4 — Why pytest and not ruff/scripts (HLD D-H5 rationale, unchanged):**
ruff has no custom rules; there is no GitHub Actions to wire; the root pytest
invocation is already the cross-cutting check home and gives per-file failure
messages. A bespoke `scripts/` lint was the acceptable alternative — rejected
as a second check mechanism for no gain.

**Landing order:** Phase D lands **last**, after all 12 Phase C groups (plus
Phase A's `events.py` migration), so the tree test is green on arrival with the
two-entry allow-list. (The HLD's allow-list-shrinking variant — guard first
with a temporary list of not-yet-migrated files — remains acceptable to the
delivery planner but is not required and not specified here.)

### G. Convergence deltas (each deliberate; each additive or already-specified)

| # | Deviation today | After the refactor | Behavior impact |
|---|---|---|---|
| 1 | **orchestration's tail omits `PublishFailures`** (events.py:300-340 logs only — the other nine emit; the hub alarm watches `PublishFailures` in the `Galaxy` namespace, set by `POWERTOOLS_METRICS_NAMESPACE=Galaxy` on every Lambda, `infra/lib/constructs/galaxy-python-function.ts`) | The shared tail emits the metric like the other nine | **Additive observability — closes a real alarm blind spot.** No event/API change; the existing alarm picks it up with no infra change |
| 2 | **service-catalog tolerates a `None` publisher** (skip-with-log) while the other nine assume non-null | `None` → warn + skip is the uniform tail behavior (§ A.2) | None in production (the other nine's factories never return `None` when wired; service-catalog's returns `None` only when `GALAXY_HUB_PUBLISH_URL` is unset — its skip is preserved, now as the canonical case) |
| 3 | **product-catalog's single-row `publish_state_change`** | Signature-identical shim delegating to `OUTBOX.publish([row], ...)` | None — identical semantics, one row |
| 4 | **model-registry's env-driven table** (`GALAXY_OUTBOX_TABLE`, import-time resolution) | Preserved exactly: `outbox_table()` stays; the binding receives the resolved constant | None |
| 5 | **Log wording diverges** (three near-identical variants; marking-failure text wraps differently) | Converges to the canonical § A.2 wording, through the shared `setup_observability()` logger — `CorrelationFilter` stamps `correlation_id` on every record (§8.5), `RedactionFilter` applies (§8.6) | None observable: verified 2026-12-14 that no test asserts exact tail log text (the only match platform-wide is a comment in project-management's test_events.py:216); log *content* rules unchanged (`eventId`/`status`/`error_type`, never the envelope) |
| 6 | **Ten repository mark copies + ten tail copies** | One shared implementation; per-component wiring reduced to a logic-free `OutboxBinding` | None — the point of the change: drift becomes structurally impossible |

Idempotency/recovery contract is untouched everywhere: at-least-once, consumer
dedupe on `eventId`, sweeper republish, quarantine after 5, per-table
containment.

### H. Configuration, security, observability, error model

- **Configuration:** no new environment variables, SSM parameters or feature
  flags. Existing wiring is untouched: `GALAXY_OUTBOX_TABLES` (sweeper
  registry), `GALAXY_OUTBOX_TABLE` (model-registry), `GALAXY_HUB_PUBLISH_URL`,
  `GALAXY_DSQL_*`, `POWERTOOLS_METRICS_NAMESPACE`, `GALAXY_OCC_*`. No CDK
  change; no deploy-time action beyond the normal code deploy.
- **IAM / secrets:** no role, policy or credential change — the tail calls the
  same hub publish boundary with the same per-component M2M tokens (unchanged
  `m2m.py` per ADR-0003/m-1483 D4); no new network egress (the hub URL is the
  existing env-configured boundary; SSRF posture unchanged — the tail never
  calls user input); no new secret paths.
- **SQL safety (the hardening's point):** every interpolated identifier passes
  `SQL_IDENTIFIER_RE` at composition time and fails closed (`ValueError`, value
  never echoed); clause fragments are fixed literals (guard-enforced) and
  additionally rejected if they contain `;`, `--` or `/*`; values remain
  `%s`-bound everywhere. The `tests/repo` guard makes f-string/format/%-built
  and runtime-concatenated SQL-shaped strings a build failure outside the
  helper.
- **Error model:** the helpers raise the `ValueError` family only (fail closed,
  no value echo). `OutboxBinding.publish` never raises (§ A.2) — publish and
  marking failures are absorbed, logged and metriced; `db.transaction`'s
  existing semantics (`OccExhaustedError` after bounded jittered retry,
  connection invalidation on `OperationalError`) are unchanged — the mark path
  simply absorbs whatever they raise, as every tail does today. No HTTP surface
  changes (no API contract exists to change — `skip_specs`).
- **Observability:** `PublishFailures` metric name + `Galaxy` namespace
  unchanged; correlation id on every tail log line (strengthened — previously
  depended on each service's logger setup); no envelope/payload ever logged.

### I. Test design hooks (simulators / seed data)

None required: no simulator behavior changes, no seed data, no demo-script
changes. The demo path (order → events → sweeper recovery) runs on the same
wires; the existing per-service suites, the py-common suites (which gain § C),
the contract suites (`tests/contract`, untouched — no contract changed) and the
new guard are the whole test surface. Coverage: py-common gains the relocated +
new tests (the ≥80% changed-package threshold applies to `galaxy_common` and
the touched service packages; the shims are two-liners fully covered through
the untouched call-site tests).

### J. Resolution of the HLD's "For detailed design" questions

1. **Helper API surface (§ B):** `safe_identifier(name)`, `column_list(*columns)`,
   `order_by_clause(*terms)`, `select_from(columns, table, *, where, order_by,
   limit_offset)`, plus `count_from`, `insert_into`, `update_from` (the audit
   showed the platform's real statements need the COUNT/INSERT/UPDATE composers
   — `select_from` alone cannot express them). WHERE/SET fragment joining rides
   inside the statement composers (no standalone fragment helper — § B). Errors:
   `ValueError` family, fail closed, rejected values never echoed.
2. **`OutboxBinding` (§ A.1):** frozen dataclass; `publish(rows, *, provider=None)`
   with `provider_default` fallback; `write()` exposed and the binding owns the
   writer, but Phase B leaves per-service write helpers on `OutboxWriter`
   (minimum diff; behavior identical — HLD Open Question 2 resolved); re-exports
   added to `galaxy_common/__init__.py` (§ A.4).
3. **py-common test layout (§ C):** `test_common_outbox.py` (12-case error
   matrix + the relocated conditional-mark scenarios verbatim, including both
   injection-style cases and the combined-guard mark portion) +
   `test_sql_composition.py` (helper units + byte-shape goldens); fakes via
   `galaxy_common.testing.FakeExecutor`/`InMemoryPublisher`, a test-local
   recording provider, a monkeypatched metrics recorder and `caplog`.
4. **Pre-deletion verification (§ D.4, § C.3):** the complete grep inventory
   (12 call sites across 10 services, listed with files and lines) and the
   per-group protocol: binding+shim → suite green → delete repository copies +
   relocated tests → suite green, all within one commit group per service.
5. **Guard implementation (§ F):** exact node patterns (`JoinedStr`, `.format`,
   `BinOp %`, `BinOp +` with a dynamic operand), the case-sensitive SQL-shape
   heuristic with the tightened `UPDATE … SET` rule (simulator false-positive
   evidence), scope (`services|packages|simulators */src`; `tests/` excluded),
   the two-entry commented allow-list, and synthetic positive/negative self-
   tests plus the tree test. Location: `tests/repo/test_no_fstring_sql.py`.
6. **Phase C mechanics (§ E):** 12 groups (audit-corrected — party-account,
   model-registry, identity-access join because the guard's concatenation rule
   reaches their dynamic sites); seven migration patterns (a)–(g) (g records
   the accepted LIMIT-only tail, m-3183); byte-shape equality proven per group
   by captured-text golden assertions plus the existing suites;
   integration-hub's fragment joining and project-management's
   `_paged_query`/INSERT lists are patterns (b)/(d)/(e), done last among the
   nine as the HLD ordered. The 2026-12-26 re-audit (§ E.0.3, § E.0.5)
   corrects the per-file node counts and adds flagged files inside groups 1, 2,
   7 and 9 (m-3154, m-3173, m-3184), plus two files outside the 12 groups
   (py-common `audit.py`, notifications `repository.py`) pending a planner
   scope update.
7. **`OutboxWriter` INSERT migration (§ B):** internal composition only —
   `insert_into` regenerates the identical statement; no `events.py` public
   surface change; its existing table validation and error message stay.

**HLD Open Questions (deferrable) — resolved here:** (1) migrating the
sweeper's two `{table}` interpolations to the helper stays a **follow-up**
(allow-listed with rationale; shrinking the list to the helper alone);
(2) write helpers stay on `OutboxWriter` in Phase B (§ A.1); (3) guard tree
name/location and heuristic pinned to `tests/repo/test_no_fstring_sql.py` with
the § F.1 algorithm.

### Migration-plan deltas vs the HLD (recorded for the factory)

- **Phase A** gains one mechanical edit: `events.py`'s INSERT composed via
  `insert_into` (§ B) — it was already in the HLD's Phase A ("migrate
  `OutboxWriter`'s own INSERT to the helper"); this section pins the exact call.
- **Phase B**: unchanged (10 groups, order, per-group green). One refinement:
  service-catalog's binding is sink-owned, not module-level (§ D.10).
- **Phase C**: **12 groups, not 9** (§ E.0 — audit evidence; board decision
  posted on m-1549). Everything else as the HLD ordered. The 2026-12-26
  re-audit (§ E.0.3, § E.0.5) corrects the per-file node counts and records the
  in-group file additions (m-3154, m-3173, m-3184) plus the two out-of-group
  files pending a planner scope update; the accepted LIMIT-only tail is
  pattern (g) (m-3183).
- **Phase D**: unchanged (1 group, two-entry allow-list, green on arrival),
  with the heuristic and tree location pinned (§ F).
- **Exit criteria**: unchanged — all suites, py-common, contract suites and
  the guard green; `npx openspec validate refactor-shared-outbox-sweeper
  --strict` passes; no spec deltas (`skip_specs`).
