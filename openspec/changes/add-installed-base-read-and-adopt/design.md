# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):**
  `packages/py-common` (`tmf_handler`, TMF resource/error models, DSQL
  `transaction` with bounded OCC retry, `OutboxWriter`/`HubPublisher`,
  `IdempotencyGateway`, fail-closed `authorize`); `services/event-hub`
  (publish boundary ADR-0001, outbox sweeper, `GALAXY_OUTBOX_TABLES`);
  `services/identity-access` (Cognito + Verified Permissions, handler-side
  JWT so 401s keep the TMF `Error` body).
- **Delivered `services/inventory-sync` (this change's host):** the
  instruction lifecycle `accepted → sent → confirmed | failed` with
  cancellation-before-dispatch vs PONR (ADR-0012: plain Lambdas + a
  reconciliation sweeper, deliberately **not** a durable execution), the
  per-type source-of-truth assignment (m-0303), the local projection updated
  only after confirmation, the fallout queue with operator retry, the dual
  sync+async entry over one idempotent handler with a
  `UNIQUE(idempotency_key)` cross-entry guard, the `HubSeam` adapter
  (`invoke` / signed callback / status poll — the only code that touches the
  hub), and the `POST /callbacks/inventory-sync` receiver.
- **Delivered `services/integration-hub`:** the `/invoke` seam (ADR-0016)
  with the `hub_caller` gate, registry entries with declared operations
  (method, path, completion, mappings, timeouts, retry, rate limit), the SSRF
  guard, and **path-parameter substitution** (ADR-0018) making read-by-id
  operations expressible. The delivered seam has **no query-parameter
  mechanism** — filtered, paginated collection reads are not expressible
  (see ADR-0025 and the additive `integration-hub` spec delta in this
  change).
- **Delivered `services/product-ordering`:** the dual sync+async intake over
  one idempotent handler (SQS intake queue + DLQ), catalog-version validation
  at intake, and the established precedent this change mirrors for external
  reads: the **agreement path** reads a TMF651 agreement from a registered
  system through the hub at intake, failing cleanly with 503 (no order stored,
  idempotency key not consumed, retry creates exactly one order) when the
  external system is unavailable. Final-state guards already exist: PATCH on
  a final-state order → 409, revision of a final-state order → 409, and
  transitions out of final states → 409.
- **Delivered inventory simulator (ADR-0008 shape):** standalone stack with
  its own API Gateway, TMF637/638/639-conformant update surface, idempotent
  application, scripted scenarios, admin-protected `/_sim/inventory` control
  API. This change extends it with the **read** surface (delta spec).
- **Decided architecture:** AGENTS.md §2.1 (inventory-sync owns TMF637/638/
  639 updates + the projection; product-ordering owns TMF622 intake), §2.3
  (every outbound call to an external system goes through the integration
  hub — registry, SSRF guard, mappings, simulator→live swap with no deploy),
  §2.4 (bus, per-consumer SQS + DLQ, layered retry ownership), §8.2 (sync +
  async on one idempotent handler), §8.4 (DSQL), §5 and §7 (stack; us-east-2,
  no VPC/NAT, Free-plan services, idle cost ≈ $0).
- **Boundary (parallel coordination):** lifecycle-action semantics — the
  allowed-action matrix, move coordination (delete-at-old + add-at-new),
  suspend/resume as distinct actions, soft disconnect — belong to roadmap
  change 12 `add-lifecycle-action-set`; retired-version acceptance for
  lifecycle orders belongs to change 28; the generic bulk-operations engine
  (OM-BLK-01/02/03) to changes 25–26. This change designs only the
  installed-base **read**, the reference-level intake validation, and the
  bounded adopt-existing bulk load.
- **Board decisions confirmed by this design:** m-1470 (the analyst's seven
  scope decisions — adopted in-thread, see the board reply; the key one:
  adopt-existing is a dedicated inventory-sync bulk-load surface, **not** a
  TMF622 order).

## Goals / Non-Goals

**Goals:**

- An installed-base **read surface** in inventory-sync: TMF630-style
  Galaxy-extension endpoints over the assigned source of truth per inventory
  type, filterable by customer, site, product-specification reference and
  state, with paging/totals, source-system + read-timestamp stamping, 400 on
  unassigned type, clean TMF-shaped 503 on source unavailability — and the
  projection **never** substituting for a live read.
- **Lifecycle intake validation** in product-ordering: `action: modify |
  delete` items must reference an existing `active` installed-base entry, on
  **both** entries over one idempotent handler; missing/non-active → whole
  order rejected 400 naming item + reason; source unavailable → clean 503,
  no order stored, retry with the same key creates exactly one order.
- The **"new orders, never edits"** rule enforced through the existing
  final-state guards (409 on patch/revision/state-transition of final-state
  orders), pinned by tests for the live-service case.
- A bounded **adopt-existing bulk load**: `adoptionBatch` TMF630 resource +
  per-entry results (`adopted` / `rejected` / `failed` + fallout), idempotent
  resubmission on both entries, cancellation before dispatch vs PONR
  reporting after, per-entry idempotency, **no** order/plan/instruction
  creation, and batch + per-type state events through the transactional
  outbox.
- The **inventory simulator read surface** (seeded, filterable, idempotent
  TMF637/638/639 reads; `happy-path`/`reject`/`timeout` read scenarios) as
  the demo and contract-test mechanism for all of the above.

**Non-Goals:**

- No lifecycle-action semantics, allowed-action matrix, move coordination or
  modify/delete **execution** (change 12); no retired-version acceptance
  (change 28); no generic bulk-operations engine (changes 25–26); no requote
  loops (change 27).
- No new UI screens; the adoption surface is API- and event-observable only.
- No new agent; the new endpoints join the component's existing MCP tool
  surface automatically via its OpenAPI contract.
- No pull-based reconciliation or bulk backfill from the sources of truth
  (unchanged from the inventory-sync baseline); adopted entries are keyed by
  customer/site, not by the release-driven hierarchy.
- No change to the delivered instruction lifecycle, projection grain rules
  for order-driven updates, or the write path (OM-INV-02 stays as delivered).

## Decisions

- **D1 — Installed-base reads are served by inventory-sync and reach the
  source of truth through the integration hub; product-ordering never calls
  the source of truth or the hub for the installed base.** inventory-sync
  owns the per-type source-of-truth assignment (m-0303), so it owns the read:
  a Galaxy-extension read API resolves the assignment, then invokes the
  assigned registry entry through the delivered `HubSeam` (`invoke`,
  `rest-sync`, identity mapping — the sources of truth are TMF-conformant by
  assumption). product-ordering calls inventory-sync's read API with its M2M
  identity (the same topology as its catalog/agreement intake reads, one
  extra hop bounded by timeouts). *Rationale:* one component decides which
  system is the source of truth and enforces "never projection-served"; the
  simulator→live swap stays a registry-entry flip (AGENTS.md §2.3);
  product-ordering stays inventory-agnostic. *Alternatives rejected:*
  product-ordering → hub directly (would duplicate or reach across the
  assignment ownership); inventory-sync → source of truth directly (violates
  §2.3, breaks the live-onboarding claim, would need a deviation ADR + human
  approval).
- **D2 — The hub's invoke seam gains query-parameter substitution (additive;
  ADR-0025).** The delivered seam expresses read-by-id (ADR-0018
  `pathParams`) but **cannot** express a filtered, paginated collection read:
  the operation path is static, there is no query mechanism, and the request
  mapping transforms the body only. An operation may therefore declare
  `queryParams: { "<queryParamName>": "<payloadFieldName>" }`; at invoke the
  hub appends each declared parameter whose payload field is present and
  non-empty (absent → omitted, so one operation serves filtered, partially
  filtered and unfiltered reads), URL-encodes values, and validates the
  fully-built URL with the SSRF guard before any request. Save-time
  validation mirrors `pathParams`; operations without `queryParams` are
  untouched. Delivered as an **additive integration-hub spec delta** in this
  change (one ADDED requirement, six scenarios) — the proposal's capability
  list must be updated by the product-analyst (raised on the board; precedent:
  add-intake-routing-and-agreement hld-1, where the analyst adopted exactly
  this pattern for the agreement read). *Alternatives rejected:* direct reads
  (D1); `pathParams`-encoded filters (all-or-nothing placeholders cannot
  express optional/combinable filters; `quote(safe="")` cannot carry query
  syntax; fabricates non-TMF endpoints); fetch-unfiltered-and-filter-locally
  (paging inexpressible, totals can't be consistent with the query, reads the
  whole estate, drifts toward projection-served reads).
- **D3 — The installed-base read API is a Galaxy-extension resource family in
  inventory-sync's TMF630 style, one resource per inventory type.**
  `GET /tmf-api/inventorySyncManagement/v5/installedBase/{product|service|
  resource}Inventory` (collections, filters `customerId`, `siteId`,
  `productSpecification` ref, `state`, `offset`/`limit`, `fields=`, totals
  headers) and `.../{id}` (read-by-id). Each returned entry is stamped with
  its source system and read timestamp. Unassigned type → 400 naming the type
  (mirrors the delivered submission behavior); source timeout/unavailability
  → 503 naming the source system, **no** projection-derived or empty result;
  retry after recovery returns current entries (the source is re-read; nothing
  is cached). Reads require a valid token (401) **and** a Cedar decision
  (403) — the delta spec's 403 scenario makes reads permission-gated, unlike
  the delivered auth-only projection reads.
- **D4 — Lifecycle intake validation is a validation step inside product-
  ordering's existing intake, on both entries over the one idempotent
  handler.** An order item carrying `action: modify | delete` is a lifecycle
  item and MUST carry an installed-base reference (declared TMF622 extension:
  entry identifier + inventory type — the contract declares it, exactly as
  the agreement reference is declared today). At intake, product-ordering
  reads each referenced entry **by id** through inventory-sync's read API
  (D1/D3 — the by-id read is expressible on the delivered hub today); each
  must exist and be `active`, else the **whole order** is rejected with a
  TMF-shaped 400 naming the item and reason (including the entry's state,
  e.g. `terminated`). The validated reference (entry id, type, source system,
  read timestamp) is recorded on the order item and is retrievable from the
  order. `action: add` items skip this validation entirely.
  *Boundary:* this is reference-level validation only — which actions are
  allowed per item, move coordination and lifecycle-action semantics are
  change 12's.
- **D5 — Installed-base unavailability fails intake exactly like the delivered
  catalog/agreement unavailability pattern.** inventory-sync read unavailable
  (its own 503, or a transport failure) → intake fails with a TMF-shaped 503,
  **no order stored**, and the idempotency key is **not consumed** (the
  delivered failed-command behavior); a retry with the same key after
  recovery creates exactly one order. A stale or empty installed base is
  never accepted as validation input — there is no fallback path in the code
  (the read API itself refuses projection-served answers, D3). On the async
  entry the same handler runs; the 503 classifies as **transient** →
  redelivery → DLQ after 5 attempts (the delivered error-classification
  layering), while 400/409 rejections are permanent (logged + acked).
- **D6 — "New orders, never edits" (OM-INV-04) is enforced by the delivered
  final-state guards; this change adds no new mechanism.** A completed
  order's items can no longer be altered: PATCH on a final-state order → 409
  (delivered), revision of a final-state order → 409 (delivered), and any
  transition out of a final state → 409 per the TMF622 machine (delivered).
  The delta requirement is satisfied by these guards; the design obligation
  is to **pin the live-service case with tests** (amend attempt on a
  completed order whose item activated installed-base entry `ib-1` → TMF
  error, order and installed base unchanged; the supported path — a new
  lifecycle order referencing `ib-1` — is accepted per D4).
- **D7 — Adopt-existing is a dedicated `adoptionBatch` resource family in
  inventory-sync — not a TMF622 order (confirms m-1470 decision 1).** The
  batch is a TMF630-style resource with state `accepted → inProgress →
  completed | partial | failed`, or `cancelled` before dispatch; entries are
  child records with per-entry result `adopted | rejected | failed`
  (invalid input → `rejected` with reason, valid batch continues → batch
  `partial`; downstream rejection after exhausted retries → `failed` + a
  fallout item naming entry, target system and reason; operator retry
  re-sends with the **same per-entry idempotency key**). Adoption creates
  **no** product order, service order, orchestration plan or fulfillment
  instruction — entries are dispatched to the source of truth as inventory
  creates through the existing `HubSeam`, reusing the delivered retry /
  fallout / confirmation semantics but **not** the instruction resource (the
  spec forbids fulfillment instructions and a migration batch needs partial
  success, not whole-instruction failure — m-1470 decision 4). Per-entry
  idempotency key: `<batchId>#e<index>` — stable across resubmission and
  operator retry, so the source of truth applies each entry exactly once.
- **D8 — Batch submission uses the delivered dual-entry pattern: sync REST
  create + a dedicated async channel, one idempotent handler.** `POST
  /adoptionBatch` with `Idempotency-Key` (sync) and a message on a new
  dedicated `inventory-adoption-intake` SQS queue + DLQ (async; `maxReceiveCount`
  5), both importing one accept module with the delivered two-layer dedupe:
  principal-scoped `IdempotencyGateway` fast path **and**
  `UNIQUE(idempotency_key)` on `adoption_batch` as the cross-entry,
  cross-principal guard — a duplicate on either entry returns the original
  batch result (m-1470/§8.2). A dedicated queue (not reusing the update-intake
  queue) keeps the two lifecycles' error classification and DLQ redrive
  independent. Invalid payload → 400 naming the missing field, no batch;
  401/403 per spec.
- **D9 — The adoption lifecycle runs as plain Lambdas plus the reconciliation
  sweeper — deliberately NOT a durable execution (extends ADR-0012; the
  1-year-bound concern is void by construction).** Accepted batches are
  dispatched entry-by-entry inline (bounded chunk, concurrency-capped, each
  call bounded by the hub read timeout), confirmations arrive via the hub's
  response/signed callback, and a scheduled reconciliation sweeper (the
  delivered pattern) polls late confirmations, re-dispatches within the
  per-entry retry policy on the same key, and marks exhausted entries
  `failed` + fallout. The **batch state is a guarded rollup** recomputed from
  entry results in one OCC-safe transaction: all `adopted` → `completed`;
  any `rejected`/`failed` with the rest resolved → `partial`/`failed`;
  redelivered confirmations are no-ops (guarded transition + confirmation-id
  idempotency, delivered D7 pattern). Because nothing is held in an
  execution, a batch may sit open for months (migration) with no rollover
  machinery and no 1-year-bound risk; wait-for-callback machinery is
  unnecessary for seconds-to-minutes-per-entry inventory writes. *
  Alternatives rejected:* one durable execution per batch (long multi-callback
  waits, 1-year rollover machinery for work that is minutes-scale per entry —
  exactly what ADR-0012 rejected for instructions); one durable execution per
  entry (overkill: a bounded call + callback/poll, no multi-week saga);
  SQS delay-queue retry chains (scatters retry state; the sweeper already
  owns this for instructions).
- **D10 — Cancellation: before dispatch cancels; after dispatch (PONR = first
  entry dispatched) it is reported past the point of no return.** `POST
  /adoptionBatch/{id}/cancel` (`orderOperations` role): `accepted` → `cancelled`,
  no call to the source of truth, entries untouched; once any entry has been
  dispatched → TMF 409 reporting past PONR, dispatched entries are **not**
  recalled, and the batch runs to its rollup state. The cancel-vs-inline-
  dispatch race is handled by the guarded transition plus the delivered
  divergence-record pattern (a confirmation landing on a cancelled batch is
  recorded — log + metric + fallout item — never silently dropped).
