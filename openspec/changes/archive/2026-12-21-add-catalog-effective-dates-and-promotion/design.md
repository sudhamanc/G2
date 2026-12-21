# Design

## Context

See `proposal.md` — Why (OM-CAT-13/15/17). The delivered catalogs
(`openspec/changes/archive/2026-12-06-add-product-catalog`,
`2026-12-06-add-service-catalog`) establish the shape this change extends,
additively:

- **product-catalog:** one router Lambda + one HTTP API
  (`/tmf-api/productCatalogManagement/v5`), version-as-row
  (`product_specification`, `UNIQUE(family_key, version_number)`), lifecycle
  `draft → test → active → retired` enforced on `PATCH lifecycleStatus`,
  mutations gated by the Cedar action `manageProductSpecification`
  (`catalogManager` role; admin via the `adminFullAccess` blanket), events via
  the transactional outbox `product_catalog_outbox` → hub publish boundary.
- **service-catalog:** same shape (`/tmf-api/serviceCatalogManagement/v5`,
  `service_catalog_spec`, `service_catalog_rule` / `_target` / `_head`,
  `service_catalog_outbox`), Cedar action `manageServiceCatalog`
  (`serviceDesigner`), OCC guard rows for cross-row invariants (D9),
  `decomposition_rule_head` with **one active rule per product spec version**.

Constraints that shape the approach: AGENTS.md §8.4 (DSQL: typed columns for
every filtered/sorted field, `text`+`CHECK` enums, `CREATE INDEX ASYNC`, OCC
retries, one DDL per migration file), §8.6 (Cedar authorization; approval
separation), §8.2 (idempotent commands), §7 (us-east-2 only, no hourly-charged
service without an ADR, free-plan services only). The parallel catalog-cluster
changes (#22 `add-reference-data-management`, #28
`allow-retired-versions-for-lifecycle-orders`) are ADD-only and must not be
modified; factory arbitration m-1476 fixes the cluster archive order
#28 → #22 → #21, so this change archives last and this design is strictly
additive to their blocks. Analyst scope decisions are recorded in board
m-1490 (adopted here in full).

## Goals / Non-Goals

**Goals (design-level):**

- Effective dates (`validFrom`/`validTo`) as typed DSQL columns with an
  authoring-time consistency check, an activation gate (409 before
  `validFrom`), and scheduled expiry retirement that reuses the delivered
  state-change events — no new event type for retirement.
- The environment dimension (`dev|test|prod`) as catalog data inside one
  deployment: dev-only direct authoring enforced fail-closed through Cedar,
  `test`/`prod` written exclusively by promotion application.
- A `promotionRequest` resource family per component with an independent
  approver, synchronous atomic application in a single DSQL transaction, and
  one-step most-recent-only rollback with a recorded rollback point.
- An immutable, per-component, read-only TMF630-style audit collection whose
  record shape follows the delivered-pattern ADRs for audit trails
  (ADR-0021/0022 of `add-entity-audit-trail`), plus `PromotionStateChangeEvent`
  via the existing outbox tables.

**Non-Goals (design-level):**

- No new component, stack, HTTP API, event type for retirement, secret or
  event-hub machinery (outbox tables and sweeper registry entries already
  exist); no durable executions; no UI, agents or MCP tools (proposal scope).
- No changes to product-ordering intake, decomposition behaviour,
  fulfillment-pattern promotion, pattern/reference-data effective dates, or
  cross-deployment promotion (proposal Out of scope).
- No rebase against #28 and no edit of #22/#28 spec blocks (m-1476); this
  design adds columns, tables, resources, actions and events only.

## Decisions

The environment/promotion/rollback model is **ADR-0026** (environments as
data, approval-gated next-environment promotion, single-step rollback); the
expiry-retirement scheduler shape is **ADR-0027** (per-component scheduled
sweep reusing the delivered lifecycle events). Both are linked from the
decisions below and live in `docs/adr/`.

- **D1 — Environments are a typed catalog-data column; dev-only authoring is
  fail-closed in Cedar. (ADR-0026 §1–2)** `product_specification`,
  `service_catalog_spec` and `service_catalog_rule` gain
  `environment text NOT NULL DEFAULT 'dev'` (CHECK `dev|test|prod`), assigned
  at creation, immutable, filterable (async index). The authoring actions
  (`manageProductSpecification`, `manageServiceCatalog`) are evaluated with
  `context.environment` and carry an **explicit `has`-guarded Cedar forbid**
  (`unless { context has environment && context.environment == "dev" }` —
  threat-model TM-01: the `has` guard makes a missing key deny instead of
  silently failing open) — create/patch naming `test`/`prod`, or patching a
  promoted version, is 403 and a VP outage cannot leak writes
  upward. *Alternative rejected:* a plain domain check (bypasses §8.6, does
  not fail closed); separate deployments per environment (m-1490 decision 1).
- **D2 — Version numbering and rule heads become per-environment.
  (ADR-0026 §1, §6)** The delivered unique constraints
  `UNIQUE(family_key, version_number)` (both catalogs) and
  `UNIQUE(product_spec_id, version_number)` (rules) are replaced by the same
  triples **including `environment`** — promotions continue the target
  environment's own numbering. `service_catalog_rule_head` becomes keyed
  `(product_spec_id, environment)` so "one active rule per product spec
  version" holds within an environment; an environment-ambiguous read
  (rule `evaluate`, decomposition head lookup) resolves to the **highest
  environment with an active rule** (prod > test > dev), preserving today's
  dev-only behaviour exactly. Every existing row backfills to `dev` via the
  column `DEFAULT` — no data migration.
- **D3 — `promotionRequest` is a TMF630-style extension resource family in
  each existing component. (ADR-0026 §3)** One table per component
  (`product_promotion_request`, `service_catalog_promotion_request`), typed
  columns for everything filtered (`source_type`, `family_key`,
  `source_version_id`, `target_environment`, `state`, `requester_id`,
  `approver_id`, reason/rejection fields, `rollback_point_version_id`,
  `applied_version_id`). Only next-environment moves (400 otherwise); the
  source must be `active` (409 otherwise — pins the promotion content at
  creation time, threat-model TM-02); source
  `pendingApproval → promoted | rejected | cancelled | rolledBack`; one
  pending request per family enforced by a re-validate-on-OCC-retry guarded
  check inside the creation transaction (DSQL write-skew note); creation
  requires `Idempotency-Key` via the delivered `IdempotencyGateway`.
  *Alternative rejected:* a partial unique index (DSQL subset support not
  documented; the OCC-guarded check uses delivered machinery only).
- **D4 — Approval applies the promotion synchronously and atomically in one
  DSQL transaction; approval actions are separate from authoring actions.
  (ADR-0026 §2, §4)** Approval/rejection require a new Cedar action
  `approveCatalogPromotion` (per component) permitted **only** via the
  delivered `adminFullAccess` blanket — platform admin by construction, 403
  for every other role; self-approval is an application check (409); approval
  while the source's `validFrom` is future is 409 and the request stays
  `pendingApproval`; approval also re-checks the source is still `active`
  (409 — TM-02) and its `validTo` has not passed (409 `SourceExpired` —
  TM-04). The apply transaction copies the source version **and
  its child rows** (characteristics, service links; rule targets) into the
  target environment as `max(version_number)+1` for `(family, environment)`,
  created directly `active`; retires the target predecessor in the same
  transaction recording it as `rollback_point_version_id`; moves the request
  to terminal `promoted`; writes audit rows and outbox rows. Any failure
  aborts everything: request stays pending, target unchanged. Rollback uses a
  third action `rollbackCatalogPromotion` (author role + admin) so neither
  promotion operation is caught by D1's forbid. *Alternative rejected:* async
  apply (approved-but-not-applied gap, ruled out by m-1490 decision 3).
- **D5 — Rollback is one step, most-recent-only, once per promotion; the
  `retired → active` re-activation is an internal promotion operation.
  (ADR-0026 §5)** Only the most recent applied promotion of the family in
  its target environment can be rolled back (409 otherwise, 409 on a second
  attempt, 400 without a reason). The rollback point becomes `active` and the
  promoted version `retired`; with no rollback point the promoted version is
  retired, leaving none active. This re-activation is **not** a client
  lifecycle `PATCH` — the delivered "retired is terminal for clients"
  requirement is untouched; the internal path is state-guarded and audited.
- **D6 — Effective dates are typed columns; the activation gate is checked at
  transition time and again at promotion approval.** `valid_from`/`valid_to`
  are `timestamptz` columns (typed per §8.4 — the sweep and the gate filter
  on them), settable at creation, patchable only while the version is not
  `active` (409 once active), `valid_to <= valid_from` rejected 400 storing
  nothing. The `test → active` transition refuses with 409 naming the date
  while `now() < valid_from`, state unchanged, **no event**; the same check
  guards promotion application (D4). Promotion copies effective dates with
  the configuration (they are content), and the approval-time gate guarantees
  the copy lands consistent.
- **D7 — Expiry retirement is a per-component scheduled sweep reusing the
  delivered events. (ADR-0027)** A dedicated sweep handler in each service
  bundle, deployed as a small Lambda inside the existing stacks, triggered by
  EventBridge Scheduler (default every 15 minutes, configurable). Each run:
  query `active` versions with `valid_to <= now()`, then per row one small
  transaction — state-guarded conditional `UPDATE … WHERE lifecycle_status =
  'active'` (a re-run or overlapping run is a no-op: **exactly one
  retirement, exactly one event**), audit row (actor = component,
  `actor_type='system'`), outbox row reusing
  `ProductSpecificationStateChangeEvent` / `ServiceSpecificationStateChangeEvent`.
  service-catalog skips specs referenced by an active decomposition rule
  (same-environment scope). No on-demand trigger endpoint in this change
  (open question). *Alternatives rejected:* per-version durable timers, HTTP
  endpoint invocation, a shared cross-component sweeper, lazy retire-on-read.
