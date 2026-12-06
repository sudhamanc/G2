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

---

## Detailed design

Status of inputs: ADR-0005/0006/0007 accepted; board m-0107 (rule target vs product `serviceLinks`) has no
reply yet, so the LLD implements the HLD's stated assumption — **a target not named in the product
specification's links is accepted** (recorded per target as `productLinkCheck: notLinked`); a target that *is*
named must carry the link's role (spec scenario "Role mismatch is rejected"). If the analyst adds a
"not linked → 400" scenario, the change is one branch in `RuleService._check_links` plus one error example;
no schema change (the `productLinkCheck` field already records the outcome).

### Contracts

| File | Status | Content |
|---|---|---|
| `contracts/openapi/service-catalog.yaml` | new, v1.0.0, Redocly-clean (0 errors, 0 warnings) | base path `/tmf-api/serviceCatalogManagement/v5` |
| `contracts/asyncapi/service-catalog.yaml` | new, v1.0.0, AsyncAPI-valid | 3 messages on `galaxy-events`, envelope from `event-hub.yaml` |

Operations (all carry `X-Correlation-Id`, TMF `Error`, examples; mutations carry `Idempotency-Key`):

| Resource | Operations |
|---|---|
| `serviceSpecification` | `GET` list (filters `lifecycleStatus,name,serviceRole,familyName`), `POST` create, `GET/PATCH/DELETE /{id}`, `PUT/DELETE /{id}/fulfillmentPatternRef` (attach / detach) |
| `decompositionRule` | `GET` list (`productSpecificationVersionId, lifecycleStatus`), `POST`, `GET/PATCH/DELETE /{id}`; `POST /decompositionEvaluation` (read-style, auth-only) |
| `fulfillmentPattern` | `GET` list (`serviceSpecificationId, lifecycleStatus`; no `steps` unless selected), `POST` (steps **or** `copyFrom`), `GET/PATCH/DELETE /{id}`, `POST /{id}/dryRun` |

Answers to "For detailed design" #4: lifecycle transitions are `PATCH lifecycleStatus` (house precedent from
product-catalog); `evaluate` is the collection-level command resource `POST /decompositionEvaluation` (avoids a
`/decompositionRule/evaluate` vs `/{id}` path ambiguity); `dryRun` is a POST sub-resource of the pattern version;
attach/detach is the singular sub-resource `/fulfillmentPatternRef` (PUT/DELETE, idempotent). `fields=` is
**top-level only** with a per-resource allow-list stated in the parameter description (`id,href,@type` always
included); nested names → `400 InvalidInput`. Correlation wording follows the delivered platform rule
(`^[A-Za-z0-9._-]{1,64}$`, otherwise a generated id is substituted and echoed — rc-3). Empty `offset=`/`limit=`
→ `400` (rc-4). Parameters are validated before any mutation; response bodies are built inside the mutation
transaction (rc-1/rc-2).

**Versioning.** API `info.version` semver, additive only within `v5`. DSL document carries `dslVersion` (`"1.0"`),
rule carries `conditionVersion` (`"1"`); both are closed enums today. New step kinds/predicate ops ⇒ new version
value + OpenSpec change. The normative **JSON Schema of the DSL is the `Step`/`FulfillmentPattern` component set in
the OpenAPI file** (OpenAPI 3.1 = JSON Schema 2020-12); `galaxy_fulfillment_dsl` generates its Pydantic models
from the same shape and a contract test asserts `model_json_schema()` ⊇ the contract's required/enum sets.
Requiredness of `retryPolicy`/`timeout`/kind fields is documented in the schema but **enforced by the DSL
validator**, not by the generic request parser, so the caller receives the specific `InvalidPattern` error below
rather than a generic parse error.

### Data model

One component, one DSQL schema prefix `service_catalog_`. **One DDL statement per migration file**, applied in
order by the stack's migration custom resource (product-catalog precedent), files under
`services/service-catalog/migrations/` (`0001…`) and `…/outbox/`. UUID PKs via `gen_random_uuid()`; enums are
`text` + `CHECK`; every filtered/sorted column is typed; `jsonb` only for opaque documents; no FKs between tables
(DSQL: enforced in the transaction); async indexes only.

```sql
-- 0001
CREATE TABLE service_catalog_spec (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  family_key             text NOT NULL,          -- server-derived slug of family_name
  family_name            text NOT NULL,
  version_number         integer NOT NULL CHECK (version_number >= 1),
  name                   text NOT NULL,
  description            text,
  service_role           text NOT NULL CHECK (service_role IN ('CFS','RFS')),
  lifecycle_status       text NOT NULL DEFAULT 'draft'
                           CHECK (lifecycle_status IN ('draft','test','active','retired')),
  fulfillment_pattern_id uuid,                   -- SINGLE source of `fulfillable` (D10): non-null <=> fulfillable
  row_version            integer NOT NULL DEFAULT 0,   -- OCC guard, bumped by every txn that must conflict (D9)
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_spec_family_version UNIQUE (family_key, version_number)
);
-- 0002
CREATE TABLE service_catalog_characteristic (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  spec_id        uuid NOT NULL,
  position       integer NOT NULL,
  name           text NOT NULL,
  value_type     text NOT NULL CHECK (value_type IN ('string','integer','decimal','boolean')),
  required       boolean NOT NULL DEFAULT false,
  min_value      numeric,
  max_value      numeric,
  allowed_values jsonb,                           -- opaque list, never filtered
  CONSTRAINT uq_sc_char_spec_name UNIQUE (spec_id, name),
  CONSTRAINT ck_sc_char_range CHECK (min_value IS NULL OR max_value IS NULL OR min_value <= max_value)
);
-- 0003
CREATE TABLE service_catalog_pattern (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  spec_id            uuid NOT NULL,               -- the service specification VERSION (D11)
  version_number     integer NOT NULL CHECK (version_number >= 1),   -- per spec_id
  name               text,
  description        text,
  lifecycle_status   text NOT NULL DEFAULT 'draft'
                       CHECK (lifecycle_status IN ('draft','test','published','retired')),
  dsl_version        text NOT NULL CHECK (dsl_version IN ('1.0')),
  step_count         integer NOT NULL,
  content            jsonb NOT NULL,              -- canonical DSL document {dslVersion, steps}
  content_sha256     text NOT NULL CHECK (char_length(content_sha256) = 64),
  row_version        integer NOT NULL DEFAULT 0,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_pattern_spec_version UNIQUE (spec_id, version_number)
);
-- 0004   one row per (pattern, hash) that dry-ran successfully; upsert + prune bound growth (TM-SC-4)
CREATE TABLE service_catalog_dry_run (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pattern_id     uuid NOT NULL,
  content_sha256 text NOT NULL,
  created_by     text NOT NULL,                   -- principal id (no PII beyond Cognito sub)
  created_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_dry_run UNIQUE (pattern_id, content_sha256)
);
-- 0005
CREATE TABLE service_catalog_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_spec_id    text NOT NULL,               -- TMF620 version id: canonical lower-case UUID string (validated, then checked against product-catalog)
  version_number     integer NOT NULL CHECK (version_number >= 1),
  lifecycle_status   text NOT NULL DEFAULT 'draft'
                       CHECK (lifecycle_status IN ('draft','active','retired')),
  condition_version  text NOT NULL DEFAULT '1' CHECK (condition_version IN ('1')),
  condition          jsonb NOT NULL DEFAULT '[]'::jsonb,   -- predicates (ADR-0007); opaque to SQL
  row_version        integer NOT NULL DEFAULT 0,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_rule_psv_version UNIQUE (product_spec_id, version_number)
);
-- 0006   typed target rows so "who references this spec" is an indexed query
CREATE TABLE service_catalog_rule_target (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  rule_id            uuid NOT NULL,
  position           integer NOT NULL,            -- declared order = evaluation order
  spec_id            uuid NOT NULL,
  service_role       text NOT NULL CHECK (service_role IN ('CFS','RFS')),
  multiplicity       text NOT NULL CHECK (multiplicity IN ('perItem','perSite')),
  mappings           jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{from,to}]
  product_link_check text NOT NULL CHECK (product_link_check IN ('linked','notLinked')),
  CONSTRAINT uq_sc_target_rule_spec UNIQUE (rule_id, spec_id),
  CONSTRAINT uq_sc_target_rule_pos  UNIQUE (rule_id, position)
);
-- 0007   GUARD ROW (D9a): exactly one per product spec version that has ever had an activation
CREATE TABLE service_catalog_rule_head (
  product_spec_id text PRIMARY KEY,
  active_rule_id  uuid,                           -- NULL when no rule is active
  row_version     integer NOT NULL DEFAULT 0,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
-- outbox/0001  (derived statement-for-statement from py-common OUTBOX_DDL, table renamed)
CREATE TABLE IF NOT EXISTS service_catalog_outbox (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), aggregate_id text NOT NULL, event_type text NOT NULL,
  payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), published_at timestamptz
);
```

