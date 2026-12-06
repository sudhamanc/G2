# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation and neighbors (consume as-is, no rework):**
  `packages/py-common` (`galaxy_common`: `tmf_handler` with required-by-default
  auth, TMF resource/error models, DSQL `transaction` with bounded OCC retry,
  `OutboxWriter` + `HubPublisher` + the CloudEvents/TMF688 envelope,
  `IdempotencyGateway`, fail-closed `authorize`), `services/product-catalog`
  (TMF620 — the validation source: active versions + typed characteristic
  constraints, read API auth-only per its D8), `services/event-hub` (TMF688
  hub, hub-boundary publish endpoint — ADR-0001, the only write path to the
  `galaxy-events` bus — per-registration delivery, the scheduled outbox
  sweeper and the `GALAXY_OUTBOX_TABLES` registry), `services/identity-access`
  (Cognito pool + Verified Permissions store + the handler-side JWT and Cedar
  patterns), and the delivered `Galaxy-dev-ComponentIdentities` registry stack
  (ADR-0003/0004: per-component M2M publisher identities, get-or-create
  provisioner).
- **Delivered CPQ simulator (the client, change 3):** submits TMF622 orders
  over sync REST and an async channel (SQS by default — `MessageBody` = the
  `ProductOrder` JSON, `MessageAttributes` = `externalId`, `Idempotency-Key`,
  `X-Correlation-Id`); its dedicated M2M client
  (`galaxy-dev-cpq-simulator-m2m`, in the ComponentIdentities
  `SIMULATOR_REGISTRY`) authenticates it; its `happy`,
  `duplicate-submission`, `invalid-payload`, `revision` and `cancellation`
  scenarios target this change's endpoints, and its target is configuration —
  integration tests point it at the real endpoint with no simulator change
  (its D6). The test-scoped order-intake stub
  (`tests/stubs/order-intake`) already proves the sync + SQS-queue-with-DLQ +
  shared-handler topology this change makes real.
- **Decided architecture:** AGENTS.md §2 (component map, TMF622 for
  product-ordering, §2.2 rules 4/7 — no order-level execution, status from
  event-fed projections), §2.4 (bus, per-consumer SQS + DLQ `maxReceiveCount`
  5, layered retry ownership, `orderid` extension on order-scoped events), §5
  (Python 3.13, API Gateway HTTP API + Lambda, Aurora DSQL, Cognito + Verified
  Permissions) and §7 (us-east-2 only, no VPC/NAT, Free-plan services, idle
  cost ≈ $0).
- **Position in the initiative:** change 4 of 9 in the order-walking-skeleton
  roadmap. Change 5 (service-ordering) consumes `ProductOrderCreateEvent` to
  decompose; change 6 (orchestration) drives state progression and owns PONR
  logic. This change builds the intake edge and the seams for both; it builds
  neither.
- **Board resolutions confirmed by this design:** m-0251 (item relationships
  are TMF622 `productOrderItemRelationship`, not TMF679), m-0252 (async entry
  covers order creation only; cancellation and revision are sync REST
  commands), m-0253 (state progression is driven by fulfillment status
  reports whose shape this design decides; PONR logic stays in orchestration).
