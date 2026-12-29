# OSO fulfillment simulator

Stands in for the **connectivity fulfillment system** — DIA, SD-WAN and
broadband circuits (`add-fulfillment-simulators`). A deployable stand-in for a
real external system: it exposes a **vendor-style API in its own resource
shapes (deliberately not Galaxy TMF shapes)** with a published OpenAPI
description, accepts circuit provisioning work requests referencing an order
item and a site, tracks each work item through plausible status transitions
only, delivers **signed callbacks** to the integration hub's callback
receiver, and keeps completed work retrievable by polling.

It is a thin shell over the shared engine
[`packages/fulfillment-core`](../../packages/fulfillment-core/README.md),
parameterized by `OSO_PROFILE` (provisioning jobs, `pj-` ids, the OSO status
vocabulary, the `PROVISIONING_FAILED` failure code, 9 seeded work types). The
Cosmos simulator (`simulators/cosmos`) is the same engine in the OTT-security
voice.

- Package: `galaxy-oso-simulator` · import name: `oso_simulator`
- Contract: `contracts/openapi/simulators/oso.yaml` (13 operations — 4 vendor
  + 9 control)
- Spec: `openspec/specs/simulators/` (delta:
  `openspec/changes/archive/2026-12-23-add-fulfillment-simulators/specs/simulators/spec.md`)
- Design: `openspec/changes/archive/2026-12-23-add-fulfillment-simulators/design.md` (§3
  scenarios, §5 delivery, §7 seed/reset, §8 config, §9 stack, §16 env)
- Stack: `Galaxy-dev-OsoSimulator` (`infra/lib/fulfillment-simulator-stack.ts`)
- Deploy runbook: `docs/runbooks/deploy-dev.md` §3r · demo:
  `docs/demo/add-fulfillment-simulators.md`

## The API surface (13 operations)

### Vendor surface — `/v1/*` (authenticated with `X-Api-Key`)

The registry entry's api-key secret value, checked **constant-time**
(`hmac.compare_digest`); missing/wrong → vendor-style `401`, no record, no
state change. The key value lives only in Secrets Manager.

| Operation | Path | Notes |
|---|---|---|
| `acceptSimProvisioningJob` | `POST /v1/provisioningJobs` | **Idempotent on `Idempotency-Key`** — a re-sent request returns the original work item; a failed accept does not consume its key. Returns `201` with the external reference (`provisioningJobId`) and initial status `pending` |
| `listSimProvisioningJobs` | `GET /v1/provisioningJobs` | Paginated; filters `orderItemRef`, `siteRef`, `status` (materialized), `workType`; `createdAt` descending |
| `getSimProvisioningJob` | `GET /v1/provisioningJobs/{id}` | The pollable status — materialized from the persisted plan (plausible transitions only; never skips) |
| `cancelSimProvisioningJob` | `POST /v1/provisioningJobCancellations` | In-flight → `200` cancelled (+ callback suppressed); settled → `409` naming the state, outcome unchanged; unknown → `404` |

Work-request body (closed): `workType` (a seeded name, e.g.
`dia-activation`), `orderItemRef`, `siteRef` (all required), optional
`relatedWorkRef` (must resolve) and `parameters` (opaque vendor payload).
Errors are vendor-shaped `{error: {code, reason}}` — `INVALID_REQUEST` 400,
`UNAUTHORIZED` 401, `NOT_FOUND` 404, `STATE_CONFLICT` 409,
`TEMPORARILY_UNAVAILABLE` 503 (retryable; the hub classifies 5xx/429/timeouts
retryable).

### Control surface — `/_sim/oso/*` (Cognito JWT + the `admin` role)

Handler-side Cognito JWT (RS256 against cached JWKS, `token_use=access`,
audience = the PKCE web client — control admins are humans; the gateway
authorizer seam is deliberately unset so 401s keep the TMF `Error` body).
Missing/invalid token → `401`; authenticated non-admin → `403`; both with
**no state change**. The api-key never authorizes the control surface.