Async indexes (each its own file, `CREATE INDEX ASYNC`): `idx_sc_spec_lifecycle (lifecycle_status)`,
`idx_sc_spec_role (service_role)`, `idx_sc_spec_created (created_at, id)`, `idx_sc_spec_pattern (fulfillment_pattern_id)`,
`idx_sc_char_spec (spec_id)`, `idx_sc_pattern_spec (spec_id)`, `idx_sc_pattern_lifecycle (lifecycle_status)`,
`idx_sc_pattern_created (created_at, id)`, `idx_sc_dry_run_pattern (pattern_id)`, `idx_sc_rule_psv (product_spec_id)`,
`idx_sc_rule_lifecycle (lifecycle_status)`, `idx_sc_rule_created (created_at, id)`, `idx_sc_target_rule (rule_id)`,
`idx_sc_target_spec (spec_id)`, `idx_sc_outbox_published_at (published_at)` (py-common shape). **Collection order is
always `created_at, id`** (rc-7); `X-Total-Count` is `count(*)` of the same filter.

**Dry-run record retention (TM-SC-4).** In the same transaction that upserts a `dry_run` row, delete all but the **3 most recent**
rows of that `pattern_id` (`DELETE … WHERE pattern_id=$1 AND id NOT IN (SELECT id … ORDER BY created_at DESC, id DESC LIMIT 3)`),
and delete every `dry_run` row of a pattern when it is deleted. Publication needs only the row for the current hash, so older
hashes are never required. Test: 10 edit+dry-run cycles leave ≤ 3 rows and publish still works.

