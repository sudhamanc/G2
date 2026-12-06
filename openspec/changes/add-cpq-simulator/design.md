# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):** `packages/py-common`
  (`galaxy_common`: `tmf_handler` with required-by-default auth, TMF resource
  and `Error` models, idempotency, correlation ids, fail-closed `authorize`),
  `services/identity-access` (Cognito pool, the `admin` role with the delivered
  `adminFullAccess` Cedar policy, and the delivered handler-side role-check
  pattern in `demo.py`), and the `Galaxy-dev-ComponentIdentities` registry
  stack (ADR-0003/0004) that provisions M2M clients and writes their secrets
  straight to Secrets Manager.
- **Decided architecture:** AGENTS.md §2.1 (`simulators/*` is a decided
  component folder), §5 (Python 3.13, API Gateway HTTP API + Lambda, DynamoDB
  for TTL key-value state, Cognito + Verified Permissions) and §7 (us-east-2
  only, no VPC/NAT, Free-plan services, idle cost ≈ $0). The integration-hub
  pattern (`.opencode/skills/galaxy-integration-hub`) decides that simulators
  are **deployed like real systems, with their own API Gateway**, and that
  their control API lives under `/_sim/*` with admin-only protection.
- **Position in the initiative:** change 3 of 9 in the order-walking-skeleton
  roadmap. Change 4 (product-ordering) builds the order-intake endpoint this
  simulator sends to; change 7 (integration-hub) registers systems by URL;
  change 8 adds the fulfillment simulators. This change delivers the **first
  simulator** and, with it, the reusable simulator pattern (ADR-0008) that
  changes 7 and 8 build on.
- **Analyst decisions confirmed (board m-0162, m-0163):** the spec delta is
  entirely ADDED requirements scoped to CPQ, leaving the `simulators`
  baseline's generic requirements for changes 7/8; the order-intake target is
  configurable with a contract-conformant **stub receiver** until change 4
  exists; the control API reuses the existing `admin` role with no new role.
  The HLD confirms all three (see Decisions D6, D7 and the m-0164 board reply).
- **No product-ordering exists yet:** the roadmap lists change 3 with no
  dependency, so the simulator's behavior must be fully testable without it —
  hence the stub receiver (D6) and the configurable target (D5).

## Goals / Non-Goals

**Goals (design-level):**

- A deployable CPQ simulator (`simulators/cpq`) that submits TMF622-conformant
  `ProductOrder` resources — multi-site, template-built, idempotent — over
  sync REST and an async channel, recording every submission.
- Scripted, **deterministic-under-seed** scenarios (`happy`,
  `invalid-payload`, `duplicate-submission`, `revision`, `cancellation`,
  `slow`, `downstream-error`) and configurable latency/failure/retry/target —
  all changeable without redeployment.
- An admin-protected control API (`/_sim/cpq/*`) in TMF630 style, published as
  `contracts/openapi/simulators/cpq.yaml`.
- The **reusable simulator pattern** (deployment topology, run-state store,
  control-API convention, outbound identity, stub-receiver convention) recorded
  as ADR-0008 for changes 7 and 8.

**Non-Goals:**

- No fulfillment/billing/inventory simulators (change 8), no integration-hub
  registration or mappings (change 7), no Studio UI, no agents, no MCP tools
  (proposal scope).
- No order-intake behavior: the simulator only *sends*; validation,
  deduplication semantics, cancellation acceptance and PONR behavior belong to
  product-ordering (change 4) and orchestration.
- No hub events in either direction — the simulator is an external client and
  emits nothing (spec scenario "Submission publishes no hub event").
- No catalog-aware template generation: templates are seeded data for the
  walking-skeleton product type only.

## Decisions

- **D1 — Standalone deployable unit with its own API endpoint (ADR-0008).**
  `simulators/cpq` deploys as `Galaxy-dev-CpqSimulator`: one HTTP API
  (`galaxy-dev-cpq-simulator`), one router Lambda, control API under base path
  `/_sim/cpq`. Like a real system, it is reachable by URL so a future
  integration-hub registry entry (change 7) can point at it with no code
  change. *Alternative rejected:* hosting the control API inside an existing
  stack — it would break the "simulator is an external system" boundary the
  live-onboarding demo depends on.
