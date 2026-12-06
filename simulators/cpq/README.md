# CPQ simulator (`simulators/cpq`)

The platform's **first delivered simulator** (ADR-0008, change
`add-cpq-simulator`): a deployable stand-in for the sales CPQ system. It
submits multi-site, template-built, idempotent **TMF622 v5 `ProductOrder`**
resources to a configurable order-intake target over sync REST and an async
channel, recording every submission.

Position in the roadmap: change 3 of 9 in `order-walking-skeleton`. The
simulator is an **external system** — it deploys with its own API endpoint so a
future integration-hub registry entry (change 7) can point at it by URL with no
code change, and change 9 repoints its `targetUrl` config at the real
product-ordering endpoint (change 4) with no simulator change.

Key properties:

- **TMF622 as a client.** The simulator *sends* `ProductOrder` (and
  `CancelProductOrder`) resources; it does not own a TMF622 server API.
  Recorded request bodies validate against the published TMF622 v5 schema.
- **Scripted, deterministic scenarios.** Seven seeded, data-defined scripts;
  a seeded RNG decides failures and latencies, so the same seed replays the
  same outcome pattern.
- **Configurable without redeployment.** Scenario, seed, latency, failure
  rate, retry policy, target and channel are runtime configuration through the
  control API.
- **No events.** The simulator emits and consumes nothing — it is a pure
  client (no outbox, no hub registration, no AsyncAPI contract).

## Deployment

Stack `Galaxy-dev-CpqSimulator` (design §6b):

| Construct | Notes |
|---|---|
| `galaxy-dev-cpq-simulator` HTTP API | base path `/_sim/cpq`, route `ANY /_sim/cpq/<proxy+>`, **authorizer seam deliberately unset** (handler-side auth) |
| `CpqSimulatorApiFunction` | Python 3.13 Lambda, handler `cpq_simulator.router.handler`, **timeout 300 s** |
| `cpq-simulator-state` | DynamoDB on-demand, PK `pk` / SK `sk`, GSI `gsi1`, TTL on `ttl` |
| `SeedFunction` + `Custom::GalaxyCpqSimulatorSeed` | get-or-create of config + 7 scenarios + 3 templates at deploy time (never overwrites an existing item, so a redeploy cannot wipe operator config) |

Deploy order: `Foundation → Identity → ComponentIdentities → CpqSimulator →
OrderIntakeStub` (`docs/runbooks/deploy-dev.md` §3h).

## Control API — 11 operations

Contract: [`contracts/openapi/simulators/cpq.yaml`](../../contracts/openapi/simulators/cpq.yaml)
(OpenAPI 3.1, TMF630 style — `id`/`href`/`@type`, `offset`/`limit` with
`X-Total-Count`/`X-Result-Count`, `fields=`, the TMF `Error` schema,
`Idempotency-Key` on commands, `X-Correlation-Id` everywhere). Kept strictly
conformant so it doubles as the future AgentCore Gateway MCP tool surface
without rework.

| Operation | Method + path | Notes |
|---|---|---|
| `getConfig` | `GET /config` | current run configuration |
| `putConfig` | `PUT /config` | closed payload; invalid → 400, previous config kept |
| `selectScenario` | `PUT /scenario` | `{scenario}`; unknown → 400 |
| `listScenarios` | `GET /scenarios` | the seven seeded scenario scripts |
| `listOrderTemplate` | `GET /templates` | paging + `fields=` |
| `getOrderTemplate` | `GET /templates/{id}` | unknown → 404 |
| `createSubmission` | `POST /submissions` → `201` + `Location` | the submission trigger; **`Idempotency-Key` required** |
| `listSubmission` | `GET /submissions` | paging + `fields=` + filters |
| `getSubmission` | `GET /submissions/{id}` | unknown → 404 |
| `resetSimulator` | `POST /reset` | clear history + restore seeded state |
| `seedSimulator` | `POST /seed` | idempotent (re)create of seeded data |

**Auth (design D7):** handler-side Cognito JWT (RS256, cached JWKS,
`token_use=access`, audience = the PKCE web client) plus a handler-side
`"admin" in caller.roles` check — no new role, no new Cedar policy. Missing or
invalid token → TMF-shaped `401`; authenticated non-admin → `403`; both with no
state change. An M2M token fails the audience check → `401 InvalidAudience`.