**Outbox.** One row per event written in the state-change transaction through py-common's `OutboxWriter(table=
"service_catalog_outbox")`; `aggregate_id` = resource version id; `event_type` = the three CloudEvents `type`s;
`payload` = the full CloudEvents envelope (`assert_no_secrets` applied). Post-commit `HubPublisher` publish marks
`published_at`; sweeper recovers. Registered via `GALAXY_OUTBOX_TABLES` (see Configuration).

**DynamoDB.** No new tables. Idempotency uses the shared `galaxy-idempotency` table through `galaxy_common.idempotency`
(`IdempotencyGateway`): effective key `build_effective_key(handler, principal, Idempotency-Key)` with handlers
`service-catalog.createSpec`, `.createRule`, `.createPattern` (required) and `.patch*`/`.delete*`/`.attach`/`.dryRun`
(optional); TTL attribute `expires_at` is the platform default (24 h). No callback-correlation table (no
durable workflows here).

**OCC hot spots and retry.** Every transaction runs under `galaxy_common` retry for SQLSTATE `40001`/`OC000`:
≤ 5 attempts, full-jitter backoff base 25 ms ×2 (cap 400 ms); the **whole unit of work (reads included) is re-run**
so domain checks see the new snapshot; exhaustion → `503 ServiceUnavailable` (nothing committed). Hot spots:

| Hot spot | Who writes it | Why it conflicts |
|---|---|---|
| `rule_head[psv]` | every rule **activation/retirement** for that product spec version | D9a: one-active invariant |
| `service_catalog_spec` row (`row_version+1`) | rule activation (each target), spec transition/delete, attach/detach, pattern create/delete | D9b: spec retire/delete vs. rule activation / pattern attach / pattern create |
| `service_catalog_pattern` row (`row_version+1`) | pattern PATCH/transition/delete, **attach** | D9c: attach vs. pattern retire/edit |
| unique `(family_key, version_number)`, `(spec_id, version_number)`, `(product_spec_id, version_number)` | version creation (`max+1`) | concurrent creators: loser retried, recomputes `max+1`; an *explicit* duplicate version → `409 AlreadyProcessed` |

#### Guard rows and the concurrency test spec (resolves hld-2)

DSQL is snapshot-isolated; a write-write conflict on the **same row** aborts one transaction (`40001`), but two
transactions that only *read* a row the other changes both commit (write skew). The three invariants therefore
force a **write to a shared row** in every transaction that depends on the invariant:

- **G1 — one active rule per product spec version.** Activation (and active→retired) executes, in this order:
  (1) `INSERT INTO service_catalog_rule_head(product_spec_id,…) VALUES ($psv,NULL,0) ON CONFLICT (product_spec_id)
  DO UPDATE SET row_version = service_catalog_rule_head.row_version + 1, updated_at = now() RETURNING active_rule_id`
  (a first-ever pair of concurrent inserts also conflicts on the PK); (2) retire the previous
  `active_rule_id` (state check `active`), (3) set this rule `active`, (4) `UPDATE rule_head SET active_rule_id = $new`,
  (5) two outbox rows. If `ON CONFLICT … DO UPDATE` is not accepted by the DSQL release in use, implement as
  `SELECT … ` then `INSERT` or `UPDATE` — both write the key, so the conflict semantics are identical.
- **G2 — a service spec cannot be retired/deleted while an active rule targets it, nor targeted by a rule activated
  concurrently.** Retire/delete of a spec reads `rule_target ⋈ rule(active)` and **updates the spec row** (it does
  anyway). Rule activation re-reads every target spec (`active`?) and executes `UPDATE service_catalog_spec SET
  row_version = row_version + 1 WHERE id = ANY($targets) AND lifecycle_status = 'active'`, asserting
  `rowcount == len(targets)` (otherwise `400 ReferenceNotActive`). Retire vs. activate on the same spec → both write the
  spec row → one aborts and, on retry, sees the other's committed result and returns the domain error
  (`409 StateConflict` for the retire, `400 ReferenceNotActive` for the activation).
- **G3 — attach vs. pattern retire/edit; pattern create vs. spec retire.** Attach re-reads the pattern
  (`published`, same spec) and **bumps `pattern.row_version`** plus writes `spec.fulfillment_pattern_id`
  (spec row, also asserting spec `active`). Pattern retire reads `spec.fulfillment_pattern_id = $pattern` and writes
  the pattern row. Pattern create/delete bumps the owning **spec** `row_version` (so a concurrent spec retire/delete
  conflicts; retired spec ⇒ `409`).

Publish gate race: `test→published` reads the pattern row and the `dry_run` row for the **current**
`content_sha256` and writes the pattern row; a concurrent content PATCH writes the same row ⇒ conflict ⇒ retry
re-reads the new hash ⇒ `409 DryRunRequired`. A dry run that records its hash for content that is edited a moment
later stores a hash that no longer matches (harmless; no touch needed).

**Concurrency tests (test-engineer; DSQL fake that raises `40001` on write-write overlap of the same key, with a
hook to interleave two units of work at named points):**

| ID | Interleaving | Expected |
|---|---|---|
| CT-1 | two activations of rule v2 and v3 of the same `psv` start from the same snapshot (`v1` active) | one commits first; the other is aborted, retried, and ends with `v1,v2` retired/`v3` active (or vice versa): **exactly one `active` row and one `active_rule_id`** at the end; each rule's events are present exactly once; with the head write removed the test must fail (mutation check) |
| CT-2 | rule activation targeting spec S ‖ retirement of S | exactly one succeeds; never "active rule targets a retired spec"; loser returns the domain error, not 500 |
| CT-3 | attach of published pattern P ‖ retire of P | exactly one succeeds; never "active reference to retired pattern" |
| CT-4 | two pattern creations on the same spec ‖ two spec creations in a family | distinct version numbers `n, n+1` (retry recomputes) |
| CT-5 | publish ‖ content PATCH of the same pattern | publish returns 200 only if hash matched the state it committed against; otherwise `409 DryRunRequired`; never published content that differs from the dry-run hash |
| CT-6 | `40001` on every attempt | `503 ServiceUnavailable`, no outbox row, no event |
| CT-7 | idempotent create replayed concurrently (same key) | one resource; the second caller gets the original body or `503 CommandInProgress` |

### Workflows

None. This change has **no durable function, callback, wait-for-condition, jeopardy timer, PONR execution or
1-year rollover** (those belong to orchestration, change 6); the design only fixes the *data* those mechanisms
will read. The three state machines below are enforced inside domain services (a transition table plus the guard
reads above); there is no coordinator in this component.

| Resource | Allowed transitions | Preconditions beyond the table | Event |
|---|---|---|---|
| service spec | `draft→test`, `test→active`, `active→retired` | retire: no `active` rule targets it (409 naming the rule) | `ServiceSpecificationStateChangeEvent` per transition |
| rule | `draft→active`, `active→retired` | activate: product spec `test`/`active` (product-catalog read), all targets `active` | `DecompositionRuleStateChangeEvent` per changed rule (2 when a predecessor is retired) |
| pattern | `draft→test`, `test→published`, `published→retired` | publish: dry-run record with current hash; retire: no spec references it | `FulfillmentPatternStateChangeEvent` per transition |

Any other transition (including same-state, backward, skip) is `409 StateConflict`, state unchanged, no outbox row.
Content edits: spec/pattern in `draft`/`test` only, rule in `draft` only; else `409 StateConflict`.

**Plan-item eligibility rule** (stated here because the *expander* defines the graph orchestration will walk): an
item is eligible when every item in `dependsOn` is `completed`; `role: compensate` items are never eligible by
dependency — orchestration starts them in reverse order on failure/cancel before PONR.

#### The fulfillment-pattern DSL 1.0 (normative; answers #1–#3)

Document: `{ "dslVersion": "1.0", "steps": [Step…] }` (≤ 200 steps, ≤ 256 KB canonical). Step common fields:
`id` (`^[a-z][a-z0-9_-]{0,63}$`), `kind`, `name?`, `dependsOn[]` (default `[]`), `retryPolicy`
`{maxAttempts 1..10, initialInterval, backoffCoefficient 1..10 (≤2 decimals), maxInterval ≥ initialInterval,
nonRetryableErrors[]?}`, `timeout`, `jeopardyAfter?` (< timeout), `ponr` (default `false`, always emitted).
Durations: `P[nD][T[nH][nM][nS]]`, > 0, ≤ `P365D`, no Y/M/W (guard against unbounded waits; the 1-year durable limit
is handled by orchestration's rollover, not by the catalog). Kind fields:

| `kind` | Required | Optional | Notes |
|---|---|---|---|
| `callSystem` | `system`, `operation`, `completionMode` (`sync`\|`callback`\|`poll`) | `pollInterval` (required iff `poll`), `mappingId` (opaque), `parameters` (≤ 20 literals) | `system` ∈ `KnownSystems` |
| `waitForEvent` | `eventType` | — | |
| `fanOut` | `repeats[]` (≥ 1 step ids) | — | group declaration + join barrier (see expansion) |
| `manualTask` | `assigneeRole`, `taskType` | — | |
| `approval` | `approverRole` | — | |
| `timer` | `duration` | — | `timeout` still required (use ≥ duration) |
| `compensation` | `compensates` | `system`+`operation` (both or neither; `system` ∈ KnownSystems), `mappingId` | role `compensate`; never a dependency of another step |

**Validation phases (answers #3).** One pure function `validate(document, known_systems)`; phases run in order and
**stop at the first phase that yields errors**; within a phase errors are ordered by the step's position in `steps[]`,
then by the field order shown; at most 20 are returned in `errors[]`; `message` = first error's message. All map to
`400`, `reason: InvalidPattern`, `@type: PatternValidationError` (a body that is not even an object/array is
`InvalidInput`):

| # | Phase | Error `code`s | Naming in message |
|---|---|---|---|
| 1 | envelope | `UnsupportedDslVersion`, `LimitExceeded` (>200 steps, >256 KB), `InvalidStep` (non-object, unknown `kind`, unknown property, bad id pattern) | step id/index |
| 2 | uniqueness | `DuplicateStepId` | the id (once) |
| 3 | per-step completeness | `MissingRetryPolicy`, `MissingTimeout`, `MissingField` (kind fields; `field` names it, e.g. `operation`, `approverRole`), `InvalidDuration` (names step+field+value), `InvalidRetryPolicy`, `JeopardyNotBeforeTimeout`, `SecretShapedValue` | step + field |
| 4 | references | `UnknownDependency` (step + missing id), `UnknownSystem` (step + system), `UnknownStep` (a `repeats`/`compensates` target that does not exist) | both ids |
| 5 | graph | `CyclicDependency` (names the cycle path `a -> b -> a`, smallest step id first) over the **effective graph** | cycle |
| 6 | semantics | `InvalidFanOut`, `CompensationTargetNotAncestor`, `CompensationOnPonr`, `DuplicateCompensation`, `DependsOnCompensation` | step ids |

Phase-6 rules: **fan-out** — `repeats` ids exist, are not `fanOut` (a `compensation` member is allowed, with the step it compensates), a step belongs to at most one
group, members' `dependsOn` may only name non-group steps or members of the **same** group, members must not depend
on their own `fanOut` step, the `fanOut`'s `dependsOn` must not name its members, no nested fan-out; a `compensation`
and the step it compensates are both inside the same group or both outside it. **Compensation** — `compensates`
must be an *ancestor* of the compensation step in the effective graph (spec: "MUST precede it"), not a `fanOut` or
`compensation`; at most one compensation per step; if the compensated step is `ponr` **or has a PONR step among its
ancestors** (transitively — "any step depending on a PONR step") the compensation is rejected with
`CompensationOnPonr` ("PONR steps cannot be compensated"); no step may depend on a `compensation` step. A compensation
step itself may not be `ponr`. **Effective graph** (also used by the expander): authored `dependsOn` edges plus, for each
`fanOut` F: every *root* member (no in-group `dependsOn`) depends on each of F's `dependsOn`, and F depends on every
*leaf* member (no other non-compensation member depends on it; compensation members never count as leaves).

*Secret-shaped values (TM-SC-1; best-effort, not a security boundary — the real control is that auth lives in the
integration-hub registry and patterns only name systems):* the validator scans **every string in the document**
(all keys and values: `name`, `description`, `system`, `operation`, `mappingId`, `eventType`, `assigneeRole`,
`approverRole`, `taskType`, `nonRetryableErrors`, `parameters` keys and values, …). A **key name** matching
`(?i)(secret|password|passwd|pwd|token|api[-_]?key|private[-_]?key|authorization|bearer|credential)` is rejected, as is
a **value** that matches `^(AKIA|ASIA)[A-Z0-9]{16}$`, `-----BEGIN `, `^Bearer\s`, a JWT (`^eyJ[\w-]+\.[\w-]+\.[\w-]+$`),
or a **high-entropy token**: a whitespace-free string of ≥ 32 characters over `[A-Za-z0-9+/_=-]` with Shannon entropy
≥ 4.0 bits/char (UUIDs, ISO durations, known system ids and `name`/`description` prose containing spaces are exempt by
shape). Error `SecretShapedValue` names the step and field, never echoes the value.

**Canonicalization and hash (answers #1).** `content_sha256 = hex(SHA-256(canonical_json))` over the validated model of
`{dslVersion, steps}` **only** (not `name`/`description`; they never affect publishability). Canonical form:
(1) all defaults materialized (`dependsOn=[]`, `ponr=false`, `nonRetryableErrors` omitted when empty, `jeopardyAfter`
omitted when absent); (2) `steps` sorted by `id` ascending, `dependsOn`, `repeats`, `nonRetryableErrors` sorted and
de-duplicated; (3) every duration normalized to `P[nD][T[nH][nM][nS]]` from total seconds with zero components
omitted (`PT90S → PT1M30S`, `PT24H → P1D`, `PT0…` rejected); (4) `backoffCoefficient` as a number with the minimal
decimal form (`2`, `1.5`); integers as integers; (5) UTF-8, object keys sorted lexicographically (code-point order),
no insignificant whitespace, no escaping beyond JSON minimum (JCS-style). The stored `content` is this canonical
document; reads return `steps` in that canonical order. Hash determinism is covered by unit tests with shuffled
steps/keys and equivalent durations (equal) and any semantic edit (different).

**Plan-preview expander (answers #2).** `expand(pattern, sample) → PlanPreview`; deterministic, pure.
Sample validation (`400 InvalidSample`): sites unique ids (`^[A-Za-z0-9._-]{1,64}$`), ≤ 100; a pattern containing a
`fanOut` with an empty site list is rejected (spec scenario); expanded item count ≤ 500.

1. Item ids: a non-group step → `<id>`; a member of a fan-out group → `<id>@<siteId>` for each site in sample order;
   a `fanOut` step → one **join item** `<fanOutId>` (`kind: fanOut`, `siteId: null`) carrying its own
   retry/timeout/jeopardy/PONR (its timeout bounds the whole group).
2. `dependsOn` rewrite for a step `s` (at a given site `x` if `s` is a member) naming `d`:
   `d` plain or a `fanOut` id → `d`; `d` member of the **same** group → `d@x`; `d` member of **another** group (or
   referenced from outside its group) → **all** `d@site`. Root members additionally get F's rewritten `dependsOn`
   ("each depending on the same predecessors"); the join item depends on every leaf member instance.
3. A `compensation` item has `role: compensate`, `compensates` = the item id of the step it undoes (same site), and
   its `dependsOn` rewritten like any step (it never gates anything).
4. Every item carries `ponr`, `timeout`, `jeopardyAfter`, `retryPolicy` and the kind attributes; order = topological,
   ties by step id then site order. Example (the demo pattern, 3 sites) is in **Integration**.

**Evaluate / dry-run input bounds (TM-SC-2).** `POST /decompositionEvaluation` and the dry-run sample are bounded in the contract
and enforced before any work (over-limit → `400 InvalidInput`, or `InvalidSample` for dry run): ≤ 100 characteristics with names
`^[A-Za-z][A-Za-z0-9._-]{0,63}$` (`propertyNames`), string values ≤ 256 chars, ≤ 100 sites with ids `^[A-Za-z0-9._-]{1,64}$`
(unique), body ≤ 64 KB (route-level check on the raw body, in addition to the API Gateway limit). Evaluation cost is
O(predicates + results) with results ≤ targets(20) × sites(100) = 2,000.

Hash/ETag: the pattern GET returns `ETag: W/"<sha256-prefix16>-<lifecycleStatus>"`; published versions are immutable,
so clients/orchestration may cache them indefinitely per id (and the shared library caches parsed documents per
execution environment keyed by `(id, sha256)`).

#### Decomposition rule semantics (answers #6)

Condition (ADR-0007): `[ {characteristic, op, value} ]`, ≤ 20, AND, one per characteristic. Type fit at save time
against the product specification's declared characteristics: `eq` — scalar matching `valueType` (`integer` accepts
JSON integers, `decimal` any number, `string`, `boolean`); `in` — 1..50 scalars of that type; `between` —
`{min,max}` numeric, inclusive, `min ≤ max`, only for `integer`/`decimal`; `boolean` supports `eq` only. Violation →
`400 InvalidCondition` naming the characteristic (an *undeclared* characteristic is also `InvalidCondition`, naming it
— spec scenario `colour`).

`evaluate(rule, item)`: if every predicate holds the rule matches; a predicate whose characteristic is **absent** from
`item.characteristics` does not hold (no error). Values are compared without coercion (a string `"500"` never equals
integer 500; booleans are not numbers); numeric comparison uses `Decimal`. Result for a match: targets in declared
order (`position`); a `perItem` target yields one result with `siteId: null`; a `perSite` target yields one result per
site **in sample order** (zero results if the item has no sites); each result carries `characteristics` = for every
mapping `{from,to}` whose `from` is present in the item, `to → value` (absent source → omitted, not an error — required-ness
of the service characteristic is validated by service-ordering). Outcomes: `MATCHED`; `NO_APPLICABLE_RULE` (active rule
exists, condition false; `results: []`); `NO_ACTIVE_RULE` (no active rule for the product spec version; `results: []`).
All three are HTTP 200. The result echoes `ruleVersionId` and `ruleVersionNumber`.

**Ordered cases per rule (board m-0101 suggestion) — considered, not adopted in `conditionVersion "1"`.** A rule
version carries exactly one `condition` and one ordered `targets` list, as ADR-0007 decides; every spec scenario is
satisfied by that shape. Consequence (accepted, documented): decomposition that must pick *different targets by
characteristic band* needs one product specification version per band, or one rule version whose `condition` is
absent and whose targets are always produced. The extension seam is already in the contract: a future
`conditionVersion "2"` may add an ordered `cases[]` (first match wins; each case = `condition` + `targets`), which
is a strict superset of version 1 (a v1 rule is a single-case v2 rule), so stored rules and the shared evaluator
migrate without changing existing outcomes. Introducing it now would contradict ADR-0007 #1 and add an unspecified
precedence rule to a contract two downstream changes import; it therefore needs its own OpenSpec change.

Save-time validation order and product-catalog client behavior are specified in the OpenAPI `createDecompositionRule`
description; Handlers below add the client contract.

#### Service specification rules (answers #7)

- `serviceRole` is immutable (not in the PATCH allow-list). Characteristics: name unique per spec, `valueType` enum,
  `minValue ≤ maxValue` (numeric types only; a bound on `string`/`boolean` → 400), `allowedValues` ≥ 1 entries each of
  the declared type; violations name the characteristic.
- `fulfillable` ≡ `fulfillment_pattern_id IS NOT NULL` (single column, D10). Attach requires the spec to be `active`
  (non-active → `409 StateConflict`) and the pattern to exist/`published`/belong to this spec version (400s as in the
  contract). Attach/detach is a **pointer update, not a content edit**: it is allowed on `active` specs and does not
  conflict with content immutability; it publishes no event. A new service-spec version starts with no pattern; the
  designer creates pattern v1 for it with `copyFrom` of the previous version's pattern (cross-spec copy is allowed;
  it copies steps only, never lifecycle/dry-run).
- Delete: `204` only for `draft`/`test` with **no** `rule_target` (rule `draft` or `active`) and **no** pattern row of
  any state referencing it; otherwise `409` naming the first referrer.
- Retire an `active` spec that has `fulfillment_pattern_id`: allowed; the pointer is kept (history). The pattern then
  cannot be retired until detached.

### Handlers

One Lambda `service_catalog.router.handler` (HTTP API payload 2.0, `tmf_handler` per route, as product-catalog),
Python 3.13, 512 MB, 30 s. No async trigger (non-goal). All handlers: parse+validate params/body (Pydantic v2,
`extra="forbid"`), authenticate (`galaxy_common.auth`), authorize (mutations), call one domain service, map result;
never touch SQL directly.

| Route | Domain service call | Authz | Idempotency key | Events |
|---|---|---|---|---|
| `GET /serviceSpecification[/{id}]` | `SpecService.list/get` | auth only | — | — |
| `POST /serviceSpecification` | `SpecService.create` | `manageServiceCatalog` | required | — |
| `PATCH /serviceSpecification/{id}` | `SpecService.update` (edit or transition) | manage | optional | `ServiceSpecificationStateChangeEvent` on transition |
| `DELETE /serviceSpecification/{id}` | `SpecService.delete` | manage | optional | — |
| `PUT/DELETE …/fulfillmentPatternRef` | `SpecService.attach/detach` | manage | optional | — |
| `GET /decompositionRule[/{id}]` | `RuleService.list/get` | auth only | — | — |
| `POST /decompositionRule` | `RuleService.create` (+ `ProductCatalogClient`) | manage | required | — |
| `PATCH /decompositionRule/{id}` | `RuleService.update/activate/retire` (+ client on edit/activate) | manage | optional | `DecompositionRuleStateChangeEvent` ×1–2 |
| `DELETE /decompositionRule/{id}` | `RuleService.delete` | manage | optional | — |
| `POST /decompositionEvaluation` | `EvaluationService.evaluate` (read-only; imports `galaxy_fulfillment_dsl.evaluate`) | auth only | — | — |
| `GET /fulfillmentPattern[/{id}]` | `PatternService.list/get` | auth only | — | — |
| `POST /fulfillmentPattern` | `PatternService.create` (`validate`) | manage | required | — |
| `PATCH /fulfillmentPattern/{id}` | `PatternService.update/transition` | manage | optional | `FulfillmentPatternStateChangeEvent` on transition |
| `DELETE /fulfillmentPattern/{id}` | `PatternService.delete` | manage | optional | — |
| `POST /fulfillmentPattern/{id}/dryRun` | `DryRunService.run` | manage | optional | **none** |

**Domain service construction.** Services receive ports by constructor injection: `Repository` (unit-of-work with
OCC retry), `OutboxWriter`, `ProductCatalogClient`, `KnownSystems`, `Clock`. **`DryRunService` is constructed with
`Repository` + `KnownSystems` only** — no client, outbox or publisher (ADR-0006 #5); a unit test asserts the
constructor signature and that the unit of work performs no `INSERT` into `service_catalog_outbox` and exactly one
upsert into `service_catalog_dry_run`. `EvaluationService` takes `Repository` only.

**Post-commit publish.** After a transition commits, `HubPublisher.publish(envelope)` is called for each outbox row
created in that request with the M2M token (secret `galaxy/dev/service-catalog/m2m-client-secret`); failures are
absorbed (logged with correlation id) and the sweeper republishes. Publish never gates the response (rc-1).

**`ProductCatalogClient` (answers #8).** `get_product_spec(id, bearer, correlation_id) → ProductSpecView{id,
lifecycle_status, characteristics{name→valueType}, service_links[{spec_id, role}]}`. Base URL `GALAXY_PRODUCT_CATALOG_URL`
(HTTPS, from the ProductCatalog stack output, fixed — never derived from request data); the `id` must be a
**canonical UUID** (TM-SC-3: product-catalog ids are UUIDs; this excludes `.`/`..`/`%`/`/` path tricks) and is
percent-encoded via `urllib.parse.quote(id, safe="")` before it is placed in the path. A non-UUID product spec version id is
rejected **without** an upstream call as `400 UnknownReference` naming the id (satisfies the spec scenario for an unknown
product specification version such as `ps-does-not-exist`). The same UUID rule applies to `productSpecificationVersionId` in
rule create/list filter, evaluate and dry-run samples (contract: `format: uuid`, `maxLength: 36`); `rule.product_spec_id`
therefore always holds a lower-cased canonical UUID string. Headers: `Authorization` = caller's bearer verbatim,
`X-Correlation-Id`, `traceparent` when present, `Accept: application/json`. stdlib `http.client`, 1 s connect / 3 s total,
**no retry, no redirects** (a 3xx is an upstream error), response ≤ 1 MiB. Mapping: `200` → parse; `404` → `400
UnknownReference` naming the id; `5xx`, timeout, transport/DNS error, 3xx, malformed body, and `401`/`403` (e.g. an M2M
token outside product-catalog's audience) → `503 UpstreamUnavailable` (message names the upstream status class, never
the token). Links check semantics: for each rule target, if `target.spec_id` ∈ links → `link.role` must equal the
target's `serviceRole` (else `400 RoleMismatch` naming both roles) and `product_link_check='linked'`; else
`'notLinked'` (accepted). Duplicate links are tolerated (set semantics, rc-7 note). Product-spec **state** is read only for
activation (`test`/`active`; else `400 ReferenceNotActive` naming the product spec and state); a rule may be *saved*
for a product spec version in any state. A request makes ≤ 1 product-catalog GET (the single response supplies
state, characteristics and links), within the ≤ 2 hop budget of the HLD.

### Integration

- **Connectors / mappings:** none. This component contacts no external system; call-step `system` values are names
  validated by `KnownSystems`. `GALAXY_KNOWN_SYSTEMS` (default `cosmos,oso,nrm,cpq`; lower-case ids matching
  `^[a-z][a-z0-9-]{0,31}$`) is read once per environment by `ConfigKnownSystems`, the only implementation now;
  `KnownSystems.contains(id)` is the whole interface (change 7 swaps in a registry-backed one — m-0100). JSONata is
  not used.
- **Simulator scenarios:** none required. Tests use a **product-catalog test double** (see Test design hooks) for the
  rule-save flows, and the real product-catalog dev stack for the cross-component integration/demo run.
- **Seed/demo content** (idempotent seed custom resource, deterministic UUIDv5 ids from the names below, no outbox rows,
  inserted directly in final state with a matching dry-run record):
  CFS **Managed SD-WAN Site** (characteristic `bandwidthMbps` integer required, 10–1000) `active`; RFS **Edge Activation**
  `active`; pattern v1 `published` attached to the CFS (fulfillable). No rule is seeded (it needs a product spec id from
  product-catalog; the demo script creates it). The Act-1 pattern:

```json
{"dslVersion":"1.0","steps":[
 {"id":"design","kind":"callSystem","system":"oso","operation":"createDesign","completionMode":"callback","dependsOn":[],
  "retryPolicy":{"maxAttempts":3,"initialInterval":"PT5S","backoffCoefficient":2,"maxInterval":"PT1M"},"timeout":"P2D","jeopardyAfter":"P1D","ponr":false},
 {"id":"cancel-design","kind":"compensation","compensates":"design","system":"oso","operation":"cancelDesign","dependsOn":["design"],
  "retryPolicy":{"maxAttempts":3,"initialInterval":"PT5S","backoffCoefficient":2,"maxInterval":"PT1M"},"timeout":"P1D","ponr":false},
 {"id":"activated","kind":"waitForEvent","eventType":"ServiceActivated","dependsOn":["design"],
  "retryPolicy":{"maxAttempts":1,"initialInterval":"PT1S","backoffCoefficient":1,"maxInterval":"PT1S"},"timeout":"P10D","jeopardyAfter":"P7D","ponr":false},
 {"id":"secure-sites","kind":"fanOut","repeats":["secure-site","unsecure-site"],"dependsOn":["activated"],
  "retryPolicy":{"maxAttempts":1,"initialInterval":"PT1S","backoffCoefficient":1,"maxInterval":"PT1S"},"timeout":"P10D","ponr":false},
 {"id":"secure-site","kind":"callSystem","system":"cosmos","operation":"enableSecurity","completionMode":"callback","dependsOn":[],
  "retryPolicy":{"maxAttempts":3,"initialInterval":"PT10S","backoffCoefficient":2,"maxInterval":"PT2M"},"timeout":"P3D","jeopardyAfter":"P2D","ponr":false},
 {"id":"unsecure-site","kind":"compensation","compensates":"secure-site","system":"cosmos","operation":"disableSecurity","dependsOn":["secure-site"],
  "retryPolicy":{"maxAttempts":3,"initialInterval":"PT10S","backoffCoefficient":2,"maxInterval":"PT2M"},"timeout":"P1D","ponr":false},
 {"id":"go-live","kind":"callSystem","system":"oso","operation":"activateService","completionMode":"callback","dependsOn":["secure-sites"],
  "retryPolicy":{"maxAttempts":2,"initialInterval":"PT30S","backoffCoefficient":2,"maxInterval":"PT5M"},"timeout":"P5D","jeopardyAfter":"P4D","ponr":true},
 {"id":"notify","kind":"manualTask","assigneeRole":"orderOperations","taskType":"notifyCustomer","dependsOn":["go-live"],
  "retryPolicy":{"maxAttempts":1,"initialInterval":"PT1S","backoffCoefficient":1,"maxInterval":"PT1S"},"timeout":"P3D","ponr":false}]}
