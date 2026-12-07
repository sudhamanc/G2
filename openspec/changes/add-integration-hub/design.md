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
  Four Cedar actions (`manageIntegrationSystem` — registry CRUD, mode
  switch, OpenAPI upload, test call; `manageMapping` — mapping CRUD and
  activation; `viewIntegrationSystem` and `viewMapping` — the management
  reads) registered additively in the identity-access schema, granted to
  the **integrationEngineer** role (seeded additively as a Cognito group +
  Cedar role attribute — the delivered seeded set is `admin` +
  `customerProjectManager`; the proposal's "no new role" means no new persona:
  integration-engineer is the AGENTS.md §1.2 persona) and to `admin` via the
  delivered blanket permit. **Reads are Cedar-gated too** (threat-model
  cycle 1, F-01): `viewIntegrationSystem` (registry entries, version history,
  uploaded OpenAPI descriptions) and `viewMapping` (mappings) are granted to
  integrationEngineer + admin and **not** to `customerProjectManager` — the
  registry exposes internal system topology (endpoints, auth config, secret
  ARNs, operation paths, payload shapes), so auth-only reads would be
  internal-topology reconnaissance for an external persona. Reads fail closed
  like commands (deny → 403, VP error → 503). The alternative — restricting
  the hub API's audience so portal tokens are rejected — was rejected:
  invoke/poll share the API and the audience must include caller client ids;
  a role-based read gate is the precise instrument. The hub API's audience
  includes the caller components' M2M client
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

1. **Identity (additive):** register the `manageIntegrationSystem`,
   `manageMapping`, `viewIntegrationSystem` and `viewMapping` Cedar actions
   in the identity-access schema; seed the `integrationEngineer` Cognito
   group + role attribute; seed the Cedar grants (integrationEngineer +
   admin blanket — all four actions; the read actions are **not** granted to
   `customerProjectManager`).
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
- **AuthZ:** one fail-closed Cedar decision per management operation —
  commands (`manageIntegrationSystem`, `manageMapping`) **and reads**
  (`viewIntegrationSystem`, `viewMapping`; integrationEngineer role + admin
  blanket; deny → 403 + audit, VP error → 503 + audit). Reads are gated
  because the registry is internal platform configuration (endpoints, secret
  ARNs, operation paths, payload shapes) — `customerProjectManager` is not
  granted the read actions (threat-model cycle 1, F-01; D11). Invoke/poll are
  authorized by the M2M client identity bound in `hub_caller` (a caller can
  only invoke, and completions route only to its registered target).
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
Contracts: `contracts/openapi/integration-hub.yaml` — no AsyncAPI file, the
hub emits no events (D13).)*

Owned by the **technical-designer** (LLD). This section answers the seven
question groups the HLD listed under *For detailed design* (§1 Contracts,
§2 Data model, §3 Domain model / error classification, §4 Seam mechanics,
§5 SSRF transport, §6 IAM/stack, §7 Tests) and resolves the three HLD open
questions (§14). It is the buildable source for `tasks.md`.

