# Design

## Context

Galaxy 2.0 has a delivered foundation (Aurora DSQL cluster + DynamoDB idempotency
table), a delivered `py-common` library (correlation logging, TMF models, OCC data
access, transactional outbox with the CloudEvents/TMF688 envelope, idempotency,
secret hygiene) and a delivered `identity-access` capability (Cognito user pool +
M2M client, Verified Permissions policy store, handler-side RS256/JWKS JWT auth and
a single fail-closed `IsAuthorized` Cedar decision). What does **not** exist yet is
the event backbone: no TMF688 hub/listener registration, no bus with per-consumer
delivery guarantees, no outbox recovery and no dead-letter redrive.

`py-common` already writes the outbox row and builds the envelope, but its
`Publisher` protocol is a stub — the EventBridge implementation "arrives in change
4" (this change). `identity-access` already provides the authn (JWT) and authz
(Cedar, fail closed) primitives every hub API must reuse. The order walking
skeleton that follows rides directly on this hub, so the hub must deliver reliable,
idempotent, correlation-preserving event flow before that change starts.

Constraints that shape the approach (AGENTS.md §2.4, §5, §7): an EventBridge custom
bus is the TMF688 hub; each consumer gets its own SQS queue + DLQ with
`maxReceiveCount` 5; every event is a CloudEvents 1.0 envelope
(`type = galaxy.<component>.<TmfEventType>`, `source` = component, `subject` =
resource id, extensions `correlationid`/`orderid`); events are written to the outbox
in the same DSQL transaction as the state change, published right after commit, and
a scheduled sweeper republishes anything left unpublished; consumers are idempotent,
deduplicating on event id; **no Amazon MQ/MSK/Kinesis**. Everything is serverless in
`us-east-2`, no VPC/NAT, scale-to-zero, cost-minimal.

## Goals / Non-Goals

**Goals:**

- Deliver the `event-hub` capability as observable behavior: TMF688 hub/listener
  registration, the event bus, per-consumer isolated delivery with dead-letter, the
  outbox sweeper, idempotent consumption and dead-letter redrive.
- Enforce the platform event envelope at a single hub boundary so a malformed
  envelope is rejected with a named missing field and never delivered.
- Preserve `correlationid`/`orderid` end to end (publisher → bus → queue → consumer
  logs) so one order's trace follows its events across components.
- Authenticate and authorize every hub API from day one (Cognito JWT + Cedar, fail
  closed), reusing the delivered `identity-access` primitives.
- Prove the whole path with a small demonstration publisher/consumer pair (not the
  CPQ/Cosmos/OSO/NRM simulators): publish → deliver → fail 5× → dead-letter →
  redrive → dedupe, plus sweeper recovery and an unauthenticated 401.

**Non-Goals:**

- Hub-emitted subscription-lifecycle events (`EventSubscriptionCreateEvent` and
  siblings) — out of scope per the proposal.
- The Studio operations cockpit UI and Project Portal event views (later initiatives);
  this change delivers the dead-letter list/inspect/redrive **API** the cockpit will
  consume.
- ADK agents and MCP tool exposure for the hub (agents initiative).
- The CPQ/Cosmos/OSO/NRM simulators and any real external system.
- Per-order FIFO grouping policy beyond the decided default (see Decisions D6); FIFO
  support is deferred to a consumer that actually needs per-order ordering.
- Cross-region anything and any always-on compute.

## Decisions

- **D1 — Publishing goes through a hub-boundary publish API, not direct `PutEvents`
  (ADR-0001).** Components call an internal hub publish endpoint that validates the
  CloudEvents envelope (naming, required extensions) and only then does `PutEvents`
  on the bus. This is the only way to satisfy "rejected **at the hub boundary** …
  reported to the publisher" — EventBridge itself accepts any well-formed `PutEvents`
  call and cannot reject a missing extension. Alternative considered: publishers call
  `PutEvents` directly and validation lives in `py-common` (rejected: the error would
  come from the library, not the hub, and the hub could not reject anything).
