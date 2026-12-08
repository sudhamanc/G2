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
  `galaxy-events` bus — per-registration delivery, the scheduled outbox sweeper
  and the `GALAXY_OUTBOX_TABLES` registry), `services/identity-access`
  (Cognito pool + Verified Permissions store + handler-side JWT/Cedar patterns),
  `services/product-ordering` (the delivered precedent for dual sync+async
  entry over one idempotent handler, an SQS intake queue + DLQ, and a
  component-prefixed outbox table), and the delivered
  `Galaxy-dev-ComponentIdentities` registry stack (ADR-0003/0004: per-component
  M2M publisher identities, get-or-create provisioner).
- **Delivered CPQ simulator (the ADR-0008 precedent):** simulators are
  standalone deployable units with their own API Gateway, ephemeral
  simulator-owned DynamoDB run state, an admin-protected `/_sim/*` control API,
  and a dedicated M2M identity when they act as clients. The inventory
  simulator repeats this shape (D11).
- **Planned neighbors this change designs seams against (not delivered yet):**
  `integration-hub` (skeleton change 7 — registry, connector transports,
  callback receivers) and `orchestration` (skeleton change 6 — the plan-item
  inventory step that will submit instructions). The proposal's assumption is
  that the walking skeleton (changes 2–9) is delivered before this change is
  **built**; the HLD therefore defines the exact seams inventory-sync needs
  from each, and the build falls back to a test-scoped stub (ADR-0008 pattern
  3) only if the factory schedules the build before skeleton change 7 lands
  (D5, Risks).
- **Decided architecture:** AGENTS.md §2.1 (inventory-sync owns TMF637/638/639
  updates and the local projection), §2.3 (all outbound calls to external
  systems go through the integration hub: registry, SSRF guard, mappings,
  callbacks), §2.4 (bus, per-consumer SQS + DLQ `maxReceiveCount` 5, layered
  retry ownership, `orderid` extension on order-scoped events), §2.2 rule 3
  (durable executions are for **plan items** — weeks; this change's lifecycle
  is seconds-to-minutes and is deliberately not a durable execution, ADR-0010),
  §5 (Python 3.13, API Gateway HTTP API + Lambda, Aurora DSQL, Cognito +
  Verified Permissions) and §7 (us-east-2 only, no VPC/NAT, Free-plan services,
  idle cost ≈ $0).
- **Position in the initiative:** change 3 of 24 in the full-platform roadmap.
  Change 4 (billing-bridge) reuses this change's update-lifecycle shape (ADR-0010);
  changes 19–23 (Studio cockpit, Project Portal) consume the projection API and
  the state-change events; change 12 builds the inventory agent over this
  change's OpenAPI contract. This change builds the component and the simulator;
  it builds none of those.
- **Board decisions confirmed by this design:** m-0301 (inventory-sync owns the
  update lifecycle; the fulfillment step submits instructions over sync + async
  entries), m-0302 (two event families: `InventoryUpdateStateChangeEvent` for
  instruction transitions + TMF637/638/639 `StateChangeEvent`s for confirmed
  projection changes), m-0303 (source-of-truth is a per-type assignment owned by
  inventory-sync, pointing at a registered integration-hub system), m-0304
  (scope = component + TMF-shaped inventory simulator; billing/agent/UI
  deferred).
- **Board resolution m-0027/m-0028 (still standing):** each publisher owns a
  component-prefixed outbox table in the shared DSQL cluster; the hub sweeper
  iterates the CDK-maintained `GALAXY_OUTBOX_TABLES` registry. This change adds
  `inventory_sync_outbox` to that registry.

## Goals / Non-Goals

**Goals (design-level):**

- A TMF630-style Galaxy-extension API (`inventoryUpdate`, projection,
  source-of-truth assignment, fallout) served by one Python service on the
  delivered `galaxy_common` patterns, with TMF630 conventions (paging, totals
  headers, `fields=`, merge-patch, TMF `Error` bodies).
- **Dual entry, one idempotent handler:** sync REST create and an async SQS
  channel both run one accept path; dedupe on `Idempotency-Key` (caller retry)
  **and** a global unique key constraint (cross-entry, cross-principal) so a
  duplicate on either entry never creates a second instruction.
- Per-type source-of-truth assignment (product | service | resource) naming a
  registered integration-hub system; switching redirects subsequent updates
  with no code change; unassigned type → TMF 400 at submission, no instruction.
- The full instruction lifecycle `accepted → sent → confirmed | failed`,
  `cancelled` before dispatch, with bounded retries on the same idempotency
  key, a polling fallback for late confirmations, fallout on exhaustion, and
  operator retry — without a durable execution (ADR-0010).
- A local projection updated **only after** source-of-truth confirmation,
  queryable by order, order item, site and inventory type, carrying the last
  confirmed state, the confirmation timestamp and the in-flight update.
- Cancellation before dispatch vs termination after the point of no return,
  with the PONR fact reported, never silently dropped.
- The four event types the spec names (one instruction-tracking event + the
  three TMF inventory state-change events), written through the transactional
  outbox and published via the hub boundary (ADR-0001/0003/0004).
- An inventory simulator standing in for all three inventory sources of truth
  in TMF637/638/639-conformant shapes, with idempotent application, the four
  scripted scenarios, retrievable state/history and an admin-protected control
  API (ADR-0008 shape).

**Non-Goals:**

- No billing activation or charge start/stop (change 4); no UI (changes 19–23);
  no agent or MCP tooling (change 12) — the OpenAPI contract is kept strictly
  TMF630-conformant so it doubles as the future tool surface.
- No pull-based reconciliation or bulk backfill from the sources of truth
  (update-driven only; a future change).
- No southbound TMF640/TMF652 usage for inventory; no non-TMF inventory-system
  mappings (the hub supports them; this change assumes TMF-conformant sources
  of truth, so the hub mapping for these systems is identity).
- inventory-sync never decides fulfillment semantics: the plan-item inventory
  step (orchestration, change 6) decides **when** an update is needed and
  submits the instruction; this change never derives updates from order events.
- No new platform machinery: bus, publish boundary, sweeper, idempotency table,
  DSQL cluster, policy store and Cognito are consumed as-is.

## Decisions

- **D1 — One service, one HTTP API, two entry Lambdas over one handler module.**
  `services/inventory-sync` exposes one HTTP API
  (`galaxy-dev-inventory-sync`, base path
  `/tmf-api/inventorySyncManagement/v5` — a Galaxy-extension namespace in
  TMF630 style, since Galaxy owns none of TMF637/638/639), dispatched by a
  router Lambda; auth is handler-side (`tmf_handler`) so 401s keep the TMF
  `Error` body. The async entry is a second Lambda (SQS event source) importing
  the **same** accept module — the exact product-ordering topology (its D1/D2).
  *Alternative rejected:* one Lambda with both triggers — mixes concurrency and
  deployment concerns for zero benefit at showcase scale.
- **D2 — The async channel is a standard SQS queue + DLQ (`maxReceiveCount` 5)
  with an SQS event-source consumer.** Message contract: `MessageBody` = the
  `inventoryUpdate` instruction JSON, `MessageAttributes` = `Idempotency-Key`,
  `X-Correlation-Id` (the product-ordering intake contract, reused). Standard
  (not FIFO) queue: no per-order ordering requirement; the unique-key guard
  (D3) makes out-of-order duplicates safe. Error classification is layered
  (AGENTS.md §2.4): **permanent** rejections (TMF 400/404/409 — invalid
  payload, unassigned type, state conflict) are logged and acked; **transient**
  failures (hub 5xx, DSQL/OCC exhaustion) raise → redelivery → DLQ after 5
  attempts, where the change-19 Studio redrive picks them up.
