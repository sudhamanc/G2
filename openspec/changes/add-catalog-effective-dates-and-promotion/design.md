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
  `context.environment` and carry an **explicit Cedar forbid** when
  `context.environment != "dev"` — create/patch naming `test`/`prod`, or
  patching a promoted version, is 403 and a VP outage cannot leak writes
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
  `applied_version_id`). Only next-environment moves (400 otherwise); source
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
  `pendingApproval`. The apply transaction copies the source version **and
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
  replaced constraint/key, backfilled by the `DEFAULT 'dev'` (all rows are
  dev). Mitigation: the technical designer verifies `ALTER TABLE` (add
  column with default, drop/add constraint) against the DSQL subset before
  coding; a failed constraint drop falls back to a new unique index +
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
   the stacks; the new tables/columns are inert if the code is reverted (the
   widened constraints accept the old dev-only traffic unchanged). No data
   migration exists to reverse.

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
    API->>VP: IsAuthorized manageProductSpecification (author action, no env context)
    API->>DB: TX: validate source exists (404) + next-env move (400)<br/>+ one-pending-per-family guarded check (409)<br/>INSERT pendingApproval + audit(created) + outbox(PromotionStateChangeEvent)
    API-->>CM: 201 + Location (state pendingApproval)
    AD->>API: POST /promotionRequest/{id} approval (approve)
    API->>VP: IsAuthorized approveCatalogPromotion (admin-only action)
    API->>DB: re-check state=pendingApproval, approver != requester (409),<br/>source validFrom passed (409 otherwise)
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
    gain an **explicit forbid** when `context.environment != "dev"` — dev-only
    direct authoring and the 403 on editing promoted versions hold even under
    VP error (503, never allow);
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