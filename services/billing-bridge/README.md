# `services/billing-bridge` — the billing-bridge component (the Galaxy ↔ NRM edge)

The platform's **billing edge**: when fulfillment confirms activation of a
billable order item, the bridge sends a **charge-start** instruction to the
registered billing system; when a product is cancelled or terminated after the
point of no return, it sends a **charge-stop** referencing the original charge.
Billing failures retry within policy and then become visible **fallout** —
never silent loss. NRM (Netcracker Revenue Management) is **not built here** —
it is integrated and simulated (`simulators/nrm`); Galaxy updates NRM, it does
not own it.

Delivered by change `add-nrm-simulator-and-billing-bridge`; deployed to dev as
`Galaxy-dev-BillingBridge` (HTTP API + consumer + sweeper Lambdas, SQS intake
queue + DLQ). TMF666/TMF678 shapes; the `billingInstruction` /
`billingState` / `billingFallout` resources are **Galaxy extensions** in TMF630
style (no TMF API defines charge start/stop instructions — the delivered
`inventoryUpdate` precedent).

Contracts: [`contracts/openapi/billing-bridge.yaml`](../../contracts/openapi/billing-bridge.yaml)
(the API) and [`contracts/asyncapi/billing-bridge.yaml`](../../contracts/asyncapi/billing-bridge.yaml)
(the two event types). Spec: `openspec/specs/billing-bridge/spec.md`. Design:
`openspec/changes/archive/2026-12-12-add-nrm-simulator-and-billing-bridge/design.md`.

## The 10-operation API surface

Base path `/tmf-api/billingBridgeManagement/v5` (contract › servers). One
Lambda (`billing_bridge.router.handler`) dispatches all routes; every route
authenticates handler-side (Cognito JWT, required-by-default).

| Route | AuthZ (Cedar) | What it does |
|---|---|---|
| `GET /billingInstruction` | token only | List instructions (filters, `offset`/`limit`, `fields=`) |
| `POST /billingInstruction` | `submitBillingInstruction` | Create an instruction — **`Idempotency-Key` required**; 201 `accepted` |
| `GET /billingInstruction/{id}` | token only | Read one instruction |
| `POST /billingInstruction/{id}/cancel` *(Galaxy extension)* | `manageBillingInstruction` | Cancel **before dispatch only** — after dispatch `409 PastPointOfNoReturn` |
| `POST /billingInstruction/{id}/retry` *(Galaxy extension)* | `manageBillingInstruction` + **user principal** | Re-dispatch a `failed` instruction with the **same key** — a machine never retries (403) |
| `GET /billingState` \| `/{id}` | token only | The per-order-item billing-state projection |
| `GET /billingFallout` \| `/{id}` | token only | The fallout queue (exhausted instructions) |
| `POST /callbacks/billing-bridge` | **HMAC** (not JWT) | Internal signed callback receiver — the hub's delivery target for `accepted` dispatches |

Errors use the TMF `Error` schema; the mapping is in design › §13 (notably
`400 BillingSystemNotRegistered` when no live registry entry of kind `billing`
exists — **no instruction is created** — and `400 AmbiguousBillingSystem` when
more than one does).

## Domain model

**Instruction state machine — PONR at dispatch:**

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

**Billing state per order item** (`billingState` projection):
`not-billable | pending | active | stopped | failed` with
`last_transition_at`. Updated **only inside the confirmation transaction** —
a stop in flight keeps the charge `active`. Billability comes from the catalog:
the product specification's `billable` characteristic (`GALAXY_BILLABLE_CHARACTERISTIC`,
default `billable`); a non-billable item records `not-billable` and creates no
instruction.

**Audit (red-flag m-0778, resolved in the threat model T-14):** the submitted
`billingAccountId` is recorded **verbatim** — never invented, normalized or
mutated (instruction row, event bodies, `instruction_to_resource`). Verifying
it against party-account at submission was considered and **deferred as an
accepted showcase risk** (the submitter is a trusted, Cedar-gated system
caller); revisit when a UI/agent surface makes the submitter less trusted
(changes 19–23).

## Dual-entry idempotency model (design › §3.2, §6 — no double-charge)

Sync REST and the async SQS channel feed **one** idempotent handler
(`accept.py`). Three layers, and **retries never use a new key**:

1. **`IdempotencyGateway`** (DynamoDB, principal-scoped) — the sync-entry fast
   path: the same principal + key replays the original result. A **failed**
   command does not consume its key.
2. **`UNIQUE(idempotency_key)`** on `billing_instruction` — the cross-entry,
   cross-principal guard: a duplicate on either entry (e.g. sync then async)
   loads and returns the original instruction; no second instruction, no
   second event.
