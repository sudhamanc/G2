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

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups the HLD listed, resolves the HLD's contract-stage open questions, and
is the buildable source for `tasks.md`. Contracts:
`contracts/openapi/product-ordering.yaml` and
`contracts/asyncapi/product-ordering.yaml` — the OpenAPI file lints clean
with the Redocly CLI (0 errors, 0 warnings); the AsyncAPI file validates
clean with `@asyncapi/cli` (0 errors, 0 warnings; the single `info` is the
3.1.0 upgrade suggestion — the platform convention is AsyncAPI 3.0.0 per
AGENTS.md §5 and every existing event contract).)*

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/product-ordering.yaml` | OpenAPI 3.1 | TMF622 v5-shaped `productOrder`, `cancelProductOrder` and item-relationship resources, base path `/tmf-api/productOrderingManagement/v5`, plus the three clearly-marked Galaxy-extension operations |
| `contracts/asyncapi/product-ordering.yaml` | AsyncAPI 3.0 | Channels for the four event types; envelope referenced from `contracts/asyncapi/event-hub.yaml` (not redefined); concrete `data.event` bodies defined locally (the create event references the OpenAPI `ProductOrder` schema) |

**Operations (11):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listProductOrder` | `GET /productOrder` (`offset`/`limit`, `fields=`, filter `state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | auth-only |
| `createProductOrder` | `POST /productOrder` → `201` + `Location` (sync entry; the async SQS entry runs the same accept module — §6) | **required** | `manageProductOrder` |
| `getProductOrder` | `GET /productOrder/{id}` | n/a (read) | auth-only |
| `updateProductOrder` | `PATCH /productOrder/{id}` (`application/merge-patch+json`, closed patchable-field allowlist) | optional (state-guarded) | `manageProductOrder` |
| `reportFulfillmentStatus` | `POST /productOrder/{id}/fulfillmentStatusReport` (**Galaxy extension**) | **required** | `manageProductOrder` |
| `holdProductOrder` | `POST /productOrder/{id}/hold` (**Galaxy extension**) | optional | `manageProductOrder` |
| `unholdProductOrder` | `POST /productOrder/{id}/unhold` (**Galaxy extension**) | optional | `manageProductOrder` |
| `createProductOrderItemRelationship` | `POST /productOrder/{id}/productOrderItemRelationship` (**Galaxy extension path**) | **required** | `manageProductOrder` |
| `listProductOrderItemRelationship` | `GET /productOrder/{id}/productOrderItemRelationship` (filter `productOrderItemId`, matches from either side) | n/a (read) | auth-only |
| `createCancelProductOrder` | `POST /cancelProductOrder` → `201` + `Location` + `X-ProductOrderState` | **required** | `manageProductOrder` |
| `getCancelProductOrder` | `GET /cancelProductOrder/{id}` (includes the `pastPonrReport`) | n/a (read) | auth-only |

**Resource-shape decisions (resolves HLD Open Question 1 — verified against
the published TMF622 v5.0.0 OAS, `tmforum-apis/TMF622_ProductOrder`):**

- **`cancelProductOrder` is a resource, not an action on the order** —
  TMF622 v5 publishes `POST /cancelProductOrder` (`createCancelProductOrder`,
  required field `productOrder`) and `GET /cancelProductOrder/{id}`. The CPQ
  simulator is the live client and appends exactly these paths to its
  `targetUrl`, so the contract follows the published shape. The HLD's Flow 3
  sequence diagram drew `POST /productOrder/{id}/cancelProductOrder` as an
  illustration; the binding shape is the published resource (no spec change —
  the spec only requires the observable cancellation flow).
- **Revision reference field:** `orderRelationship[]` with
  `relationshipType: "supplements"` (TMF622 v5 `OrderRelationship {id,
  relationshipType}`) on the create payload — the field the CPQ simulator's
  `revision` scenario already sends. Only `supplements` is accepted at create
  (any other type → 400); the original order's read synthesizes the reverse
  `supplementedBy` entries, so the relationship is retrievable from both
  orders (spec requirement).
- **Item-relationship resource path:** TMF622 v5 publishes **no standalone**
  item-relationship resource — it models `OrderItemRelationship {id,
  relationshipType}` entries nested on order items (`productOrderItem[].
  productOrderItemRelationship[]`, `id` = the related item's id, "must be in
  the same order"; type enum `ProductOrderItemRelationshipType`). The
  contract supports both: (a) declaration at order creation (pure TMF622 v5),
  and (b) a standalone sub-resource `POST|GET
  /productOrder/{id}/productOrderItemRelationship` (a **Galaxy extension
  path** — marked in the contract) whose resource shape follows
  `OrderItemRelationship` but names both sides explicitly, because a
  standalone resource must identify the order context (item ids are unique
  only within an order). The spec's "created … 201 with a relationship
  resource carrying `id`/`href`/`@type`, readable from both items" is
  satisfied by (b): the list operation's `productOrderItemId` filter matches
  from either side. TMF679 stays out of scope (m-0251).
- **Status-report endpoint (resolves HLD Open Question 2):**
  `POST /productOrder/{id}/fulfillmentStatusReport` (Galaxy extension, D6).
  Payload `{signal, pastPONR?, pastPonrDetails?}`, closed; the signal enum
  and its state mapping are in §3.2. `pastPONR` is an orthogonal fact
  (requires an active cancellation; attached to the cancellation record,
  never a silent `cancelled`).
- **Hold/unhold shape:** two dedicated Galaxy-extension actions
  `POST /productOrder/{id}/hold` / `.../unhold` (the spec's "a hold is
  requested" / "the hold is released" are commands, not patches — `state` is
  not patchable). No request body.
- **`fields=` allow-lists:** every attribute of the `ProductOrder` schema
  (including nested `productOrderItem`, `place`, `relatedParty`,
  `orderRelationship` members) and of `ProductOrderItemRelationship`; an
  unknown attribute → 400.
- **State enum:** Galaxy's 11 states (`pending`, `held`, `acknowledged`,
  `inProgress`, `assessingCancellation`, `pendingCancellation`, `partial`,
  `completed`, `failed`, `rejected`, `cancelled`). The published TMF622 v5
  `ProductOrderStateType` additionally lists `draft` and
  `inProgress.accepted`; Galaxy does not use them — orders are always
  accepted in `acknowledged` (TMF622 v5 `InitialProductOrderStateType`
  defaults to `acknowledged`). Recorded in the contract.
- **Create payload is closed** (`additionalProperties: false`) against
  `{externalId, description, category, priority, requestedStartDate,
  requestedCompletionDate, productOrderItem, place, relatedParty,
  billingAccount, orderRelationship}` plus the optional identity field
  `@type` (the simulator sends it): `state`, `id`, `href`, `creationDate` and
  any other key → 400 naming the key. The PATCH payload is closed against
  the patchable allowlist `{description, category, priority,
  requestedStartDate, requestedCompletionDate, place, relatedParty,
  billingAccount}`.
- **Header constraints (the m-0139 lesson):** no `maxLength` is declared on
  `X-Correlation-Id` or `Idempotency-Key` — the delivered
  `resolve_correlation_id` **substitutes** (never rejects) a malformed
  correlation id, and the idempotency gateway hashes the key (no bound). The
  descriptions state the substitution/tolerance behaviour, so Schemathesis
  ST201 does not fire.
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the
  TMF API version is carried by the base path (`/v5`), per the delivered
  contract convention. Breaking changes require a new OpenSpec change and a
  base-path version bump.

**Event contract:** four order-scoped event types (§7). All four carry the
`orderid` and `correlationid` extensions (hub ruling m-0025 — the TMF event
name contains `Order`), `subject` = the **order** id (including the two
cancellation events — they are order-scoped), `data.eventId` == envelope
`id`. `ProductOrderCreateEvent` carries the **full** accepted `ProductOrder`
resource (so change 5's service-ordering can decompose without a read-back
hop); `ProductOrderStateChangeEvent` carries `{id, state}`; the cancellation
events carry `{id, state, productOrder: {id}}`.

### 2. Data model

Six new tables in the shared DSQL cluster (Foundation stack), all owned by
`product-ordering`, all prefixed `product_order`. Migrations live in
`services/product-ordering/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/product-ordering/outbox/`,
applied by the stack's migration custom resource (§8) with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait).

**`product_order`** — one row per order. `state` is a typed column (the
collection filter) with a text + CHECK enum (DSQL has no `CREATE TYPE`);
`external_id` carries the **cross-entry natural-key guard** (D3); the full
TMF resource payload is kept as opaque `jsonb` (never filtered on — DSQL rule
5); **no TTL, no expiry column anywhere** — the 12-month rule is structural
(D5):

```sql
CREATE TABLE product_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id               text,
  state                     text NOT NULL DEFAULT 'acknowledged',
  category                  text,
  description               text,
  priority                  text,
  requested_start_date      timestamptz,
  requested_completion_date timestamptz,
  order_payload             jsonb NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_external_id UNIQUE (external_id),
  CONSTRAINT ck_product_order_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);
