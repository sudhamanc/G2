# Design

> Change: `add-nrm-simulator-and-billing-bridge` (roadmap #4 — the Billing track).
> **FAST-TRACK combined pass:** this file carries BOTH the `## High-level design`
> and the `## Detailed design` sections (the usual architect/designer split is
> collapsed for speed, per the factory log). The delivered architecture
> (AGENTS.md §2, `docs/architecture/architecture-brief.md`) is referenced, not
> restated; only billing-bridge-specific decisions are added here.

## Context

Galaxy completes fulfillment but nothing tells the revenue-management system
that a product is now billable: charges are never started, cancellations never
stop them, and operations cannot see what is billing, pending or failed. This
change delivers the **billing-bridge** component (the Galaxy ↔ NRM edge) and
the **NRM simulator** (the billing system of record stand-in). NRM
(Netcracker Revenue Management) is not built here — it is integrated and
simulated; Galaxy updates NRM, it does not own it.

The change builds on delivered capabilities:

- **party-account** — the billing-account references (TMF666 v5 account
  shape) the instructions charge against;
- **integration-hub** — the system registry (kind `billing` entries), the
  connector transports, the `/invoke` + `/poll` seam (ADR-0016), the callback
  receiver, the `hub_caller` registry and the SSRF guard;
- **event-hub** — the EventBridge bus, the hub-boundary publish endpoint
  (ADR-0001), the transactional-outbox sweeper and the TMF688 hub/listener;
- **product-catalog** — the product specifications whose `billable`
  characteristic decides billability;
- **identity-access** — Cognito, Verified Permissions (Cedar) and the
  order-operations / admin roles.

The closest delivered precedent is **inventory-sync** (a plain-Lambda
lifecycle over the hub seam with a reconciliation sweeper, fallout and
outbox events — ADR-0012); this design follows its topology deliberately and
notes every deviation.

## Goals / Non-Goals

**Goals**

- Charge start on confirmed activation of a billable order item; charge stop
  on cancellation/termination after the point of no return — both to the
  **registry-resolved** billing system (kind `billing`), never hard-coded.
- A TMF630-style instruction resource with the state machine
  `accepted → sent → confirmed | failed` (or `cancelled` before dispatch),
  PONR at dispatch.
- Sync REST + async channel over **one** idempotent handler; duplicates never
  double-bill (the instruction key and the billing system's own idempotency
  both guard).
- Per-order-item billing state (`not-billable | pending | active | stopped |
  failed`) with last-transition timestamps, queryable per order item and per
  billing account.
- Bounded retries with the same idempotency key; exhaustion → `failed` +
  fallout item; authorized operator retry.
- TMF688 events: `BillingInstructionStateChangeEvent` per instruction
  transition, `CustomerBillStateChangeEvent` (TMF678) per confirmed
  billing-state change — transactional outbox.
- The NRM simulator: vendor-style billing API, seeded demo accounts,
  configurable latency/failure/callback-delay, five scripted scenarios,
  admin-protected control API, resettable charge history — deployed like the
  other simulators so the registry points at it by URL and a live NRM swaps
  in with no deploy.

**Non-Goals**

- Building NRM; real NRM connectivity (the registry `mode: live` swap is the
  demo path, not this change's deliverable).
- Customer-bill generation, bill runs, payments, invoicing beyond the TMF678
  shape reference; billing amendments/revisions (only start and stop).
- Studio/Project Portal screens and ADK agents for billing (later roadmap
  changes — the ops cockpit, roadmap #19, surfaces billing state and fallout).
- Wiring billing steps into fulfillment patterns (orchestration, change 6,
  becomes the submitter; this change's async channel is its seam).

## Decisions

- **D1 — One service, one HTTP API, two entry Lambdas over one handler
  module.** `services/billing-bridge` exposes one HTTP API
  (`galaxy-dev-billing-bridge`, base path
  `/tmf-api/billingBridgeManagement/v5` — a Galaxy-extension namespace in
  TMF630 style, since no TMF API defines charge start/stop instructions),
  dispatched by a router Lambda; auth is handler-side (`tmf_handler`) so 401s
  keep the TMF `Error` body. The async entry is a second Lambda (SQS event
  source) importing the **same** accept module — the exact inventory-sync /
  product-ordering topology. *Alternative rejected:* one Lambda with both
  triggers — mixes concurrency and deployment concerns for zero benefit.
- **D2 — The async channel is a standard SQS queue + DLQ (`maxReceiveCount`
  5) with an SQS event-source consumer.** Message contract: `MessageBody` =
  the `BillingInstructionCreate` JSON (the **same payload** as the REST
  create), `MessageAttributes` = `Idempotency-Key` (required) and
  `X-Correlation-Id` — the product-ordering / inventory-sync intake contract,
  reused. Standard (not FIFO): no per-order ordering requirement; the
  unique-key guard (D3) makes out-of-order duplicates safe. Error
  classification is layered (AGENTS.md §2.4): **permanent** rejections
  (TMF 400/404/409) are logged and acked; **transient** failures (hub 5xx,
  DSQL/OCC exhaustion) raise → redelivery → DLQ after 5 attempts, where the
  Studio redrive picks them up. The activation-confirmation and
  order-cancellation signals are translated **upstream** into instruction
  messages (the future orchestration fulfillment step is the submitter; the
  test harness and demo play that role today) — the bridge's contract is the
  instruction API, per the spec's "same payload and key" requirement; the
  bridge never decides order cancellation itself (inventory-sync D8
  precedent).
- **D3 — Cross-entry dedupe: DSQL `UNIQUE(idempotency_key)` global guard +
  Powertools `Idempotency-Key` (principal-scoped) fast path.** The
  `IdempotencyGateway` covers the same caller retrying the same key on the
  sync entry; the `idempotency_key` unique constraint on `billing_instruction`
  is the **cross-entry, cross-principal** guard (the async consumer's
  principal differs from the submitter's). Both feed one
  `accept_billing_instruction` handler: key hit → original result; unique
  violation → load and return the original instruction (201-shaped, no second
  instruction). A failed command does not consume its key. The same key is
  forwarded to the billing system through the hub, and the NRM simulator is
  idempotent on it — so a retried instruction is applied exactly once there
  (the spec's "at most one charge results"). *Alternative rejected:* dedupe
  purely on `Idempotency-Key` — principal-scoped, cannot dedupe a sync
  submission against an async one under a different principal (the spec
  requires it).
- **D4 — The billing system is resolved from the registry at submission
  time: the live integration-hub entry of kind `billing`, via the hub's
  management API — never hard-coded.** At submission the bridge calls the
  hub's `GET /tmf-api/integrationHubManagement/v5/integrationSystem?kind=billing`
  with its dedicated M2M client, granted the existing `viewIntegrationSystem`
  Cedar action by an additive policy in this change's stack (the
  publish-binding pattern, ADR-0003/0004). Resolution is cached in-memory for
  `GALAXY_BILLING_SYSTEM_CACHE_SECONDS` (default 30 s — registry entries
  change rarely; the demo's simulator→live flip is reflected within one
  cache window). **Zero live entries → TMF 400 `BillingSystemNotRegistered`,
  no instruction created** (the spec's scenario); **more than one → 400
  `AmbiguousBillingSystem`** (the demo registers exactly one); hub
  unreachable with no cached resolution → **503** (retryable, no instruction
  created). Switching the registry entry from the NRM simulator to a live NRM
  (`baseUrl` + `mode`) is configuration only — no platform deploy, no bridge
  change. *Alternatives rejected:* (a) an inventory-sync-style assignment
  table — the spec requires kind-based resolution ("a registered system of
  kind `billing`, never hard-coded") and an assignment adds a management
  surface the spec does not ask for; (b) reading the hub's DSQL tables
  directly — crosses the component-ownership boundary (board m-0338 shows the
  friction of cross-component DSQL reads); the management API runs the save-time
  validation and audit trail.
- **D5 — Dispatch goes through the integration hub's `/invoke` seam as an
  http-mode caller (ADR-0016).** The bridge registers a `hub_caller` row
  (`component='billing-bridge'`, `mode='http'`, `callback_url` = its
  `POST /callbacks/billing-bridge` receiver, `receiver_secret_arn` =
  `galaxy/dev/billing-bridge/callback-hmac`) — the HubSeedStack pattern. The
  registry entry for the billing system defines two operations:
  - `startCharge` — `POST /v1/charges`, completion **callback**,
    `externalRefPath: $.chargeId`, `status: {path: /v1/charges/{id}}` (the
    poll fallback — the hub substitutes `{id}` with the external ref);
  - `stopCharge` — `POST /v1/charge-stops`, completion **sync** (the response
    is the confirmation).

  The hub applies the registry entry's timeout, rate limit and SSRF guard,
  resolves the operation's active JSONata mappings at call time, and forwards
  the caller's idempotency key (as `Idempotency-Key`) and correlation id (as
  `X-Correlation-Id`). **The vendor API deliberately avoids path parameters
  on invoke paths** — the delivered hub uses an operation's `path` verbatim
  (only the poll status path substitutes `{id}`), so charge stop posts to a
  fixed path carrying the charge id in the body. *Alternative rejected:*
  calling the simulator directly — bypasses the registry, SSRF guard and the
  simulator→live swap that is the showcase's core claim (AGENTS.md §2.3).
- **D5a — Charge-start confirmation: the signed callback is the primary path
  and the poll fallback is the resilience path; BOTH must be wired, and the
  poll fallback's status `responseMapping` is a required registry artifact
  (BB-DEV-3 clarification — diagnosis 340bcd8).** D5 declared
  `completion: callback` plus a poll status path but never specified the
  status mapping or the callback wiring — the gap BB-DEV-3 exposed. The
  decision, now binding:

  1. **Poll-fallback status mapping (required).** `startCharge.status`
     carries `responseMapping: startcharge-status` — a JSONata mapping
     evaluated by the hub against the **raw charge body** of
     `GET /v1/charges/{id}`, translating the simulator's vendor `status`
     field to the hub's canonical state (a string result **is** the state;
     a `{state, data?}` object also works — `poll.py`).

     ```jsonata
     ( $s := $string(status);
       $s = 'active' or $s = 'stopped' ? 'completed'
       : $s = 'rejected' or $s = 'failed' ? 'failed'
       : 'pending' )
     ```

     > jsonata-python (the hub's evaluator, `mappings.py`) requires the
     > `$`-prefixed built-in call form: a bare `string(status)` **parses**
     > (so the save-time compile check passes) but fails at **evaluation**
     > with "Attempted to invoke a non-function", which `poll.py` maps to
     > `pending` forever — the exact BB-DEV-3 symptom. Always write
     > `$string(...)` (challenge m-0879).

     Candidate hardening (noted, NOT specified in this change): a save-time
     dry-run evaluation of a mapping against a sample payload would reject
     evaluation-time failures like this at mapping-POST time (m-0879).

     Value table — `active` → `completed` (the charge is live); `stopped`
     also maps to `completed` (a stopped charge was confirmed before the
     stop); `rejected` / `failed` → `failed` (terminal — the simulator never
     stores these today: rejection is a vendor 4xx at invoke time and `down`
     is a 5xx, both classified by the hub without a poll; the branch exists
     so a future vendor reporting a terminal status in the resource resolves
     instead of polling forever); everything else (`pending`, unknown,
     missing) → `pending` (non-destructive — the sweeper waits for the next
     cycle). *Alternative rejected:* making the simulator's
     `GET /v1/charges/{id}` return the canonical `{state: …}` shape — it
     would change the vendor contract the registry exists to translate
     (AGENTS.md §2.3); the mapping is the hub's documented translation
     mechanism.
  2. **Callback wiring (required for the declared primary path).** The
     simulator's `callbackUrl` is set to the hub receiver
     `${hubApiUrl}/callbacks/nrm-simulator` via
     `PUT /_sim/nrm/config` (merge semantics — a scenario switch never
     resets it; the url_guard validates the write). Applied by
     `scripts/register-nrm-simulator.py`, which already holds an admin JWT
     and both endpoints. The rest of the callback topology (hub receiver →
     correlation → signed delivery to the `hub_caller` row → billing-bridge
     receiver) is delivered and wired.
  3. **Callback payload shape (required — second seam defect found while
     specifying this; not in the diagnosis).** The hub receiver extracts the
     external ref by evaluating the operation's `externalRefPath`
     (`$.chargeId`) against the **callback payload root** and validates the
     payload against the operation's `responseMapping` (`startcharge-resp` =
     `{chargeId, status}`) — i.e. the payload must be the **vendor charge
     shape** (`{chargeId, status: "active", activatedAt, …}`; the
     integration-hub contract's "vendor shape" rule for
     `POST /callbacks/{systemId}`). The simulator currently sends the
     hub→caller *delivery envelope* (`{externalRef, confirmationId, result}`
     — `apply.py`), which extracts no `chargeId` → the receiver answers
     `400 MissingExternalRef` even with `callbackUrl` wired. The simulator's
     callback body must therefore become the vendor charge resource
     (backend-developer code fix; specified in the NRM simulator contract).
     Until that lands, a wired `callbackUrl` produces logged 400 rejections
     and the poll fallback still confirms — the system degrades, never
     breaks. *Alternative rejected:* overloading `externalRefPath` to
     `chargeId ? chargeId : externalRef` — config-only, but it stretches
     the contract's "extracts the external ref from the target's invoke
     response" semantics to cover two payload shapes; the vendor-shape
     payload is the contract-clean fix.
  4. **Ordering.** The poll mapping (1) alone unblocks every 9.3 leg (the
     `late-confirmation` leg depends on it by design). The callback legs
     (2)+(3) make `happy` confirm in ~500 ms instead of waiting out the
     sweeper cycle; they land together — wiring (2) without (3) is allowed
     but noisy (logged 400s), and (3) without (2) has no observable effect.

  The billing-bridge and integration-hub **code** is correct and unchanged
  (diagnosis §1); this is a registry/config + simulator-payload fix.
- **D6 — The instruction lifecycle runs as plain Lambdas plus a
  reconciliation sweeper, not a durable execution (ADR-0012 pattern,
  inventory-sync D6).** Billing instructions are seconds-to-minutes with
  bounded retries — not weeks like plan items — and the hub's durable-callback
  machinery is designed for plan-item waits. The lifecycle is driven by:
  (a) the accept handler's **inline dispatch attempt** right after the accept
  transaction; (b) **confirmation handling** from the sync response, the
  hub's signed callback, or the sweeper's poll; (c) a **scheduled
  reconciliation sweeper** (EventBridge Scheduler, ~1-minute cadence) that
  scans instructions past their deadline and, per instruction: polls the
  billing system first (polling fallback), then re-dispatches with the
  **same idempotency key** while attempts remain, then marks `failed` +
  records fallout when the policy is exhausted. Retry policy is owned by
  billing-bridge (bounded attempts with backoff, configured per deployment);
  the hub connector does at most one immediate connection retry — retry
  ownership stays layered (AGENTS.md §2.4), never two layers at once.
  *Alternatives rejected:* a durable execution per instruction (ADR-0012 —
  overkill for minutes-scale work); an SQS delay-queue retry chain (scatters
  retry state across queues).
- **D7 — Confirmation handling is a guarded transition; the projection
  updates in the same transaction as the confirmation, and redelivery is a
  no-op.** Only `sent → confirmed` is allowed; the confirmation is
  idempotent on the **confirmation identifier** by construction (a redelivered
  confirmation finds the instruction already `confirmed` → 200 no-op, no
  second projection change, no second event — the spec's scenario). The
  confirmation transaction writes: instruction state, the billing-state entry
  (state, `external_charge_ref`, in-flight cleared, `last_transition_at`),
  the fallout resolution (when an operator retry confirmed) and the outbox
  rows (instruction state change + customer-bill state change) — atomically,
  so the projection is never ahead of, or behind, the confirmed fact.
- **D8 — PONR is dispatch; cancellation before dispatch cancels, after it is
  reported past the point of no return, and termination is a new
  instruction.** `POST /billingInstruction/{id}/cancel`: `accepted` →
  `cancelled`, no call made, billing state unchanged (the in-flight pointer
  is cleared); `sent`/`confirmed`/`failed` → TMF 409 `PastPointOfNoReturn`,
  instruction unchanged — the charge is never recalled. When the product is
  cancelled after confirmation, a **charge-stop** instruction is submitted
  over the same create entry (its own idempotency key); on confirmation the
  billing state moves to `stopped`. billing-bridge never decides order
  cancellation — it receives instructions (inventory-sync D8 precedent).
- **D9 — Events via the transactional outbox and the hub boundary
  (ADR-0001), table `billing_bridge_outbox`, dedicated M2M publisher
  identity (ADR-0003/0004).** Every committed instruction state change
  (including the initial `accepted`) writes the outbox row in the same DSQL
  transaction (`OutboxWriter`) and publishes right after commit via
  `HubPublisher`; publish failure is absorbed (log + metric) and the hub
  sweeper recovers (at-least-once; consumers dedupe on `eventId`).
  `billing_bridge_outbox` joins `GALAXY_OUTBOX_TABLES` (additive). The
  publisher identity is a new `PUBLISHER_REGISTRY` entry
  (`galaxy-dev-billing-bridge-m2m`) whose client id joins the hub audience
  automatically; the Cedar publish binding pins it to
  `sourceComponent == "billing-bridge"`. Both event types are **order-scoped**:
  `orderid` and `correlationid` extensions required (the hub's name-based
  order-scoped rule would treat them optional — Galaxy carries them anyway,
  the spec requires them), `source` = `urn:galaxy:billing-bridge`; `subject`
  = the instruction id (`BillingInstructionStateChangeEvent`) or the order
  item id (`CustomerBillStateChangeEvent`). Exactly one event per committed
  transition, zero for rejected ones; retries within `sent` emit no event.
- **D10 — AuthN/AuthZ: handler-side JWT; two fail-closed Cedar actions;
  reads auth-only.** `submitBillingInstruction` gates instruction creation —
  granted to the order-operations role and to system clients (the future
  orchestration caller's machine credential, pinned by client id, the
  publish-binding pattern); `manageBillingInstruction` gates cancellation —
  granted to the same set (the order-cancellation flow is a system caller).
  **Retry additionally requires a user principal holding order-operations**
  (handler-side check: no `cognito:groups` → 403) — a machine never retries a
  failed instruction; the sweeper's in-policy retries are the machine path
  and fallout handling is an operator action (the spec's "authorized
  operator"). Deny → 403 + audit; VP unavailable → 503 fail closed.
  Instruction, billing-state and fallout **reads** require a valid token and
  no Cedar call (same posture as inventory-sync D10 — customer-scoped
  visibility arrives with the UIs, changes 19–23). The unauthenticated-read
  401 scenario is the handler-side JWT gate.
- **D11 — The NRM simulator repeats the delivered ADR-0008 shape, with a
  deliberately vendor-style API.** Standalone stack
  (`Galaxy-dev-NrmSimulator`) with its own API Gateway HTTP API and router
  Lambda; ephemeral run state in a simulator-owned DynamoDB single table
  (on-demand, TTL; config, seeded billing accounts, charges, charge history,
  idempotency records); control API under `/_sim/nrm` (scenario selection,
  config, seed, reset, charge history) admin-protected handler-side (Cognito
  JWT + the delivered `admin` role; no new Cedar policy). **Deviation from
  the inventory simulator's TMF-conformant posture, deliberate:** the NRM
  simulator stands in for a *vendor* billing system, so its API is
  vendor-style (its own shapes, vendor-style errors) and the registry's
  JSONata mappings do the TMF666/TMF678 ↔ vendor translation — exactly as
  for Cosmos/OSO (the proposal's assumption). Five scripted scenarios
  (`happy`, `slow`, `reject-charge-start`, `late-confirmation`, `down`),
  deterministic seeded replay, mid-run scenario switching, resettable charge
  history. The simulator publishes **no** hub events (CPQ precedent):
  confirmations go through the response or the signed callback only. It needs
  no M2M client (it is a target, not a client); its callbacks to the hub's
  callback receiver are HMAC-signed with the **registry entry's callback
  secret** in the hub-managed namespace
  `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac`. The
  simulator **never** holds the billing-bridge receiver secret that
  authenticates confirmations to `POST /callbacks/billing-bridge` — the two
  legs use distinct secrets (TM-IS-01 split-secret topology).
- **D12 — Billability is resolved from catalog data at submission time.**
  The charge-start's referenced product specification is fetched from
  product-catalog (`GET /tmf-api/productCatalogManagement/v5/productSpecification/{id}`,
  M2M bearer — reads are auth-only) and cached in-memory (immutable
  versioned catalog data — AGENTS.md §5 endorses this cache). The product is
  **billable** iff it defines a characteristic named `billable`
  (`GALAXY_BILLABLE_CHARACTERISTIC`, default `billable`) of `boolean`
  valueType whose effective value is true — effective value = the single
  `allowedValues` entry when exactly one is constrained, else true (existence
  of the characteristic implies billable; `allowedValues: [false]` makes it
  non-billable). **Non-billable → the order item's billing state is recorded
  `not-billable` and NO instruction is created** (200 with the billing state;
  the spec's scenario). Unresolvable product specification → 400
  `UnresolvableProductSpecification`. Charge-stop instructions skip the
  check (they reference an existing charge). *Alternative rejected:* a
  `billable` flag on the instruction payload — the proposal's assumption
  makes catalog data the source of truth; a submitter-supplied flag would
  let a caller bypass it.
- **D13 — No new platform machinery.** Everything platform-side is consumed
  as-is; the only touches to existing stacks are **additive**
  (ComponentIdentities `PUBLISHER_REGISTRY` entry, EventHub sweeper registry
  entry, Identity Cedar-schema actions, new Cedar policies in this change's
  own stack, a `hub_caller` seed row for billing-bridge).

## Risks / Trade-offs

- **[Registry resolution is a hard dependency at submission]** The bridge
  cannot create an instruction without a resolved billing system. Mitigation:
  the 30 s in-memory cache absorbs hub blips; a hub outage with no cached
  resolution fails closed with a retryable 503 (no instruction, no partial
  state). The resolution result (the registry entry id) is recorded on the
  instruction at dispatch (`system_id`) so fallout and audit name the target
  even if the registry changes later.
- **[Rejection is retried within policy (spec-literal)]** The spec says
  "rejects or times out … retry within the configured policy", so a
  non-retryable vendor rejection is retried up to `maxAttempts` before
  fallout — deliberate (the spec's fallout scenario is written as "the retry
  policy is exhausted"), at the cost of up to 5 attempts against a permanent
  rejection. The hub's `retryable` classification is recorded in `last_error`
  for operator context. *Alternative rejected:* fail immediately on
  non-retryable — contradicts the spec's wording.
- **[The async channel's trust note (flagged for the threat model)]** The SQS
  queue is IAM-only — `SendMessage` from the submitter's execution role is
  the authorization boundary for the async entry; messages carry no caller
  token, so a principal with `sqs:SendMessage` on the queue can submit
  instructions as any idempotency key. Accepted for the showcase (the queue
  policy is the control); recorded for the security reviewer (inventory-sync
  precedent).
- **[The bridge's M2M client wears three hats]** publisher (hub publish),
  hub caller (`/invoke`, `/poll`, registry read) and catalog reader. One
  client id, three additive Cedar bindings (publish binding,
  `viewIntegrationSystem` grant, hub `hub_caller` row). Least privilege is
  preserved per-action; the blast radius of a leaked client secret is
  bounded by those bindings. Recorded for the security reviewer.
- **[Split-secret topology]** The receiver secret
  `galaxy/dev/billing-bridge/callback-hmac` is held only by the hub (signer)
  and the API function (verifier); the NRM simulator signs its callback to
  the hub's receiver with the registry entry's callback secret and never
  holds the receiver secret (TM-IS-01 fix pattern).
- **[Simulator `callbackUrl` is admin-configurable]** The simulator POSTs
  signed payloads to it — the same SSRF-shaped surface the CPQ simulator's
  `targetUrl` had. Mitigation: the CPQ `url_guard` pattern at config-write
  **and** at every send (https-only; private/loopback/link-local/metadata/
  unique-local ranges rejected; resolution failure fails closed). Residual
  DNS TOCTOU is bounded by the admin-only surface (TM-CPQ-01 residual).
- **[OCC hot spots]** The instruction row and the billing-state row are the
  hot spots (confirmation, sweeper retry, cancel and operator retry can
  target the same row). Mitigation: guarded transitions + same-transaction
  projection updates + bounded jittered whole-transaction retry (§2).

## Migration Plan

1. **Contracts land first** (this change): `contracts/openapi/billing-bridge.yaml`,
   `contracts/openapi/simulators/nrm.yaml`, `contracts/asyncapi/billing-bridge.yaml`
   — linted, then generated models/clients follow (contract-first, §8.1).
2. **DSQL migrations** (`services/billing-bridge/migrations/`): the four
   tables (§2), applied by the stack's migration custom resource.
3. **Build** `services/billing-bridge` + `simulators/nrm` (backend-developer);
   **infra** `Galaxy-dev-BillingBridge` + `Galaxy-dev-NrmSimulator` + the
   additive entries (§10) (devops-engineer).
4. **Deploy to dev** (us-east-2): stacks in dependency order; then
   `scripts/register-nrm-simulator.py` registers the `nrm-simulator` registry
   entry (kind `billing`, mode `simulator`) idempotently via the hub
   management API — the same path Studio uses (the
   `register-inventory-simulator.py` precedent; the registry was empty after
   deploy once before — board m-0380 — so the registration script is a
   deploy-plan step, not an afterthought).
5. **Seed demo data**: product-catalog gets a billable product spec (the
   `billable` characteristic) and a non-billable one; the NRM simulator is
   seeded with its demo billing accounts (`ba-77`, `ba-88`).
6. **Smoke**: submit a charge-start for a billable item → `active` within
   seconds with exactly one charge in the simulator; switch the simulator to
   `reject-charge-start` → next activation raises fallout naming the order
   item and the reason; switch back and retry → `active` with the same key,
   no double-bill; cancel after PONR → charge-stop → `stopped`.
7. **Rollback**: the change is additive (new stacks, new tables, additive
   registry entries); rollback = disable the registry entry + remove the
   additive config entries. No existing behavior changes.

## Open Questions

None blocking. Resolved during the design pass (see §16): the registry
resolution mechanism (D4), the retry semantics for rejections (D6/Risks),
the billability source (D12) and the async-channel payload contract (D2).

---

## High-level design

*(Lean — the delivered architecture is referenced, not restated. Only
billing-bridge-specific decisions appear here.)*

### Component view

```text
                        ┌────────────────────────────────────────────┐
 submitter (future      │  billing-bridge (new)                      │
 orchestration; today   │  services/billing-bridge                   │
 test harness / demo)   │                                            │
   │  sync REST         │  ┌──────────┐  ┌───────────┐  ┌─────────┐  │
   ├───────────────────►│  │ API fn   │  │ Consumer  │  │ Sweeper │  │
   │  async SQS ────────►│  │ (router)│  │ fn (SQS)  │  │ fn      │  │
   │  (same payload +    │  └────┬─────┘  └─────┬─────┘  └────┬────┘  │
   │   Idempotency-Key) │       └──────┬────────┴───────────┘        │
   │                     │   one idempotent handler (accept)          │
   │                     │   guarded transitions + reconciliation     │
   │                     └───────┬───────────────┬───────────────────┘
   │                             │ /invoke /poll │ publish (outbox)
   │                             ▼               ▼
   │                     ┌──────────────┐  ┌──────────────┐
   │                     │ integration  │  │  event-hub   │
   │                     │ hub (deliv.) │  │  (delivered) │
   │                     │ registry kind│  │  galaxy-events│
   │                     │ = billing    │  └──────────────┘
   │                     └──────┬───────┘
   │                            │ REST + signed callback
   │                            ▼
   │                     ┌──────────────┐     ┌────────────────┐
   │                     │ NRM          │◄────┤ control API    │
   │                     │ simulator    │     │ /_sim/nrm      │
   │                     │ (new, vendor │     │ (admin JWT)    │
   │                     │  style API)  │     └────────────────┘
   │                     └──────────────┘
   │  (swap: registry baseUrl/mode → live NRM, no deploy)
   ▼
 DSQL: billing_instruction / billing_state / billing_fallout / billing_bridge_outbox
```

### Responsibilities and TMF mapping

| Concern | Shape | Note |
|---|---|---|
| Billing instruction | Galaxy extension, TMF630 style (`billingInstruction`) | No TMF API defines charge start/stop; `inventoryUpdate` precedent |
| Billing-account reference | TMF666 v5 account reference | The delivered party-account registry projects the same base |
| Confirmed billing state event | TMF678 `CustomerBillStateChangeEvent` | `customerBill` event body (focused subset) |
| Instruction tracking event | Galaxy-internal `BillingInstructionStateChangeEvent` | Per committed transition |
| Billing state projection | Galaxy extension (`billingState`) | Per order item; event-fed projection, never queried from executions |
| REST conventions | TMF630 | id/href/@type, offset/limit + totals headers, fields=, TMF Error, Idempotency-Key, X-Correlation-Id |
| Events | TMF688 / CloudEvents 1.0 | `galaxy.billing-bridge.*`, orderid + correlationid extensions |

### Key flows

1. **Charge start on activation.** Activation is confirmed upstream → a
   charge-start instruction arrives (sync REST or async, same payload +
   key) → registry resolution (kind `billing`) → billability check (catalog
   `billable` characteristic) → instruction `accepted` + billing state
   `pending` (one transaction, outbox row) → inline dispatch via hub
   `/invoke` (`startCharge`, callback completion) → `sent` (PONR) → the
   billing system confirms (signed callback, or the sweeper's poll) →
   guarded transition `confirmed` + billing state `active` + external charge
   ref (one transaction) → events: instruction state change + customer-bill
   state change.
2. **Charge stop on cancellation.** Product cancelled after PONR → a
   charge-stop instruction arrives (its own key) → the active charge's
   external ref is resolved from the billing state → dispatch via hub
   `/invoke` (`stopCharge`, sync completion) → confirmation is the response
   → guarded transition `confirmed` + billing state `stopped` → events.
   Cancellation of an instruction **before** dispatch cancels it (no call);
   after dispatch it is reported past the point of no return (409) — the
   charge is never recalled.
3. **Fallout and operator retry.** Rejection or timeout → the sweeper
   re-dispatches with the **same key** while attempts remain (poll first);
   exhaustion → `failed` + billing state `failed` + fallout item (order
   item, instruction, reason) → an authorized operator retries → re-dispatch
   with the same key → on confirmation `active` + fallout resolved.
4. **Non-billable skip.** A charge-start for a non-billable item records
   billing state `not-billable` and creates no instruction (200 with the
   state).
5. **Simulator → live swap.** The registry entry's `baseUrl`/`mode` change
   to the live NRM — configuration only; the vendor-style API and the
   mappings are the contract a live NRM must satisfy.

### Events

`BillingInstructionStateChangeEvent` (subject = instruction id) per
committed instruction transition; `CustomerBillStateChangeEvent` (subject =
order item id) per confirmed billing-state change (`pending → active`,
`active → stopped`), carrying the order item, billing account, old/new state
and confirmation timestamp. Both order-scoped (orderid + correlationid),
transactional outbox (`billing_bridge_outbox`), at-least-once (consumers
dedupe on `eventId`). A `failed` billing state is announced through the
instruction event (carrying the reason); `not-billable` publishes nothing.
Contract: `contracts/asyncapi/billing-bridge.yaml`.

### Data ownership

| Store | Owner | Contents |
|---|---|---|
| `billing_instruction` (DSQL) | billing-bridge | The instruction lifecycle — single source of truth (ADR-0012 pattern) |
| `billing_state` (DSQL) | billing-bridge | Per-order-item confirmed billing state (event-fed projection) |
| `billing_fallout` (DSQL) | billing-bridge | The ops queue of exhausted instructions |
| `billing_bridge_outbox` (DSQL) | billing-bridge | Transactional outbox rows (hub sweeper republishes) |
| `galaxy-idempotency` (DynamoDB, shared) | Foundation | Principal-scoped idempotency fast path (API fn only) |
| `callback_correlation` (DynamoDB, hub's) | integration-hub | Callback correlation — billing-bridge holds none (correlates by `external_charge_ref`) |
| `nrm-simulator-state` (DynamoDB) | nrm-simulator | Ephemeral run state: config, seeded accounts, charges, charge history, idempotency records (TTL) |

### Integration

- **Connector:** the hub's REST transports via the `/invoke` + `/poll` seam
  (D5); registry entry kind `billing`, auth `api-key` (`X-Api-Key`, secret in
  the hub-managed namespace), completion callback (start) + sync (stop),
  status path for the poll fallback.
- **Mappings (JSONata, registry artifacts):** `startcharge-req`
  (TMF-shaped payload → vendor body), `startcharge-resp`,
  `stopcharge-req`, `stopcharge-resp` (§4.3 — bare kebab-case ids, root-form
  expressions: the delivered hub's valid forms).
- **Simulator scenarios:** `happy`, `slow`, `reject-charge-start`,
  `late-confirmation`, `down` — each mapped to the platform path it
  exercises (§9.2).

### Security

Handler-side JWT (Cognito) + fail-closed Cedar (`submitBillingInstruction`,
`manageBillingInstruction`; retry restricted to user principals); HMAC-signed
internal callback receiver with the split-secret topology (D11/Risks); SSRF
guard on every hub outbound call (delivered); the simulator's `callbackUrl`
URL guard; parameterized SQL; closed Pydantic models at every boundary;
`assert_no_secrets` on every outbox envelope; no caller-supplied URL is ever
fetched by the bridge (the only outbound calls are the fixed hub, publish
and catalog URLs from stack config). Details: §11.

### NFRs

- **Latency:** accept → dispatch is inline (bounded by the hub read
  timeout); confirmation typically < 5 s (callback); worst case bounded by
  the confirmation deadline + sweeper cadence (~2 min).
- **Availability:** the bridge degrades to the sweeper's retry/poll path
  when the callback leg fails; no instruction is ever silently dropped
  (fallout is the terminal state, always recorded).
- **Idempotency:** three layers — the entry key (cross-entry DSQL guard),
  the hub's principal-scoped wrap (failed results do not consume the key),
  and the billing system's own idempotency (the simulator's `IDEM#` records).
- **Cost:** scale-to-zero Lambdas, on-demand DynamoDB, no VPC, no always-on
  compute; the sweeper is a ~1-minute Scheduler rule.

### AWS fit

API Gateway HTTP API + Lambda; SQS + DLQ (async entry); EventBridge
Scheduler (sweeper); Aurora DSQL (domain data, IAM auth, no VPC); DynamoDB
(idempotency, simulator state); EventBridge custom bus (events); Secrets
Manager (secrets only); Cognito + Verified Permissions (authN/authZ);
CloudWatch + X-Ray (observability); CDK + cdk-nag (IaC). Everything works
without a VPC; region us-east-2; no banned services (§7).

## Detailed design

### 1. Contracts

Three new contract files (contract-first, §8.1 — linted with
`npx --yes @redocly/cli lint`, all clean at design time):

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/billing-bridge.yaml` | OpenAPI 3.1 | The billing-bridge API — 10 operations |
| `contracts/openapi/simulators/nrm.yaml` | OpenAPI 3.1 | The NRM simulator — vendor data API + admin control API |
| `contracts/asyncapi/billing-bridge.yaml` | AsyncAPI 3.0 | The two billing events (CloudEvents 1.0 envelopes) |

**`billing-bridge.yaml`** — base path `/tmf-api/billingBridgeManagement/v5`
(a Galaxy-extension namespace in TMF630 style; versioned `v5` per the TMF630
convention, Galaxy owns none of the underlying TMF APIs):

| Operation | Method + path | Notes |
|---|---|---|
| `listBillingInstruction` | `GET /billingInstruction` | Filters `state`, `kind`, `orderId`, `orderItemId`, `billingAccountId`; `fields=`; offset/limit + totals headers |
| `createBillingInstruction` | `POST /billingInstruction` | `Idempotency-Key` required; 201 + `Location`; 200 for the non-billable outcome; 400 `BillingSystemNotRegistered` / `AmbiguousBillingSystem` / `UnresolvableProductSpecification`; 403; 409 (charge-stop without an active charge); 503 |
| `getBillingInstruction` | `GET /billingInstruction/{id}` | |
| `cancelBillingInstruction` | `POST /billingInstruction/{id}/cancel` | 409 `PastPointOfNoReturn` after dispatch |
| `retryBillingInstruction` | `POST /billingInstruction/{id}/retry` | Operator-only (user principal + order-operations); 409 if not `failed` |
| `listBillingState` / `getBillingState` | `GET /billingState[/{id}]` | Filters `orderId`, `orderItemId`, `billingAccountId`, `state` |
| `listBillingFallout` / `getBillingFallout` | `GET /billingFallout[/{id}]` | Filters `state`, `orderId`, `orderItemId`, `instructionId` |
| `billingBridgeCallback` | `POST /callbacks/billing-bridge` | Internal; HMAC (`hmacSignature` scheme), not TMF |

Security: `cognitoBearer` (the standard scheme) on every operation except the
callback (`hmacSignature`); `Idempotency-Key` on the creation command;
`X-Correlation-Id` on every operation; the TMF `Error` schema on every error
response; closed payloads (`additionalProperties: false`) so Schemathesis
exercises the boundary.

**`simulators/nrm.yaml`** — two surfaces: the vendor data API (`/v1/...`,
`apiKeyHeader` scheme — the registry entry's `X-Api-Key`) and the admin
control API (`/_sim/nrm/...`, `cognitoBearer` + the delivered `admin` role).
Vendor shapes and vendor-style errors on the data API; TMF-shaped errors on
the control API. The charge history (`/_sim/nrm/chargeRecords[/{id}]`) is
paginated with totals headers; reset clears it.

**`asyncapi/billing-bridge.yaml`** — two channels
(`billingInstructionStateChange`, `customerBillStateChange`), two messages,
envelopes per the platform contract (`event-hub.yaml` › `TmfEventPayload`
referenced, not redefined); `data.event` bodies:
`billingInstruction` (id, kind, state, orderId, orderItemId,
billingAccountId, attempts, externalRef?, lastError?, confirmedAt?) and
`customerBill` (id, productOrderItem, billingAccount, state, previousState,
confirmedAt, externalChargeRef?).

**Versioning notes.** New contracts, version 1.0.0; the REST base path
carries the TMF-style `v5` segment (the Galaxy-extension namespace convention
— `inventorySyncManagement/v5`, `integrationHubManagement/v5` precedents).
No existing contract changes. Generated clients/models follow from these
files (`packages/api-clients`); hand-written models that drift are defects.

### 2. Data model

Four new tables in the shared DSQL cluster (Foundation stack), all owned by
`billing-bridge`, all prefixed `billing_`. Migrations live in
`services/billing-bridge/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/billing-bridge/outbox/`,
applied by the stack's migration custom resource with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait). All enums are `text` + `CHECK` (DSQL has no `CREATE TYPE`); every
filtered/sorted field is a typed column (`jsonb` is never filtered on); all
indexes are `CREATE INDEX ASYNC`; UUID primary keys; parameterized SQL only.

**`billing_instruction`** — one row per instruction. The lifecycle's single
source of truth (D6).

```sql
CREATE TABLE billing_instruction (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key        text NOT NULL,
  kind                   text NOT NULL,
  state                  text NOT NULL DEFAULT 'accepted',
  order_id               text NOT NULL,
  order_item_id          text NOT NULL,
  product_specification_id text,
  billing_account_id     text NOT NULL,
  charge_start_date      date,
  system_id              text,
  external_charge_ref    text,
  attempts               integer NOT NULL DEFAULT 0,
  last_error             text,
  confirmation_id        text,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  sent_at                timestamptz,
  confirmed_at           timestamptz,
  cancelled_at           timestamptz,
  confirm_by             timestamptz,
  CONSTRAINT uq_billing_instruction_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_billing_instruction_kind CHECK (kind IN ('charge-start','charge-stop')),
  CONSTRAINT ck_billing_instruction_state CHECK (state IN
    ('accepted','sent','confirmed','failed','cancelled'))
);
```

- `idempotency_key` **UNIQUE** is the **cross-entry, cross-principal** guard
  (D3). `NOT NULL` — every instruction carries one (the async entry requires
  the `Idempotency-Key` message attribute, §6).
- `system_id` is the resolved billing-system registry entry id, recorded at
  dispatch (D4) — fallout and audit name the target even if the registry
  changes later. Nullable: not set until first dispatch.
- `confirm_by` is the **single reconciliation deadline** the sweeper scans
  on: for a `sent` instruction it is the confirmation deadline
  (`sent_at` + confirmation timeout); for an `accepted` instruction it is the
  next dispatch retry time (last failed attempt + backoff, or `created_at` +
  dispatch grace if never attempted). One column, one index, two documented
  meanings (inventory-sync §2 precedent).
- **No TTL, no expiry column** — instructions are audit-relevant.

Indexes:

```sql
CREATE INDEX ASYNC billing_instruction_state_confirm_by_idx
  ON billing_instruction (state, confirm_by);          -- the sweeper scan (§7)
CREATE INDEX ASYNC billing_instruction_order_idx
  ON billing_instruction (order_id);                   -- the collection's orderId filter
CREATE INDEX ASYNC billing_instruction_order_item_idx
  ON billing_instruction (order_id, order_item_id);    -- order-item reads
CREATE INDEX ASYNC billing_instruction_kind_idx
  ON billing_instruction (kind);                       -- the collection's kind filter
CREATE INDEX ASYNC billing_instruction_account_idx
  ON billing_instruction (billing_account_id);         -- the collection's account filter
```

**`billing_state`** — the local read model of **confirmed** billing state.
Grain: **order id × order item id** (one entry per grain; order item ids are
unique per order, and the pair is the safe total key).

```sql
CREATE TABLE billing_state (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                text NOT NULL,
  order_item_id           text NOT NULL,
  billing_account_id      text NOT NULL,
  state                   text NOT NULL DEFAULT 'pending',
  last_transition_at      timestamptz NOT NULL DEFAULT now(),
  external_charge_ref     text,
  in_flight_instruction_id   uuid,
  in_flight_instruction_kind text,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_billing_state_grain UNIQUE (order_id, order_item_id),
  CONSTRAINT ck_billing_state_state CHECK (state IN
    ('not-billable','pending','active','stopped','failed')),
  CONSTRAINT ck_billing_state_in_flight_kind CHECK (in_flight_instruction_kind IS NULL
    OR in_flight_instruction_kind IN ('charge-start','charge-stop'))
);
```

- The entry is **created at submission** (state `pending`, in-flight set) or
  at the non-billable outcome (state `not-billable`, no in-flight) and
  **updated only inside the confirmation / failure transactions** (D7). A
  failed or cancelled instruction clears `in_flight_instruction_*` but never
  changes `state`/`last_transition_at` beyond the documented transitions
  (cancel-before-dispatch: the spec requires the billing state unchanged).
- `in_flight_instruction_id` is **not** a foreign key (logical reference;
  written and cleared in the same transactions — an FK would only add a
  lock-ordering hazard, inventory-sync §2 precedent).
- A charge-stop in flight keeps the state `active` (the spec's scenario);
  the stop is visible through `in_flight_instruction_*`.

Indexes:

```sql
CREATE INDEX ASYNC billing_state_order_idx ON billing_state (order_id);
CREATE INDEX ASYNC billing_state_account_idx ON billing_state (billing_account_id);
CREATE INDEX ASYNC billing_state_state_idx ON billing_state (state);
```

**`billing_fallout`** — the ops queue of exhausted instructions.

```sql
CREATE TABLE billing_fallout (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  instruction_id  uuid NOT NULL,
  order_id        text NOT NULL,
  order_item_id   text NOT NULL,
  system_id       text NOT NULL,
  reason          text NOT NULL,
  state           text NOT NULL DEFAULT 'open',
  created_at      timestamptz NOT NULL DEFAULT now(),
  resolved_at     timestamptz,
  CONSTRAINT ck_billing_fallout_state CHECK (state IN ('open','resolved'))
);
```

- One fallout item per `failed` instruction; **resolved** (not deleted) when
  an operator retry confirms (same transaction as the billing-state update).

Indexes:

```sql
CREATE INDEX ASYNC billing_fallout_state_idx ON billing_fallout (state);
CREATE INDEX ASYNC billing_fallout_order_item_idx ON billing_fallout (order_id, order_item_id);
```

**`billing_bridge_outbox`** — derived statement-for-statement from py-common's
`OUTBOX_DDL` (the table renamed `outbox` → `billing_bridge_outbox`; a unit
test proves the parity), applied by the stack's migration custom resource.
The hub sweeper reads it via the `GALAXY_OUTBOX_TABLES` registry (additive
entry, §10).

```sql
CREATE TABLE IF NOT EXISTS billing_bridge_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC billing_bridge_outbox_published_at_idx
  ON billing_bridge_outbox (published_at);
```

**DynamoDB.** No new tables for the bridge. The principal-scoped idempotency
fast path uses the **shared** `galaxy-idempotency` table (Foundation) via the
delivered `IdempotencyGateway`. **Callback correlation is the hub's** (its
`callback_correlation` table) — billing-bridge correlates a confirmation by
the instruction's `external_charge_ref` column, so it holds no correlation
table. The NRM simulator owns `nrm-simulator-state` (§9.3).

**OCC hot spots and retry strategy.** The instruction row and the
billing-state row are the hot spots: a confirmation (callback/sync/poll), a
sweeper retry, a cancel and an operator retry can all target the same rows
concurrently. Mitigation (D6/D7): **guarded transitions** — every state
change is a single atomic `UPDATE … SET state = <new>, … WHERE id = <id> AND
state = <expected>`; if `rows_affected = 0` the row is re-read and the
outcome is a clean no-op (already in the target state — the redelivered
confirmation) or a 409 (state moved on). The billing-state row is updated
**in the same transaction** as the instruction, so the projection is never
ahead of or behind the confirmed fact. Whole-transaction bounded jittered
retry (py-common `db.transaction`, 5 attempts on `40001`/`OC000`) covers the
rest; a lost race becomes a no-op or 409, never a double projection change
or double event.

### 3. Domain model

#### 3.1 State-transition map and event emission

```
            (accept commit)
 accepted ──────────────► sent ──────────────► confirmed
    │                      │   (confirm: sync resp /   (charge-start: state active
    │  cancel (before      │    signed callback /        + external charge ref;
    │  dispatch — PONR)    │    sweeper poll)            charge-stop: state stopped)
    ▼                      │
 cancelled                 │  retry within policy (same key)
 (no call made;            ▼
  billing state         failed ──► (operator retry) ──► sent
  unchanged)            (attempts exhausted: billing state failed
                         + fallout item; charge-stop failure keeps
                         the charge active)
```

Events per committed transition (D9): `BillingInstructionStateChangeEvent`
on every transition (`accepted`, `sent`, `confirmed`, `failed`,
`cancelled`); `CustomerBillStateChangeEvent` only on confirmed billing-state
changes (`pending → active`, `active → stopped`). Zero events for rejected
commands; retries within `sent` emit nothing (the state does not change).

#### 3.2 Submission and dispatch rules

`accept_billing_instruction(payload, idempotency_key, correlation_id,
principal)`:

1. **Validate** the closed `BillingInstructionCreate` payload (Pydantic
   `extra=forbid`): `kind` ∈ {charge-start, charge-stop}; `orderId`,
   `orderItemId` required; charge-start requires `billingAccount` and
   `chargeStartDate` (+ `productSpecification`); charge-stop rejects
   `externalChargeRef` on charge-start. Missing billing account → 400 naming
   the field (the spec's scenario).
2. **Resolve the billing system** (D4): cached hub registry query
   (`kind=billing`). Zero → 400 `BillingSystemNotRegistered`, **no
   instruction created**; >1 → 400 `AmbiguousBillingSystem`; hub unreachable
   with no cache → 503.
3. **Billability (charge-start only, D12):** fetch the product specification
   (cached); unresolvable → 400 `UnresolvableProductSpecification`;
   non-billable → upsert `billing_state` `not-billable` (no in-flight),
   return 200 with the state, **no instruction**.
4. **Charge resolution (charge-stop only):** resolve the order item's
   `billing_state`; state ≠ `active` → 409 `StateConflict` ("no active
   charge"); a supplied `externalChargeRef` disagreeing with the recorded
   one → 409.
5. **Idempotency (D3):** `IdempotencyGateway` fast path (same principal +
   key → original result); insert with the `UNIQUE(idempotency_key)` guard —
   a unique violation loads and returns the original instruction (cross-entry
   duplicate).
6. **Accept transaction** (one `db.transaction`): insert the instruction
   (`accepted`, `confirm_by` = `created_at` + dispatch grace) + upsert
   `billing_state` (`pending`, in-flight = the instruction) + outbox row
   (`BillingInstructionStateChangeEvent`, `accepted`). Commit.
7. **Inline dispatch attempt** (bounded by the hub read timeout): hub
   `/invoke` (`startCharge` or `stopCharge`, the instruction's idempotency
   key, the correlation id). Outcomes:
   - `completed` (stopCharge, sync) → guarded transition `sent → confirmed`
     (§3.4) in one transaction (the `sent` transition is written first as
     part of the same guarded path — dispatch is recorded, then the sync
     confirmation applies; PONR is recorded either way);
   - `accepted` (startCharge, callback) → guarded transition `accepted →
     sent`, `sent_at` = now, `confirm_by` = `sent_at` + confirmation timeout,
     outbox row (`sent` — the PONR moment);
   - `failed` → `attempts` += 1, `last_error` = the classified hub error,
     `confirm_by` = now + backoff(attempts); if `attempts` ≥ max → §3.5
     (failed + fallout).

#### 3.3 Retry policy, confirmation deadline and the reconciliation deadline

Configured per deployment (§12): `GALAXY_BILLING_MAX_ATTEMPTS` (default 5),
`GALAXY_BILLING_BACKOFF_INITIAL` (PT2S), `_BACKOFF_COEFFICIENT` (2.0),
`_BACKOFF_MAX` (PT5M), `GALAXY_BILLING_CONFIRMATION_TIMEOUT` (PT2M),
`GALAXY_BILLING_DISPATCH_GRACE` (PT30S).

- **Timeout is retried within policy** with the **same idempotency key**
  (the spec's scenario): the hub's failed result does not consume the key
  (delivered seam behavior), and the billing system is idempotent on it —
  at most one charge results.
- **Rejection is retried within policy too** (the spec's wording: "rejects
  or times out … retry within the configured policy"; the fallout scenario
  is written as "the retry policy is exhausted"). The hub's `retryable`
  classification is recorded in `last_error` for operator context (Risks).
- The confirmation deadline (`confirm_by` on a `sent` instruction) is the
  sweeper's scan key; the dispatch retry time is the same column on an
  `accepted` instruction (§2).

#### 3.4 Confirmation handling (the guarded transition)

`confirm_instruction(instruction, external_ref, confirmation_id, result,
correlation_id)` — the single guarded path for all three confirmation
sources (sync response, signed callback, sweeper poll):

1. Atomic `UPDATE billing_instruction SET state='confirmed',
   external_charge_ref=…, confirmation_id=…, confirmed_at=now(),
   updated_at=now() WHERE id=… AND state='sent'`.
2. `rows_affected = 0` → re-read: already `confirmed` → **no-op** (the
   redelivered confirmation — the spec's scenario: billing state and
   confirmation timestamp unchanged, no second event); otherwise 409.
3. Same transaction: update `billing_state` — charge-start: `active`,
   `external_charge_ref` set, in-flight cleared, `last_transition_at` =
   now; charge-stop: `stopped`, in-flight cleared, `last_transition_at` =
   now (the external charge ref is retained for audit). Resolve the
   instruction's open fallout item (operator-retry confirmation). Write the
   outbox rows: `BillingInstructionStateChangeEvent` (`confirmed`) +
   `CustomerBillStateChangeEvent` (old/new state, confirmation timestamp).
4. After commit: publish (D9 — failure absorbed, sweeper republishes).

A `failed` confirmation result (the billing system reports failure) is
classified like an invoke failure (§3.5).

#### 3.5 Failure handling (bounded retries → fallout)

`fail_instruction(instruction, error, correlation_id)`:

1. If `attempts` < max: `confirm_by` = now + backoff(attempts); the
   instruction stays `sent` (or `accepted` for a never-dispatched failure)
   for the sweeper's next attempt. **No state change, no event** (retries
   within the policy are not transitions).
2. If `attempts` ≥ max: atomic `UPDATE … SET state='failed' WHERE id=… AND
   state IN ('sent','accepted')`; same transaction: `billing_state` →
   `failed` (charge-start failure; a **charge-stop** failure keeps the state
   `active` — the charge is still running, the stop failed), in-flight
   cleared; insert the fallout item (order item, instruction, system id,
   reason); outbox row (`BillingInstructionStateChangeEvent`, `failed`,
   carrying the reason). No `CustomerBillStateChangeEvent` (not a confirmed
   change — the failure is announced through the instruction event).

Operator retry (`POST /billingInstruction/{id}/retry`, D10): `failed` →
re-dispatch with the **same idempotency key** (§3.2 step 7); not `failed` →
409 `StateConflict`; system principal → 403.

### 4. Integration-hub seam (D5)

#### 4.1 The seam contract (delivered — consumed as-is)

- `POST {GALAXY_HUB_URL}/invoke` — `InvokeRequest{systemId, operation,
  payload, idempotencyKey, correlationId}` → `InvokeResult{status:
  completed|accepted|failed, externalRef?, data?, error?}`. Every business
  outcome is a 200 body; `failed` carries the classified error
  (`retryable`, `code`, `message`). The hub's principal-scoped idempotency
  wrap: a resubmission with the same key returns the original result —
  **except** a `failed` original, which does not consume the key (the retry
  re-invokes).
- `POST {GALAXY_HUB_URL}/poll` — `PollRequest{systemId, operation,
  externalRef, correlationId}` → `PollResult{status: confirmed|pending|
  failed, data?, confirmedAt?, error?}` — the reconciliation path for an
  `accepted` result (the hub queries the operation's status path,
  substituting `{id}` with the external ref, through the SSRF guard).
- Callback delivery: the hub POSTs the completion to the caller's registered
  `callback_url` (http-mode `hub_caller` row), HMAC-signed with the receiver
  secret — billing-bridge verifies at `POST /callbacks/billing-bridge`
  (§5.4).

The bridge's dispatch adapter (`hub_adapter.py`) is the **only** code that
touches the hub (the single seam; test-scoped stub pattern available if the
build precedes a hub change — not needed here, the hub is delivered).

#### 4.2 The registry entry (kind `billing`)

Seeded by `scripts/register-nrm-simulator.py` (idempotent, via the hub
management API — the save-time validation + audit trail; the
`register-inventory-simulator.py` precedent):

```yaml
id: nrm-simulator
name: NRM Simulator
kind: billing
mode: simulator
baseUrl: <the simulator's API endpoint>          # swap to the live NRM URL: config only
auth: { type: api-key, headerName: X-Api-Key,
        secretArn: arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy/dev/integration-hub/registry/nrm-simulator/api-key }
callback: { mode: webhook, verification: hmac-sha256,
            secretArn: arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac }
timeouts: { connectMs: 3000, readMs: 15000 }
retry: { maxAttempts: 1, initialInterval: PT0S, backoffCoefficient: 1.0, maxInterval: PT0S }
                                                 # the connector does at most one immediate
                                                 # connection retry — the bridge owns the
                                                 # bounded retry policy (D6, §2.4 layering)
rateLimit: { requestsPerSecond: 10, burst: 20 }
operations:
  startCharge:
    method: POST
    path: /v1/charges
    completion: callback
    requestMapping: startcharge-req
    responseMapping: startcharge-resp
    externalRefPath: $.chargeId
    status: { path: /v1/charges/{id},
              responseMapping: startcharge-status }
                                                 # the poll fallback ({id} → external ref;
                                                 # the status mapping is REQUIRED — D5a:
                                                 # without it the hub reads a top-level
                                                 # `state` the simulator never returns)
  stopCharge:
    method: POST
    path: /v1/charge-stops
    completion: sync
    requestMapping: stopcharge-req
    responseMapping: stopcharge-resp
health: { path: /v1/billingAccounts, intervalMinutes: 5 }
```

Note the fixed invoke paths (no `{id}` on invoke — the delivered hub uses the
operation path verbatim; only the poll status path substitutes `{id}`), which
is why charge stop posts to `/v1/charge-stops` with the charge id in the body
(D5).

#### 4.3 Mappings (JSONata, versioned registry artifacts)

The bridge sends the **TMF-shaped** instruction payload; the mappings do the
TMF666/TMF678 ↔ vendor translation (the proposal's assumption — exactly as
for Cosmos/OSO):

| Mapping | Direction | Expression (JSONata) |
|---|---|---|
| `startcharge-req` | bridge → vendor | `{ "billingAccountId": billingAccount.id, "orderItemRef": orderItemId, "chargeStartDate": chargeStartDate, "chargeType": "recurring" }` |
| `startcharge-resp` | vendor → bridge | `{ "chargeId": chargeId, "status": status }` (externalRefPath `$.chargeId` on the raw response) |
| `startcharge-status` | vendor → hub (poll) | `( $s := $string(status); $s = 'active' or $s = 'stopped' ? 'completed' : $s = 'rejected' or $s = 'failed' ? 'failed' : 'pending' )` — the simulator's `status` → the hub's canonical state (D5a; jsonata-python requires the `$`-prefixed call form — a bare `string(...)` parses but fails at evaluation, m-0879) |
| `stopcharge-req` | bridge → vendor | `{ "chargeId": externalChargeRef }` |
| `stopcharge-resp` | vendor → bridge | `{ "chargeId": chargeId, "status": status, "stoppedAt": stoppedAt }` |

Mapping ids must be bare kebab-case (`^[a-z][a-z0-9-]{1,62}[a-z0-9]$` — no
`<systemId>/` prefix; the delivered hub rejects the older
`nrm/startCharge-req` form) and expressions evaluate against the payload /
response **root** (the hub passes `request.payload` / the response body
directly — no `payload.` wrapper). This is the form
`scripts/register-nrm-simulator.py` registers and the deployed hub accepts.

Mappings run against data only (no network/file access, evaluation time
limit — delivered hub behavior). The onboarding agent can propose these from
the simulator's published OpenAPI (the demo path); a human accepts them.

#### 4.4 Callback leg and poll fallback

- **Callback (primary):** the simulator POSTs the confirmation to the hub's
  callback receiver (`/callbacks/nrm-simulator`) signed with the **registry
  entry's callback secret**; the hub correlates by `systemId` + external ref
  and delivers the completion to billing-bridge's `callback_url` (signed
  with the **receiver** secret). billing-bridge verifies (5-minute replay
  window, constant-time) and applies §3.4. Unknown/late refs: the hub stores
  them (202) and a late correlation registration completes immediately (race
  close, delivered behavior). Two wiring requirements (D5a): the
  simulator's `callbackUrl` must be set to `${hubApiUrl}/callbacks/nrm-simulator`
  (via `PUT /_sim/nrm/config` — merge semantics, survives scenario switches;
  applied by `scripts/register-nrm-simulator.py`), and the callback body
  must be the **vendor charge resource** (`{chargeId, status: "active",
  activatedAt, …}`) — the receiver extracts the external ref at
  `externalRefPath` (`$.chargeId`) against the payload root and validates
  `startcharge-resp` against it (the current `{externalRef, confirmationId,
  result}` envelope is the hub→caller delivery shape and is rejected with
  `400 MissingExternalRef`).
- **Poll fallback (resilience):** the sweeper calls `/poll` with the external
  ref; the hub queries `GET /v1/charges/{chargeId}` (status path, `{id}`
  substituted) through the SSRF guard + rate limit and maps the body with
  the **required** status mapping `startcharge-status` (D5a — `active` /
  `stopped` → `completed`, `rejected` / `failed` → `failed`, else
  `pending`; without it the hub reads a top-level `state` field the
  simulator never returns and the poll resolves `pending` forever);
  `confirmed` → §3.4; `pending` → wait for the next sweep; `failed` → §3.5.
  This is the `late-confirmation` scenario's platform path.

### 5. Handlers

Three Lambdas, one module tree (`services/billing-bridge/src/billing_bridge/`):

#### 5.1 API function (`router.handler`)

Trigger: API Gateway HTTP API (`galaxy-dev-billing-bridge`), route
`ANY /<proxy+>`. Handler-side auth (`tmf_handler`): JWT verification
(audience = PKCE web client + the submitter/publisher client ids), then
Cedar per operation. Input/output models: the contract's Pydantic models
(closed, `extra=forbid`). Domain services: `accept.py` (create/cancel/retry),
`projection.py` (billing-state reads), `fallout.py` (fallout reads),
`callback.py` (the receiver).

| Route | AuthZ (Cedar) | Domain call | Idempotency | Events |
|---|---|---|---|---|
| `GET /billingInstruction[/{id}]` | token only | `projection`/repository reads | — | — |
| `POST /billingInstruction` | `submitBillingInstruction` | `accept_billing_instruction` | `Idempotency-Key` required (gateway + UNIQUE) | accept + dispatch transitions |
| `POST /billingInstruction/{id}/cancel` | `manageBillingInstruction` | guarded `accepted → cancelled` | optional key | `cancelled` transition |
| `POST /billingInstruction/{id}/retry` | `manageBillingInstruction` + **user principal** (order-operations) | re-dispatch with the same key | optional key | re-dispatch transitions |
| `GET /billingState[/{id}]` | token only | `projection` reads | — | — |
| `GET /billingFallout[/{id}]` | token only | `fallout` reads | — | — |
| `POST /callbacks/billing-bridge` | HMAC (`hmacSignature`) | `confirm_instruction` / `fail_instruction` | confirmation id (guarded transition) | confirmation transitions |

#### 5.2 Consumer function (`consumer.handler`)

Trigger: SQS event source on the intake queue (`ReportBatchItemFailures`,
batch size 10). Imports the **same** `accept_billing_instruction` module
(D2/D3). No JWT/Cedar/idempotency-gateway env (the queue path is IAM-
authorized; the DSQL UNIQUE guard is the dedupe). Message contract:
`MessageBody` = `BillingInstructionCreate` JSON; `MessageAttributes` =
`Idempotency-Key` (required — missing → permanent rejection, logged + acked),
`X-Correlation-Id`. Permanent rejections (TMF 400/404/409 outcomes) are
logged and acked; transient failures raise → redelivery → DLQ (5 attempts).

#### 5.3 Sweeper function (`sweeper.handler`)

Trigger: EventBridge Scheduler rule `rate(1 minute)`, function ARN directly
(no alias — plain Lambda per D6; the event-hub outbox-sweeper precedent).
Scans `billing_instruction` where `confirm_by <= now()` and state ∈
{`accepted`, `sent`} (the `(state, confirm_by)` index), bounded page; per
instruction (§7). No SQS, no VP, no JWT (acts on committed state).

#### 5.4 The callback receiver (`callback.py`)

Verifies `X-Galaxy-Signature` (HMAC-SHA256 over `"<timestamp>.<body>"`,
receiver secret `galaxy/dev/billing-bridge/callback-hmac`, 5-minute replay
window, constant-time) and `X-Galaxy-Timestamp`; validates the
`CallbackConfirmation` payload (closed model); correlates by `externalRef` →
the instruction's `external_charge_ref` (unknown → 404 + log); applies §3.4
(guarded — redelivery is a no-op). The receiver secret is read **only** by
the API function's role (TM-IS-04 pattern: not set on the consumer or
sweeper).

### 6. Async consumer

The intake queue `galaxy-dev-billing-bridge-intake` + DLQ
(`maxReceiveCount` 5, AGENTS.md §2.4). Queue policy: `SendMessage` only from
the **dedicated submitter execution role this stack creates**
(`galaxy-dev-billing-bridge-submitter`, trust = account root — the dev test
harness assumes it; the future orchestration imports the output, the
inventory-sync m-0329 pattern). The consumer role gets `ReceiveMessage`/
`DeleteMessage` on the queue + DLQ only. The trust note (queue is IAM-only,
no caller token on messages) is flagged for the threat model (Risks).

### 7. Reconciliation sweeper

Per sweep (bounded page, ordered by `confirm_by`):

1. **`sent` past the confirmation deadline:** poll first — hub `/poll`
   (`startCharge`, external ref). `confirmed` → §3.4 (the confirmation is
   retrieved without a callback — the `late-confirmation` path); `failed` →
   §3.5; `pending` → if attempts remain, re-dispatch with the same key
   (§3.2 step 7 — the retry path, `confirm_by` = now + backoff); else §3.5
   (failed + fallout).
2. **`accepted` past the dispatch grace / retry time:** re-dispatch with the
   same key (§3.2 step 7) — the never-dispatched or failed-dispatch retry
   path; `confirm_by` = now + backoff on failure; §3.5 when attempts are
   exhausted.
3. **`sent` past the deadline with no external ref** (dispatch failed
   before the target accepted): re-dispatch or §3.5 per attempts.

The sweeper is idempotent by construction: every action is a guarded
transition or an idempotent hub call (same key). It never creates
instructions and never cancels them.

### 8. Event publication

**EventSpec / outbox / publish ordering** (`events.py`), per event:

| Event | `subject` / `orderid` | `data.event` body | Written when |
|---|---|---|---|
| `BillingInstructionStateChangeEvent` | instruction id / order id | `{"billingInstruction": {id, kind, state, orderId, orderItemId, billingAccountId, attempts, externalRef?, lastError?, confirmedAt?}}` | every committed instruction transition (accepted, sent, confirmed, failed, cancelled) |
| `CustomerBillStateChangeEvent` | order item id / order id | `{"customerBill": {id, productOrderItem, billingAccount, state, previousState, confirmedAt, externalChargeRef?}}` | the confirmation transaction (confirmed billing-state changes only) |

Both: `component="billing-bridge"`, `order_id=<order id>` (the `orderid`
extension — required by the spec on both), `correlation_id` = the acting
request's. Inside the **same `db.transaction`** as the state change:
`OutboxWriter(table="billing_bridge_outbox").write(conn, spec,
correlation_id=...)` — `build_envelope` per the platform contract;
`assert_no_secrets` runs before the row is written; row `id` == envelope
`eventId`. **After commit:** `HubPublisher.publish(row.envelope)`; on success
a conditional `UPDATE billing_bridge_outbox SET published_at = now() WHERE id
= %s AND published_at IS NULL`; on `HubPublishError` the handler logs +
records the `PublishFailures` metric and **moves on** — the response is
unaffected and the hub sweeper republishes (at-least-once; retry ownership
is layered, AGENTS.md §2.4). Rejected transitions never reach this code. The
confirmation transaction writes **two** outbox rows (the instruction state
change + the customer-bill state change) in one transaction — exactly one
event per effect, zero for rejected commands.

**Token provider** (`m2m.py`, the delivered pattern, parameterized): read the
client secret from Secrets Manager (`galaxy/dev/billing-bridge/m2m-client-secret`
— the SecretString IS the secret), exchange at `GALAXY_AUTH_TOKEN_ENDPOINT`
with `GALAXY_M2M_CLIENT_ID` (client-credentials grant), cache the token 55
min per warm environment; the secret value is never logged, cached or
returned. The same M2M token authenticates the hub `/invoke` + `/poll` +
registry-read calls and the product-catalog read (Risks: three hats).

**Sweeper registry** (the only event-hub touch): the `Galaxy-dev-EventHub`
stack's sweeper function env `GALAXY_OUTBOX_TABLES` gains
`billing_bridge_outbox` — additive config, regex-validated before
interpolation. No sweeper code change.

### 9. NRM simulator

`simulators/nrm` (Python 3.13, `uv` workspace member), the ADR-0008 shape:
standalone stack `Galaxy-dev-NrmSimulator` with its own API Gateway HTTP API
+ router Lambda, ephemeral run state in a simulator-owned DynamoDB single
table, an admin-protected `/_sim/nrm` control API, and **no M2M client** (it
is a target, not a client). It publishes **no** hub events (CPQ precedent) —
confirmations go through the response or the callback only.

#### 9.1 Surfaces

- **Vendor data API** (`/v1/...`, `X-Api-Key` auth — the registry entry's
  key): `GET /v1/billingAccounts[/{id}]` (seeded demo accounts `ba-77`,
  `ba-88`); `POST /v1/charges` (charge start — `Idempotency-Key` required,
  201 `{chargeId, status: "pending", ...}`); `POST /v1/charge-stops` (charge
  stop — `Idempotency-Key` required, 200 `{chargeId, status: "stopped",
  stoppedAt}` — the response **is** the confirmation); `GET /v1/charges/{id}`
  (status read — the hub's poll target); `GET /v1/charges` (listing, filters
  `orderItemRef`/`billingAccountId`/`status`, offset/limit + totals headers).
  Vendor-style errors (`{error: {code, reason}}`); state retained between
  calls.
- **Control API** (`/_sim/nrm/...`, admin Cognito JWT): `GET/PUT
  /_sim/nrm/config`; `GET /_sim/nrm/scenarios`; `POST /_sim/nrm/seed`;
  `POST /_sim/nrm/reset`; `GET /_sim/nrm/chargeRecords[/{id}]` (the charge
  history — paginated, totals headers, filters `kind`/`status`/
  `orderItemRef`). TMF-shaped errors; invalid config → 400 with the previous
  configuration in effect.

#### 9.2 Scenario scripts

Five scripted scenarios (the contract's `Scenario` enum), each a
deterministic script over the apply path:

| Scenario | Charge start behavior | Confirmation | Platform path exercised |
|---|---|---|---|
| `happy` | 201 + charge (`pending`) | signed callback after `callbackDelayMs` (default 500 ms) | the happy path: accept → sent → confirmed → `active` |
| `slow` | high injected latency (`latencyMs`, default 16000 ms — beyond the hub's 15 s read timeout) | the call times out at the hub; a same-key retry returns the original | retryable timeout → bounded retries, at most one confirmed change |
| `reject-charge-start` | vendor-style 409 `CHARGE_START_REJECTED` (non-empty reason), no charge created | none | rejection → bounded retries (spec-literal, §3.3) → failed + fallout |
| `late-confirmation` | 201 + charge (`pending`) immediately | callback after `callbackDelayMs` configured **longer than the platform's confirmation deadline** (default 180000 ms — must stay below the simulator function's 300 s timeout or the callback never fires; CR-SIM-02) | the polling fallback retrieves the confirmation (§7.1) |
| `down` | vendor-style 503 `NRM_UNAVAILABLE` on every data call | none | retryable failure → bounded retries → failed + fallout; no state changes |

`stopCharge` behavior: `happy`/`slow`/`late-confirmation` stop normally;
`reject-charge-start` rejects stops too (the scenario rejects charge
*instructions* — the demo switches it back before the stop leg); `down`
rejects everything. Mid-run switching takes effect for subsequent calls with
no redeployment (the spec's scenario).

#### 9.3 Run state — `nrm-simulator-state` DynamoDB single table

On-demand + TTL, simulator-owned, nobody else reads it:

| PK | SK | Contents |
|---|---|---|
| `CONFIG#global` | `config` | scenario, seed, latencyMs, failureRate, callbackDelayMs, callbackUrl, chargeCounter |
| `ACCOUNT#<id>` | `meta` | the seeded billing account |
| `CHARGE#<chargeId>` | `meta` | the charge (status, refs, timestamps) |
| `CHARGEIDX#orderitem#<orderItemRef>` | `<chargeId>` | → the charge (the order-item index; the listing filter and the duplicate-start guard resolve through it) |
| `RECORD#<recordId>` | `meta` | the charge-history record (kind, status, orderItemRef, billingAccountRef, idempotencyKey, timestamps) |
| `IDEM#<idempotencyKey>` | `meta` | the original result (the idempotency record — a duplicate returns it) |

TTL is set on `CHARGE#`/`RECORD#` rows (ephemeral run state, e.g. 7 days);
`reset` deletes all rows and restores the seeded default config + accounts
(the history collection then returns `X-Total-Count` 0 — the spec's scenario).

**Deterministic replay.** A seeded RNG derived from `(seed, scenario,
charge_counter, attempt)` (the CPQ/inventory-simulator precedent) decides
injected latencies and failure-rate outcomes, so the same seed + scenario
replays the same outcome pattern (the spec's scenario). **Charge ids are
deterministic** — `ch-<sha256(seed|orderItemRef|kind)[:12]>` — so polling
resolves them and replays are identical.

**Idempotent application.** `POST /v1/charges` and `POST /v1/charge-stops`
record `(idempotencyKey → original result)` in `IDEM#`; a duplicate with the
same key returns the **original** result (same status and body) and applies
nothing — the platform's retries with the same key never double-bill (the
spec's scenarios). A duplicate charge start for the same `orderItemRef`
under a *different* key is also guarded: the `CHARGEIDX#orderitem#` index
resolves an existing active charge and the simulator returns it (the spec's
"exactly one active charge for oi-9").

**Callback signing.** In callback mode (charge start) and under
`late-confirmation`, after `callbackDelayMs` the simulator POSTs the
confirmation to `callbackUrl` (the hub's callback receiver), signing with
`X-Galaxy-Signature` = HMAC-SHA256 over `"<timestamp>.<body>"` with the
**registry entry's callback secret** in the hub-managed namespace
`galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (Secrets
Manager, scoped `GetSecretValue` for the simulator's role) — exactly like a
real system would. The simulator's role reads **only** this secret and its
own API key — **never** the receiver secret
`galaxy/dev/billing-bridge/callback-hmac` that authenticates confirmations
to billing-bridge's callback route (TM-IS-01 split-secret topology).

**`callbackUrl` guard.** Validated with the **CPQ `url_guard` pattern** at
**config-write** (`PUT /_sim/nrm/config`) **and at every callback-send**:
https-only; IP literals and every resolved address in 127.0.0.0/8, 10/8,
172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7, ::1 and fe80::/10 are
rejected; redirects are not followed (or are re-validated); resolution
failure **fails closed** (the config write is rejected with a TMF 400 and
the previous config stays in effect; a send-time guard failure aborts the
callback and is logged). Residual DNS TOCTOU is bounded by the admin-only
surface (TM-CPQ-01 residual).

**Registry entry auth (hub → simulator).** The registry entry's auth type is
**`api-key`** (header `X-Api-Key`); the key value lives only in Secrets
Manager (`galaxy/dev/nrm-simulator/api-key`, mirrored into the hub-managed
namespace `galaxy/dev/integration-hub/registry/nrm-simulator/api-key` — the
hub's `GetSecretValue` grant is prefix-scoped to the registry namespace), the
simulator's role reads it (scoped `GetSecretValue`), the hub reads it to
authenticate. A missing or wrong key → vendor-style 401. The control API uses
the admin Cognito JWT instead (no new Cedar policy — ADR-0008).

### 10. CDK stack and deployment wiring

Two new stacks plus four additive entries. Deploy order (stack dependency):

```text
Foundation → Identity → ComponentIdentities → EventHub → IntegrationHub
                                                      … → NrmSimulator
                                                      … → BillingBridge
```

(The two new stacks are independent of each other; BillingBridge depends on
IntegrationHub for the `hub_caller` seed.)

**Additive entries (exact config keys):**

| Stack | Key | Change |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | `PUBLISHER_REGISTRY` | += `{component: 'billing-bridge', clientName: 'galaxy-dev-billing-bridge-m2m', secretName: 'galaxy/dev/billing-bridge/m2m-client-secret'}`; its client id folds into the hub audience automatically |
| `Galaxy-dev-Identity` | `buildCedarSchema()` | += `GalaxyIdentity::Action::"submitBillingInstruction"` and `GalaxyIdentity::Action::"manageBillingInstruction"` (the TM-SC-5 pattern) |
| `Galaxy-dev-EventHub` | sweeper env `GALAXY_OUTBOX_TABLES` | += `billing_bridge_outbox` |
| `Galaxy-dev-IntegrationHub` | `hub_caller` table | += the billing-bridge row (`component='billing-bridge'`, `mode='http'`, `callback_url` = the API endpoint + `/callbacks/billing-bridge`, `receiver_secret_arn` = the receiver secret) — seeded by a custom resource in the BillingBridge stack (the HubSeedStack pattern; HubSeedStack itself stays the inventory-sync instance) |

**`Galaxy-dev-BillingBridge`** (new) — `infra/lib/billing-bridge-stack.ts`.
Props from the existing stacks' outputs: `dsqlClusterEndpoint`,
`dsqlClusterArn`, `idempotencyTableName`, `policyStoreId`, `policyStoreArn`,
`userPoolId`, `userPoolArn`, `webClientClientId`, `hubPublishUrl` (EventHub),
`hubUrl` (IntegrationHub — the `/invoke` + `/poll` + management base),
`authTokenEndpoint` (Identity), `m2mClientId` (ComponentIdentities),
`productCatalogUrl` (ProductCatalog — the billability read), `submitterClientId`
(the future orchestration M2M client, or a test client — for this change
wired from the ComponentIdentities `billing-bridge` entry, the only
deploy-time client token; it doubles as the sync leg's submitter client
until change 6 supplies the orchestration client).

| Construct | Notes |
|---|---|
| `BillingBridgeApiFunction` | `GalaxyPythonFunction` (entry `services/billing-bridge`, handler `billing_bridge.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (PKCE + the submitter client id), `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_HUB_URL`, `GALAXY_PRODUCT_CATALOG_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_CALLBACK_HMAC_SECRET_ARN` (**API function only** — TM-IS-04), retry-policy vars (§3.3), `GALAXY_BILLABLE_CHARACTERISTIC`, `GALAXY_BILLING_SYSTEM_CACHE_SECONDS`. `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `BillingBridgeConsumerFunction` | `GalaxyPythonFunction` (handler `billing_bridge.consumer.handler`), same env **minus the JWT/Cedar/idempotency vars and minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`** (TM-IS-04) — it **retains** `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_HUB_URL`, `GALAXY_PRODUCT_CATALOG_URL` and the retry vars (the shared accept module dispatches on the queue path too); SQS event source on the intake queue, `ReportBatchItemFailures`, batch size 10 |
| `BillingBridgeSweeperFunction` | `GalaxyPythonFunction` (handler `billing_bridge.sweeper.handler`), same env as the consumer **minus the SQS-specific vars and minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`**; invoked by the Scheduler rule; **no** SQS, **no** VP |
| `IntakeQueue` + `IntakeDlq` | standard SQS queue `galaxy-dev-billing-bridge-intake` + DLQ, `maxReceiveCount` 5; queue policy: `SendMessage` only from the **dedicated submitter execution role this stack creates** (`galaxy-dev-billing-bridge-submitter`, trust = account root; scoped to the queue ARN, never a wildcard — m-0329 pattern); ESM: the consumer role gets `ReceiveMessage`/`DeleteMessage` on the queue + DLQ only |
| `SweeperSchedule` | EventBridge Scheduler rule `rate(1 minute)` targeting the sweeper function **by function ARN directly — no alias** (plain Lambda per D6; m-0330 pattern) |
| `BillingBridgeApi` | `GalaxyHttpApi` (`galaxy-dev-billing-bridge`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /<proxy+>` → the API function, default stage throttle |
| `MigrationFunction` + `Custom::GalaxyBillingBridgeMigrations` | byte-identical bundled copies of `services/billing-bridge/migrations/` + `outbox/` (parity unit test); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger |
| `HubCallerSeed` (CR) | the `hub_caller` row for billing-bridge (additive entry above) — depends on IntegrationHub (the table must exist first; the HubSeedStack ordering precedent) |
| `CfnPolicy` ×4 | `name/billingSubmitInstruction`, `name/billingManageInstruction`, `name/billingViewRegistry` (the `viewIntegrationSystem` grant to the M2M client — D4), `name/billingBridgePublishBinding` (pins the publisher client to `context.sourceComponent == "billing-bridge"`) in the existing policy store — interpolating the **consumed** client-id tokens at deploy |
| `CallbackHmacSecret` | Secrets Manager `galaxy/dev/billing-bridge/callback-hmac` — the **receiver** callback secret (TM-IS-01): read **only** by the API function's role; the hub signs with it, the API function verifies. No other function or role gets a read |
| Outputs | `ApiEndpoint`, `IntakeQueueUrl`, `IntakeQueueArn`, `SubmitterRoleArn` (for the cross-stack grant), `ApiFunctionRoleArn` |

**`Galaxy-dev-NrmSimulator`** (new) — `infra/lib/nrm-simulator-stack.ts`.
Independent of BillingBridge.

| Construct | Notes |
|---|---|
| `NrmSimulatorFunction` | `GalaxyPythonFunction` (entry `simulators/nrm`, handler `nrm_simulator.router.handler`). Env: `SIM_STATE_TABLE_NAME`, `SIM_API_KEY_SECRET_ARN`, `SIM_CALLBACK_HMAC_SECRET_ARN` (**the registry entry's callback secret**, hub-managed namespace — §9; never the receiver secret), `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL` (control-API admin check) |
| `SimStateTable` | DynamoDB on-demand `nrm-simulator-state` + TTL (§9.3) |
| `NrmSimulatorApi` | `GalaxyHttpApi` (`galaxy-dev-nrm-simulator`), route `ANY /<proxy+>` → the function (both the `/v1` paths and `/_sim/nrm`) |
| `ApiKeySecret` + `RegistryCallbackSecret` | Secrets Manager `galaxy/dev/nrm-simulator/api-key` and `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (the **hub-managed registry namespace** — created by this stack until the hub takes ownership of the namespace; the simulator's role reads both, scoped). The **receiver** secret `galaxy/dev/billing-bridge/callback-hmac` is created by the `Galaxy-dev-BillingBridge` stack and read **only** by the API function's role — TM-IS-01 split |
| Outputs | `ApiEndpoint`, `ApiFunctionRoleArn` (the registry entry points at it) |

**Registry registration (deploy-plan step):** `scripts/register-nrm-simulator.py`
(idempotent; reads the live stack outputs; POSTs the `nrm-simulator` entry —
kind `billing` — via the hub management API, §4.2). The management path runs
the save-time validation (SSRF guard, hub-managed secret-namespace check) and
writes the immutable `hub_system_version` audit row — a hand-written DSQL
insert would bypass both (the m-0380 lesson: the registration is a deploy
step, not an afterthought).

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN —
  ICA-12); `verifiedpermissions:IsAuthorized` (**policy-store ARN**);
  `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/billing-bridge/m2m-client-secret*` and
  `secret:galaxy/dev/billing-bridge/callback-hmac*`; DynamoDB **all five
  idempotency verbs** on the shared idempotency table (the m-0015 lesson).
  No SQS.
- *Consumer function:* SQS `ReceiveMessage`/`DeleteMessage` on the intake
  queue + DLQ, plus `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/billing-bridge/m2m-client-secret*` **only** (TM-IS-04:
  no callback-secret scope). No VP, no DynamoDB, no JWT verification.
- *Sweeper function:* `dsql:DbConnect` + `DbConnectAdmin`, and
  `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/billing-bridge/m2m-client-secret*` **only** (TM-IS-04);
  **no** SQS, **no** VP, **no** DynamoDB.
- *Migration function:* `dsql:DbConnect` + `DbConnectAdmin` only.
- *HubCallerSeed function:* DSQL read/write on `hub_caller` only (the seed's
  narrow grant — the HubSeedStack precedent; no Secrets Manager, no
  DynamoDB).
- *Submitter role (created by this stack):* `sqs:SendMessage` on the intake
  queue **only** (trust = account root so the dev test harness and the
  future orchestration can assume it — change 6 revisits the trust scope).
- *Simulator function:* DynamoDB CRUD + TTL on `nrm-simulator-state`;
  `secretsmanager:GetSecretValue` scoped to its API key
  (`secret:galaxy/dev/nrm-simulator/api-key*`) and the **registry entry's
  callback secret** (`secret:galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac*`)
  — **never** the receiver secret `secret:galaxy/dev/billing-bridge/callback-hmac*`
  (TM-IS-01). No DSQL, no VP.
- No IAM users, no roles for team members, no VPC anywhere.

### 11. Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  the submitter system client id;
- **two fail-closed Cedar decisions** (`submitBillingInstruction`,
  `manageBillingInstruction`); **retry additionally requires a user principal**
  (handler-side `cognito:groups` check — a machine never retries a failed
  instruction); reads auth-only (no scoping dimension exists yet — customer
  scoping arrives with changes 19–23); the unauthenticated-read 401 scenario
  is this gate;
- **the async channel's trust note (flagged for the threat model):** the SQS
  queue is IAM-only — `SendMessage` from the submitter's execution role is
  the authorization boundary for the async entry; messages carry no caller
  token (Risks);
- **the callback endpoint's HMAC:** timestamped, 5-minute replay window,
  constant-time comparison, secret only in Secrets Manager; uncorrelatable or
  unsigned callbacks are rejected and logged with their correlation id;
  duplicate deliveries are no-ops. **Split secret topology (TM-IS-01):** the
  receiver secret `galaxy/dev/billing-bridge/callback-hmac` is held only by
  the hub (signer) and the API function (verifier); the NRM simulator signs
  its callback to the hub's receiver with the registry entry's callback
  secret (hub-managed namespace) and never holds the receiver secret — no
  external system can forge a confirmation to the public endpoint;
- **the simulator's `callbackUrl` guard:** the CPQ `url_guard` pattern
  (https-only, private/link-local/metadata ranges rejected, re-checked at
  config-write and send, fail closed) — §9.3;
- **the bridge's M2M client's three hats** (publisher, hub caller, catalog
  reader) bounded by three additive Cedar bindings (Risks); the
  `viewIntegrationSystem` grant is read-only on the registry;
- the dedicated M2M publish client bound to `sourceComponent ==
  "billing-bridge"` (ADR-0003); `assert_no_secrets` on every outbox envelope
  before the row is written;
- parameterized SQL only; closed Pydantic models at every boundary (the
  contract's `additionalProperties: false` makes Schemathesis exercise it);
  `X-Correlation-Id` substitution (never echoed, never logged raw);
- no caller-supplied URL is ever fetched by the bridge (the only outbound
  calls are the fixed hub, publish and catalog URLs from stack config — no
  SSRF surface; the hub's SSRF guard covers the simulator/live target);
- data classification: instruction payloads carry order-item and
  billing-account references — business-confidential, not PII in the walking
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
| `GALAXY_HUB_URL` | this stack (IntegrationHub output) | the hub's `/invoke` + `/poll` + management base URL (fixed — no SSRF) |
| `GALAXY_PRODUCT_CATALOG_URL` | this stack (ProductCatalog output) | the product-catalog API base (the billability read) |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated M2M client (publisher + hub caller + catalog reader) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_CALLBACK_HMAC_SECRET_ARN` | this stack | the **receiver** callback HMAC secret — **API function only** (TM-IS-04) |
| `GALAXY_BILLING_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` | this stack | the retry policy (§3.3) |
| `GALAXY_BILLABLE_CHARACTERISTIC` | this stack (default `billable`) | the product-specification characteristic deciding billability (D12) |
| `GALAXY_BILLING_SYSTEM_CACHE_SECONDS` | this stack (default 30) | the registry-resolution cache window (D4) |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |
| `SIM_STATE_TABLE_NAME` / `SIM_API_KEY_SECRET_ARN` / `SIM_CALLBACK_HMAC_SECRET_ARN` | the simulator stack | the simulator's run state + its API key + the **registry entry's callback secret** (hub-managed namespace — never the receiver secret) |

Secrets: `galaxy/dev/billing-bridge/m2m-client-secret`,
`galaxy/dev/billing-bridge/callback-hmac` (the **receiver** secret — hub
signs, API function verifies; TM-IS-01),
`galaxy/dev/integration-hub/registry/nrm-simulator/api-key` and
`galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (the
registry entry's secrets — hub-managed namespace),
`galaxy/dev/nrm-simulator/api-key` (the simulator's own copy). Secrets
Manager only; no SSM parameters, no secret values in config, logs or
responses. Feature flags: none (the change is additive; no existing behavior
gated).

### 13. Error model

The TMF `Error` schema (`code`, `reason` required; `message`, `status`,
`referenceError`, `@type` optional) on every billing-bridge response. The
mapping from downstream outcomes:

| Downstream outcome | HTTP | `reason` | Notes |
|---|---|---|---|
| Invalid/missing payload field; closed-payload violation; unknown `fields=` | 400 | `InvalidInput` | the message names the offending field/key |
| Command without `Idempotency-Key` | 400 | `MissingIdempotencyKey` | AGENTS.md §8.2 |
| No live registry entry of kind `billing` | 400 | `BillingSystemNotRegistered` | the message names the missing registration; **no instruction created** (the spec's scenario) |
| More than one live `billing` entry | 400 | `AmbiguousBillingSystem` | the demo registers exactly one |
| Unresolvable product specification (charge-start) | 400 | `UnresolvableProductSpecification` | |
| Missing/expired/malformed token; bad callback signature | 401 | `Unauthorized` / `InvalidSignature` | the unauthenticated scenarios |
| Cedar deny; system-principal retry | 403 | `Forbidden` | audited; the retry-by-unauthorized scenario |
| Unknown instruction / state / fallout id; unknown callback external ref | 404 | `NotFound` | |
| Cancel after dispatch (PONR) | 409 | `PastPointOfNoReturn` | the instruction is unchanged |
| Charge stop without an active charge; ref disagreement; retry of a non-failed instruction | 409 | `StateConflict` | |
| Hub registry unreachable (no cache); VP unavailable (fail closed); DSQL unavailable | 503 | `ServiceUnavailable` | retryable; no instruction created, no state changes |
| Internal fault | 500 | `InternalError` | one transaction — no partial state |

**Downstream (hub) error mapping:** the hub's classified `failed` results
(`target-timeout`, `target-4xx`, `target-5xx`, `target-429`, `rate-limited`,
`mapping-*`, `unknown-system`, `ssrf-blocked`, …) are **not** HTTP errors at
the seam — they are recorded in `last_error` and, when the retry policy is
exhausted, become the fallout `reason` and the `failed` instruction event's
`lastError`. The bridge never surfaces a hub business outcome as its own 4xx/5xx
(the instruction exists and is being worked); only the resolution/authorization/
validation outcomes above are HTTP errors.

**Simulator errors:** vendor-style on the data API (`{error: {code, reason}}`
— `CHARGE_START_REJECTED`, `NRM_UNAVAILABLE`, `UNAUTHORIZED`, `NOT_FOUND`,
`INVALID_REQUEST`, `CHARGE_ALREADY_STOPPED`); TMF-shaped on the control API.
The hub's response mapping translates vendor errors into the classified
`failed` result.

### 14. Test design hooks

- **Simulator controls the tests need:** scenario switching
  (`PUT /_sim/nrm/config` — all five scenarios), deterministic seed
  (`seed`), reset (`POST /_sim/nrm/reset` — clears history, restores seeded
  state), charge history (`GET /_sim/nrm/chargeRecords` — the
  "no charge exists" / "exactly one charge" assertions), charge listing
  (`GET /v1/charges?orderItemRef=…` — the same assertions from the vendor
  side), seeded accounts (`ba-77`, `ba-88`).
- **Deterministic replay:** the seeded RNG + deterministic charge ids make
  the "same seed replays the same outcome pattern" scenario testable.
- **Registry + caller seeding:** `scripts/register-nrm-simulator.py`
  (idempotent) + the `hub_caller` seed CR + the four Cedar policies — the
  integration tests run against the real hub seam (delivered), no stub needed.
- **Submitter role:** the stack-created `galaxy-dev-billing-bridge-submitter`
  role (trust = account root) — the test harness assumes it for the async
  entry (the inventory-sync harness precedent).
- **Catalog seed data:** product-catalog needs a **billable** product spec
  (the `billable` characteristic, boolean) and a **non-billable** one for the
  skip scenario; the demo seeds them (Migration Plan step 5).
- **Contract tests:** Schemathesis against both OpenAPI contracts (the
  closed payloads make `additionalProperties: false` exercisable); the
  AsyncAPI envelopes against the platform contract.
- **Integration tests:** the full flows against the simulator — happy
  (accept → sent → callback → active), reject (→ fallout, naming the order
  item + reason), timeout/slow (bounded retries, same key, one charge),
  late-confirmation (poll fallback), down (failed + fallout), cancel before
  dispatch (cancelled, no call), cancel after PONR (409), operator retry
  (same key → active, fallout resolved), duplicate sync/async entries (one
  instruction), redelivered confirmation (no-op), non-billable skip
  (`not-billable`, no instruction), unauthenticated 401s, unauthorized 403s.
- **Unit tests:** the guarded transitions (OCC no-op/409 paths), the retry
  policy arithmetic, the billability evaluation rule, the error mapping.

### 15. Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** no durable functions (D6 — plain Lambdas + sweeper,
  ADR-0012 pattern). The 1-year rollover guard, jeopardy timers and
  compensation sagas are plan-item concerns and are deliberately not
  replicated here.
- **MCP/agents:** none (the billing agent lands with roadmap #12). The seam:
  the component's OpenAPI spec is exposable as MCP tools through AgentCore
  Gateway when that change lands; the instruction API is already the tool
  surface it would wrap.
- **UI:** none (the Studio ops cockpit, roadmap #19, surfaces billing state
  and fallout; the Project Portal surfaces billing state per order item).
  The seams: the `billingState` collection is the projection the UIs read
  (event-fed, never queried from executions); the `CustomerBillStateChangeEvent`
  is the live-update feed (AppSync Events) they subscribe to.

### 16. Resolved design questions

Questions the fast-track pass had to resolve (no architect open-question list
existed — the combined pass resolves them here):

1. **How does the bridge resolve the billing system without hard-coding it
   or reading the hub's tables?** → D4: the hub's management API
   (`kind=billing` filter) with the bridge's M2M client granted the existing
   `viewIntegrationSystem` action by an additive Cedar policy; 30 s cache;
   400/503 outcomes per the spec. Alternatives rejected there.
2. **What payload does the async channel carry?** → D2: the same
   `BillingInstructionCreate` JSON as the REST create (the spec's "same
   payload and key"), with `Idempotency-Key` + `X-Correlation-Id` message
   attributes; the activation/cancellation signals are translated upstream
   into instructions (the future orchestration is the submitter).
3. **Are rejections retried or failed immediately?** → §3.3: the spec's
   wording ("rejects or times out … retry within the configured policy")
   governs — both are retried within the bounded policy; the hub's
   `retryable` classification is recorded for operator context.
4. **Where does billability come from?** → D12: the product specification's
   `billable` characteristic (catalog data — the proposal's assumption),
   resolved from product-catalog at submission, cached; non-billable →
   `not-billable` state, no instruction.
5. **How does charge stop reference the original charge?** → §3.2 step 4:
   the bridge resolves the active charge's external ref from the order
   item's billing state (the payload may carry it for validation); the
   charge-stop instruction references it through the hub mapping
   (`stopcharge-req`).
6. **Does the simulator's API need path parameters?** → §4.2/§9.1: no — the
   delivered hub uses an operation's path verbatim on invoke (only the poll
   status path substitutes `{id}`), so charge stop posts to a fixed path
   carrying the charge id in the body; the status read keeps `{id}` for the
   poll fallback.