- **Change-1 seams this change fills:** `product_spec_usage` (D6 of
  add-product-catalog — the order-reference registry whose writer is
  product-ordering) and the catalog read API (auth-only reads; the
  ADR-0005 token-forwarding pattern was explicitly delegated to
  system-initiated callers: "Any future system-initiated call … is that
  change's decision").
- **Board resolution m-0027/m-0028 (still standing):** each publisher owns a
  component-prefixed outbox table in the shared DSQL cluster; the hub sweeper
  iterates the CDK-maintained `GALAXY_OUTBOX_TABLES` registry. This change
  adds `product_ordering_outbox` to that registry.

## Goals / Non-Goals

**Goals (design-level):**

- A TMF622 v5-conformant `ProductOrder` resource with TMF630 conventions
  (paging, totals headers, `fields=`, `state` filter, merge-patch on
  patchable fields), served by one Python service on the delivered
  `galaxy_common` patterns.
- **Dual entry, one idempotent handler:** sync REST create and an async SQS
  channel both run one accept path; dedupe on `Idempotency-Key` (caller
  retry) **and** the CPQ `externalId` natural key (cross-entry, cross-principal)
  so a duplicate on either entry never creates a second order.
- Catalog validation at acceptance: every item's referenced product
  specification version must exist and be `active`, and item characteristics
  must satisfy the version's typed constraints — all-or-nothing, 400 naming
  the offending item, 503 when the catalog is unreadable.
- The full TMF622 state machine enforced in the domain layer (409 on any
  disallowed transition), with **no** aging, TTL or closure logic anywhere —
  the 12-month rule is structural.
- The TMF622 cancellation flow, revision (supplement) acceptance, and
  `productOrderItemRelationship` resources, with exactly the four event types
  the spec names, written through the transactional outbox.
- Fills the change-1 seams: registers `product_spec_usage` rows at acceptance
  and consumes the catalog read API.

**Non-Goals:**

- No decomposition (change 5), no orchestration plans, coordinator, PONR
  logic, jeopardy or fallout (change 6) — the PONR *fact* is stored and
  reported here, never decided here.
- No UI, no ADK agent, no MCP tool exposure (proposal scope).
- No async entry for cancellation or revision (m-0252 — sync REST commands;
  the shared-handler design leaves the seam open without a spec change).
- No integration-hub registration of CPQ (change 7); the simulator calls the
  endpoint directly with its machine credential.
- No new platform machinery: bus, publish boundary, sweeper, idempotency
  table, DSQL cluster, policy store and Cognito are consumed as-is.

## Decisions

- **D1 — One service, one HTTP API, two entry Lambdas over one handler
  module.** `services/product-ordering` exposes one HTTP API
  (`galaxy-dev-product-ordering`, base path
  `/tmf-api/productOrderingManagement/v5`) dispatched by a router Lambda
  (`product_ordering.router.handler`), exactly the product-catalog and
  service-catalog shape; auth is handler-side (`tmf_handler(auth=AuthConfig(...))`)
  so 401s keep the TMF `Error` body. The async entry is a second Lambda
  (SQS event source) that imports the **same** accept module — the stub's
  proven topology (its D6/§7). *Alternative rejected:* one Lambda with both
  API and SQS triggers — mixes concurrency and deployment concerns for zero
  benefit at showcase scale, and diverges from the delivered stub precedent.
- **D2 — The async channel is a standard SQS queue + DLQ (`maxReceiveCount`
  5) with an SQS event-source consumer (answers the CPQ simulator's open
  question).** Message contract is exactly what the delivered simulator
  sends: `MessageBody` = the `ProductOrder` JSON, `MessageAttributes` =
  `externalId`, `Idempotency-Key`, `X-Correlation-Id`. Standard (not FIFO)
  queue: intake needs no per-order ordering (AGENTS.md §2.4 reserves FIFO for
  where ordering is required); the `externalId` unique constraint (D3) makes
  out-of-order duplicates safe anyway. Error classification is layered
  (AGENTS.md §2.4): **permanent** rejections (TMF 400/404/409 — invalid
  payload, final-state conflict) are logged and acked (retrying cannot help);
  **transient** failures (catalog 503, DSQL/OCC exhaustion, hub-independent
  infra errors) raise → SQS redelivery → DLQ after 5 attempts, where the
  change-9 Studio redrive picks them up. *Alternative rejected:* EventBridge
  as the async channel — the simulator supports it, but a queue gives the
  consumer DLQ/redrive semantics the spec's "receives the result" scenario
  and the platform's retry-ownership model already assume, and it matches the
  delivered stub.
- **D3 — Cross-entry dedupe: DSQL `UNIQUE(external_id)` natural-key guard +
  Powertools `Idempotency-Key` (principal-scoped).** The `IdempotencyGateway`
  (shared `galaxy-idempotency` table) covers the same caller retrying the
  same key on the sync entry; the `external_id` unique constraint on
  `product_order` is the **cross-entry, cross-principal** guard (the async
  consumer's principal differs from the CPQ client's). Both feed one
  `accept_product_order` handler: key hit → original result; unique violation
  → load and return the original order (201-shaped result, no second order).
  Concurrent duplicates therefore execute once by construction. A failed
  command does not consume its idempotency key (delivered gateway behavior),
  so the spec's "503 then retry with the same key → exactly one order"
  scenario holds. *Alternative rejected:* dedupe purely on `Idempotency-Key`
  — principal-scoped, so it cannot dedupe a sync submission against an async
  one arriving under a different principal (the spec requires it).
- **D4 — Catalog validation via synchronous REST reads using
  product-ordering's own M2M identity (ADR-0009).** Each distinct referenced
  version is read from the product-catalog API
  (`GET /productSpecification/{id}` — `lifecycleStatus` + characteristic
  definitions) with a token from product-ordering's dedicated M2M client; the
  catalog's reads are auth-only (its D8), so no Cedar call is needed there.
  The catalog's `GALAXY_AUTH_AUDIENCE` gains the product-ordering client id —
  an **additive** ProductCatalog stack change, the same pattern as the hub's
  audience fix (m-0076). A short-TTL in-memory cache per execution
  environment is allowed (AGENTS.md §5: immutable versioned catalog data;
  active versions are immutable in place) — TTL value is a build detail. All
  items are validated **before** any write (all-or-nothing); any failure →
  TMF 400 naming the item; catalog unreachable/5xx → TMF 503, nothing stored.
  *Alternative rejected:* forwarding the CPQ caller's token (ADR-0005
  pattern) — the CPQ simulator's client is an external-system identity that
  must not be folded into the catalog's audience; ADR-0005 explicitly
  delegated system-initiated calls to this change. *Alternative rejected:*
  direct DSQL reads of `product_specification` — schema coupling across
  component ownership, worse than REST. *Alternative rejected:* an
  event-fed local projection — eventual-consistency window (an order arriving
  right after activation would wrongly fail) and the proposal states this
  change consumes no events.
- **D5 — TMF622 state machine in the domain layer; the 12-month rule is
  structural.** One `ALLOWED_TRANSITIONS` map over the full state set
  (`pending`, `held`, `acknowledged`, `inProgress`, `assessingCancellation`,
  `pendingCancellation`, `partial`, `completed`, `failed`, `rejected`,
  `cancelled`); every state mutation goes through it; disallowed → TMF 409,
  state unchanged, no event. **No** scheduled job, TTL, sweeper or expiry
  touches orders: the order tables carry no TTL and no component computes age,
  so an order open for years stays valid by construction (the 1-year
  rollover guard is a plan-item concern, change 6).
