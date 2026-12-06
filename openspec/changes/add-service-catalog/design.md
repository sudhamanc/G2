# Design

> **Ownership:** everything up to (not including) `## Detailed design` — the
> template sections plus `## High-level design` — is owned by the
> **solution-architect** (HLD). `## Detailed design` belongs to the
> **technical-designer** (LLD).

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is):** `galaxy_common` (`tmf_handler`,
  TMF models and errors, DSQL `transaction` with OCC retry, `OutboxWriter` +
  `HubPublisher`, idempotency, fail-closed `authorize`), `identity-access`
  (Cognito, Verified Permissions, role seeding), `event-hub` (publish
  boundary per ADR-0001, per-registration delivery, outbox sweeper and the
  `GALAXY_OUTBOX_TABLES` registry), `product-catalog` (TMF620 read API,
  delivered and archived) and the `Galaxy-dev-ComponentIdentities` registry
  (ADR-0004).
- **Precedent:** `add-product-catalog` design (archived). This change **reuses
  its deployment topology unchanged**: one router Lambda, one HTTP API,
  handler-side JWT, Cedar for mutations only, outbox table + hub publisher,
  dedicated M2M publisher identity in `ComponentIdentities`.
- **Position:** change 2 of 9. Consumers: `add-service-ordering` (5) reads
  decomposition rules; `add-orchestration` (6) reads pattern versions and
  reuses the pattern expansion code.
- **Decided architecture:** AGENTS.md §2.1 (`service-catalog` covers
  `service-catalog` + `fulfillment-patterns`, TMF633), §2.2 (patterns are data;
  new products need data, not code), §5 and §7. Nothing here conflicts with them.

## Goals / Non-Goals

**Goals:**

- A TMF633 `serviceSpecification` resource (CFS/RFS) with the delivered TMF630
  conventions, versioning (version-as-row) and lifecycle `draft → test → active → retired`.
- Decomposition rules as versioned data, exactly one active version per product
  specification version, deterministic evaluation.
- Fulfillment patterns as a validated, versioned, immutable-once-published step-graph
  DSL, with side-effect-free dry run and a dry-run-gated publication lifecycle.
- Three state-change events via the delivered outbox → hub path.
- A pure, reusable **pattern expansion function** that orchestration will later reuse.

**Non-Goals:**

- No UI, agent, MCP exposure or simulator (contract stays MCP-exposable).
- No plan building, execution, jeopardy timers or fallout (change 6). No order-time
  decomposition (change 5): this change stores rules and offers an evaluate operation
  (needed for scenarios), nothing more.
- No system registry or mapping validation (change 7).
- No async (queue) command entry (parity with product-catalog; the shared idempotent
  handler keeps the seam open).
- No `subPattern` step kind, JSONata conditions or bulk import/export.

## Decisions

- **D1 — One service, one Lambda, one HTTP API** (`galaxy-dev-service-catalog`, base path
  `/tmf-api/serviceCatalogManagement/v5`), router-dispatched, handler-side auth. Mirrors
  product-catalog D1. *Rejected:* separate Lambdas for specs, rules, patterns (more IAM and
  cold-start surface, no benefit).
- **D2 — Version-as-row for service specs, rule versions and pattern versions**, each with
  a UUID id, integer version number and family key; `UNIQUE(family, version_number)`.
  No "current version" pointer. Mirrors product-catalog D2.
- **D3 — Three independent lifecycles** enforced in the domain layer:
  service spec `draft→test→active→retired`; rule `draft→active→retired`; pattern
  `draft→test→published→retired`. Invalid transition → 409, no event. Content edits only
  while `draft` (and `test` for specs/patterns); a content edit on `active`/`published`/`retired`
  → 409 "new version required".
- **D4 — Pattern reference is a link, not content.** `serviceSpecification.fulfillmentPattern`
  is a reference set by a dedicated attach operation, allowed on any non-retired spec version
  (including `active`, whose content is immutable) and replaceable by a newer published
  version of the same service spec. `fulfillable` is derived (reference present). Attach
  validates: exists, `published`, same service spec. *Why:* the spec requires attaching to
  `ss-1` while active specs are immutable; treating the reference as content would make the
  published-pattern workflow impossible after activation.
