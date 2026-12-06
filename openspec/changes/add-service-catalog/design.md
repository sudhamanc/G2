# Design

## Context

See `proposal.md` for motivation. Change 1 (`add-product-catalog`) delivered the
TMF620 catalog and the reusable platform pattern: Python 3.13 Lambda behind an
API Gateway HTTP API, handler-side Cognito JWT + fail-closed Verified Permissions
(Cedar) checks, DSQL tables with an in-transaction outbox, post-commit publish
through the hub boundary with a dedicated M2M publisher identity (ADR-0001/0003/0004),
and the hub's outbox sweeper. `service-catalog` repeats that shape; it is the second
component to publish events and the first to **call another component** (product-catalog).

Facts the design depends on:

- `product-catalog` exposes read APIs (by id, with characteristics and CFS/RFS
  `serviceLinks`) that accept any valid access token (PKCE or M2M audience). No Cedar on reads.
- The integration-hub registry does not exist (change 7). Pattern call steps
  reference system ids that must be validated against something now.
- Orchestration (change 6) and service ordering (change 5) consume this change's
  stored data and its pure expansion/evaluation logic, but do not exist yet.
- Delivered role naming is camelCase in policy data (`catalogManager`); the spec
  prose says "service-designer". The role is seeded as **`serviceDesigner`** (admin
  inherits via `adminFullAccess`); user-facing text may say "service designer".

## Goals / Non-Goals

**Goals**

- One deployable component `service-catalog` serving three TMF-style resource
  families (TMF633 `serviceSpecification`, `decompositionRule`, `fulfillmentPattern`).
- Make the **fulfillment-pattern DSL** and **decomposition evaluation** stable,
  versioned data contracts that orchestration and service-ordering import unchanged.
- Dry run and publication gating that are provably side-effect-free and content-exact.
- Reuse the delivered platform patterns with no new always-on infrastructure.