- **D11 — Events: one new batch-tracking event + reuse of the per-type
  state events, all through the delivered outbox.** Every committed batch
  transition publishes `InventoryAdoptionStateChangeEvent` (type
  `galaxy.inventory-sync.InventoryAdoptionStateChangeEvent`, subject = batch
  id, `correlationid` required) and every confirmed adopted entry publishes
  its per-type `Product`/`Service`/`ResourceStateChangeEvent` carrying the
  **batch reference** and confirmation timestamp — all via `OutboxWriter` in
  the same DSQL transaction as the state change and `HubPublisher` after
  commit, table `inventory_sync_outbox` (no new outbox table). **Scope
  note for the LLD:** unlike the delivered order-scoped inventory events,
  adoption events are **batch-scoped** — there is no order, so `orderid` is
  absent and `subject` is the batch/entry id; the LLD must confirm the hub
  boundary's envelope validation does not require `orderid` for this event
  family (if it does, that check is an additive configuration, flagged on
  the board). Consumers need no new subscriptions beyond standard TMF688
  hub/listener registration.
- **D12 — AuthZ: three new fail-closed Cedar actions; the product-ordering
  client joins inventory-sync's audience.** `readInstalledBase` (gates the
  read API — the delta's 403 scenario requires a permission decision, not
  just a token), `submitAdoptionBatch` (`orderOperations` + `integrationEngineer`
  roles; system clients only if pinned per the publish-binding pattern),
  `manageAdoptionBatch` (cancel/retry — `orderOperations`). inventory-sync's
  `GALAXY_AUTH_AUDIENCE` gains the product-ordering M2M client id (additive)
  so D1's intake read authenticates. The hub side needs no new `hub_caller`
  row (inventory-sync's existing caller row covers the new read operations
  on the same registry entries); the registry entries gain the declared read
  operations (data change, no code).
- **D13 — Adopted entries become first-class installed-base entries.**
  Confirmation updates the local projection (the projection entry may carry
  an adoption-batch reference instead of an order-item reference — additive,
  order ref nullable) and the entry is then returned by installed-base reads
  (live from the source of truth, which now holds it) and is referenceable
  by later lifecycle orders (D4). Failed/rejected entries never appear as
  adopted: their projection state is unchanged and no state event fires.
- **D14 — The inventory simulator's read surface repeats the delivered
  ADR-0008 shape, additively.** TMF637/638/639 read endpoints on the existing
  simulator stack: by id and collections filterable by customer, site,
  product-specification reference and state, `offset`/`limit` + totals
  headers, side-effect-free and idempotent (repeated reads identical, state
  unchanged); seedable with pre-existing entries (the migration demo);
  read-behavior scenarios `happy-path`, `reject`, `timeout` selected through
  the existing admin-protected `/_sim/inventory` control API. Platform code
  must not depend on simulator-specific behavior — the same contract serves a
  live TMF-conformant system later. This is a demo mechanism, not a
  requirement driver.

## Risks / Trade-offs

- **[The proposal's capability list omits integration-hub, but D2/ADR-0025
  requires an additive hub delta]** → raised to the product-analyst on the
  board (challenge) with the drafted delta under
  `specs/integration-hub/spec.md`; precedent hld-1 (add-intake-routing-and-
  agreement) resolved identically. If the analyst or the human rejects the
  hub delta, **no compliant read path exists** for filtered collection reads
  (see ADR-0025 alternatives) — the fallback would be a §2.3 deviation ADR +
  human approval, which this design does not assume.
- **[Intake latency grows by one hop: product-ordering → inventory-sync →
  hub → source of truth]** → bounded by the delivered timeout budget (API
  function 30 s; hub read timeout default 10 s, per-call); a hanging read
  fails intake cleanly with 503 (D5) rather than stalling. Accepted at
  showcase scale; the by-id validation read is a single small GET per
  lifecycle item.
- **[Adoption events are batch-scoped while the delivered inventory-sync
  event family is order-scoped (`orderid` required)]** → the LLD must verify
  the hub boundary's envelope rules; if `orderid` is enforced per component,
  an additive configuration/exception is needed (D11 scope note). The spec
  only requires `correlationid` for the adoption event, so no spec change
  results either way.
- **[Cancel can win the race against an in-flight inline dispatch]** (the
  delivered TM-IS-02 pattern) → guarded transition + divergence record
  (log + metric + fallout item), no silent divergence (D10).
- **[A large migration batch could hammer the source of truth]** → dispatch
  is chunked and concurrency-capped; the hub's per-system rate limit applies
  to every call; batch size ceiling is configuration (Open Questions). The
  demo story is 50 entries; the design headroom is a few hundred.
- **[Filtered reads push filter values into a URL query string]** → per-value
  URL encoding, SSRF guard on the fully-built URL, host pinned to the
  registry entry (ADR-0025); per-value length cap set in the LLD.
- **[OCC conflicts on concurrent entry confirmations vs sweeper vs cancel]**
  → whole-transaction bounded jittered retry (py-common); the guarded rollup
  re-validates against fresh entry states on retry, so a lost race is a clean
  no-op or 409 — never a double projection change or double event.
- **[The projection grain change (order ref nullable for adoption entries)]**
  → additive; order-driven projection behavior is unchanged and its tests
  must stay green. Reads of the installed base never touch the projection
  (D3), so the grain change cannot leak into a "projection-served" read.
- **[Secrets/cost]** → no new hourly-charged service; adoption reuses the
  delivered M2M client and callback-HMAC secrets (no new secret expected);
  idle cost stays ≈ $0 (NFRs).

## Migration Plan

All changes are **additive**; no existing table, policy, stack behavior or
event changes.

1. **integration-hub (additive, ADR-0025):** invoke-pipeline step for
   `queryParams` substitution + registry save-time validation; contract
   update in `contracts/openapi/integration-hub.yaml`. Deploy before
   InventorySync (the read operations depend on it).
2. **Identity (additive):** register the three Cedar-schema actions
   (`readInstalledBase`, `submitAdoptionBatch`, `manageAdoptionBatch`) and
   their policies in this change's own stack; inventory-sync audience gains
   the product-ordering client id.
3. **Deploy the inventory simulator extension:** read endpoints + seeding +
   read scenarios (same stack, additive routes/control entries).
4. **Deploy inventory-sync:** new DSQL migrations (`adoption_batch`,
   `adoption_entry`; additive fallout/projection column changes), the read
   API, the adoption API (router + new adoption consumer Lambda +
   `inventory-adoption-intake` queue + DLQ), sweeper extension for adoption
   batches, registry read-operation seeding on the inventory system entries
   (declared operations incl. `queryParams`).
5. **Deploy product-ordering:** lifecycle-intake validation step + the
   installed-base reference extension on order items (contract-first).
6. **Smoke:** unauthenticated read → 401; unauthorized read → 403; read
   unassigned type → 400; `happy-path` filtered read returns seeded entries
   with totals; `timeout` scenario → 503 naming the source, retry after
   reset returns entries; lifecycle order referencing an active entry → 201
   with the reference retrievable; unknown entry → 400 naming item + entry;
   terminated entry → 400 naming the state; async duplicate of a rejected
   order → original rejection; `timeout` during intake → 503, no order,
   retry with same key → exactly one order; adoption batch of three valid
   entries → `completed`, all readable, no order/plan/instruction; invalid
   entry → `rejected` + batch `partial`; `reject` scenario → entry `failed`
   + fallout, operator retry → `adopted` once; resubmission with same key →
   original result; cancel `accepted` batch → `cancelled`, no call; cancel
   dispatched batch → 409 past PONR; `InventoryAdoptionStateChangeEvent` and
   `ServiceStateChangeEvent` (batch reference) on the bus; amendment of a
   completed order → TMF error, order and installed base unchanged.
7. **Rollback:** `cdk destroy` the additive resources / revert the additive
   entries; all new tables are new and nothing outside this change reads
   them.

## Open Questions

- Exact Galaxy-extension resource paths, field names and the TMF637/638/639
  v4 outbound shapes (contract stage; does not change the specs).
- Default batch-size ceiling, dispatch chunk size and per-entry retry policy
  values — configuration; both satisfy the spec's observable behavior.
- Whether batch cancellation is a sub-resource action (`POST
  /adoptionBatch/{id}/cancel`, as designed) or a dedicated cancel resource —
  contract stage; the spec only requires the observable states.
- Whether the CPQ simulator needs seeded change-order templates for the demo
  (its existing TMF622 submission surface carries arbitrary payloads; a
  template would be demo data, not a behavior change) — LLD/demo stage.

## High-level design

### Component view

New elements are marked **[new]**; additive touches to delivered stacks are
marked **[additive]**. The inventory simulator is an external system
(simulated), deployed like one (ADR-0008).

```mermaid
flowchart TD
    subgraph Callers ["Callers / external systems"]
        CPQ["🤖 CPQ simulator<br/>TMF622 lifecycle orders<br/>(action modify/delete)"]
        OPS["🧑‍💼 order operations / integration engineer<br/>adoption submit, cancel, retry, reads"]
        AGT["🔭 future agents / Studio views<br/>(changes 12, 19–23)"]
    end

    subgraph PO ["☁️ product-ordering — delivered"]
        POAPI["🌐 galaxy-dev-product-ordering<br/>API Gateway HTTP API"]
        POFN["🧩 router + consumer Lambdas<br/>[additive: lifecycle intake validation step]"]
        POD[("🗄️ product order tables — DSQL<br/>[additive: installedBaseReference on order item]")]
        POQ[["📥 order-intake queue + DLQ<br/>(delivered)"]]
    end

    subgraph IS ["☁️ inventory-sync — delivered, extended"]
        ISAPI["🌐 galaxy-dev-inventory-sync<br/>[additive: installedBase reads,<br/>adoptionBatch API]"]
        ISFN["🧩 router Lambda<br/>[additive: read + adoption handlers]"]
        ISCFN["📥 adoption consumer Lambda [new]<br/>(SQS ESM, same accept module)"]
        ISQ[["📥 inventory-adoption-intake queue<br/>+ DLQ (maxReceiveCount 5) [new]"]]
        ISSW["⏰ reconciliation sweeper<br/>[additive: adoption batch rollup]"]
        ISDB[("🗄️ DSQL<br/>[new: adoption_batch, adoption_entry]<br/>[additive: fallout + projection refs]")]
    end

    subgraph IH ["☁️ integration-hub — delivered"]
        HINV["🔌 hub /invoke seam<br/>[additive: queryParams substitution, ADR-0025]"]
    end

    subgraph SIM ["☁️ inventory simulator — delivered, extended (external, simulated)"]
        SIMAPI["🌐 galaxy-dev-inventory-simulator<br/>[additive: TMF637/638/639 read surface,<br/>seeding, read scenarios]"]
        SIMDB[("🗄️ inventory-simulator-state<br/>DynamoDB [additive: seeded entries]")]
    end

    subgraph PLAT ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito"]
        VP["🛡️ Verified Permissions<br/>[additive: 3 Cedar actions]"]
        FDB[("🗄️ shared DSQL cluster")]
        SEC["🔒 Secrets Manager<br/>(no new secrets expected)"]
        HUBP["🔌 event-hub publish boundary<br/>+ outbox sweeper"]
        BUS[["📨 EventBridge bus galaxy-events"]]
    end

    CPQ -->|TMF622 sync + async| POAPI
    CPQ -->|SendMessage| POQ
    POAPI --> POFN
    POQ --> POFN
    POFN --> POD
    POFN -->|"M2M JWT: installed-base read by id<br/>[new edge]"| ISAPI
    OPS -->|HTTPS + JWT| ISAPI
    OPS -.->|SendMessage| ISQ
    AGT -.->|via MCP tools (AgentCore Gateway)| ISAPI
    ISAPI --> ISFN
    ISQ --> ISCFN
    ISCFN -->|one idempotent handler| ISFN
    ISFN -->|JWT / IsAuthorized fail closed| COG
    ISFN --> VP
    ISFN -->|SQL via IAM auth token| FDB
    ISDB --- FDB
    ISFN -->|"hub invoke: read ops (queryParams, ADR-0025)<br/>+ adoption writes"| HINV
    ISSW -->|poll / re-dispatch / rollup| HINV
    HINV -->|HTTPS + registry auth, SSRF-guarded| SIMAPI
    SIMAPI --> SIMDB
    SIMAPI -.->|"signed callback (adoption confirmations)<br/>POST /callbacks/inventory-sync"| ISFN
    ISFN -->|POST /publish after commit, M2M token| HUBP
    HUBP --> BUS
    HUBP -.->|sweeper republishes| ISDB
    BUS -.->|per-listener queues| LSN["🔭 future listeners<br/>order views, Studio ops"]

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef future fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class ISCFN,ISQ new
    class CPQ,POAPI,POFN,POD,POQ,ISAPI,ISFN,ISSW,ISDB,HINV,SIMAPI,SIMDB,COG,VP,FDB,SEC,HUBP,BUS existing
    class AGT,LSN future
```

**Deployment order (all additive):** integration-hub (queryParams) →
Identity (Cedar actions, audience) → InventorySimulator (read surface) →
InventorySync (read + adoption APIs, tables, queue, sweeper extension) →
ProductOrdering (lifecycle validation). Everything in `us-east-2`, profile
`aws-toolkit`, tagged `project=galaxy`/`env=dev`/`component=<stack>`,
`cdk-nag` clean, no VPC anywhere (DSQL via IAM auth token from the Lambda).

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `inventory-sync` **[extended]** | Installed-base read API (per-type, filterable, paginated, live from the assigned source of truth, never projection-served; 400 unassigned / 503 unavailable); adopt-existing bulk load: `adoptionBatch` + entries with per-entry results, dual-entry idempotent accept, dispatch + confirmation + fallout + operator retry, cancel-before-dispatch vs PONR, projection update on confirmation, outbox events | Galaxy-extension API in TMF630 style (base path `/tmf-api/inventorySyncManagement/v5`): `installedBase/{product\|service\|resource}Inventory` (+ by id), `adoptionBatch`, `adoptionBatch/{id}/cancel`, `adoptionBatch/{id}/retry`. **Outbound shapes:** TMF637 v4 `productInventory`, TMF638 v4 `serviceInventory`, TMF639 v4 `resourceInventory` — Galaxy is the client, never the owner | `inventory-sync` |
| `product-ordering` **[extended]** | Lifecycle intake validation: `action: modify\|delete` items must reference an existing `active` installed-base entry (read by id via inventory-sync), on both entries over the one idempotent handler; 400 whole-order rejection naming item + reason; clean 503 on unavailability with one-order retry; installed-base reference recorded on the order item; OM-INV-04 pinned by the delivered final-state guards | TMF622 v5 `productOrder` (+ declared installed-base reference extension on `productOrderItem` for `action: modify\|delete`) | `product-ordering` |
| `integration-hub` **[additive]** | Query-parameter substitution on the invoke seam so filtered, paginated collection reads are expressible (ADR-0025); registry save-time validation; read operations declared on the inventory system entries (registry data) | TMF652/TMF640 southbound where supported (unchanged); registry `integrationSystem` operations gain `queryParams` | `integration-hub` |
| `event-hub` (delivered) | Publish boundary + envelope validation + outbox sweeper — unchanged; boundary check that batch-scoped adoption events (no `orderid`) pass (D11 scope note) | TMF688 v4 | `event-hub` |
| `identity-access` (delivered) | Three new fail-closed Cedar actions; product-ordering client joins inventory-sync's audience | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `simulators/inventory` **[extended]** | Read surface over held entries: by id + filterable collections (customer, site, product-spec ref, state), paging + totals, side-effect-free and idempotent; seeding; read scenarios `happy-path`/`reject`/`timeout`; demo mechanism only — publishes no hub events | TMF637/638/639 v4 shapes as a **target/server**; contract in `contracts/openapi/simulators/` | `simulators` |
| Studio ops / Project Portal / agents (changes 12, 19–23, planned) | **Future consumers:** adopted-entry views, fallout queue, installed-base state, MCP tool surface over the component contracts | — | `studio`, `project-portal`, `ai-agents` |

