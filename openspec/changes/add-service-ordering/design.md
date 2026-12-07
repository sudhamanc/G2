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
  `IdempotencyGateway`, fail-closed `authorize`), `services/event-hub` (TMF688
  hub, hub-boundary publish endpoint — ADR-0001, the only write path to the
  `galaxy-events` bus — per-registration delivery — ADR-0002, the scheduled
  outbox sweeper and the `GALAXY_OUTBOX_TABLES` registry),
  `services/identity-access` (Cognito pool + Verified Permissions store + the
  handler-side JWT and Cedar patterns), and the delivered
  `Galaxy-dev-ComponentIdentities` registry stack (ADR-0003/0004: per-component
  M2M publisher identities, get-or-create provisioner).
- **Delivered product-ordering (change 4, the upstream trigger source):**
  accepts TMF622 orders over sync REST + async SQS with one idempotent handler;
  publishes `ProductOrderCreateEvent` on acceptance of **both** originals and
  revisions (a revision is a new ProductOrder carrying an `orderRelationship`
  with `relationshipType: "supplements"`, retrievable from both orders) and
  `CancelProductOrderCreateEvent` / `CancelProductOrderStateChangeEvent` on
  cancellation; its reads are auth-only (no Cedar call) and its
  `GALAXY_AUTH_AUDIENCE` is extensible additively (the ADR-0009 pattern).
- **Delivered service-catalog (change 2, the rule source):** the single
  `active` decomposition rule version per product specification version, the
  deterministic read-style endpoint `POST /decompositionEvaluation` (input:
  `productSpecificationVersionId` + `characteristics` + ordered `sites`;
  outcome `MATCHED` / `NO_APPLICABLE_RULE` / `NO_ACTIVE_RULE`; ordered results
  with `multiplicity` perItem/perSite, `siteId`, mapped characteristics and the
  rule version stamped), and the `fulfillable` flag on service specifications
  ("so the ordering chain can flag it" — this change is that chain). Reads and
  evaluation are auth-only.
- **Decided architecture:** AGENTS.md §2 (component map, TMF641 for
  service-ordering, §2.2 rules 3/4/7 — plan items are change 6, status from
  event-fed projections), §2.4 (bus, per-consumer SQS + DLQ `maxReceiveCount`
  5, layered retry ownership, `orderid` extension on order-scoped events), §5
  (Python 3.13, API Gateway HTTP API + Lambda, Aurora DSQL, Cognito + Verified
  Permissions) and §7 (us-east-2 only, no VPC/NAT, Free-plan services, idle
  cost ≈ $0).
- **Position in the initiative:** change 5 of 9 in the order-walking-skeleton
  roadmap (deps 2 and 4 delivered). Change 6 (orchestration) consumes these
  service orders, expands fulfillment patterns into plans and becomes the real
  caller of the status-report path and the PONR reporter; this change builds
  the decomposition edge and the seams for both, and builds neither.
- **Board resolutions confirmed by this design:** m-0325 (PONR determination,
  plan building, plan items and the coordinator stay in change 6;
  service-ordering consumes PONR state reported by downstream and never
  decides it), m-0326 (whole-order failure semantics + durable failure report
  + exactly one `DecompositionFailedEvent` — a component event, since no TMF641
  event covers it), m-0327 (dual sync/async decomposition entry over one
  idempotent handler keyed on the product order id; one ServiceOrder per
  product order for the walking skeleton).
- **Board resolution m-0027/m-0028 (still standing):** each publisher owns a
  component-prefixed outbox table in the shared DSQL cluster; the hub sweeper
  iterates the CDK-maintained `GALAXY_OUTBOX_TABLES` registry. This change
  adds `service_ordering_outbox` to that registry.
- **The only delivered internal event consumer is the event-hub demo pair**
  (queue + DLQ + ESM owned by the consumer's stack at deploy time; the hub's
  registration is ensure-idempotent and verifies the dead-letter policy — the
  "chicken-and-egg resolution"). This change is the first **real** component
  consumer and follows that pattern.

## Goals / Non-Goals

**Goals (design-level):**

- A TMF641 v5-conformant `ServiceOrder` resource with TMF630 conventions
  (paging, totals headers, `fields=`, `state` + product-order filters), served
  by one Python service on the delivered `galaxy_common` patterns.
- **Dual entry, one idempotent handler:** the hub-delivered
  `ProductOrderCreateEvent` and a sync REST decomposition command both run one
  decomposition path; the `decomposition_run` unique key on the product order
  id is the cross-entry, cross-principal guard, so a duplicate trigger on
  either entry returns the original result and never creates a second set.
- Rule-driven, per-site decomposition: the delivered `decompositionEvaluation`
  endpoint is the single rule-evaluation seam; results are stored with full
  traceability (source item id, rule version, mapped characteristics, site,
  applied revision) and are deterministic by construction.
- Whole-order failure semantics: all-or-nothing evaluation before any write;
  business failures store a durable per-order failure report and publish
  exactly one `DecompositionFailedEvent`; catalog/order unreadability fails
  503 and stores nothing (retryable).
- The full TMF641 state machine enforced in the domain layer (409 on any
  disallowed transition), with **no** aging, TTL or closure logic anywhere.
- Revision and cancellation propagation with PONR-aware reporting: pre-PONR
  work updated in place traceably to the revision id; post-PONR work reported,
  never silently changed or cancelled.
- Fills the change-4 seam: consumes `ProductOrderCreateEvent` (acceptance and
  revisions) and the product-order cancellation events.

**Non-Goals:**

- No orchestration plans, plan items, coordinator, pattern expansion, PONR
  determination, jeopardy or fallout (change 6) — the PONR *fact* is stored
  and reported here, never decided here (m-0325).
- No UI, no ADK agent, no MCP tool exposure (proposal scope).
- No integration-hub involvement: no external-system calls; the only outbound
  calls are the delivered product-ordering and service-catalog REST APIs and
  the hub publish boundary.
- No new platform machinery: bus, publish boundary, sweeper, idempotency
  table, dedupe table, DSQL cluster, policy store and Cognito are consumed
  as-is.
- No service-ordering → product-ordering status-report call: closing the
  cancellation-confirmation loop back to product-ordering stays with the test
  harness until change 6's coordinator owns roll-up (D11).

## Decisions

- **D1 — One service, one HTTP API, two entry Lambdas over one handler
  module.** `services/service-ordering` exposes one HTTP API
  (`galaxy-dev-service-ordering`, base path
  `/tmf-api/serviceOrderingManagement/v5`) dispatched by a router Lambda
  (`service_ordering.router.handler`), exactly the product-catalog,
  service-catalog and product-ordering shape; auth is handler-side
  (`tmf_handler(auth=AuthConfig(...))`) so 401s keep the TMF `Error` body. The
  async entry is a second Lambda (SQS event source over the hub delivery
  queue — D2) that imports the **same** decomposition module. *Alternative
  rejected:* one Lambda with both API and queue triggers — mixes concurrency
  and deployment concerns for zero benefit at showcase scale and diverges from
  the delivered precedent.
- **D2 — Async entry: a hub-registered listener (`component=product-ordering`)
  with a pre-provisioned delivery queue + DLQ + ESM (the demo-consumer
  pattern).** The ServiceOrdering stack owns its delivery queue + DLQ
  (`maxReceiveCount` 5) + event-source mapping at deploy time; the hub
  registration (`event_subscription` row + bus rule, query
  `component=product-ordering` — the pinned grammar matches
  `ProductOrderCreateEvent`, both cancellation events and the state-change
  events) is ensured idempotently at deploy time through the hub's
  registration path, using the component's own M2M client granted the already-
  registered `registerHub` action by an additive Cedar policy in this stack
  (no new Cedar action, no wildcard IAM). The consumer dedupes on `eventId`
  (the platform dedupe table). Error classification is layered (AGENTS.md
  §2.4): **permanent** business failures (no rule, condition matched nothing,
  non-fulfillable target — the failure is durably recorded and reported, so
  redelivery cannot help) are logged and acked; **transient** failures
  (product-order or catalog 5xx/timeout, DSQL/OCC exhaustion) raise → SQS
  redelivery → DLQ after 5 attempts, where the change-9 Studio redrive picks
  them up. *Alternative rejected:* a direct EventBridge rule → SQS bypassing
  the hub — the hub is the platform's delivery mechanism (ADR-0002) and
  bypassing it loses registration visibility, the dead-letter tooling and the
  envelope audit trail for zero gain.
- **D3 — Events are triggers, not data sources: the handler reads the current
  `ProductOrder` from the product-ordering REST API with service-ordering's
  own M2M identity (ADR-0010).** Both entries resolve the trigger to a product
  order id and `GET /productOrder/{id}` (auth-only reads) with a token from
  service-ordering's dedicated M2M client; the product-ordering
  `GALAXY_AUTH_AUDIENCE` gains that client id (additive, the ADR-0009
  pattern). Rationale: one code path for both entries (the sync command has no
  event payload), current state (an event can be stale — the order may have
  been cancelled or further revised between publish and consume), and revision
  detection rides the same read (the `orderRelationship` `supplements`
  reference is retrievable from the order). The event still carries
  `correlationid`/`orderid`, which the handler propagates. *Alternative
  rejected:* decomposing from the event payload — stale-state risk, and the
  sync entry would need a second data path. *Alternative rejected:* direct
  DSQL reads of `product_order` — schema coupling across component ownership.
- **D4 — Rule evaluation via the delivered `POST
  /decompositionEvaluation` seam; fulfillability via
  `GET /serviceSpecification/{id}` (ADR-0010).** For each product order item,
  the handler calls the service-catalog evaluation endpoint with the item's
  cited product specification version, characteristics and ordered sites —
  the endpoint selects the single `active` rule version, evaluates the
  condition with the shared pure evaluator and returns ordered results
  (per-site expansion in site order, per-item single results, mapped
  characteristics, rule version stamped). The three outcomes map directly to
  the spec's failure reasons: `NO_ACTIVE_RULE` → "no applicable rule";
  `NO_APPLICABLE_RULE` → "no rule condition matched"; `MATCHED` → proceed.
  Every target service specification is then read (`GET
  /serviceSpecification/{id}`, auth-only) and its `fulfillable` flag checked —
  a non-fulfillable target fails the whole order naming the spec. All reads
  use service-ordering's own M2M token; the service-catalog
  `GALAXY_AUTH_AUDIENCE` gains that client id (additive). A short-TTL
  in-memory cache per execution environment is allowed for the (immutable)
  active specs. *Alternative rejected:* importing `galaxy_fulfillment_dsl`
  and reading rule rows directly — schema coupling across component ownership;
  the evaluation endpoint is the delivered, contract-tested seam and keeps the
  evaluator's determinism guarantees in one place. *Alternative rejected:* an
  event-fed local projection of rules — eventual-consistency window and no
  need at showcase volumes.
- **D5 — Idempotency: `decomposition_run` `UNIQUE(product_order_id)` written
  in the same DSQL transaction as the result, plus the Powertools
  `IdempotencyGateway` for sync retries.** The run row records the outcome
  (`succeeded` | `failed`), the rule versions used, the created service order
  id or the failure report, and the correlation id. Success and business
  failure are **committed results**: a duplicate trigger (redelivered event,
  retried or concurrent sync call, either entry) resolves to the original run
  and returns its result — no second set of service orders, no second
  `DecompositionFailedEvent`. **Transient** failures (503 from product-order
  or catalog, OCC exhaustion) write **nothing** — no run row, no service
  orders — so the trigger can be retried and a retry after recovery produces
  exactly one set (the spec's catalog-unavailability scenario). Concurrent
  triggers execute once by construction: the unique constraint makes one
  transaction win; the loser loads the winner's run and returns its result.
  The gateway additionally covers the same caller retrying the same
  `Idempotency-Key` on the sync entry; failed commands do not consume their
  key (delivered gateway behavior). *Alternative rejected:* dedupe purely on
  `Idempotency-Key` — principal-scoped, so it cannot dedupe a sync command
  against an async event arriving under a different principal (the spec
  requires it).
- **D6 — Two-phase, all-or-nothing decomposition.** Phase 1 (read/evaluate,
  no writes): read the product order, evaluate every item via D4, check
  fulfillability of every target — any business failure aborts here with the
  offending item and reason; any dependency unreadable aborts with 503. Phase
  2 (single write transaction): either the success transaction (service order
  + items + run row `succeeded` + `ServiceOrderCreateEvent` outbox row) or the
  failure transaction (run row `failed` + failure report +
  `DecompositionFailedEvent` outbox row). No partial service orders can exist
  in any interleaving; the order is never left half-decomposed without an
  explicit report.
- **D7 — One `ServiceOrder` per product order, one item per decomposition
  result (walking skeleton).** Every item records: the source product order
  item id, the rule version id + number used, its mapped characteristics, its
  site (null for per-item results), and the revision id last applied to it.
  TMF641 permits multiple service orders per product order; the data model
  keys on the product order id but does not hard-code the one-per-order limit
  beyond the idempotency guard, so the seam stays open without a spec change.
- **D8 — TMF641 state machine in the domain layer; the 12-month rule is
  structural.** One `ALLOWED_TRANSITIONS` map over the full state set
  (`acknowledged`, `pending`, `held`, `inProgress`, `assessingCancellation`,
  `pendingCancellation`, `partial`, `completed`, `failed`, `rejected`,
  `cancelled`); every state mutation goes through it; disallowed → TMF 409,
  state unchanged, no event. **No** scheduled job, TTL, sweeper or expiry
  touches service orders — an order open for years stays valid by construction
  (the 1-year rollover guard is a plan-item concern, change 6).
- **D9 — Fulfillment status reports arrive on an internal REST command
  (Galaxy extension, mirroring the delivered product-ordering D6).**
  `POST /serviceOrder/{id}/fulfillmentStatusReport` (TMF630 style, recorded in
  the contract as a Galaxy extension — not a published TMF641 operation):
  sync, so the spec's 404 (unknown service order) and 409 (disallowed
  transition, or any state-changing report while `held`) are real responses;
  service-ordering authorized (D13); idempotent via `Idempotency-Key` (the
  gateway returns the original result on redelivery — no second state change,
  no second event). The report payload carries a status signal (first
  activity / completion / failure / partial / cancellation-confirmed), an
  optional per-item `pastPONR` fact with details, and the acting correlation
  id. Mapping to states lives in the domain layer: first activity →
  `inProgress`; all work complete → `completed`/`failed`/`partial`;
  cancellation confirmation while `pendingCancellation` → `cancelled`;
  `pastPONR` facts are stored per item (retrievable, reported for follow-on
  handling) and **never** move a state to `cancelled` by themselves. Today the
  test harness delivers reports; change 6's coordinator will call the same
  endpoint — the seam is the endpoint, not the caller. *Alternative rejected:*
  an event consumed from the bus — events cannot return the spec's 404/409
  responses and add a queue/DLQ for a synchronous command contract.
