# `simulators/inventory` — the inventory simulator (sources of truth)

The inventory simulator (change `add-inventory-sync`, ADR-0008 shape): stands
in for the product, service and resource inventory **sources of truth** with
TMF637/638/639 v4 conformant endpoints — the integration hub's call target.
Galaxy **updates** these inventories but never owns them; this simulator is
what the [inventory-sync](../../services/inventory-sync/README.md) component
dispatches to, confirms through, and polls as a fallback. One simulator stands
in for all three inventory families; the per-type assignment in inventory-sync
makes a mixed setup (a different product-inventory vendor, say) a configuration
change.

Change `add-installed-base-read-and-adopt` extends it with the **read surface**
(the TMF637/638/639 collections and by-id reads the installed-base surface
rides), **seeding** (pre-existing entries for the migration demo) and
**read-behavior scenarios** — the demo and contract-test mechanism for the
reads, the lifecycle-intake validation and the bulk adoption; a live
TMF-conformant system serves the same contract later.

Contract: [`contracts/openapi/simulators/inventory.yaml`](../../contracts/openapi/simulators/inventory.yaml)
1.1.0 (inventory + control APIs). **No AsyncAPI** — the simulator publishes **no hub
events** (CPQ precedent); confirmations go through the response or the signed
callback only. Spec deltas:
[`openspec/changes/archive/2026-12-08-add-inventory-sync/specs/simulators/spec.md`](../../openspec/changes/archive/2026-12-08-add-inventory-sync/specs/simulators/spec.md)
(18 scenarios) and
[`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/simulators/spec.md`](../../openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/simulators/spec.md)
(4 scenarios — the read surface). Designs:
[`openspec/changes/archive/2026-12-08-add-inventory-sync/design.md`](../../openspec/changes/archive/2026-12-08-add-inventory-sync/design.md)
§9 and
[`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/design.md`](../../openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/design.md)
› Simulator read surface.

## Inventory endpoints (the hub's call target)

Auth: `X-Api-Key` header — the registry entry's API key (the registry auth type
`api-key`). The key value lives only in Secrets Manager
(`galaxy/dev/inventory-simulator/api-key`); the comparison is **constant-time**
(`hmac.compare_digest`, tm-5/TM-IS-05). A missing or wrong key → TMF-shaped
401, no state change.

| Endpoint | Operations |
|---|---|
| `/tmf-api/productInventory/v4/product` | `POST` apply (create-or-update keyed on the order item reference, **idempotent on `Idempotency-Key`** — a duplicate returns the original result and applies nothing), `GET` collection (installed-base read — see below), `GET /{id}` retrieve (the polling target), `PATCH /{id}` merge-patch (published for TMF conformance) |
| `/tmf-api/serviceInventory/v4/service` | same operations (TMF638 v4 `Service`) |
| `/tmf-api/resourceInventoryManagement/v4/resource` | same operations (TMF639 v4 `Resource`) |

The **inventory item id is deterministic** —
`inv-<sha256(seed|inventoryType|orderId|orderItemId|siteId)[:12]>` — so polling
resolves it and replays are identical. Distinct updates (different keys) apply
separately; the recorded update carries the order item reference
(`galaxyOrderItemRef`).

## Installed-base read surface (add-installed-base-read-and-adopt)

`GET` on the three inventory collections — the target the integration hub's
`list{Product,Service,Resource}Inventory` operations call (the registry entry's
`queryParams` declaration, ADR-0025). Auth: `X-Api-Key` like every inventory
endpoint — **no accidentally public route** (TM-17).

