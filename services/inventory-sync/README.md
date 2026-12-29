# `services/inventory-sync` — the inventory-sync component (TMF637/638/639 inventory updates)

The Galaxy inventory-update lifecycle (change `add-inventory-sync`, change 3 of
the full-platform initiative): the platform **updates** the product, service and
resource inventory sources of truth but never owns them. An update instruction
(`inventoryUpdate`, a Galaxy-extension resource in TMF630 style) arrives from a
fulfillment step over **sync REST and the async SQS channel that share one
idempotent handler**, is dispatched to the source of truth assigned for that
inventory type as a TMF637/638/639 v4 resource body, and is tracked through
`accepted → sent → confirmed | failed | cancelled`. The **local projection**
changes only after the source of truth confirms, so order and project views can
answer inventory questions without querying external systems. This closes the
order-to-activate loop (order → fulfillment → inventory) that change 4
(billing-bridge) and the Project Portal acts (changes 19–23) build on.

Change `add-installed-base-read-and-adopt` extends the component with the
**installed-base read surface** (TMF630-style Galaxy-extension reads over the
assigned source of truth, never projection-served) and the **bulk adopt-existing
surface** (`adoptionBatch` / `adoptionEntry` — loads existing services into the
installed base as inventory-only work: no product order, service order,
orchestration plan or fulfillment instruction) — see
[Installed-base reads](#installed-base-reads-add-installed-base-read-and-adopt)
and
[Bulk adoption — the adoptionBatch family](#bulk-adoption--the-adoptionbatch-family-add-installed-base-read-and-adopt).

Contracts: [`contracts/openapi/inventory-sync.yaml`](../../contracts/openapi/inventory-sync.yaml)
1.1.0 (the API) and [`contracts/asyncapi/inventory-sync.yaml`](../../contracts/asyncapi/inventory-sync.yaml)
(the event types — four order-scoped + the batch-scoped adoption family). Spec
deltas:
[`specs/inventory-sync/spec.md`](../../openspec/changes/archive/2026-12-08-add-inventory-sync/specs/inventory-sync/spec.md)
(34 scenarios) and
[`specs/simulators/spec.md`](../../openspec/changes/archive/2026-12-08-add-inventory-sync/specs/simulators/spec.md)
(18 scenarios — the [inventory simulator](../../simulators/inventory/README.md));
[`add-installed-base-read-and-adopt` deltas](../../openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/inventory-sync/spec.md)
(reads + adoption). Designs:
[`openspec/changes/archive/2026-12-08-add-inventory-sync/design.md`](../../openspec/changes/archive/2026-12-08-add-inventory-sync/design.md)
and
[`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/design.md`](../../openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/design.md).

## Resources — the 26-operation API surface

Base path `/tmf-api/inventorySyncManagement/v5`, dispatched by the single
Lambda entry point `inventory_sync.router.handler` (an unknown route gets a
TMF-shaped 404). **Galaxy extensions** (not published TMF operations) are
marked; the callback receiver is internal, not a TMF operation.

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listInventoryUpdate` | `GET /inventoryUpdate` (`offset`/`limit`, `fields=`, filters `state`/`orderId`/`orderItemId`/`inventoryType`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | auth-only |
| `createInventoryUpdate` | `POST /inventoryUpdate` → `201` + `Location` (the sync entry; the async SQS entry runs the same accept module) | **required** | `submitInventoryUpdate` |
| `getInventoryUpdate` | `GET /inventoryUpdate/{id}` | n/a (read) | auth-only |
| `cancelInventoryUpdate` | `POST /inventoryUpdate/{id}/cancel` (**Galaxy extension**; PONR = dispatch) | optional | `submitInventoryUpdate` |
| `retryInventoryUpdate` | `POST /inventoryUpdate/{id}/retry` (**Galaxy extension**; operator retry from `failed`, same idempotency key) | optional | `submitInventoryUpdate` |
| `listInventoryProjection` | `GET /inventoryProjection` (filters `orderId`/`orderItemId`/`siteId`/`inventoryType`) | n/a (read) | auth-only |
| `getInventoryProjection` | `GET /inventoryProjection/{id}` | n/a (read) | auth-only |
| `listInventoryAssignment` | `GET /inventoryAssignment` (always all three types, assigned or the unassigned marker) | n/a (read) | auth-only |
| `getInventoryAssignment` | `GET /inventoryAssignment/{inventoryType}` | n/a (read) | auth-only |
| `replaceInventoryAssignment` | `PUT /inventoryAssignment/{inventoryType}` (**Galaxy extension**; closed body `{systemId}` only, full replace, idempotent) | optional | `manageInventoryAssignment` — **system clients deliberately excluded** |
| `listInventoryFallout` | `GET /inventoryFallout` (filters `state`/`orderId`/`orderItemId`/`systemId`) | n/a (read) | auth-only |
| `getInventoryFallout` | `GET /inventoryFallout/{id}` | n/a (read) | auth-only |
| `list{Product,Service,Resource}Inventory` | `GET /installedBase/{product\|service\|resource}Inventory` (**Galaxy extension** — installed-base reads; filters `customerId`/`siteId`/`specificationId`/`state`, all optional/combinable; `offset`/`limit` + `X-Total-Count`/`X-Result-Count`; `fields=` allow-list) | n/a (read) | `readInstalledBase` (fail-closed Cedar) |
| `get{Product,Service,Resource}InventoryById` | `GET /installedBase/{product\|service\|resource}Inventory/{id}` (**Galaxy extension** — read-by-id; 404 when the entry does not exist) | n/a (read) | `readInstalledBase` (fail-closed Cedar) |
| `createAdoptionBatch` | `POST /adoptionBatch` → `201` (closed payload; the sync entry; the async SQS entry runs the same accept module) | **required** | `submitAdoptionBatch` |
| `listAdoptionBatch` | `GET /adoptionBatch` (filter `state`) | n/a (read) | `viewAdoptionBatch` (fail-closed Cedar) |
| `getAdoptionBatch` | `GET /adoptionBatch/{id}` | n/a (read) | `viewAdoptionBatch` (fail-closed Cedar) |
| `cancelAdoptionBatch` | `POST /adoptionBatch/{id}/cancel` (**Galaxy extension**; pre-dispatch only — after the first dispatch → 409 `PastPointOfNoReturn`) | optional | `manageAdoptionBatch` |
| `retryAdoptionBatch` | `POST /adoptionBatch/{id}/retry` (**Galaxy extension**; operator retry of `failed` entries, same per-entry key) | optional | `manageAdoptionBatch` |
| `listAdoptionEntry` | `GET /adoptionEntry` (filters `batchId`/`result`/`inventoryType`) | n/a (read) | `viewAdoptionBatch` (fail-closed Cedar) |
| `getAdoptionEntry` | `GET /adoptionEntry/{id}` | n/a (read) | `viewAdoptionBatch` (fail-closed Cedar) |
| `inventorySyncCallback` | `POST /callbacks/inventory-sync` (**internal** — the hub's delivery target for connector completions; HMAC-authenticated, the only operation without the `cognitoBearer` scheme) | n/a | HMAC signature |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (a post-query projection allow-list — it never reaches the SQL text;
an unknown attribute → 400), the TMF `Error` schema on every failure, and
`X-Correlation-Id` (a substitution rule — a malformed value is replaced, never
rejected, so no `maxLength` is declared).

**Closed payloads** (threat-model T-5/T-6): the create payload is closed
(`additionalProperties: false`) against `{inventoryType, action, orderId,
orderItemId, siteId?, inventoryItemId?, inventory}` + the optional `@type` —
`state`, `id`, `href`, `attempts` or any other server-managed key → 400 naming
the key; an `inventory`/`inventoryType` mismatch → 400. The assignment PUT body
is closed against `{systemId}` only — any other key → 400.

## Domain model

- **State machine** (design › §3.1): `accepted → sent → confirmed | failed`,
  `accepted → cancelled` before dispatch, and the operator retry
  `failed → sent` (the one edge beyond the spec's forward machine — required by
  the fallout requirement; it re-enters the lifecycle with the **same
  idempotency key**). Every mutation is a guarded atomic update
  (`UPDATE … WHERE id = %s AND state = %s`); a lost race is a clean no-op
  (already in the target state) or 409.
- **PONR = dispatch** (design › §3.2): cancelling from `sent`/`confirmed`/
  `failed` → **409 `PastPointOfNoReturn`**, instruction unchanged, the update
  is never recalled; from `cancelled` → no-op 200. A cancellation that lands
  before dispatch makes **no call** to the source of truth. When the order is
  cancelled after confirmation, the submitter sends a **new** instruction with
  action `terminate` (its own idempotency key); on confirmation the projection
  moves to `terminated`.
- **Cancel-vs-dispatch race** (TM-IS-02): if a cancel wins the state guard
  while an inline dispatch is in flight and the source of truth **has** applied
  the update, the guarded confirmation finds `cancelled` and records the
  divergence — structured log + `InventorySyncDivergence` metric + fallout item
  `sot-applied-instruction-cancelled` naming the order item and system. No
  projection change, no state-change event, no-op 200 to the caller — never
  dropped silently.
- **Retry policy** (design › §3.3; env vars, Configuration below): `max_attempts`
  3 (total dispatch attempts with the instruction's key, including the inline
  one), jittered exponential backoff (initial 2 s, coefficient 2.0, ceiling
  60 s), `confirmation_timeout` 30 s (`sent_at → confirm_by`), `dispatch_grace`
  30 s (a fresh `accepted` instruction never attempted), sweeper cadence 60 s.
  `confirm_by` is the **single reconciliation deadline**: for `sent` the
  confirmation deadline, for `accepted` the next dispatch retry time.
- **Error classification** (design › §3.5): connection errors, read timeouts,
  HTTP 429, 5xx and hub-unavailable are **retryable** (bounded retries with the
  same key); HTTP 4xx — including the simulator's reject-scenario TMF 409 — are
  **permanent** (policy exhausted at attempt 1 → `failed` + fallout).
- **Outbound bodies** (design › §3.4, the identity mapping): TMF637 v4
  `Product` (`status` active/terminated, `productOrderItem[]`, `place[]`),
  TMF638 v4 `Service` (`state`, `serviceOrderItem[]`, `place[]`) and TMF639 v4
  `Resource` (activation: `administrativeState: unlocked` / `operationalState:
  enable` / `usageState: active` / `startOperatingDate`; termination: `shutdown`
  / `disable` / `idle` / `endOperatingDate`). The order item rides the
  `galaxyOrderItemRef` `resourceCharacteristic` (TMF637/638 v4 publish no order
  field — the m-0330-confirmed deviation). The submitter never needs the TMF
  inventory shapes: inventory-sync builds them from the instruction.
- **Projection** (`inventoryProjection`, grain: order item × inventory type ×
  site): updated **only after** confirmation, in the same transaction — the
  last confirmed state (`pending` before the first confirmation, then `active`
  or `terminated`), the confirmation timestamp, and the in-flight update while
  one is pending. A failed, cancelled or unconfirmed update never changes the
  confirmed state. The `''` site sentinel (non-site-scoped updates) is surfaced
  as `siteId: null`.
- **Assignment** (`inventoryAssignment`): one entry per inventory type naming
  the registered integration-hub **system id** (never a URL or credential —
  validity is enforced at dispatch by the hub; an unknown id fails the
  instruction into fallout, not the PUT). Resolution happens **at submission**:
  an unassigned type → **400 `NoSourceOfTruthAssigned`** naming the type, **no
  instruction created**; the resolved `system_id` is stamped on the instruction
  (a later switch does not redirect an in-flight instruction). The deploy seeds
  product/service → the inventory simulator's registry entry, resource → NULL.
- **Fallout** (`inventoryFallout`): recorded when the retry policy is
  exhausted or a permanent rejection lands — naming the order item, the target
  system and the reason; the projection stays at the previous state. An
  authorized operator retries the failed update (`POST /{id}/retry`, attempts
  reset, same inline dispatch path); on confirmation the open fallout item is
  resolved in the confirmation transaction.

## Dual-entry idempotency model (design › §3.2, §6)

One accept module (`accept.py`) serves both entries; a duplicate on either
entry never creates a second instruction:

- **Sync entry** — wrapped in the delivered `IdempotencyGateway`
  (principal-scoped `Idempotency-Key` on the shared `galaxy-idempotency`
  table): a repeated key replays the original result; a **failed** command does
  not consume its key.
- **Async entry** — the SQS consumer skips the gateway (no caller principal on
  the channel; the queue's IAM policy is the authorization boundary — AR-1) and
  relies on the **global `UNIQUE(idempotency_key)`** constraint: the
  `Idempotency-Key` message attribute is **required** and authoritative (absent
  → permanent 400-class rejection, logged + acked; attribute/body mismatch →
  400), so every accepted async instruction carries the key and a redelivered
  message always resolves to the original.
- **Cross-entry** — a sync submission and an async message carrying the same
  key converge on exactly one instruction: the loser of the insert race gets a
  `UniqueViolation` (non-retryable by design), loads the original and returns
  the original 201-shaped result.

The accept transaction is one DSQL transaction: instruction `accepted` +
projection `pending` with the in-flight ref + `OutboxWriter(
InventoryUpdateStateChangeEvent)`. The **inline dispatch** runs after commit in
the same invocation (bounded by the hub-seam read timeout, never gates the
`201`): `completed` → guarded `accepted → confirmed` (two outbox rows);
`accepted` → `sent`; failed-retryable → stay `accepted` with backoff (the
sweeper re-dispatches); failed-permanent → `failed` + fallout.

Async error classification: permanent TMF errors (400/401/403/404/409-class)
are logged + acked; transient failures (503 policy/OCC, unexpected) are
reported as batch item failures (`ReportBatchItemFailures`, batch size 10) →
SQS redelivery → DLQ after `maxReceiveCount` 5, where the change-19 Studio
redrive picks them up.

## The integration-hub seam (design › §4, D5)

`hub_adapter.py` is the **only** code that touches the hub, exposing a
`HubSeam` protocol with two implementations:

- `invoke(system_id, operation, payload, idempotency_key, correlation_id)` →
  `ConnectorResult{status: completed|accepted|failed, external_ref, data,
  error}` — `operation` is the registry entry's **per-type** apply operation
  id, selected by the row's `inventory_type` (D2 ruling, board m-2474:
  `applyInventoryUpdate` / `applyServiceInventoryUpdate` /
  `applyResourceInventoryUpdate` — the simulator keys the inventory type off
  the URL). The hub applies the registry entry's timeout, retry policy,
  rate limit and SSRF guard and forwards the caller's idempotency key, so the
  source of truth applies exactly once. **No caller-supplied URL is ever
  fetched** (T-8).
- `poll_status(system_id, operation, external_ref, correlation_id)` →
  `PollResult{status: confirmed|pending|failed, data, confirmed_at}` — the
  sweeper's polling fallback (the external reference **is** the inventory item
  id).
- The signed callback receiver (`callback.py`): `POST /callbacks/inventory-sync`
  verifies `X-Galaxy-Signature` = HMAC-SHA256 over
  `"<X-Galaxy-Timestamp>.<raw body>"` with the **receiver** secret, 5-minute
  replay window, constant-time comparison (`hmac.compare_digest`);
  missing/malformed/mismatched/expired → 401 `InvalidSignature` (logged with
  its correlation id, no state change); unknown `externalRef` → 404;
  redelivery → no-op 200 (confirmation processing is idempotent on the
  `confirmationId`).

**Split callback-secret topology** (TM-IS-01): the receiver secret
`galaxy/dev/inventory-sync/callback-hmac` is held **only** by the hub/stub
(which signs) and the inventory-sync API function (which verifies) — the
simulator and any live source of truth never hold it. A source of truth signs
its callback **to the hub's receiver** with the registry entry's callback
secret in the hub-managed namespace
`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`.

**Stub retirement plan:** `TestScopedHubStub` (test-scoped, never deployed)
plays the hub role in-process against the simulator's HTTP API until skeleton
change 7 delivers the real hub. When change 7 lands, the stub is deleted and
`HttpHubSeam` is wired by setting `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL` —
the adapter module is the only code that changes. **Forward obligation:**
change 7's hub must **adopt, not duplicate**, the registry-namespace callback
secret this change's simulator stack created.

## Reconciliation sweeper (design › §7, ADR-0012 — no durable executions)

`sweeper.py` is a **plain Lambda** on an EventBridge Scheduler rule
(`rate(1 minute)`, `sweeper_interval`), invoked by its function ARN directly —
no alias (the `live` alias is a durable-functions convention; this component
deliberately runs **no durable executions**). Each run scans one bounded page
`WHERE state IN ('accepted','sent') AND confirm_by < now() ORDER BY confirm_by`
and processes each instruction in an independent guarded transaction:

- **`sent` past `confirm_by`:** **poll first** (`poll_status` by `external_ref`;
  confirmed → the shared guarded confirmation path — applied exactly once even
  if the callback also arrives), else re-dispatch with the **same idempotency
  key** while `attempts < max_attempts`, else guarded `sent → failed` + fallout
  + event.
- **`accepted` past `confirm_by`:** re-dispatch with the same key (the same
  outcome transitions as the inline dispatch), or `accepted → failed` + fallout
  when exhausted.

No locks — the sweeper relies on the state guard (a lost race, e.g. a callback
confirming while the sweeper polls, is a clean no-op or 409, never a double
projection change or double event). No jeopardy/rollover: the lifecycle is
minutes-scale (ADR-0012); the 1-year durable rollover guard is a plan-item
concern and is deliberately absent here.

**Adoption extension** (`add-installed-base-read-and-adopt`): the **same
handler** runs a second scan after the instruction scan — no second scheduled
Lambda, one Scheduler rule. It scans due adoption entries (batch `inProgress` ∧
entry `pending`/`dispatched` ∧ `confirm_by < now()`, bounded page of 50 ordered
by `confirm_by`): `dispatched` past the deadline **polls first** (confirmed →
the shared guarded confirmation), else re-dispatches with the **same per-entry
key** while attempts remain, else `failed` + fallout + rollup; `pending` past
the deadline dispatches with the same key or fails + fallout. A final **rollup
scan** gives `inProgress` batches whose entries are all resolved their guarded
rollup state + event. The due-entry scan filters on the batch state
(`inProgress` only) — a cancelled batch's entries never starve live batches.

## Installed-base reads (add-installed-base-read-and-adopt)

The platform's live view of what is **already running** in the customer's
systems of record — TMF637/638/639 collections over the **assigned** source of
truth, one resource per inventory type
(`GET /installedBase/{product|service|resource}Inventory` + `/{id}`).

- **Live, never projection-served.** Every read resolves the type's assignment
  **per call** (an assignment switch redirects subsequent reads — no call to
  the previous system) and invokes the assigned registry entry through the
  `HubSeam`: by-id via the `get{Type}InventoryById` operation
  (`pathParams`, ADR-0018), collections via `list{Type}Inventory`
  (`queryParams`, ADR-0025). **No code path from any read to
  `inventory_projection`** (grep-pinned by a unit test).
- **Stamps and totals.** Every returned entry carries the Galaxy extensions
  `sourceSystem` (the registry entry id) and `readAt`; collections page with
  `offset`/`limit` (defaults 0/50, always sent) and `X-Total-Count`/
  `X-Result-Count` headers; `fields=` uses the post-query allow-list.
- **Failure behavior (no fallback).** Unassigned type → `400
  NoSourceOfTruthAssigned` naming the type. Source timeout / 5xx / unreachable /
  misconfigured read operation → `503 SourceSystemUnavailable` **naming the
  source system** — never a projection-derived or empty substitute. Retry after
  recovery returns current entries (nothing is cached).
- **Authorization.** JWT (401 keeps the TMF `Error` body) **and** the fail-closed
  Cedar action `readInstalledBase` (deny → 403 + audit; VP error → 503
  `PolicyServiceUnavailable`, never access). Granted to the `orderOperations`,
  `integrationEngineer` and `admin` roles **and pinned to the product-ordering
  M2M client** (the lifecycle-intake read — the only system client on this
  action). These are the only permission-gated reads on this API.
- **Boundary hygiene.** Every filter/query parameter carries `maxLength: 256`
  mirrored in the Pydantic handler models — an over-length value is a TMF
  `400 InvalidInput` **at this boundary** and never reaches the hub query
  string (SR-TM-2). Read-by-id reuses the hub's path-encoding verbatim (a
  crafted id cannot escape the path segment, TM-13).

## Bulk adoption — the adoptionBatch family (add-installed-base-read-and-adopt)

Bringing an enterprise's **pre-existing services** under management (migrations,
platform transitions): a bulk load that creates **inventory only** — no product
order, service order, orchestration plan or fulfillment instruction is created
anywhere on the path (asserted by querying all three components in the dev
integration suite).

- **Resource shape** (TMF630 style): `adoptionBatch` — state
  `accepted → inProgress → completed | partial | failed`, or `cancelled` before
  dispatch; denormalized rollup counts (`entryCount`, `adoptedCount`,
  `rejectedCount`, `failedCount`) and the `dispatchedAt` **PONR stamp**.
  `adoptionEntry` — child records with result
  `pending → dispatched → adopted | failed`, plus terminal `rejected` (invalid
  input or unassigned type — never dispatched). Per-entry idempotency key
  `<batchId>#e<index>`, stable across resubmission, sweeper re-dispatch and
  operator retry — the source of truth applies each entry exactly once.
- **Accept** (`adoption.py`, mirrors the delivered `accept.py`): closed-payload
  validation — **structural** faults (missing batch field, entry missing
  `inventoryType`/`customerId`/`inventory`, entry count above
  `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES` (default 200), keys outside the closed
  allow-list) reject the **whole request** 400 naming the field, no batch;
  **per-entry content** faults (missing field inside `inventory`, `@type`
  mismatching `inventoryType`) resolve as that entry's `rejected` result with
  the reason — the batch continues (partial-success semantics). Per-entry
  assignment resolution at accept time (unassigned type → entry `rejected`
  naming the type). One DSQL transaction: batch `accepted` + entries + counts +
  outbox row; `UNIQUE(idempotency_key)` violation → the **original 201-shaped
  result** (no second batch, no second event). Post-accept rollup: every entry
  `rejected` → batch `failed` (no dispatch, no source-of-truth call); otherwise
  `accepted → inProgress` — the dispatch gate.
- **Dual entry, one idempotent handler** (delivered pattern): sync
  `POST /adoptionBatch` with `Idempotency-Key` (**required** — 400
  `MissingIdempotencyKey` without) + the async channel: the dedicated
  `galaxy-dev-inventory-adoption-intake` SQS queue + DLQ (`maxReceiveCount` 5),
  consumer Lambda running the **same** accept module (no gateway, no Cedar — the
  queue's IAM policy is the authorization boundary; the `Idempotency-Key`
  message attribute is required). A duplicate on either entry — even from a
  different principal — returns the original result.
- **Dispatch** (inline chunked loop, then the sweeper): after `inProgress`, the
  same invocation dispatches entries in chunks of `GALAXY_INVENTORY_ADOPTION_CHUNK`
  (default 10), sequential within the invocation, stopping below the hub-timeout
  budget — undispatched entries stay `pending` for the sweeper. Each entry rides
  the delivered per-type apply operation/payload shape (D2 ruling, board
  m-2474 — selected by the entry's `inventory_type`) with the adoption
  stamps (`galaxyCustomerId` + `galaxyAdoptionBatchId` replacing the order
  references). Outcomes: `completed` → guarded `pending → dispatched → adopted`
  in one transaction + projection row (adoption grain, `active`) + per-type
  state event **with the batch reference** + rollup; `accepted` (external ref) →
  `dispatched` + `confirm_by` + the batch `dispatchedAt` **PONR stamp** (first
  time only); retryable failure → attempts + 1, jittered backoff (the delivered
  policy reused verbatim: 2 s / 2.0 / 60 s / max 3 attempts — no new knobs), the
  sweeper re-dispatches with the same key; permanent failure (4xx incl. the
  simulator's reject TMF 409) → `failed` + **fallout item** (entry, batch,
  system, reason — `last_error` never the target's body) + rollup.
- **Confirmation paths** converge on one guarded transition: the sync response;
  the signed-callback adoption branch (the external ref is looked up in
  `inventory_update` **first**, then `adoption_entry`; confirmation-id
  idempotency — a redelivery is a no-op; a confirmation landing on a
  **cancelled** batch takes the divergence record — log + metric + fallout item,
  never applied, never dropped); the sweeper's poll fallback.
- **Cancel** (`manageAdoptionBatch`): `accepted → cancelled` (+ `cancelledAt` +
  event), **no call to any source of truth**, entries untouched; already
  `cancelled` → no-op 200; any other state → `409 PastPointOfNoReturn` naming
  the dispatched/adopted entry count — dispatched entries are **not** recalled,
  the batch runs to its rollup state. The cancel-vs-dispatch race is handled by
  the guarded transition + the per-chunk batch-state re-check.
- **Operator retry** (`manageAdoptionBatch`): valid only when the batch has ≥ 1
  `failed` entry (else `409 StateConflict` — `rejected` entries are terminal and
  not retryable). Each `failed` entry re-enters dispatch with the **same
  per-entry key**, the batch re-enters `inProgress` (guarded + event), and on
  confirmation the fallout item resolves (same transaction) and the rollup
  re-evaluates (`partial → completed` when the last failed entry adopts).
- **Guarded rollup** (the batch state's only writer besides the
  accept/cancel/retry guards): one OCC-safe transaction recomputes the counts
  from **fresh** entry states — all adopted → `completed`; mixed → `partial`;
  none-adopted → `failed`; still in progress → no-op; cancelled/rolled-up →
  no-op. Guarded `UPDATE … WHERE id AND state`; the outbox row commits in the
  same transaction; bounded jittered OCC retry recomputes on retry — a lost race
  is a clean no-op or 409, never a double projection write or double event.
- **No durable execution** (extends ADR-0012): plain Lambdas + the reconciliation
  sweeper; the state lives entirely in DSQL, so a batch may sit open for months
  (the migration use case) with no rollover machinery — the 1-year bound is void
  by construction.
- **Authorization** (fail-closed Cedar): `submitAdoptionBatch` (create —
  `orderOperations` + `integrationEngineer` roles; unlisted system clients
  denied), `manageAdoptionBatch` (cancel/retry — `orderOperations`; **system
  clients deliberately excluded** — a machine never drives fallout recovery),
  `viewAdoptionBatch` (all four batch/entry reads — `orderOperations`,
  `integrationEngineer`, `admin` **only**; `customerProjectManager` and system
  clients excluded: batches carry cross-customer inventory payloads and the
  audience is the shared PKCE pool — SR-TM-1, the `viewOrchestrationData`
  precedent).

## Events

Four **order-scoped** event types (CloudEvents 1.0, contract
`contracts/asyncapi/inventory-sync.yaml`):

| Event | `subject` | Written when |
|---|---|---|
| `galaxy.inventory-sync.InventoryUpdateStateChangeEvent` | instruction id | every committed instruction transition (accepted, sent, confirmed, failed, cancelled) — including the initial `accepted` |
| `galaxy.inventory-sync.ProductStateChangeEvent` | projection entry id | the confirmation transaction (product) |
| `galaxy.inventory-sync.ServiceStateChangeEvent` | projection entry id | the confirmation transaction (service) |
| `galaxy.inventory-sync.ResourceStateChangeEvent` | projection entry id | the confirmation transaction (resource) |

Envelope invariants (enforced at the hub boundary, ADR-0001): `orderid` and
`correlationid` extensions **required** on all four (the spec mandates
`orderid`), `source = urn:galaxy:inventory-sync`, `data.eventId` == envelope
`id` (consumers dedupe on it). Retries **within** `sent` emit **no** event (the
state does not change); rejected commands (400/409) emit nothing. The
confirmation transaction writes **two** outbox rows (the instruction state
change + the type state change) in one transaction — exactly one event per
effect.

**Adoption family** (`add-installed-base-read-and-adopt` — **batch-scoped**, no
order exists): `galaxy.inventory-sync.InventoryAdoptionStateChangeEvent` on
every committed batch transition (`accepted`, `inProgress`, `completed`,
`partial`, `failed`, `cancelled` — `subject` = batch id, `correlationid`
required, **no `orderid`**: the hub boundary requires `orderid` only when the
event name contains `Order`, verified, no configuration change — board ruling
m-0025), and the delivered per-type `Product`/`Service`/`ResourceStateChangeEvent`
on every **confirmed adopted entry**, carrying the entry, the **batch reference**
(`adoptionBatch.id` + `confirmedAt`) and the confirmation timestamp — emitted
from the same guarded confirmation transaction as the projection update.
Retries within `inProgress` emit no event; exactly one event per committed
transition. Consumers need no new subscriptions beyond standard TMF688
hub/listener registration.

The outbox row (`inventory_sync_outbox`, derived statement-for-statement from
py-common `OUTBOX_DDL` per the m-0027 resolution — a parity unit test proves
the derivation) is written in the **same DSQL transaction** as the state change,
then published after commit through the hub publish boundary with the
component's **dedicated M2M client** (ADR-0003/0004 — the secret lives only in
Secrets Manager, `galaxy/dev/inventory-sync/m2m-client-secret`, read at run
time, cached 55 min per warm environment, never logged). Publication is
at-least-once: a publish failure is absorbed (a `PublishFailures` metric is
recorded) and the hub outbox sweeper recovers the row via the additive
`GALAXY_OUTBOX_TABLES` registry entry — no retry in the API path (retry
ownership is layered, AGENTS.md §2.4).

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every route is built with
`tmf_handler(fn, auth=AuthConfig(...))` — required-by-default, RS256/JWKS
against the Cognito pool, audience = the PKCE web client + the submitter system
client id (auth is at the handler, not the gateway, so 401s keep the TMF
`Error` body). The callback receiver is the exception: HMAC, not JWT.

**Authorization — Cedar via Verified Permissions, fail closed.** Commands make
one `galaxy_common.policy.authorize` decision before any work:
`submitInventoryUpdate` (create/cancel/retry — granted to the order-operations
role and pinned system clients) or `manageInventoryAssignment` (the assignment
PUT — admin and order-operations **only**; system clients are deliberately
excluded, a machine never repoints a source of truth). Deny → TMF `403` +
`denied` audit entry; policy service unavailable → TMF `503`
`PolicyServiceUnavailable` + `failed` audit entry (never allow). The delivered
instruction/projection/assignment/fallout **reads are auth-only** (customer-scoped
visibility arrives with the UIs, changes 19–23); the installed-base reads and
the adoption batch/entry reads are the exception — each gated by its fail-closed
Cedar action (`readInstalledBase`, `viewAdoptionBatch`; see the sections above).
The async consumers run no JWT/Cedar step — the intake queues' IAM policies
(`SendMessage` only from the submitter execution role, scoped cross-stack
grant, never a wildcard) are the authorization boundary for those entries.

## Data model and migrations

Seven tables in the shared DSQL cluster (Foundation stack), all owned by
`inventory-sync` (design › §2):

| Table | Contents |
|---|---|
| `inventory_update` | one row per instruction; `idempotency_key` **UNIQUE NOT NULL** (the cross-entry guard); `confirm_by` the single reconciliation deadline; `state`/`action`/`inventory_type` text + CHECK enums; `payload` jsonb (never filtered on); **no TTL and no expiry column** (audit-relevant) |
| `inventory_projection` | unique grain `(order_id, order_item_id, site_id, inventory_type)` with the **`''` site sentinel NOT NULL**; `state` CHECK; `in_flight_update_id` logical ref (no FK). **Adoption additions** (`add-installed-base-read-and-adopt`): nullable `adoption_batch_id`/`adoption_entry_id`, the order refs `DROP NOT NULL`, and a grain `CHECK` (added `NOT VALID` + async validate) pinning exactly one grain per row — order-driven rows or adoption rows; order-driven behavior unchanged |
| `inventory_assignment` | type PK; `system_id` NULL = the explicit unassigned marker; `updated_by` audit |
| `inventory_fallout` | state CHECK open/resolved. **Adoption additions:** nullable `adoption_entry_id` + `batch_id`; the instruction refs `DROP NOT NULL`; an origin `CHECK` — an item names **either** an instruction **or** an adoption entry |
| `adoption_batch` | one row per bulk-adoption batch (`add-installed-base-read-and-adopt`); `idempotency_key` **UNIQUE** (the cross-entry, cross-principal resubmission guard); `state` text + CHECK; denormalized rollup counts + a counts-consistency CHECK; `dispatched_at` the PONR stamp; async indexes on state / created_at; **no TTL** (audit-relevant) |
| `adoption_entry` | one row per submitted entry; `UNIQUE(batch_id, entry_index)` + `UNIQUE(idempotency_key)` (the per-entry key `<batchId>#e<index>`); `state` text + CHECK (`pending`/`dispatched`/`adopted`/`rejected`/`failed`); typed columns for every filter/sort field (`payload` the sole opaque jsonb); `confirm_by` the reconciliation deadline; `confirmation_id` the confirmation idempotency key; async indexes on batch / `(state, confirm_by)` / external_ref |
| `inventory_sync_outbox` | py-common `OUTBOX_DDL` renamed per m-0027 (parity unit test) — adoption events reuse it, no new outbox table |

`migrations/0001..0033` (the four delivered tables + nine async indexes;
`0014..0033` the adoption additions — `adoption_batch` + `adoption_entry` +
five async indexes, the additive fallout/projection column changes with
`NOT VALID` + async-validate CHECKs) and `outbox/0001..0002` hold one DDL
statement per
file, applied by the `Galaxy-dev-InventorySync` stack's migration custom
resource (byte-identical bundled copies, parity enforced by a unit test;
`schema_migrations` ledger — re-deploys are no-ops). The migration **seeds the
three assignments** (product/service → the simulator registry entry, resource →
NULL); reseeding creates no duplicates. No new DynamoDB tables: idempotency
uses the shared `galaxy-idempotency` table; adoption confirmations reuse the
hub's `callback_correlation` table.

## Error model

| Failure | Status | `reason` |
|---|---|---|
| Missing / invalid / expired token, wrong audience; bad callback HMAC | 401 | `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`, `InvalidSignature` |
| Cedar deny on a command or gated read (no `submitInventoryUpdate` / `manageInventoryAssignment` / `readInstalledBase` / `submitAdoptionBatch` / `manageAdoptionBatch` / `viewAdoptionBatch`) | 403 | `Forbidden` (+ `denied` audit) |
| VP unavailable on a command or gated read | 503 | `PolicyServiceUnavailable` (+ `failed` audit — fail closed) |
| Unknown instruction / projection / fallout / assignment / batch / entry id; callback `externalRef` matches no instruction; by-id installed-base read of a nonexistent entry | 404 | `NotFound` |
| Invalid payload (closed-payload key, missing required field, `inventory`/`inventoryType` mismatch, unknown `fields=` attribute, malformed callback body, async message missing the `Idempotency-Key` attribute, adoption structural fault — missing batch field, entry missing `inventoryType`/`customerId`/`inventory`, entry count above the ceiling, key outside the closed allow-list — each names the offending field; the adoption structural fault creates **no batch**) | 400 | `InvalidInput` |
| Unassigned source of truth at submission; installed-base read of an unassigned type; over-length filter value (> 256 chars) | 400 | `NoSourceOfTruthAssigned` (names the type; **no instruction created**) / `InvalidInput` (names the parameter) |
| Source of truth timeout / 5xx / unreachable / misconfigured read operation on an installed-base read | 503 | `SourceSystemUnavailable` — **names the source system**; never a projection/empty substitute |
| Command without `Idempotency-Key` (create — instruction or adoption batch) | 400 | `MissingIdempotencyKey` |
| Cancellation past the point of no return (instruction `sent`/`confirmed`/`failed`; adoption batch past the first dispatch) | 409 | `PastPointOfNoReturn` — instruction unchanged, update never recalled; the batch names the dispatched/adopted entry count and dispatched entries are **not** recalled |
| Retry of a non-`failed` instruction; cancel of a rolled-up adoption batch; retry of a batch with no `failed` entry | 409 | `StateConflict` — unchanged |
| OCC retries exhausted | 503 | `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `CommandInProgress` |
| Any unexpected failure | 500 | `InternalServerError` — contained, no internal detail |

A hub dispatch failure is **never** an API error on the submit (the submit has
already committed — the classification drives the sweeper); a hub publish
failure is absorbed post-commit and recovered by the sweeper.

## Configuration

Environment variables (set by the `Galaxy-dev-InventorySync` stack; no SSM
parameters, no secret values in config — design › §12):

| Variable | API function | Consumer | Sweeper | Purpose |
|---|---|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | ✓ | ✓ | ✓ | DSQL connection (user `admin`, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | ✓ | — | — | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | ✓ | — | — | JWT verification (audience = PKCE + the submitter client id **+ the product-ordering M2M client id** — appended per-caller in CDK, never a literal, m-1252 pattern; the lifecycle-intake read authenticates with it) |
| `IDEMPOTENCY_TABLE_NAME` | ✓ | — | — | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | ✓ | ✓ | ✓ | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | ✓ | ✓ | ✓ | the dedicated publisher client (consumed from ComponentIdentities, ADR-0004) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | ✓ | ✓ | ✓ | client-credentials token exchange |
| `GALAXY_HUB_SEAM` | ✓ | ✓ | ✓ | `stub` (test-scoped, until change 7) \| `http` (the real hub) |
| `GALAXY_HUB_URL` | when `http` | when `http` | when `http` | the hub's invoke/poll base URL (fixed — no SSRF) |
| `GALAXY_HUB_TIMEOUT_S` | ✓ | ✓ | ✓ | hub-seam read timeout (default 10 s, below the 30 s function budget — REV-IS-4) |
| `GALAXY_CALLBACK_HMAC_SECRET_ARN` | ✓ | — | — | the **receiver** callback HMAC secret (Secrets Manager ARN) — **API function only** (TM-IS-04) |
| `GALAXY_INVENTORY_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` | ✓ | ✓ | ✓ | the retry policy (defaults: 3 / 2 s / 2.0 / 60 s / 30 s / 30 s) — **reused verbatim** by the adoption entries, no new knobs |
| `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES` | ✓ | ✓ (adoption consumer) | — | the batch-size ceiling (default 200; the contract pins the platform maximum, a deployment may lower it) |
| `GALAXY_INVENTORY_ADOPTION_CHUNK` | ✓ | ✓ (adoption consumer) | ✓ | the inline dispatch chunk size (default 10, sequential within an invocation) |
| `GALAXY_POLICY_FORCE_FAIL` | never | never | never | **test-only** fail-closed toggle |

The consumer additionally gets the SQS vars (queue URL, batch 10,
`ReportBatchItemFailures`) and drops the JWT/Cedar/idempotency vars **and**
`GALAXY_CALLBACK_HMAC_SECRET_ARN`; the sweeper drops the SQS vars and the
callback-secret var too. The **adoption consumer** (new Lambda, SQS ESM on
`galaxy-dev-inventory-adoption-intake` + DLQ) follows the same pattern — it
retains the hub-seam/M2M/publish vars (it dispatches on the queue path too) and
drops the JWT/Cedar/idempotency/callback-secret vars; it holds **no**
`lambda:InvokeFunction` (no durable execution) and **no** `events:PutEvents`
(publishes via the boundary).

Secrets (Secrets Manager only — values never in config, logs or responses):
`galaxy/dev/inventory-sync/m2m-client-secret` (provisioned by the
ComponentIdentities registry), `galaxy/dev/inventory-sync/callback-hmac` (the
**receiver** secret — API function role only). Feature flags: `GALAXY_HUB_SEAM`
is the only seam toggle.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). The contract suite (Schemathesis against
`contracts/openapi/inventory-sync.yaml`), the security suite and the real-AWS
integration suite (`tests/integration/test_inventory_sync_dev.py`, cloud-marked,
run **after deploy** — task 9.3) plus the installed-base dev suite
(`tests/integration/test_installed_base_dev.py`, run after the
`add-installed-base-read-and-adopt` deploy) live in the repo-root `tests/` tree;
see `factory/test-report.md`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3j, §5).
Demo notes: `docs/demo/add-inventory-sync.md`.

## Forward obligations (recorded, not built here)

- **Change 6 (orchestration) — AR-1:** revisit the async trust model if the
  intake queue's sender scope widens beyond the pinned submitter role
  (`galaxy-dev-inventory-sync-submitter`, `SendMessage`-only queue policy).
- **Change 7 (integration-hub):** the hub must **adopt, not duplicate**, the
  registry-namespace callback secret
  `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`
  created by the simulator stack until the hub takes ownership; the dispatch
  adapter repoints via `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL` (the test-scoped
  stub is then deleted).
- **Change 12 (agents) — T-24:** the inventory agent treats instruction/event
  payloads as **untrusted tool output** (prompt-injection safe) and writes only
  through this Cedar-gated API — never direct database access. The OpenAPI
  contract is kept strictly conformant (Galaxy extensions marked) so it doubles
  as the future MCP tool surface via AgentCore Gateway.

## Links

- Contracts: `contracts/openapi/inventory-sync.yaml` (1.1.0),
  `contracts/asyncapi/inventory-sync.yaml`,
  `contracts/openapi/simulators/inventory.yaml` (1.1.0)
- Spec deltas: `openspec/changes/archive/2026-12-08-add-inventory-sync/specs/inventory-sync/spec.md`,
  `openspec/changes/archive/2026-12-08-add-inventory-sync/specs/simulators/spec.md`,
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/inventory-sync/spec.md`,
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/simulators/spec.md`
- Changes: `openspec/changes/archive/2026-12-08-add-inventory-sync/` (proposal, design, tasks,
  `factory/threat-model.md`),
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/` (proposal, design,
  tasks, `factory/threat-model.md`, `factory/test-report.md`)
- ADRs: `docs/adr/0012-inventory-update-lifecycle-plain-lambda-reconciliation-sweeper.md`
  (the reconciliation-sweeper lifecycle — no durable executions; extended by
  `add-installed-base-read-and-adopt` to the adoption lifecycle),
  `docs/adr/0025-hub-invoke-query-parameter-substitution.md` (the filtered
  collection reads ride the hub's `queryParams` seam),
  `docs/adr/0003-per-component-m2m-publisher-identity.md`,
  `docs/adr/0004-component-identities-stack.md`,
  `docs/adr/0001-hub-boundary-publish-api.md`,
  `docs/adr/0008-simulator-deployment-and-run-state.md` (the simulator shape)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md` (§3m, §3s, §5)
- Demo notes: `docs/demo/add-inventory-sync.md`,
  `docs/demo/add-installed-base-read-and-adopt.md`
- Simulator: `simulators/inventory/README.md`