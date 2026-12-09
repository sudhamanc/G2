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

Contracts: [`contracts/openapi/inventory-sync.yaml`](../../contracts/openapi/inventory-sync.yaml)
(the API) and [`contracts/asyncapi/inventory-sync.yaml`](../../contracts/asyncapi/inventory-sync.yaml)
(the four event types). Spec deltas:
[`specs/inventory-sync/spec.md`](../../openspec/changes/add-inventory-sync/specs/inventory-sync/spec.md)
(34 scenarios) and
[`specs/simulators/spec.md`](../../openspec/changes/add-inventory-sync/specs/simulators/spec.md)
(18 scenarios — the [inventory simulator](../../simulators/inventory/README.md)).
Design: [`openspec/changes/add-inventory-sync/design.md`](../../openspec/changes/add-inventory-sync/design.md).

## Resources — the 13-operation API surface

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
  error}` — `operation` is `"applyInventoryUpdate"` (the registry entry's
  operation id). The hub applies the registry entry's timeout, retry policy,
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
`PolicyServiceUnavailable` + `failed` audit entry (never allow). **Reads are
auth-only** (customer-scoped visibility arrives with the UIs, changes 19–23).
The async consumer runs no JWT/Cedar step — the intake queue's IAM policy
(`SendMessage` only from the submitter execution role, scoped cross-stack
grant, never a wildcard) is the authorization boundary for that entry.

## Data model and migrations

Five tables in the shared DSQL cluster (Foundation stack), all owned by
`inventory-sync` (design › §2):

| Table | Contents |
|---|---|
| `inventory_update` | one row per instruction; `idempotency_key` **UNIQUE NOT NULL** (the cross-entry guard); `confirm_by` the single reconciliation deadline; `state`/`action`/`inventory_type` text + CHECK enums; `payload` jsonb (never filtered on); **no TTL and no expiry column** (audit-relevant) |
| `inventory_projection` | unique grain `(order_id, order_item_id, site_id, inventory_type)` with the **`''` site sentinel NOT NULL**; `state` CHECK; `in_flight_update_id` logical ref (no FK) |
| `inventory_assignment` | type PK; `system_id` NULL = the explicit unassigned marker; `updated_by` audit |
| `inventory_fallout` | state CHECK open/resolved |
| `inventory_sync_outbox` | py-common `OUTBOX_DDL` renamed per m-0027 (parity unit test) |

`migrations/0001..0013` (four tables + nine async indexes) and
`outbox/0001..0002` hold one DDL statement per
file, applied by the `Galaxy-dev-InventorySync` stack's migration custom
resource (byte-identical bundled copies, parity enforced by a unit test;
`schema_migrations` ledger — re-deploys are no-ops). The migration **seeds the
three assignments** (product/service → the simulator registry entry, resource →
NULL); reseeding creates no duplicates. No new DynamoDB tables: idempotency
uses the shared `galaxy-idempotency` table.

## Error model

| Failure | Status | `reason` |
|---|---|---|
| Missing / invalid / expired token, wrong audience; bad callback HMAC | 401 | `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`, `InvalidSignature` |
| Cedar deny on a command (no `submitInventoryUpdate` / `manageInventoryAssignment`) | 403 | `Forbidden` (+ `denied` audit) |
| VP unavailable on a command | 503 | `PolicyServiceUnavailable` (+ `failed` audit — fail closed) |
| Unknown instruction / projection / fallout / assignment id; callback `externalRef` matches no instruction | 404 | `NotFound` |
| Invalid payload (closed-payload key, missing required field, `inventory`/`inventoryType` mismatch, unknown `fields=` attribute, malformed callback body, async message missing the `Idempotency-Key` attribute — each names the offending field) | 400 | `InvalidInput` |
| Unassigned source of truth at submission | 400 | `NoSourceOfTruthAssigned` — names the type; **no instruction created** |
| Command without `Idempotency-Key` (create) | 400 | `MissingIdempotencyKey` |
| Cancellation past the point of no return (`sent`/`confirmed`/`failed`) | 409 | `PastPointOfNoReturn` — instruction unchanged, update never recalled |
| Retry of a non-`failed` instruction | 409 | `StateConflict` — unchanged |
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
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | ✓ | — | — | JWT verification (audience = PKCE + the submitter client id) |
| `IDEMPOTENCY_TABLE_NAME` | ✓ | — | — | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | ✓ | ✓ | ✓ | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | ✓ | ✓ | ✓ | the dedicated publisher client (consumed from ComponentIdentities, ADR-0004) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | ✓ | ✓ | ✓ | client-credentials token exchange |
| `GALAXY_HUB_SEAM` | ✓ | ✓ | ✓ | `stub` (test-scoped, until change 7) \| `http` (the real hub) |
| `GALAXY_HUB_URL` | when `http` | when `http` | when `http` | the hub's invoke/poll base URL (fixed — no SSRF) |
| `GALAXY_HUB_TIMEOUT_S` | ✓ | ✓ | ✓ | hub-seam read timeout (default 10 s, below the 30 s function budget — REV-IS-4) |
| `GALAXY_CALLBACK_HMAC_SECRET_ARN` | ✓ | — | — | the **receiver** callback HMAC secret (Secrets Manager ARN) — **API function only** (TM-IS-04) |
| `GALAXY_INVENTORY_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` | ✓ | ✓ | ✓ | the retry policy (defaults: 3 / 2 s / 2.0 / 60 s / 30 s / 30 s) |
| `GALAXY_POLICY_FORCE_FAIL` | never | never | never | **test-only** fail-closed toggle |

The consumer additionally gets the SQS vars (queue URL, batch 10,
`ReportBatchItemFailures`) and drops the JWT/Cedar/idempotency vars **and**
`GALAXY_CALLBACK_HMAC_SECRET_ARN`; the sweeper drops the SQS vars and the
callback-secret var too.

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
run **after deploy** — task 9.3) live in the repo-root `tests/` tree; see
`factory/test-report.md`.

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

- Contracts: `contracts/openapi/inventory-sync.yaml`,
  `contracts/asyncapi/inventory-sync.yaml`,
  `contracts/openapi/simulators/inventory.yaml`
- Spec deltas: `openspec/changes/add-inventory-sync/specs/inventory-sync/spec.md`,
  `openspec/changes/add-inventory-sync/specs/simulators/spec.md`
- Change: `openspec/changes/add-inventory-sync/` (proposal, design, tasks,
  `factory/threat-model.md`)
- ADRs: `docs/adr/0012-inventory-update-lifecycle-plain-lambda-reconciliation-sweeper.md`
  (the reconciliation-sweeper lifecycle — no durable executions),
  `docs/adr/0003-per-component-m2m-publisher-identity.md`,
  `docs/adr/0004-component-identities-stack.md`,
  `docs/adr/0001-hub-boundary-publish-api.md`,
  `docs/adr/0008-simulator-deployment-and-run-state.md` (the simulator shape)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`
- Demo notes: `docs/demo/add-inventory-sync.md`
- Simulator: `simulators/inventory/README.md`