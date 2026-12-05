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

- **`orderid` scope (RESOLVED — board thread m-0025, factory decision).** The original spec
  delta required both `correlationid` and `orderid` on every envelope, but `py-common.build_envelope`
  omits `orderid` when `order_id is None` (non-order events). **Ruling:** `correlationid` is required
  on every envelope; `orderid` is required only on order-scoped events (type/subject is an order
  resource). Non-order events omit `orderid` and are not rejected. The spec delta was narrowed to
  match, and the hub-boundary validation rule narrows accordingly without changing the rest of this
  design. No `py-common` rework.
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

- None blocking. The `orderid` scope question was raised as CHANGES_REQUESTED issue hld-1 and
  board thread m-0025, and is now **resolved** by factory decision: `correlationid` required on
  every envelope, `orderid` required only on order-scoped events. The spec delta and this design
  were narrowed to match; the technical designer implements the narrowed rule.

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

## Detailed design

### Answers to the HLD "For detailed design" questions

| # | Question | Answered in |
|---|---|---|
| 1 | TMF688 version, `hub`/`listener` shapes, query grammar | Contracts; Workflows › Query → rule pattern |
| 2 | DSQL DDL for `event_subscription` / `event_redrive_audit` | Data model › DSQL |
| 3 | Envelope → `PutEvents` mapping and rule-pattern syntax | Workflows › Publish path |
| 4 | Queue naming, demo consumer ESM, retirement policy | Workflows › Provisioning and retirement |
| 5 | DLQ redrive mechanics and the message-id key | Workflows › Redrive; Error model |
| 6 | Dedupe table schema and consumer dedupe logic | Data model › DynamoDB; Handlers › demo consumer |
| 7 | Sweeper schedule, bounded delay, OCC-safe `published_at` | Workflows › Outbox sweeper |
| 8 | IAM per function + real-AWS integration check | Security and IAM; Test design hooks |
| 9 | Cedar policy text, operator role binding, error mapping | Security and IAM › Cedar; Error model |
| 10 | `contracts/asyncapi/event-hub.yaml` | Contracts › AsyncAPI |

Design decisions added here (the HLD left them to the LLD; D10 was added in the
threat-model rework):

- **D8 — Cedar action namespace.** `galaxy_common.policy.authorize` hard-codes the action
  entity type `GalaxyIdentity::Action` (`policy.py`). The hub's operations therefore register
  their actions under that namespace (`GalaxyIdentity::Action::"registerHub"` etc.) so the
  delivered helper is consumed as-is; renaming the namespace platform-wide is a later change.
  The hub's policies live in the **existing** policy store (additive `CfnPolicy` resources),
  and the store's reference schema gains the hub actions additively (validation stays `OFF`
  for the showcase, as delivered).
- **D9 — Outbox table naming (resolves board thread m-0027).** The HLD's D7 says
  "schema-qualified DSQL tables", but `py-common`'s `OutboxWriter` validates table names
  against `^[a-z_][a-z0-9_]*$` (no dots), and the HLD consumes `py-common` as-is. The LLD
  therefore uses **component-prefixed outbox table names** (`demo_outbox`, later
  `product_ordering_outbox`, …) in the shared database — the DSQL skill's prefix option —
  and the single sweeper iterates a CDK-maintained registry via `GALAXY_OUTBOX_TABLES`
  (comma-separated, validated with the same regex). "The outbox stays with each publishing
  component; one sweeper reads them all" (D7) holds unchanged.