- **D10 — Revision propagation: the same handler detects a revision
  (`orderRelationship` `supplements`) and diffs the revision's decomposition
  against the current service orders.** A revision is a new ProductOrder with
  a new id, so it flows through the same dual entry with its own idempotency
  key; the handler reads it (D3), sees the supplements reference, and runs the
  revision path instead of the create path: evaluate the revision's items
  (D4/D6 — a revision whose decomposition fails is reported like any
  decomposition failure), then diff the desired results against the current
  items (matched by source item + service spec + site): unchanged items
  untouched; new items added; removed/changed items **before PONR** updated in
  place, every update stamped with the revision id; items **past PONR** not
  modified — the situation is durably reported (retrievable per product order)
  for follow-on handling or amendment rejection. An order whose items are all
  reported past PONR is reported as not amendable in place, nothing modified.
  Until a status report says otherwise (D9), all items are before PONR.
- **D11 — Cancellation propagation: `CancelProductOrderCreateEvent` triggers
  propagation to every service order of that order; PONR-aware, event-rich.**
  On the event, the handler loads the order's service orders. For each
  cancellable one (all items before PONR, state allows cancellation):
  `acknowledged` with no fulfillment activity → `cancelled` immediately;
  `inProgress` with work that must be stopped → `pendingCancellation` (or
  `assessingCancellation` when work must first be stopped), reaching
  `cancelled` only when downstream confirms via the D9 report path. Each
  accepted cancellation publishes `CancelServiceOrderCreateEvent`; each
  cancellation state change publishes `CancelServiceOrderStateChangeEvent`.
  Items past PONR are **reported, not silently cancelled**: the affected
  service order is not moved to `cancelled`; the situation is durably reported
  for follow-on handling. Cancellation propagation is naturally idempotent
  (a redelivered event finds terminal states and transitions nothing) and is
  additionally deduped on `eventId` (D2). **The confirmation loop back to
  product-ordering is not this change's:** product-ordering's own order stays
  `pendingCancellation` until a downstream confirmation arrives on its D6
  report path — delivered by the test harness today, and owned by change 6's
  coordinator (the natural roll-up owner). service-ordering deliberately does
  not call product-ordering's command API in this change: it keeps the trust
  graph minimal and avoids pre-empting change 6's roll-up design. *Flagged for
  the threat model and for change 6.*
- **D12 — Events via the transactional outbox and the hub boundary
  (ADR-0001), table `service_ordering_outbox`, dedicated M2M publisher
  identity (ADR-0003/0004).** Every committed state change writes the outbox
  row in the **same DSQL transaction** (`OutboxWriter`), publishes right after
  commit via `HubPublisher`; publish failure is absorbed (log + metric,
  response unaffected) and the hub sweeper recovers (at-least-once; consumers
  dedupe on `eventId`). `service_ordering_outbox` is added to the sweeper's
  `GALAXY_OUTBOX_TABLES` registry (additive). The publisher identity is a new
  `PUBLISHER_REGISTRY` entry (`galaxy-dev-service-ordering-m2m`) whose client
  id joins the hub's `GALAXY_AUTH_AUDIENCE` automatically; the Cedar publish
  binding pins it to `sourceComponent == "service-ordering"`. The four TMF641
  events are **service-order-scoped**: `subject` = service order id, `orderid`
  and `correlationid` extensions required, `source` =
  `urn:galaxy:service-ordering`. `DecompositionFailedEvent` is a component
  event (no TMF641 event covers it — m-0326): `subject` = **product order id**
  (the resource the failure concerns; no service order exists), `orderid` +
  `correlationid` extensions required.
- **D13 — AuthN/AuthZ: handler-side JWT; one fail-closed Cedar action for all
  commands; reads auth-only.** `manageServiceOrder` (new action registered in
  `buildCedarSchema`, the `manageProductOrder`/TM-SC-5 pattern) gates every
  command: decomposition triggers, cancellation, hold/unhold, status reports.
  Deny → 403 + audit; VP unavailable → 503 fail closed. The service-ordering
  M2M client is granted the action by a policy pinning its client id (the
  publish-binding pattern — a machine identity, deliberately **not** a user
  role); admin is covered by the delivered `adminFullAccess`. Reads require a
  valid token and no Cedar call (spec: reads are auth-only; no customer-scoping
  dimension exists yet — same posture as the catalog's D8 and
  product-ordering's D12). service-ordering's `GALAXY_AUTH_AUDIENCE` = PKCE
  web client + its own M2M client id (self-invocation for tests and future
  fallout tooling).
- **D14 — No new platform machinery.** Everything platform-side is consumed
  as-is; the only touches to existing stacks are **additive** (ComponentIdentities
  registry entry, EventHub sweeper registry entry, ProductOrdering audience
  entry, ServiceCatalog audience entry, Identity Cedar-schema action, new Cedar
  policies in this change's own stack).

## Risks / Trade-offs

- **[Two synchronous REST dependencies sit on the decomposition path]** →
  bounded: one product-order GET + one evaluation POST per item (walking
  skeleton: ≤ 3 items) + one GET per distinct target spec (≤ 20 targets,
  short-TTL in-memory cache, active specs immutable in place). A dependency
  outage fails decomposition 503 — the spec's intended behavior (the trigger
  retries, nothing stored) — and reads of existing service orders are
  unaffected.
- **[A business-failed run is terminal for that product order under the
  walking skeleton]** → re-triggering returns the original failure report
  (spec: a duplicate trigger returns the original result). If a service
  designer later activates the missing rule, the order is not silently
  re-decomposed; an explicit re-run command is a change-9 fallout-replay
  concern (its decision, recorded here so it is not worked around silently).
- **[Stale-event risk]** → eliminated by design (D3): the event is a trigger;
  the handler reads current state. A cancellation that lands between the
  event and the read makes the handler see the current state and act on it.
- **[OCC conflicts on concurrent mutations (status report vs revision
  propagation vs cancellation propagation)]** → whole-transaction bounded
  jittered retry (py-common, 5 attempts); the transition re-validates against
  the **fresh** state on retry, so a lost race becomes a clean 409 or a
  no-op, never a double event. Exhaustion → TMF 503 (transient → SQS
  redelivery on the async entry).
- **[Async error classification]** → a permanent failure misclassified as
  transient burns 5 redeliveries before the DLQ; a transient failure
  misclassified as permanent is lost to the log. Mitigation: the classification
  is a small domain-level decision (retryable flag on the TMF error), covered
  by unit tests, and the DLQ + change-9 redrive is the safety net either way.
- **[Held service orders reject state-changing reports with 409 (spec
  scenario)]** → the report is lost unless the sender re-sends it after
  release; that is the spec's chosen semantics. Change 6's coordinator must
  re-report after a hold release — recorded as a seam note for change 6, not
  worked around here.
- **[The cancellation-confirmation loop stays with the test harness (D11)]** →
  a product order cancelled mid-flight remains `pendingCancellation` until
  the harness (or change 6) confirms; in the demo this is scripted. Accepted:
  closing the loop here would add a trust edge and pre-empt change 6's
  roll-up design.
- **[One more Secrets Manager secret]** → ~$0.40/month (ADR-0003 category,
  already accepted). No hourly-charged service is introduced.
- **[Event-hub fixes pending redeploy (carried from change 1)]** → the demo
  leg "a registered listener receives the event" still depends on the
  `Galaxy-dev-EventHub` redeploy and on registering listeners with
  `component=` queries (m-0082 caveat). This change's own scenarios (outbox
  row written, publish attempted, run recorded) are provable regardless.

## Migration Plan

All changes are **additive**; no existing table, policy or stack behavior
changes.

1. **ComponentIdentities (additive):** add the `service-ordering` entry to
   `PUBLISHER_REGISTRY` (`galaxy-dev-service-ordering-m2m`, secret
   `galaxy/dev/service-ordering/m2m-client-secret`); its client id joins the
   hub's `GALAXY_AUTH_AUDIENCE` automatically.
2. **Identity (additive):** register
   `GalaxyIdentity::Action::"manageServiceOrder"` in `buildCedarSchema()`
   (TM-SC-5 pattern).
3. **ProductOrdering (additive):** `GALAXY_AUTH_AUDIENCE` gains the
   service-ordering M2M client id (from ComponentIdentities) so
   service-ordering's read tokens pass audience validation (D3/ADR-0010).
4. **ServiceCatalog (additive):** `GALAXY_AUTH_AUDIENCE` gains the
   service-ordering M2M client id (D4/ADR-0010).
5. **EventHub (additive):** `GALAXY_OUTBOX_TABLES` gains
   `service_ordering_outbox` (regex-validated before interpolation).
6. **Deploy `Galaxy-dev-ServiceOrdering`:** HTTP API + router Lambda +
   delivery queue + DLQ + consumer Lambda (ESM); DSQL migrations (service
   orders, items, decomposition runs, cancellations, revision traceability,
   outbox); the deploy-time hub listener registration (ensure-idempotent,
   query `component=product-ordering`, D2); Cedar policies (`manageServiceOrder`
   grant for the M2M client, `registerHub` grant for the deploy-time
   registration, publish binding pinning the publisher client).
7. **Smoke:** unauthenticated trigger → TMF 401; authorized sync trigger on a
   CPQ-simulator order → one ServiceOrder with per-site items +
   `ServiceOrderCreateEvent` on the bus (listener with
   `component=service-ordering`); duplicate trigger (both entries) → original
   result, nothing duplicated; order citing a spec with no active rule →
   whole-order failure, failure report retrievable, one
   `DecompositionFailedEvent`, no service orders; catalog unavailable
   (simulated) → 503, then retry → exactly one set; cancellation event →
   service orders through the cancellation states to `cancelled` with events;
   status report advancing `acknowledged` → `inProgress` + one state-change
   event; redelivered report → no change, no second event.
8. **Rollback:** `cdk destroy` the service-ordering stack and revert the five
   additive entries. No data migration exists to reverse; the tables are new
   and nothing else reads them yet. The dedicated M2M client + secret are
   retained after destroy (provisioner Delete is a no-op) — remove explicitly
   per the teardown runbook.

## Open Questions

- Exact TMF641 v5 contract shape — the `cancelServiceOrder` operation/resource
  shape, `fields=` allow-lists, the decomposition command and status-read
  resource paths — contract stage; does not change the specs.
- The status-report payload schema (signal enum, per-item `pastPONR` details)
  and the hold/unhold operation shape — contract stage (mirrors the delivered
  product-ordering seam); the spec only requires the resulting observable
  states and events.
- Whether the catalog-read cache is a plain TTL dict or keyed by spec id —
  build detail; both satisfy D4.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. Planned
consumers (change 6) are dashed. External systems (simulated) appear only
where a seam exists: the CPQ simulator is the upstream client **indirectly**
(its orders arrive via product-ordering); fulfillment systems have no seam in
this change (status reports come from the test harness today).

```mermaid
graph TD
    subgraph Callers ["Callers"]
        TH["🧪 Test harness<br/>(sync triggers, status reports,<br/>holds — until change 6)"]
        ORCH["🧮 orchestration<br/>change 6 — planned caller of the<br/>status-report path; PONR reporter"]
    end

    subgraph New ["☁️ Galaxy-dev-ServiceOrdering — [new]"]
        SAPI["🌐 galaxy-dev-service-ordering<br/>API Gateway HTTP API"]
        SFN["🧩 router Lambda<br/>Python 3.13, galaxy_common"]
        SCFN["📥 consumer Lambda<br/>(SQS event source, same handler)"]
        SQ[["📥 SQS delivery queue<br/>+ DLQ (maxReceiveCount 5)"]]
        SDB[("🗄️ service_order<br/>service_order_item<br/>decomposition_run<br/>service_order_cancellation<br/>service_order_revision<br/>service_ordering_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        PO["📦 product-ordering API<br/>(order reads, auth-only)"]
        SC["📚 service-catalog API<br/>(decompositionEvaluation +<br/>serviceSpecification reads, auth-only)"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        DED[("⚡ event dedupe table<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M client secrets"]
        HUB["🔌 event-hub<br/>publish boundary + registration<br/>+ sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
        CI["🪪 ComponentIdentities<br/>M2M registry<br/>(additive entries)"]
    end

    TH -->|HTTPS + Bearer JWT| SAPI
    ORCH -.->|HTTPS + Bearer JWT<br/>(change 6)| SAPI
    SAPI -->|proxy| SFN
    PO -.->|ProductOrderCreateEvent,<br/>CancelProductOrderCreateEvent| BUS
    BUS -->|rule match component=product-ordering| SQ
    SQ -->|ESM| SCFN
    SFN -->|one idempotent handler| SCFN
    SFN -->|JWT verify JWKS RS256| COG
    SFN -->|IsAuthorized fail closed| VP
    SFN -->|GET /productOrder/{id}<br/>own M2M token| PO
    SFN -->|POST /decompositionEvaluation +<br/>serviceSpecification reads| SC
    SFN -->|SQL via IAM auth token| FDB
    SDB --- FDB
    SFN -->|idempotency Get/Put| IDEM
    SCFN -->|eventId dedupe| DED
    SFN -->|token exchange, secret read| SEC
    SFN -->|POST /publish after commit, M2M token| HUB
    HUB -->|PutEvents validated| BUS
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += service_ordering_outbox| SDB
    CI -.->|deploys: service-ordering publisher client + secret| SEC
    CI -.->|deploys: client id → GALAXY_AUTH_AUDIENCE| HUB
    CI -.->|deploys: client id → ProductOrdering audience| PO
    CI -.->|deploys: client id → ServiceCatalog audience| SC

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class SAPI,SFN,SCFN,SQ,SDB new
    class PO,SC,COG,VP,FDB,IDEM,DED,SEC,HUB,BUS,CI existing
    class ORCH planned
```