- **D2 — Per-registration delivery provisioning (ADR-0002).** A listener registration
  provisions its own delivery pipeline: an SQS queue + DLQ (`maxReceiveCount` 5) and an
  EventBridge bus rule whose pattern is derived from the registration query. Unregistration
  disables the rule (stops delivery) and retires the queue. Alternative considered: a
  static fan-out router Lambda that reads all subscriptions and routes (rejected: adds a
  compute hop and a shared failure point, and duplicates filtering EventBridge already
  does natively).
- **D3 — The hub is the bus; it emits no events of its own in this change.** The hub
  carries other components' TMF events unchanged. Subscription-lifecycle events are
  explicitly out of scope (proposal), so the hub produces zero events here — this keeps
  the change's event surface empty and avoids bootstrapping a consumer for its own events.
- **D4 — Authn/authz reuse `identity-access` exactly.** Hub APIs are protected
  handler-side with `tmf_handler(auth=AuthConfig(...))` (RS256/JWKS against the Cognito
  pool) and a single fail-closed `galaxy_common.policy.authorize` Cedar decision, matching
  the delivered identity-access pattern (401 → TMF Error, 403 deny, 503 policy-service
  unavailable). The hub adds its own Cedar policies for hub operations restricted to an
  operator role. No anonymous endpoints.
- **D5 — Idempotent consumption is a consumer contract, demonstrated by the demo
  consumer.** Dedup state lives in a DynamoDB table keyed by (consumer, eventId) with a
  TTL. `py-common` is consumed as-is (per the proposal); a shared dedupe helper can be
  promoted into `py-common` in a later change, not this one.
- **D6 — Standard (non-FIFO) delivery queues by default.** AGENTS.md §2.4 allows FIFO
  "grouped by order id only where per-order ordering is required." No consumer in this
  change requires per-order ordering, so all delivery queues are standard. A FIFO
  registration attribute is a later, additive change if a projection consumer needs it.
- **D7 — The outbox stays with each publishing component; one sweeper reads them all.**
  Per the proposal, the outbox lives with each publisher (`py-common`'s contract,
  schema-qualified DSQL tables); a single scheduled sweeper iterates the registered
  component schemas, republishes rows unpublished past a bounded delay, and marks them
  published. Consumer dedupe (D5) makes a rare double-publish harmless.

## Risks / Trade-offs

- **`orderid` required on every event vs. `py-common` omitting it for non-order events.**
  The spec delta requires both `correlationid` and `orderid` on every envelope and rejects
  any envelope missing either, but `py-common.build_envelope` omits `orderid` when
  `order_id is None`. As written, the first non-order event (catalog lifecycle, inventory,
  …) will be rejected at the hub boundary, and there is no meaningful `orderid` for a
  non-order event. **This is raised as a CHANGES_REQUESTED issue for `product-analyst`
  and board thread m-0025.** The design implements the spec as written (both extensions
  required); if the resolution is "orderid only on order-scoped events," the validation
  rule narrows accordingly without changing the rest of this design.
- **Runtime infrastructure provisioning.** Creating queues and bus rules at registration
  time means the hub mutates AWS state on a user command. Mitigations: least-privilege
  IAM scoped to the hub's own queue/rule namespace, idempotent provisioning, and explicit
  retirement on unregister. EventBridge custom-bus rule quota is bounded; the showcase has
  a handful of consumers, far below the limit.
- **Publish path depends on the hub being up.** A failed immediate publish leaves the
  outbox row unpublished; the sweeper recovers it (this is the designed behavior and part
  of the demo). The trade-off is eventual (not instant) delivery for that one event.
- **Double-publish from the sweeper.** If a publish succeeds but the `published_at` update
  is delayed, a later sweep can republish. Consumer dedupe on `eventId` (D5) makes this
  effect-free, exactly as the spec's "Sweeper does not duplicate published events"
  scenario allows.
- **Contract tests cannot catch real IAM gaps.** Board red-flag m-0015 (identity-access)
  showed moto-mocked DynamoDB passing while a real grant was missing. The hub's command
  handlers (registration, redrive) and the sweeper need at least one real-AWS integration
  check before "done," not only Schemathesis/moto.
- **Trade-off: hub-boundary publish adds a synchronous hop.** Every publish is an HTTP call
  to the hub before `PutEvents`. Accepted: it is the price of a single validation point and
  it is off the critical path (outbox + sweeper absorb failures).

## Migration Plan