```

`external_id` is nullable (a create without `externalId` has no natural key —
dedupe then rests on the `Idempotency-Key` alone); `UNIQUE` allows multiple
NULLs, so keyless orders never collide. Typed columns exist for everything
filtered or sorted (`state`); the patchable scalars (`category`,
`requested_*_date`) are typed because they are returned on reads and cheap to
promote; the rest of the resource (items, places, parties, billing account,
external identifiers) lives in `order_payload` — items get their own table
because they are validated, joined and relationship-targeted (§2 items).

**`product_order_item`** — typed columns for the spec reference (validation +
usage registration); the item payload is opaque `jsonb`:

```sql
CREATE TABLE product_order_item (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                      uuid NOT NULL REFERENCES product_order(id),
  item_key                      text NOT NULL,
  action                        text NOT NULL,
  quantity                      integer,
  product_specification_id      text NOT NULL,
  product_specification_version text,
  item_payload                  jsonb NOT NULL,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_item_key UNIQUE (order_id, item_key),
  CONSTRAINT ck_product_order_item_action
    CHECK (action IN ('add', 'modify', 'delete', 'noChange'))
);
```

`item_key` is the caller-supplied item `id` (unique within the order — the
handle item relationships and the spec's "naming the offending item" errors
use). `product_specification_id` is **text, not a foreign key**: it references
another component's resource (the catalog's version id), validated over REST
at acceptance (D4) — no cross-component schema coupling.

**`product_order_item_relationship`** — one row per relationship; the
same-order constraint is enforced in the domain layer (D9 — both items must
belong to `order_id`):

```sql
CREATE TABLE product_order_item_relationship (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id          uuid NOT NULL REFERENCES product_order(id),
  item_id           uuid NOT NULL REFERENCES product_order_item(id),
  related_item_id   uuid NOT NULL REFERENCES product_order_item(id),
  relationship_type text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_item_rel
    UNIQUE (order_id, item_id, related_item_id, relationship_type),
  CONSTRAINT ck_product_order_item_rel_self CHECK (item_id <> related_item_id)
);
```

`relationship_type` is free text bounded by the contract enum
(`ProductOrderItemRelationshipType`) — validated at the boundary, not in SQL
(the published enum is "informative … implementation free to use distinct",
TMF622 v5).

**`product_order_revision`** — the original↔revision link (D8):

```sql
CREATE TABLE product_order_revision (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  original_order_id  uuid NOT NULL REFERENCES product_order(id),
  revision_order_id  uuid NOT NULL REFERENCES product_order(id),
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_order_revision
    UNIQUE (original_order_id, revision_order_id)
);
```

The unique constraint's leading column serves the original→revisions lookup;
an async index on `revision_order_id` serves the reverse (the revision's own
read).

**`product_order_cancellation`** — the cancellation record (D7). `state` uses
the TMF622 v5 `TaskStateType` subset this component produces:

```sql
CREATE TABLE product_order_cancellation (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                      uuid NOT NULL REFERENCES product_order(id),
  state                         text NOT NULL DEFAULT 'acknowledged',
  cancellation_reason           text,
  requested_cancellation_date   timestamptz,
  ponr_report                   jsonb,
  effective_cancellation_date   timestamptz,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  updated_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_product_order_cancellation_state
    CHECK (state IN ('acknowledged', 'inProgress', 'done'))
);
```

`ponr_report` holds the attached PONR fact
(`{pastPONR, reportedBy?, details?, reportedAt}`) — opaque, never filtered on.
**One active cancellation per order** is enforced in the domain layer (an
existing row with `state IN ('acknowledged','inProgress')` → 409), not by a
partial unique index (DSQL does not document partial-index support).

**`product_ordering_outbox`** — py-common `OUTBOX_DDL` with the table renamed
(the m-0027/D9 resolution; a parity unit test proves the statement-for-
statement derivation, exactly as `product_catalog_outbox` does):

```sql
CREATE TABLE IF NOT EXISTS product_ordering_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC product_ordering_outbox_published_at_idx
  ON product_ordering_outbox (published_at);