**Deployment view.** One new stack plus five additive entries, in this deploy
order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog → ProductOrdering → ServiceOrdering
```

- **`Galaxy-dev-ComponentIdentities`** (additive) — one new
  `PUBLISHER_REGISTRY` entry (D12); the client id folds into the hub audience
  automatically and is consumed by this change's audience configs (D13) and by
  the ProductOrdering/ServiceCatalog audience entries below.
- **`Galaxy-dev-Identity`** (additive) — the `manageServiceOrder` Cedar-schema
  action registration (D13).
- **`Galaxy-dev-ProductOrdering`** (additive) — `GALAXY_AUTH_AUDIENCE` gains
  the service-ordering M2M client id (D3/ADR-0010). No cycle:
  ComponentIdentities deploys before both.
- **`Galaxy-dev-ServiceCatalog`** (additive) — `GALAXY_AUTH_AUDIENCE` gains
  the service-ordering M2M client id (D4/ADR-0010).
- **`Galaxy-dev-EventHub`** (additive) — `GALAXY_OUTBOX_TABLES` gains
  `service_ordering_outbox` (D12).
- **`Galaxy-dev-ServiceOrdering`** (new) — HTTP API, router Lambda, delivery
  queue + DLQ + consumer Lambda (ESM), DSQL-migration custom resource, the
  deploy-time hub listener registration (D2), and the three Cedar policies
  (command grant + registration grant + publish binding). It consumes
  `hubPublishUrl` from EventHub, the product-ordering and service-catalog API
  endpoints, and its client ids from ComponentIdentities.

Everything is deployed to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambda.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `service-ordering` **[new]** | TMF641 service-order lifecycle: rule-driven per-site decomposition (dual entry, one idempotent handler), fulfillability check, whole-order failure reporting, state machine, revision/cancellation propagation with PONR-aware reporting, outbox events | TMF641 v5 ServiceOrderingManagement — `serviceOrder`, `cancelServiceOrder` (base path `/tmf-api/serviceOrderingManagement/v5`); Galaxy extensions: decomposition command + status read, fulfillment status report, hold/unhold | `service-ordering` |
| `product-ordering` (delivered) | **Trigger source + order data:** publishes `ProductOrderCreateEvent` (acceptance and revisions) and the cancellation events; serves auth-only order reads (incl. the `supplements` revision reference) | TMF622 v5 (read API as consumed) | `product-ordering` |
| `service-catalog` (delivered) | **Rule source:** the single `active` decomposition rule version per product spec version via `POST /decompositionEvaluation`; `fulfillable` flag on service specifications | TMF633 v5 (read + evaluation API as consumed) | `service-catalog`, `fulfillment-patterns` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery to the registered listener (ADR-0002), outbox sweeper recovery | TMF688 v4 (`POST /publish`, `POST /hub`, hub/listener) | `event-hub` |
| `identity-access` (delivered) | JWT authentication, Cedar authorization decisions (new `manageServiceOrder` action; additive `registerHub` client grant) | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `orchestration` (change 6, planned) | **Future caller** of the status-report path; owns PONR decisions, plan building and the coordinator; consumes `ServiceOrder*` events | TMF701 (its own API) | `orchestration` |

### Key flows

**Flow 1 — Sync path: decompose an accepted order (idempotent, rule-driven).**

```mermaid
sequenceDiagram
    participant TH as 🧪 Caller (test harness / ops)
    participant API as 🌐 galaxy-dev-service-ordering
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant PO as 📦 product-ordering API
    participant SC as 📚 service-catalog API
    participant DB as 🗄️ DSQL (shared cluster)
    participant IDEM as ⚡ galaxy-idempotency

    TH->>API: POST /decomposition {productOrderId} + Bearer JWT + Idempotency-Key
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>TH: 401 TMF Error
    end
    FN->>VP: IsAuthorized manageServiceOrder (fail closed)
    alt Cedar denies
        FN-->>TH: 403 TMF Error + denied audit entry
    else VP unavailable
        FN-->>TH: 503 TMF Error (never allow)
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>TH: original result (no second decomposition)
    end
    FN->>PO: GET /productOrder/{id} (own M2M token)
    alt order unreadable / 5xx
        FN-->>TH: 503 TMF Error; NOTHING stored; key not consumed
    end
    FN->>FN: revision? (orderRelationship "supplements") → revision path (Flow 4), else create path
    loop each product order item
        FN->>SC: POST /decompositionEvaluation {specVersionId, characteristics, sites}
        alt NO_ACTIVE_RULE / NO_APPLICABLE_RULE
            FN->>FN: business failure — offending item + reason
        end
        FN->>SC: GET /serviceSpecification/{id} per target (cached)
        alt fulfillable == false
            FN->>FN: business failure — naming the spec
        end
    end
    alt any business failure
        FN->>DB: transaction: decomposition_run(failed) + failure report<br/>+ OutboxWriter(DecompositionFailedEvent) — same transaction
        FN-->>TH: TMF-shaped error naming the item + reason; NO service orders
    end
    FN->>DB: transaction: INSERT service_order (acknowledged) + items<br/>(source item id, rule version, characteristics, site)<br/>+ decomposition_run(succeeded)<br/>+ OutboxWriter(ServiceOrderCreateEvent) — same transaction
    alt unique violation on product_order_id (concurrent trigger)
        FN->>DB: load the original run
        FN-->>TH: original result; no second set
    end
    DB-->>FN: committed
    FN->>FN: HubPublisher.publish after commit (failure absorbed)
    FN-->>TH: 201/200 + ServiceOrder (id, href, @type, state acknowledged)
```

**Flow 2 — Async path: the acceptance event over the hub delivery queue.**

```mermaid
sequenceDiagram
    participant PO as 📦 product-ordering
    participant BUS as 📨 galaxy-events bus
    participant Q as 📥 SQS delivery queue (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary

    PO->>BUS: ProductOrderCreateEvent (outbox → publish boundary)
    BUS->>Q: rule match (component=product-ordering) → fan-out
    Q->>FN: ESM batch (same idempotent handler as flow 1)
    FN->>FN: dedupe on eventId (platform dedupe table)
    FN->>FN: auth: queue is fed only by the hub's bus rule (IAM-only channel —<br/>the bus is the trust boundary; see Security)
    FN->>DB: decomposition path: read order (REST), evaluate, write<br/>(exactly as flow 1, phases D5/D6)
    alt business failure (permanent)
        FN->>DB: failure run + report + DecompositionFailedEvent outbox
        FN-->>Q: ack (redelivery cannot help; report is durable)
    end
    FN->>HUB: publish ServiceOrderCreateEvent after commit
    FN-->>Q: ack (transient 503/OCC → raise → redelivery → DLQ after 5)
```

**Flow 3 — State progression, holds and cancellation propagation.**

```mermaid
sequenceDiagram
    participant TH as 🧪 Test harness (today) / orchestration (change 6)
    participant EV as 📨 galaxy-events (CancelProductOrderCreateEvent)
    participant FN as 🧩 router / consumer Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub

    Note over TH,HUB: A — progression + redelivery
    TH->>FN: POST /serviceOrder/{id}/fulfillmentStatusReport<br/>{signal: firstActivity} + Idempotency-Key
    FN->>FN: state machine: acknowledged → inProgress (allowed)
    FN->>DB: transaction: UPDATE state<br/>+ outbox(ServiceOrderStateChangeEvent)
    FN->>HUB: publish after commit
    FN-->>TH: 200
    TH->>FN: redelivery of the same report (same key)
    FN-->>TH: original result; state unchanged; NO second event

    Note over TH,HUB: B — hold freeze
    TH->>FN: hold request (state inProgress)
    FN->>DB: state → held + outbox event
    TH->>FN: status report while held
    FN-->>TH: 409 TMF Error; state remains held
    TH->>FN: release hold
    FN->>DB: state → inProgress + outbox event

    Note over EV,HUB: C — cancellation propagation (all items before PONR)
    EV->>FN: CancelProductOrderCreateEvent (order po-1)
    FN->>DB: load service orders of po-1; all cancellable
    FN->>DB: acknowledged (no work) → cancelled;<br/>inProgress → pendingCancellation<br/>+ outbox(CancelServiceOrderCreateEvent,<br/>CancelServiceOrderStateChangeEvent ×N)
    FN-->>EV: ack
    TH->>FN: status report {signal: cancellationConfirmed} (pendingCancellation)
    FN->>DB: state → cancelled + outbox event
    FN-->>TH: 200

    Note over EV,HUB: D — work past PONR (reported, never dropped)
    TH->>FN: status report {pastPONR: true, item, details}
    FN->>DB: store PONR fact on the item (retrievable)
    EV->>FN: CancelProductOrderCreateEvent (same order)
    FN->>DB: affected service order NOT cancelled;<br/>situation durably reported for follow-on handling
    FN-->>EV: ack
```

**Flow 4 — Revision propagation (pre/post PONR).**

```mermaid
sequenceDiagram
    participant PO as 📦 product-ordering
    participant FN as 🧩 handler (either entry)
    participant SC as 📚 service-catalog
    participant DB as 🗄️ DSQL

    PO->>FN: ProductOrderCreateEvent for revision rev-1<br/>(orderRelationship "supplements" → original po-1)
    FN->>PO: GET /productOrder/rev-1 → sees the supplements reference
    FN->>SC: evaluate rev-1's items (as flow 1)
    alt revision decomposition fails
        FN->>DB: failure report (retrievable per product order); no service order modified
    end
    FN->>DB: diff desired results vs current items (source item + spec + site)
    Note over FN,DB: unchanged → untouched; new → added;<br/>changed/removed before PONR → updated in place,<br/>stamped with revision id rev-1
    alt an affected item is reported past PONR
        FN->>DB: item NOT modified; situation durably reported<br/>(all-past-PONR → reported as not amendable in place)
    end
    FN->>DB: transaction: item updates + decomposition_run(succeeded, revision)<br/>+ outbox(ServiceOrderStateChangeEvent where state changed)
```

**Flow 5 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant TH as 🧪 Caller
    participant FN as 🧩 handler
    participant SC as 📚 service-catalog / 📦 product-ordering
    participant DB as 🗄️ DSQL

    Note over TH,DB: A — dependency unavailable, retry succeeds
    TH->>FN: POST /decomposition {po-1}
    FN->>SC: GET order / evaluate rule
    SC--xFN: unreachable / 5xx
    FN-->>TH: 503 TMF Error; no run row, no service orders; key not consumed
    TH->>FN: POST /decomposition {po-1} (dependency healthy again)
    FN->>DB: INSERT succeeds
    FN-->>TH: success — exactly one set of service orders exists

    Note over TH,DB: B — business failure (no active rule)
    TH->>FN: POST /decomposition {po-2} (item cites ps-x, no active rule)
    FN->>SC: evaluate → NO_ACTIVE_RULE
    FN->>DB: transaction: decomposition_run(failed) + report<br/>+ DecompositionFailedEvent outbox
    FN-->>TH: TMF-shaped error naming the item + "no applicable rule"
    TH->>FN: GET decomposition status for po-2
    FN-->>TH: 200 — report states failed, names the item + reason

    Note over TH,DB: C — concurrent triggers over both entries
    TH->>FN: sync POST {po-1} ∥ hub event for po-1
    FN->>DB: INSERT decomposition_run
    DB-->>FN: unique violation on one; gateway wait on the other
    FN-->>TH: exactly one set; both entries receive the original result

    Note over TH,DB: D — state-machine guards
    TH->>FN: transition from a final state (e.g. completed → inProgress)
    FN-->>TH: 409 TMF Error; state unchanged; no event
    TH->>FN: status report for an unknown service order
    FN-->>TH: 404 TMF Error
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.service-ordering.ServiceOrderCreateEvent` | `service-ordering` (outbox → hub boundary) | Any hub-registered listener; future: Studio ops cockpit, Project Portal projections (change 9) | Announce each created service order, exactly one per decomposition success |
| Produced | `galaxy.service-ordering.ServiceOrderStateChangeEvent` | `service-ordering` | Any listener; future: Studio cockpit, Project Portal projections (change 9) | Announce each service-order state change (progression, hold, cancellation states, terminal states) |
| Produced | `galaxy.service-ordering.CancelServiceOrderCreateEvent` | `service-ordering` | Any listener | Announce each accepted service-order cancellation |
| Produced | `galaxy.service-ordering.CancelServiceOrderStateChangeEvent` | `service-ordering` | Any listener | Announce each cancellation state change (incl. reaching `cancelled`) |
| Produced | `galaxy.service-ordering.DecompositionFailedEvent` | `service-ordering` | Any listener; future: Studio fallout view (change 9) | Announce a whole-order decomposition failure (component event — no TMF641 event covers it; m-0326) |
| Consumed | `galaxy.product-ordering.ProductOrderCreateEvent` | `product-ordering` | `service-ordering` (this change) | Trigger: decompose an accepted order; also fires for revisions (→ revision path, D10) |
| Consumed | `galaxy.product-ordering.CancelProductOrderCreateEvent` | `product-ordering` | `service-ordering` (this change) | Trigger: propagate cancellation to the order's service orders (D11) |
| Received, no behavior | `galaxy.product-ordering.ProductOrderStateChangeEvent`, `galaxy.product-ordering.CancelProductOrderStateChangeEvent` | `product-ordering` | `service-ordering` listener matches them (`component=product-ordering`) | Deduped and logged; no spec behavior depends on them in this change (the cancellation trigger is the create event; product-ordering rejects cancellations on final-state orders before publishing, so there is no rejection path to react to). Available for audit; change 6 may consume them |

Envelope invariants (enforced at the hub boundary, ADR-0001; hub ruling m-0025):
the four TMF641 events are **service-order-scoped** — `subject` = service
order id; `DecompositionFailedEvent` is **order-scoped** — `subject` = product
order id (m-0326: no service order exists on failure); all five carry the
`orderid` and `correlationid` extensions; `source` =
`urn:galaxy:service-ordering`; `data.eventId` == envelope `id` (consumers
dedupe on it); exactly one event per committed state change, zero for
rejected transitions. Contract: a new `contracts/asyncapi/service-ordering.yaml`
referencing the platform envelope in `contracts/asyncapi/event-hub.yaml` (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `service_order` (id, product_order_id, state, payload jsonb) | `service-ordering` | `state` text + CHECK (DSQL has no CREATE TYPE); async index on `state` and on `product_order_id` for the collection filters; **no TTL** — the 12-month rule is structural (D8) |
| `service_order_item` (service_order ref, source product order item id, service spec ref + role, characteristics jsonb, site id, rule version id + number, `ponr` flag, revision id last applied) | `service-ordering` | typed columns for every filter/sort field (DSQL: jsonb not indexable); characteristics jsonb (never filtered on); the PONR *fact* storage (D9) |
| `decomposition_run` (**product_order_id UNIQUE**, status succeeded\|failed, rule versions used jsonb, service_order_id, failure report jsonb, correlation id) | `service-ordering` | the idempotency guard + the durable failure report in one structure (D5); written only in the committed transaction |
| `service_order_cancellation` (service_order ref, cancellation state, PONR report jsonb) | `service-ordering` | cancellation traceability (D11) |
| `service_order_revision` (service_order ref, revision order id, outcome updated\|reported, details jsonb) | `service-ordering` | revision traceability + the post-PONR report (D10) |
| `service_ordering_outbox` | `service-ordering` | py-common `OUTBOX_DDL` shape, renamed per m-0027; the hub sweeper reads it via the registry |
| `galaxy-idempotency`, event dedupe table (DynamoDB) | platform (Foundation / event-hub) | shared; principal-scoped keys via the delivered `IdempotencyGateway`; consumer dedupe on `eventId` |
| Product orders, sites | `product-ordering` | **read-only via REST** (D3); service-ordering references site ids, never owns site data |
| Decomposition rules, service specifications, fulfillment patterns | `service-catalog` | **read-only via REST** (D4); the evaluation endpoint is the seam |
| `identity_*` tables, Cognito, Cedar store | `identity-access` | consumed as-is; additive rows/policies only |

**Read models / projections:** none in this change. Status projections are an
orchestration/UI concern (AGENTS.md §2.2 rule 7); service-ordering serves its
own resources directly from DSQL, and the events above are the feed change 9's
projections will consume.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| product-ordering API (delivered) | inbound trigger + outbound reads | events (`ProductOrderCreateEvent`, `CancelProductOrderCreateEvent`) via the hub delivery queue; sync REST `GET /productOrder/{id}` | events: bus is the trust boundary; REST reads: service-ordering's own M2M token (audience entry additive) | Trigger + current-state reads (D3); unreachable/5xx → TMF 503, nothing stored |
| service-catalog API (delivered) | outbound reads | sync REST `POST /decompositionEvaluation`, `GET /serviceSpecification/{id}` (fixed base URL from stack config) | service-ordering's own M2M token (reads + evaluation are auth-only; audience entry additive) | Rule evaluation + fulfillability check (D4); unreachable/5xx → TMF 503, nothing stored |
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | M2M client credentials (dedicated publisher client, ADR-0003/0004) | Publishes the five event types; failure absorbed by the outbox sweeper (retry ownership is layered, AGENTS.md §2.4) |
| Event hub registration + sweeper | inbound (platform) | deploy-time `POST /hub` (ensure-idempotent); scheduled sweeper reading `service_ordering_outbox` | deploy-time registration: the component M2M client granted `registerHub` (additive Cedar); sweeper: n/a (IAM) | Listener registration (query `component=product-ordering`, D2); republish of rows unpublished past 60 s |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed |
| Downstream fulfillment (tests today; orchestration change 6) | inbound | sync REST status-report endpoint (D9) | service-ordering authorization | Drives state progression, hold freeze, cancellation confirmation; PONR facts recorded, never decided |
| External systems (Cosmos, OSO, NRM, inventories, CPQ) | — | — | — | **None.** No external-system integration in this change; CPQ reaches service-ordering only through delivered product-ordering |

### Agents and MCP

None in this change (proposal scope). The seam: the component's OpenAPI
contract (`contracts/openapi/service-ordering.yaml`) is the future MCP tool
surface via AgentCore Gateway, and the future service-ordering agent will
consume those tools — both deferred to a later change. The contract is
therefore kept strictly TMF641/TMF630-conformant (Galaxy extensions clearly
marked) so it doubles as the tool schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — auth is handler-side so 401s keep the TMF `Error` body, the
  delivered pattern); (2) bus rule → SQS delivery queue → consumer Lambda
  (IAM-only channel — the queue accepts `SendMessage` only from EventBridge
  via the hub's bus rule, scoped queue policy + SSL-only enforcement, the
  demo-consumer pattern; messages carry no caller token, so the **bus
  registration is the authorization boundary for the async entry** — flagged
  for the threat model); (3) Lambda → DSQL (IAM auth token, no VPC);
  (4) Lambda → product-ordering / service-catalog APIs (M2M token, auth-only
  reads); (5) Lambda → hub publish boundary (M2M token); (6) Lambda → Cognito
  JWKS / Verified Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE web client + service-ordering's own M2M client id (delivered
  `galaxy_common.auth`).