- **Filters** (all optional, combinable): `customerId` (the held item's
  `galaxyCustomerId` characteristic — stamped at apply by an instruction or
  adoption create — or a seeded entry's `customerId`); `siteId` (the item's
  `place` id); `specificationId` (the type's specification ref `id`); `state`
  (matches `status` product / `state` service / `usageState` resource).
- **Paging:** `offset`/`limit` + `X-Total-Count`/`X-Result-Count` headers.
- **Side-effect-free and idempotent:** repeated reads are identical, state
  unchanged (the spec scenario). The delivered `GET /{id}` by-id reads serve
  the same held state.
- Filter values cannot inject into the simulator's DynamoDB key/index
  construction (TM-17 hygiene, pinned by test).

## Scripted scenarios (deterministic per seed)

A seeded RNG derived from `(seed, scenario, update_counter, attempt)` decides
injected latencies and failure injection, so the **same seed + scenario replays
the same outcome pattern**:

| Scenario | Apply response | Confirmation | Platform path exercised |
|---|---|---|---|
| `happy-path` | `201` + the item (sync mode) / `202` + externalRef (callback mode) | in the response, or via the signed callback after `callbackDelayMs` | the happy path |
| `reject` | TMF-shaped `409` naming the reason | none (nothing applied) | non-retryable → inventory-sync `failed` + fallout |
| `timeout` | no response within the read timeout (the update **is** applied late) | a same-key retry returns the original result | retryable → bounded retries, at most one confirmed change |
| `late-confirm` | `202` immediately | applies + confirms after `callbackDelayMs` (past the platform's confirmation deadline) | the polling fallback retrieves the confirmation |

Scenario, seed, latency, failure rate, callback delay, completion mode and
callback URL change **live** through the control API — no redeployment.

**Read behavior rides the same scenario control** (no new control surface, no
new secret): `happy-path` serves the held items; `reject` answers a TMF-shaped
409 (the platform's read-failure mapping); `timeout` does not respond within
the read timeout (the platform's clean-503 path — retry after reset returns
entries); `late-confirm` serves reads normally.

**Adoption write keying** (`add-installed-base-read-and-adopt`): the delivered
apply surface accepts **adoption creates** (no order item) keyed on the
batch-reference tuple `(seed, inventoryType, batchRef, entryIndex, siteId)` —
the per-entry idempotency key `<batchId>#e<index>` rides as the
`Idempotency-Key`, so a duplicate applies nothing and returns the original
result. The apply path extracts `galaxyCustomerId` from the characteristics
into the held item's customer index (the `customerId` filter target), and the
held item carries `galaxyAdoptionBatchId` — **adopted entries are readable with
their adoption reference**, and a failed/rejected entry is **never** held as
adopted (no apply ever ran for it).

## Control API (`/_sim/inventory`)

Admin-protected (handler-side Cognito JWT + the delivered `admin` role — no new
Cedar policy, ADR-0008): 401/403 TMF-shaped, no state change. The API key value
is **never** returned — only `apiKeyConfigured`.

| Operation | Path |
|---|---|
| `getSimConfig` / `updateSimConfig` | `GET|PUT /_sim/inventory/config` (invalid config → TMF 400, **previous config kept**) |
| `listScenarios` / `selectScenario` | `GET /_sim/inventory/scenarios`, `PUT /_sim/inventory/scenario` |
| `listUpdates` / `getUpdate` | `GET /_sim/inventory/updates` (paginated, filters `inventoryType`/`orderId`/`orderItemId`), `GET /_sim/inventory/updates/{id}` |
| `listItems` | `GET /_sim/inventory/items` (paginated, filters `inventoryType`/`orderId`/`orderItemId`) |
| `seedSimulator` | `POST /_sim/inventory/seed` (**Galaxy extension**, `add-installed-base-read-and-adopt`): 1–500 pre-existing entries `{inventoryType, customerId, siteId?, id?, item}` — **merge-by-id** (an existing `id` replaces); absent `id` → a deterministic id from `(seed, inventoryType, customerId, siteId, position)`; seeded entries join the filterable collections + by-id reads immediately; **cleared by a reset** |
| `resetSimulator` | `POST /_sim/inventory/reset` (clears items, indexes, update records and idempotency records — **including seeded entries** — and restores the seeded default config) |

## Callback signing and the split-secret topology (TM-IS-01)

In `callback` mode (and `late-confirm`), after `callbackDelayMs` the simulator
POSTs the confirmation to `callbackUrl` (the hub's callback receiver), signing
`X-Galaxy-Signature` = HMAC-SHA256 over `"<timestamp>.<body>"` with the
**registry entry's** callback secret in the hub-managed namespace
`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` —
exactly like a real system would. The simulator's role reads **only** this
secret and its own API key — **never** the receiver secret
`galaxy/dev/inventory-sync/callback-hmac` that authenticates confirmations to
inventory-sync's callback route. When the real hub (change 7) lands it owns the
registry namespace and verifies this leg; **forward obligation: change 7 must
adopt, not duplicate, this secret.**

## `callbackUrl` guard (TM-IS-03)

`callbackUrl` is admin-configurable and the simulator POSTs signed payloads to
it — the CPQ `url_guard` pattern applies at **config-write and every
callback-send**: https-only; IP literals and every resolved address in
127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7, ::1 and
fe80::/10 are rejected; redirects are not followed (or re-validated);
resolution failure **fails closed** (config write → TMF 400, previous config
kept; send-time → the callback is aborted and logged).

## Run state (DynamoDB single table)

`inventory-simulator-state` (on-demand + TTL, simulator-owned, nobody else
reads it): `CONFIG#global` (scenario, seed, latencyMs, failureRate,
callbackDelayMs, completionMode, callbackUrl, updateCounter), `ITEM#<type>#<id>`
(the item — held entries from applies **and from seeding**), `ITEMIDX#orderitem#…`
(the order-item index — termination resolves
the item by order item reference), `UPDATE#<updateId>` (the update record; TTL
~7 days) + `UPDATEIDX#orderitem#…` (history by order item), `IDEM#<key>` (the
idempotency record — a duplicate returns the original result). `reset` deletes
all rows and restores the seeded default config.

## Configuration

Environment variables (set by the `Galaxy-dev-InventorySimulator` stack):

| Variable | Purpose |
|---|---|
| `SIM_STATE_TABLE_NAME` | the run-state DynamoDB table |
| `SIM_API_KEY_SECRET_ARN` | `galaxy/dev/inventory-simulator/api-key` (the registry entry's API key) |
| `SIM_CALLBACK_HMAC_SECRET_ARN` | `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` — the **registry entry's** callback secret (hub-managed namespace — never the receiver secret) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | the control API's admin-JWT check (delivered identity-access pattern) |

No M2M client (it is a target, not a client); no DSQL; no VPC.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The contract suite (Schemathesis against
`contracts/openapi/simulators/inventory.yaml`) and the security suite
(url_guard ranges, fail-closed behavior, control-API authz, constant-time
API-key compare) live in the repo-root `tests/` tree; see
`openspec/changes/archive/2026-12-08-add-inventory-sync/factory/test-report.md` and
`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/factory/test-report.md`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3m, §3s, §5).
Demo notes: `docs/demo/add-inventory-sync.md`,
`docs/demo/add-installed-base-read-and-adopt.md`.

## Links

- Contract: `contracts/openapi/simulators/inventory.yaml` (1.1.0)
- Spec deltas: `openspec/changes/archive/2026-12-08-add-inventory-sync/specs/simulators/spec.md`,
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/simulators/spec.md`
- Changes: `openspec/changes/archive/2026-12-08-add-inventory-sync/` (proposal, design §9, tasks,
  `factory/threat-model.md`),
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/` (proposal, design,
  tasks, `factory/threat-model.md`, `factory/test-report.md`)
- ADR: `docs/adr/0008-simulator-deployment-and-run-state.md`;
  `docs/adr/0025-hub-invoke-query-parameter-substitution.md` (the read
  operations' `queryParams` declaration)
- Component: `services/inventory-sync/README.md`
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`