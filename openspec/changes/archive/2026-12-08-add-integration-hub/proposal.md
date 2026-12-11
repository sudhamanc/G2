# Proposal

## Why

Roadmap change 7 of the walking skeleton: every plan item in orchestration (change 6) must reach external systems — fulfillment (Cosmos, OSO), billing (NRM), inventories — through one governed path, and the showcase's headline promise is that a live system can be onboarded during a demo through configuration alone, with no code deploy. Today no component can register a system, translate payloads, route a call, or receive a signed callback, so nothing downstream of the hub can be demonstrated or tested. This change delivers the `integration-hub` component: system registry, generic connector transports, callback receivers, mappings and the onboarding-wizard backend.

## What Changes

- Add the **integration hub** (`services/integration-hub`): the single outbound/inbound edge between Galaxy and every external system.
- **System registry** managed as TMF630-style resources: each entry declares a unique id, kind (fulfillment, billing, inventory, party, cpq), `mode` (`simulator` | `live`), base endpoint, authentication type (none, API key, basic, OAuth2 client credentials) with a **secret reference only** (never the value), callback verification config, timeouts, retry policy, rate limit, health check, and named **operations** (method, path, completion mode `callback` | `sync` | `poll`, request/response mapping refs, external-ref path). Entries are versioned and audited; management requires an authorized integration-engineer identity.
- **Generic connector transports** — `rest-sync`, `rest-callback`, `rest-poll`, `queue` — behind one invoke interface: `invoke(systemId, operation, payload, idempotencyKey, correlationId)` returning a result with status `completed | accepted | failed`, an external ref, data or an error. Errors are classified **retryable** (timeouts, 429, 5xx, throttling) vs **non-retryable** (4xx validation/auth); the hub never retries on its own beyond one immediate connection retry — durable steps own retries. Outbound calls carry the registry entry's timeout, retry policy and rate limit, and an idempotency key where the target supports one.
- **Callback receiver** at `POST /callbacks/{systemId}`: verifies an HMAC signature (timestamped, 5-minute replay window) or an OAuth bearer token, correlates the callback with the waiting work by system id + external ref, completes exactly one wait, acknowledges duplicates idempotently, and stores unknown or late refs for audit with a `202`.
- **Mappings**: versioned JSONata templates between TMF/Galaxy models and system payloads, created, read and updated through the hub API with no redeployment; evaluation is data-only with a time limit; agent-proposed mappings are stored as **proposed** until a human activates them.
- **Onboarding-wizard backend**: upload a system's OpenAPI description (stored, used for mapping proposals and contract checks), a mapping-proposal endpoint, and a **test call** that reports the system's response or a TMF-shaped error.
- **SSRF guard** on every outbound call: https only, registered and validated hosts only, private/loopback/link-local/cloud-metadata address ranges rejected before any network request, re-checked on every DNS resolution; in `live` mode only registered hosts are allowed.
- **Health checks**: scheduled per entry; the resulting status is visible through the registry API; an unhealthy system raises a warning but calls are still attempted.
- **No BREAKING changes.** The component is additive; no existing component is modified.

## Capabilities

### New Capabilities
<!-- none: `integration-hub` exists as a planned baseline in openspec/specs -->

### Modified Capabilities
- `integration-hub`: planned baseline refined with delivered behavior — registry management (entry shape with kind/mode/operations, authorization, versioning and audit), the four connector transports with the invoke interface, result statuses and retryable/non-retryable error classification, mappings with proposal activation and evaluation limits, onboarding-wizard backend (OpenAPI upload, test call), SSRF guard hardening (https-only, DNS re-check), callback authentication/correlation/duplicate/unknown-ref handling, and health checks. The baseline's "Simulators mimic vendor systems" requirement stays untouched — it is refined by the fulfillment-simulator change (roadmap change 8).

## Impact

- **Component / folder:** new `services/integration-hub` (AGENTS.md §2.1). No other service is touched; orchestration (change 6) consumes the invoke interface as its caller.
- **TMF APIs:** TMF630 conventions govern the hub's own management API (registry, mappings, test call: paging headers, TMF `Error` schema, `Idempotency-Key` on commands). **TMF640 / TMF652** apply southbound only where a registered system exposes them — such systems are called through the same generic transports with mappings; there is no TMF-specific connector.
- **Contracts:** new `contracts/openapi/integration-hub.yaml` (registry resources, mapping resources, test call, callback endpoint). No AsyncAPI contract: the hub emits no bus events.
- **Events:** none emitted — no new TMF688 event types. Callback deliveries and health status are not published to the event bus; Studio's live updates for these are a UI concern (change 9).
- **Data:** registry and mapping stores with version history, an audit trail of registry changes, a callback-correlation store with TTL, and idempotency state for commands (design decides the stores; behavior is specified as retrievable records).
- **Roles / authz:** registry and mapping management requires the integration-engineer role from `identity-access`; no new role. The callback endpoint authenticates systems by HMAC signature or OAuth bearer token, not user tokens.
- **UIs / agents / MCP / simulators:** no Studio screens (change 9), no ADK integration-onboarding agent, no MCP tool exposure in this change. No simulator is built here; the already-deployed CPQ simulator can be registered as the first entry, and validation uses contract-conformant stub endpoints for systems whose simulators arrive in change 8.
- **Downstream:** unblocks `add-fulfillment-simulators` (change 8) and `wire-walking-skeleton-demo` (change 9); orchestration's plan-item executions call external systems through this hub.

## Out of scope

- Cosmos, OSO, NRM and inventory simulators (change 8 and later).
- Studio integration-registry and onboarding-wizard UI screens (change 9).
- The ADK integration-onboarding agent and MCP tool exposure for the hub.
- New transport or auth types beyond the four transports and four auth types named above (the plug-in mechanism is design's concern; adding a transport is a future change).
- TMF640/TMF652-specific connector logic or a TMF-conformant southbound API of its own.
- Building any real external system.

## Assumptions

- The foundations are delivered: `galaxy_common`, the Cognito/Verified-Permissions authorizer and the TMF688 event hub; this change builds on them.
- The hub's invoke interface is consumed by orchestration plan-item durable executions (change 6) and by the test call; retry ownership stays with the caller's durable step, and the hub only classifies errors and enforces the registry's rate limit.
- The Cosmos and OSO simulators do not exist until change 8: this change's integration tests register systems pointing at contract-conformant stub endpoints, and the registry entries are later re-pointed to the simulators with no code change — which is exactly the no-deploy behavior being specified.
- Secret values are written straight to Secrets Manager by the operator or Studio; the hub stores and uses ARN references only and never displays a secret value back.
- JSONata is the mapping language (architecture §2.3); evaluation runs against data only, with a time limit, and never gets network or file access.
- The callback verification shape (HMAC header, timestamp, 5-minute replay window) follows the integration-hub skill; the OpenAPI contract pins the exact header names and algorithm.
- Health-check interval is per-entry configuration with a sensible default; a failing health check changes status only, never blocks calls.

## Demo story

A viewer registers a fulfillment system through the hub's API: endpoint, OAuth2 auth with a secret reference, and two operations with their mappings — then uploads the system's OpenAPI description, accepts a proposed mapping and runs a test call, all with no deploy. A plan-item-style call is routed through the hub to the registered endpoint; the system's signed callback arrives at the callback receiver, correlates with the waiting work and completes it, while a replayed callback is acknowledged without side effects and an unsigned one is rejected. Finally the viewer flips the entry's `mode` from `simulator` to `live` and re-points its base URL — the next call goes to the new endpoint with no deployment, proving the live-onboarding promise end to end.
