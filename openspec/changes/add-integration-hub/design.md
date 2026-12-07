# Design

## Context

See `proposal.md` for motivation. This is roadmap change 7 of the order-walking
skeleton (`docs/roadmap/order-walking-skeleton.md`): every plan item in
orchestration must reach external systems through one governed path, and the
showcase's headline promise — a live system onboarded during a demo through
configuration alone — is proven here.

Constraints that shape the approach (AGENTS.md is the source of truth):

- **§2.3 integration framework:** system registry, generic connector
  transports, JSONata mappings, callbacks with correlation, SSRF guard,
  simulators stand in for external systems, live onboarding with no deploy.
- **§2.4 events:** the hub emits **no** bus events in this change (proposal
  scope; callback deliveries and health status are not bus events). The
  outbox/sweeper machinery is therefore not used by the hub.
- **§5 stack:** Python 3.13 Lambdas, API Gateway HTTP API, Aurora DSQL
  (domain data), DynamoDB (TTL key-value, idempotency, correlation), S3,
  EventBridge Scheduler, Cognito + Verified Permissions, CDK (TypeScript),
  `GalaxyPythonFunction` / `GalaxyHttpApi` constructs.
- **§7 AWS:** us-east-2 only, no VPC/NAT, Free plan, no hourly-charged
  services, `cdk-nag` clean, profile `aws-toolkit`.

Delivered foundations consumed as-is: `galaxy_common` (tmf_handler, TMF Error
model, IdempotencyGateway, DSQL access with OCC retry, HubPublisher),
identity-access (Cognito pool, Cedar store, seeded roles), event-hub (publish
boundary — unused by the hub), product-catalog / service-catalog /
product-ordering, the CPQ simulator, and the ComponentIdentities M2M registry
(ADR-0003/0004).

