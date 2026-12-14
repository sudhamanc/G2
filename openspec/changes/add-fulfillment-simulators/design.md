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

**Scope notes.** No DSQL and no durable functions in this change: the
simulators are plain-Lambda targets whose run state is ephemeral
simulator-owned DynamoDB (ADR-0008 decision 2; HLD D9 — "No DSQL"), and the
platform-side durable machinery (plan-item `wait_for_callback`, polling
fallback, saga compensation, PONR, jeopardy, the 1-year rollover) is the
delivered `orchestration` component this change feeds — nothing on the
platform side changes. The `galaxy-dsql`, `galaxy-durable-functions`,
`galaxy-adk-agents` and `galaxy-ui` skills therefore do not apply to this
change; `galaxy-tmf-apis` (control surfaces) and `galaxy-integration-hub`
(callback/correlation contract) do.

**ADR numbering note.** The callback-delivery ADR is referenced here as
**ADR-0021 (fulfillment-simulator-callback-delivery)**. Its file number
collides with two parallel-wave ADRs also numbered 0021 (tracked in this
change's factory log — renumber at cleanup; references stay stable because
every reference in this change names the slug, not the number).

### 1. Contracts

**Files (both lint-clean with `npx --yes @redocly/cli lint`, OpenAPI 3.1.0,
version 1.0.0):**

- `contracts/openapi/simulators/cosmos.yaml` — Galaxy Cosmos Simulator API.
- `contracts/openapi/simulators/oso.yaml` — Galaxy OSO Simulator API (the
  same engine in the OSO vendor voice: `provisioningJobs`,
  `/_sim/oso`, `pj-` ids, the OSO status vocabulary and work types).

