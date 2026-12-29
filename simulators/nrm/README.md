# `simulators/nrm` — the NRM simulator (the billing system of record stand-in)

Stands in for **Netcracker Revenue Management** with a deliberately
**vendor-style** API (its own shapes, vendor-style errors — the integration
hub's JSONata mappings do the TMF666/TMF678 translation, exactly as for
Cosmos/OSO). NRM is not built here: Galaxy integrates and simulates it. The
simulator is registered in the hub registry as the entry `nrm-simulator`
(**kind `billing`**) pointing at its own deployed URL, so switching the
registry entry to a live NRM is configuration only — no platform deploy.

Delivered by change `add-nrm-simulator-and-billing-bridge`; deployed to dev as
`Galaxy-dev-NrmSimulator` (HTTP API + router Lambda, own DynamoDB state table,
two Secrets Manager secrets). It publishes **no** hub events (CPQ precedent) —
confirmations go through the response or the signed callback only.

Contract: [`contracts/openapi/simulators/nrm.yaml`](../../contracts/openapi/simulators/nrm.yaml).
Spec: `openspec/specs/simulators/spec.md`. Design:
`openspec/changes/archive/2026-12-12-add-nrm-simulator-and-billing-bridge/design.md` §9.

## Two surfaces

### Vendor data API (`/v1/...`, `X-Api-Key` auth)

The registry entry's API key (header `X-Api-Key`; value only in Secrets
Manager — missing or wrong key → vendor-style 401). Errors are vendor-shaped
`{error: {code, reason}}` — `CHARGE_START_REJECTED`, `NRM_UNAVAILABLE`,
`UNAUTHORIZED`, `NOT_FOUND`, `INVALID_REQUEST`, `CHARGE_ALREADY_STOPPED`.

| Route | Behavior |
|---|---|
| `GET /v1/billingAccounts[/{id}]` | the seeded demo accounts `ba-77`, `ba-88` (paginated) |
| `POST /v1/charges` | charge start — **`Idempotency-Key` required**; 201 `{chargeId, status: "pending", …}`; the confirmation arrives via the signed callback after `callbackDelayMs` |
| `POST /v1/charge-stops` | charge stop — **`Idempotency-Key` required**; 200 `{chargeId, status: "stopped", stoppedAt}` — the response **is** the confirmation (sync completion) |
| `GET /v1/charges/{id}` | status read — the hub's **poll target** (the `late-confirmation` path) |
| `GET /v1/charges` | listing — filters `orderItemRef` / `billingAccountId` / `status`, `offset`/`limit` + totals headers |

### Control API (`/_sim/nrm/...`, admin Cognito JWT)