3. **The billing system's own idempotency** — the NRM simulator records
   `(idempotencyKey → original result)` and guards a duplicate charge start for
   the same order item under a different key. At most one charge results.

Async channel: `MessageBody` = the same `BillingInstructionCreate` JSON;
`MessageAttributes` = `Idempotency-Key` (required — missing → permanent
rejection, logged + acked) and `X-Correlation-Id`. Permanent rejections
(TMF 400/404/409) are acked; transient failures redeliver → DLQ (5 attempts).
Queue policy: `SendMessage` **only** from the stack-created submitter role
(`galaxy-dev-billing-bridge-submitter`) — the queue's authorization boundary.

## The integration-hub seam (design › §4, D5)

`hub_adapter.py` is the **only** code that touches the hub:

- `POST {GALAXY_HUB_URL}/invoke` — `startCharge` (callback completion) or
  `stopCharge` (sync completion), carrying the instruction's idempotency key.
  Every business outcome is a 200 body (`completed | accepted | failed`); a
  `failed` result does not consume the key.
- `POST {GALAXY_HUB_URL}/poll` — the reconciliation path for an `accepted`
  result (the hub queries the operation's status path through the SSRF guard).
- Callback delivery: the hub POSTs completions to this component's registered
  `callback_url` (`POST /callbacks/billing-bridge`), HMAC-signed with the
  **receiver** secret — verified with a 5-minute replay window,
  constant-time; redeliveries are no-ops (guarded transition).

The target is resolved from the registry at submission time (cached,
`GALAXY_BILLING_SYSTEM_CACHE_SECONDS`, default 30 s): the single live entry of
**kind `billing`** — never hard-coded. Switching the entry from the simulator
to a live NRM is a registry configuration change — **no platform deploy**. The
entry's operations and JSONata mappings (TMF666/TMF678 ↔ vendor translation)
are registered by `scripts/register-nrm-simulator.py` (idempotent, via the hub
management API — the save-time validation + audit path).

## Reconciliation sweeper (design › §7, ADR-0012 — no durable executions)

EventBridge Scheduler `rate(1 minute)` → `billing_bridge.sweeper.handler`
(plain Lambda, function ARN directly, no alias). Scans `billing_instruction`
where `confirm_by <= now()` and state ∈ {`accepted`, `sent`}:

- **`sent` past the confirmation deadline:** poll first (`/poll`) —
  `confirmed` applies the guarded confirmation (the `late-confirmation` path),
  `failed` applies the failure path, `pending` re-dispatches with the same key
  (attempts remain) or fails + fallout (exhausted).
- **`accepted` past the dispatch grace / retry time:** re-dispatch with the
  same key; `confirm_by` = now + backoff on failure.

Idempotent by construction: every action is a guarded transition or an
idempotent hub call. It never creates and never cancels instructions.

## Events (design › §8)

| Event | `type` | `subject` | Written when |
|---|---|---|---|
| `BillingInstructionStateChangeEvent` | `galaxy.billing-bridge.BillingInstructionStateChangeEvent` | the instruction id | **every** committed transition (`accepted`, `sent`, `confirmed`, `failed`, `cancelled`) |
| `CustomerBillStateChangeEvent` (TMF678) | `galaxy.billing-bridge.CustomerBillStateChangeEvent` | the order item id | the confirmation transaction — confirmed billing-state changes only (`pending → active`, `active → stopped`) |

Envelope invariants (platform contract): `source` = `urn:galaxy:billing-bridge`;
`orderid` extension **required on both**; `correlationid` = the acting
request's; written through the **transactional outbox** (`billing_bridge_outbox`,
same DSQL transaction as the state change; `assert_no_secrets` before the row;
row `id` == envelope `eventId`), published after commit — failure absorbed,
the event-hub sweeper republishes (at-least-once). Zero events for rejected
commands; retries within `sent` emit nothing. The confirmation transaction
writes **two** outbox rows in one transaction.

## Split callback-secret topology (TM-IS-01 / TM-IS-04)

- The **receiver** secret `galaxy/dev/billing-bridge/callback-hmac` is held by
  the hub (signer) and the **API function only** (verifier). The consumer and
  sweeper do not even get `GALAXY_CALLBACK_HMAC_SECRET_ARN`.
- The NRM simulator signs its callback **to the hub** with the registry
  entry's callback secret (hub-managed namespace
  `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac`) and
  **never holds the receiver secret** — no external system can forge a
  confirmation to the public endpoint.

## Configuration (design › §12)

Set by the `Galaxy-dev-BillingBridge` stack (values come from other stacks'
outputs — never hard-coded):

