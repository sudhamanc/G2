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

*(Owned by the **technical-designer**, LLD stage. Answers the ten question
groups the HLD listed under "For detailed design", resolves the HLD's
contract-stage open questions, and is the buildable source for `tasks.md`.
Contract: `contracts/openapi/simulators/cpq.yaml` — lints clean with the
Redocly CLI (0 errors, 0 warnings). No AsyncAPI contract: the simulator emits
no events (HLD D10).)*

**Question map** (HLD "For detailed design" → section):

| # | Question | Section |
|---|---|---|
| 1 | Control-API contract shape | §1 |
| 2 | DynamoDB key schemas + item shapes | §2 |
| 3 | Scenario-script schema + seeded-RNG derivation | §3 |
| 4 | Template seed mechanism + template set | §4 |
| 5 | Retry-policy shape + D3 caps + Lambda timeout | §5 |
| 6 | Async channel config + message attributes | §6 |
| 7 | Stub receiver scope | §7 |
| 8 | SSRF guard | §8 |
| 9 | ComponentIdentities additive entry + env wiring | §9 |
| 10 | Test hooks | §10 |

### 1. Contracts

**File (new):** `contracts/openapi/simulators/cpq.yaml` — OpenAPI 3.1, the CPQ
simulator's control API + submission-history resources, base path `/_sim/cpq`,
TMF630-conformant (identity fields, `offset`/`limit` + `X-Total-Count` /
`X-Result-Count`, `fields=`, the TMF `Error` schema, `Idempotency-Key` on
commands, `X-Correlation-Id` on every request/response). Kept strictly
conformant so it doubles as the future AgentCore Gateway MCP tool surface
without rework (HLD "Agents and MCP").

**Operations (11):**

| Operation | Method + path | Idempotency-Key | Notes |
|---|---|---|---|
| `getConfig` | `GET /config` | n/a (read) | current run configuration |
| `putConfig` | `PUT /config` | optional (state-idempotent) | closed payload; invalid → 400, previous kept |
| `selectScenario` | `PUT /scenario` | optional | `{scenario}`; unknown → 400 |
| `listScenarios` | `GET /scenarios` | n/a (read) | the seven seeded scenario scripts |
| `listOrderTemplate` | `GET /templates` | n/a (read) | paging + `fields=` |
| `getOrderTemplate` | `GET /templates/{id}` | n/a (read) | unknown → 404 |
| `createSubmission` | `POST /submissions` → `201` + `Location` | **required** | the submission trigger |
| `listSubmission` | `GET /submissions` | n/a (read) | paging + `fields=` + filters |
| `getSubmission` | `GET /submissions/{id}` | n/a (read) | unknown → 404 |
| `resetSimulator` | `POST /reset` | optional | clear history + restore seeded state |
| `seedSimulator` | `POST /seed` | optional | idempotent (re)create seeded data |

**Resource-shape decisions (resolves HLD Open Question 1):**