### Key flows

A standalone installed-base read (any authorized caller) follows the same
downstream path as flow 1's validation read — assignment resolution → hub
`invoke` (read operation, `queryParams` per ADR-0025) → source of truth —
with 400/503 behavior per D3; only the caller differs.

**Flow 1 — Sync path: lifecycle order intake with installed-base validation
(accepted and rejected cases).**

```mermaid
sequenceDiagram
    participant CPQ as 🤖 CPQ simulator
    participant API as 🌐 galaxy-dev-product-ordering
    participant FN as 🧩 router Lambda
    participant IS as 📦 inventory-sync read API
    participant HUB as 🔌 integration-hub /invoke
    participant SIM as 🗄️ source of truth (simulator)
    participant DB as 🗄️ DSQL

    CPQ->>API: POST /productOrder + Bearer JWT<br/>+ Idempotency-Key (key-1)<br/>item: action modify, installedBaseReference {ib-1, service}
    API->>FN: proxy (X-Correlation-Id)
    FN->>FN: JWT verify (401 on failure); Cedar order-intake (403);<br/>idempotency + externalId guard (delivered)
    FN->>FN: catalog validation (delivered: published version, characteristics)
    alt order has items with action modify/delete (lifecycle order)
        FN->>IS: GET installedBase/serviceInventory/ib-1<br/>(M2M JWT, read-by-id operation)
        IS->>IS: resolve assigned source of truth for type<br/>(unassigned → 400 naming the type)
        IS->>HUB: invoke(readServiceInventoryById, {id: ib-1})<br/>rest-sync, idempotency + correlation forwarded
        HUB->>SIM: GET (SSRF-guarded, registry auth)
        SIM-->>HUB: TMF638 entry (state active) / 404
        HUB-->>IS: ConnectorResult completed / failed
        alt source unavailable (timeout/5xx)
            IS-->>FN: 503 TMF Error naming the source system
            FN-->>CPQ: 503 TMF Error; NO order stored; key NOT consumed (flow 2 retry)
        else entry missing or not active
            IS-->>FN: entry (or 404)
            FN-->>CPQ: 400 TMF Error naming the item, the entry<br/>and its state (e.g. terminated); NO order created
        else entry exists and is active
            IS-->>FN: entry + sourceSystem + readAt
            FN->>DB: transaction: INSERT product order (acknowledged)<br/>+ item's installedBaseReference recorded<br/>+ outbox(ProductOrderCreateEvent)
            FN-->>CPQ: 201 + Location; reference retrievable from the order
        end
    else new-sale order (action add only)
        FN->>DB: accept as delivered (no installed-base read)
        FN-->>CPQ: 201 acknowledged
    end
```

**Flow 2 — Async path: the same validation over the queue; the 503 failure
path with one-order retry.**

```mermaid
sequenceDiagram
    participant CPQ as 🤖 CPQ simulator
    participant Q as 📥 order-intake queue (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant IS as 📦 inventory-sync
    participant SIM as 🗄️ source of truth
    participant DB as 🗄️ DSQL

    CPQ->>Q: SendMessage: order JSON,<br/>attributes Idempotency-Key, X-Correlation-Id
    Q->>FN: ESM (same idempotent accept handler as flow 1)
    FN->>IS: installed-base read by id (lifecycle items)
    alt source unavailable → IS answers 503
        FN-->>Q: transient failure raised → redelivery → DLQ after 5 attempts
        Note over CPQ,DB: CPQ retries with the SAME Idempotency-Key<br/>(or re-sends over sync): after recovery,<br/>exactly one order is created and returned; a stale/empty<br/>installed base is never accepted (no fallback path exists)
    else entry unknown / not active
        FN-->>Q: permanent rejection → logged + acked;<br/>the async entry receives the original 400 result<br/>(dup key → original rejection, no order created)
    else valid
        FN->>DB: accept (one order; duplicate key over either entry<br/>→ original result via UNIQUE guard — delivered)
    end
```

**Flow 3 — Adopt-existing: submit, dispatch, confirm, roll up, announce;
cancellation before vs after dispatch.**

```mermaid
sequenceDiagram
    participant OP as 🧑‍💼 operator / channel
    participant API as 🌐 galaxy-dev-inventory-sync
    participant Q as 📥 inventory-adoption-intake queue (+ DLQ)
    participant FN as 🧩 accept / consumer Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 integration-hub /invoke
    participant SIM as 🗄️ source of truth

    OP->>API: POST /adoptionBatch + Idempotency-Key (key-1)<br/>(or SendMessage with the same payload+key on the queue)
    API->>FN: JWT (401) + Cedar submitAdoptionBatch (403)<br/>→ one idempotent handler
    FN->>DB: transaction: INSERT adoption_batch (accepted)<br/>+ entries + UNIQUE(idempotency_key) guard<br/>+ outbox(InventoryAdoptionStateChangeEvent accepted)
    alt duplicate key on either entry
        FN-->>OP: original batch result; no second batch
    end
    FN->>DB: batch → inProgress + outbox(event)
    loop each entry (bounded chunks, concurrency-capped)
        FN->>HUB: invoke(createInventoryEntry, TMF637/638/639 payload,<br/>key <batchId>#e<index>, correlation)
        HUB->>SIM: POST (SSRF-guarded, registry auth)
        SIM-->>HUB: confirmation (sync response) / accepted → signed callback later
        HUB-->>FN: ConnectorResult
        FN->>DB: guarded entry transition + projection entry (adoption ref)<br/>+ outbox(ServiceStateChangeEvent with batch reference)
    end
    FN->>DB: guarded batch rollup: all adopted → completed;<br/>some rejected/failed → partial/failed + outbox(event)
    FN-->>OP: batch readable by id / state-filtered collection

    Note over OP,SIM: Cancellation before dispatch
    OP->>API: POST /adoptionBatch/{id}/cancel (state accepted)
    API->>DB: guarded accepted → cancelled + outbox(event);<br/>NO call to the source of truth
    API-->>OP: 200 cancelled

    Note over OP,SIM: Cancellation after dispatch (PONR)
    OP->>API: POST /adoptionBatch/{id}/cancel (entries dispatched)
    API-->>OP: 409 TMF Error past the point of no return;<br/>dispatched entries NOT recalled; batch runs to its rollup state
```

**Flow 4 — Main failure path: entry rejected downstream → bounded retries →
fallout → operator retry; and OM-INV-04's guard.**