```

**Async indexes** (one file each, `CREATE INDEX ASYNC` per DSQL rule 6):

- `product_order(state)` — the collection filter;
- `product_order(created_at)` — newest-first stable paging;
- `product_order_item(order_id)` — child load on read;
- `product_order_item_relationship(order_id)` — the list operation;
- `product_order_item_relationship(related_item_id)` — the "readable from
  both items" filter (the `uq_…` index covers `item_id` as leading column);
- `product_order_revision(revision_order_id)` — the reverse lookup;
- `product_order_cancellation(order_id)` — the active-cancellation check.

**DynamoDB:** no new tables. Idempotency uses the shared `galaxy-idempotency`
table (Foundation), principal-scoped keys via the delivered
`IdempotencyGateway`. No callback-correlation table exists — this component
has no inbound callbacks (status reports are synchronous REST commands, D6).

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `product_order` row (report vs cancel vs patch vs hold) | concurrent state-changing commands on one order | whole-transaction retry, `galaxy_common.db.transaction` (5 attempts, jittered backoff). The order is **re-loaded inside the transaction** and the transition re-validated against the **fresh** state on every attempt, so a lost race becomes a clean 409, never a double event. Exhaustion → `OccExhaustedError` → TMF 503 |
| Order creation (`external_id` INSERT) | concurrent duplicates over both entries | `UNIQUE(external_id)` is the guard: one INSERT wins; the loser gets `UniqueViolation` → **non-retryable** by design — load the original order and return the original result (201-shaped). A failed command does **not** consume its `Idempotency-Key` (delivered gateway behavior), so the 503-then-retry scenario holds |
| `product_order_cancellation` (confirm vs new cancel) | confirmation arriving while a second cancel is attempted | the active-cancellation check re-reads inside the transaction; the second cancel gets 409 `StateConflict` |
| `product_ordering_outbox` | publisher vs sweeper marking `published_at` | conditional `UPDATE … WHERE id = %s AND published_at IS NULL` — no OCC conflict by construction; double-publish is effect-free (consumers dedupe on `eventId`) |
| Idempotency records | concurrent duplicate commands | Powertools conditional writes + the gateway's bounded wait (`CommandInProgress` → 503) |

### 3. Domain model

Pure modules (`domain.py`) — no I/O, fully unit-testable.

**3.1 Order state machine.** One `ALLOWED_TRANSITIONS` map over the full
state set; every state mutation goes through it (D5); disallowed → TMF 409
`StateConflict`, state unchanged, **no event**:

```python
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    # TMF622 v5 ProductOrderStateType (Galaxy subset). Final states have no
    # outgoing transitions; no aging/TTL/expiry exists anywhere (D5).
    "pending":               {"acknowledged", "rejected", "cancelled",
                              "inProgress"},
    "held":                  {"inProgress", "assessingCancellation",
                              "pendingCancellation"},
    "acknowledged":          {"inProgress", "pending", "held", "rejected",
                              "cancelled"},
    "inProgress":            {"completed", "failed", "partial", "held",
                              "pending", "rejected", "assessingCancellation",
                              "pendingCancellation"},
    "assessingCancellation": {"pendingCancellation", "cancelled"},
    "pendingCancellation":   {"cancelled", "assessingCancellation"},
    "partial":               set(),   # final
    "completed":             set(),   # final
    "failed":                set(),   # final
    "rejected":              set(),   # final
    "cancelled":             set(),   # final
}
```

Rationale for the non-obvious edges: `acknowledged → cancelled` is direct —
the spec's "cancellation of an order with no fulfillment work completes
immediately" (no detour through `pendingCancellation` when no work exists);
`held` keeps its outgoing cancellation edges because a held order can still
be cancelled (the hold freezes *reports*, not cancellation); `pending` is
reachable via `informationRequired` and leaves via `informationProvided`
(→ `inProgress`), `acknowledged` or `rejected`. `pending` and `held` are
never initial states — acceptance always yields `acknowledged`.

Three edges complete the map relative to §3.2 and the contract's signal
table (board m-0285): `pending → inProgress` (`informationProvided`),
`inProgress → rejected` (`orderRejected`) and
`pendingCancellation → assessingCancellation` (`workMustStop` — the
contract's cancel description requires it: when downstream reports that
fulfillment work must first be stopped, the order moves to
`assessingCancellation`). The §3.1 map is the superset guard: every signal
target in §3.2 must appear in it, or the signal is unreachable.

**3.2 Status-signal → state mapping** (the status report's contract, D6):

```python
SIGNAL_TRANSITIONS: dict[str, tuple[str, ...]] = {
    # signal: allowed source states -> target (validated against
    # ALLOWED_TRANSITIONS as well; a report whose mapped transition is not
    # allowed -> 409)
    "firstActivity":        (("acknowledged",), "inProgress"),
    "workComplete":         (("inProgress",), "completed"),
    "workFailed":           (("inProgress",), "failed"),
    "workPartial":          (("inProgress",), "partial"),
    "informationRequired":  (("acknowledged", "inProgress"), "pending"),
    "informationProvided":  (("pending",), "inProgress"),
    "orderRejected":        (("acknowledged", "inProgress"), "rejected"),
    "workMustStop":         (("pendingCancellation",), "assessingCancellation"),
    "assessmentComplete":   (("assessingCancellation",), "pendingCancellation"),
    "cancellationConfirmed": (("pendingCancellation",), "cancelled"),
}
```

Rules around the mapping:

- A report whose source state is not in the signal's allowed set — including
  **any state-changing report while `held`** (no signal lists `held`) — is a
  409; the order is unchanged and no event is published.
- `pastPONR` is **orthogonal** to the signal: when `true`, an active
  cancellation record must exist (else 409) and the fact is attached to it
  (`ponr_report` column). A `cancellationConfirmed` signal carrying
  `pastPONR: true` does **not** transition the order — it stays
  `pendingCancellation` and the fact is reported for follow-on handling
  (change 6 decides); any other signal with `pastPONR: true` transitions
  normally **and** attaches the fact.
- `cancellationConfirmed` additionally moves the cancellation record to
  `done` (+ `effective_cancellation_date`) and publishes a
  `CancelProductOrderStateChangeEvent` alongside the order's
  `ProductOrderStateChangeEvent`.

**3.3 Cancellation-state mapping** (D7 — the cancel command and the record's
task state):

| Order state at request | Order transition | Cancellation record | Events (same transaction) |
|---|---|---|---|
| `acknowledged` | → `cancelled` immediately | INSERT `acknowledged` → UPDATE `done` (+ effective date) | `CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent` (`done`), `ProductOrderStateChangeEvent` |
| `inProgress` | → `pendingCancellation` | INSERT `acknowledged` → UPDATE `inProgress` | same three, record state `inProgress` |
| final state | rejected — 409 | none | none |
| active cancellation exists | rejected — 409 | none | none |

The record's task state follows the order: `acknowledged` (accepted, order
not yet in a cancellation state — only within the immediate-cancel
transaction), `inProgress` (order in `assessingCancellation` /
`pendingCancellation`), `done` (order `cancelled`). The published
`TaskStateType` values `rejected`, `cancelled`, `terminatedWithError` are not
produced by this component (recorded in the contract). The order's own state
change always additionally publishes its `ProductOrderStateChangeEvent`
(the spec: *every* state change publishes exactly one).

**3.4 Acceptance algorithm** (the shared idempotent handler, D1/D3):

1. **Boundary validation** (Pydantic v2, closed models): the create payload
   (§1) — an invalid payload is a 400 naming the offending field; nothing
   stored.
2. **Natural key extraction:** `external_id` = the `id` of the
   `externalId[]` entry whose `externalIdentifierType` is `ProductOrder`,
   else the first entry's `id`; absent → `None` (keyless orders dedupe on the
   `Idempotency-Key` alone — **sync entry only**). On the async entry the
   `externalId` message attribute is **required** and authoritative: absent →
   permanent 400-class rejection (logged + acked — retrying cannot help, and
   a keyless async order has no dedupe on redelivery, TM-PO-02); present but
   disagreeing with the body → 400 (mismatch rule). Every accepted async
   order therefore carries a natural key, so `UNIQUE(external_id)` is the
   complete redelivery guard on that path.
3. **Revision guard** (when `orderRelationship` carries `supplements`): load
   the original order — unknown → 404; **final state → 409**, nothing stored.
4. **Catalog validation** (§4) — all items, **before any write**
   (all-or-nothing): unknown/non-active version, version-string mismatch or
   characteristic-constraint violation → 400 naming the item and reason;
   catalog unreachable/5xx → 503 `CatalogUnavailable`, nothing stored.
5. **Transaction** (`galaxy_common.db.transaction`, OCC retry §2):
   - INSERT `product_order` (state `acknowledged`, `order_payload` = the
     accepted resource as returned);
   - `UniqueViolation` on `external_id` → **rollback, load the original
     order, return the original result (201-shaped)** — no second order, no
     second event (the outbox row rolled back with the transaction);
   - INSERT items (with `item_key` uniqueness per order — a duplicate → 400);
   - INSERT item relationships declared at creation — each entry's `id` must
     reference an item **of the same order** (else 400, nothing stored);
   - INSERT `product_spec_usage` rows — **one per distinct referenced
     version** (`consumer_component = 'product-ordering'`,
     `external_ref` = the new order id; D10/ADR-0009 — same transaction,
     seam columns only, never read or deleted);
   - INSERT `product_order_revision` when a revision;
   - `OutboxWriter(table="product_ordering_outbox").write(...)` —
     `ProductOrderCreateEvent` with the full order resource (§7).
6. **After commit:** `HubPublisher.publish` (failure absorbed — log +
   `PublishFailures` metric; the sweeper recovers).
7. **Response:** 201 + `Location` + the order resource.

The sync entry wraps steps 1–7 in the delivered `IdempotencyGateway`
(principal-scoped key; hit → replay the original result; failed command does
not consume the key). The async entry skips the gateway (no caller principal
on the channel — the queue is the authorization boundary) and relies on the
`UNIQUE(external_id)` guard; a redelivered message re-runs the handler and
resolves to the original result by construction.

**3.5 Async error-classification predicate** (D2 — the ack/retry decision):

```python
PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 409})