- **D8 — Audit: per-component append-only records + a read-only TMF630-style
  `auditRecord` collection, following the audit-trail ADR pattern
  (ADR-0021/0022 of `add-entity-audit-trail`).** One `audit_record` table per
  catalog (`product_catalog_audit_record`, `service_catalog_audit_record`)
  with the same record shape as ADR-0021 (entity type/id, action, actor id +
  type, correlation id, old/new values jsonb, `recorded_at`; plus an
  `environment` column; no `order_id` — catalogs have no orders), written
  **in the same transaction** as every successful configuration change
  (create, update, transition, deletion, promotion apply, rollback, approval,
  rejection, cancellation, expiry retirement). Rejected/failed operations
  write nothing — the write happens only on the committed path, so this is
  structural. The collection (`GET …/auditRecord`) is TMF630 (offset/limit,
  `X-Total-Count`/`X-Result-Count`, `fields=`, newest first, filters
  `entityId`/`entityType`/`action`/`actorId`/`environment`), **auth-only reads
  (401 without a token, matching catalog reads)** and **no write routes exist
  — any mutation method is a TMF-shaped 405** because no PATCH/DELETE route
  or DML path is registered (ADR-0022's structural approach). If
  `add-entity-audit-trail` delivers `galaxy_common.audit` first, the shared
  module is reused; otherwise the catalog implements the same shape locally —
  no spec impact either way. *Alternative rejected:* audit as events (no
  consumer; ADR-0022 already rejected that); cross-component audit API
  (m-1490 decision 4).
- **D9 — Events go through the existing outbox tables; one new event type
  pair.** `PromotionStateChangeEvent`
  (`galaxy.product-catalog.PromotionStateChangeEvent`,
  `galaxy.service-catalog.PromotionStateChangeEvent`; subject = promotion
  request id, `correlationid`, no `orderid`) is written to
  `product_catalog_outbox` / `service_catalog_outbox` in the same transaction
  as each promotion state change and published post-commit through the
  delivered hub boundary; both tables are **already registered** with the
  sweeper — no registry change. Expiry retirement and promotion-induced
  version transitions reuse the **existing** state-change event types
  unchanged. A rejected attempt publishes nothing (the outbox row is written
  only inside the committing transaction). New AsyncAPI channels are added;
  no consumer is required (hub-registered listeners receive them).
- **D10 — Strictly additive with the parallel cluster. (m-1476)** No
  MODIFIED/REMOVED deltas; #22's reference-data tables and #28's
  reference-eligibility rule are untouched. The single point of contact with
  #28 is behavioural, not textual: rollback re-activates a `retired` version
  (D5) and expiry retires versions (#28 decides which orders may reference
  them) — both flow through #28's rules without editing them. The
  unique-constraint replacement (D2) touches only columns this change owns
  the semantics of; all existing rows are `dev`.

## Risks / Trade-offs

- **[The unique-constraint swap and rule-head key change modify delivered
  tables]** → They are the only non-additive DDL in the cluster: new column +
  replaced constraint/key, backfilled by the idempotent UPDATE backfill (all
  rows are dev). Mitigation: the technical designer verifies `ALTER TABLE`
  (add column — no DEFAULT, DSQL rejects it — drop/add constraint) against
  the DSQL subset before coding; a failed constraint drop falls back to a new unique index +
  application guard, which satisfies the same invariants.
- **[Write skew: two concurrent promotion creations for one family, or a
  rollback racing a newer promotion]** → Both invariants are re-validated
  inside the OCC-retried transaction (delivered D9 pattern); a lost race
  becomes a clean 409, never a second pending request, a double apply or an
  out-of-order rollback.
- **[Rollback's internal `retired → active` reads oddly against the delivered
  "retired is terminal" requirement]** → It is an internal, action-guarded
  promotion operation, never a client `PATCH`; the API contract states
  retired is terminal for clients. Flagged to the #28 cluster in the board
  decision message so its reference-eligibility rule is checked against
  re-activated versions (their ADD-only rule already covers any retired
  version regardless of how it became retired).
- **[Environment-ambiguous rule reads (evaluate/decomposition head)]** →
  Highest-environment-with-active-rule resolution (D2) preserves current
  behaviour bit-for-bit until the first promotion; after that it picks the
  most-governed environment, which is the sane runtime semantic. The exact
  resolution order is pinned here so LLD cannot drift; a per-call
  `environment` parameter is a later, additive change.
- **[A promoted rule copy carries target service-spec ids verbatim (possibly
  dev ids)]** → The specs constrain only states, not target re-pointing;
  same-environment reference validation stays a rule-authoring concern.
  Accepted, recorded in ADR-0026 consequences, and suggested to the factory
  as a possible later change — it does not change this change's specs.
- **[A promoted product-spec version's service links may reference service
  specs not yet promoted]** → Links are copied verbatim; the ordering chain
  resolves service specs by id at decomposition time, and rule authoring
  validates references at use. Consistency enforcement across components at
  promotion time is out of scope (would couple the two catalogs in one
  transaction — impossible anyway: no cross-database transactions).
- **[Expiry latency ≤ one sweep interval (default 15 min)]** → The spec
  scenarios say "the scheduled maintenance sweep runs", not "at the instant
  of expiry"; accepted, interval configurable.
- **[Fulfillment patterns are not environment-scoped (out of scope)]** → A
  promoted spec version carries its `fulfillment_pattern_id` (a reference to
  a pattern version authored in dev); pattern content is global today.
  Pattern promotion is explicitly deferred by the proposal; the copied
  reference stays readable and `fulfillable` semantics are unchanged.
  Pattern mutations authorize under `manageServiceCatalog` and therefore
  carry the `"dev"` context constant (› Handlers context matrix; board
  m-2423 decision) — pattern authoring is dev-side configuration, so the
  forbid never fires on it and the TM-01 missing-key deny cannot break these
  paths. When pattern environment scoping lands (deferred), the constant is
  replaced by the pattern's own `environment` column at the same wiring
  point.
- **[Audit growth]** → Showcase volumes (≤ 10^5–10^6 rows total, ADR-0021's
  accepted category); retention/archival is a deferred operational concern.
- **[OCC conflicts on hot rows (family version max+1, rule head)]** →
  Delivered strategy: jittered whole-transaction retry (5 attempts),
  exhaustion → TMF 503, never a silent double-write; the unique constraints
  make double version creation impossible even under retry.

## Migration Plan

All changes are **additive DDL and additive stack entries**; no existing
table semantics change beyond the constraint/key widening of D2 (which is
behaviour-preserving while every row is `dev`).

1. Migrations per component (`services/<catalog>/migrations/NNNN_*.sql`, one
   DDL statement per file, applied by the existing migration custom
   resources with the `schema_migrations` ledger):
   - add `environment`, `valid_from`, `valid_to` columns (+ async indexes) to
     the version tables; replace the version unique constraints per D2;
     add `environment` to `service_catalog_rule_head` and re-key it;
   - create `*_promotion_request` and `*_audit_record` tables + async indexes.
2. Redeploy `Galaxy-dev-ProductCatalog` and `Galaxy-dev-ServiceCatalog`
   (deploy order unchanged: Foundation → Identity → ComponentIdentities →
   EventHub → catalogs). Each stack gains: the two new Cedar actions and
   policies (additive), the dev-only forbid policies (additive), the sweep
   Lambda + EventBridge Scheduler schedule, and the sweep function's role
   grants (DSQL connect, hub publish — no auth grants; no inbound JWTs).
   No new stack, no sweeper-registry change (outbox tables already
   registered), no new secret.
3. Smoke (per catalog): create with `validFrom` future → activation 409
   naming the date; create naming `prod` → 403; promotion create → 201
   `pendingApproval`; self-approval → 409; non-admin approval → 403;
   approval → 200 `promoted` + target version `active` + predecessor
   `retired` recorded; listener receives `PromotionStateChangeEvent`;
   rollback → predecessor `active`; audit collection reads filter/paginate;
   `PATCH`/`DELETE` on an audit record → 405; sweep invocation retires an
   expired `active` version with exactly one state-change event.
4. **Rollback:** `cdk destroy` removes the new Lambdas/schedules/policies with
   the stacks. No data migration exists to reverse. The new tables/columns are
   inert for the **running (post-change) code** — the widened constraints
   accept the old dev-only traffic unchanged. Caveat (verified, board m-2548):
   a **revert to pre-change code** that omits `environment` would violate the
   `environment` NOT NULL CHECK on every new spec/rule insert, so a revert
   must either keep the `environment` column handling or drop the
   constraint/column first.

## Open Questions

- Whether an authorized on-demand sweep trigger (ops endpoint or manual
  Scheduler invoke) is wanted for demos — additive later; tests invoke the
  function directly meanwhile (ADR-0027 §5).
- The exact audit `action` vocabulary strings per component (contract-stage
  detail; the requirement only fixes that the listed change kinds are
  audited).
- Whether the promotion-request collection should also expose
  `targetEnvironment`/`state` filters beyond the required ones — contract
  detail, no spec impact.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. External
systems are not involved — the catalogs have no external-system integration.

```mermaid
flowchart TB
    CM["Catalog manager /<br/>Service designer (Cognito JWT)"]
    PA["Platform admin (Cognito JWT)"]
    RD["Any valid token<br/>(audit reads, collection reads)"]

    subgraph PC["Galaxy-dev-ProductCatalog (existing stack)"]
        PAPI["Router Lambda<br/>productSpecification + [new] promotionRequest, auditRecord<br/>[new] validFrom/validTo/environment"]
        PSW["[new] Expiry-sweep Lambda<br/>product_catalog.sweep.handler"]
    end

    subgraph SC["Galaxy-dev-ServiceCatalog (existing stack)"]
        SAPI["Router Lambda<br/>serviceSpec + rule + [new] promotionRequest, auditRecord<br/>[new] validFrom/validTo/environment"]
        SSW["[new] Expiry-sweep Lambda<br/>service_catalog.sweep.handler"]
    end

    SCH1["[new] EventBridge Scheduler<br/>rate 15m (configurable)"] --> PSW
    SCH2["[new] EventBridge Scheduler<br/>rate 15m (configurable)"] --> SSW

    PAPI --> VP["Verified Permissions / Cedar<br/>[new] approveCatalogPromotion, rollbackCatalogPromotion,<br/>dev-only forbid (additive policies)"]
    SAPI --> VP

    PAPI --> DB[("Aurora DSQL (shared cluster)<br/>[new cols] environment, valid_from, valid_to<br/>[new] product_promotion_request, product_catalog_audit_record")]
    PSW --> DB
    SAPI --> DB2[("Aurora DSQL (shared cluster)<br/>[new cols] environment, valid_from, valid_to<br/>[new] service_catalog_promotion_request, service_catalog_audit_record")]
    SSW --> DB2

    PAPI -->|"outbox rows, same TX"| OB1[("product_catalog_outbox<br/>(delivered, sweeper-registered)")]
    SAPI -->|"outbox rows, same TX"| OB2[("service_catalog_outbox<br/>(delivered, sweeper-registered)")]
    PSW --> OB1
    SSW --> OB2
    PSW -->|"post-commit publish"| HUB
    SSW -->|"post-commit publish"| HUB
    PAPI -->|"post-commit publish"| HUB["Event hub / EventBridge custom bus<br/>(delivered, TMF688 boundary)"]
    SAPI -->|"post-commit publish"| HUB
    SWEEP["Hub outbox sweeper (delivered)"] --> OB1
    SWEEP --> OB2
    HUB --> L["Registered listeners<br/>(no consumer required by this change)"]

    CM --> PAPI
    CM --> SAPI
    PA --> PAPI
    PA --> SAPI
    RD --> PAPI
    RD --> SAPI
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-catalog` | Effective dates on product spec versions (set/patch rules, activation gate, expiry retirement); environment scoping with dev-only authoring; promotion requests (create/cancel/approve/reject/apply/rollback); per-component audit trail | TMF620 `productSpecification` (+ `validFrom`/`validTo`/`environment`, filters); Galaxy extensions in TMF630 style: `promotionRequest`, read-only `auditRecord` | `product-catalog` |
| `service-catalog` | The same six behaviours for service spec versions **and decomposition rule versions** (rules carry environment, no effective dates) | TMF633 `serviceSpecification` (+ attributes); TMF630-style `promotionRequest` (source = spec or rule version), read-only `auditRecord` | `service-catalog` |
| `event-hub` | **Unchanged** — the delivered bus, publish boundary, hub/listener and outbox sweeper carry the new event types through the already-registered outbox tables | TMF688 (consumed as-is) | `event-hub` |
| `identity-access` | **Additive only** — new Cedar actions `approveCatalogPromotion`, `rollbackCatalogPromotion` per component + the dev-only forbid on the authoring actions; platform-admin approval via the delivered `adminFullAccess` blanket | TMF672 shapes / Cedar policy store (consumed as-is) | `identity-access` |

No other component is touched. product-ordering keeps validating
`lifecycleStatus = active` exactly as delivered; #28's reference-eligibility
rule governs retired versions regardless of how they became retired.

### Key flows

**Sync path — raise, approve and apply a promotion (per component; shown for
product-catalog, service-catalog is identical with `serviceDesigner` and rule
sources).**

```mermaid
sequenceDiagram
    participant CM as Catalog manager
    participant AD as Platform admin
    participant API as product-catalog router Lambda
    participant VP as Cedar (Verified Permissions)
    participant DB as Aurora DSQL
    participant Hub as Event hub publish boundary

    CM->>API: POST /promotionRequest (sourceVersionId, targetEnv=test, reason, Idempotency-Key)
    API->>VP: IsAuthorized manageProductSpecification (author action, env="dev" constant)
    API->>DB: TX: validate source exists (404) + source active (409)<br/>+ next-env move (400) + one-pending-per-family guarded check (409)<br/>INSERT pendingApproval + audit(created) + outbox(PromotionStateChangeEvent)
    API-->>CM: 201 + Location (state pendingApproval)
    AD->>API: POST /promotionRequest/{id} approval (approve)
    API->>VP: IsAuthorized approveCatalogPromotion (admin-only action)
    API->>DB: re-check state=pendingApproval, approver != requester (409),<br/>source validFrom passed + source still active + source validTo not passed<br/>(409 otherwise)
    API->>DB: ATOMIC APPLY TX: copy source version + child rows into target env<br/>as max(version_number)+1, state active; retire target predecessor,<br/>record rollback_point_version_id; request -> promoted;<br/>audit(approved, applied) + outbox(PromotionStateChangeEvent,<br/>SpecStateChangeEvent active, SpecStateChangeEvent retired)
    API-->>AD: 200 (state promoted)
    API->>Hub: post-commit publish (M2M); failure absorbed — sweeper recovers
```

**Async path — scheduled expiry retirement and event delivery.**

```mermaid
sequenceDiagram
    participant Sch as EventBridge Scheduler (rate 15m)
    participant SW as expiry-sweep Lambda
    participant DB as Aurora DSQL
    participant Hub as Event hub
    participant L as Registered listener

    Sch->>SW: invoke (no JWT — schedule-triggered)
    SW->>DB: SELECT active versions WHERE valid_to IS NOT NULL AND valid_to <= now()<br/>(typed columns + async index; service-catalog skips specs<br/>referenced by an active rule, same environment)
    loop per expired version (one small TX each)
        SW->>DB: conditional UPDATE lifecycle_status active->retired<br/>WHERE lifecycle_status='active' (re-run = no-op)<br/>+ audit(expired, actor=component, system) + outbox row
        SW->>Hub: publish existing ProductSpecificationStateChangeEvent /<br/>ServiceSpecificationStateChangeEvent (retired), subject = version id
    end
    Hub->>L: deliver to hub-registered listeners (dedupe on eventId);<br/>unpublished outbox rows recovered by the delivered sweeper
```

**Failure paths — gates, independence and atomicity (no event, no state
change, nothing stored).**

```mermaid
sequenceDiagram
    participant Caller as Any caller
    participant API as Catalog router Lambda
    participant VP as Cedar
    participant DB as Aurora DSQL

    Note over Caller,DB: Activation before validFrom
    Caller->>API: PATCH lifecycleStatus=active (validFrom in future)
    API->>DB: gate check: now() < valid_from
    API-->>Caller: 409 TMF Error naming validFrom; state unchanged; NO event

    Note over Caller,DB: Independence of approval
    Caller->>API: approve own pendingApproval request
    API->>VP: IsAuthorized approveCatalogPromotion
    API->>API: requester == approver ?
    API-->>Caller: 409 (self-approval); non-admin caller: 403; request pending

    Note over Caller,DB: Application failure mid-apply
    Caller->>API: approve (valid request)
    API->>DB: apply TX fails (OCC exhaustion / constraint / any error)
    Note over DB: whole transaction aborted — no target version,<br/>no predecessor retirement, no event row
    API-->>Caller: 503 (OCC) or TMF Error; request STAYS pendingApproval,<br/>target environment unchanged; retry safe (Idempotency/state guards)

    Note over Caller,DB: Rejected operations write nothing
    Caller->>API: any 4xx/503-rejected command
    Note over API,DB: no state change, no audit record, no outbox row —<br/>writes happen only inside the committing transaction (D8)
```

This is not an orchestration change: no plan coordinator, no durable
executions, no plan items are involved — every flow above is a plain
event-driven Lambda plus one DSQL transaction.

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced **[new]** | `galaxy.product-catalog.PromotionStateChangeEvent` | `product-catalog` (outbox → hub boundary) | Any hub-registered listener (none required by this change) | Announce every promotion state change — creation, approval, rejection, cancellation, rollback — subject = promotion request id |
| Produced **[new]** | `galaxy.service-catalog.PromotionStateChangeEvent` | `service-catalog` (same path) | Same | Same, for service spec and rule promotions |
| Produced (delivered type, **new emitters**) | `galaxy.product-catalog.ProductSpecificationStateChangeEvent` | `product-catalog` — now also from promotion apply (activated copy), rollback, and the expiry sweep | Same as delivered | Announce `active`/`retired` transitions with the new `lifecycleStatus`, subject = version id |
| Produced (delivered type, **new emitters**) | `galaxy.service-catalog.ServiceSpecificationStateChangeEvent`, `galaxy.service-catalog.DecompositionRuleStateChangeEvent` | `service-catalog` — same new emitters | Same | Same, for spec and rule versions |
| Consumed | — | — | — | This change consumes no events (no coordinator, no projections) |

Envelope invariants (delivered rules, unchanged): CloudEvents 1.0; `source` =
component; `subject` = promotion request id (promotion events) or version id
(state-change events); `correlationid` extension required and preserved;
`orderid` omitted (non-order events); `data.eventId` == envelope `id`
(consumers dedupe on it); **exactly one event per committed state change,
zero for rejected attempts** (outbox rows are written only inside the
committing transaction). Contracts: new `contracts/asyncapi/` channels for
both `PromotionStateChangeEvent` types referencing the platform envelope;
no hub/registry changes (the outbox tables are already sweeper-registered).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `product_specification` / `service_catalog_spec` / `service_catalog_rule` **[modified: columns + widened constraints]** | `product-catalog` / `service-catalog` | + `environment`, `valid_from`, `valid_to` typed columns; unique constraints re-keyed per `(family, environment)` / `(product_spec_id, environment)` (D2); existing rows backfill to `dev` via `DEFAULT` |
| `service_catalog_rule_head` **[modified: key]** | `service-catalog` | re-keyed `(product_spec_id, environment)` (D2/ADR-0026 §6) |
| `product_promotion_request`, `service_catalog_promotion_request` **[new]** | owning catalog | typed columns for every filter (D3); `rollback_point_version_id` is the rollback record |
| `product_catalog_audit_record`, `service_catalog_audit_record` **[new]** | owning catalog | append-only, ADR-0021 record shape + `environment`; no update/delete path exists |
| `product_catalog_outbox`, `service_catalog_outbox` (delivered) | owning catalog | unchanged; new event types flow through the same tables and sweeper registry entries |
| `galaxy-idempotency` (DynamoDB, delivered) | platform | shared; principal-scoped promotion-creation keys |
| Cedar policies, Cognito | `identity-access` | consumed as-is; this change adds actions/policies additively |

**Read models / projections:** none — the catalogs serve their own resources
directly from DSQL, and the audit collection is a direct read of its own
table (no projection). No cross-component reads are added (service-catalog's
existing product-spec reads for rule validation are unchanged).

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Event hub publish boundary | outbound | sync HTTP after commit (delivered `HubPublisher`) | M2M client credentials (delivered dedicated clients) | Publishes promotion + state-change envelopes; failure absorbed by the sweeper (layered retry ownership, §2.4) |
| EventBridge Scheduler **[new]** | inbound (trigger) | schedule → Lambda invoke, both catalogs | IAM only (no JWT on scheduled invocations) | Default 15-minute sweep trigger, configurable (ADR-0027) |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ; new actions evaluated fail-closed (VP error → 503 on mutations) |
| External systems (CPQ, Cosmos, OSO, NRM, inventories) | — | — | — | **None.** No simulator involvement; environments are catalog data, not deployments |

### Agents and MCP

None in this change (proposal scope). The seam: the two updated OpenAPI
contracts (including `promotionRequest` and the read-only `auditRecord`) are
the future MCP tool surface via AgentCore Gateway, and the `catalog-design`
agent would consume them — deferred, so the contracts stay strictly
TMF630-conformant and double as tool schemas without rework. No agent calls
promotion approval in this change; when exposed, the approval tool must
inherit the caller's own token so the Cedar approval separation holds.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (handler-side
  auth, delivered pattern — 401s keep the TMF `Error` body); (2) Lambda →
  DSQL (IAM auth token, no VPC); (3) Lambda → hub publish boundary (M2M);
  (4) Lambda → Cognito JWKS / Verified Permissions; (5) **[new]**
  EventBridge Scheduler → sweep Lambda (IAM-only invocation, no user
  context — the sweep's authority is its role, scoped to exactly the
  expired-retirement writes).