- **D5 — Decomposition rule validation reads product-catalog synchronously, forwarding the
  caller's token** ([ADR-0005](../../../docs/adr/0005-catalog-to-catalog-reads-forward-caller-token.md)).
  Checks at save: product spec version exists, condition characteristics declared, link roles
  match, mapping targets declared on the service spec, targets are `active`. Checks at
  activation: product spec version is `test` or `active`, targets still `active`.
- **D6 — Rule conditions are restricted comparisons** (equals, in-list, numeric range; a rule
  has a list of AND-ed predicates), not code. Evaluation is a pure function. Confirms m-0096.
- **D7 — One active rule per product spec version via an "active slot" row** keyed by product
  spec version id, claimed/swapped in the activation transaction. DSQL has no partial unique
  index; the slot's primary key plus OCC makes concurrent activations safe, and the old version
  is retired in the same transaction (two events).
- **D8 — The pattern DSL is a versioned, immutable data contract with content-hash-gated
  publication** ([ADR-0006](../../../docs/adr/0006-fulfillment-pattern-dsl-versioned-data-contract.md)).
- **D9 — Known-system validation behind a port.** Call-step system ids are validated through a
  `KnownSystems` provider backed by configuration (`GALAXY_KNOWN_SYSTEM_IDS`, initially
  `cosmos,oso,nrm,cpq`); integration-hub (change 7) swaps the provider with no pattern-format
  change. Mapping ids are opaque. Confirms m-0096.
- **D10 — AuthN/AuthZ:** handler-side JWT (delivered); one Cedar action
  `manageServiceCatalog` on all mutations (service specs, rules, patterns, attach, dry run,
  transitions, delete), permitted for the new **`serviceDesigner`** role (admin via
  `adminFullAccess`); reads auth-only, no Cedar call. A caller with only `catalogManager` is
  denied (spec scenario). The role is seeded additively (Cognito group + `identity_role` row +
  Cedar policy), exactly the `catalogManager` pattern. Confirms m-0096.
- **D11 — Events through the outbox and hub boundary**, table `service_catalog_outbox`, added
  to `GALAXY_OUTBOX_TABLES`. Dedicated M2M publisher `urn:galaxy:service-catalog` added as a
  second entry in the ComponentIdentities `PUBLISHER_REGISTRY`; the hub audience gains its
  client id; Cedar binding pins it to `sourceComponent == "service-catalog"` (ADR-0003/0004
  pattern, no new decision).
- **D12 — Idempotent creation** via `Idempotency-Key` for service specs, rule versions and
  pattern versions (shared `galaxy-idempotency`, principal-scoped). Transitions are naturally
  idempotent-safe (a repeated transition is a 409).
- **D13 — Dry run is a pure expansion plus a record.** The preview uses the shared expansion
  function; a `pattern_dry_run` row stores the content hash and outcome. No outbound client,
  hub publisher or outbox writer is available to it.

## Risks / Trade-offs

- **[Rule/product spec drift]** Validation against product-catalog is point-in-time (ADR-0005);
  a product version retired later leaves an active rule. → Ordering validates current product
  state; accepted.
- **[Restricted conditions limit expressiveness]** One condition per rule and one active rule
  per product spec version means band-based decomposition (different targets by bandwidth)
  needs multiple product versions. → Raised to the technical designer: an ordered list of cases
  per rule version is a compatible superset of the spec scenarios; no spec change needed.
- **[Product-catalog dependency on write path]** Rule save/activate fails 503 if product-catalog
  is down. → Accepted for a showcase; other operations unaffected.
- **[Dry-run fidelity]** Preview may diverge from real plans if orchestration reimplements
  expansion. → Shared function (ADR-0006).
- **[Known-system list is config, not truth]** Stale list rejects valid systems. → Change by
  config; replaced by registry in change 7.
- **[OCC contention]** Rule activation swaps a slot row; bounded retry (5 attempts) then 503.
- **[Pattern retention]** Versions are never deleted, so storage grows. Trivial at showcase scale.

## Migration Plan