def is_permanent(exc: BaseException) -> bool:
    """True when retrying cannot help: the consumer logs and acks.
    Everything else (503 catalog/policy/OCC, unexpected 500) is transient:
    raise -> SQS redelivery -> DLQ after maxReceiveCount 5."""
    return isinstance(exc, TmfApiError) and exc.status in PERMANENT_STATUSES
```

The classification lives on the domain error (the TMF error carries its
status), is covered by unit tests, and the DLQ + change-9 redrive is the
safety net either way (HLD Risks). The unit tests cover the async attribute
rules as classification cases (TM-PO-02): a message **missing the
`externalId` attribute** and a message whose attribute/body `externalId`
**mismatch** are both permanent (400-class → logged + acked, never
redelivered), while 503 catalog/OCC and unexpected 500 are transient (raise
→ redelivery → DLQ).

### 4. Catalog client

`catalog_client.py` — the D4/ADR-0009 read path:

- **Transport:** `GET {GALAXY_CATALOG_API_URL}/productSpecification/{id}`
  with a Bearer token from the component's dedicated M2M identity (the same
  `m2m.py` token provider used for hub publishing — one client, two
  audiences: the hub's `GALAXY_AUTH_AUDIENCE` includes it, and the
  ProductCatalog stack's audience gains it additively). Catalog reads are
  auth-only — no Cedar call either side.
- **Cache:** a plain per-warm-environment TTL dict keyed by the referenced
  **version id** (resolves HLD Open Question 3 — keyed by version id, not
  family): `{version_id: (fetched_at, resource)}`, TTL **60 s** (a build
  detail; active versions are immutable in place, so the only staleness risk
  is a version activated within the last 60 s — an order arriving in that
  window gets a 400 and retries, which is acceptable at showcase scale and
  bounded by the TTL). **Negative results are never cached** — a failure must
  not stick.
- **Timeouts and retries:** connect 2 s / read 5 s per GET; **no retries in
  the request path** (retry ownership is layered, AGENTS.md §2.4 — the sender
  retries with the same key on the sync entry, SQS redelivery covers the
  async entry; an in-path retry would double the p95 for no gain when the
  catalog is down).
- **503 mapping:** connection error, timeout, 5xx, or an unexpected status
  (including 401/403 — our own token misconfiguration, treated as
  unavailable) → `TmfApiError(503, reason="CatalogUnavailable")`; **nothing
  is stored** (validation runs before the transaction, §3.4 step 4). A
  catalog **404** is *not* an outage: it means the referenced version does
  not exist → 400 `InvalidInput` naming the item and version (the spec
  scenario).
- **Validation rules per item** (against the fetched version):
  - version exists (else 400 "does not exist in the published catalog");
  - `lifecycleStatus == "active"` (else 400 naming the version's state);
  - the reference's `version` string, when present, equals the fetched
    version's `version` number (else 400 — "at a version that does not
    exist");
  - characteristics satisfy the version's typed definitions: `required`
    present, `valueType` match, cardinality `min ≤ count ≤ max`, value in
    `allowedValues` when set, `minValue ≤ value ≤ maxValue` when set — each
    violation → 400 naming the item and characteristic.

### 5. Handlers

**Module layout** (`services/product-ordering`, Python 3.13, `uv` workspace
member on `galaxy_common`):

```text
services/product-ordering/
  pyproject.toml
  README.md
  src/product_ordering/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher, catalog client
    router.py          # path dispatch → per-route tmf_handlers
    accept.py          # the shared idempotent accept module (sync + async)
    orders.py          # list/get/patch handlers
    cancellation.py    # cancel + get handlers
    reports.py         # status-report, hold, unhold handlers
    relationships.py   # item-relationship handlers
    domain.py          # state machine, signal mapping, validation rules (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    catalog_client.py  # catalog reads (cache, timeouts, 503 mapping)
    m2m.py             # dedicated M2M token provider (product-catalog pattern)
    consumer.py        # the SQS event-source entry (imports accept.py)
  migrations/          # 0001..0007 (six tables + async indexes)
  outbox/              # 0001..0002 (product_ordering_outbox + async index)
  tests/               # unit / contract / integration (see §12)