- **AuthN:** delivered Cognito JWT validation (RS256, cached JWKS,
  `token_use=access`, audience = PKCE + component M2M client ids).
- **AuthZ (fail-closed Cedar, §8.6):**
  - authoring actions `manageProductSpecification` / `manageServiceCatalog`
    gain an **explicit `has`-guarded forbid** — `unless { context has
    environment && context.environment == "dev" }` — so dev-only direct
    authoring and the 403 on editing promoted versions hold even under VP
    error (503, never allow) **and** when the `environment` context key is
    absent (a missing key denies, not allows — the plain `when` form would be
    fail-open on a missing key; threat-model TM-01);
  - `approveCatalogPromotion` (new): permitted only via `adminFullAccess` —
    platform admin; every other role 403; **self-approval is an application
    check (409)** because Cedar cannot see the requester on the request row;
  - `rollbackCatalogPromotion` (new): author role + admin;
  - promotion creation/cancellation: existing authoring action (spec requires
    the author role); cancel is additionally restricted to the requester
    (application check);
  - reads (collections, promotion requests, **audit records**): valid token
    only — no Cedar decision, matching the delivered catalog read model (D8
    of the delivered product-catalog design; no scoping dimension exists).
- **Immutability:** audit records have no update/delete route, no DML path
  and no cascade — 405 is structural (no route registered); promoted versions
  in `test`/`prod` are unreachable by authoring patches (forbid + the
  delivered active-version immutability).
- **Secrets:** no new secrets. No PII: catalog configuration and audit
  records carry Cognito subs and reasons — internal, non-sensitive
  (same classification as the delivered audit trails). `assert_no_secrets`
  runs before any outbox/audit row is written (delivered pattern).
- **Input validation:** every payload validated at the boundary (Pydantic v2)
  — `validTo <= validFrom` → 400; non-next-environment target → 400;
  unknown source → 404; SQL parameterized only; no caller-supplied URL is
  fetched anywhere in this change (no SSRF surface).
- **Idempotency:** promotion creation requires `Idempotency-Key`
  (principal-scoped, shared table; failed commands do not consume the key);
  approval/rollback/cancel are state-guarded (a replay hits the state check
  and gets a clean 409, never a second apply).

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for reads, promotion creation and
  approval decisions; the **atomic apply** (copy + child rows + predecessor
  retirement + audit + outbox in one transaction) targets p95 ≤ 1.5 s at
  showcase scale — a handful of inserts in one short transaction, DSQL
  single-digit-ms statements, one Cedar call (~10–50 ms, 3 s fail-closed
  ceiling). Post-commit hub publish never gates the outcome (delivered).
- **Sweep:** each run is a bounded paginated query + per-row small
  transactions; hundreds of versions ⇒ sub-second runs. Expiry latency ≤ one
  interval (default 15 min).
- **Showcase volumes:** ≤ 1,000 spec families per catalog, ≤ 10,000 versions
  total, ≤ ~1,000 promotion requests, ≤ 10^5 audit records, ≤ 100 lifecycle
  events/day (sweeps add ≤ a handful/day) — trivial for every service used;
  no batching, caching or partitioning needed.
