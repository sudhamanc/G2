# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):**
  - **ADR-0008** (simulator deployment and run state): standalone stack per
    simulator with its own API Gateway, ephemeral simulator-owned DynamoDB run
    state (on-demand + TTL), `/_sim/<system>` control API admin-protected
    handler-side (Cognito JWT + the delivered `admin` role), reset =
    delete-and-reseed, seeded data via the CFN Provider onEvent pattern
    (m-0120). The CPQ simulator established the pattern; the **NRM simulator**
    (`add-nrm-simulator-and-billing-bridge` §9) established the *vendor-style*
    variant this change follows: vendor data API (`/v1/...`, `X-Api-Key`),
    TMF-shaped control API, vendor-style errors, deterministic seeded replay,
    no M2M client (a simulator that is a target, not a client), and callbacks
    signed with the **registry entry's callback secret** in the hub-managed
    namespace `galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`.
  - **integration-hub (delivered):** the `/invoke` + `/poll` seam (ADR-0016),
    the callback receiver's verification contract (`X-Galaxy-Signature` =
    HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`, 5-minute replay
    window), correlation by `<systemId>#<externalRef>` with the early-callback
    race closed in both directions (the correlation row is registered before
    the invoke response is returned; a callback that beats registration is
    stored and later adopted — `ADOPT_AUDIT`, hub design §4.3), unknown/late
    refs answered `202`, the SSRF guard, and the rule that a vendor invoke
    path is used **verbatim** (only the poll status path substitutes `{id}`;
    NRM design D5 put the id in the body for cancel-style operations).
  - **orchestration (delivered):** plan items invoke through the hub with
    idempotency key `<planItemId>-a<attempt>` and a `callbackId`, wait with
    `wait_for_callback`, fall back to polling (hub `/poll`) on timeout, run
    pre-PONR saga compensation, and land fallout on retry exhaustion. These
    simulators are the **target** those steps call — nothing on the platform
    side changes.
  - `packages/py-common` (`galaxy_common`: `tmf_handler`, TMF resource and
    `Error` models, correlation ids), the `GalaxyPythonFunction` /
    `GalaxyHttpApi` constructs, and the `Galaxy-dev` CDK app.
- **Decided architecture:** AGENTS.md §2.1 (`simulators/*` is a decided
  component folder), §2.3 (simulators are deployed like real systems, with
    their own API endpoint, so the registry points at them by URL), §5 and §7
  (us-east-2 only, no VPC/NAT, Free-plan services, idle cost ≈ $0).
- **Position in the initiative:** change 8 of the order-walking-skeleton
  roadmap; change 6 (orchestration) runs in parallel and is delivered. This
  change is the last missing leg of the walking skeleton's fulfillment edge:
  Act 3 (plan items executing against simulated fulfillment systems, callbacks,
  one deliberate failure recovered by saga compensation) runs against what is
  built here. Change 9 (`wire-walking-skeleton-demo`) does the registration,
  mappings and step bindings — configuration, not code.
- **Analyst scope decisions (board m-1445) adopted:** the delta touches only
  the `simulators` capability (the hub's callback contract already describes
  the simulator-side signing obligation — no hub refinement); the six-scenario
  set; the `/_sim/cosmos` and `/_sim/oso` conventions with the existing `admin`
  role; and two separate simulators with shared behavior specified once. See
  the m-1445 thread reply.

## Goals / Non-Goals

**Goals (design-level):**

- Two deployable fulfillment simulators (`simulators/cosmos`, `simulators/oso`)
  with **vendor-style work APIs in their own resource shapes** (not TMF),
  published as `contracts/openapi/simulators/cosmos.yaml` and
  `.../oso.yaml` — covering both the vendor data API and the control API, so
  a live Cosmos/OSO with the same description could replace them with no code
  change.
- A work lifecycle that is **idempotent on acceptance**, progresses only
  through plausible transitions, keeps completed work retrievable, supports
  pollable status by external reference, and accepts vendor-style cancellation
  (409 state-conflict once terminal).
- The six scripted scenarios — `happy-path`, `partial-failure`, `timeout`,
  `late-callback`, `rejection-after-accept`, `fail-first-succeeds-on-retry` —
  **deterministic under a fixed seed**, switchable mid-run, plus configurable
  latency / failure rate / callback delay / callback endpoint without
  redeployment.
- Signed callbacks to the hub's receiver exactly per the delivered
  verification contract, with a callback-delivery mechanism that supports
  **arbitrary delays** (ADR-0021) and a poll path that completes work exactly
  once even when the callback is late or lost.
- Work history (every work request + callback delivery result) retrievable by
  id and as a paginated collection; reset/seed returning the simulator to its
  seeded state; admin-protected control APIs per the delivered CPQ/NRM pattern.

**Non-Goals:**