```

**Router dispatch** (`product_ordering.router.handler`, the Lambda entry
point wired by the stack): match the first path segment (`productOrder`,
`cancelProductOrder`), then method + remaining segments:

| Route | Handler | `tmf_handler` configuration |
|---|---|---|
| `GET /productOrder` | `list` | `auth=AuthConfig(...)`, no idempotency gateway |
| `POST /productOrder` | `create` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET|PATCH /productOrder/{id}` | `item` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` (GETs bypass the gateway) |
| `POST /productOrder/{id}/fulfillmentStatusReport` | `report` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `POST /productOrder/{id}/hold` \| `.../unhold` | `hold` / `unhold` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` |
| `POST|GET /productOrder/{id}/productOrderItemRelationship` | `relationships` | `auth=AuthConfig(...)`, POST `IdempotencySpec(required=True)` |
| `POST /cancelProductOrder` | `cancel` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET /cancelProductOrder/{id}` | `cancel_item` | `auth=AuthConfig(...)`, no gateway |
| anything else | TMF-shaped 404 (the router's, like `product_catalog.router`) | — |

`AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = PKCE web client +
the CPQ simulator's M2M client id (`GALAXY_AUTH_AUDIENCE`, comma-separated),
`jwks_url` = `GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so
401s keep the TMF `Error` body (D1/D12).

**Authorization (D12).** Every command handler calls the delivered
`galaxy_common.policy.authorize()` before any work:

```python
authorize(
    action="manageProductOrder",
    resource="ProductOrder",
    resource_id=<order id for item-level ops, cancellation id for cancel_item,
                None for create>,
    vp_client=deps.get_vp_client(),
    provider=deps.get_provider(),
)
```

Reads (list/get) make **no Cedar call** (auth-only — D12). Fail-closed
mapping is the delivered one: deny → 403 + `denied` audit entry; VP
unavailable → 503 `PolicyServiceUnavailable` + `failed` audit entry.

**Cedar policies** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store, created by this change's stack; `name/`-prefixed VP
names per the delivered ICA fix):

```cedar
// name/orderIntakeProductOrder — the CPQ simulator's M2M client is granted
// order intake by a policy pinning its client id (the publish-binding
// pattern — an external-system identity, deliberately NOT a user role).
// <ClientId> is interpolated by CDK from the ComponentIdentities SIMULATOR_REGISTRY
// output (deploy-time token), never a literal in source.
permit(principal == Client::<cpq-simulator client id token>,
       action == GalaxyIdentity::Action::"manageProductOrder",
       resource);
```

Admins are covered by the delivered `adminFullAccess` blanket permit (the
test harness's `galaxy-admin` token drives status reports and holds in
integration tests). Cross-kind confusion is default-denied: the command
policy names exactly one client principal; the publish binding pins the
publisher client to one source component. **Build verification with real
Cedar** (the m-0015 lesson): the CPQ simulator client is accepted; a user
without the action is denied 403; the publisher client claiming another
source component is rejected at the hub boundary.

**Request-boundary validation:** `X-Correlation-Id` uses the delivered
`resolve_correlation_id` (substitution, never rejection — no contract
`maxLength`, §1); every payload is validated at the Pydantic boundary
(closed models, `extra="forbid"`); SQL is parameterized only; no
caller-supplied URL is ever fetched (the only outbound calls are the fixed
catalog and hub URLs from stack config — no SSRF surface).

### 6. Async consumer

`consumer.py` — the SQS event-source entry (D2, the stub's proven topology):

- **Trigger:** SQS event source on `galaxy-dev-product-ordering-intake`
  (standard queue + DLQ, `maxReceiveCount` 5), batch size 10,
  **`ReportBatchItemFailures`** function response type — one bad message
  must not redeliver the whole batch.
- **Message contract** (exactly what the delivered simulator sends):
  `MessageBody` = the `ProductOrder` JSON (the `ProductOrderCreate` schema);
  `MessageAttributes` = `externalId` (**required**), `Idempotency-Key`,
  `X-Correlation-Id`. A malformed body or attribute, a **missing
  `externalId` attribute**, or an attribute/body `externalId` mismatch →
  permanent 400-class rejection (logged + acked — retrying cannot help).
  The required attribute is what makes redelivery safety universal on this
  path (TM-PO-02): every accepted async order carries a natural key, so a
  redelivered message always resolves to the original via
  `UNIQUE(external_id)` — a keyless async order would create a duplicate on
  redelivery, and the queue is the only async entry.
- **Auth:** the queue is the authorization boundary — IAM-only `SendMessage`
  from the CPQ simulator's execution role (§8); messages carry no caller
  token, so the consumer runs **no JWT/Cedar step** (the trust note is in the
  HLD Security section and flagged for the threat model). The message's
  `X-Correlation-Id` attribute seeds the request correlation id (validated
  with `resolve_correlation_id`).
- **Per-message processing:** the same `accept.py` module as the sync entry
  (§3.4) — no gateway (the `UNIQUE(external_id)` guard is the dedupe, and it
  is complete because the `externalId` attribute is required, §3.4 step 2),
  correlation id from the attribute, principal recorded as the consumer's
  execution role in logs.
- **Ack/retry decision points:** after each message, classify per §3.5 —
  permanent (400/404/409-class) → log + ack (not reported as a batch
  failure); transient (503 catalog/policy/OCC, unexpected) → reported as a
  batch item failure → SQS redelivery → DLQ after 5 attempts, where the
  change-9 Studio redrive picks them up.
- **"Receives the result of the original order" for observability:** the
  consumer emits a structured log line per outcome —
  `outcome=accepted|duplicate-natural-key|rejected-permanent|failed-transient`
  with `order_id`, `external_id`, `correlation_id` and the attempt count —
  plus a `Powertools` metric (`IntakeOutcomes`, dimensions
  `outcome`/`entry=async`). The duplicate case logs the resolved original
  order id, which is how the spec's scenario is provable from logs even
  though the queue has no response channel (the simulator records the
  channel's acceptance; the original result is observable in the consumer's
  logs and metrics).

### 7. Event publication

**EventSpec / outbox / publish ordering** (`events.py`), per event:

| Event | `subject` / `orderid` | `data.event` body | Written when |
|---|---|---|---|
| `ProductOrderCreateEvent` | order id | `{"productOrder": <full accepted resource>}` | acceptance transaction (§3.4 step 5) |
| `ProductOrderStateChangeEvent` | order id | `{"productOrder": {"id", "state"}}` | every successful state change (progression, hold/unhold, cancellation states, terminal states) |
| `CancelProductOrderCreateEvent` | order id | `{"cancelProductOrder": {"id", "state": "acknowledged", "productOrder": {"id"}, "creationDate"}}` | cancellation acceptance transaction |
| `CancelProductOrderStateChangeEvent` | order id | `{"cancelProductOrder": {"id", "state", "productOrder": {"id"}}}` | every cancellation state change (incl. `done`) |

All four: `component="product-ordering"`, `order_id=<order id>` (the
`orderid` extension — required, m-0025), `correlation_id` = the acting
request's. Inside the **same `db.transaction`** as the state change:
`OutboxWriter(table="product_ordering_outbox").write(conn, spec,
correlation_id=...)` — `build_envelope` per the platform contract;
`assert_no_secrets` runs before the row is written; row `id` == envelope
`eventId`. **After commit:** `HubPublisher.publish(row.envelope)`; on success
a conditional `UPDATE product_ordering_outbox SET published_at = now() WHERE
id = %s AND published_at IS NULL`; on `HubPublishError` the handler logs +
records the `PublishFailures` metric and **moves on** — the response is
unaffected and the hub sweeper republishes (at-least-once; retry ownership is
layered, AGENTS.md §2.4). Rejected transitions never reach this code (the
409 path writes nothing). The immediate-cancel transaction writes **three**
outbox rows (create + cancellation state change + order state change) in one
transaction — exactly one event per effect, zero for rejected commands.

**Token provider** (`m2m.py`, the delivered product-catalog pattern,
parameterized): read the client secret from Secrets Manager
(`galaxy/dev/product-ordering/m2m-client-secret` — the SecretString IS the
secret), exchange at `GALAXY_AUTH_TOKEN_ENDPOINT` with `GALAXY_M2M_CLIENT_ID`
(client-credentials grant), cache the token 55 min per warm environment; the
secret value is never logged, cached or returned. The **same** token is used
for the catalog reads (§4) — one client, two audiences.

**Sweeper registry** (the only event-hub touch): the `Galaxy-dev-EventHub`
stack's sweeper function env `GALAXY_OUTBOX_TABLES` gains
`product_ordering_outbox` — additive config, regex-validated before
interpolation (D9/T-7 pattern). No sweeper code change.

### 8. CDK stack and deployment wiring

One new stack plus four additive entries. Deploy order (stack dependency):

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
           → CpqSimulator → ProductOrdering
```