- **D6 — Fulfillment status reports arrive on an internal REST command
  (answers m-0253's delegated shape).** A Galaxy-extension action
  `POST /productOrder/{id}/fulfillmentStatusReport` (TMF630 style, not a
  published TMF622 operation — recorded in the contract as a Galaxy
  extension): sync, so the spec's 404 (unknown order) and 409 (disallowed
  transition, or any state-changing report while `held`) are real responses;
  order-intake authorized (D12); idempotent via `Idempotency-Key` (the
  gateway returns the original result on redelivery — no second state change,
  no second event). The report payload carries a status signal (first
  activity / completion / failure / partial / cancellation-confirmed), an
  optional `pastPONR` fact with details, and the acting correlation id.
  Mapping to order states lives in the domain layer: first activity →
  `inProgress`; all work complete → `completed`/`failed`/`partial`;
  cancellation confirmation while `pendingCancellation` → `cancelled`;
  `pastPONR` during a cancellation → recorded on the cancellation record
  (D7), **not** a silent `cancelled`. Today the test harness delivers
  reports; change 6's coordinator will call the same endpoint (or an
  equivalent internal path) — the seam is the endpoint, not the caller.
  *Alternative rejected:* an event consumed from the bus — events cannot
  return the spec's 404/409 responses and add a queue/DLQ for a synchronous
  command contract.
- **D7 — Cancellation: a `cancelProductOrder` command driving a cancellation
  record; PONR is stored and reported, never decided.** The command
  (sync REST, order-intake authorized) creates a cancellation record
  (`product_order_cancellation`) and moves the order: `acknowledged` (no
  fulfillment work) → `cancelled` immediately; `inProgress` with work that
  must be stopped → `assessingCancellation`; work that can stop on
  confirmation → `pendingCancellation`; final state → TMF 409. Downstream
  confirms via the status-report path (D6): confirmation while
  `pendingCancellation` → `cancelled`. A report carrying `pastPONR` attaches
  the fact to the cancellation record (retrievable, reported for follow-on
  handling) and does **not** move the order to `cancelled` — the follow-on
  decision belongs to orchestration (change 6, m-0253). Events:
  `CancelProductOrderCreateEvent` on acceptance;
  `CancelProductOrderStateChangeEvent` for each cancellation state change.
- **D8 — Revisions are new `ProductOrder` resources referencing the original
  (supplement pattern).** A create carrying a reference to an original order
  is validated exactly like a new order (catalog rules included); a reference
  to a final-state original → TMF 409, nothing stored. The original↔revision
  relationship is stored (`product_order_revision`) and retrievable from both
  orders. The original is never mutated in place.
- **D9 — Item relationships are TMF622 `productOrderItemRelationship`
  resources (confirms m-0251).** Created and read under the TMF622 base path;
  a relationship whose items do not both exist **in the same order** → TMF
  400, nothing stored. TMF679 stays out of scope (it is Product Offering
  Qualification and lives in CPQ).
