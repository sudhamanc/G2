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
  activation check (ADR-0010).** The rule is provisioned targeting a shared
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
- **D2 — Unregistration removes the hub-owned delivery rule (ADR-0011).**
  `DeleteRule` replaces `DisableRule` (delivery still stops first; the call is
  idempotent, `ResourceNotFoundException` = success). The registration
  compensation path switches from disable to delete likewise. Removing the rule
  frees the deterministic per-consumer rule name, so re-registration with a
  different query converges. Ownership rule unchanged: only `owner=event-hub`
  resources are touched; pre-provisioned queues stay with their owning stack.
  Alternative rejected: keep disable + a cleanup job (two mechanisms for one
  lifecycle, and disabled rules still block re-registration).
- **D3 — The existing outbox sweeper also reconciles orphaned hub-owned rules
  (ADR-0011).** Each scheduled run additionally deletes bus rules with the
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
id) and no PII or secrets; it never reaches a consumer queue.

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
  canary does not go through the publish boundary; it is an internal probe —
  the technical designer must ensure it cannot be confused with a platform
  event by any consumer, which the probe-first targeting guarantees).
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

*(Owned by the technical designer — to be written against the "For detailed
design" questions above, the contracts in `contracts/openapi/event-hub.yaml`
and the delivered code in `services/event-hub/src/event_hub/`.)*