**The seam is already coded on the consumer side.** `add-inventory-sync`
(built against a test-scoped hub stub; deployed with `GALAXY_HUB_SEAM='stub'`)
ships `services/inventory-sync/src/inventory_sync/hub_adapter.py` — the only
code that touches the hub — implementing a `HubSeam` protocol
(`invoke`, `poll_status`) with `HttpHubSeam` posting to
`{GALAXY_HUB_URL}/invoke` and `{GALAXY_HUB_URL}/poll` with an M2M bearer, and
a signed callback receiver at `POST /callbacks/inventory-sync`
(`X-Galaxy-Signature` = HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`,
receiver secret `galaxy/dev/inventory-sync/callback-hmac`, 5-minute replay
window). Board red-flag **m-0345** records that the deployed inventory-sync
cannot dispatch until this change delivers the hub. This design therefore
treats that adapter as the **fixed consumer-side contract** the hub must
satisfy (D2, ADR-0011), and the migration plan flips the seam to `http`
(D16). Orchestration (change 6, planned) will consume the same seam from
durable executions; its completion mechanism is specified here as a seam
extension (optional `callbackId`, D2) with the durable-side mechanics left to
change 6's LLD.

## Goals / Non-Goals

**Goals:**

- Deliver `services/integration-hub` as the single outbound/inbound edge:
  system registry, four connector transports, JSONata mappings, callback
  receiver, SSRF guard, health checks, onboarding-wizard backend.
- Define the **GALAXY_HUB_SEAM contract** precisely — what `stub` vs `http`
  mean, the invoke/poll wire shapes, the signed completion delivery and the
  inbound callback receiver — so inventory-sync (m-0345) and every future
  caller (orchestration, billing-bridge) codes against a stable contract.
- Satisfy every scenario in the spec delta, including the no-deploy
  simulator→live switch and the exactly-once callback semantics.

**Non-Goals (design-level):**

- No simulators (change 8 builds Cosmos/OSO/NRM/inventory simulators); this
  change uses a minimal contract-conformant stub target (D15, ADR-0008
  pattern 3).
- No Studio screens (change 9), no ADK integration-onboarding agent, no MCP
  exposure (later agent change) — only the backend seams for them.
- No durable executions inside the hub (plain Lambdas + schedulers), no bus
  events (proposal), no TMF640/TMF652-specific connector, no new transport or
  auth types beyond the four/four named (the plug-in mechanism is described,
  new types are future changes).
- No changes to any delivered component's behavior; the only cross-stack
  edits are additive (Cedar actions, the inventory-sync seam flip, D16).

## Decisions

- **D1 — The hub is the only edge; components never call external systems
  directly.** Every outbound call goes through the hub's invoke path (SSRF
  guard, rate limit, registry credentials, mappings); every inbound completion
  arrives at the hub's callback receiver. This is AGENTS.md §2.3 applied, not
  re-decided. Alternative (per-component HTTP clients) rejected: it would
  duplicate the SSRF guard and credential handling in every component and
  break the live-onboarding promise (a new system would need code).
- **D2 — The GALAXY_HUB_SEAM contract is fixed by the delivered consumer-side
  adapter (ADR-0011).** `GALAXY_HUB_SEAM` is the only seam toggle: `stub`
  means an in-process, test-scoped stand-in that plays the hub role against a
  simulator/stub target and is **never deployed** (lives under `tests/`);
  `http` means the real hub's REST API at `GALAXY_HUB_URL`. The wire contract:
  `POST {GALAXY_HUB_URL}/invoke` with
  `{systemId, operation, payload, idempotencyKey, correlationId, callbackId?}`
  (M2M bearer) → `200 {status: completed|accepted|failed, externalRef?, data?,
  error?: {retryable, code, message}}`; `POST {GALAXY_HUB_URL}/poll` with
  `{systemId, operation, externalRef, correlationId}` → `200 {status:
  confirmed|pending|failed, data?, confirmedAt?}`. Completion of an `accepted`
  result is delivered to http-mode callers as a signed
  `POST {callerCallbackUrl}` with `{externalRef, confirmationId, result}`.
  The optional `callbackId` field is the additive extension for **durable**
  callers (change 6): when present the hub records the correlation and
  completes the durable wait instead of an HTTP delivery. inventory-sync's
  `HttpHubSeam` and `HubSeam` protocol are satisfied unchanged; the stub is
  retired when this change lands. Alternatives rejected: a different wire
  shape (would force rework of delivered, deployed code and the m-0345
  resolution); a callback URL in the invoke request (the seam is already
  coded without one — the hub resolves the delivery target from the caller
  registry, D3).
- **D3 — Completion routing: the hub owns one completion/correlation store
  and two completion mechanisms (ADR-0012).** A hub-owned DynamoDB table
  (`galaxy-hub-callback-correlation`, pk `systemId#externalRef`, TTL) records,
  per external ref: the caller, the completion mode, the durable `callbackId`
  (if any), the mapped result, `confirmedAt` and a `delivered` flag. On a
  verified inbound callback (or a poll that reaches a terminal state) the hub
  completes waiting work **exactly once**: durable-mode callers get their
  Durable Functions wait completed with `{kind: "result", ...}` (the
  completion primitive change 6 reuses for control commands); http-mode
  callers get the signed POST (fast-path immediate delivery from the callback
  receiver, plus a scheduled delivery sweeper that retries undelivered
  completions with bounded backoff — the outbox+immediate-publish+sweeper
  pattern of AGENTS.md §2.4 applied inside the hub, without a bus). Unknown or
  late refs are stored for audit and answered `202`; duplicates are
  idempotent no-ops. The caller registry (`hub_caller`, CDK-seeded) maps each
  caller component → completion mode, callback URL and receiver-secret ARN.
  Alternatives rejected: SQS-based delivery (a queue per caller is runtime
  provisioning the showcase doesn't need; the sweeper gives the same
  at-least-once semantics with one schedule); completing waits only via poll
  (breaks the callback promise and adds latency); a bus-based completion
  (the proposal emits no events).
- **D4 — `invoke`/`poll` are internal M2M command endpoints that return `200`
  with the result envelope for every business outcome.** `completed`,
  `accepted` and `failed` are all `200` bodies — `failed` is a normal result
  carrying the classified error, not an HTTP error. Non-200 is reserved for
  transport-level failures the seam classifies itself (401/403 auth, 400
  schema violation, hub outage): the delivered `HttpHubSeam` maps any
  `HTTPError` to `failed(retryable: true)`, so business outcomes must never
  surface as HTTP errors or a permanent failure would be retried forever.
  Errors use the TMF `Error` schema only on the management API.
- **D5 — Idempotency: the delivered `IdempotencyGateway` wraps `invoke` and
  the test call; the key is also forwarded to the target.** Invoke is wrapped
  in the principal-scoped gateway (shared `galaxy-idempotency` table): a
  resubmission with the same key returns the original result without a second
  target call, and a failed result does not consume the key (the caller's
  retry re-invokes). The caller's idempotency key is additionally forwarded to
  the target (header per the target's contract) so the target deduplicates
  too — the spec scenario's stub target dedupes on it. The test call is
  gateway-idempotent, satisfying "the target system is not called a second
  time" unconditionally.
- **D6 — Registry versioning: a current-entry table plus an immutable
  version table that doubles as the audit trail.** `hub_system` holds the
  current entry (the version that determines call behavior); every create,
  update, endpoint change and mode switch writes a new immutable row in
  `hub_system_version` (snapshot, actor, timestamp, changed fields) — prior
  versions stay readable and the audit trail is a query on that table. No
  separate audit table (the version row carries actor + changed fields, which
  is exactly what the spec's audit scenario reads). Mappings are versioned the
  same way (`hub_mapping`, ADR-0006's versioned-data pattern); the operation's
  mapping ref resolves to the **active** version at call time, so an update
  takes effect on subsequent calls with no deploy and no invoke-path cache.
- **D7 — Mappings are versioned JSONata templates with a
  proposed→active→retired lifecycle, evaluated data-only with a time limit.**
  A maintained pure-Python JSONata implementation is adopted (the LLD verifies
  the package; fallback is a restricted JSONata-subset evaluator — the spec
  fixes the language, not the package). Expressions are compile-validated at
  save time (invalid → 400, previous active version stays active); evaluation
  at call time runs against data only with a configured time limit — a
  timeout fails the call as retryable and no partially transformed payload is
  sent. Agent-proposed mappings are stored `proposed` and usable only after a
  human (integration-engineer) activates them; the proposal endpoint is the
  future agent's write path.
- **D8 — The SSRF guard is a resolve-validate-pin transport.** Every outbound
  call: https only → resolve the hostname → validate **all** resolved IPs
  against the blocked ranges (private, loopback, link-local, cloud-metadata
  `169.254.169.254`, unique-local) → connect the socket to the validated IP
  while presenting the original hostname for TLS SNI and the `Host` header →
  re-run the check on every DNS resolution. Connecting to the validated IP
  (not a re-resolved hostname) closes the DNS-rebinding TOCTOU the spec's
  re-resolution scenario targets. In `live` mode only registered hosts are
  allowed; in any mode an unregistered or blocked target is rejected with a
  TMF-shaped error before any network request. Rejected alternative: plain
  `urllib` with a post-hoc IP check (the OS re-resolves between check and
  connect — the rebinding window stays open).
- **D9 — Rate limiting is a per-system token bucket in DynamoDB (conditional
  updates); throttled calls are rejected as retryable.** The spec allows
  "held or rejected per the configured policy"; holding a Lambda is wasteful,
  so the hub rejects immediately with a retryable error and the caller's
  durable step (or sweeper) retries. The bucket state is hub-owned DynamoDB
  (`galaxy-hub-rate-limit`); the policy (requestsPerSecond, burst) is per-entry
  registry data.
- **D10 — Health checks: one scheduled Lambda at a fixed 1-minute cadence;
  per-entry intervals are data.** Registry entries are runtime data, so CDK
  cannot create one Scheduler rule per entry; instead a single EventBridge
  Scheduler rule fires every minute and the health Lambda runs each entry's
  check when due (`last_checked_at + intervalMinutes <= now`, default 5
  minutes). Status (`healthy`/`unhealthy`, last-check timestamp, warning) is
  stored on the entry and served through the registry API; an unhealthy system
  never blocks calls (the spec's scenario).
- **D11 — AuthN/AuthZ: management API = Cognito JWT + fail-closed Cedar;
  invoke/poll = M2M bearer; callback receiver = per-entry HMAC or OAuth.**
  Two new Cedar actions (`manageIntegrationSystem` — registry CRUD, mode
  switch, OpenAPI upload, test call; `manageMapping` — mapping CRUD and
  activation) registered additively in the identity-access schema, granted to
  the **integrationEngineer** role (seeded additively as a Cognito group +
  Cedar role attribute — the delivered seeded set is `admin` +
  `customerProjectManager`; the proposal's "no new role" means no new persona:
  integration-engineer is the AGENTS.md §1.2 persona) and to `admin` via the
  delivered blanket permit. Reads are auth-only (the delivered pattern — the
  registry is platform configuration, no per-customer scoping dimension
  exists). The hub API's audience includes the caller components' M2M client
  ids (imported from ComponentIdentities — no cycle: the hub stack depends on
  ComponentIdentities, which deploys first). No anonymous endpoints; the
  callback receiver authenticates systems by signature/token, never user
  tokens.
- **D12 — Secrets: ARN references only, in two namespaces.** Registry auth
  secrets and inbound callback secrets live in the hub-managed namespace
  `galaxy/dev/integration-hub/registry/<systemId>/*` (the hub's
  `GetSecretValue` grant is scoped to that pattern; an entry referencing an
  ARN outside it is rejected 400 — this keeps the grant expressible in IAM
  for runtime-data entries). Receiver callback secrets (`galaxy/dev/<caller>/
  callback-hmac`) are owned by the caller's stack (inventory-sync already
  creates its own) and the hub's grant covers the registered callers' ARNs
  explicitly. Secret values are written straight to Secrets Manager by the
  operator or Studio and never displayed back; a registration carrying an
  inline secret value is rejected 400 (spec scenario); `assert_no_secrets`
  guards every log line.
- **D13 — The hub emits no bus events and consumes none.** Health status,
  audit and completion state are served through the registry API and the
  correlation store, not the bus (proposal scope; Studio live updates are a
  change-9 UI concern). Consequently the hub has **no outbox table** and no
  entry in the hub's `GALAXY_OUTBOX_TABLES` registry — the sweeper registry is
  untouched.
- **D14 — Onboarding artifacts: OpenAPI descriptions in a hub-owned S3
  bucket, metadata in DSQL; the test call routes through the same invoke
  path.** Upload validates the description is a parsable OpenAPI 3.x document
  (invalid → 400 TMF Error), stores it in `galaxy-dev-integration-hub-openapi`
  (S3, encrypted, public access blocked) and records system/version/checksum
  in `hub_openapi`. The mapping-proposal endpoint stores proposals as
  `proposed` mappings (D7). The test call is an invoke through the identical
  path (SSRF guard, rate limit, mappings) and reports the target's response or
  a TMF-shaped error. Binding a system to a fulfillment-pattern step is
  service-catalog/orchestration territory — the hub only guarantees the
  registry id is stable.
- **D15 — A minimal contract-conformant stub target stands in for the change-8
  simulators (ADR-0008 pattern 3; the order-intake-stub precedent).** A tiny
  deployable stub (`Galaxy-dev-IntegrationHubStub`: one Lambda + HTTP API)
  behaves like a vendor fulfillment system — accepts a work request, returns
  an external ref, calls back to the hub's receiver with a valid HMAC, serves
  a status endpoint and `/health`, with a configurable reject/never-callback
  scenario — so the real-AWS integration suite and the demo run before change
  8 exists. It is test-scoped infrastructure, retired or absorbed when the
  Cosmos/OSO simulators land.
- **D16 — The inventory-sync seam flip is part of this change's migration
  plan (resolves m-0345).** Once the hub is deployed,
  `infra/lib/inventory-sync-stack.ts` switches `GALAXY_HUB_SEAM` from `stub`
  to `http` and sets `GALAXY_HUB_URL` from the IntegrationHub stack's API
  output; the test-scoped stub is deleted and `HttpHubSeam` takes over (the
  adapter module is the only code that touches the hub). This is an additive
  edit to another change's stack — the factory schedules it (it is the
  integration payoff of change 7 and the resolution of board red-flag m-0345);
  the hub's `hub_caller` seed registers inventory-sync (http mode) so the flip
  works end to end.

## Risks / Trade-offs

- **DNS rebinding around the SSRF guard** → the pinning transport (D8)
  connects to the validated IP with SNI/Host preserved, so a re-resolution
  cannot redirect the connection; the check re-runs on every resolution.
  Residual: a target that legitimately rotates IPs between checks is still
  validated per call.
- **Callback vs correlation-registration race** (an external system calls back
  before the hub has recorded the correlation) → the hub records the
  correlation **before** returning the invoke response (the target only learns
  the external ref from that response), and the callback receiver stores
  unknown/late completions for audit (202); a late correlation registration
  checks for a stored completion and completes immediately. The exactly-once
  invariant (D3) holds regardless of arrival order; the LLD pins the check
  ordering.
- **JSONata package maturity** → the LLD verifies the pure-Python package
  (maintenance, no network/file access by construction, evaluation time
  limit); fallback is a restricted JSONata-subset evaluator. The spec fixes
  the language, so a package swap never changes specs.
- **Delivery latency for http-mode callers** → fast-path immediate delivery
  from the callback receiver; the sweeper only retries failures (bounded
  backoff, then logged + metric, left for audit). A caller that misses a
  delivery reconciles through its own poll path (poll returns `confirmed` from
  the completion store), so the design is self-healing.
- **Hub outage** → callers classify hub-unavailable as retryable (the
  delivered seam does exactly this); registry data lives in DSQL (no loss);
  in-flight callbacks are stored by the receiver's audit path and replayed by
  the delivery sweeper.
- **Rate-limit bucket contention** → DynamoDB conditional updates at showcase
  volumes (≤ 10 systems, trivial call rates); no batching or sharding needed.
- **Test-scoped stub target drift** → D15's stub is explicitly retired/absorbed
  when change 8 lands (tracked in the migration plan); it must never become a
  de-facto simulator.
- **Real-AWS IAM gaps** (board m-0015 lesson: moto passes, real grant missing)
  → the hub's invoke path, callback receiver and delivery sweeper each get at
  least one real-AWS integration check before "done", not only Schemathesis
  and moto.
- **Cross-change stack edit (D16)** → the inventory-sync flip touches another
  change's stack; the factory schedules it and the flip is one env pair,
  trivially reversible (flip back to `stub`).

## Migration Plan

Additive delivery — no existing behavior changes; rollback is `cdk destroy` of
the new stacks plus flipping the seam back.

1. **Identity (additive):** register the `manageIntegrationSystem` and
   `manageMapping` Cedar actions in the identity-access schema; seed the
   `integrationEngineer` Cognito group + role attribute; seed the two Cedar
   grants (integrationEngineer + admin blanket).
2. **`Galaxy-dev-IntegrationHub` (new):** HTTP API (`GalaxyHttpApi`,
   authorizer seam unset — handler-side auth, the delivered pattern), router
   Lambda (management API + invoke/poll + callback receiver, per-route auth),
   health sweeper + delivery sweeper Lambdas (Scheduler rules), DSQL
   migrations (`hub_system`, `hub_system_version`, `hub_mapping`, `hub_openapi`,
   `hub_caller`), DynamoDB tables (`galaxy-hub-callback-correlation`,
   `galaxy-hub-rate-limit`), S3 bucket, seed custom resource (registers
   inventory-sync as an http-mode caller with its callback URL and receiver
   secret ARN). Deploy order: Foundation → Identity → ComponentIdentities →
   EventHub → … → IntegrationHub (consumes caller client ids from
   ComponentIdentities; runtime-only dependency on inventory-sync's secret and
   API endpoint).
3. **`Galaxy-dev-IntegrationHubStub` (new, test-scoped):** the minimal stub
   target (D15) with its registry callback secret in the hub-managed
   namespace; used by the real-AWS integration suite and the demo.
4. **Inventory-sync seam flip (D16, factory-scheduled):** set
   `GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` in
   `infra/lib/inventory-sync-stack.ts`, delete the test-scoped stub, redeploy
   InventorySync; the m-0345 dispatch legs (accepted→sent→confirmed, type
   events, reject→fallout, timeout/late-confirm, assignment-switch redirect)
   become runnable against dev.
5. **Demo + smoke:** register a system through the API → upload OpenAPI →
   accept a proposed mapping → test call → run a plan-item-style invoke →
   signed callback completes the wait → replayed callback acked, unsigned
   rejected → flip `mode` simulator→live and re-point the base URL (no
   deploy). Smoke tests hit the health endpoint and one invoke round-trip
   against the stub target.
6. **Retirement note:** the stub target (D15) is retired or absorbed when the
   change-8 simulators land; the inventory-sync test stub is deleted in step 4.

## Open Questions

Deferrable — none changes the specs, the approach or the task breakdown:

- The exact pure-Python JSONata package and its evaluation-limit enforcement
  mechanism (thread-timeout vs compile-time restriction) — LLD verifies the
  package (D7); the spec fixes JSONata + a time limit, not the package.
- The exact Durable Functions callback-completion mechanism change 6 will use
  (SDK callback API details) — change 6's LLD; the hub only needs the
  primitive "complete the wait identified by `callbackId` with this payload"
  (D2/D3).
- Whether the callback receiver should also accept the forwarded
  `correlationId` as a correlation fallback when a payload lacks the external
  ref — the spec requires systemId + externalRef correlation only; the LLD
  pins any fallback.

## High-level design

### Component view

New elements are marked **[new]**; delivered platform is consumed as-is;
planned consumers (change 6 orchestration, change 8 simulators, change 9
Studio) are dashed. External systems appear only through the hub.

```mermaid
graph TD
    subgraph Callers ["Callers of the hub seam"]
        IS["📦 inventory-sync<br/>(delivered; GALAXY_HUB_SEAM=http<br/>after the D16 flip)"]
        ORCH["🧭 orchestration plan items<br/>change 6 — planned durable caller<br/>(callbackId seam extension)"]
        TC["🧪 Test call / onboarding<br/>(internal, integration-engineer)"]
    end

    subgraph New ["☁️ Galaxy-dev-IntegrationHub — [new]"]
        HAPI["🌐 galaxy-dev-integration-hub<br/>API Gateway HTTP API"]
        HFN["🧩 router Lambda<br/>management API + invoke/poll<br/>+ callback receiver (per-route auth)"]
        HHS["💓 health sweeper Lambda<br/>(Scheduler, 1-min cadence)"]
        HDS["📬 delivery sweeper Lambda<br/>(Scheduler, retries undelivered)"]
        HDB[("🗄️ hub_system · hub_system_version<br/>hub_mapping · hub_openapi · hub_caller<br/>— DSQL, shared cluster")]
        HCB[("⚡ galaxy-hub-callback-correlation<br/>galaxy-hub-rate-limit<br/>— DynamoDB, TTL")]
        HS3[("🪣 galaxy-dev-integration-hub-openapi<br/>— S3")]
    end

    subgraph Stub ["🧪 Test-scoped — [new]"]
        STUB["🎭 IntegrationHubStub<br/>minimal vendor-like target<br/>(retired when change 8 lands)"]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>registry + receiver secrets"]
        CI["🪪 ComponentIdentities<br/>caller M2M client ids"]
    end

    subgraph Ext ["External systems (via registry entries)"]
        FUT["🔮 Cosmos / OSO / NRM / inventories<br/>simulators — change 8; live later"]
    end

    IS -->|"POST /invoke, /poll<br/>M2M bearer"| HAPI
    ORCH -.->|"POST /invoke (callbackId)<br/>M2M bearer"| HAPI
    TC -->|"management API + test call<br/>Cognito JWT"| HAPI
    HAPI -->|proxy| HFN
    HFN -->|JWT verify JWKS RS256| COG
    HFN -->|IsAuthorized fail closed| VP
    HFN -->|SQL via IAM auth token| HDB
    HDB --- FDB
    HFN -->|idempotency Get/Put| IDEM
    HFN -->|correlation + rate-limit| HCB
    HFN -->|OpenAPI store| HS3
    HFN -->|GetSecretValue scoped| SEC
    HFN -->|"SSRF-guarded pinned HTTPS<br/>registry credentials"| STUB
    HFN -.->|"SSRF-guarded HTTPS"| FUT
    HFN -->|"signed POST /callbacks/&lt;caller&gt;<br/>fast path"| IS
    HDS -->|"retry undelivered completions"| HCB
    HDS -.->|signed POST| IS
    HHS -->|"health GET per due entry"| STUB
    HHS --> HCB
    CI -.->|deploys: caller client ids → audience| HAPI
    STUB -.->|"POST /callbacks/{systemId}<br/>HMAC-signed"| HAPI

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class HAPI,HFN,HHS,HDS,HDB,HCB,HS3,STUB new
    class COG,VP,FDB,IDEM,SEC,CI existing
    class ORCH,FUT planned
```

**Deployment view.** Two new stacks plus additive identity entries, in this
deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → … → IntegrationHub
```

- **`Galaxy-dev-Identity`** (additive) — the two Cedar action registrations
  and the `integrationEngineer` role seed (D11).
- **`Galaxy-dev-ComponentIdentities`** (consumed, unchanged) — the hub API's
  audience imports the caller components' M2M client ids (inventory-sync's
  entry, added by its own change; orchestration's arrives with change 6).
  The hub publishes nothing, so it adds **no** `PUBLISHER_REGISTRY` entry.
- **`Galaxy-dev-IntegrationHub`** (new) — HTTP API, router Lambda, two
  sweeper Lambdas + Scheduler rules, DSQL migrations + seed, two DynamoDB
  tables, S3 bucket, Cedar policies, least-privilege IAM.
- **`Galaxy-dev-IntegrationHubStub`** (new, test-scoped) — the stub target
  (D15) with its own HTTP API, like a simulator (ADR-0008 pattern 1).
- **`Galaxy-dev-InventorySync`** (additive edit, D16, factory-scheduled) —
  the seam flip to `http` + `GALAXY_HUB_URL`.

Everything deploys to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token and outbound calls are public HTTPS
through the pinning transport (D8).

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `integration-hub` **[new]** | System registry (versioned, audited), four connector transports behind one invoke interface, JSONata mappings, callback receiver + completion routing, SSRF guard, rate limit, health checks, onboarding-wizard backend (OpenAPI upload, mapping proposals, test call) | TMF630 conventions govern the hub's own management API — Galaxy-internal resources under `/tmf-api/integrationHubManagement/v5` (`integrationSystem`, `mapping`, `openApiDescription`, `testCall`; the invoke/poll commands and the callback receiver are Galaxy extensions). **TMF652 / TMF640** apply southbound only where a registered system exposes them — such systems are called through the same generic transports with mappings; there is no TMF-specific connector | `integration-hub` |
| `inventory-sync` (delivered) | **Consumer:** dispatches inventory updates through the seam (invoke/poll), receives signed completions at `POST /callbacks/inventory-sync`; flips from `stub` to `http` (D16) | TMF637/638/639 outbound shapes (its own concern) | `inventory-sync` |
| `orchestration` (change 6, planned) | **Future consumer:** plan-item durable executions invoke through the seam with `callbackId`; the hub completes their waits; the coordinator/Studio control commands reuse the hub's completion primitive | TMF701 (its own API) | `orchestration` |
| `identity-access` (delivered) | JWT authentication, Cedar decisions (two new actions, additive), the `integrationEngineer` role seed | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `event-hub` (delivered) | **None** — the hub emits no bus events (D13); the publish boundary and sweeper registry are untouched | TMF688 (not used here) | `event-hub` |
| `simulators/*` (change 8, planned) | Registered systems: registry entries point at simulator URLs; the stub target (D15) stands in until they land | vendor-like APIs (their own contracts) | `simulators` |
| Studio (change 9, planned) | Registry/mapping/onboarding screens consume the management API; live updates are a UI concern | — | `studio` |

### Key flows

**Flow 1 — Sync path: a `rest-sync` invoke (test call or plan-item-style call).**

```mermaid
sequenceDiagram
    participant C as 📦 Caller (M2M) / 🧪 test call
    participant API as 🌐 galaxy-dev-integration-hub
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL (hub tables)
    participant RL as ⚡ rate-limit bucket
    participant T as 🎭 Registered system

    C->>API: POST /invoke {systemId, operation, payload,<br/>idempotencyKey, correlationId} + M2M bearer
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify M2M token<br/>(audience includes the caller client id)
    alt token missing/invalid
        FN-->>C: 401 (seam classifies retryable; a config fault)
    end
    FN->>FN: IdempotencyGateway check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>C: original ConnectorResult (no second target call)
    end
    FN->>DB: read current registry entry + active mappings<br/>(hub_system, hub_mapping — no cache, D6)
    alt unknown systemId / operation
        FN-->>C: 200 {status: failed, error: {retryable: false,<br/>code: unknown-system}} (D4 — business outcome)
    end
    FN->>FN: SSRF guard: https + registered host +<br/>resolve-validate-pin (D8)
    alt blocked / unregistered / http
        FN-->>C: TMF-shaped 400; NO network request
    end
    FN->>RL: token-bucket conditional update
    alt over limit
        FN-->>C: 200 {status: failed, error: {retryable: true,<br/>code: rate-limited}} (D9)
    end
    FN->>FN: request mapping (JSONata, time-limited)
    alt mapping error / timeout
        FN-->>C: 200 {status: failed, error: {retryable: true}};<br/>no partially transformed payload sent
    end
    FN->>T: HTTPS call (entry timeouts, registry credentials,<br/>X-Correlation-Id + Idempotency-Key forwarded)
    alt connect failure
        FN->>T: one immediate connection retry, then stop (D1/§2.4)
    end
    alt timeout / 429 / 5xx
        FN-->>C: 200 {status: failed, error: {retryable: true}}
    else 4xx validation/auth
        FN-->>C: 200 {status: failed, error: {retryable: false}}
    else success
        FN->>FN: response mapping → data; extract externalRef
        FN-->>C: 200 {status: completed, data, externalRef}
    end
    FN->>DB: (idempotency gateway stores the result; key not consumed on failure)
```

**Flow 2 — Async path: `rest-callback` invoke, signed callback, completion.**

```mermaid
sequenceDiagram
    participant C as 📦 Caller (http mode: inventory-sync)
    participant FN as 🧩 router Lambda
    participant CB as ⚡ callback-correlation store
    participant T as 🎭 Registered system
    participant REC as 📬 callback receiver (same Lambda)
    participant DS as 📬 delivery sweeper

    C->>FN: POST /invoke (operation completion: callback)
    FN->>T: HTTPS request (as flow 1)
    T-->>FN: 202 + external ref
    FN->>CB: record correlation {systemId#externalRef →<br/>caller, mode: http, delivered: false}<br/>BEFORE returning (race close, D3)
    FN-->>C: 200 {status: accepted, externalRef}
    Note over C: caller waits (its own mechanism)

    T->>REC: POST /callbacks/{systemId}<br/>X-Galaxy-Signature + X-Galaxy-Timestamp<br/>{externalRef at externalRefPath, …}
    REC->>REC: verify HMAC (registry callback secret,<br/>5-min replay window, constant-time)<br/>or OAuth bearer per entry config
    alt bad signature / stale timestamp
        REC-->>T: 401; logged with correlation id; no state change
    end
    REC->>REC: validate payload against response mapping
    alt mapping fails
        REC-->>T: 4xx TMF-shaped; wait not resolved; audit record
    end
    REC->>CB: lookup systemId#externalRef
    alt unknown / late ref
        REC-->>T: 202; completion stored for audit; no wait resolved
    end
    alt duplicate (already completed)
        REC-->>T: 200 no-op (exactly-once, D3)
    end
    REC->>CB: mark completed {result, confirmedAt}
    alt caller mode: http
        REC->>C: fast-path signed POST {externalRef,<br/>confirmationId, result}
        C-->>REC: 200 (guarded transition; redelivery = no-op)
        REC->>CB: delivered: true
    else caller mode: durable (change 6)
        REC->>REC: complete the Durable Functions wait<br/>{kind: "result", …} via callbackId
    end
    Note over DS,CB: failure path — delivery failed / caller down
    DS->>CB: scan undelivered completions (bounded backoff)
    DS->>C: retry signed POST; then log + metric, leave for audit
```

**Flow 3 — Poll path: `rest-poll` operation and the polling fallback.**

```mermaid
sequenceDiagram
    participant C as 📦 Caller (sweeper fallback)
    participant FN as 🧩 router Lambda
    participant CB as ⚡ callback-correlation store
    participant T as 🎭 Registered system

    C->>FN: POST /poll {systemId, operation, externalRef, correlationId}
    FN->>CB: lookup systemId#externalRef
    alt completion already recorded (callback arrived, or earlier poll)
        FN-->>C: 200 {status: confirmed, data, confirmedAt}
    else no completion yet
        FN->>T: GET the operation's status path (SSRF guard,<br/>rate limit, response mapping as flow 1)
        alt target reports terminal success
            FN->>CB: record completion {confirmed, confirmedAt}
            FN-->>C: 200 {status: confirmed, data, confirmedAt}
        else target reports failure
            FN-->>C: 200 {status: failed, error: classified}
        else still pending
            FN-->>C: 200 {status: pending}
        end
    end
    Note over C: the caller's own reconciliation (e.g. inventory-sync's<br/>guarded confirmation) applies the result exactly once
```

**Flow 4 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant C as 📦 Caller / 🧪 engineer
    participant FN as 🧩 router Lambda
    participant T as 🎭 Registered system

    Note over C,T: A — retryable vs non-retryable classification
    C->>FN: POST /invoke
    FN->>T: call
    T--xFN: timeout / 429 / 5xx
    FN-->>C: 200 {failed, retryable: true} — caller's durable step<br/>retries with the SAME key; key not consumed
    FN->>T: retry (target dedupes on the forwarded key)
    T-->>FN: success
    FN-->>C: original result (gateway) — exactly one operation at the target
    FN->>T: call (validation scenario)
    T-->>FN: 400/401/403
    FN-->>C: 200 {failed, retryable: false} — no retry

    Note over C,T: B — SSRF guard
    C->>FN: invoke an entry resolving to 169.254.169.254 / private range
    FN-->>C: TMF-shaped 400 BEFORE any network request
    C->>FN: invoke an http:// entry
    FN-->>C: TMF-shaped 400; no network request
    C->>FN: invoke a host not registered
    FN-->>C: TMF-shaped error; no network request

    Note over C,T: C — callback receiver guards
    T->>FN: callback without valid signature
    FN-->>T: 401; rejection logged with correlation id; wait NOT resolved
    T->>FN: callback with timestamp older than 5 minutes
    FN-->>T: rejected; wait NOT resolved
    T->>FN: callback for an unregistered systemId
    FN-->>T: 404 TMF-shaped; not processed
    T->>FN: valid callback, then the SAME callback again
    FN-->>T: first resolves the wait; duplicate acked, no side effects

    Note over C,T: D — test call idempotency
    C->>FN: POST testCall {Idempotency-Key: k1}
    FN->>T: call
    C->>FN: resubmit testCall {k1}
    FN-->>C: original result; target NOT called a second time
```

**Flow 5 — Onboarding demo path (configuration only, no deploy).**

```mermaid
sequenceDiagram
    participant E as 🧑‍💻 Integration engineer (Studio later)
    participant FN as 🧩 router Lambda
    participant S3 as 🪣 S3 openapi store
    participant T as 🎭 Registered system / stub target

    E->>FN: POST integrationSystem {kind, mode: simulator,<br/>baseUrl, oauth2 + secretArn, operations + mappings}
    FN->>FN: Cedar manageIntegrationSystem; SSRF-validate baseUrl;<br/>reject inline secret values; write hub_system + version
    FN-->>E: 201 (no secret value anywhere)
    E->>FN: POST openApiDescription (upload)
    FN->>S3: store; record metadata in hub_openapi
    FN-->>E: 201 (invalid description → 400 TMF-shaped)
    Note over E,FN: mapping proposal (future agent writes here too)
    E->>FN: POST mapping {status: proposed} → later POST activate
    FN-->>E: proposed mappings are NOT used until activated (D7)
    E->>FN: POST testCall
    FN->>T: invoke through the identical path (flow 1)
    FN-->>E: target response or TMF-shaped error
    E->>FN: PATCH integrationSystem {mode: live, baseUrl: <live URL>}
    FN->>FN: new version + audit record; SSRF re-validation
    FN-->>E: 200 — subsequent calls go to the live URL, NO deploy
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | — | — | — | **None.** The hub emits no bus events (proposal scope; D13). Health status, audit and completion state are served through the registry API and the correlation store. |
| Consumed | — | — | — | **None.** The hub subscribes to nothing; inbound interactions are REST invokes and signed callbacks. |

Consequences: no AsyncAPI contract for this change; no outbox table for the
hub; the event-hub's `GALAXY_OUTBOX_TABLES` registry is untouched. Studio's
live updates for registry/health changes (change 9) are a UI concern
(AppSync Events), not a hub event.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `hub_system` (id, kind, mode, base_url, auth/callback/timeout/retry/rate-limit/health config jsonb, operations jsonb, current version, health status + last-check) | `integration-hub` | current version determines call behavior (D6); `kind`/`mode`/completion-mode are text + CHECK (DSQL has no CREATE TYPE); async index on `kind`/`mode` for the collection filters |
| `hub_system_version` (system ref, version, snapshot jsonb, actor, timestamp, changed fields jsonb) | `integration-hub` | immutable; doubles as the audit trail (D6); prior versions readable |
| `hub_mapping` (mapping id, version, status proposed/active/retired, direction request/response, expression, system ref, actors, timestamps) | `integration-hub` | versioned data contract (ADR-0006 pattern); unique (id, version); the active version resolves at call time |
| `hub_openapi` (system ref, version, S3 key, checksum, uploader, timestamp) | `integration-hub` | metadata only; the description lives in S3 |
| `hub_caller` (component, M2M client id, completion mode durable/http, callback URL, receiver-secret ARN, enabled) | `integration-hub` | CDK-seeded registry (D3); inventory-sync seeded by this change, orchestration with change 6 |
| `galaxy-hub-callback-correlation` (DynamoDB; pk `systemId#externalRef`; caller, mode, callbackId, result jsonb, confirmedAt, delivered, TTL) | `integration-hub` | the completion/correlation store (D3/ADR-0012); durable callers never touch it directly — they pass `callbackId` through invoke |
| `galaxy-hub-rate-limit` (DynamoDB; per-system token bucket) | `integration-hub` | conditional updates (D9) |
| `galaxy-dev-integration-hub-openapi` (S3) | `integration-hub` | encrypted, public access blocked; versioned objects per upload |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys via the delivered `IdempotencyGateway` (D5) |
| Registry auth + inbound callback secrets (`galaxy/dev/integration-hub/registry/<systemId>/*`) | operator / Studio writes; hub reads | ARN references only in the registry (D12) |
| Receiver callback secrets (`galaxy/dev/<caller>/callback-hmac`) | the caller's stack (e.g. inventory-sync) | the hub reads them to sign completions (D12) |
| Caller state (inventory-sync instructions, projections; orchestration plans) | the caller components | untouched by the hub |

**Read models / projections:** none in this change. Health status and audit
are served directly from the hub's own tables; there are no cross-component
projections (AGENTS.md §2.2 rule 7 applies to order status, not to hub
configuration).

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Registered systems (stub target now; simulators change 8; live later) | outbound | `rest-sync`, `rest-callback`, `rest-poll`, `queue` transports (plug-in architecture — one `invoke` interface, transport per entry/operation) | per entry: none / API key / basic / OAuth2 client credentials (secret ARN only) | The only outbound path; SSRF guard (D8), entry timeouts, rate limit (D9), one immediate connection retry (D1); idempotency key + correlation id forwarded |
| Caller components (inventory-sync now; orchestration change 6) | inbound + outbound | `POST /invoke`, `POST /poll` (M2M bearer); signed `POST /callbacks/<caller>` (fast path + delivery sweeper) | caller's dedicated M2M client (ComponentIdentities); HMAC with the receiver secret for completions | The seam contract (D2/ADR-0011); inventory-sync flips `stub`→`http` (D16) |
| External systems → hub | inbound | `POST /callbacks/{systemId}` (webhook) | per-entry HMAC (registry callback secret, 5-min replay window) or OAuth bearer | Verification → correlation → exactly-once completion (D3/ADR-0012); unknown/late refs stored 202; duplicates no-op |
| Secrets Manager | outbound | `GetSecretValue` | IAM (scoped to the two namespaces, D12) | Registry credentials + callback secrets + receiver secrets at call time; values never logged or displayed |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed (D11) |
| ComponentIdentities | deploy-time | stack outputs | — | Caller M2M client ids → hub audience; no new registry entry (the hub publishes nothing) |
| inventory-sync stack | deploy-time | stack outputs + one additive env edit | — | Its API endpoint seeds the caller callback URL; the seam flip (D16) resolves m-0345 |

### Agents and MCP

None in this change (proposal scope). The seams: the hub's OpenAPI contract
(`contracts/openapi/integration-hub.yaml`) is the future MCP tool surface via
AgentCore Gateway, and the **integration-onboarding agent** (a later change)
will consume those tools — reading the uploaded OpenAPI and writing mapping
proposals through the proposal endpoint (stored `proposed`, human-activated,
D7). The contract is therefore kept strictly TMF630-conformant on the
management API (Galaxy extensions clearly marked) so it doubles as the tool
schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — handler-side auth so 401s keep the TMF `Error` body, the
  delivered pattern); (2) caller components → invoke/poll (M2M bearer; the
  audience gate + command endpoints authorize by client identity, with the
  `hub_caller` registry binding caller → completion mode); (3) external
  systems → callback receiver (HMAC/OAuth per entry — never user tokens); (4)
  hub → registered systems (the SSRF-guarded pinning transport, D8); (5) hub →
  DSQL/DynamoDB/S3/Secrets Manager (IAM, no VPC); (6) hub → caller callback
  URLs (signed, but the URL is hub-registered data — a malicious registry
  write could redirect completions, so registry writes are
  integration-engineer-gated and audited).
- **AuthN:** Cognito JWT (RS256, cached JWKS, `token_use=access`, audience =
  PKCE client + caller M2M client ids) for the management API; M2M client
  credentials for invoke/poll; HMAC signature or OAuth bearer for callbacks.
- **AuthZ:** one fail-closed Cedar decision per management **command**
  (`manageIntegrationSystem`, `manageMapping`; integrationEngineer role +
  admin blanket; deny → 403 + audit, VP error → 503 + audit). Reads are
  auth-only (D11 — no per-customer scoping dimension exists for platform
  configuration). Invoke/poll are authorized by the M2M client identity bound
  in `hub_caller` (a caller can only invoke, and completions route only to
  its registered target).
- **Secrets:** values live **only** in Secrets Manager; the registry stores
  ARNs only and rejects inline secret values (400); the hub's
  `GetSecretValue` grant is scoped to `galaxy/dev/integration-hub/registry/*`
  plus the explicitly registered receiver-secret ARNs (D12);
  `assert_no_secrets` + the redaction filter guard every log line; secrets
  never enter step results, events (the hub emits none) or callback payloads.
- **SSRF:** the pinning transport (D8) — https only, registered hosts,
  blocked ranges (private, loopback, link-local, `169.254.169.254`,
  unique-local) rejected before any network request, re-checked on every DNS
  resolution; `live` mode restricts to registered hosts.
- **Payload handling:** full payloads are never logged (redacted summaries +
  payload hashes, per the integration-hub skill); payloads may carry
  enterprise customer references (business-confidential, not PII in the
  walking skeleton); mapped results stored in the correlation store carry TTL.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the field; SQL parameterized only; OpenAPI uploads
  validated as parsable OpenAPI 3.x; JSONata expressions compile-validated at
  save time and evaluated data-only with a time limit (D7); callback payloads
  validated against the response mapping before any state change.
- **Idempotency:** invoke and test call wrapped in the delivered
  `IdempotencyGateway` (principal-scoped; failures don't consume the key, D5);
  the key is forwarded to targets; callback completions are exactly-once (D3).

### NFRs

- **Latency (sync APIs):** p95 ≤ 1 s for `invoke` (includes registry read,
  mapping evaluation, rate-limit check, the target call with its entry
  timeouts — the target dominates); p95 ≤ 300 ms for management reads and
  registry writes; p95 ≤ 500 ms for the callback receiver (verify + correlate
  + complete/deliver). Poll p95 ≤ 1 s (one status call).
- **Showcase volumes:** ≤ 10 registered systems, ≤ 100 invokes/minute, ≤ 1,000
  registry versions and mappings, trivial callback rates — every service is
  far below its limits; no batching, partitioning or caching beyond the
  small JWKS cache.
- **Availability:** no singletons and no always-on compute; Lambda, DSQL and
  DynamoDB are multi-AZ; a target outage surfaces as retryable failures the
  caller's durable step retries; a hub outage makes the seam classify
  hub-unavailable as retryable (the delivered behavior) and the delivery
  sweeper replays undelivered completions; a Cedar outage fails management
  commands closed (503) while invoke/poll (M2M, no Cedar) keep working.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, DSQL ACU-
  seconds (shared cluster), DynamoDB on-demand (two small tables + shared
  idempotency table), S3 (one small bucket), EventBridge Scheduler (two new
  schedules — health + delivery — usage-based per invocation, matching the
  existing sweeper pattern; no hourly charge). The only per-month charge is
  Secrets Manager: a handful of new secrets (registry callback secrets, the
  stub target's) at ~$0.40/month each — the accepted ADR-0003 category.
  `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token from Lambda; outbound calls are
  public HTTPS through the pinning transport (D8) — no VPC-bound service, no
  NAT gateway.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per new unit (`Galaxy-dev-IntegrationHub`,
  `Galaxy-dev-IntegrationHubStub`), shared `GalaxyPythonFunction` /
  `GalaxyHttpApi` constructs, `cdk-nag` clean, tagged `project=galaxy`,
  `env=dev`, `component=<stack>`; deploy order Foundation → Identity →
  ComponentIdentities → EventHub → … → IntegrationHub.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect; VP `IsAuthorized`; Cognito JWKS fetch; `GetSecretValue` scoped to
  the two secret namespaces (D12); DynamoDB on the two hub tables + shared
  idempotency table; S3 on the hub bucket; Scheduler invoke on the hub's own
  functions); no IAM users, no roles assigned to team members.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** exact Galaxy-internal resource paths and field names under
   `/tmf-api/integrationHubManagement/v5` (`integrationSystem`, `mapping`,
   `openApiDescription`, `testCall`); the invoke/poll request/response
   schemas pinning the seam wire shapes (matching
   `services/inventory-sync/src/inventory_sync/hub_adapter.py` exactly,
   including the optional `callbackId`); the callback receiver path and
   headers (`X-Galaxy-Signature` canonical string, `X-Galaxy-Timestamp`
   format); the completion-delivery payload `{externalRef, confirmationId,
   result}`; the TMF `Error` mapping for every failure mode.
2. **Data model:** DDL for the five DSQL tables (DSQL rules: text + CHECK
   enums, async indexes, no CASCADE reliance), the jsonb layouts (operations,
   registry config, mapping expressions), the correlation and rate-limit
   table designs (pk/sk, TTL values), and the OCC analysis (registry writes
   vs concurrent invokes; correlation-store conditional writes).
3. **Domain model:** the exact error-classification predicate (the retryable
   set: connection errors, read timeouts, 429, 5xx, throttling, rate-limit
   rejection, mapping timeout — vs non-retryable: 4xx validation/auth,
   unknown system/operation, SSRF rejection); the token-bucket parameters and
   conditional-update algorithm; the JSONata evaluation limits (compile check
   at save, enforcement mechanism at call time); the registry-read decision
   (no invoke-path cache, D6 — confirm the DSQL point-read cost).
4. **Seam mechanics:** the callback-vs-correlation race close (exact check
   ordering in the invoke handler and the callback receiver); the durable
   completion primitive for change 6 (complete the wait by `callbackId` with
   `{kind: "result", ...}`; the control-command reuse note); the delivery
   sweeper's backoff bounds and terminal-failure handling (log + metric +
   audit); the `confirmationId` generation and caller-side dedupe contract.
5. **SSRF transport:** the pinning implementation (getaddrinfo → range
   validation of all resolved IPs → connect to the validated IP with SNI =
   hostname → `Host` header), the blocked-range list, the re-check behavior,
   and the `live`-mode host allow-list mechanics.
6. **IAM/stack:** per-function grants; the `GetSecretValue` scopes (registry
   namespace pattern + explicit receiver-secret ARNs); the cross-stack
   references (caller client ids from ComponentIdentities, inventory-sync API
   endpoint for the seed); the stub target stack (D15) and its callback
   secret; the additive identity entries (Cedar actions, role seed).
7. **Tests:** the traceability plan from every spec scenario to an automated
   test — including the SSRF re-resolution scenario, the mapping-timeout
   scenario, the callback replay window and duplicate/unknown-ref legs, the
   test-call idempotency leg, and the real-AWS checks the Risks section
   requires (invoke path, callback receiver, delivery sweeper).

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups the HLD listed above and is the buildable source for `tasks.md`.
Contracts: `contracts/openapi/integration-hub.yaml` (no AsyncAPI file — the
hub emits no events, D13).)*