- **Availability:** no singletons, no always-on compute; Lambda and DSQL are
  multi-AZ; a hub outage delays events (sweeper recovery) but never blocks
  the APIs; a Cedar outage fails all mutations closed (503) while reads keep
  working — the delivered, accepted posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. **[new]**
  usage-based resources only: 2 sweep Lambdas (scale to zero, invoked
  ~2,880×/month each) and 2 EventBridge Scheduler schedules — the Scheduler
  free tier covers 14,000,000 invocations/month (≈5,760/month total usage,
  far inside it); Lambda invocations within the monthly free tier. No new
  stacks, APIs, rules beyond the schedules, secrets or tables with charges;
  DSQL ACU-seconds on the shared cluster. `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources in this change.
- **No VPC/NAT:** DSQL via IAM auth token; Scheduler → Lambda is a native
  invocation; nothing VPC-bound.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; EventBridge
  Scheduler and Lambda are free-plan services; nothing requires paid-plan
  activation.
- **Stack discipline:** additions live **inside the existing component
  stacks** (`Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`) using
  the delivered `GalaxyPythonFunction` construct and shared migration custom
  resources; `cdk-nag` clean; tagged `project=galaxy`, `env=dev`,
  `component=<catalog>`.
- **IAM:** service/execution roles only; the new sweep roles are least
  privilege (DSQL connect on the catalog's tables, hub publish URL egress —
  **no** VP/Cognito/Secrets grants, since a scheduled invocation carries no
  JWT and publishes via the existing M2M path); no IAM users, no roles for
  team members. §7 satisfied: us-east-2, no VPC/NAT, free-plan services, no
  cross-Region, no hourly-charged service (ADRs 0026/0027 record the only
  two judgment calls).

### For detailed design

Questions the technical designer must answer (none changes the specs):

1. **DDL under the DSQL subset:** verify `ALTER TABLE … ADD COLUMN … DEFAULT`
   with `NOT NULL`, constraint drop/add and the rule-head re-key against the
   supported subset; exact migration file order (one DDL per file); the async
   index set (`environment`, `(lifecycle_status, valid_to)` per catalog,
   promotion-request and audit-record indexes per the delivered naming).
   Fallback if constraint drop is unsupported: new unique index + guarded
   application check.
2. **Contracts:** exact OpenAPI paths/schemas for `promotionRequest` (both
   catalogs) and `auditRecord` (both), `fields=` allow-lists, filter names
   (`environment`, `validFrom`, `validTo`, `state`, `targetEnvironment`,
   `entityId`/`action`/`actorId`), approval/rollback/cancel operation shapes
   (action sub-resource vs command POST), TMF error codes per 4xx branch,
   and the AsyncAPI payload schemas for both `PromotionStateChangeEvent`s.
3. **Audit diff capture:** how update old/new values are computed (patch
   diff at the handler before the transaction) and the action vocabulary per
   change kind; whether `galaxy_common.audit` from `add-entity-audit-trail`
   exists at build time and is reused (preferred) or the shape is implemented
   locally per ADR-0021.
4. **Child-row copy mechanics:** characteristics, service links, rule targets
   and `position`/ordering preservation in the apply transaction; `row_version`
   bumps; version-number `max+1` SQL under the widened unique constraint.
5. **One-pending-per-family and most-recent-promotion guards:** exact
   re-validate-on-retry SQL and the conflict map (which rows to touch so
   concurrent violators collide — the delivered D9 guard-row technique if a
   plain re-check is not enough).
6. **Cedar wiring:** how `context.environment` is attached per operation
   (which handlers set it and which must not), policy text for the two new
   actions and the forbid, and the evaluation order vs the delivered
   `fields= → authorize → load` validation order.
7. **Sweep specifics:** pagination cursor, per-row transaction boundaries,
   the conditional-update SQL, the service-catalog active-rule reference
   check query (same-environment scope), Scheduler construct and interval
   config key, and the sweep function's IAM policy statements.
8. **Rule-head re-key migration** on a table with live rows (drop/recreate
   vs add-column + new primary key) and the evaluate/decomposition head
   resolution SQL implementing prod > test > dev.
9. **Error model:** which 409 sub-codes distinguish validFrom-gate,
   self-approval, out-of-order rollback, double rollback, second-pending and
   approval-of-non-pending (TMF `code` values), consistent with the delivered
   catalogs' error conventions.

## Detailed design

<!-- LLD for add-catalog-effective-dates-and-promotion (technical-designer).
     Implements HLD decisions D1–D10 and ADR-0026/0027; resolves the nine
     "For detailed design" questions above (mapped in › Resolved HLD open
     questions). Strictly additive vs the parallel catalog cluster (#22, #28;
     archive order #28 → #22 → #21 per m-1476): no MODIFIED/REMOVED deltas,
     no edits to their contract blocks. DSQL statements verified against the
     current Aurora DSQL user guide (ALTER TABLE page) at LLD time. -->

### Contracts

All contract changes are **strictly additive**; `info.version` bumps
1.0.0 → 1.1.0 on the four touched files (additive-delta convention). The
`referenceData` blocks (parallel change #22) and any #28 additions are left
untouched — this design adds paths, parameters, schemas and channels only.

**`contracts/openapi/product-catalog.yaml`**

- Extended schemas: `ProductSpecification` gains `validFrom`, `validTo`
  (ISO 8601 `date-time`, optional, absent = unbounded) and `environment`
  (enum `dev|test|prod`, always present, defaults `dev`);
  `ProductSpecificationCreate` gains `environment`, `validFrom`, `validTo`
  (closed payload — `environment` naming `test`/`prod` is a 403 via the Cedar
  forbid, D1); `ProductSpecificationUpdate` gains `validFrom`/`validTo` in
  the closed mutable-field allowlist (editable while `draft`/`test`; 409 once
  `active`). `environment` is **not** patchable (immutable after creation —
  a patch naming it is a 400 `InvalidInput` like any other immutable key).
- New query parameters: `EnvironmentFilter` (added to the
  `/productSpecification` list operation), plus `PromotionRequestId`,
  `PromotionStateFilter`, `TargetEnvironmentFilter`, `PromotionRequestFields`,
  `AuditRecordId`, `AuditRecordFields`, `AuditEntityIdFilter`,
  `AuditEntityTypeFilter`, `AuditActionFilter`, `AuditActorIdFilter`,
  `AuditEnvironmentFilter`.
- New resource families (new tags `promotionRequest`, `auditRecord`):
  - `promotionRequest` — `GET /promotionRequest` (list; filters `state`,
    `targetEnvironment`, `familyKey`; paging + `fields=`),
    `POST /promotionRequest` (create; `Idempotency-Key` **required**),
    `GET /promotionRequest/{id}`, and the four command sub-resources
    `POST /promotionRequest/{id}/approve`, `.../reject` (body
    `{reason}` required), `.../cancel` (requester only), `.../rollback`
    (body `{reason}` required). Commands return `200` with the updated
    request (the delivered `/serviceLink` sub-resource precedent — chosen over
    a generic "decision" POST so each command has its own authZ action,
    request body and error examples). Schemas: `PromotionRequest`,
    `PromotionRequestCollection`, `PromotionRequestCreate`,
    `PromotionRejection`, `PromotionRollbackRequest`.
  - `auditRecord` (read-only) — `GET /auditRecord` (filters `entityId`,
    `entityType`, `action`, `actorId`, `environment`; paging + `fields=`;
    newest first by `recordedAt`) and `GET /auditRecord/{id}`. **Write
    operations are deliberately absent from the contract** and the `405`
    refusal is documented in the GET descriptions — the delivered
    `add-entity-audit-trail` precedent (product-ordering/project-management/
    orchestration `auditRecord` collections) — while the runtime router
    answers any write method on these paths with a TMF-shaped `405`
    (`MethodNotAllowed`); no DML path exists (ADR-0022 pattern).
    Schemas: `AuditRecord`, `AuditRecordCollection`.
- The shared `Conflict` response description gains the new 409 reasons
  (› Error model — including `SourceExpired`, threat-model TM-04) with
  examples. The promotion command operation descriptions pin the
  threat-model fixes additively: `createPromotionRequest` — the source
  version must be `active` (409 `StateConflict` otherwise; active versions
  are immutable, so the approved content is exactly the creation-time
  content — TM-02); `approvePromotionRequest` — the source must still be
  `active` (409 `StateConflict`) and its `validTo` must not have passed
  (409 `SourceExpired` naming the date — TM-02/TM-04);
  `rollbackPromotionRequest` — if the applied version is no longer `active`
  (e.g. the expiry sweep already retired it) the swap is a 409
  `StateConflict` and nothing changes (TM-03). The `405` refusal needs **no** response
  component — the write operations are absent from the contract (the delivered
  `add-entity-audit-trail` precedent) and the refusal is documented in the GET
  descriptions. Every operation keeps `X-Correlation-Id`, the TMF `Error`
  schema, and the delivered `400/401/403/404/409/500/503` response set.

**`contracts/openapi/service-catalog.yaml`**

- `ServiceSpecification` + create/update payloads: `validFrom`/`validTo`/
  `environment` exactly as product-catalog. `DecompositionRule` +
  `DecompositionRuleCreate` gain `environment` only (**no** effective dates —
  rules inherit effective behavior through promotion, spec);
  `DecompositionRuleUpdate` is unchanged (environment immutable).
- `EnvironmentFilter` added to the service-specification and
  decomposition-rule list operations.
- `promotionRequest` family: same operations, plus `sourceType`
  (`specification` | `decompositionRule`) on `PromotionRequestCreate` and
  `PromotionRequest` (product-catalog has no `sourceType` — specifications
  only). `auditRecord` family: same read-only shape (entity types
  `serviceSpecification`, `decompositionRule`, `promotionRequest`; action
  vocabulary includes `ruleActivated`/`ruleRetired` via
  `lifecycleTransition` — see › Error model).

**`contracts/asyncapi/product-catalog.yaml`** — new channel
`promotionStateChange` + message + operation for
`galaxy.product-catalog.PromotionStateChangeEvent`; payload schema
`PromotionStateChange` (fields pinned in › Workflows B). Envelope invariants
documented as for the delivered state-change events: `subject` = promotion
request id, `correlationid` extension, **no** `orderid`, `data.eventId` ==
envelope `id` (dedupe), outbox row written in the same transaction,
at-least-once publication via the delivered sweeper.

**`contracts/asyncapi/service-catalog.yaml`** — the same channel/message for
`galaxy.service-catalog.PromotionStateChangeEvent`.

**Versioning notes:** TMF major versions unchanged (the new families are
Galaxy extensions under the existing `/v5` base paths, TMF630-style); the
minor `info.version` bump records the additive delta; generated clients
(`packages/api-clients`) regenerate from the bumped contracts with no breaking
change. Contract lint: `npx --yes @redocly/cli lint` clean on all four files.

### Data model

Aurora DSQL, per AGENTS.md §8.4: UUID PKs (`gen_random_uuid()`), typed
columns for everything filtered/sorted, `text`+`CHECK` enums (no `CREATE
TYPE`), `CREATE INDEX ASYNC`, one DDL statement per migration file, no
`TRUNCATE`, parameterized SQL only. Migration files continue each component's
ledger (`services/<catalog>/migrations/NNNN_*.sql`, applied by the delivered
custom-resource runner). **Numbering** (board m-1582, #22's LLD decision):
#22 claimed product-catalog `0008–0010` and service-catalog `0022–0024`, so
this change continues at **product-catalog `0011+`** and **service-catalog
`0025+`**; the build renumbers only if the ledger has moved again by then
(archive order #28 → #22 → #21 makes the split safe). Every `ALTER TABLE`/`DROP CONSTRAINT`/`VALIDATE
CONSTRAINT`/`RENAME TO` statement used here is verified against the current
DSQL `ALTER TABLE` user-guide page; note the two subset limits that shape the
plan: `ALTER TABLE` cannot **add** a primary key, and cannot `SET NOT NULL`,
so `environment` is added nullable-with-default plus a validated `CHECK`, and
the rule-head re-key is a copy-swap (below).

#### product-catalog (continues at 0011+ — #22 claimed 0008–0010)

The `-- NNNN —` labels in the SQL blocks below are **relative sequence
placeholders** (they pin the one-DDL-per-file order), not final file numbers:
at build time the first statement lands as `0011_*` and each subsequent
statement increments by one (product-catalog); the service-catalog block
starts at `0025_*`.

Columns on `product_specification` (no `DEFAULT` on the ADD COLUMN — DSQL
does not support it; the idempotent UPDATE backfill below sets all existing
rows to `dev`, so the end state is exactly the ADR-0026 decision 1 intent):

```sql
-- 0008 — environment column (nullable at DDL level; CHECK pins the enum)
ALTER TABLE product_specification ADD COLUMN environment text;
-- 0009 — backfill (DML-only file; idempotent — no-op when ADD COLUMN already backfilled)
UPDATE product_specification SET environment = 'dev' WHERE environment IS NULL;
-- 0010 — enum + not-null CHECK, added NOT VALID (the only supported ADD-constraint form;
-- NOT VALID is a SUFFIX of the whole constraint — DSQL rejects it before CHECK)
ALTER TABLE product_specification
  ADD CONSTRAINT ck_product_spec_environment
  CHECK (environment IS NOT NULL AND environment IN ('dev', 'test', 'prod')) NOT VALID;
-- 0011 — async validation job (runner waits — see migration-runner note below)
ALTER TABLE ASYNC product_specification VALIDATE CONSTRAINT ck_product_spec_environment;
-- 0012/0013 — effective dates (typed timestamptz: the gate and the sweep filter on them)
ALTER TABLE product_specification ADD COLUMN valid_from timestamptz;
ALTER TABLE product_specification ADD COLUMN valid_to timestamptz;
-- 0014/0015 — window consistency (app rejects validTo <= validFrom with 400 first; the CHECK is the backstop)
ALTER TABLE product_specification
  ADD CONSTRAINT ck_product_spec_valid_window
  CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_to > valid_from) NOT VALID;
ALTER TABLE ASYNC product_specification VALIDATE CONSTRAINT ck_product_spec_valid_window;
-- 0016 — version numbering becomes per (family, environment): new unique index FIRST
CREATE UNIQUE INDEX ASYNC uq_product_spec_family_env_version
  ON product_specification (family_key, environment, version_number);