(`CpqSimulator` precedes `ProductOrdering` only because the intake-queue
grant imports the simulator's API-function role ARN — its `ApiFunctionRoleArn`
output; the two stacks are otherwise independent.)

**Additive entries (exact config keys):**

| Stack | Key | Change |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | `PUBLISHER_REGISTRY` | += `{component: 'product-ordering', clientName: 'galaxy-dev-product-ordering-m2m', secretName: 'galaxy/dev/product-ordering/m2m-client-secret'}`; its client id folds into the hub audience automatically; the CPQ simulator's client id (already in `SIMULATOR_REGISTRY`) is consumed by this change's audience + Cedar config |
| `Galaxy-dev-Identity` | `buildCedarSchema()` | += `GalaxyIdentity::Action::"manageProductOrder"` (the TM-SC-5 pattern) |
| `Galaxy-dev-EventHub` | sweeper env `GALAXY_OUTBOX_TABLES` | += `product_ordering_outbox` |
| `Galaxy-dev-ProductCatalog` | `GALAXY_AUTH_AUDIENCE` | += the product-ordering M2M client id (from ComponentIdentities) so catalog reads pass audience validation (D4/ADR-0009) |

**`Galaxy-dev-ProductOrdering`** (new) — `infra/lib/product-ordering-stack.ts`.
Props from the existing stacks' outputs: `dsqlClusterEndpoint`,
`dsqlClusterArn`, `idempotencyTableName`, `policyStoreId`, `policyStoreArn`,
`userPoolId`, `userPoolArn`, `webClientClientId`, `hubPublishUrl` (EventHub),
`catalogApiUrl` (ProductCatalog), `authTokenEndpoint` (Identity),
`m2mClientId` + `cpqSimulatorClientId` (ComponentIdentities),
`cpqSimulatorApiFunctionRoleArn` (CpqSimulator).

