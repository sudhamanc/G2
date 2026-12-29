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
Change `add-installed-base-read-and-adopt` adds the sibling capability
(ADR-0025): **invoke query-parameter substitution**, so a registered operation
can express a filtered, paginated collection read — the TMF637/638/639 reads
the installed-base surface rides. Change `add-capability-registry` adds the
**capability routing registry** (ADR-0037): three Galaxy-extension TMF630
resource families — `capability`, `capabilityAdapter` and `capabilityRoute` —
plus the side-effect-free `capabilityResolution` query, so fulfillment-pattern
call steps invoke an abstract capability resolved by deterministic,
effective-dated context routing, with a built-in per-capability manual
fallback.

Components never call external systems directly (design D1): orchestration
plan items (change 6) and inventory-sync reach fulfillment, billing and
inventory systems **through this hub**; every inbound completion arrives at
this hub's callback receiver. The hub emitted **no bus events** for its whole
delivered life (design D13) — change `add-appointment-flowback` reverses that
fact, scoped to one inbound surface: a registered system can deliver
appointment scheduling notifications to `POST /notifications/{systemId}`, and
the hub maps, dedupes and publishes **exactly one TMF646-named event per
accepted notification** under the hub source (ADR-0030;
[Inbound appointment notifications](#inbound-appointment-notifications-adr-0030)
below). The hub still consumes no events.

Contracts:
[`contracts/openapi/integration-hub.yaml`](../../contracts/openapi/integration-hub.yaml)
1.3.0 (33 operations, OpenAPI 3.1) and
[`contracts/asyncapi/integration-hub.yaml`](../../contracts/asyncapi/integration-hub.yaml)
(the two hub-produced event channels — new with `add-appointment-flowback`).
Spec deltas:
[`openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md`](../../openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md)
(9 requirements / 43 scenarios; delivered behavior now in
[`openspec/specs/integration-hub/spec.md`](../../openspec/specs/integration-hub/spec.md))
and
[`openspec/changes/archive/2026-12-28-add-appointment-flowback/specs/integration-hub/spec.md`](../../openspec/changes/archive/2026-12-28-add-appointment-flowback/specs/integration-hub/spec.md)
(3 ADDED requirements / 8 scenarios — the notification ingress) and
[`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/integration-hub/spec.md`](../../openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/integration-hub/spec.md)
(1 ADDED requirement / 6 scenarios — query-parameter substitution) and
[`openspec/changes/archive/2026-12-29-add-capability-registry/specs/integration-hub/spec.md`](../../openspec/changes/archive/2026-12-29-add-capability-registry/specs/integration-hub/spec.md)
(the capability routing registry — ADDED requirements only). Designs:
[`openspec/changes/archive/2026-12-08-add-integration-hub/design.md`](../../openspec/changes/archive/2026-12-08-add-integration-hub/design.md)
and
[`openspec/changes/archive/2026-12-28-add-appointment-flowback/design.md`](../../openspec/changes/archive/2026-12-28-add-appointment-flowback/design.md)
and
[`openspec/changes/archive/2026-12-29-add-capability-registry/design.md`](../../openspec/changes/archive/2026-12-29-add-capability-registry/design.md).
ADRs:
[0016 — the GALAXY_HUB_SEAM contract](../../docs/adr/0016-galaxy-hub-seam-contract.md),
[0017 — callback completion routing](../../docs/adr/0017-hub-callback-completion-routing.md),
[0018 — invoke path-parameter substitution](../../docs/adr/0018-hub-invoke-path-parameter-substitution.md),
[0025 — invoke query-parameter substitution](../../docs/adr/0025-hub-invoke-query-parameter-substitution.md),
[0030 — inbound notifications published as TMF646 events](../../docs/adr/0030-hub-inbound-notifications-published-as-tmf646-events.md),
[0037 — capability registry and effective-dated routing](../../docs/adr/0037-capability-registry-and-effective-dated-routing-in-integration-hub.md).

## The 33-operation API surface

One HTTP API (`galaxy-dev-integration-hub`), dispatched by the single router
Lambda entry point `integration_hub.router.handler` (handler-side auth — 401s
keep the TMF `Error` body; unknown routes get a TMF-shaped 404). Four path
families:

**Management** — `/tmf-api/integrationHubManagement/v5` (Cognito JWT; every
operation behind a fail-closed Cedar decision — commands
`manageIntegrationSystem` / `manageMapping` / `manageCapabilityRouting` (the
capability-routing commands), reads `viewIntegrationSystem` / `viewMapping` /
`viewCapabilityRouting` (the capability-routing config reads), resolution
`resolveCapability`; the read actions are **not** granted to
`customerProjectManager`, F-01):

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

The 12 capability-routing operations (`capability`, `capabilityAdapter`,
`capabilityRoute`, `capabilityRoute/{id}/versions`, `capabilityResolution`)
are described in [Capability routing registry](#capability-routing-registry-add-capability-registry)
below.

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

**Notification receiver (Galaxy extension — `add-appointment-flowback`, ADR-0030):**

| Operation | Method + path | Auth |
|---|---|---|
| `receiveNotification` | `POST /notifications/{systemId}` | the **same** per-entry callback verification (shared `verify_inbound` helper — one implementation, two routes; never user tokens) |

TMF630 conventions throughout: `id`/`href`/`@type`, paging with totals
headers, top-level-only `fields=`, merge-patch, the TMF `Error` schema,
`X-Correlation-Id` on every request/response.

## Capability routing registry (`add-capability-registry`)

Additive (ADR-0037): three Galaxy-extension TMF630 resource families under the
existing management base `/tmf-api/integrationHubManagement/v5`, served by the
same router Lambda (no new API, Lambda, stack or event type), plus the
side-effect-free resolution query:

- **`capability`** — the abstract capability vocabulary fulfillment-pattern
  call steps invoke (`activateService`, `provisionDevice`, `assignLicense`,
  `portNumbers`, …), each a unique lowerCamelCase name with an optional
  description.
- **`capabilityAdapter`** — binds one registered capability to one declared
  operation of one registered, live (non-deleted) system, by the capability
  **name** (`capability`, `systemId`, `operation`).
- **`capabilityRoute`** — effective-dated, priority-ordered, context-keyed
  routing rules with immutable versions that double as the audit trail.
- **`capabilityResolution`** — the side-effect-free resolution query: resolves
  a capability, context and instant to an automated adapter or the built-in
  generic manual adapter.

**Routing configuration publishes no events.** Capability, adapter and route
changes are versioned and audited instead; no outbox row is written, no bus
event is produced, and `contracts/asyncapi/integration-hub.yaml` is unchanged.

### Operations

| Operation | Method + path | Idempotency-Key | Cedar action (resource) |
|---|---|---|---|
| `listCapability` | `GET /capability` (`offset`/`limit`, `fields=`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `viewCapabilityRouting` (`Capability`) |
| `createCapability` | `POST /capability` → `201` + `Location` | **required** | `manageCapabilityRouting` (`Capability`) |
| `retrieveCapability` | `GET /capability/{id}` | n/a (read) | `viewCapabilityRouting` (`Capability`, id) |
| `listCapabilityAdapter` | `GET /capabilityAdapter` (`?capability=`, `offset`/`limit`, `fields=`) | n/a (read) | `viewCapabilityRouting` (`CapabilityAdapter`) |
| `createCapabilityAdapter` | `POST /capabilityAdapter` → `201` + `Location` | **required** | `manageCapabilityRouting` (`CapabilityAdapter`) |
| `retrieveCapabilityAdapter` | `GET /capabilityAdapter/{id}` | n/a (read) | `viewCapabilityRouting` (`CapabilityAdapter`, id) |
| `listCapabilityRoute` | `GET /capabilityRoute` (`?capability=`, `offset`/`limit`, `fields=`) | n/a (read) | `viewCapabilityRouting` (`CapabilityRoute`) |
| `createCapabilityRoute` | `POST /capabilityRoute` → `201` + `Location` | **required** | `manageCapabilityRouting` (`CapabilityRoute`) |
| `retrieveCapabilityRoute` | `GET /capabilityRoute/{id}` | n/a (read) | `viewCapabilityRouting` (`CapabilityRoute`, id) |
| `patchCapabilityRoute` | `PATCH /capabilityRoute/{id}` (`application/merge-patch+json`, closed allow-list) | n/a | `manageCapabilityRouting` (`CapabilityRoute`, id) |
| `listCapabilityRouteVersions` | `GET /capabilityRoute/{id}/versions` (newest first — the audit trail) | n/a (read) | `viewCapabilityRouting` (`CapabilityRoute`, id) |
| `resolveCapability` | `GET /capabilityResolution` (`?capability=&vendor=&productSpecificationId=&region=&customerId=&instant=`) | n/a (read) | `resolveCapability` (`Capability`) |

`capability`, `capabilityAdapter` and `capabilityRoute` ids are server-generated
UUIDs (unknown or malformed → TMF-shaped `404`). No `DELETE` exists and no
`PATCH` exists on `capability` or `capabilityAdapter`; the negative
method/route matrix answers TMF-shaped `404`/`405` and no delete SQL exists.
Paging follows the delivered hub: `offset ≥ 0` default 0, `limit` 1..1000
default 50, `X-Total-Count`/`X-Result-Count`; stable collection order —
`capability`: `name`; `capabilityAdapter`: `id`; `capabilityRoute`:
`(capability_name, priority)`; versions: `version DESC`.

### Validation and routing rules

- **Capability name** matches `^[a-z][A-Za-z0-9]{0,63}$` (lowerCamelCase, 1–64
  characters); a malformed name is `400 InvalidInput` naming the field/value;
  a duplicate name is `409 StateConflict` naming the name. `description` ≤ 2000
  characters.
- **Adapter references** are validated inside the mutation transaction:
  `capability` must be registered, `systemId` must be a registered and
  non-deleted `hub_system` entry, and `operation` must be declared by that
  system's `operations`. An unregistered capability/system or an undeclared
  operation is `400 UnknownReference` naming the offending value.
- **Route conditions** are restricted to the four keys `vendor`,
  `productSpecificationId`, `region` and `customerId`; every value is a
  non-empty string of at most 256 characters. `{}` is allowed and is a
  **default rule** that matches every context. An unknown key, an empty/
  non-string/over-long value is `400 InvalidInput` naming the key.
- **Priority** is a positive integer, **unique per capability**; a duplicate
  priority within the capability is `409 StateConflict` naming the conflicting
  rule id. The matching rule with the **smallest** priority wins.
- **Effective window** — `effectiveFrom` is required and `effectiveTo` is
  optional (`null` = open-ended); both are RFC 3339. A malformed instant or a
  window with `effectiveTo` not after `effectiveFrom` is `400 InvalidInput`.
  The window is **half-open**: a rule is effective when
  `effectiveFrom <= instant < effectiveTo`.
- **Route references**: `adapterId` must be a registered adapter that belongs
  to the same `capability`; an unknown adapter or an adapter of another
  capability is `400 UnknownReference` naming the value.
- **Merge-patch** (`PATCH /capabilityRoute/{id}`) is against the closed
  mutable-field allow-list `conditions`, `priority`, `adapterId`,
  `effectiveFrom`, `effectiveTo`. `capability` is **immutable** — a patch
  naming it is `400` naming `capability` and the current version stays in
  force. Unknown keys are `400`, `null` is rejected, and the merged rule is
  re-validated with the same rules as create. A patch that changes nothing
  returns the current rule and writes **no new version**; an accepted patch
  writes a new immutable version.
- **Versioning and audit** — route create/patch writes the head, the immutable
  version row and the actor + `changedFields` audit in **one OCC-guarded
  transaction**. Prior versions stay readable at
  `/capabilityRoute/{id}/versions` (newest first); each `capabilityRouteVersion`
  carries `routeId`, `version`, `action` (`created` | `updated`), `actor`
  (the acting identity), `changedFields` and the full `snapshot` at that
  version.

**Resolution** (`GET /capabilityResolution`) is pure and deterministic: only
effective rules for the capability whose **every** declared condition equals
the corresponding context value **exactly** (case-sensitive, ANDed) are
considered — an absent context attribute matches only rules that do not
declare it, and `{}` matches every context. The smallest-priority matching rule
wins (unique per capability, so the winner is unique); **no matching rule
resolves to the capability's built-in generic manual adapter**
(`adapterKind: "manual"`, no adapter/rule/system/operation ids). Resolution for
one capability never alters how another capability resolves.

**Side-effect-free query** — the resolution query performs **no write, calls
no target and publishes no event**. `instant` defaults to the current time
(UTC); a naive `instant` is normalized to UTC. The response returns both
`instant` and `resolvedAt` with the **identical** RFC 3339 UTC `Z` value.
Automated results add `adapterId`, `routingRuleId`, `systemId`, `operation` and
the additive `routingRuleVersion` (the winning rule's current version) and
`completionMode` (the bound operation's declared `sync` | `callback` | `poll`,
when the system/operation can be loaded); manual results carry only
`capability`, `instant`, `resolvedAt` and `adapterKind`. The allowed query keys
are exactly `capability`, `vendor`, `productSpecificationId`, `region`,
`customerId` and `instant`; an unknown query attribute, an empty context value,
an over-length value or a malformed `instant` is `400` naming it, and an
unregistered capability is `404`.

### Authorization (fail closed)

- **`manageCapabilityRouting`** — capability, adapter and route creates and
  route merge-patch. Granted to the `integrationEngineer` role (`User` only;
  `admin` rides the delivered `adminFullAccess` blanket).
- **`viewCapabilityRouting`** — all capability/adapter/route config reads,
  including `/capabilityRoute/{id}/versions`.
- **`resolveCapability`** — the resolution query. Granted to the
  `integrationEngineer` role **and** to orchestration's M2M client only, via
  one additive named-`Client` policy (`orchestrationCapabilityResolution`) in
  the IntegrationHub stack; the M2M client cannot enumerate or mutate routing
  configuration.
- `customerProjectManager` holds none of the three actions and gets `403`
  TMF-shaped on every new route. Deny → `403` + audit; policy-store
  unavailable → `503 PolicyServiceUnavailable` + audit (fail closed, nothing
  changed). The resolution query is authorized **before** any existence
  lookup, with no caller-supplied resource id (F-2): an unauthorized caller
  gets `403` before any `404` disclosure, and a malformed capability name is
  `400`.

### Idempotent creates

`Idempotency-Key` is **required** on the three creates (`POST /capability`,
`POST /capabilityAdapter`, `POST /capabilityRoute`) through the shared
`galaxy-idempotency` table (principal-scoped): a replay with the same key
returns the original `201` + `Location` + body with **no second row or
version**, and a failed command does not consume the key. The unique
constraints (`UNIQUE (name)` on capabilities, `UNIQUE (capability_name,
priority)` and CHECKs on routes) are the race-safe backstop (`23505` → `409`).

### Error rows

| Condition | Status | `reason` |
|---|---|---|
| Missing / invalid access token | 401 | `Unauthorized` |
| Cedar deny (missing role; CPM; M2M without the named-Client permit) | 403 | `Forbidden` (+ denied audit) |
| Policy store error / unavailable | 503 | `PolicyServiceUnavailable` (fail closed, audited) |
| Malformed body or query — capability name syntax, unknown condition key, empty/non-string/over-long condition value, non-positive/non-integer priority, malformed `effectiveFrom`/`effectiveTo`, `effectiveTo` not after `effectiveFrom`, malformed resolution `instant`, empty context value, unknown query attribute, merge-patch unknown key/`null`/`capability` | 400 | `InvalidInput` (message names the offending field/value) |
| Unregistered capability, unregistered/deleted system, undeclared operation, unknown adapter, adapter of another capability | 400 | `UnknownReference` (message names the value) |
| Missing `Idempotency-Key` on a create | 400 | `MissingIdempotencyKey` |
| Duplicate capability name; duplicate route priority within a capability | 409 | `StateConflict` (message names the name or conflicting rule id) |
| Unknown or malformed capability/adapter/route id; unregistered capability on the resolution query | 404 | `NotFound` |
| OCC retries exhausted / DSQL unavailable | 503 | `ServiceUnavailable` |
| Any unexpected failure | 500 | `InternalServerError` |

Validation always precedes mutation; rejected commands store nothing and
publish nothing.

### Examples (contract-shaped; no secret values)

```bash
HUB_BASE="$HUB_URL/tmf-api/integrationHubManagement/v5"
IE_TOKEN=<integrationEngineer Cognito access token>   # never stored in config or logs
```

Register a capability and an adapter bound to a registered system's declared
operation (`acme-fulfillment` is the contract's illustrative system id — use a
registered system such as `cosmos` or `oso` in dev):

```bash
curl -s -X POST "$HUB_BASE/capability" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"name": "activateService", "description": "Activate a service on a vendor platform"}'
# -> 201 + Location; body: id, href, @type Capability, name, createdAt, updatedAt

curl -s -X POST "$HUB_BASE/capabilityAdapter" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"capability": "activateService", "systemId": "acme-fulfillment", "operation": "activateService"}'
# -> 201 + Location; body: id, href, @type CapabilityAdapter, capability, systemId, operation, createdAt
```

Create an effective-dated routing rule (ACME/US, priority 10) and close its
window with a merge-patch (version 2; version 1 stays readable):

```bash
curl -s -X POST "$HUB_BASE/capabilityRoute" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"capability": "activateService", "conditions": {"vendor": "ACME", "region": "US"},
       "priority": 10, "adapterId": "<adapterId>",
       "effectiveFrom": "2026-12-01T00:00:00Z"}'
# -> 201 + Location; body includes conditions {vendor, region}, priority 10,
#    adapterId, effectiveFrom, effectiveTo null, version 1

curl -s -X PATCH "$HUB_BASE/capabilityRoute/<routeId>" \
  -H "Authorization: Bearer $IE_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"conditions": {"vendor": "ACME", "region": "US"}, "effectiveTo": "2027-01-01T00:00:00Z"}'
# -> 200; body includes effectiveTo 2027-01-01T00:00:00Z, version 2

curl -s "$HUB_BASE/capabilityRoute/<routeId>/versions?limit=50" \
  -H "Authorization: Bearer $IE_TOKEN"
# -> 200 {capabilityRouteVersion: [version 2 (updated), version 1 (created), ...]}
```

Resolve a capability for a context and instant (automated result, or the
manual fallback when no rule matches):

```bash
curl -s -G "$HUB_BASE/capabilityResolution" \
  -H "Authorization: Bearer $IE_TOKEN" \
  --data-urlencode "capability=activateService" \
  --data-urlencode "vendor=ACME" \
  --data-urlencode "region=US" \
  --data-urlencode "customerId=customer-b" \
  --data-urlencode "instant=2026-12-15T10:00:00Z"
# -> 200 {capability, instant, resolvedAt (same value), adapterKind: "automated",
#         adapterId, routingRuleId, routingRuleVersion, systemId, operation, completionMode}

curl -s -G "$HUB_BASE/capabilityResolution" \
  -H "Authorization: Bearer $IE_TOKEN" \
  --data-urlencode "capability=provisionDevice" \
  --data-urlencode "vendor=ACME" \
  --data-urlencode "instant=2026-12-15T10:00:00Z"
# -> 200 {capability, instant, resolvedAt, adapterKind: "manual"} — no ids
```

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

## Invoke query-parameter substitution (ADR-0025)

Additive (`add-installed-base-read-and-adopt`): a registered operation can
express a **filtered, paginated collection read** — the shape a TMF-conformant
TMF637/638/639 source of truth serves. An operation declares
`queryParams: {<queryParamName>: <payloadFieldName>}`; at invoke time (pipeline
**step 4c** — after the registry/operation lookup and the `pathParams`
substitution, **before** the active-mapping resolution and the SSRF guard) the
hub appends each declared query parameter whose payload field is **present and
non-empty**, URL-encodes the value with `quote(value, safe="")` (a value can
never inject a parameter or break out of the query string) and lets the SSRF
guard validate the **fully-built URL** before any request.

- **Omission rule:** only missing / `null` / empty-string fields are omitted —
  so one operation serves filtered, partially filtered and unfiltered reads.
  **The integer `0` counts as present** (`offset=0` is appended — the first
  page; the falsy-zero trap, SR-TM-2, pinned by unit test).
- **No new invoke error code:** an absent/empty field simply omits its
  parameter (there is no `missing-query-param` mode); a malformed declaration
  is a **save-time** 400, never an invoke-path failure. The
  `InvokeRequest`/`InvokeResult` wire shape (ADR-0016) is untouched.
- **Save-time validation** (`registry.py`, mirroring `pathParams`): a
  `queryParams` mapping whose payload-field name is missing or empty, a
  **queue-transport** operation declaring `queryParams`, or a name outside
  `^[A-Za-z0-9._-]{1,64}$` (names enter the URL raw — dotted names like
  `productSpecification.id` remain expressible) → `400 InvalidInput` naming
  the offending operation; no entry created or changed.
- **Backward compatible:** operations without `queryParams` keep the verbatim
  `baseUrl + path` behavior.
- **Per-value length cap:** the invoke-time bound on caller-supplied values is
  the **caller component's** responsibility — inventory-sync pins
  `maxLength: 256` on its filter parameters (400 at its boundary, never in the
  hub query string; SR-TM-2).
- **First consumer:** the inventory-sync installed-base collection reads — the
  `list{Product,Service,Resource}Inventory` operations on the
  `inventory-simulator` registry entries (identity mappings — the seam sends the
  payload fields as query parameters and returns the target's body verbatim).
  A future live TMF-conformant system re-declares the same operations with its
  own `queryParams` names — configuration only, no deploy (AGENTS.md §2.3).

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

## Inbound appointment notifications (ADR-0030)

`add-appointment-flowback` gives the hub its **first inbound event surface**
and its **first event production**: a registered system (e.g. an external
scheduling tool) delivers appointment scheduling notifications — booked,
rescheduled, state change — to `POST /notifications/{systemId}`; the hub maps
each delivery through the system's **active** notification mapping and
publishes exactly one platform event per accepted notification
(`AppointmentCreateEvent` / `AppointmentStateChangeEvent`, hub as `source`).
Project-management consumes those events into the single appointment view
(see `services/project-management/README.md` › Appointment flowback). A
callback resolves *waiting work*; a notification is unsolicited — nothing
waits on it — so the route never touches the correlation store (design D1).

### Registry declaration and mapping direction

- **`inbound` declaration (optional, additive):** a registry entry gains an
  optional `inbound.notification.mapping` ref (one notification channel per
  system in v1). The ref **MUST** use the prefixed `<systemId>/<mappingId>`
  form of this system — a bare mapping id is rejected `400 InvalidInput` at
  save time (`hub_mapping.id` is globally unique, so a bare forward-looking
  ref could later resolve another system's mapping — review RC-2). Entries
  without it are exactly as before. Save-time validation: when the referenced
  mapping **exists**, it must belong to this system and have
  `direction: notification` — else `400 InvalidInput`; a not-yet-existing
  mapping with the valid prefix is accepted (forward-looking declaration — the
  contract's own `ext-sched` example declares it before the mapping exists),
  with delivery-time resolution as the enforcement point.
- **`notification` mapping direction:** the mapping `direction` enum is
  `request | response | notification` (the DSQL CHECK widened via the
  delivered 0013–0015 drop/recreate/async-validate precedent). The mapping
  lifecycle (`proposed → active → retired`) is reused unchanged: **activating
  a new version takes effect on the very next delivery — no deploy** (the
  route resolves the active version with no cache, like every other
  call-time read).

### The ingress pipeline (ordered, one route handler)

1. **Correlation id** — the delivered `tmf_handler` correlation step (accept
   or generate `X-Correlation-Id`, echoed in the response).
2. **System lookup** — point-read `hub_system` (no cache); unknown/deleted
   **or no `inbound.notification` declaration** → `404 NotFound` (logged with
   the correlation id; nothing else runs).
3. **Authentication** — the shared `receiver.verify_inbound(entry, headers,
   raw_body)`: the entry's `callback.verification` config — `hmac-sha256`
   (HMAC-SHA256 over the canonical string `"<X-Galaxy-Timestamp>.<raw body>"`,
   constant-time compare, **5-minute absolute replay window**) or
   `oauth-bearer` (pinned to the registered host through the SSRF guard).
   Failure → `401`; nothing mapped, nothing published. One auth
   implementation serves both inbound routes (pinned by a test that proves
   both routes verify identically).
4. **Size bound** — raw body over **256 KB** → `400 PayloadTooLarge`, checked
   **before** any evaluation.
5. **Mapping** — the declared mapping's **active** version (no cache) is
   evaluated against the raw body through the delivered compile-validated,
   data-only, time-limited JSONata path.
6. **Closed-model validation** — the mapped output must satisfy the closed
   `NotificationMapped` model: `eventKind ∈ {create, update}`; non-empty
   `externalRef` / `notificationId` / `projectRef`; `relatedParty` items
   allow only non-empty `id` + `role` (optional `name`) and `relatedPlace`
   allows only optional `id` / `name` — extra keys are rejected (the same
   closed participant/place shape the PM consumer enforces, review RC-1);
   `create` requires a valid window (`validForStart < validForEnd`); `update`
   requires at least one of state / window / place / participants; `state` is
   the TMF646 enum. Any failure (mapping evaluation, model validation) →
   audit row (`outcome=rejected_mapping`, SHA-256 `payload_hash` — never the
   body) → `400 InvalidNotificationPayload`; nothing published. A malformed
   participant/place is therefore refused at ingress (400 + audit row + zero
   envelopes) instead of being accepted and rejected downstream.
7. **Accept transaction** — one OCC-retried DSQL transaction: the `hub_outbox`
   row (via the delivered `OutboxWriter` — `assert_no_secrets` over the full
   envelope; the raw vendor body never enters it) **plus** the `hub_notification`
   accepted row (`event_id` = the outbox row id = the envelope `eventId`).
8. **Post-commit publish** — the envelope through the hub publisher, then the
   conditional `published_at` mark. Publish failure → `503 ServiceUnavailable`
   (retryable — see below).
9. **Response** — `200 {result: accepted}` (+ `X-Correlation-Id`).

**Notification-id derivation contract (mapping authors):** a vendor that sends
no explicit notification id must have its mapping *derive* a deterministic
one — the recommended derivation is a digest of the identifying fields
(`externalRef|eventKind|state|validForStart|validForEnd`). The platform
requires only a non-empty string **stable across re-deliveries of the same
notification**: an unstable id defeats hub-side dedupe but never double-creates
downstream (the PM-side `(system, external ref)` match is the backstop).

### Dedupe triple and exactly-once publication

The dedupe key is the **triple `(system_id, external_ref, notification_id)`**
— a unique index on `hub_notification` (migration 0018), committed in the same
transaction as the outbox row. A re-delivered identical notification hits the
unique key inside the transaction; the route rolls back and runs the
**dedupe-hit branch**: point-read the winning row's outbox row, best-effort
single republish if `published_at IS NULL`, then respond `200 {result:
duplicate}` **unconditionally** (the notification is durably accepted — a 5xx
here would push the external system into a retry loop against a committed
fact). Exactly one event is ever published per triple; the outbox + sweeper
guarantee an accepted notification's event publishes even if the immediate
publish fails (a `503` retry converges on the dedupe branch; the sweeper
republishes the unpublished row within ~60–120 s regardless —
`hub_outbox` is in the event-hub sweeper's `GALAXY_OUTBOX_TABLES`, config
only). Rejected rows carry NULLs on the triple (DSQL treats NULLs as distinct),
so every mapping-failed delivery appends its own audit row — re-delivery of a
bad payload stays visible, which is the audit-correct behavior.

### Hub event production (the publisher identity)

The envelope (contract › `contracts/asyncapi/integration-hub.yaml`):

| Field | Value |
|---|---|
| `type` | `galaxy.integration-hub.AppointmentCreateEvent` / `galaxy.integration-hub.AppointmentStateChangeEvent` |
| `source` | `urn:galaxy:integration-hub` (the boundary-enforced form — the publish boundary's regex rejects any other shape) |
| `subject` | the external appointment reference (the only stable id at publish time) |
| extensions | `systemid` (registry system id), `externalid` (external reference), `correlationid` (the delivery's) — all required; **no `orderid`** (the event names contain no `Order`) |
| `data` | the platform `TmfEventPayload` + `event: {appointment, projectRef, siteRef?, notificationId}` — the mapped, validated appointment; the raw vendor payload never rides it |

The hub's publisher is a **dedicated M2M client** (`galaxy-dev-integration-hub-m2m`,
provisioned by `Galaxy-dev-ComponentIdentities`) bound by a Cedar
`publishEvent` permit to `context.sourceComponent == "integration-hub"` — the
hub can publish **only as its own source**. `integration_hub.m2m` (a
verbatim-shaped copy of the delivered PM publisher pattern) reads the secret
from Secrets Manager (`galaxy/dev/integration-hub/m2m-client-secret`) at run
time, caches the token 55 min, and never logs or echoes the secret.

### Response table

| Situation | Status | `reason` |
|---|---|---|
| Unregistered / deleted `systemId`; live entry without `inbound.notification` | 404 | `NotFound` |
| Missing / malformed / mismatched / stale signature; invalid bearer | 401 | `InvalidSignature` / `Unauthorized` |
| Body over 256 KB | 400 | `PayloadTooLarge` |
| Mapping evaluation or closed-model validation failure | 400 | `InvalidNotificationPayload` (audited; nothing published) |
| Accepted but the immediate publish failed | 503 | `ServiceUnavailable` (retryable; converges on the dedupe branch) |
| Identical re-delivery | 200 | `{result: duplicate}` (no second event) |
| Unhandled fault | 500 | delivered `map_exception` mapping |

The route performs **no internal retries** beyond the OCC transaction retry —
every failure answer is final for that delivery (4xx = the external system
must not retry unchanged; 503 = may retry). There is no compensation and no
jeopardy timer (appointments deliberately never feed the order jeopardy
roll-up). The rate-limit posture for this route is documented under
[Rate limiting and health checks](#rate-limiting-and-health-checks) (tm-2).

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
an activation takes effect on the very next call, no deploy). The inbound
`notification.mapping` declaration is the exception: it requires the prefixed
`<systemId>/<mappingId>` form of the declaring system (see
[Registry declaration and mapping direction](#registry-declaration-and-mapping-direction)).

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

Eleven DSQL tables (shared cluster, migrations in `migrations/`, all enums
`text` + `CHECK`, `CREATE INDEX ASYNC`, soft delete on `hub_system`):

| Table | Purpose |
|---|---|
| `hub_system` | the current registry entry (the version that determines call behavior, D6); `kind` enum gains `agreement` (`add-intake-routing-and-agreement` — a system that serves TMF651 Agreements; first-class and filterable `?kind=agreement`, not load-bearing for the read itself). The seeded entry `agreement-system` (kind `agreement`, api-key auth, operation `getAgreement`) is registered by `scripts/register-agreement-simulator.py` — the deploy-plan step, repointable to a live URL with no deploy. `add-appointment-flowback` adds the optional `inbound` jsonb column (migration 0016 — never filtered, so jsonb is correct) |
| `hub_system_version` | immutable version rows — the audit trail (actor + changed fields); no update path |
| `hub_mapping` | versioned JSONata mappings (`proposed`/`active`/`retired`); `direction` enum is `request`/`response`/`notification` (migrations 0021–0023 widen the CHECK) |
| `hub_openapi` | upload metadata (the document lives in S3: `galaxy-dev-integration-hub-openapi`, encrypted, public access blocked) |
| `hub_caller` | the CDK-seeded caller registry (above) |
| `hub_notification` | **append-only** notification audit + dedupe (`add-appointment-flowback`, migrations 0017–0018): every received notification with its outcome (`accepted` / `rejected_mapping`), the event type + `event_id` link, SHA-256 `payload_hash` (never the body) and correlation id; the unique `(system_id, external_ref, notification_id)` key **is** the dedupe mechanism |
| `hub_outbox` | the hub's transactional outbox (migrations 0019–0020, statement-for-statement from py-common's `OUTBOX_DDL` — parity-tested), so the event-hub sweeper covers it with **zero code change** (`GALAXY_OUTBOX_TABLES` config only) |
| `hub_capability` | the capability vocabulary (`add-capability-registry`, migrations 0024–0029): server UUID PK, `name` UNIQUE non-empty CHECK + lowerCamelCase pattern, `description`, `created_by`/timestamps |
| `hub_capability_adapter` | capability adapter: server UUID PK, typed `capability_name` (indexed), `system_id`, `operation`, timestamps/actor; save-time checks reference the delivered `hub_system` (registered, non-deleted) and its `operations` in Python — no JSON filter in SQL |
| `hub_capability_route` | routing-rule head: server UUID PK, typed `capability_name`, `adapter_id`, `priority`, `effective_from`, `effective_to`, `current_version`, timestamps; `conditions` jsonb (never filtered/sorted — matched by the pure Python `select_route`); `UNIQUE (capability_name, priority)`, CHECKs `priority > 0` and `effective_to IS NULL OR effective_to > effective_from`; `CREATE INDEX ASYNC` on the capability/window lookup |
| `hub_capability_route_version` | immutable append-only version rows (PK `(route_id, version)`): `action` CHECK `created` \| `updated`, `snapshot` jsonb, `changed_fields` jsonb, `actor`, `created_at` — the audit trail (head + version + audit commit in one OCC transaction) |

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
| `GALAXY_HUB_PUBLISH_URL` | EventHub output | the event-hub publish endpoint (`{hubApiUrl}/tmf-api/event/v4/publish`) — the hub publisher's target (**router function**, `add-appointment-flowback`) |
| `GALAXY_M2M_CLIENT_ID` | ComponentIdentities output | the hub's dedicated publisher client id (**router function**, `add-appointment-flowback`) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | Identity output | the Cognito token endpoint for the publisher's client-credentials grant (**router function**, `add-appointment-flowback`) |
| `GALAXY_M2M_SECRET_NAME` | this stack | `galaxy/dev/integration-hub/m2m-client-secret` — the publisher secret's name (**router function**; the value is read from Secrets Manager at run time, never an env var) |

The health sweeper additionally reads the DSQL connection vars; the delivery
sweeper reads `GALAXY_HUB_CORRELATION_TABLE`, the DSQL vars (it resolves
`hub_caller` rows) and the receiver-secret ARNs.

**Capability routing** (`add-capability-registry`) adds **no** environment
variable, secret, IAM grant, stack, Lambda or queue — the new routes run in the
existing router Lambda and the new tables live in the existing shared DSQL
cluster (`hub_capability_*`, migrations `0024`–`0029` applied by the existing
migrations custom resource).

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
task 8.4) runs **after deploy**; the flowback ingress legs
(`tests/integration/test_appointment_flowback_dev.py`) run after the
`add-appointment-flowback` deploy (task 11.1) with
`GALAXY_RUN_CLOUD_TESTS=1`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3j, §5).
Flowback operations (DLQ redrive, `hub_outbox` quarantine):
`docs/runbooks/appointment-flowback.md`.
Demo scripts: `docs/demo/add-integration-hub.md`,
`docs/demo/add-appointment-flowback.md`,
`docs/demo/add-capability-registry.md`. The capability-routing deploy smoke
and performance harness (operator-gated, run after the approved dev deploy) is
`scripts/smoke_capability_routing.py`.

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
  simulator. The appointment-flowback demo
  (`docs/demo/add-appointment-flowback.md`) is driven against a registered
  `ext-sched` entry with signed deliveries today; when the fulfillment
  simulators land (skeleton #8), the demo re-cuts against a real Cosmos
  simulator through the same registry entry with **no platform change**
  (design D12; board m-1524).
- **Change 9 (Studio):** the registry/mapping/onboarding screens consume this
  management API; live updates are a UI concern (AppSync Events), not a hub
  event.

## Links

- Contract: `contracts/openapi/integration-hub.yaml` (1.3.0); event contract:
  `contracts/asyncapi/integration-hub.yaml` (unchanged by
  `add-capability-registry` — capability routing emits no events)
- Spec deltas: `openspec/changes/archive/2026-12-08-add-integration-hub/specs/integration-hub/spec.md`,
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/specs/integration-hub/spec.md`,
  `openspec/changes/archive/2026-12-28-add-appointment-flowback/specs/integration-hub/spec.md`,
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/integration-hub/spec.md`,
  `openspec/changes/archive/2026-12-29-add-capability-registry/specs/integration-hub/spec.md`
- Changes: `openspec/changes/archive/2026-12-08-add-integration-hub/`,
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/`,
  `openspec/changes/archive/2026-12-28-add-appointment-flowback/` (proposal, design,
  tasks, `factory/threat-model.md`, `factory/test-report.md`),
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/`,
  `openspec/changes/archive/2026-12-29-add-capability-registry/` (proposal, design, tasks,
  `factory/threat-model.md`)
- ADRs: `docs/adr/0016-galaxy-hub-seam-contract.md`,
  `docs/adr/0017-hub-callback-completion-routing.md`,
  `docs/adr/0018-hub-invoke-path-parameter-substitution.md`,
  `docs/adr/0025-hub-invoke-query-parameter-substitution.md`,
  `docs/adr/0030-hub-inbound-notifications-published-as-tmf646-events.md`,
  `docs/adr/0037-capability-registry-and-effective-dated-routing-in-integration-hub.md`
- Runbook (agreement-system registry, repoint-to-live):
  `docs/runbooks/intake-routing-and-agreement.md`; flowback operations:
  `docs/runbooks/appointment-flowback.md`
- Skill: `.opencode/skills/galaxy-integration-hub` (registry shape, control
  vocabulary, live-onboarding demo path)