Admin-protected (the admin user's JWT — no new Cedar policy, ADR-0008); TMF-shaped
errors. An invalid config change is rejected with 400 and the **previous
configuration stays in effect**.

| Route | Behavior |
|---|---|
| `GET /_sim/nrm/config` \| `PUT /_sim/nrm/config` | the run configuration: `scenario`, `seed`, `latencyMs`, `failureRate`, `callbackDelayMs`, `callbackUrl` — changed **without redeployment**; mid-run switching takes effect for subsequent calls |
| `GET /_sim/nrm/scenarios` | the five scripted scenarios |
| `POST /_sim/nrm/seed` | (re)seed the demo billing accounts |
| `POST /_sim/nrm/reset` | delete all run state, restore the seeded default config + accounts — the charge history then returns `X-Total-Count` 0. **`callbackUrl` is preserved** (it is environment wiring, not run state; only an explicit `PUT {"callbackUrl": null}` clears it) |
| `GET /_sim/nrm/chargeRecords[/{id}]` | the **charge history** — paginated, totals headers, filters `kind` / `status` / `orderItemRef` (the "exactly one charge" assertions) |

## The five scripted scenarios

| Scenario | Charge start behavior | Confirmation | Platform path exercised |
|---|---|---|---|
| `happy` | 201 + charge (`pending`) | signed callback after `callbackDelayMs` (default 500 ms) | the happy path: accept → sent → confirmed → `active` |
| `slow` | high injected latency (`latencyMs`, default 16000 ms — beyond the hub's 15 s read timeout) | the call times out at the hub; a same-key retry returns the original | retryable timeout → bounded retries, at most one confirmed change |
| `reject-charge-start` | vendor-style 409 `CHARGE_START_REJECTED` (non-empty reason), no charge created | none | rejection → bounded retries → failed + fallout |
| `late-confirmation` | 201 + charge (`pending`) immediately | callback after `callbackDelayMs` configured **longer than the platform's confirmation deadline** (scenario default 180000 ms) | the polling fallback retrieves the confirmation |
| `down` | vendor-style 503 `NRM_UNAVAILABLE` on every data call | none | retryable failure → bounded retries → failed + fallout; no state changes |

`stopCharge`: `happy` / `slow` / `late-confirmation` stop normally;
`reject-charge-start` rejects stops too (switch it back before the stop leg);
`down` rejects everything.

## State, determinism and idempotency

Run state lives in the simulator-owned DynamoDB single table
`nrm-simulator-state` (on-demand + TTL, nobody else reads it): `CONFIG#global`,
`ACCOUNT#<id>`, `CHARGE#<chargeId>`, `CHARGEIDX#orderitem#<orderItemRef>` (the
order-item index), `RECORD#<recordId>` (the charge history), `IDEM#<key>` (the
idempotency records).

- **Deterministic replay:** a seeded RNG derived from
  `(seed, scenario, charge_counter, attempt)` decides injected latencies and
  failure-rate outcomes; **charge ids are deterministic**
  (`ch-<sha256(seed|orderItemRef|kind)[:12]>`) — the same seed + scenario
  replays the same outcome pattern.
- **Idempotent application:** `POST /v1/charges` and `POST /v1/charge-stops`
  record `(idempotencyKey → original result)`; a duplicate with the same key
  returns the **original** result and applies nothing — the platform's retries
  with the same key never double-bill. A duplicate charge start for the same
  `orderItemRef` under a *different* key is also guarded (the order-item index
  resolves the existing active charge and returns it).
- **Resettable history:** `reset` clears every row; `chargeRecords` is the
  audit trail of what was applied.

## Callback signing and the `callbackUrl` guard

In callback mode (charge start) and under `late-confirmation`, after
`callbackDelayMs` the simulator POSTs the confirmation to `callbackUrl` (the
hub's callback receiver), signing `X-Galaxy-Signature` = HMAC-SHA256 over
`"<timestamp>.<body>"` with the **registry entry's callback secret** in the
hub-managed namespace `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac`
— exactly like a real system would. `X-Galaxy-Timestamp` is **Unix epoch
seconds** (the format the hub's receiver parses and replay-windows). The
simulator's role reads **only** this
secret and its own API key — **never** the receiver secret
`galaxy/dev/billing-bridge/callback-hmac` that authenticates confirmations to
billing-bridge's callback route (TM-IS-01 split-secret topology).

`callbackUrl` is validated with the CPQ `url_guard` pattern at **config-write
and at every callback-send**: https-only; IP literals and every resolved
address in private/link-local/metadata ranges (127/8, 10/8, 172.16/12,
192.168/16, 169.254/16, fc00::/7, ::1, fe80::/10) are rejected; redirects are
re-validated; resolution failure **fails closed** (config write rejected with
400, previous config stays; send-time failure aborts the callback and is
logged).

## Configuration

Set by the `Galaxy-dev-NrmSimulator` stack:

| Variable | Purpose |
|---|---|
| `SIM_STATE_TABLE_NAME` | the `nrm-simulator-state` run-state table |
| `SIM_API_KEY_SECRET_ARN` | the simulator's API key (`galaxy/dev/nrm-simulator/api-key`, mirrored into the registry namespace by `scripts/register-nrm-simulator.py`) |
| `SIM_CALLBACK_HMAC_SECRET_ARN` | the **registry entry's** callback secret (hub-managed namespace — never the receiver secret) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` | the control API's admin-JWT check |

## Run and test locally

```bash
# unit tests
uv run pytest simulators/nrm/tests -q

# contract tests (Schemathesis against the simulator contract)
uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q
```

The local WSGI harness for the contract suite is
`tests/contract/nrm_simulator_wsgi.py`. Demo walkthrough:
`docs/demo/add-nrm-simulator-and-billing-bridge.md`.

## Links

- Contract: `contracts/openapi/simulators/nrm.yaml`
- Spec: `openspec/specs/simulators/spec.md` · change:
  `openspec/changes/archive/2026-12-12-add-nrm-simulator-and-billing-bridge/`
- Registry registration: `scripts/register-nrm-simulator.py`
- Consumer: [`services/billing-bridge/README.md`](../../services/billing-bridge/README.md)