### Two-layer idempotency

The two idempotency layers are **distinct**:

1. **Control command** — `POST /submissions` requires an `Idempotency-Key`
   header (AGENTS.md §8.2). A duplicate control call returns the original
   submission record via the delivered `IdempotencyGateway` (principal-scoped);
   a concurrent duplicate still in progress → `503 CommandInProgress`.
2. **Target-facing identity** — the submission itself carries an
   `externalId` + `Idempotency-Key` to the order-intake target, stable across
   retries. A deduplicating target therefore sees exactly one order per
   identity, even when attempts are retried.

Identity resolution (design §3.1): scenario `repeat-last` reuses the most
recent prior submission's identity (nothing to duplicate → 400); else the
trigger's explicit `externalId`/`idempotencyKey`; else derived deterministically
as `cpq-<templateId>-<counter>` / `cpq-key-<templateId>-<counter>` from the
atomic `submissionCounter`.

## Scenarios — seven seeded scripts

Each scenario is a data-defined script (a `SCENARIO#<name>` item), stored like
templates. One trigger produces exactly one submission record.

| Scenario | Template | Kind | Identity | Injection (latency / failure) |
|---|---|---|---|---|
| `happy` | `tpl-ott-dia-3site` | order | new | 0 / 0 |
| `invalid-payload` | `tpl-ott-dia-3site-invalid` | order | new | 0 / 0 |
| `duplicate-submission` | `tpl-ott-dia-3site` | order | **repeat-last** | 0 / 0 |
| `revision` | `tpl-ott-dia-revision` | order | new (requires `relatedOrderId`) | 0 / 0 |
| `cancellation` | *(none — built in code)* | **cancellation** (requires `relatedOrderId`) | new | 0 / 0 |
| `slow` | `tpl-ott-dia-3site` | order | new | **2000 ms** / 0 |
| `downstream-error` | `tpl-ott-dia-3site` | order | new | 0 / **100 %** |

**Injection resolution:** the effective per-attempt latency / failure rate is
the config override (`latencyMs` / `failureRate` non-null) when set, else the
scenario default — so switching to `slow` carries its latency, while
`failureRate: 100` applies over any scenario.

**Seeded RNG (design §3.2).** Each attempt's outcome is derived from
`random.Random(f"{seed}|{scenario}|{counter}|{attempt}")`: one uniform draw
decides the injected failure (`u × 100 < failureRate`), a second decides the
planned latency. No wall-clock or unseeded randomness outside this path, so
the recorded outcome pattern — per-attempt log, final `status`, `attempts` —
is a pure function of `(seed, scenario, counter, attempt, failureRate,
latencyMs)`: **same seed replays identically** (asserted on recorded fields,
never wall-clock).

- **Injected failure:** the attempt fails as a synthetic downstream error
  (503 / timeout) **without a real HTTP call**, recorded `injected: true`. The
  target sees only the attempts the RNG marks successful.
- **Injected latency:** the attempt sleeps the planned latency, then makes the
  real call.

## Order templates — three seeded rows

Seeded at deploy time (CFN Provider onEvent, get-or-create); **data, not
code** — new order shapes are new template rows (design §4).

| id | Shape |
|---|---|
| `tpl-ott-dia-3site` | three-site happy order: 3 `place` entries, `productOrderItem[]` with `action: add`, product refs with characteristics, `relatedParty[]`, `billingAccount`, requested dates, `externalId` array |
| `tpl-ott-dia-3site-invalid` | same, but one `productOrderItem` **omits `product`** — trips the stub's minimal validation → TMF 400 naming the item |
| `tpl-ott-dia-revision` | `action: modify` items + an `orderRelationship` carrying `{{relatedOrderId}}` — the revision/supplement shape |

The builder deep-copies the template, substitutes `{{externalId}}` /
`{{relatedOrderId}}`. Server-assigned TMF622 fields (`state`, `creationDate`)
are never stamped — product-ordering's closed create/cancel payloads reject
them (board m-0280 / m-0283). Cancellation needs no template —
`build_cancel_product_order(related_order_id)` builds the fixed
`CancelProductOrder` shape in code.

## Submission behaviour

`POST /submissions` executes synchronously inside one Lambda invocation
(design D3, §5):