- **D10 — `product_spec_usage` is written directly, in the same DSQL
  transaction as order creation.** The change-1 seam (`product_spec_usage`,
  D6 of add-product-catalog) anticipated product-ordering as its writer and
  left the mechanism open ("internal API or event consumer — is its design
  choice"). This change chooses a **direct insert** (`consumer_component =
  'product-ordering'`, `external_ref` = order id) inside the acceptance
  transaction: same DSQL cluster makes it atomic with the order write (no
  window where an order exists unregistered), adds no endpoint, policy or
  failure mode, and the table's shape (spec id + consumer + external ref)
  fits exactly (ADR-0009). Ownership exception recorded: product-catalog owns
  the table;
  product-ordering writes only through the documented seam columns and never
  reads or deletes. *Alternative rejected:* an internal registration endpoint
  on product-catalog — an extra trust edge, policy and synchronous hop for a
  write that must be atomic with acceptance anyway.
- **D11 — Events via the transactional outbox and the hub boundary
  (ADR-0001), table `product_ordering_outbox`, dedicated M2M publisher
  identity (ADR-0003/0004).** Every accepted state change writes the outbox
  row in the **same DSQL transaction** (`OutboxWriter`), publishes right
  after commit via `HubPublisher`; publish failure is absorbed (log + metric,
  response unaffected) and the hub sweeper recovers (at-least-once; consumers
  dedupe on `eventId`). `product_ordering_outbox` is added to the sweeper's
  `GALAXY_OUTBOX_TABLES` registry (additive). The publisher identity is a new
  `PUBLISHER_REGISTRY` entry (`galaxy-dev-product-ordering-m2m`) whose client
  id joins the hub's `GALAXY_AUTH_AUDIENCE` automatically; the Cedar publish
  binding pins it to `sourceComponent == "product-ordering"`. All four event
  types are **order-scoped**: `orderid` and `correlationid` extensions
  required (hub ruling m-0025), `subject` = order id.
- **D12 — AuthN/AuthZ: handler-side JWT; one fail-closed Cedar action for all
  commands; reads auth-only.** `manageProductOrder` (new action registered in
  `buildCedarSchema`, the `manageServiceCatalog`/TM-SC-5 pattern) gates every
  command: create, cancel, revision, hold/unhold, item relationships, status
  reports. Deny → 403 + audit; VP unavailable → 503 fail closed. The CPQ
  simulator's M2M client is granted the action by a policy pinning
  `principal == Client::<cpq-simulator client id>` (the publish-binding
  pattern — an external-system identity, deliberately **not** a user role);
  admin is covered by the delivered `adminFullAccess`. Reads require a valid
  token and no Cedar call (spec: reads are auth-only; no customer-scoping
  dimension exists yet — same posture as the catalog's D8). product-ordering's
  `GALAXY_AUTH_AUDIENCE` = PKCE web client + the CPQ simulator's M2M client id
  (the stub's audience pattern, widened for user reads).
- **D13 — No new platform machinery.** Everything platform-side is consumed
  as-is; the only touches to existing stacks are **additive** (ComponentIdentities
  registry entry, EventHub sweeper registry entry, ProductCatalog audience
  entry, Identity Cedar-schema action, new Cedar policies in this change's own
  stack).

## Risks / Trade-offs

- **[Catalog reads sit on the acceptance path]** → bounded: one GET per
  distinct referenced version (walking skeleton: ≤ 3), short-TTL in-memory
  cache, p95 target ≤ 500 ms for create. A catalog outage fails intake 503 —
  the spec's intended behavior (sender retries with the same key), and reads
  of existing orders are unaffected.
- **[Cross-component write to `product_spec_usage`]** → ownership exception
  recorded (D10); the table is minimal and the seam documented in change 1's
  design; a parity test pins the write shape. If the catalog later changes the
  table, this writer breaks loudly (constraint violation), never silently.
- **[Async error classification]** → a permanent rejection that was
  misclassified as transient burns 5 redeliveries before the DLQ; a transient
  failure misclassified as permanent is lost to the log. Mitigation: the
  classification is a small domain-level decision (retryable flag on the TMF
  error), covered by unit tests, and the DLQ + change-9 redrive is the safety
  net either way.
- **[Held orders reject state-changing reports with 409 (spec scenario)]** →
  the report is lost unless the sender re-sends it after release; that is the
  spec's chosen semantics. Change 6's coordinator must re-report after a hold
  release — recorded as a seam note for change 6, not worked around here.
- **[OCC conflicts on concurrent state changes (report vs cancel vs patch)]** →
  whole-transaction bounded jittered retry (py-common, 5 attempts); the
  transition re-validates against the **fresh** state on retry, so a lost race
  becomes a clean 409, never a double event. Exhaustion → TMF 503.
- **[CPQ reusing an `externalId` for a genuinely different order]** → by
  definition a duplicate: the original result is returned. Accepted — the
  natural key's meaning is CPQ's contract; a real second order gets a new
  `externalId`.
- **[One more Secrets Manager secret]** → ~$0.40/month (ADR-0003 category,
  already accepted). No hourly-charged service is introduced.
- **[Event-hub fixes pending redeploy (carried from change 1)]** → the demo
  leg "a registered listener receives the event" still depends on the
  `Galaxy-dev-EventHub` redeploy (commits 364c270 / 6d36557 / ce1a04a+d70a3e2)
  and on registering listeners with `component=` queries (m-0082 caveat:
  `eventType`-registered listeners may silently miss events on the free plan).
  This change's own scenarios (outbox row written, publish attempted) are
  provable regardless.

## Migration Plan

All changes are **additive**; no existing table, policy or stack behavior
changes.

0. **(Dependency, outside this change)** Redeploy `Galaxy-dev-EventHub` with
   the m-0044/m-0045/m-0046 fixes (carried from change 1) so registered
   listeners actually receive delivery — required before the demo leg "a
   registered listener receives the event" can be proven.
1. **ComponentIdentities (additive):** add the `product-ordering` entry to
   `PUBLISHER_REGISTRY` (`galaxy-dev-product-ordering-m2m`, secret
   `galaxy/dev/product-ordering/m2m-client-secret`); its client id joins the
   hub's `GALAXY_AUTH_AUDIENCE` automatically.
2. **Identity (additive):** register
   `GalaxyIdentity::Action::"manageProductOrder"` in `buildCedarSchema()`
   (TM-SC-5 pattern).
3. **ProductCatalog (additive):** `GALAXY_AUTH_AUDIENCE` gains the
   product-ordering M2M client id (from ComponentIdentities) so
   product-ordering's read tokens pass audience validation (D4/ADR-0009).
4. **EventHub (additive):** `GALAXY_OUTBOX_TABLES` gains
   `product_ordering_outbox` (regex-validated before interpolation).
5. **Deploy `Galaxy-dev-ProductOrdering`:** HTTP API + router Lambda + SQS
   intake queue + DLQ + consumer Lambda; DSQL migrations (orders, items,
   relationships, revisions, cancellations, outbox); Cedar policies
   (`orderIntakeProductOrder` granting the CPQ simulator client +
   `productOrderingPublishBinding` pinning the publisher client).
6. **Smoke:** unauthenticated create → TMF 401; CPQ-simulator M2M `happy` →
   201 `acknowledged` + `ProductOrderCreateEvent` on the bus (listener with
   `component=product-ordering`); duplicate `Idempotency-Key` → original
   result, one order; async duplicate with the same `externalId` → no second
   order; item citing a `draft` version → 400 naming the item; cancel an
   `acknowledged` order → `cancelled` + cancellation events; catalog
   unavailable (simulated) → 503, then same-key retry → exactly one order;
   status report advancing `acknowledged` → `inProgress` + one state-change
   event; redelivered report → no change, no second event. Integration tests
   point the CPQ simulator's target config at the real endpoint (config only,
   no simulator change).
7. **Rollback:** `cdk destroy` the product-ordering stack and revert the four
   additive entries. No data migration exists to reverse; the order tables are
   new and nothing else reads them yet. The dedicated M2M client + secret are
   retained after destroy (provisioner Delete is a no-op) — remove explicitly
   per the teardown runbook.

## Open Questions

- Exact TMF622 v5 contract shape — `cancelProductOrder` operation/resource
  shape, the revision reference field name, the item-relationship resource
  path, `fields=` allow-lists — contract stage; does not change the specs.
- The status-report payload schema (signal enum, `pastPONR` details) and the
  hold/unhold operation shape — contract stage; the spec only requires the
  resulting observable states and events.
- Whether the catalog-read cache is a plain TTL dict or keyed by version id —
  build detail; both satisfy D4.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. Planned
consumers (change 5/6) are dashed. External systems (simulated) appear only
where a seam exists: the CPQ simulator is the live client; fulfillment systems
have no seam in this change (status reports come from the test harness today).

```mermaid
graph TD
    subgraph Callers ["Callers"]
        CPQ["🧾 CPQ simulator<br/>(delivered; M2M client,<br/>sync REST + async SQS)"]
        TH["🧪 Test harness<br/>(status reports, holds —<br/>until change 6)"]
        SO["🧮 service-ordering<br/>change 5 — planned consumer<br/>of ProductOrderCreateEvent"]
    end

    subgraph New ["☁️ Galaxy-dev-ProductOrdering — [new]"]
        OAPI["🌐 galaxy-dev-product-ordering<br/>API Gateway HTTP API"]
        OFN["🧩 router Lambda<br/>Python 3.13, galaxy_common"]
        OCFN["📥 consumer Lambda<br/>(SQS event source, same handler)"]
        OQ[["📥 SQS order-intake queue<br/>+ DLQ (maxReceiveCount 5)"]]
        ODB[("🗄️ product_order<br/>product_order_item<br/>product_order_item_relationship<br/>product_order_revision<br/>product_order_cancellation<br/>product_ordering_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        PC["📚 product-catalog API<br/>(validation reads, auth-only)"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation<br/>(+ product_spec_usage seam)")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M client secrets"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
        CI["🪪 ComponentIdentities<br/>M2M registry<br/>(additive entries)"]
    end

    CPQ -->|HTTPS + Bearer M2M JWT| OAPI
    CPQ -->|SendMessage<br/>body + attributes| OQ
    TH -->|HTTPS + Bearer JWT| OAPI
    OAPI -->|proxy| OFN
    OQ -->|ESM| OCFN
    OFN -->|one idempotent handler| OCFN
    OFN -->|JWT verify JWKS RS256| COG
    OFN -->|IsAuthorized fail closed| VP
    OFN -->|GET active versions +<br/>characteristic constraints| PC
    OFN -->|SQL via IAM auth token| FDB
    ODB --- FDB
    OFN -->|idempotency Get/Put| IDEM
    OFN -->|token exchange, secret read| SEC
    OFN -->|POST /publish after commit, M2M token| HUB
    HUB -->|PutEvents validated| BUS
    BUS -.->|rule match, per-listener queue| SO
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += product_ordering_outbox| ODB
    CI -.->|deploys: product-ordering publisher client + secret| SEC
    CI -.->|deploys: client id → GALAXY_AUTH_AUDIENCE| HUB
    CI -.->|deploys: client id → ProductCatalog audience| PC
    CI -.->|cpq-simulator client id → intake audience| OFN

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class OAPI,OFN,OCFN,OQ,ODB new
    class PC,COG,VP,FDB,IDEM,SEC,HUB,BUS,CI existing
    class SO planned
```

**Deployment view.** One new stack plus four additive entries, in this deploy
order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog → ProductOrdering
```

- **`Galaxy-dev-ComponentIdentities`** (additive) — one new
  `PUBLISHER_REGISTRY` entry (D11); the client id folds into the hub audience
  automatically; the CPQ simulator's client id (already in
  `SIMULATOR_REGISTRY`) is consumed by this change's audience config (D12).
- **`Galaxy-dev-Identity`** (additive) — the `manageProductOrder` Cedar-schema
  action registration (D12).
- **`Galaxy-dev-EventHub`** (additive) — `GALAXY_OUTBOX_TABLES` gains
  `product_ordering_outbox` (D11).
- **`Galaxy-dev-ProductCatalog`** (additive) — `GALAXY_AUTH_AUDIENCE` gains
  the product-ordering M2M client id (D4/ADR-0009). No cycle: ComponentIdentities
  deploys before both.
- **`Galaxy-dev-ProductOrdering`** (new) — HTTP API, router Lambda, SQS queue
  + DLQ + consumer Lambda, DSQL-migration custom resource, the two Cedar
  policies (order-intake grant + publish binding). It consumes `hubPublishUrl`
  from EventHub, the catalog API endpoint from ProductCatalog, and its client
  ids from ComponentIdentities.

Everything is deployed to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambda.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-ordering` **[new]** | TMF622 order intake: accept (sync + async, one idempotent handler), catalog validation, state machine, cancellation flow, revisions, item relationships, patchable-field updates, outbox events; writer of `product_spec_usage` rows | TMF622 v5 ProductOrderingManagement — `productOrder`, `cancelProductOrder`, `productOrderItemRelationship` (base path `/tmf-api/productOrderingManagement/v5`); Galaxy extension: fulfillment status report | `product-ordering` |
| `product-catalog` (delivered) | **Validation source:** active versions + typed characteristic constraints via auth-only reads; `product_spec_usage` delete-guard table | TMF620 v5 (read API) | `product-catalog` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, outbox sweeper recovery | TMF688 v4 (`POST /publish`, hub/listener) | `event-hub` |
| `identity-access` (delivered) | JWT authentication, Cedar authorization decisions (new `manageProductOrder` action) | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `simulators/cpq` (delivered) | **Client:** submits `happy` / `duplicate-submission` / `invalid-payload` / `revision` / `cancellation` scenarios against the real endpoint (target = configuration) | TMF622 v5 as client | `simulators` |
| `service-ordering` (change 5, planned) | **Consumer:** decomposes accepted orders from `ProductOrderCreateEvent` | TMF641 (its own API) | `service-ordering` |
| `orchestration` (change 6, planned) | **Future caller** of the status-report path; owns PONR decisions and the 1-year rollover | TMF701 (its own API) | `orchestration` |

### Key flows

**Flow 1 — Sync path: accept an order (idempotent, catalog-validated).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant API as 🌐 galaxy-dev-product-ordering
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant PC as 📚 product-catalog API
    participant DB as 🗄️ DSQL (shared cluster)
    participant IDEM as ⚡ galaxy-idempotency

    CPQ->>API: POST /productOrder + Bearer M2M JWT + Idempotency-Key
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>CPQ: 401 TMF Error
    end
    FN->>VP: IsAuthorized manageProductOrder (fail closed)
    alt Cedar denies
        FN-->>CPQ: 403 TMF Error + denied audit entry
    else VP unavailable
        FN-->>CPQ: 503 TMF Error (never allow)
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>CPQ: original 201 + same order id (no second order)
    end
    FN->>PC: GET each referenced version (own M2M token, cached)
    alt catalog unreachable / 5xx
        FN-->>CPQ: 503 TMF Error; NOTHING stored; key not consumed
    end
    FN->>FN: validate: version exists + active +<br/>characteristics satisfy constraints (all items)
    alt any item invalid
        FN-->>CPQ: 400 TMF Error naming the item + reason; nothing stored
    end
    FN->>DB: transaction: INSERT product_order (state acknowledged)<br/>+ items + product_spec_usage rows<br/>+ OutboxWriter(ProductOrderCreateEvent) — same transaction
    alt external_id unique violation (cross-entry duplicate)
        FN->>DB: load the original order
        FN-->>CPQ: original result (201-shaped); no second order
    end
    DB-->>FN: committed
    FN->>FN: HubPublisher.publish after commit (failure absorbed)
    FN-->>CPQ: 201 + Location + body (id, href, @type, state acknowledged)
```

**Flow 2 — Async path: the same order over the queue channel.**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant Q as 📥 SQS order-intake queue (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary

    CPQ->>Q: SendMessage: body = ProductOrder JSON,<br/>attributes = externalId, Idempotency-Key, X-Correlation-Id
    Q->>FN: ESM batch (same idempotent handler as flow 1)
    FN->>FN: auth: queue is IAM-only (no caller token on the channel —<br/>the CPQ client identity is carried in the message contract;<br/>see Security for the trust note)
    FN->>DB: accept: external_id unique guard
    alt duplicate externalId (e.g. synced earlier)
        FN->>FN: resolve to the original order — "receives the result<br/>of the original order"; ack, no second order
    end
    FN->>DB: transaction: order + items + usage + outbox (as flow 1)
    FN->>HUB: publish ProductOrderCreateEvent after commit
    FN-->>Q: ack (permanent 400/404/409 → logged + acked;<br/>transient 503/OCC → raise → redelivery → DLQ after 5)
```

**Flow 3 — State progression and cancellation (status-report driven).**

```mermaid
sequenceDiagram
    participant TH as 🧪 Test harness (today) / orchestration (change 6)
    participant FN as 🧩 router Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub
    participant BUS as 📨 galaxy-events bus

    Note over TH,BUS: A — progression
    TH->>FN: POST /productOrder/{id}/fulfillmentStatusReport<br/>{signal: firstActivity} + Idempotency-Key
    FN->>FN: state machine: acknowledged → inProgress (allowed)
    FN->>DB: transaction: UPDATE state<br/>+ outbox(ProductOrderStateChangeEvent)
    FN->>HUB: publish after commit
    FN-->>TH: 200
    TH->>FN: redelivery of the same report (same key)
    FN-->>TH: original result; state unchanged; NO second event

    Note over TH,BUS: B — cancellation with confirmation
    TH->>FN: POST /productOrder/{id}/cancelProductOrder (state inProgress)
    FN->>DB: INSERT cancellation record; state → pendingCancellation<br/>+ outbox(CancelProductOrderCreateEvent,<br/>CancelProductOrderStateChangeEvent)
    FN-->>TH: 200 (order pendingCancellation)
    TH->>FN: status report {signal: cancellationConfirmed}
    FN->>DB: state → cancelled + outbox event
    FN-->>TH: 200

    Note over TH,BUS: C — work past PONR (reported, never dropped)
    TH->>FN: status report {pastPONR: true, details} while pendingCancellation
    FN->>DB: attach PONR fact to the cancellation record;<br/>order stays pendingCancellation (NOT cancelled)
    FN-->>TH: 200 — report retrievable for follow-on handling (change 6)
```

**Flow 4 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 Caller
    participant FN as 🧩 router Lambda
    participant PC as 📚 product-catalog
    participant DB as 🗄️ DSQL

    Note over CPQ,DB: A — catalog unavailable, retry succeeds
    CPQ->>FN: POST /productOrder (key-1)
    FN->>PC: GET version
    PC--xFN: unreachable / 5xx
    FN-->>CPQ: 503 TMF Error; no order stored; key not consumed
    CPQ->>FN: POST /productOrder (key-1, catalog healthy again)
    FN->>DB: INSERT succeeds
    FN-->>CPQ: 201 — exactly one order exists

    Note over CPQ,DB: B — concurrent duplicates over both entries
    CPQ->>FN: sync POST (key-1) ∥ async SQS (externalId ext-1)
    FN->>DB: INSERT product_order
    DB-->>FN: unique violation on one; idempotency/gateway wait on the other
    FN-->>CPQ: exactly one order; both entries receive the original result

    Note over CPQ,DB: C — state-machine and lifecycle guards
    CPQ->>FN: transition from a final state (e.g. completed → inProgress)
    FN-->>CPQ: 409 TMF Error; state unchanged; no event
    CPQ->>FN: cancel a completed order
    FN-->>CPQ: 409 TMF Error
    CPQ->>FN: status report while held
    FN-->>CPQ: 409 TMF Error; state remains held
    CPQ->>FN: read an order created > 12 months ago
    FN-->>CPQ: 200 current state — no expiry, closure or error (structural)

    Note over CPQ,DB: D — revision guards
    CPQ->>FN: revision referencing a completed order
    FN-->>CPQ: 409 TMF Error; no revision created
    CPQ->>FN: revision citing a draft version
    FN-->>CPQ: 400 naming the item + version; no revision created
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.product-ordering.ProductOrderCreateEvent` | `product-ordering` (outbox → hub boundary) | Any hub-registered listener; future: service-ordering (change 5) decomposes from it | Announce each accepted order (either entry), exactly one per acceptance |
| Produced | `galaxy.product-ordering.ProductOrderStateChangeEvent` | `product-ordering` | Any listener; future: Studio ops cockpit, Project Portal projections (change 9) | Announce each order state change (progression, hold, cancellation states, terminal states) |
| Produced | `galaxy.product-ordering.CancelProductOrderCreateEvent` | `product-ordering` | Any listener | Announce each accepted cancellation request |
| Produced | `galaxy.product-ordering.CancelProductOrderStateChangeEvent` | `product-ordering` | Any listener | Announce each cancellation state change (incl. reaching `cancelled`) |
| Consumed | — | — | — | This change consumes no events (proposal scope; the catalog-validation read is synchronous REST, D4) |

Envelope invariants (enforced at the hub boundary, ADR-0001; hub ruling m-0025):
all four types are **order-scoped** — `subject` = order id, `orderid` and
`correlationid` extensions required and preserved end to end; `source` =
`urn:galaxy:product-ordering`; `data.eventId` == envelope `id` (consumers
dedupe on it); exactly one event per successful state change, zero for
rejected transitions. Contract: a new `contracts/asyncapi/product-ordering.yaml`
referencing the platform envelope in `contracts/asyncapi/event-hub.yaml` (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `product_order` (id, `external_id` **UNIQUE**, state, order payload jsonb, requested dates, revision-of ref) | `product-ordering` | `state` text + CHECK (DSQL has no CREATE TYPE); async index on `state` for the collection filter; **no TTL** — the 12-month rule is structural (D5) |
| `product_order_item` (order ref, action, product-spec ref, characteristics jsonb) | `product-ordering` | typed columns for the spec ref (validation + usage registration); characteristics jsonb (never filtered on) |
| `product_order_item_relationship` (order ref, item refs, type) | `product-ordering` | same-order constraint enforced in the domain layer (D9) |
| `product_order_revision` (original order ref, revision order ref) | `product-ordering` | retrievable from both orders (D8) |
| `product_order_cancellation` (order ref, cancellation state, PONR report jsonb) | `product-ordering` | the PONR *fact* storage (D7); decisions belong to change 6 |
| `product_ordering_outbox` | `product-ordering` | py-common `OUTBOX_DDL` shape, renamed per m-0027/D9; the hub sweeper reads it via the registry |
| `product_spec_usage` | `product-catalog` (table) | **writer arrives with this change** (D10 — direct insert in the acceptance transaction, seam columns only) |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys via the delivered `IdempotencyGateway` |
| `identity_*` tables, Cognito, Cedar store | `identity-access` | consumed as-is; additive rows/policies only |

**Read models / projections:** none in this change. Status projections are an
orchestration/UI concern (AGENTS.md §2.2 rule 7); product-ordering serves its
own resources directly from DSQL, and the events above are the feed change 9's
projections will consume.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| CPQ simulator (delivered) | inbound | sync REST `POST /productOrder`, `cancelProductOrder`, revision create; async SQS `SendMessage` | Cognito M2M client credentials (dedicated `galaxy-dev-cpq-simulator-m2m` client, in this API's audience) | The live client for all five demo scenarios; target is simulator configuration — integration tests point it here, no simulator change |
| product-catalog API | outbound | sync REST `GET /productSpecification/{id}` (fixed base URL from stack config) | product-ordering's own M2M token (catalog reads are auth-only; ADR-0009) | Validation reads at acceptance; unreachable/5xx → TMF 503, nothing stored (D4) |
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | M2M client credentials (dedicated publisher client, ADR-0003/0004) | Publishes the four event types; failure absorbed by the outbox sweeper (retry ownership is layered, AGENTS.md §2.4) |
| Hub outbox sweeper | inbound (recovery) | scheduled Lambda reading `product_ordering_outbox` | n/a (IAM) | Republishes rows unpublished past 60 s; registry entry added additively |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed |
| Downstream fulfillment (tests today; orchestration change 6) | inbound | sync REST status-report endpoint (D6) | order-intake authorization | Drives state progression and cancellation confirmation; PONR facts recorded, never decided |
| External systems (Cosmos, OSO, NRM, inventories) | — | — | — | **None.** No external-system integration in this change; CPQ is the only simulated client |

### Agents and MCP

None in this change (proposal scope). The seam: the component's OpenAPI
contract (`contracts/openapi/product-ordering.yaml`) is the future MCP tool
surface via AgentCore Gateway, and the `order-intake` agent will consume those
tools — both deferred to a later change. The contract is therefore kept
strictly TMF622/TMF630-conformant (Galaxy extensions clearly marked) so it
doubles as the tool schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — auth is handler-side so 401s keep the TMF `Error` body, the
  delivered pattern); (2) SQS queue → consumer Lambda (IAM-only channel — the
  queue accepts `SendMessage` only from the CPQ simulator's execution role via
  a scoped cross-stack grant, the stub's T-5/T-10 pattern; messages carry no
  caller token, so the queue itself is the authorization boundary for the
  async entry — flagged for the threat model); (3) Lambda → DSQL (IAM auth
  token, no VPC); (4) Lambda → product-catalog API (M2M token); (5) Lambda →
  hub publish boundary (M2M token); (6) Lambda → Cognito JWKS / Verified
  Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE web client + the CPQ simulator's M2M client id (delivered
  `galaxy_common.auth`).
- **AuthZ:** one fail-closed Cedar decision per **command**
  (`manageProductOrder`; the CPQ simulator client is granted it by a policy
  pinning its client id — the publish-binding pattern; admin via
  `adminFullAccess`); deny → 403 + audit, VP error → 503 + audit. Reads are
  auth-only (D12 — no scoping dimension exists yet). Cross-kind confusion is
  default-denied: the publish binding pins the publisher client to
  `sourceComponent == "product-ordering"`, and command policies require
  `principal is User` **or** the pinned simulator client — never a blanket
  `Client` grant.
- **Secrets:** the M2M client secret lives **only** in Secrets Manager
  (provisioned by the ComponentIdentities registry, never in CloudFormation
  state); `OutboxWriter` runs `assert_no_secrets` before any row is written;
  the redaction filter masks secret-shaped values in logs.
- **Data classification:** order payloads carry enterprise customer
  references (`relatedParty`, billing account refs) — business-confidential,
  not PII in the walking skeleton (no natural-person data); logs stay
  redacted, payloads never enter step results (no durable executions here) or
  event payloads beyond the TMF resource shape.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the field; SQL is parameterized only; no
  caller-supplied URL is ever fetched (no SSRF surface — the only outbound
  calls are the fixed catalog and hub URLs from stack config); SQS message
  bodies and attributes are validated exactly like REST payloads (the same
  handler, the same boundary).
- **Idempotency:** creation requires `Idempotency-Key` or the `externalId`
  natural key (principal-scoped gateway + DSQL unique constraint, D3); failed
  commands do not consume their key.

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for create (includes 1–3 catalog GETs
  with the in-memory cache, one Cedar call ~10–50 ms typical with a 3 s
  fail-closed ceiling, one DSQL transaction); p95 ≤ 300 ms for reads and
  commands. The post-commit hub publish adds one synchronous hop (ADR-0001)
  but never gates the outcome. Async end-to-end (queue → committed order)
  ≤ 5 s p95.
- **Showcase volumes:** ≤ 1,000 orders, ≤ 10,000 items, ≤ 100 state-change
  events/day — trivial for every service used; no batching, partitioning or
  caching beyond the small catalog-read cache needed.
- **Availability:** no singletons and no always-on compute; Lambda, SQS and
  DSQL are multi-AZ; a hub outage delays events (sweeper recovery) but never
  blocks intake; a catalog outage fails intake 503 (spec-intended) while reads
  of existing orders keep working; a Cedar outage fails commands closed
  (503) while reads keep working — an accepted, documented posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, SQS (queue +
  DLQ, within free tier at showcase volumes), DSQL ACU-seconds (shared
  cluster), DynamoDB on-demand (shared table), Cognito, Verified Permissions,
  EventBridge (publish volume negligible, within free tier; no new rules or
  schedules). One additional Secrets Manager secret (~$0.40/month, ADR-0003
  category). `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token from Lambda; SQS and HTTPS targets
  need no VPC; no VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per component group plus the shared
  `Galaxy-dev-ComponentIdentities` registry (ADR-0004), shared
  `GalaxyPythonFunction` / `GalaxyHttpApi` constructs, `cdk-nag` clean, tagged
  `project=galaxy`, `env=dev`, `component=<stack>`; deploy order Foundation →
  Identity → ComponentIdentities → EventHub → ProductCatalog →
  ProductOrdering.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager
  `GetSecretValue` scoped to the product-ordering secret path, SQS
  `ReceiveMessage`/`DeleteMessage` on the intake queue + DLQ, catalog and hub
  URL egress); the CPQ simulator's role gets `sqs:SendMessage` on the intake
  queue only (scoped cross-stack grant, never a wildcard — the stub's T-5
  pattern); no IAM users, no roles assigned to team members.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** exact TMF622 v5 shapes — the `cancelProductOrder`
   operation/resource, the revision reference field, the
   `productOrderItemRelationship` resource path, `fields=` allow-lists; the
   status-report endpoint path/payload (signal enum, `pastPONR` details) and
   the hold/unhold operation shape; the AsyncAPI channels for the four event
   types.
2. **Data model:** DDL for the six new tables (DSQL rules: text + CHECK
   enums, async indexes, no CASCADE reliance), the `product_order` payload
   jsonb layout, and the OCC hot-spot table (report vs cancel vs patch races).
3. **Domain model:** the exact `ALLOWED_TRANSITIONS` map (incl. how `rejected`
   and `pending` are reached), the status-signal → state mapping, the
   cancellation-state mapping (`assessingCancellation` vs
   `pendingCancellation`), and the async error-classification predicate
   (retryable vs permanent).
4. **Catalog client:** cache shape/TTL, timeout/retry policy for the catalog
   GETs, and the 503 mapping.
5. **Async consumer:** batch handling, the ack/retry decision points, and how
   "receives the result of the original order" is recorded for observability.
6. **IAM/stack:** per-function grants, the SQS cross-stack grant from the CPQ
   simulator's role, and the four additive stack entries' exact config keys.
7. **Tests:** the traceability plan from every spec scenario (incl. the
   12-month structural test and the held-report 409) to an automated test.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the questions above,
resolves the HLD's contract-stage open questions, and is the buildable source
for `tasks.md`. Contracts:
`contracts/openapi/product-ordering.yaml` and
`contracts/asyncapi/product-ordering.yaml` — both lint clean with the Redocly
CLI.)*