- No hub registration, mappings or pattern-step bindings (change 9 —
  configuration; the hub's onboarding path is delivered and tested).
- No saga-compensation logic (orchestration, delivered) — this change supplies
  the failing target that drives it; no PONR semantics inside the simulators
  (cancellation acceptance is vendor-side state tracking only).
- No Studio UI, no ADK agents, no MCP tools, no hub events in either direction
  (the simulators emit nothing — completions go through the response, the
  callback or the pollable status only).
- No live Cosmos/OSO endpoint and no multi-tenant seeding beyond the
  walking-skeleton demo data (one product type, one Cosmos work type and one
  OSO work type per site fan-out).

## Decisions

- **D1 — Two standalone ADR-0008 stacks over one shared fulfillment-core
  library.** `Galaxy-dev-CosmosSimulator` and `Galaxy-dev-OsoSimulator`, each
  with its own API Gateway HTTP API, router Lambda, callback dispatcher
  Lambda (ADR-0021), callback-lane SQS queue + DLQ, Scheduler rate rule, and
  simulator-owned DynamoDB run-state table — deployed like real systems so the
  registry points at them by URL. Because the two simulators are structurally
  identical (only the vendor voice, work types and status vocabularies differ),
  the shared behavior — work state machine, scenario engine, seeded
  determinism, callback signing/delivery, history, config guards — lives once
  in a `simulators/fulfillment-core` uv workspace library parameterized by a
  **vendor profile** (resource names, paths, status vocabulary, seeded work
  types); each simulator is a thin shell (router + seed + profile). *Alternative
  rejected:* two self-contained copies (the CPQ/NRM shape) — these two are the
  same system twice over, and duplicated scenario/signing code is drift risk;
  the vendor-voice difference is configuration, not architecture.
- **D2 — Vendor API: four endpoints per simulator, distinct vendor voices,
  data-defined work types.** Each simulator exposes exactly:
  - an **accept** endpoint (`POST /v1/workOrders` for Cosmos,
    `POST /v1/provisioningJobs` for OSO) — `Idempotency-Key` required, body
    carries `workType`, `orderItemRef`, `siteRef`, optional related-work ref
    and work parameters; 201 with the external work reference;
  - a **status** endpoint (`GET /v1/workOrders/{id}` /
    `GET /v1/provisioningJobs/{id}`) — the hub's poll target (the hub
    substitutes `{id}`); vendor-style 404 on unknown refs;
  - a **listing** endpoint with filters (`orderItemRef`, `siteRef`, `status`,
    `workType`) + `offset`/`limit` + totals headers (NRM precedent);
  - a **cancellation** endpoint with the work ref **in the body on a fixed
    path** (NRM D5 rule: vendor invoke paths are used verbatim by the hub;
    only the poll status path substitutes `{id}`).

  Work types (activate / terminate / amend × service categories — Cosmos:
  OTT-security and third-party; OSO: DIA, SD-WAN, broadband) are **seeded
  data** (`WORKTYPE#` items with kind, per-work-type status progression and
  parameter placeholders), so new work shapes need configuration, not code
  (the proposal's assumption, consistent with the catalog-driven principle).
  Vendor errors are `{error: {code, reason}}` with vendor status codes
  (400/401/404/409). *Alternative rejected:* one endpoint per work kind
  (triple the registry operations and mappings for demo value with no
  vendor-realism gain — modern fulfillment APIs commonly expose a generic
  work resource).
- **D3 — Work lifecycle: deterministic outcome plan at accept, status
  materialized on read.** Acceptance computes and persists the work's whole
  plan — per-work-type plausible transitions with planned times, the final
  outcome (from scenario + seeded RNG), and `callbackDueAt` — and returns 201
  immediately. The status endpoint **materializes** the current status as a
  pure function of (persisted plan, wall clock): `pending → in-progress →
  completed|failed|cancelled` per the work type's seeded progression, never
  skipping a state. Polling correctness is therefore independent of any
  delivery machinery (ADR-0021), and the same materialization runs before a
  callback is delivered. Termination/amendment referencing the same order item
  resolve through a per-order-item index (`WORKIDX#`).
- **D4 — Idempotent acceptance with a not-consumed-on-failure key.** The
  `IDEM#<key>` record (key → original result) is written **with** the work
  item at acceptance, before any scenario hold — so a same-key retry after
  the `timeout` scenario's hold returns the original work (the spec's
  scenario). A **failed** accept does not consume its key (NRM D3 rule):
  `fail-first-succeeds-on-retry` records a `FAILSEEN#<key>` sighting and
  fails the first request for a key; the retry with the same key proceeds to
  acceptance. Concurrent same-key accepts resolve through a conditional put
  (one winner; the loser replays the winner's result).
- **D5 — Callback delivery: delayed-due-time two lanes (ADR-0021).** SQS
  delayed-message fast lane (≤ 15 min, ~second precision) + `rate(1 minute)`
  Scheduler backstop (arbitrary delays, eventual-delivery guarantee), one
  dispatcher function per simulator, idempotent conditional delivery mark,
  config read at delivery time (mid-run `callbackUrl` repoint applies).
  Callback body = the **vendor work resource** (same shape as the status
  endpoint — the hub's `externalRefPath`/`responseMapping` rule, NRM D5a(3));
  signed `X-Galaxy-Signature` = HMAC-SHA256 over `"<timestamp>.<raw body>"`
  with the registry entry's callback secret from the hub-managed namespace;
  the correlation id is echoed on the callback body and header. *Alternatives
  rejected:* inline sleep-delivery (NRM pattern — bounded by function/API-GW
  timeouts, cannot express delays past the platform's callback timeout);
  per-work one-shot Scheduler schedules (lifecycle churn, still needs the
  backstop scan); backstop-only (spec-viable, but up-to-60 s happy-path
  callbacks hurt Act-3 pacing).
- **D6 — The six scenarios are deterministic scripts with exact rules.**
  - `happy-path`: accept → planned transitions → completed after the seeded
    processing latency; callback at completion + `callbackDelayMs` (default
    500 ms).
  - `partial-failure`: per-site outcome from a seeded RNG keyed
    `(seed, scenario, siteRef)` — stable per site, independent of arrival
    order, so a fan-out gets the same success/failure mix on replay; the
    scenario script records its seeded expectation for the determinism
    scenario's assertion.
  - `timeout`: the accept invocation persists the work (D4) **then** holds the
    response `timeoutHoldMs` (default 20 s, bounded ≤ 25 s — API Gateway HTTP
    API's 29 s integration limit); the hub's read timeout fires first, and the
    same-key retry returns the original work.
  - `late-callback`: completion on schedule; `callbackDelayMs` configured
    beyond the platform's callback wait (unbounded — ADR-0021); the callback
    eventually arrives late and the hub's receiver stores/no-ops it (delivered
    behavior) while polling already completed the work.
  - `rejection-after-accept`: every accepted work progresses
    `in-progress → failed` at planned times with a vendor error
    (`{code, reason}`) and a signed **failure** callback — the deliberate
    failure Act 3 recovers from with pre-PONR saga compensation and fallout.
  - `fail-first-succeeds-on-retry`: D4's `FAILSEEN#` rule.

  The `failureRate` config is an **overlay on call outcomes** (percentage of
  API calls rejected/errored, seeded RNG per request key) — it does not alter
  the in-flight failure behavior of `rejection-after-accept`, which is the
  scenario's deterministic contract (the spec words the failure rate as
  "percentage of calls rejected or errored"). Injection resolution follows the
  CPQ precedent: config override wins over scenario default when set.
- **D7 — Control APIs: TMF630-style, admin-gated, no new roles (confirms
  m-1445 item 3).** `/_sim/cosmos/*` and `/_sim/oso/*`: `GET/PUT /config`
  (scenario, seed, latencyMs, failureRate, callbackDelayMs, callbackUrl,
  timeoutHoldMs — merge semantics, NRM precedent; invalid → TMF 400 with the
  previous config kept, via atomic partial updates), `GET /scenarios`,
  `GET /workTypes[/{name}]` (the seeded work types — mapping-authoring aid),
  `POST /seed`, `POST /reset`, `GET /workRecords[/{id}]` (paginated, totals
  headers, filters). Handler-side Cognito JWT + the delivered `admin` role:
  missing/invalid token → 401, non-admin → 403, both TMF-shaped, no state
  change (CPQ D7 / NRM D11 precedent; no new Cedar policy).
- **D8 — Auth: `X-Api-Key` on the vendor API, no M2M client.** The registry
  entry's auth type is `api-key` (header `X-Api-Key`; key value only in
  Secrets Manager, mirrored into the hub-managed registry namespace — the NRM
  §9.3 pattern); missing/wrong key → vendor-style 401. The simulators are
  targets, not clients: no M2M client, no ComponentIdentities entry (ADR-0008
  decision 4 applies only to simulators that act as clients, e.g. CPQ).
- **D9 — Run state: one simulator-owned DynamoDB single table each (ADR-0008
  decision 2).** `cosmos-simulator-state` / `oso-simulator-state`: on-demand +
  TTL; items `CONFIG#global`, `WORKTYPE#`, `SCENARIO#`, `WORK#` (vendor-facing
  state + outcome plan + callback state), `WORKIDX#orderitem#`, `RECORD#`
  (history record — work kind, refs, scenario, status, idempotency key,
  callback delivery result, timestamps), `IDEM#`, `FAILSEEN#`; time-ordered
  GSI for the paginated collections; reset deletes run items and restores the
  seeded config/work types. No DSQL — ephemeral, single-reader, resettable
  state that no other component reads.
- **D10 — No events, no hub participation; two OpenAPI contracts.** Neither
  simulator produces or consumes platform events (spec scenario "The
  simulator publishes no hub events"); no outbox, no AsyncAPI contract. The
  only contracts are `contracts/openapi/simulators/cosmos.yaml` and
  `.../oso.yaml` (vendor data API + control API per simulator), kept strictly
  lint-clean so they double as future MCP tool schemas. Callbacks are HTTP
  deliveries to the hub's receiver, not hub events.

## Risks / Trade-offs

- **[Admin-configurable `callbackUrl` is an SSRF-shaped surface]** — the
  simulators POST signed payloads to it. Mitigation: the CPQ/NRM `url_guard`
  pattern at config-write **and at every send** (https-only; private,
  loopback, link-local, metadata `169.254.169.254` and unique-local ranges
  rejected; resolution failure fails closed; redirects not followed). The hub's
  callback receiver is a public API Gateway URL, so no legitimate target is
  blocked. Flagged for the security reviewer (TM-CPQ-01 residual: DNS TOCTOU
  bounded by the admin-only surface).
- **[Backstop granularity is 1 minute]** → a callback due between Scheduler
  ticks waits for the next. The spec promises eventual delivery, not
  sub-minute delivery; the SQS fast lane covers the demo's short delays, and
  polling — the path the platform actually waits on — never depends on either
  lane (D3).
- **[A callback lost between lanes]** (enqueue failure, redelivery
  exhaustion, hub outage at delivery) → the backstop scan re-delivers anything
  due-and-undelivered; attempts are bounded and the delivery result is
  recorded; the work still completes via polling, exactly once (the hub's
  correlation is idempotent and `ADOPT_AUDIT` closes the early/late race).
- **[Determinism vs wall clock]** → the outcome pattern (which sites fail,
  which attempts fail, planned transitions, callback deliveries and their
  recorded results) is a pure function of `(seed, scenario, work identity)`
  persisted at accept; wall clock only determines **when** transitions become
  visible and when deliveries fire. Replay assertions are on recorded fields,
  never elapsed time (the CPQ §3.2 precedent).
- **[The `timeout` hold occupies a Lambda invocation]** → bounded by
  `timeoutHoldMs ≤ 25 s` (API Gateway's 29 s integration limit), inside the
  function timeout; the work record is written **before** the hold so history
  survives even if the gateway 504s (CPQ D3 precedent).
- **[Shared-core bundling into two functions]** → `fulfillment-core` is a uv
  workspace member; the LLD must verify `GalaxyPythonFunction` bundling picks
  it up for both simulator packages (a parity test guards the build). *Fallback
  if bundling fights back:* vendor the core into each simulator at build time
  from one source (a check script fails on drift) — the architecture is
  unchanged.
- **[Registry id / secret-namespace coordination with change 9]** → the
  hub-managed secret namespace is keyed by the registry system id; this design
  assumes ids `cosmos` / `oso`. If change 9 registers different ids, the
  secret names follow (still configuration, no simulator change) — recorded as
  an Open Question, not a blocker.
- **[Two more secret pairs]** → ~$0.80/month per simulator (api-key +
  registry callback-hmac) — the accepted ADR-0003 category (NRM precedent).
  No hourly-charged service is introduced (NFRs).

## Migration Plan

All changes are **additive**; no existing stack, table, policy or contract
changes behavior.

1. **Contracts land first** (contract-first, §8.1):
   `contracts/openapi/simulators/cosmos.yaml` and `.../oso.yaml` — linted with
   the Redocly CLI, then generated models/clients follow.
2. **Deploy `Galaxy-dev-CosmosSimulator` and `Galaxy-dev-OsoSimulator`**
   (us-east-2, profile `aws-toolkit`, tagged, `cdk-nag` clean). Each stack
   creates its own api-key secret and the hub-managed-namespace callback-hmac
   secret (the NRM precedent — created by the simulator stack until the hub
   takes namespace ownership) and seeds config / work types / scenarios at
   deploy via the CFN Provider onEvent get-or-create pattern (a redeploy never
   wipes an operator's configuration). Default config: scenario `happy-path`,
   `callbackUrl` unset (callbacks are not delivered until an operator points
   them — fail-safe default, the CPQ `targetUrl` precedent). No dependency on
   the IntegrationHub stack at deploy time (the callback endpoint is runtime
   configuration).
3. **Smoke** (no hub registration needed — that is change 9): unauthenticated
   control call → TMF 401; non-admin → 403; accept with `X-Api-Key` → 201 +
   reference; re-send same `Idempotency-Key` → original, one work item;
   missing `siteRef` → vendor 400, nothing created; unknown reference → vendor
   404; status materialization follows the plausible progression;
   `partial-failure` → reset → run → reset → run produces the identical
   recorded outcome pattern; `fail-first-succeeds-on-retry` → first call
   vendor-errored, same-key retry accepted; `timeout` → hold exceeds the read
   timeout, same-key retry returns the original; cancel in-flight →
   `cancelled`, cancel completed → 409; `late-callback` with `callbackUrl`
   pointed at a stub receiver → callback arrives after the configured delay,
   signed per the hub's canonical string, and a repoint takes effect for
   subsequent deliveries; invalid config (failureRate 150) → TMF 400, previous
   config in effect; reset → empty collection, `X-Total-Count` 0.
4. **Rollback:** `cdk destroy` the two stacks; remove the created secrets
   explicitly per the teardown runbook (provisioner Delete is a no-op). No
   data migration exists to reverse.

## Open Questions

- Exact registry system ids for the two entries (`cosmos` / `oso` assumed
  here) — change 9 owns registration; if ids differ, the hub-managed secret
  namespace names follow (configuration, no simulator change). Coordinate the
  final ids with change 9 before its wiring.
- Whether the smoke test's callback leg exercises the **real hub receiver**
  (a test-scoped registry entry created via the management API) or a **stub
  callback endpoint**. Both satisfy the spec's signing/repoint scenarios; the
  test plan picks one (the stub is simpler and keeps this change independent
  of hub registration, which is change 9's scope).
- The exact vendor status vocabularies and per-work-type progression lists
  (e.g. Cosmos `received → scheduled → in-progress → …` vs OSO
  `accepted → designed → in-progress → …`) — seeded data, contract-stage
  detail; the specs require "plausible transitions only", not specific names.
- Whether `fulfillment-core` ships as a `simulators/` workspace member or a
  `packages/` library — a build-layout choice for the LLD/devops; the
  architecture (one source, two thin shells) is unchanged either way.

## High-level design

### Component view

New elements are marked **[new]**; delivered platform is **[existing]**;
planned elements (change 9) are dashed. The two simulator stacks are
structurally identical — one is drawn in full, the other implied.

```mermaid
flowchart TD
    subgraph CALLERS ["Callers"]
        OP["🧑‍💻 Operator / demo script / test<br/>(Cognito JWT, admin role)"]
    end

    subgraph PLATFORM ["Delivered platform — consumed as-is [existing]"]
        COORD["🧭 plan coordinator Lambda<br/>(orchestration)"]
        DUR["🧩 plan-item durable executions<br/>(orchestration)"]
        HUB["🔌 integration-hub<br/>/invoke · /poll · /callbacks/{systemId}<br/>registry kind = fulfillment"]
        HUBREC["🔐 callback receiver<br/>HMAC verify · correlate · resolve wait"]
        COG["🔑 Cognito pool<br/>(admin role)"]
        SEC["🔒 Secrets Manager<br/>api-key + registry callback-hmac<br/>(hub-managed namespace)"]
    end

    subgraph SIM ["☁️ Galaxy-dev-CosmosSimulator — [new] (Galaxy-dev-OsoSimulator identical in shape)"]
        SAPI["🌐 galaxy-dev-cosmos-simulator<br/>API Gateway HTTP API<br/>vendor /v1/... + control /_sim/cosmos"]
        ROUTER["🧩 router Lambda<br/>fulfillment-core + cosmos vendor profile"]
        DISP["🧩 callback dispatcher Lambda<br/>(SQS ESM + Scheduler rate(1 min))"]
        Q[["📥 cosmos-simulator-callbacks<br/>SQS delay lane + DLQ"]]
        SCH["⏰ EventBridge Scheduler<br/>rate(1 min) backstop"]
        DB[("⚡ cosmos-simulator-state<br/>DynamoDB: config · workTypes · scenarios<br/>work · records · idem — on-demand + TTL")]
    end

    subgraph PLANNED ["Planned — change 9 (config only)"]
        REG["🗂️ hub registry entries<br/>cosmos / oso · mappings · step bindings"]
    end

    OP -->|"HTTPS + Bearer JWT (admin)"| SAPI
    SAPI -->|proxy| ROUTER
    ROUTER -->|"JWT verify JWKS + admin check"| COG
    ROUTER -->|"X-Api-Key check (secret read)"| SEC
    ROUTER -->|"accept: persist work + outcome plan<br/>status: materialize on read"| DB
    ROUTER -.->|"enqueue delayed callback msg<br/>(fast lane, ≤ 15 min)"| Q
    Q --> DISP
    SCH -->|"backstop scan: due + undelivered"| DISP
    DISP -->|"read current config + secret"| DB
    DISP -->|"sign + POST vendor work resource"| HUBREC
    HUB -->|"invoke: mapped vendor body<br/>X-Api-Key + Idempotency-Key + X-Correlation-Id"| SAPI
    HUB -->|"poll: GET status path {id} substituted"| SAPI
    HUBREC -->|"resolve durable callback exactly once"| DUR
    COORD -->|"async invoke (idempotent name)"| DUR
    DUR -->|"POST /invoke (callbackId, key planItemId-aN)"| HUB
    REG -.->|"points at the simulator URLs"| SAPI

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class SAPI,ROUTER,DISP,Q,SCH,DB new
    class COORD,DUR,HUB,HUBREC,COG,SEC existing
    class REG planned
```

**Deployment view.** Two new stacks on the existing `Galaxy-dev` CDK app,
independent of each other and of the platform stacks at deploy time (the
callback endpoint and registry entries are runtime configuration):

```text
Foundation → Identity → … → IntegrationHub → CosmosSimulator · OsoSimulator  (order free)
```

Everything is `us-east-2`, profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `simulators/cosmos` **[new]** | Stand in for the in-house OTT-security + third-party fulfillment platform: vendor-style work API (accept/terminate/amend per order item + site), idempotent acceptance, plausible status progression, pollable status, vendor-style cancellation; signed completion/failure callbacks with configurable delay; the six deterministic scenarios; configurable latency/failure/callback-delay/endpoint without redeploy; admin-protected control API; work history with reset/seed. **Owns no TMF API** — its shapes are deliberately vendor-like; the hub's mappings translate | none owned (vendor-style); control API in TMF630 style (`/_sim/cosmos`: paging + totals headers, TMF `Error`, `Idempotency-Key`, `X-Correlation-Id`) | `simulators` |
| `simulators/oso` **[new]** | The same stand-in for connectivity fulfillment (DIA, SD-WAN, broadband circuits) with its own vendor voice (`provisioningJobs`) and seeded work types | none owned (vendor-style); control API in TMF630 style (`/_sim/oso`) | `simulators` |
| `simulators/fulfillment-core` **[new, library]** | The shared engine both simulators run: work state machine, scenario scripts + seeded determinism, outcome planning, callback signing/delivery, history, config guards, SSRF url-guard — parameterized by the vendor profile | — | `simulators` |
| `integration-hub` (delivered) | Registry entries of kind `fulfillment` pointing at the simulator URLs; `/invoke` (rest-callback transport), `/poll` (status path with `{id}` substitution), HMAC-verified callback receiver + correlation store; JSONata mappings between the platform model and the vendor shapes (change 9 configures) | TMF640/TMF652 southbound (mapped by the hub, never spoken by the simulators) | `integration-hub` |
| `orchestration` (delivered) | The caller side: plan items invoke through the hub with `callbackId` + idempotency key, wait, poll on timeout, compensate pre-PONR, fall out — the behavior these simulators drive in Act 3 | TMF701 (its own API — untouched) | `orchestration` |
| `identity-access` (delivered) | JWT authentication and the `admin` role gate for both control APIs | TMF672-shaped (consumed as-is) | `identity-access` |

### Key flows

**Flow 1 — Sync path: a plan item's work is accepted through the hub (and a
duplicate re-sent).**

```mermaid
sequenceDiagram
    participant CO as 🧭 plan coordinator
    participant DU as 🧩 plan-item durable exec
    participant HB as 🔌 integration-hub
    participant API as 🌐 cosmos-simulator API
    participant FN as 🧩 router Lambda
    participant DB as ⚡ cosmos-simulator-state

    CO->>DU: async invoke (name planItemId-g1-a1, idempotent)
    DU->>HB: POST /invoke (systemId=cosmos, operation=activateService,<br/>idempotencyKey=oi-a1, callbackId, correlationId)
    HB->>HB: resolve registry entry + mappings, SSRF guard, rate limit
    HB->>API: POST /v1/workOrders (mapped vendor body,<br/>X-Api-Key + Idempotency-Key + X-Correlation-Id)
    API->>FN: proxy (vendor API auth: X-Api-Key)
    FN->>DB: IDEM# key lookup → miss; scenario gate (e.g. fail-first first sighting)
    FN->>FN: compute deterministic outcome plan<br/>(transitions, final outcome, callbackDueAt)
    FN->>DB: conditional write WORK# + RECORD# + IDEM# (before any hold)
    FN-->>API: 201 {workOrderId, status: pending, orderItemRef, siteRef, …}
    API-->>HB: 201
    HB->>HB: extract externalRef (externalRefPath), register correlation<br/>(BEFORE the response is returned — race close, hub §4.3)
    HB-->>DU: ConnectorResult accepted + externalRef
    DU->>DU: wait_for_callback (timeout = jeopardyAfter)

    Note over DU,DB: duplicate — same Idempotency-Key re-sent (e.g. after a timeout)
    HB->>API: POST /v1/workOrders (same key)
    API->>FN: router
    FN->>DB: IDEM# key lookup → HIT
    FN-->>HB: 201 the ORIGINAL work item — no second work created
```

**Flow 2 — Async path: completion by signed callback, with the polling
fallback and a late callback.**

```mermaid
sequenceDiagram
    participant FN as 🧩 router Lambda (accept)
    participant DB as ⚡ simulator-state
    participant Q as 📥 callback-lane SQS (delay)
    participant DP as 🧩 dispatcher Lambda
    participant RC as 🔐 hub callback receiver
    participant DU as 🧩 plan-item durable exec

    FN->>DB: persist outcome plan (callbackDueAt = completion + callbackDelayMs)
    FN-->>Q: delayed message {workId} (fast lane, due ≤ 15 min)
    Note over DP: backstop also scans rate(1 min):<br/>due + undelivered work of ANY delay size
    Q->>DP: message surfaces after the delay
    DP->>DB: materialize status to terminal; read CURRENT config (callbackUrl)<br/>+ registry callback secret (scoped GetSecretValue)
    DP->>RC: POST /callbacks/cosmos — vendor work resource body<br/>{workOrderId, status: completed, correlationId, …}<br/>X-Galaxy-Signature = HMAC over "timestamp.raw body"<br/>+ X-Galaxy-Timestamp header
    RC->>RC: verify HMAC (5-min replay window, constant-time)<br/>correlate systemId#externalRef → complete durable wait EXACTLY once
    RC-->>DP: 200 (or 202 unknown/late — stored for audit, no-op)
    RC->>DU: durable callback {kind: result, …} → item completes

    Note over DU,DB: late-callback — callbackDelayMs &gt; the platform's callback timeout
    DU->>DU: wait times out → jeopardy → switch to polling
    DU->>HB: POST /poll (operation getStatus)
    HB->>DB: GET /v1/workOrders/{id} (hub substitutes {id})
    DB-->>HB: materialized status: completed
    HB-->>DU: completed → work counted exactly once
    Note over DP,RC: the late callback still arrives and is delivered;<br/>the receiver no-ops it (wait already resolved) — no second completion
```

**Flow 3 — Main failure paths: timeout hold, rejection-after-accept with saga
compensation and fallout, and the partial-failure fan-out.**

```mermaid
sequenceDiagram
    participant HB as 🔌 integration-hub
    participant FN as 🧩 router Lambda
    participant DB as ⚡ simulator-state
    participant DP as 🧩 dispatcher
    participant DU as 🧩 plan-item durable exec
    participant CO as 🧭 coordinator / Studio

    Note over HB,DB: A — timeout scenario: no response within the read timeout
    HB->>FN: POST /v1/workOrders (key K)
    FN->>DB: persist WORK# + IDEM# (key K) FIRST
    FN->>FN: hold response timeoutHoldMs (default 20 s &gt; hub readMs 15 s)
    HB--xHB: read timeout → classify RETRYABLE
    HB->>FN: retry POST /v1/workOrders (SAME key K)
    FN->>DB: IDEM# hit → return the original work item
    FN-->>HB: 201 original — one work item, retries safe

    Note over HB,CO: B — rejection-after-accept: accepted, then fails in flight
    HB->>FN: POST /v1/workOrders (scenario rejection-after-accept)
    FN-->>HB: 201 + workOrderId (accepted — status pending)
    FN->>DB: outcome plan: in-progress → FAILED at planned time
    DP->>HB: signed FAILURE callback {status: failed,<br/>error: {code, reason}, workOrderId}
    HB->>DU: durable callback: failed result
    DU->>DU: pre-PONR saga compensation (named steps, reverse order;<br/>a compensate step may call cancelWork → simulator marks cancelled,<br/>409 if the work already reached a terminal state)
    DU->>CO: PlanItemFallout → fallout queue in Studio
    Note over CO: operator retries: scenario switched back to happy-path,<br/>coordinator re-invokes with attempt key …-a2 → NEW work accepted → completes

    Note over HB,DB: C — partial-failure fan-out (three sites)
    HB->>FN: three accepts (site-a, site-b, site-c; distinct keys)
    FN->>DB: per-site outcome from seeded RNG (seed, scenario, siteRef)<br/>— stable per site, same pattern on replay
    DP->>HB: completion callbacks for the succeeding sites,<br/>failure callbacks for the failing ones
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | — none — | — | — | Neither simulator emits events (spec scenario "The simulator publishes no hub events"): completions are delivered through the response, the signed callback or the pollable status only |
| Consumed | — none — | — | — | Neither simulator consumes events; it is a pure target |

No outbox, no hub registration, no AsyncAPI contract for this change. Callbacks
are HTTP deliveries to the hub's callback receiver — not hub events.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `cosmos-simulator-state` / `oso-simulator-state` — `CONFIG#global` | the simulator | scenario, seed, latencyMs, failureRate, callbackDelayMs, callbackUrl, timeoutHoldMs + work counter; atomic partial updates (invalid → 400, previous kept) |
| … — `WORKTYPE#`, `SCENARIO#` | the simulator | seeded at deploy (get-or-create; a redeploy never overwrites); data, not code |
| … — `WORK#` (+ `WORKIDX#orderitem#`) | the simulator | vendor-facing work state: refs, materialized status, persisted outcome plan, `callbackDueAt`, callback delivery state; TTL |
| … — `RECORD#` (+ time-ordered GSI) | the simulator | history record: work kind, order-item/site refs, scenario, status, idempotency key, callback delivery result, timestamps; TTL; paginated collection |
| … — `IDEM#`, `FAILSEEN#` | the simulator | idempotency results and fail-first sighting records; TTL |
| `callback_correlation` (DynamoDB) | integration-hub | the hub's — the simulators hold none; correlation is `systemId#externalRef` |
| api-key + registry callback-hmac secrets | hub-managed registry namespace (`galaxy/dev/integration-hub/registry/<systemId>/…`) | created by the simulator stack until the hub owns the namespace (NRM precedent); scoped `GetSecretValue` for the simulator's role; values never in code, config, records or logs |
| Cognito pool, `admin` role | identity-access | consumed as-is; no new role, no policy edits |

**Read models / projections:** none. The work history **is** the simulator's
own read model, served directly from its store; platform status projections
are fed by platform events (orchestration), never from simulator state.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| integration-hub → simulator (invoke) | inbound | sync REST — the hub's rest-callback transport POSTs the mapped vendor body to the accept endpoint | `X-Api-Key` (registry `api-key` secret); hub forwards `Idempotency-Key` + `X-Correlation-Id` | Acceptance per D2–D4; the hub applies its registry timeouts, rate limit and SSRF guard |
| integration-hub → simulator (poll) | inbound | sync REST — the hub's `/poll` GETs the status path with `{id}` substituted | `X-Api-Key` | Materialized status (D3); the polling fallback's target |
| simulator → hub callback receiver | outbound | HTTP POST to the configured `callbackUrl` (the hub's `/callbacks/{systemId}`), via the two delivery lanes (ADR-0021) | HMAC signature (`X-Galaxy-Signature` / `X-Galaxy-Timestamp`) with the registry entry's callback secret | Vendor work resource body; unknown/late refs answered `202` (delivered hub behavior); duplicates no-op |
| Cognito | outbound | HTTPS (JWKS) | — | Control-API admin gate (delivered pattern) |
| Secrets Manager | outbound | `GetSecretValue` | IAM scoped to the simulator's own secret paths | api-key verification + callback signing at delivery time |
| Simulators → registry registration / mappings / step bindings | — | — | — | **Change 9** (configuration): register kind-`fulfillment` entries by URL, author JSONata mappings from the published OpenAPI, bind pattern steps. The simulators are repointable from simulator to a live URL by the hub's registry `mode` swap — delivered behavior, no change here |

**Simulator behavior needed for the demo (Act 3):** `partial-failure` for the
per-site fan-out mix; `rejection-after-accept` for the deliberate failure the
saga compensates and fallout retries; `late-callback` (delay past the
platform's callback wait) for the polling fallback; `timeout` and
`fail-first-succeeds-on-retry` for retry resilience; mid-run scenario and
`callbackUrl` switches with no redeployment.

### Agents and MCP

None in this change (proposal scope). The seam: each simulator's published
contract (`contracts/openapi/simulators/cosmos.yaml`, `.../oso.yaml`) is the
future MCP tool surface via AgentCore Gateway, and a future
integration-onboarding agent would use the control API to drive scenario setup
during the live-onboarding demo. Both contracts are therefore kept strictly
conformant (TMF630 style on the control surface, vendor schemas published as-is
on the data surface) so they double as tool schemas without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) integration-hub → simulator vendor API
  (`X-Api-Key`); (2) operator/test → simulator control API (Cognito JWT,
  handler-side so 401s keep the TMF `Error` body — the delivered pattern);
  (3) simulator → hub callback receiver (HMAC-signed outbound); (4) simulator
  Lambda → Cognito JWKS / Secrets Manager (AWS-internal).
- **AuthN/AuthZ (control API):** Cognito JWT, RS256 against cached JWKS,
  `token_use=access`; missing/invalid → 401; authenticated non-admin → 403;
  both TMF-shaped, no state change (D7; CPQ D7 / NRM D11 precedent — the
  delivered `admin` role is the gate, no new role or Cedar policy).
- **AuthN (vendor API):** `X-Api-Key` checked against the api-key secret;
  missing/wrong → vendor-style 401, no state change. The key value lives only
  in Secrets Manager (hub-managed registry namespace), never in code, config,
  records or logs.
- **Callback signing:** `X-Galaxy-Signature` = HMAC-SHA256 over
  `"<X-Galaxy-Timestamp>.<raw body>"` with the registry entry's callback
  secret — the hub's delivered verification contract (5-minute replay window,
  constant-time compare on the receiver side). The simulator's role reads
  **only** its own api-key and callback-hmac secrets (scoped `GetSecretValue`),
  never any receiver secret — the split-secret topology (TM-IS-01 precedent).
  Spec scenario: the callback secret value never appears in any callback
  payload, control-API response, work record or log (`assert_no_secrets` on
  recorded payloads).
- **SSRF-shaped surface (flagged):** `callbackUrl` is admin-configurable and
  the simulator POSTs to it. Mitigation: the CPQ/NRM `url_guard` at
  config-write **and** at every send — https-only; IP literals and every
  resolved address in 127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16
  (IMDS), fc00::/7, ::1, fe80::/10 rejected; redirects not followed;
  resolution failure fails closed (config write → TMF 400, previous kept;
  send-time → delivery aborted + logged). Residual DNS TOCTOU bounded by the
  admin-only surface (TM-CPQ-01 residual).
- **Input validation:** every boundary validated with closed Pydantic v2
  models; vendor work requests rejected (400, named field) when the site ref
  or other required fields are missing and no work item is created; config
  writes validated before persist (invalid → 400, previous config in effect);
  scenario scripts and work-type definitions are validated **data**, never
  executable input.
- **Data classification:** all simulator state is synthetic demo data — no
  PII, no customer data. Idempotency keys and correlation ids are
  non-sensitive identifiers; the api-key and callback-hmac values are the only
  secrets and are never recorded. Redaction applies platform-wide.
- **Idempotency as a safety property:** accept writes the `IDEM#` record with
  the work item via conditional put; retries and concurrent duplicates resolve
  to the original result; callback delivery is guarded by a conditional state
  mark so redelivery and lane overlap are no-ops — the hub's correlation
  resolves each wait exactly once.

### NFRs

- **Latency (vendor API):** accept p95 ≤ 300 ms on the fast path (the
  `timeout` scenario's hold is the feature, bounded by `timeoutHoldMs ≤ 25 s`);
  status read p95 ≤ 200 ms (materialization is pure computation — no delivery
  lane in the path). Callback freshness: fast lane ~1 s after due; backstop ≤
  ~60 s + scan. Control API p95 ≤ 500 ms.
- **Showcase volumes:** dozens of work items per demo run (a three-site order
  plus amendments/retries); ≤ 10,000 work/history records retained (TTL 30
  days + reset); ≤ a few dozen work types and scenarios. Trivial for
  on-demand DynamoDB and standard SQS; no batching, caching or partitioning
  needed.
- **Availability:** no singletons, no always-on compute; Lambda, API Gateway,
  DynamoDB and SQS are multi-AZ. Callback delivery survives simulator
  restarts (state in DynamoDB, backstop rescans); a hub outage at delivery
  degrades to bounded attempts + recorded failure while polling still
  completes work — a failed target is the *scenario*, not an availability
  incident.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: 2 API Gateway HTTP APIs, 4 Lambdas (router +
  dispatcher per simulator), 2 DynamoDB on-demand tables, 2 standard SQS
  queues + DLQs, 2 EventBridge Scheduler `rate(1 minute)` rules (~43,000
  invocations/month each — inside Scheduler's 14M-free invocations/month),
  CloudWatch Logs, and 4 Secrets Manager secrets (~$1.60/month total — the
  accepted ADR-0003 category). `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** no VPC-bound service anywhere; SQS, HTTPS targets,
  Secrets Manager and Cognito are reached without a VPC.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per deployable unit (`CosmosSimulator`,
  `OsoSimulator`); shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs;
  `cdk-nag` clean; tagged `project=galaxy`, `env=dev`, `component=<stack>`;
  the two stacks are independent of each other and of the platform stacks at
  deploy time.
- **IAM:** service/execution roles only, least privilege per function
  (DynamoDB on the simulator's own table; SQS on its own callback queue +
  DLQ; `secretsmanager:GetSecretValue` scoped to the simulator's own secret
  paths; Cognito JWKS fetch; the dispatcher role additionally gets
  `secretsmanager:GetSecretValue` on the callback-hmac secret); no IAM users,
  no roles assigned to team members.

### For detailed design

The technical designer must answer:

1. **Contracts** (`contracts/openapi/simulators/cosmos.yaml`, `.../oso.yaml`):
   operations and paths per D2, vendor schemas (work resource, errors,
   cancellation), the control-API operations of D7 with `fields=` allow-lists,
   the security schemes (`apiKeyHeader` on the vendor surface, `cognitoBearer`
   on the control surface), and the TMF `Error` code/reason catalogue for the
   control API (401/403/400/404/409 cases). Redocly-lint clean.
2. **DynamoDB key schemas** for both state tables: PK/SK per item type (D9),
   the time-ordered GSI for the paginated record collection, the index the
   backstop scans for due-and-undelivered callbacks (typed `callbackDueAt` /
   delivery-state attributes — DynamoDB, no jsonb constraint), TTL
   attributes, and the conditional-write guards (IDEM put, delivery mark).
3. **Scenario engine specifics:** the exact seeded-RNG derivations per
   scenario (partial-failure site rule, failureRate overlay key, processing
   latency), the `FAILSEEN#` lifecycle and TTL, the timeout-hold bounds, and
   how each scenario records its **seeded expectation** so the "seeded replay
   is deterministic" scenario is assertable on recorded fields.
4. **Vendor profile + shared core layout:** how paths, resource names and
   status vocabularies parameterize `fulfillment-core`; the uv workspace
   layout and the `GalaxyPythonFunction` bundling verification (or the
   vendoring fallback from Risks); the parity test that keeps the two shells
   honest.
5. **Callback delivery mechanics (ADR-0021):** queue/DLQ config
   (`maxReceiveCount` 5), the delayed-message shape, the conditional delivery
   mark and attempt bounds, fast-lane/backstop dedupe, the Scheduler rule
   construct (function ARN directly — m-0330 pattern), and the signing code
   path reusing the delivered canonical string.
6. **Outcome planning:** the transition-plan computation at accept (planned
   times per work-type progression), the read-path materialization function,
   and clock-skew considerations (a status read and a delivery must agree).
7. **Seed mechanism:** the CFN Provider onEvent get-or-create for config /
   work types / scenarios (m-0120 precedent) and the reset semantics (delete
   run items, restore seeded state).
8. **Control-API config semantics:** merge vs replace for `PUT /config`
   (NRM merge precedent — a scenario switch never resets `callbackUrl`), the
   atomic partial-update expressions, and the validation bounds for every
   config field.
9. **CDK wiring:** the two stacks' constructs and env vars, the secret
   creations (own api-key + hub-managed-namespace callback-hmac), and IAM per
   function (AWS fit list); deploy order note (no hard dependency on
   IntegrationHub).
10. **Test hooks:** determinism replay test (reset → run → reset → run, assert
    recorded pattern identity), idempotency/concurrency tests (two concurrent
    same-key accepts → one work item), callback-signing test against the
    delivered hub receiver's canonical string, the contract test plan
    (Schemathesis against both YAMLs), and the smoke plan from the Migration
    Plan.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the ten question
groups the HLD listed under "For detailed design", resolves the HLD's Open
Questions where they are contract-stage details, and is the buildable source
for `tasks.md`. Contracts: `contracts/openapi/simulators/cosmos.yaml` and
`contracts/openapi/simulators/oso.yaml` — linted clean with the Redocly CLI.
No AsyncAPI contract: the simulators emit no events (HLD D10).)*