1. Deploy order: `Foundation → Identity → ComponentIdentities (+service-catalog client) →
   EventHub (audience + outbox registry) → ProductCatalog → ServiceCatalog`. Acyclic:
   `ServiceCatalog → {Identity, ComponentIdentities, EventHub, ProductCatalog}`.
2. ComponentIdentities and EventHub changes are additive (new registry entry, wider audience,
   one new outbox table name). The hub redeploy that carries the pending m-0044/45/46 fixes is
   already required by product-catalog and should be applied in the same deploy.
3. Rollback: `cdk destroy Galaxy-dev-ServiceCatalog`; remove the outbox registry entry and the
   registry client per the teardown runbook. No data migration; no existing resource is altered.

## Open Questions

None blocking. Items for the technical designer are listed under "For detailed design".

## High-level design

### Component view

```mermaid
graph TD
    subgraph Callers ["Callers"]
        SD["🛠️ Service designer<br/>(Cognito JWT, serviceDesigner role)"]
        SO["📦 service-ordering (change 5)<br/>planned: reads rules"]
        ORC["⚙️ orchestration (change 6)<br/>planned: reads published patterns"]
        LIS["👂 Hub-registered listener"]
    end

    subgraph New ["☁️ Galaxy-dev-ServiceCatalog — [new]"]
        API["🌐 galaxy-dev-service-catalog<br/>HTTP API"]
        FN["🧩 service-catalog Lambda<br/>Python 3.13, galaxy_common<br/>+ pure pattern validator/expander"]
        DB[("🗄️ service_specification, service_characteristic,<br/>decomposition_rule(+active slot), fulfillment_pattern,<br/>pattern_dry_run, service_catalog_outbox — DSQL")]
    end

    subgraph Delivered ["Delivered / consumed"]
        PCAT["📚 product-catalog API (TMF620)"]
        COG["🔑 Cognito"]
        VP["🛡️ Verified Permissions"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency")]
        SEC["🔒 Secrets Manager<br/>service-catalog M2M secret"]
        CI["🪪 ComponentIdentities (+entry) — modified"]
        HUB["🔌 event-hub (audience + outbox registry) — modified"]
        BUS[["📨 EventBridge galaxy-events"]]
    end

    subgraph Simulated ["External systems (simulated, name-only)"]
        EXT["cosmos · oso · nrm · cpq<br/>config list of known ids; no calls"]
    end

    SD -->|HTTPS + Bearer JWT| API --> FN
    SO -.->|planned REST| API
    ORC -.->|planned REST| API
    FN -->|JWKS verify| COG
    FN -->|IsAuthorized fail closed, mutations only| VP
    FN -->|SQL via IAM token| DB
    DB --- FDB
    FN -->|idempotency| IDEM
    FN -->|read specs, caller token forwarded| PCAT
    FN -->|M2M token + POST /publish after commit| HUB
    FN -->|read secret| SEC
    HUB --> BUS -.-> LIS
    HUB -.->|sweeper reads service_catalog_outbox| DB
    CI -.->|provisions client + secret; id into audience| HUB
    FN -.->|validates ids against config list| EXT

    classDef new fill:#e8f5e9,stroke:#2e7d32
    classDef existing fill:#eceff1,stroke:#607d8b
    classDef planned fill:#fff8e1,stroke:#f9a825,stroke-dasharray: 5 5
    class API,FN,DB new
    class PCAT,COG,VP,FDB,IDEM,SEC,CI,HUB,BUS existing
    class SO,ORC,EXT planned
```