Each contract covers **both surfaces** of its simulator (vendor data API +
control API), so a live Cosmos/OSO with the same description could replace
the simulator with no code change (spec: "Deployed work API matches the
published description") and the files double as the future MCP tool schemas
(HLD › Agents and MCP seam).

**Operations (13 per contract; operation ids are system-prefixed so the two
contracts never collide in a generated client):**

| # | Operation | Id | Notes |
|---|---|---|---|
| 1 | `POST /v1/workOrders` (OSO: `/v1/provisioningJobs`) | `acceptSimWorkOrder` / `acceptSimProvisioningJob` | Accept; `Idempotency-Key` **required**; 201 work resource / 400 / 401 / 503 |
| 2 | `GET /v1/workOrders` | `listSimWorkOrders` | Filters `orderItemRef`, `siteRef`, `status`, `workType` (exact, ANDed; `status` = materialized); `offset`/`limit` + `X-Total-Count`/`X-Result-Count`; newest-first |
| 3 | `GET /v1/workOrders/{id}` | `getSimWorkOrder` | The hub's **poll status operation** — the only path where the hub substitutes `{id}`; 200 / 401 / 404 / 503 |
| 4 | `POST /v1/workOrderCancellations` | `cancelSimWorkOrder` | Work ref **in the body on a fixed path** (NRM D5 verbatim-path rule); `Idempotency-Key` required; 200 cancelled work / 400 / 401 / 404 / 409 / 503 |
| 5 | `GET /_sim/<sys>/config` | `getSimCosmosConfig` / `getSimOsoConfig` | `fields=` allow-list (all config fields) |
| 6 | `PUT /_sim/<sys>/config` | `putSimCosmosConfig` / `putSimOsoConfig` | Merge semantics, closed body, all-or-nothing validation (§8) |
| 7 | `GET /_sim/<sys>/scenarios` | `listSimCosmosScenarios` / `listSimOsoScenarios` | The six-scenario catalog |
| 8 | `GET /_sim/<sys>/workTypes` | `listSimCosmosWorkTypes` / `listSimOsoWorkTypes` | Seeded work-type catalog (mapping-authoring aid); totals headers |
| 9 | `GET /_sim/<sys>/workTypes/{name}` | `getSimCosmosWorkType` / `getSimOsoWorkType` | 404 on unknown name |
| 10 | `POST /_sim/<sys>/seed` | `seedSimCosmos` / `seedSimOso` | Idempotent get-or-create (§7) |
| 11 | `POST /_sim/<sys>/reset` | `resetSimCosmos` / `resetSimOso` | Clears run state; **preserves `callbackUrl`** (NRM precedent) |
| 12 | `GET /_sim/<sys>/workRecords` | `listSimCosmosWorkRecords` / `listSimOsoWorkRecords` | Filters `kind`, `status`, `orderItemRef`, `siteRef`, `scenario`; `offset`/`limit` + totals; `fields=` allow-list; newest-first |
| 13 | `GET /_sim/<sys>/workRecords/{id}` | `getSimCosmosWorkRecord` / `getSimOsoWorkRecord` | Live materialized status for in-flight work (§6); 404 on unknown |

**Security schemes.** `cognitoBearer` (http bearer JWT — the standard scheme
every Galaxy contract references) protects the **control API only**:
handler-side Cognito JWT + the delivered `admin` role (no new role, no new
Cedar policy). `apiKeyHeader` (`X-Api-Key`) protects the **vendor data API
only**; the key value lives only in Secrets Manager (§15/§16).

**Headers.** Every operation declares the optional `X-Correlation-Id`
request header (the hub forwards it on invokes; invalid values are
substituted, never echoed) and every response carries the `X-Correlation-Id`
echo header. Paginated collections carry `X-Total-Count` / `X-Result-Count`
(TMF630). Commands carry `Idempotency-Key` (required): duplicates return the
**original** result; **failed** commands do not consume the key; a key reused
for a different operation (accept vs cancellation) is a vendor `400`.

**Error catalogues.**

- *Vendor (data API)* — `{error: {code, reason}}`, deliberately not TMF:
  `INVALID_REQUEST` (400 — names the offending field; no work created),
  `UNAUTHORIZED` (401), `NOT_FOUND` (404), `STATE_CONFLICT` (409 —
  cancelling settled work; outcome unchanged), `TEMPORARILY_UNAVAILABLE`
  (503 — **retryable**: fail-first first sighting, failure-rate overlay),
  `FULFILLMENT_FAILED` (Cosmos) / `PROVISIONING_FAILED` (OSO) — the
  in-flight failure carried **on the work resource** (`error`), never as an
  API rejection.
- *Control API* — the TMF `Error` schema: `400 InvalidInput` (invalid
  config — previous kept; unknown `fields`/filter attribute; unknown key in
  the closed body; cross-operation key reuse), `401 Unauthorized`,
  `403 Forbidden` (authenticated, not admin), `404 NotFound` (unknown
  record/work type), `500 InternalError`. **409 is deliberately unused on
  the control plane** — state conflicts live on the vendor surface only.

**Registry-operation hints published in the contract text** (for change 9's
mappings): the callback body is the **vendor work resource verbatim** (the
status-endpoint shape — NRM D5a(3)); the external ref is extracted at
`externalRefPath` `$.workOrderId` (Cosmos) / `$.provisioningJobId` (OSO)
against the payload root; the poll status path is `/v1/workOrders/{id}` /
`/v1/provisioningJobs/{id}` (the hub substitutes `{id}`); the accept and
cancellation invoke paths are used **verbatim** by the hub.

**`fields=` allow-lists** (control reads): config — all config fields;
workRecords — `id`, `kind`, `workRef`, `workType`, `orderItemRef`,
`siteRef`, `scenario`, `status`, `idempotencyKey`, `callbackDelivery`,
`createdAt`, `updatedAt`; workTypes/scenarios — their listed fields. An
unknown attribute is a TMF `400`; resource identity (`id`/`name`) is always
present (the TEST-CPQ-1 lesson: `fields=` must never drop required identity
fields).

**Versioning.** 1.0.0. Evolution is additive within 1.x (new optional
fields, new seeded work types reuse the status vocabulary); a new status
*vocabulary name*, a new path or a removed field is a major revision (the
contract is the live-system replacement promise — spec scenarios). The
simulators and the published description ship from the same commit, so the
deployed API cannot drift from it.

### 2. Data model — DynamoDB single table per simulator

**Tables** (HLD D9; ADR-0008 decision 2): `cosmos-simulator-state` and
`oso-simulator-state` — one simulator-owned table each. On-demand billing,
PK `pk` / SK `sk` (both STRING), TTL attribute `ttl`,
`RemovalPolicy.DESTROY`, PITR off in dev (DDB3 acknowledgment — ephemeral
run state, the NRM/inventory-simulator precedent). **No DSQL**: the state is
ephemeral, single-reader, resettable and read by no other component (HLD D9);
no outbox, no events, no shared platform table. No `CREATE INDEX`/DSQL rules
apply (no DSQL in this change).

**Item types** (single-table; the HLD's `CONFIG#`/`WORKTYPE#`/`SCENARIO#`/
`WORK#`/`WORKIDX#`/`RECORD#`/`IDEM#`/`FAILSEEN#` families, keyed
concretely):

| Item | pk | sk | Key attributes | TTL |
|---|---|---|---|---|
| Config | `CONFIG` | `global` | `scenario`, `seed`, `latencyMs`, `failureRate`, `callbackDelayMs`, `callbackUrl` (absent = null), `timeoutHoldMs`, `workCounter`, `callCounter` | none |
| Work type (seeded) | `WORKTYPE` | `<name>` | `kind`, `serviceCategory`, `statusProgression[]`, `stepDurationsMs[]` (per-transition offsets from `acceptedAt`), `description` | none |
| Scenario (seeded) | `SCENARIO` | `<name>` | `description`, scenario parameters (`partialFailureThreshold` 0.5, rejection error `code`/`reason`, `failAfterOffsetMs` 2000, …) | none |
| Work | `WORK#<workId>` | `WORK` | `workType`, `orderItemRef`, `siteRef`, `relatedWorkRef`, `parameters`, `correlationId`, `idempotencyKey`, `acceptedAt` (epoch ms), `outcomePlan` (transitions `[{status, plannedAtMs}]`, `finalOutcome`, `outcomeError`, `terminalAtMs`, `callbackDueAtMs`), `cancelledAt` (absent unless cancelled), `callbackState` (`scheduled`/`delivered`/`failed`/`suppressed`), `callbackAttempts`, `callbackLastOutcome`, `callbackLastAttemptAt`, `callbackDeliveredAt`, GSI2 keys (§below) | `acceptedAt` + 30 d |
| Work index | `WORKIDX#<orderItemRef>` | `<workId>` | `workId`, `workType`, `acceptedAt` — the per-order-item directory (termination/amend resolution by `orderItemRef`, listing by `orderItemRef`) | mirrors the work's TTL |
| Work record | `RECORD#<recordId>` | `RECORD` | `kind` (`activate`/`terminate`/`amend`/`cancel`), `workRef` (null on rejections), `workType`, `orderItemRef`, `siteRef`, `scenario` (at the call), `status` (at last write), `idempotencyKey`, `callbackDelivery` (`state`, `attempts`, `lastOutcome`, `lastAttemptAt`, `deliveredAt`), `recordSort` (GSI1 key), GSI1 keys | `createdAt` + 30 d |
| Idempotency | `IDEM#<key>` | `IDEM` | `operation` (`accept`/`cancel`), `workId` (accept) or `workOrderId` (cancel), `responseStatus`, `responseBody` (the exact original response), `createdAt` | `createdAt` + 30 d |
| Fail-first sighting | `FAILSEEN#<key>` | `SEEN` | `scenario`, `firstSeenAt` | `firstSeenAt` + 30 d |

Record ids: accepted work → `recordId = workId`; cancellation →
`<workOrderId>#cancel` (NRM `<chargeId>#stop` precedent); a call rejected
before a work item was created → `rej-` + 12 hex of
`sha256(seed|scenario|idempotencyKey|callCounter)` (deterministic — replays
record the same rejection pattern).

**GSIs** (both projection `ALL`-lite: only the needed attributes are
projected — in practice key + the few filter fields):

- **GSI1 `records-by-time`** — `GSI1PK = "RECORDS"` (constant),
  `GSI1SK = <13-digit epoch ms, zero-padded>#<recordId>` (time-ordered,
  unique). Serves the paginated `workRecords` collection newest-first
  (Query, `ScanIndexForward=false`); filters (`kind`/`status`/`orderItemRef`/
  `siteRef`/`scenario`) are FilterExpressions on the query;
  `X-Total-Count` = the filtered match count (full match scan — demo scale,
  NFR ≤ 10 000 records). The record read-model **is** the simulator's own
  history (HLD › Data ownership: no platform projections).
- **GSI2 `callbacks-due`** — on work items with a scheduled callback:
  `GSI2PK = "CALLBACKS"` (constant), `GSI2SK = <13-digit epoch ms of
  callbackDueAt, zero-padded>` (lexicographic = numeric at fixed width).
  Membership is the pending-delivery state: the keys are written at accept
  and **removed by the delivery mark** when `callbackState` leaves
  `scheduled` (delivered/failed/suppressed), so the backstop scan is
  `Query GSI2PK="CALLBACKS" AND GSI2SK < <now epoch ms padded>` — exactly
  "due and undelivered", of ANY delay size (ADR-0021 backstop lane).

**TTL**: work, record, index, idempotency and sighting items carry
`ttl = createdAt + 30 days` (NFR: ≤ 10 000 records retained; TTL + reset
bounds the table); config/work types/scenarios never expire.

**Conditional-write guards** (DynamoDB's concurrency control — there is no
DSQL OCC in this change; conditional writes are linearizable per item):

1. **Accept transaction** — `TransactWriteItems` (≤ 5 items, well under the
   100-item/4 MB limits): `IDEM#<key>` with
   `ConditionExpression = attribute_not_exists(pk)` **plus** the `WORK#`,
   `RECORD#`, `WORKIDX#` writes and the `CONFIG` counter increment. One
   winner per key by construction; a losing concurrent same-key accept gets
   `ConditionalCheckFailedException`, re-reads `IDEM#` and replays the
   stored original response (D4). The transaction commits **before** the
   `timeout` scenario's hold — a same-key retry that lands mid-hold already
   sees the idempotency record (HLD Flow 3).
2. **Delivery mark** — `UpdateItem` on the work with
   `ConditionExpression = callbackState = :scheduled` sets the terminal
   delivery state, removes the GSI2 keys and updates the record. Fast-lane
   and backstop overlap: both may POST before either marks (the hub
   receiver's delivered idempotency makes a duplicate POST a no-op —
   `200 duplicate`); exactly one mark wins; the loser re-reads and no-ops.
   The hub's `systemId#externalRef` correlation resolves the durable wait
   **exactly once** (delivered behavior; `ADOPT_AUDIT` closes the
   early/late race both directions).
3. **Attempt increment** — `UpdateItem` with the same `callbackState =
   :scheduled` condition, `attempts = attempts + 1` (bounded at
   `SIM_MAX_DELIVERY_ATTEMPTS` = 5).
4. **Cancellation** — `UpdateItem` with
   `ConditionExpression = attribute_not_exists(cancelledAt)` sets
   `cancelledAt`, moves `callbackState` to `suppressed` (removing the GSI2
   keys — the delayed fast-lane message, if any, surfaces later and no-ops)
   and writes the `#cancel` record. The handler materializes first: a
   settled work is a `409` **before** any write. A lost concurrent-cancel
   race re-reads → the work is `cancelled` → `409 STATE_CONFLICT` (NRM
   already-stopped precedent).

**OCC hot spots**: none in the DSQL sense. The only contention points are
`CONFIG#global` (counter increments inside the accept transaction —
serializable per item; at demo volumes, dozens of accepts, no concern) and
the work item during delivery overlap (guarded by 2 and 3). Keep transactions
small (≤ 5 items) and short, per the platform habit — no long transactions
anywhere.

### 3. Scenario engine — exact deterministic rules

**Seeded derivations (the only randomness; pure functions of persisted
inputs — replay-safe).** One primitive, used everywhere:

```
frac(*parts) = int(sha256("|".join(str(p) for p in parts)).hexdigest()[:16], 16) / 16**16
```

(deterministic across processes and runs; no `random` module anywhere; all
UUIDs/times/IO stay in the request handlers — the simulators are plain
Lambdas, so the durable-replay rules don't bind, but determinism does.)

**The six scenario scripts** (D6; names pinned by the spec):

1. **`happy-path`** — accept computes the work type's full progression with
   `plannedAt = acceptedAt + stepDurationsMs[i]` (fixed seeded data in the
   `WORKTYPE#` item — no jitter needed; determinism by construction);
   `finalOutcome = completed`; `callbackDueAt = terminalAt +
   callbackDelayMs` (default 500 ms). Callback delivered via the two lanes
   (§5).
2. **`partial-failure`** — per-site outcome:
   `frac(seed, scenario, "partial", siteRef) < partialFailureThreshold`
   (0.5, a `SCENARIO#` parameter) ⇒ the site's work fails. The key is
   **site-keyed, not arrival-ordered** — a fan-out replays with the same
   per-site pattern regardless of interleaving (D6). A failed site's plan:
   the progression up to the last intermediate status, then `failed` at
   `lastIntermediateAt + failAfterOffsetMs` (2000) with
   `outcomeError = {code: FULFILLMENT_FAILED (Cosmos) / PROVISIONING_FAILED
   (OSO), reason: "site <siteRef> fulfillment failed — seeded partial
   failure"}` and a signed **failure** callback. The seeded expectation is
   **recorded at accept** on the plan (`finalOutcome`) and the record —
   the determinism assertion compares recorded fields, never elapsed time
   (CPQ §3.2 precedent). **Pinned demo expectation** (seed `demo-seed-1`,
   threshold 0.5, computed from the derivation above): `site-a` 0.9856 ⇒
   completed, `site-b` 0.8288 ⇒ completed, `site-c` 0.0371 ⇒ **failed** —
   a deterministic mixed fan-out for the three demo sites; the determinism
   test pins exactly this mix.
3. **`timeout`** — the accept invocation runs the transaction **first**
   (work + `IDEM#` persisted — D4), **then** holds the response
   `timeoutHoldMs` (default 20 000 ms, bounded ≤ 25 000 — the API Gateway
   HTTP API's 29 s integration limit minus margin). The hub's read timeout
   (default `readMs` 15 000) fires first and classifies retryable; the
   same-key retry hits `IDEM#` and returns the original immediately (**no
   hold on the replay path** — holds apply to new accepts only). History
   survives the gateway 504 because the write preceded the hold (HLD Risk).
4. **`late-callback`** — the happy-path plan; the difference is the
   operator-configured `callbackDelayMs` **beyond the platform's callback
   wait** (unbounded — ADR-0021). When
   `callbackDueAt - now ≤ 900 s` the fast lane enqueues; beyond that only
   the backstop lane covers it (eventual delivery). The work completes via
   polling in the meantime (§6); the late callback arrives and the hub's
   receiver stores/no-ops it (delivered behavior) — no second completion.
5. **`rejection-after-accept`** — **every** accepted work fails in flight:
   the progression runs to the last intermediate status, then `failed` at
   `lastIntermediateAt + failAfterOffsetMs` (2000) with
   `outcomeError = {code: FULFILLMENT_FAILED / PROVISIONING_FAILED,
   reason: "work <workId> failed in flight — seeded rejection-after-accept
   scenario"}` and a signed failure callback carrying the work resource
   (error included). This is the deliberate failure Act 3 recovers from with
   pre-PONR saga compensation and fallout; a compensation `cancelWork` call
   against an already-failed work is a vendor `409` (settled) — the
   compensation step records that and moves on (delivered orchestration
   behavior owns the compensation semantics).
6. **`fail-first-succeeds-on-retry`** — D4's `FAILSEEN#` rule, no RNG:
   first request for key K (no `IDEM#` hit, no `FAILSEEN#K`) ⇒ put
   `FAILSEEN#K` and answer **503 `TEMPORARILY_UNAVAILABLE`** (retryable per
   the hub's classification; the key is **not** consumed — no `IDEM#`
   write). The same-key retry sees the sighting, skips the gate, and is
   accepted; the work completes normally.

**The `failureRate` overlay (all scenarios — D6).** An overlay on **call
outcomes**, not an in-flight behavior change (it never alters
`rejection-after-accept`'s deterministic failure):
`frac(seed, scenario, "failrate", callCounter) * 100 < failureRate` ⇒ the
call is rejected with **503 `TEMPORARILY_UNAVAILABLE`** — retryable, key not
consumed, a `rejected` record written. The draw keys on the **call counter**
(incremented per data-plane call after auth, inside the CONFIG item), not on
the idempotency key — so a rejected call never poisons its key: the
platform's same-key retry re-draws at the next counter value and proceeds.
Sequential replays produce identical draws (pinned example at seed
`demo-seed-1`, rate 50: counters 1–6 ⇒ reject, pass, reject, pass, pass,
reject). Config override wins over scenario defaults (CPQ precedent); the
overlay does not fire inside the `timeout` hold path (the hold is the
feature there).

**Accept gate order** (pinned — tasks must keep it):

1. `X-Api-Key` verify → vendor `401` (no record, no state).
2. Parse + closed-schema validation → vendor `400` naming the field, **no
   work item created** (spec scenario); a `rejected` record is written.
3. `workType` lookup in `WORKTYPE#` → unknown: vendor `400` naming
   `workType`. `relatedWorkRef` (when present) must resolve (same
   `orderItemRef` via `WORKIDX#`, or an existing work) → unknown: vendor
   `400` naming `relatedWorkRef`. Terminate/amend referencing an order item
   with no prior work are still **accepted** (PONR/validity is orchestration
   behavior — proposal Out of scope).
4. Increment `callCounter`; evaluate the `failureRate` overlay → 503 (step
   8's record).
5. Scenario gate: `fail-first-succeeds-on-retry` ⇒ `FAILSEEN#` rule above.
6. Compute the deterministic outcome plan (§6) under the **current** config
   (scenario/seed/delay captured at accept).
7. `TransactWriteItems` (§2 guard 1) — work, record, index, idempotency,
   counter.
8. Fast-lane enqueue when `0 < callbackDueAt - now ≤ 900 s` (§5); enqueue
   failure is absorbed (the backstop is the guarantee).
9. `timeout` scenario ⇒ hold `timeoutHoldMs`; then answer **201** with the
   original work (or the `IDEM#` replay of it).

**Mid-run switches.** A scenario/seed/config switch applies to **subsequent
accepts**; in-flight works keep their persisted plans (accepted under the
old config) — this is what makes the demo's mid-run switch honest ("the
operator switches OSO live to `late-callback`": the next items carry the new
delay). `callbackUrl` is the exception — read at **delivery** time, so a
repoint applies to every undelivered callback (§5).

### 4. Vendor profile and the shared fulfillment-core library

**Placement decision (resolves HLD Open Question 4): the shared library
ships as `packages/fulfillment-core`** — a uv workspace member (add
`"packages/fulfillment-core"` to the root `pyproject.toml`
`[tool.uv.workspace] members`), package `galaxy-fulfillment-core`, import
name `fulfillment_core`. The HLD named it `simulators/fulfillment-core` but
explicitly delegated the placement ("a build-layout choice for the
LLD/devops; the architecture is unchanged either way"), and the delivered
build decides it: `GalaxyPythonFunction`'s host bundler copies **only**
workspace library sources under `packages/*/src` into the Lambda asset
(`UvLocalBundling` step 5 → `findWorkspaceLibrarySrcs`, verified in
`infra/lib/constructs/galaxy-python-function.ts`), and step 2b drops the
editable path-dependency lines `uv export` emits. A `simulators/`
placement would therefore require either modifying the delivered construct
(a non-additive change to delivered infra — the migration plan promises
additive-only) or the vendoring fallback. `packages/` is the established
home of shared Python libraries (`py-common`, `fulfillment-dsl`). Both
simulator `pyproject.toml`s declare
`galaxy-fulfillment-core = { path = "../../packages/fulfillment-core" }`.

**Module layout** (`packages/fulfillment-core/src/fulfillment_core/`):

| Module | Responsibility |
|---|---|
| `profile.py` | The `VendorProfile` dataclass — everything that differs between the two voices (below) |
| `models.py` | Closed Pydantic v2 boundary models: request/response bodies, work resource, records, config, vendor + TMF errors (generated from / pinned to the contracts) |
| `store.py` | DynamoDB single-table access: item builders (PK/SK per §2), GSI1/GSI2 queries, the accept transaction, conditional guards, reset deletes |
| `accept.py` | The accept pipeline in the §3 gate order (auth check is the router's; everything from validation to 201) |
| `plan.py` | Outcome-plan computation at accept (transitions, `finalOutcome`, `outcomeError`, `terminalAt`, `callbackDueAt`) |
| `materialize.py` | The pure status materialization function (§6) — the single implementation the status read, the listing, the delivery and the record read all call |
| `scenario.py` | The six scenario scripts + the gate resolution (§3) |
| `rng.py` | The `frac(*parts)` sha256 derivation (§3) — the only randomness |
| `callback.py` | Delivery: config-live `callbackUrl`, send-time url_guard, body assembly, signing, conditional mark, attempt bounds, suppression |
| `signing.py` | The HMAC canonical string — `X-Galaxy-Signature` = HMAC-SHA256 over `"<epochSeconds>.<rawBody>"` (the delivered NRM `sign_callback` convention; the hub receiver parses the timestamp as an **integer epoch** — m-1074 lesson) |
| `dispatch.py` | The dispatcher's two entry shapes: SQS batch events (`{workId}` messages) and the Scheduler backstop scan (empty payload) — one idempotent delivery path |
| `config.py` | Config validation bounds (§8), merge update, URL guard at write time |
| `history.py` | Record writes/updates, paginated collection, `fields=` projection |
| `url_guard.py` | The delivered CPQ/NRM `url_guard` pattern (https-only; private/loopback/link-local/metadata/ULA rejected; DNS fail-closed; no redirects) — one shared copy |
| `router.py` | `build_router(profile)` — the API-Gateway proxy handler: vendor routes + `/_sim/<sys>` control routes with the handler-side Cognito JWT + `admin` gate |
| `errors.py` | Vendor/TMF error mapping (§17) |

**The `VendorProfile` parameterization** (the only per-simulator code):
`system_id` (`cosmos`/`oso` — assumed registry ids, §18); resource names
(`workOrder`/`provisioningJob`), collection keys (`workOrders`/
`provisioningJobs`); paths (accept/list/status/cancel + the `/_sim/cosmos`
vs `/_sim/oso` control base); the status vocabulary (Cosmos: `pending,
received, scheduled, in-progress, completed, failed, cancelled`; OSO:
`pending, accepted, designed, in-progress, completed, failed, cancelled`);
id prefixes (`wo-`/`pj-`); the in-flight failure error code
(`FULFILLMENT_FAILED`/`PROVISIONING_FAILED`); the seeded work-type catalog
(Cosmos 6 / OSO 9 — §7); env/secret naming (identical env var **names**,
per-stack values). The profile is validated at import: every work-type
progression starts `pending`, ends terminal, and stays inside the
vocabulary.

**The shells** (`simulators/cosmos`, `simulators/oso` — thin, identical in
shape):

```
simulators/<sys>/
  pyproject.toml            # deps: galaxy-common, galaxy-fulfillment-core (path), powertools, pydantic
  src/<sys>_simulator/
    __init__.py
    profile.py              # <SYS>_PROFILE — the VendorProfile instance
    seed.py                 # seeded work types + scenario params + default config (demo data)
    router.py               # handler = build_router(<SYS>_PROFILE).handler
    dispatcher.py           # handler = dispatch.build_dispatcher(<SYS>_PROFILE).handler
    seed_function.py        # CFN Provider onEvent entry (get-or-create seed — §7)
  tests/                    # shell tests + the shared conformance suite instance
```

**Parity tests** (HLD D1 risk guard):

1. **Behavioral parity** — a conformance suite lives in
   `packages/fulfillment-core/tests/conformance.py` (`run_conformance(profile)`
   — the same ~40 behavioral tests: accept/idempotency/concurrency, the six
   scenarios, materialization, cancel matrix, config guards, delivery marks,
   history). Each shell's pytest imports and runs it with its own profile —
   one suite, two voices; a shell that diverges fails.
2. **Bundling parity** — an infra jest test asserts
   `findWorkspaceLibrarySrcs('simulators/cosmos')` and
   `findWorkspaceLibrarySrcs('simulators/oso')` both include
   `packages/fulfillment-core/src`; plus a tagged (non-default) pytest that
   runs `UvLocalBundling.tryBundle` for both entries and asserts
   `fulfillment_core/` is present in the asset output.
3. **Fallback** (HLD Risk): if bundling fights back, vendor the core into
   each shell at build time from the one source with a drift-check script —
   architecture unchanged, no construct change.

### 5. Callback delivery — ADR-0021 two lanes, confirmed

**The LLD confirms the ADR-0021 delayed-due-time two-lane pattern as
designed** (board m-1502/m-1503 flagged it for challenge; this section is
the in-thread resolution). Verification performed: SQS `DelaySeconds` valid
range is **0–900 s (15 minutes)** against current AWS SDK documentation —
the fast-lane ceiling is the service limit, not an arbitrary choice; the
Scheduler rate-rule construct matches the delivered event-hub sweeper
precedent (`scheduler.Schedule` + `LambdaInvoke` target + the documented
`SchedulerRoleForTarget` IAM5 acknowledgment). The pattern is buildable as
specified; no change to the ADR's decision is required.

**Mechanics (per simulator, one dispatcher function, two triggers, one
delivery path):**

1. **At accept** the plan carries `callbackDueAt = terminalAt +
   callbackDelayMs` (§6). If `0 < callbackDueAt - now ≤ 900 s`, the accept
   invocation sends `{workId}` to the simulator's callback-lane SQS queue
   with `DelaySeconds = ceil((callbackDueAt - now) / 1000)` (fast lane —
   ~second precision at demo cost). Beyond 900 s: no message — the backstop
   owns it. An enqueue failure is absorbed (logged + metric): the backstop
   is the authoritative guarantee, the fast lane is pacing.
2. **Backstop lane** — an EventBridge Scheduler rule `rate(1 minute)`
   invokes the dispatcher (empty payload) → scan mode: `Query GSI2
   GSI2PK="CALLBACKS" AND GSI2SK < now` (§2) — every due-and-undelivered
   work of ANY delay size, including enqueue losses and redelivery
   exhaustion. Demo scale bounds the scan (≤ a few dozen pending); process
   all matches per tick.
3. **Delivery path** (identical for both lanes):
   - read the work; `callbackState != scheduled` → no-op (already settled —
     the dedupe guard);
   - read the **current config**: `callbackUrl` null → mark
     `suppressed` (recorded on the work record; the work still completes via
     polling; a later repoint does not resurrect suppressed callbacks —
     works accepted while unset are the fail-safe default's consequence);
   - **url_guard at send time** (fail closed — the delivered TM-IS-03
     pattern: guard failure aborts the send, is logged, and leaves the work
     `scheduled` for the next tick);
   - **materialize** the status (at due time `now ≥ terminalAt` is
     guaranteed — `callbackDueAt ≥ terminalAt` because `callbackDelayMs ≥ 0`,
     §6) and build the body = the **vendor work resource verbatim**
     (`workOrderId`/`provisioningJobId` at the root — the hub's
     `externalRefPath`; `correlationId` echoed; `error` present on failures
     — the hub's `responseMapping` validates the same shape the status
     endpoint returns, NRM D5a(3));
   - **sign**: `X-Galaxy-Signature` = HMAC-SHA256 over
     `"<X-Galaxy-Timestamp>.<raw body>"`, `X-Galaxy-Timestamp` = **Unix
     epoch seconds** (decimal string — the hub receiver parses `int()`; an
     ISO value fails and is rejected 401 — m-1074 lesson), secret = the
     registry entry's callback-hmac from the hub-managed namespace, read at
     delivery time, never logged/cached/returned; headers also
     `Content-Type: application/json` + `X-Correlation-Id` echo;
   - **POST** (no redirects — 3xx surfaces as an error; 10 s timeout) and
     classify: **2xx** → conditional mark `delivered` (+ record
     `deliveredAt`); **4xx** (400/401/404 — bad payload, signature mismatch,
     unregistered system) → permanent, conditional mark `failed` with
     `lastOutcome` (retrying cannot help); **5xx/timeout/network** →
     conditional `attempts + 1`, state stays `scheduled` → the next backstop
     tick (≤ ~60 s granularity) retries; after 5 attempts → `failed`.
4. **Idempotency and overlap** — the conditional mark (§2 guard 2) is the
   single writer of the terminal delivery state; fast-lane/backstop overlap
   may POST twice before either marks — the hub receiver's delivered
   idempotency makes the duplicate a `200 no-op` (unknown/late refs: `202`
   stored), and the hub's `systemId#externalRef` correlation resolves the
   durable wait **exactly once**. A cancelled work's callback is
   **suppressed** at cancellation (§2 guard 4): the state moves to
   `suppressed`, the GSI2 keys go, and any delayed message surfaces into a
   no-op.
5. **Queue + DLQ** — standard SQS queue per simulator
   (`cosmos-simulator-callbacks` / `oso-simulator-callbacks`; **not FIFO** —
   delivery needs no ordering, the conditional mark dedupes), DLQ with
   `maxReceiveCount` 5 (AGENTS.md §2.4), SSL-only deny policy (the
   event-hub SQS4 pattern). The dispatcher **never raises on delivery
   failure** (it records), so redelivery to the DLQ happens only on genuine
   bugs — the DLQ is a defect channel, not a retry channel (retry ownership
   stays single-layered: the backstop lane retries delivery, §2.4 "never
   retry in two layers at once").
6. **What the lanes do NOT own** — correctness. Status/poll reads are pure
   functions of the persisted plan (§6), so polling completes work when the
   callback is late or lost; a hub outage at delivery degrades to recorded
   failure (`failed` + `lastOutcome` on the record) while the work still
   completes. A failed target is the scenario, not an availability incident
   (HLD NFRs).

**Backstop-only fallback** (the ADR's named LLD fallback): stays available
if the fast lane's bundling/complexity proves unacceptable — the spec is
satisfied without it (eventual delivery, arbitrary delays) at the cost of
up-to-60 s happy-path callback latency. Not needed: the bundling question
is settled (§4) and the fast lane is ~30 lines of `SendMessage`.

### 6. Outcome planning and status materialization

**Plan computation (at accept, before the transaction — HLD D3).** The
plan is a pure function of `(seed, scenario, work identity, config at
accept, WORKTYPE data)` and is persisted **once** on the `WORK#` item:

```
transitions   = [{status: progression[i], plannedAtMs: acceptedAt + stepDurationsMs[i]}
                 for i in 0..n-1]            # fixed seeded data — no jitter needed
terminalAtMs  = plannedAt of the terminal transition (completion time)
finalOutcome  = per the scenario rule (§3): completed | failed
outcomeError  = {code, reason} when finalOutcome == failed (seeded/vendor)
callbackDueAtMs = terminalAtMs + callbackDelayMs   # config at accept; ≥ terminalAtMs always
```

Under `rejection-after-accept`/failed `partial-failure` sites the terminal
transition is the failure (`failed` at `lastIntermediateAt +
failAfterOffsetMs`); the progression up to that point is unchanged.

**Materialization (read path — the single implementation in
`materialize.py`):**

```
def materialize(work, now_ms) -> str:
    if work.cancelledAt:            return "cancelled"      # cancellation wins, any time pre-terminal
    if now_ms >= plan.terminalAtMs: return plan.finalOutcome  # completed | failed
    current = "pending"
    for t in plan.transitions:      # ordered, terminal excluded from this loop
        if now_ms >= t.plannedAtMs: current = t.status
    return current
```

Properties the spec demands, by construction: **plausible transitions
only** (the last reached state of an ordered progression — a state is never
skipped); **completed work remains retrievable** (the plan persists; TTL 30
d + reset is the only eviction); **polling completes work whose callback
was late** (poll reads this function — no delivery machinery in the path).

**Callers of materialization** (one function, four readers — they always
agree): the status endpoint; the listing endpoint's `status` filter and
response (materialize per item, then filter/paginate — demo scale); the
dispatcher (materialize the terminal status at delivery time); the record
read (live status for in-flight work; the record's stored `status` is
refreshed at terminal writes — delivery mark, cancellation, failure).

**Clock-skew consideration (HLD question 6).** The plan has exactly one
writer (the accept handler, wall clock at accept); every reader compares
its own `now` against the **persisted** `plannedAtMs` values — a status
read and a delivery agree because they call the same pure function on the
same plan. The delivery invariant `callbackDueAtMs ≥ terminalAtMs` (delay
≥ 0) guarantees the dispatcher materializes a **terminal** status whenever
it delivers. Planned times are second-granularity epoch millis; sub-second
clock differences between Lambda environments cannot change a materialized
status (transition boundaries are ≥ 1 s apart in the seeded step
durations).

**Deterministic ids** (make replay assertions crisp):

- `workId = <wo-|pj-> + sha256(seed | orderItemRef | siteRef | workType |
  idempotencyKey)[:12]` — distinct keys ⇒ distinct work (spec); same key +
  same refs ⇒ same id (idempotent replay is consistent); seeded replays are
  id-identical.
- record id: accept → `workId`; cancellation → `<workOrderId>#cancel`;
  rejection → `rej-` + `sha256(seed | scenario | idempotencyKey |
  callCounter)[:12]` (§2).
- `workCounter` (accepted works) and `callCounter` (data-plane calls; feeds
  the failure-rate overlay §3) are observability counters on `CONFIG#global`
  (reset clears them; both read-only through the control API).

### 7. Seed mechanism and reset semantics

**Deploy-time seed — CFN Provider onEvent get-or-create** (the m-0120 /
CPQ-simulator precedent): per stack a `SeedFunction` (plain Lambda — no
HTTP surface, IAM narrowed to `GetItem` + `PutItem` only, the m-0227/RC-4
lesson), a `cr.Provider` (framework IAM5/L1/IAM4 acknowledgments per the
CPQ stack), and a `CustomResource` per stack whose `serviceToken` is the
provider's. `onEvent` runs the seed handler at deploy and on any property
change; it is **get-or-create, never overwrite**:

- `CONFIG#global` — created only if absent, with the seeded defaults
  (`scenario: happy-path`, `seed: demo-seed-1`, `latencyMs: 0`,
  `failureRate: 0`, `callbackDelayMs: 500`, `callbackUrl: null` — the
  fail-safe default, the CPQ `targetUrl` precedent — `timeoutHoldMs: 20000`,
  counters 0). **A redeploy never wipes an operator's configuration** (HLD
  Migration Plan step 2).
- `WORKTYPE#<name>` items — put (definition data, identical every deploy;
  safe to re-put): Cosmos **6** work types —
  `ott-security-activation` / `ott-security-termination` /
  `ott-security-amend` (category `ott-security`),
  `third-party-activation` / `third-party-termination` /
  `third-party-amend` (category `third-party`); OSO **9** —
  `dia-*`, `sdwan-*`, `broadband-*` × `activation`/`termination`/`amend`
  (categories `dia` / `sdwan` / `broadband`). Each carries `kind`,
  `serviceCategory`, `statusProgression` (over the system vocabulary —
  e.g. OSO `dia-activation`: `pending → accepted → designed → in-progress →
  completed`; terminations/amends use shortened plausible progressions),
  `stepDurationsMs` (demo pacing: the full progression completes in ~9–13 s)
  and `description`.
- `SCENARIO#<name>` items — put: the six scenario definitions with their
  parameters (`partialFailureThreshold: 0.5`, rejection error
  `code`/`reason` + `failAfterOffsetMs: 2000`, hold defaults) and the
  scenario description served by `GET /scenarios`.

Walking-skeleton demo data is covered by the seeded work types + the demo
seed (`demo-seed-1`): one Cosmos work type (`ott-security-activation`) and
one OSO work type (`dia-activation`) serve the bundle product's
decomposition; nothing more is seeded (proposal Assumptions).

**Runtime seed — `POST /_sim/<sys>/seed`** re-runs the same get-or-create
logic at runtime (idempotent; admin-gated; returns the seeded counts).

**Reset — `POST /_sim/<sys>/reset`** (admin-gated):

1. Delete every **run item**: `Scan` the table (demo scale — ≤ 10 000
   items) filtering `pk` prefixes `WORK#`, `WORKIDX#`, `RECORD#`, `IDEM#`,
   `FAILSEEN#`; `BatchWriteItem` deletes in chunks of 25 (the NRM/inventory
   precedent — the state spans many partition keys, so a single-pk Query
   cannot enumerate them; this is also why the router role holds
   `Scan`/`DeleteItem`).
2. Restore the seeded state: `CONFIG#global` back to defaults **except
   `callbackUrl`, which is preserved** — it is environment wiring (the hub
   receiver's URL), not run state; only an explicit
   `PUT {"callbackUrl": null}` clears it (the delivered NRM reset
   precedent); re-put the `WORKTYPE#`/`SCENARIO#` definitions (get-or-create
   semantics — identical data).
3. Answer `{reset: true, clearedRecords: <n>}`; a subsequent
   `workRecords` read returns an empty collection with `X-Total-Count` 0
   (spec scenario).
4. The determinism leg: reset → run → reset → run with the same seed +
   scenario produces identical recorded outcome patterns (§18) — enabled by
   the deterministic ids (§6) and the fixed seeded step durations (§3).

### 8. Control API — config semantics and validation bounds

**`PUT /_sim/<sys>/config` — merge semantics (HLD D7; NRM precedent).**
Every field optional; the **provided** fields are applied, the omitted ones
keep their current values — a scenario switch never resets `callbackUrl`.
Implementation: validate **all** provided fields first (bounds + URL guard),
then a **single `UpdateItem`** applying exactly the validated set — atomic
per item, all-or-nothing: an invalid body is a TMF `400` and the **previous
configuration remains in effect** in its entirety (spec scenario). The body
is **closed**: an unknown key — including the read-only counters — is a
`400`. Concurrent PUTs are last-write-wins per field (single-item atomicity;
single-operator demo control plane — no OCC needed; documented).

**Validation bounds (pinned — the contract enforces the same via schema
`minimum`/`maximum`/`enum`):**

| Field | Bound | Rationale |
|---|---|---|
| `scenario` | enum of the six | spec scenario set |
| `seed` | string, 1–64 chars | the deterministic seed (same seed + scenario ⇒ same pattern) |
| `latencyMs` | integer 0–25 000 | injected response latency, bounded under the API Gateway HTTP API's **29 s integration limit** (a response beyond it 504s at the gateway — tightening the CPQ 60 s precedent so every scenario's response is well-defined under the limit) |
| `failureRate` | number 0–100 | percent; the §3 overlay (spec scenario: 150 → `400`, previous kept) |
| `callbackDelayMs` | integer ≥ 0, **no upper bound** | ADR-0021 — unbounded delays are the requirement (`late-callback` past the platform's callback timeout); ≤ 900 s rides the fast lane, beyond it the backstop |
| `callbackUrl` | `[string, null]`, uri | URL-guarded at write **and** every send (§15); `null` clears (callbacks then held `suppressed` at delivery) |
| `timeoutHoldMs` | integer 0–25 000 | the `timeout` scenario's hold (default 20 000 > the hub's default `readMs` 15 000; ≤ 25 s — HLD D6) |
| `workCounter`, `callCounter` | read-only | absent from the update schema (closed body → `400` if sent) |

**Config read timing (pinned):** `scenario`, `seed`, `latencyMs`,
`failureRate`, `timeoutHoldMs` and `callbackDelayMs` are read at **accept**
and baked into the work's plan (mid-run switches affect subsequent accepts
only — §3); `callbackUrl` is read at **delivery** time (a mid-run repoint
applies to every undelivered callback — HLD D5). `GET /config` returns the
live config including the counters.

**`fields=`** on control reads: allow-lists per §1; unknown attribute →
TMF `400`; identity fields always present.

### 9. CDK wiring — the two stacks

**One parameterized stack class, two instantiations.**
`infra/lib/fulfillment-simulator-stack.ts` exports
`FulfillmentSimulatorStack` (props: `systemId: 'cosmos' | 'oso'`, package
entry path, router/dispatcher handler strings, table name, api name,
`userPoolId`, `webClientClientId` — the NRM stack's prop shape) and
`infra/bin/galaxy.ts` instantiates it twice: **`Galaxy-dev-CosmosSimulator`**
and **`Galaxy-dev-OsoSimulator`** (the two stacks are structurally identical
— HLD D1; one class keeps them from drifting, mirroring the shared-core
decision in code). Deploy order: `Foundation → Identity → … →
CosmosSimulator · OsoSimulator` (order free between the two; **no
deploy-time dependency on IntegrationHub** — the callback endpoint is
runtime configuration). Everything `us-east-2`, profile `aws-toolkit`,
tagged `project=galaxy`, `env=dev`, `component=<cosmos-simulator|
oso-simulator>`, `cdk-nag` clean, no VPC anywhere.

**Resources per stack:**

| Resource | Construct | Notes |
|---|---|---|
| `cosmos-simulator-state` / `oso-simulator-state` | `dynamodb.Table` | on-demand, pk/sk, TTL `ttl`, DESTROY, GSI1 `records-by-time` + GSI2 `callbacks-due` (§2); PITR off (DDB3 ack) |
| api-key secret | `secretsmanager.Secret` | `galaxy/dev/cosmos-simulator/api-key` (oso: `oso-simulator`) — the simulator's own copy; the registry entry's `auth.secretArn` points at it; generated placeholder value (SMG4 ack) |
| registry callback-hmac secret | `secretsmanager.Secret` | `galaxy/dev/integration-hub/registry/cosmos/callback-hmac` (oso: `/oso/`) — the **hub-managed namespace**, created by this stack until the hub takes ownership (**forward obligation: the hub must adopt, not duplicate** — TM-IS-01/NRM precedent); the registry system id is assumed `cosmos`/`oso` — if change 9 registers different ids, the path follows (configuration, no simulator change; §18) |
| `galaxy-dev-cosmos-simulator` / `-oso-` | `GalaxyHttpApi` | one proxy route `/{proxy+}` ANY → the router; **authorizer seam deliberately unset** (handler-side JWT — APIG4 ack); stage throttle rate 100 / burst 50 |
| router Lambda | `GalaxyPythonFunction` | entry `simulators/<sys>`, handler `<sys>_simulator.router.handler`, 512 MB, **120 s timeout** (bounded-injection budget: worst case `latencyMs` 25 s + `timeoutHoldMs` 25 s + margin — the CPQ/NRM budget-guard pattern, tightened to the §8 bounds) |
| callback queue + DLQ | `sqs.Queue` × 2 | `<sys>-simulator-callbacks` standard + DLQ, `maxReceiveCount` 5, SSL-only deny policy (SQS4 pattern — event-hub precedent) |
| dispatcher Lambda | `GalaxyPythonFunction` | handler `<sys>_simulator.dispatcher.handler`, 256 MB, 60 s; SQS event source mapping (batchSize 10) + Scheduler target — the same function, two triggers, one delivery path (§5) |
| backstop schedule | `scheduler.Schedule` | `rate(Duration.minutes(1))`, `LambdaInvoke` target = the dispatcher function (the m-0330 / event-hub sweeper pattern; `SchedulerRoleForTarget` IAM5 ack) |
| seed | `cr.Provider` + `SeedFunction` + `CustomResource` | §7 — GetItem+PutItem-only IAM, framework acks |

**Environment variables.**

- *Router*: `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`,
  `GALAXY_AUTH_AUDIENCE` (= the PKCE **web** client — control-API admins are
  humans; the NRM/inventory-simulator precedent), `SIM_STATE_TABLE_NAME`,
  `SIM_SYSTEM_ID` (`cosmos`/`oso`), `SIM_API_KEY_SECRET_ARN`,
  `SIM_CALLBACK_QUEUE_URL`.
- *Dispatcher*: `SIM_STATE_TABLE_NAME`, `SIM_SYSTEM_ID`,
  `SIM_CALLBACK_HMAC_SECRET_ARN`, `SIM_MAX_DELIVERY_ATTEMPTS` (`5`).
- *SeedFunction*: `SIM_STATE_TABLE_NAME`, `SIM_SYSTEM_ID`.
- No SSM parameters, no feature flags; secret **values** only in Secrets
  Manager (§16).

**IAM per function (least privilege; the split is tighter than NRM's
single-function grant):**

| Principal | Grants |
|---|---|
| Router role | `dynamodb: GetItem, PutItem, UpdateItem, Query, Scan, DeleteItem, TransactWriteItems` on the table **and** `table/index/*`; `secretsmanager:GetSecretValue` on the **api-key secret only** (the router never signs); `sqs:SendMessage` on its callback queue |
| Dispatcher role | `dynamodb: GetItem, UpdateItem, Query` on the table **and** `table/index/*` (no Put/Scan/Delete — delivery marks and record updates only); `secretsmanager:GetSecretValue` on the **callback-hmac secret only** (never the api-key, never any receiver secret); SQS via the event source mapping: `sqs: ReceiveMessage, DeleteMessage, GetQueueAttributes, ChangeMessageVisibility` on its queue |
| SeedFunction role | `dynamodb: GetItem, PutItem` only (m-0227/RC-4) |
| Scheduler invoke role | `lambda:InvokeFunction` on the dispatcher only (generated `SchedulerRoleForTarget` — documented ack) |
| Cognito/JWKS | outbound HTTPS fetch — no IAM (the delivered pattern) |

No M2M client, no ComponentIdentities entry (D8 — the simulators are
targets, not clients; ADR-0008 decision 4 applies only to client simulators
like CPQ). No hub-event permissions (`events:PutEvents` — none: the
simulators publish nothing), no DSQL, no VP, no Kinesis/SQS-bus.

**cdk-nag acknowledgments** (documented reasons, per the delivered
simulator stacks): APIG4 (handler-side auth), DDB3 (PITR off — ephemeral
run state), SMG4 × 2 (static placeholder secrets), L1 (Python 3.13 pin),
IAM4 (AWSLambdaBasicExecutionRole), IAM5 (secret-path trailing wildcards
confined to the two paths; SchedulerRoleForTarget), SQS4 (SSL-only deny
policies), plus the Provider-framework acks on the seed resources.

**Cost (NFR idle ≈ $0):** 2 API Gateway HTTP APIs, 4 Lambdas, 2 on-demand
DynamoDB tables, 2 standard queues + 2 DLQs, 2 Scheduler `rate(1 minute)`
rules (~43 200 invocations/month each — inside EventBridge Scheduler's
14 M-free tier), CloudWatch Logs, 4 Secrets Manager secrets (~$1.60/month —
the accepted ADR-0003 category). No hourly-charged service; `cdk destroy`
removes everything (secrets removed explicitly per the teardown runbook —
provisioner Delete is a no-op).

### 10. Handlers

Three Lambda handlers per simulator (six functions total), all thin shells
over `fulfillment_core`:

| Handler | Trigger | Input | Output | Domain call | Idempotency | Events emitted |
|---|---|---|---|---|---|---|
| `<sys>_simulator.router.handler` | API Gateway HTTP API proxy (`/v1/...` + `/_sim/<sys>/...`) | APIGW v2 HTTP event | HTTP response (vendor or TMF-shaped) | `build_router(PROFILE)` — auth gate → the §3 accept pipeline / status materialization / cancel / control ops | `Idempotency-Key` → `IDEM#` transaction guard (accept, cancel); control ops are naturally idempotent (seed get-or-create; reset re-runnable; PUT config single-item atomic) | **none** (D10 — no outbox, no hub events) |
| `<sys>_simulator.dispatcher.handler` | SQS event source mapping (batch) **and** Scheduler `rate(1 minute)` (empty payload) | SQS records `{workId}` / scheduler event | none (delivery results recorded on the work + record) | `dispatch(PROFILE)` — the §5 delivery path (both event shapes, one code path) | conditional delivery mark (§2 guard 2); never raises on delivery failure (records instead) | none |
| `<sys>_simulator.seed_function.handler` | CFN Provider `onEvent` | CloudFormation resource event | CFN response (get-or-create result) | §7 seed get-or-create | `GetItem`-then-`PutItem` (create-only for config; put for definitions) | none |

Cross-cutting (all handlers, `galaxy_common`): Powertools structured logging
(`correlation_id` on every line — never secret values), tracer, metrics
(accepts, deliveries, attempts, suppressions, scenario-gate rejections),
Pydantic v2 boundary validation, closed error mapping (§17).

### 11. Workflows / durable functions — not applicable

This change contains **no durable functions and no workflow steps**: the
simulators are plain-Lambda targets (ADR-0021 explicitly rejected per-work
durable executions — the durability guarantee belongs to the platform, and
work items are seconds-to-minutes in the demo). The platform-side durable
machinery the simulators *feed* is delivered `orchestration` and untouched:
plan items invoke through the hub with `callbackId` + idempotency key
`<planItemId>-a<attempt>`, wait with `wait_for_callback`, fall back to
polling (hub `/poll` → this change's status endpoint), run pre-PONR saga
compensation (whose `cancelWork` step lands on this change's cancellation
endpoint — settled work answers `409`, a recorded outcome the compensation
step handles), and raise jeopardy/fallout on retry exhaustion. PONR,
jeopardy timers, the 1-year rollover guard and invocation/alias rules
therefore have **no entry here** — they are orchestration behavior (HLD ›
Context; proposal Out of scope: "PONR-aware cancellation semantics inside
the simulators … is orchestration behavior"). The simulators' own
asynchronous edge is the §5 two-lane delivery — SQS + Scheduler, not
durable waits.

### 12. Integration — the hub seam these simulators satisfy

The simulators are **targets**; everything on the hub side is delivered and
unchanged. The seam they must satisfy (all delivered behavior, pinned by
`contracts/openapi/integration-hub.yaml`):

- **Invoke** (inbound, sync): the hub's `rest-callback` transport POSTs the
  mapped vendor body to the accept path with `X-Api-Key` (registry api-key
  secret), `Idempotency-Key` (the plan item's `<planItemId>-a<attempt>`)
  and `X-Correlation-Id`; registry timeouts (`connectMs`/`readMs`), rate
  limit and SSRF guard apply. Vendor invoke paths are used **verbatim**.
- **Poll** (inbound, sync): the hub's `/poll` GETs the status path with
  `{id}` substituted (the only substitution — ADR-0018/0025 rules); the
  response is the materialized work resource.
- **Callback** (outbound): the simulator POSTs the signed work resource to
  the hub's `/callbacks/{systemId}` receiver (§5); the receiver verifies the
  HMAC (5-minute replay window, constant-time), extracts the external ref
  at `externalRefPath`, validates against the operation's `responseMapping`
  and resolves the durable wait **exactly once** (duplicate → `200` no-op;
  unknown/late → `202` stored; bad signature → `401`; bad payload → `400`;
  unregistered system → `404`).
- **Registry entries (change 9 — configuration, not code):** ids `cosmos` /
  `oso` (assumed — §18), `kind: fulfillment`, `mode: simulator`,
  `baseUrl` = the stack's `ApiEndpoint` output; operations mirroring the
  contract: `activateWork` (`POST /v1/workOrders`, completion `callback`,
  `externalRefPath: $.workOrderId` / `$.provisioningJobId`),
  `getWorkStatus` (`GET /v1/workOrders/{id}`, sync/poll),
  `cancelWork` (`POST /v1/workOrderCancellations`, sync),
  `listWork` (`GET /v1/workOrders`, sync); JSONata mappings between the
  platform model and the vendor shapes authored in change 9 (the published
  contracts are the mapping source — HLD › Agents and MCP seam).
- **Live swap:** the registry `baseUrl` + `mode` switch to a live Cosmos/OSO
  is delivered hub behavior — no simulator or platform change (spec: "a
  live Cosmos could replace it with no code change").
- **Connector types:** none new — `rest-callback` covers accept+callback,
  the poll covers status; no queue transport needed.

### 13. MCP and agents — none in this change

No AgentCore Gateway tools and no ADK agents in this change (proposal
Out of scope). The seam is preserved: both contracts are kept strictly
conformant (TMF630 style on the control surface, vendor schemas published
as-is on the data surface) so they double as future MCP tool schemas, and a
future integration-onboarding agent would drive the control API
(`/_sim/<sys>/config`, `/scenarios`, `/seed`, `/reset`) for live-onboarding
demo scenario setup (HLD › Agents and MCP).

### 14. UI — none in this change

No Studio screens and no Project Portal changes (proposal Out of scope —
control APIs are script/test-driven in this change). No AppSync live-update
channels (the simulators emit no events). `add-vertical-slice-ui` (roadmap
8b) consumes what this change delivers through the platform's own APIs and
projections, never simulator state directly (HLD › Data ownership: platform
status projections are fed by platform events, not from simulator state).

### 15. Security and IAM

**Trust boundaries** (HLD › Security — the threat model builds from these):
(1) integration-hub → simulator vendor API (`X-Api-Key`); (2) operator/test
→ simulator control API (Cognito JWT, handler-side); (3) simulator → hub
callback receiver (HMAC-signed outbound); (4) simulator Lambda → Cognito
JWKS / Secrets Manager (AWS-internal).

**Control API authN/AuthZ:** Cognito JWT, RS256 against cached JWKS,
`token_use=access`, audience = the PKCE web client; handler-side (the
gateway authorizer seam is deliberately unset — APIG4 ack) so 401s keep the
TMF `Error` body; missing/invalid token → `401`; authenticated non-admin →
`403`; both with **no state change** (spec scenarios). The delivered
`admin` role is the gate — **no new role, no new Cedar policy** (m-1445
item 3; CPQ D7 / NRM D11 precedent).

**Vendor API authN:** `X-Api-Key` checked against the api-key secret value
(constant-time compare); missing/wrong → vendor-style `401`, no state
change. The key value lives only in Secrets Manager — never in code,
config, records, step results or logs.

**Split-secret topology (TM-IS-01 precedent, tightened):** the router role
reads **only** the api-key secret; the dispatcher role reads **only** the
registry callback-hmac secret; neither role can read any receiver secret
(the hub/billing-bridge side owns those). The callback secret value never
appears in any callback payload, control-API response, work record or log
(spec scenario — asserted by `assert_no_secrets` on recorded payloads; note
the m-0349 lesson: `assert_no_secrets` rejects Secrets Manager ARNs, so
records/payloads carry no ARNs either — ARNs live in env vars only). The
forward obligation: the hub must **adopt, not duplicate**, the
registry-namespace secrets (NRM precedent).

**Callback signing:** `X-Galaxy-Signature` = HMAC-SHA256 over
`"<X-Galaxy-Timestamp>.<raw body>"`, `X-Galaxy-Timestamp` = Unix epoch
seconds (the hub receiver's delivered verification contract — `int()`
parse, 5-minute replay window, constant-time compare; m-1074 lesson: epoch,
never ISO).

**SSRF-shaped surface (flagged for security-reviewer — the HLD risk):**
`callbackUrl` is admin-configurable and the simulator POSTs to it.
Mitigation: the delivered `url_guard` pattern at config-write **and at
every send** — https-only; IP literals and every resolved address in
127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7,
::1, fe80::/10 rejected; resolution failure fails closed (config write →
TMF `400` previous kept; send-time → delivery aborted + logged, work stays
`scheduled`); redirects not followed. Residual DNS TOCTOU bounded by the
admin-only surface (TM-CPQ-01 residual). The hub's own SSRF guard covers
the registry `baseUrl` leg (delivered).

**Input validation:** every boundary with closed Pydantic v2 models; vendor
work requests rejected (`400`, named field) when required fields are
missing and **no work item is created** (spec scenario); config writes
validated before persist (all-or-nothing — §8); scenario scripts and
work-type definitions are validated **data, never executable input** (no
eval, no JSONata execution inside the simulators — mappings live in the
hub); the `fields=`/filter allow-lists reject unknown attributes (§1).

**Idempotency as a safety property:** accept writes `IDEM#` with the work
via conditional transaction (§2 guard 1); retries and concurrent duplicates
resolve to the original result; callback delivery is guarded by the
conditional delivery mark — redelivery and lane overlap are no-ops; the hub
correlation resolves each wait exactly once.

**IAM:** the per-function least-privilege table in §9 (no wildcards beyond
the two secret paths + the documented Scheduler role; no IAM users; no
roles assigned to team members; `cdk-nag` clean).

### 16. Configuration

**Environment variables** (the complete set — per §9):

| Var | Router | Dispatcher | Seed | Value |
|---|---|---|---|---|
| `GALAXY_AUTH_ISSUER` | ✓ | – | – | `https://cognito-idp.us-east-2.amazonaws.com/<userPoolId>` |
| `GALAXY_AUTH_JWKS_URL` | ✓ | – | – | `<issuer>/.well-known/jwks.json` |
| `GALAXY_AUTH_AUDIENCE` | ✓ | – | – | the PKCE web client id (admin humans; no M2M — D8) |
| `SIM_STATE_TABLE_NAME` | ✓ | ✓ | ✓ | `cosmos-simulator-state` / `oso-simulator-state` |
| `SIM_SYSTEM_ID` | ✓ | ✓ | ✓ | `cosmos` / `oso` |
| `SIM_API_KEY_SECRET_ARN` | ✓ | – | – | the api-key secret ARN |
| `SIM_CALLBACK_QUEUE_URL` | ✓ | – | – | the simulator's callback-lane queue URL |
| `SIM_CALLBACK_HMAC_SECRET_ARN` | – | ✓ | – | the registry callback-hmac secret ARN |
| `SIM_MAX_DELIVERY_ATTEMPTS` | – | ✓ | – | `5` |

**SSM parameters:** none (secrets are referenced by ARN in env and read at
run time — the delivered simulator pattern; no config needs SSM).
**Feature flags:** none — the six scenarios and the config knobs **are** the
flag surface (admin-configurable without redeployment is the spec
requirement). **Secrets:** the two per-simulator Secrets Manager secrets
(§9); values generated at deploy (functional placeholders — a human sets
the real values via Studio/console; rotation is a secret update only).
**Registry-id coupling:** the `SIM_SYSTEM_ID` value and the callback-secret
path assume registry ids `cosmos`/`oso` — change 9 coordinates (§18); if
the ids differ, only the secret path/registry entry change (configuration).

### 17. Error model

**Vendor surface (data API)** — `{error: {code, reason}}`, never TMF-shaped
(the hub's response mapping translates; the mapping authors read the same
published contract):

| Code | HTTP | Meaning / retry classification (hub side) |
|---|---|---|
| `INVALID_REQUEST` | 400 | validation (missing/unknown field, named in `reason`) — **non-retryable**; no work created |
| `UNAUTHORIZED` | 401 | missing/wrong `X-Api-Key` — non-retryable |
| `NOT_FOUND` | 404 | unknown work reference — non-retryable |
| `STATE_CONFLICT` | 409 | cancellation of settled work (names the current state) — non-retryable; outcome unchanged |
| `TEMPORARILY_UNAVAILABLE` | 503 | fail-first first sighting / failure-rate overlay — **retryable** (the hub classifies 5xx/429/timeouts retryable); key not consumed, same-key retry proceeds |
| `FULFILLMENT_FAILED` (Cosmos) / `PROVISIONING_FAILED` (OSO) | — | **not an API response** — the in-flight failure carried on the work resource (`error`), delivered by the failure callback and the pollable status |

**Control surface** — the TMF `Error` schema: `400 InvalidInput` (invalid
config — previous kept; unknown `fields`/filter attribute; unknown key in
the closed body; cross-operation key reuse), `401 Unauthorized`,
`403 Forbidden`, `404 NotFound`, `500 InternalError`. `409` is unused on
the control plane (state conflicts live on the vendor surface only — §1).

**Downstream mapping:** the hub's connector classifies the simulator's
answers (delivered behavior): timeouts/429/5xx → retryable (the durable
step retries per its policy — retry ownership stays single-layered);
4xx → non-retryable (fallout/compensation paths own them). The simulator's
own outbound delivery failures are classified in §5 (2xx delivered; 4xx
permanent; 5xx/timeout bounded-retry then recorded `failed`). Every error
carries the `X-Correlation-Id` echo and a Powertools log line with
`correlation_id` — never secret values, never full payloads with customer
data (all data here is synthetic, but the habit is platform-wide).

### 18. Test design hooks and Open-Question resolutions

**Test hooks (the spec scenarios → the tests):**

1. **Determinism replay** (spec: "Same seed replays identically", "Seeded
   replay is deterministic"): reset → run → reset → run with seed
   `demo-seed-1` + each scenario; assert **recorded-field identity** — the
   work ids (`wo-`/`pj-` + 12 hex are deterministic), the per-site
   `finalOutcome` map, materialized statuses, delivery results and the
   record set — never elapsed time (CPQ §3.2 precedent). The partial-failure
   demo mix is pinned exactly: site-a completed, site-b completed,
   site-c failed (§3).
2. **Idempotency + concurrency** (spec: duplicate/distinct requests):
   same-key re-send returns the original (one work item); two **concurrent**
   same-key accepts → the transaction's conditional `IDEM#` yields one
   winner, the loser replays the stored original; distinct keys ⇒ distinct
   works; failed accepts (400/503 gates) do not consume the key;
   cross-operation key reuse → `400`.
3. **Callback signing** (spec: "A signed callback is verifiable"): the
   dispatcher's signature is recomputed in-test against the hub receiver's
   canonical string — HMAC-SHA256 over `"<epochSeconds>.<rawBody>"` with a
   known secret; the body is the work resource with `workOrderId` at the
   root and the echoed `correlationId`; the timestamp parses as `int()`
   (epoch, m-1074).
4. **Delivery lanes** (§5): fast lane enqueues `DelaySeconds ≤ 900` for
   due ≤ 15 min; due > 15 min ⇒ backstop-only delivery at the next tick
   (fake clock/scheduler event); conditional-mark dedupe (two dispatchers
   racing ⇒ one terminal mark, duplicate POST tolerated); attempt bound
   (5 transient failures → `failed` + `lastOutcome` recorded); 4xx ⇒
   permanent `failed`; `callbackUrl` null ⇒ `suppressed`; mid-run repoint
   applies to undelivered callbacks; send-time url_guard fails closed
   (loopback receiver with the guard stubbed — the m-0244 precedent).
5. **Per-scenario tests**: each of the six scripts (accept-time behavior +
   recorded outcome: `timeout` — persist-before-hold + same-key retry
   returns the original mid-hold; `fail-first-succeeds-on-retry` — 503 then
   accept; `rejection-after-accept` — failed at planned time + failure
   callback + the work resource carrying `error`; `partial-failure` — the
   pinned site mix; `late-callback` — late delivery + poll-completes-first;
   `happy-path` — the full progression at materialized times).
6. **Materialization** (spec: "plausible transitions only", pollable
   status): the pure function's unit tests (never skips; cancelled wins;
   terminal at `terminalAtMs`; the `callbackDueAtMs ≥ terminalAtMs`
   invariant); the status endpoint + listing + record read agree (one
   function, four callers).
7. **Cancellation matrix** (spec): in-flight → `200` cancelled + callback
   suppressed; completed/failed/cancelled → `409` naming the state, outcome
   unchanged; unknown → `404`; missing `workOrderId` → `400`; same-key
   replay → original; concurrent cancel race → one winner, the other `409`.
8. **Config guards** (spec: "Invalid configuration is rejected"):
   `failureRate` 150 / negative `latencyMs` / negative `callbackDelayMs` /
   unknown scenario / empty seed / unguarded `callbackUrl` → TMF `400`,
   **previous config in effect**; merge semantics (a scenario switch never
   resets `callbackUrl`); closed body (read-only counters → `400`);
   `callbackUrl: null` clears.
9. **Control auth matrix** (spec): no token → `401`; customer-project-manager
   role → `403`; admin → `200`; all rejections with **no state change**;
   TMF-shaped bodies.
10. **Secrets never exposed** (spec): `assert_no_secrets` over callback
    payloads, control-API responses, work records and log lines (api-key +
    callback-hmac values; no SM ARNs in payloads — m-0349).
11. **Contract tests**: Schemathesis against **both** YAMLs (the
    WSGI-harness pattern — with per-module caller/auth-fake isolation, the
    m-0200 lesson) + explicit-shape tests for the `fields=` allow-lists
    (identity fields never dropped — TEST-CPQ-1) and the totals headers.
12. **Parity + bundling** (§4): the conformance suite run against both
    profiles; the `findWorkspaceLibrarySrcs` jest assertions; the tagged
    bundling smoke.
13. **Deploy smoke** (HLD Migration Plan step 3 — the full list: control
    401/403; accept 201 + re-send; missing `siteRef` 400 no work; unknown
    ref 404; materialization progression; partial-failure determinism;
    fail-first; timeout + same-key retry; cancel in-flight/completed;
    late-callback with a stub receiver + repoint; invalid config 400
    previous kept; reset → empty collection `X-Total-Count` 0).

**Open-Question resolutions (the HLD's four):**

1. **Registry system ids** — assumed `cosmos` / `oso` (the hub skill's
   registry example and `GALAXY_KNOWN_SYSTEMS` already carry them); change 9
   owns registration and coordinates — if the ids differ, only the
   hub-managed secret paths and the registry entry change (configuration;
   no simulator or stack-shape change). Recorded for change 9's wiring task.
2. **Smoke callback leg — resolved: the stub callback endpoint.**
   Unit/contract tests: a loopback receiver with the url_guard stubbed (the
   m-0244 precedent). Deployed smoke: `callbackUrl` pointed at the hub dev
   receiver URL for the assumed registry ids; the leg asserts the
   simulator's **recorded delivery state** (`delivered` on 2xx/202;
   `failed` + `lastOutcome` on 4xx — e.g. `404` unregistered) and the
   repoint behavior — keeping this change independent of hub registration
   (the HLD's stated preference). The end-to-end exactly-once wait
   resolution is asserted in change 9's wiring smoke (the receiver +
   correlation are delivered behavior, tested in add-integration-hub).
3. **Vendor status vocabularies — pinned** (resolves the HLD's example
   split): Cosmos `pending, received, scheduled, in-progress, completed,
   failed, cancelled`; OSO `pending, accepted, designed, in-progress,
   completed, failed, cancelled`; per-work-type progressions are seeded data
   over the vocabulary (§7 catalog; contract examples). The spec requires
   "plausible transitions only", not names — the vocabularies satisfy it
   and keep both contracts' enums closed. A genuinely new status **name**
   is a contract revision (documented seam — §1 versioning); new work
   **types** reuse the vocabulary (configuration).
4. **`fulfillment-core` placement — resolved: `packages/fulfillment-core`**
   (§4 — the delivered bundler copies only `packages/*/src`; the HLD
   explicitly delegated the placement; architecture unchanged).