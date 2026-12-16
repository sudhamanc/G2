# `services/integration-hub` — the integration hub (Galaxy's single edge)

The integration hub is Galaxy's **single outbound/inbound edge** between the
platform and every external system (change `add-integration-hub`, change 7 of
the order-walking-skeleton initiative): a versioned, audited **system
registry**, four **generic connector transports** behind one invoke
interface, **JSONata mappings** with a proposed→active lifecycle, a
**callback receiver** with exactly-once completion routing, an **SSRF
pinning guard**, per-system **rate limits**, scheduled **health checks** and
the **onboarding-wizard backend** (OpenAPI upload, mapping proposals, test
call). The showcase's headline promise lives here: a live system is onboarded
through **configuration alone — no code deploy** — and a registry entry flips
from `simulator` to `live` with one PATCH. Change
`add-intake-routing-and-agreement` adds one additive capability (ADR-0018):
**invoke path-parameter substitution**, so a registered operation can express
a read-by-id call — the TMF651 `GET /agreement/{id}` the agreement path reads
at order intake — and the registry's system-kind enum gains `agreement`.

Components never call external systems directly (design D1): orchestration
plan items (change 6) and inventory-sync reach fulfillment, billing and
inventory systems **through this hub**; every inbound completion arrives at
this hub's callback receiver. The hub emits **no bus events** and consumes
none (design D13 — no AsyncAPI contract, no outbox table).

Contracts:
[`contracts/openapi/integration-hub.yaml`](../../contracts/openapi/integration-hub.yaml)
1.1.0 (19 operations, OpenAPI 3.1). Spec delta:
[`openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md`](../../openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md)
(9 requirements / 43 scenarios; delivered behavior now in
[`openspec/specs/integration-hub/spec.md`](../../openspec/specs/integration-hub/spec.md)). Design:
[`openspec/changes/archive/2026-12-08-add-integration-hub/design.md`](../../openspec/changes/archive/2026-12-08-add-integration-hub/design.md).
ADRs:
[0011 — the GALAXY_HUB_SEAM contract](../../docs/adr/0016-galaxy-hub-seam-contract.md),
[0012 — callback completion routing](../../docs/adr/0017-hub-callback-completion-routing.md),
[0018 — invoke path-parameter substitution](../../docs/adr/0018-hub-invoke-path-parameter-substitution.md).

## The 19-operation API surface

One HTTP API (`galaxy-dev-integration-hub`), dispatched by the single router
Lambda entry point `integration_hub.router.handler` (handler-side auth — 401s
keep the TMF `Error` body; unknown routes get a TMF-shaped 404). Three path
families:

**Management** — `/tmf-api/integrationHubManagement/v5` (Cognito JWT; every
operation behind a fail-closed Cedar decision — commands `manageIntegrationSystem`
/ `manageMapping`, reads `viewIntegrationSystem` / `viewMapping`; the read
actions are **not** granted to `customerProjectManager`, F-01):