This is a greenfield capability — there is no existing event backbone to migrate. The
delivery is additive:

1. Provision the event-hub stack (custom bus, per-consumer queue/DLQ templates, sweeper
   schedule, hub Lambdas, HTTP API, DSQL migrations, DynamoDB dedupe table) in `dev`
   (us-east-2) via the baseline CDK app.
2. Apply the hub's DSQL migrations (`event_subscription`, `event_redrive_audit`) with the
   existing `schema_migrations` ledger pattern (re-deploy is a no-op).
3. Add the hub's Cedar policies to the existing Verified Permissions policy store and the
   hub's M2M client + operator role mapping in Cognito (additive; no change to existing
   identity-access policies).
4. Wire `py-common`'s `Publisher` protocol to the real hub publish implementation so
   existing and future components publish through the hub.
5. Deploy the demonstration publisher/consumer pair and run the demo story end to end.

No existing behavior changes; `identity-access` and `py-common` are consumed as-is.

## Open Questions

- None blocking. The `orderid` scope question is **not** deferrable — it changes the
  validation the technical designer implements — so it is raised as a CHANGES_REQUESTED
  issue and board thread m-0025 rather than parked here.

## For detailed design

Questions the technical designer must answer (HLD leaves these open):

1. Exact TMF688 version and the `hub`/`listener` resource + `query` field shapes derived
   from the published TMF spec (§8.1: v5 where published, else v4); pin it in
   `contracts/openapi/event-hub.yaml`.
2. DSQL DDL for `event_subscription` and `event_redrive_audit` respecting DSQL limits
   (no `CREATE TYPE` → `text`+`CHECK`; `jsonb` not indexable → promote every filter/sort
   field to a typed column; `CREATE INDEX ASYNC`; UUID PKs).
3. The envelope → `PutEvents` mapping (`EventBusName`, `DetailType`, `Source`, `Detail`)
   and the EventBridge rule-pattern syntax that expresses the registration query
   (event type + subject/`orderid`) for D2.
4. Queue naming, the demo consumer's event-source-mapping provisioning, and queue/rule
   retirement on unregister (drain vs. delete vs. disable).
5. DLQ redrive mechanics (receive-from-DLQ → send-to-source-queue) and the message-id
   key (SQS `MessageId` vs. envelope `eventId` carried as a message attribute) so the
   spec's "unknown message id → 404" is well-defined.
6. Dedupe table schema (PK/SK/TTL) and the demo consumer's dedupe logic (D5).
7. Sweeper schedule, the bounded republish delay, and OCC-safe `published_at` update.
8. IAM per function (least privilege, `cdk-nag` clean) — and at least one real-AWS
   integration check for the command handlers and sweeper (see Risks / m-0015).
9. Cedar policy text for hub operations (register, unregister, list, redrive) and the
   operator role binding; error-model mapping (TMF `Error`) per endpoint.
10. `contracts/asyncapi/event-hub.yaml` describing the platform envelope that every
    component's AsyncAPI contract will reference.

## High-level design

### Component view

