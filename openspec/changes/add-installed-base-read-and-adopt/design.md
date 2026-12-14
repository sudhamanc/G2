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
  /adoptionBatch/{id}/cancel` (order-operations): `accepted` → `cancelled`,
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
  just a token), `submitAdoptionBatch` (order-operations + integration
  roles; system clients only if pinned per the publish-binding pattern),
  `manageAdoptionBatch` (cancel/retry — order-operations). inventory-sync's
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
    OP->>FN: POST /adoptionBatch/{id}/retry (order-operations, Cedar)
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
  `submitAdoptionBatch` — order-operations + integration roles (system
  clients only if pinned per the publish-binding pattern);
  `manageAdoptionBatch` — cancel/retry (order-operations). Order commands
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

<!-- Owned by the technical-designer (LLD stage). Placeholder — see "For
detailed design" above for the questions this section must answer. -->