- **AuthZ:** one fail-closed Cedar decision per **command**
  (`manageServiceOrder`; the service-ordering M2M client is granted it by a
  policy pinning its client id — the publish-binding pattern; admin via
  `adminFullAccess`); deny → 403 + audit, VP error → 503 + audit. Reads are
  auth-only (D13 — no scoping dimension exists yet). Cross-kind confusion is
  default-denied: the publish binding pins the publisher client to
  `sourceComponent == "service-ordering"`, and the additive `registerHub`
  grant pins the same client to the registration action — never a blanket
  `Client` grant.
- **Secrets:** the M2M client secret lives **only** in Secrets Manager
  (provisioned by the ComponentIdentities registry, never in CloudFormation
  state); `OutboxWriter` runs `assert_no_secrets` before any row is written;
  the redaction filter masks secret-shaped values in logs.
- **Data classification:** service-order payloads carry enterprise customer
  references and site ids — business-confidential, not PII in the walking
  skeleton (no natural-person data); logs stay redacted; payloads never enter
  durable step results (no durable executions in this change) or event payloads
  beyond the TMF resource shape.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the field; SQL is parameterized only; no
  caller-supplied URL is ever fetched (no SSRF surface — the only outbound
  calls are the fixed product-ordering, service-catalog and hub URLs from
  stack config); the evaluation request is bounded by the catalog's own
  contract limits (≤ 100 characteristics, ≤ 100 sites, ≤ 64 KB) — service-ordering
  enforces the same bounds before calling; queue message bodies are validated
  exactly like REST payloads (the same handler, the same boundary).
- **Idempotency:** decomposition is guarded by the `decomposition_run` unique
  key (cross-entry, cross-principal) + the principal-scoped `Idempotency-Key`
  gateway (D5); failed commands do not consume their key; consumers dedupe on
  `eventId`.

### NFRs

- **Latency (sync APIs):** p95 ≤ 1 s for the decomposition command (includes
  1 order GET + ≤ 3 evaluation POSTs + ≤ a handful of cached spec GETs, one
  Cedar call ~10–50 ms typical with a 3 s fail-closed ceiling, one DSQL
  transaction); p95 ≤ 300 ms for reads and other commands. The post-commit hub
  publish adds one synchronous hop (ADR-0001) but never gates the outcome.
  Async end-to-end (bus → committed service orders) ≤ 10 s p95.
- **Showcase volumes:** ≤ 1,000 product orders, ≤ 10,000 service order items,
  ≤ 100 state-change events/day — trivial for every service used; no batching,
  partitioning or caching beyond the small spec-read cache needed.
- **Availability:** no singletons and no always-on compute; Lambda, SQS and
  DSQL are multi-AZ; a hub outage delays events (sweeper recovery) but never
  blocks the sync entry; a product-order or catalog outage fails decomposition
  503 (spec-intended, retryable) while reads of existing service orders keep
  working; a Cedar outage fails commands closed (503) while reads keep working
  — an accepted, documented posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, SQS (delivery
  queue + DLQ, within free tier at showcase volumes), DSQL ACU-seconds (shared
  cluster), DynamoDB on-demand (shared tables), Cognito, Verified Permissions,
  EventBridge (publish volume negligible, within free tier; no new rules or
  schedules — the listener rule is per-registration and event-driven). One
  additional Secrets Manager secret (~$0.40/month, ADR-0003 category).
  `cdk destroy` removes everything.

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
  ProductOrdering → ServiceOrdering.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager
  `GetSecretValue` scoped to the service-ordering secret path, SQS
  `ReceiveMessage`/`DeleteMessage` on the delivery queue + DLQ, product-ordering
  and service-catalog URL egress); the delivery queue policy allows
  `sqs:SendMessage` from EventBridge only (scoped, SSL-only — the
  demo-consumer pattern); no IAM users, no roles assigned to team members.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** exact TMF641 v5 shapes — the `cancelServiceOrder`
   operation/resource, `fields=` allow-lists; the decomposition command and
   per-order status-read resource paths and payloads (Galaxy extensions); the
   status-report endpoint path/payload (signal enum, per-item `pastPONR`
   details) and the hold/unhold operation shape; the AsyncAPI channels for the
   five event types (envelope referenced from `event-hub.yaml`, not redefined).
2. **Data model:** DDL for the six new tables (DSQL rules: text + CHECK enums,
   async indexes, no CASCADE reliance, no TRUNCATE), the `service_order`
   payload jsonb layout, the `decomposition_run` unique-key/OCC interaction
   under concurrent triggers, and the OCC hot-spot analysis (status report vs
   revision propagation vs cancellation propagation).
3. **Domain model:** the exact `ALLOWED_TRANSITIONS` map (incl. how `rejected`
   and `pending` are reached), the status-signal → state mapping, the
   cancellation-state mapping (`assessingCancellation` vs
   `pendingCancellation`), the revision-diff matching rule (source item + spec
   + site) and the async error-classification predicate (retryable vs
   permanent).
4. **Catalog/order clients:** cache shape/TTL, timeout/retry policy for the
   product-order and service-catalog calls, and the 503 mapping; how the
   evaluation outcomes (`NO_ACTIVE_RULE`, `NO_APPLICABLE_RULE`) map to the
   spec's failure reasons and report wording.
5. **Async consumer:** batch handling, the dedupe-claim mechanics (platform
   dedupe table), the ack/retry decision points, and the deploy-time hub
   listener registration mechanism (custom resource shape, credential,
   ensure-idempotent semantics, DLQ-policy verification).
6. **IAM/stack:** per-function grants, the queue resource policy, and the five
   additive stack entries' exact config keys.
7. **Tests:** the traceability plan from every spec scenario (incl. the
   concurrent-triggers-over-both-entries scenario, the held-report 409 and the
   all-past-PONR revision scenario) to an automated test.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups the HLD listed, resolves the HLD's contract-stage open questions, and
is the buildable source for `tasks.md`. Contracts:
`contracts/openapi/service-ordering.yaml` and
`contracts/asyncapi/service-ordering.yaml` — the OpenAPI file lints clean
with the Redocly CLI (0 errors, 0 warnings, built-in recommended config, the
same config the delivered contracts lint against); the AsyncAPI file
validates clean with `@asyncapi/cli` (0 errors, 0 warnings; the single `info`
is the 3.1.0 upgrade suggestion — the platform convention is AsyncAPI 3.0.0
per AGENTS.md §5 and every existing event contract).)*

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/service-ordering.yaml` | OpenAPI 3.1 | TMF641-shaped `serviceOrder` and `cancelServiceOrder` resources, base path `/tmf-api/serviceOrderingManagement/v5`, plus the four clearly-marked Galaxy-extension operations (decomposition command + status read, status report, hold/unhold) |
| `contracts/asyncapi/service-ordering.yaml` | AsyncAPI 3.0 | Channels for the five produced event types **and** the four consumed product-ordering events (referenced from `product-ordering.yaml`, not redefined); envelope referenced from `contracts/asyncapi/event-hub.yaml` (not redefined); concrete `data.event` bodies defined locally (the create event references the OpenAPI `ServiceOrder` schema) |

**Operations (10):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listServiceOrder` | `GET /serviceOrder` (`offset`/`limit`, `fields=`, filters `state` + `productOrderId`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | auth-only |
| `getServiceOrder` | `GET /serviceOrder/{id}` | n/a (read) | auth-only |
| `updateServiceOrder` | `PATCH /serviceOrder/{id}` (`application/merge-patch+json`, closed patchable-field allowlist) | optional (state-guarded) | `manageServiceOrder` |
| `reportFulfillmentStatus` | `POST /serviceOrder/{id}/fulfillmentStatusReport` (**Galaxy extension**) | **required** | `manageServiceOrder` |
| `holdServiceOrder` | `POST /serviceOrder/{id}/hold` (**Galaxy extension**) | optional | `manageServiceOrder` |
| `unholdServiceOrder` | `POST /serviceOrder/{id}/unhold` (**Galaxy extension**) | optional | `manageServiceOrder` |
| `runDecomposition` | `POST /decomposition` → `201` + `Location` (create path) or `200` (revision path — updates the existing service order); `409` when the order is in a cancellation/final state (the state gate, §3.4 step 3) (**Galaxy extension**; the sync entry — the async entry runs the same module, §6) | **required** | `manageServiceOrder` |
| `getDecomposition` | `GET /decomposition/{productOrderId}` (**Galaxy extension** — the durable run record / failure report) | n/a (read) | auth-only |
| `createCancelServiceOrder` | `POST /cancelServiceOrder` → `201` + `Location` + `X-ServiceOrderState` | **required** | `manageServiceOrder` |
| `getCancelServiceOrder` | `GET /cancelServiceOrder/{id}` (includes the `pastPonrReport`) | n/a (read) | auth-only |

**Resource-shape decisions (resolves HLD Open Question 1 — verified against
the published TMF641 v4.2 OAS, `tmforum-apis/TMF641_ServiceOrder`, the latest
published artifact):**

- **TMF version:** TM Forum publishes TMF641 **v5.0** as a specification
  document (the tmforum.org page exists) but publishes **no v5 OpenAPI
  artifact** in `tmforum-apis` (the repo carries v3.0, v4.0, v4.1, v4.2 only).
  Per the platform rule ("v5 shapes where published, else v4",
  `galaxy-tmf-apis`), the resource shapes follow the published **TMF641 v4.2**
  OAS; the base path follows the Galaxy convention
  `/tmf-api/serviceOrderingManagement/v5` (the TMF641 v5.0 title, matching the
  HLD). The state set is identical in both versions (the 11 states below are
  exactly the published v4.2 `ServiceOrderStateType`). Recorded in the
  contract's `info`. Does not change the specs.
- **No direct create:** service orders are created **only** by the
  decomposition command. The contract deliberately exposes **no**
  `POST /serviceOrder` (the TMF641 v4.2 direct-create operation is not offered
  in this change — decomposition is the single creation path, D7). Recorded in
  the contract.
- **`cancelServiceOrder` is a resource, not an action on the order** —
  TMF641 v4.2 publishes `POST /cancelServiceOrder` (`createCancelServiceOrder`,
  required field `serviceOrder`) and `GET /cancelServiceOrder/{id}`. The
  contract follows the published shape. The cancellation record's `state` uses
  the TMF641 v4.2 `TaskStateType`; Galaxy produces `accepted`, `inProgress`
  and `done` (the published enum additionally lists `terminatedWithError`,
  which this component does not produce — recorded in the contract).
- **Product-order link:** the `ServiceOrder` carries the product-order
  reference as a `relatedEntity[]` entry (TMF641 v4.2 `RelatedEntityRefOrValue`,
  `role` required) with `role: "productOrder"` and `@type: "ProductOrderRef"` —
  a published TMF641 field with a Galaxy-defined role value. The collection's
  `productOrderId` filter is a **Galaxy filter parameter** over that link
  (marked in the contract). The spec requires filtering by product order id;
  the published `ServiceOrder` has no first-class product-order field, so the
  `relatedEntity` link + a documented filter parameter is the conformant
  shape.
- **Per-item traceability:** the TMF641 v4.2 `ServiceOrderItem` shape
  (`id`, `action`, `state`, `service`) plus **Galaxy extension traceability
  fields** marked per field: `productOrderItemId` (the source product order
  item id — the spec's traceability requirement), `decompositionRuleVersionId`
  + `decompositionRuleVersionNumber` (the rule version used),
  `lastAppliedRevisionId` (the revision id last applied), `pastPONR` +
  `pastPonrDetails` (the PONR fact). The item's `service` is a
  `ServiceRefOrValue` subset: `serviceSpecification` ref, `place` (one entry
  for a per-site item, none for a per-item result) and `serviceCharacteristic`
  (the mapped characteristics).
- **Decomposition command + status read (Galaxy extensions):**
  `POST /decomposition` (closed payload `{productOrderId}`) and
  `GET /decomposition/{productOrderId}` (the `DecompositionRun` record — the
  idempotency guard's committed result and the durable failure report in one
  structure). The HLD's Flow 1 drew `POST /decomposition {productOrderId}` and
  Flow 5B a per-order status read; these are their binding shapes.
- **Status-report endpoint:** `POST
  /serviceOrder/{id}/fulfillmentStatusReport` (Galaxy extension, D9). Payload
  `{signal, items?}`, closed; the signal enum and its state mapping are in
  §3.2. PONR facts are **per item** (`items[].itemId` + `pastPONR: true` +
  optional `reportedBy`/`details`), stored on the item, orthogonal to the
  signal, monotonic (`true`-only).
- **Hold/unhold shape:** two dedicated Galaxy-extension actions
  `POST /serviceOrder/{id}/hold` / `.../unhold` (the spec's "a hold is
  requested" / "the hold is released" are commands, not patches — `state` is
  not patchable). No request body.
- **`fields=` allow-lists:** every attribute of the `ServiceOrder` schema
  (including nested `serviceOrderItem`, `relatedEntity`, `relatedParty`
  members); an unknown attribute → 400.
- **State enum:** Galaxy's 11 states (`pending`, `held`, `acknowledged`,
  `inProgress`, `assessingCancellation`, `pendingCancellation`, `partial`,
  `completed`, `failed`, `rejected`, `cancelled`) — identical to the published
  TMF641 v4.2 `ServiceOrderStateType`. Service orders always start
  `acknowledged`.
- **Closed payloads:** the decomposition command (`{productOrderId}`), the
  status report (`{signal, items}`) and the cancel-create payload
  (`{serviceOrder, cancellationReason, requestedCancellationDate,
  completionMessage}` + optional `@type`) are all
  `additionalProperties: false`; any other key → 400 naming the key. The PATCH
  payload is closed against the patchable allowlist `{description, category,
  priority, requestedStartDate, requestedCompletionDate, relatedParty}`.
- **`productOrderId` format (TM-SO-02):** every boundary carrying a product
  order id — the decomposition command body, the
  `GET /decomposition/{productOrderId}` path parameter, the `productOrderId`
  collection filter and the async `orderid` extension — declares
  `format: uuid` (product-ordering ids are server-assigned UUIDs); a
  non-UUID value is rejected with a TMF 400 naming the field before any
  outbound call or storage, and the outbound product-order URL segment is
  percent-encoded (§4).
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

**Event contract:** five produced event types (§7) — four service-order-scoped
TMF641 events (`subject` = service order id) and one component event
(`DecompositionFailedEvent`, `subject` = product order id, m-0326). All five
carry the `orderid` and `correlationid` extensions; **`orderid` = the product
order id** (the root order — so a trace of one order follows events across
components; product-ordering events and service-ordering events share the same
`orderid`; required on the four order-named events per the hub's deterministic
rule, carried on `DecompositionFailedEvent` too — its name lacks `Order`, so
the hub does not require it, but the component carries it). `data.eventId` ==
envelope `id`. `ServiceOrderCreateEvent` carries the **full** created
`ServiceOrder` resource; `ServiceOrderStateChangeEvent` carries
`{id, state}`; the cancellation events carry `{id, state, serviceOrder: {id}}`.
The four consumed product-ordering events are referenced from
`product-ordering.yaml` (not redefined).

### 2. Data model

Six new tables in the shared DSQL cluster (Foundation stack), all owned by
`service-ordering`, all prefixed `service_order` (the outbox is
`service_ordering_outbox`, per m-0027). Migrations live in
`services/service-ordering/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/service-ordering/outbox/`,
applied by the stack's migration custom resource (§8) with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait). Cross-component references (product order id, product order item
id, service specification id, rule version id, site id) are **text, not
foreign keys** — they reference another component's resource, validated over
REST at decomposition (D3/D4); no cross-component schema coupling (the
product-ordering `product_specification_id` precedent).