```mermaid
flowchart TB
    subgraph External["External / simulated (not built here)"]
        CPQ["CPQ / Cosmos / OSO / NRM simulators"]
    end

    subgraph Existing["Existing (delivered)"]
        PYCOMMON["py-common\noutbox + envelope + Publisher protocol\nauth (JWT) + policy (Cedar)"]
        IDACCESS["identity-access\nCognito pool + M2M\nVerified Permissions store"]
        DSQL[("Aurora DSQL\nfoundation cluster")]
        IDEMP[("DynamoDB\nidempotency table")]
    end

    subgraph New["New (this change)"]
        HUBAPI["event-hub HTTP API\n(hub/listener + publish + dead-letter)"]
        HUBFN["event-hub Lambdas\nregistration · publish · sweeper · redrive"]
        BUS[["EventBridge custom bus\ngalaxy-events (the TMF688 hub)"]]
        Q["per-consumer SQS queue\n+ DLQ (maxReceiveCount 5)"]
        DEDUP[("DynamoDB\nevent_dedupe (consumer,eventId,TTL)")]
        SUB[("DSQL\nevent_subscription · event_redrive_audit")]
        DEMOPUB["demo publisher\n(sample data, this capability)"]
        DEMOC["demo consumer\n(sample data, this capability)"]
    end

    subgraph Planned["Planned (later components)"]
        COMPS["product-ordering · orchestration ·\nproject-management · … (publish/subscribe)"]
    end

    CPQ -.->|TMF622 orders| COMPS
    COMPS --> PYCOMMON
    DEMOPUB --> PYCOMMON
    PYCOMMON -->|outbox row in txn| DSQL
    PYCOMMON -->|publish via hub boundary| HUBAPI
    HUBAPI --> HUBFN
    HUBFN -->|validate envelope → PutEvents| BUS
    HUBFN -->|provision queue+rule / audit| SUB
    BUS -->|rule match → fan-out| Q
    Q -->|event source mapping| DEMOC
    Q -->|event source mapping| COMPS
    DEMOC -->|dedupe on eventId| DEDUP
    COMPS -->|dedupe on eventId| DEDUP
    HUBFN -->|scheduled sweep| DSQL
    HUBAPI -.->|JWT + Cedar| IDACCESS
    HUBFN -.->|JWT + Cedar| IDACCESS

    classDef new fill:#e8f0fe,stroke:#4285f4;
    classDef existing fill:#e6f4ea,stroke:#34a853;
    classDef planned fill:#fef7e0,stroke:#fbbc04,stroke-dasharray: 4 3;
    class HUBAPI,HUBFN,BUS,Q,DEDUP,SUB,DEMOPUB,DEMOC new;
    class PYCOMMON,IDACCESS,DSQL,IDEMP existing;
    class COMPS planned;
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `event-hub` | TMF688 hub/listener registration (register, list, get, unregister); the event bus; per-consumer delivery queues + DLQ; outbox sweeper; dead-letter list/inspect/redrive; hub-boundary envelope validation | TMF688 (`hub` subscription resource; listener delivery) | `event-hub` |
| `py-common` | Transactional outbox writer, CloudEvents/TMF688 envelope builder, `Publisher` protocol (now backed by the hub publish path), JWT auth, Cedar `authorize`, idempotency, secret hygiene | — (library) | `py-common` (consumed as-is) |
| `identity-access` | Cognito user pool + M2M client (JWT), Verified Permissions policy store; provides the authn/authz the hub APIs reuse | TMF672 (roles) | `identity-access` (consumed as-is) |
| foundation | DSQL cluster, DynamoDB idempotency table | — | `platform-baseline` (consumed as-is) |
| demo publisher / consumer | Sample data exercising the full path (publish → deliver → fail 5× → dead-letter → redrive → dedupe) | — | `event-hub` (sample data) |

### Key flows

**Sync path — listener registration (TMF688).**

```mermaid
sequenceDiagram
    participant Op as Operator (Cognito JWT)
    participant API as event-hub HTTP API
    participant Hub as event-hub Lambda
    participant VP as Verified Permissions
    participant DSQL as Aurora DSQL
    participant EB as EventBridge bus + SQS

    Op->>API: POST /hub {callback, query} + Idempotency-Key
    API->>Hub: route (handler-side JWT verified)
    Hub->>VP: IsAuthorized(hub.register)
    alt Cedar deny / policy unavailable
        VP-->>Hub: deny / unavailable
        Hub-->>Op: 403 (TMF Error) / 503 fail-closed
    else allow
        Hub->>DSQL: idempotency check + insert event_subscription
        Hub->>EB: provision queue + DLQ (maxReceiveCount 5) + bus rule from query
        Hub-->>Op: 201 + subscription resource (id, href, @type)
    end
```

**Async path — publish, deliver, consume (and sweeper recovery).**

```mermaid
sequenceDiagram
    participant Pub as Publisher (component / demo)
    participant PC as py-common outbox
    participant DSQL as Aurora DSQL
    participant API as event-hub publish API
    participant Bus as EventBridge bus
    participant Q as Consumer SQS queue
    participant C as Consumer Lambda
    participant SW as Outbox sweeper (scheduled)

    Pub->>PC: state change + event (same txn)
    PC->>DSQL: commit state + outbox row (unpublished)
    Pub->>API: publish(envelope) [immediate, after commit]
    API->>API: validate envelope (type/source/subject/correlationid/orderid)
    alt envelope malformed
        API-->>Pub: 400 naming the missing field (not delivered)
    else valid
        API->>Bus: PutEvents
        Bus->>Q: rule match → fan-out to consumer queue
        Q->>C: event source mapping
        C->>C: dedupe on eventId (event_dedupe)
        C->>C: apply effect once; logs carry correlationid/orderid
        API->>DSQL: mark outbox row published
    end
    Note over Pub,DSQL: If immediate publish failed, the outbox row stays unpublished…
    SW->>DSQL: scan rows unpublished past bounded delay
    SW->>Bus: republish (consumer dedupe makes a double-publish harmless)
    SW->>DSQL: mark published