```mermaid
sequenceDiagram
    participant OP as 🧑‍💼 operator
    participant FN as 🧩 Lambda / sweeper
    participant HUB as 🔌 integration-hub
    participant SIM as 🗄️ source of truth (reject scenario)
    participant DB as 🗄️ DSQL

    Note over OP,DB: A — downstream rejection, retries exhausted
    FN->>HUB: invoke(createInventoryEntry, key <batchId>#e2)
    HUB->>SIM: POST
    SIM-->>HUB: TMF-shaped rejection (e.g. product not adoptable)
    HUB-->>FN: ConnectorResult failed (non-retryable)<br/>/ retryable failures retried within policy, same key
    FN->>DB: entry → failed + fallout item (entry, system, reason)<br/>+ batch rollup → partial/failed + event;<br/>projection unchanged; entry NOT readable as adopted
    Note over OP,DB: B — operator retries the failed entry
    OP->>FN: POST /adoptionBatch/{id}/retry (orderOperations, Cedar)
    FN->>HUB: re-send with the SAME key <batchId>#e2 — SoT applies exactly once
    HUB-->>FN: confirmed
    FN->>DB: entry → adopted + projection + fallout resolved<br/>+ batch rollup re-evaluated + events
    OP->>FN: retry by an unauthorized caller
    FN-->>OP: 403 TMF Error; entry unchanged

    Note over OP,DB: C — OM-INV-04: new orders, never edits
    OP->>FN: amend / reopen / patch items of a COMPLETED order<br/>to change a live service
    FN-->>OP: TMF-shaped 409 (delivered final-state guards);<br/>order and installed base unchanged
    OP->>FN: submit a NEW TMF622 order, item action modify<br/>referencing installed-base entry ib-1
    FN-->>OP: accepted per flow 1; original completed order unchanged
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.inventory-sync.InventoryAdoptionStateChangeEvent` | `inventory-sync` (outbox → hub boundary) | Any hub-registered listener; future: Studio ops cockpit, adoption progress in channel views | Every committed `adoptionBatch` state transition (`accepted`, `inProgress`, `completed`, `partial`, `failed`, `cancelled`) — subject = batch id, `correlationid` required; **batch-scoped: no `orderid`** (D11 scope note — LLD verifies the boundary's envelope rules) |
| Produced | `galaxy.inventory-sync.ServiceStateChangeEvent` (and `ProductStateChangeEvent` / `ResourceStateChangeEvent` per entry type) | `inventory-sync` | Any listener; future: Project Portal projections, inventory agent | Confirmed adopted entries — the delivered per-type event names, payload carries the entry, the **batch reference** and the confirmation timestamp; emitted from the same guarded confirmation transaction as the projection update |
| Consumed | — | — | — | **No bus event is consumed.** The adoption async channel is the new SQS intake queue (a command channel, D8), not a bus subscription; confirmations arrive via the hub's response/callback/poll (delivered seam) |

Envelope invariants (enforced at the hub boundary, ADR-0001): `source` =
`urn:galaxy:inventory-sync`; `data.eventId` == envelope `id` (consumers dedupe
on it); exactly one event per committed transition, zero for rejected ones;
retries within `inProgress` emit no event (the state does not change). The
adoption events join the delivered order-scoped family by convention but are
batch-scoped (no order exists) — the only deviation, flagged in D11/Risks for
the LLD's boundary check. Contract: additive channels in
`contracts/asyncapi/inventory-sync.yaml`.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `adoption_batch` **[new]** (id, `idempotency_key` **UNIQUE**, state text + CHECK `accepted\|inProgress\|completed\|partial\|failed\|cancelled`, entry totals, assigned system refs, timestamps) | `inventory-sync` | The batch rollup is written only by guarded transactions (D9); async index on `state` for the filterable collection; no TTL — batches are audit-relevant |
| `adoption_entry` **[new]** (batch ref, entry index, inventory type, payload jsonb, result state `pending\|adopted\|rejected\|failed`, attempts, external ref, last error, per-entry idempotency key `<batchId>#e<index>` **UNIQUE**, timestamps) | `inventory-sync` | Filter/sort fields promoted to typed columns (DSQL: jsonb not indexable); `state` text + CHECK; async indexes on batch + result |
| `inventory_fallout` **[additive]** | `inventory-sync` | Gains a nullable adoption-entry reference alongside the instruction reference; one fallout item per exhausted entry; resolved on operator-retry confirmation |
| `inventory_projection` **[additive]** | `inventory-sync` | Order ref becomes nullable; a confirmed adoption writes an entry carrying the adoption-batch reference (D13). Order-driven behavior unchanged; the projection is **never** a read source for the installed base (D3) |
| `inventory_sync_outbox` (unchanged) | `inventory-sync` | Adoption events reuse the delivered table + hub sweeper registry entry — no new outbox table |
| product order tables **[additive]** | `product-ordering` | The installed-base reference on `modify`/`delete` order items (entry id, inventory type, source system, read timestamp); retrievable from the order; carried in `ProductOrderCreateEvent` per the agreement-reference precedent |
| hub registry entries (read operations with `queryParams`) | `integration-hub` | Registry **data** change on the inventory system entries; inventory-sync points at entry ids only, never URLs/credentials |
| `inventory-simulator-state` **[additive]** | `simulators/inventory` | Seeded pre-existing entries join the existing simulator-owned run state (on-demand + TTL, reset = delete-and-reseed) |
| Source-of-truth inventory data | the assigned source of truth (simulator or live) | Galaxy never owns it; reads are live; writes are adoption/activation instructions confirmed by the SoT |

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| inventory source of truth (simulator now, live later) | outbound (via hub) | hub connector transports: REST sync (confirmation in response), REST + signed callback (adoption confirmations), polling (sweeper fallback) | per the hub registry entry | Serves installed-base reads (by id + filtered collections with totals) and adoption creates; scenarios `happy-path`/`reject`/`timeout` for reads; idempotent on the forwarded key; flipping the registry entry to a live URL needs no deploy |
| integration-hub (delivered) | outbound | the delivered `/invoke` seam + **[additive]** `queryParams` substitution (ADR-0025); signed callback receiver; status poll | inventory-sync's M2M identity (`hub_caller` row, existing) | The only code path to external systems; SSRF guard, rate limit, registry timeouts apply; read operations declared per type |
| product-ordering → inventory-sync | outbound | sync REST (M2M JWT), read-by-id only | product-ordering's Cognito M2M client (joins inventory-sync audience, D12) | The lifecycle-intake validation read; one bounded call per lifecycle item; failure classifies as transient (503 → retry/DLQ) |
| CPQ simulator | inbound | sync REST + async SQS (delivered topology) | Cognito M2M | Submits lifecycle TMF622 orders carrying `action: modify\|delete` + installed-base references (existing submission surface; seeded templates are demo data — Open Questions) |
| event-hub publish boundary | outbound | sync HTTP `POST /publish` after commit | dedicated M2M publisher identity (existing) | Publishes the adoption event family; failure absorbed by the outbox sweeper (layered retry) |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered patterns; three new fail-closed Cedar actions |
| Cosmos, OSO, NRM, billing | — | — | — | **None.** No other external-system integration in this change |

### Agents and MCP

None new (proposal scope). The seam: the inventory-sync and product-ordering
OpenAPI contracts — now including the installed-base read endpoints, the
`adoptionBatch` family and the installed-base reference on order items — are
exposed automatically as MCP tools through AgentCore Gateway; the future
inventory agent (change 12) and `galaxy-copilot` consume those tools with no
new tooling work here. Contracts are therefore kept strictly TMF630-style
conformant with Galaxy extensions clearly marked.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP APIs (no gateway
  authorizer — handler-side auth so 401s keep the TMF `Error` body, the
  delivered pattern); (2) SQS queues → consumer Lambdas (IAM-only channels —
  the queues accept `SendMessage` only from the submitters' execution roles
  via scoped cross-stack grants; messages carry no caller token, so the queue
  is the authorization boundary for the async entries — the delivered
  pattern, extended to the new adoption queue); (3) **new edge:**
  product-ordering → inventory-sync (M2M JWT, pinned client id in the
  audience); (4) Lambda → DSQL (IAM auth token, no VPC); (5) inventory-sync
  → hub (`hub_caller`-gated M2M); (6) hub → source of truth (registry auth,
  SSRF-guarded URL incl. the fully-built query string) and SoT/simulator →
  hub callback receiver (HMAC) — the hub's boundary; (7) hub → inventory-sync
  callback receiver (`POST /callbacks/inventory-sync`, delivered HMAC
  verification with replay window); (8) Lambda → Cognito JWKS / Verified
  Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS (delivered
  `galaxy_common.auth`); audiences extended additively (D12).
- **AuthZ (fail-closed Cedar, deny → 403 + audit, VP error → 503 + audit):**
  `readInstalledBase` — gates the read API (the delta's 403 scenario);
  `submitAdoptionBatch` — `orderOperations` + `integrationEngineer` roles (system
  clients only if pinned per the publish-binding pattern);
  `manageAdoptionBatch` — cancel/retry (`orderOperations`). Order commands
  keep the delivered order-intake action; lifecycle orders add **no** new
  product-ordering permission (validation is part of intake, not a new
  command).
- **Input validation:** installed-base references on order items are validated
  at the contract boundary (entry id + inventory type required on
  `modify`/`delete` items); adoption payloads validate per entry against the
  TMF637/638/639 shapes (missing field → entry `rejected` with reason, batch
  still created — the spec's partial-success semantics); callback payloads
  validated before any state change; `queryParams` values URL-encoded and
  length-capped (ADR-0025).
- **Secrets and data classification:** no new secret expected (adoption
  reuses the delivered M2M + callback-HMAC secrets). Installed-base entries
  carry the same TMF637/638/639 field set already flowing through the write
  path — **no new PII class** (proposal assumption). Adoption batch payloads
  are customer/site data: logs carry redacted summaries + payload hashes
  (delivered pattern); nothing secret-bearing enters step results, event
  payloads or error bodies (the 503/400 bodies name systems, entries and
  reasons only).

### NFRs

- **Sync API latency targets:** installed-base read-by-id p95 < 1.5 s and
  filtered collection p95 < 3 s at demo volumes (one hub hop + one SoT call);
  lifecycle intake adds at most one read per lifecycle item — total intake
  p95 stays within the delivered intake budget plus the bounded read
  (hub read timeout default 10 s, API function 30 s — a hanging read fails
  cleanly with 503, it never stalls intake). Adoption batch create returns
  `201 accepted` synchronously; dispatch/confirmation are async.
- **Expected showcase volumes:** ≤ 50-entry adoption batches per demo run
  (design headroom: a few hundred; ceiling is configuration); ≤ 10k
  installed-base entries per demo customer; ≤ 20 lifecycle orders per demo
  run; ≤ 5 concurrent batches.
- **Availability:** reads have **no cache and no fallback** — an unavailable
  source fails the read (and lifecycle intake) with a clean 503; the platform
  itself is additive and cannot reduce delivered availability. The sweeper
  bounds late-confirmation detection to ~1 interval + backoff (delivered
  trade-off, unchanged).
- **Idle-cost note:** no service with an hourly charge is introduced. The
  change adds API Gateway HTTP routes, Lambdas, two SQS queues + DLQs (or
  reuse of the existing queue pattern — LLD decides), DSQL tables in the
  existing shared cluster, an EventBridge Scheduler extension and optional
  registry/secret entries — all per-request/on-demand; **idle cost stays
  ≈ $0**. No new Secrets Manager secret is expected (no new hourly-charged
  resource; existing secrets ~$0.40/month each were already accepted in
  ADR-0003).

### AWS fit

Confirmed against AGENTS.md §7: every resource is regional in **`us-east-2`**
with profile `aws-toolkit` (no us-east-1 resource — no CloudFront edge
involvement in this change); **no VPC, NAT, MSK, Kinesis, MQ, ElastiCache,
Lambda@Edge or StackSets**; only Free-plan services (API Gateway HTTP API,
Lambda, Lambda Durable-Function-*free* plain Lambdas, Aurora DSQL shared
cluster, DynamoDB, SQS, EventBridge, EventBridge Scheduler, Secrets Manager,
CloudWatch); **no cross-Region feature**; service and execution roles only,
least privilege, `cdk-nag` clean; every resource tagged
`project=galaxy`, `env=dev`, `component=<component>`.

### For detailed design

The technical-designer must answer:

1. **Contracts:** exact Galaxy-extension paths/field names for
   `installedBase/*` and `adoptionBatch` (+ cancel/retry sub-actions); the
   TMF622 installed-base reference extension shape on order items; the hub
   `queryParams` registry-operation schema; TMF637/638/639 v4 outbound shapes;
   the `queryParams` invoke-pipeline step position (4c) and its error codes;
   Redocly-clean `contracts/openapi/{inventory-sync,product-ordering,
   integration-hub}.yaml` + simulator contract and the additive AsyncAPI
   channels.
2. **DSQL DDL** for `adoption_batch` / `adoption_entry` (typed columns for
   every filter/sort field, `state` text + CHECK, UNIQUE keys, async indexes)
   and the additive fallout/projection column changes — within DSQL limits
   (§8.4).
3. **Adoption execution details:** dispatch chunk size and concurrency cap;
   per-entry retry policy defaults and the confirmation deadline; whether the
   delivered sweeper Lambda is extended or a second scheduled Lambda is
   added; the guarded rollup algorithm and its OCC retry behavior; the
   cancel-vs-dispatch race handling reusing the delivered divergence record.
4. **Queue topology:** dedicated `inventory-adoption-intake` queue vs reusing
   the update-intake queue with a type discriminator (D8 chose dedicated;
   confirm IAM grants and DLQ redrive ownership).
5. **Envelope check:** whether the hub boundary requires `orderid` for
   `inventory-sync` events; if so, the additive configuration for the
   batch-scoped family (D11).
6. **Cedar:** the three action schemas, policy templates and role grants; the
   audience addition for the product-ordering client.
7. **Registry seeding:** the read operations (by id via `pathParams`,
   filtered collections via `queryParams`) declared on the inventory system
   entries, for both simulator and future live systems.
8. **product-ordering wiring:** where the validation step sits in the intake
   pipeline relative to catalog validation and routing rules; the M2M call
   client + timeout budget; error mapping (IS 503 → intake 503 transient;
   IS 404/400 → intake 400 permanent); tests pinning OM-INV-04 on the
   delivered final-state guards.
9. **Simulator:** read endpoint routes/filters, seeding API surface under
   `/_sim/inventory`, read-scenario plumbing; confirmation that the delivered
   write surface accepts adoption creates (upsert semantics) or the minimal
   additive write note needed.
10. **MCP/agents:** confirm the new operations pass through AgentCore Gateway
    exposure without new tool definitions.

## Detailed design

<!-- Owned by the technical-designer (LLD stage). Written against the delivered
code (inventory-sync instruction lifecycle + HubSeam + sweeper; product-ordering
intake pipeline + agreement-read precedent; integration-hub invoke pipeline
ADR-0016/0018/0025; event-hub publish boundary). Every "For detailed design"
question (1–10) is answered in the subsection below. -->

**Resolution index (the HLD's "For detailed design" questions):**

| # | Question | Answered in |
|---|---|---|
| 1 | Exact Galaxy-extension paths/field names; the TMF622 reference shape; the hub `queryParams` schema; the TMF637/638/639 v4 outbound shapes; the invoke-pipeline step position + error codes; lint-clean contracts | **Contracts** (paths/schemas/versions), **Integration** (operations + outbound body), **Error model** (the pipeline step is 4c — see below; error codes) |
| 2 | DSQL DDL for `adoption_batch`/`adoption_entry` + additive fallout/projection changes | **Data model** |
| 3 | Adoption execution details: chunk size/concurrency, retry policy defaults + confirmation deadline, sweeper extension vs second Lambda, guarded rollup + OCC, cancel-vs-dispatch race | **Adoption lifecycle (execution design)** |
| 4 | Queue topology: dedicated queue vs discriminator; IAM grants + DLQ ownership | **Adoption lifecycle** (dedicated queue, D8 confirmed), **Security and IAM** (AR-1 grants), **Configuration** |
| 5 | Envelope check: does the hub boundary require `orderid` for inventory-sync events? | **Verified — no.** `services/event-hub/src/event_hub/publish.py` rule 4 (board ruling m-0025) requires `orderid` only when the TMF event name contains `Order`; none of the five event names does, and `EventSpec.order_id = None` omits the extension client-side. **No additive configuration is needed** (D11 scope note closed); recorded in the asyncapi invariants. |
| 6 | Cedar: action schemas, policy templates, role grants; the audience addition | **Security and IAM** |
| 7 | Registry seeding: read operations on the inventory system entries | **Integration** |
| 8 | product-ordering wiring: pipeline position, M2M client + timeout budget, error mapping, OM-INV-04 test pins | **Product-ordering lifecycle intake validation** + **Test design hooks** |
| 9 | Simulator: read routes/filters, seeding surface, read-scenario plumbing; write-surface upsert confirmation | **Simulator read surface** |
| 10 | MCP/agents: confirm the new operations pass through AgentCore Gateway without new tool definitions | **MCP and agents** — confirmed |

The invoke-pipeline step position (question 1): the `queryParams` substitution
is **step 4c** — after the registry/operation lookup (step 4) and the
`pathParams` substitution (step 4b), **before** the active-mapping resolution
(5) and the SSRF guard (6), which then validates the fully-built URL. There
is **no new invoke error code**: an absent/empty field omits its parameter
(ADR-0025 item 3 — no `missing-query-param`); a malformed declaration is a
save-time 400, never an invoke-path failure.

### Contracts

All changes are **additive**; no existing operation's wire shape changes.
Every file lints clean with `npx --yes @redocly/cli lint <file>` (the repo
carries no Redocly config — the built-in recommended ruleset is the standard).

| File | Version | Additions |
|---|---|---|
| `contracts/openapi/inventory-sync.yaml` | 1.0.0 → **1.1.0** | **Installed-base reads:** `GET /installedBase/{product\|service\|resource}Inventory` (collections; filters `customerId`, `siteId`, `specificationId`, `state` — all optional/combinable; `offset`/`limit` + `X-Total-Count`/`X-Result-Count`; `fields=`) and `.../{id}` (read-by-id). Each returned entry is stamped with the Galaxy extensions `sourceSystem` (registry entry id) + `readAt`. Responses: 200, 400 `NoSourceOfTruthAssigned`, 401, 403 (`readInstalledBase` Cedar — the only permission-gated reads on this API), 503 `SourceSystemUnavailable` (new response component; names the source system; never a projection/empty substitute), 500; by-id adds 404. **Adoption family:** `POST /adoptionBatch` (closed payload, `Idempotency-Key` required, Cedar `submitAdoptionBatch`; 201 always `accepted`), `GET /adoptionBatch` (filter `state`), `GET /adoptionBatch/{id}`, `POST /adoptionBatch/{id}/cancel` + `POST /adoptionBatch/{id}/retry` (Cedar `manageAdoptionBatch`, optional key; 409 via the new `AdoptionConflict` response: `PastPointOfNoReturn` / `StateConflict`), `GET /adoptionEntry` (filters `batchId`, `result`, `inventoryType`) + `GET /adoptionEntry/{id}`. **Schemas:** `AdoptionBatch` (TMF630 resource; state enum `accepted\|inProgress\|completed\|partial\|failed\|cancelled`; rollup counts; `dispatchedAt` = PONR stamp), `AdoptionBatchCreate`/`AdoptionEntryCreate` (closed; entry `inventory` reuses the delivered `InventoryInput` oneOf), `AdoptionEntry` (result enum `pending\|dispatched\|adopted\|rejected\|failed`), `InstalledBase{Product,Service,Resource}Entry` (TMF637/638/639 shape subsets + the two stamps). **Additive touch:** `InventoryFallout` gains nullable `adoptionEntryId` + `batchId`; `updateId`/`orderItemId` become nullable (a fallout item names either an instruction or an adoption entry — the required list shrinks, a permissive-only change); the callback receiver's 200 body gains nullable `adoptionEntryId` and its description covers the adoption-entry lookup + cancelled-batch divergence record; `X-Galaxy-Timestamp` wording pinned to **Unix epoch seconds** (the platform convention the hub delivers; ISO accepted — resolves the contract half of board m-1074/m-1075). **Threat-model fix pass (SR-TM-1/SR-TM-2, m-1665/m-1666):** the four adoption batch/entry reads are no longer "Authentication only" — each declares the fail-closed `viewAdoptionBatch` Cedar gate in its description and carries `403`/`503` responses (the `viewOrchestrationData` precedent; never granted to customerProjectManager); the new filter/query parameters (`customerId`, `siteId`, `specificationId`, `state`, the three `fields` params, `batchId`) carry `maxLength: 256` with the boundary-rejection rule documented (over-length → 400 at inventory-sync, never in the hub query string). |
| `contracts/openapi/product-ordering.yaml` | 1.2.0 → **1.3.0** (shared file — the retired-versions #28 and entity-audit-trail #18 additions coexist; verified post-edit) | `ProductOrderItemCreate.installedBaseReference` (Galaxy extension `InstalledBaseReferenceCreate {id, inventoryType}` — **required on `modify`/`delete` items**, enforced at intake, declared as an optional property with the conditional rule documented, mirroring the `agreementReference` precedent); `ProductOrderItem.installedBaseReference` on reads (`InstalledBaseReference {id, inventoryType, sourceSystem, readAt}` — the validated, recorded reference; inherited by `ProductOrderCreateEvent` because the async create-event body refs the OpenAPI `ProductOrder` schema — no asyncapi/product-ordering edit needed). Intake pipeline description gains **step 3 "Lifecycle installed-base validation"** (routing → catalog → lifecycle → agreement → transaction); `BadRequest` gains the `InstalledBaseValidationFailed` case + three examples (missing reference / unknown entry / terminated entry); `ServiceUnavailable` gains `InstalledBaseUnavailable` + example. |
| `contracts/openapi/integration-hub.yaml` | **1.2.0** (shared file — the appointment-flowback #20 additions coexist; verified post-edit; the version at commit is factory integration's call — both changes are additive on top of 1.2.0) | `IntegrationSystemOperation.queryParams`: `additionalProperties: {type: string, minLength: 1}` — query-param name → payload field name; description pins ADR-0025 semantics (present-and-non-empty → append `name=urlEncode(value)`; absent/empty → omitted; no `missing-query-param` mode; SSRF guard on the fully-built URL; save-time 400 mirroring `pathParams`; queue-transport operations may not declare it; backward compatible) **plus the SR-TM-2 pins: the integer `0` counts as present (`offset=0` is appended — falsy-zero trap) and `queryParams` names must match `^[A-Za-z0-9._-]{1,64}$` at save time (400 otherwise; names enter the URL raw)**. The per-value invoke-time bound stays the caller component's responsibility (inventory-sync pins `maxLength: 256`). The `/invoke` description gains the query-substitution paragraph; the save-time conditional-requirements note on `IntegrationSystemOperation` covers `queryParams`; a `filteredRead` request example was added. |
| `contracts/openapi/simulators/inventory.yaml` | 1.0.0 → **1.1.0** | `GET` on the three inventory collections (`list{Product,Service,Resource}Inventory`; apiKeyAuth like every inventory endpoint; filters `customerId` (the `galaxyCustomerId` characteristic or the seeded `customerId`), `siteId`, `specificationId`, `state` (matches `status`/`state`/`usageState` per type); paging + totals; side-effect-free/idempotent; scenario governs read behavior). `GET /{id}` (delivered) is the by-id read. New admin control `POST /_sim/inventory/seed` (`SimulatorSeedRequest`: 1–500 entries `{inventoryType, customerId, siteId?, id?, item}` — merge-by-id, deterministic ids from `(seed, inventoryType, customerId, siteId, position)`, cleared by reset). The info description gains the installed-base read-surface + read-scenario paragraphs (`happy-path`/`reject`/`timeout` govern reads; `late-confirm` serves reads normally). |
| `contracts/asyncapi/inventory-sync.yaml` | 1.0.0 (additive channels/messages) | New channel `inventoryAdoptionStateChange` + message `InventoryAdoptionStateChangeEvent` (**batch-scoped**: `orderid` absent from the required list, `subject` = batch id, `correlationid` required; body = the batch rollup subset). The three per-type channels each gain an **adoption-variant message** (`Adopted{Product,Service,Resource}StateChangeEvent` — same wire type name, batch-scoped envelope, body carries `adoptionBatch.id` + `confirmedAt`; product uses `status`, service/resource `state`). Four new publish operations. The info's envelope-invariants section now documents both scopes and records the **verified** boundary rule (no event name below contains `Order`, so the hub boundary requires `orderid` on none of them — board ruling m-0025; no boundary configuration change is needed). |

**Versioning notes.** (1) The only non-additive shape change anywhere is the
permissive `InventoryFallout` required-list shrink (documented above) —
consumers generated against the old contract still accept the new bodies.
(2) `@type` fields are declared strictly (`type: string`, never nullable)
throughout the new schemas — the board m-1366 posture (option (a): explicit
`null` is a contract violation, the handler fix is backend's). (3) The
`queryParams` declaration is the only hub contract change; the invoke wire
shape (`InvokeRequest`/`InvokeResult`) is untouched — ADR-0025 item 4.
(4) Generator impact: `packages/api-clients` regenerates from the three
component contracts; the new inventory-sync types join the inventory-sync
client and the product-ordering item types join the order client — no
hand-written models (AGENTS.md §8.1).

### Data model

**Aurora DSQL** (shared cluster; IAM auth tokens; every filtered/sorted field
is a typed column; `jsonb` only for the opaque entry payload; `CREATE INDEX
ASYNC`→ `CREATE INDEX ASYNC`; no `CREATE TYPE` — `text` + `CHECK`; one DDL
statement per migration file; parameterized SQL only). Migration numbers
below are **provisional** — `services/inventory-sync/migrations/` currently
ends at `0013`; the backend-developer continues the numbering at build time
and renumbers on collision (the board m-0927 lesson — parallel waves share
this repo).

**`adoption_batch`** (new — the batch is the rollup root; the `UNIQUE` key is
the cross-entry, cross-principal resubmission guard, exactly the delivered
`inventory_update` pattern):

```sql
CREATE TABLE adoption_batch (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key text NOT NULL,
  state           text NOT NULL DEFAULT 'accepted',
  entry_count     integer NOT NULL DEFAULT 0,
  adopted_count   integer NOT NULL DEFAULT 0,
  rejected_count  integer NOT NULL DEFAULT 0,
  failed_count    integer NOT NULL DEFAULT 0,
  dispatched_at   timestamptz,
  cancelled_at    timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_adoption_batch_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_adoption_batch_state CHECK (state IN
    ('accepted','inProgress','completed','partial','failed','cancelled')),
  CONSTRAINT ck_adoption_batch_counts CHECK (adopted_count + rejected_count
    + failed_count <= entry_count)
);
CREATE INDEX ASYNC idx_adoption_batch_state ON adoption_batch (state);
CREATE INDEX ASYNC idx_adoption_batch_created_at ON adoption_batch (created_at);
```

The counts are **denormalized rollup columns** — the guarded rollup
transaction recomputes them from the entry rows and writes them with the
state in the same `UPDATE` (one OCC-safe write; the contract exposes them).
No TTL — batches are audit-relevant (the `inventory_update` precedent).

**`adoption_entry`** (new — one row per submitted entry; the lifecycle mirrors
the instruction lifecycle: `pending → dispatched → adopted | failed`, with
`rejected` terminal from `pending` — invalid input, never dispatched):

```sql
CREATE TABLE adoption_entry (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  batch_id           uuid NOT NULL REFERENCES adoption_batch(id),
  entry_index        integer NOT NULL,
  idempotency_key    text NOT NULL,
  inventory_type     text NOT NULL,
  customer_id        text NOT NULL,
  site_id            text,
  inventory_item_id  text,
  payload            jsonb NOT NULL,
  state              text NOT NULL DEFAULT 'pending',
  attempts           integer NOT NULL DEFAULT 0,
  assigned_system_id text,
  external_ref       text,
  last_error         text,
  confirmation_id    text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  dispatched_at      timestamptz,
  confirmed_at       timestamptz,
  confirm_by         timestamptz,
  CONSTRAINT uq_adoption_entry_batch_index UNIQUE (batch_id, entry_index),
  CONSTRAINT uq_adoption_entry_idempotency_key UNIQUE (idempotency_key),
  CONSTRAINT ck_adoption_entry_type CHECK (inventory_type IN
    ('product','service','resource')),
  CONSTRAINT ck_adoption_entry_state CHECK (state IN
    ('pending','dispatched','adopted','rejected','failed'))
);
CREATE INDEX ASYNC idx_adoption_entry_batch ON adoption_entry (batch_id);
CREATE INDEX ASYNC idx_adoption_entry_due ON adoption_entry (state, confirm_by);
CREATE INDEX ASYNC idx_adoption_entry_external_ref ON adoption_entry (external_ref);
```

- The **per-entry idempotency key** `<batchId>#e<index>` is stored (the
  delivered `inventory_update.idempotency_key` pattern) and sent to the hub on
  every dispatch attempt — stable across resubmission, sweeper re-dispatch
  and operator retry, so the source of truth applies each entry exactly once.
- `assigned_system_id` is stamped **per entry at accept time** (the type's
  assignment; an entry whose type is unassigned is `rejected` at accept with
  the reason naming the type — the batch continues, the recorded decision for
  D7's partial-success semantics). A later assignment switch does not redirect
  an in-flight entry (the delivered instruction precedent).
- `confirm_by` is the single reconciliation deadline the sweeper scans
  (`state IN ('pending','dispatched') AND confirm_by < now()` — a bounded
  page, delivered sweeper pattern); `confirmation_id` gives confirmation
  idempotency (redelivered confirmations are no-ops).
- `payload` is the closed `AdoptionEntryCreate` JSON (opaque jsonb — every
  filter/sort field is already promoted: type, customer, site, state).

**Additive changes to delivered tables** (DSQL supports all three forms —
verified against the current `ALTER TABLE` syntax docs):

```sql
-- inventory_fallout: an item names EITHER an instruction OR an adoption entry
ALTER TABLE inventory_fallout ADD COLUMN adoption_entry_id uuid;
ALTER TABLE inventory_fallout ADD COLUMN batch_id text;
ALTER TABLE inventory_fallout ALTER COLUMN update_id DROP NOT NULL;
ALTER TABLE inventory_fallout ALTER COLUMN order_item_id DROP NOT NULL;
ALTER TABLE inventory_fallout ADD CONSTRAINT ck_inventory_fallout_origin
  CHECK (update_id IS NOT NULL OR adoption_entry_id IS NOT NULL) NOT VALID;
ALTER TABLE ASYNC inventory_fallout VALIDATE CONSTRAINT ck_inventory_fallout_origin;

-- inventory_projection: order-driven grain unchanged; adoption entries carry
-- the batch/entry reference instead of the order references (D13)
ALTER TABLE inventory_projection ADD COLUMN adoption_batch_id uuid;
ALTER TABLE inventory_projection ADD COLUMN adoption_entry_id uuid;
ALTER TABLE inventory_projection ALTER COLUMN order_id DROP NOT NULL;
ALTER TABLE inventory_projection ALTER COLUMN order_item_id DROP NOT NULL;
ALTER TABLE inventory_projection ADD CONSTRAINT ck_inventory_projection_grain
  CHECK ((order_id IS NOT NULL AND order_item_id IS NOT NULL)
     OR (adoption_batch_id IS NOT NULL AND adoption_entry_id IS NOT NULL))
  NOT VALID;
ALTER TABLE ASYNC inventory_projection VALIDATE CONSTRAINT ck_inventory_projection_grain;
CREATE INDEX ASYNC idx_inventory_projection_adoption_entry
  ON inventory_projection (adoption_entry_id);
```

Projection grain notes: the delivered `UNIQUE(order_id, order_item_id,
site_id, inventory_type)` stays for order-driven rows (NULLs are distinct in
unique indexes, so it is vacuous for adoption rows — at-most-once for an
adoption projection write is guaranteed by the **entry-state guard**: the row
is inserted only inside the guarded `dispatched → adopted` transition, which
runs once per entry). The new `CHECK` (added `NOT VALID` + async validate, the
DSQL-documented pattern) pins exactly one grain per row. Order-driven
projection behavior and its tests are unchanged (the HLD risk note holds).

**product-ordering** (migrations continue past `0010` at build time):

```sql
ALTER TABLE product_order_item ADD COLUMN installed_base_entry_id text;
ALTER TABLE product_order_item ADD COLUMN installed_base_inventory_type text;
ALTER TABLE product_order_item ADD COLUMN installed_base_source_system text;
ALTER TABLE product_order_item ADD COLUMN installed_base_read_at timestamptz;
```

All nullable (set only on validated lifecycle items); text, not a foreign
key — the entry lives in another component's source of truth (the
`product_specification_id` precedent). No index (retrieval is always via the
order item).

**Outbox:** unchanged — adoption events reuse `inventory_sync_outbox` + the
hub sweeper's `GALAXY_OUTBOX_TABLES` registry entry (D11; no new table).

**DynamoDB:** no new tables. The delivered `galaxy-idempotency` table serves
the `IdempotencyGateway` fast path on both adoption entries (same TTL/keys as
delivered); the hub's `callback_correlation` table (pk `systemId#externalRef`,
TTL) serves adoption confirmations — the correlation row's caller is
inventory-sync (existing `hub_caller` row), so **no hub-side data change**
beyond the registry operations (Integration section).

**OCC hot spots and retry strategy:**

| Hot spot | Writers | Strategy |
|---|---|---|
| `adoption_batch` row (rollup counts + state) | every entry-resolution transaction (inline dispatch, callback, sweeper), operator retry, cancel | The rollup is **one** guarded transaction per entry resolution: re-read all entry results (`SELECT` aggregate) + the batch, compute the target state, guarded `UPDATE ... WHERE id = %s AND state = %s`. Whole-transaction bounded jittered retry (py-common `db.transaction`, ≤5 attempts); on retry the rollup **recomputes from fresh entry states**, so a lost race is a clean no-op or 409 — never a double event (the event row commits with the state row or not at all). Entries are updated **individually** (their own rows), so only the rollup touches the batch row. |
| `adoption_entry` row | the dispatching invocation, the callback receiver, the sweeper | Guarded state updates (`UPDATE ... WHERE id = %s AND state = <expected>`): `pending → dispatched`, `dispatched → adopted` (confirmation-id idempotency), `pending/dispatched → failed`. A callback and the sweeper confirming the same entry: one wins the guard, the other is a no-op (`applied: false`-shaped outcome, no second projection write, no second event) — the delivered `apply_confirmation` pattern. |
| Cancel vs inline dispatch | the cancel command vs the dispatch loop | The cancel guard reads `dispatched_at IS NOT NULL` / entry states in its own transaction; a dispatch that starts after the cancel committed finds the batch `cancelled` and stops (the dispatch loop re-checks batch state per chunk); a dispatch that started before records its entry transition, and the confirmation landing on the cancelled batch takes the **divergence record** path (log + metric + fallout item — D10, delivered TM-IS-02 pattern). |
| `inventory_projection` / `inventory_fallout` | confirmation transactions, operator retry, sweeper | Same guarded-transaction + bounded OCC retry as delivered; the adoption writes are new rows/branches, the delivered order-driven paths are untouched. |

### Adoption lifecycle (execution design)

**No durable execution — deliberately (extends ADR-0012; HLD D9).** The
adoption lifecycle runs as **plain Lambdas plus the delivered reconciliation
sweeper**: no `@durable_execution`, no `wait_for_callback`, no qualified-alias
invoke, no 1-year-bound machinery. Because nothing is held in an execution, a
batch may sit open for months (the migration use case) with **no rollover
guard needed — the 1-year bound is void by construction**; there are no
jeopardy timers (per-entry work is seconds-to-minutes; the sweeper bounds late-
confirmation detection to ~1 interval + backoff, the delivered trade-off). The
state lives entirely in DSQL; every writer is idempotent under the guards
above. The durable local test runner is therefore **not used** for this
surface — tests exercise the guarded transitions directly (the delivered
inventory-sync test pattern).

**Accept (one idempotent module, both entries — `adoption.py`).** Mirrors the
delivered `accept.py` algorithm:

1. **Closed-payload validation** (sync entry: `IdempotencyGateway` fast path
   with the delivered five-verb grant; async entry: no gateway — the
   `UNIQUE(idempotency_key)` constraint is the complete cross-entry guard;
   `Idempotency-Key` message attribute **required**). Structural faults — a
   missing batch field, an entry missing `inventoryType`/`customerId`/
   `inventory`, an entry count above `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES`
   (default **200**; the contract pins the platform maximum), any key outside
   a closed allowlist — reject the **whole request** with TMF `400` naming the
   field; **no batch is created**. Per-entry **content** faults (a missing
   field inside an entry's `inventory`, an `@type` mismatching the entry's
   `inventoryType` — the delivered `_validate_inventory_reference` checks) do
   **not** fail the request: they resolve as that entry's `rejected` result
   with a reason naming the fault.
2. **Per-entry assignment resolution** at accept time (the type's assigned
   registry entry, stamped `assigned_system_id`); an entry whose type is
   unassigned is `rejected` (reason names the type + the assignment endpoint)
   — the batch continues (D7's partial-success semantics; the recorded
   decision — the delivered instruction path's whole-submission 400 does not
   apply to a batch).
3. **One DSQL transaction:** `INSERT adoption_batch (accepted)` + entry rows
   (`pending`, or `rejected` with reasons for the content/unassigned faults)
   + counts + `OutboxWriter(InventoryAdoptionStateChangeEvent, accepted)`. A
   `UNIQUE(idempotency_key)` violation rolls back, loads the original batch
   and returns the **original 201-shaped result** — no second batch, no second
   event (the delivered duplicate-key path verbatim).
4. Post-commit hub publish (failure absorbed — the outbox sweeper recovers;
   `publish_rows` delivered pattern).
5. **Rollup pass immediately after accept:** if **no** entry is dispatchable
   (every entry `rejected`), the guarded rollup moves the batch straight to
   `failed` (+ event) — no dispatch, no source-of-truth call. Otherwise the
   batch moves `accepted → inProgress` (guarded; + event; this transition is
   the dispatch gate).
6. **201** with the batch in its post-accept state (`accepted` → returned
   before step 5 commits in the concurrent-cancel case; the response always
   reports the creation state — dispatch never gates the 201, the delivered
   NFR).

**Dispatch (inline chunked loop, then the sweeper).** After the `inProgress`
transition, the same invocation dispatches entries **inline**:

- **Chunking/concurrency:** `GALAXY_INVENTORY_ADOPTION_CHUNK` entries per
  chunk (default **10**), **sequential** within the invocation (the hub's
  per-system rate limit applies to every call; the concurrency cap is 1 per
  invocation — a 50-entry demo batch needs ~5 chunks; the design headroom is
  a few hundred entries, spread across invocations by the sweeper).
- **Budget guard:** the loop stops dispatching when the remaining invocation
  budget drops below `GALAXY_HUB_TIMEOUT_S` + margin (the API function is
  30 s, the consumer 60 s — REV-IS-4 lesson); undispatched entries stay
  `pending` and the **sweeper** picks them up within one interval. Timed-out
  batches redeliver everything (async entry) and the `UNIQUE` guard + entry
  state guards make the redelivery effect-free — safe, just wasteful (the
  delivered comment's posture).
- **Per-entry outcome transitions** (mirroring `apply_dispatch_result` on the
  delivered `HubSeam.invoke` — the adoption create rides the **same**
  per-type apply operations the instruction dispatch uses (D2 ruling, board
  m-2474: `applyInventoryUpdate` / `applyServiceInventoryUpdate` /
  `applyResourceInventoryUpdate`, selected by the entry's `inventory_type`),
  with the entry's TMF637/638/639 body stamped `galaxyCustomerId` +
  `galaxyAdoptionBatchId` instead of the order references, and the per-entry
  key `<batchId>#e<index>`):
  - `completed` → guarded `pending → dispatched → adopted` in one transaction:
    projection row (`adoption_batch_id`/`adoption_entry_id` grain, state
    `active`) + per-type state event **with the batch reference** + batch
    rollup;
  - `accepted` (external ref) → entry `dispatched` (`external_ref`,
    `confirm_by = now + GALAXY_INVENTORY_CONFIRMATION_TIMEOUT` (30 s),
    `attempts + 1`, `dispatched_at` stamped — the **PONR moment**: the batch's
    `dispatched_at` is set here, first time only);
  - `failed` **retryable** (§3.5 predicate, unchanged: connection/timeout/429/
    5xx/hub-unavailable) → attempts + 1, `confirm_by = now + jittered backoff`
    (delivered policy: initial 2 s, coefficient 2.0, max 60 s, **max 3
    attempts** — the delivered `GALAXY_INVENTORY_*` policy is reused verbatim;
    no new knobs); the sweeper re-dispatches with the **same key**;
  - `failed` **permanent** (4xx incl. the simulator's reject TMF 409) →
    guarded `→ failed` + **fallout item** (entry, batch, system, reason) +
    rollup; `last_error` carries the reason (never the target's body).
- **Batch `dispatched_at`** is stamped on the first entry's dispatch attempt
  (any outcome other than `pending`) — it is the cancel/PONR check field.

**Confirmation paths** (all converge on one guarded entry transition):

1. **Sync response** — the inline dispatch above (the simulator's default
   `sync` completion mode — the demo path; **no dependency on the callback
   leg** until board m-1075's handler fixes land).
2. **Signed callback** — `POST /callbacks/inventory-sync` (delivered HMAC
   receiver): the external ref is looked up **first** in `inventory_update`,
   **then** in `adoption_entry` (`external_ref` + state `dispatched`); the
   adoption branch runs the shared guarded transition (confirmation-id
   idempotency — a redelivery is a no-op). A confirmation landing on a
   **cancelled** batch (the cancel-vs-dispatch race) takes the divergence
   record: log + metric + fallout item — never silently dropped, never
   applied (D10).
3. **Poll** — the sweeper's `HubSeam.poll_status` fallback (delivered
   operation) for a late confirmation.

**Sweeper extension (the delivered sweeper Lambda, second scan — no second
scheduled Lambda; one EventBridge Scheduler rule, `rate(1 minute)`, plain
function ARN).** After the instruction scan (unchanged), the same handler
scans:

```sql
-- due entries: bounded page (SWEEPER_BATCH = 50), ordered by confirm_by
SELECT ... FROM adoption_entry e JOIN adoption_batch b ON e.batch_id = b.id
WHERE b.state = 'inProgress'
  AND e.state IN ('pending','dispatched')
  AND e.confirm_by < now()
ORDER BY e.confirm_by LIMIT 50;
```

Per entry (each an independent guarded transaction; one failure never blocks
the others — delivered posture):

- `dispatched` past `confirm_by`: **poll first** → `confirmed` → the shared
  guarded confirmation; else `attempts < max` → **re-dispatch with the same
  key**; else → `failed` + fallout + rollup.
- `pending` past `confirm_by` (the inline loop ran out of budget, or the
  dispatch never established): `attempts < max` → dispatch with the same key;
  else → `failed` + fallout + rollup.

Then a **rollup scan**: `inProgress` batches whose entries are all resolved
(no `pending`/`dispatched`) get the guarded rollup + event (covers the
case where the last entry resolved inside a transaction that did not re-roll
up, and the redelivered-batch case). The sweeper takes no locks; it relies on
the state guards (the delivered ADR-0012 negative, accepted).

**Guarded rollup algorithm** (the batch state machine's only writer besides
the accept/cancel/retry guards):

```
function rollup(batch_id):                      -- one OCC-safe transaction
  entries := SELECT result counts FROM adoption_entry WHERE batch_id = %s
  batch   := SELECT state, counts FROM adoption_batch WHERE id = %s
  if batch.state IN ('cancelled','completed','partial','failed'): return no-op
  if all entries adopted:                        target := 'completed'
  elif adopted_count > 0 and (rejected+failed) > 0: target := 'partial'
  elif adopted_count == 0 and (rejected+failed) > 0: target := 'failed'
  else: return no-op                             -- still in progress
  guarded UPDATE adoption_batch
     SET state = target, counts..., updated_at = now()
     WHERE id = %s AND state = batch.state       -- lost race -> retry/no-op
  INSERT outbox(InventoryAdoptionStateChangeEvent, target)  -- same transaction
```

The whole transaction runs under py-common's bounded jittered OCC retry
(`40001`/`OC000`, ≤5 attempts); on retry it recomputes from **fresh** entry
states. Exactly one event per committed transition; retries within
`inProgress` emit none (the state does not change). **Eligibility rules**
(the coordinator-style logic, here per entry): dispatchable ⇔ batch
`inProgress` ∧ entry `pending` ∧ (`confirm_by` passed or never dispatched);
confirmable ⇔ entry `dispatched` ∧ `external_ref` set; retryable-by-operator
⇔ entry `failed`.

**Cancel (pre-dispatch) vs PONR reporting.** `POST /adoptionBatch/{id}/cancel`
(Cedar `manageAdoptionBatch`): guarded `accepted → cancelled` (+`cancelled_at`
+ event) — **no call to any source of truth**, entries untouched; already
`cancelled` → no-op 200 (the original resource); **any other state → 409
`PastPointOfNoReturn`** (the message names the dispatched/adopted entry count;
dispatched entries are **not** recalled; the batch runs to its rollup state).
The cancel-vs-dispatch race is the divergence record above (the guarded
transition + the per-chunk batch-state re-check make a silent divergence
impossible).

**Operator retry.** `POST /adoptionBatch/{id}/retry` (Cedar
`manageAdoptionBatch`): valid only when the batch has ≥1 `failed` entry
(otherwise 409 `StateConflict`, unchanged — `rejected` entries are terminal
and are **not** retryable). Each `failed` entry re-enters dispatch with the
**same per-entry key** (attempts continue; `confirm_by` reset), the batch
re-enters `inProgress` (guarded; + event), and the failed entries are
re-dispatched inline (bounded chunk) with the sweeper continuing. On
confirmation the fallout item resolves (same transaction, delivered pattern)
and the rollup re-evaluates (`partial → completed` when the last failed entry
adopts).

**State machines (pinned).**

```
adoptionBatch:  accepted → inProgress → completed | partial | failed
                accepted → cancelled            (pre-dispatch only)
                inProgress|completed|partial|failed → cancel = 409 PastPointOfNoReturn
entry:          pending → dispatched → adopted | failed
                pending → rejected              (invalid input / unassigned type; terminal)
                failed → dispatched             (operator retry; same key)
PONR:           the batch's first entry dispatch (dispatched_at stamped)
```

### Product-ordering lifecycle intake validation

**Pipeline position (question 8).** The delivered intake order is
**routing → catalog → agreement → transaction** (all-or-nothing, before any
write). The lifecycle validation inserts as **step 3 — routing → catalog →
lifecycle installed-base → agreement → transaction**: it runs only when the
order has ≥1 item with `action: modify | delete`, after catalog validation
(the item must first be a valid catalog reference) and **before any write**.
`add`/`noChange`-only orders skip it entirely — new-sale intake pays no extra
hop. It is orthogonal to the parallel retired-versions change (#28): that
change relaxes *catalog version* acceptance for `modify`/`delete` items; this
one validates the *installed-base reference* — both run, in this order.

**The client (`installed_base.py`, new module — mirrors `agreement.py`).**
`InstalledBaseClient.read_by_id(entry_id, inventory_type)`:
`GET {GALAXY_INVENTORY_SYNC_API_URL}/tmf-api/inventorySyncManagement/v5/
installedBase/{type}Inventory/{entry_id}` with the product-ordering M2M
bearer (the client id joins inventory-sync's `GALAXY_AUTH_AUDIENCE` — D12;
the audience model is the confirmed caller-client-in-callee-audience pattern,
board m-1252), `X-Correlation-Id`, no redirects, timeout
`GALAXY_INVENTORY_READ_TIMEOUT_S` (default **10 s** — the budget: the PO API
function is 30 s; one read per lifecycle item; a hanging read fails intake
cleanly, it never stalls). The response is validated with Pydantic v2 at the
boundary (a malformed entry → fail closed 503 — the `Agreement` T-15
precedent); the read is **by id only** — the entry's `href` is never fetched
(T-4 precedent).

**Per-item validation.** For each lifecycle item (sequential; the first
failure rejects the whole order — the delivered naming pattern):

1. The item carries no `installedBaseReference` → **400
   `InstalledBaseValidationFailed`** naming the item (no read needed — this
   is intake-boundary validation).
2. Read the entry by id. Map the result (the `agreement.py` D13 mapping
   table, adapted):
   - **200 + state `active`** (product `status` / service `state` / resource
     `usageState`) → validated;
   - **200 + another state** → **400** naming the item, the entry and its
     state (e.g. `terminated` — the spec scenario);
   - **404** → **400** naming the item + the unknown entry (the source gave
     a definitive verdict);
   - **400 from inventory-sync** (`NoSourceOfTruthAssigned`) → **503
     `InstalledBaseUnavailable`** (a platform configuration fault — fail
     closed, never the sender's fault; the message names the type);
   - **503 from inventory-sync / transport failure / any other non-2xx** →
     **503 `InstalledBaseUnavailable`** (transient);
   - error hygiene (threat-model-1 precedent): the 400/503 bodies name the
     item, the entry and the reason class only — never the target's response
     body or internal detail.
3. The whole order is rejected on the first failure — **no order is
   created**; the `Idempotency-Key` is **not consumed** (the delivered
   failed-command behavior): a re-submission with the same key returns the
   original 400 (the gateway replays it) or, after a 503, retries cleanly.

**Recording.** On acceptance, the validated reference is written in the **same
transaction** as the order: `product_order_item` typed columns
(`installed_base_entry_id`, `installed_base_inventory_type`,
`installed_base_source_system`, `installed_base_read_at` — Data model) and
the create event carries `installedBaseReference` on the item (inherited via
the OpenAPI `ProductOrder` schema ref — no asyncapi edit).

**Both entries, one idempotent handler (D5).** The validation step lives
inside the delivered `_accept` core, so the sync entry and the async consumer
run it identically. Consumer classification (the delivered
`domain.is_permanent`): a 400 `InstalledBaseValidationFailed` is **permanent**
(logged + acked — retrying cannot help; the async entry receives the original
rejection on a duplicate key); a 503 `InstalledBaseUnavailable` is
**transient** (batch-item failure → redelivery → DLQ after 5 — the delivered
error-classification layering). A retry with the same key after recovery
creates **exactly one** order (the gateway + `UNIQUE(external_id)` guards —
the spec scenario).

**OM-INV-04 — "new orders, never edits" (D6): no new mechanism.** The
delivered final-state guards enforce it: PATCH on a final-state order → 409;
revision (`supplements`) of a final-state order → 409; transitions out of a
final state → 409 (the TMF622 machine). The design obligation is the **test
pins** (Test design hooks): an amendment attempt on a completed order whose
item activated installed-base entry `ib-1` → TMF error, order and installed
base unchanged; the supported path — a **new** TMF622 order whose item
carries `action: modify` referencing `ib-1` — is accepted per the validation
above (and the original order stays untouched).

**Installed-base reads (the standalone surface) share this path.** An
authorized caller's read follows flow 1's downstream path (assignment
resolution → hub `invoke` with the read operation → source of truth) with the
400/503 behavior of the contract; product-ordering's intake read is just the
same read API over M2M. The **projection is never consulted** by any of these
paths (D3) — there is no code path from a read to `inventory_projection`.

### Handlers

No new durable functions and no alias changes — every handler below is a
**plain Lambda** on the delivered functions (one new consumer).

| Lambda | Trigger | New surface | Input → output | Domain service | Idempotency | Events emitted |
|---|---|---|---|---|---|---|
| `Galaxy-dev-InventorySync` (API router, delivered) | API Gateway HTTP API routes (the path-dispatching router gains the families `installedBase`, `adoptionBatch`, `adoptionEntry`) | **Read handlers** (`installed_base.py`): per type — collection + by-id. Auth (401) + Cedar `readInstalledBase` (403; VP error → 503, fail closed). Resolve the type's assignment (unassigned → 400 `NoSourceOfTruthAssigned`) → `HubSeam.invoke` (read operation; payload `{id}` or `{customerId?, siteId?, specificationId?, state?, offset, limit}`) → map: 200 (+ `sourceSystem`/`readAt` stamps + totals headers), 404 (by-id), 503 `SourceSystemUnavailable`. **No projection access.** | **Adoption handlers** (`adoption.py`): `createAdoptionBatch` (sync entry — `IdempotencyGateway` + Cedar `submitAdoptionBatch`), `cancelAdoptionBatch` / `retryAdoptionBatch` (Cedar `manageAdoptionBatch`, optional key), batch/entry reads (auth + Cedar `viewAdoptionBatch` — 403 without it, VP error → 503; threat-model SR-TM-1). | The accept/ops modules of the Adoption lifecycle section. | `Idempotency-Key` required on create; optional on cancel/retry; `UNIQUE(idempotency_key)` cross-entry guard. | `InventoryAdoptionStateChangeEvent` per committed transition (outbox → publish after commit). |
| `Galaxy-dev-InventorySyncAdoptionConsumer` **[new]** | SQS ESM on `galaxy-dev-inventory-adoption-intake` (+ DLQ, `maxReceiveCount` 5), batch size 10, `ReportBatchItemFailures` | The async adoption entry: `MessageBody` = the `AdoptionBatchCreate` JSON; `MessageAttributes` = `Idempotency-Key` (**required**; absent → permanent 400-class rejection) + `X-Correlation-Id`. | Runs the **same** accept module (`accept_async` equivalent — no gateway, no Cedar: the queue policy is the authorization boundary, AR-1); env drops only the JWT/Cedar/idempotency/callback-secret vars (the delivered TM-IS-04 consumer pattern). | The shared accept core. | As above. | As above (via the accept module). |
| `Galaxy-dev-InventorySync` callback receiver (delivered `POST /callbacks/inventory-sync`) | hub signed delivery | The adoption-entry lookup branch + the cancelled-batch divergence record (Adoption lifecycle section). HMAC verification unchanged. | `CallbackConfirmation` → `{applied, instructionId? \| adoptionEntryId?}`. | The shared guarded confirmation transition. | Confirmation-id idempotency (redelivery no-op). | Per-type state event with the batch reference (confirmation transaction). |
| `Galaxy-dev-InventorySync` sweeper (delivered, `rate(1 minute)`, plain function ARN) | EventBridge Scheduler | The adoption scans + rollup scan (Adoption lifecycle section). Same handler, second scan; per-item independent guarded transactions. | due page → reconcile outcomes. | The shared dispatch/confirmation/failure paths. | Same per-entry key on every re-dispatch. | As the transitions dictate. |
| `Galaxy-dev-ProductOrdering` router + consumer (delivered) | API Gateway + the delivered intake queue | The lifecycle intake validation step inside the delivered `_accept` core (previous section) + the `installed_base.py` client. | TMF622 create → validation → accept (or 400/503). | The validation module. | The delivered gateway + `UNIQUE(external_id)` (the key is not consumed on a failed command). | `ProductOrderCreateEvent` carrying the recorded `installedBaseReference`. |

**Correlation:** every handler propagates `X-Correlation-Id` (HTTP), the
message attribute (queue) and the sweeper's per-item `new_correlation_id()`
(delivered pattern); the adoption events' `correlationid` is the acting
action's correlation id.

### Integration (hub registry seeding + mappings)

**Connector type:** unchanged — the delivered `rest-sync` transport through
the hub's `/invoke` seam (ADR-0016); reads are `completion: sync`, and the
adoption create rides the delivered apply operation shape — **per type**
(D2 ruling below) — with the registry entry's existing callback/poll
configuration for the confirmation leg. **No new `hub_caller` row** —
inventory-sync's existing caller row covers the new operations on the same
registry entries (D12).

**D2 ruling (board m-2474) — per-type apply operations, not body-`@type`
sniffing.** The adoption dispatch (and the delivered instruction dispatch,
which has the same latent shape) must **not** route every entry through the
single product-path operation `applyInventoryUpdate`: the simulator keys the
inventory type off the URL (its three TMF637/638/639 collection routes,
declared in `contracts/openapi/simulators/inventory.yaml`), so a service or
resource body posted to the product path 400s (`InvalidInput`). Ruling: the
registry declares **three apply operations, one per inventory type** —
`applyInventoryUpdate` (product, `POST
/tmf-api/productInventory/v4/product`, the delivered operation, preserved
verbatim), plus `applyServiceInventoryUpdate` (`POST
/tmf-api/serviceInventory/v4/service`) and `applyResourceInventoryUpdate`
(`POST /tmf-api/resourceInventoryManagement/v4/resource`) — each with the
delivered operation's shape (`transport: rest`, `completion: sync`,
`externalRefPath: $.id`), and inventory-sync selects the operation by the
row's `inventory_type` on **every** hub-seam call: instruction dispatch
(`dispatch.py::dispatch_update`), adoption dispatch
(`adoption.py::dispatch_adoption_entry`), and both sweeper `poll_status`
calls (the poll path resolves the operation by name — `poll.py` — so a
product-name poll for a service entry would return `unknown-operation`).
Rationale: (1) the simulator is already correct and vendor-like — a real
TMF637 endpoint never accepts a Service body, so option (a) (sniff the body
`@type` on one path) would make the simulator un-vendor-like, break its own
OpenAPI contract and its tests, for zero platform gain; (2) the hub's invoke
contract already supports multiple named operations per registry entry —
this change's six read operations use exactly that pattern, and the registry
is configuration (live onboarding re-declares per-type operations anyway —
a live system has three paths); (3) zero simulator changes — the blast
radius is the registry seed data + inventory-sync's operation selection;
(4) consistency — the read surface is already per-type; apply must not be
the one type-agnostic surface. The product operation name is **not**
renamed (the delivered shape is preserved; the live dev registry entry keeps
it; the register script's merge-PATCH appends the two new operations
idempotently).

**Registry seeding (question 7 — a registry DATA change on the inventory
system entries, no code; delivered seeding mechanism extended).** The
`inventory-simulator` registry entry (the one the assignment seed points at)
gains six declared read operations alongside the delivered apply operations
(`applyInventoryUpdate` for product — preserved verbatim — plus
`applyServiceInventoryUpdate` and `applyResourceInventoryUpdate` from the D2
ruling above, the register script's merge-PATCH appending the two new ones
idempotently):

| Operation | method + path | substitution | payload fields |
|---|---|---|---|
| `getProductInventoryById` | `GET /tmf-api/productInventory/v4/product/{id}` | `pathParams: {id: id}` (ADR-0018) | `{id}` |
| `listProductInventory` | `GET /tmf-api/productInventory/v4/product` | `queryParams: {customerId: customerId, siteId: siteId, specificationId: specificationId, state: state, offset: offset, limit: limit}` (ADR-0025) | `{customerId?, siteId?, specificationId?, state?, offset, limit}` |
| `getServiceInventoryById` / `listServiceInventory` | the TMF638 v4 equivalents | same pattern | same pattern |
| `getResourceInventoryById` / `listResourceInventory` | the TMF639 v4 equivalents (`/tmf-api/resourceInventoryManagement/v4/resource`) | same pattern | same pattern |

All six: `transport: rest`, `completion: sync`, **no request/response
mappings** (identity — the sources of truth are TMF-conformant by
assumption; the seam sends the payload fields as query parameters and returns
the target's body verbatim as `data`), `externalRefPath` unset (sync reads
have no external ref). `offset`/`limit` are always present in the invoke
payload (defaults 0/50) so paging is always expressed; filters are omitted
when the caller did not filter (the ADR-0025 omission rule). **"Present and
non-empty" treats the integer `0` as present** — `offset=0` is appended (the
first page; the falsy-zero trap, SR-TM-2 — pinned by unit test); only
missing/`null`/empty-string fields are omitted. Declared `queryParams` names
match `^[A-Za-z0-9._-]{1,64}$` (save-time 400 otherwise). The same
operations are declared on any **future live inventory registry entry** — the
`queryParams` names are per registry entry: onboarding a live TMF-conformant
system re-declares them (e.g. an attribute-filter name like
`productSpecification.id`) through the onboarding wizard — configuration
only, no deploy (AGENTS.md §2.3; the spec delta's scenario pins the
simulator-era names).

**Outbound adoption body:** the delivered `build_{product,service,resource}_
body` shape, with the order-reference stamps replaced by the adoption stamps:
`galaxyCustomerId` (the entry's customer) + `galaxyAdoptionBatchId` (the
batch) instead of `galaxyOrderId`/`galaxyOrderItemRef`/`galaxyAdoption...`;
`inventoryItemId` present → the body carries the item `id` (the delivered
create-or-update surface adopts/updates it); `startDate`/`endDate` (or the
resource operating dates) = the dispatch time; `state`/`status` `active`.
The hub mapping for these systems is identity (unchanged).

**Simulator scenarios needed for tests and demos (D14):** read behavior
rides the **existing** scenario control (`PUT /_sim/inventory/scenario`):
`happy-path` (reads serve the held items), `reject` (reads answer a TMF-shaped
409 — the spec's read-failure scenario), `timeout` (reads do not respond
within the read timeout — the platform's 503 path); `late-confirm` serves
reads normally. Seeding for the migration demo and the contract tests:
`POST /_sim/inventory/seed` (admin) with the demo estate (e.g. `cust-1`/
`site-1` active entries + one `terminated` entry for the 400-state scenario;
the 50-entry migration batch is seeded or submitted as an adoption batch —
both paths are demo data). Reset clears seeded state (delivered semantics).

**The simulator→live swap** stays a registry-entry flip (`baseUrl` + auth):
the read operations' paths are the published TMF637/638/639 v4 shapes the
simulator carries verbatim, so a live conformant system needs only its own
`queryParams` declaration (above) — no platform change.

### Simulator read surface

Delivered ADR-0008 shape, additive (D14) — same stack, same API Gateway,
same admin-protected control API.

- **Routes:** `GET` on the three inventory collections (filters `customerId`,
  `siteId`, `specificationId`, `state` — all optional/combinable; `offset`/
  `limit` + totals headers; `X-Api-Key` auth like every inventory endpoint)
  and the delivered `GET /{id}` by-id reads. Reads are **side-effect-free and
  idempotent** (repeated reads identical, state unchanged — the spec
  scenario).
- **Filter semantics:** `customerId` matches the held item's customer
  reference — the `galaxyCustomerId` characteristic (stamped at apply by the
  adoption/instruction create) or a seeded entry's `customerId`; `siteId`
  matches the item's `place` id; `specificationId` matches the type's
  specification ref `id`; `state` matches `status` (product) / `state`
  (service) / `usageState` (resource).
- **Seeding:** `POST /_sim/inventory/seed` (admin `cognitoBearer`): 1–500
  entries `{inventoryType, customerId, siteId?, id?, item}`; merge-by-id
  (an existing `id` replaces); absent `id` → deterministic id from
  `(seed, inventoryType, customerId, siteId, position)`; seeded entries join
  the filterable collections + by-id reads immediately; **reset clears them**
  (restores the delivered default seed only).
- **Read scenarios:** the existing scenario enum governs read behavior
  (`happy-path`/`reject`/`timeout`; `late-confirm` serves reads normally) —
  no new control surface, no new secret.
- **Write-surface confirmation (question 9):** the delivered apply surface is
  idempotent on `Idempotency-Key` with deterministic item ids derived from
  `(seed, inventoryType, orderId, orderItemId, siteId)` and keyed on the
  order item reference. Adoption creates carry **no order item** — the minimal
  additive write note: the id derivation and the item index accept the
  **batch reference** (`galaxyAdoptionBatchId` characteristic + `entryIndex`)
  as the keying tuple for adoption creates — `(seed, inventoryType,
  batchRef, entryIndex, siteId)` — and the apply path extracts
  `galaxyCustomerId` from the characteristics into the held item's customer
  index. Both are simulator-internal (no platform contract changes beyond the
  declared read surface); the same idempotency semantics hold (a duplicate
  per-entry key applies nothing, returns the original result).
- **Adopted entries are readable:** the held item is the applied TMF body
  (characteristics included — `galaxyAdoptionBatchId` rides it), so the
  installed-base read returns adopted entries with their adoption reference
  (the spec scenario), and a failed/rejected entry is never held as adopted
  (no apply ever ran for it).
- **No events** (delivered posture — the simulator publishes nothing;
  confirmations ride the response/callback only).

### MCP and agents

**No new agent and no new tool definitions (question 10 — confirmed).** The
seam is contract-driven: the inventory-sync and product-ordering OpenAPI
contracts — now carrying the installed-base reads, the `adoptionBatch`
family and the `installedBaseReference` on order items — are exposed as MCP
tools through **AgentCore Gateway** by the delivered exposure pipeline, which
reads the component contracts; the new operations join the inventory-sync /
product-ordering tool surfaces automatically. The contracts are kept strictly
TMF630-style conformant (Galaxy extensions clearly marked, `@type` strict) so
the tool names and schemas stay stable for the future inventory agent
(change 12) and `galaxy-copilot` routing — no tooling work in this change.
The agents' authorization follows the same fail-closed Cedar model (the
agents act only through these tools; `readInstalledBase` gates the read tools
exactly as it gates human callers). No eval-set changes (no new agent).

### Security and IAM

**Trust boundaries** (the HLD's list, refined to code level): the new edge
product-ordering → inventory-sync is an **M2M HTTPS call** (pinned client id
in the audience); the adoption async channel is the new
`galaxy-dev-inventory-adoption-intake` queue — **IAM-only**, the queue policy
grants `sqs:SendMessage` **only** to the submitters' execution roles via
scoped cross-stack grants (the delivered AR-1/T-18 pattern; messages carry no
caller token, so the queue is the authorization boundary for the async entry
— the consumer runs no Cedar, exactly as delivered); everything else
(reused): handler-side JWT (401s keep the TMF `Error` body), hub `/invoke`
(`hub_caller`-gated M2M), DSQL via IAM auth tokens (no VPC), the signed
callback receiver (HMAC + replay window), the hub publish boundary (dedicated
publisher identity bound to `sourceComponent == "inventory-sync"`).

**Cedar (question 6 — the HLD's three actions **plus a fourth added at LLD
per threat-model SR-TM-1 (m-1665)**: `viewAdoptionBatch`; this section
supersedes the HLD's "three" count — the HLD section is architect-owned and
its delta-requirement wording ("three") is satisfied by the first three, the
fourth is an LLD-stage addition closing the adoption-reads IDOR-class gap).
Delivered seeding pattern.** Registered in the identity stack's schema
(`GalaxyIdentity::Action`, reference-only — validation stays off, the
delivered posture) and seeded as policies in this change's inventory-sync
stack (CDK-interpolated client ids, never literals).

**Role-name convention (board m-2315, factory arbitration m-2317):** the
Cedar `roles` attribute is the **verbatim `cognito:groups` claim** — no
normalization anywhere in the stack — and the delivered Cognito groups are
camelCase: `orderOperations`, `integrationEngineer`, `admin`. Every Cedar
policy text in this design (and the seeded policies) uses those exact
names. The hyphenated `order-operations` / `integration` spellings that
appeared in earlier drafts match **no group** and fail closed (deny) for
the intended personas — they must never reappear in Cedar policy text.
Prose in this document that names a role uses the camelCase group name;
a platform-hygiene pass will rename the remaining hyphenated usages in the
delivered stacks (reference-data `manageReferenceData`,
`inventorySubmitUpdate`, billing-bridge `billingSubmitInstruction` /
`billingManageInstruction`) plus their design docs before those changes
deploy — out of this change's scope.

| Action | appliesTo | Policies (seeded) |
|---|---|---|
| `readInstalledBase` | `['User', 'Client']` / resource type `InstalledBase` | `name/inventoryReadInstalledBase`: `permit(principal, action == GalaxyIdentity::Action::"readInstalledBase", resource) when { (principal is User && (principal.roles.contains("orderOperations") || principal.roles.contains("integrationEngineer") || principal.roles.contains("admin")) || principal == Client::"<productOrderingClientId>") };` — the **product-ordering M2M client is pinned** (the lifecycle-intake read must pass the 403 gate; D12). The outer parentheses are balanced (`(User with a role) OR (the pinned client)` — Cedar's `&&` binds tighter than `||`); the m-0015 balanced-parens guard requires it. Admin is additionally covered by the delivered `adminFullAccess` blanket permit; naming the roles documents intent. |
| `submitAdoptionBatch` | `['User', 'Client']` / `AdoptionBatch` | `name/inventorySubmitAdoptionBatch`: `orderOperations` role + **pinned system clients only if explicitly listed** (the publish-binding precedent — an unlisted system client is denied; the demo submitter is a user role). |
| `manageAdoptionBatch` | `['User']` / `AdoptionBatch` | `name/inventoryManageAdoptionBatch`: `orderOperations` (and admin via the blanket permit) — cancel/retry; **system clients deliberately excluded** (the `manageInventoryAssignment` precedent: a machine never drives fallout recovery). |
| `viewAdoptionBatch` **[SR-TM-1]** | `['User']` / resource types `AdoptionBatch`, `AdoptionEntry` | `name/inventoryViewAdoptionBatch`: `permit(principal, action == GalaxyIdentity::Action::"viewAdoptionBatch", resource) when { principal is User && (principal.roles.contains("orderOperations") || principal.roles.contains("integrationEngineer") || principal.roles.contains("admin")) };` — gates `GET /adoptionBatch(+/{id})` and `GET /adoptionEntry(+/{id})`. Batches/entries carry **cross-customer inventory payloads** (customer ids, site ids, full inventory bodies) and inventory-sync's audience is the shared PKCE web client serving both Studio and Project Portal — an auth-only read would let any pool user, **including `customerProjectManager`**, enumerate other customers' estates (§8.6 violation). This mirrors the delivered `viewOrchestrationData` precedent (m-1129/TM-ORCH-01: reads gated, **deliberately NOT granted to customerProjectManager**) and closes the asymmetry with `readInstalledBase` (the same data class, already gated). The pinned product-ordering M2M client is **not** granted (the lifecycle-intake reads go through `readInstalledBase`, not batch reads); system clients are excluded (`['User']` principal types — fail closed). |

Fail-closed semantics unchanged: explicit deny → 403 + audit; VP unavailable
→ 503 `PolicyServiceUnavailable`, never access. **Build-stage verification**
(the m-0015 lesson — moto cannot prove Cedar): the deploy smoke accepts
`orderOperations`, denies an unroled user (403), denies a system client on
`manageAdoptionBatch`, **denies `customerProjectManager` on `viewAdoptionBatch`
(403) while accepting `orderOperations` and `integrationEngineer` (SR-TM-1 — the PM
enumeration path is the pinned regression)**, denies the product-ordering M2M
client on `viewAdoptionBatch`, and **accepts the product-ordering M2M client
on `readInstalledBase`** (the new edge — pinned by test).

**Audience (D12).** inventory-sync's `GALAXY_AUTH_AUDIENCE` gains the
product-ordering M2M client id — the delivered per-caller-prop pattern
(`orchestrationM2mClientId`-style prop appended to the audience env; board
m-1252 confirmed this is the intended convention). The product-ordering side
needs no audience change (it is the caller; its own client id + secret are
delivered).

**Callback authentication:** unchanged — the hub's HMAC signature over
`"<X-Galaxy-Timestamp>.<raw body>"` with the receiver secret
(`galaxy/dev/inventory-sync/callback-hmac`), constant-time comparison, 5-minute
replay window; the timestamp convention is now pinned in the contract
(epoch seconds, ISO accepted — board m-1074/m-1075). The adoption confirmation
leg adds no new secret and no new authentication path.

**Least privilege per function (new/changed grants only):**

| Function | Grants |
|---|---|
| inventory-sync API (router) | + nothing new at the IAM level: the delivered DSQL role covers the new tables (same schema/role), the Cedar/JWKS/hub-seam/publish grants are unchanged; + the audience env addition. |
| adoption consumer **[new]** | The delivered consumer's grant set minus the JWT/Cedar/idempotency/callback-secret needs: DSQL read/write (schema role), `sqs:ReceiveMessage/DeleteMessage/...` on the new queue + DLQ, Secrets Manager `GetSecretValue` on the M2M client secret only (no callback secret — TM-IS-04), no `lambda:InvokeFunction` anywhere (no durable execution), no `events:PutEvents` (publishes via the boundary). |
| sweeper (extended) | No IAM change (the delivered DSQL + hub-seam grants cover the new tables/operations). |
| product-ordering API + consumer | No IAM change — the installed-base client is an outbound HTTPS call with the existing M2M secret + the new URL env (egress via the delivered pattern; no new AWS permission). |

**SSRF guard:** the fully-built query string is validated by the hub's SSRF
guard on the final URL (ADR-0025; host pinning unchanged) — inventory-sync
never builds an outbound URL itself (the fixed `GALAXY_HUB_URL` /
`GALAXY_INVENTORY_SYNC_API_URL` stack config only; no caller-supplied URL is
ever fetched — the T-8/T-4 precedents).

**Input validation:** closed Pydantic models at every boundary (adoption
create; installed-base references on order items; callback payloads validated
before any state change — delivered); `queryParams` values are caller-controlled
but confined to the registered host's query string (per-value URL encoding).
**The per-value length cap ADR-0025's accepted risk delegates to this LLD is
set here, at two layers (threat-model SR-TM-2 / m-1666 — the delivered
`pathParams` substitution applies no value limit, so "the same limits as path
parameters" bounds nothing; the cap must live at these boundaries):**

1. **Save time (the registry declaration):** a `queryParams` **name** must
   match `^[A-Za-z0-9._-]{1,64}$` (names enter the URL raw — trusted-config
   class, cheap to bound; a violation is a save-time 400 naming the operation)
   and the mapped payload **field name** must be non-empty (the delivered
   `pathParams` check).
2. **Runtime (the caller-supplied filter values):** every new filter/query
   parameter of the inventory-sync read/collection APIs carries
   `maxLength: 256` in the contract and a mirrored Pydantic constraint in the
   read handlers — an over-length value is a TMF `400 InvalidInput` **at the
   inventory-sync boundary** and never reaches the hub query string. (The
   enum-valued params — `state` on batches, `result`, `inventoryType` — are
   bounded by their enums.)

**Semantics pin (SR-TM-2):** the hub's "present and non-empty" rule treats
the **integer `0` as present** — `offset=0` is the first page and MUST be
appended (the falsy-zero trap); only missing, `null` or empty-string fields
are omitted. Pinned by unit test on the hub substitution and by the
inventory-sync handler tests (the invoke payload always carries
`offset`/`limit`). Logs carry redacted summaries + payload hashes (delivered);
nothing secret-bearing enters step results, event payloads or error bodies
(the 400/503 bodies name systems, entries and reasons only).

**Secrets:** no new Secrets Manager secret (adoption reuses the delivered M2M
client secret + callback-HMAC secret; the inventory-simulator api-key secret
is unchanged). No PII class change (the proposal assumption holds — entries
carry the TMF637/638/639 field set already flowing through the write path).

### Configuration

**Environment variables** (per function — the m-1254 lesson: every function
that performs a read or a hub call gets its own wiring; the deploy smoke
covers each, the m-1252 lesson: the audience wiring is verified live):

| Env var | Set on | Default | Purpose |
|---|---|---|---|
| `GALAXY_INVENTORY_SYNC_API_URL` **[new]** | product-ordering API + consumer | stack output | The inventory-sync HTTP API base URL for the lifecycle-intake read (absolute https URL; a missing value fails the validation with a clean 503 — the `GALAXY_HUB_URL` precedent). |
| `GALAXY_INVENTORY_READ_TIMEOUT_S` **[new]** | product-ordering API + consumer | `10` | The installed-base read client's timeout (sits below the 30 s API function budget; REV-IS-4 posture). |
| `GALAXY_AUTH_AUDIENCE` (additive) | inventory-sync API | web client + submitter client **+ product-ordering M2M client** | D12 — a per-caller prop appended in CDK, never a literal (m-1252 pattern). |
| `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES` **[new]** | inventory-sync API + adoption consumer | `200` | The batch-size ceiling (the contract pins the platform maximum; a deployment may lower it). |
| `GALAXY_INVENTORY_ADOPTION_CHUNK` **[new]** | inventory-sync API + adoption consumer + sweeper | `10` | The inline dispatch chunk size (sequential within an invocation). |
| `GALAXY_INVENTORY_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` (delivered) | inventory-sync API + adoption consumer + sweeper | 3 / 2 / 2.0 / 60 / 30 / 30 | The per-entry retry policy — **reused verbatim**, no new knobs. |
| `GALAXY_HUB_TIMEOUT_S` (delivered) | inventory-sync API + consumer + sweeper | `10` | The hub seam read timeout (per call). |
| `GALAXY_HUB_SEAM` / `GALAXY_HUB_URL` (delivered) | inventory-sync API + adoption consumer + sweeper | — | The hub seam wiring (the adoption consumer retains it — it dispatches on the queue path too). |
| `GALAXY_M2M_CLIENT_ID` + the M2M secret ARN (delivered) | inventory-sync API + adoption consumer | — | The hub/auth M2M identity (the consumer env drops only the JWT/Cedar/idempotency/callback-secret vars — TM-IS-04). |
| `GALAXY_HUB_PUBLISH_URL` (delivered) | inventory-sync API + adoption consumer | — | The publish boundary (failure absorbed; the outbox sweeper recovers). |

**SSM parameters:** none new. **Feature flags:** none — every route is
additive and the delivered behavior is untouched; there is no behavior to
toggle. **Stack outputs:** the adoption queue name/ARN (for the submitters'
scoped `sqs:SendMessage` grant) and the consumer's role ARN follow the
delivered intake-queue wiring. **Deploy order** (the HLD's, unchanged):
integration-hub (queryParams) → Identity (Cedar actions + audience) →
InventorySimulator (read surface) → InventorySync (tables, APIs, queue,
consumer, sweeper, registry seeding) → ProductOrdering (validation step).

### Error model

TMF `Error` schema throughout (`code` + `reason` required; `message` names
the offending field/item/entry/system — never a target's response body, never
internal detail — the agreement hygiene precedent).

**inventory-sync — installed-base reads:**

| Status | reason | When |
|---|---|---|
| 400 | `NoSourceOfTruthAssigned` | The type has no assigned source of truth (names the type; mirrors the delivered submission behavior). |
| 400 | `InvalidInput` | An unknown `fields=` attribute / malformed input. |
| 401 | `Unauthorized` family | Missing/expired/malformed/tampered token (delivered reasons). |
| 403 | `Forbidden` | The `readInstalledBase` Cedar decision is an explicit deny (audited). |
| 404 | `NotFound` | By-id read: the entry does not exist in the source of truth. |
| 503 | `SourceSystemUnavailable` | The source timed out / answered 5xx / is unreachable through the hub, or the read operation is misconfigured on the registry entry — **names the source system**; never a projection/empty substitute. |
| 503 | `PolicyServiceUnavailable` | VP unavailable (fail closed). |
| 500 | `InternalServerError` | Contained unexpected failure. |

**inventory-sync — adoption family:** 400 `InvalidInput` (structural payload
faults, names the field; the entry-count ceiling names the ceiling) /
`MissingIdempotencyKey` (create without the key); 401/403 (`submitAdoptionBatch`
/ `manageAdoptionBatch`); 404 `NotFound` (unknown batch/entry); 409
`PastPointOfNoReturn` (cancel after the first dispatch — names the dispatched
count) / `StateConflict` (cancel of a rolled-up batch; retry with no `failed`
entry); 503 `CommandInProgress` (concurrent duplicate) /
`PolicyServiceUnavailable` / `ServiceUnavailable` (OCC exhausted).

**product-ordering — lifecycle intake:** 400 `InstalledBaseValidationFailed`
(missing reference / unknown entry / non-active entry — names the item, the
entry and the state; **the whole order**, no order created, the original
rejection replays on a same-key re-submission); 503 `InstalledBaseUnavailable`
(installed-base read unavailable or misconfigured — names the source system
when known; nothing stored; the key is not consumed).

**Downstream → TMF mapping (the validation read; the D13 table adapted):**

| inventory-sync / transport outcome | product-ordering result | Classification |
|---|---|---|
| 200, entry `active` | accept (reference recorded) | — |
| 200, entry not `active` | 400 `InstalledBaseValidationFailed` (names the state) | permanent |
| 404 | 400 (names the unknown entry) | permanent |
| 400 `NoSourceOfTruthAssigned` | 503 `InstalledBaseUnavailable` (names the type) | transient class (config fault — fail closed; retry after assignment) |
| 503 / any other non-2xx / transport failure / malformed entry | 503 `InstalledBaseUnavailable` | transient |

**Async-entry classification (both components, delivered layering):** TMF
400/404/409-class errors are **permanent** (logged + acked — retrying cannot
help); 503 and unexpected failures are **transient** (batch-item failure →
SQS redelivery → DLQ after `maxReceiveCount` 5). Retry ownership stays
layered (AGENTS.md §2.4): durable-step retries do not exist here (no durable
execution); the **sweeper** owns entry re-dispatch; SQS owns event redelivery;
fallout tasks own exhausted entries. No layer retries another's failure.

### Test design hooks

**Simulator controls + seed data the tests need (question 12):**

- **Seed estate** (via `POST /_sim/inventory/seed`, deterministic seed): an
  `active` service entry for `cust-1`/`site-1` (`svc-seed-0001` — the
  lifecycle-accept target), a `terminated` entry for `cust-1`/`site-2`
  (`ib-2`-shaped — the 400-state scenario), active entries for `cust-2`/
  `site-7` (the adopted-entry read scenario); reset between tests (delivered
  semantics — seeded state clears).
- **Read scenarios** (via `PUT /_sim/inventory/scenario`): `happy-path`
  (filtered reads return the seeded entries with totals), `reject` (the read
  fails — the platform's 409/503 mapping), `timeout` (the read fails with the
  clean 503; retry after reset returns entries). The write scenarios
  (`reject`, `timeout`) drive the adoption entry-failure paths (the reject
  scenario's TMF 409 is the permanent-rejection classification; the timeout
  scenario drives the retryable path + same-key idempotency).
- **Demo estate:** the 50-entry migration batch (seeded or submitted as one
  adoption batch) + the `late-confirm` scenario for the poll-fallback demo.

**Test levels (the delivered strategy; no durable runner — no durable
execution):**

1. **Unit:** the accept module (structural 400s; per-entry content rejects;
   the unassigned-type entry reject; the duplicate-key original-result path);
   the rollup matrix (all-adopted → completed; mixed → partial; none-adopted
   → failed; still-in-progress → no-op; cancelled → no-op); the guarded entry
   transitions (every edge of the matrix test — the delivered
   `test_item_transition_matrix_full` pattern); the cancel/PONR guard table
   (accepted → cancel; dispatched → 409; rolled-up → 409; cancelled → no-op);
   the operator-retry guard (failed entries only; same key); the validation
   mapping table (every row of the downstream→TMF table); `classify_error`
   reuse (unchanged); **SR-TM-2 pins:** the hub substitution appends
   `offset=0` (integer zero is present — falsy-zero trap) and omits
   missing/null/`""` fields; a 257-character filter value is rejected 400 at
   the inventory-sync boundary (contract `maxLength: 256` mirrored in the
   Pydantic handler model).
2. **Contract:** Schemathesis against the new paths of all three component
   contracts + the simulator (the `@type`-strictness posture of m-1366 holds
   in the new schemas — no deviation paths needed); the asyncapi adoption
   messages lint-clean (done at the LLD).
3. **Integration (simulator-backed):** the full adoption flow (submit →
   dispatch → confirm → rollup → readable entries; no order/plan/instruction
   created — asserted by querying all three components); the invalid-entry →
   partial flow; the reject-scenario → failed + fallout → operator retry →
   adopted-once flow (same-key assertion at the simulator's idempotency
   records); resubmission on both entries → original result; cancel accepted
   vs dispatched batches; the cancel-vs-dispatch divergence record; the
   sweeper's re-dispatch + poll-confirmed paths (the sweeper is invoked
   directly with a due page); the installed-base reads (filters,
   paging/totals, assignment switch — re-point the assignment to a second
   registry entry and assert the new system serves; 400 unassigned; 503
   timeout scenario; retry after reset); the lifecycle intake (accept with
   the recorded reference retrievable; unknown entry → 400; terminated → 400;
   async duplicate of a rejected order → original rejection; timeout during
   intake → 503, no order, retry with the same key → exactly one order — the
   agreement-path test pattern); **OM-INV-04 pins:** amend a completed order
   whose item activated `ib-1` → TMF error, order + installed base unchanged;
   a new lifecycle order referencing `ib-1` → accepted, the original
   unchanged.
4. **Cedar (build-stage, the m-0015 lesson):** `orderOperations` accepted on
   the adoption commands; an unroled user denied 403; a system client denied
   on `manageAdoptionBatch`; **`customerProjectManager` denied 403 on
   `viewAdoptionBatch` while `orderOperations`/`integrationEngineer` are accepted (the
   SR-TM-1 regression pin — the PM enumeration path)**; the product-ordering
   M2M client denied on `viewAdoptionBatch` and on the adoption commands;
   **the product-ordering M2M client accepted on `readInstalledBase`** (the
   new edge); the audience wiring verified live (the m-1252 lesson — fakes
   never prove it).
5. **Deploy smoke (the HLD's list, unchanged)** + the per-function env
   wiring check (the m-1254 lesson — every function's upstream env asserted
   at smoke).

**Traceability:** every spec scenario of the four deltas maps to at least one
of the above (the test-report's matrix); the scenarios named in the spec
deltas (read returns live entries / assignment switch / unassigned 400 /
paging totals / 401 / 403 / 503 + retry / adopt-with-no-fulfillment /
invalid-entry partial / downstream-rejection fallout + retry / resubmission /
cancel pre- and post-dispatch / 401 / 403 / batch shape / state-filtered
collection / adopted visible / failed invisible / batch event / confirmed
entry event / async duplicate / invalid payload 400 — and the
product-ordering + hub + simulator deltas' scenarios) are the test names'
source of truth.