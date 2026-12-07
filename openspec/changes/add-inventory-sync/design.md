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
  HMAC-signed with the registry entry's callback secret (Secrets Manager,
  scoped read for the simulator's role).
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
- **[One more Secrets Manager secret + simulator callback secret]** → ~$0.40
  + ~$0.40/month (ADR-0003 category, already accepted). No hourly-charged
  service is introduced.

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
        SEC["🔒 Secrets Manager<br/>M2M + callback secrets"]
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
  simulator's role reads only its own callback secret; no IAM users, no roles
  assigned to team members.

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
the buildable source for `tasks.md`.)*