**`service_order`** — one row per service order. `state` is a typed column
(the collection filter) with a text + CHECK enum (DSQL has no `CREATE TYPE`);
`product_order_id` is the cross-component key the collection filters on and
the decomposition idempotency guard references; the full TMF resource payload
is kept as opaque `jsonb` (never filtered on — DSQL rule 5); **no TTL, no
expiry column anywhere** — the 12-month rule is structural (D8):

```sql
CREATE TABLE service_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_order_id          text NOT NULL,
  state                     text NOT NULL DEFAULT 'acknowledged',
  category                  text,
  description               text,
  priority                  text,
  requested_start_date      timestamptz,
  requested_completion_date timestamptz,
  order_payload             jsonb NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);
```

`product_order_id` is **not** unique here — TMF641 permits multiple service
orders per product order; the one-per-order limit of the walking skeleton is
enforced by the `decomposition_run` unique key (D5/D7), not by this table, so
the seam stays open without a spec change. Typed columns exist for everything
filtered or sorted (`state`, `product_order_id`) and the patchable scalars
(`category`, `requested_*_date`); **`order_payload` holds the order-level TMF
fields not promoted to typed columns** (`description`, `relatedParty`,
`cancellationDate`, `cancellationReason` and any other order-level attribute —
opaque `jsonb`, never filtered on). The `serviceOrderItem[]` array is **not**
duplicated in `order_payload` — it is reconstructed from the typed
`service_order_item` rows on read (no redundancy, no drift); the
`relatedEntity` product-order link is reconstructed from the typed
`product_order_id`.

**`service_order_item`** — one row per decomposition result. Typed columns
for every filter/join field (DSQL rule 5); the mapped characteristics are
opaque `jsonb` (never filtered on); the PONR *fact* storage (D9):

```sql
CREATE TABLE service_order_item (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id           uuid NOT NULL REFERENCES service_order(id),
  action                     text NOT NULL DEFAULT 'add',
  state                      text NOT NULL DEFAULT 'acknowledged',
  product_order_item_id      text NOT NULL,
  service_specification_id   text NOT NULL,
  service_role               text,
  site_id                    text,
  rule_version_id            text NOT NULL,
  rule_version_number        integer NOT NULL,
  last_applied_revision_id   text,
  past_ponr                  boolean NOT NULL DEFAULT false,
  ponr_details               jsonb,
  characteristics            jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_item_action
    CHECK (action IN ('add', 'modify', 'delete', 'noChange', 'other')),
  CONSTRAINT ck_service_order_item_state CHECK (state IN (
    'pending', 'held', 'acknowledged', 'inProgress',
    'assessingCancellation', 'pendingCancellation',
    'partial', 'completed', 'failed', 'rejected', 'cancelled'))
);
```