- **D2 — Run state in a simulator-owned DynamoDB single table.** Config,
  order templates and submission records are items in one on-demand table with
  TTL (`cpq-simulator-state`): `CONFIG#current`, `TEMPLATE#<id>`,
  `SUBMISSION#<id>` with a time-ordered GSI for the paginated collection.
  Rationale: this is ephemeral run state "for the duration of the run"
  (AGENTS.md §5 puts TTL key-value state in DynamoDB); reset is delete-and-
  reseed; no migrations, no OCC, scale-to-zero, ~$0 idle. *Alternatives
  rejected:* Aurora DSQL — the platform's domain store, and its migration +
  custom-resource machinery is overkill for ephemeral, disposable data that no
  other component reads; S3 — not queryable, no per-record semantics.
- **D3 — Submissions execute synchronously in the control-API request path,
  with bounded injection.** A submission trigger performs template build →
  target call(s) → record write inside one Lambda invocation. Injected latency
  and the retry budget are capped so the total stays inside the Lambda timeout
  (defaults: latency ≤ 5 s per attempt, configurable up to 60 s; retry policy
  bounded by the same budget). The submission record is written **before** the
  first attempt and updated after each, so history survives a timeout.
  *Alternative rejected:* an async worker (SQS-triggered) — more moving parts
  for demo-scale volumes; the record model keeps the seam open if a later
  change needs fire-and-forget runs.