-- 0017 — then drop the delivered constraint (DSQL: DROP CONSTRAINT drops the underlying index)
ALTER TABLE product_specification DROP CONSTRAINT uq_product_spec_family_version;
-- 0018/0019 — filter + sweep indexes
CREATE INDEX ASYNC idx_product_spec_environment ON product_specification (environment);
CREATE INDEX ASYNC idx_product_spec_expiry ON product_specification (lifecycle_status, valid_to);
```

Ordering rationale: the new unique index is created **before** the old
constraint is dropped, so version-creation uniqueness is never unguarded;
while every row is `dev` the two constraints are equivalent, so behaviour of
delivered endpoints is bit-for-bit unchanged (HLD Risks). The unique **index**
enforces the invariant; no named constraint is re-created (the `UNIQUE USING
INDEX` variant exists but adds nothing here).

New tables:

```sql
-- promotion requests (D3): typed columns for EVERY filtered field
CREATE TABLE product_promotion_request (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  family_key                text NOT NULL,
  source_version_id         uuid NOT NULL,
  target_environment        text NOT NULL
                              CHECK (target_environment IN ('test', 'prod')),
  state                     text NOT NULL DEFAULT 'pendingApproval'
                              CHECK (state IN ('pendingApproval', 'promoted',
                                               'rejected', 'cancelled', 'rolledBack')),
  requester_id              text NOT NULL,
  approver_id               text,
  reason                    text,
  rejection_reason          text,
  rollback_point_version_id uuid,
  applied_version_id        uuid,
  row_version               integer NOT NULL DEFAULT 0,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  decided_at                timestamptz,
  rolled_back_at            timestamptz
);
-- write-skew serializer for family-scoped operations (one row per family;
-- the delivered rule_head guard-row technique, D9)
CREATE TABLE product_promotion_family_guard (
  family_key text PRIMARY KEY,
  row_version integer NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- immutable audit records (ADR-0021 shape + environment; NO order_id — catalogs have no orders)
CREATE TABLE product_catalog_audit_record (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type    text NOT NULL
                   CHECK (entity_type IN ('productSpecification', 'promotionRequest')),
  entity_id      text NOT NULL,
  action         text NOT NULL
                   CHECK (action IN ('created', 'updated', 'lifecycleTransition', 'deleted',
                                     'expiryRetired', 'promotionCreated', 'promotionApproved',
                                     'promotionRejected', 'promotionCancelled',
                                     'promotionApplied', 'promotionRolledBack')),
  actor_id       text NOT NULL,
  actor_type     text NOT NULL CHECK (actor_type IN ('human', 'system', 'agent')),
  environment    text NOT NULL CHECK (environment IN ('dev', 'test', 'prod')),
  correlation_id text NOT NULL,
  old_values     jsonb NOT NULL DEFAULT '{}'::jsonb,   -- never filtered on (legal jsonb)
  new_values     jsonb NOT NULL DEFAULT '{}'::jsonb,
  context        jsonb NOT NULL DEFAULT '{}'::jsonb,   -- reason, applied/rollback ids
  recorded_at    timestamptz NOT NULL DEFAULT now()    -- the sort key
);
-- async indexes
CREATE INDEX ASYNC idx_product_promotion_family_state
  ON product_promotion_request (family_key, state);
CREATE INDEX ASYNC idx_product_promotion_recency
  ON product_promotion_request (family_key, target_environment, state, decided_at);
CREATE INDEX ASYNC idx_product_audit_entity
  ON product_catalog_audit_record (entity_type, entity_id, recorded_at);
CREATE INDEX ASYNC idx_product_audit_actor
  ON product_catalog_audit_record (actor_id, recorded_at);
```

Collection filters beyond the indexed hot paths (`state`, `action` alone) are
predicates over ≤ 10^3-row tables at showcase volumes — ADR-0022's accepted
pattern; extra async indexes are a cheap later addition.

#### service-catalog (continues at 0025+ — #22 claimed 0022–0024)

Identical treatment for `service_catalog_spec` (environment, `valid_from`,
`valid_to`, window CHECK, unique re-key to
`uq_sc_spec_family_env_version (family_key, environment, version_number)`
dropping `uq_sc_spec_family_version`, `idx_sc_spec_environment`,
`idx_sc_spec_expiry`) and for `service_catalog_rule` (**environment only** —
no effective dates; unique re-key to
`uq_sc_rule_psv_env_version (product_spec_id, environment, version_number)`
dropping `uq_sc_rule_psv_version`; `idx_sc_rule_environment`).

**Rule-head re-key** (ADR-0026 decision 6; HLD question 8). DSQL cannot
`ADD PRIMARY KEY`, and `DROP NOT NULL`-style fixes cannot widen a key, so the
re-key on the live guard table is a **copy-swap** — four migration files, each
one statement, all documented DDL/DML forms:

```sql
-- N+0 — replacement table with the widened key (one CREATE statement)
CREATE TABLE service_catalog_rule_head_v2 (
  product_spec_id text NOT NULL,
  environment     text NOT NULL DEFAULT 'dev'
                    CHECK (environment IN ('dev', 'test', 'prod')),
  active_rule_id  uuid,
  row_version     integer NOT NULL DEFAULT 0,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (product_spec_id, environment)
);
-- N+1 — backfill every live head row into environment 'dev' (DML-only file;
--       preserves the guard state exactly — no active-rule pointer is lost)
INSERT INTO service_catalog_rule_head_v2
  (product_spec_id, environment, active_rule_id, row_version, updated_at)
SELECT product_spec_id, 'dev', active_rule_id, row_version, updated_at
FROM service_catalog_rule_head;
-- N+2 — drop the old guard table (no FKs reference it; active_rule_id is a plain uuid)
DROP TABLE service_catalog_rule_head;
-- N+3 — take the delivered name (code references only this name)
ALTER TABLE service_catalog_rule_head_v2 RENAME TO service_catalog_rule_head;
```

New tables mirror product-catalog: `service_catalog_promotion_request` (same
columns **plus** `source_type text NOT NULL CHECK (source_type IN
('specification', 'decompositionRule'))`), `service_catalog_promotion_family_guard`,
`service_catalog_audit_record` (entity_type CHECK gains `serviceSpecification`
and `decompositionRule`; same action vocabulary). Same index set with
`idx_sc_*` prefixes.

#### Outbox, DynamoDB, OCC hot spots

- **Outbox:** unchanged — `product_catalog_outbox` / `service_catalog_outbox`
  (delivered, already in the hub sweeper's `GALAXY_OUTBOX_TABLES` registry;
  no registry change — D9). New event types flow through
  `galaxy_common.events.OutboxWriter` verbatim; `assert_no_secrets` runs
  before every row.
- **DynamoDB:** **no new tables.** Promotion creation keys are
  principal-scoped records on the shared `galaxy-idempotency` table via the
  delivered `IdempotencyGateway` (all five verbs already granted on the API
  function roles — the m-0028 lesson). No callback-correlation table exists
  (this change has no callbacks).
- **OCC hot spots and retry strategy** (delivered whole-transaction jittered
  retry, 5 attempts, exhaustion → 503 — `galaxy_common.db.transaction()`):
  - *family version `max+1`* (apply): serialized by the family-guard upsert;
    the widened unique index is the backstop (a lost race becomes a clean
    retry, never a duplicate version);
  - *rule-head row* (activation, rule apply): `row_version` bump on upsert —
    the delivered G1 serialization, now per `(product_spec_id, environment)`;
  - *predecessor retirement* (apply/rollback): single-row conditional UPDATE
    with `row_version + 1`;
  - *write skew — two pending creations for one family:* both would pass the
    "no pending" re-check under snapshot isolation; the family-guard upsert
    (same row) forces a `40001` on one, which retries from step 1 and meets
    the now-visible pending request → 409 `PendingPromotionExists`. The guard
    row also serializes rollback vs a newer promotion (loser re-validates the
    most-recent check → 409 `NotMostRecentPromotion`);
  - *sweep conditional UPDATE:* a `40001` here means a concurrent manual
    retire/activation — the row's small transaction retries (5 attempts) and
    the conditional `WHERE lifecycle_status = 'active'` still yields at most
    one retirement and one event.
- **Migration-runner note (build check):** `ALTER TABLE ASYNC ... VALIDATE
  CONSTRAINT` is an async DDL job (`sys.jobs`), like `CREATE INDEX ASYNC`.
  The delivered runner waits for async **index** jobs; the build must confirm
  it also waits for VALIDATE jobs (or poll `sys.jobs`) before the swap-style
  migrations that depend on validated constraints. Local Postgres accepts more
  than DSQL — the dev-DSQL cloud run is the source of truth (galaxy-dsql
  skill).

### Workflows

**No durable executions exist in this change** — no plan coordinator, no
plan items, no `wait_for_callback`, no jeopardy timers, no PONR, no 1-year
rollover guard (those belong to orchestration; a plan item's wait/rollover
rules are untouched). The invocation-type and qualified-alias requirements of
§8.3 do not apply. The three unit-of-work shapes below run inside the
delivered OCC retry wrapper as plain synchronous DSQL transactions; each is
pinned as ordered **named steps** so tests and the build have one vocabulary.

#### A. Expiry sweep run (per component; EventBridge Scheduler → sweep Lambda — ADR-0027)

1. **`query-batch`** — keyset-paginated selection (typed columns +
   `idx_*_expiry`; batch size 500; loop until empty):

   ```sql
   SELECT id, family_key, family_name, version_number, name, environment
   FROM product_specification
   WHERE lifecycle_status = 'active'
     AND valid_to IS NOT NULL AND valid_to <= now()
     AND id > $cursor
   ORDER BY id
   LIMIT 500;
   ```

   (service-catalog: same against `service_catalog_spec`.)
2. **`reference-guard`** *(service-catalog only)* — skip a candidate **if**
   an active decomposition rule version in the **same environment** targets
   it (mirrors the delivered retire-while-referenced rule; ADR-0027 §3):

   ```sql
   SELECT 1
   FROM service_catalog_rule r
   JOIN service_catalog_rule_target t ON t.rule_id = r.id
   WHERE t.spec_id = $candidate_id
     AND r.lifecycle_status = 'active'
     AND r.environment = $candidate_environment
   LIMIT 1;
   ```

3. **`retire-one`** — **one small transaction per candidate**:

   ```sql
   UPDATE product_specification
   SET lifecycle_status = 'retired', updated_at = now()
   WHERE id = $1 AND lifecycle_status = 'active';
   ```

   (`product_specification` carries **no** `row_version` column — the
   conditional `lifecycle_status = 'active'` guard **is** the concurrency
   control here. The service-catalog variant against `service_catalog_spec`
   keeps `row_version = row_version + 1`, where that column exists.)

   - 0 rows updated → **skip** (a re-run, an overlapping run, or a manual
     retirement in between is a no-op: *exactly one retirement, exactly one
     event* — correctness rests on this conditional update, not on schedule
     timing);
   - 1 row updated → write the **audit** row (`expiryRetired`,
     `actor_id = '<component>-sweep'`, `actor_type = 'system'`, environment =
     the version's environment, `correlation_id` = the invocation's) **and
     the outbox** row reusing the **delivered** event type
     `ProductSpecificationStateChangeEvent` /
     `ServiceSpecificationStateChangeEvent` with `lifecycleStatus: retired`,
     `subject` = version id (D9 — no new retirement event type). Commit.
   - Retirement never alters content (no child-row writes) — in-flight orders
     and decompositions remain on the exact version they started with.
4. **`publish`** — after all commits, publish the collected outbox rows
   through the delivered hub publish boundary (dedicated M2M token). Publish
   failure is logged + counted (`PublishFailures`) and never fails the run —
   the hub outbox sweeper republishes (layered retry ownership, §2.4).
5. Metrics: `ExpirySweepBatch` (duration), `ExpiredRetirements` (count),
   `ExpirySweepSkipped` (reference-guard hits). Structured logs carry the
   run's correlation id.

Retry/non-retryable: only the OCC wrapper retries (40001/OC000); CHECK/
constraint violations are non-retryable and never expected (the conditional
update makes double-retirement impossible). No compensation (retirement is
idempotent and content-preserving). **No on-demand trigger endpoint** in this
change (ADR-0027 §5 — tests invoke the function directly).

#### B. Promotion apply (approve) — one atomic DSQL transaction

All steps below run in **one transaction** under the OCC retry wrapper. Any
failure aborts everything: the request stays `pendingApproval`, the target
environment is unchanged, nothing is audited or published (steps 1–2 failures
write nothing at all — "rejected operations write nothing" is structural).

1. **`load-request`** — load the request row (404 unknown; non-UUID id →
   404). Guards, first failure wins: state must be `pendingApproval` (else
   409 `NotPendingApproval`); `approver ≠ requester` (else 409
   `SelfApprovalDisallowed` — application check; Cedar cannot see the row);
   load the source version row (404); re-validate the next-environment move
   from the **stored** source environment (400 `InvalidInput` if stale —
   naming the allowed target); source `valid_from` must have passed (else 409
   `NotYetEffective` naming the date — D6; request stays pending, nothing
   written); **source must still be `active`** (else 409 `StateConflict` —
   threat-model TM-02: creation already required `lifecycleStatus = active`
   and active versions are immutable under the delivered rules, so this
   re-check pins the applied content to the creation-time content — the
   approval decision can never diverge from what lands; the re-check is
   cheap and guards any future mutability change); **source `valid_to` must
   not have passed** — `valid_to IS NULL OR valid_to > now()` (else 409
   `SourceExpired` naming the date — threat-model TM-04: an already-expired
   source would promote into a version the next sweep immediately retires,
   possibly leaving the target family with no `active` version and an
   expired rollback point; request stays pending, nothing written).
2. **`guard`** — upsert the family guard row:

   ```sql
   INSERT INTO product_promotion_family_guard (family_key, row_version, updated_at)
   VALUES ($family_key, 1, now())
   ON CONFLICT (family_key)
   DO UPDATE SET row_version = product_promotion_family_guard.row_version + 1,
                 updated_at = now();
   ```

   Serializes every same-family operation (creation, apply, rollback);
   concurrent violators collide (40001) and the whole transaction retries
   from step 1 (write-skew resolution — › Data model).
3. **`next-version`** —
   `SELECT COALESCE(MAX(version_number), 0) + 1 FROM product_specification
   WHERE family_key = $1 AND environment = $2` — the widened unique index is
   the backstop.
4. **`copy-version`** — INSERT the target version: same `family_key`,
   `family_name`, `name`, `description`; `environment` = target;
   `lifecycle_status = 'active'` **directly** (safe because step 1 enforced
   the `validFrom` gate — the copy lands consistent, D6); `valid_from` /
   `valid_to` copied (they are content). `product_specification` carries no
   `row_version` column, so the INSERT sets none (the conditional guards are
   the concurrency control); the service-catalog variant sets
   `row_version = 0` on `service_catalog_spec`, where the column exists.
5. **`copy-children`** — child rows with **new UUID PKs**, payloads verbatim:
   - product-catalog: `product_characteristic` rows (`name`, `value_type`,
     `required`, `min_cardinality`, `max_cardinality`, `value_constraints` —
     `UNIQUE(specification_id, name)` holds against the new parent id);
     `product_service_link` rows (reference id/href + role verbatim —
     existence of the referenced service spec is *not* re-checked: the link is
     copied content, and cross-component consistency at promotion time is out
     of scope — HLD Risks);
   - service-catalog specs: `service_catalog_characteristic` rows verbatim;
     `fulfillment_pattern_id` pointer copied verbatim (pattern content is
     global; pattern promotion deferred — HLD Risks);
   - service-catalog rules: the `service_catalog_rule` row (`condition` jsonb
     and `condition_version` verbatim) **plus** `service_catalog_rule_target`
     rows (`position`, `spec_id`, `service_role`, `multiplicity`, `mappings`,
     `product_link_check` verbatim — `UNIQUE(rule_id, spec_id)` and
     `UNIQUE(rule_id, position)` hold against the new rule id; **target order
     preserved**), then the **head upsert** for the target environment
     (step 5b): the applied rule is `active`, so

     ```sql
     INSERT INTO service_catalog_rule_head
       (product_spec_id, environment, active_rule_id, row_version, updated_at)
     VALUES ($product_spec_id, $target_env, $new_rule_id, 1, now())
     ON CONFLICT (product_spec_id, environment)
     DO UPDATE SET active_rule_id = EXCLUDED.active_rule_id,
                   row_version = service_catalog_rule_head.row_version + 1,
                   updated_at = now();
     ```

     (delivered G1 guard-row technique, now keyed `(product_spec_id,
     environment)`).
6. **`retire-predecessor`** — `SELECT` the `active` version(s) of
   `(family_key, target_environment)` (`FOR UPDATE`); if any, conditional
   UPDATE each to `retired` (state-guarded `lifecycle_status = 'active'`;
   `product_specification` carries no `row_version` column — the guard **is**
   the concurrency control, per Workflows A `retire-one`); record the **most
   recently
   created** (`created_at DESC, id DESC` tiebreak) as
   `rollback_point_version_id`. Edge (documented): the delivered model does
   not forbid several `active` versions per family — if that state exists,
   all are retired and the newest becomes the rollback point.
7. **`mark-request`** — `UPDATE ... SET state = 'promoted', approver_id = $approver,
   applied_version_id = $new_id, rollback_point_version_id = $predecessor,
   decided_at = now(), row_version = row_version + 1, updated_at = now()`
   (state-guarded: `WHERE id = $1 AND state = 'pendingApproval'` — 0 rows →
   409 `NotPendingApproval`).
8. **`audit`** — same-transaction rows: `promotionApproved` (entity
   `promotionRequest`, actor = approver/`human`, `new_values` `{state,
   appliedVersionId, rollbackPointVersionId}`); `promotionApplied` (entity =
   the new version, `new_values` `{version, environment, lifecycleStatus}`);
   `lifecycleTransition` for the retired predecessor (`old_values`/`new_values`
   `{lifecycleStatus}`).
9. **`outbox`** — same-transaction rows: `PromotionStateChangeEvent` (state
   `promoted`, `subject` = request id) + the applied version's
   `ProductSpecificationStateChangeEvent` (`active`) /
   `ServiceSpecificationStateChangeEvent` or
   `DecompositionRuleStateChangeEvent` (`active`, per `sourceType`) + the
   predecessor's state-change event (`retired`).
10. **`publish`** — commit, then publish the outbox rows (failures absorbed;
    sweeper recovers).

#### C. Rollback — one atomic DSQL transaction

1. **`load-request`** — 404 unknown; state `rolledBack` → 409
   `AlreadyRolledBack`; any other non-`promoted` state → 409 `StateConflict`.
2. **`validate-reason`** — non-empty `reason` (400 `InvalidInput`) **before
   any write** (spec: no reason → 400, states unchanged).
3. **`most-recent`** —
   `SELECT id FROM product_promotion_request WHERE family_key = $1 AND
   target_environment = $2 AND state = 'promoted' ORDER BY decided_at DESC
   LIMIT 1` (uses `idx_product_promotion_recency`) — must equal this request,
   else 409 `NotMostRecentPromotion` naming the newer request id (spec
   scenario: out-of-order rollback changes nothing).
4. **`guard`** — family-guard upsert (as B step 2; serializes against a
   racing newer promotion — the loser retries and re-validates step 3).
5. **`swap-states`** — conditional, state-guarded UPDATEs (the state guard
   **is** the concurrency control — `product_specification` carries no
   `row_version` column; the service-catalog variant bumps `row_version` on
   `service_catalog_spec`, where the column exists): if
   `rollback_point_version_id` is set → rollback point
   `retired → active` (0 rows → 409 `StateConflict`; an internal invariant
   break that is never expected) **and** the applied version
   `active → retired`; if null → the applied version `active → retired` only,
   **leaving the family with no `active` version in the target environment**
   (spec scenario). **Both updates are 0-rows-pinned (threat-model TM-03):**
   the applied version's `active → retired` conditional update matching
   **0 rows** — e.g. the expiry sweep already retired the promoted version
   because its copied `valid_to` passed between apply and rollback — is a
   **409 `StateConflict`** with **nothing changed**: the request stays
   `promoted`, the rollback point (if any) stays `retired`, no audit row, no
   event (fail closed, consistent with the rollback-point pin — the build
   must not implement a partial swap). The `retired → active` re-activation
   is the **internal promotion operation** (D5/ADR-0026 §5): it is never a
   client `PATCH`, the delivered client transition set (`retired` terminal
   for clients) is untouched, and the path is state-guarded + audited.
6. **`mark-request`** — `state = 'rolledBack', rolled_back_at = now(),
   row_version + 1` (state-guarded on `promoted`).
7. **`audit`** — `promotionRolledBack` (entity request, actor = requester,
   `context.reason`) + `lifecycleTransition` rows for each version whose state
   changed (old/new).
8. **`outbox`** — `PromotionStateChangeEvent` (`rolledBack`) + state-change
   events for the swapped versions (rollback point `active`, applied version
   `retired`).
9. **`publish`** — commit, publish.

#### Promotion state machine and eligibility (the "coordinator" logic)

The request row is its own state machine — there is no coordinator:
`pendingApproval → promoted | rejected | cancelled | rolledBack` (all
terminal). Rejection (admin, reason required) and cancellation (requester
only) are single-transaction guards + state updates + one audit row + one
`PromotionStateChangeEvent` (`rejected`/`cancelled`) — no version rows are
touched. Eligibility rules, pinned: **create** — source exists, **source
`lifecycleStatus = active`** (else 409 `StateConflict` — threat-model TM-02:
active versions are immutable under the delivered rules, so requiring an
active source pins the promotion content at creation time and closes the
creation→approval TOCTOU — a requester cannot patch the source after raising
the request, and a never-activated `draft`/`test` source cannot skip the dev
quality path into `active` in the target), source is in `dev`/`test`, target
is the next environment, no pending request for the family;
**approve/reject** — `pendingApproval` + independent approver + (`validFrom`
passed, **source still `active`**, and **source `validTo` not passed** —
approve only; the two source guards re-check at approval, threat-model
TM-02/TM-04); **cancel** — `pendingApproval` + requester; **rollback** —
`promoted` + most-recent-of-family-in-target + reason.

### Handlers

Both components keep **one router Lambda + one HTTP API**; the new routes are
additional `tmf_handler` registrations in the delivered router (handler-side
auth, the delivered pattern). New modules per service: `promotions.py`
(`PromotionService` — the B/C transactions and the list/get/cancel/reject
paths), `audit.py` (local ADR-0021-shaped record writer: build → redact →
`assert_no_secrets` → insert on the caller's connection — `galaxy_common.audit`
does not exist at LLD time; if `add-entity-audit-trail` lands first, the
shared module is reused without spec impact), `sweep.py`
(`<component>.sweep.handler`); `events.py` gains the promotion `EventSpec`
builder + outbox writer reusing `OutboxWriter`/`HubPublisher`.

**product-catalog routes** (service-catalog mirrors with `serviceDesigner`,
rule sources and the `sourceType` discriminator):

| Route | operationId | Cedar action (context.environment) | Idempotency-Key | Events on success |
|---|---|---|---|---|
| `GET /promotionRequest` | `listPromotionRequest` | none (auth-only read) | — | — |
| `POST /promotionRequest` | `createPromotionRequest` | `manageProductSpecification` (`"dev"` constant — the request row is dev-side configuration; the forbid never fires, ADR-0026 §2) | **required** | `PromotionStateChangeEvent` (`pendingApproval`) |
| `GET /promotionRequest/{id}` | `getPromotionRequest` | none (auth-only) | — | — |
| `POST .../{id}/approve` | `approvePromotionRequest` | `approveCatalogPromotion` (no env context; admin-only via the `adminFullAccess` blanket — **no permit policy exists**, implicit deny otherwise) | optional | `PromotionStateChangeEvent` (`promoted`) + version state events (`active` applied, `retired` predecessor) |
| `POST .../{id}/reject` | `rejectPromotionRequest` | `approveCatalogPromotion` | optional | `PromotionStateChangeEvent` (`rejected`) |
| `POST .../{id}/cancel` | `cancelPromotionRequest` | `manageProductSpecification` (`"dev"`) **+ requester check** (403 `Forbidden`, "only the requester may cancel") | optional | `PromotionStateChangeEvent` (`cancelled`) |
| `POST .../{id}/rollback` | `rollbackPromotionRequest` | `rollbackCatalogPromotion` (author role + admin) | optional | `PromotionStateChangeEvent` (`rolledBack`) + version state events |
| `GET /auditRecord`, `GET /auditRecord/{id}` | `listAuditRecord`, `getAuditRecord` | none (auth-only — matches catalog reads, D8) | — | — |
| `POST`/`PUT`/`PATCH`/`DELETE` on both audit paths | (router fallthrough refuse) | — | — | **405 `MethodNotAllowed`** — the operations are absent from the contract (delivered `add-entity-audit-trail` precedent); the router refuses any write method on the audit paths; no DML code path exists (structural immutability) |

**Existing routes — context attachment (HLD question 6).** Every evaluation of
the authoring action now carries `environment` in `extra_context`:
create → the payload's `environment` (default `dev`); patch / serviceLink
add / delete → a **read-only pre-read** of the stored version's environment
(unknown id → `"dev"`, so `authorize` passes and the transactional load
returns 404 — the delivered validation order is preserved). Validation order
becomes: **pre-read (context fetch) → `fields=` (400) → authorize
(403/503) → transactional load/guard (404/409)**. Promotion create/cancel
carry the `"dev"` constant; approve/reject/rollback set no environment (their
own actions — the forbid targets the authoring actions only).
**fulfillmentPattern mutations (create / update / delete / dryRun) carry the
`"dev"` constant** (board m-2423 decision): patterns are not
environment-scoped (› Risks) — a pattern version has no `environment` column
and pattern promotion is deferred, so pattern authoring is dev-side catalog
configuration exactly like the promotion request rows (ADR-0026 decision 2).
The constant is therefore the truthful context value: the forbid never fires
on legitimate pattern authoring, and the TM-01 missing-key deny cannot 403
these paths. Wiring: `web.authorize_manage(resource_id, environment="dev")`
— the existing `environment` kwarg already sets `require_environment=True`,
so the wrapper's TM-01 assertion is satisfied with no change to
`authorize_manage` itself. Rejected alternatives: inheriting the environment
from a related service spec (a pattern version has no single owning spec — it
is referenced by many spec versions via `fulfillment_pattern_id` and can be
authored before any spec references it — and a pattern referenced by a
promoted spec would become uneditable, contradicting "pattern content is
global today"); and authorizing without the key (the `has`-guarded forbid
denies a missing key — 403 — and the wrapper 503s; exempting patterns would
need a policy carve-out that reopens the TM-01 mistake class for zero gain).
When pattern environment scoping lands (deferred change), the constant is
replaced by the pattern's own `environment` column at this same wiring point.
The `authorize` wrapper additionally **asserts `context.environment` is present
on every authoring evaluation** and fails with 503 `PolicyServiceUnavailable`
if a call site ever omits it (threat-model TM-01 defense-in-depth): the
`has`-guarded forbid (› Security and IAM) makes a missing key deny (403) at
the policy level, and the wrapper turns the same mistake into a loud 503 —
belt and braces, neither relying on the other alone.

**Activation gate wiring (existing PATCH route).** The `test → active`
transition transaction re-checks `valid_from` (loaded with the row): `now() <
valid_from` → 409 `NotYetEffective` naming the date, state unchanged, **no
event** (D6). Effective-date patching on the same route: `valid_from` /
`valid_to` editable while `draft`/`test`; a patch changing them on an
`active` (or `retired`) version → 409 `StateConflict` (delivered immutability
vocabulary); `valid_to <= valid_from` → 400 `InvalidInput` storing nothing.

**service-catalog specifics.** `RuleService` changes: head upsert keyed
`(product_spec_id, environment)`; rule create accepts `environment`
(default `dev`; non-dev → 403 via the forbid); **evaluate / decomposition
head resolution** becomes the highest-environment-with-active-rule query
(preserves today's dev-only behaviour bit-for-bit until the first promotion):

```sql
SELECT r.id, r.version_number, r.condition
FROM service_catalog_rule r
WHERE r.product_spec_id = $1 AND r.lifecycle_status = 'active'
ORDER BY CASE r.environment WHEN 'prod' THEN 3 WHEN 'test' THEN 2 ELSE 1 END DESC
LIMIT 1;
```

Rule promotion (`sourceType = decompositionRule`) runs apply transaction B
with the rule/target copies + head upsert (B step 5) and emits
`DecompositionRuleStateChangeEvent` variants; spec promotion emits
`ServiceSpecificationStateChangeEvent` variants. The sweep handler (both
components): no inbound auth (IAM-only invocation), Powertools logger/tracer/
metrics, bounded run per › Workflows A.

### Integration

No external systems, connectors, mappings, simulators or callbacks are
involved (proposal scope — environments are catalog data, not deployments).
The two integrations in play:

| Integration | Direction | Transport | Auth | Behavior |
|---|---|---|---|---|
| **EventBridge Scheduler → sweep Lambda** [new] | inbound trigger | `Schedule` (flexible rate, default `rate(15 minutes)`) → `lambda:InvokeFunction` | IAM only (scheduler execution role; **no JWT** — the sweep's authority is its role) | one schedule per catalog stack (`galaxy-dev-<component>-expiry-sweep`); interval via stack context (› Configuration) |
| **Hub publish boundary** (delivered) | outbound | sync HTTP post-commit via `HubPublisher` | dedicated M2M client credentials (delivered) | new emitters (promotion + sweep + promotion-induced version transitions) reuse it unchanged; failures absorbed by the sweeper |

Simulator scenarios needed: **none** (no external system is called). Tests
invoke the sweep function directly (no on-demand endpoint — ADR-0027 §5).

### MCP and agents

None in this change (proposal scope). Seams recorded for later changes: the
updated contracts (including `promotionRequest` and the read-only
`auditRecord`) are the future AgentCore Gateway tool surface; any agent
exposed to promotion approval must **inherit the caller's own token** so the
Cedar approval separation holds; no model-profile work is added.

### UI

None required (proposal scope) — the Studio catalog designer and operations
cockpit expose promotion/audit views in a later change. No AppSync Events
channels, no routes, no authorization rules are added here; the audit
collection's auth-only read model means a future audit UI inherits the
delivered catalog read posture.

### Security and IAM

- **Sweep function role** (per stack, least privilege): `dsql:DbConnect` +
  `dsql:DbConnectAdmin` on the cluster ARN (the delivered ICA-12 pattern);
  `secretsmanager:GetSecretValue` confined to the component's M2M client
  secret path (hub publish). **No** `verifiedpermissions:IsAuthorized`, **no**
  Cognito/JWKS grants, **no** DynamoDB (a scheduled invocation carries no JWT
  and no idempotency key), no SQS/S3. The scheduled invocation's authority is
  the role, scoped to exactly the expired-retirement writes (the sweep code
  performs only › Workflows A statements).
- **Scheduler execution role**: `lambda:InvokeFunction` on the sweep function
  ARN only; the schedule holds no other permission. `cdk-nag` clean; both
  Lambdas use the delivered `GalaxyPythonFunction` construct inside the
  existing stacks.
- **Router function roles**: unchanged — the delivered grants (DSQL cluster,
  VP store, idempotency five verbs, M2M secret) already cover the new routes.
- **Cedar (additive `CfnPolicy`s in each component stack, `GalaxyIdentity::
  Action` namespace, `name/`-prefixed VP names — the delivered pattern):**
  1. `<Component>DevOnlyAuthoringForbid` — **`has`-guarded, fail-closed on a
     missing context key (threat-model TM-01 fix):**
     `forbid(principal, action == GalaxyIdentity::Action::"manageProductSpecification", resource)
     unless { context has environment && context.environment == "dev" };` (service variant:
     `manageServiceCatalog`). The `has` guard is the policy-level fail-closed
     property: in Cedar, referencing an **absent** context key raises an
     evaluation error and the policy is not considered, so a plain
     `when { context.environment != "dev" }` would silently stop firing when
     the key is missing and the authoring permit would apply (fail-**open**).
     With the `has` guard a missing key makes the `unless` condition evaluate
     to `false` (no evaluation error), the forbid **matches**, and the request
     is denied — fail-closed rests on the policy itself, not on call-site
     discipline: even a future route or refactor that forgets
     `context.environment` on an authoring evaluation denies instead of
     allowing. The context matrix (› Handlers) still sets the key on
     **every** authoring evaluation (including
     the `"dev"` constant on promotion create/cancel), so no evaluation
     error, and a VP outage still yields 503, never access. This is what
     makes `test`/`prod` writes promotion-only even under policy-store
     flakiness (D1). The `"dev"` constant covers promotion create/cancel
     **and every fulfillmentPattern mutation** (create/update/delete/dryRun):
     patterns are dev-side configuration with no `environment` column
     (› Risks; board m-2423 decision), so the constant is truthful for them
     and the missing-key deny cannot 403 pattern authoring. **Defense-in-depth (pinned, not optional):** the
     handler's `authorize` wrapper asserts `context.environment` is present
     on every authoring evaluation and fails with **503**
     `PolicyServiceUnavailable` if a call site ever omits it — a programming
     mistake becomes a loud 503 rather than relying on the forbid's
     missing-key deny (403) alone.
  2. `<Component>RollbackPromotion`:
     `permit(principal, action == GalaxyIdentity::Action::"rollbackCatalogPromotion", resource)
     when { principal is User && principal.roles.contains("catalogManager") };`
     (service variant: `serviceDesigner`). Admin rides the `adminFullAccess`
     blanket.
  3. `approveCatalogPromotion`: **no permit policy is added** — the delivered
     `adminFullAccess` blanket (`permit(principal, action, resource) when {
     principal is User && principal.roles.contains("admin") }`) covers every
     action for platform admins; every other role denies implicitly → 403.
     Documented here so a future edit does not "fix" the absence.
- **Approval independence**: role separation is Cedar (admin-only action);
  **self-approval is an application check** (409 `SelfApprovalDisallowed`)
  because Cedar cannot see the requester on the request row; cancel's
  requester restriction is also an application check (403).
- **Audit immutability**: no update/delete route, no DML code path, no
  inbound FK — 405 is structural (the write operations are absent from the
  contract per the delivered `add-entity-audit-trail` precedent and the
  router refuses any write method on the audit paths; ADR-0022 approach). Promoted versions in `test`/`prod` are unreachable by authoring
  writes (forbid + the delivered active-version immutability).
- **Secrets / PII**: no new secrets; the M2M client secret stays in Secrets
  Manager (delivered name pattern `galaxy/dev/<component>/m2m-client-secret`).
  Audit records carry Cognito subs and reasons — internal, non-sensitive
  (same classification as the delivered audit trails); the redaction
  classification list + `assert_no_secrets` run before every audit/outbox row
  (delivered fail-closed pattern).
- **Input validation**: `validFrom`/`validTo` parsed at the boundary (Pydantic
  v2) with the window check (400); `environment` enum-validated; `reason` /
  `rejectionReason` capped at 1000 characters; path ids via the delivered
  `require_uuid_or_404`; all SQL parameterized; **no caller-supplied URL is
  fetched anywhere in this change** (no SSRF surface).

### Configuration

- **Stack context** (per catalog stack): `expirySweepIntervalMinutes`
  (default `15`) → the Scheduler schedule's rate expression.
- **Sweep Lambda environment**: `GALAXY_DSQL_HOST`, `GALAXY_DSQL_REGION`,
  `GALAXY_DSQL_USER` (`admin`, ICA-12), `GALAXY_HUB_PUBLISH_URL`,
  `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT` (delivered derivation)
  — **no** `GALAXY_AUTH_ISSUER`/`JWKS_URL`/`AUDIENCE` (no inbound tokens), no
  `IDEMPOTENCY_TABLE_NAME`, no `GALAXY_VP_POLICY_STORE_ID`.
- **Router Lambdas**: no new environment variables (the new routes live in
  the existing function).
- No SSM parameters, no feature flags, no new secrets. `cdk destroy` removes
  the schedules, Lambdas and policies with the stacks; the new tables/columns
  are inert for the running (post-change) code, but a revert to pre-change code
  omitting `environment` would hit the NOT NULL CHECK (HLD Migration Plan 4,
  caveat as amended on the board, m-2548).

### Error model

TMF `Error` throughout; `code` mirrors the HTTP status (delivered convention);
delivered reasons unchanged, new reasons pinned here (HLD question 9):

| Branch | Status | `reason` | Notes |
|---|---|---|---|
| `valid_to <= valid_from` (create/patch) | 400 | `InvalidInput` | message names both dates; nothing stored |
| promotion target not the next environment | 400 | `InvalidInput` | message names the allowed target (`test` from `dev`, `prod` from `test`) |
| rollback/reject without a non-empty reason | 400 | `InvalidInput` | states unchanged |
| unknown PATCH/create key (incl. `environment` on patch) | 400 | `InvalidInput` | delivered closed-payload rule |
| create without `Idempotency-Key` | 400 | `MissingIdempotencyKey` | delivered |
| missing/invalid/expired token | 401 | delivered set (`MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`) | delivered |
| non-dev authoring (create/patch/link/delete on `test`/`prod`) | 403 | `Forbidden` | message: "test and prod accept configuration only through promotion" (spec scenario) |
| non-admin approve/reject; non-role promotion create; non-requester cancel | 403 | `Forbidden` | Cedar deny / application check |
| unknown spec/rule/promotion-request/audit id | 404 | `NotFound` | delivered |
| invalid lifecycle transition; effective-date change on an `active` version; delete guards; rollback on a non-`promoted` request; rollback-point invariant break (unexpected); **promotion create or approval on a non-`active` source (TM-02)**; **rollback swap whose applied version is no longer `active` — e.g. the expiry sweep already retired it (TM-03)** | 409 | `StateConflict` | delivered reason vocabulary; nothing changed, request stays as it was |
| activation or promotion approval before `validFrom` | 409 | **`NotYetEffective`** | message names the `validFrom` date; state/request unchanged; **no event** |
| promotion approval whose source `validTo` has already passed | 409 | **`SourceExpired`** (TM-04) | message names the `validTo` date; request stays `pendingApproval`; **no event** — prevents promoting into a version the next sweep immediately retires (target family could end with no `active` version) |
| self-approval / self-rejection | 409 | **`SelfApprovalDisallowed`** | request stays `pendingApproval` |
| second pending request for the family | 409 | **`PendingPromotionExists`** | message names the open request id |
| approve/reject/cancel on a non-`pendingApproval` request | 409 | **`NotPendingApproval`** | |
| rollback of a promotion that is not the family's most recent in the target environment | 409 | **`NotMostRecentPromotion`** | message names the newer request id; nothing changes |
| rollback of an already-rolled-back request | 409 | **`AlreadyRolledBack`** | |
| explicit `version` conflict | 409 | `AlreadyProcessed` | delivered (now per `(family, environment)`) |
| any write method on an audit path | 405 | **`MethodNotAllowed`** | structural; record unchanged |
| policy service outage | 503 | `PolicyServiceUnavailable` | fail closed — never access |
| concurrent duplicate command in progress | 503 | `CommandInProgress` | delivered idempotency gateway |
| OCC retries exhausted / database unavailable | 503 | `ServiceUnavailable` | delivered convention; request stays `pendingApproval`, target unchanged; retry safe |

Downstream mapping: there are **no external downstreams** in this change —
the only outbound call is the hub publish, which never gates an outcome
(post-commit; the sweeper recovers). A failed apply aborts the transaction
before any response is committed, so no partial state ever maps to an error.

### Test design hooks

- **Seed data** (idempotent, deterministic — delivered seed-module pattern):
  a `dev` spec family with (a) v1 `active` and `valid_to` already past (sweep
  target), (b) v2 `draft` with a future `valid_from` (gate), (c) a `test`
  predecessor `active` version (apply/rollback pair), (d) a rule + targets for
  the rule-promotion path and an active rule targeting an expired spec (the
  service-catalog sweep guard). Tests invoke `sweep.handler` directly.
- **Simulator controls**: none needed (no external system).
- **Contract tests** (Schemathesis): the updated contracts — promotion and
  audit paths, `405` on audit writes, closed payloads reject `environment` on
  PATCH, `validTo <= validFrom` 400, next-environment 400.
- **Security tests**: Cedar forbid (non-dev create/patch → 403; VP-down →
  503 fail closed), admin-only approval (non-admin → 403), self-approval
  409, requester-only cancel, audit reads auth-only (401 without a token).
  **TM-01 fail-closed pins:** an authoring evaluation **without**
  `context.environment` → **deny** (the `has`-guarded forbid fires; assert
  deny, not allow and not a swallowed evaluation error) — unit-level against
  the policy text and integration-level via a call site that omits the key;
  the `authorize` wrapper's missing-key assertion → 503 (defense-in-depth).
- **Promotion integrity tests (TM-02/TM-04):** promotion create on a
  non-`active` source (`draft`/`test`/`retired`) → 409 `StateConflict`, no
  request stored; **patch source after creation → approval applies the
  creation-time content or fails** (with the active-source pin, patching an
  `active` source is impossible under the delivered immutability — assert
  both the creation 409 and that the approval-time active re-check rejects a
  source flipped to non-`active` mid-flight); approval of a source whose
  `validTo` has passed → 409 `SourceExpired` naming the date, request stays
  `pendingApproval`, no event.
- **Concurrency tests** (delivered `concurrentdb` fake pattern): two
  concurrent promotion creations for one family → exactly one 201 + one 409
  `PendingPromotionExists`; rollback racing a newer promotion → one succeeds,
  the other 409 `NotMostRecentPromotion`; overlapping sweep runs → exactly one
  retirement and one event per version; apply failing mid-transaction →
  request stays pending, target unchanged; **rollback racing the expiry
  sweep — the sweep retires the applied version (copied `valid_to` passed)
  before the rollback runs → rollback 409 `StateConflict`, request stays
  `promoted`, nothing changed (TM-03)**.
- **DSQL subset check**: the ADD COLUMN / NOT VALID / VALIDATE / DROP
  CONSTRAINT / DROP TABLE / RENAME statements are exercised against the **dev
  DSQL cluster** in the cloud integration run (local Postgres accepts more
  than DSQL — the DSQL run is the source of truth); the migration runner's
  VALIDATE-job waiting is verified there too.
- **Event tests**: a hub-registered listener receives exactly one
  `PromotionStateChangeEvent` per state change (subject = request id,
  `correlationid` present, **no** `orderid`); rejected attempts publish
  nothing (assert the outbox table has no row for the rejected request);
  sweep retirement republishes the delivered state-change event with exactly
  one occurrence.

### Resolved HLD open questions

1. **DDL under the DSQL subset** — pinned in › Data model: `ADD COLUMN`
   (CREATE-TABLE syntax) + nullable-with-default + `ADD CONSTRAINT ... NOT
   VALID` + `ALTER TABLE ASYNC VALIDATE CONSTRAINT` for `environment` (DSQL
   cannot `SET NOT NULL`); new unique index **before** dropping the old
   constraint; `DROP CONSTRAINT`/`RENAME TO`/`DROP TABLE` verified on the
   current user-guide page. Fallbacks recorded: unique index alone (no named
   constraint) if constraint work misbehaves; the copy-swap for the rule head.
   Migration numbers continue #22's claims (m-1582): product-catalog
   `0011+`, service-catalog `0025+` (relative labels in the blocks above).
2. **Contracts** — operation shapes pinned in › Contracts: promotion commands
   are POST action sub-resources returning `200` (the delivered
   `/serviceLink` precedent); audit is a flat read-only collection with
   contract-omitted write ops with the router refusing them (`405`);
   filters: `environment` (spec + rule
   collections), `state`/`targetEnvironment`/`familyKey` (promotion list),
   `entityId`/`entityType`/`action`/`actorId`/`environment` (audit);
   `fields=` allowlists per schema. **Decision:** `validFrom`/`validTo` are
   readable but **not** collection-filterable (no spec requirement; the sweep
   uses the composite index internally) — a filter addition later is
   additive.
3. **Audit diff capture** — the handler computes the merge-patch diff
   **before** the transaction: inside the transaction the row is loaded, the
   patch applied in memory, and top-level keys diffed (arrays compared
   wholesale); `old_values`/`new_values` carry `{field: {old, new}}`;
   lifecycle transitions record `{lifecycleStatus: {old, new}}`.
   `galaxy_common.audit` does **not** exist at LLD time → the local
   ADR-0021-shaped writer is the plan; if `add-entity-audit-trail` lands
   first, the shared module is reused (same shape, no spec impact). Action
   vocabulary pinned in the DDL CHECKs (product) and mirrored for service
   (`entityType` covers spec/rule/promotion).
4. **Child-row copy mechanics** — › Workflows B step 5: new UUID PKs with
   parent re-point (child UNIQUE constraints hold), payloads verbatim,
   target `position`/order preserved, `row_version` 0 on new rows / `+1` on
   touched rows (only for tables that carry the column — `product_specification`
   has none and its state guards are the control), `max+1` SQL under the
   widened unique index with the family
   guard as serializer.
5. **One-pending and most-recent guards** — the per-component
   `*_promotion_family_guard` table + upsert in every same-family write
   transaction (create, apply, rollback); re-validate-on-retry is inherent
   (the whole transaction retries); conflict map pinned in › Data model OCC
   hot spots. Partial unique indexes remain rejected (DSQL subset support
   undocumented — HLD D3).
6. **Cedar wiring** — context-attachment matrix in › Handlers (which
   handlers set `environment`, the `"dev"` constant for promotion
   create/cancel **and for every fulfillmentPattern mutation** — board
   m-2423: patterns are dev-side configuration, not environment-scoped, so
   the constant is truthful and the TM-01 missing-key deny cannot 403 them;
   rejected: inheriting a related spec's environment — no single owning
   spec — and authorizing without the key — the forbid denies a missing key),
   the pre-read for patch/link/delete); forbid + rollback
   policy texts pinned in › Security and IAM; validation order
   pre-read → `fields=` → authorize → transactional load.
7. **Sweep specifics** — › Workflows A: keyset pagination (id cursor,
   LIMIT 500), per-row small transactions, the conditional UPDATE SQL, the
   service-catalog same-environment active-rule guard query, Scheduler
   `rate(15 minutes)` stack-context configurable, IAM statements pinned.
8. **Rule-head re-key** — copy-swap migration (four files, › Data model;
   `ADD PRIMARY KEY` unsupported); evaluate/head resolution SQL with
   `prod > test > dev` ORDER BY pinned in › Handlers (bit-for-bit identical
   to today until the first promotion).
9. **Error model** — full table pinned in › Error model (new 409 reasons
   `NotYetEffective`, `SourceExpired`, `SelfApprovalDisallowed`,
   `PendingPromotionExists`, `NotPendingApproval`, `NotMostRecentPromotion`,
   `AlreadyRolledBack`; 405 `MethodNotAllowed`; delivered reasons unchanged).

HLD "Open Questions" section: on-demand sweep trigger — deferred (ADR-0027
§5, tests invoke the function); audit action vocabulary — pinned (Q3);
promotion-collection filters — pinned to `state`/`targetEnvironment`/
`familyKey` (Q2).

### Cross-change coordination

- **#28 (`allow-retired-versions-for-lifecycle-orders`)** — the board m-1539
  check, resolved: rollback's internal `retired → active` re-activation does
  **not** break #28's reference-eligibility rule. That rule keys on the
  version's `lifecycleStatus` **at order time**; a re-activated version reads
  `lifecycleStatus = active` and is treated exactly like any other active
  version (new-sales references allowed, lifecycle items allowed). The
  re-activation is never a client `PATCH` and writes no client-visible state
  beyond the state itself. Expiry retirement likewise flows into #28's rules
  unchanged (an expired version becomes `retired` like any other; #28 decides
  which orders may reference it — proposal Assumptions). Confirmed in-thread
  on m-1539; no edit to #28's folder.
- **#22 (`add-reference-data-management`)** — no behavioral contact point: the
  reference-data tables/resources are untouched by this design. The only shared
  surface is the migration ledger: #22's LLD (board m-1582) claims
  product-catalog `0008–0010` and service-catalog `0022–0024`, so this change
  continues at `0011+` / `0025+` (› Data model). #22 is LLD-complete and its
  `referenceData` contract blocks are final on disk; this change's additions
  are strictly additive alongside them.
- **Archive order** #28 → #22 → #21 (m-1476) honored: this change archives
  last; nothing here assumes #22/#28 spec blocks exist.