```

**Failure path — poison message → dead-letter → redrive.**

```mermaid
sequenceDiagram
    participant Q as Consumer queue
    participant C as Consumer Lambda (always fails on ev-1)
    participant DLQ as Consumer dead-letter
    participant Op as Operator (Cognito JWT)
    participant API as event-hub dead-letter API
    participant VP as Verified Permissions
    participant DSQL as event_redrive_audit

    Q->>C: deliver ev-1 (attempt 1..5)
    C--xQ: handler fails each time
    Q->>DLQ: after maxReceiveCount 5 → move to dead-letter (no more auto-retry)
    Op->>API: fix consumer, then POST /deadLetter/{id}/redrive
    API->>VP: IsAuthorized(hub.redrive)
    alt deny / unavailable
        VP-->>API: deny / unavailable
        API-->>Op: 403 (TMF Error) / 503 fail-closed; message stays in DLQ
    else allow
        API->>Q: receive from DLQ → send back to consumer queue
        API->>DSQL: record audit (operator, time, message id)
        API-->>Op: 200; ev-1 redelivered and processed
    end
    Note over Op,API: Unknown message id → 404 (TMF Error, non-empty code/reason)
```

### Events

The hub **produces no events of its own** in this change (D3). It is the bus that
**carries** every component's TMF events unchanged. The platform envelope contract
(`contracts/asyncapi/event-hub.yaml`) is the single reference all components use.

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.<component>.<TmfEventType>` (e.g. `galaxy.product-ordering.ProductOrderStateChangeEvent`) | the publishing component (via outbox → hub publish path) | every registered listener whose query matches | propagate a resource state change to interested consumers |

Envelope invariants enforced at the hub boundary (D1): `type` =
`galaxy.<component>.<TmfEventType>`, `source` = `urn:galaxy:<component>`, `subject` =
affected resource id, extensions `correlationid` and `orderid` present; payload carries
`eventId`/`eventTime`/`eventType`/`correlationId`. An envelope missing any required
field is rejected with an error naming the missing field and is never delivered. The
consumed side: consumers read from their per-consumer queue and dedupe on `eventId`.

### Data ownership

| Data | Owner | Store | Notes |
|---|---|---|---|
| Hub subscriptions (`event_subscription`) | event-hub | DSQL | registration resource; filter fields promoted to typed columns |
| Redrive audit (`event_redrive_audit`) | event-hub | DSQL | operator, time, message id, outcome |
| Consumer dedupe state (`event_dedupe`) | event-hub (shared table) | DynamoDB | (consumer, eventId) → TTL; consumer contract D5 |
| Outbox rows | each publishing component | DSQL (schema-qualified) | `py-common` contract; sweeper reads them |
| Idempotency records | platform | DynamoDB | foundation table, reused for command idempotency |
| Delivery queues / DLQs / bus rules | event-hub | SQS / EventBridge | provisioned per registration (D2) |

Projections/read models: none in this change — the hub is infrastructure. Status
projections are consumers' read models (later changes), fed by these events.

### Integration

- **Systems touched:** EventBridge custom bus, EventBridge Scheduler (sweeper), SQS
  (standard queues + DLQs), Lambda (hub handlers, sweeper, demo pair), API Gateway HTTP
  API, Aurora DSQL, DynamoDB, Cognito, Verified Permissions. No new external system; the
  demo uses the publisher/consumer pair, **not** the CPQ/Cosmos/OSO/NRM simulators.
- **Transport:** sync REST (hub/listener + dead-letter APIs, publish API); async
  (bus → per-consumer queue → event source mapping); scheduled (sweeper). Every inbound
  command supports the decided sync entry; registration is sync REST only (proposal
  assumption).