```

  Dry run with sites `A,B,C` yields 12 items: `design`, `cancel-design`(compensate), `activated`, `secure-site@A/B/C`
  (each `dependsOn:["activated"]`), `unsecure-site@A/B/C`(compensate, `compensates:"secure-site@x"`), join `secure-sites`
  (`dependsOn` the three `secure-site@*`), `go-live` (PONR, `dependsOn:["secure-sites"]`), `notify`. `go-live` is PONR and
  has no compensation; none of the compensated steps has a PONR ancestor (valid).

### MCP and agents

None in this change (proposal out of scope). Pre-shaping for the future `catalog-design` agent via AgentCore Gateway
(tool names = `operationId`, descriptions = the OpenAPI operation `description`): read tools `listServiceSpecification`,
`getServiceSpecification`, `listDecompositionRule`, `getDecompositionRule`, `evaluateDecomposition`,
`listFulfillmentPattern`, `getFulfillmentPattern`, **`dryRunFulfillmentPattern`** (writes only a hash record; still
`manageServiceCatalog`); mutation tools gated by `manageServiceCatalog` with human confirmation. Model profile
suggestion for that future agent: `reasoning`. Guardrails/evals deferred to its change. Contract hygiene for MCP:
operation descriptions are self-contained, no spec-internal jargon beyond the named error reasons.

### UI

None delivered (Studio designer is a later change). The contract exposes everything the future screens need:
paged lists with totals, `fields=`, `dryRunValidated`, `errors[]` with `stepId` for inline graph markers, the plan
preview for the dry-run panel, and the three events for AppSync-driven live refresh.

### Security and IAM

- **Cedar** (additive `CfnPolicy` constructs in the existing store, `name/`-prefixed, `GalaxyIdentity::Action`
  namespace; `admin` already covered by `adminFullAccess`):
  - `name/serviceDesignerManageServiceCatalog`: `permit(principal, action == GalaxyIdentity::Action::"manageServiceCatalog", resource) when { principal is User && principal.roles.contains("serviceDesigner") };`
  - `name/serviceCatalogPublishBinding`: `permit(principal == Client::"<service-catalog m2m client id>", action == GalaxyIdentity::Action::"publishEvent", resource) when { context.sourceComponent == "service-catalog" };`
  - Build-stage verification (TM-02/m-0015 lesson): at deploy smoke the client publishing as `urn:galaxy:service-catalog`
    is accepted and as any other source is `403`; a `catalogManager`-only user gets `403` on every mutation.
  - The VP action must be registered in the policy-store schema if the store is schema-validated
    (`GalaxyIdentity::Action::"manageServiceCatalog"`; check done by the builder the same way as `manageProductSpecification`).
- **Role seed:** `serviceDesigner` Cognito group (declarative in the stack) and the idempotent role row in the
  identity role table (same seed custom-resource pattern as `catalogManager`). User-facing text: "service designer".
- **Lambda IAM (least privilege):** `dsql:DbConnect`, `dsql:DbConnectAdmin` on the cluster ARN;
  `verifiedpermissions:IsAuthorized` on the policy store ARN; DynamoDB `GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem`
  on `galaxy-idempotency` (all five verbs — m-0015); `secretsmanager:GetSecretValue` on
  `galaxy/dev/service-catalog/m2m-client-secret*` only; CloudWatch Logs/X-Ray via the shared construct. **No** SQS, EventBridge
  `PutEvents` (publishing goes through the hub boundary), SSM-write or wildcard grants. The migration/seed custom-resource
  functions get DSQL admin connect only.
- **Secrets:** only the M2M client secret (created by `ComponentIdentities` registry entry `{component:'service-catalog',
  clientName:'galaxy-dev-service-catalog-m2m', secretName:'galaxy/dev/service-catalog/m2m-client-secret'}`). The user token
  forwarded to product-catalog is held in memory for the request, excluded from logs by the redaction filter, and
  forwarded only to `GALAXY_PRODUCT_CATALOG_URL`.
- **Token never logged (TM-SC-3 test):** unit tests assert that the `Authorization` header value (and the M2M secret) appears in
  no log record, exception message/`__cause__` string, TMF error body or outbox payload — including client failure paths (timeout, 5xx,
  3xx, malformed body) — using a sentinel token and `caplog`.
- **Infra hygiene (TM-SC-5, devops at build):** register `GalaxyIdentity::Action::"manageServiceCatalog"` in `buildCedarSchema()`
  (identity-stack) alongside `manageProductSpecification`; policy-store validation is OFF so it is not functional, but the reference
  schema must match. Listed with the `ComponentIdentities`/`EventHub` additive infra changes.
- **Callback authentication:** not applicable (no callback endpoints).
- **Input hardening:** `extra="forbid"` models, size limits (256 KB body for patterns; API Gateway payload limit), parameterized SQL,
  id parameters parsed as UUID (non-UUID → 404), `product_spec_id` UUID-only, no regex with catastrophic backtracking
  (anchored, bounded), pattern content treated as data (never `eval`ed, never rendered unescaped).

### Configuration

| Name | Where | Value |
|---|---|---|
| `GALAXY_DSQL_HOST`, `GALAXY_DSQL_REGION`, `GALAXY_DSQL_USER` | Lambda env | from Foundation (as product-catalog) |
| `GALAXY_VP_POLICY_STORE_ID` | env | identity stack |
| `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` | env | `<web client>,<service-catalog m2m client>` |
| `IDEMPOTENCY_TABLE_NAME` | env | `galaxy-idempotency` |
| `GALAXY_HUB_PUBLISH_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT` | env | as product-catalog (ADR-0003/4) |
| `GALAXY_PRODUCT_CATALOG_URL` | env | ProductCatalog stack output (API base incl. `/tmf-api/productCatalogManagement/v5`) |
| `GALAXY_KNOWN_SYSTEMS` | env | `cosmos,oso,nrm,cpq` |
| `GALAXY_PRODUCT_CATALOG_TIMEOUT_SECONDS` | env | `3` (connect fixed 1) |
| Limits (`MAX_STEPS=200`, `MAX_PATTERN_BYTES=262144`, `MAX_EXPANDED_ITEMS=500`, `MAX_SITES=100`) | code constants (contract-stated) | not configurable at runtime |
| `GALAXY_POLICY_FORCE_FAIL` | **never set in deployed env** | test-only |

Additive infra: `ComponentIdentities` registry gains the `service-catalog` entry (client id then joins the hub's
`GALAXY_AUTH_AUDIENCE` automatically); `EventHub` `GALAXY_OUTBOX_TABLES` becomes
`demo_outbox,product_catalog_outbox,service_catalog_outbox`; `Galaxy-dev-ServiceCatalog` new stack (API
`galaxy-dev-service-catalog`, router Lambda, migration + seed custom resources, Cedar policies, group). SSM parameters:
none new. Feature flags: none. API Gateway stage throttle as the shared `GalaxyHttpApi` default.

### Error model

TMF `Error` `{code, reason, message, status, @type?, errors?}`; `code` mirrors the HTTP status string. Built by
`galaxy_common` error mapping; unexpected exceptions → `500 InternalServerError` with a generic message.

| HTTP | `reason` | When |
|---|---|---|
| 400 | `InvalidInput` | malformed JSON/params, unknown/immutable key in body or merge-patch, `null`, nested/unknown `fields`, empty `offset=`/`limit=`, supplied `lifecycleStatus` on create, bad characteristic definition |
| 400 | `MissingIdempotencyKey` | creation without the header |
| 400 | `InvalidPattern` (+`errors[]`) | DSL validator (codes in the phase table) |
| 400 | `InvalidSample` | dry-run sample invalid (empty sites with fan-out, duplicate/oversize sites, >500 items) |
| 400 | `InvalidCondition` / `InvalidMapping` | predicate or mapping not valid against declared characteristics; message names the characteristic |
| 400 | `UnknownReference` | product spec version (product-catalog 404), service spec, pattern or `copyFrom` not found — names the id |
| 400 | `ReferenceNotActive` | rule target not `active` / product spec version not `test`/`active` at activation — names id and state |
| 400 | `RoleMismatch` | target role ≠ spec role or ≠ product link role |
| 400 | `InvalidPatternReference` | attach: not `published`, or belongs to another spec (names both) |
| 401 | `MissingToken`/`InvalidToken`/`ExpiredToken`/`InvalidTokenType`/`InvalidAudience` | platform auth |
| 403 | `Forbidden` | Cedar deny (audited) |
| 404 | `NotFound` | unknown or non-UUID id |
| 409 | `StateConflict` | invalid transition, active/published immutability, referenced retire/delete (names referrer), attach to non-active spec, create pattern on retired spec |
| 409 | `DryRunRequired` | publish without a dry run of the current content hash |
| 409 | `AlreadyProcessed` | supplied `version` already exists in the family |
| 500 | `InternalServerError` | contained |
| 503 | `PolicyServiceUnavailable` | VP error/timeout (fail closed; reads unaffected) |
| 503 | `UpstreamUnavailable` | product-catalog 5xx/timeout/transport/401/403/3xx/malformed |
| 503 | `ServiceUnavailable` | OCC retries exhausted / DSQL unavailable |
| 503 | `CommandInProgress` | concurrent duplicate idempotent command |

Downstream mapping summary: product-catalog `404`→`400 UnknownReference`; its `5xx`/timeout→`503 UpstreamUnavailable`;
VP failure→`503 PolicyServiceUnavailable`; DSQL `40001` after retries→`503 ServiceUnavailable`; unique-violation on
`(family_key, version_number)` with an explicit version→`409 AlreadyProcessed`; hub publish failure→absorbed.
Validation always precedes mutation, and a committed mutation always returns 2xx.

### Test design hooks

- **Product-catalog double:** an in-process `ProductCatalogClient` fake with scripted specs (id, state, characteristics,
  links) and fault modes (`404`, `500`, timeout, `401`), plus an HTTP-level fake server for the client's own tests
  (redirect refused, oversize body, slow response).
- **DSQL fake with conflict injection** (`40001` on same-key write overlap + named interleave points) for CT-1…CT-7;
  OCC-exhaustion switch for CT-6.
- **Policy fake:** allow/deny/error per action and principal roles (`serviceDesigner`, `catalogManager`-only,
  `customerProjectManager`, `admin`); `GALAXY_POLICY_FORCE_FAIL` for the 503 path.
- **Outbox/publisher spies:** assert outbox row counts per scenario (0 for rejects, create, dry run, attach; 1 per spec
  transition; 1–2 per rule activation; 1 per pattern transition), `correlationid` echo, no `orderid`, same-transaction
  write (rollback leaves no row); publish-failure absorbed + sweeper recovery.
- **Idempotency:** replay with same key (same body/status/id), different keys (two resources), different principals same key
  (independent), concurrent replay (CT-7).
- **DSL library tests (pure, no AWS):** one fixture per validation code and per phase ordering (a document violating
  phases 2, 3 and 5 returns only phase 2); canonical-hash determinism; expander golden files (the demo pattern with 1 and
  3 sites, PONR/timer preview fields, no-sites rejection); evaluator golden table (eq/in/between incl. absent
  characteristic, boundaries inclusive, per-site order, no-match, no-active-rule, mapping with absent source);
  Hypothesis property: `evaluate` twice == identical, and shuffling `steps[]`/keys never changes the hash.
- **Seed data:** the seed CFS/RFS/pattern above (deterministic ids), plus builders for specs in every state and
  patterns in every state with/without a matching dry-run record, rules with predecessor/successor versions.
- **Contract tests:** Schemathesis against the OpenAPI with a seeded token and fake backends (`fields=` allow-lists, paging
  headers, 4xx shapes); AsyncAPI payload validation of every published envelope against the message schema (and the
  `event-hub.yaml` envelope).
- **Dev smoke / demo:** `serviceDesigner` user creates CFS+RFS, pattern, dry run (3 sites), publish, activate, attach, rule
  activate (needs an active product spec from product-catalog); a `catalogManager`-only user is `403`; a hub listener
  registered with `component=service-catalog` receives each event (not `eventType`, board m-0082).