New: `Galaxy-dev-ServiceCatalog` stack. Modified additively: `ComponentIdentities`
(registry entry), `EventHub` (audience, outbox registry), `identity-access` data (role,
policies). Everything else delivered.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `service-catalog` **[new]** | CFS/RFS specification CRUD, versioning, lifecycle, typed characteristics, pattern reference, `fulfillable` flag | TMF633 v5 `serviceSpecification` | `service-catalog` |
| `service-catalog` **[new]** | Decomposition rule versions, activation slot, deterministic evaluation, per-site multiplicity, product-catalog validation | custom `decompositionRule` (TMF630 style) | `service-catalog` |
| `service-catalog` **[new]** | Pattern DSL validation, versions, dry run, promotion, immutability | custom `fulfillmentPattern` (TMF630 style) | `fulfillment-patterns` |
| `product-catalog` (delivered) | Serves product spec versions, characteristics and CFS/RFS links read-only | TMF620 v5 | `product-catalog` |
| `event-hub` (delivered) | Publish boundary, bus delivery, sweeper | TMF688 | `event-hub` |
| `identity-access` (delivered) | JWT, Cedar decisions; gains `serviceDesigner` role + policy data | TMF672-shaped | `identity-access` |
| `service-ordering` / `orchestration` (planned) | Consume rules / published patterns later | TMF641 / TMF701 | — |

### Key flows

**Flow 1 — Sync path: create and validate a decomposition rule.**

```mermaid
sequenceDiagram
    participant SD as Service designer
    participant API as service-catalog API
    participant FN as service-catalog Lambda
    participant VP as Verified Permissions
    participant PC as product-catalog API
    participant DB as DSQL
    SD->>API: POST /decompositionRule (JWT, Idempotency-Key)
    API->>FN: invoke
    FN->>FN: verify JWT, validate payload
    FN->>VP: IsAuthorized manageServiceCatalog
    VP-->>FN: ALLOW
    FN->>PC: GET productSpecification/{id} (forward token, correlation id)
    PC-->>FN: version, state, characteristics, links
    FN->>DB: read target service specs (active?)
    FN->>FN: check roles, characteristics, mapping targets
    FN->>DB: BEGIN; insert rule v(n) draft; COMMIT
    FN-->>SD: 201 + Location
    Note over FN,DB: any failed check returns TMF 400, nothing stored, no event
```

**Flow 2 — Async path: lifecycle transition event to a listener.**

```mermaid
sequenceDiagram
    participant SD as Service designer
    participant FN as service-catalog Lambda
    participant DB as DSQL
    participant HUB as event-hub
    participant BUS as galaxy-events
    participant Q as Listener queue
    SD->>FN: PATCH /fulfillmentPattern/{id} (lifecycleStatus=published)
    FN->>DB: BEGIN
    FN->>DB: check dry-run hash == content hash
    FN->>DB: update state + insert outbox row
    FN->>DB: COMMIT
    FN-->>SD: 200
    FN->>HUB: POST /publish (M2M token)
    HUB->>BUS: PutEvents (FulfillmentPatternStateChangeEvent)
    BUS->>Q: rule match
    HUB->>DB: sweeper republishes unpublished rows later if publish failed
```

**Flow 3 — Dry run, then publish (happy path with gate).**

```mermaid
sequenceDiagram
    participant SD as Service designer
    participant FN as service-catalog Lambda
    participant DB as DSQL
    SD->>FN: POST /fulfillmentPattern/{id}/dryRun {sample item}
    FN->>FN: expand graph, fan-out per site (pure, no I/O)
    FN->>DB: insert pattern_dry_run(content_hash, outcome=success)
    FN-->>SD: 200 plan preview (items, deps, PONR, timeouts)
    SD->>FN: PATCH lifecycleStatus=published
    FN->>DB: latest successful dry run hash == current hash?
    DB-->>FN: yes
    FN-->>SD: 200 published
```

**Flow 4 — Failure paths.** Fallout/jeopardy are orchestration concepts and not exercised here;
the failure paths are validation and gating:

```mermaid
sequenceDiagram
    participant SD as Service designer
    participant FN as service-catalog Lambda
    participant PC as product-catalog API
    participant DB as DSQL
    SD->>FN: PATCH published (after editing a step)
    FN->>DB: dry-run hash != content hash
    FN-->>SD: 409 dry run required, no event
    SD->>FN: POST rule (product-catalog down)
    FN->>PC: GET productSpecification
    PC--xFN: timeout / 5xx
    FN-->>SD: 503 TMF error, nothing stored
    SD->>FN: POST pattern (cycle a<->b)
    FN->>FN: validate graph
    FN-->>SD: 400 naming the cycle, nothing stored
    Note over FN,DB: hub outage after commit: event stays unpublished in outbox, sweeper republishes, API still 200
```