1. auth + admin gate;
2. load config + scenario script; resolve effective latency / failure rate /
   identity;
3. **write the submission record (`status: pending`) before the first
   attempt** — history survives a timeout;
4. atomically increment `submissionCounter`;
5. attempt loop: build the order → fetch the M2M token → call the target →
   apply injection → retry per policy;
6. finalise the record (`status`, `responseStatus`, `responseBody`, `orderId`,
   `attempts`, `attemptLog`);
7. return `201` with the record — **regardless of the target's verdict** (a
   rejection is `status: rejected` carrying the target's TMF `Error` body, not
   an API error).

Target paths are fixed TMF630 paths appended to the configured **base** URL:
`/tmf-api/productOrderingManagement/v5/productOrder` and
`.../cancelProductOrder`.

**Retry policy (design §3.3).** `maxAttempts` 1–5 (default 3),
`initialIntervalMs` 100–10000 (default 500), `backoffCoefficient` 1.0–3.0
(default 2.0), `maxIntervalMs` 1000–30000 (default 5000). Backoff before
attempt *n*: `min(initial × coefficient^(n-1), max)`. **Retryable** (same
`externalId` + `Idempotency-Key`): 5xx, timeouts, connection errors, 429.
**Non-retryable:** 4xx — a target 400 is recorded `rejected`, retry policy not
applied. Exhaustion → `failed`.

**Async channel (design D5, §5.3).** Config `{"mode": "sync"}` or
`{"mode": "async", "kind": "sqs" | "eventbridge", "target": "<queue URL | bus
ARN>"}`. The async message carries the **same** `ProductOrder` body,
`externalId` and `Idempotency-Key` (SQS message attributes +
`X-Correlation-Id`; EventBridge `DetailType`
`cpq-simulator.ProductOrderSubmission` — a delivery transport, not a hub
event). The record marks `channel: async` and the acceptance; the
target-side outcome is the target's business. The stub wires SQS; the
EventBridge kind is config-validated and unit-tested.

**Bounded-injection budget — the API Gateway caveat (design › Bounded-injection
budget).** The Lambda timeout is 300 s; the budget guard rejects a config whose
worst-case total `maxAttempts × (latencyMs + readTimeoutMs) + Σ backoff`
exceeds **270 s** (300 − 30 s margin) with a 400. **However**, the API Gateway
HTTP API integration timeout is capped at **30 s** (an AWS hard limit), so a
config whose worst-case total exceeds ~30 s (e.g. a 60 s single-attempt
latency) returns a gateway `504` on the submission call even though the Lambda
completes. History survives the gateway timeout (record written before the
first attempt, updated per attempt) — retrieve the outcome from
`GET /submissions/{id}`. Demo configs (`slow` = 2 s, `downstream-error` with
short backoffs) stay well under 30 s.

**Config bounds (design › Error model).** `latencyMs` 0–60000 or null;
`failureRate` 0–100 or null; `readTimeoutMs` 1000–30000; retry fields per
§3.3. Invalid config → TMF `400 InvalidInput` naming the field, **previous
config remains in effect**. Server-managed keys (`submissionCounter`, identity
fields) are rejected on `PUT /config` (mass-assignment guard).

## SSRF guard

The target URL is admin-configurable — an SSRF-shaped surface. `url_guard.py`
(design §8) enforces, on **every config write and every submission**
(defense in depth; DNS can change between the two):

- scheme must be `https`;
- the host must not be an IP literal in a blocked range, and **every resolved
  address** (`getaddrinfo`) must be public — blocked: `127.0.0.0/8`,
  `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16` (includes
  the metadata endpoint `169.254.169.254`), `fc00::/7`, `::1`, `fe80::/10`;
- **fail closed** on any resolution failure → `400 InvalidInput`.

No host allow-list by default — the stub and the future product-ordering
endpoint are both public API Gateway URLs, so no legitimate target is blocked.
Redirects are disabled on the target call (a 3xx is not followed — the M2M
Bearer cannot be redirected to another host).

## M2M identity seam

Outbound identity is a **dedicated M2M client** (design D8, §9; ADR-0008
decision 4), provisioned by the `Galaxy-dev-ComponentIdentities` registry
stack (`SIMULATOR_REGISTRY`, separate from the hub's publisher registry so the
client id does not join the hub audience):