- **D3 — Cross-entry dedupe: DSQL `UNIQUE(idempotency_key)` global guard +
  Powertools `Idempotency-Key` (principal-scoped) fast path.** The
  `IdempotencyGateway` covers the same caller retrying the same key on the sync
  entry; the `idempotency_key` unique constraint on `inventory_update` is the
  **cross-entry, cross-principal** guard (the async consumer's principal
  differs from the submitter's). Both feed one `accept_inventory_update`
  handler: key hit → original result; unique violation → load and return the
  original instruction (201-shaped, no second instruction). A failed command
  does not consume its key (delivered gateway behavior). Key collisions across
  different submitters are accepted: the submitter family is one component
  (the fulfillment step / order operations), and a collision returns the
  original result by definition. *Alternative rejected:* dedupe purely on
  `Idempotency-Key` — principal-scoped, cannot dedupe a sync submission against
  an async one under a different principal (the spec requires it).
- **D4 — Source-of-truth assignment is owned by inventory-sync (confirms
  m-0303), pointing at a registered integration-hub system.** A TMF630-style
  assignment resource, one entry per inventory type (product | service |
  resource), names the registry entry id that is the source of truth for that
  type; changing it (admin/order-operations) redirects subsequent updates with
  no code change. Resolution happens at submission: unassigned type → TMF 400
  naming the type, **no instruction created** (the spec's scenario). The
  integration-hub registry stays the single place holding endpoints/auth/secrets;
  inventory-sync only points at a registry entry and never holds a URL,
  credential or mapping. *Alternative rejected:* an inventory-type field on the
  hub registry — crosses a capability boundary and needs an integration-hub
  spec delta this change is scoped to avoid.
- **D5 — Dispatch goes through the integration hub's invoke seam; the seam is
  a three-part contract inventory-sync requires from the hub (skeleton change
  7):**
  1. **Invoke:** `invoke(systemId, operation, payload, idempotencyKey,
     correlationId)` → `ConnectorResult{status: completed | accepted | failed,
     externalRef, data, error}`. For inventory updates the operation applies a
     TMF637/638/639-shaped update (identity mapping — the sources of truth are
     TMF-conformant); the hub applies the registry entry's timeout, retry
     policy, rate limit and SSRF guard, and forwards the caller's idempotency
     key so the SoT applies exactly once.
  2. **Confirmation delivery for `accepted` results (callback transport):** the
     hub delivers the connector completion to a registered callback URL — for
     inventory-sync, an internal signed endpoint `POST /callbacks/inventory-sync`
     (HMAC, mirroring the hub's own callback-receiver pattern), carrying the
     external ref, the confirmation id and the result.
  3. **Polling fallback:** the hub exposes a status operation inventory-sync
     can invoke with the external ref (the SoT's update/inventory-item state),
     so a late confirmation is retrievable without a callback (the
     `late-confirm` scenario).
  Until the hub is delivered, the build uses a **test-scoped hub stub**
  implementing exactly this seam (ADR-0008 pattern 3); when skeleton change 7
  lands, the stub is retired and the dispatch adapter is repointed — the only
  code that touches the hub is that adapter. *Alternative rejected:* calling
  the simulator directly — bypasses the registry, SSRF guard and the
  simulator→live swap that is the showcase's core claim (AGENTS.md §2.3).
- **D6 — The instruction lifecycle runs as plain Lambdas plus a reconciliation
  sweeper, not a durable execution (ADR-0010).** Inventory updates are
  seconds-to-minutes with bounded retries — not weeks like plan items — and the
  hub's durable-callback machinery is designed for plan-item waits. The
  lifecycle is driven by: (a) the accept handler's **inline dispatch attempt**
  (bounded by the registry read timeout) right after the accept transaction;
  (b) **confirmation handling** from the sync response, the hub's signed
  callback, or the sweeper's poll; (c) a **scheduled reconciliation sweeper**
  (EventBridge Scheduler, ~1-minute cadence) that scans `sent` instructions
  past the confirmation deadline and, per instruction: polls the SoT first
  (polling fallback), then re-dispatches with the **same idempotency key**
  while attempts remain, then marks `failed` + records fallout when the policy
  is exhausted. Retry policy is owned by inventory-sync (bounded attempts with
  backoff, configured per deployment); the hub connector does at most one
  immediate connection retry — retry ownership stays layered (AGENTS.md §2.4),
  never two layers at once. *Alternatives rejected:* a durable execution per
  instruction (ADR-0010 — overkill for minutes-scale work, couples to the
  1-year-rollover machinery meant for plan items); an SQS delay-queue retry
  chain (scatters retry state across queues; polling fallback and operator
  retry become hand-rolled).
- **D7 — Confirmation handling is a guarded transition; the projection updates
  in the same transaction as the confirmation, and redelivery is a no-op.**
  Only `sent → confirmed` is allowed; the confirmation is idempotent on the
  confirmation identifier by construction (a redelivered confirmation finds the
  instruction already `confirmed` → 200 no-op, no second projection change, no
  second event). The confirmation transaction writes: instruction state, the
  projection entry (state `active`/`terminated`, `last_confirmed_at`, in-flight
  ref cleared) and the outbox row for the TMF state-change event — atomically,
  so the projection is never ahead of, or behind, the confirmed fact. A failed
  or cancelled update never touches the confirmed state (spec scenarios).
- **D8 — Cancellation before dispatch cancels; after dispatch (PONR) it is
  reported past the point of no return, and termination is a new instruction.**
  `POST /inventoryUpdate/{id}/cancel` (sync, order-operations): `accepted` →
  `cancelled`, no call made, projection unchanged; `sent`/`confirmed`/`failed`
  → TMF 409 reporting past PONR, instruction unchanged. The PONR fact is
  **dispatch**, owned here because the lifecycle is owned here (unlike
  product-ordering, where PONR belongs to orchestration — an inventory update
  is not a plan item). Termination is **not** a recall: when the order is
  cancelled after confirmation, the fulfillment step submits a new instruction
  with action `terminate` (same accept path, its own idempotency key); on
  confirmation the projection moves to `terminated` and the type's
  state-change event fires. inventory-sync never decides order cancellation —
  it receives instructions (confirms m-0301).
- **D9 — Events via the transactional outbox and the hub boundary (ADR-0001),
  table `inventory_sync_outbox`, dedicated M2M publisher identity
  (ADR-0003/0004) — confirms m-0302.** Every committed instruction state
  change (including the initial `accepted`) writes the outbox row in the same
  DSQL transaction (`OutboxWriter`) and publishes right after commit via
  `HubPublisher`; publish failure is absorbed (log + metric) and the hub
  sweeper recovers (at-least-once; consumers dedupe on `eventId`).
  `inventory_sync_outbox` joins `GALAXY_OUTBOX_TABLES` (additive). The
  publisher identity is a new `PUBLISHER_REGISTRY` entry
  (`galaxy-dev-inventory-sync-m2m`) whose client id joins the hub audience
  automatically; the Cedar publish binding pins it to
  `sourceComponent == "inventory-sync"`. All four event types are
  **order-scoped**: `orderid` and `correlationid` extensions required,
  `source` = `urn:galaxy:inventory-sync`; `subject` = the instruction id
  (`InventoryUpdateStateChangeEvent`) or the projection entry id (the three
  TMF state-change events). Exactly one event per committed transition, zero
  for rejected ones; retries within `sent` emit no event (the state does not
  change).
- **D10 — AuthN/AuthZ: handler-side JWT; two fail-closed Cedar actions; reads
  auth-only.** `submitInventoryUpdate` gates every command on the instruction
  lifecycle (submit, cancel, retry) — granted to the order-operations role and
  to system clients (the future orchestration caller's machine credential,
  pinned by client id, the publish-binding pattern); `manageInventoryAssignment`
  gates assignment changes — granted to admin and order-operations only (system
  clients are deliberately excluded: a machine never repoints a source of
  truth). Deny → 403 + audit; VP unavailable → 503 fail closed. Projection,
  instruction and assignment **reads** require a valid token and no Cedar call
  (same posture as product-catalog D8 / product-ordering D12 — customer-scoped
  visibility arrives with the UIs, changes 19–23). inventory-sync's
  `GALAXY_AUTH_AUDIENCE` = PKCE web client + the submitter system client ids.
- **D11 — The inventory simulator repeats the delivered ADR-0008 shape, with
  TMF637/638/639-conformant endpoints.** Standalone stack
  (`Galaxy-dev-InventorySimulator`) with its own API Gateway HTTP API and
  router Lambda; ephemeral run state in a simulator-owned DynamoDB single table
  (on-demand, TTL; config, seeded inventory items, update records); control API
  under `/_sim/inventory` (scenario selection, config, reset, update history)
  admin-protected handler-side (Cognito JWT + the delivered `admin` role; no
  new Cedar policy); deterministic seeded scenarios (`happy-path`, `reject`,
  `timeout`, `late-confirm`) replaying identically per seed. **Deviation from
  the simulators baseline's "vendor-like, not TMF" posture, deliberate:** the
  inventory sources of truth are assumed TMF-conformant (proposal assumption),
  so the simulator exposes TMF637/638/639 shapes directly and the hub mapping
  is identity — the delta spec requires it, and it is what makes "a live
  TMF-conformant system replaces the simulator with no platform change" true.
  The simulator publishes **no** hub events (CPQ precedent): confirmations go
  through the response or the callback only. It needs no M2M client (it is a
  target, not a client); its callbacks to the hub's callback receiver are
  HMAC-signed with the **registry entry's callback secret** in the hub-managed
  namespace `galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`
  (Secrets Manager, scoped read for the simulator's role). The simulator
  **never** holds the receiver secret that authenticates confirmations to
  inventory-sync's `POST /callbacks/inventory-sync` — the two legs use
  distinct secrets (§4.2, §9, §10; threat-model TM-IS-01 fix).
- **D12 — No new platform machinery.** Everything platform-side is consumed
  as-is; the only touches to existing stacks are **additive** (ComponentIdentities
  registry entry, EventHub sweeper registry entry, Identity Cedar-schema actions,
  new Cedar policies in this change's own stack).

## Risks / Trade-offs

- **[The integration hub is not delivered yet (skeleton change 7)]** → the
  dispatch adapter (D5) is the single seam; the build uses a test-scoped hub
  stub implementing the three-part contract, retired when the real hub lands
  (ADR-0008 pattern). If the factory schedules the build before change 7, the
  stub keeps the change independently deliverable; if after, the stub is
  skipped. Either way no spec changes.
- **[Sweeper cadence bounds timeout-detection latency]** → a timed-out update
  is detected within ~1 interval + backoff, not instantly. Accepted at showcase
  scale; the interval is configuration (LLD). The sync-response and callback
  paths have no such delay.
- **[Cross-entry idempotency-key uniqueness is global]** → two genuinely
  different updates submitted under the same key string by different submitters
  would collide (the second returns the original result). Accepted: the
  submitter family is one component (fulfillment step / order operations) and
  keys are caller-chosen; the spec's cross-entry scenario requires exactly this
  guard.
- **[A failed update leaves a `pending` projection entry with no in-flight
  ref]** → the entry exists (created at submission) but carries no confirmed
  state. This is the spec's chosen semantics ("`pending` before the first
  confirmation"; "failed update does not change the confirmed state"); the ops
  cockpit (change 19) surfaces failed instructions from the instruction/fallout
  collections, not the projection.
- **[The simulator's TMF shape deviates from the simulators baseline's
  "vendor-like" posture]** → deliberate (D11): the inventory SoT is
  TMF-conformant by assumption, and the delta spec requires conformant
  endpoints. The baseline is refined on delivery by this change's spec delta.
- **[Event-hub eventType-filter caveat (board m-0082)]** → listeners in this
  change's scenarios register with `component=inventory-sync` (the reliable
  pattern); the caveat is tracked by event-hub (change 1), not worked around.
- **[OCC conflicts on concurrent confirmation vs retry vs cancel]** →
  whole-transaction bounded jittered retry (py-common, 5 attempts); the guarded
  transition (D7) re-validates against the fresh state on retry, so a lost race
  becomes a clean no-op or 409, never a double projection change or double
  event.
- **[Cancel can win the race against an in-flight inline dispatch]**
  (threat-model TM-IS-02) → the inline dispatch runs after the accept commit,
  bounded by the registry read timeout (seconds). A cancel arriving in that
  window wins the `accepted → cancelled` guard; the dispatch's later
  `completed` result then fails the guarded confirmation transition against
  `cancelled` — but the source of truth **has** applied the update. The
  divergence is **not silent**: whenever a guarded confirmation transition
  (inline dispatch, callback or poll — §3.6) finds the instruction `cancelled`,
  the handler records it — structured log + `InventorySyncDivergence` metric +
  a fallout item (`sot-applied-instruction-cancelled`, naming the order item
  and system) — with no projection change and no state-change event. Ops sees
  "SoT applied while Galaxy cancelled" in the fallout queue. Pull-based
  reconciliation remains out of scope (Non-Goals); the fallout item is the
  forward obligation's hook for it.
- **[Two callback-HMAC secrets, not one]** (threat-model TM-IS-01 fix) → the
  simulator→hub-receiver leg uses the registry entry's callback secret
  (hub-managed namespace), the hub/stub→inventory-sync leg uses a distinct
  receiver secret held only by the hub/stub and the API function. One extra
  secret (~$0.40/month) buys the invariant that no external system can sign a
  confirmation to the public callback endpoint.
- **[Secrets Manager cost]** → this change adds the M2M client secret, the
  receiver callback secret, the registry entry's callback secret and the
  simulator API key: ~$1.60/month total (ADR-0003 category, already accepted).
  No hourly-charged service is introduced.

## Migration Plan

All changes are **additive**; no existing table, policy or stack behavior
changes.

0. **(Dependency, outside this change)** Skeleton changes 6–7 (orchestration,
   integration-hub) delivered for the production seam; until then the build
   uses the test-scoped hub stub (D5) and the test harness as the instruction
   submitter. The demo story runs against the stub/simulator exactly as
   specified.
1. **ComponentIdentities (additive):** add the `inventory-sync` entry to
   `PUBLISHER_REGISTRY` (`galaxy-dev-inventory-sync-m2m`, secret
   `galaxy/dev/inventory-sync/m2m-client-secret`); its client id joins the hub's
   `GALAXY_AUTH_AUDIENCE` automatically.
2. **Identity (additive):** register
   `GalaxyIdentity::Action::"submitInventoryUpdate"` and
   `GalaxyIdentity::Action::"manageInventoryAssignment"` in
   `buildCedarSchema()` (the TM-SC-5 pattern).
3. **EventHub (additive):** `GALAXY_OUTBOX_TABLES` gains
   `inventory_sync_outbox` (regex-validated before interpolation).
4. **Deploy `Galaxy-dev-InventorySimulator`:** HTTP API + router Lambda +
   `inventory-simulator-state` DynamoDB table + `/_sim/inventory` control API;
   seeded inventory items; register it in the hub registry (or the stub's
   registry) as the source of truth for product and service inventory.
5. **Deploy `Galaxy-dev-InventorySync`:** HTTP API + router Lambda + SQS intake
   queue + DLQ + consumer Lambda + reconciliation-sweeper Lambda (Scheduler
   rule); DSQL migrations (`inventory_update`, `inventory_projection`,
   `inventory_assignment`, `inventory_fallout`, `inventory_sync_outbox`);
   Cedar policies (submit grant for order-operations + the system client,
   assignment grant for admin/order-operations, publish binding pinning the
   publisher client); seed the three assignments.
6. **Smoke:** unauthenticated submit → TMF 401; unauthorized caller → 403;
   submit with no assignment for the type → 400 naming the type, no
   instruction; `happy-path` submit → 201 `accepted` → `sent` → `confirmed`,
   projection `active` + timestamp, `InventoryUpdateStateChangeEvent` and
   `ProductStateChangeEvent` on the bus (listener with `component=inventory-sync`);
   duplicate `Idempotency-Key` over the **other** entry → original result, one
   instruction; `reject` scenario → `failed` + fallout item naming the order
   item, system and reason, projection unchanged; operator retry → `confirmed`,
   fallout resolved; `timeout` scenario → retried with the same key;
   `late-confirm` scenario → polling fallback retrieves the confirmation,
   applied exactly once; cancel an `accepted` instruction → `cancelled`, no
   call; cancel a `sent` instruction → 409 past PONR; termination instruction
   after confirmation → projection `terminated` + the type's state-change
   event; switch the product assignment to a second registered system →
   subsequent updates go to the new system, none to the old; unauthorized
   assignment change → 403, unchanged.
7. **Rollback:** `cdk destroy` the two new stacks and revert the three additive
   entries. No data migration exists to reverse; all tables are new and nothing
   else reads them yet. The dedicated M2M client + secret are retained after
   destroy (provisioner Delete is a no-op) — remove explicitly per the teardown
   runbook.

## Open Questions

- Exact Galaxy-extension resource paths and field names
  (`inventoryUpdate`, projection, assignment, fallout) and the TMF637/638/639
  v4 outbound shapes — contract stage; does not change the specs.
- Default retry policy values (attempts, backoff) and the confirmation deadline
  — configuration; both satisfy the spec's "configured policy".
- Whether the assignment resource is replaced via `PUT` or `PATCH`
  (merge-patch) — contract stage; the spec only requires the observable
  switch.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. The
integration hub is **planned** (skeleton change 7) — shown as the seam with a
test-scoped stub until it lands. Planned consumers (changes 6/12/19–23) are
dashed. The inventory simulator is an external system (simulated), deployed
like one (ADR-0008).

```mermaid
graph TD
    subgraph Callers ["Callers"]
        ORCH["🧮 orchestration plan item<br/>inventory step — future submitter<br/>(skeleton change 6)"]
        OPS["🧑‍💼 order operations / admin<br/>cancel, retry, assignment<br/>(via Studio later)"]
        TH["🧪 Test harness<br/>submit / cancel / retry<br/>(until change 6)"]
    end

    subgraph NewIS ["☁️ Galaxy-dev-InventorySync — [new]"]
        ISAPI["🌐 galaxy-dev-inventory-sync<br/>API Gateway HTTP API"]
        ISFN["🧩 router Lambda<br/>Python 3.13, galaxy_common"]
        ISCFN["📥 consumer Lambda<br/>(SQS ESM, same handler)"]
        ISQ[["📥 inventory-update-intake queue<br/>+ DLQ (maxReceiveCount 5)"]]
        ISSW["⏰ reconciliation sweeper Lambda<br/>(EventBridge Scheduler, ~1 min)"]
        ISDB[("🗄️ inventory_update<br/>inventory_projection<br/>inventory_assignment<br/>inventory_fallout<br/>inventory_sync_outbox — DSQL")]
    end

    subgraph NewSim ["☁️ Galaxy-dev-InventorySimulator — [new] (external system, simulated)"]
        SIMAPI["🌐 galaxy-dev-inventory-simulator<br/>API Gateway HTTP API"]
        SIMFN["🧩 router Lambda"]
        SIMDB[("🗄️ inventory-simulator-state<br/>DynamoDB on-demand + TTL")]
    end

    subgraph Planned ["Planned seam — skeleton change 7"]
        IHUB["🔀 integration-hub<br/>registry + connectors +<br/>callback receiver<br/>(test-scoped stub until delivered)"]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M + receiver callback<br/>+ registry callback secrets"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
        CI["🪪 ComponentIdentities<br/>M2M registry<br/>(additive entry)"]
    end

    TH -->|HTTPS + Bearer JWT<br/>+ Idempotency-Key| ISAPI
    OPS -->|HTTPS + Bearer JWT| ISAPI
    ORCH -.->|HTTPS + Bearer M2M JWT| ISAPI
    ORCH -.->|SendMessage| ISQ
    ISAPI -->|proxy| ISFN
    ISQ -->|ESM| ISCFN
    ISFN -->|one idempotent handler| ISCFN
    ISFN -->|JWT verify JWKS RS256| COG
    ISFN -->|IsAuthorized fail closed| VP
    ISFN -->|SQL via IAM auth token| FDB
    ISDB --- FDB
    ISFN -->|idempotency Get/Put| IDEM
    ISFN -->|token exchange, secret read| SEC
    ISFN -->|invoke: apply update<br/>+ status poll| IHUB
    ISSW -->|poll / re-dispatch<br/>sent instructions| IHUB
    IHUB -->|HTTPS + registry auth| SIMAPI
    SIMAPI --> SIMFN --> SIMDB
    SIMFN -.->|signed callback<br/>POST /callbacks/inventory-sync| ISFN
    ISFN -->|POST /publish after commit,<br/>M2M token| HUB
    HUB -->|PutEvents validated| BUS
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += inventory_sync_outbox| ISDB
    BUS -.->|rule match, per-listener queue| LSN["🔭 future listeners<br/>changes 12, 19–23"]
    CI -.->|deploys: publisher client + secret| SEC
    CI -.->|deploys: client id → GALAXY_AUTH_AUDIENCE| HUB

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class ISAPI,ISFN,ISCFN,ISQ,ISSW,ISDB,SIMAPI,SIMFN,SIMDB new
    class COG,VP,FDB,IDEM,SEC,HUB,BUS,CI existing
    class ORCH,LSN,IHUB planned
```

**Deployment view.** Two new stacks plus three additive entries, in this deploy
order:

```text
Foundation → Identity → ComponentIdentities → EventHub → … → InventorySimulator
                                                    … → InventorySync
```

- **`Galaxy-dev-ComponentIdentities`** (additive) — one new
  `PUBLISHER_REGISTRY` entry (D9).
- **`Galaxy-dev-Identity`** (additive) — the two Cedar-schema action
  registrations (D10).
- **`Galaxy-dev-EventHub`** (additive) — `GALAXY_OUTBOX_TABLES` gains
  `inventory_sync_outbox` (D9).
- **`Galaxy-dev-InventorySimulator`** (new) — HTTP API, router Lambda,
  DynamoDB run-state table, control API (D11). Independent of InventorySync.
- **`Galaxy-dev-InventorySync`** (new) — HTTP API, router Lambda, SQS queue +
  DLQ + consumer Lambda, sweeper Lambda + Scheduler rule, DSQL-migration custom
  resource, the three Cedar policies. It consumes `hubPublishUrl` from EventHub
  and its client id from ComponentIdentities.

Everything is deployed to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambda.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `inventory-sync` **[new]** | Inventory-update lifecycle end to end: accept instructions (sync + async, one idempotent handler), per-type source-of-truth assignment, dispatch through the hub, confirmation tracking (response / callback / poll), local projection updated only after confirmation, bounded retries → fallout, operator retry, cancellation before dispatch vs termination after PONR, outbox events | Galaxy-extension API in TMF630 style (base path `/tmf-api/inventorySyncManagement/v5`): `inventoryUpdate`, projection collection, source-of-truth assignment, fallout. **Outbound shapes:** TMF637 v4 `productInventory`, TMF638 v4 `serviceInventory`, TMF639 v4 `resourceInventory` — Galaxy is the updater/client, never the owner | `inventory-sync` |
| `integration-hub` (planned, skeleton 7; stub until then) | Registry entry for the inventory system(s); connector transports (sync / callback / poll); SSRF guard; callback receiver delivering signed confirmations | TMF652/TMF640 southbound where supported (not used here — identity mapping) | `integration-hub` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, outbox sweeper recovery | TMF688 v4 (`POST /publish`, hub/listener) | `event-hub` |
| `identity-access` (delivered) | JWT authentication, Cedar authorization (two new actions) | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `simulators/inventory` **[new]** | Stands in for the product/service/resource inventory sources of truth: TMF637/638/639-conformant endpoints, idempotent application, scripted scenarios, state + update history, admin-protected control API; publishes no hub events | TMF637/638/639 v4 shapes as a **target**; own contract in `contracts/openapi/simulators/inventory.yaml` | `simulators` |
| `orchestration` (skeleton 6, planned) | **Future submitter:** the plan-item inventory step decides when an update is needed and submits activation/termination instructions; may wait on `InventoryUpdateStateChangeEvent` | TMF701 (its own API) | `orchestration` |
| Studio ops cockpit / Project Portal (changes 19–23, planned) | **Future consumers:** fallout queue, projection reads, state-change event feeds | — | `studio`, `project-portal` |

### Key flows

**Flow 1 — Sync path: submit, dispatch, confirm (happy path, sync transport).**

```mermaid
sequenceDiagram
    participant TH as 🧪 Test harness / orchestration (future)
    participant API as 🌐 galaxy-dev-inventory-sync
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL (shared cluster)
    participant HUB as 🔀 integration-hub (stub until change 7)
    participant SIM as 📦 inventory simulator

    TH->>API: POST /inventoryUpdate + Bearer JWT<br/>+ Idempotency-Key (key-1)
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>TH: 401 TMF Error
    end
    FN->>VP: IsAuthorized submitInventoryUpdate (fail closed)
    alt Cedar denies
        FN-->>TH: 403 TMF Error + denied audit entry
    end
    FN->>FN: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>TH: original 201 + same instruction id
    end
    FN->>DB: read assignment for inventory type
    alt no source of truth assigned
        FN-->>TH: 400 TMF Error naming the type; NO instruction created
    end
    FN->>DB: transaction: INSERT inventory_update (state accepted)<br/>+ projection entry (pending, in-flight ref)<br/>+ OutboxWriter(InventoryUpdateStateChangeEvent) — same transaction
    alt idempotency_key unique violation (cross-entry duplicate)
        FN->>DB: load the original instruction
        FN-->>TH: original result (201-shaped); no second instruction
    end
    DB-->>FN: committed
    FN->>FN: HubPublisher.publish after commit (failure absorbed)
    FN-->>TH: 201 + Location + body (id, href, @type, state accepted)
    FN->>HUB: invoke(assigned system, applyUpdate,<br/>TMF637/638/639 payload, key-1, correlation)
    HUB->>SIM: HTTPS + registry auth (SSRF-guarded)
    SIM-->>HUB: confirmation (sync transport)
    HUB-->>FN: ConnectorResult completed
    FN->>DB: transaction: instruction → confirmed<br/>+ projection → active + last_confirmed_at,<br/>in-flight cleared + OutboxWriter(ProductStateChangeEvent)
    FN->>HUB: publish after commit
```

**Flow 2 — Async path: the same instruction over the queue, callback transport
with polling fallback.**

```mermaid
sequenceDiagram
    participant SUB as 🧮 Submitter (fulfillment step / harness)
    participant Q as 📥 inventory-update-intake queue (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔀 integration-hub
    participant SIM as 📦 inventory simulator
    participant SW as ⏰ reconciliation sweeper

    SUB->>Q: SendMessage: body = inventoryUpdate JSON,<br/>attributes = Idempotency-Key, X-Correlation-Id
    Q->>FN: ESM batch (same idempotent handler as flow 1)
    FN->>DB: accept: idempotency_key unique guard (as flow 1)
    alt duplicate key (e.g. synced earlier)
        FN->>FN: resolve to the original instruction —<br/>"receives the result of the original"; ack
    end
    FN->>DB: transaction: instruction accepted + projection pending + outbox
    FN->>HUB: invoke (callback transport)
    HUB-->>FN: ConnectorResult accepted (externalRef ext-1)
    FN->>DB: instruction → sent + outbox(event)
    FN-->>Q: ack (permanent 400/404/409 → logged + acked;<br/>transient → raise → redelivery → DLQ after 5)
    alt confirmation callback arrives in time
        SIM->>HUB: POST /callbacks/{systemId} (HMAC)
        HUB->>FN: POST /callbacks/inventory-sync (signed)<br/>{externalRef, confirmationId, result}
        FN->>DB: guarded transition sent → confirmed<br/>+ projection + outbox (redelivery → no-op)
    else late-confirm: callback later than the deadline
        SW->>HUB: poll status by externalRef (deadline passed)
        HUB->>SIM: GET update status
        SIM-->>HUB: confirmed
        HUB-->>SW: result
        SW->>DB: same guarded confirmation path — applied exactly once
    end
```

**Flow 3 — Main failure paths: reject, timeout → bounded retries → fallout,
operator retry.**

```mermaid
sequenceDiagram
    participant TH as 🧪 Caller / operator
    participant FN as 🧩 router / consumer Lambda
    participant SW as ⏰ reconciliation sweeper
    participant HUB as 🔀 integration-hub
    participant SIM as 📦 inventory simulator (scenario)
    participant DB as 🗄️ DSQL

    Note over TH,DB: A — reject scenario (non-retryable)
    TH->>FN: submit (scenario: reject)
    FN->>HUB: invoke
    HUB->>SIM: apply update
    SIM-->>HUB: TMF-shaped error (validation/state rejection)
    HUB-->>FN: ConnectorResult failed (non-retryable)
    FN->>DB: instruction → failed + fallout item<br/>(order item, system, reason) + outbox(event)<br/>projection confirmed state UNCHANGED
    FN-->>TH: instruction failed; fallout retrievable

    Note over TH,DB: B — timeout scenario (retryable, bounded)
    SW->>DB: scan sent instructions past confirmation deadline
    SW->>HUB: poll status first (polling fallback)
    HUB-->>SW: not confirmed, attempt 1 of N
    SW->>HUB: re-dispatch with the SAME idempotency key
    HUB->>SIM: apply update (timeout scenario: no response)
    HUB--xSW: read timeout
    Note over SW,DB: attempts exhausted → instruction failed<br/>+ fallout item + event; projection unchanged

    Note over TH,DB: C — operator retries a failed update
    TH->>FN: POST /inventoryUpdate/{id}/retry (order-operations)
    FN->>DB: attempts reset; instruction → sent + outbox(event)
    FN->>HUB: re-dispatch (same key) — SoT applies exactly once
    HUB-->>FN: confirmed
    FN->>DB: confirmed + projection + fallout resolved + events
    TH->>FN: retry by an unauthorized caller
    FN-->>TH: 403 TMF Error; update unchanged
```

**Flow 4 — Cancellation before dispatch vs termination after PONR.**

```mermaid
sequenceDiagram
    participant TH as 🧪 Caller (order operations / fulfillment step)
    participant FN as 🧩 router Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔀 integration-hub
    participant SIM as 📦 inventory simulator

    Note over TH,SIM: A — cancel before dispatch
    TH->>FN: POST /inventoryUpdate/{id}/cancel (state accepted)
    FN->>DB: guarded transition accepted → cancelled<br/>+ outbox(event); NO call to the SoT;<br/>projection in-flight cleared, confirmed state unchanged
    FN-->>TH: 200 cancelled

    Note over TH,SIM: B — cancel after dispatch (PONR)
    TH->>FN: POST /inventoryUpdate/{id}/cancel (state sent)
    FN-->>TH: 409 TMF Error reporting past the point of no return;<br/>instruction unchanged; if it confirms, termination follows

    Note over TH,SIM: C — order cancelled after confirmation → termination
    TH->>FN: POST /inventoryUpdate (action: terminate, oi-1,<br/>new Idempotency-Key)
    FN->>DB: new instruction accepted
    FN->>HUB: invoke terminate update
    HUB->>SIM: apply termination
    SIM-->>HUB: confirmation
    HUB-->>FN: completed
    FN->>DB: confirmed + projection → terminated,<br/>new last_confirmed_at + OutboxWriter(type StateChangeEvent)
    FN-->>TH: instruction confirmed; projection terminated
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.inventory-sync.InventoryUpdateStateChangeEvent` | `inventory-sync` (outbox → hub boundary) | Any hub-registered listener; future: orchestration waits on `confirmed` (change 6), Studio cockpit (change 19) | Announce every committed instruction state transition (accepted, sent, confirmed, failed, cancelled) — the Galaxy-internal tracking event (m-0302) |
| Produced | `galaxy.inventory-sync.ProductStateChangeEvent` | `inventory-sync` | Any listener; future: Project Portal projections (changes 20–23), inventory agent (change 12) | Announce a confirmed product-inventory state change (`active` / `terminated`) — the TMF637 event name |
| Produced | `galaxy.inventory-sync.ServiceStateChangeEvent` | `inventory-sync` | as above | The TMF638 equivalent for service inventory |
| Produced | `galaxy.inventory-sync.ResourceStateChangeEvent` | `inventory-sync` | as above | The TMF639 equivalent for resource inventory |
| Consumed | — | — | — | This change consumes **no bus events**. The async submission channel is the SQS intake queue (a command channel, D2), not a bus subscription; confirmations arrive via the hub's response/callback/poll (D5), never the bus |

Envelope invariants (enforced at the hub boundary, ADR-0001; hub ruling m-0025):
all four types are **order-scoped** — `subject` = the instruction id (tracking
event) or the projection entry id (state-change events), `orderid` and
`correlationid` extensions required and preserved end to end; `source` =
`urn:galaxy:inventory-sync`; `data.eventId` == envelope `id` (consumers dedupe
on it); exactly one event per committed transition, zero for rejected ones.
Contract: a new `contracts/asyncapi/inventory-sync.yaml` referencing the
platform envelope in `contracts/asyncapi/event-hub.yaml` (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `inventory_update` (id, `idempotency_key` **UNIQUE**, inventory type, action, order ref, order-item ref, site ref, payload jsonb, state text + CHECK, attempts, assigned system ref, external ref, last error, timestamps) | `inventory-sync` | `state` text + CHECK (DSQL has no CREATE TYPE); async index on `state` and on `(state, deadline)` for the sweeper scan; **no TTL** — instructions are audit-relevant |
| `inventory_projection` (order ref, order-item ref, site ref, inventory type, state `pending`/`active`/`terminated`, `last_confirmed_at`, in-flight update ref) | `inventory-sync` | grain: one entry per (order item, inventory type, site); unique key on that grain (site sentinel for typeless entries); written only by the confirmation transaction (D7); async indexes on order, order-item, site, type |
| `inventory_assignment` (inventory type PK, assigned system ref, updated-at) | `inventory-sync` | one row per type; the type → registry-entry mapping (m-0303); seeded with the three types (unassigned marker allowed) |
| `inventory_fallout` (instruction ref, order-item ref, system ref, reason, state open/resolved) | `inventory-sync` | the ops queue; resolved on operator-retry confirmation; retrievable as a collection |
| `inventory_sync_outbox` | `inventory-sync` | py-common `OUTBOX_DDL` shape, renamed per m-0027; the hub sweeper reads it via the registry |
| `inventory-simulator-state` (DynamoDB single table: config, seeded items, update records) | `simulators/inventory` | ephemeral run state per ADR-0008 (on-demand + TTL, reset = delete-and-reseed); nobody else reads it |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys via the delivered `IdempotencyGateway` |
| integration-hub registry entries | `integration-hub` (when delivered) | inventory-sync points at entry ids only; never holds URLs/credentials |
| `identity_*` tables, Cognito, Cedar store | `identity-access` | consumed as-is; additive actions/policies only |

**Read models / projections:** `inventory_projection` **is** the read model
this change delivers — the projection other components read instead of
querying external systems (AGENTS.md §2.2 rule 7). It is updated only on
confirmed transitions (D7). Downstream status projections (Studio cockpit,
Project Portal) consume the events above in changes 19–23.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| inventory simulator (new) | outbound (via hub) | hub connector transports: REST sync (confirm in response), REST + callback (signed confirmation), polling (status operation) | per the hub registry entry (the simulator accepts the hub's call; its control API is admin JWT) | the source of truth for product/service/resource inventory in the demo; scenarios `happy-path` / `reject` / `timeout` / `late-confirm`; idempotent on the forwarded key |
| integration-hub (planned; stub until change 7) | outbound | the D5 seam: invoke, signed callback receiver, status poll | inventory-sync's own M2M identity for the hub; the hub authenticates to the target per its registry | the only code path to external systems; SSRF guard, rate limit and registry timeouts apply here |
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | M2M client credentials (dedicated publisher client, ADR-0003/0004) | publishes the four event types; failure absorbed by the outbox sweeper (layered retry, AGENTS.md §2.4) |
| Hub outbox sweeper | inbound (recovery) | scheduled Lambda reading `inventory_sync_outbox` | n/a (IAM) | republishes rows unpublished past 60 s; registry entry added additively |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | delivered authN/authZ patterns, fail closed |
| Submitters (fulfillment step / harness / order operations) | inbound | sync REST (submit, cancel, retry, reads); async SQS `SendMessage` | Cognito M2M client credentials or user JWT (D10) | the instruction intake edge; the fulfillment step is the future submitter (change 6) |
| CPQ, Cosmos, OSO, NRM | — | — | — | **None.** No other external-system integration in this change |

### Agents and MCP

None in this change (proposal scope). The seam: the component's OpenAPI
contract (`contracts/openapi/inventory-sync.yaml`) is the future MCP tool
surface via AgentCore Gateway, and the inventory agent (change 12) will consume
those tools — deferred. The contract is therefore kept strictly TMF630-style
conformant (Galaxy extensions clearly marked) so it doubles as the tool schema
without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — auth is handler-side so 401s keep the TMF `Error` body, the
  delivered pattern); (2) SQS queue → consumer Lambda (IAM-only channel — the
  queue accepts `SendMessage` only from the submitter's execution role via a
  scoped cross-stack grant, the product-ordering T-5/T-10 pattern; messages
  carry no caller token, so the queue itself is the authorization boundary for
  the async entry — flagged for the threat model); (3) Lambda → DSQL (IAM auth
  token, no VPC); (4) Lambda → integration-hub (M2M token); (5) hub → simulator
  (registry auth) and simulator → hub callback receiver (HMAC) — the hub's
  boundary, not this change's; (6) Lambda → hub publish boundary (M2M token);
  (7) Lambda → Cognito JWKS / Verified Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE web client + the submitter system client ids (delivered
  `galaxy_common.auth`).
- **AuthZ:** two fail-closed Cedar decisions (D10): `submitInventoryUpdate`
  (order-operations role + pinned system clients — the publish-binding pattern;
  admin via `adminFullAccess`) and `manageInventoryAssignment` (admin +
  order-operations only; system clients excluded). Deny → 403 + audit, VP error
  → 503 + audit. Reads are auth-only (no scoping dimension yet — customer
  scoping arrives with changes 19–23).
- **Callbacks:** the inventory-sync callback endpoint verifies the hub's HMAC
  signature (timestamped, replay window) before any state change; uncorrelatable
  or unsigned callbacks are rejected and logged with their correlation id;
  duplicate deliveries are no-ops (D7).
- **Secrets:** the M2M client secret and the simulator's callback HMAC secret
  live **only** in Secrets Manager (provisioned by ComponentIdentities / the
  registry; never in CloudFormation state); `OutboxWriter` runs
  `assert_no_secrets` before any row is written; the redaction filter masks
  secret-shaped values in logs.
- **Data classification:** instruction payloads carry order-item, site and
  inventory references — business-confidential, not PII in the walking skeleton
  (no natural-person data); logs stay redacted; payloads never enter event
  payloads beyond the TMF resource shape.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the field; SQL is parameterized only; inventory-sync
  never fetches a caller-supplied URL — the only outbound targets are the hub
  and hub publish URLs from stack config, and the hub's SSRF guard covers the
  simulator/live target.
- **Idempotency:** submission requires `Idempotency-Key` (principal-scoped
  gateway + DSQL unique constraint, D3); failed commands do not consume their
  key; confirmations are idempotent on the confirmation identifier (D7).

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for submit (one Cedar call ~10–50 ms
  typical with a 3 s fail-closed ceiling, one DSQL transaction; the inline
  dispatch attempt is bounded by the registry read timeout and never gates the
  201 — the response reports the creation state); p95 ≤ 300 ms for reads and
  commands. Async end-to-end (queue → committed instruction) ≤ 5 s p95.
  Confirmation latency: sync transport = the call itself; callback transport =
  callback arrival; timeout detection ≤ sweeper interval (~1 min) + backoff.
- **Showcase volumes:** ≤ 1,000 orders → ≤ ~10,000 instructions, ≤ ~10,000
  projection entries, ≤ 100 state-change events/day — trivial for every service
  used; the sweeper scans a small table; no batching, partitioning or caching
  needed.
- **Availability:** no singletons and no always-on compute; Lambda, SQS and
  DSQL are multi-AZ; a hub/simulator outage delays confirmations (sweeper
  retries, then fallout — the spec's intended behavior) but never blocks
  submission or reads; a Cedar outage fails commands closed (503) while reads
  keep working — an accepted, documented posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda (×3 functions + simulator), API Gateway
  HTTP API (×2), SQS (queue + DLQ, within free tier at showcase volumes),
  EventBridge Scheduler (one rule, ~1/min — within the free allowance), DSQL
  ACU-seconds (shared cluster), DynamoDB on-demand (shared idempotency table +
  simulator state table), Cognito, Verified Permissions, EventBridge (publish
  volume negligible, within free tier; no new rules). Two additional Secrets
  Manager secrets (~$0.80/month total, ADR-0003 category). `cdk destroy`
  removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token from Lambda; SQS, EventBridge
  Scheduler and HTTPS targets need no VPC; no VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per component group plus the shared
  `Galaxy-dev-ComponentIdentities` registry (ADR-0004), shared
  `GalaxyPythonFunction` / `GalaxyHttpApi` constructs, `cdk-nag` clean, tagged
  `project=galaxy`, `env=dev`, `component=<stack>`; deploy order Foundation →
  Identity → ComponentIdentities → EventHub → … → InventorySimulator /
  InventorySync (the two new stacks are independent of each other).
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager
  `GetSecretValue` scoped to the inventory-sync secret path, SQS
  `ReceiveMessage`/`DeleteMessage` on the intake queue + DLQ, hub and hub-publish
  URL egress, Scheduler invocation); the submitter's role gets `sqs:SendMessage`
  on the intake queue only (scoped cross-stack grant, never a wildcard); the
  simulator's role reads only its API key and the registry entry's callback
  secret (hub-managed namespace) — never the receiver secret; no IAM users,
  no roles assigned to team members.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** exact Galaxy-extension resource paths and field names
   (`inventoryUpdate`, projection collection, assignment, fallout) under
   `/tmf-api/inventorySyncManagement/v5`; the TMF637/638/639 v4 outbound
   shapes (activation/termination representation, lifecycle vs state fields);
   the inventory simulator's contract
   (`contracts/openapi/simulators/inventory.yaml` — inventory endpoints,
   update history, `/_sim/inventory` control API); the AsyncAPI channels for
   the four event types.
2. **Data model:** DDL for the five new tables (DSQL rules: text + CHECK enums,
   async indexes, no CASCADE reliance), the projection's unique grain with the
   nullable-site sentinel, the instruction payload jsonb layout, and the OCC
   hot-spot analysis (confirmation vs retry vs cancel vs operator retry).
3. **Domain model:** the exact state-transition map (including which committed
   changes emit `InventoryUpdateStateChangeEvent` — D9 says every committed
   transition including the initial `accepted`; confirm against the spec
   wording), the retry-policy defaults (attempts, backoff, confirmation
   deadline), the error-classification predicate (retryable vs permanent, per
   the hub's `ConnectorResult` error), and the event payload shapes (order
   item, site, state, confirmation timestamp).
4. **Hub seam (D5):** the exact invoke/callback/poll contract against the
   delivered integration-hub (skeleton change 7) — or the test-scoped stub's
   shape until then — including the callback HMAC verification details and the
   stub's retirement plan.
5. **Simulator:** the scenario-script schema (`happy-path`, `reject`,
   `timeout`, `late-confirm`), seeded-RNG derivation for identical replay, the
   `inventory-simulator-state` table design, callback signing, and the registry
   entry's auth type for the hub→simulator call.
6. **IAM/stack:** per-function grants, the SQS cross-stack grant from the
   submitter's role, the Scheduler rule, and the three additive stack entries'
   exact config keys.
7. **Tests:** the traceability plan from every spec scenario (both capabilities)
   to an automated test, including the cross-entry duplicate, the polling
   fallback, the seeded-replay determinism and the assignment-switch legs.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups the HLD listed, resolves the HLD's contract-stage open questions, and is
the buildable source for `tasks.md`. Contracts:
`contracts/openapi/inventory-sync.yaml`,
`contracts/openapi/simulators/inventory.yaml` and
`contracts/asyncapi/inventory-sync.yaml` — both OpenAPI files lint clean with
the Redocly CLI (0 errors, 0 warnings); the AsyncAPI file validates clean with
`@asyncapi/cli` (0 errors, 0 warnings; the single `info` is the 3.1.0 upgrade
suggestion — the platform convention is AsyncAPI 3.0.0 per AGENTS.md §5 and
every existing event contract).)*

**Reading guide.** §1–§3 answer the HLD's contract, data-model and domain-model
question groups; §4 is the integration-hub seam (D5) and its test-scoped stub;
§5–§8 are the handlers, the async consumer, the reconciliation sweeper and
event publication (the ADR-0010 plain-Lambda lifecycle — there are **no durable
executions** in this change); §9 is the inventory simulator; §10–§13 are the
CDK/IAM, security, configuration and error model; §14 is the test-design hooks
and the full traceability plan; §15 records the absent workflows/MCP/UI seams;
§16 resolves the HLD's open questions.

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/inventory-sync.yaml` | OpenAPI 3.1 | Galaxy-extension `inventoryUpdate`, `inventoryProjection`, `inventoryAssignment` and `inventoryFallout` resources + the internal signed callback receiver, base path `/tmf-api/inventorySyncManagement/v5` |
| `contracts/openapi/simulators/inventory.yaml` | OpenAPI 3.1 | The inventory simulator's TMF637/638/639 v4 target endpoints + its `/_sim/inventory` control API |
| `contracts/asyncapi/inventory-sync.yaml` | AsyncAPI 3.0 | Channels for the four event types; envelope referenced from `contracts/asyncapi/event-hub.yaml` (not redefined); concrete `data.event` bodies defined locally |

**Operations (13):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listInventoryUpdate` | `GET /inventoryUpdate` (`offset`/`limit`, `fields=`, filters `state`/`orderId`/`orderItemId`/`inventoryType`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | auth-only |
| `createInventoryUpdate` | `POST /inventoryUpdate` → `201` + `Location` (sync entry; the async SQS entry runs the same accept module — §6) | **required** | `submitInventoryUpdate` |
| `getInventoryUpdate` | `GET /inventoryUpdate/{id}` | n/a (read) | auth-only |
| `cancelInventoryUpdate` | `POST /inventoryUpdate/{id}/cancel` (**Galaxy extension**) | optional | `submitInventoryUpdate` |
| `retryInventoryUpdate` | `POST /inventoryUpdate/{id}/retry` (**Galaxy extension**) | optional | `submitInventoryUpdate` |
| `listInventoryProjection` | `GET /inventoryProjection` (filters `orderId`/`orderItemId`/`siteId`/`inventoryType`) | n/a (read) | auth-only |
| `getInventoryProjection` | `GET /inventoryProjection/{id}` | n/a (read) | auth-only |
| `listInventoryAssignment` | `GET /inventoryAssignment` (always all three types) | n/a (read) | auth-only |
| `getInventoryAssignment` | `GET /inventoryAssignment/{inventoryType}` | n/a (read) | auth-only |
| `replaceInventoryAssignment` | `PUT /inventoryAssignment/{inventoryType}` (**Galaxy extension**) | n/a (PUT is idempotent) | `manageInventoryAssignment` |
| `listInventoryFallout` | `GET /inventoryFallout` (filters `state`/`orderId`/`orderItemId`/`systemId`) | n/a (read) | auth-only |
| `getInventoryFallout` | `GET /inventoryFallout/{id}` | n/a (read) | auth-only |
| `inventorySyncCallback` | `POST /callbacks/inventory-sync` (**internal**, Galaxy extension) | n/a | HMAC signature (not Cognito) |

**Resource-shape decisions (resolves HLD Open Question 1 — verified against the
published TMF637/638/639 v4.0.0 swagger, `tmforum-apis/TMF637_ProductInventory`,
`TMF638_ServiceInventory`, `TMF639_ResourceInventory`):**

- **Galaxy owns none of TMF637/638/639**, so the component API is a
  **Galaxy-extension namespace in TMF630 style** (`/tmf-api/
  inventorySyncManagement/v5`), exactly as the HLD's Responsibilities table
  states. The four resources (`inventoryUpdate`, `inventoryProjection`,
  `inventoryAssignment`, `inventoryFallout`) carry `id`/`href`/`@type`, paging
  with totals headers, `fields=`, the TMF `Error` schema and an
  `Idempotency-Key` on the creation command.
- **The instruction carries a compact inventory reference, not the TMF body.**
  `InventoryUpdateCreate.inventory` is a type-specific reference
  (`ProductInventoryInput` / `ServiceInventoryInput` /
  `ResourceInventoryInput`, discriminated by `@type` and cross-checked against
  `inventoryType`). **inventory-sync builds the TMF637/638/639 v4 outbound body
  at dispatch time** (§3.4), stamping the order item reference, site and state
  mapping — so the submitter (the future orchestration inventory step) never
  needs the TMF inventory shapes, and the TMF mapping lives in exactly one
  testable place. The spec's "an update in the TMF637 product-inventory shape
  is sent … referencing the originating order item" is satisfied by the
  outbound body, not by the instruction's shape.
- **Outbound state mapping (per family, from the published enums):**
  - **TMF637 v4 `Product`** — `status` is `ProductStatusType`; activation →
    `active`, termination → `terminated` (both in the published enum). The
    order item reference rides `productOrderItem[]` (TMF637 v4 publishes it);
    the site rides `place[]`.
  - **TMF638 v4 `Service`** — `state` is `ServiceStateType`; activation →
    `active`, termination → `terminated` (both published). The order item
    reference rides `serviceOrderItem[]`; the site rides `place[]`.
  - **TMF639 v4 `Resource`** — **TMF639 v4 publishes no `active`/`terminated`
    status vocabulary** (`resourceStatus` is standby/alarm/available/reserved/
    unknown/suspended). Galaxy maps the action onto the published fields:
    activation → `administrativeState: "unlocked"`, `operationalState:
    "enable"`, `usageState: "active"`, `startOperatingDate`; termination →
    `administrativeState: "shutdown"`, `operationalState: "disable"`,
    `usageState: "idle"`, `endOperatingDate`. TMF639 v4 also publishes **no
    order-item field**, so the order item reference rides a
    `resourceCharacteristic` named `galaxyOrderItemRef` (a Galaxy convention,
    recorded in the contract). The **projection and event state stay
    `active`/`terminated`** (the spec's projection vocabulary) regardless of
    the TMF-native fields.
- **Assignment is `PUT`-replaced** (resolves HLD Open Question 3): the spec
  scenario says an authorized caller "**replaces** the product assignment with
  a different registered system", so `PUT /inventoryAssignment/{inventoryType}`
  is a full replace (idempotent by construction, no `Idempotency-Key`).
  Unassigning a type is not supported in this change (the seeded unassigned
  marker remains until assigned). The body names the registry entry id;
  inventory-sync stores the id only — registration validity is enforced at
  dispatch by the hub's registry lookup and SSRF guard, never at assignment
  time (an unknown id fails the instruction into fallout, not the `PUT`).
- **`fields=` allow-lists:** every attribute of each resource schema; an
  unknown attribute → 400.
- **Header constraints (the m-0139 lesson):** no `maxLength` is declared on
  `X-Correlation-Id` or `Idempotency-Key` — the delivered
  `resolve_correlation_id` **substitutes** (never rejects) a malformed
  correlation id, and the idempotency gateway hashes the key. The descriptions
  state the substitution/tolerance behaviour, so Schemathesis ST201 does not
  fire.
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the
  TMF API version is carried by the base path (`/v5`), per the delivered
  contract convention. Breaking changes require a new OpenSpec change and a
  base-path version bump.

**Simulator contract (`contracts/openapi/simulators/inventory.yaml`).** Two
surfaces on one HTTP API (server = the API root, so the TMF paths are carried
verbatim and a live TMF-conformant system replaces the simulator by changing
only the registry `baseUrl`):

- **Inventory endpoints (the hub's call target), API-key auth
  (`X-Api-Key`):** `POST` (apply — create-or-update keyed on the order item
  reference, **idempotent on `Idempotency-Key`**) + `GET /{id}` (retrieve /
  the polling target — the external reference **is** the item id) + `PATCH
  /{id}` (merge-patch, published for TMF conformance) for each of
  `/tmf-api/productInventory/v4/product`,
  `/tmf-api/serviceInventory/v4/service` and
  `/tmf-api/resourceInventoryManagement/v4/resource`.
- **Control API (`/_sim/inventory`), admin JWT:** `GET|PUT /config`,
  `GET /scenarios`, `PUT /scenario`, `GET /updates` + `GET /updates/{id}`
  (update history, paginated), `GET /items`, `POST /reset`.

**Event contract (`contracts/asyncapi/inventory-sync.yaml`).** Four event
types (§8). All four carry the `orderid` and `correlationid` extensions and
`data.eventId` == envelope `id`. **All four are order-scoped** (the spec
requires `orderid` on all of them). Note the hub's deterministic order-scoped
rule keys on the TMF event name containing `Order` — the three state-change
names do not, so the hub would treat `orderid` as optional there; Galaxy
carries it anyway (the envelope schema permits it on any event, and the spec
requires it — recorded so the security reviewer and event-hub owner see the
deliberate choice). `subject` = the instruction id (`InventoryUpdateState
ChangeEvent`) or the projection entry id (the three state-change events).

### 2. Data model

Five new tables in the shared DSQL cluster (Foundation stack), all owned by
`inventory-sync`, all prefixed `inventory_`. Migrations live in
`services/inventory-sync/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/inventory-sync/outbox/`,
applied by the stack's migration custom resource (§10) with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait). All enums are `text` + `CHECK` (DSQL has no `CREATE TYPE`); every
filtered/sorted field is a typed column (`jsonb` is never filtered on); all
indexes are `CREATE INDEX ASYNC`.

**`inventory_update`** — one row per instruction. The lifecycle's single source
of truth (ADR-0010).

```sql
CREATE TABLE inventory_update (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key     text NOT NULL,
  inventory_type      text NOT NULL,
  action              text NOT NULL,
  order_id            text NOT NULL,
  order_item_id       text NOT NULL,
  site_id             text,
  inventory_item_id   text,
  payload             jsonb NOT NULL,          -- the InventoryUpdateCreate body (opaque; never filtered on)
  state               text NOT NULL DEFAULT 'accepted',
  attempts            integer NOT NULL DEFAULT 0,
  assigned_system_id  text NOT NULL,
  external_ref        text,
  last_error          text,
  confirmation_id     text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  sent_at             timestamptz,
  confirmed_at        timestamptz,
  cancelled_at        timestamptz,
  confirm_by          timestamptz,             -- the reconciliation deadline (§3.3)
  CONSTRAINT uq_inventory_update_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_inventory_update_type CHECK (inventory_type IN ('product','service','resource')),
  CONSTRAINT ck_inventory_update_action CHECK (action IN ('activate','terminate')),
  CONSTRAINT ck_inventory_update_state CHECK (state IN
    ('accepted','sent','confirmed','failed','cancelled'))
);
```

- `idempotency_key` **UNIQUE** is the **cross-entry, cross-principal** guard
  (D3): a duplicate on either entry (sync REST or the async queue, under
  different principals) resolves to the original instruction. `UNIQUE` allows
  multiple NULLs, but the key is `NOT NULL` here — every instruction carries
  one (the async entry requires the `Idempotency-Key` message attribute, §6).
- `confirm_by` is the **single reconciliation deadline** the sweeper scans on:
  for a `sent` instruction it is the confirmation deadline (`sent_at` +
  confirmation timeout); for an `accepted` instruction it is the next dispatch
  retry time (last failed attempt + backoff, or `created_at` + dispatch grace
  if never attempted). One column, one index, two documented meanings (§3.3).
- **No TTL, no expiry column** — instructions are audit-relevant (the HLD's
  data-ownership table).

Indexes:

```sql
CREATE INDEX ASYNC inventory_update_state_confirm_by_idx
  ON inventory_update (state, confirm_by);          -- the sweeper scan (§7)
CREATE INDEX ASYNC inventory_update_order_idx
  ON inventory_update (order_id);                   -- the collection's orderId filter
CREATE INDEX ASYNC inventory_update_order_item_idx
  ON inventory_update (order_id, order_item_id);    -- order-item reads
CREATE INDEX ASYNC inventory_update_type_idx
  ON inventory_update (inventory_type);             -- the collection's type filter
```

**`inventory_projection`** — the local read model of **confirmed** state.
Grain: **order item × inventory type × site** (one entry per grain).

```sql
CREATE TABLE inventory_projection (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id             text NOT NULL,
  order_item_id        text NOT NULL,
  site_id              text NOT NULL DEFAULT '',    -- '' is the siteless sentinel (NOT NULL keeps the unique grain total)
  inventory_type       text NOT NULL,
  state                text NOT NULL DEFAULT 'pending',
  last_confirmed_at    timestamptz,
  in_flight_update_id  uuid,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_inventory_projection_grain
    UNIQUE (order_id, order_item_id, site_id, inventory_type),
  CONSTRAINT ck_inventory_projection_type CHECK (inventory_type IN ('product','service','resource')),
  CONSTRAINT ck_inventory_projection_state CHECK (state IN ('pending','active','terminated'))
);
```

- The **site sentinel** is `''` (empty string), not NULL: a Postgres/DSQL
  unique index treats NULLs as distinct, so a nullable `site_id` would let two
  siteless entries for the same grain collide-free — breaking the grain. `''`
  keeps the unique key total. The API surfaces it as `siteId: null` (§1).
- The entry is **created at submission** (state `pending`, `in_flight_update_id`
  set) and **updated only inside the confirmation transaction** (D7). A failed,
  cancelled or unconfirmed update clears `in_flight_update_id` but never
  changes `state`/`last_confirmed_at` (the spec's "failed update does not
  change the projection").
- `in_flight_update_id` is **not** a foreign key (it references
  `inventory_update(id)` logically; no FK — the instruction and the projection
  are written in the same transaction and the reference is cleared together, so
  an FK would only add a lock-ordering hazard).

Indexes:

```sql
CREATE INDEX ASYNC inventory_projection_order_idx
  ON inventory_projection (order_id);
CREATE INDEX ASYNC inventory_projection_order_site_idx
  ON inventory_projection (order_id, site_id);      -- the "queryable by order and site" scenario
CREATE INDEX ASYNC inventory_projection_type_idx
  ON inventory_projection (inventory_type);
```

**`inventory_assignment`** — one row per inventory type (the type → registry
entry mapping, m-0303). Seeded with the three types.

```sql
CREATE TABLE inventory_assignment (
  inventory_type  text PRIMARY KEY,
  system_id       text,                              -- NULL = the explicit unassigned marker
  updated_at      timestamptz NOT NULL DEFAULT now(),
  updated_by      text,
  CONSTRAINT ck_inventory_assignment_type CHECK (inventory_type IN ('product','service','resource'))
);
```

- `system_id` NULL is the **explicit unassigned marker** (the spec's
  "an explicit unassigned marker"); a submission for that type is rejected 400
  (§3.2). Seeded: `product` → the simulator's registry entry, `service` → the
  simulator's registry entry, `resource` → NULL (unassigned — the spec's
  "unassigned inventory type is rejected" scenario uses resource).
- Writes are rare (admin/order-operations); reads happen on every submission
  (reads do not OCC-conflict). Seeded by the migration custom resource (§10).

**`inventory_fallout`** — the ops queue of exhausted updates.

```sql
CREATE TABLE inventory_fallout (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  update_id       uuid NOT NULL,                     -- logical ref to inventory_update(id); no FK
  order_id        text,
  order_item_id   text NOT NULL,
  system_id       text NOT NULL,
  reason          text NOT NULL,
  state           text NOT NULL DEFAULT 'open',
  created_at      timestamptz NOT NULL DEFAULT now(),
  resolved_at     timestamptz,
  CONSTRAINT ck_inventory_fallout_state CHECK (state IN ('open','resolved'))
);
```

- One fallout item per `failed` instruction; **resolved** (not deleted) when an
  operator retry confirms (same transaction as the projection update).

Indexes:

```sql
CREATE INDEX ASYNC inventory_fallout_state_idx ON inventory_fallout (state);
CREATE INDEX ASYNC inventory_fallout_order_item_idx ON inventory_fallout (order_id, order_item_id);
```

**`inventory_sync_outbox`** — derived statement-for-statement from py-common's
`OUTBOX_DDL` (the table renamed `outbox` → `inventory_sync_outbox`; a unit test
proves the parity), applied by the stack's migration custom resource. The hub
sweeper reads it via the `GALAXY_OUTBOX_TABLES` registry (additive entry, §10).

```sql
CREATE TABLE IF NOT EXISTS inventory_sync_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC inventory_sync_outbox_published_at_idx
  ON inventory_sync_outbox (published_at);
```

**DynamoDB.** No new tables. The principal-scoped idempotency fast path uses
the **shared** `galaxy-idempotency` table (Foundation) via the delivered
`IdempotencyGateway`. **Callback correlation is the hub's** (its own
`callback_correlation` table) — inventory-sync correlates a confirmation by the
instruction's `external_ref` column, so it holds no correlation table.

**OCC hot spots and retry strategy.** The instruction row is the hot spot: a
confirmation (callback/sync/poll), a sweeper retry, a cancel and an operator
retry can all target the same row concurrently. Mitigation (ADR-0010):
**guarded transitions** — every state change is a single atomic
`UPDATE … SET state = <new>, … WHERE id = <id> AND state = <expected>`; if
`rows_affected = 0` the row is re-read and the outcome is a clean no-op (already
in the target state) or a 409 (state moved on). The projection row is updated
**in the same transaction** as the instruction, so the projection is never
ahead of or behind the confirmed fact. Whole-transaction bounded jittered retry
(py-common `db.transaction`, 5 attempts on `40001`/`OC000`) covers the rest; a
lost race becomes a no-op or 409, never a double projection change or double
event.

### 3. Domain model

#### 3.1 State-transition map and event emission

```
            (accept commit)
                  │
                  ▼
             ┌─────────┐   cancel (before dispatch)   ┌───────────┐
             │accepted │ ───────────────────────────▶ │ cancelled │
             └────┬────┘                              └───────────┘
                  │ dispatch established (ConnectorResult accepted)
                  ▼
             ┌──────┐   confirmation (sync / callback / poll)   ┌───────────┐
             │ sent │ ─────────────────────────────────────────▶│ confirmed │
             └──┬───┘                                           └───────────┘
                │ policy exhausted (retryable) or non-retryable rejection
                ▼
             ┌────────┐   operator retry (same idempotency key)
             │ failed │ ─────────────────────────────────────────▶ (re-enters sent/confirmed)
             └────────┘
```

Every committed transition emits exactly one `InventoryUpdateStateChangeEvent`
(D9 — "every committed instruction state change, **including the initial
`accepted`**"; confirmed against the spec's "every instruction state transition
SHALL be published"). Retries **within** `sent` (re-dispatch with the same key
while awaiting confirmation) emit **no** event — the state does not change.
Rejected commands (400/409) emit nothing. The confirmed transition **additionally**
emits the type's state-change event (`ProductStateChangeEvent` /
`ServiceStateChangeEvent` / `ResourceStateChangeEvent`) in the same transaction
as the projection update.

The operator-retry transition (`failed → sent`) is the one edge beyond the
spec's forward state machine ("moving only along `accepted → sent → confirmed |
failed`, or to `cancelled` before dispatch"): it is required by the same spec's
fallout requirement ("an authorized operator SHALL be able to retry a failed
update … re-sent with the same idempotency key") and by the HLD's Flow 3C
("instruction → sent"). The spec's "moving only along" governs the **automatic**
lifecycle; the operator retry is an explicit command that re-enters it. Recorded
here so the reviewer sees the reconciliation.

#### 3.2 Submission and dispatch rules

- **Validation (before any write):** closed `InventoryUpdateCreate` payload
  (Pydantic `extra="forbid"`); `inventoryType`/`action` enums; the `inventory`
  member must match `inventoryType` (a mismatch → 400); required
  `orderId`/`orderItemId`. A create carrying `state`/`id`/`href` → 400 naming
  the key.
- **Assignment resolution:** read `inventory_assignment[inventoryType]`. If
  `system_id` is NULL → **400 `NoSourceOfTruthAssigned`** naming the type, **no
  instruction created** (the spec's scenario). Otherwise the resolved
  `system_id` is stamped on the instruction's `assigned_system_id` (a later
  assignment switch does not redirect an in-flight instruction).
- **Accept transaction (one DSQL transaction):** `INSERT inventory_update
  (state='accepted', confirm_by = created_at + dispatch_grace)` + upsert
  `inventory_projection` (state `pending`, `in_flight_update_id` set) +
  `OutboxWriter(InventoryUpdateStateChangeEvent, state='accepted')`. On
  `idempotency_key` unique violation → load and return the original instruction
  (201-shaped, no second instruction).
- **Inline dispatch (after commit, same invocation, bounded by the registry
  read timeout):** the `201` always reports the creation state (`accepted`) —
  the dispatch outcome is never reflected in the response and never gates it
  (the HLD's NFR). The outcome transitions the instruction:
  - `ConnectorResult.status == completed` → guarded `accepted → confirmed`
    (one transaction: instruction + projection + **two** outbox rows —
    `InventoryUpdateStateChangeEvent(confirmed)` + the type state-change
    event).
  - `ConnectorResult.status == accepted` → guarded `accepted → sent`
    (`external_ref`, `sent_at`, `confirm_by = sent_at + confirmation_timeout`,
    `attempts += 1`) + `InventoryUpdateStateChangeEvent(sent)`.
  - `ConnectorResult.status == failed` **retryable** → stays `accepted`,
    `attempts += 1`, `confirm_by = now + backoff(attempts)`; the sweeper
    re-dispatches (§7). The instruction is "not yet sent" — no established
    dispatch — so it remains cancellable.
  - `ConnectorResult.status == failed` **non-retryable** → guarded
    `accepted → failed` + fallout item + `InventoryUpdateStateChangeEvent
    (failed, lastError)`.
- **Cancellation (PONR = dispatch):** guarded `accepted → cancelled`
  (`cancelled_at`, `confirm_by = NULL`) + `InventoryUpdateStateChangeEvent
  (cancelled)`; the projection's `in_flight_update_id` is cleared, the confirmed
  state unchanged; **no call is made to the source of truth**. From `sent` /
  `confirmed` / `failed` → **409 `PastPointOfNoReturn`**, instruction unchanged.
  From `cancelled` → no-op 200.
- **Cancel-vs-in-flight-dispatch race (TM-IS-02):** the inline dispatch runs
  after the accept commit; a cancel landing inside that window wins the state
  guard, and the dispatch's later `completed` result then fails the guarded
  `accepted → confirmed` transition against `cancelled` — while the SoT **has**
  applied the update. The divergence is recorded, never dropped silently: the
  guarded confirmation transition finds `cancelled` → structured log +
  `InventorySyncDivergence` metric + fallout item
  (`sot-applied-instruction-cancelled`, naming the order item and system); no
  projection change, no state-change event (§3.6). Risks section carries the
  race and this handling.
- **Operator retry:** guarded `failed → sent` (`attempts` reset to 0, then the
  dispatch attempt increments it; `confirm_by` set) +
  `InventoryUpdateStateChangeEvent(sent)`, then the **same inline dispatch**
  path. On confirmation the open fallout item is resolved in the confirmation
  transaction. From a non-`failed` state → 409 `StateConflict`.

#### 3.3 Retry policy, confirmation deadline and the reconciliation deadline

Configured per deployment (env vars, §12); defaults satisfy the spec's
"configured policy":

| Setting | Default | Meaning |
|---|---|---|
| `max_attempts` | 3 | Total dispatch attempts with the instruction's idempotency key (including the inline one) |
| `backoff_initial` | 2 s | First re-dispatch backoff |
| `backoff_coefficient` | 2.0 | Exponential growth |
| `backoff_max` | 60 s | Backoff ceiling |
| `confirmation_timeout` | 30 s | `sent_at → confirm_by` for a `sent` instruction (the callback/confirmation wait) |
| `dispatch_grace` | 30 s | `created_at → confirm_by` for a fresh `accepted` instruction never attempted |
| `sweeper_interval` | 60 s | EventBridge Scheduler cadence |

`confirm_by` is the **single reconciliation deadline** (§2): for `sent` it is
the confirmation deadline; for `accepted` it is the next dispatch retry time.
Backoff is jittered (±20%) to avoid thundering herds.

#### 3.4 Outbound TMF body construction (the identity mapping)

At dispatch, inventory-sync builds the outbound body from the instruction's
`inventory` reference (§1) and stamps:

- **TMF637 `Product`:** `{"@type":"Product", "status": <active|terminated>,
  "productSpecification": {...}, "productCharacteristic": [...,
  {"name":"galaxyOrderId","valueType":"string","value":<orderId>}],
  "productOrderItem": [{"id": <orderItemId>}], "place": [{"id": <siteId>,
  "role": "install"}], "startDate"|"terminationDate": <now>}`.
- **TMF638 `Service`:** `{"@type":"Service", "state": <active|terminated>,
  "serviceSpecification": {...}, "serviceCharacteristic": [...,
  {"name":"galaxyOrderId","valueType":"string","value":<orderId>}],
  "serviceOrderItem": [{"id": <orderItemId>}], "place": [{"id": <siteId>,
  "role": "install"}], "startDate"|"endDate": <now>}`.
- **TMF639 `Resource`:** `{"@type":"Resource", "administrativeState"/
  "operationalState"/"usageState": <mapped per §1>, "resourceSpecification":
  {...}, "resourceCharacteristic": [..., {"name":"galaxyOrderItemRef",
  "valueType":"string","value":<orderItemId>}, {"name":"galaxyOrderId",
  "valueType":"string","value":<orderId>}], "place": {"id": <siteId>,
  "role":"install"}, "startOperatingDate"|"endOperatingDate": <now>}`.

**The order reference rides characteristics (the `galaxyOrderId` convention).**
The simulator's item index and its deterministic item-id derivation key on
`(inventoryType, orderId, orderItemId, siteId)` (§9), and the contract's
`InventoryUpdate` requires `orderId` (the `orderid` extension source for every
event). But TMF637/638/639 v4 publish **no order field** (TMF637/638 carry the
order *item* reference only; TMF639 carries neither), and the hub's mapping is
**identity** — the body is forwarded unchanged — so the order id must travel
*inside* the body. The vehicle is a stamped characteristic named
`galaxyOrderId` on all three families (the same Galaxy convention as
`galaxyOrderItemRef` for TMF639, recorded in the simulator contract); the
simulator parses it back out (`domain.py`'s body parsers). The caller's own
characteristics pass through unchanged; the stamp is appended.

The hub's mapping for these systems is **identity** (the sources of truth are
TMF-conformant by assumption — the proposal's assumption), so the hub forwards
the body unchanged. The body is sent with the instruction's idempotency key so
the SoT applies exactly once.

#### 3.5 Error-classification predicate (retryable vs permanent)

Per the hub's `ConnectorResult.error` (the integration-hub skill's
classification):

- **Retryable:** connection errors, read timeouts, HTTP 429, HTTP 5xx,
  hub-unavailable. → the sweeper re-dispatches with the same key while
  `attempts < max_attempts`, then `failed` + fallout.
- **Non-retryable (permanent):** HTTP 4xx (validation, auth) — including the
  simulator's `reject` scenario TMF-shaped 409. → immediate `failed` + fallout
  (the policy is exhausted at attempt 1; no retries).

This reconciles the spec's "rejects **or** times out … SHALL retry within the
configured policy": the configured policy classifies rejections as permanent
(0 retries) and timeouts as retryable (up to `max_attempts`). The spec's
"Rejected update creates a fallout item … the retry policy is exhausted" is
satisfied trivially (exhausted at attempt 1); "Timed-out update is retried
within policy" exercises the retryable path. The HLD's Flow 3A (reject =
non-retryable) and the integration-hub classification both support this.

#### 3.6 Confirmation handling (the guarded transition)

All three confirmation paths (sync response, signed callback, sweeper poll)
converge on one guarded transaction:

1. Correlate the confirmation to the instruction by `external_ref` (callback)
   or the in-hand instruction (sync/poll).
2. `UPDATE inventory_update SET state='confirmed', confirmation_id=…,
   confirmed_at=now(), confirm_by=NULL WHERE id=… AND state='sent'` (the inline
   dispatch path guards `state='accepted'` instead — §3.2). If
   `rows_affected=0`: re-read — if already `confirmed` → **no-op 200** (a
   redelivered confirmation; no second projection change, no second event); if
   `cancelled` → **divergence recorded** (TM-IS-02: the SoT applied the update
   while Galaxy cancelled it — structured log + `InventorySyncDivergence`
   metric + fallout item `sot-applied-instruction-cancelled` naming the order
   item and system; no projection change, no state-change event, no-op 200 to
   the caller); else → 409.
3. Same transaction: upsert `inventory_projection` (state `active`/`terminated`
   per `action`, `last_confirmed_at=now()`, `in_flight_update_id=NULL`) +
   resolve the open fallout item + `OutboxWriter` rows for
   `InventoryUpdateStateChangeEvent(confirmed)` **and** the type
   state-change event.

Confirmation processing is idempotent on the confirmation identifier by
construction (the state guard + `confirmation_id`), satisfying the spec's
"confirmation processing MUST be idempotent on the confirmation identifier".

### 4. Integration-hub seam (D5) and the test-scoped stub

The dispatch adapter is the **only** code that touches the hub:
`services/inventory-sync/src/inventory_sync/hub_adapter.py`, exposing a
`HubSeam` protocol with two implementations — `TestScopedHubStub` (in-process,
until skeleton change 7 lands) and `HttpHubSeam` (the real hub's REST API,
repointed with no other change). The seam is the three-part contract the HLD's
D5 requires:

**1. Invoke.**

```python
@dataclass(frozen=True)
class ConnectorError:
    retryable: bool          # §3.5 predicate
    code: str | None
    message: str

@dataclass(frozen=True)
class ConnectorResult:
    status: Literal["completed", "accepted", "failed"]
    external_ref: str | None   # the SoT's reference (the inventory item id)
    data: dict | None          # opaque result payload (never logged in full)
    error: ConnectorError | None

class HubSeam(Protocol):
    def invoke(self, *, system_id: str, operation: str, payload: dict,
               idempotency_key: str, correlation_id: str) -> ConnectorResult: ...
    def poll_status(self, *, system_id: str, operation: str, external_ref: str,
                    correlation_id: str) -> PollResult: ...
```

`operation` is `"applyInventoryUpdate"` (the registry entry's operation id).
The hub applies the registry entry's timeout, retry policy, rate limit and SSRF
guard, and forwards the caller's `idempotency_key` so the SoT applies exactly
once. `poll_status` returns `PollResult{status: "confirmed"|"pending"|"failed",
data, confirmed_at}` — the sweeper's polling fallback.

**2. Signed callback** (confirmation delivery for `accepted` results). The hub
delivers the connector completion to inventory-sync's registered callback URL
`POST /callbacks/inventory-sync` (contract §1), carrying `{externalRef,
confirmationId, result}`. **HMAC verification** (mirroring the hub's own
callback-receiver pattern): the request carries `X-Galaxy-Signature` =
HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` with the **receiver
callback secret** (Secrets Manager `galaxy/dev/inventory-sync/callback-hmac` —
held **only** by the hub/stub, which signs, and the inventory-sync API
function, which verifies; TM-IS-01 fix: the simulator and any live SoT never
hold this secret — they sign their callback to the hub's receiver with the
registry entry's callback secret in the hub-managed namespace
`galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`, §9) and
`X-Galaxy-Timestamp` (ISO 8601). inventory-sync verifies with a **5-minute
replay window** and a **constant-time comparison** (`hmac.compare_digest`)
before any state change; a missing/malformed/mismatched signature → 401
`InvalidSignature`, logged with its correlation id, no state change. Unknown
`externalRef` → 404, logged. Redelivery → no-op 200 (§3.6).

**3. Status poll** (the polling fallback). The sweeper calls
`poll_status(system_id, "applyInventoryUpdate", external_ref)`; the stub
implements it by `GET`-ing the simulator's inventory item by id (the external
reference **is** the item id) and mapping its state to the target
(`confirmed` when the item's state matches the action's target state, else
`pending`).

**Test-scoped stub (ADR-0008 pattern 3).** `TestScopedHubStub` implements
`HubSeam` in-process and talks to the simulator's HTTP API directly with the
registry-like config (systemId → baseUrl, apiKey, callbackUrl,
callbackSecret), holding a mini registry. Because the stub plays the hub role
in-process, it holds **both** callback secrets: the registry entry's callback
secret (hub-managed namespace — it verifies the simulator's callback to the
hub receiver) and the receiver secret `galaxy/dev/inventory-sync/callback-hmac`
(it signs the delivery to inventory-sync's callback route). The seam contract
above is unchanged by the split. It is **test-scoped** (under
`services/inventory-sync/tests/` or a fixture module), never deployed. It
implements the four scenarios by driving the simulator's scenario config
(§9). **Retirement plan:** when skeleton change 7 delivers the hub, the stub is
deleted and `HttpHubSeam` is wired (the adapter module is the only code that
touches the hub); the seam contract above is what change 7's hub must satisfy.
If the factory schedules the build **before** change 7 lands, the stub keeps the
change independently deliverable; if **after**, the stub is skipped (the HLD's
Risks). Either way no spec changes.

### 5. Handlers

**Module layout** (`services/inventory-sync`, Python 3.13, `uv` workspace
member on `galaxy_common`):

```text
services/inventory-sync/
  pyproject.toml
  README.md
  src/inventory_sync/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher, HubSeam
    router.py          # path dispatch → per-route tmf_handlers
    accept.py          # the shared idempotent accept module (sync + async) + inline dispatch
    dispatch.py        # outbound TMF body construction (§3.4) + ConnectorResult handling
    updates.py         # list/get/cancel/retry handlers
    projection.py      # list/get handlers
    assignment.py      # list/get/replace handlers
    fallout.py         # list/get handlers
    callback.py        # the HMAC callback receiver (§4.2)
    domain.py          # state machine, guarded transitions, error classification (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    hub_adapter.py     # HubSeam protocol + TestScopedHubStub / HttpHubSeam (§4)
    m2m.py             # dedicated M2M token provider (product-ordering pattern)
    consumer.py        # the SQS event-source entry (imports accept.py)
    sweeper.py         # the reconciliation sweeper entry (§7)
  migrations/          # 0001..000N (four tables + async indexes)
  outbox/              # 0001..0002 (inventory_sync_outbox + async index)
  tests/               # unit / contract / integration (see §14)
```

**Router dispatch** (`inventory_sync.router.handler`, the Lambda entry point
wired by the stack): match the first path segment (`inventoryUpdate`,
`inventoryProjection`, `inventoryAssignment`, `inventoryFallout`, `callbacks`),
then method + remaining segments:

| Route | Handler | `tmf_handler` configuration |
|---|---|---|
| `GET /inventoryUpdate` | `list` | `auth=AuthConfig(...)`, no idempotency gateway |
| `POST /inventoryUpdate` | `create` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET /inventoryUpdate/{id}` | `item` | `auth=AuthConfig(...)`, no gateway |
| `POST /inventoryUpdate/{id}/cancel` | `cancel` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` |
| `POST /inventoryUpdate/{id}/retry` | `retry` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` |
| `GET /inventoryProjection` \| `GET /inventoryProjection/{id}` | `projection` | `auth=AuthConfig(...)`, no gateway |
| `GET /inventoryAssignment` \| `GET /inventoryAssignment/{type}` | `assignment` | `auth=AuthConfig(...)`, no gateway |
| `PUT /inventoryAssignment/{type}` | `assignment_replace` | `auth=AuthConfig(...)`, no gateway (PUT idempotent) |
| `GET /inventoryFallout` \| `GET /inventoryFallout/{id}` | `fallout` | `auth=AuthConfig(...)`, no gateway |
| `POST /callbacks/inventory-sync` | `callback` | **HMAC auth (§4.2), no JWT, no gateway** |
| anything else | TMF-shaped 404 (the router's) | — |

`AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = PKCE web client + the
submitter system client ids (`GALAXY_AUTH_AUDIENCE`, comma-separated),
`jwks_url` = `GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so
401s keep the TMF `Error` body (D1/D10).

**Authorization (D10).** Every command handler calls the delivered
`galaxy_common.policy.authorize()` before any work:

```python
authorize(
    action="submitInventoryUpdate",        # or "manageInventoryAssignment"
    resource="InventoryUpdate",            # or "InventoryAssignment"
    resource_id=<instruction id for item-level ops, None for create>,
    vp_client=deps.get_vp_client(),
    provider=deps.get_provider(),
)
```

Reads (list/get) make **no Cedar call** (auth-only — D10). Fail-closed mapping
is the delivered one: deny → 403 + `denied` audit entry; VP unavailable → 503
`PolicyServiceUnavailable` + `failed` audit entry. **System clients are
deliberately excluded from `manageInventoryAssignment`** (a machine never
repoints a source of truth) — the assignment policy names only the
admin/order-operations principals.

**Cedar policies** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store, created by this change's stack; `name/`-prefixed VP
names per the delivered ICA fix):

```cedar
// name/inventorySubmitUpdate — the order-operations role and the pinned
// system client(s) (the future orchestration caller's M2M client) are granted
// the instruction lifecycle (submit, cancel, retry). <ClientId> is
// interpolated by CDK from the ComponentIdentities output (deploy-time token),
// never a literal in source.
permit(principal in [Role::"order-operations", Client::<ClientId>],
       action == GalaxyIdentity::Action::"submitInventoryUpdate",
       resource);

// name/inventoryManageAssignment — admin and order-operations ONLY; system
// clients are deliberately excluded.
permit(principal in [Role::"admin", Role::"order-operations"],
       action == GalaxyIdentity::Action::"manageInventoryAssignment",
       resource);
```

Admins are covered by the delivered `adminFullAccess` blanket permit.
**Build verification with real Cedar** (the m-0015 lesson): the order-operations
role is accepted; a user without the action is denied 403; a **system client**
attempting an assignment change is denied 403; the publisher client claiming
another source component is rejected at the hub boundary.

**Request-boundary validation:** `X-Correlation-Id` uses the delivered
`resolve_correlation_id` (substitution, never rejection — no contract
`maxLength`, §1); every payload is validated at the Pydantic boundary (closed
models, `extra="forbid"`); SQL is parameterized only; no caller-supplied URL is
ever fetched (the only outbound calls are the fixed hub and hub-publish URLs
from stack config — no SSRF surface; the hub's SSRF guard covers the
simulator/live target).

### 6. Async consumer

`consumer.py` — the SQS event-source entry (D2, the product-ordering precedent):

- **Trigger:** SQS event source on `galaxy-dev-inventory-sync-intake`
  (standard queue + DLQ, `maxReceiveCount` 5), batch size 10,
  **`ReportBatchItemFailures`** function response type — one bad message must
  not redeliver the whole batch.
- **Message contract:** `MessageBody` = the `InventoryUpdateCreate` JSON;
  `MessageAttributes` = `Idempotency-Key` (**required**), `X-Correlation-Id`. A
  malformed body, a **missing `Idempotency-Key` attribute**, or an
  attribute/body mismatch → permanent 400-class rejection (logged + acked —
  retrying cannot help). The required attribute is what makes redelivery safety
  universal on this path: every accepted async instruction carries the key, so
  a redelivered message always resolves to the original via
  `UNIQUE(idempotency_key)`.
- **Auth:** the queue is the authorization boundary — IAM-only `SendMessage`
  from the submitter's execution role via a scoped cross-stack grant (§10);
  messages carry no caller token, so the consumer runs **no JWT/Cedar step**
  (the trust note is in the HLD Security section and flagged for the threat
  model). The message's `X-Correlation-Id` attribute seeds the request
  correlation id.
- **Per-message processing:** the same `accept.py` module as the sync entry
  (§5) — no gateway (the `UNIQUE(idempotency_key)` guard is the dedupe), the
  principal recorded as the consumer's execution role in logs. The **inline
  dispatch** runs here too (same handler); its outcome does **not** affect the
  ack — the instruction is committed, and dispatch retry is the sweeper's job
  (layered retry, AGENTS.md §2.4), not the queue's.
- **Ack/retry decision points:** after each message, classify — permanent
  (400/404/409-class) → log + ack (not reported as a batch failure); transient
  (503 policy/OCC, unexpected) → reported as a batch item failure → SQS
  redelivery → DLQ after 5 attempts, where the change-19 Studio redrive picks
  them up.
- **"Receives the result of the original instruction" for observability:** the
  consumer emits a structured log line per outcome —
  `outcome=accepted|duplicate-key|rejected-permanent|failed-transient` with
  `instruction_id`, `idempotency_key`, `correlation_id` and the attempt count —
  plus a Powertools metric (`IntakeOutcomes`, dimensions `outcome`/`entry=async`).

### 7. Reconciliation sweeper

`sweeper.py` — the ADR-0010 lifecycle driver. **Trigger:** EventBridge
Scheduler rule, `rate(1 minute)` (`sweeper_interval`, §3.3), invoking the
sweeper Lambda by its **function ARN directly — no alias** (the `live` alias is
a durable-functions convention, AGENTS.md §8.3; the sweeper is a **plain
Lambda**, not a durable execution, per ADR-0010, and `GalaxyPythonFunction`
creates no alias — the event-hub outbox-sweeper is the identical delivered
precedent).

**Scan:** one parameterized query per run:

```sql
SELECT ... FROM inventory_update
 WHERE state IN ('accepted','sent') AND confirm_by < now()
 ORDER BY confirm_by
 LIMIT <batch>;   -- bounded page; the sweeper is idempotent and re-runs each interval
```

**Per instruction** (each is an independent guarded transaction; a failure on
one does not block the others):

- **`sent` past `confirm_by`** (the confirmation did not arrive):
  1. **Poll first** (the polling fallback): `HubSeam.poll_status(system_id,
     "applyInventoryUpdate", external_ref)`. If `confirmed` → the guarded
     confirmation transition (§3.6) — applied exactly once even if the callback
     also arrives.
  2. Else if `attempts < max_attempts` → **re-dispatch with the same
     idempotency key** (the same dispatch path as §3.2; `attempts += 1`,
     `confirm_by = now + confirmation_timeout`). The SoT applies exactly once
     (idempotency key).
  3. Else (`attempts >= max_attempts`) → guarded `sent → failed` + fallout item
     + `InventoryUpdateStateChangeEvent(failed, lastError)`; the projection's
     `in_flight_update_id` is cleared, the confirmed state unchanged.
- **`accepted` past `confirm_by`** (the dispatch never established — e.g. the
  inline attempt failed retryably, or the accept Lambda crashed after commit):
  1. If `attempts < max_attempts` → **re-dispatch with the same key** (the same
     dispatch path; `attempts += 1`). On `completed` → `confirmed`; on
     `accepted` → `sent`; on retryable failure → stay `accepted`,
     `confirm_by = now + backoff(attempts)`.
  2. Else → guarded `accepted → failed` + fallout item + event.

**Concurrency:** the sweeper is a second writer on the instruction table
(ADR-0010's accepted negative). The guarded transitions + py-common's bounded
OCC retry make a lost race (e.g. a callback confirming while the sweeper polls)
a clean no-op or 409, never a double projection change or double event. The
sweeper takes no locks; it relies on the state guard.

**Jeopardy/rollover:** none — the lifecycle is minutes-scale (ADR-0010); the
1-year durable rollover guard is a plan-item concern and is deliberately
**absent** here.

### 8. Event publication

**EventSpec / outbox / publish ordering** (`events.py`), per event:

| Event | `subject` / `orderid` | `data.event` body | Written when |
|---|---|---|---|
| `InventoryUpdateStateChangeEvent` | instruction id / order id | `{"inventoryUpdate": {id, state, inventoryType, action, orderId, orderItemId, siteId, attempts, assignedSystemId, externalRef, lastError?, confirmedAt?}}` | every committed instruction transition (accepted, sent, confirmed, failed, cancelled) |
| `ProductStateChangeEvent` | projection entry id / order id | `{"product": {id, status, productOrderItem, place, confirmedAt}}` | the confirmation transaction (product) |
| `ServiceStateChangeEvent` | projection entry id / order id | `{"service": {id, state, serviceOrderItem, place, confirmedAt}}` | the confirmation transaction (service) |
| `ResourceStateChangeEvent` | projection entry id / order id | `{"resource": {id, state, resourceCharacteristic, place, confirmedAt}}` | the confirmation transaction (resource) |

All four: `component="inventory-sync"`, `order_id=<order id>` (the `orderid`
extension — required, the spec mandates it on all four), `correlation_id` = the
acting request's. Inside the **same `db.transaction`** as the state change:
`OutboxWriter(table="inventory_sync_outbox").write(conn, spec,
correlation_id=...)` — `build_envelope` per the platform contract;
`assert_no_secrets` runs before the row is written; row `id` == envelope
`eventId`. **After commit:** `HubPublisher.publish(row.envelope)`; on success a
conditional `UPDATE inventory_sync_outbox SET published_at = now() WHERE id =
%s AND published_at IS NULL`; on `HubPublishError` the handler logs + records
the `PublishFailures` metric and **moves on** — the response is unaffected and
the hub sweeper republishes (at-least-once; retry ownership is layered,
AGENTS.md §2.4). Rejected transitions never reach this code. The confirmation
transaction writes **two** outbox rows (the instruction state change + the type
state change) in one transaction — exactly one event per effect, zero for
rejected commands.

**Token provider** (`m2m.py`, the delivered product-ordering pattern,
parameterized): read the client secret from Secrets Manager
(`galaxy/dev/inventory-sync/m2m-client-secret` — the SecretString IS the
secret), exchange at `GALAXY_AUTH_TOKEN_ENDPOINT` with `GALAXY_M2M_CLIENT_ID`
(client-credentials grant), cache the token 55 min per warm environment; the
secret value is never logged, cached or returned.

**Sweeper registry** (the only event-hub touch): the `Galaxy-dev-EventHub`
stack's sweeper function env `GALAXY_OUTBOX_TABLES` gains
`inventory_sync_outbox` — additive config, regex-validated before interpolation
(D9/m-0027 pattern). No sweeper code change.

### 9. Inventory simulator

`simulators/inventory` (Python 3.13, `uv` workspace member), the ADR-0008
shape: standalone stack `Galaxy-dev-InventorySimulator` with its own API
Gateway HTTP API + router Lambda, ephemeral run state in a simulator-owned
DynamoDB single table, an admin-protected `/_sim/inventory` control API, and
**no M2M client** (it is a target, not a client). It publishes **no** hub
events (CPQ precedent) — confirmations go through the response or the callback
only.

**Scenario-script schema.** Four scripted scenarios (the contract's `Scenario`
enum), each a deterministic script over the apply path:

| Scenario | Apply response | Confirmation | Platform path exercised |
|---|---|---|---|
| `happy-path` | `201` + the item (sync mode) / `202` + externalRef (callback mode) | in the response, or via the signed callback after `callbackDelayMs` | the happy path |
| `reject` | TMF-shaped `409` naming the reason | none (nothing applied) | non-retryable → immediate failed + fallout (§3.5) |
| `timeout` | no response within the read timeout (the update **is** applied late) | a same-key retry returns the original result | retryable → bounded retries, at most one confirmed change |
| `late-confirm` | `202` immediately | applies + confirms after `callbackDelayMs` (> the platform's confirmation deadline) | the polling fallback retrieves the confirmation |

**Seeded-RNG derivation for identical replay.** A seeded RNG derived from
`(seed, scenario, update_counter, attempt)` (the CPQ precedent's derivation)
decides injected latencies and failure injection, so the same seed plus the same
scenario replays the same outcome pattern (the spec's "same seed replays
identically"). The **inventory item id is deterministic** —
`inv-<sha256(seed|inventoryType|orderId|orderItemId|siteId)[:12]>` — so polling
resolves it and replays are identical. The update record id is a random UUID
(not part of the outcome pattern).

**`inventory-simulator-state` DynamoDB single table** (on-demand + TTL,
simulator-owned, nobody else reads it):

| PK | SK | Contents |
|---|---|---|
| `CONFIG#global` | `config` | scenario, seed, latencyMs, failureRate, callbackDelayMs, completionMode, callbackUrl, updateCounter |
| `ITEM#<type>#<id>` | `meta` | the inventory item (TMF637/638/639 shape) |
| `ITEMIDX#orderitem#<type>#<orderId>#<orderItemId>#<siteId>` | `meta` | → the item id (the order-item index; termination resolves the item by order item reference) |
| `UPDATE#<updateId>` | `meta` | the update record (payload, response, state, attempts, timestamps) |
| `UPDATEIDX#orderitem#<type>#<orderId>#<orderItemId>` | `<updateId>` | → the update record (the history query by order item) |
| `IDEM#<idempotencyKey>` | `meta` | the original result (the idempotency record — a duplicate returns it) |

TTL is set on `UPDATE#` rows (ephemeral run state, e.g. 7 days); `reset`
deletes all rows and restores the seeded default config.

**Idempotent application.** `POST` records `(idempotencyKey → original result)`
in `IDEM#`; a duplicate `POST` with the same key returns the **original** result
(same status and body) and applies nothing (the spec's "duplicate update is
applied once"). Distinct updates (different keys) apply separately.

**Callback signing.** In `callback` mode (and `late-confirm`), after
`callbackDelayMs` the simulator POSTs the confirmation to `callbackUrl` (the
hub's callback receiver), signing with `X-Galaxy-Signature` = HMAC-SHA256 over
`"<timestamp>.<body>"` with the **registry entry's callback secret** in the
hub-managed namespace `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`
(Secrets Manager, scoped `GetSecretValue` for the simulator's role) — exactly
like a real system would (the integration-hub skill). The simulator's role
reads **only** this secret and its own API key — **never** the receiver secret
`galaxy/dev/inventory-sync/callback-hmac` that authenticates confirmations to
inventory-sync's callback route (TM-IS-01 fix; §4.2/§10). When the real hub
(change 7) lands, it owns the registry namespace and verifies this leg; until
then the test-scoped stub verifies it in-process (§4).

**`callbackUrl` guard (TM-IS-03).** `callbackUrl` is admin-configurable and the
simulator POSTs signed payloads to it — the same SSRF-shaped surface the CPQ
simulator's `targetUrl` had. It is validated with the **CPQ `url_guard`
pattern** at **config-write** (`PUT /_sim/inventory/config`) **and at every
callback-send**: https-only; IP literals and every resolved address in
127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7, ::1 and
fe80::/10 are rejected; redirects are not followed (or are re-validated);
resolution failure **fails closed** (the config write is rejected with a TMF
400 and the previous config stays in effect; a send-time guard failure aborts
the callback and is logged). Residuals inherited from TM-CPQ-01: DNS TOCTOU
between check and send — bounded by the admin-only surface and the fail-closed
ranges.

**Registry entry auth (hub → simulator).** The registry entry's auth type is
**`api-key`** (header `X-Api-Key`); the key value lives only in Secrets Manager
(`galaxy/dev/inventory-simulator/api-key`), the simulator's role reads it
(scoped `GetSecretValue`), the hub/stub reads it to authenticate. The control
API uses the admin Cognito JWT instead (no new Cedar policy — ADR-0008). A
missing or wrong key → TMF-shaped 401.

### 10. CDK stack and deployment wiring

Two new stacks plus three additive entries. Deploy order (stack dependency):

```text
Foundation → Identity → ComponentIdentities → EventHub → … → InventorySimulator
                                                     … → InventorySync
```

(The two new stacks are independent of each other.)

**Additive entries (exact config keys):**

| Stack | Key | Change |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | `PUBLISHER_REGISTRY` | += `{component: 'inventory-sync', clientName: 'galaxy-dev-inventory-sync-m2m', secretName: 'galaxy/dev/inventory-sync/m2m-client-secret'}`; its client id folds into the hub audience automatically |
| `Galaxy-dev-Identity` | `buildCedarSchema()` | += `GalaxyIdentity::Action::"submitInventoryUpdate"` and `GalaxyIdentity::Action::"manageInventoryAssignment"` (the TM-SC-5 pattern) |
| `Galaxy-dev-EventHub` | sweeper env `GALAXY_OUTBOX_TABLES` | += `inventory_sync_outbox` |

**`Galaxy-dev-InventorySync`** (new) — `infra/lib/inventory-sync-stack.ts`.
Props from the existing stacks' outputs: `dsqlClusterEndpoint`,
`dsqlClusterArn`, `idempotencyTableName`, `policyStoreId`, `policyStoreArn`,
`userPoolId`, `userPoolArn`, `webClientClientId`, `hubPublishUrl` (EventHub),
`authTokenEndpoint` (Identity), `m2mClientId` (ComponentIdentities),
`submitterClientId` (the future orchestration M2M client, or a test client —
for this change wired from the ComponentIdentities `inventory-sync` entry, the
only deploy-time client token; it doubles as the sync leg's submitter client
until change 6 supplies the orchestration client). **No `submitterRoleArn`
prop:** no existing stack owns a submitter role (the orchestration stack is
change 6), so this stack **creates** the dedicated submitter execution role
(`galaxy-dev-inventory-sync-submitter`, trust = account root — the dev test
harness assumes it, change 6's orchestration imports the output) and grants it
`SendMessage` on the intake queue only (board m-0329).

| Construct | Notes |
|---|---|
| `InventorySyncApiFunction` | `GalaxyPythonFunction` (entry `services/inventory-sync`, handler `inventory_sync.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (PKCE + the submitter client id), `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_SEAM` (`stub` \| `http`), `GALAXY_HUB_URL` (when `http`), `GALAXY_CALLBACK_HMAC_SECRET_ARN` (**API
function only** — TM-IS-04: the consumer and sweeper do not get this var),
retry-policy vars (§3.3). `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `InventorySyncConsumerFunction` | `GalaxyPythonFunction` (handler `inventory_sync.consumer.handler`), same env **minus the JWT/Cedar/idempotency vars and minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`** (TM-IS-04: the consumer never verifies a callback — only the API function's callback route does) — it **retains** `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL` and `GALAXY_HUB_SEAM`/`GALAXY_HUB_URL`, because the shared accept module reads the M2M secret and dispatches on the queue path too; no JWT/Cedar step on the queue path (§6); SQS event source on the intake queue, `ReportBatchItemFailures`, batch size 10 |
| `InventorySyncSweeperFunction` | `GalaxyPythonFunction` (handler `inventory_sync.sweeper.handler`), same env as the consumer **minus the SQS-specific vars and minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`** (TM-IS-04 — the sweeper never verifies a callback either); invoked by the Scheduler rule; **no** SQS, **no** VP (the sweeper acts on committed state, no Cedar) |
| `IntakeQueue` + `IntakeDlq` | standard SQS queue `galaxy-dev-inventory-sync-intake` + DLQ, `maxReceiveCount` 5 (AGENTS.md §2.4); queue policy: `SendMessage` only from the **dedicated submitter execution role this stack creates** (`galaxy-dev-inventory-sync-submitter`, trust = account root; `queue.grantSendMessages(submitterRole)` — scoped to the queue ARN, never a wildcard; board m-0329); ESM: the consumer role gets `ReceiveMessage`/`DeleteMessage` on the queue + DLQ only |
| `SweeperSchedule` | EventBridge Scheduler rule `rate(1 minute)` targeting the sweeper function **by function ARN directly — no alias** (plain Lambda per ADR-0010; the event-hub outbox-sweeper precedent; board m-0330) |
| `InventorySyncApi` | `GalaxyHttpApi` (`galaxy-dev-inventory-sync`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /tmf-api/inventorySyncManagement/v5/<proxy+>` → the API function, default stage throttle |
| `MigrationFunction` + `Custom::GalaxyInventorySyncMigrations` | byte-identical bundled copies of `services/inventory-sync/migrations/` + `outbox/` (parity unit test); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger; **seeds the three assignments** (product/service → the simulator registry entry, resource → NULL) |
| `CfnPolicy` ×3 | `name/inventorySubmitUpdate`, `name/inventoryManageAssignment`, `name/inventorySyncPublishBinding` (§5) in the existing policy store — CDK `CfnPolicy` constructs interpolating the **consumed** client-id tokens at deploy |
| `CallbackHmacSecret` | Secrets Manager `galaxy/dev/inventory-sync/callback-hmac` — the **receiver** callback secret (TM-IS-01): read **only** by the API function's role; the hub/stub signs with it in production, the test-scoped stub reads it in-process. No other function or role gets a read |
| Outputs | `ApiEndpoint`, `IntakeQueueUrl`, `IntakeQueueArn`, `SubmitterRoleArn` (for the cross-stack grant) |

**`Galaxy-dev-InventorySimulator`** (new) — `infra/lib/inventory-simulator-stack.ts`.
Independent of InventorySync.

| Construct | Notes |
|---|---|
| `InventorySimulatorFunction` | `GalaxyPythonFunction` (entry `simulators/inventory`, handler `inventory_simulator.router.handler`). Env: `SIM_STATE_TABLE_NAME`, `SIM_API_KEY_SECRET_ARN`, `SIM_CALLBACK_HMAC_SECRET_ARN` (**the registry entry's callback secret**, hub-managed namespace — §9; never the receiver secret), `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL` (control-API admin check) |
| `SimStateTable` | DynamoDB on-demand `inventory-simulator-state` + TTL (§9) |
| `InventorySimulatorApi` | `GalaxyHttpApi` (`galaxy-dev-inventory-simulator`), route `ANY /<proxy+>` → the function (both the TMF paths and `/_sim/inventory`) |
| `ApiKeySecret` + `RegistryCallbackSecret` | Secrets Manager `galaxy/dev/inventory-simulator/api-key` and `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` (the **hub-managed registry namespace** — created by this stack until change 7's hub takes ownership of the namespace; the simulator's role reads both, scoped). The **receiver** secret `galaxy/dev/inventory-sync/callback-hmac` is created by the `Galaxy-dev-InventorySync` stack and read **only** by the API function's role (the hub/stub signs with it in production; the test-scoped stub reads it in-process) — TM-IS-01 split |
| Outputs | `ApiEndpoint`, `ApiFunctionRoleArn` (the registry entry points at it) |

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN —
  ICA-12); `verifiedpermissions:IsAuthorized` (**policy-store ARN**);
  `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/inventory-sync/m2m-client-secret*` and
  `secret:galaxy/dev/inventory-sync/callback-hmac*`; DynamoDB **all five
  idempotency verbs** on the shared idempotency table (the m-0015 lesson). No
  SQS.
- *Consumer function:* SQS `ReceiveMessage`/`DeleteMessage` on the intake
  queue + DLQ, plus `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/inventory-sync/m2m-client-secret*` **only** (TM-IS-04:
  no callback-secret scope — the consumer never verifies a callback). No VP,
  no DynamoDB, no JWT verification.
- *Sweeper function:* `dsql:DbConnect` + `DbConnectAdmin`, and
  `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/inventory-sync/m2m-client-secret*` **only** (TM-IS-04);
  **no** SQS, **no** VP, **no** DynamoDB.
- *Migration function:* `dsql:DbConnect` + `DbConnectAdmin` only.
- *Submitter role (created by this stack):* `sqs:SendMessage` on the intake
  queue **only** (the scoped grant above; trust = account root so the dev test
  harness and the future orchestration can assume it — change 6 revisits the
  trust scope when its execution role exists, tasks.md forward obligation
  (b)).
- *Simulator function:* DynamoDB CRUD + TTL on `inventory-simulator-state`;
  `secretsmanager:GetSecretValue` scoped to its API key
  (`secret:galaxy/dev/inventory-simulator/api-key*`) and the **registry
  entry's callback secret** (`secret:galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac*`) — **never** the receiver secret
  `secret:galaxy/dev/inventory-sync/callback-hmac*` (TM-IS-01). No DSQL, no VP.
- No IAM users, no roles for team members, no VPC anywhere.

### 11. Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  the submitter system client id;
- **two fail-closed Cedar decisions** (`submitInventoryUpdate`,
  `manageInventoryAssignment`); the assignment decision **excludes system
  clients** (a machine never repoints a source of truth); reads auth-only (no
  scoping dimension exists yet — customer scoping arrives with changes 19–23);
- **the async channel's trust note (flagged for the threat model):** the SQS
  queue is IAM-only — `SendMessage` from the submitter's execution role is the
  authorization boundary for the async entry; messages carry no caller token,
  so a principal with `sqs:SendMessage` on the queue can submit instructions as
  any idempotency key. Accepted for the showcase (the queue policy is the
  control); recorded here for the security reviewer;
- **the callback endpoint's HMAC** (§4.2): timestamped, 5-minute replay window,
  constant-time comparison, secret only in Secrets Manager; uncorrelatable or
  unsigned callbacks are rejected and logged with their correlation id;
  duplicate deliveries are no-ops. **Split secret topology (TM-IS-01):** the
  receiver secret `galaxy/dev/inventory-sync/callback-hmac` is held only by
  the hub/stub (signer) and the API function (verifier); the simulator/live
  SoT signs its callback to the hub's receiver with the registry entry's
  callback secret (hub-managed namespace) and never holds the receiver secret
  — no external system can forge a confirmation to the public endpoint;
- **the simulator's `callbackUrl` guard (TM-IS-03):** the CPQ `url_guard`
  pattern (https-only, private/link-local/metadata ranges rejected, re-checked
  at config-write and send, fail closed) — §9;
- the dedicated M2M publish client bound to `sourceComponent ==
  "inventory-sync"` (ADR-0003); `assert_no_secrets` on every outbox envelope
  before the row is written;
- parameterized SQL only; closed Pydantic models at every boundary (the
  contract's `additionalProperties: false` makes Schemathesis exercise it);
  `X-Correlation-Id` substitution (never echoed, never logged raw);
- no caller-supplied URL is ever fetched (the only outbound calls are the fixed
  hub and hub-publish URLs from stack config — no SSRF surface; the hub's SSRF
  guard covers the simulator/live target);
- data classification: instruction payloads carry order-item, site and
  inventory references — business-confidential, not PII in the walking
  skeleton; logs stay redacted; event payloads carry the TMF resource shape
  only.

### 12. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + the submitter client id (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table (API function only) |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_HUB_SEAM` | this stack | `stub` (test-scoped, until change 7) \| `http` (the real hub) |
| `GALAXY_HUB_URL` | this stack (when `http`) | the hub's invoke/poll base URL (fixed — no SSRF) |
| `GALAXY_CALLBACK_HMAC_SECRET_ARN` | this stack | the **receiver** callback HMAC secret (Secrets Manager ARN) — **API function only** (TM-IS-04: not set on the consumer or sweeper) |
| `GALAXY_INVENTORY_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` | this stack | the retry policy (§3.3) |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |
| `SIM_STATE_TABLE_NAME` / `SIM_API_KEY_SECRET_ARN` / `SIM_CALLBACK_HMAC_SECRET_ARN` | the simulator stack | the simulator's run state + its API key + the **registry entry's callback secret** (hub-managed namespace — never the receiver secret) |

Secrets: `galaxy/dev/inventory-sync/m2m-client-secret`,
`galaxy/dev/inventory-sync/callback-hmac` (the **receiver** secret — hub/stub
signs, API function verifies; TM-IS-01),
`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` (the
registry entry's callback secret — hub-managed namespace; simulator signs its
callback to the hub receiver),
`galaxy/dev/inventory-simulator/api-key` (Secrets Manager only; no SSM
parameters, no secret values in config, logs or responses). Feature flags:
`GALAXY_HUB_SEAM` is the only seam toggle.

### 13. Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience; bad callback HMAC | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`, `InvalidSignature` (delivered auth reasons) |
| Cedar deny (no `submitInventoryUpdate` / `manageInventoryAssignment` on a command) | 403 | `403` / `Forbidden` + `denied` audit entry |
| VP unavailable / timeout on a command | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown instruction / projection / fallout / assignment id; callback `externalRef` matches no instruction | 404 | `404` / `NotFound` |
| Invalid payload: missing required field, unsupported `action`, any key outside a closed payload's allowlist (incl. `state` on create), `inventory`/`inventoryType` mismatch, unknown `fields=` attribute, malformed callback body, async message missing the `Idempotency-Key` attribute | 400 | `400` / `InvalidInput` — `message` names the offending field; on the async entry the missing-attribute case is **permanent** (logged + acked, §6) |
| Unassigned source of truth at submission | 400 | `400` / `NoSourceOfTruthAssigned` — names the type; **no instruction created** |
| Command without `Idempotency-Key` (create) | 400 | `400` / `MissingIdempotencyKey` |
| Cancellation past the point of no return (`sent`/`confirmed`/`failed`) | 409 | `409` / `PastPointOfNoReturn` — instruction unchanged, update never recalled |
| Retry of a non-`failed` instruction | 409 | `409` / `StateConflict` — unchanged |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

Downstream-error mapping: the hub is the only downstream dependency for
dispatch — a `ConnectorResult.failed` is classified retryable/non-retryable
(§3.5) and drives the sweeper, **never** an API error on the submit (the submit
already committed); the hub publish failure is **not** an API error (absorbed
post-commit, recovered by the sweeper, §8).

### 14. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — every state-transition edge (incl. the
  PONR cancel 409s, the operator-retry re-entry, the guarded-transition
  no-op/409 outcomes), the error-classification predicate (§3.5 — retryable vs
  permanent), the outbound TMF body construction for all three families (§3.4,
  incl. the TMF639 state mapping and the `galaxyOrderItemRef` +
  `galaxyOrderId` characteristics),
  the assignment-resolution rule (unassigned → 400), the accept algorithm's
  ordering (validation before any write; unique-violation → original result);
  `repository.py` SQL against the in-memory fake executor; router dispatch; the
  event-spec construction (subject/orderid/extensions per event type); the
  outbox DDL parity test; the simulator's seeded-RNG derivation and
  deterministic item-id derivation (replay determinism); the simulator's
  `callbackUrl` guard (url_guard pattern: https-only, private/link-local/
  metadata ranges rejected, re-checked at config-write and send, fail closed
  on resolution failure — TM-IS-03); the divergence recording when a guarded
  confirmation transition finds the instruction `cancelled` (log +
  `InventorySyncDivergence` metric + fallout item — TM-IS-02); the callback
  secret split (the simulator's role resolves only the registry-entry secret,
  never the receiver secret — TM-IS-01).
- **Contract** (Schemathesis against
  `contracts/openapi/inventory-sync.yaml` and
  `contracts/openapi/simulators/inventory.yaml`): a WSGI harness wrapping the
  router handler with fakes — fake connection provider, fake VP client
  (allow/deny/unavailable), fake `HubSeam` (completed/accepted/failed
  retryable/failed permanent), moto for the DynamoDB idempotency table — the
  `tests/contract/identity_wsgi.py` pattern. Covers the 400/401/403/404/409/503
  response shapes, paging headers and `fields=` for every operation. The closed
  payloads (`additionalProperties: false`) are pinned by explicit tests; no
  header-parameter constraints to exclude (m-0139 lesson applied up front). The
  callback operation is tested for the 401 `InvalidSignature` and 404
  unknown-`externalRef` shapes.
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows against
  the deployed stack with real Cognito tokens (`galaxy-admin` for the admin
  blanket permit; the submitter M2M client for the intake grant; a non-operator
  caller for the 403 branches). **Seed data:** the three assignments are seeded
  by the migration custom resource; the simulator is reset to a known state
  (`POST /_sim/inventory/reset`) in test setup. The four scenarios are driven
  through the simulator's control API (`PUT /_sim/inventory/scenario`).
  Teardown deletes seeded instructions via admin DSQL access.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the event-hub
  API) with query `component=inventory-sync` (the reliable pattern, m-0082),
  transition an instruction, then poll the listener's delivery queue: exactly
  one envelope with the expected `subject`, `correlationid`, `orderid` and
  `data.event` body.
- **Traceability plan** (every one of the 52 spec-delta scenarios — 34
  inventory-sync + 18 simulators — maps to at least one automated test; the
  matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| **inventory-sync** | |
| Product activation updates product inventory | integration (happy-path submit → TMF637 body sent, references order item) + unit (body construction) |
| Update targets the registered system, not a hard-coded one | integration (switch assignment → new system, no call to old) |
| Service assignment updates service inventory | integration (service submit → TMF638 body, order item + site) |
| Unassigned inventory type is rejected at submission | unit + integration (resource unassigned → 400 naming type, no instruction) |
| Projection updates after confirmation | integration (confirm → projection active + timestamp, no in-flight) |
| Projection is unchanged while confirmation is pending | integration (sent, unconfirmed → previous state + in-flight visible) |
| Failed update does not change the projection | integration (reject → failed, projection unchanged) |
| Projection is queryable by order and site | contract (filters + totals headers) + integration |
| Resent update does not double-apply | integration (same key → SoT applies once, projection unchanged) + unit (unique-violation path) |
| Redelivered confirmation is applied once | integration (redeliver callback → no-op, projection/timestamp unchanged) |
| Rejected update creates a fallout item | integration (reject → failed + fallout naming order item/system/reason, projection unchanged) |
| Timed-out update is retried within policy | integration (timeout → retried same key, at most one confirmed change) |
| Operator retries a failed update | integration (retry → re-sent same key, on confirm projection updates + fallout resolved) |
| Retry by an unauthorized caller is forbidden | integration (non-operator → 403, update unchanged) |
| Order view shows inventory state | integration (query confirmed order item → active + timestamp) |
| Collection retrieval is paginated with totals | contract (headers) + integration |
| Unauthenticated read is rejected | contract (401 shape) + integration |
| Sync submission creates the instruction | integration (201 accepted, retrievable) + unit (accept algorithm) |
| Async submission with the same key returns the original result | integration (async channel same key) + unit |
| Invalid payload is rejected | unit (each 400 rule) + integration |
| Unauthenticated caller is rejected | contract (401 shape) + integration |
| Caller without the required permission is forbidden | integration (non-operator submit → 403) |
| Instruction carries the TMF630 resource shape | contract (id/href/@type) + integration |
| Collection is filterable by state | contract + integration |
| Assignment is read and changed | integration (PUT replace → 200, subsequent updates to new system) |
| Unauthorized assignment change is forbidden | integration (system client / non-admin → 403, unchanged) |
| Assignment collection reports every type | integration (three entries, assigned or unassigned marker) |
| Cancellation before dispatch | integration (accepted → cancelled, no call, projection unchanged) |
| Cancellation after confirmation terminates inventory | integration (terminate instruction → confirmed → projection terminated + event) |
| Cancellation of a dispatched update is reported past the point of no return | integration (sent → cancel → 409, unchanged) |
| Instruction transition publishes an event | event leg (exactly one envelope, subject/extensions) |
| Confirmed activation publishes the inventory state change event | event leg (`ProductStateChangeEvent`, order item/site/state/timestamp) |
| Confirmed termination publishes the inventory state change event | event leg (type event, state terminated) |
| Failed update publishes a failure event | event leg (`InventoryUpdateStateChangeEvent` failed, reason) |
| **simulators** | |
| Product activation is accepted and confirmed | integration (simulator records + confirms, response or callback) |
| Termination updates the inventory item | integration (item → terminated, confirmation references same update) |
| Recorded update carries the order item reference | integration (record shows order item + conformant payload) |
| The simulator publishes no hub events | integration (listener receives nothing from the simulator) |
| Duplicate update is applied once | integration (same key → unchanged, original result) |
| Distinct updates apply separately | integration (two keys → both recorded) |
| Reject scenario drives fallout | integration (reject → TMF error, platform records fallout) |
| Timeout scenario exercises retries | integration (timeout → retried same key) |
| Late-confirm scenario exercises the polling fallback | integration (late confirm → poll retrieves, applied once) |
| Same seed replays identically | unit (seeded-RNG + item-id derivation) + integration (two runs, same pattern) |
| Inventory item is retrievable by id | integration (GET item → state + order item reference) |
| Update history is paginated | contract (headers) + integration |
| Reset clears state | integration (reset → empty reads) |
| Unauthenticated caller is rejected | contract (401 shape) + integration |
| Caller without the admin role is forbidden | integration (non-admin → 403, unchanged) |
| Admin is authorized | integration (admin selects scenario → 200) |
| Deployed API matches the published description | contract (Schemathesis against the simulator contract) |
| Accepted payloads conform to the TMF schemas | contract (recorded payload validates against the published TMF637/638/639 schema) |

### 15. Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — the inventory-update lifecycle is **plain Lambdas plus a
  reconciliation sweeper** (ADR-0010), **not** a durable execution. There are no
  durable steps, no `wait_for_callback`, no compensation sagas, no jeopardy
  timers and **no 1-year rollover guard** here (those are plan-item concerns,
  orchestration change 6; the lifecycle is minutes-scale). The seam: the
  fulfillment step (change 6's plan item) decides **when** an update is needed
  and submits the instruction over sync REST or the async channel; it may wait
  on `InventoryUpdateStateChangeEvent` for `confirmed`.
- **MCP/agents:** none (proposal scope). The seam:
  `contracts/openapi/inventory-sync.yaml` is kept strictly TMF630-conformant
  (Galaxy extensions clearly marked) so it doubles as the future AgentCore
  Gateway tool surface for the inventory agent (change 12) without rework.
- **UI:** none (Studio ops cockpit and Project Portal views are changes
  19–23). The seam: the contract is the generated-client source for
  `packages/api-clients`, the projection API is what the cockpit/portal read,
  and the four events are the feed their projections will consume.

### 16. Resolved HLD open questions

1. **Exact Galaxy-extension resource paths and field names; the
   TMF637/638/639 v4 outbound shapes; the simulator contract; the AsyncAPI
   channels** — resolved in §1 and the three contract files: the four
   Galaxy-extension resources under `/tmf-api/inventorySyncManagement/v5`; the
   instruction carries a compact inventory reference and inventory-sync builds
   the TMF v4 outbound bodies at dispatch (§3.4, verified against the published
   TMF637/638/639 v4.0.0 swagger, incl. the TMF639 state mapping and the
   `galaxyOrderItemRef` + `galaxyOrderId` characteristics); the simulator contract carries the TMF
   paths verbatim + the `/_sim/inventory` control API; the AsyncAPI channels are
   the four event types. Does not change the specs.
2. **Default retry policy values and the confirmation deadline** — resolved in
   §3.3: `max_attempts=3`, backoff 2 s ×2.0 up to 60 s (jittered),
   `confirmation_timeout=30 s`, `dispatch_grace=30 s`, `sweeper_interval=60 s`;
   all configuration (§12), satisfying the spec's "configured policy".
3. **Whether the assignment resource is replaced via `PUT` or `PATCH`** —
   resolved: **`PUT`** (full replace, idempotent by construction), matching the
   spec's "replaces the product assignment" (§1). The spec only requires the
   observable switch.