The plan coordinator and plan-item durable executions are **not** involved in this change.

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` | service-catalog | any hub listener (future: Studio, ordering cache) | each lifecycle transition, payload state |
| Produced | `galaxy.service-catalog.DecompositionRuleStateChangeEvent` | service-catalog | same | rule activate/retire (payload: product spec version id, rule version number, state); activation emits a second event for the retired predecessor |
| Produced | `galaxy.service-catalog.FulfillmentPatternStateChangeEvent` | service-catalog | same (future: orchestration awareness) | each pattern transition (payload: service spec id, version number, state) |
| Consumed | — | — | — | none |

Invariants: `subject` = version id; `correlationid` required; no `orderid`; `data.eventId`
equals envelope `id`; written to the outbox in the state-change transaction; exactly one
per transition; zero for rejected changes and dry runs. Whether a rule transition
`draft → retired` (never activated) also emits is a detailed-design question.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `service_specification`, `service_characteristic` | service-catalog | version-as-row; typed columns for role/state/name; constraints jsonb |
| pattern reference (column on the service spec version) | service-catalog | a link, mutable on non-retired versions (D4) |
| `decomposition_rule` (+ target and mapping data), active-slot table | service-catalog | conditions/targets stored as validated jsonb; filter fields (product spec version id, state) typed |
| `fulfillment_pattern` (versions), `pattern_dry_run` | service-catalog | content jsonb + content hash; never deleted once published |
| `service_catalog_outbox` | service-catalog | `OUTBOX_DDL` shape; swept via registry |
| product specification data | product-catalog | read-only, not copied |
| idempotency table, identity tables, Cedar store | platform / identity-access | consumed; additive rows/policies only |

**Read models:** none. The `fulfillable` flag is derived from the reference on read, not
projected. Plan status projections belong to orchestration.

### Integration

| System | Transport | Auth | Notes |
|---|---|---|---|
| product-catalog | sync REST read (ADR-0005) | forwarded caller JWT | fixed URL from config; correlation and `traceparent` forwarded; ≤ 5 s timeout, no retry beyond one fast retry on connection error; 503 on failure |
| event-hub publish boundary | sync REST after commit + sweeper | M2M client credentials | as product-catalog |
| cosmos/oso/nrm/cpq | none | n/a | names only validated against config list; no simulator work in this change |

### Agents and MCP

None delivered. The OpenAPI operations (read/list specs, rules, patterns; create/dry-run
patterns) are designed to be MCP-exposable; the future `catalog-design` agent will use them
through AgentCore Gateway. Side-effecting tools (publish, activate) must remain behind the
`manageServiceCatalog` permission. Pattern documents are authored text and treated as
untrusted when later read by an agent.

### Security

- **Trust boundaries:** internet → HTTP API (auth in handler); Lambda → DSQL (IAM token, no
  VPC); Lambda → hub (M2M token); Lambda → product-catalog (forwarded user token over the
  public API Gateway URL); Lambda → Cognito/VP.
- **AuthN:** Cognito access-token JWT (delivered). **AuthZ:** Cedar `manageServiceCatalog` on
  every mutation incl. dry run (`serviceDesigner`; admin via blanket); deny → 403 + audit; VP
  error → 503 fail closed; reads auth-only. M2M publish identity pinned to
  `sourceComponent == "service-catalog"`.
- **Token forwarding:** the user's bearer is sent only to the fixed product-catalog base URL
  from stack config, never logged, never persisted, never put in events or outbox rows.
- **Secrets:** M2M secret only in Secrets Manager; `assert_no_secrets` on outbox payloads; no
  secrets in pattern content (validator rejects secret-shaped values in step parameters,
  detailed design to define).
- **Data classification:** internal, non-sensitive configuration; no PII, no customer data.
  Dry-run samples are caller-supplied and stored only as hash + outcome, not as raw sample.
- **Input validation:** Pydantic at boundary; graph size caps (steps, fan-out sites, characteristics)
  to bound CPU in dry run; parameterized SQL; no caller-supplied URL fetched (no SSRF surface).
- **Abuse:** duplicate/idempotent creates; OCC retry bounded; condition language is data, never
  evaluated as code.

### NFRs

- **Latency (sync):** p95 ≤ 500 ms for CRUD/transition; ≤ 800 ms for rule save/activate
  (includes product-catalog hops); dry run ≤ 1 s for up to 200 steps / 50 sites.
- **Showcase volumes:** ≤ 500 service specs, ≤ 500 rules, ≤ 200 patterns (≤ 10 versions each),
  ≤ 200 events/day.
- **Availability:** no singletons or always-on compute; hub outage delays events only; Cedar
  outage fails mutations closed, reads continue; product-catalog outage blocks rule
  save/activate only.
- **Idle cost ≈ $0:** all usage-based (Lambda, HTTP API, DSQL shared cluster, DynamoDB
  on-demand, Cognito, Verified Permissions, EventBridge). One more Secrets Manager secret
  (~$0.40/month, ADR-0003 category). No hourly-charged service introduced.

### AWS fit

- us-east-2 only; no cross-Region feature; no us-east-1 resources.
- No VPC/NAT; DSQL by IAM token; product-catalog reached over its public HTTPS URL.
- Free-plan services only; no MSK/Kinesis/ElastiCache/etc.
- New stack `Galaxy-dev-ServiceCatalog` via shared `GalaxyPythonFunction`/`GalaxyHttpApi`,
  `cdk-nag` clean, tags `project=galaxy`, `env=dev`, `component=service-catalog`.
- Least-privilege execution role: DSQL connect, VP `IsAuthorized`, `GetSecretValue` scoped to
  the service-catalog secret, execute-api invoke is not needed (public URL, token auth).

### Confirmation of analyst assumptions (m-0096)

| Assumption | Verdict |
|---|---|
| Configured system-id list until registry exists | **Confirmed** (D9); behind a provider port so change 7 swaps it |
| New `service-designer` role needing identity-access data change | **Confirmed** (D10); additive role row, group and Cedar policy; lands in this change's stack, not an identity-access behavior change |
| Restricted rule conditions (equals/in/range) | **Confirmed** (D6); noted expressiveness limit, ordered cases suggested as compatible superset |
| Pattern lifecycle with dry-run gating | **Confirmed** (D3, D8), with the clarification that dry runs are keyed on a content hash |
| One active rule version per product spec version | **Confirmed** (D7), enforced by an active-slot row |
| Rule activation allowed only while product spec version is `test`/`active` | **Confirmed**, checked at activation (point-in-time, ADR-0005) |
| Fan-out per site; ISO-8601 durations | **Confirmed** |

No spec change is required. One spec nuance worth the analyst's awareness (not a conflict):
attaching a pattern to an `active` service spec is treated as a reference operation, not a content
edit (D4).

### For detailed design

1. DSL document schema: step fields per kind, `dslVersion`, size caps, how fan-out names the
   steps it repeats, how compensation and PONR dependency rules are checked, secret-shape rejection.
2. Exact shape of the shared expansion function and where it lives (`galaxy_common` vs a package).
3. DSQL schema: tables, constraints, async indexes, the active-slot table, content-hash storage,
   dry-run retention, outbox table and the migration/seed custom resources.
4. Rule model: predicate encoding, whether a rule holds an ordered list of cases, characteristic
   mapping encoding, "no applicable rule" result shape, evaluate operation path and contract.
5. Attach/replace operation shape for the pattern reference (path, verb), including retire guard
   queries ("referenced by an active spec / active rule").
6. Transition mechanism (PATCH on `lifecycleStatus`, as product-catalog) per resource, event
   emission matrix (including `draft → retired`, and delete of drafts).
7. OpenAPI and AsyncAPI contracts; merge-patch semantics on nested pattern content.
8. Product-catalog client: timeouts, retry, error mapping, response fields needed.
9. CDK: stack props, Cedar policies, role seed, ComponentIdentities and EventHub additive changes,
   `GALAXY_KNOWN_SYSTEM_IDS` config.
10. Test hooks: determinism property tests (hypothesis), no-side-effect dry-run assertion.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the questions above.)*