| Variable | Set on | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | all | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | API | Cedar policy store (fail closed) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | API | JWT verification; audience = PKCE web client + the submitter client id |
| `IDEMPOTENCY_TABLE_NAME` | API | shared idempotency table (gateway) |
| `GALAXY_HUB_PUBLISH_URL` | all | event-hub boundary publish endpoint |
| `GALAXY_HUB_URL` | all | the hub's `/invoke` + `/poll` + management base (fixed — no SSRF) |
| `GALAXY_PRODUCT_CATALOG_URL` | all | the product-catalog API base (the billability read) |
| `GALAXY_M2M_CLIENT_ID` | all | the dedicated M2M client (publisher + hub caller + catalog reader — three hats, three additive Cedar bindings) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | all | client-credentials token exchange |
| `GALAXY_CALLBACK_HMAC_SECRET_ARN` | **API only** | the receiver callback secret (TM-IS-04) |
| `GALAXY_BILLING_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` / `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` / `_DISPATCH_GRACE` | all | the retry policy — defaults 5 / PT2S / 2.0 / PT5M / PT2M / PT30S (ISO 8601 durations or plain seconds) |
| `GALAXY_BILLABLE_CHARACTERISTIC` | all | the product-spec characteristic deciding billability (default `billable`) |
| `GALAXY_BILLING_SYSTEM_CACHE_SECONDS` | all | the registry-resolution cache window (default 30) |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets (Secrets Manager only — no SSM, no values in config/logs/responses):
`galaxy/dev/billing-bridge/m2m-client-secret`,
`galaxy/dev/billing-bridge/callback-hmac` (the receiver secret), and the
registry entry's `galaxy/dev/integration-hub/registry/nrm-simulator/{api-key,
callback-hmac}` (hub-managed namespace, owned by the simulator stack /
registration script).

## Data model and migrations

Four tables in the shared DSQL cluster (migrations
`services/billing-bridge/migrations/`, idempotent via the `schema_migrations`
ledger): `billing_instruction` (the `(state, confirm_by)` index is the
sweeper's scan key; `confirm_by` carries the confirmation deadline on a `sent`
instruction and the next dispatch retry time on an `accepted` one),
`billing_state`, `billing_fallout`, `billing_bridge_outbox`. Idempotency and
callback-correlation entries live in the shared DynamoDB tables.

## Run and test locally

```bash
# unit tests (moto-backed; no AWS needed)
uv run pytest services/billing-bridge/tests -q

# contract tests (Schemathesis against the OpenAPI contract)
uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q

# security suite (real-Cedar leg needs the optional cedarpy extra)
uv run pytest tests/security/test_billing_bridge_security.py -q
uv run --with cedarpy pytest tests/security/test_billing_bridge_security.py -q -k real_cedar

# lint + types
uv run ruff check services/billing-bridge && uv run mypy services/billing-bridge
```

The local WSGI harness for the contract suite is
`tests/contract/billing_bridge_wsgi.py`. Deployed smoke and the demo
walkthrough: `docs/runbooks/deploy-dev.md` §3n and
`docs/demo/add-nrm-simulator-and-billing-bridge.md`.

## Forward obligations (recorded, not built here)

- **Change 6 (orchestration)** becomes the async submitter: it imports the
  stack's `SubmitterRoleArn` output; the submitter role's trust (account root)
  is its seam and change 6 revisits the trust scope.
- **The hub adopts, not duplicates,** the registry-namespace callback secret
  `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (created by
  the simulator stack until the hub takes ownership of the namespace).
- **Roadmap #12's billing agent** treats instruction/event payloads as
  untrusted tool output and writes only through the Cedar-gated API; this
  component's OpenAPI spec is the future MCP tool surface.
- **Roadmap #19 (Studio ops cockpit)** surfaces billing state and fallout from
  the `billingState` / `billingFallout` collections and the
  `CustomerBillStateChangeEvent` feed (AppSync Events); the Project Portal
  reads the same projection.

## Links

- Spec: `openspec/specs/billing-bridge/spec.md` · change:
  `openspec/changes/archive/2026-12-12-add-nrm-simulator-and-billing-bridge/` (design,
  `factory/threat-model.md`, `factory/test-report.md`,
  `factory/deploy-report.md`)
- Contracts: `contracts/openapi/billing-bridge.yaml`,
  `contracts/asyncapi/billing-bridge.yaml`,
  `contracts/openapi/simulators/nrm.yaml`
- Registry registration: `scripts/register-nrm-simulator.py`
- Simulator: [`simulators/nrm/README.md`](../../simulators/nrm/README.md)