- **D4 — Scenarios are seeded, data-defined scripts.** Each scenario is a
  script (stored with the simulator, seeded like templates) describing the
  submission sequence and the injection policy; a seeded RNG derived from
  `(seed, scenario, submission counter)` decides which attempts fail and what
  latencies apply. No wall-clock or unseeded randomness outside the seeded
  path, so the same seed + scenario replays the same outcome pattern
  (spec: "Same seed replays identically"). `revision` and `cancellation`
  reference an in-flight order id supplied with the trigger (the simulator
  does not track target-side state — that is product-ordering's).
- **D5 — The async channel is configuration: SQS by default, EventBridge
  allowed.** The delivery mode (sync | async) and the async target (queue URL
  or bus ARN) are control-API configuration. The async message carries the
  **same** `ProductOrder` body, `externalId` and `Idempotency-Key` (as message
  attributes, plus `X-Correlation-Id`), and the record marks the channel.
  Product-ordering (change 4) decides the real channel; the simulator supports
  both platform-legal transports (AGENTS.md §2.4) without code change.
- **D6 — Contract-conformant stub receiver until change 4 (confirms m-0163).**
  `tests/stubs/order-intake` is a minimal, deployable stand-in for the
  product-ordering intake edge: sync `POST /productOrder` (201 `acknowledged`
  with `Location`, TMF-shaped 400 on minimal validation failure, dedupe on
  `Idempotency-Key` **and** `externalId` returning the original result) plus
  an SQS async channel with a recorder consumer. It implements the published
  product-ordering baseline contract, is deployed as a small test-scoped
  stack, and change 9 repoints the simulator's target config at the real
  endpoint — no simulator change. *Alternative rejected:* waiting for change 4
  — breaks the roadmap's dependency order (change 3 has no dependency).
- **D7 — Control API auth: handler-side Cognito JWT + admin-role check; no new
  role, no new Cedar policy (confirms m-0163).** The delivered pattern
  (`galaxy_common` JWT verification so 401s keep the TMF `Error` body; the
  `demo.py` role-check precedent) applies: missing/invalid token → 401,
  authenticated non-admin → 403, both TMF-shaped, no state change. The
  delivered `admin` role (covered by `adminFullAccess`) is the gate.
  *Alternative rejected:* a dedicated `manageSimulator` Cedar action — one
  more policy and VP call for a decision that can only ever be "admin or
  nobody", and m-0163 explicitly chose the existing role.
- **D8 — Dedicated M2M identity for target submissions, provisioned by the
  ComponentIdentities registry (extends ADR-0003/0004 to an external-system
  simulator).** A confidential client `galaxy-dev-cpq-simulator-m2m` is
  provisioned by the delivered registry stack; its secret goes straight to
  Secrets Manager and is read at submission time to fetch a client-credentials
  token for the target. The stub receiver accepts it (audience per its own
  config); change 4's real endpoint will list the client in its audience the
  same way the hub lists component publishers. *Alternative rejected:* the
  shared `galaxy-dev-m2m` client — it blurs the external-system boundary and
  change 7's registry wants a per-system credential shape anyway.
- **D9 — Order templates are seeded data, not code.** The walking-skeleton
  "OTT Security + DIA bundle" templates (three-site happy, invalid-payload
  variant, revision/cancellation reference shapes) are seeded at deploy time
  through the delivered CFN Provider onEvent pattern (m-0120 precedent),
  idempotently, into the run-state table. New order shapes = new template
  rows, consistent with the platform's catalog-driven principle.
- **D10 — No events, no hub participation.** The simulator produces and
  consumes nothing; there is no outbox, no AsyncAPI contract. The only
  contract is `contracts/openapi/simulators/cpq.yaml` (control API +
  submission-history resources, TMF630 style), kept strictly conformant so it
  doubles as a future MCP tool schema without rework.

## Risks / Trade-offs

- **[Admin-configurable target endpoint is an SSRF-shaped surface]** → the
  simulator enforces `https`-only and rejects private, loopback, link-local
  and metadata ranges on every config write and every submission (the
  integration-hub guard's spirit, applied proportionately). Flagged for the
  security reviewer in the Security section; the stub receiver and the future
  product-ordering endpoint are both public API Gateway URLs, so no legitimate
  target is blocked.
- **[Synchronous submissions with injected latency occupy the HTTP request]**
  → bounded by D3's caps (latency and retry budget inside the Lambda timeout);
  the record is written before the first attempt so a timeout still leaves a
  diagnosable history entry. Accepted for demo-scale volumes.
- **[Stub receiver drifts from the real product-ordering contract]** → the
  stub implements the published baseline (`openspec/specs/product-ordering`:
  idempotent handler on key + natural key, TMF 400 validation, 201
  `acknowledged`); change 4's contract tests will exercise the same scenarios
  against the real endpoint, and change 9 repoints config only. Bounded risk:
  the stub is test infrastructure, deleted or retired when change 4 lands.
- **[Determinism across invocations and resets]** → the seed lives in stored
  config; the RNG is re-derived per submission from `(seed, scenario,
  counter)`; reset restores seeded templates and config, so a seeded replay
  matches. Any wall-clock leak (e.g. logging timestamps) is outside the
  recorded outcome pattern.
- **[DynamoDB table growth during long runs]** → TTL on submission items +
  the reset endpoint; on-demand capacity means idle cost ≈ $0 regardless.
- **[One more Secrets Manager secret]** → ~$0.40/month (ADR-0003 category,
  already accepted for component identities). No hourly-charged service is
  introduced.

## Migration Plan

All changes are **additive**; no existing stack, table or policy changes
behavior.

1. **ComponentIdentities (additive):** add the `cpq-simulator` entry — the
   registry stack provisions `galaxy-dev-cpq-simulator-m2m` and writes its
   secret to Secrets Manager (get-or-create by client name; no downtime).
2. **Deploy `Galaxy-dev-CpqSimulator`:** API + router Lambda + run-state
   table + template seed custom resource. Default config: scenario `happy`,
   sync channel, target unset (submissions rejected with a TMF 400 until an
   operator points them — fail-safe default).
3. **Deploy `Galaxy-dev-OrderIntakeStub`** (test-scoped): sync endpoint +
   SQS channel + recorder; point the simulator's target config at it.
4. **Smoke:** unauthenticated control call → TMF 401; non-admin → 403; admin
   `happy` submission → 201 recorded with order id; re-submit same
   `Idempotency-Key` → original result, one order at the stub;
   `invalid-payload` → recorded 400, no retry; `downstream-error` at 100%
   failure → retries with the same key, attempt count recorded; async mode →
   channel marker recorded; invalid config (failure rate 150) → 400, previous
   config still in effect; reset → empty collection, `X-Total-Count` 0.
5. **Rollback:** `cdk destroy` the two stacks and revert the ComponentIdentities
   entry. The M2M client + secret are retained after destroy (provisioner
   Delete is a no-op, ADR-0004) — remove explicitly per the teardown runbook.
   No data migration exists to reverse.

## Open Questions

- Exact control-API contract shape (resource names, `fields=` allow-lists,
  scenario-script schema) — contract stage; does not change the specs.
- Whether the stub receiver ships as a CDK stack in `infra/` or as a
  test-fixture stack excluded from the main synth — devops preference at
  build; behavior is identical.
- Whether change 4's async channel is SQS or EventBridge — D5 supports both
  as configuration, so this answer changes config, not design.

## High-level design

### Component view

New elements are marked **[new]**; planned elements (other changes) are dashed.
External systems: the CPQ simulator **is** the external system here; its only
counterpart is the order-intake target.

```mermaid
graph TD
    subgraph Callers ["Callers"]
        OP["🧑‍💻 Operator / test script<br/>(Cognito JWT, admin role)"]
        AG["🤖 future integration-onboarding agent<br/>change 7 — planned"]
    end

    subgraph NewSim ["☁️ Galaxy-dev-CpqSimulator — [new]"]
        SAPI["🌐 galaxy-dev-cpq-simulator<br/>API Gateway HTTP API<br/>base path /_sim/cpq"]
        SFN["🧩 cpq-simulator Lambda<br/>Python 3.13, galaxy_common"]
        SDB[("⚡ cpq-simulator-state<br/>DynamoDB: config · templates · submissions<br/>on-demand + TTL")]
    end

    subgraph NewStub ["☁️ Galaxy-dev-OrderIntakeStub — [new, test-scoped]"]
        TAPI["🌐 stub order-intake API<br/>POST /productOrder (TMF622)"]
        TFN["🧩 stub-intake Lambda<br/>idempotent handler + minimal validation"]
        TQ[["📥 SQS order-intake queue<br/>(async channel)"]]
        TDB[("⚡ stub-orders<br/>DynamoDB: accepted orders + idempotency")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users (+ admin role)"]
        SEC["🔒 Secrets Manager<br/>cpq-simulator M2M client secret"]
        CI["🪪 Galaxy-dev-ComponentIdentities<br/>[additive: cpq-simulator client]"]
    end

    subgraph Planned ["Planned — other changes"]
        PO["📥 product-ordering<br/>change 4 — the real target"]
        HUBREG["🔌 integration-hub registry<br/>change 7 — points at the simulator URL"]
    end

    OP -->|HTTPS + Bearer JWT| SAPI
    AG -.->|planned: MCP tools via AgentCore Gateway| SAPI
    SAPI -->|proxy| SFN
    SFN -->|JWT verify JWKS RS256| COG
    SFN -->|admin role check| SFN
    SFN -->|get/put config, templates, submissions| SDB
    SFN -->|token exchange, secret read| SEC
    SFN -->|"sync: POST /productOrder<br/>+ Idempotency-Key + M2M Bearer"| TAPI
    SFN -->|"async: SendMessage<br/>same body + attributes"| TQ
    TAPI --> TFN
    TQ --> TFN
    TFN --> TDB
    CI -.->|deploys: provisions M2M client + secret| SEC
    CI -.->|deploys: client id → GALAXY_CPQ_M2M_CLIENT_ID| SFN
    TAPI -.->|change 9 repoints target config| PO
    HUBREG -.->|change 7: registry entry by URL| SAPI

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class SAPI,SFN,SDB,TAPI,TFN,TQ,TDB new
    class COG,SEC,CI existing
    class PO,HUBREG planned
```

**Deployment view.** Two new stacks plus one additive registry entry, in this
deploy order:

```text
Foundation → Identity → ComponentIdentities → CpqSimulator → OrderIntakeStub
```

- **`Galaxy-dev-ComponentIdentities`** (additive) — gains a `cpq-simulator`
  entry; provisions `galaxy-dev-cpq-simulator-m2m` + secret (D8).
- **`Galaxy-dev-CpqSimulator`** (new) — the control API, router Lambda,
  run-state table and template seed (D1, D2, D9). No dependency on any
  component stack: the target is runtime configuration, not a deploy-time
  wiring, which is exactly what makes the change-9 repoint and the change-7
  registry swap configuration-only.
- **`Galaxy-dev-OrderIntakeStub`** (new, test-scoped) — the stub receiver
  (D6): API Gateway + Lambda + SQS queue + recorder store. Deployed after the
  simulator only so smoke tests can point one at the other.

Everything is `us-east-2`, profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` / `GalaxyQueue` constructs.
No VPC anywhere.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `simulators/cpq` **[new]** | Submit TMF622 orders (sync + async) from seeded templates; idempotent submission and retry with stable keys; scripted deterministic scenarios; configurable latency/failure/retry/target without redeploy; admin-protected control API; submission history with reset/seed | TMF622 v5 **as client** — `ProductOrder` create, `cancelProductOrder`, revision (supplement) referencing an in-flight order; own control API in TMF630 style (`/_sim/cpq`) | `simulators` |
| Order-intake stub **[new, test-scoped]** | Contract-conformant stand-in for the product-ordering edge: idempotent accept (key + `externalId`), minimal validation → TMF 400, 201 `acknowledged`, async channel recorder | TMF622 v5 (server side, minimal) | — (test fixture) |
| `identity-access` (delivered) | JWT authentication; the `admin` role gate; M2M client registry host (ComponentIdentities) | TMF672-shaped (role directory, consumed) | `identity-access` |
| `product-ordering` (change 4, planned) | **The real target:** accepts what the simulator sends; decides the async channel; lists the simulator's M2M client in its audience | TMF622 (its own API) | `product-ordering` |
| `integration-hub` (change 7, planned) | **Future consumer:** registry entry pointing at the simulator URL; CPQ system onboarding | TMF652/TMF640 southbound (not applicable to CPQ — CPQ is northbound) | `integration-hub` |

### Key flows

**Flow 1 — Sync path: happy submission, then duplicate (idempotency).**

```mermaid
sequenceDiagram
    participant OP as 🧑‍💻 Operator (admin JWT)
    participant API as 🌐 galaxy-dev-cpq-simulator
    participant FN as 🧩 cpq-simulator Lambda
    participant DB as ⚡ cpq-simulator-state (DynamoDB)
    participant SEC as 🔒 Secrets Manager / Cognito
    participant TGT as 📥 order-intake target (stub → change 4)

    OP->>API: POST /_sim/cpq/submissions {templateId, channel: sync}
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: verify JWT (RS256, cached JWKS)
    alt token missing/invalid
        FN-->>OP: 401 TMF Error, nothing recorded
    end
    FN->>FN: admin role check
    alt not admin
        FN-->>OP: 403 TMF Error, nothing recorded
    end
    FN->>DB: load config (target, scenario, seed, retry policy)<br/>+ write submission record (status: pending) BEFORE any call
    FN->>DB: load template, build ProductOrder (externalId, Idempotency-Key,<br/>3× place, items with action, relatedParty, billingAccount, dates)
    FN->>SEC: client-credentials token for the target (secret read)
    FN->>TGT: POST /productOrder + Idempotency-Key + externalId + Bearer
    TGT-->>FN: 201 ProductOrder {id: po-1, state: acknowledged}
    FN->>DB: update record (status: completed, 201, order id po-1, attempts: 1)
    FN-->>OP: 201 submission record (TMF630 shape)

    Note over OP,TGT: duplicate — same Idempotency-Key re-submitted
    OP->>API: POST /_sim/cpq/submissions (same key, same externalId)
    FN->>TGT: POST /productOrder (same key)
    TGT-->>FN: original 201, order id po-1 (target dedupes, no second order)
    FN-->>OP: 201 record referencing po-1
```

**Flow 2 — Async path: same order over the queue channel.**

```mermaid
sequenceDiagram
    participant OP as 🧑‍💻 Operator (admin JWT)
    participant FN as 🧩 cpq-simulator Lambda
    participant DB as ⚡ cpq-simulator-state
    participant Q as 📥 SQS order-intake channel
    participant REC as 🧩 stub recorder consumer

    OP->>FN: POST /_sim/cpq/submissions {templateId, channel: async}
    FN->>FN: auth + admin check (as flow 1)
    FN->>DB: write submission record (channel: async, pending)
    FN->>FN: build the SAME ProductOrder from the SAME template<br/>same externalId + Idempotency-Key
    FN->>Q: SendMessage — body = ProductOrder JSON,<br/>attributes: externalId, Idempotency-Key, X-Correlation-Id
    Q-->>FN: accepted (message id)
    Q->>REC: delivered
    REC->>REC: idempotent handler — same externalId as a prior sync<br/>submission → returns the original result, no second order
    FN->>DB: update record (accepted, channel marker, message id)
    FN-->>OP: 201 submission record
```

The async record carries the channel marker and the acceptance result; the
target-side outcome (order created or original returned) is the target's
business — the simulator records what it observed (delivery accepted), and the
`externalId`/`Idempotency-Key` identity guarantee is what makes the target see
exactly one order (spec: "Same order over both channels keeps one identity").

**Flow 3 — Main failure paths (injection, rejection, auth).**

```mermaid
sequenceDiagram
    participant OP as 🧑‍💻 Operator (admin JWT)
    participant FN as 🧩 cpq-simulator Lambda
    participant DB as ⚡ cpq-simulator-state
    participant TGT as 📥 order-intake target

    Note over OP,TGT: A — downstream-error: target 5xx/timeout, retry per policy
    OP->>FN: submission, scenario downstream-error (failure rate 100%)
    FN->>DB: record (pending)
    FN->>FN: seeded RNG from (seed, scenario, counter) → attempt 1 fails
    FN->>TGT: attempt 1 (same externalId + Idempotency-Key)
    TGT--xFN: 503 / timeout
    FN->>FN: backoff per retry policy (bounded, D3)
    FN->>TGT: attempt 2 — SAME key
    TGT-->>FN: 201 (or all attempts fail → record final outcome)
    FN->>DB: record final outcome + attempt count
    FN-->>OP: 201 submission record

    Note over OP,TGT: B — invalid-payload: target rejects, NO retry
    FN->>TGT: submission built from the invalid-payload template variant
    TGT-->>FN: 400 TMF Error naming the offending item
    FN->>DB: record rejection with the error body, retry policy NOT applied<br/>(4xx validation is non-retryable)
    FN-->>OP: 201 submission record (status: rejected, 400 body)

    Note over OP,TGT: C — control-API auth and config guards
    OP->>FN: any /_sim/cpq/* without token
    FN-->>OP: 401 TMF Error, no state change
    OP->>FN: any /_sim/cpq/* as customer-project-manager
    FN-->>OP: 403 TMF Error, scenario/config unchanged
    OP->>FN: PUT config {failureRate: 150}
    FN-->>OP: 400 TMF Error, previous config remains in effect
    OP->>FN: PUT config {targetUrl: "https://169.254.169.254/..."}
    FN-->>OP: 400 TMF Error, private/metadata ranges rejected (SSRF guard)
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | — none — | — | — | The simulator emits no events (spec scenario "Submission publishes no hub event"); order-intake events (`ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`) belong to product-ordering, change 4 |
| Consumed | — none — | — | — | The simulator consumes no events; it is a pure client |

No outbox, no hub registration, no AsyncAPI contract for this change.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `cpq-simulator-state` — `CONFIG#current` (scenario, seed, latency, failure rate, retry policy, target URL, channel mode) | `simulators/cpq` | single item; every change validated before write (invalid → 400, previous value kept) |
| `cpq-simulator-state` — `TEMPLATE#<id>` (TMF622 ProductOrder documents) | `simulators/cpq` | seeded at deploy (D9); data, not code |
| `cpq-simulator-state` — `SUBMISSION#<id>` (externalId, scenario, channel, request payload, response status, order id, attempt count, timestamps) | `simulators/cpq` | written before first attempt, updated per attempt; TTL; time-ordered GSI for the paginated collection; reset deletes all |
| `stub-orders` (accepted orders + idempotency records) | Order-intake stub (test fixture) | mirrors product-ordering's dedupe contract minimally; retired when change 4 lands |
| M2M client secret | `identity-access` / ComponentIdentities | provisioned by the registry stack; read by the simulator at submission time; never recorded in submissions or logs |
| Cognito pool, `admin` role | `identity-access` | consumed as-is; no new role, no policy edits |

**Read models / projections:** none. The submission history **is** the
simulator's own read model, served directly from its store.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Order-intake target — sync | outbound | sync REST `POST /productOrder` (TMF622), configurable URL | M2M client credentials (dedicated client, D8) | The submission itself; retries per policy with the same key; 4xx non-retryable, 5xx/timeout retryable |
| Order-intake target — async | outbound | SQS `SendMessage` (default) or EventBridge (config), configurable target | IAM (queue/bus policy) | Same body + identity attributes; delivery acceptance recorded |
| Cognito | outbound | HTTPS (JWKS) | — | Delivered authN pattern; admin-role gate on the control API |
| Secrets Manager | outbound | `GetSecretValue` | IAM, scoped to the simulator's secret path | M2M token exchange at submission time |
| product-ordering (change 4) | inbound (planned) | becomes the target via config repoint (change 9) | lists the simulator's M2M client in its audience | No seam needed in this change — the target is pure runtime config |
| integration-hub (change 7) | inbound (planned) | registry entry pointing at the simulator URL | — | The simulator's own API is TMF630-styled so the registry can describe it |
| Callbacks | — | — | — | **None.** CPQ is a client; it receives no callbacks (that pattern arrives with the fulfillment simulators, change 8) |

### Agents and MCP

None in this change (proposal scope). The seam: the published control-API
contract (`contracts/openapi/simulators/cpq.yaml`) is the future MCP tool
surface via AgentCore Gateway, and a future integration-onboarding agent
(change 7) would use it to drive scenario setup during the live-onboarding
demo. The contract is therefore kept strictly TMF630-conformant so it doubles
as the tool schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → simulator API Gateway (auth is
  handler-side so 401s keep the TMF `Error` body — the delivered pattern);
  (2) simulator Lambda → target endpoint (outbound HTTPS/SQS, M2M or IAM);
  (3) simulator Lambda → Cognito JWKS / Secrets Manager (AWS-internal);
  (4) target → stub recorder (test-scoped, same trust zone as the platform).
- **AuthN/AuthZ (control API):** Cognito JWT, RS256 against cached JWKS,
  `token_use=access`; missing/invalid → 401; authenticated non-admin → 403;
  both TMF-shaped, no state change (D7). The `admin` role is the delivered
  gate; no new role or Cedar policy.
- **Outbound identity:** dedicated M2M client (D8); secret only in Secrets
  Manager, never in code, config, submission records or logs; token fetched at
  submission time, never stored.
- **SSRF-shaped surface (flagged):** the target URL is admin-configurable.
  Mitigation: `https`-only; reject private, loopback, link-local, unique-local
  and metadata (`169.254.169.254`) ranges on every config write and every
  submission; the stub and the future product-ordering endpoint are public
  API Gateway URLs, so no legitimate target is blocked. A host allow-list is
  available as a config knob if the reviewer prefers it.
- **Input validation:** every control-API payload validated at the boundary
  (Pydantic v2); invalid config → TMF 400 with the previous config kept;
  scenario scripts are validated data, never executable input.
- **Data classification:** templates and submissions are synthetic demo data —
  no PII, no customer data. The recorded request payload is the built template
  (synthetic); the M2M token and secret are never recorded. Redaction applies
  to logs as platform-wide.
- **Idempotency:** submissions carry a stable `externalId` + `Idempotency-Key`;
  retries reuse them, so a target that dedupes sees exactly one order.

### NFRs

- **Latency (control API):** p95 ≤ 500 ms for config/scenario/history calls
  (single-digit-ms DynamoDB operations, one JWKS-cached JWT verification).
  Submission calls add the target round-trip plus any **injected** latency
  (bounded per D3) — injection is the feature, not a defect.
- **Showcase volumes:** dozens of submissions per demo run; ≤ 10,000
  submission records retained (TTL + reset); ≤ 50 templates. Trivial for
  on-demand DynamoDB; no batching, caching or partitioning needed.
- **Availability:** no singletons, no always-on compute; Lambda and DynamoDB
  are multi-AZ; a target outage is the *scenario*, not an availability
  incident — the simulator records it and retries per policy.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, DynamoDB
  on-demand (simulator state + stub store), SQS (stub channel), Secrets
  Manager (one secret, ~$0.40/month — the accepted ADR-0003 category),
  Cognito. `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** no VPC-bound service anywhere; SQS and HTTPS targets are
  reached without a VPC.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per deployable unit (`CpqSimulator`,
  `OrderIntakeStub`) plus the additive ComponentIdentities entry; shared
  `GalaxyPythonFunction` / `GalaxyHttpApi` / `GalaxyQueue` constructs;
  `cdk-nag` clean; tagged `project=galaxy`, `env=dev`, `component=<stack>`;
  deploy order Foundation → Identity → ComponentIdentities → CpqSimulator →
  OrderIntakeStub.
- **IAM:** service/execution roles only, least privilege per function (DynamoDB
  on the simulator's own table, Secrets Manager `GetSecretValue` scoped to the
  simulator's secret path, SQS `SendMessage` on the stub channel, Cognito JWKS
  fetch); no IAM users, no roles assigned to team members.

### For detailed design

The technical designer must answer:

1. The control-API contract (`contracts/openapi/simulators/cpq.yaml`): resource
   names and paths under `/_sim/cpq`, operations (scenario select, config
   get/put, submission trigger, submission get/list with `offset`/`limit` +
   `X-Total-Count`/`X-Result-Count`, reset, seed), `fields=` allow-lists, and
   the TMF `Error` code/reason catalogue (401/403/400/404 cases).
2. DynamoDB key schema for `cpq-simulator-state` (PK/SK, the time-ordered GSI,
   TTL attribute) and for `stub-orders`; item shapes for config, template and
   submission records.
3. The scenario-script schema: how a scenario expresses its submission
   sequence (single vs double submission for `duplicate-submission`, the
   reference-order parameter for `revision`/`cancellation`, the injection
   policy for `slow`/`downstream-error`), and the exact seeded-RNG derivation
   `(seed, scenario, counter)` → failure/latency decisions, including how
   "same seed replays identically" is asserted in tests.
4. Template seed mechanism (CFN Provider onEvent per m-0120 vs lazy seed on
   first use) and the walking-skeleton template set (three-site happy,
   invalid-payload variant, revision/cancellation reference shapes).
5. Retry-policy shape (max attempts, initial interval, backoff, non-retryable
   classes) and the D3 caps as concrete config bounds; Lambda timeout choice.
6. Async channel config shape (mode, target URL/ARN, kind `sqs|eventbridge`)
   and the message attribute contract (externalId, Idempotency-Key,
   X-Correlation-Id).
7. Stub receiver scope: minimal validation rules that produce a TMF 400
   naming the offending item (enough for `invalid-payload`), the dedupe store
   shape, and its CDK placement (test-scoped stack vs fixture excluded from
   main synth).
8. SSRF guard implementation: reuse of any existing py-common URL validation
   or a small local helper; where the check runs (config write + submission).
9. ComponentIdentities additive change: the `cpq-simulator` entry shape and
   the env wiring (`GALAXY_CPQ_M2M_CLIENT_ID` or equivalent) for the simulator
   Lambda.
10. Test hooks: determinism test (same seed → same recorded pattern), the
    idempotency tests against the stub, and the contract test plan (Schemathesis
    against `cpq.yaml`).

## Detailed design

<!-- Owned by the technical-designer (LLD stage). Placeholder. -->