| Operation | Path | Notes |
|---|---|---|
| `getSimOsoConfig` | `GET /_sim/oso/config` | The live config incl. the read-only counters |
| `putSimOsoConfig` | `PUT /_sim/oso/config` | Merge semantics; invalid body → TMF `400`, **previous config remains in effect** |
| `listSimOsoScenarios` | `GET /_sim/oso/scenarios` | The six scenarios + their parameters/descriptions |
| `listSimOsoWorkTypes` | `GET /_sim/oso/workTypes` | The seeded work-type catalog |
| `getSimOsoWorkType` | `GET /_sim/oso/workTypes/{name}` | One work type |
| `seedSimOso` | `POST /_sim/oso/seed` | Re-runs the get-or-create seed (idempotent) |
| `resetSimOso` | `POST /_sim/oso/reset` | Clears run state; **preserves `callbackUrl`** (only an explicit `PUT {"callbackUrl": null}` clears it) |
| `listSimOsoWorkRecords` | `GET /_sim/oso/workRecords` | Paginated work/callback history with `X-Total-Count`/`X-Result-Count` |
| `getSimOsoWorkRecord` | `GET /_sim/oso/workRecords/{id}` | One record (live status for in-flight work) |

Control reads support `fields=` with per-resource allow-lists; unknown
attributes → TMF `400`; required identity fields are never dropped.

## Scripted scenarios (six)

Selected per run through the control API; **deterministic under a fixed seed**
(the same seed + scenario produce the same outcome pattern on replay —
seeded default `demo-seed-1`):

| Scenario | What it does |
|---|---|
| `happy-path` | Accepts; completes via the plausible progression; signed completion callback after `callbackDelayMs` (default 500 ms) |
| `partial-failure` | Per-site outcome from the seeded draw keyed `(seed, scenario, siteRef)` vs threshold 0.5 (the draw is the same derivation as Cosmos; the failure code is `PROVISIONING_FAILED`) |
| `timeout` | Persists the work first, then holds the response `timeoutHoldMs` (default 20 000 ms); the caller's read timeout fires first; the same-key retry returns the original |
| `late-callback` | Completes on schedule; the callback is delivered after a configured (unbounded) delay — exercises the platform's polling fallback |
| `rejection-after-accept` | Accepts, then fails the work in flight (~2 s after the last intermediate status) with `PROVISIONING_FAILED` + a signed failure callback — the deliberate failure Act 3 recovers from with saga compensation |
| `fail-first-succeeds-on-retry` | The first call for a key answers 503; the same-key retry is accepted and the work completes |

The `failureRate` overlay (0–100%) rejects a percentage of **calls** with 503
(keyed on the call counter — a rejected call never poisons its idempotency
key); it never alters `rejection-after-accept`'s deterministic failure.

Mid-run switches apply to **subsequent accepts** — in-flight works keep their
persisted plans (accepted under the old config). `callbackUrl` is the
exception: read at delivery time, so a repoint applies to every undelivered
callback.

## Callback delivery (ADR-0021 two lanes)