The item's identity is the server-assigned `id` uuid (the contract's
`ServiceOrderItem.id`) — service-order items have **no caller-supplied id**
(unlike product-order items), so there is no natural-key column; the
`decomposition_run` unique key already guards the whole decomposition.
`product_order_item_id` is the caller-supplied source product order item id
(the traceability link the spec requires, and the revision-diff match key);
`service_role` is `CFS`/`RFS` (informational, from the evaluation result);
`site_id` is `null` for a per-item result; `characteristics` holds the mapped
characteristics (name → scalar value); `ponr_details` holds
`{reportedBy?, details?, reportedAt}` (opaque, never filtered on). The TMF item
read shape (`service.serviceSpecification`, `service.place`,
`service.serviceCharacteristic`) is **reconstructed deterministically** from
these typed columns on read (service-ordering references specs and sites, it
does not own them, so names are omitted — the contract marks them "when
known").

**`decomposition_run`** — the idempotency guard + the durable failure report
in one structure (D5), keyed on the product order id:

```sql
CREATE TABLE decomposition_run (
  id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_order_id            text NOT NULL,
  kind                        text NOT NULL,
  status                      text NOT NULL,
  referenced_product_order_id text,
  service_order_id            uuid REFERENCES service_order(id),
  failure_report              jsonb,
  rule_versions_used          jsonb NOT NULL DEFAULT '[]'::jsonb,
  correlation_id              text NOT NULL,
  completed_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_decomposition_run_product_order UNIQUE (product_order_id),
  CONSTRAINT ck_decomposition_run_kind CHECK (kind IN ('create', 'revision')),
  CONSTRAINT ck_decomposition_run_status CHECK (status IN ('succeeded', 'failed'))
);
```

`UNIQUE(product_order_id)` is the **cross-entry, cross-principal** guard: a
revision is a new product order with a new id, so it gets its own run row
(`kind = 'revision'`, `referenced_product_order_id` = the original). A
duplicate trigger on either entry resolves to the original run. `failure_report`
holds `{productOrderItemId, reasonCode, reason, productSpecificationVersionId}`
(`reasonCode` ∈ `NO_ACTIVE_RULE` / `NO_APPLICABLE_RULE` / `NOT_FULFILLABLE`);
`rule_versions_used` holds `[{productSpecificationVersionId, ruleVersionId,
ruleVersionNumber}]` (opaque, never filtered on). The contract's
`DecompositionRun.revisionReport` is assembled from the `service_order_revision`
rows for the run's product order id (§2 `service_order_revision`).

**`service_order_cancellation`** — the cancellation record (D11). `state` uses
the TMF641 v4.2 `TaskStateType` subset this component produces:

```sql
CREATE TABLE service_order_cancellation (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id              uuid NOT NULL REFERENCES service_order(id),
  state                         text NOT NULL DEFAULT 'accepted',
  cancellation_reason           text,
  requested_cancellation_date   timestamptz,
  effective_cancellation_date   timestamptz,
  completion_message            text,
  ponr_report                   jsonb,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  updated_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_cancellation_state
    CHECK (state IN ('accepted', 'inProgress', 'done'))
);
```

`ponr_report` holds the attached PONR fact when a cancellation is **blocked**
by work past PONR (`{pastPONR, items: [{serviceOrderItemId, details?}],
reportedAt}`) — the service order is **not** cancelled; the situation is
reported here for follow-on handling, never silently dropped. **One active
cancellation per service order** is enforced in the domain layer (an existing
row with `state IN ('accepted','inProgress')` → 409), not by a partial unique
index (DSQL does not document partial-index support).

**`service_order_revision`** — the revision traceability + the post-PONR
report (D10):

```sql
CREATE TABLE service_order_revision (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id   uuid NOT NULL REFERENCES service_order(id),
  revision_order_id  text NOT NULL,
  outcome            text NOT NULL,
  details            jsonb,
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_service_order_revision
    UNIQUE (service_order_id, revision_order_id),
  CONSTRAINT ck_service_order_revision_outcome
    CHECK (outcome IN ('updated', 'reported'))
);
```

`revision_order_id` is the revision product order id (cross-component, text);
`outcome` is `updated` (pre-PONR work updated in place) or `reported` (some or
all affected items past PONR, **not** modified); `details` holds the per-item
diff outcome (`[{serviceOrderItemId?, productOrderItemId?, outcome, details?}]`,
opaque). The unique constraint's leading column serves the
service-order→revisions lookup; an async index on `revision_order_id` serves
the revision→service-order lookup (the contract's `DecompositionRun` assembly).

**`service_ordering_outbox`** — py-common `OUTBOX_DDL` with the table renamed
(the m-0027/D12 resolution; a parity unit test proves the statement-for-
statement derivation, exactly as `product_ordering_outbox` does):

```sql
CREATE TABLE IF NOT EXISTS service_ordering_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC service_ordering_outbox_published_at_idx
  ON service_ordering_outbox (published_at);
```

**Async indexes** (one file each, `CREATE INDEX ASYNC` per DSQL rule 6):

- `service_order(state)` — the collection filter;
- `service_order(product_order_id)` — the `productOrderId` filter + the
  cancellation/revision propagation load;
- `service_order(created_at)` — newest-first stable paging;
- `service_order_item(service_order_id)` — child load on read;
- `service_order_item(product_order_item_id)` — the revision-diff match;
- `service_order_cancellation(service_order_id)` — the active-cancellation
  check;
- `service_order_revision(revision_order_id)` — the reverse lookup.

**DynamoDB:** no new tables. Idempotency uses the shared `galaxy-idempotency`
table (Foundation), principal-scoped keys via the delivered
`IdempotencyGateway`. Consumer dedupe uses the shared `galaxy-event-dedupe`
table (event-hub) — the consumer claims `consumer_event_id =
"service-ordering#<eventId>"` with a 7-day TTL (the demo-consumer pattern,
§6). No callback-correlation table exists — this component has no inbound
callbacks (status reports are synchronous REST commands, D9).

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `service_order` row (report vs cancel vs patch vs hold vs revision propagation) | concurrent state-changing commands on one service order | whole-transaction retry, `galaxy_common.db.transaction` (5 attempts, jittered backoff). The service order is **re-loaded inside the transaction** and the transition re-validated against the **fresh** state on every attempt, so a lost race becomes a clean 409, never a double event. Exhaustion → `OccExhaustedError` → TMF 503 |
| `decomposition_run` INSERT (`UNIQUE(product_order_id)`) | concurrent triggers over both entries | `UNIQUE(product_order_id)` is the guard: one INSERT wins; the loser gets `UniqueViolation` → **non-retryable** by design — load the original run and return the original result. A failed command does **not** consume its `Idempotency-Key` (delivered gateway behavior), so the 503-then-retry scenario holds |
| `service_order_item` rows (revision propagation updates items) | a revision diffing while a status report touches an item | whole-transaction retry; the diff re-reads the items inside the transaction, so a lost race re-diffs against fresh state |
| `service_order_cancellation` (confirm vs new cancel) | confirmation arriving while a second cancel is attempted | the active-cancellation check re-reads inside the transaction; the second cancel gets 409 `StateConflict` |
| `service_ordering_outbox` | publisher vs sweeper marking `published_at` | conditional `UPDATE … WHERE id = %s AND published_at IS NULL` — no OCC conflict by construction; double-publish is effect-free (consumers dedupe on `eventId`) |
| Idempotency records | concurrent duplicate commands | Powertools conditional writes + the gateway's bounded wait (`CommandInProgress` → 503) |

### 3. Domain model

Pure modules (`domain.py`) — no I/O, fully unit-testable.

**3.1 Service-order state machine.** One `ALLOWED_TRANSITIONS` map over the
full state set; every state mutation goes through it (D8); disallowed → TMF
409 `StateConflict`, state unchanged, **no event**:

```python
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    # TMF641 v4.2 ServiceOrderStateType (Galaxy subset). Final states have no
    # outgoing transitions; no aging/TTL/expiry exists anywhere (D8).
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

Rationale for the non-obvious edges (identical to the delivered
product-ordering machine, D8): `acknowledged → cancelled` is direct — the
spec's "cancellation of a service order with no fulfillment work completes
immediately" (no detour through `pendingCancellation` when no work exists);
`held` keeps its outgoing cancellation edges because a held service order can
still be cancelled (the hold freezes *reports*, not cancellation); `pending`
is reachable via `informationRequired` and leaves via `informationProvided`
(→ `inProgress`), `acknowledged` or `rejected`. `pending` and `held` are never
initial states — decomposition always yields `acknowledged`. `rejected` is
reached via `orderRejected`; `pending` via `informationRequired`.

**3.2 Status-signal → state mapping** (the status report's contract, D9):

```python
SIGNAL_TRANSITIONS: dict[str, tuple[tuple[str, ...], str]] = {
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
  409; the service order is unchanged and no event is published.
- **PONR facts are orthogonal** to the signal: each `items[]` entry's `itemId`
  must be an item of this service order (else 400); the fact is stored on the
  item (`past_ponr = true`, `ponr_details`) and **never** moves a state to
  `cancelled` by itself. Facts are monotonic (`true`-only) and may arrive at
  any time (not only during a cancellation).
- `cancellationConfirmed` additionally moves the cancellation record to `done`
  (+ `effective_cancellation_date`) and publishes a
  `CancelServiceOrderStateChangeEvent` alongside the service order's
  `ServiceOrderStateChangeEvent`.

**3.3 Cancellation-state mapping** (D11 — the cancel command / event
propagation and the record's task state):

| Service-order state at request | Service-order transition | Cancellation record | Events (same transaction) |
|---|---|---|---|
| `acknowledged` (no fulfillment activity) | → `cancelled` immediately | INSERT `accepted` → UPDATE `done` (+ effective date) | `CancelServiceOrderCreateEvent`, `CancelServiceOrderStateChangeEvent` (`done`), `ServiceOrderStateChangeEvent` |
| `inProgress` | → `pendingCancellation` | INSERT `accepted` → UPDATE `inProgress` | same three, record state `inProgress` |
| final state | rejected — 409 | none | none |
| active cancellation exists | rejected — 409 | none | none |
| **any item past PONR** | **not cancelled** — state unchanged | INSERT `accepted` + `ponr_report` (blocked) | **none** (not an accepted cancellation; the report is durable, retrievable via `GET /cancelServiceOrder/{id}`) |

The record's task state follows the service order: `accepted` (accepted,
service order not yet in a cancellation state — only within the immediate-cancel
transaction), `inProgress` (service order in `assessingCancellation` /
`pendingCancellation`), `done` (service order `cancelled`). A cancellation
**blocked** by PONR keeps the record at `accepted` with the `ponr_report`
attached and publishes **no** events (the spec requires events for *accepted*
cancellations; a blocked one is reported, not accepted). The service order's
own state change always additionally publishes its
`ServiceOrderStateChangeEvent` (the spec: *every* state change publishes
exactly one).

**3.4 Decomposition algorithm** (the shared idempotent handler, D1/D3/D5/D6):

1. **Boundary validation** (Pydantic v2, closed models): the trigger resolves
   to a product order id (sync: the command body; async: the event's
   `orderid`/`subject`). **The id is validated as a UUID at every boundary**
   (TM-SO-02): the sync command body, the `GET /decomposition/{productOrderId}`
   path parameter, the `productOrderId` collection filter and the async
   `detail.orderid` extension — product-ordering ids are server-assigned
   UUIDs, so anything outside UUID form (including `/`, `..` or any other
   path-significant characters) is rejected **before any outbound call or
   storage** with a TMF 400 naming the field (async: permanent — log + ack,
   no redelivery; §3.6). Any other invalid payload is likewise a 400 naming
   the offending field; nothing stored.
2. **Read the current order** (D3/ADR-0010): `GET
   {GALAXY_PRODUCT_ORDERING_API_URL}/productOrder/{id}` with the component's
   own M2M token; the id segment is **percent-encoded** when the URL is built
   (§4 — defense in depth on top of the UUID validation). Unreachable/5xx →
   503 `DependencyUnavailable`, **nothing stored** (retryable). 404 → 404
   (the referenced product order does not exist).
3. **State gate** (TM-SO-01 — the stale-event guarantee, D3): inspect the
   read order's `state`. If it is a **cancellation state**
   (`assessingCancellation`, `pendingCancellation`) or a **final state**
   (`completed`, `failed`, `partial`, `rejected`, `cancelled`), decomposition
   is a **permanent no-op**: no run row, no service orders, no events. Async
   entry → log + ack (a redelivery re-reads and no-ops; classified
   permanent, §3.6). Sync entry → 409 `StateConflict` naming the order state.
   The gate sits **before** the create/revision branch, so it covers both
   paths (a revision of a cancelled order is likewise a no-op). This closes
   the two races the HLD's stale-event risk describes: (a) a delayed or
   redelivered `ProductOrderCreateEvent` arriving after cancellation finds
   the order in a cancellation/final state and creates nothing; (b) a
   cancellation committed before this read is seen by the read itself.
   *Residual (accepted, bounded):* a cancellation committed **after** this
   read but before the success transaction still creates a service order for
   an already-cancelled order — closing that window would require
   cross-service atomicity that D3 deliberately avoids; the service order is
   visible and cancellable via the cancel command (whose propagation
   re-reads current state), and the spec does not cover the case.
4. **Branch:** the order carries an `orderRelationship` entry with
   `relationshipType: "supplements"` → **revision path** (step 8); else
   **create path** (step 5).
5. **Evaluate every item** (D4, no writes): for each product order item,
   `POST {GALAXY_SERVICE_CATALOG_API_URL}/decompositionEvaluation` with the
   item's cited product specification version id, characteristics and ordered
   sites. Outcomes: `MATCHED` → collect the ordered results; `NO_ACTIVE_RULE`
   → business failure "no applicable rule"; `NO_APPLICABLE_RULE` → business
   failure "no rule condition matched". Then `GET
   /serviceSpecification/{id}` per distinct target (cached, §4) and check
   `fulfillable` — `false` → business failure naming the spec. Any
   dependency 5xx/timeout → 503, nothing stored.
6. **Business failure** (any item): **failure transaction** — INSERT
   `decomposition_run(status='failed', failure_report=…)` +
   `OutboxWriter(DecompositionFailedEvent)` in **one** transaction; respond
   400 naming the item + reason. No service orders. Exactly one
   `DecompositionFailedEvent`.
7. **Success (create path):** **success transaction** — INSERT
   `service_order` (state `acknowledged`, `order_payload` = the order-level
   TMF fields) + one `service_order_item` per result (typed columns + mapped
   characteristics) + `decomposition_run(status='succeeded',
   service_order_id=…)` + `OutboxWriter(ServiceOrderCreateEvent)` — **one**
   transaction. `UniqueViolation` on `decomposition_run.product_order_id` →
   **rollback, load the original run, return the original result (201-shaped)**
   — no second set, no second event.
8. **Revision path:** evaluate the revision's items (step 5 — a revision whose
   decomposition fails is reported like any decomposition failure, step 6);
   then **diff** the desired results against the current service order items
   (matched by `product_order_item_id` + `service_specification_id` +
   `site_id`): unchanged items untouched; new items added; changed/removed
   items **before PONR** (`past_ponr = false`) updated in place, every update
   stamped with the revision id (`last_applied_revision_id`); items **past
   PONR** not modified. Write `service_order_revision` rows (outcome
   `updated`/`reported` per service order) + `decomposition_run(kind=
   'revision', status='succeeded')` + outbox rows for any state change, in one
   transaction. An order whose items are all reported past PONR is reported as
   **not amendable in place** (outcome `reported`), nothing modified.
9. **After commit:** `HubPublisher.publish` (failure absorbed — log +
   `PublishFailures` metric; the sweeper recovers).
10. **Response:** create path → `201` + `Location` + the service order
   resource; revision path → `200` + the **updated** service order (no
   `Location` — the resource already exists). A duplicate trigger returns the
   original result (same status and body as the original run).

The sync entry wraps steps 1–10 in the delivered `IdempotencyGateway`
(principal-scoped key; hit → replay the original result; failed command does
not consume the key). The async entry skips the gateway (no caller principal
on the channel — the queue is the authorization boundary) and relies on the
`UNIQUE(product_order_id)` guard; a redelivered message re-runs the handler
and resolves to the original result by construction.

**3.5 Cancellation-propagation algorithm** (D11 — the event path and the
direct command share it):

1. Load the service order(s) of the product order (event path: all service
   orders of the order; direct command: the one referenced).
2. For each: if any item is `past_ponr` → **blocked** (§3.3 last row — record
   + `ponr_report`, no state change, no events). Else apply the §3.3 mapping
   (`acknowledged` → `cancelled` immediately; `inProgress` →
   `pendingCancellation`; final state / active cancellation → skip, already
   terminal or in flight).
3. Each accepted cancellation publishes its events (§3.3); the whole
   propagation is one transaction per service order (OCC-safe), naturally
   idempotent (a redelivered event finds terminal states and transitions
   nothing).

**3.6 Async error-classification predicate** (D2 — the ack/retry decision):

```python
PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 409})

def is_permanent(exc: BaseException) -> bool:
    """True when retrying cannot help: the consumer logs and acks.
    Everything else (503 dependency/policy/OCC, unexpected 500) is transient:
    raise -> SQS redelivery -> DLQ after maxReceiveCount 5."""
    return isinstance(exc, TmfApiError) and exc.status in PERMANENT_STATUSES
```

A **business decomposition failure** (400-class) is a **committed result** (the
`failed` run row + `DecompositionFailedEvent` are durable), so the consumer
**acks** it — redelivery cannot help and would re-publish nothing (the run row
already exists). A **transient** failure (503 product-order/catalog/OCC,
unexpected 500) **raises** → SQS redelivery → DLQ after 5 attempts, where the
change-9 Studio redrive picks them up. Two further **permanent** (ack) cases,
covered by the same classification unit tests: the **state-gate no-op**
(§3.4 step 3 — the order is in a cancellation/final state; no run row exists,
so a redelivery re-reads and no-ops) and a **non-UUID `orderid` extension**
(§3.4 step 1 / §6 — the message can never become valid by redelivery). The
classification lives on the domain
error (the TMF error carries its status), is covered by unit tests, and the DLQ
+ change-9 redrive is the safety net either way (HLD Risks).

### 4. Product-order and service-catalog clients

Two read clients (D3/D4/ADR-0010), both using the component's dedicated M2M
identity (the same `m2m.py` token provider used for hub publishing — one
client, three audiences: the hub's, ProductOrdering's and ServiceCatalog's
`GALAXY_AUTH_AUDIENCE` each include it):

- **`product_order_client.py`** — `GET
  {GALAXY_PRODUCT_ORDERING_API_URL}/productOrder/{id}` (auth-only read). The
  id segment is **percent-encoded** when the URL is built
  (`urllib.parse.quote(product_order_id, safe='')`, TM-SO-02) — defense in
  depth on top of the boundary UUID validation (§3.4 step 1), so the outbound
  URL can only ever address the `/productOrder/{uuid}` route even if a
  malformed value ever reached the client.
- **`service_catalog_client.py`** — `POST
  {GALAXY_SERVICE_CATALOG_API_URL}/decompositionEvaluation` and `GET
  /serviceSpecification/{id}` (auth-only reads/evaluation).

Shared policy (both clients):

- **Cache:** a plain per-warm-environment TTL dict keyed by the referenced
  **service specification id** (resolves HLD Open Question 3 — keyed by spec
  id): `{spec_id: (fetched_at, resource)}`, TTL **60 s** (active specs are
  immutable in place, so the only staleness risk is a spec activated within the
  last 60 s — bounded by the TTL and acceptable at showcase scale).
  **Negative results are never cached** — a failure must not stick.
- **Timeouts and retries:** connect 2 s / read 5 s per call; **no retries in
  the request path** (retry ownership is layered, AGENTS.md §2.4 — the sender
  retries with the same key on the sync entry, SQS redelivery covers the async
  entry; an in-path retry would double the p95 for no gain when a dependency
  is down).
- **503 mapping:** connection error, timeout, 5xx, or an unexpected status
  (including 401/403 — our own token misconfiguration, treated as unavailable)
  → `TmfApiError(503, reason="DependencyUnavailable")`; **nothing is stored**
  (evaluation runs before the transaction, §3.4 step 5). A dependency **404**
  is *not* an outage: it means the referenced product order / service
  specification does not exist → 404/400 as appropriate.
- **Evaluation-outcome → failure-reason mapping** (D4, the spec's failure
  reasons): `NO_ACTIVE_RULE` → reasonCode `NO_ACTIVE_RULE`, reason "no
  applicable rule — product specification version '<id>' has no active
  decomposition rule"; `NO_APPLICABLE_RULE` → reasonCode `NO_APPLICABLE_RULE`,
  reason "no rule condition matched"; `fulfillable == false` → reasonCode
  `NOT_FULFILLABLE`, reason "target service specification '<id>' is not
  fulfillable (no published fulfillment pattern)". The offending item and
  reason are named in the 400 message and the failure report.

### 5. Handlers

**Module layout** (`services/service-ordering`, Python 3.13, `uv` workspace
member on `galaxy_common`):

```text
services/service-ordering/
  pyproject.toml
  README.md
  src/service_ordering/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher, clients
    router.py          # path dispatch → per-route tmf_handlers
    decomposition.py   # the shared idempotent decomposition module (sync + async)
    orders.py          # list/get/patch handlers
    reports.py         # status-report, hold, unhold handlers
    cancellation.py    # cancel + get handlers
    domain.py          # state machine, signal mapping, diff rules (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    product_order_client.py  # product-order reads (timeouts, 503 mapping)
    service_catalog_client.py # evaluation + spec reads (cache, timeouts, 503 mapping)
    m2m.py             # dedicated M2M token provider (product-catalog pattern)
    consumer.py        # the SQS event-source entry (imports decomposition.py)
  migrations/          # 0001..0007 (five tables + async indexes)
  outbox/              # 0001..0002 (service_ordering_outbox + async index)
  tests/               # unit / contract / integration (see §12)
```

**Router dispatch** (`service_ordering.router.handler`, the Lambda entry
point wired by the stack): match the first path segment (`serviceOrder`,
`decomposition`, `cancelServiceOrder`), then method + remaining segments:

| Route | Handler | `tmf_handler` configuration |
|---|---|---|
| `GET /serviceOrder` | `list` | `auth=AuthConfig(...)`, no idempotency gateway |
| `GET\|PATCH /serviceOrder/{id}` | `item` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` (GETs bypass the gateway) |
| `POST /serviceOrder/{id}/fulfillmentStatusReport` | `report` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `POST /serviceOrder/{id}/hold` \| `.../unhold` | `hold` / `unhold` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` |
| `POST /decomposition` | `decompose` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET /decomposition/{productOrderId}` | `decomposition_run` | `auth=AuthConfig(...)`, no gateway |
| `POST /cancelServiceOrder` | `cancel` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET /cancelServiceOrder/{id}` | `cancel_item` | `auth=AuthConfig(...)`, no gateway |
| anything else | TMF-shaped 404 (the router's, like `product_ordering.router`) | — |

`AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = PKCE web client +
the service-ordering M2M client id (`GALAXY_AUTH_AUDIENCE`, comma-separated),
`jwks_url` = `GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so
401s keep the TMF `Error` body (D1/D13).

**Authorization (D13).** Every command handler calls the delivered
`galaxy_common.policy.authorize()` before any work:

```python
authorize(
    action="manageServiceOrder",
    resource="ServiceOrder",
    resource_id=<service order id for item-level ops, cancellation id for
                cancel_item, product order id for decompose, None otherwise>,
    vp_client=deps.get_vp_client(),
    provider=deps.get_provider(),
)
```

Reads (list/get, `getDecomposition`, `getCancelServiceOrder`) make **no Cedar
call** (auth-only — D13). Fail-closed mapping is the delivered one: deny → 403
+ `denied` audit entry; VP unavailable → 503 `PolicyServiceUnavailable` +
`failed` audit entry.

**Cedar policies** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store, created by this change's stack; `name/`-prefixed VP
names per the delivered ICA fix):

```cedar
// name/serviceOrderingCommand — the service-ordering M2M client is granted
// service-ordering commands by a policy pinning its client id (the
// publish-binding pattern — a machine identity, deliberately NOT a user role).
// <ClientId> is interpolated by CDK from the ComponentIdentities
// PUBLISHER_REGISTRY output (deploy-time token), never a literal in source.
permit(principal == Client::<service-ordering client id token>,
       action == GalaxyIdentity::Action::"manageServiceOrder",
       resource);

// name/serviceOrderingRegisterHub — the same client is granted the hub
// registration action for the deploy-time listener registration (D2).
permit(principal == Client::<service-ordering client id token>,
       action == GalaxyIdentity::Action::"registerHub",
       resource);

// name/serviceOrderingPublishBinding — pins the publisher client to its
// source component at the hub boundary (the delivered publish-binding
// precedent): sourceComponent == "service-ordering".
```

Admins are covered by the delivered `adminFullAccess` blanket permit (the test
harness's `galaxy-admin` token drives status reports and holds in integration
tests). Cross-kind confusion is default-denied: the command policy names
exactly one client principal; the publish binding pins the publisher client to
one source component. **Build verification with real Cedar** (the m-0015
lesson): the service-ordering client is accepted; a user without the action is
denied 403; the publisher client claiming another source component is rejected
at the hub boundary.

**Request-boundary validation:** `X-Correlation-Id` uses the delivered
`resolve_correlation_id` (substitution, never rejection — no contract
`maxLength`, §1); every payload is validated at the Pydantic boundary (closed
models, `extra="forbid"`); **every `productOrderId` boundary** (sync command
body, `GET /decomposition/{productOrderId}` path, `productOrderId` collection
filter, async `orderid` extension) is validated as a **UUID** — product-ordering
ids are server-assigned UUIDs, so a non-UUID value (including `/`, `..` or any
other path-significant characters) is a TMF 400 naming the field, before any
outbound call or storage (TM-SO-02; the outbound order-read URL segment is
percent-encoded regardless, §4); SQL is parameterized only; no caller-supplied
URL is ever fetched (the only outbound calls are the fixed product-ordering,
service-catalog and hub URLs from stack config — no SSRF surface).

### 6. Async consumer

`consumer.py` — the SQS event-source entry (D2, the demo-consumer topology):

- **Trigger:** SQS event source on `galaxy-eventhub-service-ordering`
  (standard queue + DLQ `galaxy-eventhub-service-ordering-dlq`,
  `maxReceiveCount` 5), batch size 10, **`ReportBatchItemFailures`** function
  response type — one bad message must not redeliver the whole batch.
- **Message contract:** the EventBridge event JSON whose `detail` is exactly
  the CloudEvents envelope (delivered unchanged by the hub,
  `event-hub.yaml` › channels › galaxyEvents). The consumer takes
  `detail.data.eventId`, `detail.correlationid` and `detail.orderid`; every
  processing log carries `correlation_id` (and `orderid` when present).
- **Dedupe claim:** conditional `PutItem` on `galaxy-event-dedupe`
  (`consumer_event_id = "service-ordering#<eventId>"`, `expires_at` = now + 7
  days). `ConditionalCheckFailed` → duplicate → **skip** (ack; the spec's "no
  double effect" scenario). On a **transient** failure the claim is
  **released** (`DeleteItem`) before raising, so a post-fix redrive reprocesses
  (the demo-consumer pattern).
- **Branch on `detail.type`:**
  - `galaxy.product-ordering.ProductOrderCreateEvent` → resolve the product
    order id (`detail.orderid`), **validated as a UUID at this boundary**
    (TM-SO-02 — a non-UUID value is permanent: log + ack, no redelivery),
    run the **same** `decomposition.py` module as
    the sync entry (§3.4) — the event is a trigger, not a data source (D3);
  - `galaxy.product-ordering.CancelProductOrderCreateEvent` → cancellation
    propagation (§3.5);
  - `galaxy.product-ordering.ProductOrderStateChangeEvent`,
    `galaxy.product-ordering.CancelProductOrderStateChangeEvent` → deduped and
    logged, **no behavior** (HLD Events table — no spec behavior depends on
    them in this change).
- **Auth:** the queue is the authorization boundary — IAM-only `SendMessage`
  from EventBridge via the hub's bus rule (scoped queue policy + SSL-only
  enforcement, the demo-consumer pattern); messages carry no caller token, so
  the consumer runs **no JWT/Cedar step** (the trust note is in the HLD
  Security section and flagged for the threat model). The message's
  `correlationid` seeds the request correlation id.
- **Ack/retry decision points:** after each message, classify per §3.6 —
  permanent (400/404/409-class, **including a committed business
  decomposition failure**) → log + ack (not reported as a batch failure);
  transient (503 dependency/policy/OCC, unexpected) → release the dedupe claim,
  report as a batch item failure → SQS redelivery → DLQ after 5 attempts.
- **Deploy-time hub listener registration** (D2, HLD Q5): the stack's
  `Custom::GalaxyServiceOrderingHubRegistration` custom resource calls the
  hub's `POST /hub` with `{callback: "sqs:service-ordering", query:
  "component=product-ordering"}` using the component's own M2M token (granted
  `registerHub` by the additive Cedar policy, §5). **Ensure-idempotent
  semantics:** `201` → done; `409 AlreadyRegistered` → done (the consumer
  already has an active registration — log and succeed); any other error →
  fail the deploy. The hub **verifies the pre-provisioned queue's dead-letter
  policy** (`maxReceiveCount` = 5, T-17) and never mutates a queue it does not
  own (the queue carries no `owner=event-hub` tag). The query grammar is the
  hub's pinned `component=` filter (the m-0082 caveat: `component=` is the
  reliable filter; the registration matches all product-ordering events and
  the consumer branches on type).

### 7. Event publication

**EventSpec / outbox / publish ordering** (`events.py`), per event:

| Event | `subject` / `orderid` | `data.event` body | Written when |
|---|---|---|---|
| `ServiceOrderCreateEvent` | service order id / product order id | `{"serviceOrder": <full created resource>}` | decomposition success transaction (§3.4 step 7) |
| `ServiceOrderStateChangeEvent` | service order id / product order id | `{"serviceOrder": {"id", "state"}}` | every successful state change (progression, hold/unhold, cancellation states, terminal states) |
| `CancelServiceOrderCreateEvent` | service order id / product order id | `{"cancelServiceOrder": {"id", "state": "accepted", "serviceOrder": {"id"}, "creationDate"}}` | cancellation acceptance transaction |
| `CancelServiceOrderStateChangeEvent` | service order id / product order id | `{"cancelServiceOrder": {"id", "state", "serviceOrder": {"id"}}}` | every cancellation state change (incl. `done`) |
| `DecompositionFailedEvent` | **product order id** / product order id | `{"decompositionFailed": {"productOrderId", "productOrderItemId", "reasonCode", "reason", "productSpecificationVersionId", "failedAt"}}` | decomposition failure transaction (§3.4 step 6) |

All five: `component="service-ordering"`, `order_id=<product order id>` (the
`orderid` extension — the root order), `correlation_id` = the acting request's
(or trigger event's). Inside the **same `db.transaction`** as the state change:
`OutboxWriter(table="service_ordering_outbox").write(conn, spec,
correlation_id=...)` — `build_envelope` per the platform contract;
`assert_no_secrets` runs before the row is written; row `id` == envelope
`eventId`. **After commit:** `HubPublisher.publish(row.envelope)`; on success
a conditional `UPDATE service_ordering_outbox SET published_at = now() WHERE
id = %s AND published_at IS NULL`; on `HubPublishError` the handler logs +
records the `PublishFailures` metric and **moves on** — the response is
unaffected and the hub sweeper republishes (at-least-once; retry ownership is
layered, AGENTS.md §2.4). Rejected transitions never reach this code (the 409
path writes nothing). The immediate-cancel transaction writes **three** outbox
rows (create + cancellation state change + service-order state change) in one
transaction — exactly one event per effect, zero for rejected commands.

**Token provider** (`m2m.py`, the delivered product-catalog pattern,
parameterized): read the client secret from Secrets Manager
(`galaxy/dev/service-ordering/m2m-client-secret` — the SecretString IS the
secret), exchange at `GALAXY_AUTH_TOKEN_ENDPOINT` with `GALAXY_M2M_CLIENT_ID`
(client-credentials grant), cache the token 55 min per warm environment; the
secret value is never logged, cached or returned. The **same** token is used
for the product-order and service-catalog reads (§4) — one client, three
audiences.

**Sweeper registry** (the only event-hub touch): the `Galaxy-dev-EventHub`
stack's sweeper function env `GALAXY_OUTBOX_TABLES` gains
`service_ordering_outbox` — additive config, regex-validated before
interpolation (D12/T-7 pattern). No sweeper code change.

### 8. CDK stack and deployment wiring

One new stack plus five additive entries. Deploy order (stack dependency):

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
           → ProductOrdering → ServiceCatalog → ServiceOrdering
```

**Additive entries (exact config keys):**

| Stack | Key | Change |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | `PUBLISHER_REGISTRY` | += `{component: 'service-ordering', clientName: 'galaxy-dev-service-ordering-m2m', secretName: 'galaxy/dev/service-ordering/m2m-client-secret'}`; its client id folds into the hub audience automatically |
| `Galaxy-dev-Identity` | `buildCedarSchema()` | += `GalaxyIdentity::Action::"manageServiceOrder"` (the TM-SC-5 pattern) |
| `Galaxy-dev-EventHub` | sweeper env `GALAXY_OUTBOX_TABLES` | += `service_ordering_outbox` |
| `Galaxy-dev-ProductOrdering` | `GALAXY_AUTH_AUDIENCE` | += the service-ordering M2M client id (from ComponentIdentities) so order reads pass audience validation (D3/ADR-0010) |
| `Galaxy-dev-ServiceCatalog` | `GALAXY_AUTH_AUDIENCE` | += the service-ordering M2M client id (D4/ADR-0010) |

**`Galaxy-dev-ServiceOrdering`** (new) — `infra/lib/service-ordering-stack.ts`.
Props from the existing stacks' outputs: `dsqlClusterEndpoint`,
`dsqlClusterArn`, `idempotencyTableName`, `dedupeTableName`, `policyStoreId`,
`policyStoreArn`, `userPoolId`, `userPoolArn`, `webClientClientId`,
`hubPublishUrl` (EventHub), `productOrderingApiUrl` (ProductOrdering),
`serviceCatalogApiUrl` (ServiceCatalog), `authTokenEndpoint` (Identity),
`m2mClientId` (ComponentIdentities).

| Construct | Notes |
|---|---|
| `ServiceOrderingApiFunction` | `GalaxyPythonFunction` (entry `services/service-ordering`, handler `service_ordering.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (PKCE + the service-ordering M2M client id), `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_PRODUCT_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`. `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `ServiceOrderingConsumerFunction` | `GalaxyPythonFunction` (handler `service_ordering.consumer.handler`), same env **minus only the JWT/Cedar/idempotency vars** (`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`) — it **retains** `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_PRODUCT_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL` and gains `GALAXY_DEDUPE_TABLE` (the shared `galaxy-event-dedupe` table), because the shared decomposition module reads the M2M secret for order/catalog reads and post-commit hub publish on the queue path too; no JWT/Cedar step on the queue path (§6); SQS event source on the delivery queue, `ReportBatchItemFailures`, batch size 10 |
| `DeliveryQueue` + `DeliveryDlq` | standard SQS queue `galaxy-eventhub-service-ordering` + DLQ `galaxy-eventhub-service-ordering-dlq`, `maxReceiveCount` 5 (AGENTS.md §2.4); queue policy: `SendMessage` only from EventBridge (the hub's bus rule target; `iam.ServicePrincipal('events.amazonaws.com')` + `aws:SourceAccount` + `aws:SecureTransport`, the demo-consumer pattern) + an explicit SSL-only Deny (AwsSolutions-SQS4); **no `owner=event-hub` tag** (the hub never deletes it on unregister); ESM: the consumer role gets `ReceiveMessage`/`DeleteMessage` on the queue + DLQ only |
| `ServiceOrderingApi` | `GalaxyHttpApi` (`galaxy-dev-service-ordering`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /tmf-api/serviceOrderingManagement/v5/<proxy+>` → the API function, default stage throttle (rate 100 / burst 50) |
| `MigrationFunction` + `Custom::GalaxyServiceOrderingMigrations` | byte-identical bundled copies of `services/service-ordering/migrations/` + `outbox/` (parity unit test); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger |
| `HubRegistrationFunction` + `Custom::GalaxyServiceOrderingHubRegistration` | the deploy-time hub listener registration (§6) — a small Lambda calling `POST /hub` with the component M2M token; ensure-idempotent (201 / 409 AlreadyRegistered → success) |
| `CfnPolicy` ×3 | `name/serviceOrderingCommand`, `name/serviceOrderingRegisterHub`, `name/serviceOrderingPublishBinding` (§5) in the existing policy store — CDK `CfnPolicy` constructs interpolating the **consumed** client-id token at deploy (the delivered publish-binding precedent) |
| Outputs | `ApiEndpoint`, `DeliveryQueueUrl`, `DeliveryQueueArn` |

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN —
  ICA-12); `verifiedpermissions:IsAuthorized` (**policy-store ARN**, never a
  hand-built ARN string); `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/service-ordering/m2m-client-secret*`; DynamoDB **all five
  idempotency verbs** — `GetItem`, `PutItem`, `UpdateItem`, `ConditionCheckItem`,
  `DeleteItem` on the shared idempotency table (the m-0015 lesson). No SQS.
- *Consumer function:* SQS `ReceiveMessage`/`DeleteMessage` on the delivery
  queue + DLQ; `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/service-ordering/m2m-client-secret*` — the **same scope as
  the API function** (the shared decomposition module reads the M2M secret for
  order/catalog reads and hub publish on the queue path too); DynamoDB
  `GetItem`/`PutItem`/`DeleteItem` on the shared **dedupe** table (the claim +
  release); the same DSQL-connect grants. No VP, no JWT verification.
- *Migration function:* `dsql:DbConnect` + `DbConnectAdmin` only.
- *Hub-registration function:* no AWS-resource grants beyond the M2M secret
  read (`GetSecretValue` scoped to the secret path) — it calls the hub's HTTPS
  endpoint.
- No IAM users, no roles for team members, no VPC anywhere.

**Smoke (deploy verification, per the Migration Plan):** unauthenticated
trigger → TMF 401; authorized sync trigger on a CPQ-simulator order → one
ServiceOrder with per-site items + `ServiceOrderCreateEvent` on the bus
(listener with `component=service-ordering`); duplicate trigger (both entries)
→ original result, nothing duplicated; order citing a spec with no active rule
→ whole-order failure, failure report retrievable, one
`DecompositionFailedEvent`, no service orders; catalog unavailable (simulated)
→ 503, then retry → exactly one set; cancellation event → service orders
through the cancellation states to `cancelled` with events; status report
advancing `acknowledged` → `inProgress` + one state-change event; redelivered
report → no change, no second event. The m-0015 lesson applies: at least one
**real-AWS** command check before the change is "done".

### 9. Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  the service-ordering M2M client id;
- one fail-closed Cedar decision per command (`manageServiceOrder`; the
  service-ordering M2M client granted by a policy pinning its client id; admin
  via the delivered blanket permit); reads auth-only (no scoping dimension
  exists yet);
- **the async channel's trust note (flagged for the threat model):** the SQS
  queue is IAM-only — `SendMessage` from EventBridge (the hub's bus rule) is
  the authorization boundary for the async entry; messages carry no caller
  token, so the **bus registration is the authorization boundary** (the hub
  registration query `component=product-ordering` decides what reaches the
  queue). Accepted for the showcase (the queue policy + the hub registration
  are the controls); recorded here for the security reviewer;
- the dedicated M2M publish client bound to `sourceComponent ==
  "service-ordering"` (ADR-0003); the same client reads product-ordering and
  service-catalog (auth-only reads — no Cedar);
- the secret only in Secrets Manager
  (`galaxy/dev/service-ordering/m2m-client-secret`), written by the
  ComponentIdentities provisioner, read at run time by `m2m.py` — from **both**
  the API and the consumer function, each with `GetSecretValue` scoped to the
  secret path (§8); `assert_no_secrets` on every outbox envelope before the
  row is written;
- parameterized SQL only; closed Pydantic models at every boundary (mass
  assignment closed by the explicit allowlists — the contract's
  `additionalProperties: false` makes Schemathesis exercise it);
  `X-Correlation-Id` substitution (never echoed, never logged raw);
  **`productOrderId` is UUID-validated at every boundary** (sync body, path
  parameter, collection filter, async `orderid`) with a TMF 400 naming the
  field, and the outbound order-read URL segment is percent-encoded
  (TM-SO-02 — no path-significant character can reach the product-ordering
  route); **the decomposition state gate** (§3.4 step 3) makes a
  cancellation/final-state order a permanent no-op on both entries
  (TM-SO-01 — a delayed or redelivered create event cannot decompose a
  cancelled order);
- no caller-supplied URL is ever fetched (the only outbound calls are the
  fixed product-ordering, service-catalog and hub URLs from stack config — no
  SSRF surface);
- no inbound callbacks (no callback authentication needed in this change);
- data classification: service-order payloads carry enterprise customer
  references and site ids — business-confidential, not PII in the walking
  skeleton; logs stay redacted; event payloads carry the TMF resource shape
  only.

### 10. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + the service-ordering M2M client id (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table (API function only) |
| `GALAXY_DEDUPE_TABLE` | this stack (EventHub output) | shared `galaxy-event-dedupe` table (consumer function only) |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint |
| `GALAXY_PRODUCT_ORDERING_API_URL` | this stack (ProductOrdering output) | product-order read base URL (fixed — no SSRF) |
| `GALAXY_SERVICE_CATALOG_API_URL` | this stack (ServiceCatalog output) | service-catalog read/evaluation base URL (fixed — no SSRF) |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher/order/catalog client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets: `galaxy/dev/service-ordering/m2m-client-secret` (Secrets Manager
only; no SSM parameters, no secret values in config, logs or responses).
Feature flags: none.

### 11. Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Cedar deny (no `manageServiceOrder` on a command) | 403 | `403` / `Forbidden` + `denied` audit entry |
| VP unavailable / timeout on a command | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown service order / cancellation / decomposition-run id | 404 | `404` / `NotFound` |
| Invalid payload: missing required field, unknown `signal`, a status-report `items[].itemId` that is not an item of the service order, any key outside a closed payload's allowlist (incl. `state` on a create — the message names the offending key), `null` in a merge-patch, unknown `fields=` attribute | 400 | `400` / `InvalidInput` — `message` names the offending field/item/characteristic |
| `productOrderId` that is not a UUID at any boundary — sync command body, `GET /decomposition/{productOrderId}` path, `productOrderId` collection filter, async `orderid` extension (TM-SO-02) | 400 | `400` / `InvalidInput` — names the field; **no outbound call, nothing stored** (async: permanent — log + ack, §3.6) |
| Command without `Idempotency-Key` (decomposition, report, cancel) | 400 | `400` / `MissingIdempotencyKey` |
| Decomposition business failure: `NO_ACTIVE_RULE`, `NO_APPLICABLE_RULE`, `NOT_FULFILLABLE` | 400 | `400` / `InvalidInput` — names the item and reason; **no service orders stored**, a durable failure report is recorded, one `DecompositionFailedEvent` published; on the async entry this is **permanent** (logged + acked, §3.6) |
| Invalid state transition (incl. from a final state, a report whose mapped transition is not allowed, any state-changing report while `held`, hold from a non-`inProgress` state, patch outside `acknowledged`/`inProgress`) | 409 | `409` / `StateConflict` — state unchanged, no event |
| Decomposition trigger for a product order in a cancellation or final state — the §3.4 step 3 state gate (TM-SO-01) | 409 (sync) | `409` / `StateConflict` — names the order state; **nothing stored, no event**. Async entry: permanent no-op — log + ack, no run row (a redelivery re-reads and no-ops) |
| Cancellation on a final-state service order, or with an active cancellation | 409 | `409` / `StateConflict` |
| Product order or service catalog unreachable / 5xx / timeout / own-token error at decomposition | 503 | `503` / `DependencyUnavailable` — **nothing stored**, sender retries with the same key |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

Downstream-error mapping: product-ordering and service-catalog are the only
downstream dependencies — their 404 maps to a 404/400 (the referenced resource
does not exist), everything else unreachable maps to 503
`DependencyUnavailable`; the hub publish failure is **not** an API error
(absorbed post-commit, recovered by the sweeper, §7).

### 12. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — every `ALLOWED_TRANSITIONS` edge
  (incl. the final-state guards and the `acknowledged → cancelled` immediate
  path), every `SIGNAL_TRANSITIONS` mapping and its 409 cases (incl. the
  held-report 409), the cancellation record mapping (incl. the PONR-blocked
  row), the decomposition algorithm's ordering (read/evaluate before any
  write; unique-violation → original result), the revision-diff matching rule
  (source item + spec + site; pre/post PONR), the error-classification
  predicate (§3.6 — a committed business failure is permanent/ack, a 503 is
  transient/raise, the state-gate no-op is permanent/ack), the state gate
  (§3.4 step 3 — for **each** cancellation/final product-order state: no run
  row, no service orders, no events; sync → 409 naming the state; async →
  ack), `productOrderId` UUID validation at every boundary incl.
  traversal-shaped values (`../../admin`, `a/b`, `..%2F`, empty) → 400 naming
  the field with **no outbound call and nothing stored**, and the outbound
  URL builder percent-encoding the segment (TM-SO-01/TM-SO-02), the
  evaluation-outcome → failure-reason mapping, the patch
  allowlist (unknown-key 400 in every state); `repository.py` SQL against the
  in-memory fake executor; router dispatch; the event-spec construction
  (subject/orderid/extensions per event type); the outbox DDL parity test.
- **Contract** (Schemathesis against
  `contracts/openapi/service-ordering.yaml`): a WSGI harness wrapping the
  router handler with fakes — fake connection provider, fake VP client
  (allow/deny/unavailable), fake product-order + service-catalog clients
  (matched/no-match/no-active-rule/non-fulfillable/503), moto for the
  DynamoDB idempotency table — the `tests/contract/identity_wsgi.py` pattern.
  Covers the 400/401/403/404/409/503 response shapes, paging headers and
  `fields=` for every operation. The closed payloads
  (`additionalProperties: false`) are pinned by explicit tests; no
  header-parameter constraints to exclude (m-0139 lesson applied up front).
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows
  against the deployed stack with real Cognito tokens (`galaxy-admin` for the
  admin blanket permit; the service-ordering M2M client for the command grant;
  a non-authorized caller for the 403 branch). **Seed data:** an active
  product specification version + an active decomposition rule + fulfillable
  service specifications are created through the product-catalog /
  service-catalog APIs in test setup; the CPQ simulator's seeded template is
  pointed at them (the simulator's templates are data — `PUT /config` /
  re-seed, no simulator change). The catalog-unavailable leg uses a
  stack-config override in the test harness (point `GALAXY_SERVICE_CATALOG_API_URL`
  at an unreachable host for one run, or a fault-injection test double) — the
  503-then-retry scenario. Teardown deletes seeded service orders via admin
  DSQL access.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the event-hub
  API) with query `component=service-ordering` (per the m-0082 caveat),
  transition `acknowledged → inProgress` with a known `X-Correlation-Id`, then
  poll the listener's delivery queue: exactly one envelope with `subject` =
  the service order id, `correlationid` = the request's, `orderid` = the
  product order id, `data.event.serviceOrder.state = "inProgress"`. **Depends
  on the EventHub redeploy** (the m-0082 caveat); until then the component's
  own legs (outbox row written in the same transaction, publish attempted,
  sweeper recovery) are provable and the listener leg is marked
  blocked-on-redeploy, never silently skipped.
- **Traceability plan** (every one of the 30 spec-delta scenarios maps to at
  least one automated test; the matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| Decomposition produces traceable service orders | integration (sync trigger → ServiceOrder with items recording source item + rule version) + unit (decomposition algorithm) |
| Multi-site order decomposes per site | integration (three-site order → one item per site + one per-item item) + unit (per-site expansion) |
| Mapped characteristics carried onto items | unit (characteristics mapping) + integration (item carries `bandwidthMbps` 500) |
| Same order data decomposes identically | unit (deterministic evaluation) + integration (two identical orders → same items) |
| Acceptance event triggers decomposition asynchronously | integration (hub event → service orders created + `ServiceOrderCreateEvent`) |
| Sync trigger returns the original result | integration (duplicate sync command → original result, no second set) + unit (unique-violation path) |
| Duplicate acceptance event creates no duplicates | integration (redelivered event → set unchanged, no second event) + unit (dedupe claim) |
| Concurrent triggers execute once | integration (parallel sync + async triggers) + unit |
| Missing rule fails decomposition visibly | unit (NO_ACTIVE_RULE → 400 + failure report) + integration (400, no service orders, `DecompositionFailedEvent`, report retrievable) |
| Condition matching no item fails decomposition | unit (NO_APPLICABLE_RULE) + integration |
| Non-fulfillable target fails decomposition | unit (NOT_FULFILLABLE) + integration (names `ss-x`) |
| Failure report is retrievable per product order | integration (`GET /decomposition/{po}` → failed, names item-2 + reason) |
| Pre-PONR revision updates service orders | integration (revision → items updated, traceable to revision id) + unit (diff rule) |
| Post-PONR work is reported, not silently changed | unit (PONR fact blocks update) + integration (item not modified, reported) |
| Revision on an order fully past PONR is reported as not amendable | unit + integration (outcome `reported`, nothing modified) |
| Cancellation propagates before PONR | integration (cancel event → pendingCancellation → cancelled + events) |
| Cancellation of service orders with no fulfillment work completes immediately | integration (acknowledged → cancelled + events) |
| Work past PONR is reported, not silently cancelled | unit (PONR-blocked row) + integration (`GET /cancelServiceOrder/{id}` shows `pastPonrReport`, state unchanged) |
| Creation publishes exactly one create event | event leg (exactly one envelope, subject/extensions) |
| State change publishes exactly one event | event leg (exactly one envelope, subject/extensions) |
| Invalid transition is rejected | unit (map edges) + contract (409 shape) + integration (completed → inProgress 409) |
| A held service order is frozen until resumed | unit (held edges, report 409) + integration (hold → report 409 → unhold) |
| First fulfillment activity advances the service order | unit (signal map) + integration (status report + event leg) |
| Redelivered fulfillment report changes nothing | integration (same key → original result, no second event) |
| Collection retrieval is paginated with totals | contract (headers) + integration |
| Collection is filterable by product order | contract + integration |
| Read by id returns the order; unknown id returns 404 | contract + integration |
| Catalog unavailable fails cleanly and a retry creates one set | integration (503, nothing stored; retry → exactly one set) |
| Unauthenticated trigger is rejected | contract (401 shape) + integration |
| Caller without service-ordering authorization is forbidden | integration (non-authorized caller → 403) |
| Authorized machine caller is accepted | integration (M2M client → 201) |
| Any authenticated caller can read | integration (CPM-role caller → 200) |

**Hardening tests (threat model — beyond the spec scenarios):**

| Finding | Test |
|---|---|
| TM-SO-01 (stale-event decomposition of a cancelled/terminal order) | unit: the §3.4 step 3 state gate — for each cancellation/final product-order state (`assessingCancellation`, `pendingCancellation`, `completed`, `failed`, `partial`, `rejected`, `cancelled`) the handler is a permanent no-op (no run row, no service orders, no events); sync → 409 `StateConflict` naming the order state; async → ack; the §3.6 classification unit test covers the ack (no redelivery) |
| TM-SO-02 (`productOrderId` format) | unit: traversal-shaped and non-UUID `productOrderId` values (`../../admin`, `a/b`, `..%2F`, empty, over-length) at every boundary — sync command body, `GET /decomposition/{productOrderId}` path, `productOrderId` collection filter, async `orderid` extension — each → TMF 400 naming the field, **no outbound call, nothing stored** (async: permanent ack); the outbound order-read URL builder percent-encodes the segment (`quote(id, safe='')`) |

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — service-ordering is plain event-driven Lambdas (no
  durable executions, no callbacks, no PONR/jeopardy/rollover concerns; those
  are orchestration's, change 6). The 1-year rollover guard is a plan-item
  concern and is deliberately **absent** here: no component computes service
  order age (D8 — the 12-month rule is structural). The seam: the
  status-report endpoint is what change 6's coordinator will call to drive
  progression and report PONR; the PONR *fact* is stored and reported here,
  never decided here (m-0325).
- **MCP/agents:** none (proposal scope). The seam:
  `contracts/openapi/service-ordering.yaml` is kept strictly
  TMF641/TMF630-conformant (Galaxy extensions clearly marked) so it doubles
  as the future AgentCore Gateway tool surface for the service-ordering agent
  without rework.
- **UI:** none (Studio ops cockpit and Project Portal status views are
  change 9). The seam: the contract is the generated-client source for
  `packages/api-clients`, and the five events are the feed change 9's
  projections will consume.

### Resolved HLD open questions

1. **Exact TMF641 v5 contract shape** — resolved in §1 and the contract file:
   the resource shapes follow the published TMF641 **v4.2** OAS (TM Forum
   publishes no v5 OpenAPI artifact; the v5.0 spec document exists, so the
   base path carries `/v5` per the Galaxy convention and the TMF641 v5.0
   title); `cancelServiceOrder` is the published resource
   (`POST /cancelServiceOrder`, required `serviceOrder`); the decomposition
   command + status read are marked Galaxy extensions
   (`POST /decomposition`, `GET /decomposition/{productOrderId}`); the
   status-report payload is `{signal, items[]}` with per-item PONR facts
   (§3.2); hold/unhold are two dedicated actions (§1); the `fields=`
   allow-lists are the full resource attributes. Does not change the specs.
2. **Status-report payload and hold/unhold shape** — resolved: the signal
   enum and per-item `pastPONR` facts (§3.2), and two dedicated hold/unhold
   actions (§1). The spec only requires the resulting observable states and
   events.
3. **Catalog-read cache** — resolved: a plain per-warm-environment TTL dict
   keyed by service specification id, TTL 60 s, negative results never cached
   (§4).