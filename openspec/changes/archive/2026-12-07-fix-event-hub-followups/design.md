# Design

## Context

The `event-hub` capability is delivered (change `add-event-hub`, archived
2026-12-05): TMF688 hub/listener registration, the EventBridge custom bus,
per-consumer SQS delivery queues + DLQs, the transactional outbox sweeper, and
dead-letter redrive. Two delivered-behavior defects need fixing before the rest
of the full-platform roadmap builds on the backbone (see proposal.md — Why):

1. **Silent miss + orphaned rules (board m-0082 / m-0093).** A listener
   registered with an `eventType` filter silently missed a matching event in
   dev even though its rule was `ENABLED` with the correct pattern; and
   unregistration only *disables* the hub-owned bus rule, leaving orphaned
   disabled rules that accumulate on the bus (four had to be cleaned by hand)
   and that block re-registration with a different query (the rule name is
   deterministic per consumer).
2. **Root `uv run pytest` fails collection (board m-0066 remainder).** The
   `infra/cdk.out` recursion cause was fixed (commit 4adda49), but a bare root
   run still fails with 31 collection errors: the root venv lacks the workspace
   members' dependencies (`galaxy_common`, `psycopg`, `pydantic`, …),
   cross-service test-helper shadowing (`fakedb` resolved from the wrong
   service's tests) and duplicate test-module basenames remain.

Constraints that shape the approach: the delivered deployment topology is reused
unchanged (outbox sweeper, hub publisher, DLQ redrive — ADR-0001/0002); the
spec delta (`specs/event-hub/spec.md`) fixes only the observable outcomes
(201-when-active, 503-with-nothing-left-behind, rule removed on unregister,
clean re-registration), leaving the mechanism to this design; no new events, no
schema change, no UI/agent/simulator change; everything stays serverless in
`us-east-2`, scale-to-zero, Free-plan friendly (AGENTS.md §2.4, §5, §7).

## Goals / Non-Goals

**Goals:**

- Make the registration acknowledgment meaningful: `201` only when delivery is
  verified active on the bus (no silent misses for `eventType`-filtered
  listeners), and a bounded-window failure that leaves no active registration
  and no rule behind (TMF-shaped 503).
- Make unregistration leave the bus clean: the hub-owned delivery rule is
  removed (not left disabled), so no orphans accumulate and re-registration
  with a different query succeeds.
- Make a bare `uv run pytest` from the repository root collect and run the full
  test suite with zero collection errors, with per-workspace runs
  (`uv run pytest services/<c>/tests`) unchanged.

**Non-Goals:**

- Root-causing the single observed dev miss beyond the activation guarantee
  (proposal out-of-scope; the spec fixes the observable outcome, not the
  mechanism).
- Any change to the publish path, outbox sweeper republish semantics, DLQ
  policy, redrive, consumer idempotency or correlation (unchanged).
- Hub lifecycle events, `https:` callback delivery (still out, as delivered).
- The combined-run test interference tracked separately as board m-0200
  (cross-module auth-fake shadowing causing *failures*, not collection errors)
  — see Open Questions.
- Any new capability, API surface, event, UI or agent.

## Decisions

- **D1 — Registration is acknowledged only after a bounded, two-stage delivery
  activation check (ADR-0013).** The rule is provisioned targeting a shared
  hub-owned **probe queue** first; the handler then (a) polls `DescribeRule`
  until `State = ENABLED` and (b) publishes a synthetic **canary** event matching
  the derived pattern and waits for it on the probe queue; only then does it
  swap the target to the consumer queue, persist and return `201`. Any timeout
  inside the bounded window compensates (`DeleteRule`, retire row, best-effort
  queue deletion) and returns a TMF-shaped `503`
  (`DOWNSTREAM_UNAVAILABLE`, non-empty `code`/`reason`); the idempotency key is
  not consumed, so a retry converges. Alternatives rejected: `DescribeRule`-only
  (the dev miss happened on an already-`ENABLED` rule — state cannot prove
  matching); canary into the consumer queue (pollutes real consumers); async
  acknowledgment (the spec fixes a synchronous outcome); rule metrics (minutes
  of delay).
- **D2 — Unregistration removes the hub-owned delivery rule (ADR-0014).**
  `DeleteRule` replaces `DisableRule` (delivery still stops first; the call is
  idempotent, `ResourceNotFoundException` = success). The registration
  compensation path switches from disable to delete likewise. Removing the rule
  frees the deterministic per-consumer rule name, so re-registration with a
  different query converges. Ownership rule unchanged: only `owner=event-hub`
  resources are touched; pre-provisioned queues stay with their owning stack.
  Alternative rejected: keep disable + a cleanup job (two mechanisms for one
  lifecycle, and disabled rules still block re-registration).
- **D3 — The existing outbox sweeper also reconciles orphaned hub-owned rules
  (ADR-0014).** Each scheduled run additionally deletes bus rules with the
  `galaxy-eventhub-` prefix, tagged `owner=event-hub`, whose consumer has no
  active `event_subscription` row. This closes the residual orphan path (a
  compensation whose `DeleteRule` itself failed) without a new schedule or
  service. A race with an in-flight registration retry is harmless (the retry's
  `CreateRule` re-converges). Alternative rejected: a one-off cleanup script
  (fixes today's residue, not the recurrence path).
- **D4 — The root test environment provides the workspace members' dependencies
  (dev tooling).** The root `pyproject.toml` dev group declares the workspace
  members the tests import (uv `workspace = true` sources — e.g.
  `galaxy-common`, `galaxy-fulfillment-dsl`, and the third-party deps they pull
  in: `psycopg`, `pydantic`, …), so a bare `uv run pytest` from the root has
  them. Per-workspace runs keep their own environments and are unaffected.
  Alternative rejected: per-service venv activation inside the root run (breaks
  the bare `uv run pytest` contract); `--import-mode=importlib` (already tried
  in board m-0119 — breaks the sys.path-style imports the suites rely on).
- **D5 — Test-module name collisions are resolved by unique basenames (dev
  tooling).** Colliding test modules (`test_handler.py` ×3, `test_events.py` ×4,
  `test_migrations.py` ×5, `test_router.py` ×4, `test_package.py` ×4,
  `test_repository.py` ×3, `test_m2m.py` ×3) and the per-service `fakedb.py`
  helpers are renamed with a service prefix so every module name is globally
  unique under pytest's default prepend import mode; no import-mode change. The
  exact rename list is a detailed-design decision.

## Risks / Trade-offs

- **Registration latency rises** (p95 < 500 ms → seconds; canary round trip
  typically ~1–2 s) → Mitigation: bounded window with short backoff; the fast
  path is the common case; the window is sized inside the API Gateway HTTP API
  30 s integration limit (technical designer sizes it).
- **The canary proves point-in-time matching, not future bus behavior.** The
  unexplained m-0082 anomaly (miss *after* a successful probe) could in
  principle recur post-acknowledgment → accepted per the proposal (root-causing
  is out of scope; the guarantee fixed by the spec is the acknowledgment
  contract). The sweeper reconciliation (D3) keeps the bus clean; it does not
  re-deliver post-ack misses.
- **Events published during the verification window are pre-acknowledgment**
  and go only to the probe queue (the consumer target is not attached yet) →
  accepted: the no-silent-miss guarantee covers events published *after*
  acknowledgment; the window is seconds.
- **`DeleteRule` is less conservative than `DisableRule`** (a bug could stop an
  active registration's delivery) → Mitigation: the unregister path derives the
  rule name from the registration being unregistered (never scan-and-delete);
  the sweeper deletes only rules with no active row; every deletion is logged
  with the correlation id and metriced.
- **Probe queue name vs. consumer grammar:** `probe`/`canary` are valid
  `consumerId`s, so a rule and the probe queue could share a name suffix in
  different namespaces → Mitigation: the probe queue name is chosen to be
  unambiguous (technical designer); reconciliation matches rules by prefix +
  ownership tag, never by queue name.
- **Hard Lambda kill mid-verification leaves a stale active row** (board
  m-0553 / TM-F2 — residual, recorded): the 503 compensation path covers
  exceptions inside the handler, but a runtime kill or deploy during the
  verification window leaves the `event_subscription` row `active` with no
  consumer target attached (or no rule); the client retry then hits the
  one-active-per-consumer 409 guard until manual row retirement — and the
  sweeper reconciliation (D3) deletes rules, not rows. Likelihood is low: the
  20 s activation budget sits inside the 30 s Lambda timeout, so the deadline
  path (compensate → 503) fires first in the normal case, and the delivered
  insert-then-provision flow has the same class of window (widened from ms to
  ≤20 s). Not required for this change; optional later hardening — a
  registration retry (or a reconciliation pass) may retire/take over a stale
  active row for the same consumer when no rule exists or the rule still
  targets the probe and the row is older than the activation budget.
- **Renaming test modules could break CI path references** → Mitigation:
  per-workspace commands (`uv run pytest services/<c>/tests`) are directory-
  based and unaffected; CI and archived test-report commands are re-verified in
  the build tasks.
- **Contract tests cannot catch real IAM/EventBridge gaps** (board m-0015
  precedent) → the activation-verification path gets at least one real-AWS
  integration check (register with an `eventType` filter → publish immediately
  → assert delivery; unregister → assert the rule is gone; force a timeout →
  assert 503 + nothing left behind).

## Migration Plan

1. **CDK (additive):** provision the shared probe queue (hub-owned, short
   retention, EventBridge delivery policy) and the additive IAM grants (bus
   `AddTargets`/`RemoveTargets`/`ListRules`/`DeleteRule`, probe-queue
   `ReceiveMessage`/`DeleteMessage`); `cdk-nag` clean. Deploy to `dev`
   (us-east-2).
2. **Event-hub code:** registration activation verification (D1), unregister
   rule removal (D2), sweeper reconciliation (D3). Existing registrations are
   unaffected (their rules already exist and stay); no re-registration needed.
3. **Legacy orphans:** none remain (the four disabled rules were cleaned by hand
   in board m-0093); the reconciliation pass (D3) would clean any residue
   regardless.
4. **Repo test hygiene (dev-only, no deploy):** root dev-group workspace
   dependencies (D4) and module renames (D5); verify bare root
   `uv run pytest --collect-only` reports zero collection errors and per-
   workspace runs are unchanged.
5. **Rollback:** code rollback restores the delivered behavior; the probe queue
   is harmless when unused (short retention drains it). No data migration, no
   schema change.

## Open Questions

- **Scope of "green" for the root run (raised on the board, @product-analyst).**
  The proposal's What Changes fixes the acceptance as *zero collection errors*;
  its demo story says the suite "runs … green". Combined-run *failures* from the
  pre-existing cross-module auth-fake interference (board m-0200, a separate
  red-flag with its own fix recommendation) are **not** collection errors. This
  design adopts the conservative reading: acceptance = zero collection errors +
  per-workspace runs unchanged; m-0200 stays its own tracked defect unless
  product-analyst rules it into this change. The answer changes `tasks.md`
  scope, not this design or the specs.

## For detailed design

Questions the technical designer must answer (HLD leaves these open):

1. Bounded-window sizing: total activation budget vs. the API Gateway HTTP API
   30 s integration limit; per-stage budgets (`DescribeRule` poll, canary wait)
   and backoff schedule; the hub Lambda timeout.
2. Canary envelope synthesis per query shape (`eventType` suffix, `component`
   prefix, `source`, `subject`, `orderid`, empty query): exact
   `detail-type`/`source`/`resources`/`detail` values, marker format (subscription
   id), and why it carries no PII/secrets; probe queue name, retention and
   resource policy.
3. Target-swap mechanics: `AddTargets`(consumer) → `RemoveTargets`(probe)
   ordering, idempotency of each step on retry mid-verification, and the
   consumer-queue delivery-policy read-back.
4. Reconciliation (D3): `ListRules` pagination, ownership-tag check, the DSQL
   lookup per candidate rule, metric/log on deletion, and the race window with
   in-flight registration retries.
5. Exact pytest fix set (D4/D5): the root dev-group member list, the rename list
   for colliding basenames and `fakedb` helpers, confirmation that per-workspace
   runs, CI commands and archived test-report commands are unaffected, and a
   verification that bare root `uv run pytest --collect-only` has zero errors.
6. IAM/CDK deltas for the probe queue and hub role (least privilege, `cdk-nag`
   clean), and the real-AWS integration checks (see Risks).
7. Whether `contracts/openapi/event-hub.yaml` needs a description-only touch-up
   documenting the new 503 reason (the response shape already exists — the
   contract's `503` on `registerListener` covers it; no shape change expected).
8. Test design for the spec scenarios: how the activation-timeout path is
   exercised (moto vs. real AWS), and regression tests for rule removal and
   re-registration with a different query.

## High-level design

### Component view

The delivered topology is reused unchanged; only the marked pieces change.

```mermaid
flowchart TB
    subgraph Existing["Existing (delivered, unchanged unless noted)"]
        HUBAPI["event-hub HTTP API\n(hub/listener + publish + dead-letter)"]
        HUBFN["event-hub Lambdas\nregistration · publish · sweeper · redrive"]
        BUS[["EventBridge custom bus\ngalaxy-events (the TMF688 hub)"]]
        Q["per-consumer SQS queue\n+ DLQ (maxReceiveCount 5)"]
        DSQL[("DSQL\nevent_subscription · event_redrive_audit\n(no schema change)")]
        PYCOMMON["py-common\noutbox + envelope + Publisher\nauth (JWT) + policy (Cedar)"]
        IDACCESS["identity-access\nCognito + Verified Permissions"]
    end

    subgraph Changed["Changed by this design"]
        REG["registration handler\n+ activation verification (D1)\n+ rule removal on compensate (D2)"]
        UNREG["unregister handler\nDeleteRule replaces DisableRule (D2)"]
        SWEEP["outbox sweeper\n+ orphan-rule reconciliation (D3)"]
        PROBE[("shared probe queue\ngalaxy-eventhub canary (new, small)")]
    end

    subgraph DevOnly["Dev tooling only (no runtime impact)"]
        PYTEST["root uv run pytest\nworkspace deps (D4) + unique basenames (D5)"]
    end

    HUBAPI --> HUBFN
    HUBFN --> REG
    HUBFN --> UNREG
    HUBFN --> SWEEP
    REG -->|"CreateRule (probe target) → verify → swap target"| BUS
    REG -->|"canary PutEvents"| BUS
    REG -->|"poll canary"| PROBE
    BUS -->|"canary delivery"| PROBE
    BUS -->|"rule match → fan-out (unchanged)"| Q
    UNREG -->|"DeleteRule (was DisableRule)"| BUS
    SWEEP -->|"ListRules + DeleteRule orphans"| BUS
    REG --> DSQL
    UNREG --> DSQL
    SWEEP --> DSQL
    HUBFN -.->|JWT + Cedar| IDACCESS
    PYCOMMON -->|publish via hub boundary| HUBAPI

    classDef changed fill:#e8f0fe,stroke:#4285f4;
    classDef new fill:#fce8e6,stroke:#ea4335;
    classDef dev fill:#fef7e0,stroke:#fbbc04,stroke-dasharray: 4 3;
    class REG,UNREG,SWEEP changed;
    class PROBE new;
    class PYTEST dev;
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `event-hub` | Registration acknowledged only when delivery is verified active (canary probe, bounded window, 503-with-nothing-left-behind); unregistration removes the hub-owned delivery rule; sweeper reconciles orphaned hub-owned rules | TMF688 (`hub` resource — same operations, same shapes; semantics of register/unregister change) | `event-hub` (modified) |
| `py-common` | Unchanged — consumed as-is (no envelope, outbox or error-model change; the 503 reuses `TmfErrorKind.DOWNSTREAM_UNAVAILABLE`) | — (library) | consumed as-is |
| `identity-access` | Unchanged — authn/authz reuse exactly as delivered | TMF672 | consumed as-is |
| repo tooling (root) | Root test env provides workspace deps; unique test-module basenames | — | none (dev tooling, no capability spec) |

### Key flows

**Sync path — registration with activation verification (changed).**

```mermaid
sequenceDiagram
    participant Op as Consumer (Cognito JWT / M2M)
    participant API as event-hub HTTP API
    participant Hub as registration handler
    participant VP as Verified Permissions
    participant DSQL as Aurora DSQL
    participant EB as EventBridge bus
    participant PQ as Probe queue (shared)

    Op->>API: POST /hub {callback, query} + Idempotency-Key
    API->>Hub: route (JWT verified handler-side)
    Hub->>VP: IsAuthorized(hub.register)
    alt deny / unavailable
        VP-->>Hub: deny / unavailable
        Hub-->>Op: 403 (TMF Error) / 503 fail-closed
    else allow
        Hub->>DSQL: insert event_subscription (active, one-per-consumer guard)
        Hub->>EB: ensure queue + DLQ; CreateRule targeting PROBE queue only
        loop bounded window
            Hub->>EB: DescribeRule until State=ENABLED
            Hub->>EB: PutEvents(canary matching the derived pattern)
            Hub->>PQ: poll for the canary (marker = subscription id)
        end
        Hub->>EB: AddTargets(consumer queue) → RemoveTargets(probe)
        Hub->>DSQL: persist provisioning record
        Hub-->>Op: 201 + Hub resource (delivery verified active)
    end
```

**Failure path — activation timeout leaves nothing behind (new).**

```mermaid
sequenceDiagram
    participant Op as Consumer
    participant Hub as registration handler
    participant DSQL as Aurora DSQL
    participant EB as EventBridge bus

    Note over Hub,EB: rule not ENABLED, or canary not seen within the bounded window
    Hub->>EB: DeleteRule (compensation)
    Hub->>DSQL: delete hub-owned queues (best effort) + retire row (guard freed)
    Hub-->>Op: 503 TMF Error (code/reason non-empty, e.g. DeliveryActivationTimeout)
    Note over Op,DSQL: idempotency key NOT consumed → client retries with the same key;<br/>deterministic rule/queue names make the retry converge
```

**Sync path — unregistration removes the rule (changed).**

```mermaid
sequenceDiagram
    participant Op as Consumer (Cognito JWT)
    participant API as event-hub HTTP API
    participant Hub as unregister handler
    participant VP as Verified Permissions
    participant DSQL as Aurora DSQL
    participant EB as EventBridge bus

    Op->>API: DELETE /hub/{id}
    API->>Hub: route (JWT verified handler-side)
    Hub->>VP: IsAuthorized(hub.unregister)
    Hub->>DSQL: load row (404 if unknown/retired)
    Hub->>EB: DeleteRule(galaxy-eventhub-<consumerId>) — delivery stops immediately, idempotent
    Hub->>DSQL: retire row (guard freed)
    Hub->>Hub: best-effort hub-owned queue deletion (OrphanQueue metric on failure)
    Hub-->>Op: 204
    Note over Op,EB: the rule is GONE (not disabled) → re-registration with a<br/>different query converges through CreateRule
```

**Async path — publish → deliver (unchanged; the guarantee it now rests on).**

```mermaid
sequenceDiagram
    participant Pub as Publisher (component / demo)
    participant API as event-hub publish API
    participant Bus as EventBridge bus
    participant Q as Consumer queue
    participant C as Consumer Lambda

    Pub->>API: publish(envelope) after outbox commit
    API->>API: validate envelope (unchanged)
    API->>Bus: PutEvents
    Bus->>Q: rule match → fan-out
    Q->>C: event source mapping; dedupe on eventId
    Note over Pub,C: unchanged — but every event published AFTER a registration's<br/>acknowledgment is guaranteed to reach a matching listener (D1):<br/>the rule was proven matching end to end before the 201
```

**Reconciliation — sweeper removes orphaned rules (new pass, existing schedule).**

```mermaid
sequenceDiagram
    participant SCH as EventBridge Scheduler (rate 1 min, existing)
    participant SW as Outbox sweeper Lambda
    participant EB as EventBridge bus
    participant DSQL as Aurora DSQL

    SCH->>SW: scheduled run
    SW->>DSQL: (existing) republish unpublished outbox rows
    SW->>EB: ListRules(prefix galaxy-eventhub-, paginated)
    loop each candidate rule tagged owner=event-hub
        SW->>DSQL: active event_subscription for the rule's consumer?
        alt no active row
            SW->>EB: DeleteRule (metric + correlation-logged)
        end
    end
```

### Events

**No new events are produced or consumed** (proposal: none). The hub still
carries every component's TMF events unchanged; the platform envelope contract
(`contracts/asyncapi/event-hub.yaml`) is untouched. The **canary** (D1) is not a
platform event: it is a synthetic, hub-internal verification probe, published
only while the rule targets the probe queue, carrying a marker (subscription
id) and no PII or secrets. **The canary MAY be observed by consumers whose
query filters match it** (board m-0552 / TM-F1): the canary detail-type
`galaxy.eventhub.canary.<X>` matches a sibling consumer's `eventType=<X>`
suffix rule, and its `Source` matches component=/empty-query source-prefix
rules — the probe-first targeting guarantees isolation only for the
REGISTERING consumer's own rule. `detail.canary == true` is the discriminator;
consumers (the demo consumer included) skip messages carrying it (build task).

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| *(none new)* | — | — | The existing `galaxy.<component>.<TmfEventType>` flow is unchanged; it gains the no-silent-miss guarantee at registration acknowledgment. |

### Data ownership

| Data | Owner | Store | Notes |
|---|---|---|---|
| Hub subscriptions (`event_subscription`) | event-hub | DSQL | **No schema change** — the lifecycle rows are unchanged (retirement already recorded); the one-active-per-consumer guard is reused as-is |
| Redrive audit (`event_redrive_audit`) | event-hub | DSQL | Unchanged |
| Delivery queues / DLQs / bus rules | event-hub | SQS / EventBridge | Rule lifecycle changes: removed on unregister (D2) and reconciled by the sweeper (D3) |
| Probe queue contents | event-hub | SQS | New shared queue; canary markers only; short retention |
| Outbox rows | each publishing component | DSQL | Unchanged |

Projections/read models: none — the hub is infrastructure; status projections
are consumers' read models (later changes).

### Integration

- **Systems touched:** EventBridge custom bus (rule create/verify/delete/target
  swap), SQS (existing per-consumer queues + the new shared probe queue),
  Lambda (registration/unregister handlers, sweeper), API Gateway HTTP API,
  Aurora DSQL, Cognito, Verified Permissions. No new external system; no
  simulator change.
- **Transport:** sync REST (registration/unregister — unchanged operations);
  the activation check is synchronous polling inside the registration handler
  (no new queue, topic or schedule; the reconciliation reuses the existing
  1-minute sweeper schedule).
- **Auth:** unchanged — Cognito JWT / M2M client credentials + one fail-closed
  Cedar decision per call.
- **Simulator behavior needed:** none.

### Agents and MCP

None in this change (proposal: no agent/MCP change). The registration and
unregister operations keep their existing MCP exposure (delivered surface
unchanged — same operations, same shapes).

### Security

- **Trust boundaries:** unchanged. The canary is published by the hub itself
  (existing `PutEvents` grant) and observed on a hub-owned queue; no new
  inbound surface, no callback, no outbound HTTP fetch (the SSRF posture is
  unchanged — `sqs:` callbacks only).
- **Authn/authz:** unchanged (handler-side JWT + fail-closed Cedar; 401/403/503
  semantics untouched). The new 503 (activation timeout) is a *downstream
  unavailability* outcome, not an authz outcome — it reuses
  `TmfErrorKind.DOWNSTREAM_UNAVAILABLE` with a non-empty `reason`.
- **Secrets:** none new. The canary carries a marker (subscription id) only —
  no PII, no secrets; `py-common`'s secret-hygiene guard is not bypassed (the
  canary does not go through the publish boundary; it is an internal probe.
  Consumers with identical query filters MAY receive the canary on their own
  queues (board m-0552 / TM-F1 — the probe-first targeting isolates only the
  registering consumer's rule); `detail.canary == true` is the discriminator
  and consumers skip messages carrying it, so the canary cannot be confused
  with a platform event in effect).
- **Input validation:** unchanged (callback/query grammar validated before any
  provisioning); the canary is synthesized from validated values only, built as
  a JSON structure (never string-concatenated, per the delivered T-6 rule).
- **IAM deltas (least privilege, `cdk-nag` clean):** bus `AddTargets` /
  `RemoveTargets` / `ListRules` / `DeleteRule` (scoped to the hub's rule
  namespace), probe-queue `ReceiveMessage` / `DeleteMessage`. No IAM users.
- **Data classification:** unchanged; probe-queue contents are synthetic
  markers, retained briefly.

### NFRs

- **Sync API latency:** registration p95 rises from < 500 ms to **< 10 s**
  (activation verification; canary round trip typically ~1–2 s), hard-bounded
  by the activation window (≤ ~20 s, inside the API Gateway HTTP API 30 s
  integration limit) → 503 beyond it. Unregister, publish, dead-letter and
  redrive targets unchanged (< 300–500 ms p95).
- **Delivery latency:** bus → consumer queue p95 < 5 s (unchanged).
- **Showcase volumes:** tens of events per order, a handful of consumers; the
  canary adds one synthetic event + a few API calls per registration — far
  below every quota (EventBridge custom-bus rule quota included; reconciliation
  sees only the hub's own rules).
- **Availability:** unchanged — multi-AZ serverless; the publish path keeps its
  outbox + sweeper recovery. The activation check makes registration *fail loud*
  instead of silently unhealthy, which raises the backbone's effective
  reliability for every downstream component.
- **Idle-cost note:** **near zero.** Everything stays scale-to-zero /
  pay-per-use (Lambda, API Gateway, EventBridge, SQS, DSQL). The one addition
  is a single small SQS probe queue (storage + per-request only; short
  retention). **No service with an hourly charge is introduced.**

### AWS fit

- **Services used:** EventBridge custom bus, SQS (existing + one shared probe
  queue), Lambda, API Gateway HTTP API, Aurora DSQL, Cognito, Verified
  Permissions, CloudWatch — all as delivered.
- **AGENTS.md §7 confirmation:** all resources in `us-east-2`; **no VPC/NAT**
  (everything invoked over HTTPS/ESM); **Free-plan friendly** (no MSK/Kinesis/
  Neptune/MemoryDB/MQ; no new service categories); **no cross-Region**
  features; scale-to-zero everywhere; every new resource tagged `project=galaxy`,
  `env=dev`, `component=event-hub`; `cdk-nag` clean; only service/execution
  roles. **No deviation from §2.4/§5/§7** — the design stays entirely inside
  the decided architecture and reuses the delivered deployment topology.

## Detailed design

*(Written by the technical designer against the "For detailed design" questions
above, `contracts/openapi/event-hub.yaml` and the delivered code in
`services/event-hub/src/event_hub/`. No durable functions, no DSQL schema
change and no new events are involved in this change; the sections below follow
the LLD template with those marked not-applicable.)*

### Answers to the HLD "For detailed design" questions

1. **Bounded-window sizing** — total activation budget **20 s**
   (`GALAXY_EVENTHUB_ACTIVATION_BUDGET_S`, default 20), inside the API Gateway
   HTTP API 30 s integration limit and the existing 30 s API-function Lambda
   timeout (unchanged). Stage A (`DescribeRule` → `ENABLED`): ≤ 5 s, 0.5 s
   interval. Stage B (canary): ≤ 12 s, long-poll `ReceiveMessage`
   (`WaitTimeSeconds=5`, `VisibilityTimeout=5`, `MaxNumberOfMessages=10`).
   Swap + policy read-back + persist: the remainder. A single
   `time.monotonic()` deadline bounds the whole verification; expiry at any
   stage → compensate + 503.
2. **Canary synthesis** — per query shape, mirroring `derive_rule_pattern`'s
   precedence exactly (see › Handlers › canary). Probe queue
   `galaxy-eventhub-_probe`, 300 s retention, 5 s visibility, CDK-provisioned
   with the EventBridge delivery policy + SSL deny.
3. **Target swap** — `PutTargets`(consumer, `Id=delivery`) →
   `RemoveTargets`(`Ids=["probe"]`); both idempotent; any failure →
   compensation (`DeleteRule` removes everything) → 503 → retry recreates the
   rule fresh. Consumer-queue delivery-policy read-back applies to **hub-owned
   queues only** (the hub sets the policy, so it verifies it took effect);
   pre-provisioned queues keep the delivered posture (redrive-policy verify
   only — T-17 ownership boundary).
4. **Reconciliation** — `ListRules(NamePrefix, EventBusName)` paginated,
   `ListTagsForResource` ownership check, consumer-scoped DSQL lookup against
   the existing `idx_event_subscription_consumer (consumer_id, state)` index,
   `DeleteRule` with `ResourceNotFoundException` = success, metric
   `OrphanRulesDeleted`, per-rule containment. Race with in-flight retries is
   harmless (the row is inserted **before** the rule exists, so an existing
   rule always has an active row to find; a delete racing a retry's
   `PutRule` is re-converged by the retry).
5. **Pytest fix set** — root dev-group member list, the full rename table and
   verification commands are in › Repo test hygiene (D4/D5).
6. **IAM/CDK deltas** — › Security and IAM and › CDK changes. The real-AWS
   integration checks cover the happy path, rule removal and re-registration;
   the timeout path is exercised with unit fakes (rationale in › Test design
   hooks — a deployed Lambda cannot have a test-only toggle enabled per-test).
7. **Contract** — a description-only touch-up was made to
   `contracts/openapi/event-hub.yaml` (no shape change): `registerListener`
   documents the activation verification and its 503 reasons (operation-level
   `503` override with the `DeliveryActivationTimeout` example), the `201`
   description states delivery-verified-active, and `unregisterListener` now
   says the rule is **removed** (it previously said "disabled" — stale after
   D2). Lint clean (`@redocly/cli` exit 0). `contracts/asyncapi/event-hub.yaml`
   untouched (no new events).
8. **Test design** — › Test design hooks.

### Contracts

**Changed (description-only; no shape change):** `contracts/openapi/event-hub.yaml`

- `POST /hub` (`registerListener`):
  - operation description gains the activation-verification paragraph (rule
    `ENABLED` + end-to-end canary observed before the consumer target is
    attached; bounded-window failure = TMF-shaped `503`, nothing left behind,
    idempotency key not consumed);
  - `201` description: delivery is **verified active** at acknowledgment;
  - `503` response: operation-level override of the shared
    `identity-access.yaml#/components/responses/ServiceUnavailable` with two
    examples — `DeliveryActivationTimeout` (new) and `PolicyServiceUnavailable`
    (existing fail-closed case). Same `Error` schema; `code`/`reason` non-empty
    per the spec requirement.
- `DELETE /hub/{id}` (`unregisterListener`): description corrected from "bus
  rule is disabled" to "hub-owned bus rule is **removed**" (D2) — the old text
  would have been contract drift after this change.

**Unchanged:** all other operations, schemas, the TMF `Error` model,
`Idempotency-Key`/`X-Correlation-Id` conventions, pagination headers;
`contracts/asyncapi/event-hub.yaml` (no new events — the canary is not a
platform event, see › Handlers › canary).

**Versioning:** no API version bump — same operations, same request/response
shapes; only semantics/description of existing operations change (the proposal
fixes this as a behavioral guarantee, not a new surface).

### Data model

**No DSQL schema change** (proposal: none). No new tables, columns, indexes or
migrations. The reconciliation lookup reuses the delivered async index
`idx_event_subscription_consumer (consumer_id, state)` (migration 0004):

```sql
-- the only new query; parameterized, read-only, consumer-scoped
SELECT 1 FROM event_subscription
WHERE consumer_id = %s AND state = 'active' LIMIT 1
```

Consumer-scoped (not row-scoped) on purpose: a registration retry inserts a
**new** row for the same consumer, and an in-flight retry's rule must not be
deleted while its new row is active.

**No DynamoDB changes** (idempotency table reused as delivered; no callback
correlation — `sqs:` callbacks only). **No outbox changes.**

**OCC hot spots:** none new. The one-active-per-consumer guard
(`uk_event_subscription_active_consumer`, migration 0008) and its retry
strategy are unchanged; the activation window does not add a write path (the
row is inserted before verification and retired/updated after, exactly as the
delivered insert-then-provision flow does).

**Row state during the verification window:** the row is `active` from insert
until acknowledgment or compensation — transiently visible in `listHub` for up
to ~20 s, same as the delivered insert-then-provision window. The spec only
constrains the post-failure state ("no active registration SHALL remain"),
which compensation guarantees.

### Workflows

**No Lambda Durable Functions in this change** (no plan items, no
`wait_for_callback`, no sagas, no PONR, no jeopardy, no rollover guard — all
not applicable). The registration activation check is **synchronous polling
inside the request handler** (a plain Lambda, not a durable execution): the
spec fixes a synchronous outcome (201/503), and the window is seconds. The
"state machine" below is the registration lifecycle, not a durable workflow.

**Registration lifecycle (changed):**

```
insert row (active)
  → provision (queue + DLQ + rule targeting PROBE only)
  → stage A: poll DescribeRule ≤ 5 s until State=ENABLED
  → stage B: PutEvents(canary) → poll probe queue ≤ 12 s for marker
  → policy read-back (hub-owned queues)
  → swap targets: PutTargets(consumer) → RemoveTargets(probe)
  → persist provisioning record → 201
  on any failure/timeout inside the 20 s budget:
      DeleteRule → delete hub-owned queues (best effort) → retire row → raise
      TmfApiError(DOWNSTREAM_UNAVAILABLE) → TMF-shaped 503, key NOT consumed
```

The 503 is **raised** as `TmfApiError` (never returned): `tmf_handler` lets
`TmfApiError` propagate through the idempotency gateway as an exception
(ICA-03, `packages/py-common/src/galaxy_common/handler.py`), so the key is not
consumed and the client retry converges — the delivered compensation pattern,
reused.

**Unregister lifecycle (changed):** load row (404 unknown/retired) →
`DeleteRule` (delivery stops; `ResourceNotFoundException` = success) → retire
row → best-effort hub-owned queue deletion (`OrphanQueue` metric on failure,
never blocks the 204). Ordering rationale unchanged from delivered: the rule
goes before the retire so every failure mode converges on retry.

**Sweeper reconciliation (new pass, existing 1-minute schedule):** runs
**after** the outbox sweep in the same invocation (the republish path is the
critical path and must never be blocked by reconciliation):

```
for each page of ListRules(NamePrefix="galaxy-eventhub-", EventBusName=bus):
    for each rule (per-rule try/except containment):
        tags = ListTagsForResource(rule arn)   # owner=event-hub required
        consumer_id = rule name minus prefix   # grammar-checked; skip if invalid
        if DSQL has an active row for consumer_id: keep
        else: DeleteRule (ResourceNotFoundException = already gone)
              + metric OrphanRulesDeleted + correlation-logged
```

**Plan-item eligibility rule:** not applicable (no orchestration plans in this
change).

### Handlers

All changes are inside `services/event-hub/`; handler wiring (routes,
`tmf_handler`, Cedar actions, idempotency spec) is **unchanged** — same
operations, same dispatch.

**`provisioning.py` (changed):**

- `provision_subscription(...)` — the rule is created targeting **only the
  probe queue** (`target_arn` = probe queue ARN, target `Id="probe"`; the
  consumer target `Id="delivery"` is attached only by the swap). Everything
  else (ensure-idempotent queues, ownership tag check, redrive/delivery
  policies, pre-provisioned verify-don't-mutate) is unchanged.
- New `verify_activation(*, subscription_id, parsed_query, deadline) -> None`:
  - **Stage A:** poll `describe_rule` (custom bus — `EventBusName` passed, the
    test-eh-3 lesson) until `State == "ENABLED"`; 0.5 s interval; deadline-bounded.
  - **Stage B:** `put_events` with the canary (below), then long-poll
    `receive_message` on the probe queue; a message is **ours** iff its body
    JSON has `canary == true` and `subscriptionId == <this registration's id>`;
    on match: `delete_message` and return. Non-matching messages are left
    alone (they may belong to a concurrent registration's canary; the 5 s
    visibility timeout returns them quickly). Deadline-bounded.
  - Raises `TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
    reason="DeliveryActivationTimeout")` on expiry.
- New `swap_targets(*, rule_name, consumer_queue_arn) -> None`:
  `put_targets(Rule, EventBusName, Targets=[{Id:"delivery", Arn:<consumer>,
  RoleArn:<rule role>}])` then `remove_targets(Rule, EventBusName,
  Ids=["probe"])`. Add-first ordering: there is never a zero-target window, and
  a failure at either step raises → the caller compensates with `DeleteRule`
  (which removes both targets) → retry recreates the rule fresh.
- New `verify_delivery_policy(*, queue_name) -> None`: hub-owned queues only —
  `get_queue_attributes(Policy)` read-back; the policy must grant
  `events.amazonaws.com` → `sqs:SendMessage` on the queue ARN; missing →
  `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="DeliveryPolicyNotApplied")`.
  Pre-provisioned queues: **not** enforced (T-17 — the hub never mutates them;
  the delivered redrive-policy verify is the only pre-provisioned check).
- `disable_delivery_rule` → replaced by `delete_delivery_rule(*, rule_name)`:
  `delete_rule(name, event_bus_name)`; `ResourceNotFoundException` = success
  (idempotent). The unregister path and the registration compensation path
  (rc-2 persist-window) both call it instead of disable (D2/ADR-0014).
- New `reconcile_rules_once() -> dict[str, int]` (called by the sweeper):
  the pass specified in › Workflows. Returns
  `{rules_seen, orphans_deleted, errors}` for the run record.

**Canary synthesis (per query shape).** Built as a JSON structure from
**validated** values only (never string-concatenated — the delivered T-6
rule); derivation mirrors `derive_rule_pattern`'s precedence exactly
(`source` exact > `component` prefix > default):

| Query | Pattern fragment | Canary field |
|---|---|---|
| `source=S` | `"source": ["S"]` | `Source = S` |
| `component=X` (no `source`) | `"source": [{"prefix": "urn:galaxy:X"}]` | `Source = "urn:galaxy:X"` |
| neither | `"source": [{"prefix": "urn:galaxy:"}]` | `Source = "urn:galaxy:eventhub-canary"` |
| `eventType=X` | `"detail-type": [{"suffix": ".X"}]` | `DetailType = "galaxy.eventhub.canary.X"` |
| no `eventType` | — | `DetailType = "galaxy.eventhub.canary.ProbeEvent"` |
| `subject=S` | `"resources": ["S"]` | `Resources = ["S"]` |
| no `subject` | — | `Resources = ["canary:<subscriptionId>"]` |
| `orderid=O` | `"detail": {"orderid": ["O"]}` | `Detail.orderid = O` |

`Detail` is always
`{"canary": true, "subscriptionId": "<uuid>", ...match fields...}` — the
subscription id is the **marker**. `Time` = now; `EventBusName` = the hub bus.
No PII, no secrets: the only content is the marker and the match fields
derived from already-validated query values (≤ 256 chars each, stored in DSQL
and embedded in the rule pattern anyway). The canary is published by the hub
itself via the existing `PutEvents` grant — it does **not** go through the
publish API/boundary (it is an internal probe, not a platform event) and can
never be confused with one by any consumer: during verification the rule
targets only the probe queue, its `detail-type` lives in the
`galaxy.eventhub.canary.*` namespace (platform types are
`galaxy.<component>.<EventType>`), and `detail.canary` is `true`.

**`subscriptions.py` (changed):**

- `register_listener`: after `provision_subscription` (which now provisions
  the probe-targeted rule), call `verify_activation` → `verify_delivery_policy`
  (hub-owned) → `swap_targets` → persist → `201`. Any exception in the
  verification block routes through the **existing** `_compensate` path, which
  now deletes (not disables) the rule and deletes hub-owned queues, then
  re-raises (503 for `TmfApiError`, key not consumed).
- `unregister_listener`: `delete_delivery_rule` replaces
  `disable_delivery_rule`; ordering and the best-effort queue deletion are
  unchanged.

**`sweeper.py` (changed):** `sweep_once()` calls `reconcile_rules_once()`
**after** the outbox tables loop, wrapped in its own try/except (a
reconciliation failure logs + metrics `ReconcileErrors` and never affects the
republish totals); the handler's returned record gains
`rules_seen`/`orphans_deleted`.

**`deps.py` (changed):** the `EventBusClient` protocol and
`Boto3EventBusClient` gain `delete_rule`, `put_targets`, `remove_targets`,
`list_rules` and `list_tags_for_resource` (snake_case protocol shape; the
adapter translates to the camelCase boto3 calls — `delete_rule(Name,
EventBusName)`, `put_targets(Rule, EventBusName, Targets)`, `remove_targets(
Rule, EventBusName, Ids)`, `list_rules(NamePrefix, EventBusName, NextToken)`,
`list_tags_for_resource(ResourceArn)`). `disable_rule` is removed from the
protocol (no caller remains). The `SqsClient` protocol is unchanged
(`receive_message`/`delete_message`/`get_queue_attributes` already exist).

### Integration

No external systems, connectors, mappings or simulators are touched (proposal:
none). The only new integration surface is internal AWS: EventBridge rule
target management and the probe queue, both hub-owned.

### MCP and agents

None (proposal: none). The registration/unregister MCP exposure is unchanged —
same operations, same shapes; the AgentCore Gateway tool definitions do not
change.

### UI

None (proposal: none).

### Security and IAM

**Trust boundaries:** unchanged. The canary is hub-internal (published by the
hub, observed on a hub-owned queue); no new inbound surface, no callback, no
outbound fetch (SSRF posture unchanged). Authn/authz unchanged (handler-side
JWT + fail-closed Cedar; the new 503 is a downstream-unavailability outcome,
not an authz outcome).

**Probe queue name — collision-proof by grammar:** consumer ids match
`^[a-z][a-z0-9-]{1,39}$`, so every name `galaxy-eventhub-<X>` with
`X` in that grammar is producible by a consumer registration. The probe queue
is named **`galaxy-eventhub-_probe`** — the underscore is invalid in the
consumer grammar, so no consumer can ever produce this name, while the name
still matches the existing `galaxy-eventhub-*` SQS IAM namespace (no new
resource-ARN grant needed for `ReceiveMessage`/`DeleteMessage`/`GetQueueUrl`).
The queue is CDK-provisioned with `owner=event-hub` + the §7 tags, a 300 s
retention and a 5 s visibility timeout, and carries the same EventBridge
delivery resource policy as the delivered demo queue (Allow
`events.amazonaws.com` → `sqs:SendMessage`, `aws:SourceAccount` +
`aws:SecureTransport`) plus the SSL-only deny (SQS4). No DLQ (an internal
probe has nothing to redrive).

**CDK changes (`infra/lib/event-hub-stack.ts`, additive):**

1. New `sqs.Queue` `ProbeQueue` as above (tags via `queue.tags`/stack aspect;
   `addToResourcePolicy` ×2 mirroring the delivered demo-queue pattern).
2. **API function** (`EventHubApiFunction`) events statement: add
   `events:DeleteRule` and `events:RemoveTargets`; **remove
   `events:DisableRule`** (no code path calls it after D2 — least privilege).
   Both rule ARN forms (`rule/<name>` and `rule/<bus>/<name>`) stay in the
   scoped resource list, as delivered. `events:PutRule`, `events:TagResource`,
   `events:PutTargets`, `events:DescribeRule`, `events:PutEvents` unchanged.
3. **Sweeper function** (`EventHubSweeperFunction`) events grants (new
   statement): `events:ListRules` (resource: the bus ARN),
   `events:ListTagsForResource` (resource:
   `rule/galaxy-events/galaxy-eventhub-*` — the tag-check ARN form),
   `events:DeleteRule` (both ARN forms, scoped to the hub's rule namespace).
   DSQL grant unchanged (the reconciliation reads `event_subscription`).
4. `cdk-nag`: the probe queue's SSL deny covers SQS4; no new acknowledgments
   expected beyond the delivered set (verify at build).

**Secrets:** none new. The canary carries no secrets (› Handlers › canary).

### Configuration

| Setting | Where | Default | Notes |
|---|---|---|---|
| `GALAXY_EVENTHUB_ACTIVATION_BUDGET_S` | API function env (set by CDK) | `20` | total activation window; parsed with the delivered `_sweep_delay_seconds`-style int guard (invalid → default) |
| `GALAXY_EVENTHUB_PROBE_QUEUE` | API function env (set by CDK) | `galaxy-eventhub-_probe` | probe queue name (test seam) |
| `GALAXY_EVENT_BUS_NAME`, `GALAXY_QUEUE_PREFIX`, auth vars | unchanged | — | — |

No SSM parameters, no feature flags, no new Secrets Manager entries.

### Error model

New 503 reasons (both `TmfErrorKind.DOWNSTREAM_UNAVAILABLE`, TMF-shaped body,
non-empty `code`/`reason` per the spec):

| Reason | Trigger |
|---|---|
| `DeliveryActivationTimeout` | stage A (rule not `ENABLED`) or stage B (canary not seen) deadline expiry |
| `DeliveryPolicyNotApplied` | hub-owned queue's EventBridge delivery policy missing on read-back |

Everything else is unchanged: 400 `InvalidCallback`/`InvalidQuery`/
`MissingIdempotencyKey`/`ConsumerQueueMissingDeadLetter`, 401/403/404/409/500
semantics as delivered. Downstream AWS errors (EventBridge/SQS `ClientError`)
inside the verification block are **not** mapped to their raw codes — they
raise through the compensation path and surface as the 503 above (or the
delivered 500 for errors outside the verification block), so no internal
detail leaks.

### Repo test hygiene (D4/D5)

**D4 — root dev group provides the workspace members.** Root `pyproject.toml`
`[dependency-groups] dev` gains every workspace member (uv `workspace = true`
sources via `[tool.uv.sources]`), so a bare root `uv run pytest` can import
them:

```
galaxy-common, galaxy-fulfillment-dsl, galaxy-event-hub, galaxy-health,
galaxy-identity-access, galaxy-product-catalog, galaxy-product-ordering,
galaxy-sample-handler, galaxy-service-catalog, galaxy-cpq-simulator,
galaxy-stub-order-intake
```

plus the third-party test deps the suites import directly but no member pulls
in: **`pyyaml`** (`tests/contract/*_wsgi.py`, envelope-drift tests) and
**`moto`** (`tests/security/*`). `schemathesis` stays **ephemeral**
(`uv run --with schemathesis pytest ...`, per the delivered test docstrings —
`pytest.importorskip` makes the root run skip, not error, those suites).
`psycopg`, `pydantic`, `aws-lambda-powertools`, `pyjwt[crypto]` arrive
transitively via `galaxy-common`. Per-workspace runs keep their own
environments (unchanged). `uv.lock` updates accordingly.

**D5 — unique basenames.** Every colliding test module and helper is renamed
with a service prefix (pytest's default prepend import mode; no import-mode
change — the m-0119 `--import-mode=importlib` attempt is not repeated):

| Old basename (count) | New names |
|---|---|
| `test_migrations.py` (5) | `test_event_hub_migrations.py`, `test_identity_access_migrations.py`, `test_product_catalog_migrations.py`, `test_product_ordering_migrations.py`, `test_service_catalog_migrations.py` |
| `test_router.py` (4) | `test_event_hub_router.py`, `test_identity_access_router.py`, `test_product_catalog_router.py`, `test_product_ordering_router.py` |
| `test_package.py` (4) | `test_event_hub_package.py`, `test_identity_access_package.py`, `test_product_catalog_package.py`, `test_product_ordering_package.py` |
| `test_events.py` (4) | `test_common_events.py` (py-common), `test_product_catalog_events.py`, `test_product_ordering_events.py`, `test_service_catalog_events.py` |
| `test_repository.py` (3) | `test_product_catalog_repository.py`, `test_product_ordering_repository.py`, `test_service_catalog_repository.py` |
| `test_m2m.py` (3) | `test_product_catalog_m2m.py`, `test_product_ordering_m2m.py`, `test_service_catalog_m2m.py` |
| `test_handler.py` (3) | `test_common_handler.py` (py-common), `test_health_handler.py`, `test_sample_handler.py` |
| `test_domain.py` (3) | `test_product_catalog_domain.py`, `test_product_ordering_domain.py`, `test_cpq_domain.py` (simulators/cpq) |
| `fakedb.py` (5, helper) | `event_hub_fakedb.py`, `identity_access_fakedb.py`, `product_catalog_fakedb.py`, `product_ordering_fakedb.py`, `service_catalog_fakedb.py` |
| `principals.py` (5, helper) | `event_hub_principals.py`, `identity_access_principals.py`, `product_catalog_principals.py`, `product_ordering_principals.py`, `service_catalog_principals.py` |

The `fakedb`/`principals` renames fix the **shadowing** class (root run:
`from fakedb import Provider, ScriptedDB` resolved from whichever service's
tests dir entered `sys.path` first — the service-catalog `ImportError` in the
31-error run). Every importing file is updated in the same commit (the
`grep -rn "from fakedb\|from principals"` list: conftest.py + test modules in
all five services, plus `service-catalog/tests/memstore.py`). `memstore.py` is
unique — left as-is. The four `infra/lambda/*/tests/test_seed.py` files are
out of scope for both root (`norecursedirs` includes `infra`) and per-workspace
runs — left as-is.

**Unaffected:** per-workspace commands (`uv run pytest services/<c>/tests`)
are directory-based; there are no CI workflow files referencing test paths
(no `.github/workflows/` in the repo); archived test reports use
directory-based commands.

**Verification (build tasks):** `uv sync` then bare root
`uv run pytest --collect-only -q` → **zero collection errors** (the 31 errors
of the current run go to 0); `uv run pytest services/event-hub/tests -q` and
one other per-workspace run unchanged; combined-run **failures** from the
pre-existing m-0200 auth-fake interference are accepted per the factory
arbitration (board m-0309) — they are not collection errors and m-0200 stays
its own tracked defect.

### Test design hooks

**Unit (fakes — `services/event-hub/tests/`):** the `EventBusClient` fake in
the tests' conftest/fakedb gains `delete_rule`, `put_targets`, `remove_targets`,
`list_rules`, `list_tags_for_resource` with scriptable behavior (rule state
`ENABLED` after N polls; canary delivered or not; tag owner or not; rule
pagination). New/updated cases:

- activation happy path: rule created targeting the probe queue only; canary
  published with the derived match fields per query shape (table-driven over
  the five query keys + empty); swap order `PutTargets(delivery)` →
  `RemoveTargets(probe)`; `201`; record persisted.
- stage A timeout (rule never `ENABLED`) → 503 `DeliveryActivationTimeout`;
  compensation: `DeleteRule` called, hub-owned queues deleted, row retired;
  key not consumed (the raised `TmfApiError` propagates through the
  idempotency gateway).
- stage B timeout (canary never seen) → same outcome.
- policy read-back missing → 503 `DeliveryPolicyNotApplied` + compensation.
- unregister: `delete_rule` called (never `disable_rule`); `ResourceNotFound`
  → still 204; re-registration with a **different query** after unregister →
  201 (the rule name is free).
- sweeper reconciliation: orphan rule (no active row) deleted + metric; active
  row → kept; rule without `owner=event-hub` tag → kept; invalid consumer id
  in the rule name → skipped; paginated `list_rules`; one rule's failure does
  not abort the pass; reconciliation runs after the outbox sweep and its
  failure does not affect republish totals.

**Real-AWS integration (`tests/integration/test_event_hub_dev.py`, extended):**

1. register with `eventType=ProductSpecificationStateChangeEvent` → 201 →
   publish a matching event immediately → consumer queue receives it (the
   m-0082 case, now guaranteed);
2. unregister → `DescribeRule` raises `ResourceNotFoundException` (the rule is
   **gone**, not disabled);
3. re-register the same consumer with a different query → 201 → the new query
   delivers, the old one does not.

**Timeout-path coverage decision (deviation from the HLD risk mitigation,
recorded here):** the HLD's risk section suggested a real-AWS "force a timeout"
check. There is no way to enable a test-only toggle on a deployed Lambda per
test (the delivered `GALAXY_POLICY_FORCE_FAIL` precedent is an env var CDK
never sets — enabling it would need a redeploy), and the canary is synthesized
to match any valid pattern by construction, so no valid registration can be
made to time out on real AWS. The compensation path is therefore covered
deterministically by the unit fakes above (which exercise the exact
`_compensate` code path), and the real-AWS suite covers the happy path, rule
removal and re-registration. This is recorded for the security reviewer and
the test engineer.

**Contract tests:** the existing Schemathesis suite against
`contracts/openapi/event-hub.yaml` covers the new 503 example (documented
status code — no ST103 drift).