- **D10 — Publishing M2M clients are bound to their source component (threat-model TM-01).**
  The blanket `permit(principal is Client, …publishEvent…)` grant is **rejected**: it would
  let any M2M client publish events impersonating any component's `source`. Instead, the
  publish handler passes the envelope's source component into the Cedar decision context
  (`extra_context={"sourceComponent": <component>}`) and each publishing client gets a
  policy binding it to the component(s) it may publish as, matched on that context key
  (policy text in Security and IAM › Cedar). A client publishing under a `source` it is not
  bound to is denied → TMF `403` (fail closed, same error path as any deny). The demo
  publisher's client is bound to `demo` only — the demo publishes as `urn:galaxy:demo`
  (`galaxy.demo.DemoOrderStateChangeEvent` / `galaxy.demo.DemoStateChangeEvent`), never
  impersonating a real component; the contract's `product-ordering` examples remain
  illustrative of real-component traffic. Each future component adds its own M2M client and
  a one-line policy (or joins the shared client's permitted set via `context.sourceComponent
  in [...]`).

### Contracts

**Added — `contracts/openapi/event-hub.yaml`** (OpenAPI 3.1, lint-clean with
`npx --yes @redocly/cli lint`). Base path `/tmf-api/event/v4` (the TMF688 v4 base path).
Operations:

| Operation | Method + path | TMF basis | Principal |
|---|---|---|---|
| `registerListener` | `POST /hub` | TMF688 v4 `POST /hub` (`EventSubscriptionInput {callback, query}`) | operator (user JWT) |
| `listHub` | `GET /hub` | Galaxy extension (TMF688 v4 has no root hub collection; the spec requires "listable with paging") | operator |
| `retrieveHub` | `GET /hub/{id}` | TMF688-style item read | operator |
| `unregisterListener` | `DELETE /hub/{id}` | TMF688 v4 `DELETE /hub/{id}` → 204 | operator |
| `publishEvent` | `POST /publish` | Galaxy extension (ADR-0001 hub boundary) | machine (M2M client credentials) |
| `listDeadLetter` | `GET /deadLetter` | Galaxy extension (cockpit surface) | operator |
| `retrieveDeadLetter` | `GET /deadLetter/{id}` | Galaxy extension | operator |
| `redriveDeadLetter` | `POST /deadLetter/{id}/redrive` | Galaxy extension | operator |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields; `offset`/`limit` with
`X-Total-Count`/`X-Result-Count`; `fields=` selection; the TMF `Error` schema on every
failure; `Idempotency-Key` on `POST /hub` and `POST /deadLetter/{id}/redrive` (required) and
optional on `POST /publish` (natural key: the envelope `id`); `X-Correlation-Id` on every
request and response. The `cognitoBearer` security scheme, the shared `Error` schema,
parameters, headers and generic responses are **cross-file `$ref`s to
`identity-access.yaml`** (the established pattern); `PATCH` is deliberately absent — a
registration's `callback`/`query` are immutable in this change (replace = unregister +
register).

**TMF version pin (Q1).** TMF688 **v4.0.0** — verified against `tmforum-apis/TMF688-Event`
master, the latest published version (no v5 exists). The published `Hub` resource
(`{id, callback, query}`) and `EventSubscription` shape (`{id, callback, query}`) are
carried verbatim; Galaxy adds the TMF630 identity fields plus `consumerId`, `state`
(`active` | `retired`), `createdAt`, `retiredAt`. The published `query` is a free-form
"query string used to filter notifications"; Galaxy **pins its grammar** (below) because
the hub must derive an EventBridge rule pattern from it.

**Query grammar (pinned).** `&`-separated `key=value` pairs (values URL-encoded), keys
restricted to `component`, `eventType`, `subject`, `orderid`, `source`, each with a single
exact-match value. Empty/absent query matches every event. Unknown key, empty value,
malformed syntax, or a value over 256 characters (whole query over 2048) → `400`
(`InvalidQuery`). The `callback` grammar is pinned to
`sqs:<consumerId>` (`consumerId` matching `^[a-z][a-z0-9-]{1,39}$`); `https:` callbacks are
rejected with `400` (`InvalidCallback`) — HTTP callback delivery is a later change behind
the integration hub's SSRF guard, so this change has **no SSRF surface** (HLD Security).

**Added — `contracts/asyncapi/event-hub.yaml`** (AsyncAPI 3.0.0, lint-clean; Q10). The
single platform envelope contract: server `galaxy-events` (the EventBridge custom bus),
channel `galaxyEvents` (address `galaxy-events`), operation `publishPlatformEvent`
(`action: send`, M2M security), message `PlatformEventEnvelope` with two examples
(order-scoped with `orderid`; non-order without). Schemas `CloudEventsEnvelope` and
`TmfEventPayload` encode every invariant: `specversion: "1.0"`, `id` (UUID, `= data.eventId`),
`source` pattern `^urn:galaxy:[a-z0-9-]+$`, `type` pattern
`^galaxy\.[a-z0-9-]+\.[A-Za-z][A-Za-z0-9]*Event$`, `subject`, `datacontenttype`, required
`correlationid` extension, `orderid` extension (required only on order-scoped events —
documented, not conditionally expressible in JSON Schema), and the TMF payload
(`eventId`/`eventTime`/`eventType`/`correlationId`/`event`). The channel description
documents the SQS delivery wrapping: consumers read the EventBridge event JSON whose
`detail` is the envelope, unchanged. **Sync rule:** the OpenAPI `EventEnvelope` schema (the
publish request body) is kept structurally identical to the AsyncAPI `CloudEventsEnvelope`;
if one changes, both change (a drift test compares them — see Test design hooks).

**Changed — `packages/py-common`** (additive, per HLD Migration Plan step 4):
`galaxy_common.events.HubPublisher` implements the existing `Publisher` protocol —
`POST {GALAXY_HUB_PUBLISH_URL}` with the envelope as body and a bearer token from an
injected token provider (the demo publisher supplies the M2M client-credentials fetch).
On `400 InvalidEnvelope` it raises with the hub's message (the publisher logs it; the
outbox row stays unpublished and the sweeper retries — a permanently malformed row needs a
publisher fix, documented in Error model). No change to `build_envelope`, `OutboxWriter`
or the envelope contract.

### Data model

#### DSQL (Q2)

Migrations in `services/event-hub/migrations/`, one DDL statement per file, applied by
`galaxy_common.db.migrate` (the `schema_migrations` ledger; re-deploy is a no-op):

```sql
-- 0001_event_subscription.sql — TMF688 hub registrations.
CREATE TABLE event_subscription (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  callback        text NOT NULL,                -- "sqs:<consumerId>" (pinned grammar)
  consumer_id     text NOT NULL,                -- promoted from callback; filtered on
  query           text NOT NULL DEFAULT '',     -- raw query string (opaque; '' = match all)
  query_json      jsonb NOT NULL DEFAULT '{}'::jsonb,  -- parsed query; NEVER filtered/sorted
  state           text NOT NULL DEFAULT 'active'
                  CHECK (state IN ('active', 'retired')),
  queue_name      text,                         -- provisioned delivery queue
  dlq_name        text,                         -- provisioned dead-letter queue
  rule_name       text,                         -- provisioned EventBridge rule
  queue_hub_owned boolean NOT NULL DEFAULT true,-- hub deletes it on unregister (see retirement)
  created_by      text NOT NULL,                -- caller subject (audit)
  created_at      timestamptz NOT NULL DEFAULT now(),
  retired_at      timestamptz
);

-- 0002_event_redrive_audit.sql — append-only redrive audit.
CREATE TABLE event_redrive_audit (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  consumer_id    text NOT NULL,
  message_id     text NOT NULL,                 -- SQS MessageId (the redrive key)
  event_id       text,                          -- envelope eventId, when parseable
  operator       text NOT NULL,                 -- caller subject
  outcome        text NOT NULL CHECK (outcome IN ('redriven', 'failed')),
  correlation_id text,
  created_at     timestamptz NOT NULL DEFAULT now()
);

-- 0003..0005 — async indexes (DSQL rule 6), one statement per file:
CREATE INDEX ASYNC idx_event_subscription_state ON event_subscription (state);
CREATE INDEX ASYNC idx_event_subscription_consumer ON event_subscription (consumer_id, state);
CREATE INDEX ASYNC idx_event_redrive_audit_created ON event_redrive_audit (created_at);
```

DSQL rules respected: UUID PKs (`gen_random_uuid()`); enums as `text` + `CHECK` (no
`CREATE TYPE`); every filtered/sorted field (`state`, `consumer_id`, `created_at`) is a
typed column — `query_json` is opaque and never indexed or filtered (the raw `query` text
drives rule provisioning; the parsed form is for Studio introspection only); `CREATE INDEX
ASYNC` everywhere; no temp tables; parameterized SQL only.

**One active registration per consumer** is enforced at the database level so it is genuinely
race-safe (factory arbitration, board m-0039/m-0040): a maintained guard column
`active_consumer_guard` holds `consumer_id` while `state = 'active'` and is `NULL` otherwise,
with a `CREATE UNIQUE INDEX ASYNC` on it (DSQL allows multiple `NULL`s in a unique index, so
retired rows never collide). `register_listener` inserts with the guard set and maps a
`UniqueViolation` to `409 AlreadyRegistered`; the preceding `SELECT … WHERE consumer_id = %s
AND state = 'active'` is only a fast path, not the guarantee — DSQL OCC serializes same-record
writes only, so a check-then-insert on distinct UUID primary keys would NOT be race-safe on its
own (two concurrent same-consumer registrations would both commit). Unregister/deactivate sets
the guard to `NULL`, freeing it. Migrations 0001 (column) and 0008 (unique async index).

**Outbox rows (D9 / m-0027):** each publishing component creates its own component-prefixed
outbox table with `py-common`'s `OUTBOX_DDL` (this change: `demo_outbox`, created by the
event-hub stack's migration custom resource as a byte-identical copy, the identity-stack
pattern). The sweeper iterates `GALAXY_OUTBOX_TABLES` (comma-separated; each name validated
against `^[a-z_][a-z0-9_]*$` before interpolation — identifiers cannot be parameterized,
the value is never user input).

#### DynamoDB

| Table | Keys | TTL | Purpose |
|---|---|---|---|
| `galaxy-event-dedupe` (shared, Q6) | PK `consumer_event_id` (S) = `<consumerId>#<eventId>` | `expires_at` (N, epoch s, now + 7 days) | consumer dedupe state (D5); one table for all consumers, keyed by the pair |
| `galaxy-event-demo-faults` (demo only) | PK `fault_key` (S); item `demo-consumer-poison` | none | the demo consumer's controllable fault flag (see Handlers) |
| platform idempotency table (existing) | Powertools idempotency records | 24 h (delivered) | command idempotency for `POST /hub`, `POST /publish`, redrive |

All on-demand (`PAY_PER_REQUEST`), no GSIs (single-key access), tagged per §7.

**Dedupe limitations (threat-model TM-07, recorded acceptance).**

1. **7-day TTL vs 14-day DLQ retention.** A dedupe claim expires 7 days after it is
   written, but a dead-lettered message can sit in the DLQ for up to 14 days (the DLQ
   retention). A redrive performed **after day 7** therefore finds no claim and the
   consumer would re-apply the effect. **Operational rule: redrive within 7 days** of the
   message dead-lettering (the DLQ's `ApproximateFirstReceiveTimestamp` / the demo story's
   timeline makes this visible). Redrive beyond 7 days is possible but loses dedupe
   protection — accepted for the showcase; a production system would align the TTL with the
   DLQ retention (≥ 14 days) or make the effect itself idempotent.
2. **Shared table, no per-key scoping.** `galaxy-event-dedupe` is shared by all consumers
   and DynamoDB cannot scope IAM permissions per key prefix, so every consumer role gets
   `GetItem/PutItem/DeleteItem` on the whole table — a compromised consumer could clear
   another consumer's claims (suppress or double-apply its events). Accepted for the
   showcase (consumers are trusted internal Lambdas); a later hardening could shard the
   table per consumer or move claims into each consumer's own store.

#### OCC hot spots and retry strategy

- `event_subscription` rows: register (insert) and unregister (state transition) are small
  single-row transactions wrapped in `galaxy_common.db.transaction` — OCC conflicts
  (`40001`/`OC000`) retry the whole transaction with jittered backoff (≤ 5 attempts,
  delivered helper); exhaustion maps to `503` (`map_exception`).
- `event_redrive_audit`: append-only inserts — no contention by construction.
- Outbox `published_at` updates: **conditional** (`UPDATE … WHERE id = %s AND published_at
  IS NULL`) — the condition is the guard, so there is no OCC conflict to retry; a no-op
  update simply means a concurrent publisher already marked it (harmless; consumer dedupe
  covers the rare double-publish).

### Workflows

**No durable functions in this change.** The hub is infrastructure: no plan items, no
plan coordinator, no plan-item executions (those arrive with `orchestration`). The only
long-running-shaped unit is the **outbox sweeper**, a plain scheduled Lambda (below) — no
`wait_for_callback`, no saga, no PONR, no jeopardy timers, no 1-year rollover guard apply
(nothing here can run near the 1-year durable limit; the guardrail question is moot). The
durable-execution step design, callbacks, compensation and PONR subsections of the LLD
template are therefore **N/A**, recorded here so the reviewer does not read it as an
omission.

#### Publish path (Q3) — envelope → `PutEvents`

The single write path to the bus (ADR-0001), shared by the HTTP publish handler and the
sweeper (same `publish_envelope()` domain function):

1. **Validate** the CloudEvents envelope (order below); failure → `400 InvalidEnvelope`
   with the message naming the missing/inconsistent field; the event is never put.
2. **`PutEvents`** on bus `galaxy-events` with the mapping:

| PutEvents field | Value |
|---|---|
| `EventBusName` | `galaxy-events` |
| `Source` | `envelope.source` (`urn:galaxy:<component>`) |
| `DetailType` | `envelope.type` (`galaxy.<component>.<TmfEventType>`) |
| `Detail` | the **whole envelope** (JSON) — extensions and `data` ride inside |
| `Resources` | `[envelope.subject]` |

Putting the whole envelope as `Detail` is what makes rule matching on `orderid` possible
(`detail.orderid`) and delivers the envelope to consumers unchanged.

**Validation rules** (the hub boundary; each violation names its field):

0. **Size bounds** (threat-model TM-05): the raw request body ≤ **250 KB** (under the
   PutEvents 256 KB entry limit, leaving room for the EventBridge wrapper); `subject` ≤ 512
   characters; each query value ≤ 256 characters and the whole `query` ≤ 2048 characters
   (enforced at registration — see Query grammar). Over the bound → `400 InvalidEnvelope`
   (`envelope exceeds maximum size`) / `400 InvalidQuery`.
1. JSON object; `specversion == "1.0"`; `id` is a UUID; `source` matches
   `^urn:galaxy:[a-z0-9-]+$`; `type` matches `^galaxy\.[a-z0-9-]+\.[A-Za-z][A-Za-z0-9]*Event$`;
   `subject` non-empty; `datacontenttype == "application/json"`; `data` present.
2. `data` carries `eventId` (UUID), `eventTime` (date-time), `eventType`, `correlationId`,
   `event` (object).
3. Extension `correlationid` present and non-empty — **required on every envelope**.
4. Extension `orderid` present and non-empty — **required only on order-scoped events**,
   operationalized deterministically: the TMF event name (last segment of `type`) contains
   `Order` (e.g. `ProductOrderStateChangeEvent`, `CancelProductOrderCreateEvent`,
   `ServiceOrderStateChangeEvent`). Non-order events omit it and are accepted (the RESOLVED
   board rule m-0025). Subject-based detection is impossible at the boundary without a
   resource registry, so `type` is the sole order-scope signal — documented in both
   contracts.
5. Consistency: the component in `type` equals the component in `source`;
   `data.eventId == id`; `data.correlationId == correlationid`.
6. **Secrets guard at the boundary** (threat-model TM-03): run
   `galaxy_common.secrets.assert_no_secrets(envelope)` on the full envelope before
   `PutEvents` — the publisher-side guard in `OutboxWriter.write` does **not** protect a
   direct `POST /publish` caller, and the hub is the designated enforcement point
   (ADR-0001). A secret-shaped value → `400 InvalidEnvelope` with the message
   `secret-shaped value detected in event envelope` — the delivered `SecretLeakError`
   message never echoes the offending value, so the rejection cannot leak it. The envelope
   is never put, never stored.

**Caller↔component binding (D10).** Before validation, the handler extracts the claimed
component from `source` (best-effort) and calls
`authorize(action="publishEvent", resource="EventEnvelope", extra_context={"sourceComponent": …})`;
the Cedar policy denies any client not bound to that component → `403`. Order: parse the
JSON body (`400` on parse failure) → extract the claimed component (absent/invalid → the
Cedar condition cannot match → `403`, fail closed) → authorize → validate (rules 0–6) →
`PutEvents`.

**PutEvents rejections (TM-05).** The hub's publish path catches boto3 `ClientError` from
`PutEvents` whose code is a parameter-validation rejection (`InvalidParameterException` /
`ValidationException` — exact codes verified against boto3 at build time) and maps it to
`400 InvalidEnvelope` (`envelope rejected by the bus: <code>`) — a client error must not
surface as a contained `500`. Throttle/timeout codes keep their delivered mapping to `503`.

#### Query → EventBridge rule pattern (Q1/Q3)

Each registration's query becomes a bus rule event pattern (exact-match values only):

| Query key | Rule pattern fragment |
|---|---|
| `component=X` | `"source": [{"prefix": "urn:galaxy:X"}]` |
| `eventType=X` | `"detail-type": [{"suffix": ".X"}]` |
| `subject=S` | `"resources": ["S"]` |
| `orderid=O` | `"detail": {"orderid": ["O"]}` |
| `source=S` | `"source": ["S"]` (exact) |

Fragments are AND-ed into one pattern; an empty query yields
`{"source": [{"prefix": "urn:galaxy:"}]}` (match all). Value bounds (TM-05): each value
≤ 256 characters, whole query ≤ 2048 — over the bound → `400 InvalidQuery`. The pattern is
built as a **JSON structure from validated values** (never string-concatenated), so a
value cannot inject into the rule pattern (threat-model T-6). Example — the spec scenario's
listener (`eventType=ProductOrderStateChangeEvent&orderid=po-1`):

```json
{
  "detail-type": [{"suffix": ".ProductOrderStateChangeEvent"}],
  "detail": {"orderid": ["po-1"]}
}
```

EventBridge matches rule patterns against the `PutEvents` entry structure
(`source`/`detail-type`/`detail`/`resources`), so `detail.orderid` matching works on the
custom bus. The pattern is stored nowhere — it is re-derivable from `query` at any time
(provisioning, retirement, and the real-AWS integration check all re-derive it).

#### Provisioning and retirement (Q4, ADR-0002)

**Register** (`POST /hub`, idempotent via the gateway):

1. Validate callback (`sqs:<consumerId>`) and query grammar → `400` on violation.
2. DSQL transaction: one-active-per-consumer check → insert `event_subscription`
   (`state='active'`).
3. Provision (idempotent, in order):
   - `CreateQueue` `galaxy-eventhub-<consumerId>` (retention 345600 s = 4 days) — a no-op
     returning the existing URL when the consumer's stack pre-provisioned it (see below);
   - `CreateQueue` `galaxy-eventhub-<consumerId>-dlq` (retention 1209600 s = 14 days —
     longer than the source queue, per the SQS DLQ retention guidance);
   - `SetQueueAttributes` redrive policy `{"maxReceiveCount": "5", "deadLetterTargetArn":
     <dlqArn>}` on the source queue — **only on hub-owned queues** (see ownership);
   - `CreateRule` `galaxy-eventhub-<consumerId> (deterministic per consumer, review fix rc-2: a stranded active row from a failed persist is recoverable because unregister/retry re-derives the same name)` on bus `galaxy-events` with the
     derived pattern, target = the delivery queue ARN (`SqsParameters` none — standard
     queue, D6);
   - tag every hub-created resource `owner=event-hub` (plus the §7 tags).
4. On provisioning failure: compensate — set the row `state='retired'` (audit trail),
   re-raise; the idempotency gateway does **not** consume the key on exception, so the
   client retries with the same key. `CreateQueue`/`CreateRule` are idempotent, so a retry
   after partial provisioning converges (`RuleAlreadyExists` → describe-and-verify → treat
   as success).
5. `201` + the `Hub` resource + `Location` header.

**Queue ownership (the chicken-and-egg resolution).** A consumer's event source mapping
must exist at deploy time, but the hub provisions queues at registration time. Resolution:
a consumer stack may **pre-provision** its own delivery queue + DLQ + ESM (the demo
consumer does — CDK `Queue` with `deadLetterQueue: {maxReceiveCount: 5}` +
`EventSourceMapping`, `batchSize: 1`, visibility timeout 60 s, function timeout 60 s). The
hub's provisioning is **ensure-idempotent**: `CreateQueue` on an existing queue returns its
URL; the hub then **verifies** the pre-provisioned queue carries a redrive policy with
`maxReceiveCount=5` (`GetQueueAttributes`) and rejects registration with `400
InvalidCallback` (reason `ConsumerQueueMissingDeadLetter`) if it does not. Ownership is
decided by the `owner=event-hub` tag: the hub deletes queues on unregister **only if it
created them**; pre-provisioned queues are left to their owning stack (no drift, no
destructive surprise).

**Unregister** (`DELETE /hub/{id}`):

1. Read the row; not found or already `retired` → `404`.
2. `DisableRule` (stops delivery immediately — the spec-critical step; idempotent).
3. DSQL transaction: set `state='retired'`, `retired_at=now()` (single-row OCC).
4. If `queue_hub_owned`: `DeleteQueue` (delivery queue, then DLQ) — best-effort: a failure
   is logged + metriced (`OrphanQueue`) and never blocks the `204`. In-flight messages are
   discarded — unregister is an explicit operator action (documented trade-off).
5. `204`. Ordering rationale: the rule is disabled **before** the row is retired, so every
   failure mode converges on retry — a failure in step 2 leaves the row `active` (retry
   re-disables and retires); a failure in step 3 leaves delivery stopped with the row still
   `active` (retry: disable is a no-op, retire succeeds). Retiring first would strand a
   disabled-rule-but-active-row state that retry could never clean (retry would 404).

#### Redrive (Q5)

The dead-letter resource id is the **SQS `MessageId`** — verified: for standard queues the
original `MessageId` is preserved when SQS moves a message to the DLQ (only FIFO replaces
the dedup id), and a redrive (`SendMessage` back) creates a **new** `MessageId`. The
envelope `eventId` travels inside the message body (`detail.data.eventId`) and is recorded
in the audit, but is **not** the lookup key.

`POST /deadLetter/{id}/redrive` (idempotent via the gateway):

1. For each **active** registration (ordered by `created_at`): `ReceiveMessage` from its
   DLQ (long poll 1 s, up to 3 pages × 10 messages, **without** deleting), match
   `MessageId`. Not found anywhere → `404` (`NotFound`, non-empty code/reason), nothing
   touched. (Collision across DLQs is not possible in practice — `MessageId`s are unique
   per message; first match wins, documented.)
2. `SendMessage` the original body + message attributes back to the **source** queue (the
   consumer's receive counter restarts; the ESM redelivers).
3. `DeleteMessage` from the DLQ with the receipt handle.
4. Insert `event_redrive_audit` (`outcome='redriven'`, operator subject, `event_id` when
   the body parses). A failure of steps 2–3 after the receive → audit `outcome='failed'`,
   `503`; the message stays in the DLQ (receive visibility expires and it returns).
5. `200` + `RedriveResult {messageId, consumerId, eventId, redrivenAt}`.

`GET /deadLetter` lists the same live view (receive-without-delete across active
registrations' DLQs, `consumerId` filter, paging applied in-hub after collection);
`GET /deadLetter/{id}` inspects one. This is a **live read, not an index** — DLQ contents
are not replicated into DSQL (showcase volumes; a stored index would add a consumer-side
write path for no benefit here).

#### Outbox sweeper (Q7)

- **Trigger:** EventBridge Scheduler, `rate(1 minute)`, invoking `event-hub-sweeper`
  (plain Lambda — no auth: internal Scheduler invocation with its own IAM role; not an
  HTTP endpoint, so `tmf_handler` does not apply).
- **Bounded delay:** a row is eligible when `published_at IS NULL AND created_at <
  now() - interval '60 seconds'` (`GALAXY_OUTBOX_SWEEP_DELAY_SECONDS`, default 60 — the
  DSQL skill's outbox guidance).
- **Per run, per table** (from `GALAXY_OUTBOX_TABLES`): `SELECT id, payload FROM <table>
  WHERE published_at IS NULL AND created_at < %s
  AND NOT EXISTS (SELECT 1 FROM event_sweep_state s WHERE s.outbox_table = '<table>'
  AND s.row_id = <table>.id AND s.quarantined) ORDER BY created_at LIMIT 100` → for each
  row: `publish_envelope(payload)` (the shared publish path — validation + `PutEvents`);
  on success `UPDATE <table> SET published_at = now() WHERE id = %s AND published_at IS
  NULL` (conditional — OCC-safe by construction, no conflict retry needed) and delete any
  `event_sweep_state` row for it. A `PutEvents`/validation failure leaves the row
  unpublished for the next sweep and upserts `event_sweep_state` (`attempts + 1`,
  `first_failed_at`, `last_failed_at`, truncated `last_error` — never the payload or a
  secret). A `PutEvents` failure is also metriced (`PublishFailures`, warning log with the
  correlation id from the envelope).
- **Quarantine + alarm (threat-model TM-06).** The outbox schema is `py-common`'s (consumed
  as-is — no attempt column can be added to it), so attempt state lives in a **hub-owned**
  DSQL table `event_sweep_state` (below). After **N = 5** consecutive failed attempts on the
  same row the sweeper sets `quarantined = true` and stops re-attempting it; a CloudWatch
  alarm on the `PublishFailures` metric (threshold ≥ 1 over 5 min, SNS→on-call for the
  showcase) fires on the first persistent failure so a human investigates the malformed row
  (fix the publisher, or manually clear `quarantined` after correcting data). This bounds
  the republish loop: a permanently malformed row is retried at most 5 times, then parked.
- **Starvation (TM-06).** Because quarantined rows are excluded by the eligibility query's
  `NOT EXISTS`, they stop consuming the `LIMIT 100` window — a backlog of ≥ 100 stuck rows
  can no longer starve newer rows; each run advances past quarantined rows to fresh ones.
  (Without quarantine, `ORDER BY created_at LIMIT 100` would indeed starve newer rows
  behind ≥ 100 stuck older ones; the quarantine is what closes that.)
- **Double-publish:** if the immediate publish succeeded but the `published_at` update was
  delayed, a later sweep republishes — consumer dedupe on `eventId` makes it effect-free
  (the spec's "Sweeper does not duplicate published events" scenario allows exactly this).
- **Metrics/logs:** `SweptRows`, `RepublishedRows`, `PublishFailures`, `QuarantinedRows`,
  `OrphanQueue`; structured logs carry the sweeper's own correlation id per run.

**`event_sweep_state` DDL** (hub-owned; added to the migrations as `0006_event_sweep_state.sql`;
one DDL statement per file, `CREATE INDEX ASYNC` where needed):

```sql
CREATE TABLE event_sweep_state (
  outbox_table   text NOT NULL,          -- validated ^[a-z_][a-z0-9_]*$ (D9), never user input
  row_id         uuid NOT NULL,          -- the outbox row id (== envelope eventId)
  attempts       int NOT NULL DEFAULT 0,
  first_failed_at timestamptz,
  last_failed_at  timestamptz,
  quarantined    boolean NOT NULL DEFAULT false,
  last_error     text,                   -- truncated, never the payload or a secret
  PRIMARY KEY (outbox_table, row_id)
);
CREATE INDEX ASYNC idx_event_sweep_state_quarantined
  ON event_sweep_state (outbox_table, quarantined);
```

### Handlers

**Layout** — `services/event-hub/` (mirrors `identity-access`):

```text
services/event-hub/
  pyproject.toml
  migrations/            # 0001..0006 (above)
  src/event_hub/
    __init__.py
    config.py            # env parsing (see Configuration)
    deps.py              # seams: provider, vp_client, events client, sqs client, ddb resource
    router.py            # path dispatch (identity-access pattern)
    subscriptions.py     # register / list / retrieve / unregister domain
    publish.py           # envelope validation + publish_envelope() (shared with sweeper)
    provisioning.py      # queue/DLQ/rule lifecycle + ownership tags
    dead_letters.py      # list / inspect / redrive domain
    sweeper.py           # scheduled handler (not tmf_handler) + sweep-state quarantine
    demo/
      publisher.py       # demo publisher Lambda
      consumer.py        # demo consumer Lambda (dedupe + fault flag)
  tests/
```

`router.handler` dispatches on the first path segment equal to a resource name (`hub`,
`deadLetter`, `publish`); unknown routes → TMF-shaped `404` carrying the request's
correlation id (the delivered `identity_access.router` pattern, copied).

| Lambda | Trigger | Input → output | Domain service | Idempotency | Events emitted |
|---|---|---|---|---|---|
| `event-hub-api` (`event_hub.router.handler`) | API Gateway HTTP API routes (`/hub`, `/hub/{id}`, `/publish`, `/deadLetter`, `/deadLetter/{id}`, `/deadLetter/{id}/redrive`) | HTTP v2 event → proxy response | `subscriptions`, `publish`, `dead_letters` | `POST /hub`: `Idempotency-Key` (required); `POST /publish`: envelope `id` natural key (header optional); redrive: `Idempotency-Key` (required); `DELETE /hub/{id}`: natural key = subscription id (no gateway); GETs: none | **none** (D3) |
| `event-hub-sweeper` (`event_hub.sweeper.handler`) | EventBridge Scheduler `rate(1 minute)` | schedule event → metrics/logs | `publish.publish_envelope` + outbox SQL | n/a (conditional update) | none |
| `demo-publisher` (`event_hub.demo.publisher.handler`) | **IAM-authenticated `aws lambda invoke`** (operator-run demo script; `lambda:InvokeFunction` on the invoker's principal) — **no function URL, no HTTP route** (TM-02) | `{eventType, subject, orderid?, mode: "normal"\|"sweeper-demo"}` → `{eventId}` | `py-common` `OutboxWriter(table="demo_outbox")` + `HubPublisher` | n/a (demo) | writes `demo_outbox` rows; publishes via the hub boundary as `urn:galaxy:demo` (D10) |
| `demo-consumer` (`event_hub.demo.consumer.handler`) | SQS event source mapping (`batchSize: 1`) — **no function URL** | SQS batch → ack/raise | dedupe claim + fault check + process | dedupe on `eventId` (below) | none |

Every API handler is a `tmf_handler(fn, auth=AuthConfig(...))` — authentication
required-by-default (TM-02), RS256/JWKS against the Cognito pool, audience = the PKCE
client + the M2M client (same env wiring as identity-access); authorization is one
fail-closed `galaxy_common.policy.authorize(action=..., resource=...)` call per operation
(403 deny / 503 unavailable).

**Internal Lambdas have no public surface (TM-02).** `demo-publisher`, `demo-consumer` and
`event-hub-sweeper` are invoked **only** over IAM-authenticated AWS paths — `aws lambda
invoke` (demo script), the SQS event source mapping (consumer), EventBridge Scheduler
(sweeper). **No function URL and no HTTP route is created for any of them**, so none is an
unauthenticated endpoint (AGENTS.md §8.6). This is a **build-verification** item: a stack
test / deploy smoke asserts `demo-publisher`, `demo-consumer` and `event-hub-sweeper` have
**zero** `FunctionUrl` / `Url` resources and no API Gateway route (see Test design hooks).
The demo publisher writes `demo_outbox` rows and triggers publishes using **its own** M2M
token, bound to `demo` (D10) — it cannot impersonate another component, and the invoke
path requires a credentialed AWS principal.

**Demo consumer dedupe logic (Q6, D5):**

1. Parse the SQS record: EventBridge event JSON → `detail` = the envelope; take
   `detail.data.eventId` and `detail.correlationid`/`detail.orderid` (logs carry
   `correlation_id` — the spec's correlation scenario).
2. **Claim:** conditional `PutItem` on `galaxy-event-dedupe`
   (`consumer_event_id = "demo-consumer#<eventId>"`, `expires_at = now + 7d`,
   `ConditionExpression = attribute_not_exists(...)`). `ConditionalCheckFailed` → duplicate
   → **skip** (ack; the spec's "no double effect" scenario).
3. **Fault check:** `GetItem` on `galaxy-event-demo-faults` (`fault_key =
   "demo-consumer-poison"`); present → **release the claim** (`DeleteItem`) and **raise**
   (the ESM retries; after 5 receives the message dead-letters). Releasing on failure is
   what lets a post-fix redrive reprocess.
4. **Process:** log + count (the demo effect); keep the claim (ack). A crash between
   process and ack → redelivery finds the claim → skip (at-least-once delivery + dedupe =
   exactly-once effect).

The fault flag is data, not a feature flag: the demo deletes the item (AWS CLI / console)
to "fix the consumer" before redriving — the spec's "redrive after fixing the consumer"
scenario, with no code change and no deploy.

### Integration

- **External systems:** none. No connectors, no registry entries, no mappings, no
  simulators — the demo publisher/consumer pair is sample data owned by this capability
  (HLD Integration). The CPQ/Cosmos/OSO/NRM simulators are untouched.
- **`py-common` wiring (the only integration work):** `HubPublisher` (above) backs the
  `Publisher` protocol; components call `OutboxWriter.write()` in their state-change
  transaction, then `publisher.publish(envelope)` right after commit; on failure they log
  and move on (the sweeper recovers). The demo publisher is the first consumer of this
  path and doubles as the platform's worked example.
- **Future onboarding:** a real system's events enter through the same publish boundary —
  a connector (integration-hub) builds the envelope with `py-common` and publishes; no
  hub change needed. New transports (HTTP callbacks) would land in a later change behind
  the SSRF guard.

### MCP and agents

**N/A in this change** (proposal out-of-scope; HLD Agents and MCP). The dead-letter
list/inspect/redrive API is the surface the Studio operations cockpit — and, later, an
orchestration/fallout agent — will consume; MCP tool exposure and the hub agent belong to
the agents initiative. No model profiles, no guardrails, no eval cases here.

### UI

**N/A in this change** (proposal out-of-scope; HLD Non-Goals). No Project Portal or Studio
screens; the dead-letter API and the `Hub` collection are the read surfaces the cockpit
will render later (live updates via AppSync Events when that change lands).

### Security and IAM

**Authentication/authorization (Q9, D4/D8).** No anonymous endpoints. Handler-side
RS256/JWKS verification (`galaxy_common.auth.authenticate`) + one fail-closed Cedar
decision per call (`galaxy_common.policy.authorize`): missing/expired/tampered token →
TMF `401`; deny → `403`; policy service unavailable/timeout → `503` (never allow). The
HTTP API uses the `GalaxyHttpApi` construct **without** the JWT authorizer seam (the
identity-access pattern — auth is handler-side, so the 401 log carries the request's
correlation id).

**Cedar policies** (added to the **existing** policy store; action namespace
`GalaxyIdentity::Action` per D8; `name/`-prefixed VP names per the delivered ICA fix):

```cedar
// Operator role: hub registration + dead-letter operations.
permit(principal, action in [
    GalaxyIdentity::Action::"registerHub",
    GalaxyIdentity::Action::"listHub",
    GalaxyIdentity::Action::"retrieveHub",
    GalaxyIdentity::Action::"unregisterHub",
    GalaxyIdentity::Action::"listDeadLetter",
    GalaxyIdentity::Action::"retrieveDeadLetter",
    GalaxyIdentity::Action::"redriveDeadLetter"
  ], resource)
  when { principal is User && principal.roles.contains("eventOperator") };

// Machine publishers — BOUND to their source component (D10 / threat-model TM-01).
// The demo publisher's M2M client may publish ONLY as `demo`. The handler passes the
// envelope's claimed component into the decision context
// (extra_context={"sourceComponent": <component>}); a client publishing under a source
// it is not bound to fails this condition → deny → TMF 403 (fail closed).
permit(principal == Client::"<demo-m2m-client-id>",
       action == GalaxyIdentity::Action::"publishEvent", resource)
  when { context.sourceComponent == "demo" };
```

The blanket `permit(principal is Client, …publishEvent…)` is **deliberately not used** — it
would let any M2M client impersonate any component's `source` (threat-model T-3). Each
future component adds its own M2M client and a one-line policy binding it to its component
(`context.sourceComponent == "<component>"`), or a shared client lists its permitted
components (`context.sourceComponent in ["demo", "product-ordering"]`). The
`<demo-m2m-client-id>` placeholder is resolved at deploy from the identity stack's M2M
client id output (the same custom-resource client the demo publisher authenticates with).
Because publish is bound per client, a compromised or buggy component can no longer forge
another component's events; the residual repudiation gap (publish is log-only, no DSQL
audit — TM-08) is recorded below.

Notes: the `principal is User` guard follows the delivered ICA-08 pattern (Client
principals have no `roles` attribute). Admins keep access through the existing
`adminFullAccess` policy (permit-all for `admin`), so the demo operator works with the
delivered admin user; the new **`eventOperator`** system role (`identity_role` seed row,
`is_system=true`, + Cognito group `eventOperator`, both created additively by the
event-hub stack) is the binding the HLD asks for, ready for assignment without admin.
The reference schema gains the seven actions under `GalaxyIdentity.actions` (additive;
validation stays `OFF`). If Cedar rejects the `action in [...]` form at deploy smoke, the
fallback is per-action `permit` statements (mechanical; recorded for the build stage).

**Stage throttle (threat-model TM-04).** The event-hub HTTP API applies the same stage
throttle identity-access shipped: `rateLimit: 100`, `burstLimit: 50` (the `GalaxyHttpApi`
construct default, set explicitly). Publish and registration are bounded on this public
endpoint; a flood is throttled at the API stage before it reaches the handler (and the
per-function IAM least-privilege limits the blast radius).

**Audit coverage and limitations (threat-model TM-08, recorded acceptance).**

1. **Redrive audit is append-only by convention.** `event_redrive_audit` has no DB-level
   insert-only enforcement — the shared DSQL `admin` role can write/delete rows (the same
   limitation as identity-access TM-05). An insert-only DSQL user for the audit table is a
   later hardening item; for the showcase the convention + the operator identity/time/
   message-id columns are the evidence.
2. **Publish is log-only.** A successful `POST /publish` is **not** written to a DSQL
   audit table — the caller's client id and the envelope `eventId` exist only in
   structured logs (with the correlation id). This is accepted for the showcase (publish
   volume is high; a per-publish audit row would be costly); if the cockpit later needs
   publish non-repudiation, a lightweight publish-audit table is the additive fix. The D10
   client↔component binding is what makes the log-only model acceptable: the caller
   identity is bound to the claimed source, so a log line attributing an event to a
   component is attributable to a credentialed client.

**IAM per function** (least privilege, `cdk-nag` clean; service/execution roles only):

| Function | Permissions |
|---|---|
| `event-hub-api` | `dsql:DbConnect` (cluster ARN); idempotency table `GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem` (all five — the m-0015 lesson); `verifiedpermissions:IsAuthorized` (store ARN); `events:PutEvents` (bus ARN); `events:CreateRule/DescribeRule/DisableRule/DeleteRule/TagResource/UntagResource` (`arn:aws:events:us-east-2:<acct>:rule/galaxy-eventhub-*`); `sqs:CreateQueue/GetQueueUrl/GetQueueAttributes/SetQueueAttributes/DeleteQueue/TagQueue` + `sqs:ReceiveMessage/SendMessage/DeleteMessage/ChangeMessageVisibility` (`arn:aws:sqs:us-east-2:<acct>:galaxy-eventhub-*`); CloudWatch Logs |
| `event-hub-sweeper` | `dsql:DbConnect` (cluster ARN); `events:PutEvents` (bus ARN); Logs. **No** SQS/VP/idempotency grants |
| `demo-publisher` | `dsql:DbConnect` (cluster ARN — writes `demo_outbox`); `secretsmanager:GetSecretValue` (`galaxy/dev/identity/m2m-client-secret*` — the M2M token for the hub publish call); Logs. Publishing is an HTTPS call — no IAM needed for it |
| `demo-consumer` | `dynamodb:GetItem/PutItem/DeleteItem` on `galaxy-event-dedupe` + `galaxy-event-demo-faults`; Logs |

**Secrets:** none new. The M2M client secret stays in Secrets Manager
(`galaxy/dev/identity/m2m-client-secret`, delivered); the demo publisher reads it via
`GetSecretValue` (or the Secrets Manager Lambda Extension). `py-common`'s
`assert_no_secrets` guard runs on every envelope **before** it is stored (publisher-side,
`events.py`) **and again at the hub boundary** (validation rule 6) before `PutEvents` — so
a direct `POST /publish` caller cannot bypass the guard (threat-model TM-03). No secret can
ride an event; the boundary rejection message never echoes the offending value.

**Callback authentication:** none in this change — the `callback` is a logical SQS target;
there is no outbound HTTP fetch to a caller-supplied URL (no SSRF surface). Queue access is
intra-AWS: queue policies restrict the bus rule's target role and the consumer's ESM role;
no public queue URLs.

### Configuration

| Variable | Set on | Value / purpose |
|---|---|---|
| `GALAXY_EVENT_BUS_NAME` | api, sweeper | `galaxy-events` |
| `GALAXY_QUEUE_PREFIX` | api | `galaxy-eventhub` (queue/DLQ/rule naming) |
| `GALAXY_OUTBOX_TABLES` | sweeper | `demo_outbox` (comma-separated registry; validated per D9) |
| `GALAXY_OUTBOX_SWEEP_DELAY_SECONDS` | sweeper | `60` (bounded delay) |
| `GALAXY_DEDUPE_TABLE` | demo consumer | `galaxy-event-dedupe` |
| `GALAXY_DEMO_FAULTS_TABLE` | demo consumer | `galaxy-event-demo-faults` |
| `GALAXY_HUB_PUBLISH_URL` | demo publisher | the hub API's `POST /publish` URL (stack output) |
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | api, sweeper, demo publisher | delivered pattern (`admin` role, ICA-12 rationale) |
| `GALAXY_VP_POLICY_STORE_ID` | api | the existing policy store (identity-stack output) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | api | delivered pattern; audience = PKCE client + M2M client |
| `IDEMPOTENCY_TABLE_NAME` | api | the platform idempotency table |
| `GALAXY_POLICY_FORCE_FAIL` | — | **never set in deployed env** (test-only toggle, TM-20) |

No new SSM parameters (everything is env, like the delivered components); no feature flags
(the demo fault flag is data in `galaxy-event-demo-faults`).

### Error model

Every failure is a TMF `Error` (`code` + `reason` non-empty; delivered `tmf.py` shapes the
body; no field can carry exception text). Domain errors raise
`TmfApiError(TmfErrorKind.*, code=..., reason=..., message=...)`; downstream failures map
through `galaxy_common.tmf.map_exception` (delivered):

| Status | code / reason | Trigger |
|---|---|---|
| 400 | `400` / `InvalidInput` | unparseable body/event (generic, no detail) |
| 400 | `400` / `MissingIdempotencyKey` | command without its required key (§8.2) |
| 400 | `400` / `InvalidCallback` | callback not `sqs:<consumerId>`, or pre-provisioned queue lacks the dead-letter policy |
| 400 | `400` / `InvalidQuery` | unknown query key, empty value, malformed syntax, or a value over 256 chars / query over 2048 chars (TM-05) |
| 400 | `400` / `InvalidEnvelope` | hub-boundary validation failure — **message names the missing/inconsistent field** (e.g. `missing required extension: correlationid`); also: envelope over 250 KB (`envelope exceeds maximum size`, TM-05), secret-shaped value (`secret-shaped value detected in event envelope`, TM-03), or a PutEvents parameter rejection (`envelope rejected by the bus: <code>`, TM-05) |
| 401 | `401` / `Unauthorized` | missing/expired/malformed/tampered token |
| 403 | `403` / `Forbidden` | Cedar deny — no policy for the action/role, **or an M2M client publishing under a `source` component it is not bound to** (D10 / TM-01) |
| 404 | `404` / `NotFound` | unknown hub id; unknown dead-letter message id (non-empty code/reason per the spec scenario) |
| 409 | `409` / `AlreadyRegistered` | consumer already has an active registration |
| 409 | `409` / `AlreadyProcessed` | natural-key backstop (delivered `map_exception`: unique violation) |
| 500 | `500` / `InternalServerError` | contained unexpected failure (no internal detail; logged with correlation id) |
| 503 | `503` / `ServiceUnavailable` | policy service unavailable (fail closed); DSQL OCC exhaustion; EventBridge/SQS throttling or timeout (delivered `map_exception` throttle/timeout codes) |

**Downstream mapping:** boto3 `ClientError` throttle/timeout codes → `503` (delivered);
**PutEvents parameter-validation rejections (`InvalidParameterException` /
`ValidationException`, exact codes verified against boto3 at build time) → `400
InvalidEnvelope`** (a client error must not surface as a contained `500` — TM-05);
`psycopg.OperationalError` → `503`; `UniqueViolation` → `409`; pydantic validation → `400`.
A `HubPublisher` `400 InvalidEnvelope` from the hub raises in the publisher with the hub's
message; the outbox row stays unpublished and the sweeper retries — a **permanently**
malformed row is quarantined after 5 attempts (`event_sweep_state`, TM-06) and alarmed,
rather than retried forever.

### Test design hooks

- **Contract tests (Schemathesis)** against `contracts/openapi/event-hub.yaml`, with the
  `identity_wsgi.py` harness pattern: a WSGI app over `event_hub.router.handler` with
  fakes for every `deps.py` seam (DSQL provider, VP client, EventBridge, SQS, DynamoDB).
  Covers all 8 operations, the `400/401/403/404/409/503` shapes, `Idempotency-Key`
  behavior, and paging headers.
- **Envelope drift test:** a unit test asserts the OpenAPI `EventEnvelope` schema and the
  AsyncAPI `CloudEventsEnvelope` schema are structurally identical (the sync rule in
  Contracts), and that `py-common.build_envelope` output validates against the AsyncAPI
  schema (hypothesis-generated envelopes).
- **Unit tests:** validation rules (each missing field named), **size bounds (rule 0:
  >250 KB body, >512-char subject, >256-char query value → `400`)**, **boundary secrets
  guard (rule 6: a secret-shaped envelope → `400 InvalidEnvelope`, value never echoed)**,
  **caller↔component binding (a client not bound to the claimed `source` → `403`; the
  handler passes `sourceComponent` into the Cedar context)**, query grammar, rule-pattern
  derivation (every query key + empty query), register/unregister ordering and
  compensation, redrive matching, sweeper eligibility SQL, **sweeper quarantine (5 failed
  attempts → `quarantined`, row excluded from the next sweep; success clears the state
  row)**, demo consumer claim/release.
- **Build-verification (TM-02):** a stack test / deploy smoke asserts `demo-publisher`,
  `demo-consumer` and `event-hub-sweeper` have **zero** `FunctionUrl`/`Url` resources and
  no API Gateway route — none of the internal Lambdas is a public endpoint (§8.6).
- **Real-AWS integration checks (Q8; the m-0015 lesson — moto cannot catch IAM gaps):**
  at least one cloud integration run before "done": (1) register a throwaway listener →
  assert queue + DLQ + rule exist with the derived pattern and `maxReceiveCount=5`;
  (2) publish a matching event → assert delivery to the queue; (3) unregister → assert the
  rule is disabled and hub-owned queues are deleted; (4) insert an unpublished `demo_outbox`
  row → invoke the sweeper → assert `published_at` set; (5) the full demo story: publish →
  deliver → poison → 5 failed receives → dead-letter → delete fault flag → redrive →
  processed → redeliver → dedupe skip; plus the unauthenticated `401`, the
  `sweeper-demo` mode (immediate publish skipped → sweeper recovery), and **a publish under
  a `source` the demo client is not bound to → `403`** (D10 binding proven against real
  Cedar).
- **Seed data:** `demo_outbox` table (migration custom resource); `eventOperator` role row
  + Cognito group; the delivered admin user and M2M client; the demo fault table (empty).
- **Simulator scenarios:** none — the demo pair is not a simulator (HLD Integration).
- **Local durable runner:** N/A (no durable functions in this change).