On completion or failure the dispatcher delivers a callback to the configured
`callbackUrl` (the hub's `/callbacks/{systemId}` receiver):

- **Fast lane** — at accept, when the callback is due within 900 s, a delayed
  `{workId}` message on the `oso-simulator-callbacks` queue.
- **Backstop lane** — a Scheduler `rate(1 minute)` scan covers every due
  callback of **any** delay size (including the unbounded `late-callback`
  delays).
- The body is the work resource verbatim (`provisioningJobId` at the root —
  the hub's `externalRefPath`), signed `X-Galaxy-Signature` = HMAC-SHA256
  over `"<epochSeconds>.<rawBody>"` with the registry entry's callback-hmac
  secret (read at delivery time, never logged). The hub resolves the durable
  wait **exactly once** (duplicate → `200` no-op).
- **M-1 hardening:** an early-surfacing fast-lane message performs **no POST**
  and leaves the work `scheduled` (the dispatcher re-checks the due time and
  materializes a terminal status before sending).
- `callbackUrl` unset (the seeded default) → callbacks are held
  `suppressed` at delivery; a later repoint does not resurrect them.
- Delivery is bounded (5 attempts), conditional-marked (lane overlap is a
  no-op), and url-guarded at write **and** every send (fail closed).

## Seeded data

- **9 work types** (data, not code — new work shapes are seeded
  configuration): `dia-*`, `sdwan-*`, `broadband-*` × `activation` /
  `termination` / `amend` (categories `dia` / `sdwan` / `broadband`). Each
  carries a status progression over the OSO vocabulary
  (`pending → accepted → designed → in-progress → completed` for
  activations; terminations/amends use shortened plausible progressions),
  demo-pacing step durations (~9–13 s full progression) and a description.
- **Default config** (identical for both simulators): scenario `happy-path`,
  seed `demo-seed-1`, `latencyMs` 0, `failureRate` 0, `callbackDelayMs` 500,
  `callbackUrl` **null** (fail-safe — callbacks are not delivered until an
  operator points them), `timeoutHoldMs` 20000.
- The deploy-time seed is a CFN Provider get-or-create: `CONFIG#global` is
  created **only if absent** — **a redeploy never wipes an operator's
  configuration**. `POST /_sim/oso/seed` re-runs the same logic.
- **Reset** (`POST /_sim/oso/reset`) deletes every run item (works, indexes,
  records, idempotency, fail-seen), restores the seeded config **except
  `callbackUrl`** (preserved), and re-puts the definitions. A subsequent
  `workRecords` read returns an empty collection with `X-Total-Count` 0.

## Configuration

Environment variables (per-stack values; the complete set):

| Var | Function | Value |
|---|---|---|
| `GALAXY_AUTH_ISSUER` | router | `https://cognito-idp.us-east-2.amazonaws.com/<userPoolId>` |
| `GALAXY_AUTH_JWKS_URL` | router | `<issuer>/.well-known/jwks.json` |
| `GALAXY_AUTH_AUDIENCE` | router | the PKCE web client id (admin humans; no M2M — the simulators are targets, not clients) |
| `SIM_STATE_TABLE_NAME` | router, dispatcher, seed | `oso-simulator-state` |
| `SIM_SYSTEM_ID` | router, dispatcher, seed | `oso` |
| `SIM_API_KEY_SECRET_ARN` | router | the api-key secret ARN |
| `SIM_CALLBACK_QUEUE_URL` | router | `oso-simulator-callbacks` |
| `SIM_CALLBACK_HMAC_SECRET_ARN` | dispatcher | the registry callback-hmac secret ARN |
| `SIM_MAX_DELIVERY_ATTEMPTS` | dispatcher | `5` |

No SSM parameters, no feature flags. **Secrets** (names only — values live
only in Secrets Manager):

- `galaxy/dev/oso-simulator/api-key` — the simulator's own copy; the registry
  entry's `auth.secretArn` points at it (generated placeholder at deploy; set
  the real value via Studio/console; rotation is a secret update only).
- `galaxy/dev/integration-hub/registry/oso/callback-hmac` — the
  **hub-managed namespace**, created by this stack until the hub takes
  ownership (forward obligation: the hub must **adopt, not duplicate**).

**Split-secret IAM grants:** the router role reads the **api-key secret
only** (it never signs); the dispatcher role reads the **callback-hmac secret
only** (never the api-key, never any receiver secret); the seed function has
`GetItem`+`PutItem` only. No M2M client, no ComponentIdentities entry, no
hub-event permissions (the simulators publish **no hub events**).

The registry system id `oso` is **assumed** — change 9
(`wire-walking-skeleton-demo`) owns registration; if the id differs, only the
secret path and the registry entry change (configuration, no simulator
change).

## Running and testing locally

```bash
# shell tests (conformance suite against OSO_PROFILE + shell + dispatcher wiring)
uv run pytest simulators/oso/tests

# lint / format / types
uv run ruff check simulators/oso
uv run ruff format --check simulators/oso
uv run mypy --strict simulators/oso/src
```

Contract (Schemathesis against the published YAML) and security suites live
at the repo root: `tests/contract/test_oso_simulator_contract.py`,
`tests/security/test_fulfillment_simulator_security.py`. The deploy-gated
real-AWS suite is `tests/integration/test_fulfillment_simulators_dev.py`
(`@pytest.mark.cloud`, runs after the deploy with `GALAXY_RUN_CLOUD_TESTS=1`).
Coverage at delivery: `oso_simulator` 92% lines (threshold 80%).
