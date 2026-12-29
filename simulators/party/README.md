# party simulator (`simulators/party`)

The **customer source-of-truth stand-in** (ADR-0008 shape, change
`add-party-account`): a deployable vendor-style API holding seeded, mutable
customers, party roles and billing accounts that the `party-account`
component's projection sync pulls from. Platform reference resolution works
against it with **no code change**, and swapping it for a live party system is
a **configuration change** — the sync's `PARTY_SYSTEM_BASE_URL` (D10).

Key properties:

- **Two surfaces.** A **vendor-style data API** (unauthenticated — it stands in
  for a real source-of-truth API reachable over the public internet) and an
  **admin-protected control API** (`/_sim/party/*` — handler-side Cognito JWT +
  the delivered `admin` role; no new role, no new Cedar policy).
- **Scripted, deterministic scenarios** — `happy`, `stale-data`, `down` —
  switched **mid-run with no redeployment**.
- **Mutable data** — create, rename (including party-role characteristics), so
  sync pickup and event emission are demonstrable.
- **No events.** The simulator emits and consumes nothing — it is a pure
  source of truth that the platform pulls from (no AsyncAPI contract).
- **No M2M client** — it makes no outbound calls.

Contract: [`contracts/openapi/simulators/party.yaml`](../../contracts/openapi/simulators/party.yaml)
(OpenAPI 3.1; the published description is the machine-readable contract a live
party system with the same shape would satisfy). Spec delta:
[`openspec/changes/archive/2026-12-08-add-party-account/specs/simulators/spec.md`](../../openspec/changes/archive/2026-12-08-add-party-account/specs/simulators/spec.md).

## Data API — vendor-style, unauthenticated

Base paths `/customers`, `/partyRoles`, `/billingAccounts`. Resource shapes are
the simulator's own (not TMF); errors are vendor-style. Lookup by id and by
external identifier (`?externalId=` filter on the listings — the on-demand
refresh's single-customer lookup), mutation, state retention between calls.

| Operation | Method + path | Notes |
|---|---|---|
| `listSimCustomers` | `GET /customers` (`externalId` filter, `offset`/`limit`) | the full listing the scheduled sweep pulls |
| `createSimCustomer` | `POST /customers` → `201` | closed payload; unknown key → vendor 400 |
| `getSimCustomer` | `GET /customers/{id}` | unknown id → vendor 404 |
| `updateSimCustomer` | `PUT /customers/{id}` | mutable fields incl. **rename**; `id`/`externalId` not mutable |
| `listSimPartyRoles` | `GET /partyRoles` (same conventions) | |
| `createSimPartyRole` | `POST /partyRoles` | |
| `getSimPartyRole` | `GET /partyRoles/{id}` | |
| `updateSimPartyRole` | `PUT /partyRoles/{id}` | mutable fields incl. name, role, **characteristics** (the party-role attribute-change event source) |
| `listSimBillingAccounts` | `GET /billingAccounts` (same conventions) | |
| `createSimBillingAccount` | `POST /billingAccounts` | |
| `getSimBillingAccount` | `GET /billingAccounts/{id}` | |
| `updateSimBillingAccount` | `PUT /billingAccounts/{id}` | |

## Control API — admin-protected (`/_sim/party`)

Every control operation requires an authenticated caller holding the `admin`
role (verified `cognito:groups` claim; missing claim → fail closed). Missing or
invalid token → TMF-shaped `401`; authenticated caller without `admin` →
TMF-shaped `403`; both with **no state change**.

| Operation | Method + path | Notes |
|---|---|---|
| `getSimConfig` | `GET /_sim/party/config` | current run configuration |
| `putSimConfig` | `PUT /_sim/party/config` | closed payload `{scenario, latencyMs, failureRate, seed}`; `failureRate` outside 0–100, negative `latencyMs` or unknown `scenario` → TMF `400` naming the field, **previous config retained** |
| `listSimScenarios` | `GET /_sim/party/scenarios` | the scripted scenarios |
| `seedSimulator` | `POST /_sim/party/seed` | idempotent get-or-create (never overwrites an existing config or clears live records) |
| `resetSimulator` | `POST /_sim/party/reset` | the explicit clear: delete-and-reseed |

## Scenarios

| Scenario | Data-API behavior |
|---|---|
| `happy` (default) | serves the **live** records |
| `stale-data` | serves the **seed snapshots** (serve-seed): a customer renamed *before* the scenario was selected returns its **pre-rename** record — the platform's detectable-staleness demo |
| `down` | rejects every data call with a vendor-style error and no data — the source-outage demo (party-account records a failed sync run; last-known-good stays intact) |

The scenario is run state in the `CONFIG` item; `PUT /_sim/party/config` takes
effect for subsequent calls — **no redeployment**, including mid-run switches.

## Seeded demo data (demo-key alignment)

Seeded at deploy time by the `Custom::GalaxyPartySimulatorSeed` custom
resource (idempotent get-or-create; a redeploy cannot wipe operator config):

| Kind | Records |
|---|---|
| customers | `customer-a` "Acme Enterprises", `customer-b` "Globex Corporation" — **external ids aligned with the identity-access demo customer keys** (D7/ADR-0011), so the delivered PM→customer-A assignment scopes party-account's data with no change to identity-access |
| party roles | `ext-party-3` "Site Contact — Acme HQ" (`siteContact`, customer-a, characteristics `{email}`) |
| billing accounts | `ba-77` "Acme Enterprises — Billing" (customer-a) |

The seed snapshots (`SEED#*` items) are **never mutated** — the `stale-data`
serve-seed source.

## Deployment

Stack `Galaxy-dev-PartySimulator` (design › §8/§9):

| Construct | Notes |
|---|---|
| `galaxy-dev-party-simulator` HTTP API | **authorizer seam deliberately unset** (handler-side auth, D8); default stage throttle |
| `PartySimulatorApiFunction` | Python 3.13 Lambda, handler `party_simulator.router.handler` |
| `party-simulator-state` | DynamoDB on-demand single table (PK `pk` / SK `sk`, GSI `gsi1` on `entity` + `created_at`): `CONFIG#current`, `SEED#*` snapshots, live `CUSTOMER#`/`PARTY_ROLE#`/`BILLING_ACCOUNT#` records |
| `SeedFunction` + `Custom::GalaxyPartySimulatorSeed` | get-or-create of the seed snapshots + default config at deploy time |
| IAM | least privilege — DynamoDB on the state table only; no M2M, no DSQL, no Verified Permissions, no VPC |

Deploy order: `Foundation → Identity → ComponentIdentities → EventHub →
PartySimulator → PartyAccount` (`docs/runbooks/deploy-dev.md` §3j). The
simulator is independent of everything beyond Identity (the control-API auth).

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (moto for DynamoDB)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3j, §5).
Demo notes: [`docs/demo/add-party-account.md`](../../docs/demo/add-party-account.md).