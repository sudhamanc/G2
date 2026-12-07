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
is the buildable source for `tasks.md`.)*