| Construct | Notes |
|---|---|
| `ProductOrderingApiFunction` | `GalaxyPythonFunction` (entry `services/product-ordering`, handler `product_ordering.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (PKCE + the CPQ simulator client id), `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_CATALOG_API_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`. `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `ProductOrderingConsumerFunction` | `GalaxyPythonFunction` (handler `product_ordering.consumer.handler`), same env **minus only the JWT/Cedar/idempotency vars** (`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`) — it **retains** `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL` and `GALAXY_CATALOG_API_URL`, because the shared accept module reads the M2M secret from Secrets Manager for catalog validation and post-commit hub publish on the queue path too (TM-PO-01); no JWT/Cedar step on the queue path (§6); SQS event source on the intake queue, `ReportBatchItemFailures`, batch size 10 |
| `IntakeQueue` + `IntakeDlq` | standard SQS queue `galaxy-dev-product-ordering-intake` + DLQ, `maxReceiveCount` 5 (AGENTS.md §2.4); queue policy: `SendMessage` only from the imported CPQ simulator role (`iam.Role.fromRoleArn(props.cpqSimulatorApiFunctionRoleArn)` + `queue.grantSendMessages(...)` — the stub's T-5 pattern, never a wildcard); ESM: the consumer role gets `ReceiveMessage`/`DeleteMessage` on the queue + DLQ only |
| `ProductOrderingApi` | `GalaxyHttpApi` (`galaxy-dev-product-ordering`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /tmf-api/productOrderingManagement/v5/<proxy+>` → the API function, default stage throttle (rate 100 / burst 50) |
| `MigrationFunction` + `Custom::GalaxyProductOrderingMigrations` | byte-identical bundled copies of `services/product-ordering/migrations/` + `outbox/` (parity unit test); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger |
| `CfnPolicy` ×2 | `name/orderIntakeProductOrder` and `name/productOrderingPublishBinding` (§5) in the existing policy store — CDK `CfnPolicy` constructs interpolating the **consumed** client-id tokens at deploy (the delivered publish-binding precedent) |
| Outputs | `ApiEndpoint`, `IntakeQueueUrl` (the simulator's async `channel.target`), `IntakeQueueArn` |

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN —
  ICA-12); `verifiedpermissions:IsAuthorized` (**policy-store ARN**, never a
  hand-built ARN string); `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/product-ordering/m2m-client-secret*`; DynamoDB **all
  five idempotency verbs** — `GetItem`, `PutItem`, `UpdateItem`,
  `ConditionCheckItem`, `DeleteItem` on the shared idempotency table (the
  m-0015 lesson — the grant list copied verbatim from the identity stack).
  No SQS.
- *Consumer function:* SQS `ReceiveMessage`/`DeleteMessage` on the intake
  queue + DLQ, plus `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/product-ordering/m2m-client-secret*` — the **same scope
  as the API function**, required because the shared accept module reads the
  M2M secret for catalog validation and post-commit hub publish on the queue
  path too (TM-PO-01). No DSQL-connect extras beyond the same cluster grants,
  no VP, no DynamoDB (no gateway on the queue path), no JWT verification.
- *Migration function:* `dsql:DbConnect` + `DbConnectAdmin` only.
- *CPQ simulator role (cross-stack):* `sqs:SendMessage` on the intake queue
  **only** (the scoped grant above).
- No IAM users, no roles for team members, no VPC anywhere.

**Smoke (deploy verification, per the Migration Plan):** unauthenticated
create → TMF 401; CPQ-simulator M2M `happy` → 201 `acknowledged` +
`ProductOrderCreateEvent` on the bus (listener with
`component=product-ordering`); duplicate `Idempotency-Key` → original result,
one order; async duplicate with the same `externalId` → no second order; item
citing a `draft` version → 400 naming the item; cancel an `acknowledged`
order → `cancelled` + cancellation events; catalog unavailable (simulated) →
503, then same-key retry → exactly one order; status report advancing
`acknowledged` → `inProgress` + one state-change event; redelivered report →
no change, no second event. The m-0015 lesson applies: at least one
**real-AWS** command check before the change is "done".

### 9. Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  the CPQ simulator's M2M client id;
- one fail-closed Cedar decision per command (`manageProductOrder`; the CPQ
  simulator client granted by a policy pinning its client id; admin via the
  delivered blanket permit); reads auth-only (no scoping dimension exists
  yet);
- **the async channel's trust note (flagged for the threat model):** the SQS
  queue is IAM-only — `SendMessage` from the CPQ simulator's execution role
  is the authorization boundary for the async entry; messages carry no caller
  token, so a principal with `sqs:SendMessage` on the queue can submit orders
  as any `externalId`. Accepted for the showcase (the queue policy is the
  control); recorded here for the security reviewer;
- the dedicated M2M publish client bound to `sourceComponent ==
  "product-ordering"` (ADR-0003); the same client reads the catalog (auth-only
  reads — no Cedar);
- the secret only in Secrets Manager
  (`galaxy/dev/product-ordering/m2m-client-secret`), written by the
  ComponentIdentities provisioner, read at run time by `m2m.py` — from **both**
  the API and the consumer function, each with `GetSecretValue` scoped to the
  secret path (§8); `assert_no_secrets` on every outbox envelope before the
  row is written;
- parameterized SQL only; closed Pydantic models at every boundary (mass
  assignment closed by the explicit allowlists — the contract's
  `additionalProperties: false` makes Schemathesis exercise it);
  `X-Correlation-Id` substitution (never echoed, never logged raw);
- no caller-supplied URL is ever fetched (the only outbound calls are the
  fixed catalog and hub URLs from stack config — no SSRF surface);
- no inbound callbacks (no callback authentication needed in this change);
- data classification: order payloads carry enterprise customer references
  (`relatedParty`, billing account refs) — business-confidential, not PII in
  the walking skeleton; logs stay redacted; event payloads carry the TMF
  resource shape only.

### 10. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + the CPQ simulator client id (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table (API function only) |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint |
| `GALAXY_CATALOG_API_URL` | this stack (ProductCatalog output) | catalog read base URL (fixed — no SSRF) |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher/catalog client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets: `galaxy/dev/product-ordering/m2m-client-secret` (Secrets Manager
only; no SSM parameters, no secret values in config, logs or responses).
Feature flags: none.

### 11. Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Cedar deny (no `manageProductOrder` on a command) | 403 | `403` / `Forbidden` + `denied` audit entry |
| VP unavailable / timeout on a command | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown order / cancellation id | 404 | `404` / `NotFound` |
| Invalid payload: missing required field, unsupported `action`, any key outside a closed payload's allowlist (incl. `state` on create — the message names the offending key), `null` in a merge-patch, unknown `fields=` attribute, unknown `signal`, duplicate `item_key`, `orderRelationship` type ≠ `supplements`, async message missing the `externalId` message attribute, async attribute/body `externalId` mismatch | 400 | `400` / `InvalidInput` — `message` names the offending field/item/characteristic; on the async entry both attribute cases are **permanent** (logged + acked, §3.5) |
| Command without `Idempotency-Key` (create, report, cancel, relationship) | 400 | `400` / `MissingIdempotencyKey` |
| Catalog validation: unknown version, non-active version, version-string mismatch, characteristic-constraint violation | 400 | `400` / `InvalidInput` — names the item and reason; **no order stored** |
| Item relationship referencing a non-existent (or other-order) item | 400 | `400` / `InvalidInput` — names the item |
| Invalid state transition (incl. from a final state, a report whose mapped transition is not allowed, any state-changing report while `held`, hold from a non-`inProgress` state, patch outside `acknowledged`/`inProgress`) | 409 | `409` / `StateConflict` — state unchanged, no event |
| Cancellation on a final-state order, or with an active cancellation | 409 | `409` / `StateConflict` |
| Revision referencing a final-state original | 409 | `409` / `StateConflict` — no revision created |
| `pastPONR` report without an active cancellation | 409 | `409` / `StateConflict` |
| Duplicate item relationship (same pair + type) | 409 | `409` / `AlreadyProcessed` |
| Catalog unreachable / 5xx / timeout / own-token error at acceptance | 503 | `503` / `CatalogUnavailable` — **nothing stored**, sender retries with the same key |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

Downstream-error mapping: the catalog is the only downstream dependency — its
404 maps to a 400 (the referenced version does not exist), everything else
unreachable maps to 503 `CatalogUnavailable`; the hub publish failure is
**not** an API error (absorbed post-commit, recovered by the sweeper, §7).

### 12. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — every `ALLOWED_TRANSITIONS` edge
  (incl. the four 12-month-irrelevant final-state guards and the
  `acknowledged → cancelled` immediate path), every `SIGNAL_TRANSITIONS`
  mapping and its 409 cases (incl. the held-report 409), the cancellation
  record mapping, the accept algorithm's ordering (validation before any
  write; unique-violation → original result), the natural-key extraction
  rule, the error-classification predicate (§3.5 — incl. the two async
  attribute cases as permanent rejections: missing `externalId` attribute and
  attribute/body mismatch, TM-PO-02), the catalog validation
  rules (each 400 rule with the offending item/characteristic named), the
  patch allowlist (unknown-key 400 in every state); `repository.py` SQL
  against the in-memory fake executor; router dispatch; the event-spec
  construction (subject/orderid/extensions per event type); the outbox DDL
  parity test.
- **Contract** (Schemathesis against
  `contracts/openapi/product-ordering.yaml`): a WSGI harness wrapping the
  router handler with fakes — fake connection provider, fake VP client
  (allow/deny/unavailable), fake catalog client (active/draft/unknown/503),
  moto for the DynamoDB idempotency table — the
  `tests/contract/identity_wsgi.py` pattern. Covers the 400/401/403/404/409/503
  response shapes, paging headers and `fields=` for every operation. The
  closed payloads (`additionalProperties: false`) are pinned by explicit
  tests; no header-parameter constraints to exclude (m-0139 lesson applied
  up front).
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows
  against the deployed stack with real Cognito tokens (`galaxy-admin` for
  the admin blanket permit; the CPQ simulator's M2M client for the intake
  grant; a non-intake caller for the 403 branch). **Seed data:** an active
  catalog version is created + activated through the product-catalog API in
  test setup, and the CPQ simulator's seeded template is pointed at it (the
  simulator's templates are data — `PUT /config` / re-seed, no simulator
  change; the template's `productSpecification.id` must be the seeded
  version's id). The catalog-unavailable leg uses a stack-config override in
  the test harness (point `GALAXY_CATALOG_API_URL` at an unreachable host for
  one run, or a fault-injection test double) — the 503-then-retry scenario.
  Teardown deletes seeded orders via admin DSQL access.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the
  event-hub API) with query `eventType=ProductOrderStateChangeEvent` (and
  `component=product-ordering` per the m-0082 caveat), transition
  `acknowledged → inProgress` with a known `X-Correlation-Id`, then poll the
  listener's delivery queue: exactly one envelope with `subject` = the order
  id, `correlationid` = the request's, `orderid` = the order id,
  `data.event.productOrder.state = "inProgress"`. **Depends on the EventHub
  redeploy** (m-0044/m-0045/m-0046 fixes — Migration Plan step 0); until
  then the component's own legs (outbox row written in the same transaction,
  publish attempted, sweeper recovery) are provable and the listener leg is
  marked blocked-on-redeploy, never silently skipped.
- **Traceability plan** (every one of the 36 spec-delta scenarios maps to at
  least one automated test; the matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| Sync submission creates the order | integration (simulator `happy` → 201 `acknowledged`, retrievable) + unit (accept algorithm) |
| Async same-natural-key returns original | integration (async channel with the same `externalId`) + unit (unique-violation path) |
| Concurrent duplicates execute once | integration (parallel sync + async submissions) + unit |
| Sync re-submission same key | integration (duplicate `Idempotency-Key`) + contract (gateway replay shape) |
| Unknown catalog version rejected | unit (catalog client 404 → 400) + integration (invalid-payload scenario) |
| Invalid characteristic rejects whole order | unit (each constraint rule) + integration |
| Non-active version rejected | unit + integration (draft version cited) |
| Progression to inProgress | unit (signal map) + integration (status report + event leg) |
| Transition from final state rejected | unit (map edges) + contract (409 shape) |
| Order open > 12 months stays valid | **structural test:** no TTL/expiry column in any migration (schema assertion) + integration (an order seeded with `created_at` > 12 months ago reads back with its state, no expiry/error) |
| Held order frozen until resumed | unit (held edges, report 409) + integration (hold → report 409 → unhold) |
| Cancel in-flight order | integration (cancel → `pendingCancellation` → confirm → `cancelled` + events) |
| Cancel completed order rejected | unit + integration (409, state unchanged) |
| Immediate cancel (no work) | integration (acknowledged → `cancelled` + both cancellation events) |
| Cancellation waits for confirmation | integration (pendingCancellation persists until confirm) |
| Work past PONR reported, not dropped | unit (fact attach, no transition) + integration (GET cancellation shows `pastPonrReport`, order stays `pendingCancellation`) |
| Revise in-progress order | integration (revision accepted, relationship from both orders) |
| Revise completed order rejected | unit + integration (409, no revision) |
| Invalid revision rejected like an order | integration (draft version cited → 400) |
| State change publishes exactly one event | event leg (exactly one envelope, subject/extensions) |
| Acceptance publishes create event | event leg (`ProductOrderCreateEvent`, either entry) |
| Registered listener receives the event | event leg (blocked-on-redeploy caveat above) |
| Collection paginated with totals | contract (headers) + integration |
| Collection filterable by state | contract + integration |
| Read by id / unknown 404 | contract + integration |
| Merge-patch updates patchable field | integration (date change, others unchanged) |
| Patch final-state order rejected | unit + integration (409, unchanged) |
| Create and read item relationship | integration (201 + readable from both items) |
| Relationship to missing item rejected | unit + integration (400, nothing stored) |
| Unauthenticated submission rejected | contract (401 shape) + integration |
| Caller without intake authorization forbidden | integration (non-intake caller → 403) |
| Authorized machine caller accepted | integration (simulator M2M → 201) |
| Catalog unavailable fails cleanly + retry | integration (503, nothing stored; same-key retry → exactly one order) |
| First activity advances to inProgress | unit + integration |
| Report for unknown order rejected | contract (404) + integration |
| Redelivered report changes nothing | integration (same key → original result, no second event) |

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — product-ordering is plain event-driven Lambdas (no
  durable executions, no callbacks, no PONR/jeopardy/rollover concerns; those
  are orchestration's, change 6). The 1-year rollover guard is a plan-item
  concern and is deliberately **absent** here: no component computes order
  age (D5 — the 12-month rule is structural). The seam: the status-report
  endpoint is what change 6's coordinator will call to drive progression.
- **MCP/agents:** none (proposal scope). The seam:
  `contracts/openapi/product-ordering.yaml` is kept strictly
  TMF622/TMF630-conformant (Galaxy extensions clearly marked) so it doubles
  as the future AgentCore Gateway tool surface for the `order-intake` agent
  without rework.
- **UI:** none (Studio ops cockpit and Project Portal status views are
  change 9). The seam: the contract is the generated-client source for
  `packages/api-clients`, and the four events are the feed change 9's
  projections will consume.

### Resolved HLD open questions

1. **Exact TMF622 v5 contract shape** — resolved in §1 and the contract
   file: `cancelProductOrder` is the published resource
   (`POST /cancelProductOrder`, required `productOrder`); the revision
   reference field is `orderRelationship[].relationshipType: "supplements"`;
   item relationships are TMF622 v5 `OrderItemRelationship` entries (nested
   at creation + a marked Galaxy-extension standalone sub-resource); the
   `fields=` allow-lists are the full resource attributes. Verified against
   the published TMF622 v5.0.0 OAS. Does not change the specs.
2. **Status-report payload and hold/unhold shape** — resolved: the signal
   enum and `pastPONR` fact (§3.2), and two dedicated hold/unhold actions
   (§1). The spec only requires the resulting observable states and events.
3. **Catalog-read cache** — resolved: a plain per-warm-environment TTL dict
   keyed by version id, TTL 60 s, negative results never cached (§4).