- **Two-layer idempotency.** `POST /submissions` requires an
  `Idempotency-Key` for the **control command** (AGENTS.md §8.2; a duplicate
  control call returns the original record via the delivered
  `IdempotencyGateway`, principal-scoped). The submission **itself** carries a
  separate target-facing `externalId` + `Idempotency-Key` to the order-intake
  target (the spec's idempotency requirement). The two are distinct and both
  documented in the contract.
- **`fields=` allow-lists:** every attribute of `Submission` (including nested
  `request`, `responseBody`, `attemptLog`) and of `OrderTemplate` (including
  nested `productOrder`); an unknown attribute → TMF `400`.
- **Closed payloads:** `SimulatorConfigUpdate`, `ScenarioSelection` and
  `SubmissionCreate` are `additionalProperties: false`; the server-managed
  `submissionCounter` and identity fields are rejected on `PUT /config` (400
  naming the key), mirroring the product-catalog merge-patch convention.
- **TMF622 subset schemas.** `ProductOrder`, `CancelProductOrder` and their
  sub-schemas (`ExternalIdentifier`, `ProductOrderItem`, `Product`,
  `ProductSpecificationRef`, `Characteristic`, `Place`, `RelatedParty`,
  `PartyRef`, `BillingAccountRef`, `OrderRelationship`, `ProductOrderRef`,
  `TaskState`) are the **TMF622 v5.0.0-shaped subset** the simulator builds and
  records — field names, types and shapes taken from the published
  `TMF622-ProductOrdering-v5.0.0.oas.yaml`. They declare no `required` beyond
  the `@type` discriminator (TMF622 itself declares none), so a recorded
  submission's request body is a valid instance of the published TMF622 schema
  (spec scenario "Order payloads conform to the TMF622 schema"). The
  simulator's builder always populates `externalId`, `productOrderItem[]` with
  an `action`, `place[]`, `relatedParty[]` and `billingAccount` (spec
  requirement); that obligation is runtime behaviour, not a schema constraint.
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the
  TMF API version is carried by the target paths the simulator calls
  (`/tmf-api/productOrderingManagement/v5/...`), per the delivered convention.
  Breaking changes to this contract require a new OpenSpec change.

**Error catalogue** (the TMF `Error` `code`/`reason` set — full table in
§Error model): `400 InvalidInput`, `400 MissingIdempotencyKey`,
`400 TargetNotConfigured`, `401 Unauthorized` (delivered auth reasons),
`403 Forbidden`, `404 NotFound`, `503 CommandInProgress` / `ServiceUnavailable`,
`500 InternalServerError`.

### 2. Data model

No DSQL in this change — the simulator's run state is ephemeral, single-reader,
resettable data (ADR-0008 decision 2), so it lives in **two simulator-owned
DynamoDB tables** (on-demand, TTL). No migrations, no OCC machinery, idle cost
≈ $0.

#### 2a. `cpq-simulator-state` (simulator run state)

Single table, on-demand, PK `pk` (S) / SK `sk` (S). Item types:

| `pk` | `sk` | `entity` | Contents | TTL |
|---|---|---|---|---|
| `CONFIG#current` | `META` | `CONFIG` | the run configuration + `submissionCounter` | none |
| `TEMPLATE#<id>` | `TEMPLATE` | `TEMPLATE` | a seeded order template | none |
| `SCENARIO#<name>` | `SCENARIO` | `SCENARIO` | a seeded scenario script | none |
| `SUBMISSION#<id>` | `SUBMISSION` | `SUBMISSION` | a submission record | `ttl` (30 days) |

- **GSI `gsi1`** — PK `entity` (S), SK `created_at` (N, epoch millis):
  the time-ordered index for the paginated submission collection (query
  `entity = SUBMISSION`, `ScanIndexForward = false` for newest-first).
  `X-Total-Count` is a second query on the same GSI with `Select = COUNT`
  (an indexed count — no drift against a stored counter). `offset`/`limit`
  are applied in code after the query (query `limit = offset + limit`, skip
  `offset` in code) — demo-scale volumes (≤ 10,000 records, HLD NFRs), so no
  native-offset machinery is needed.
- **TTL** attribute `ttl` (epoch seconds) on `SUBMISSION` items only, set to
  `now + 30 days` at write; DynamoDB expires them. `CONFIG`/`TEMPLATE`/
  `SCENARIO` items carry no TTL (they are the seeded state). Reset deletes all
  `SUBMISSION` items and restores `CONFIG`.
- **Config item** (`CONFIG#current` / `META`): the `SimulatorConfig` fields
  (`scenario`, `seed`, `latencyMs`, `failureRate`, `readTimeoutMs`,
  `retryPolicy`, `targetUrl`, `channel`) plus the server-managed
  `submissionCounter` (integer) and `updatedAt`. **Atomic partial updates, no
  OCC:** `PUT /config` issues an `UpdateExpression` setting only the config
  fields (never touching `submissionCounter`); the submission trigger issues
  `SET submissionCounter = if_not_exists(submissionCounter, :zero) + :one`
  with `ReturnValues = ALL_NEW` — an atomic DynamoDB counter that returns the
  new value, so concurrent triggers cannot lose an increment and no
  read-modify-write race exists.
- **Template item** (`TEMPLATE#<id>`): `id`, `name`, `description`,
  `productOrder` (the TMF622 document with `{{externalId}}` /
  `{{relatedOrderId}}` placeholders), `createdAt`, `entity`, `pk`, `sk`.
- **Scenario item** (`SCENARIO#<name>`): the scenario-script fields of §3.
- **Submission item** (`SUBMISSION#<id>`): the `Submission` record fields of
  §1 (contract), plus `entity`, `pk`, `sk`, `ttl`. `id` is a `uuid4`
  (the contract's `sub-0000-0001` examples are illustrative). Written once
  (`PutItem`, `status: pending`) **before the first attempt**, then updated
  per attempt and finalised (`UpdateExpression`) — single writer per
  submission (the trigger's Lambda invocation), so no race.

#### 2b. `stub-orders` (stub receiver dedupe store — test fixture)

Single table, on-demand, PK `pk` (S) / SK `sk` (S), TTL 30 days:

| `pk` | `sk` | Contents |
|---|---|---|
| `IDEM#<idempotencyKey>` | `RESULT` | `{responseStatus, responseBody, orderId, externalId, createdAt}` — the original result to replay |
| `EXTERNAL#<externalId>` | `ORDER` | `{orderId, idempotencyKey, createdAt}` — the natural-key record |
| `CANCEL#<cancelId>` | `CANCEL` | `{productOrderId, cancellationReason, state, createdAt}` — cancellation records |

Dedupe lookup order on `POST /productOrder`: `IDEM#<key>` → replay the
original result; else `EXTERNAL#<ext>` → replay the original result; else
create the order and write **both** records. The async recorder consumer uses
the same handler (one idempotent handler for both entries, per the
product-ordering baseline).

**OCC hot spots and retry strategy:** none — DynamoDB atomic partial updates
(the config counter) and single-writer-per-item writes (submission records,
stub records) mean no serialization conflicts and no OCC retry loop. The
shared `galaxy-idempotency` table is **not** used by the simulator's own
control-command idempotency beyond what the delivered `IdempotencyGateway`
already provisions (the gateway owns its table access).

### 3. Domain model — scenario scripts, seeded RNG, retry, builder

Pure modules (`domain.py`) — no I/O, fully unit-testable.

#### 3.1 Scenario-script schema (question 3)

Each scenario is a seeded, data-defined script (a `SCENARIO#<name>` item),
stored like templates (HLD D4, D9). The script describes **one submission's**
behaviour — the template, the submission kind, the identity policy, the
related-order requirement and the default injection. A "run" of a scenario is
the operator triggering submissions under it (the demo's "submitting again"
under `duplicate-submission`); one trigger produces exactly one submission
record, keeping the `Submission` resource and the `201` response clean.

```python
@dataclass(frozen=True)
class ScenarioScript:
    name: str                      # happy | invalid-payload | duplicate-submission | ...
    description: str
    template_id: str               # "" for cancellation (built from relatedOrderId)
    kind: str                      # "order" | "cancellation"
    identity: str                  # "new" | "repeat-last"
    requires_related_order_id: bool
    injection_latency_ms: int      # scenario default
    injection_failure_rate: float  # scenario default (percent)
```

The seven seeded scripts:

| name | template | kind | identity | requiresRelatedOrderId | injection (latencyMs / failureRate) |
|---|---|---|---|---|---|
| `happy` | `tpl-ott-dia-3site` | order | new | no | 0 / 0 |
| `invalid-payload` | `tpl-ott-dia-3site-invalid` | order | new | no | 0 / 0 |
| `duplicate-submission` | `tpl-ott-dia-3site` | order | **repeat-last** | no | 0 / 0 |
| `revision` | `tpl-ott-dia-revision` | order | new | **yes** | 0 / 0 |
| `cancellation` | *(none)* | **cancellation** | new | **yes** | 0 / 0 |
| `slow` | `tpl-ott-dia-3site` | order | new | no | **2000** / 0 |
| `downstream-error` | `tpl-ott-dia-3site` | order | new | no | 0 / **100** |

**Injection resolution:** the effective per-attempt latency / failure rate is
the configuration override when set (`latencyMs` / `failureRate` non-null),
else the scenario's default. This is what makes "switch to `slow`" carry the
scenario's latency (spec scenario "Live scenario switch") while "set failure
rate to 100%" (config override) applies over any scenario (the demo story).

**Identity resolution** (target-facing `externalId` + `Idempotency-Key`):

1. scenario `identity = repeat-last` → reuse the most recent prior
   `SUBMISSION`'s `externalId` + `idempotencyKey` (a GSI query, newest first);
   no prior submission → `400 InvalidInput` ("nothing to duplicate").
2. else the trigger's explicit `externalId` / `idempotencyKey` when supplied.
3. else derive deterministically: `externalId = cpq-<templateId>-<counter>`,
   `idempotencyKey = cpq-key-<templateId>-<counter>` (the atomic counter of
   §2a). Distinct templates and distinct counters give distinct identities
   (spec scenario "Different templates get distinct identities"); the same
   identity re-submitted hits the target's dedupe (spec "Duplicate submission
   returns the original result").

#### 3.2 Seeded-RNG derivation (question 3)

The exact derivation, so "same seed replays identically" is assertable:

```python
def attempt_outcome(seed: str, scenario: str, counter: int, attempt: int,
                    failure_rate_pct: float, latency_ms: int) -> AttemptOutcome:
    rng = random.Random(f"{seed}|{scenario}|{counter}|{attempt}")
    u = rng.random()                                   # uniform [0, 1)
    fails = (u * 100.0) < failure_rate_pct
    planned_latency_ms = rng.randint(0, latency_ms) if latency_ms > 0 else 0
    return AttemptOutcome(fails=fails, planned_latency_ms=planned_latency_ms)
```

- The derivation key is `f"{seed}|{scenario}|{counter}|{attempt}"` — the
  HLD's `(seed, scenario, counter)` refined with the attempt index so retries
  of one submission get **independent** draws (otherwise every attempt of a
  submission would fail or succeed identically).
- `fails` decides whether the attempt is an **injected** failure (synthetic
  503 / timeout — §5.2); `planned_latency_ms` is the deterministic injected
  latency (the attempt still sleeps this long, then proceeds).
- **No wall-clock or unseeded randomness** outside this path. The recorded
  outcome pattern — the per-attempt log (`outcome`, `responseStatus`,
  `plannedLatencyMs`, `injected`), the final `status` and `attempts` — is a
  pure function of `(seed, scenario, counter, attempt, failureRate,
  latencyMs)`.
- **How "same seed replays identically" is asserted** (question 10): reset →
  run scenario X under seed S → capture the recorded attempt logs; reset →
  run again → assert the attempt logs are **identical** (same `outcome`,
  `plannedLatencyMs`, `injected`, final `status`, `attempts`). The assertion
  is on the **recorded fields**, never wall-clock elapsed time (the sleep is
  the feature; the recorded plan is the deterministic part).

#### 3.3 Retry policy (question 5)

```python
@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int          # 1..5, default 3
    initial_interval_ms: int   # 100..10000, default 500
    backoff_coefficient: float # 1.0..3.0, default 2.0
    max_interval_ms: int       # 1000..30000, default 5000
```

- Backoff before attempt *n* (1-based): `min(initial_interval_ms ×
  backoff_coefficient^(n-1), max_interval_ms)`.
- **Retryable** (retried, same `externalId` + `Idempotency-Key`): 5xx,
  read/connect timeouts, connection errors, 429.
- **Non-retryable** (never retried): 4xx — validation and auth. A target 400
  is recorded as `status: rejected` with the target's TMF error body and the
  retry policy is **not** applied (spec scenario "Target rejects the order";
  HLD flow 3B).
- The retry loop runs inside the submission's single Lambda invocation (HLD
  D3 — synchronous, bounded).

#### 3.4 Order builder

`build_product_order(template, trigger, identity, counter) -> ProductOrder`:
deep-copy the template's `productOrder`, substitute `{{externalId}}` (the
resolved identity) and `{{relatedOrderId}}` (the trigger's
`relatedOrderId`, for the revision shape), stamp `creationDate`, and return.
For `kind = cancellation`, `build_cancel_product_order(related_order_id)`
builds a `CancelProductOrder` `{productOrder: {id, @type: ProductOrderRef},
cancellationReason: "customer-requested", state: "acknowledged"}` in code (the
cancellation shape is fixed and small — not a template). The builder is pure
and unit-tested.

### 4. Template seed mechanism and template set (question 4)

**Mechanism: CFN Provider onEvent** (the delivered m-0120 precedent —
`service-catalog`'s `ContentSeedProvider`), **not** lazy seed-on-first-use.
The `Galaxy-dev-CpqSimulator` stack carries a `SeedFunction` +
`Custom::GalaxyCpqSimulatorSeed` that **get-or-creates** the `CONFIG#current`,
the seven `SCENARIO#<name>` and the three `TEMPLATE#<id>` items idempotently
at deploy time (get-or-create by `pk`; an existing item is never overwritten,
so a redeploy cannot wipe an operator's configuration). Lazy seeding would
defer any seed failure to the first submission — worse for the demo and for
smoke. `POST /seed` re-runs the same get-or-create logic (manual equivalent);
`POST /reset` clears submissions and re-runs it.

**Walking-skeleton template set** (the "OTT Security + DIA bundle"):

| id | shape |
|---|---|
| `tpl-ott-dia-3site` | three-site happy order: 3 `place` entries (one per site), `productOrderItem[]` with `action: add`, product refs with `productCharacteristic[]`, `relatedParty[]` (customer), `billingAccount`, `requestedStartDate` / `requestedCompletionDate`, `externalId` array |
| `tpl-ott-dia-3site-invalid` | same, but one `productOrderItem` **omits `product`** — trips the stub's minimal validation → TMF 400 naming the item (spec scenario "Invalid-payload scenario") |
| `tpl-ott-dia-revision` | `productOrderItem[]` with `action: modify` and an `orderRelationship` carrying `{{relatedOrderId}}` — the revision/supplement shape |

Cancellation needs no template (§3.4 — built in code from `relatedOrderId`).
New order shapes are new template rows, not code (the catalog-driven
principle).

### 5. Submission execution — target client, injection, async channel

#### 5.1 Sync path

`POST /submissions` (one Lambda invocation, HLD D3):

1. auth + admin gate (§4 handlers);
2. load config + scenario script; resolve effective latency / failure rate /
   identity (§3.1);
3. **write the submission record** (`status: pending`) **before** the first
   attempt (history survives a timeout);
4. atomically increment `submissionCounter`;
5. run the attempt loop (§5.2) — build the order (§3.4), fetch the M2M token
   (§9), call the target, apply injection, retry per policy (§3.3);
6. finalise the record (`status`, `responseStatus`, `responseBody`, `orderId`,
   `attempts`, `attemptLog`);
7. return `201` with the record (the `status` carries the outcome regardless
   of the target's verdict — HLD flow 3B returns `201` for a rejection too).

The target URL is `<targetUrl>` + the fixed TMF630 paths
`/tmf-api/productOrderingManagement/v5/productOrder` (order) and
`/tmf-api/productOrderingManagement/v5/cancelProductOrder` (cancellation).
The config carries only the **base** URL; the TMF630 resource paths are
appended by the simulator. The stub serves those paths, and the real
product-ordering (change 4) will use the same TMF630 base path (AGENTS.md
§8.1), so the change-9 repoint is a base-URL change only.

#### 5.2 Injection (the `slow` / `downstream-error` mechanics)

The seeded RNG (§3.2) decides each attempt's outcome **before** the real call:

- **Injected failure** (`fails = true`): the attempt fails as a synthetic
  downstream error — a `503` (or, for the timeout variant, a sleep past
  `readTimeoutMs` then a timeout) — **without** a real HTTP call. The attempt
  is recorded `injected: true` with the synthetic status. This is what makes
  the failure pattern **deterministic under the seed** (a real flaky target
  could not replay identically) and is the simulator's job: it *simulates* a
  failing downstream. The record's `responseStatus` carries the synthetic
  status; the target sees only the attempt the RNG marks successful (so a
  deduplicating target still sees exactly one order — the idempotency demo).
- **Injected latency** (`planned_latency_ms > 0`): the attempt sleeps the
  planned latency, then proceeds to the real call (the `slow` scenario — a
  real call with injected delay).
- The attempt loop: attempt 1..`maxAttempts`; a retryable failure sleeps the
  backoff (§3.3) and retries with the **same** `externalId` +
  `Idempotency-Key`; a non-retryable 4xx stops immediately (`rejected`);
  exhaustion → `failed`. Every attempt is appended to `attemptLog`.

#### 5.3 Async channel (question 6)

Config shape (§1 `ChannelConfig`): `{"mode": "sync"}` or
`{"mode": "async", "kind": "sqs" | "eventbridge", "target": "<queue URL | bus ARN>"}`.
Validation: `async` requires `kind` + `target`; `sync` forbids them;
`kind = sqs` → a valid SQS queue URL matching
`^https://sqs\.[a-z0-9-]+\.amazonaws\.com/\d{12}/[A-Za-z0-9._-]+$`;
`kind = eventbridge` → a valid bus ARN matching
`^arn:aws:events:[a-z0-9-]+:\d{12}:event-bus/[A-Za-z0-9._-]+$`. A
non-matching target is rejected with a TMF `400` at config time (fail-fast;
the IAM queue-scoped grant is the backstop).

The async message carries the **same** `ProductOrder` body, `externalId` and
`Idempotency-Key` (HLD D5):

- **SQS** (`SendMessage`): `MessageBody` = the `ProductOrder` JSON;
  `MessageAttributes` = `{externalId: StringValue, "Idempotency-Key":
  StringValue, "X-Correlation-Id": StringValue}`. The record marks
  `channel: async`, `responseStatus` = the acceptance, `responseBody` = an
  `AsyncAcceptance` `{channel, accepted, messageId, acceptedAt}`, `orderId`
  = null (the target-side outcome is the target's business — the simulator
  records what it observed: delivery accepted).
- **EventBridge** (`PutEvents`): `DetailType` =
  `cpq-simulator.ProductOrderSubmission` (a **delivery transport**, not a hub
  event — the simulator emits no hub events, D10), `Detail` =
  `{productOrder, externalId, idempotencyKey, correlationId}`, `DetailType`
  names the submission.

The stub wires the **SQS** channel (queue + recorder consumer, §7); the
EventBridge kind is config-validated and unit-tested against a fake client
(no integration leg — the stub does not wire it).

### 6. CDK stack and deployment wiring

Two new stacks plus one additive registry entry. Deploy order (stack
dependency):

```text
Foundation → Identity → ComponentIdentities → CpqSimulator → OrderIntakeStub
```

All `us-east-2`, profile `aws-toolkit`, tagged `project=galaxy`, `env=dev`,
`component=<stack>`, `cdk-nag` clean, via the shared `GalaxyPythonFunction` /
`GalaxyHttpApi` constructs. No VPC anywhere.

#### 6a. `Galaxy-dev-ComponentIdentities` (additive — question 9)

`infra/lib/component-identities-stack.ts` gains a **`SIMULATOR_REGISTRY`**
list — client-side identities, kept **separate** from `PUBLISHER_REGISTRY` so
the simulator's client id is **not** folded into the hub's
`GALAXY_AUTH_AUDIENCE` (the simulator publishes nothing, D10; adding it to the
hub audience would grant an unneeded publish privilege). One entry:

```ts
{ component: 'cpq-simulator',
  clientName: 'galaxy-dev-cpq-simulator-m2m',
  secretName: 'galaxy/dev/cpq-simulator/m2m-client-secret' }
```

The **same** delivered `m2m-provisioner` asset + `cr.Provider` provisions it
(get-or-create by client name; the secret is written straight to Secrets
Manager, only the client id returned — ADR-0004). The provisioner's IAM
secret-path grant covers the new path. New output `SimulatorClientIds`
(component → client id map). **Env wiring:** the simulator stack consumes
`cpqSimulatorClientId` → `GALAXY_CPQ_M2M_CLIENT_ID`; the stub stack consumes
the same client id → its `AuthConfig` audience.

#### 6b. `Galaxy-dev-CpqSimulator` (new)

`infra/lib/cpq-simulator-stack.ts`. Props: `userPoolId`, `userPoolArn`,
`authTokenEndpoint` (Identity outputs), `webClientClientId` (Identity output —
the control-API audience), `cpqSimulatorClientId` (ComponentIdentities
output — consumed, not provisioned).

| Construct | Notes |
|---|---|
| `CpqSimulatorApiFunction` | `GalaxyPythonFunction` (entry `simulators/cpq`, handler `cpq_simulator.router.handler`), **timeout 300 s** (§5). Env: `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (= `webClientClientId`), `GALAXY_AUTH_TOKEN_ENDPOINT`, `CPQ_STATE_TABLE_NAME`, `GALAXY_CPQ_M2M_CLIENT_ID`, `GALAXY_CPQ_M2M_SECRET_NAME` |
| `CpqSimulatorApi` | `GalaxyHttpApi` (`galaxy-dev-cpq-simulator`), **authorizer seam deliberately unset** (handler-side auth, D7), route `ANY /_sim/cpq/<proxy+>` → the function, default stage throttle (rate 100 / burst 50) |
| `CpqSimulatorStateTable` | DynamoDB on-demand, PK `pk` / SK `sk`, GSI `gsi1` (`entity` + `created_at`), TTL on `ttl` (§2a) |
| `SeedFunction` + `Custom::GalaxyCpqSimulatorSeed` | the §4 seed (get-or-create config + scenarios + templates); IAM: DynamoDB `GetItem`/`PutItem`/`UpdateItem`/`Query` on the state table only |
| Outputs | `ApiEndpoint`, `StateTableName`, `ApiFunctionRoleArn` (consumed by the stub for the SQS grant) |

**IAM (API function) — least privilege:** DynamoDB
`GetItem`/`PutItem`/`UpdateItem`/`Query`/`DeleteItem` on the state table;
`secretsmanager:GetSecretValue` scoped to
`secret:galaxy/dev/cpq-simulator/m2m-client-secret*`; `sqs:SendMessage`
**granted by the stub stack** (§6c — the simulator's own stack grants none);
`events:PutEvents` on `arn:aws:events:us-east-2:<account>:event-bus/*` for the
config-driven EventBridge async kind (documented `cdk-nag` IAM5 suppression —
account+region-scoped, needed because the bus ARN is runtime config). **No**
VP, **no** DSQL, **no** IAM users, no VPC.

#### 6c. `Galaxy-dev-OrderIntakeStub` (new, test-scoped — question 7)

`infra/lib/order-intake-stub-stack.ts`. Props: `userPoolId`, `userPoolArn`,
`authTokenEndpoint`, `cpqSimulatorClientId` (ComponentIdentities — the stub's
audience), `cpqSimulatorApiFunctionRoleArn` (CpqSimulator output).

| Construct | Notes |
|---|---|
| `StubIntakeApiFunction` | `GalaxyPythonFunction` (entry `tests/stubs/order-intake`, handler per §7), env: auth config (audience = `cpqSimulatorClientId`), `STUB_ORDERS_TABLE_NAME` |
| `StubIntakeApi` | `GalaxyHttpApi` (`galaxy-dev-order-intake-stub`), routes `ANY /tmf-api/productOrderingManagement/v5/<proxy+>` → the function |
| `StubOrdersTable` | DynamoDB on-demand, PK/SK, TTL (§2b) |
| `StubQueue` + `StubRecorderFunction` | SQS standard queue + a Lambda SQS event-source recorder (the async channel, §7) |
| **Cross-stack grant** | import the simulator's API-function role (`fromRoleArn`) and `queue.grantSendMessage(simulatorRole)` — the simulator's `sqs:SendMessage` on the stub channel (the HLD "AWS fit" IAM line), least-privilege via the target stack rather than an account-wide wildcard |
| Outputs | `ApiEndpoint` (the simulator's `targetUrl` points here), `QueueUrl` |

**Retirement:** the stub is test infrastructure — retired (or kept clearly
test-scoped) when change 4 lands (ADR-0008 consequence). Its code lives under
`tests/stubs/order-intake` (HLD D6); the stack is deployed to dev so the
integration tests and the demo can point one at the other.

### 7. Stub receiver scope (question 7)

`tests/stubs/order-intake` — a minimal, deployable stand-in for the
product-ordering intake edge, implementing the **published baseline**
(`openspec/specs/product-ordering`): idempotent accept on `Idempotency-Key` +
`externalId`, TMF-shaped 400 validation, 201 `acknowledged`, plus the async
channel recorder.

- **Sync `POST /tmf-api/productOrderingManagement/v5/productOrder`:**
  - auth: M2M Bearer (the simulator's dedicated client), RS256/JWKS-verified,
    audience = the simulator's client id (the stub's `AuthConfig`).
  - **Minimal validation → TMF 400 naming the offending item** (enough for
    `invalid-payload`): (1) `externalId` non-empty (an array with ≥ 1 entry
    carrying a non-empty `id`); (2) `productOrderItem[]` non-empty and every
    item carries an `action` ∈ `{add, modify, delete, noChange}` and a
    `product.productSpecification.id`; (3) `place[]` non-empty. The first
    failure → `400` with a TMF `Error` whose `message` names the offending
    item (e.g. `productOrderItem[1].product is required`).
  - On success: `201` `ProductOrder` `{id, href, @type, state: acknowledged,
    externalId}` + `Location` header.
  - **Dedupe:** on `Idempotency-Key` **and** `externalId` → return the
    original result (status + body) from `stub-orders` (§2b), no second order.
- **`POST /tmf-api/productOrderingManagement/v5/cancelProductOrder`:** `201`
  `CancelProductOrder` `{id, href, @type, productOrder: {id, @type:
  ProductOrderRef}, cancellationReason, state: acknowledged, creationDate}`;
  records the cancellation. **Minimal scope:** accepts any order reference
  (no existence/state validation — that is the real product-ordering's
  behaviour, change 4).
- **Async:** the SQS queue + `StubRecorderFunction` (SQS event source) runs
  the **same** idempotent handler (one handler for both entries, per the
  baseline) — dedupe on `externalId`, record to `stub-orders`.
- **CDK placement:** a real stack in `infra/` (§6c), deployed to dev, **not**
  excluded from the main synth — the integration tests and the demo need a
  deployed target. Retired when change 4 lands.

### 8. SSRF guard (question 8)

No existing py-common URL validation (the integration-hub SSRF guard is
change 7, not delivered), so a **small local helper**
`simulators/cpq/src/cpq_simulator/url_guard.py`:

```python
def validate_target_url(url: str) -> None:
    """Raise TmfApiError(400, InvalidInput) unless url is a safe https target."""
    # 1. scheme must be https
    # 2. host must not be an IP literal in a blocked range
    # 3. resolve the hostname (getaddrinfo); every resolved IP must be public
    #    blocked: 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16,
    #             169.254.0.0/16 (link-local + metadata 169.254.169.254),
    #             fc00::/7, ::1, fe80::/10  (ipaddress.is_private/is_loopback/
    #             is_link_local)
```

- **Where it runs:** on every config write (`PUT /config`) **and** every
  submission (defense in depth — DNS can change between config and
  submission, the hub guard's "re-check on every resolution" spirit applied
  proportionately).
- Pure function, unit-tested against the blocked ranges and a public host.
- **No host allow-list by default** — the range check is sufficient for the
  showcase (the stub and the future product-ordering endpoint are both public
  API Gateway URLs, so no legitimate target is blocked). The HLD offers a
  host allow-list as a config knob "if the reviewer prefers"; flagged for the
  security reviewer (§Security).

### 9. Outbound identity and token exchange (question 9)

The simulator authenticates to the target with its **dedicated M2M client**
(ADR-0008 decision 4, §6a):

- `GALAXY_CPQ_M2M_CLIENT_ID` (the consumed ComponentIdentities client id) +
  `GALAXY_CPQ_M2M_SECRET_NAME` (`galaxy/dev/cpq-simulator/m2m-client-secret`).
- At submission time, `m2m.py` (the delivered `event_hub/demo/m2m.py`
  pattern, parameterized): read the client secret from Secrets Manager
  (the `SecretString` **is** the secret), exchange at
  `GALAXY_AUTH_TOKEN_ENDPOINT` (client-credentials grant), cache the token
  55 min per warm environment; the secret value and the token are **never**
  logged, cached to disk, stored in a submission record or returned.
- The stub (and, in change 4, the real product-ordering) lists the simulator's
  client id in its audience, the same way the hub lists component publishers.

### 10. Test design hooks (question 10)

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — the seeded-RNG derivation (same
  `seed|scenario|counter|attempt` → same outcome; different seed → different;
  per-attempt independence), retry backoff computation, the **budget guard**
  (§5), the order builder (placeholder substitution, 3 `place` entries,
  `externalId`, item `action`; the cancellation builder), scenario-script
  validation, identity resolution (`new` / `repeat-last` / explicit),
  `url_guard.py` (each blocked range, https-only, a public host accepted);
  router dispatch; the error-mapping table (§Error model).
- **Contract** (Schemathesis against `contracts/openapi/simulators/cpq.yaml`):
  a WSGI harness wrapping the router handler with fakes — fake DynamoDB store,
  fake target client, fake token provider — the `tests/contract/identity_wsgi.py`
  pattern. Covers the 400/401/403/404 response shapes, paging headers
  (`X-Total-Count`/`X-Result-Count`), `fields=` and `Idempotency-Key` for
  every operation.
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flow
  against the deployed stack + stub with real Cognito tokens (`galaxy-admin`
  for the admin gate, `galaxy-pm` for the 403 branch): happy submission →
  `201` + `po-1` at the stub; duplicate (same target-facing key) → original
  result, **one** order at the stub; `invalid-payload` → recorded 400, no
  retry; `downstream-error` at 100% → retries with the same key, attempt count
  recorded; async mode → channel marker + acceptance recorded; config guards
  (`failureRate: 150` → 400, previous kept; `targetUrl` private range → 400);
  target repoint (stub → a second URL) with no code change; reset → empty
  collection, `X-Total-Count` 0; **determinism** (§3.2) — reset → run → reset
  → run, identical recorded attempt logs; auth — no token → 401, non-admin →
  403, admin → 200.
- **Determinism test** (the spec's "Same seed replays identically" / "Seeded
  replay is deterministic"): as §3.2 — assert on the recorded attempt logs
  (outcome, plannedLatencyMs, injected, final status, attempts), never
  wall-clock.
- **Traceability:** every one of the **27** spec-delta scenarios (across the 8
  requirements) maps to at least one test above; the matrix lands in
  `factory/test-report.md` (test-engineer).

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — the simulator is plain event-driven Lambdas (no
  durable executions, no callbacks, no PONR/jeopardy/rollover concerns; those
  are orchestration's, change 5+). The seam: the submission record + attempt
  log is the simulator's own read model; a future fire-and-forget run would
  reuse the record model (HLD D3).
- **MCP/agents:** none (proposal scope). The seam:
  `contracts/openapi/simulators/cpq.yaml` is kept strictly TMF630-conformant
  so it doubles as the future AgentCore Gateway tool surface for an
  integration-onboarding agent (change 7) without rework.
- **UI:** none (no Studio UI in this change; the control API is driven by
  scripts/tests). The seam: the contract is the generated-client source for
  `packages/api-clients`.

### Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- **AuthN/AuthZ (control API):** handler-side Cognito JWT (RS256, cached JWKS,
  `token_use=access`), audience = the PKCE web client; missing/invalid → 401;
  the **admin gate is a handler-side `"admin" in caller.roles` check** (the
  delivered `demo.py` role-check precedent) — **no Cedar call, no new role, no
  new policy** (D7 / m-0163). Non-admin → 403; both TMF-shaped, no state
  change. *Flagged for the security reviewer:* the admin gate bypasses
  Verified Permissions by design (D7); the `admin` role in `cognito:groups` is
  the gate.
- **Outbound identity:** the dedicated M2M client (§9); the secret only in
  Secrets Manager, read at submission time, never recorded or logged; the
  token fetched at call time, never stored.
- **SSRF-shaped surface (flagged):** the admin-configurable `targetUrl` is
  guarded by §8 (https-only, blocked ranges, re-checked on every submission).
  No host allow-list by default — flagged for the reviewer.
- **Input validation:** every control-API payload validated at the boundary
  (Pydantic v2, closed schemas); scenario scripts are validated data, never
  executable input; the recorded request payload is the built synthetic
  template (no PII).
- **No secrets in records:** the M2M secret and token are never written to a
  submission record, a log or a step result; `assert_no_secrets` applies to
  anything logged.
- **IAM:** least privilege per function (§6b/§6c); the stub grants the
  simulator `sqs:SendMessage` on its queue (cross-stack grant) rather than an
  account-wide wildcard; the EventBridge `PutEvents` grant is the one
  account+region-scoped wildcard (documented suppression). No IAM users, no
  roles for team members, no VPC.

### Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = the PKCE web client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange for the target |
| `CPQ_STATE_TABLE_NAME` | this stack | the `cpq-simulator-state` table |
| `GALAXY_CPQ_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed) | the dedicated target-facing M2M client |
| `GALAXY_CPQ_M2M_SECRET_NAME` | this stack | `galaxy/dev/cpq-simulator/m2m-client-secret` |
| `STUB_ORDERS_TABLE_NAME` | stub stack | the `stub-orders` table |

Secrets: `galaxy/dev/cpq-simulator/m2m-client-secret` (Secrets Manager only;
no SSM parameters, no secret values in config, logs or records). Feature
flags: none. **Runtime configuration** (the `SimulatorConfig` — scenario,
seed, latency, failure rate, retry policy, read timeout, target, channel)
lives in the `CONFIG#current` item, changed through the control API with no
redeployment — it is **not** environment configuration.

### Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Authenticated caller without the `admin` role | 403 | `403` / `Forbidden` |
| Unknown submission id / template id | 404 | `404` / `NotFound` |
| Invalid config: `failureRate` outside 0–100, negative `latencyMs`, malformed or SSRF-blocked `targetUrl`, invalid `channel`, retry/latency/read-timeout over the budget, a key outside a closed payload's allowlist, unknown scenario, missing `relatedOrderId` for `revision`/`cancellation`, unknown `templateId`, `duplicate-submission` with no prior submission | 400 | `400` / `InvalidInput` — `message` names the offending field |
| Command without `Idempotency-Key` (`POST /submissions`) | 400 | `400` / `MissingIdempotencyKey` |
| Submission while `targetUrl` is `null` | 400 | `400` / `TargetNotConfigured` |
| Concurrent duplicate control command still in progress | 503 | `503` / `CommandInProgress` |
| Store / dependency unavailable | 503 | `503` / `ServiceUnavailable` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

**Downstream mapping:** a target's verdict is **not** an API error — the
submission record carries it (`status: rejected` for a non-retryable 4xx with
the target's TMF `Error` body; `status: failed` when retryable attempts are
exhausted). `POST /submissions` returns `201` with the record regardless of
the target's verdict (HLD flow 3B). The simulator's own errors map to the
table above via the delivered `galaxy_common.tmf` mapping.

### Resolved HLD open questions

1. **Exact control-API contract shape** (resource names, `fields=`
   allow-lists, scenario-script schema) — resolved in §1, §3.1 and the
   contract file. Does not change the specs.
2. **Stub receiver: CDK stack vs test-fixture excluded from synth** —
   resolved: a real test-scoped stack in `infra/` (§6c), deployed to dev,
   retired when change 4 lands; behaviour is identical either way.
3. **Change 4's async channel (SQS vs EventBridge)** — D5 supports both as
   configuration (§5.3), so this answer changes config, not design; the stub
   wires SQS.

### Bounded-injection budget — the API Gateway caveat (raised on the board)

The HLD's D3 caps injected latency "configurable up to 60 s" and bounds the
retry budget by "the same budget" (the Lambda timeout). The Lambda timeout is
**300 s**; the budget guard (§5) rejects a config whose worst-case total
`maxAttempts × (latencyMs + readTimeoutMs) + Σ backoff` exceeds **270 s**
(300 s − 30 s margin). **However**, the API Gateway HTTP API integration
timeout is capped at **30 s** (an AWS hard limit), so a config whose worst-case
total exceeds ~30 s (e.g. a 60 s single-attempt latency) will return a gateway
`504` on the submission call even though the Lambda completes. The submission
record is written before the first attempt and updated per attempt (HLD D3),
so **history survives the gateway timeout** and the outcome is retrievable
from the submission history. The demo configs (`slow` = 2 s,
`downstream-error` with short backoffs) stay well under 30 s. This is a
documented degradation of the HLD's 60 s ceiling, not a contradiction — raised
as a board decision for the architect / security reviewer to confirm or
tighten the ceiling to 25 s.