**Non-Goals** (design-level, beyond the proposal's out-of-scope)

- No local projection/cache of product specifications (ADR-0005).
- No async (queue/event) entry path for catalog mutations (parity with product-catalog;
  the sync/async rule in AGENTS.md §8.2 applies to *order command* APIs).
- No event consumption: the catalog subscribes to nothing.
- No service-to-service identity for product-catalog reads (ADR-0005).
- No validation of mapping ids or call-step operations against the system's OpenAPI.

## Decisions

**D1. Single component, three resource families, one Lambda router, one DSQL schema
prefix (`service_catalog_*`).** Rules and patterns reference service specifications
by id, and invariants span them (retire guard, `fulfillable` flag, attach rule), so
they share one transactional store. *Alternative:* two services (`service-catalog`,
`fulfillment-patterns`) — rejected: cross-service transactions or eventual consistency
for invariants the specs demand to be atomic (409 on retire-while-referenced).

**D2. Pattern DSL is an immutable versioned document gated by content-hash dry runs**
— **ADR-0006** (accepted). Key points: whole-graph jsonb per version + typed promoted
columns; SHA-256 of canonical content recorded per successful dry run; publish requires
hash equality; `dslVersion` field for additive evolution; dry run has no injected
outbound client, publisher or outbox writer. Published/retired versions are never deleted.

**D3. Shared pure library `galaxy_fulfillment_dsl`** (new workspace package
`packages/fulfillment-dsl`, no AWS or I/O dependencies) holds the Pydantic DSL models,
the structural validator, the **plan-preview expander** and the **rule evaluator**.
service-catalog, service-ordering (5) and orchestration (6) import it so preview and real
plan building cannot drift. *Alternatives:* put it in `galaxy_common` (rejected:
platform lib should not own domain logic and would version-couple every component);
duplicate per component (rejected: drift).

**D4. Decomposition conditions are restricted typed predicates (eq/in/between, AND)**
evaluated deterministically — **ADR-0007** (accepted). Confirms the analyst
assumption in m-0096.

**D5. Product-catalog is read synchronously with the caller's token** — **ADR-0005**
(accepted). Rule save/activate perform ≤ 2 GETs (version + state + characteristics;
service links); 5xx/timeout ⇒ TMF 503 fail-closed; reads unaffected. Product-spec
state is checked point-in-time (activation requires `test`/`active`).

**D6. Known systems come from a `KnownSystems` provider interface**, initially backed
by configuration (`GALAXY_KNOWN_SYSTEMS=cosmos,oso,nrm,cpq`, stack-level, non-secret).
Change 7 swaps in a registry-backed implementation without touching validation code or
the contract. Confirms m-0096. Mapping ids and operations are opaque strings.

**D7. Authorization:** one new Cedar action family `manageServiceCatalog` (applies to
all three resource families and dry run) permitted to role `serviceDesigner`, plus admin
via `adminFullAccess`; `catalogManager` alone is **not** sufficient. One fail-closed
`IsAuthorized` per mutation or dry run (dry run is a "mutation" for authz because it
writes a dry-run record). Reads and `evaluate` are auth-only. Publish binding pins the
new client to `sourceComponent == "service-catalog"` (ADR-0003).

**D8. Publisher identity:** `service-catalog` is a new entry in the delivered
`Galaxy-dev-ComponentIdentities` registry (ADR-0004), so its client id joins the hub's
`GALAXY_AUTH_AUDIENCE`; its outbox table `service_catalog_outbox` is added to
`GALAXY_OUTBOX_TABLES`. Additive infra changes only; no new ADR needed.

**D9. Concurrency invariants are enforced with OCC-conflicting writes, not hopes.** DSQL
snapshot isolation allows write skew. Where specs demand a cross-row invariant, the
transaction must write a **shared guard row** so concurrent violators conflict (`40001`,
retried): (a) one active rule per product spec version → a per-product-spec-version
`decomposition_rule_head` row updated on every activation; (b) retire/delete of a service
spec vs. concurrent rule activation or pattern attach → both touch the target service
spec row (version bump). Exact DDL is the technical designer's.

**D10. `fulfillable` is derived, not stored independently:** true iff the service spec
version carries a pattern reference to a `published` version (the reference column is
the single source). Published pattern versions are never retired while referenced
(spec), so the flag cannot go stale.

**D11. Patterns belong to a service-spec *version*, not a family.** A pattern version belongs to **one service
specification version id** (spec: "belongs to a different service specification" → 400).
A new service-spec version starts without a pattern; the designer may *copy* the
pattern into a new draft version (create-from-existing, spec scenario "creates version 2
from it"). No cross-version sharing — self-contained versions keep plan resolution simple.

**D12. Carry-forward items from change 1's code review** (informational for LLD; each
is a design rule here):
- **rc-1 / rc-2:** validate `fields=` and all query/path parameters **before** any
  mutation; build the response body **inside** the mutation transaction (or answer 404 if
  the row vanished) — never 400/500 after a committed mutation.
- **rc-3:** the service-catalog contract states the correlation-id bound as the delivered
  platform rule (`^[A-Za-z0-9._-]{1,64}$`, otherwise a generated id is substituted and
  echoed). A platform-wide py-common/contract bound alignment stays a factory follow-up.
- **rc-4:** empty `offset=`/`limit=` → 400 `InvalidInput` (house rule from D-2).
- **rc-5:** `fields=` is **top-level only**; the allow-list contains top-level attributes
  and the contract says so; nested member names → 400.
- **rc-6:** declare `psycopg` in `services/service-catalog/pyproject.toml` or rely on
  `map_exception`; no undeclared imports.
- **rc-7:** collection ordering is `created_at, id` (stable paging); unique constraints
  on `(service_spec_version_id, pattern_version_number)`, rule `(product_spec_version_id,
  version_number)`, service-spec `(family_key, version_number)`; a duplicate
  characteristic mapping or target within a rule is a 400. **Deferred (not this change):**
  the *product-catalog* duplicate-service-link fix; service-catalog's link check
  tolerates duplicate links (set semantics on read).
- **Platform follow-ups deferred:** m-0098 (pytest root config) is a devops task inside
  this change's build; m-0099 (architecture-brief refresh) → change 9; m-0100 → change 7.

## Risks / Trade-offs

- **Point-in-time product-spec validation** (ADR-0005) → a retired product spec leaves a
  stale active rule; ordering (4/5) must validate current product state. Recorded; the
  `DecompositionRuleStateChangeEvent` and a later consumer can flag stale rules.
- **DSL lock-in:** orchestration depends on the document shape → `dslVersion`, additive
  fields only, contract tests on the shared library, breaking change = OpenSpec change.
- **Product-catalog outage blocks rule save/activate (503)** → acceptable for a design-time
  operation; patterns and service specs unaffected.
- **Write-skew bugs** (D9) → LLD must name guard rows; test-engineer adds a concurrent
  activation test using the DSQL-local runner/moto-free fake that raises `40001`.
- **Known-system list drift** until change 7 → config is stack-level; documented seam.
- **Stored jsonb pattern + typed columns could diverge** → single write path derives
  the typed columns from the validated model inside one transaction.
- **Sync dry-run latency on large patterns** → patterns capped (see NFRs), so expansion is O(steps × sites).

## Migration Plan

1. Contracts (`service-catalog.yaml`, three AsyncAPI event contracts) and the new
   package land first (no deploy effect).
2. Infra, additive and in order: `ComponentIdentities` (+`service-catalog` client) →
   `EventHub` (audience + `GALAXY_OUTBOX_TABLES` gain entries) → `Galaxy-dev-ServiceCatalog`
   (API, router Lambda, DSQL migration + seed custom resources, `serviceDesigner` role/group
   seed, `manageServiceCatalog` and `serviceCatalogPublishBinding` Cedar policies).
3. Rollback: `cdk destroy Galaxy-dev-ServiceCatalog`; the two additive entries in other
   stacks are inert if unused. Tables are namespaced `service_catalog_*`; nothing in
   change 1 is modified.
4. No data migration: first release.

## Open Questions

Deferrable (do not change specs/approach/tasks):

- Whether `evaluate` and `dryRun` are `POST` sub-resources or operations on a
  collection (LLD contract shape).
- Seed content: an example CFS/RFS pair and a demo pattern (LLD/seed task).
- Whether to emit a "stale rule" warning when a product spec version retires (later).

Raised to the product analyst (not blocking the HLD, see board):

- The proposal says a rule "must reference ... the service specs that product-catalog's
  CFS/RFS links name", but no spec scenario defines the reject case when a rule target is
  **not** among the product spec version's `serviceLinks`. The HLD does not assume a
  rejection: the links are read and surfaced as informational metadata only, until the
  specs state otherwise (board question to product-analyst).

---

## High-level design

### Component view

```mermaid
flowchart TD
    subgraph Callers
        SD["Service designer<br/>(Cognito JWT, role serviceDesigner)"]
        SO["service-ordering<br/>(change 5, planned) imports evaluator"]
        ORCH["orchestration<br/>(change 6, planned) imports expander,<br/>reads pattern version by id"]
        LIS["Hub-registered listener"]
    end

    subgraph NewStack["Galaxy-dev-ServiceCatalog (new)"]
        API["API Gateway HTTP API<br/>galaxy-dev-service-catalog (new)"]
        FN["service-catalog Lambda (new)<br/>Python 3.13: spec / rule / pattern routers"]
        LIB["galaxy_fulfillment_dsl (new lib)<br/>validator, expander, rule evaluator"]
        DB[("service_catalog_* tables (new)<br/>spec, characteristic, rule, rule_head,<br/>pattern_version, dry_run, outbox")]
    end

    subgraph Existing["Delivered platform (existing)"]
        PC["product-catalog API (existing)<br/>TMF620 read"]
        COG["Cognito"]
        VP["Verified Permissions"]
        FDB[("Shared DSQL cluster")]
        IDEM[("DynamoDB galaxy-idempotency")]
        CI["ComponentIdentities<br/>(+ service-catalog client, additive)"]
        SEC["Secrets Manager"]
        HUB["event-hub publish boundary<br/>+ outbox sweeper (+ table, additive)"]
        BUS[["EventBridge galaxy-events"]]
    end

    subgraph Sim["External systems (simulated)"]
        NONE["none - call-step system ids are names only,<br/>validated against config list"]
    end

    SD -->|HTTPS + Bearer| API --> FN
    FN --> LIB
    FN -->|JWT verify| COG
    FN -->|IsAuthorized fail closed| VP
    FN -->|SQL, IAM token| DB
    DB --- FDB
    FN -->|idempotency| IDEM
    FN -->|rule save/activate: GET with caller token| PC
    FN -->|M2M token| SEC
    FN -->|POST publish after commit| HUB --> BUS -.-> LIS
    HUB -.->|sweeper| DB
    CI -.->|client id / audience| HUB
    SO -.->|later: rule evaluate| API
    ORCH -.->|later: read pattern version by id| API
    FN -.- NONE

    classDef new fill:#e8f5e9,stroke:#2e7d32
    classDef planned fill:#fff8e1,stroke:#f9a825,stroke-dasharray:5 5
    class API,FN,LIB,DB new
    class SO,ORCH planned
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `service-catalog` (new) | CFS/RFS specs: CRUD, versions, typed characteristics, lifecycle, `fulfillable`, pattern reference | TMF633 v5 `ServiceSpecification` (`serviceSpecification`, `serviceSpecCharacteristic`, `specificationRelationship` shape) | `service-catalog` |
| `service-catalog` (new) | Decomposition rules: versions, condition, targets (role, per-item/per-site), characteristic mapping, activation, deterministic evaluate | custom `DecompositionRule` (TMF630 style) | `service-catalog` |
| `service-catalog` (new) | Fulfillment patterns: versions, step validation, dry run, promotion | custom `FulfillmentPattern` (TMF630 style; TMF633 extension per AGENTS.md §2.1) | `fulfillment-patterns` |
| `galaxy_fulfillment_dsl` (new lib) | DSL models, validation, expansion, evaluation shared with change 5/6 | internal | both |
| `product-catalog` (existing) | Source of product spec version existence, state, characteristics, links | TMF620 read | `product-catalog` |
| `event-hub` (existing) | Delivers three state-change events (TMF688) | TMF688 | `event-hub` |
| `identity-access` (existing) | Role/Cedar policy data additions only | TMF672 | `identity-access` |

### Key flows

**Sync path: create and transition a service specification (also patterns' lifecycle shape)**

```mermaid
sequenceDiagram
    participant C as Service designer
    participant A as HTTP API + Lambda
    participant V as Verified Permissions
    participant D as DSQL
    participant H as event-hub publish
    C->>A: POST /serviceSpecification (Idempotency-Key, X-Correlation-Id)
    A->>A: verify JWT, validate params/fields before any work
    A->>V: IsAuthorized(manageServiceCatalog) fail closed
    A->>D: BEGIN; insert spec + characteristics + outbox row; COMMIT (OCC retry)
    A-->>C: 201 + Location (body built inside the txn)
    A->>H: POST publish (M2M token), best effort
    Note over A,H: failure absorbed; sweeper republishes after 60 s
    C->>A: POST transition draft->test->active
    A->>D: guard rows touched (D9), outbox row, commit
    A-->>C: 200
```

**Sync path with cross-component read: save and activate a decomposition rule**

```mermaid
sequenceDiagram
    participant C as Service designer
    participant A as service-catalog Lambda
    participant P as product-catalog (existing)
    participant D as DSQL
    participant H as event-hub
    C->>A: POST /decompositionRule (token T)
    A->>P: GET productSpecification/{psv} (Authorization: T, correlation)
    P-->>A: version, state, characteristics, serviceLinks
    A->>A: validate condition vs characteristics (ADR-0007), mapping vs service-spec characteristics
    A->>D: targets exist and are active? (read, same txn)
    A->>D: insert rule v(n) draft + outbox? (no event on draft create)
    A-->>C: 201
    C->>A: POST activate rule v2
    A->>P: GET state (must be test or active)
    A->>D: txn: update rule_head (guard), v1->retired, v2->active, 2 outbox rows
    A-->>C: 200
    A->>H: publish 2 events after commit
```

**Async path: event delivery and sweeper recovery**

```mermaid
sequenceDiagram
    participant A as service-catalog Lambda
    participant D as DSQL outbox
    participant H as event-hub boundary
    participant B as EventBridge bus
    participant Q as Listener queue
    A->>D: state change + outbox row (one txn)
    A->>H: POST publish after commit
    alt publish ok
        H->>B: PutEvents
        B-->>Q: rule match
        A->>D: mark published
    else hub down / timeout
        Note over D: row stays unpublished
        loop every minute
            H->>D: sweeper reads service_catalog_outbox
            H->>B: republish
        end
    end
```

**Failure path: publish without a valid dry run, and upstream outage**

```mermaid
sequenceDiagram
    participant C as Service designer
    participant A as service-catalog Lambda
    participant D as DSQL
    participant P as product-catalog
    C->>A: POST transition test->published (pattern fp-1)
    A->>D: load version + latest dry_run record
    alt no record or hash != sha256(current content)
        A-->>C: 409 "dry run required", state unchanged, no event
    else hash matches
        A->>D: set published, outbox row, commit
        A-->>C: 200
    end
    C->>A: POST activate rule
    A->>P: GET productSpecification
    P--xA: 5xx / timeout
    A-->>C: 503 TMF error, nothing stored, no event
```

**Dry run (side-effect-free).** `POST .../dryRun` validates and expands the stored draft/test
content with the sample order item (sites list, characteristics, product spec version); on
success writes one `dry_run` row `{pattern_version_id, content_sha256, ok, created_at}` and
returns the preview; on invalid sample returns 400 and records nothing. No hub client, outbox
writer or system connector is injected into this code path (ADR-0006).

**Downstream seam (informational, no code here):** orchestration (6) stores the pattern
version id in the plan and imports the expander; service-ordering (5) imports the evaluator
and calls `evaluate` or the library directly.

### Events

All CloudEvents 1.0, `source=urn:galaxy:service-catalog`, `correlationid` extension, no `orderid`,
written to `service_catalog_outbox` in the same transaction, published post-commit.

| `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` (subject: spec version id; payload: id, family, versionNumber, serviceRole, state) | service-catalog | any hub listener; later studio/agents | Service spec lifecycle transitions (TMF633 event shape) |
| `galaxy.service-catalog.DecompositionRuleStateChangeEvent` (subject: rule version id; payload: productSpecificationVersionId, versionNumber, state) | service-catalog | later service-ordering cache/audit | Rule activation/retirement; two events when activation retires a predecessor |
| `galaxy.service-catalog.FulfillmentPatternStateChangeEvent` (subject: pattern version id; payload: serviceSpecificationId, versionNumber, state) | service-catalog | later orchestration/studio | Pattern lifecycle transitions (not dry run, not draft edits) |

Consumed: none. Events fire only on state transitions (draft creation emits none for
rules; spec/pattern create-in-draft emits none either — transitions only; the LLD confirms
the payload field list against the specs).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| Service specification versions, characteristics, pattern reference | `service-catalog` | `UNIQUE(family_key, version_number)`; state as `text` + CHECK; async index on state |
| Decomposition rule versions, `rule_head` guard row | `service-catalog` | rule document jsonb + promoted `product_spec_version_id`, `version_number`, `state` |
| Fulfillment pattern versions, `dry_run` records | `service-catalog` | content jsonb + promoted `service_spec_version_id`, `version_number`, `state`, `content_sha256`; never deleted once published |
| `service_catalog_outbox` | `service-catalog` | py-common outbox shape; registered with the hub sweeper |
| Product specification facts | `product-catalog` | read on demand only; not copied |
| Idempotency keys | platform (`galaxy-idempotency`) | principal-scoped |

Read models/projections: none.

### Integration

| System | Direction | Transport | Auth | Behavior |
|---|---|---|---|---|
| product-catalog | outbound read | sync REST, fixed base URL from config | caller's bearer forwarded (ADR-0005) + correlation headers | ≤ 2 GETs on rule save/activate; 3 s timeout, no retry in API path (user retries); 5xx → 503 |
| event-hub publish | outbound | sync HTTP post-commit | dedicated M2M client (ADR-0003/4) | failure absorbed; sweeper recovers |
| Cognito / VP | outbound | HTTPS | — | fail closed |
| Integration hub registry | — | — | — | **seam only**: `KnownSystems` provider (D6) |
| CPQ/Cosmos/OSO/NRM | — | — | — | not contacted; names only. No simulator behavior needed |

### Agents and MCP

None in this change. The OpenAPI contract is kept TMF630-clean so the future
`catalog-design` agent can consume it as MCP tools via AgentCore Gateway; `dryRun` and
`evaluate` are the natural read-style tools, mutations will need the `manageServiceCatalog`
permission model.

### Security

- **Trust boundaries:** internet → HTTP API (handler-side auth, TMF 401 bodies); Lambda → DSQL (IAM token, no VPC);
  Lambda → product-catalog (token forwarded; same-account HTTPS, fixed host); Lambda → hub publish (M2M);
  Lambda → Cognito/VP.
- **AuthN:** Cognito JWT (`galaxy_common.auth`), audience PKCE + M2M ids.
- **AuthZ:** fail-closed Cedar per mutation/dry run (`manageServiceCatalog`, `serviceDesigner`, admin);
  deny → 403 + audit, VP error → 503; reads auth-only. Publish binding pins `sourceComponent`.
- **Token forwarding risk:** forwarding the user's token to product-catalog widens its audience of use to
  one fixed internal URL; never logged (redaction filter); never forwarded to any URL from payload data.
- **Secrets / data classification:** M2M secret only in Secrets Manager; pattern content must not contain
  credentials — `assert_no_secrets` on outbox payloads and a validator rule rejecting secret-shaped values
  in step parameters (patterns reference systems by id; auth lives in the registry later). Data is internal,
  non-PII. Dry-run sample items are request-only, not persisted (only hash + ok).
- **Input validation:** Pydantic v2 boundary validation; strict ISO-8601 duration parsing; pattern/step
  count and size limits (NFRs) to bound DoS and jsonb growth; SQL parameterized only; no caller-supplied URL
  fetched (SSRF surface none; `product-catalog` base URL is config).
- **Injection note:** rule conditions and step parameters are data, never evaluated as code.
- **Idempotency:** `Idempotency-Key` on all three creations, principal-scoped.

### NFRs

- **Latency (p95):** CRUD/transition/reads ≤ 500 ms; rule save/activate ≤ 1.2 s (adds ≤ 2 hops, each ≤ 250 ms);
  dry run ≤ 1 s for ≤ 100 steps × 25 sites. Post-commit publish never gates the response.
- **Limits:** ≤ 200 steps per pattern, ≤ 500 expanded items per dry run, ≤ 100 sites in a sample, pattern doc ≤ 256 KB.
- **Volumes:** ≤ 500 service specs, ≤ 2,000 pattern versions, ≤ 500 rule versions, ≤ 200 events/day.
- **Availability:** no singletons or always-on compute; hub outage delays events only; product-catalog outage
  affects rule save/activate only; Cedar outage fails mutations closed, reads continue.
- **Idle cost ≈ $0:** no hourly-charged service. Usage-based: Lambda, HTTP API, DSQL (shared), DynamoDB on-demand
  (shared), EventBridge, VP. One extra Secrets Manager secret (~$0.40/month, accepted category).

### AWS fit

- Region `us-east-2` only; no cross-Region features; no us-east-1 resources.
- No VPC/NAT; DSQL via IAM token; all services available on the Free plan.
- Stack `Galaxy-dev-ServiceCatalog` via shared `GalaxyPythonFunction`/`GalaxyHttpApi` constructs, `cdk-nag` clean,
  tags `project=galaxy`, `env=dev`, `component=service-catalog`; additive entries in `ComponentIdentities` and `EventHub`.
- Least-privilege IAM: DSQL connect, VP `IsAuthorized`, Secrets `GetSecretValue` scoped to the service-catalog secret,
  hub publish URL. No IAM users. Complies with AGENTS.md §7.

### For detailed design

The technical designer must answer:

1. Full `FulfillmentPattern` document schema (`dslVersion`, per-kind fields, retry/timeout/jeopardy/PONR, compensation link,
   `repeats` of fan-out, `completionMode`) and the canonicalization for the SHA-256 (key order, duration normalization).
2. Plan-preview item schema (ids for fan-out items such as `<step>@<site>`, dependency rewrite rule for steps that depend on a fan-out).
3. Validation rules and ordering of errors (which error first when several apply) and the TMF error `code`/`reason` catalogue,
   including the compensation-on-PONR rule "step depending on a PONR step".
4. Contract shapes: transition/dry-run/evaluate/attach operations, `fields=` allow-lists (top-level only), headers, correlation wording (rc-3/rc-5).
5. DDL: tables, promoted columns, async indexes, guard rows (D9), unique constraints (rc-7), DSQL-compatible `CHECK`s; ordering `created_at, id`.
6. Rule evaluation contract: condition schema, mapping semantics (missing optional characteristic), per-site result shape, ordering, "no applicable rule" result.
7. How `fulfillable` and the pattern attach/detach interact with service-spec immutability (is attach allowed on `active` specs? the spec says yes for an `active` spec).
8. Product-catalog client: timeouts, error mapping (404 → 400 naming the id, 5xx → 503), header forwarding, and the serviceLinks check semantics pending analyst confirmation.
9. Cedar policy text, role seed (`serviceDesigner`), `ComponentIdentities` and `EventHub` additive changes, `KnownSystems` config wiring.
10. Seed data (demo CFS/RFS + the Act-1 pattern) and the test hooks for write-skew (D9) and idempotency.
