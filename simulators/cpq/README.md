# CPQ simulator (`simulators/cpq`)

The platform's **first delivered simulator** (ADR-0008, change
`add-cpq-simulator`): a deployable stand-in for the sales CPQ system. It
submits multi-site, template-built, idempotent **TMF622 v5 `ProductOrder`**
resources to a configurable order-intake target over sync REST and an async
channel, recording every submission. Change `add-intake-routing-and-agreement`
extends it to **also stand in for the external agreement system**: a
TMF651-conformant Agreement **read surface** (seeded agreements with
contracted values, state-changeable and registry-repointable without
redeployment) plus agreement-aware order templates (agreement-path,
mis-routed, over-quantity) so the intake routing and agreement paths are
demoable and testable. Change `allow-retired-versions-for-lifecycle-orders`
adds the five `retired-*` templates and scenario scripts (lifecycle-demo legs
of the action-aware retired-version rule — see
[The `retired-*` lifecycle-demo legs](#the-retired--lifecycle-demo-legs-allow-retired-versions-for-lifecycle-orders)).
Change `add-project-hierarchy-model` adds the two **project-hierarchy order
templates** — an agreement-path **umbrella** order and a **child** order with
the parent/agreement/project references (see
[The project-hierarchy templates](#the-project-hierarchy-templates-add-project-hierarchy-model)).

Position in the roadmap: change 3 of 9 in `order-walking-skeleton`. The
simulator is an **external system** — it deploys with its own API endpoint so a
future integration-hub registry entry (change 7) can point at it by URL with no
code change, and change 9 repoints its `targetUrl` config at the real
product-ordering endpoint (change 4) with no simulator change.

Key properties:

- **TMF622 as a client.** The simulator *sends* `ProductOrder` (and
  `CancelProductOrder`) resources; it does not own a TMF622 server API.
  Recorded request bodies validate against the published TMF622 v5 schema.
  Its **server** surface is the TMF651 Agreement read API (the agreement
  system stand-in) and the admin control API.
- **Scripted, deterministic scenarios.** Twelve seeded, data-defined scripts;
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
| `galaxy-dev-cpq-simulator` HTTP API | control base path `/_sim/cpq`, route `ANY /_sim/cpq/<proxy+>`; **plus** the agreement read-surface route `/tmf-api/agreementManagement/v5/{proxy+}` → the same Lambda (`add-intake-routing-and-agreement`); **authorizer seam deliberately unset** (handler-side auth) |
| `CpqSimulatorApiFunction` | Python 3.13 Lambda, handler `cpq_simulator.router.handler`, **timeout 300 s** |
| `cpq-simulator-state` | DynamoDB on-demand, PK `pk` / SK `sk`, GSI `gsi1`, TTL on `ttl` |
| `galaxy/dev/cpq-simulator/api-key` | Secrets Manager — the agreement read surface's `X-Api-Key` value (the registration script mirrors it into the hub-managed registry namespace; least-privilege `GetSecretValue` scoped to this ARN only) |
| `SeedFunction` + `Custom::GalaxyCpqSimulatorSeed` | get-or-create of config + 12 scenarios + 17 templates + 3 demo agreements at deploy time (never overwrites an existing item, so a redeploy cannot wipe operator config) |

Deploy order: `Foundation → Identity → ComponentIdentities → CpqSimulator →
OrderIntakeStub` (`docs/runbooks/deploy-dev.md` §3h).

## Control API — 13 operations

Contract: [`contracts/openapi/simulators/cpq.yaml`](../../contracts/openapi/simulators/cpq.yaml)
1.1.0 (OpenAPI 3.1, TMF630 style — `id`/`href`/`@type`, `offset`/`limit` with
`X-Total-Count`/`X-Result-Count`, `fields=`, the TMF `Error` schema,
`Idempotency-Key` on commands, `X-Correlation-Id` everywhere). Kept strictly
conformant so it doubles as the future AgentCore Gateway MCP tool surface
without rework.

| Operation | Method + path | Notes |
|---|---|---|
| `getConfig` | `GET /config` | current run configuration |
| `putConfig` | `PUT /config` | closed payload; invalid → 400, previous config kept; gains `agreementReads` (failure injection for the agreement surface) |
| `selectScenario` | `PUT /scenario` | `{scenario}`; unknown → 400 |
| `listScenarios` | `GET /scenarios` | the twelve seeded scenario scripts |
| `listOrderTemplate` | `GET /templates` | paging + `fields=` |
| `getOrderTemplate` | `GET /templates/{id}` | unknown → 404 |
| `createSubmission` | `POST /submissions` → `201` + `Location` | the submission trigger; **`Idempotency-Key` required**; optional `templateId` override |
| `listSubmission` | `GET /submissions` | paging + `fields=` + filters |
| `getSubmission` | `GET /submissions/{id}` | unknown → 404 |
| `resetSimulator` | `POST /reset` | clear history + restore seeded state (incl. the demo agreements; `agreementsSeeded` in the result) |
| `seedSimulator` | `POST /seed` | idempotent (re)create of seeded data (incl. the demo agreements) |
| `seedAgreement` | `POST /agreements` → `201` + `Location` | seed one TMF651 Agreement (full document: status, engaged parties, period, items with contracted values); duplicate id → `409` (**Galaxy extension**, admin JWT) |
| `setAgreementState` | `PUT /agreements/{id}/state` | change an agreement's `status` without redeployment; unknown id → `404` (**Galaxy extension**, admin JWT) |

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

## Scenarios — twelve seeded scripts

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
| `retired-disconnect` | `tpl-retired-disconnect` | order | new | 0 / 0 |
| `retired-change` | `tpl-retired-change` | order | new | 0 / 0 |
| `retired-new-sales` | `tpl-retired-new-sales` | order | new | 0 / 0 |
| `retired-revision` | `tpl-retired-revision-modify` | order | new (requires `relatedOrderId`) | 0 / 0 |
| `retired-revision-rejected` | `tpl-retired-revision-add` | order | new (requires `relatedOrderId`) | 0 / 0 |

The five `retired-*` legs (`allow-retired-versions-for-lifecycle-orders`)
exercise the **action-aware retired-version rule** end to end — see
[The `retired-*` lifecycle-demo legs](#the-retired--lifecycle-demo-legs-allow-retired-versions-for-lifecycle-orders)
below. All five are deterministic (no injection); the rejected legs follow the
`invalid-payload` precedent — the target's TMF 400 is recorded
(`status: rejected`), never retried.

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

## Order templates — seeded rows

Seeded at deploy time (CFN Provider onEvent, get-or-create); **data, not
code** — new order shapes are new template rows (design §4). The table lists
the templates this README's change history delivered; the installed-base
change additionally seeds `tpl-lifecycle-change-active|unknown|terminated` and
`tpl-adoption-migration-50` (documented in
[`docs/demo/add-installed-base-read-and-adopt.md`](../../docs/demo/add-installed-base-read-and-adopt.md)).

| id | Shape |
|---|---|
| `tpl-ott-dia-3site` | three-site happy order: 3 `place` entries, `productOrderItem[]` with `action: add`, product refs with characteristics, `relatedParty[]`, `billingAccount`, requested dates, `externalId` array |
| `tpl-ott-dia-3site-invalid` | same, but one `productOrderItem` **omits `product`** — trips the stub's minimal validation → TMF 400 naming the item |
| `tpl-ott-dia-revision` | `action: modify` items + an `orderRelationship` carrying `{{relatedOrderId}}` — the revision/supplement shape |
| `tpl-agreement-5site` | **agreement-path** (`add-intake-routing-and-agreement`): carries `agreementReference` → `agr-1`, quantity 3 within the contracted 5, requested completion inside the agreement term → accepted with the reference + validation results recorded |
| `tpl-misrouted-12site` | 12 sites, **no** agreement reference — fires the site-count routing rule (`siteCount gt 10`) → recorded `rejected` with the target's `400 IntakeRoutingRejected`, never retried |
| `tpl-agreement-overqty` | agreement-path, quantity 8 > the contracted 5 → recorded `rejected` with the target's `400 ContractedValueViolation` (both values enumerated), never retried |
| `tpl-retired-disconnect` | **lifecycle-demo** (`allow-retired-versions-for-lifecycle-orders`): one item, `action: delete`, citing the lifecycle-demo spec (retired by the demo runbook) → accepted lifecycle (disconnect) order |
| `tpl-retired-change` | same shape, `action: modify` → accepted lifecycle (change) order |
| `tpl-retired-new-sales` | same shape, `action: add` → recorded `rejected` with the target's TMF 400 naming item/version/state/reason, never retried |
| `tpl-retired-revision-modify` | same shape, `action: modify` + an `orderRelationship` carrying `{{relatedOrderId}}` (`supplements`) → accepted revision leg |
| `tpl-retired-revision-add` | same shape, `action: add` + the same supplements relationship → rejected revision leg (the original order untouched) |
| `tpl-umbrella-order` | **project hierarchy** (`add-project-hierarchy-model`): **agreement-path umbrella order** — carries the TMF651 `agreementReference` (`agr-1`) **only** (no `parentOrderReference`, no `projectReference`), **three sites** (`site-a`/`site-b`/`site-c`), quantity 3 within `agr-1`'s contracted 5 → accepted as the project's **umbrella order**; its sites register **unreleased** |
| `tpl-child-order` | **project hierarchy** (`add-project-hierarchy-model`): **child order** naming the released site `site-a` — carries the **parent-order reference** (the umbrella order supplied as `{{relatedOrderId}}`), the **parent's agreement** `agr-1` and the **project reference** (the fixed demo project id, re-pointed at the created project — board m-0281 precedent) → validated against the parent, the project and the site's release state at intake |

The agreement-path templates carry the `agreementReference` extension on the
simulator's TMF622 `ProductOrder` subset, name the demo customer `cust-1` (a
party to the seeded agreements) and reference product specification `ps-1`
(the catalog-validation seed must have `ps-1` active). The builder
deep-copies the template, substitutes `{{externalId}}` /
`{{relatedOrderId}}`. Server-assigned TMF622 fields (`state`, `creationDate`)
are never stamped — product-ordering's closed create/cancel payloads reject
them (board m-0280 / m-0283). Cancellation needs no template —
`build_cancel_product_order(related_order_id)` builds the fixed
`CancelProductOrder` shape in code. A submission can override the scenario's
template with an explicit `templateId` on `POST /submissions`.

### The `retired-*` lifecycle-demo legs (allow-retired-versions-for-lifecycle-orders)

The five `retired-*` templates exercise the platform's **action-aware
retired-version rule** at order intake: a `retired` catalog version is
accepted for lifecycle items (`modify`/`delete`) and rejected for new-sales
items (`add`/`noChange`).

- All five cite the **lifecycle-demo product specification** —
  `LIFECYCLE_DEMO_PRODUCT_SPEC_ID` = `ee2ff0aa-fe4d-5c52-a316-25bac14436df`
  (hard-coded literal + keep-in-sync comment with
  `product_catalog.seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID`, the
  `AGREEMENT_DEMO_PRODUCT_SPEC_ID` pattern) — seeded **active** at version 1
  by `Galaxy-dev-ProductCatalog`'s ContentSeed, with the single required
  characteristic `bandwidthMbps` (integer, 10–1000). The templates submit
  `bandwidthMbps: 1000` (valid).
- Each template is the delivered template shape: `{{externalId}}`, Site A /
  `site-a`, customer `customer-a` "Acme Enterprises", `ba-acme`, requested
  dates — with one item under the leg's `action`; the two revision templates
  carry the `supplements` `orderRelationship` with `{{relatedOrderId}}`.
- **The demo runbook retires the spec through the delivered TMF620 transition
  before the `retired-*` legs run** (retirement is terminal — a re-run finds
  it already `retired`, the PATCH 409 is skipped). The lifecycle legs are safe
  in either state; the new-sales leg only demonstrates the rejection **after**
  retirement — the runbook sequences the steps
  ([`docs/demo/allow-retired-versions-for-lifecycle-orders.md`](../../docs/demo/allow-retired-versions-for-lifecycle-orders.md)).
- The dedicated spec keeps the demo's retirement from breaking the
  `happy`/agreement scenarios, which reference the existing seed specs.

### The project-hierarchy templates (add-project-hierarchy-model)

The two `tpl-*` hierarchy templates (task 5.1) are the **demonstration
mechanism** for the release-driven project hierarchy (baseline §0 — the
requirement is the platform's behaviour, not the simulator's):

- **`tpl-umbrella-order`** — an agreement-path **umbrella order**: the TMF651
  `agreementReference` (`agr-1`) only, **no** `parentOrderReference` and **no**
  `projectReference`, three sites (`site-a`/`site-b`/`site-c`), quantity 3
  within `agr-1`'s contracted 5, the demo customer `cust-1` and the seeded
  agreement-demo product spec. Accepted as the project's umbrella order; its
  sites register **unreleased** (product-ordering › Umbrella orders expose a
  rolled-up status).
- **`tpl-child-order`** — a **child order** naming the released site `site-a`:
  the **parent-order reference** (the builder's `{{relatedOrderId}}`
  placeholder — the umbrella order the trigger names), the **parent's
  agreement** `agr-1` and the **project reference**. The project id is the
  fixed demo value `HIERARCHY_DEMO_PROJECT_ID`; the project is created when
  the umbrella order is accepted (project-management generates its id), so a
  demo or test **re-points the template row at the project it created** (the
  template-row-update precedent, board m-0281 — data, not code). Validated at
  intake against the parent, the project and the site's release state
  (product-ordering › Child orders reference the agreement, parent order and
  project).

Both templates seed idempotently through the delivered `SEED_TEMPLATES` /
`seed_all` mechanism and are listed by the template surface; a submission can
select one with an explicit `templateId` on `POST /submissions`.

## TMF651 agreement read surface (the agreement-system stand-in)

`add-intake-routing-and-agreement`: the simulator additionally stands in for
the **external agreement system** that product-ordering reads at intake.

- **Surface:** `GET /tmf-api/agreementManagement/v5/agreement` (paginated
  collection, TMF630 totals headers) and `GET /tmf-api/agreementManagement/v5/agreement/{id}`
  (unknown id → TMF `404`), at the same API endpoint as the control API but
  on its own route family.
- **Auth — independently enforced:** the read surface uses the
  `agreementApiKey` scheme (`X-Api-Key`, value read from
  `galaxy/dev/cpq-simulator/api-key`); the control surface the admin JWT.
  Neither falls through to the other (threat-model build-verification point
  5) — an admin JWT is refused on the read surface and an API key on the
  control API.
- **Seeded agreements** (re)created by `/seed` and `/reset`
  (`agreementsSeeded` in the result): `agr-1` (active, contracted quantity 5
  for `ps-1`, period ending 2027-06-30), `agr-2` (suspended), `agr-3` (names
  `cust-1`). Stored in the state table under `pk = AGREEMENT#<id>`,
  `sk = AGREEMENT`.
- **State and content changeable without redeployment:** `seedAgreement`
  (`POST /_sim/cpq/agreements`, duplicate id → `409`) and `setAgreementState`
  (`PUT /_sim/cpq/agreements/{id}/state`) — so a demo or test can suspend an
  agreement, seed an ad-hoc one, or re-point the hub registry entry at a live
  system with no simulator change (design › Migration Plan step 5; the
  registry entry is the repoint seam).
- **Failure injection:** config `agreementReads: {mode: ok|fail|timeout,
  latencyMs?}` drives the platform's clean-failure path (a `fail`/`timeout`
  read → hub `failed` → intake `503 AgreementSystemUnavailable`, nothing
  stored).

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

Secrets: `galaxy/dev/cpq-simulator/m2m-client-secret` and
`galaxy/dev/cpq-simulator/api-key` (the agreement read surface's `X-Api-Key`
value, verified against with a `GetSecretValue` grant scoped to that exact
ARN) — Secrets Manager only, no SSM parameters. The registration script
(`scripts/register-agreement-simulator.py`) mirrors the api-key into the
hub-managed registry namespace
`galaxy/dev/integration-hub/registry/agreement-system/api-key` so the hub and
the simulator agree on the key. **Runtime configuration** (scenario, seed,
latency, failure rate, retry policy, read timeout, target, channel,
`agreementReads`) lives in the `CONFIG#current`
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
| `AGREEMENT#<id>` | `AGREEMENT` | a TMF651 agreement served by the read surface (`add-intake-routing-and-agreement`) | none |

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

- Contract: [`contracts/openapi/simulators/cpq.yaml`](../../contracts/openapi/simulators/cpq.yaml) (1.1.0)
- Design: [`openspec/changes/archive/2026-12-06-add-cpq-simulator/design.md`](../../openspec/changes/archive/2026-12-06-add-cpq-simulator/design.md)
- Spec deltas: `openspec/changes/archive/2026-12-06-add-cpq-simulator/specs/simulators/`
  (delivered behavior now in `openspec/specs/simulators/`),
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/specs/simulators/spec.md`
- Changes: `openspec/changes/archive/2026-12-06-add-cpq-simulator/`,
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/` (agreement surface,
  seeding/state control, agreement-aware templates),
  `openspec/changes/archive/2026-12-23-allow-retired-versions-for-lifecycle-orders/` (the
  `retired-*` templates/scenarios),
  `openspec/changes/archive/2026-12-29-add-project-hierarchy-model/` (the umbrella/child order
  templates — a demonstration mechanism only, baseline §0; the requirement is
  the platform's behaviour, so the change carries no `simulators` spec delta)
- ADR: [`docs/adr/0008-simulator-deployment-and-run-state.md`](../../docs/adr/0008-simulator-deployment-and-run-state.md)
- Order-intake stub (the target until change 4): [`tests/stubs/order-intake/README.md`](../../tests/stubs/order-intake/README.md)
- Agreement-system registration script: [`scripts/register-agreement-simulator.py`](../../scripts/register-agreement-simulator.py)
- Runbook (rule configuration, registry repoint-to-live): [`docs/runbooks/intake-routing-and-agreement.md`](../../docs/runbooks/intake-routing-and-agreement.md)
- Demo scripts: [`docs/demo/add-cpq-simulator.md`](../../docs/demo/add-cpq-simulator.md),
  [`docs/demo/add-intake-routing-and-agreement.md`](../../docs/demo/add-intake-routing-and-agreement.md),
  [`docs/demo/allow-retired-versions-for-lifecycle-orders.md`](../../docs/demo/allow-retired-versions-for-lifecycle-orders.md),
  [`docs/demo/add-project-hierarchy-model.md`](../../docs/demo/add-project-hierarchy-model.md)
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) (§3h, §3t, §5)