| Operation | Method + path | Idempotency-Key | Cedar action |
|---|---|---|---|
| `listIntegrationSystem` | `GET /integrationSystem` (`offset`/`limit`, `fields=`, filters `kind`/`mode`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `viewIntegrationSystem` |
| `createIntegrationSystem` | `POST /integrationSystem` → `201` + `Location` | **required** | `manageIntegrationSystem` |
| `getIntegrationSystem` | `GET /integrationSystem/{id}` | n/a (read) | `viewIntegrationSystem` |
| `patchIntegrationSystem` | `PATCH /integrationSystem/{id}` (`application/merge-patch+json`, **closed allow-list** — read-only keys like `version`/`healthStatus`/`id` → 400, TM-IH-25) | optional | `manageIntegrationSystem` |
| `deleteIntegrationSystem` | `DELETE /integrationSystem/{id}` (soft delete — `deleted_at`) | n/a | `manageIntegrationSystem` |
| `listIntegrationSystemVersions` | `GET /integrationSystem/{id}/versions` (the audit trail: actor + changed fields per version) | n/a (read) | `viewIntegrationSystem` |
| `listMapping` | `GET /mapping` (`offset`/`limit`, `fields=`) | n/a (read) | `viewMapping` |
| `createMapping` | `POST /mapping` → `201` (also the **agent-proposal write path** — `status: proposed`) | **required** | `manageMapping` |
| `getMapping` | `GET /mapping/{id}` | n/a (read) | `viewMapping` |
| `createMappingVersion` | `POST /mapping/{id}/versions` (never mutates the old version) | **required** | `manageMapping` |
| `activateMapping` | `POST /mapping/{id}/activate` (from `proposed` only; else 409) | optional | `manageMapping` |
| `retireMapping` | `POST /mapping/{id}/retire` | optional | `manageMapping` |
| `listOpenApiDescription` | `GET /openApiDescription` | n/a (read) | `viewIntegrationSystem` |
| `createOpenApiDescription` | `POST /openApiDescription` → `201` (upload; 1 MiB cap, alias/depth guards — F-05) | **required** | `manageIntegrationSystem` |
| `getOpenApiDescription` | `GET /openApiDescription/{id}` (metadata) | n/a (read) | `viewIntegrationSystem` |
| `getOpenApiDescriptionContent` | `GET /openApiDescription/{id}/content` (explicit `application/yaml`/`application/json` + `X-Content-Type-Options: nosniff` — never `text/html`) | n/a (read) | `viewIntegrationSystem` |
| `createTestCall` | `POST /testCall` (runs the invoke pipeline with the engineer's principal; audited — F-08) | **required** | `manageIntegrationSystem` |

**Seam (Galaxy extensions — not published TMF operations; M2M bearer + the
`hub_caller` gate):**

| Operation | Method + path | Auth |
|---|---|---|
| `invoke` | `POST /invoke` | caller component's M2M bearer; `hub_caller` lookup by `client_id` (`enabled=true`) → else `403 CallerNotRegistered` |
| `poll` | `POST /poll` | same gate as `/invoke` |

**Callback receiver (Galaxy extension):**

| Operation | Method + path | Auth |
|---|---|---|
| `receiveCallback` | `POST /callbacks/{systemId}` | per-entry HMAC (`X-Galaxy-Signature` + `X-Galaxy-Timestamp`) **or** OAuth bearer — **never user tokens** (TM-IH-03: no JWT fallback path exists) |

TMF630 conventions throughout: `id`/`href`/`@type`, paging with totals
headers, top-level-only `fields=`, merge-patch, the TMF `Error` schema,
`X-Correlation-Id` on every request/response.

## The GALAXY_HUB_SEAM contract (ADR-0016)

`GALAXY_HUB_SEAM` is the **consumer-side** toggle (the hub itself has no
feature flags): `stub` = an in-process, test-scoped stand-in that is never
deployed; `http` = the real hub's REST API at `GALAXY_HUB_URL`. The wire
contract is **fixed by the delivered consumer-side adapter**
(`services/inventory-sync/src/inventory_sync/hub_adapter.py` — the only code
that touches the hub):

- `POST {GALAXY_HUB_URL}/invoke` with
  `{systemId, operation, payload, idempotencyKey, correlationId, callbackId?}`
  → `200 {status: completed|accepted|failed, externalRef?, data?,
  error?: {retryable, code, message}}`.
- `POST {GALAXY_HUB_URL}/poll` with
  `{systemId, operation, externalRef, correlationId}` →
  `200 {status: confirmed|pending|failed, data?, confirmedAt?, error?}`.
- Completion of an `accepted` result is delivered to http-mode callers as a
  **signed** `POST {callerCallbackUrl}` with
  `{externalRef, confirmationId, result}` (`X-Galaxy-Signature` =
  HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`, the caller's receiver
  secret; 5-minute replay window on the caller side).

**Every business outcome is a `200` envelope** (design D4): `completed`,
`accepted` and `failed` are all normal results — `failed` carries the
classified error and is **never** an HTTP error, because the delivered seam
maps any `HTTPError` to retryable (a permanent failure must not be retried
forever). Non-200 on the seam is reserved for transport-level faults: `400`
schema, `401` token, `403 CallerNotRegistered`, `500`, `503` (dependency
unavailable — the seam correctly classifies a hub outage as retryable). An
unknown `systemId`/`operation` is a `200 {failed, unknown-system}` business
outcome — never a 404 on the seam (404 only on the management test call).

**Idempotency (D5):** `invoke` and `testCall` are wrapped in the delivered
principal-scoped `IdempotencyGateway` (shared `galaxy-idempotency` table) with
one custom persistence layer: a `failed` result **does not consume the key**
(the caller's retry re-invokes); `completed`/`accepted` results persist
normally (a duplicate returns the original result, no second target call).
The caller's key is additionally **forwarded to the target** as the
`Idempotency-Key` header, and the `correlationId` as `X-Correlation-Id`.

**`callbackId` (durable callers, change 6):** the optional `callbackId` is
honored **only** when the caller's `hub_caller` row has `mode='durable'`
(F-06) — the correlation row's mode always comes from `hub_caller` at invoke
time, never from the request. For an http-mode caller it is ignored (warning
log `callbackId-ignored-http-caller`, never stored, never routed).

## The four connector transports

One `Transport` interface, four plug-ins selected **by data**
(`operation.transport` + `operation.completion` — no code change per system;
new transports are future changes):

| Transport | Selected by | Behavior |
|---|---|---|
| `rest-sync` | `completion: sync` | call → map response → `completed` |
| `rest-callback` | `completion: callback` | call → target returns the external ref (`externalRefPath`) → `accepted`; completion arrives at the receiver |
| `rest-poll` | `completion: poll` | dispatch like `rest-callback` (`accepted`); the status query runs in the `/poll` handler |
| `queue` | `operation.transport: queue` | mapped payload (+ `systemId`/`operation`/`correlationId`/`idempotencyKey`) → SQS `SendMessage` (externalRef = `MessageId`) or EventBridge `PutEvents` (externalRef = event id) → `accepted`; completion arrives later through the receiver |

All `rest-*` calls run through the **SSRF pinning transport** with the
entry's `timeouts`, registry credentials fetched from Secrets Manager inside
the call (never logged), and **at most one immediate connection retry**
(connect phase only — durable steps own all further retries, AGENTS.md §2.4).
Queue destinations are save-time-validated against the account/region-pinned
`galaxy-*` pattern (SQS queue ARN / EventBridge bus name; else `400
InvalidInput` — F-02) and the IAM grants cover exactly those ARNs.

### Error classification

Every outcome is classified retryable or non-retryable (design §3.5); the
caller's durable step owns retries:

| Condition | `code` | Retryable |
|---|---|---|
| Connect-phase failure (after the one immediate retry) | `connection-error` | yes |
| Read/connect timeout | `target-timeout` | yes |
| HTTP 429 (incl. AWS SDK throttling) | `target-429` | yes |
| HTTP 5xx | `target-5xx` | yes |
| Hub rate-limit rejection | `rate-limited` | yes |
| Mapping evaluation timeout | `mapping-timeout` | yes |
| Mapping evaluation error | `mapping-error` | yes |
| Hub dependency unavailable | `hub-unavailable` | yes (surfaced as `503` on the seam) |
| HTTP 4xx (incl. a target's TMF 409) | `target-4xx` | **no** |
| HTTP 3xx (redirects are **never followed** — a redirect to a new host would bypass the SSRF guard) | `target-redirect` | **no** |
| Unknown system / operation | `unknown-system` / `unknown-operation` | **no** |
| SSRF rejection | `ssrf-blocked` | **no** |
| Referenced mapping has no active version | `mapping-not-active` | **no** |
| Duplicate external ref at correlation registration | `duplicate-external-ref` | **no** |
| Invoke path parameter missing/empty in the payload (no request sent) | `missing-path-param` | **no** |

## Invoke path-parameter substitution (ADR-0018)

Additive (`add-intake-routing-and-agreement`): a registered operation can
express a **read-by-id** call. An operation declares
`pathParams: {<pathPlaceholder>: <payloadFieldName>}`; at invoke time the hub
resolves each `{name}` placeholder in `operation.path` from the **request
payload** (pre-request-mapping), stringifies it, URL-encodes it with
`urllib.parse.quote(value, safe="")` (a value can never break out of its path
segment or redirect the call) and substitutes it into the path — **then the
SSRF guard validates the fully-substituted URL** (the host is always the
registry entry's registered base endpoint). Missing or empty (`""`/`null`)
value → `200 {status: "failed", error: {retryable: false,
code: "missing-path-param", …}}` with **no request sent**.

- **Save-time validation** (`registry.py`): a path `{name}` with no matching
  `pathParams` entry, a `pathParams` value that is not a non-empty payload
  field name, or an orphan `pathParams` entry → `400 InvalidInput` naming the
  offending operation; no entry created or changed.
- **Backward compatible:** operations without `pathParams` keep the verbatim
  `baseUrl + path` behavior; the `InvokeRequest` wire shape (ADR-0016) is
  untouched. The poll status path's `{id}` ← external-ref substitution is a
  separate, unchanged mechanism.
- **The target's HTTP status is logged distinctly on failure**, so a
  credential-misconfig 401/403 from a target is alertable to an operator
  (the seam still classifies it as the non-retryable `target-4xx`).
- **First consumer:** the `agreement-system` registry entry's `getAgreement`
  operation (`GET /tmf-api/agreementManagement/v5/agreement/{id}`,
  `pathParams: {id: agreementId}`, completion `sync`) — product-ordering's
  agreement read at order intake.

## Callbacks, correlation and completion routing (ADR-0017)

`POST /callbacks/{systemId}` (design §4.2): system lookup (unknown/deleted →
`404`) → authentication per the entry's `callback` config — `hmac-sha256`
(HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` with the registry
callback secret, constant-time compare, **5-minute replay window**; mismatch
or stale timestamp → `401 InvalidSignature`, no state change) or
`oauth-bearer` (verified against `callback.tokenUrl`, **pinned to the
registered host** and fetched through the SSRF guard — F-04) → operation match
+ external-ref extraction (first non-null `externalRefPath` wins; none →
`400 MissingExternalRef`) → response-mapping validation (failure → `400
InvalidCallbackPayload`, wait not resolved) → correlate + complete.

The completion store (`galaxy-hub-callback-correlation`, DynamoDB, pk
`<systemId>#<externalRef>`, TTL) moves rows through exactly one path
(`pending → completed`, terminal; `audit-only` for late callbacks). The
exactly-once invariant is a conditional write (`WHERE state='pending'`):

- matched `pending` → conditional completion + routing → `200 {result:
  completed}`;
- `completed` (duplicate) → `200 {result: duplicate}`, no side effects;
- missing (late callback) → `PutItem audit-only` → `202 {result:
  stored-for-audit}`; a late correlation registration adopts the stored
  completion immediately (race close — the invoke registers the correlation
  **before** returning, since the target only learns the external ref from
  that response).

**Routing** follows `hub_caller.mode`, never the request: http-mode callers
get the signed completion POST (fast path from the receiver, plus a delivery
sweeper — Scheduler, 1-minute cadence — retrying undelivered completions with
bounded backoff: initial 60 s, coefficient 2, cap 30 min, max 10 attempts,
then `HubDeliveryExhausted` metric + audit); durable-mode callers get their
Durable Functions wait completed via `SendDurableExecutionCallbackSuccess`
with `{kind: "result", …}` (the primitive change 6 reuses for control
commands — inert until change 6 seeds a durable `hub_caller` row).
`confirmationId` (UUIDv4) is generated at completion time and stable across
redeliveries; the caller dedupes on `externalRef`.

## Mappings (JSONata, versioned, data-only)

Versioned JSONata templates (`hub_mapping`, PK `(id, version)`) translate
between TMF/Galaxy models and system payloads. Lifecycle
`proposed → active → retired`; at most one active version per mapping id
(enforced in one transaction). Expressions are **compile-validated at save**
(invalid → `400 InvalidMappingExpression`, the previous active version stays
active) and evaluated at call time with `jsonata-python`'s guardrails
(`timeout=GALAXY_MAPPING_TIMEOUT_MS` default 2000, `stack=500`,
`sequence=100000`) — a guardrail trip fails the call as `mapping-timeout`
(retryable) **before** any transformed payload is sent. Evaluation is
data-only by construction (no network or file access exists in the language);
secrets are injected at the transport layer, never in the mapping input.
Operation mapping refs accept a bare mapping id or `<systemId>/<mappingId>`;
both resolve to the **active** version at call time (no invoke-path cache —
an activation takes effect on the very next call, no deploy).

## SSRF guard (the resolve-validate-pin transport)

Every outbound `rest-*` call and every save-time `baseUrl` validation
(design §5, D8): https only (userinfo and any port other than 443 rejected) →
the host must equal the entry's registered `baseUrl` host (**both** modes —
the entry is the registration) → resolve with `getaddrinfo` and validate
**all** resolved IPs (private, loopback, link-local incl. `169.254.169.254`,
reserved, multicast, unspecified, **plus the explicit deny prefix
`2002::/16`** — 6to4) → connect the socket to the **validated IP** with SNI +
`Host` = the original hostname (closes the DNS-rebinding TOCTOU). Resolution
re-runs **per call** (no DNS cache), no connection reuse across validations,
redirects never followed. A blocked target is rejected **before any network
request**. `auth.tokenUrl` and `callback.tokenUrl` are pinned to the
registered host and fetched through the same guard (F-04).

## Rate limiting and health checks

- **Rate limit (D9):** a per-system token bucket in `galaxy-hub-rate-limit`
  (DynamoDB conditional updates; policy `requestsPerSecond`/`burst` is
  registry data). Over limit → `200 {failed, rate-limited, retryable: true}`
  — the endpoint is never called beyond the limit; the caller's durable step
  retries. Health checks are **exempt** from the bucket (but still
  SSRF-guarded).
- **Health checks (D10):** one EventBridge Scheduler rule at a fixed
  1-minute cadence invokes the health sweeper, which checks each entry whose
  interval is due (default 5 minutes, per-entry data): `GET baseUrl +
  health.path` → 2xx `healthy`, anything else `unhealthy` +
  `HubSystemUnhealthy` metric + warning log. Status is served through the
  registry API; an unhealthy system **never blocks calls**. Interval changes
  take effect on the next tick — no deploy.
- **Inbound notification ingress — accepted rate-limit posture (tm-2,
  add-appointment-flowback):** `POST /notifications/{systemId}` carries **no
  application-level per-route rate limit** — deliberate parity with the
  delivered callback receiver (which the per-system token bucket above does
  not guard either; the bucket guards the hub's *outbound* calls). The
  contract's response table for the route has no `429`, and the design's
  error model maps every failure to a status it declares (404/401/400/503/
  500) — an app-level bucket would have to invent an off-contract status.
  The backstop is **API Gateway stage/route throttling** on the hub HTTP API
  (the gateway's default account-level limits apply; a stage throttle is a
  stack-level option, `infra/` — no code). Floods are **observable**: every
  delivery that passes authentication is audited in `hub_notification`
  (accepted or rejected-mapping, with `payload_hash` and correlation id), so
  a flooding system is visible in the audit table and in the structured logs
  (each rejection logs with its correlation id). Re-deliveries of an
  identical notification are effect-free (the dedupe triple, D4) — a flood
  of identical deliveries cannot amplify into duplicate events. Recorded as
  the 6.3 outcome; the factory's commit message carries the choice.

## The `hub_caller` registry (deploy-time only)

`hub_caller` maps each caller component → completion mode (`durable` |
`http`), callback URL, receiver-secret ARN and M2M client id. It is
**CDK-seeded deploy-time configuration, never runtime data** (a runtime
caller registry would be an unauthenticated redirect surface). Delivered seed:
inventory-sync (http mode — callback URL from its stack output, receiver
secret `galaxy/dev/inventory-sync/callback-hmac`); **product-ordering**
(`add-intake-routing-and-agreement` — http mode for the **synchronous**
agreement read: `callback_url` / receiver-secret null, seeded by
`Galaxy-dev-ProductOrdering`'s `HubCallerSeedFunction` per the m-1338
arbitration, so no CFN cycle); orchestration (durable
mode) arrives with change 6. The seam's `403 CallerNotRegistered` is this
registry's gate.

## Secrets — two namespaces (D12)

- **Hub-managed** (registry auth + inbound callback secrets):
  `galaxy/dev/integration-hub/registry/<systemId>/*` — the hub's
  `GetSecretValue` grant is scoped to that pattern; an entry referencing an
  ARN outside it → `400 InvalidInput`.
- **Caller-owned** (receiver secrets for completion signing):
  `galaxy/dev/<caller>/callback-hmac` — owned by the caller's stack; the
  hub's grant covers the registered ARNs explicitly.

Secret **values** are written straight to Secrets Manager by the operator or
Studio and never displayed back; a registration carrying an inline secret
value → `400 InlineSecretValue`; `assert_no_secrets` guards every log line
and every idempotency-stored response; full payloads are never logged
(redacted summaries + payload hashes). The two legs use distinct secrets — a
compromised registry secret cannot forge caller completions and vice versa.

## Data model

Five DSQL tables (shared cluster, migrations in `migrations/`, all enums
`text` + `CHECK`, `CREATE INDEX ASYNC`, soft delete on `hub_system`):

| Table | Purpose |
|---|---|
| `hub_system` | the current registry entry (the version that determines call behavior, D6); `kind` enum gains `agreement` (`add-intake-routing-and-agreement` — a system that serves TMF651 Agreements; first-class and filterable `?kind=agreement`, not load-bearing for the read itself). The seeded entry `agreement-system` (kind `agreement`, api-key auth, operation `getAgreement`) is registered by `scripts/register-agreement-simulator.py` — the deploy-plan step, repointable to a live URL with no deploy |
| `hub_system_version` | immutable version rows — the audit trail (actor + changed fields); no update path |
| `hub_mapping` | versioned JSONata mappings (`proposed`/`active`/`retired`) |
| `hub_openapi` | upload metadata (the document lives in S3: `galaxy-dev-integration-hub-openapi`, encrypted, public access blocked) |
| `hub_caller` | the CDK-seeded caller registry (above) |

Plus two hub-owned DynamoDB tables (`galaxy-hub-callback-correlation` with
TTL, `galaxy-hub-rate-limit`) and the shared `galaxy-idempotency` table.

## Authentication and authorization

- **Management API:** Cognito JWT (RS256, cached JWKS, `token_use=access`,
  audience = hub client ids + caller M2M client ids) + one fail-closed Cedar
  decision per operation — **reads included** (F-01: the registry exposes
  internal system topology, so `viewIntegrationSystem`/`viewMapping` are
  granted to `integrationEngineer` + admin only; deny → 403 + audit, VP error
  → 503 + audit).
- **Seam:** M2M client-credentials bearer + the `hub_caller` gate.
- **Callback receiver:** per-entry HMAC or OAuth bearer — never user tokens.
- **API Gateway throttling (F-07):** stage default 100 rps/200 burst;
  `/callbacks/*` 20/40; `/invoke` + `/poll` 50/100; management 50/100 — the
  receiver performs a DSQL lookup before authentication, so the ceiling caps
  the unauthenticated cost of that ordering.

## Configuration

Environment variables (set by the `Galaxy-dev-IntegrationHub` stack; no SSM
parameters, no secret values in config, no feature flags — design §8.4):

| Variable | Default | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | stack | DSQL IAM-auth connection (galaxy_common) |
| `GALAXY_HUB_CORRELATION_TABLE` | `galaxy-hub-callback-correlation` | correlation store |
| `GALAXY_HUB_RATE_LIMIT_TABLE` | `galaxy-hub-rate-limit` | token buckets |
| `IDEMPOTENCY_TABLE_NAME` | `galaxy-idempotency` | shared idempotency gateway |
| `GALAXY_OPENAPI_BUCKET` | `galaxy-dev-integration-hub-openapi` | upload store |
| `GALAXY_MAPPING_TIMEOUT_MS` | `2000` | JSONata evaluation guardrail |
| `GALAXY_CORRELATION_TTL_DAYS` | `7` | correlation-store TTL |
| `GALAXY_DELIVERY_BACKOFF_INITIAL_S` / `_MAX_S` / `GALAXY_DELIVERY_MAX_ATTEMPTS` | `60` / `1800` / `10` | delivery sweeper bounds |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | Identity stack | JWT verification |
| `GALAXY_HUB_AUDIENCE_CLIENT_IDS` | ComponentIdentities output | additional M2M audience entries (merged with `GALAXY_AUTH_AUDIENCE`) |
| `GALAXY_VP_POLICY_STORE_ID` | Identity stack | Cedar policy store |
| `GALAXY_POLICY_FORCE_FAIL` | never set | **test-only** fail-closed toggle |

The health sweeper additionally reads the DSQL connection vars; the delivery
sweeper reads `GALAXY_HUB_CORRELATION_TABLE`, the DSQL vars (it resolves
`hub_caller` rows) and the receiver-secret ARNs.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test`. The contract suite (Schemathesis
against `contracts/openapi/integration-hub.yaml`), the security suite
(F-01…F-08 + TM-IH-03/TM-IH-25) and the local integration suite (against the
test-scoped stub target `services/integration-hub-stub`) live under
`tests/contract/`, `tests/security/` and `tests/integration/` at the repo
root. The real-AWS suite (`tests/integration/test_integration_hub_dev.py`,
task 8.4) runs **after deploy**.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3j, §5).
Demo script: `docs/demo/add-integration-hub.md`.

## TM-IH-26 forward obligation (agents/MCP)

The hub's OpenAPI contract is kept strictly TMF630-conformant on the
management API (Galaxy extensions clearly marked) so it **doubles as the
future integration-onboarding agent's MCP tool surface** via AgentCore
Gateway without rework. When that agent lands:

- **uploaded OpenAPI descriptions and tool outputs are untrusted content**
  (prompt-injection safe — the same rule as every agent input);
- the agent's **only write path is `POST /mapping {status: proposed}`** —
  proposals are stored `proposed` and usable only after a human
  integration-engineer activates them (design D7); the agent never activates,
  never patches registry entries and never touches the database directly.

## Seams for later changes (not built here)

- **Change 6 (orchestration):** plan-item durable executions invoke through
  the seam with `callbackId`; the hub completes their waits via the durable
  completion primitive (§4.5 of the design). The IAM grants and the durable
  `hub_caller` seed arrive with change 6.
- **Change 8 (simulators):** the Cosmos/OSO/NRM/inventory simulators are
  registered as ordinary registry entries (their own OpenAPI specs, vendor-like
  auth). The test-scoped stub target (`services/integration-hub-stub`) is
  **retired or absorbed** when they land — it must never become a de-facto
  simulator.
- **Change 9 (Studio):** the registry/mapping/onboarding screens consume this
  management API; live updates are a UI concern (AppSync Events), not a hub
  event.

## Links

- Contract: `contracts/openapi/integration-hub.yaml` (1.1.0)
- Spec deltas: `openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md`,
  `openspec/changes/add-intake-routing-and-agreement/specs/integration-hub/spec.md`
- Changes: `openspec/changes/archive/2026-12-08-add-integration-hub/`,
  `openspec/changes/add-intake-routing-and-agreement/` (proposal, design,
  tasks, `factory/threat-model.md`, `factory/test-report.md`)
- ADRs: `docs/adr/0016-galaxy-hub-seam-contract.md`,
  `docs/adr/0017-hub-callback-completion-routing.md`,
  `docs/adr/0018-hub-invoke-path-parameter-substitution.md`
- Runbook (agreement-system registry, repoint-to-live):
  `docs/runbooks/intake-routing-and-agreement.md`
- Skill: `.opencode/skills/galaxy-integration-hub` (registry shape, control
  vocabulary, live-onboarding demo path)