The hub runs **no durable executions** (plain Lambdas + EventBridge
Scheduler, HLD D10/Non-Goals) and emits **no bus events** (D13 — confirmed:
the proposal's Impact section states "No AsyncAPI contract: the hub emits no
bus events", so no `contracts/asyncapi/integration-hub.yaml` exists and the
event-hub's `GALAXY_OUTBOX_TABLES` registry is untouched). The only durable
interaction is the **completion primitive change 6 reuses** (§4.5): the hub
completes a caller's Durable Functions wait by `callbackId`. No MCP tools,
no ADK agent and no UI ship in this change (proposal scope); the management
contract is kept strictly TMF630-conformant so it doubles as the future
AgentCore Gateway tool surface without rework (HLD "Agents and MCP").

### 1. Contracts

**File:** `contracts/openapi/integration-hub.yaml` (OpenAPI 3.1,
`info.version: 1.0.0`, Redocly-lint clean with the recommended ruleset —
zero errors, zero warnings). One HTTP API, three path families (the seam
commands and the callback receiver live at the API **root** because the
delivered adapter posts to `{GALAXY_HUB_URL}/invoke` / `/poll` directly; the
management API lives under `/tmf-api/integrationHubManagement/v5`).

| Family | Operations (operationId) | Auth |
|---|---|---|
| Management — `integrationSystem` | `listIntegrationSystem`, `createIntegrationSystem`, `getIntegrationSystem`, `patchIntegrationSystem`, `deleteIntegrationSystem`, `listIntegrationSystemVersions` | Cognito JWT; reads + `viewIntegrationSystem`, mutations + `manageIntegrationSystem` Cedar |
| Management — `mapping` | `listMapping`, `createMapping`, `getMapping`, `createMappingVersion`, `activateMapping`, `retireMapping` | Cognito JWT; reads + `viewMapping`, mutations + `manageMapping` Cedar |
| Management — `openApiDescription` | `listOpenApiDescription`, `createOpenApiDescription`, `getOpenApiDescription`, `getOpenApiDescriptionContent` | Cognito JWT; reads + `viewIntegrationSystem`, upload + `manageIntegrationSystem` Cedar |
| Management — `testCall` | `createTestCall` | Cognito JWT + `manageIntegrationSystem` Cedar |
| Seam (Galaxy extensions) | `invoke` (`POST /invoke`), `poll` (`POST /poll`) | M2M bearer + `hub_caller` gate |
| Callback receiver | `receiveCallback` (`POST /callbacks/{systemId}`) | Per-entry HMAC (`X-Galaxy-Signature` + `X-Galaxy-Timestamp`) **or** OAuth bearer |

**Pinned wire details (the contract is the source of truth):**

- **Seam shapes (ADR-0011, fixed by the delivered adapter).** `POST /invoke`
  body `{systemId, operation, payload, idempotencyKey, correlationId,
  callbackId?}` → `200 {status: completed|accepted|failed, externalRef?,
  data?, error?: {retryable, code, message}}` for **every** business outcome;
  `POST /poll` body `{systemId, operation, externalRef, correlationId}` →
  `200 {status: confirmed|pending|failed, data?, confirmedAt?, error?}`.
  Non-200 on the seam is reserved for transport-level faults: `400` schema,
  `401` token, `403 CallerNotRegistered`, `500`, `503`. Unknown
  system/operation is a `200 {failed, unknown-system}` business outcome —
  never a 404 on the seam (the seam maps any HTTPError to retryable, so a
  permanent failure must not surface as one).
- **Callback receiver.** `X-Galaxy-Signature` = HMAC-SHA256 over
  `"<X-Galaxy-Timestamp>.<raw body>"` (hex), constant-time compare;
  `X-Galaxy-Timestamp` = Unix epoch seconds; 5-minute replay window.
  Responses: `200 {result: completed|duplicate}`, `202 {result:
  stored-for-audit}`, `400` (`InvalidCallbackPayload` / `MissingExternalRef`),
  `401` (`InvalidSignature`), `404` (unregistered system).
- **Registry resource fields.** `id` (caller-chosen kebab-case, immutable),
  `name`, `description`, `kind`, `mode`, `baseUrl` (https only), `auth`,
  `callback`, `timeouts`, `retry`, `rateLimit`, `operations[]`, `health`,
  optional `queue` (queue-transport config), read-only `version`,
  `healthStatus`, `healthCheckedAt`, `createdAt`, `updatedAt`. Operation
  fields: `name`, `transport` (`rest`|`queue`, default `rest`), `method`,
  `path`, `completion` (`sync`|`callback`|`poll`), `requestMapping`,
  `responseMapping`, `externalRefPath`, `status` (poll status-query config).
  Conditional requirements (runtime-enforced, `400 InvalidInput`): `rest`
  requires `method`+`path`; `callback`/`poll` require `externalRefPath`;
  `poll` requires `status`; `queue` requires the entry's `queue` config;
   auth type `api-key` requires `headerName`+`secretArn`, `basic` requires
   `secretArn`, `oauth2-client-credentials` requires `tokenUrl`+`secretArn`;
  `verification: hmac-sha256` requires `secretArn`, `verification:
  oauth-bearer` requires `tokenUrl` (the introspection endpoint, pinned to
  the entry's registered host — §4.2/§5).
- **Mapping resource fields.** `id` (caller-chosen kebab-case, globally
  unique), `systemId`, `direction` (`request`|`response`), `version`,
  `status` (`proposed`|`active`|`retired`), `expression` (JSONata),
  `description`, actors/timestamps. Operation mapping refs accept a bare
  mapping id or `<systemId>/<mappingId>` (the skill's registry shape); both
  resolve to the **active** version at call time.
- **TMF630 conventions** on every management resource: `id`/`href`/`@type`;
  `offset`/`limit` + `X-Total-Count`/`X-Result-Count`; top-level-only
  `fields=`; `PATCH application/merge-patch+json` against a closed
  allow-list (unknown key → `400`, arrays replaced wholesale, `null`
  rejected); TMF `Error`; `Idempotency-Key` required on creation commands
  (`createIntegrationSystem`, `createMapping`, `createMappingVersion`,
  `createOpenApiDescription`, `createTestCall`) and optional on
  state-idempotent commands (`patchIntegrationSystem`, `activateMapping`,
  `retireMapping`); `X-Correlation-Id` on every request/response.

**Versioning notes.** `info.version` follows semver; the TMF base path is
`v5`. Evolution rules: additive optional fields and new enum values are
minor bumps; **breaking** changes (field removal/rename, semantic change,
new required field) require a new major TMF path version
(`/v6`) plus an OpenSpec change and an ADR. The seam shapes are frozen by
ADR-0011 — any change to them is a change-6-scale decision, not a contract
edit. Generated clients: `packages/api-clients` (TS) generates from this
contract in the change-9 Studio work; the hub's Python request/response
models are hand-written Pydantic v2 models **mirroring this contract**
(§8.1: contract-first; drift is a defect — the Schemathesis suite in §13
guards it).

### 2. Data model

#### 2.1 DSQL tables (shared cluster, `hub_` prefix, migrations in `services/integration-hub/migrations/`)

All enums are `text` + `CHECK` (DSQL has no `CREATE TYPE`); every field
filtered or sorted is a **typed column** (jsonb is never filtered or sorted
on — one recorded exception, the health-interval filter, see the Notes
below); indexes are `CREATE INDEX ASYNC`; no `CASCADE` reliance (the
registry soft-deletes); all SQL parameterized.

```sql
-- 0001_hub_system.sql — the current registry entry (the version that
-- determines call behavior, D6). Soft delete: deleted_at.
CREATE TABLE hub_system (
  id                text PRIMARY KEY,              -- caller-chosen kebab-case
  name              text NOT NULL,
  description       text,
  kind              text NOT NULL CHECK (kind IN ('fulfillment','billing','inventory','party','cpq')),
  mode              text NOT NULL CHECK (mode IN ('simulator','live')),
  base_url          text NOT NULL,
  auth              jsonb NOT NULL,                -- {type, headerName?, tokenUrl?, scopes?, secretArn?}
  callback          jsonb NOT NULL,                -- {mode, verification, secretArn?}
  timeouts          jsonb NOT NULL,                -- {connectMs, readMs}
  retry             jsonb NOT NULL,                -- {maxAttempts, initialInterval, backoffCoefficient, maxInterval}
  rate_limit        jsonb NOT NULL,                -- {requestsPerSecond, burst}
  operations        jsonb NOT NULL,                -- [ {name, transport?, method?, path?, completion, requestMapping?, responseMapping?, externalRefPath?, status?} ]
  health            jsonb NOT NULL,                -- {path, intervalMinutes}
  queue             jsonb,                         -- {type, destination, detailType?} — required when any operation uses transport=queue
  health_status     text NOT NULL DEFAULT 'unknown' CHECK (health_status IN ('healthy','unhealthy','unknown')),
  health_checked_at timestamptz,
  current_version   integer NOT NULL DEFAULT 1,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  deleted_at        timestamptz
);
CREATE INDEX ASYNC hub_system_kind_mode_idx ON hub_system (kind, mode);
CREATE INDEX ASYNC hub_system_health_due_idx ON hub_system (health_checked_at) WHERE deleted_at IS NULL;

-- 0002_hub_system_version.sql — immutable version rows; doubles as the
-- audit trail (D6). Append-only; never updated or deleted.
CREATE TABLE hub_system_version (
  system_id      text NOT NULL REFERENCES hub_system (id),
  version        integer NOT NULL,
  action         text NOT NULL CHECK (action IN ('created','updated','deleted')),
  snapshot       jsonb NOT NULL,                   -- full entry content at this version (no secret values)
  changed_fields jsonb NOT NULL,                   -- [field names the update touched]
  actor          text NOT NULL,                    -- user sub or client id
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (system_id, version)
);
CREATE INDEX ASYNC hub_system_version_created_idx ON hub_system_version (system_id, created_at DESC);

-- 0003_hub_mapping.sql — versioned JSONata mappings (ADR-0006 pattern).
-- At most one ACTIVE version per mapping id, enforced transactionally
-- (§2.5), not by a partial unique index.
CREATE TABLE hub_mapping (
  id           text NOT NULL,                      -- caller-chosen kebab-case, globally unique
  version      integer NOT NULL,
  system_id    text NOT NULL REFERENCES hub_system (id),
  direction    text NOT NULL CHECK (direction IN ('request','response')),
  status       text NOT NULL CHECK (status IN ('proposed','active','retired')),
  expression   text NOT NULL,                      -- the JSONata source (text, not jsonb)
  description  text,
  created_by   text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  activated_at timestamptz,
  retired_at   timestamptz,
  PRIMARY KEY (id, version)
);
CREATE INDEX ASYNC hub_mapping_active_idx ON hub_mapping (id, status);
CREATE INDEX ASYNC hub_mapping_system_idx ON hub_mapping (system_id, status);

-- 0004_hub_openapi.sql — upload metadata; the document lives in S3.
CREATE TABLE hub_openapi (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  system_id   text NOT NULL REFERENCES hub_system (id),
  version     integer NOT NULL,                    -- per-system upload sequence
  format      text NOT NULL CHECK (format IN ('json','yaml')),
  s3_key      text NOT NULL,
  checksum    text NOT NULL,                       -- sha256:<hex> of the stored bytes
  size_bytes  integer NOT NULL,
  uploaded_by text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (system_id, version)
);
CREATE INDEX ASYNC hub_openapi_system_idx ON hub_openapi (system_id, created_at DESC);

-- 0005_hub_caller.sql — CDK-seeded caller registry (D3/ADR-0012): caller
-- component → completion mode + delivery target. Deploy-time configuration,
-- never runtime data (a runtime caller registry would be an unauthenticated
-- redirect surface).
CREATE TABLE hub_caller (
  component           text PRIMARY KEY,            -- 'inventory-sync', 'orchestration' (change 6)
  client_id           text NOT NULL,               -- Cognito M2M client id (audience gate + principal)
  mode                text NOT NULL CHECK (mode IN ('durable','http')),
  callback_url        text,                        -- http mode: the caller's receiver URL (e.g. .../callbacks/inventory-sync)
  receiver_secret_arn text,                        -- http mode: ARN of galaxy/dev/<caller>/callback-hmac
  function_arn        text,                        -- durable mode: the caller's durable function ARN (change 6 seeds it)
  enabled             boolean NOT NULL DEFAULT true,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
```

Notes:

- **Soft delete** (`deleted_at`) keeps the FK from `hub_system_version`
  valid and the audit trail complete; live reads/invokes filter
  `deleted_at IS NULL`. `DELETE` sets it and writes a `deleted` version row.
- **Typed filter columns:** `kind`, `mode`, `health_status` (collection
  filters + the health sweeper's due-query), mapping `status`/`direction`/
  `system_id`. The jsonb blobs (`auth`, `callback`, `operations`, …) are
  opaque config payloads — never filtered or sorted on.
- **Recorded exception (CR-05, board m-0369):** the health sweeper's
  due-query (§6 step 1, `_SELECT_HEALTH_DUE` in `repository.py`) reads
  `health ->> 'intervalMinutes'` from jsonb, so the "never filtered" rule
  has one accepted, documented deviation. Rationale: harmless at showcase
  volumes (≤10 registry entries, 1-minute sweeper, cheap per-row jsonb
  read; `hub_system_health_due_idx` still serves the `deleted_at IS NULL` +
  `health_checked_at` leg). Promoting it to a typed
  `health_interval_minutes` column is the rule-conformant fix but needs a
  coordinated follow-up — a backend migration plus re-sync of the
  devops-owned, parity-tested migration bundle copy — offered, not yet
  scheduled. The deviation is recorded in code at `_SELECT_HEALTH_DUE` /
  `list_health_due`.
- **`hub_system_version` has no update path** — the audit trail is a query
  on an append-only table (spec: "prior versions remain readable").
- **No `TRUNCATE`, no temp tables, no `CREATE TYPE`** anywhere in the
  migrations; one DDL statement per migration section; the runner
  (`galaxy_common.db.migrate`) waits for the async index jobs.

#### 2.2 DynamoDB tables (hub-owned, on-demand, TTL where noted)

**`galaxy-hub-callback-correlation`** — the completion/correlation store
(D3/ADR-0012). One item per `(systemId, externalRef)`:

| Attribute | Type | Notes |
|---|---|---|
| `pk` | S | `<systemId>#<externalRef>` — the only key |
| `state` | S | `pending` \| `completed` \| `audit-only` |
| `caller` | S | caller component (absent on `audit-only` rows) |
| `mode` | S | `durable` \| `http` (from `hub_caller` at invoke time) |
| `operation` | S | the operation the invoke targeted |
| `callbackId` | S | durable callers only (change 6) |
| `confirmationId` | S | UUIDv4 generated **at completion time**, stored, stable across redeliveries (§4.4) |
| `result` | M | the mapped completion result `{data?, error?}` (business-confidential; TTL-bounded; never logged in full) |
| `confirmedAt` | S | ISO 8601 |
| `delivered` | BOOL | http-mode delivery flag (durable rows: set after the wait is completed) |
| `deliveryAttempts` | N | sweeper counter |
| `nextAttemptAt` | N | epoch seconds — the sweeper's backoff cursor |
| `createdAt` | S | ISO 8601 |
| `ttl` | N | epoch seconds — `now + GALAXY_CORRELATION_TTL_DAYS` (default **7 days**) |

Access patterns: point read/write by `pk` (receiver, poll, invoke
registration); the delivery sweeper's **scan** with filter
`state='completed' AND delivered=false AND nextAttemptAt<=now` — at showcase
volumes (≤ 1,000 live rows) a 1-minute-cadence scan is trivial, so **no GSI**
is created (documented trade-off; add a GSI only if volumes grow). The
exactly-once invariant is the conditional write in §4.3.

**`galaxy-hub-rate-limit`** — per-system token bucket (D9):

| Attribute | Type | Notes |
|---|---|---|
| `pk` | S | `<systemId>` |
| `tokens` | N | current bucket level (float) |
| `lastRefill` | N | epoch seconds of the last refill |
| `version` | N | OCC counter for the conditional update (§3.4) |

No TTL (the bucket is configuration-shaped state; a stale bucket refills
from `lastRefill` on the next call).

**Shared `galaxy-idempotency`** (platform/Foundation) — the delivered
`IdempotencyGateway` persistence; principal-scoped effective keys
(`{handler}#{principal}#{hash(key)}`), 24 h expiry. The hub adds **one
wrapper** around the delivered gateway for invoke (§3.3): a persistence
layer that deletes the record instead of saving it when the stored result is
a `failed` business outcome, so a failure does not consume the key (D5).

#### 2.3 S3

`galaxy-dev-integration-hub-openapi` — SSE-S3/AWS-managed key, public access
blocked, versioning **off** (object keys are immutable per upload:
`openapi/<systemId>/<version>.<json|yaml>`; a re-upload of the same version
key is rejected by the `UNIQUE (system_id, version)` constraint). Bucket
policy: the router Lambda's execution role only (`s3:PutObject`,
`s3:GetObject` on the bucket ARN + `/*`).

#### 2.4 OCC analysis (DSQL rule §8.4)

- **Registry writes vs concurrent invokes:** invokes only **read**
  `hub_system`/`hub_mapping` (single-row point reads, no transaction writes
  on the invoke path) — a registry write and an invoke never contend.
  Registry writes (create/patch/delete) are admin-frequency; the
  entry-row update + version-row insert run in one short transaction with
  the delivered `galaxy_common.db.transaction()` OCC retry (jittered
  backoff, ≤ 5 attempts on `40001`/`OC000`).
- **Mapping activation** is the one multi-row write transaction:
  `UPDATE … SET status='retired'` on the previous active version +
  `UPDATE … SET status='active', activated_at=now()` on the target version,
  in one transaction — an OCC conflict retries the whole transaction (two
  concurrent activations serialize; the loser re-reads and re-evaluates).
- **Correlation-store writes are DynamoDB conditional writes** (§4.3), not
  DSQL OCC — the exactly-once point is a single `UpdateItem` with
  `ConditionExpression state = :pending`.
- **Health-status updates** are single-row `UPDATE … WHERE id = :id` from
  the health sweeper; conflicts with an admin patch retry via the OCC
  wrapper (last writer wins on disjoint columns; `health_status`/
  `health_checked_at` are only written by the sweeper).

### 3. Domain model: the invoke pipeline, transports and error classification

#### 3.1 Router Lambda routes and per-route auth

One router Lambda (`GalaxyPythonFunction`) behind the `GalaxyHttpApi`
(handler-side auth — the delivered pattern, so 401s keep the TMF `Error`
body). Route table:

| Route | Handler | Auth |
|---|---|---|
| `GET/POST /tmf-api/integrationHubManagement/v5/integrationSystem[/{id}[/versions]]`, `PATCH`, `DELETE` | registry service | Cognito JWT; reads → Cedar `viewIntegrationSystem`, mutations → Cedar `manageIntegrationSystem` (fail closed) |
| `GET/POST …/mapping`, `…/mapping/{id}[/versions\|/activate\|/retire]` | mapping service | Cognito JWT; reads → Cedar `viewMapping`, mutations → Cedar `manageMapping` |
| `GET/POST …/openApiDescription[/{id}[/content]]` | onboarding service | Cognito JWT; reads → Cedar `viewIntegrationSystem`, upload → Cedar `manageIntegrationSystem` |
| `POST …/testCall` | test-call service → invoke pipeline | Cognito JWT + Cedar `manageIntegrationSystem` |
| `POST /invoke`, `POST /poll` | seam service | M2M bearer (JWKS RS256, audience = hub client ids + caller client ids) → `hub_caller` lookup by `client_id` (`enabled=true`) → `403 CallerNotRegistered` otherwise |
| `POST /callbacks/{systemId}` | callback receiver | per-entry HMAC or OAuth bearer (§4.2) — never user tokens |

JWT verification: cached JWKS (in-memory per warm environment),
`token_use=access`, audience check against the hub API's client ids
(imported from ComponentIdentities at deploy time — the hub stack depends on
ComponentIdentities, which deploys first; no cycle).

#### 3.2 Invoke pipeline (ordered — the single path for `/invoke` and `testCall`)

1. **Parse + validate** the request (Pydantic v2; invalid → `400` naming the
   field). Seam: `400` is a transport-level fault (documented); unknown
   system/operation is **not** validated here.
2. **M2M auth + `hub_caller` gate** (seam only): resolve the caller
   component from the verified `client_id`; unknown/disabled → `403`.
3. **Idempotency wrap** (§3.3) — the key is the caller's `idempotencyKey`
   (seam) or the `Idempotency-Key` header (test call); principal = the
   verified M2M client id / user sub.
4. **Registry read** — `hub_system` point read (`deleted_at IS NULL`) + the
   operation lookup by name; unknown system or operation → `200 {failed,
   unknown-system|unknown-operation, retryable: false}` (seam) / `404`
   (test call — management semantics). **No invoke-path cache** (D6): a DSQL
   point read is single-digit ms on the shared cluster and showcase volumes
   are ≤ 100 invokes/min, so the registry is always current — a mode switch
   or endpoint change takes effect on the very next call with no deploy and
   no cache invalidation.
5. **Active mapping resolution** — resolve each referenced mapping to its
   **active** version (`hub_mapping` point read by `(id, status='active')`);
   a referenced mapping with no active version → `200 {failed,
   mapping-not-active, retryable: false}`.
6. **SSRF guard** (§5) — https + registered host + resolve-validate-pin;
   blocked → `200 {failed, ssrf-blocked, retryable: false}` (seam) / `400
   SsrfBlocked` (save-time paths). **No network request is made.**
7. **Rate limit** (§3.4) — token-bucket conditional update; over limit →
   `200 {failed, rate-limited, retryable: true}`; the endpoint is never
   called beyond the limit.
8. **Request mapping** — evaluate the operation's `requestMapping` (active
   version) against the payload, data-only with the §3.6 limits; evaluation
   error/timeout → `200 {failed, mapping-error|mapping-timeout, retryable:
   true}`; **no partially transformed payload is ever sent**.
9. **Target call** — the transport (§3.5) with the entry's `timeouts`
   (`connectMs`/`readMs`), registry credentials (secret fetched from Secrets
   Manager inside the call, never logged), forwarded headers `Idempotency-Key:
   <caller key>` and `X-Correlation-Id: <correlationId>`, and **at most one
   immediate connection retry** (connect-phase failures only; D1/§2.4 — the
   caller's durable step owns all further retries).
10. **Response handling** — success (2xx): response mapping → `data`;
    `externalRefPath` (JSONata, same limits) → `externalRef`. `sync` →
    `completed`; `callback`/`poll`/`queue` → step 11. Failure: classify
    (§3.5) → `failed`.
11. **Correlation registration** (callback/poll/queue, race close — §4.3):
    `PutItem` the correlation row with `ConditionExpression
    attribute_not_exists(pk)` **before** the invoke response is returned (the
    target only learns the external ref from that response, so the
    correlation exists before any callback can arrive). Condition failure →
    the late-completion / duplicate-ref handling of §4.3. **`callbackId`
    rule (F-06):** the request's `callbackId` is honored **only** when the
    caller's `hub_caller` row has `mode='durable'` (step 2). For an http-mode
    caller it is **ignored** — logged as a warning
    (`callbackId-ignored-http-caller`), never stored, never used for routing
    or durable completion — and the signed completion POST goes to the
    caller's registered URL as usual. Ignoring (not `400`) is deliberate:
    the delivered seam maps any HTTPError to retryable, so a permanent
    caller-side fault must not surface as an infinitely retried HTTP error.
    The correlation row's `mode` **always** comes from `hub_caller` at invoke
    time, never from the request.
12. **Result envelope** — `200 {status, externalRef?, data?, error?}`; the
    idempotency gateway stores it unless it is `failed` (§3.3).

The **test call** runs steps 1, 4–10 through this identical pipeline (same
SSRF guard, rate limit, mappings, forwarded key) and reports the target's
response or a TMF-shaped error; steps 2–3 differ (Cognito principal;
`Idempotency-Key` header). Unknown system/operation → `404` (management
semantics, per the contract).

#### 3.3 Idempotency (D5) — the delivered gateway plus one wrapper

The delivered `IdempotencyGateway` (principal-scoped keys, shared
`galaxy-idempotency` table, secret guard, bounded duplicate wait) wraps
`invoke` and `testCall`. One addition is required: Powertools persists any
response with `statusCode < 400`, but on the seam a `failed` **business**
outcome is a `200` — and D5 requires that a failed result **not** consume
the key (the caller's retry re-invokes). The hub therefore injects a custom
persistence layer into the gateway (its constructor accepts one): a
`BasePersistenceLayer` subclass whose `save()` inspects the stored body and,
when `body.status == "failed"`, calls `delete(record)` instead — the key is
released and the next submission re-invokes. `completed`/`accepted` results
persist normally (a duplicate returns the original result without a second
target call). The key is additionally **forwarded to the target** as the
`Idempotency-Key` header so the target deduplicates too (the spec scenario's
stub target dedupes on it).

#### 3.4 Rate limiter — token bucket with conditional updates (D9)

Per-system bucket in `galaxy-hub-rate-limit`; policy (`requestsPerSecond`,
`burst`) is registry data. Algorithm (read-modify-write with OCC):

1. `GetItem` → `tokens`, `lastRefill`, `version` (missing row → initialize
   `tokens = burst`, `lastRefill = now`).
2. `refilled = min(burst, tokens + (now - lastRefill) * requestsPerSecond)`.
3. If `refilled < 1` → reject: `200 {failed, rate-limited, retryable: true}`
   (the spec allows "held or rejected"; holding a Lambda is wasteful — the
   caller's durable step or the delivery sweeper retries).
4. Else `UpdateItem SET tokens = refilled - 1, lastRefill = now, version =
   version + 1` with `ConditionExpression version = :read` — on
   `ConditionalCheckFailedException`, retry steps 1–4 **once**; a second
   conflict rejects as `rate-limited` (retryable). At showcase volumes
   (≤ 10 systems, trivial call rates) contention is negligible.

The endpoint is never called beyond the limit (the check precedes the call);
health checks are **exempt** from the bucket (§7) but pass the SSRF guard.

#### 3.5 Transports — the plug-in interface and the four implementations

One interface, four plug-ins (AGENTS.md §2.3; new transports are future
changes):

```python
class Transport(Protocol):
    """One outbound call. Implementations never retry beyond the shared
    one-immediate-connection-retry rule; they classify, not decide."""
    name: str  # "rest-sync" | "rest-callback" | "rest-poll" | "queue"
    def execute(self, req: TransportRequest) -> TransportOutcome: ...
    # TransportRequest:  url/method/headers/body, timeouts, auth (resolved
    #                    credential reference), correlation_id, idempotency_key
    # TransportOutcome:  status (completed|accepted|failed), http_status?,
    #                    body?, external_ref?, error? (classified)
```

Transport selection is **data**: `operation.transport` (`rest`|`queue`) and
`operation.completion` (`sync`|`callback`|`poll`) pick the implementation —
no code change per system:

- **`rest-sync`** (`completion: sync`): call → map response → `completed`.
- **`rest-callback`** (`completion: callback`): call → target returns the
  external ref (`externalRefPath`) → `accepted`; completion arrives at the
  receiver (§4).
- **`rest-poll`** (`completion: poll`): dispatch is a `rest-callback`-style
  call returning `accepted`; the **status query** (the operation's `status`
  config) is executed by the `/poll` handler (§4.6), not by the invoke.
- **`queue`** (`operation.transport: queue`): the mapped payload (with
  `systemId`, `operation`, `correlationId`, `idempotencyKey`) is delivered to
  the entry's `queue` destination — SQS `SendMessage` (externalRef =
  `MessageId`) or EventBridge `PutEvents` on the configured bus (externalRef
  = event id; `detailType` from the queue config) — result `accepted`.
  **Destination validation (F-02):** `queue.destination` is save-time
  validated against the account/region-pinned `galaxy-*` pattern (SQS: queue
  ARN `arn:aws:sqs:us-east-2:<acct>:galaxy-*`; EventBridge: bus name
  `galaxy-*`; anything else → `400 InvalidInput`), and the router's
  `sqs:SendMessage` / `events:PutEvents` grants cover exactly those ARNs
  (§8.2) — the transport can never be aimed at an arbitrary queue or bus.
  Completion arrives later through the callback receiver; the system echoes
  the transport message id and `externalRefPath` locates it in the callback
  payload. (This is outbound integration with a system's channel — not a
  Galaxy bus event; D13 is unaffected.)

All transports run through the **SSRF pinning transport** (§5) for `rest-*`
(the queue destinations are AWS SDK calls — SQS/EventBridge endpoints are
AWS-owned and not user-registered hosts, so the pinning transport does not
apply; the destination is not free-form audited data but save-time-validated
against the account/region-pinned `galaxy-*` pattern and IAM-scoped to
exactly those ARNs, F-02).

**Error classification predicate (the §3 domain-model answer).** Applied to
every `TransportOutcome` and hub-side failure:

| Condition | `code` | `retryable` |
|---|---|---|
| Connect-phase failure (DNS/connect refused/TLS), after the one immediate retry | `connection-error` | **true** |
| Read/connect timeout (`connectMs`/`readMs` exceeded) | `target-timeout` | **true** |
| HTTP 429 (incl. `Retry-After` ignored — the caller's backoff owns it) | `target-429` | **true** |
| HTTP 5xx | `target-5xx` | **true** |
| Throttling from an AWS SDK call (queue transport) | `target-429` | **true** |
| Rate-limit rejection (§3.4) | `rate-limited` | **true** |
| Mapping evaluation timeout (D1012/D1011/D2015) | `mapping-timeout` | **true** |
| Mapping evaluation error (valid expression, failing data) | `mapping-error` | **true** (HLD flow 1; bounded by the caller's retry policy) |
| Hub-side dependency unavailable (DSQL down on the seam) | `hub-unavailable` | **true** (surfaced as `503` on the seam — transport-level) |
| HTTP 4xx (validation/auth; incl. a target's TMF 409 reject) | `target-4xx` | **false** |
| HTTP 3xx (redirects are **not** followed — a redirect to a new host would bypass the SSRF guard) | `target-redirect` | **false** |
| Unknown system / operation | `unknown-system` / `unknown-operation` | **false** |
| SSRF rejection | `ssrf-blocked` | **false** |
| Referenced mapping has no active version | `mapping-not-active` | **false** |
| Duplicate external ref at correlation registration | `duplicate-external-ref` | **false** |

The hub **never retries on its own beyond one immediate connection retry**
(connect phase only) — durable steps own retries (AGENTS.md §2.4 layering).

#### 3.6 Mappings: JSONata package, compile validation, evaluation limits (D7)

**Package decision (resolves HLD open question 1):** adopt
**`jsonata-python`** (PyPI `jsonata-python`, Apache-2.0, rayokota — a pure
Python port of the JSONata reference implementation): 100% of the language,
**zero external dependencies**, and — decisively — **built-in guardrails**:
`timeout` (ms; raises `D1012` on overrun), `stack` (eval-apply depth cap;
`D1011`), `sequence` (sequence-length cap; `D2015`) and a pluggable
linear-time regex engine. It has no network or file access **by
construction** (pure evaluation — no I/O functions exist in the language),
satisfying "never access network or files". Pin the exact version in
`pyproject.toml` at build time and re-verify maintenance status then; the
fallback (a restricted JSONata-subset evaluator) is **not** pre-built — the
spec fixes the language, not the package, so a swap never changes specs.

**Compile validation at save time:** `createMapping` / `createMappingVersion`
compile the expression (`jsonata.Jsonata(expr)`); a parse/compile failure →
`400 InvalidMappingExpression`, nothing stored, the previous active version
stays active (spec scenario).

**Evaluation at call time:** every evaluation (request mapping, response
mapping, `externalRefPath`, status mapping) runs with
`timeout=GALAXY_MAPPING_TIMEOUT_MS` (default **2000**), `stack=500`,
`sequence=100000`. A guardrail trip fails the call as `mapping-timeout`
(retryable) **before** any transformed payload is sent (the evaluation
completes fully or not at all — the mapped payload is built in memory and
only sent after successful evaluation).

**Lifecycle:** `proposed → active → retired`. At most one active version per
mapping id, enforced in one transaction (§2.5). Calls resolve the active
version at call time (no cache). `proposed` mappings (the agent-proposal
write path — `POST /mapping` with `status: proposed`, the endpoint the
future onboarding agent writes to) are **not** used by calls until a human
integration-engineer activates them (spec scenario). Operation mapping refs
resolve to the active version; a ref with no active version →
`mapping-not-active` (non-retryable).

### 4. Seam mechanics: callbacks, correlation, completion routing

#### 4.1 The correlation store state machine

`galaxy-hub-callback-correlation` rows move through exactly one path:

```
(invoke, callback/poll/queue op)
   PutItem pk, state=pending, caller, mode, operation, callbackId?, ttl
        │
        ▼
   state=pending ──(verified callback matches)──► state=completed
        │            UpdateItem WHERE state='pending'      │
        │            {result, confirmedAt, confirmationId, │
        │             delivered=false, nextAttemptAt=now}  │
        │                                                  ▼
        │                                        routed: http → signed POST
        │                                        durable → SendDurable…Success
        │                                                  │
        │                                        delivered=true (or sweeper retries)
        │
        └──(callback arrives with NO row yet — late)──► state=audit-only
                 PutItem pk, state=audit-only, result, confirmedAt, ttl
                 (answered 202; a later correlation registration
                  completes it immediately — §4.3)
```

`completed` is terminal; a second callback for a `completed` ref is a
`200 {result: duplicate}` no-op (exactly-once, D3). `audit-only` rows are
completed by the **late registration** path (§4.3) or expire via TTL.

#### 4.2 Callback receiver pipeline (ordered)

1. **System lookup** — `hub_system` by `systemId` (`deleted_at IS NULL`);
   unknown/deleted → `404 NotFound`, not processed (spec scenario).
2. **Authentication** — per the entry's `callback` config:
   - `hmac-sha256`: fetch the registry callback secret
     (`galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`),
     compute HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`, compare
     with `hmac.compare_digest`; reject missing/malformed headers, mismatch
     and `|now - timestamp| > 300 s` → `401 InvalidSignature`, logged with
     the correlation id, **no state change** (spec scenarios).
   - `oauth-bearer`: verify the bearer against the entry's configured token
     introspection endpoint (`callback.tokenUrl`, required for this
     verification at save time). **The endpoint is pinned:** its host must
     equal the entry's registered `baseUrl` host (save-time validation
     rejects any other origin, and the host is re-checked per call), and the
     verification call runs through the SSRF guard (§5) like every other
     outbound call — an unguarded outbound call to registry-controlled data
     would be an SSRF vector. Invalid token or failed verification → `401`.
3. **Operation match + external ref extraction** — evaluate each
   `callback`-mode operation's `externalRefPath` (declaration order); the
   first non-null extraction wins → `externalRef`. No operation yields a
   ref → `400 MissingExternalRef`, wait not resolved, rejection recorded.
4. **Payload validation** — evaluate the matched operation's `responseMapping`
   (active version) against the payload; failure → `400
   InvalidCallbackPayload`, wait not resolved, rejection recorded (spec
   scenario). The mapped result is what gets stored/routed.
5. **Correlate + complete** — `GetItem pk = <systemId>#<externalRef>` and
   apply the state machine (§4.1/§4.3): matched `pending` → conditional
   completion + routing → `200 {result: completed}`; `completed` → `200
   {result: duplicate}`; missing → `PutItem audit-only` → `202 {result:
   stored-for-audit}`.

#### 4.3 Race close — the exact check ordering (HLD Risks; ADR-0012 §4)

The invariant: **exactly one completion per `(systemId, externalRef)`,
regardless of arrival order.** The two orderings:

- **Normal order** (invoke returns, then the callback arrives): the invoke
  handler's step 11 `PutItem` (`attribute_not_exists(pk)`) has already
  created the `pending` row — the target only learns the external ref from
  the invoke response, so the correlation exists before any callback can
  arrive. The receiver's conditional completion (`WHERE state='pending'`)
  is the single completion point.
- **Late callback** (a callback arrives before the correlation row exists —
  e.g. a target that reuses a ref, or a retried invoke): the receiver's
  `GetItem` finds no row → `PutItem state=audit-only` (with the mapped
  result) → `202`. When the invoke's registration then runs, its `PutItem`
  hits `ConditionalCheckFailedException`; the handler **reads the existing
  row**: `state=audit-only` → it adopts the stored completion — routes it to
  the caller now (http: signed POST; durable: `SendDurableExecution…`) and
  updates the row to `completed` with caller/mode/callbackId — and returns
  the invoke result normally. `state=completed` (a ref reused across two
  invokes) → `200 {failed, duplicate-external-ref, retryable: false}`.
  `state=pending` (a concurrent invoke registered the same ref first) →
  same non-retryable `duplicate-external-ref`.

The conditional write in the receiver (`UpdateItem … ConditionExpression
state = 'pending'`) is the exactly-once point: duplicates, sweeper retries
and late registrations are all no-ops after the first.

#### 4.4 Completion delivery (http-mode callers) and the delivery sweeper

- **Fast path** (from the receiver, same Lambda invocation): resolve the
  caller's `hub_caller` row → signed `POST {callback_url}` with body
  `{externalRef, confirmationId, result}`; headers `X-Galaxy-Signature` =
  HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` with the caller's
  **receiver secret** (`galaxy/dev/<caller>/callback-hmac` — the caller's
  stack owns it; the hub's grant covers the registered ARNs explicitly,
  D12) and `X-Galaxy-Timestamp` = epoch seconds; the caller verifies with
  its 5-minute replay window (the delivered inventory-sync receiver does
  exactly this). 2xx → `delivered=true`. Non-2xx/timeout → leave
  `delivered=false`, `nextAttemptAt = now + backoff` — the sweeper retries.
- **`confirmationId`**: UUIDv4 generated **at completion time**, stored on
  the row, and **stable across redeliveries** (the sweeper re-sends the same
  body). The caller's dedupe contract is on `externalRef` (its guarded
  transition — the delivered inventory-sync receiver no-ops a redelivery);
  `confirmationId` is informational for audit correlation.
- **Delivery sweeper** (Scheduler rule, 1-minute cadence): scan
  `state='completed' AND delivered=false AND nextAttemptAt<=now` (§2.2);
  retry the delivery (http: resolve the caller's `hub_caller` row — a DSQL
  read, granted in §8.2 — then signed POST; durable: §4.5). Backoff: initial
  **60 s**, coefficient **2**, cap **30 min**, max **10 attempts**
  (`GALAXY_DELIVERY_*` env). After the cap: stop retrying, emit the
  `HubDeliveryExhausted` metric + structured log, leave the row for audit
  (TTL bounds it). A caller that missed a delivery reconciles through its
  own poll path — poll returns `confirmed` from the store — so the design is
  self-healing (HLD Risks).

#### 4.5 Durable completion primitive (change 6 — HLD open question 2)

For a correlation row with `mode='durable'`, the hub completes the caller's
Durable Functions wait by calling the Lambda API directly (verified against
the current AWS docs — Durable Execution SDK callback reference):

- success: `lambda.send_durable_execution_callback_success(CallbackId=<callbackId>,
  Result=<bytes of {"kind": "result", "externalRef": …, "data": …}>)`;
- failure: `send_durable_execution_callback_failure(CallbackId=…,
  ErrorType=…, ErrorMessage=…)` for a classified target failure.

**The hub routes on `hub_caller.mode`, never on the request (F-06):** the
durable completion path runs only for correlation rows whose `mode` came from
a `hub_caller` row with `mode='durable'` at invoke time (§3.2 step 11); an
http-mode caller's request-supplied `callbackId` is ignored and can never
complete a durable wait.

The `{kind: "result", …}` envelope lets the caller distinguish a result from
**control commands** — the same primitive carries `{kind: "control", …}`
payloads from the coordinator/Studio (cancel, amend, retry, skip); change
6's LLD owns the SDK-side `wait_for_callback` mechanics, the callback-id
plumbing and the control-command schema. The hub's contract is the
primitive: *"complete the wait identified by `callbackId` with this JSON
payload"*. **IAM and seeding:** the `lambda:SendDurableExecutionCallbackSuccess`
/ `…CallbackFailure` grants on the caller's function ARNs, and the
`hub_caller` `mode='durable'` row with `function_arn`, arrive **with change
6** (additive seed + grant edit — the hub stack imports the orchestration
function ARN from the Orchestration stack's outputs). Until then no
`durable` row exists and the code path is inert; this change delivers and
tests it against a moto-mocked Lambda client plus a real-AWS check with a
throwaway durable function.

#### 4.6 Poll pipeline (`POST /poll`)

1. Validate + M2M auth + `hub_caller` gate (as invoke).
2. `GetItem pk = <systemId>#<externalRef>`:
   - `state='completed'` (or `audit-only` — a late callback already holds
     the result) → `200 {status: confirmed, data, confirmedAt}` — no target
     call.
   - `state='pending'` or missing → query the operation's **status path**:
     `GET baseUrl + status.path` (`{id}` → externalRef) through the SSRF
     guard + rate limit, mapped by `status.responseMapping` to the canonical
     `{state: pending|completed|failed, data?}` (without a mapping, the raw
     response's top-level `state` field is read):
     - `completed` → record the completion (same conditional write as §4.3,
       `confirmedAt=now`; **no routing** — the caller is polling and gets
       the answer directly; `delivered=true` so the sweeper skips it) →
       `200 {status: confirmed, data, confirmedAt}`.
     - `failed` → `200 {status: failed, error: <classified>}` (the target's
       terminal failure is recorded in the row for audit).
     - `pending` / target unreachable / non-terminal → `200 {status:
       pending}` (a target fault during poll is `pending`, not `failed` —
       the caller's next poll retries; this keeps poll non-destructive).
3. Unknown system/operation → `200 {status: failed, error:
   {retryable: false, code: unknown-system|unknown-operation}}` (seam
   semantics — business outcome, never HTTP error).

### 5. SSRF guard — the resolve-validate-pin transport (D8)

Every outbound `rest-*` call (and every save-time `baseUrl` validation):

1. **Parse + scheme:** parse the URL and **reject userinfo**
   (`https://user:pass@host` — credentials in a URL are a parsing-ambiguity
   and credential-leak vector) and any port other than **443** (no
   allow-listed exceptions in this change); normalize the host (lowercase,
   IDNA-encode to ASCII) before comparison and resolution. https only —
   `http://` → rejected `400 SsrfBlocked` / `ssrf-blocked` before any
   network request (spec scenario).
2. **Registered host:** the host must equal the host of the entry's
   registered `baseUrl` — the entry **is** the registration; operations can
   vary the path only, never the host. This is the `live`-mode allow-list
   mechanics, applied in **both** modes (an unregistered host is rejected in
   any mode; `live` adds no extra restriction beyond the mode-gated behavior
   the spec names — in `simulator` mode the same rule applies, so a
   simulator→live switch is an explicit, audited registry change).
3. **Resolve:** `socket.getaddrinfo(hostname, port)` — every resolved IP is
   validated (one bad IP rejects the whole call; no partial pinning).
4. **Validate** each IP with Python's `ipaddress` module — reject if
   `is_private` (covers 10/8, 172.16/12, 192.168/16, fc00::/7),
   `is_loopback` (127/8, ::1), `is_link_local` (169.254/16 — **includes the
   cloud-metadata address 169.254.169.254** — and fe80::/10),
   `is_reserved`, `is_multicast` or `is_unspecified` (0.0.0.0/8, ::),
   **or the explicit deny prefix `2002::/16`** (6to4 — its embedded IPv4 can
   carry a blocked address while passing every `ipaddress` property check;
   re-verify on the pinned Python 3.13 that IPv4-mapped
   `::ffff:169.254.169.254` → `is_private` and NAT64 `64:ff9b::` →
   `is_reserved` still catch those forms).
5. **Pin:** open the socket to the **validated IP** (not a re-resolved
   hostname) and wrap it with `ssl.create_default_context().wrap_socket(
   sock, server_hostname=<hostname>)` — TLS SNI and the `Host` header carry
   the original hostname, so the certificate validates correctly. This
   closes the DNS-rebinding TOCTOU: the OS cannot re-resolve between check
   and connect (the rejected alternative — plain `urllib` with a post-hoc IP
   check — leaves that window open).
6. **Re-check on every DNS resolution:** resolution happens **per call**
   (no DNS cache in the hub), so every call re-runs steps 3–5; a hostname
   that starts resolving to a private address is rejected on the next call
   (spec's re-resolution scenario). **No connection reuse across
   validations:** every call resolves and pins fresh — no connection pooling,
   keep-alive or socket reuse between calls, so a socket can never outlive
   (or bypass) the validation that produced it; each call opens a new socket
   to its own freshly validated IP. Redirects are never followed (3xx →
   `target-redirect`, non-retryable) — a redirect to a new host would
   otherwise bypass the guard.

Save-time validation (create/patch `baseUrl`) runs steps 1–4 (resolve +
validate; no request is made) — a blocked target is `400 SsrfBlocked`. The
same URL hardening applies to every other outbound URL the entry declares:
`auth.tokenUrl` (OAuth2 client-credentials token endpoint) and
`callback.tokenUrl` (oauth-bearer verification endpoint) must be on the
entry's registered `baseUrl` host (step 2) and are fetched through the
pinning transport — an off-host token endpoint is `400 SsrfBlocked` at save
time (F-04 extended to both OAuth legs).

### 6. Health checks (D10)

One EventBridge Scheduler rule at a **fixed 1-minute cadence** invokes the
health-sweeper Lambda (registry entries are runtime data, so CDK cannot
create one rule per entry). Per invocation:

1. List live entries due for a check: `health_checked_at IS NULL OR
   health_checked_at + (intervalMinutes || ' minutes') <= now()` (the
   `hub_system_health_due_idx` async index serves this; default interval
   **5 minutes**, per-entry data).
2. Per due entry: `GET baseUrl + health.path` through the SSRF guard (§5)
   with the entry's timeouts — **exempt from the rate-limit bucket** (health
   traffic must not starve invokes; it is still SSRF-guarded).
3. 2xx → `health_status='healthy'`; anything else (including timeout/SSRF
   rejection) → `health_status='unhealthy'` + the `HubSystemUnhealthy`
   metric + a structured warning log. `health_checked_at=now()` either way.
   Single-row updates with the OCC wrapper.
4. An unhealthy system **never blocks calls** (spec scenario — invokes are
   still attempted; the status is a warning surfaced through the registry
   API). Interval changes take effect on the next scheduler tick with no
   deploy (the interval is registry data).

### 7. Onboarding-wizard backend (D14)

- **OpenAPI upload** (`POST /openApiDescription`): **size cap first** —
  content over **1 MiB** (the contract's `maxLength: 1048576`) → `400`
  before parsing (an oversized document must not reach the parser or exhaust
  Lambda memory). Parse the content under **alias/depth guards**
  (`yaml.safe_load` alone is bomb-vulnerable: a billion-laughs-style
  alias-expansion document explodes memory — the parser is wrapped to reject
  documents exceeding the alias-count and nesting-depth limits → `400
  InvalidOpenApiDescription`; never a full OpenAPI validation library; the
  check is "parsable OpenAPI 3.x": the `openapi` field matches `^3\.` and a
  `paths` object exists) → invalid: `400 InvalidOpenApiDescription`, nothing
  stored → valid: `PutObject` to
  `openapi/<systemId>/<version>.<ext>` (version = `max+1` per system,
  assigned in the same transaction as the `hub_openapi` insert) → `201`
  metadata. The stored document is retrievable (`GET …/{id}/content`) and is
  the input the future onboarding agent reads for mapping proposals.
  **Retrieval is safe-by-construction (F-05):** the response carries the
  explicit content type of the upload's format (`application/yaml` or
  `application/json` — never `text/html`) plus
  `X-Content-Type-Options: nosniff`, so the untrusted stored bytes can never
  render inline as HTML (stored-XSS closed).
- **Mapping proposals:** `POST /mapping` with `status: proposed` **is** the
  proposal endpoint (the future agent writes here; a human activates via
  `POST /mapping/{id}/activate`). No separate proposal resource — the
  mapping lifecycle already models it (D7).
- **Test call** (`POST /testCall`): the invoke pipeline (§3.2) with the
  engineer's principal; `Idempotency-Key` required; resubmission returns the
  original result and the target is not called twice (spec scenario —
  guaranteed by §3.3 for every outcome except `failed`, which re-invokes by
  design; the test-call idempotency scenario uses a successful call).
  **Audit (F-08):** every test call writes an audit record — actor (user
  sub), `systemId`, `operation`, outcome (result status or error code) and
  correlation id — as a structured log record (`event: hub.testCall`) plus
  the `HubTestCall` CloudWatch metric (dimensions: systemId, outcome). At
  showcase scale a structured log + metric is the audit trail for test
  calls; no DSQL audit row (test calls change no registry state, and
  `hub_system_version` stays a registry-version trail).
- **Binding a system to a fulfillment-pattern step** is
  service-catalog/orchestration territory — the hub only guarantees the
  registry `id` is stable (D14).

### 8. CDK stack layout, security and IAM (HLD question group 6)

#### 8.1 Stacks

| Stack | Contents |
|---|---|
| `Galaxy-dev-Identity` (additive) | Cedar actions `manageIntegrationSystem`, `manageMapping`, `viewIntegrationSystem`, `viewMapping`; `integrationEngineer` Cognito group + role attribute seed; the Cedar grants (integrationEngineer + admin blanket via the delivered permit — all four actions; the read actions are **not** granted to `customerProjectManager`) |
| `Galaxy-dev-IntegrationHub` (new) | `GalaxyHttpApi` (handler-side auth); router Lambda; health-sweeper + delivery-sweeper Lambdas + two Scheduler rules (1-min cadence); DSQL migrations (5 tables) + seed custom resource (`hub_caller`: inventory-sync — http mode, callback URL from the InventorySync stack output, receiver-secret ARN `galaxy/dev/inventory-sync/callback-hmac`); DynamoDB `galaxy-hub-callback-correlation` (TTL attribute `ttl`) + `galaxy-hub-rate-limit`; S3 bucket; outputs: `apiUrl` (the consumers' `GALAXY_HUB_URL`), bucket name; API Gateway throttling per §8.5 |
| `Galaxy-dev-IntegrationHubStub` (new, test-scoped, D15) | One Lambda + HTTP API behaving like a vendor fulfillment system: `POST /services/activations` (accept → `202 {activationId}`, then callback to the hub's receiver with a valid HMAC), `GET /services/activations/{id}` (status: `pending` → `completed`), `GET /health`; scenario controls via request headers (`X-Stub-Scenario: happy\|reject\|never-callback\|slow\|flaky`, `X-Stub-Callback-Delay-Ms`, `X-Stub-Latency-Ms`) and a deterministic seed env — retired or absorbed when the change-8 simulators land |
| `Galaxy-dev-InventorySync` (additive edit, D16, factory-scheduled) | `GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` from the IntegrationHub stack output; delete the test-scoped hub stub; resolves board red-flag m-0345 |

Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
IntegrationHub (→ IntegrationHubStub). All `us-east-2`, profile
`aws-toolkit`, tagged `project=galaxy`/`env=dev`/`component=<stack>`,
`cdk-nag` clean, shared `GalaxyPythonFunction`/`GalaxyHttpApi` constructs,
no VPC anywhere.

#### 8.2 Per-function IAM (least privilege)

| Function | Grants |
|---|---|
| Router | DSQL connect (shared cluster endpoint — the delivered IAM-auth pattern); DynamoDB `Get/Put/Update/Scan/Query` on `galaxy-hub-callback-correlation` + `galaxy-hub-rate-limit` + shared `galaxy-idempotency`; S3 `PutObject`/`GetObject` on the openapi bucket; `secretsmanager:GetSecretValue` on `arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy/dev/integration-hub/registry/*` **plus** the explicitly registered receiver-secret ARNs (CDK resolves inventory-sync's secret from its stack output — a cross-stack reference, D12); `verifiedpermissions:IsAuthorized`; **queue transport only (F-02):**
`sqs:SendMessage` on `arn:aws:sqs:us-east-2:<acct>:galaxy-*` and
`events:PutEvents` on `arn:aws:events:us-east-2:<acct>:event-bus/galaxy-*` —
exactly the destinations save-time validation accepts, so the grant is
bounded to the `galaxy-*` namespace in this account/region; CloudWatch Logs |
| Health sweeper | DSQL read + single-row update on `hub_system`; `secretsmanager:GetSecretValue` (registry namespace only — health checks use the entry's auth config); Logs |
| Delivery sweeper | DSQL read (shared cluster endpoint — the delivered IAM-auth pattern; cluster-scoped `dsql:DbConnect` + `dsql:DbConnectAdmin`, the ICA-12 admin-role pattern) to resolve the caller's `hub_caller` row (callback URL + receiver-secret ARN) for each retry (§4.4); DynamoDB scan/update on `galaxy-hub-callback-correlation`; `secretsmanager:GetSecretValue` (receiver-secret ARNs only); Logs; (change 6 adds `lambda:SendDurableExecutionCallbackSuccess`/`…Failure` scoped to the registered durable function ARNs) |
| Stub target | its own registry callback secret (created by its stack in the hub-managed namespace for the test entry); no cross-component grants |

No IAM users, no roles assigned to team members; `cdk-nag` clean.

#### 8.3 Secrets and callback authentication (D12)

- **Two namespaces, two legs.** Registry auth + inbound callback secrets:
  `galaxy/dev/integration-hub/registry/<systemId>/*` (the hub's grant is
  scoped to that pattern; an entry referencing an ARN outside it → `400
  InvalidInput` — this keeps the grant expressible in IAM for runtime-data
  entries). Receiver secrets: `galaxy/dev/<caller>/callback-hmac`, owned by
  the caller's stack; the hub's grant covers the registered ARNs explicitly.
- Secret values are written straight to Secrets Manager by the operator or
  Studio and **never displayed back**; a registration carrying an inline
  secret value → `400 InlineSecretValue` (spec scenario); `assert_no_secrets`
  guards every log line and every idempotency-stored response; full payloads
  are never logged (redacted summaries + payload hashes, per the
  integration-hub skill).
- **Inbound** (system → hub): the receiver verifies the system's HMAC with
  the registry secret (§4.2). **Outbound** (hub → caller): the hub signs
  completions with the caller's receiver secret (§4.4). The two legs use
  distinct secrets — a compromised registry secret cannot forge caller
  completions and vice versa.

#### 8.4 Configuration

Environment variables (router unless noted; the delivered naming pattern):

| Variable | Default | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | stack | DSQL IAM-auth connection (galaxy_common; the delivered pattern — user `admin`, ICA-12) |
| `GALAXY_HUB_CORRELATION_TABLE` | `galaxy-hub-callback-correlation` | correlation store |
| `GALAXY_HUB_RATE_LIMIT_TABLE` | `galaxy-hub-rate-limit` | token buckets |
| `IDEMPOTENCY_TABLE_NAME` | `galaxy-idempotency` | shared idempotency gateway |
| `GALAXY_OPENAPI_BUCKET` | `galaxy-dev-integration-hub-openapi` | upload store |
| `GALAXY_MAPPING_TIMEOUT_MS` | `2000` | JSONata evaluation guardrail (§3.6) |
| `GALAXY_CORRELATION_TTL_DAYS` | `7` | correlation-store TTL |
| `GALAXY_DELIVERY_BACKOFF_INITIAL_S` / `_MAX_S` / `_MAX_ATTEMPTS` | `60` / `1800` / `10` | delivery sweeper bounds (§4.4) |
| `GALAXY_HUB_AUDIENCE_CLIENT_IDS` | ComponentIdentities output | M2M audience gate |
| `COGNITO_USER_POOL_ID` / `COGNITO_API_CLIENT_ID` / `VP_POLICY_STORE_ID` | Identity stack | authN/authZ (delivered pattern) |
| Sweepers: `GALAXY_HUB_CORRELATION_TABLE`, receiver-secret ARNs, Logs; the delivery sweeper also `GALAXY_DSQL_HOST`/`GALAXY_DSQL_REGION`/`GALAXY_DSQL_USER` (it reads `hub_caller`, §4.4/§8.2) | — | as granted |

No new SSM parameters (configuration is env + registry data; secrets are
Secrets Manager only). **No feature flags** — the hub has no toggles; the
`GALAXY_HUB_SEAM` toggle is consumer-side (ADR-0011).

#### 8.5 API Gateway throttling (F-07)

The callback receiver performs a DSQL system lookup **before**
authentication (HMAC verification needs the entry's secret, which needs the
entry), so an unauthenticated flood of `/callbacks/{systemId}` converts
directly into DSQL reads/cost; the management API likewise needs an inbound
ceiling. API Gateway HTTP API throttling — CDK `throttle` on the routes plus
a stage default, cdk-nag clean (implementation owner devops-engineer):

| Scope | Rate limit | Burst limit |
|---|---|---|
| Stage default (all routes) | 100 rps | 200 |
| `POST /callbacks/{systemId}` | 20 rps | 40 |
| `POST /invoke`, `POST /poll` | 50 rps | 100 |
| Management routes (`/tmf-api/integrationHubManagement/v5/*`) | 50 rps | 100 |

Exceeding a limit is a gateway `429` — on the seam the delivered adapter
classifies any HTTPError retryable, which is correct for throttling; the
limits are sized for showcase volumes (≤ 100 invokes/min, trivial callback
rates) with headroom, so legitimate traffic never hits them. Throttling caps
the unauthenticated cost of the lookup-before-auth ordering; the ordering
itself stays (HMAC needs the per-entry secret, which needs the entry).

### 9. Error model (HLD question group 1, TMF mapping)

**Management API** — TMF `Error` (`code`/`reason`/`message`/`status`), the
delivered `TmfApiError` kinds:

| Status | Reasons (hub catalogue) |
|---|---|
| `400` | `InvalidInput` (names the field), `MissingIdempotencyKey`, `InlineSecretValue`, `InvalidMappingExpression`, `InvalidOpenApiDescription`, `InvalidCallbackPayload`, `MissingExternalRef`, `SsrfBlocked`, `UnknownReference` |
| `401` | `Unauthorized`; `InvalidSignature` (callback receiver) |
| `403` | `Forbidden` (missing integration-engineer role); `CallerNotRegistered` (seam: unregistered/disabled M2M caller) |
| `404` | `NotFound` (unknown/deleted resource; unknown system on test call; callback for an unregistered system) |
| `409` | `StateConflict` (duplicate id; activating a non-`proposed` version; retiring with no active version) |
| `500` | `InternalServerError` (no secret/payload content in the message) |
| `503` | `PolicyServiceUnavailable` (Cedar fail-closed); `ServiceUnavailable` (DSQL unavailable) |

**Seam (`/invoke`, `/poll`)** — business outcomes are `200` envelopes; the
`ConnectorError` classification is the §3.5 table (codes: `target-timeout`,
`target-4xx`, `target-5xx`, `target-429`, `rate-limited`, `mapping-timeout`,
`mapping-error`, `mapping-not-active`, `unknown-system`, `unknown-operation`,
`ssrf-blocked`, `connection-error`, `duplicate-external-ref`,
`target-redirect`). **Downstream → seam mapping:** every target HTTP status
maps through the §3.5 predicate; DSQL/dependency faults on the seam surface
as `503` (transport-level — the seam classifies any HTTPError retryable, so
a hub outage is retried by the caller, which is correct: the hub being down
is transient). **Downstream → management mapping:** a target fault during a
test call is a `200` envelope (the engineer sees the classified error); a
save-time SSRF block is `400 SsrfBlocked`.

### 10. Test design hooks (HLD question group 7)

**Stub target controls (D15)** — the stub stands in for the change-8
simulators and exposes, per request: scenario selection (`happy`, `reject`
→ TMF 409, `never-callback`, `slow`, `flaky`), latency and callback-delay
overrides, and a deterministic seed — the same control vocabulary the skill
fixes for real simulators, so tests written against the stub port to the
change-8 simulators unchanged. Seed data: the CDK-seeded `hub_caller`
(inventory-sync, http mode); a test registry entry pointing at the stub with
active request/response mappings; the stub's registry callback secret in the
hub-managed namespace.

**Traceability plan** — every spec scenario maps to at least one automated
test (the `factory/test-report.md` matrix):

| Spec scenario group | Tests |
|---|---|
| Registry management (register/read-without-secret/401/403/404/400/pagination) | Schemathesis contract suite against the OpenAPI (management paths) + unit tests for the Cedar command **and read** gates (a `customerProjectManager` token gets `403` on reads too — F-01) and the secret-ARN namespace check |
| Entry shape (complete entry, invalid enum, inline secret) | contract suite (schema `400`s) + unit (save-time validation) |
| Versioning + audit (update creates version, audit retrievable) | integration tests against the dev DSQL cluster (version rows, changed fields, actor) |
| Transports (sync/callback/poll/queue, error classification, one-connection-retry, rate limit, idempotency forward, correlation propagation) | unit tests per transport (moto for SQS/EventBridge) + integration tests against the stub target (scenarios `happy`/`reject`/`flaky`) + queue-destination validation unit tests (off-pattern destination → `400` — F-02) |
| Mappings (edit without deploy, proposal activation, version immutability, invalid expression, timeout) | unit (compile validation, guardrail trip with a deliberately slow expression) + integration (activate → next call uses it) |
| Onboarding (simulator→live no deploy, test call, test-call idempotency, OpenAPI upload) | integration against the stub (patch mode+baseUrl → next invoke hits the new URL) + contract suite + upload-guard unit tests (oversize → `400`, alias bomb → `400` — F-05) + a test-call audit-record assertion (F-08) |
| SSRF (metadata address, unregistered host, plain http, re-resolution, 6to4 `2002::/16`, userinfo/port rejection — F-03) | unit tests of the pinning transport with a resolver stub (public → private re-resolution); integration: an entry whose host resolves to 169.254.169.254 is rejected with **no** network request (asserted via a mock that fails the test if called) |
| Callbacks (exactly-once, unsigned, stale, unknown ref 202, mapping failure, unregistered system 404) | integration against the stub's signed callbacks (replay, tamper, stale timestamp legs) + unit for the state machine |
| Health (healthy visible, unhealthy warns but calls attempted, interval change) | unit (due-query, status update) + integration (stub `/health` failure → entry unhealthy, invoke still attempted) |

**Real-AWS checks (HLD Risks — the m-0015 lesson: moto passes, real grant
missing):** before "done", at least one real-dev check each for (1) the
invoke path (DSQL IAM auth + Secrets Manager scoped grant + the SSRF
transport to the stub), (2) the callback receiver (a real signed callback
from the stub completing a real correlation row), (3) the delivery sweeper
(a fast-path delivery failure retried by the real schedule). Plus the smoke
tests: the health endpoint and one invoke round-trip against the stub target
(migration plan step 5).

### 11. Resolved HLD open questions

1. **JSONata package** → `jsonata-python` with its built-in guardrails
   (`timeout`/`stack`/`sequence`), pinned at build time; fallback documented
   but not pre-built (§3.6). The spec fixes the language, not the package.
2. **Durable completion mechanism for change 6** → the hub calls
   `SendDurableExecutionCallbackSuccess`/`…Failure` with the `callbackId`
   and a `{kind: "result", …}` payload (§4.5); change 6 owns the SDK-side
   wait mechanics, the control-command schema and the IAM grants/seeds.
3. **Correlation fallback via forwarded `correlationId`** → **none.** The
   spec requires systemId + externalRef correlation only; `externalRef` is
   mandatory on callbacks (`400 MissingExternalRef` otherwise) and
   `correlationId` is logged for tracing but never used to correlate — the
   exactly-once invariant stays deterministic on one key.

### 12. Threat-model cycle 1 fixes (F-01…F-08)

The threat model (`factory/threat-model.md`, board threads m-0307…m-0314)
requested eight design fixes; each is folded in above and mirrored in
`contracts/openapi/integration-hub.yaml`:

| Finding | Fix | Where |
|---|---|---|
| **F-01** (major) management reads auth-only | Two additive Cedar **read** actions — `viewIntegrationSystem` (registry, versions, OpenAPI descriptions) and `viewMapping` (mappings) — granted to integrationEngineer + admin, **not** customerProjectManager; reads fail closed like commands. Audience-restriction alternative rejected (invoke/poll share the API). | D11; Security §AuthZ; §1 table; §3.1; §8.1; contract info + every read operation |
| **F-02** (major) queue destination unvalidated, no IAM grants | Save-time validation of `queue.destination` against the account/region-pinned `galaxy-*` pattern (SQS queue ARN / bus name; else `400 InvalidInput`); router `sqs:SendMessage` / `events:PutEvents` grants scoped to exactly those ARNs. | §3.5; §8.2; contract `QueueConfig` |
| **F-03** SSRF residuals | Explicit deny prefix `2002::/16` (6to4) + re-verification note; reject userinfo, port 443 only, IDNA-normalize the host; no connection reuse across validations (fresh resolve+pin per call). | §5 steps 1/4/6 |
| **F-04** OAuth token endpoint origin | Token/introspection endpoints (`auth.tokenUrl`, `callback.tokenUrl` — the latter now a required field for `oauth-bearer`) pinned to the entry's registered `baseUrl` host and fetched through the SSRF guard. | §4.2; §5; contract `SystemAuth`, `SystemCallback`, `receiveCallback`, `callbackOAuth` |
| **F-05** OpenAPI upload abuse | 1 MiB size cap checked before parsing; alias-count/depth guard on YAML parsing (bomb → `400`); retrieval serves explicit content type + `X-Content-Type-Options: nosniff`, never `text/html`. | §7; contract `createOpenApiDescription`, `getOpenApiDescriptionContent` |
| **F-06** `callbackId` routing rule | Honored **only** when `hub_caller.mode='durable'`; http-mode callers' `callbackId` is ignored (logged, never stored/routed) — ignore rather than `400` because the seam maps any HTTPError to retryable; the correlation row's mode always comes from `hub_caller`. | §3.2 step 11; §4.5; contract `invoke`, `InvokeRequest.callbackId` |
| **F-07** no API Gateway throttling | Stage default 100 rps/200 burst; per-route: `/callbacks/*` 20/40, `/invoke` + `/poll` 50/100, management 50/100; cdk-nag clean (devops-engineer implements). | §8.5 |
| **F-08** test calls unaudited | Structured log record (`event: hub.testCall`) + `HubTestCall` metric with actor, systemId, operation, outcome, correlation id. | §7; contract `createTestCall` |