- client `galaxy-dev-cpq-simulator-m2m`; secret written straight to Secrets
  Manager at `galaxy/dev/cpq-simulator/m2m-client-secret` (name only — the
  value never appears in code, config, submission records or logs);
- at submission time `m2m.py` reads the secret, exchanges it at
  `GALAXY_AUTH_TOKEN_ENDPOINT` (client-credentials grant) and caches the token
  55 min per warm environment; the secret and token are never stored or
  returned;
- the stub receiver (and, in change 4, the real product-ordering) lists the
  simulator's client id in its audience.

## Configuration (environment variables)

Set by the `Galaxy-dev-CpqSimulator` stack (design › Configuration):

| Variable | Purpose |
|---|---|
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` | JWT verification (JWKS derived from the issuer when unset) |
| `GALAXY_AUTH_AUDIENCE` | the PKCE web client id — the control-API audience |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange for the target |
| `CPQ_STATE_TABLE_NAME` | the `cpq-simulator-state` table |
| `GALAXY_CPQ_M2M_CLIENT_ID` | the dedicated target-facing M2M client (ComponentIdentities output — consumed, not provisioned) |
| `GALAXY_CPQ_M2M_SECRET_NAME` | the M2M secret name (default `galaxy/dev/cpq-simulator/m2m-client-secret`) |

Secrets: `galaxy/dev/cpq-simulator/m2m-client-secret` — Secrets Manager only,
no SSM parameters. **Runtime configuration** (scenario, seed, latency, failure
rate, retry policy, read timeout, target, channel) lives in the `CONFIG#current`
item, changed through the control API — it is **not** environment
configuration.

## Run state — `cpq-simulator-state` (DynamoDB)

Single on-demand table, PK `pk` (S) / SK `sk` (S), TTL on `ttl` (design §2a):

| `pk` | `sk` | Contents | TTL |
|---|---|---|---|
| `CONFIG#current` | `META` | run configuration + server-managed `submissionCounter` | none |
| `TEMPLATE#<id>` | `TEMPLATE` | a seeded order template | none |
| `SCENARIO#<name>` | `SCENARIO` | a seeded scenario script | none |
| `SUBMISSION#<id>` | `SUBMISSION` | a submission record (request payload, response, order id, attempt log) | 30 days |

- **GSI `gsi1`** (`entity` + `created_at` epoch millis): time-ordered index for
  the paginated submission collection (newest-first); `X-Total-Count` is a
  `Select = COUNT` query on the same GSI.
- **Atomic partial updates, no OCC:** `PUT /config` updates only config fields;
  the trigger increments `submissionCounter` with a DynamoDB atomic counter
  (`if_not_exists + 1`, `ReturnValues = ALL_NEW`), so concurrent triggers
  cannot lose an increment.
- **Reset** deletes all `SUBMISSION` items and restores `CONFIG`; `/seed`
  re-runs the get-or-create seed.

## Run and test locally

From this directory (the uv workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (fakes/moto — no AWS)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

From the repo root: `npm run test` runs this workspace's pytest among all
workspaces.

**Real-AWS legs run after deploy** (moto cannot catch IAM gaps):

- contract tests (Schemathesis against `cpq.yaml`) — task 7.1;
- determinism and TMF622-conformance tests — tasks 7.2/7.3;
- security tests (`tests/security/`) — task 7.4;
- the real-AWS integration suite `tests/integration/test_cpq_simulator_dev.py`
  against the deployed stack + stub — task 7.5, run after deploy
  (`docs/runbooks/deploy-dev.md` §3h).

## Links

- Contract: [`contracts/openapi/simulators/cpq.yaml`](../../contracts/openapi/simulators/cpq.yaml)
- Design: [`openspec/changes/add-cpq-simulator/design.md`](../../openspec/changes/add-cpq-simulator/design.md)
- Spec delta: `openspec/changes/add-cpq-simulator/specs/simulators/`
- ADR: [`docs/adr/0008-simulator-deployment-and-run-state.md`](../../docs/adr/0008-simulator-deployment-and-run-state.md)
- Order-intake stub (the target until change 4): [`tests/stubs/order-intake/README.md`](../../tests/stubs/order-intake/README.md)
- Demo script: [`docs/demo/add-cpq-simulator.md`](../../docs/demo/add-cpq-simulator.md)
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) (§3h, §5)