- **Auth:** Cognito JWT for users (operator) and M2M client credentials for components
  (publish); a single fail-closed Cedar decision per call (D4). No anonymous endpoints.
- **Simulator behavior needed:** none. The demo publisher/consumer are sample data owned
  by this capability, with configurable failure (to force the 5× dead-letter path) and
  a deliberately failing immediate-publish (to exercise sweeper recovery).

### Agents and MCP

None in this change (proposal out-of-scope). The dead-letter list/inspect/redrive API is
the surface the Studio operations cockpit — and, later, an orchestration/fallout agent —
will consume; MCP tool exposure for the hub belongs to the agents initiative.

### Security

- **Trust boundaries:** publisher → hub publish API (M2M client credentials); operator →
  hub registration/dead-letter APIs (Cognito JWT); bus → consumer queue (intra-AWS,
  queue policy restricted to the hub's rule and the consumer's role).
- **Authn/authz:** handler-side RS256/JWKS JWT verification against the Cognito pool and
  a single fail-closed `IsAuthorized` Cedar decision (D4). Missing/expired/tampered token
  → TMF 401; Cedar deny → TMF 403; policy-service unavailable/timeout → TMF 503 (never
  allow). Hub operations (register, unregister, list, redrive) are restricted to an
  operator role via new Cedar policies in the existing policy store.
- **Secrets:** none new. `py-common`'s secret-hygiene guard rejects any secret-shaped
  value in an envelope before it is stored or published, so no secret can ride an event.
- **Data classification:** event payloads may carry order/customer-adjacent data; no PII
  or secrets in events (guarded). The redrive audit records operator identity (admin-only
  readable, consistent with identity-access audit).
- **SSRF:** the registration `callback` is a logical/SQS delivery target in this change;
  there is **no outbound HTTP fetch to a caller-supplied callback**, so there is no SSRF
  surface here. If external HTTP callback subscribers are added later, the integration
  hub's SSRF guard (registered hosts only, no private/link-local/metadata ranges) applies.
- **Input validation:** all hub inputs (callback, query, message id, redrive) validated;
  TMF `Error` model on every failure.

### NFRs

- **Sync API latency:** registration p95 < 500 ms (includes queue + rule provisioning);
  publish, dead-letter list/inspect and redrive p95 < 300 ms.
- **Delivery latency:** bus → consumer queue p95 < 5 s (EventBridge native fan-out).
- **Showcase volumes:** tens of events per order, hundreds per demo run, a handful of
  consumers — far below EventBridge/SQS/Lambda quotas.
- **Availability:** hub API and bus are multi-AZ serverless (effectively 99.9%+); the
  publish path is resilient by design — a failed immediate publish is recovered by the
  sweeper, not lost (at-least-once delivery + consumer dedupe = exactly-once effect).
- **Idle-cost note:** **near zero.** Every service is scale-to-zero / pay-per-use:
  Lambda, API Gateway HTTP API, EventBridge (bus + Scheduler), SQS, DynamoDB, DSQL
  (storage-only when idle). **No service with an hourly charge is introduced.** EventBridge
  custom-bus and Scheduler availability on the Free plan must be confirmed at deploy
  (`aws freetier get-account-plan-state`); if unavailable, that is a §7 deviation needing
  an ADR + human approval (none is expected — the foundation already runs DSQL/Cognito/VP).

### AWS fit

- **Services used:** EventBridge custom bus + Scheduler, SQS (standard + DLQ), Lambda,
  API Gateway HTTP API, Aurora DSQL, DynamoDB, Cognito, Verified Permissions, CloudWatch.
- **AGENTS.md §7 confirmation:** all resources in `us-east-2`; **no VPC/NAT** (everything
  is invoked over HTTPS/ESM, no VPC-bound service); **Free-plan friendly** (no MSK/Kinesis/
  Neptune/MemoryDB; no Amazon MQ); **no cross-Region** features; scale-to-zero everywhere;
  every resource tagged `project=galaxy`, `env=dev`, `component=event-hub`; `cdk-nag`
  clean; only service/execution roles (no IAM users). No deviation from §2.4/§5/§7 — the
  design stays entirely inside the decided architecture.