# Design

> `## High-level design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is left as a placeholder
> here.

## Context

See `proposal.md` — Why for motivation. The state that shapes this design:

- **product-ordering is delivered** (change `add-product-ordering`): TMF622
  intake over sync REST and an async SQS channel sharing one idempotent
  handler, catalog validation against the published product-catalog version,
  the TMF622 state machine, cancellation, revisions, item relationships, and
  outbox events (`ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`,
  the two cancel events). Every submission is accepted on the **transactional
  path** regardless of complexity; nothing enforces that a complex order
  originates from an agreement.
- **integration-hub is delivered** (change `add-integration-hub`): a system
  registry (TMF630-style, versioned, audited), generic connector transports
  (`rest-sync`, `rest-callback`, `rest-poll`, `queue`), JSONata mappings, an
  SSRF guard, rate limiting, callback correlation, and a `POST /invoke` seam
  that components call with their own M2M identity (a `hub_caller` row).
  `billing-bridge` and `inventory-sync` already consume this seam.
- **The delivered invoke seam uses the operation path verbatim**
  (`target_url = baseUrl + operation.path`); only the **poll** status path
  substitutes `{id}` (`poll.py`). `InvokeRequest` carries
  `{systemId, operation, payload, idempotencyKey, correlationId, callbackId?}`
  (ADR-0016) — there is **no path-parameter mechanism on invoke**. This is the
  one delivered behaviour this change must extend (see D5 / ADR-0018).
- **product-catalog is delivered** and is the validation source for order
  items (ADR-0009: product-ordering reads it synchronously with its own M2M
  identity). **Archetypes and modifiers do not exist yet** (roadmap change 1,
  `add-archetype-registry`), so complexity signals must be expressed over data
  that exists today.
- **TMF622 v5 has no native agreement field** on ProductOrder; the agreement
  reference is a declared extension (board decision D3).
- **Constraints:** AGENTS.md §2 (architecture), §5 (stack), §7 (AWS: us-east-2,
  no VPC/NAT, Free plan, no cross-Region). Simulators are demonstration
  mechanisms, not requirements (roadmap §0).

## Goals / Non-Goals

**Goals:**

- Configurable, complexity-first **intake routing rules** (product-ops managed,
  a shipped default rule set, effective without redeployment) that decide the
  intake path of a submitted TMF622 order.
- **Rejection of mis-routed transactional orders** with a TMF-shaped 400 naming
  the rule that fired, over sync, async and revision entries, with idempotent
  re-submission returning the original rejection.
- The **agreement path at the intake boundary**: a TMF651 Agreement read from a
  registered agreement system, verification (exists / active / customer-is-party),
  and **contracted-value validation** of ordered quantities, characteristics and
  dates, with results recorded on the accepted order.
- A **TMF651 agreement surface on the CPQ simulator** as the demonstration
  mechanism, repointable to a live agreement system with no deploy.

**Non-Goals (design-level boundaries; see proposal for the full list):**

- Project creation, scope decomposition into site records, and release of sites
  as child TMF622 orders (roadmap changes 4–5). This change records the
  agreement reference and validation results **at the intake boundary only**.
- Reading fulfilled values from inventory (TMF637) — roadmap change 11.
- Agreement management (creation/amendment/termination) — the external agreement
  system owns it; the platform only reads.
- Warning-only validation severity and tolerance bands; pricing/quoting (TMF648).
- New agents, new UI screens, new event types, and a new connector transport.
- A Studio screen for rule configuration (the rule APIs are the surface this
  change; the screen is a later change).

## Decisions

**D1 — The agreement path is specced at the intake boundary only.** TMF651 read,
verification, contracted-value validation, and recording of the agreement
reference + validation results on the order. OM-INT-02's full shape (project,
scope decomposition, child-order release) is deferred to roadmap changes 4–5.
(Consistent with board decision D1.) *Alternative rejected:* building the full
shape here — it collides with the unreleased hierarchy restructure and exceeds
factory size.

**D2 — A mis-routed transactional order is rejected with a TMF-shaped 400 and no
order is created.** Consistent with the delivered catalog-validation behaviour
(OM-ORD-02): an order that is never accepted should not exist. Sender-side
observability comes from the 400 body and the CPQ simulator's submission record.
(Consistent with board decision D2.) *Alternative rejected:* creating the order
in a `rejected` state.

**D3 — The agreement reference is a declared extension `agreementReference` on
ProductOrder**, shape `{ id, href }` (the TMF651 Agreement id and href), declared
via the TMF extensibility framework (`@schemaLocation` / `@type` on the
resource). Field name decided here (board D3 left it to design). It is carried
on the order, retrievable with it, and flows into `ProductOrderCreateEvent`
(whose payload is the ProductOrder resource). *Alternative rejected:* a separate
`relatedEntity`/`relatedParty` reuse — an agreement is neither a party nor a
generic related entity, and a named extension is self-describing.

**D4 — Routing-rule conditions are restricted typed predicates evaluated over the
submitted order, by one shared pure library — no catalog read at routing time.**
This extends the ADR-0007 pattern (decomposition-rule conditions) to a new rule
type. Complexity signals (custom product, custom SOW, build-required dedicated
connectivity, staggered/customer-driven site dates) are expressed as
**catalog-declared characteristics that CPQ submits as item characteristics**
until archetypes/modifiers (roadmap change 1) land, at which point the condition
vocabulary gains archetype+modifier references. → **ADR-0019**.

**D5 — The agreement system is a registered integration-hub system, and the
agreement read goes through the hub's `/invoke` seam (`rest-sync`, completion
`sync`). Because the delivered invoke seam cannot express `GET /agreement/{id}`
(the operation path is used verbatim), this change extends the hub's invoke seam
with path-parameter substitution — an additive, backward-compatible change that
does not alter the ADR-0016 `InvokeRequest` wire shape (path params resolve from
the payload).** → **ADR-0018**.

> **✔ Resolved (hld-1):** the integration-hub spec delta was added — `specs/integration-hub/spec.md` ADDED "Invoke path-parameter substitution makes read-by-id operations expressible" (6 scenarios: substitution, URL-encoding, backward compatibility, save-time 400, non-retryable missing-payload failure, no host redirect with the SSRF guard on the substituted URL) and MODIFIED the registry-entry requirement adopting `SystemKind: agreement`. The proposal now lists integration-hub under Modified Capabilities and cites ADR-0018. The delivered invoke seam cannot express a read-by-id on its own (see ADR-0018 alternatives), so this additive delta is the resolution.

**D6 — No new event types.** Accepted agreement-path orders emit the existing
`ProductOrderCreateEvent` / `ProductOrderStateChangeEvent`; the agreement
reference and validation results ride on the ProductOrder resource that is the
event payload. Rejected orders emit no event. The AsyncAPI contract needs no new
channel (the payload schema is the OpenAPI ProductOrder schema).

**D7 — Routing-rule and validation-rule configuration are new TMF630-style
resources owned by product-ordering**, managed by the `catalog-manager` role
(board D4: "product ops" maps to catalog-manager). This adds one Cedar action
(e.g. `manageIntakeRules`) to product-ordering's authorization surface, distinct
from the order-intake action (`manageProductOrder`). *Alternative rejected:*
hosting the rules under product-catalog — the rules govern product-ordering's
intake behaviour and product-ordering evaluates them; product-catalog has no
reason to know them.

**D8 — The shipped default rule set is seeded as DSQL data** (idempotent seed via
a CDK custom resource / migration, the service-catalog `ContentSeed` pattern),
not hard-coded. The default site-count rule carries a configurable threshold
defaulting to 10. Seeded rules are identifiable and can be disabled/reordered by
product ops.

**D9 — Multi-rule evaluation is first-match-wins over the rule's stored order.**
Rules are evaluated in order; the **first** enabled rule whose condition matches
determines the required path. With the default all-agreement rule set this
implements the baseline's "any complexity signal → agreement path", and it lets
product ops introduce a higher-precedence override (e.g. a transactional rule)
by reordering. The rejection names the rule that fired. *(Confirmed — board
m-1309; recorded as the ADDED requirement "Routing rules are evaluated
first-match-wins over the stored rule order" in the product-ordering spec delta.)*

## Risks / Trade-offs

- **[Scope: the hub delta — resolved]** The proposal's capability list originally
  omitted integration-hub, but D5/ADR-0018 requires an additive hub change. →
  Resolved: the analyst added `specs/integration-hub/spec.md` (invoke path-param
  substitution + `SystemKind: agreement`) and amended the proposal. The change is
  small, additive and backward-compatible, and does not touch the ADR-0016 seam
  wire shape.
- **[Multi-rule semantics ambiguity]** "reordered" (spec) vs "any of → agreement"
  (baseline) admit two readings. → D9 chooses first-match-wins and flags it; the
  LLD pins the exact evaluation and the analyst confirms.
- **[Interim complexity signals]** Expressing custom/SOW/build-required/staggered
  via catalog-declared characteristics is a stopgap until archetypes (change 1).
  → ADR-0019 records it; the condition vocabulary is versioned
  (`conditionVersion`) so change 1 can extend it without a migration of stored
  rules.
- **[Agreement read adds an intake hop]** The agreement-path read goes
  product-ordering → hub → agreement system (two network hops). → Bounded by the
  hub's read timeout and the registry's timeout policy; a failure fails intake
  cleanly with 503 (spec-intended) and stores nothing; the idempotency key is not
  consumed on failure, so a retry creates exactly one order.
- **[Routing evaluated before catalog validation]** A mis-routed order is
  rejected without a catalog read (fast, no catalog dependency), so a
  mis-routed **and** catalog-invalid order reports the routing error. → The
  precedence order is an LLD detail; both are TMF 400.
- **[Seeded default rules vs product-ops edits]** A re-seed must not clobber
  product-ops edits. → Idempotent seeding keyed on a stable default-rule id;
  edits to seeded rules are allowed and not overwritten on re-deploy.

## Migration Plan

1. **Contracts first:** extend `contracts/openapi/product-ordering.yaml`
   (routing-rule + validation-rule resources, `agreementReference` and validation
   results on ProductOrder) and `contracts/openapi/integration-hub.yaml`
   (invoke path-params, optional `SystemKind` `agreement`); extend
   `contracts/openapi/simulators/cpq.yaml` (TMF651 agreement surface + agreement
   seeding/control). Lint clean with Redocly.
2. **integration-hub (additive):** implement invoke path-parameter substitution +
   save-time validation; backward-compatible (no path-params ⇒ today's
   behaviour). Deploy before product-ordering.
3. **product-ordering:** routing-rule + validation-rule resources and APIs;
   routing evaluation in the shared intake handler (before acceptance); agreement
   read via the hub seam; contracted-value validation; record agreement reference
   + results; seed the default rule set. Add the `hub_caller` row for
   product-ordering and the `manageIntakeRules` Cedar action/policy.
4. **CPQ simulator:** TMF651 agreement surface (read-by-id + paginated
   collection), agreement seeding/state control (admin-protected), agreement-
   reference order templates, rejection recording.
5. **Registry:** seed the agreement-system registry entry (a
   `scripts/register-agreement-simulator.py`, the NRM/inventory precedent)
   pointing at the CPQ simulator's agreement surface; repointable to a live URL
   with no deploy.
6. **Rollback:** the hub change is additive (revert the deploy); product-ordering
   routing/agreement logic is behind the rule set (disabling all rules restores
   accept-all); the simulator agreement surface is inert until a registry entry
   points at it. `cdk destroy` removes everything.

## Open Questions

1. **[resolved — hld-1]** ~~Integration-hub scope~~ — resolved: the analyst added
   the integration-hub spec delta (invoke path-parameter substitution +
   `SystemKind: agreement`) per D5/ADR-0018; see `specs/integration-hub/spec.md`
   and the amended proposal.
2. **[resolved — hld-2]** ~~Multi-rule semantics~~ — resolved: first-match-wins
   over the stored rule order (D9) is confirmed; the alternative reading is
   rejected. Recorded as an ADDED product-ordering requirement (board m-1309).
3. **[resolved — lld]** ~~Exact condition vocabulary and field names~~ —
   resolved in `## Detailed design` › Domain model — routing evaluation:
   fields `productSpecification.id`, `itemCharacteristic.<name>`, `siteCount`,
   `requestedStartDate`, `requestedCompletionDate`; operators `eq`, `in`,
   `between`, `gt`, `gte`, `lt`, `lte`; `condition_version` `1.0`.
4. **[resolved — lld]** ~~Exact TMF651 Agreement schema~~ — resolved in
   `## Detailed design` › Contracts + LLD decision D10: derived from the
   published TMF651 v4.0.0 with declared Galaxy extensions for the contracted
   values; `status` enum `{draft, active, suspended, terminated, expired}`
   (the spec's "state"); engaged parties (`engagedParty`), agreement period
   (`agreementPeriod`), agreement items with contracted values
   (`productSpecification`, `quantity`, `productCharacteristic`, `price`).
   Flagged to product-analyst (the v5.0.0 OAS is portal-only).
5. **[resolved — lld]** ~~Validation-results representation~~ — resolved in
   `## Detailed design` › Contracts: a **declared-extension field**
   `contractedValueValidation` on the ProductOrder (`ContractedValueValidationResults`
   — `{validatedAt, agreementId, checks[]}`), not a related resource; only
   passing checks are recorded (a violation rejects the order).

## High-level design

### Component view

New elements are marked **[new]**; additive changes to delivered components are
marked **[additive]**. External systems (simulated) appear where a seam exists.

```mermaid
flowchart TD
    subgraph Callers ["Callers"]
        CPQ["🧾 CPQ simulator<br/>[additive: TMF651 agreement surface<br/>+ agreement-reference templates]<br/>M2M client, sync REST + async SQS"]
    end

    subgraph PO ["☁️ Galaxy-dev-ProductOrdering — [additive]"]
        OAPI["🌐 product-ordering API Gateway"]
        OFN["🧩 router Lambda<br/>+ routing evaluation<br/>+ agreement read + validation"]
        OCFN["📥 consumer Lambda<br/>(same idempotent handler)"]
        OQ[["📥 SQS order-intake queue + DLQ"]]
        ODB[("🗄️ product_order (+agreementReference,<br/>validation results)<br/>intake_routing_rule [new]<br/>contracted_value_rule [new]<br/>product_ordering_outbox — DSQL")]
    end

    subgraph Hub ["☁️ Galaxy-dev-IntegrationHub — [additive]"]
        HINV["🔌 hub /invoke seam<br/>[additive: path-param substitution]"]
        HREG[("🗄️ system registry<br/>+ agreement-system entry [new]")]
        HCALLER[("🗄️ hub_caller<br/>+ product-ordering row [new]")]
    end

    subgraph Ext ["External (simulated / repointable)"]
        AGR["📜 Agreement system<br/>TMF651 read surface<br/>(CPQ simulator stands in;<br/>repointable to live, no deploy)"]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        PC["📚 product-catalog API<br/>(validation reads)"]
        COG["🔑 Cognito"]
        VP["🛡️ Verified Permissions<br/>[additive: manageIntakeRules]"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency DynamoDB")]
        SEC["🔒 Secrets Manager<br/>(registry + M2M secrets)"]
        HUBPUB["🔌 event-hub publish boundary"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        CI["🪪 ComponentIdentities<br/>[additive: product-ordering hub_caller]"]
    end

    CPQ -->|HTTPS + Bearer M2M JWT| OAPI
    CPQ -->|SendMessage| OQ
    OAPI -->|proxy| OFN
    OQ -->|ESM| OCFN
    OFN -->|one idempotent handler| OCFN
    OFN -->|JWT verify| COG
    OFN -->|IsAuthorized manageProductOrder /<br/>manageIntakeRules| VP
    OFN -->|GET active versions + constraints| PC
    OFN -->|POST /invoke — agreement read,<br/>path-param id| HINV
    HINV -->|registry lookup + SSRF + rate limit| HREG
    HINV -->|hub_caller gate| HCALLER
    HINV -->|GET /agreement/:id via SSRF guard| AGR
    OFN -->|SQL via IAM auth token| FDB
    ODB --- FDB
    OFN -->|idempotency Get/Put| IDEM
    OFN -->|token exchange, secret read| SEC
    OFN -->|POST /publish after commit| HUBPUB
    HUBPUB -->|PutEvents| BUS
    CI -.->|deploys: product-ordering hub_caller row| HCALLER
    CI -.->|deploys: M2M client + secret| SEC

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef additive fill:#e3f2fd,stroke:#1565c0,color:#0d2b45
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    class ODB new
    class CPQ,OFN,HINV,VP,CI additive
    class OAPI,OCFN,OQ,PC,COG,FDB,IDEM,SEC,HUBPUB,BUS,HREG,HCALLER existing
    class AGR external
```

**Deployment view.** Additive changes to three existing stacks plus one new
registry entry; deploy order:

```text
IntegrationHub (path-params) → ComponentIdentities (hub_caller) → ProductOrdering
```

- **`Galaxy-dev-IntegrationHub`** [additive] — invoke path-parameter substitution
  + save-time validation; optional `SystemKind` `agreement`.
- **`Galaxy-dev-ComponentIdentities`** [additive] — a product-ordering `hub_caller`
  row (M2M client id, http mode — the agreement read is synchronous, no callback).
- **`Galaxy-dev-ProductOrdering`** [additive] — routing/validation rule tables +
  APIs, routing/agreement/validation logic, `manageIntakeRules` Cedar policy,
  default-rule seed, `GALAXY_HUB_URL` + agreement-system id config.
- **CPQ simulator** [additive] — agreement surface + seeding/control + templates.
- **Registry entry** [new] — the agreement system, seeded by
  `scripts/register-agreement-simulator.py`, pointing at the CPQ simulator's
  agreement surface (repointable to live).

Everything is `us-east-2`, profile `aws-toolkit`, tagged `project=galaxy`,
`env=dev`, `component=<stack>`, `cdk-nag` clean, via the shared
`GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-ordering` **[additive]** | Intake routing evaluation; mis-routed rejection; agreement-path TMF651 read + verification; contracted-value validation; record agreement reference + results; routing/validation rule configuration APIs; default-rule seed | TMF622 v5 ProductOrderingManagement — `productOrder` (+ `agreementReference` extension), `cancelProductOrder`; **new** TMF630-style `intakeRoutingRule` + `contractedValueValidationRule` (base path `/tmf-api/productOrderingManagement/v5`) | `product-ordering` |
| `integration-hub` **[additive]** | Invoke path-parameter substitution so a read-by-id operation is expressible; registry entry for the agreement system; `hub_caller` gate for product-ordering | TMF652/TMF640 southbound (unchanged); registry `integrationSystem` (+ optional `SystemKind` `agreement`) | `integration-hub` |
| `product-catalog` (delivered) | Validation source (active versions + typed characteristic constraints) — unchanged | TMF620 v5 (read API) | `product-catalog` |
| `event-hub` (delivered) | Publish boundary + outbox sweeper — unchanged | TMF688 v4 | `event-hub` |
| `identity-access` (delivered) | JWT authN; Cedar authZ (+ new `manageIntakeRules` action) | TMF672-shaped | `identity-access` |
| `simulators/cpq` **[additive]** | Stands in for the agreement system: TMF651 Agreement read surface + seeding/state control; agreement-reference order templates; rejection recording | TMF651 v5 Agreement (read surface) as server; TMF622 as client | `simulators` |
| Agreement system (external) | Owns agreements (read-only for the platform); simulated by the CPQ simulator surface, repointable to live | TMF651 v5 Agreement (read) | — |

### Key flows

**Flow 1 — Sync path: an agreement-path order is accepted (routing → catalog →
agreement read → validation → accept).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant API as 🌐 product-ordering API
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant PC as 📚 product-catalog
    participant HUB as 🔌 integration-hub /invoke
    participant AGR as 📜 Agreement system
    participant DB as 🗄️ DSQL

    CPQ->>API: POST /productOrder + Bearer M2M JWT + Idempotency-Key<br/>(carries agreementReference {id, href})
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: verify JWT, resolve correlation id
    FN->>VP: IsAuthorized manageProductOrder (fail closed)
    FN->>FN: idempotency check (principal-scoped key)
    FN->>FN: ROUTING evaluation (submitted order, no I/O)<br/>→ required path = agreement (a rule matched)<br/>→ order carries agreementReference ⇒ proceed
    FN->>PC: GET each referenced version (own M2M token, cached)
    FN->>FN: catalog validation (versions active + characteristics)
    FN->>HUB: POST /invoke {systemId: agreement-system,<br/>operation: getAgreement, payload: {agreementId},<br/>idempotencyKey, correlationId}
    HUB->>HUB: hub_caller gate + SSRF guard + rate limit + path-param {id}
    HUB->>AGR: GET /tmf-api/agreementManagement/v5/agreement/{id}
    AGR-->>HUB: 200 Agreement (state, parties, period, items)
    HUB-->>FN: 200 {status: completed, data: Agreement}
    FN->>FN: VERIFY: exists + state active + customer is a party<br/>→ else 400 naming the reason, nothing stored
    FN->>FN: CONTRACTED-VALUE validation (ordered qty/chars/dates<br/>vs agreement items) → violations ⇒ 400 enumerating each
    FN->>DB: transaction: INSERT product_order (state acknowledged,<br/>agreementReference, validation results) + items<br/>+ product_spec_usage + OutboxWriter(ProductOrderCreateEvent)
    DB-->>FN: committed
    FN->>FN: HubPublisher.publish after commit (failure absorbed)
    FN-->>CPQ: 201 + Location + body (id, href, @type, state acknowledged,<br/>agreementReference, validation results)
```

**Flow 2 — Sync path: a mis-routed transactional order is rejected.**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant FN as 🧩 router Lambda
    participant DB as 🗄️ DSQL

    CPQ->>FN: POST /productOrder (12 sites, NO agreementReference)
    FN->>FN: authN/authZ + idempotency check
    FN->>FN: ROUTING evaluation: site-count rule fires<br/>(siteCount 12 > threshold 10) ⇒ required path = agreement<br/>but no agreementReference
    FN-->>CPQ: 400 TMF Error naming the site-count rule + reason<br/>NO order created, NO catalog/agreement read
    CPQ->>FN: re-submit with the same Idempotency-Key
    FN-->>CPQ: the ORIGINAL 400 rejection (idempotent), still no order
```

**Flow 3 — Async path: the same order over the queue channel.**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant Q as 📥 SQS order-intake queue (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant HUB as 🔌 integration-hub /invoke
    participant DB as 🗄️ DSQL

    CPQ->>Q: SendMessage: body = ProductOrder JSON,<br/>attributes = externalId, Idempotency-Key, X-Correlation-Id
    Q->>FN: ESM batch (same idempotent handler as flow 1/2)
    FN->>FN: routing evaluation → agreement path → agreement read via HUB
    FN->>HUB: POST /invoke (getAgreement, {agreementId})
    HUB-->>FN: completed + Agreement data
    FN->>FN: verify + contracted-value validation
    FN->>DB: accept transaction (order + items + usage + outbox)
    FN-->>Q: ack (permanent 400/404/409 → logged + acked,<br/>transient 503/OCC → raise → redelivery → DLQ after 5)
```

**Flow 4 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant FN as 🧩 router Lambda
    participant HUB as 🔌 integration-hub
    participant AGR as 📜 Agreement system
    participant DB as 🗄️ DSQL

    Note over CPQ,DB: A — agreement system unavailable → clean 503, retry creates one order
    CPQ->>FN: POST /productOrder (agreement path, key-1)
    FN->>HUB: POST /invoke (getAgreement)
    HUB->>AGR: GET /agreement/{id}
    AGR--xHUB: unreachable / timeout / 5xx
    HUB--xFN: 200 {status: failed, error: retryable}
    FN-->>CPQ: 503 TMF Error, NO order stored, key NOT consumed
    CPQ->>FN: POST /productOrder (key-1, agreement system healthy)
    FN->>DB: INSERT succeeds
    FN-->>CPQ: 201 — exactly one order exists

    Note over CPQ,DB: B — verification failures → 400, nothing stored
    FN->>HUB: getAgreement (unknown id)
    HUB-->>FN: completed / failed(404)
    FN-->>CPQ: 400 naming the unknown agreement
    FN->>HUB: getAgreement (state = suspended)
    HUB-->>FN: completed + Agreement(state suspended)
    FN-->>CPQ: 400 naming the agreement + its state
    FN->>HUB: getAgreement (customer not a party)
    HUB-->>FN: completed + Agreement(parties)
    FN-->>CPQ: 400 naming the reason

    Note over CPQ,DB: C — contracted-value violation → 400 enumerating each
    FN->>FN: ordered qty 8 > contracted qty 5 (item ps-1)
    FN-->>CPQ: 400 enumerating item, ordered 8, contracted 5, no order

    Note over CPQ,DB: D — revision crossing a routing threshold → 400, original unchanged
    CPQ->>FN: revision adding sites (3 → 12), no agreementReference
    FN->>FN: routing: site-count rule fires
    FN-->>CPQ: 400 naming the rule, original order unchanged
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.product-ordering.ProductOrderCreateEvent` | `product-ordering` (outbox → hub boundary) | Any hub-registered listener; future service-ordering | Announce each accepted order. **For agreement-path orders the payload (the ProductOrder resource) carries `agreementReference` + validation results** — no new event type (D6). |
| Produced | `galaxy.product-ordering.ProductOrderStateChangeEvent` | `product-ordering` | Any listener; future Studio/Portal projections | Announce each state change; agreement-path orders carry the reference in the resource. |
| Consumed | — | — | — | This change consumes no events. The agreement read is a synchronous REST call through the hub (D5), not an event. |

Envelope invariants are unchanged (ADR-0001; order-scoped, `subject` = order id,
`orderid`/`correlationid` extensions, `data.eventId` == envelope `id`). No new
AsyncAPI channel: the create/state-change payloads reference the OpenAPI
ProductOrder schema, which gains the `agreementReference` + validation-result
fields. **Rejected orders emit no event** (the rejection is observable in the 400
body and the CPQ simulator's submission record).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `product_order` (+ `agreement_reference` id/href, + contracted-value validation results) | `product-ordering` | agreement reference + results as typed columns / jsonb (jsonb not indexable — promote any filter/sort field); no new external system of truth |
| `intake_routing_rule` **[new]** | `product-ordering` | condition (jsonb predicate list), target path (`transactional`/`agreement`), enabled flag, order/priority, `conditionVersion`; text+CHECK enums (DSQL has no CREATE TYPE); async index on `enabled`/order |
| `contracted_value_validation_rule` **[new]** | `product-ordering` | ordered-value vs contracted-value comparison rule, enabled flag; same DSQL conventions |
| `product_order_item`, `product_order_revision`, `product_order_cancellation`, `product_ordering_outbox` | `product-ordering` | unchanged shapes |
| `product_spec_usage` | `product-catalog` (table) | writer unchanged (ADR-0009) |
| system registry + `hub_caller` | `integration-hub` | additive: agreement-system entry + product-ordering caller row |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys |
| Agreement (id, state, parties, period, items, contracted values) | **the external agreement system** | the platform only reads it (TMF651); the CPQ simulator surface is a stand-in, repointable to live |

**Read models / projections:** none in this change. Validation results are stored
on the order and served directly; the events above are the feed future
projections consume.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| CPQ simulator (delivered) | inbound | sync REST `POST /productOrder`, revision create; async SQS `SendMessage` | Cognito M2M client credentials | The live client; gains agreement-reference templates + rejection recording |
| product-catalog API | outbound | sync REST `GET /productSpecification/{id}` | product-ordering's own M2M token (ADR-0009) | Catalog validation reads — unchanged |
| **Agreement system** | outbound | **sync REST via the hub `/invoke` seam (`rest-sync`, completion `sync`), path-param `{id}`** | registry entry auth (api-key/oauth2/basic), secret in the hub-managed namespace | TMF651 read at intake; unreachable/timeout/5xx → hub `failed` (retryable) → intake 503, nothing stored |
| Event hub publish boundary | outbound | sync HTTP `POST /publish` after commit | M2M client credentials | Publishes the (unchanged) event types; failure absorbed by the sweeper |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | authN/authZ; new `manageIntakeRules` action |
| Downstream fulfillment / orchestration | — | — | — | None in this change (intake boundary only) |

### Agents and MCP

No new agents (proposal scope). The seam: product-ordering's OpenAPI contract is
the future MCP tool surface via AgentCore Gateway, and the `order-intake` agent
consumes those tools — the new rejection reasons (mis-routed order, agreement not
active, contracted-value violation) surface through the same TMF-shaped errors
its tools already return. The contract is kept strictly TMF-conformant (Galaxy
extensions clearly marked) so it doubles as the tool schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway (handler-side auth, the
  delivered pattern); (2) SQS queue → consumer Lambda (IAM-only channel — the
  queue is the async entry's authorization boundary); (3) Lambda → DSQL (IAM auth
  token, no VPC); (4) Lambda → product-catalog (M2M token); (5) **Lambda → hub
  `/invoke` (M2M token, `hub_caller` gate)**; (6) **hub → agreement system
  (SSRF-guarded, registry credentials)**; (7) Lambda → hub publish boundary;
  (8) Lambda → Cognito JWKS / Verified Permissions.
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE web client + the CPQ simulator's M2M client id.
- **AuthZ:** order commands require `manageProductOrder`; **rule configuration
  requires the new `manageIntakeRules` action, granted to `catalog-manager`**
  (board D4). Fail-closed Cedar; deny → 403 + audit, VP error → 503 + audit.
- **SSRF:** the agreement read goes through the hub's SSRF guard (https only,
  registered host, no private/link-local/metadata ranges, re-checked per DNS
  resolution). No caller-supplied URL is ever fetched by product-ordering.
- **Secrets:** the agreement-system credential lives only in Secrets Manager in
  the hub-managed namespace `galaxy/dev/integration-hub/registry/<systemId>/`;
  never in code, the repo, the database, logs, step results or event payloads.
  The product-ordering M2M secret follows the ComponentIdentities pattern.
- **Data classification:** order payloads + agreement data carry enterprise
  customer references and contracted commercial values — business-confidential,
  not natural-person PII. Logs stay redacted; agreement payloads are never
  logged in full (redacted summaries + hashes, the hub's pattern).
- **Input validation:** every payload (orders, rules, agreement reads, callback
  inputs) validated at the boundary (Pydantic v2); invalid → TMF 400 naming the
  field; SQL parameterized only. Routing/validation rule conditions are
  restricted typed predicates (no free-form expressions, no code) — ADR-0019.
- **Idempotency:** creation requires `Idempotency-Key` or the `externalId`
  natural key; a failed command (incl. a 503 agreement-read failure) does not
  consume its key, so a retry creates exactly one order.

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for create on the transactional path
  (unchanged: 1–3 catalog GETs cached + one Cedar call + one DSQL transaction).
  The **agreement path adds one hub hop + one agreement GET**; p95 ≤ 900 ms
  (hub read timeout + agreement read bounded by the registry timeout policy).
  p95 ≤ 300 ms for reads and rule-management commands. Async end-to-end ≤ 5 s p95.
- **Showcase volumes:** ≤ 1,000 orders, ≤ 10,000 items, ≤ 100 state-change
  events/day, a handful of routing/validation rules — trivial for every service
  used; no batching, partitioning or caching beyond the small catalog-read cache.
- **Availability:** no singletons and no always-on compute; Lambda, SQS and DSQL
  are multi-AZ. A hub or agreement-system outage fails **agreement-path** intake
  with 503 (spec-intended) while transactional intake, reads of existing orders,
  and rule management keep working; a Cedar outage fails commands closed (503).
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, SQS (within free
  tier at showcase volumes), DSQL ACU-seconds (shared cluster — two new small
  tables), DynamoDB on-demand (shared), Cognito, Verified Permissions, EventBridge
  (negligible). The agreement-system registry entry adds one Secrets Manager
  secret (~$0.40/month, ADR-0003 category). `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token; SQS and HTTPS targets need no VPC;
  the hub→agreement call is outbound HTTPS from Lambda. No VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** additive changes to IntegrationHub / ComponentIdentities
  / ProductOrdering plus the CPQ simulator, shared `GalaxyPythonFunction` /
  `GalaxyHttpApi` constructs, `cdk-nag` clean, tagged `project=galaxy`,
  `env=dev`, `component=<stack>`; deploy order IntegrationHub →
  ComponentIdentities → ProductOrdering.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS, Secrets Manager scoped to the
  product-ordering + registry secret paths, SQS on the intake queue + DLQ, hub
  URL egress); the `hub_caller` row is data, not an IAM user; no IAM users, no
  roles assigned to team members.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** exact TMF630 shapes for `intakeRoutingRule` and
   `contractedValueValidationRule` (paths, fields, `fields=` allow-lists,
   pagination); the `agreementReference` extension declaration on ProductOrder
   (`@schemaLocation`/`@type`) and the validation-results field; the hub
   contract's invoke `pathParams` operation field + optional `SystemKind`
   `agreement`; the CPQ simulator's TMF651 Agreement surface + seeding/control
   endpoints; AsyncAPI (no new channel — confirm the payload schema reference).
2. **Data model:** DDL for `intake_routing_rule` + `contracted_value_validation_rule`
   (DSQL rules: text+CHECK enums, async indexes, no CASCADE reliance), the
   `product_order` agreement-reference + validation-result columns, and the
   default-rule seed shape (stable ids, idempotent).
3. **Domain model:** the routing-rule condition vocabulary (fields, operator set
   incl. `gt`/`gte`/`lt`/`lte` for site-count and dates, `conditionVersion`), the
   first-match-wins evaluation (D9), the save-time validation (unknown field →
   400, invalid target path → 400), and the precedence of routing vs catalog vs
   agreement validation in the intake handler.
4. **Agreement client:** the hub `/invoke` call shape (systemId resolution,
   operation name, payload `{agreementId}`, idempotency/correlation), the
   verification logic (exists/active/customer-is-party) and the 400/503 mapping,
   and the contracted-value validation rules evaluation.
5. **Hub path-params (ADR-0018):** the substitution algorithm (resolve from
   payload, URL-encode), save-time validation, and the backward-compatibility
   tests.
6. **IAM/stack:** the product-ordering `hub_caller` seed, the `manageIntakeRules`
   Cedar policy, and the additive stack config keys (`GALAXY_HUB_URL`,
   agreement-system id).
7. **Tests:** the traceability plan from every spec scenario (routing create /
   no-redeploy / accepted-orders-keep-path / invalid-rule / duplicate /
   unauthorized / default-rule-set; mis-routed rejection sync+async+revision /
   idempotent rejection; agreement accept/unknown/non-active/not-a-party/503-retry;
   contracted-value reject/accept/rule-change/invalid-rule; simulator agreement
   surface scenarios) to an automated test.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups under "For detailed design" and is the buildable source for `tasks.md`.
Contract files are the source of truth for wire shapes; this section pins the
data model, evaluation logic, handler flow, IAM, error model and test hooks.)*

### LLD decisions

These extend the HLD's D1–D9. Each is recorded on the board as a `decision`
message so downstream agents can challenge it.

- **D10 — The TMF651 Agreement contract is derived from the published
  TMF651 v4.0.0** (the latest version in the official `tmforum-apis` mirror;
  the v5.0.0 OAS released 2024-09-06 is portal-only and not mirrored), with
  **declared Galaxy extensions** for the contracted values. The v4.0.0
  `AgreementItem` cannot express product-spec references, quantities,
  characteristics or pricing — which the agreement path validates — so the
  simulator's agreement surface extends it (`productSpecification`, `quantity`,
  `productCharacteristic`, `price`, declared via `@schemaLocation`). The base
  path is the v5-generation convention (`/tmf-api/agreementManagement/v5`,
  matching ADR-0018's operation path and the platform's v5 base paths). The
  spec's "state" is the TMF651 **`status`** field (the published schema names it
  `status`); Galaxy's convention enum is `{draft, active, suspended, terminated,
  expired}` and the platform requires `active`. *Risk:* if the v5.0.0 OAS (or a
  live system) names a field differently, the agreement client's field names are
  pinned in one place (`agreement.py`) — a one-line change. Flagged to
  product-analyst on the board.
- **D11 — Routing rejections are persisted in the idempotency layer;
  agreement-validation and contracted-value rejections are not.** A routing
  rejection is a deterministic function of the submitted payload + the rule set,
  and the spec requires a re-submission with the same key to "return the
  original result, including the rejection" — so the sync core **returns** the
  `400` as a normal response (Powertools `@idempotent` persists status + body +
  headers; a duplicate replays it). This is a deliberate, spec-driven, scoped
  exception to the delivered ICA-03 rule (exceptions propagate so 4xx/5xx are
  never persisted). Agreement-verification and contracted-value `400`s, and all
  `5xx`, **propagate** (raise `TmfApiError`) — the key is not consumed, so a
  retry re-evaluates (consistent with the spec's 503-retry-creates-one-order
  semantics: the agreement system's state may have changed). The async entry
  has no gateway; a routing rejection there is logged and acked (permanent), and
  redelivery re-evaluates deterministically.
- **D12 — `intake_path` is stored on the order and exposed** as the `intakePath`
  extension field. The spec treats "the order's path" as a property of the
  accepted order ("the accepted order's path and state are unchanged"); storing
  it makes that directly observable. Under D14 the path is `agreement` **iff**
  the order carries an `agreementReference`, else `transactional` — so the stored
  path and the presence of the reference always agree. Server-assigned at
  acceptance; never patched.
- **D13 — Agreement-read failure mapping.** `completed` → verify + validate.
  `failed` + `retryable` (target-timeout, target-5xx, target-429,
  connection-error, rate-limited) → `503 AgreementSystemUnavailable` (nothing
  stored, key not consumed). `failed` + non-retryable `target-4xx` → `400
  AgreementVerificationFailed` naming the agreement (the agreement system gave a
  definitive verdict on this read — covers the unknown-agreement 404 → the
  spec's 400 scenario). Any other non-retryable code (unknown-system,
  unknown-operation, ssrf-blocked, mapping-*) → `503 AgreementSystemUnavailable`
  (a registry/configuration fault — intake fails cleanly). *Edge case (recorded
  for the security reviewer):* a 401/403 from the agreement system (credential
  misconfiguration) surfaces as the `target-4xx` 400; the message names the
  agreement system's rejection, so the operator resolves it via the registry.
- **D14 — Carrying an `agreementReference` places the order on the agreement
  path (the reference is the trigger).** An order that carries an
  `agreementReference` undergoes the agreement read + contracted-value
  validation, **regardless of the fired rule's `targetPath`**. The routing
  rules' role is to reject mis-routed **reference-less** orders (the first
  matching rule requires agreement + no reference → `400 IntakeRoutingRejected`
  naming that rule); they do **not** suppress the agreement read for an order
  that carries a reference. A reference-less order that matches no agreement rule
  (or a transactional rule) is on the transactional path. *Corrected at the LLD
  follow-up (board m-1344): the original D14 read "the required path governs" —
  an order carrying a reference but matching no agreement rule was treated as
  transactional (no read). The agreement-path spec scenarios are triggered by
  carrying the reference (they state no rule match), and the proposal's demo
  story describes agreement-path orders as reference-carrying, so the reference
  is the trigger. The spec's agreement-path requirement was clarified to match;
  the accept module's agreement-read condition is `agreementReference is not
  None`, and `intake_path` is `agreement` iff a reference is carried.*
- **D15 — The agreement read surface is authenticated with an API key
  (`X-Api-Key`), following the NRM/inventory simulator precedent** — not the
  control API's admin JWT. The registry entry declares `api-key` auth with a
  secret in the hub-managed namespace; the CPQ simulator stack creates
  `galaxy/dev/cpq-simulator/api-key` and the registration script mirrors it into
  `galaxy/dev/integration-hub/registry/agreement-system/api-key`. The control
  surface (`/_sim/cpq/agreements*`) stays admin-JWT-protected.
- **D16 — Order-item ↔ agreement-item matching is by `productSpecification.id`.**
  For item-level contracted-value rules, each order item is matched to the
  agreement item whose `productSpecification.id` equals the order item's spec id
  (first match if duplicated). An order item with **no** matching agreement item
  is a violation ("agreement '<id>' has no contracted item for product
  specification '<spec>'") — an agreement-path order must be fully covered by the
  agreement's contracted items.

### Contracts

All four contract files are updated and lint clean with
`npx --yes @redocly/cli lint` (OpenAPI 3.1 / AsyncAPI 3.0, Redocly recommended
ruleset).

| File | Version | Change |
|---|---|---|
| `contracts/openapi/product-ordering.yaml` | 1.0.0 → **1.1.0** | Additive |
| `contracts/openapi/integration-hub.yaml` | 1.0.0 → **1.1.0** | Additive |
| `contracts/openapi/simulators/cpq.yaml` | 1.0.0 → **1.1.0** | Additive |
| `contracts/asyncapi/product-ordering.yaml` | 1.0.0 (unchanged) | Description note only |

**product-ordering (additive).** New TMF630-style resources under the same base
path `/tmf-api/productOrderingManagement/v5`:

- `GET|POST /intakeRoutingRule`, `GET|PATCH /intakeRoutingRule/{id}` — the
  intake routing rules (operationIds `listIntakeRoutingRule`,
  `createIntakeRoutingRule`, `getIntakeRoutingRule`, `updateIntakeRoutingRule`).
- `GET|POST /contractedValueValidationRule`,
  `GET|PATCH /contractedValueValidationRule/{id}` — the contracted-value
  validation rules (`listContractedValueValidationRule`,
  `createContractedValueValidationRule`,
  `getContractedValueValidationRule`,
  `updateContractedValueValidationRule`).
- `ProductOrder` gains three **declared extension** fields: `agreementReference`
  (`AgreementReference` — `{id, href, @type: AgreementRef}`), `intakePath`
  (`IntakePath` enum `transactional|agreement`), `contractedValueValidation`
  (`ContractedValueValidationResults` — `{validatedAt, agreementId, checks[]}`,
  each `ContractedValueCheck` `{ruleId, ruleName, itemId?, field,
  characteristicName?, orderedValue, contractedValue, outcome: "pass"}`).
- `ProductOrderCreate`'s closed allowlist gains `agreementReference`
  (`intakePath` / `contractedValueValidation` stay server-assigned — rejected on
  create). `ProductOrderUpdate`'s allowlist is unchanged (none of the three are
  patchable).
- `createProductOrder`'s description pins the **routing → catalog → agreement**
  precedence and the idempotent routing rejection; a new `agreementPath` request
  example and `createdAgreementPath` response example are added.
- `BadRequest` gains the new rejection cases + examples (reasons
  `IntakeRoutingRejected`, `AgreementVerificationFailed`,
  `ContractedValueViolation`, `InvalidInput` for rule save-time failures);
  `ServiceUnavailable` gains `AgreementSystemUnavailable`.
- New parameters `IntakeRuleFields`, `EnabledFilter`, `TargetPathFilter`,
  `IntakeRuleId`; new tag `intakeRules`.

*Versioning:* purely additive — no delivered operation, field or response
changes shape; existing clients are unaffected. The `fields=` allow-lists grow
with the new `ProductOrder` attributes (unknown attributes still `400`).

**integration-hub (additive, ADR-0018).**

- `SystemKind` enum gains `agreement` (and `KindFilter`); `IntegrationSystemOperation`
  gains the optional `pathParams` map (`{pathParamName: payloadFieldName}`,
  `additionalProperties: {type: string, minLength: 1}`) with the substitution +
  save-time-validation semantics in its description.
- `/invoke`'s description gains the path-parameter-substitution paragraph (the
  **wire shape is unchanged** — `InvokeRequest` is untouched, per ADR-0018).
- `ConnectorError.code`'s description gains `missing-path-param` (non-retryable).

*Versioning:* additive — operations without `pathParams` behave exactly as
before; the seam wire shape (ADR-0016) is unchanged.

**CPQ simulator (additive).**

- A second API surface at `/tmf-api/agreementManagement/v5` (path-level
  `servers`): `GET /agreement` (paginated collection, `listAgreement`) and
  `GET /agreement/{id}` (`getAgreement`) — the TMF651 read surface, secured with
  the new `agreementApiKey` scheme (`X-Api-Key`), **not** the control API's admin
  JWT. Unknown id → TMF `404`.
- Control surface (admin JWT, under `/_sim/cpq`): `POST /agreements`
  (`seedAgreement` — seed one agreement; duplicate id → `409`) and
  `PUT /agreements/{id}/state` (`setAgreementState` — change `status`; unknown id
  → `404`).
- `SimulatorConfig` / `SimulatorConfigUpdate` gain `agreementReads`
  (`AgreementReadConfig` — `{mode: ok|fail|timeout, latencyMs?}`): the
  agreement-read failure injection that drives the platform's clean-failure path.
- `SeedResult` / `ResetResult` gain `agreementsSeeded`; `/seed` and `/reset`
  (re)create the seeded agreements.
- The TMF622 `ProductOrder` subset gains `agreementReference` (so agreement-path
  and mis-routed templates can carry/omit it and recorded submissions validate).
- New TMF651 schemas: `Agreement`, `AgreementItem`, `AgreementPeriod`,
  `EngagedParty`, `AgreementPrice`, `AgreementTermOrCondition`,
  `AgreementCollection`, `AgreementStateChange`, `AgreementReference`,
  `AgreementReadConfig`; new parameters `AgreementId`, `AgreementFields`; new tag
  `agreementSurface`; new `Conflict` response.

**AsyncAPI (no new channel — D6 confirmed).** `ProductOrderCreateEvent` /
`ProductOrderStateChangeEvent` payloads reference the OpenAPI `ProductOrder`
schema (`ProductOrderCreateEventBody.productOrder` →
`../openapi/product-ordering.yaml#/components/schemas/ProductOrder`), so they
carry `agreementReference` / `intakePath` / `contractedValueValidation`
automatically. Only a description note was added. Rejected orders emit no event.

### Data model (Aurora DSQL)

All tables live in the shared DSQL cluster; product-ordering owns them
(`<component>_` prefix or per-component tables — the delivered product-ordering
tables are unprefixed, so the new tables follow that). DSQL rules respected:
UUID keys, `text` + `CHECK` enums (no `CREATE TYPE`), `jsonb` only for opaque
payloads (never filtered/sorted on), `CREATE INDEX ASYNC`, one DDL statement per
migration transaction, parameterized SQL only.

**New table `intake_routing_rule`** (migration `0013_intake_routing_rule.sql`):

```sql
CREATE TABLE intake_routing_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name               text NOT NULL,
  description        text,
  condition          jsonb NOT NULL,          -- list of RoutingPredicate (opaque; never filtered)
  target_path        text NOT NULL CHECK (target_path IN ('transactional','agreement')),
  enabled            boolean NOT NULL DEFAULT true,
  priority           integer NOT NULL,        -- stored evaluation order; lower first; ties by created_at
  condition_version  text NOT NULL DEFAULT '1.0',
  seeded             boolean NOT NULL DEFAULT false,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  created_by         text,
  updated_by         text
);
```

```sql
CREATE INDEX ASYNC idx_intake_routing_rule_enabled_priority
  ON intake_routing_rule (enabled, priority);
```

`enabled` + `priority` are typed (the evaluation query filters/sorts on them);
`condition` is `jsonb` (opaque predicate list). The async index backs the
per-submission read `WHERE enabled = true ORDER BY priority, created_at`.

**New table `contracted_value_validation_rule`** (migration
`0014_contracted_value_validation_rule.sql`):

```sql
CREATE TABLE contracted_value_validation_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name               text NOT NULL,
  description        text,
  ordered_value      jsonb NOT NULL,   -- OrderedValueSelector {kind, characteristicName?}
  contracted_value   jsonb NOT NULL,   -- ContractedValueSelector {kind, characteristicName?}
  comparison         text NOT NULL CHECK (comparison IN ('lte','gte','eq','between','in')),
  enabled            boolean NOT NULL DEFAULT true,
  priority           integer NOT NULL,
  seeded             boolean NOT NULL DEFAULT false,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  created_by         text,
  updated_by         text
);
```

```sql
CREATE INDEX ASYNC idx_contracted_value_rule_enabled_priority
  ON contracted_value_validation_rule (enabled, priority);
```

**`product_order` additions** (migration `0015_product_order_intake.sql` — one
`ALTER TABLE` with multiple `ADD COLUMN` actions, which DSQL's
`ALTER TABLE name action [, ...]` syntax supports; if the dev cluster rejects
the multi-action form, split each `ADD COLUMN` into its own migration file —
the runner applies one DDL statement per transaction either way):

```sql
ALTER TABLE product_order
  ADD COLUMN agreement_reference_id   text,
  ADD COLUMN agreement_reference_href text,
  ADD COLUMN intake_path              text,
  ADD COLUMN contracted_value_validation jsonb;
```

```sql
ALTER TABLE product_order
  ADD CONSTRAINT ck_product_order_intake_path
  CHECK (intake_path IN ('transactional','agreement')) NOT VALID;
```

```sql
ALTER TABLE product_order ASYNC VALIDATE CONSTRAINT ck_product_order_intake_path;
```

`agreement_reference_id` / `agreement_reference_href` are typed (the reference is
retrievable with the order; no filter on them in this change). `intake_path` is a
`text` + `CHECK` enum (added `NOT VALID` then validated asynchronously — DSQL
requires `NOT VALID` for `ALTER TABLE ADD CONSTRAINT`; existing rows are `NULL`,
which passes the CHECK). `contracted_value_validation` is `jsonb` (opaque results
blob — never filtered). No index is added on the new columns (nothing filters on
them in this change; the collection filter stays `state`).

**Outbox:** unchanged — `product_ordering_outbox` already exists; the acceptance
transaction writes the `ProductOrderCreateEvent` row in the same transaction
(the agreement reference + validation results ride on the `ProductOrder` resource
that is the event payload — D6).

**DynamoDB:** no new tables. Idempotency uses the shared `galaxy-idempotency`
table (principal-scoped keys, 24 h TTL — delivered). There is **no callback
correlation** entry: the agreement read is synchronous (`rest-sync`, completion
`sync`), so no `callback_correlation` row is written.

**OCC hot spots:** none new. The rule tables are **read** on every submission
(small tables — a handful of rules; no write contention) and written only by
product-ops rule management (rare). The `product_order` INSERT is unchanged. The
rule read is a plain `SELECT` (no OCC); rule writes are single-row OCC
transactions with the delivered jittered-backoff retry (`galaxy_common.db.transaction`).
At showcase volumes the rule set needs no cache; if latency ever matters, a
short-TTL in-memory cache is the option (not built — YAGNI at ≤ 1,000 orders).

**Default-rule seed (D8 — idempotent, stable ids).** Seeded as DSQL data by a
seed custom resource (the service-catalog `ContentSeed` pattern): deterministic
UUIDv5 ids from a fixed namespace, `ON CONFLICT DO NOTHING`, `seeded = true`.
Re-seeding never clobbers a product-ops edit (the row exists → no-op). Seeded
routing rules (all `target_path = agreement`, `condition_version = '1.0'`):

| Stable id (UUIDv5) | name | condition |
|---|---|---|
| `irr-custom-product` | Custom product requires the agreement path | `itemCharacteristic.customProduct eq true` |
| `irr-custom-sow` | Custom SOW requires the agreement path | `itemCharacteristic.sowType eq "custom"` |
| `irr-build-required-connectivity` | Build-required dedicated connectivity requires the agreement path | `itemCharacteristic.buildRequiredConnectivity eq true` |
| `irr-staggered-site-dates` | Staggered/customer-driven site dates require the agreement path | `itemCharacteristic.siteDatesMode in ["staggered","customer-driven"]` |
| `irr-site-count` | More than ten sites requires the agreement path | `siteCount gt 10` (threshold re-settable via PATCH `condition`) |

Seeded validation rules:

| Stable id (UUIDv5) | name | ordered ↔ contracted | comparison |
|---|---|---|---|
| `cvr-item-quantity` | Ordered quantity within contracted quantity | `itemQuantity` ↔ `agreementItemQuantity` | `lte` |
| `cvr-completion-date` | Requested completion within the agreement period | `requestedCompletionDate` ↔ `agreementPeriodEnd` | `lte` |

The complexity-signal characteristic names (`customProduct`, `sowType`,
`buildRequiredConnectivity`, `siteDatesMode`) are the interim catalog-declared
signals (ADR-0019) until archetypes/modifiers (roadmap change 1) land; the
`condition_version` field carries that migration.

### Domain model — routing evaluation (ADR-0019)

**Condition vocabulary** (`condition_version = "1.0"`), evaluated over the
**submitted order only** (no catalog read at routing time):

| Field | Type | Semantics |
|---|---|---|
| `productSpecification.id` | string | any order item's `product.productSpecification.id` |
| `itemCharacteristic.<name>` | any JSON | a `productCharacteristic` value carried on any order item |
| `siteCount` | integer | the number of `place` entries |
| `requestedStartDate` | date-time | the order's requested start date |
| `requestedCompletionDate` | date-time | the order's requested completion date |

**Operators:** `eq`, `in`, `between` (the ADR-0007 set) extended with `gt`,
`gte`, `lt`, `lte` (ADR-0019). `in` takes an array; `between` a `[min, max]`
pair; the rest a scalar.

**Evaluation** (one shared pure, dependency-free module —
`services/product-ordering/src/product_ordering/routing.py`, the ADR-0007
pattern): `evaluate(rules, order) -> RoutingDecision`. Rules are the enabled
rules in stored order (`priority` ASC, `created_at` ASC). A rule **matches** when
every one of its predicates matches (implicit AND). **First-match-wins** (D9):
the first matching rule's `target_path` is the required path; if no rule matches,
the default path is `transactional`. The decision carries the fired rule (id +
name) for the rejection message. The decision's `required_path` drives the
**mis-routed rejection** (a rule requiring agreement + no reference → `400`); it
does **not** gate the agreement read — carrying an `agreementReference` does
(D14). Pure — no I/O, no clock/randomness, no catalog dependency — so a
mis-routed order is rejected before any catalog or agreement read (fast, and a
catalog outage cannot affect routing).

**Save-time validation** (rule create/PATCH — a vocabulary check, not a catalog
check): unknown condition field → `400` naming the field; `op` outside the
operator set → `400`; `value` type mismatched to field/operator (`gt` on a
string field, `in` with a non-array, `between` with a non-pair) → `400`;
`target_path` outside `{transactional, agreement}` → `400`. For validation
rules: `ordered_value.kind` / `contracted_value.kind` outside their enums →
`400`; an invalid pairing (see the contract's `createContractedValueValidationRule`)
or a mismatched/missing `characteristicName` → `400`; `comparison` outside
`{lte, gte, eq, between, in}` → `400`. The existing rule set is unchanged on any
`400`.

**Intake precedence** (the shared accept module): **routing → catalog →
agreement**. Routing is pure and runs first (a mis-routed order — a rule
requiring agreement + **no** reference — is rejected without a catalog read);
catalog validation is the delivered stage; the agreement read + contracted-value
validation run **iff the order carries an `agreementReference`** (D14 — the
reference is the trigger, not a rule match). Both routing and catalog failures
are TMF `400`; a mis-routed **and** catalog-invalid order reports the routing
error (it fires first).

### Domain model — agreement client + contracted-value validation

**Agreement client** (`services/product-ordering/src/product_ordering/agreement.py`):
reads the agreement through the hub's `/invoke` seam (D5). Call shape:

```text
POST {GALAXY_HUB_URL}/invoke
Authorization: Bearer <product-ordering M2M token>
X-Correlation-Id: <request correlation id>
{
  "systemId": "<GALAXY_AGREEMENT_SYSTEM_ID>",   // e.g. "agreement-system"
  "operation": "getAgreement",
  "payload": { "agreementId": "<agreementReference.id>" },
  "idempotencyKey": "agreement-read:<resolved order idempotency key>",
  "correlationId": "<request correlation id>"
}
```

The hub substitutes `{id}` ← `payload.agreementId` (URL-encoded), SSRF-guards the
substituted URL, and `GET`s the agreement (`rest-sync`, completion `sync`). The
invoke `idempotencyKey` is derived from the order's resolved idempotency key
(deterministic, principal-scoped): a retry of the same order re-invokes (a
`failed` result does not consume the hub's key); a `completed` result is replayed
within the hub's idempotency window (the agreement is read-only external data).

**Verification** (after `completed`), each failure a TMF `400
AgreementVerificationFailed` naming the reason, nothing stored:

1. **Parse** the agreement from `data`. A malformed payload (missing `id` /
   `status` / `engagedParty` / `agreementPeriod` / `agreementItem`) → `503
   AgreementSystemUnavailable` (the agreement system returned unusable data —
   defensive; nothing stored).
2. **Exists** — the hub returned the agreement for the referenced id (a `404`
   from the target is the `target-4xx` → 400 path, D13).
3. **Active** — `status == "active"`; else `400` naming the agreement + its
   state.
4. **Customer-is-party** — the order's `relatedParty` entry with `role:
   "customer"` names a party id present in the agreement's `engagedParty[].id`.
   An order with no customer `relatedParty` → `400` ("order names no customer
   party"). A mismatch → `400` naming the reason.

**Contracted-value validation** (`validation.py`), after verification, **iff the
order carries an `agreementReference`** (D14). The active validation rules
(enabled, `priority` order) are
loaded; for each rule, the ordered value is resolved from the submitted order and
the contracted value from the agreement (order items matched to agreement items
by `productSpecification.id`, D16). `orderedValue comparison contractedValue`
must hold; a failing comparison is a **violation**. All violations are collected
and, if any, reject the order with a TMF `400 ContractedValueViolation`
**enumerating each** (item, ordered value, contracted value); nothing is stored.
An order item with no matching agreement item (for an item-level rule) is a
violation (D16). Incomparable values (type mismatch) are a violation
("values not comparable") — conservative (reject, never silently pass); the
rejection names the rule. On success, the passing checks are recorded on the
order (`contractedValueValidation` — D12's companion field).

### Hub path-parameter substitution (ADR-0018)

**Substitution algorithm** (`services/integration-hub/src/integration_hub/invoke.py`,
a new step between registry/operation lookup and the SSRF guard):

1. After the registry read + operation lookup, if `operation.pathParams` is
   present: for each `{name}` placeholder in `operation.path`, resolve
   `value = payload[pathParams[name]]` (the **request payload**, pre-request-
   mapping — the seam contract says the payload carries the id).
2. A missing or empty (`""` / `null`) value → `200 {status: "failed", error:
   {retryable: false, code: "missing-path-param", message: "path parameter
   '<name>' has no value in payload field '<field>'"}}` — **no request sent**.
3. Otherwise stringify + `urllib.parse.quote(str(value), safe="")` (encodes
   `/`, `?`, `#`, `:` … so a value can never break out of its path segment or
   redirect the call) and substitute into the path.
4. The SSRF guard then validates the **fully-substituted** URL (host unchanged —
   the registry entry's base endpoint), preserving the guard semantics.

**Save-time validation** (`registry.py`): an operation whose `path` contains a
`{name}` with no matching `pathParams` entry, or whose `pathParams` value is not
a non-empty string field name, or whose `pathParams` has an entry with no
placeholder in the path → `400 InvalidInput` naming the offending operation; no
entry is created or changed.

**Backward compatibility:** an operation with no `pathParams` (or a path with no
placeholders) is untouched — `target_url = base_url + path` verbatim, exactly as
delivered. The `InvokeRequest` wire shape (ADR-0016) is unchanged. The poll
status path's `{id}` ← external-ref substitution (`poll.py`) is a separate,
unchanged mechanism.

### Handlers

No new Lambda functions — the change is additive to three delivered functions
plus the CPQ simulator. No **durable** execution is introduced (the agreement
read is a synchronous REST call in the request path, bounded by the hub's read
timeout); the "Workflows" concern of the LLD template is therefore **N/A** for
this change — there are no durable steps, callbacks, waits, compensation, PONR,
jeopardy timers or rollover guards here (those belong to orchestration, change 6).

**product-ordering router Lambda** (`Galaxy-dev-ProductOrdering`, sync REST —
delivered function, additive logic). Trigger: API Gateway HTTP API proxy. The
shared idempotent accept module (`accept.py`) gains, in order: routing
evaluation (D11 — a mis-routed order **returns** a `400` response so
`@idempotent` persists it), then the delivered catalog validation, then — **iff
the order carries an `agreementReference`** (D14) — the agreement client +
contracted-value validation (D13 — failures **raise**, key not consumed). New
domain services: `routing.py` (pure
evaluation), `agreement.py` (hub invoke + verification), `validation.py`
(contracted-value checks), `intake_rules.py` (rule CRUD + save-time validation +
seed). The rule-management endpoints (`intake_rules.py`) authorize with the new
`manageIntakeRules` Cedar action (fail closed); reads are auth-only. Idempotency:
order creation unchanged (`Idempotency-Key` or `externalId`); rule creation
requires `Idempotency-Key`. Events: unchanged (`ProductOrderCreateEvent` /
`ProductOrderStateChangeEvent`; the agreement reference + results ride on the
`ProductOrder` payload; rejected orders emit nothing).

**product-ordering consumer Lambda** (async SQS — delivered function, additive
logic): the **same** accept module (routing → catalog → agreement). A routing
rejection is a permanent `400`-class result — logged and acked (never
redelivered); a `503` agreement-read failure raises → redelivery → DLQ after 5.
No Cedar step (the queue policy is the authorization boundary — delivered AR-1).

**integration-hub invoke Lambda** (delivered function, additive logic): the
path-parameter-substitution step above. No new trigger, no wire-shape change.

**CPQ simulator Lambda** (delivered function, additive logic): the TMF651
agreement read surface (`GET /tmf-api/agreementManagement/v5/agreement[/{id}]`,
`X-Api-Key` auth, `agreementReads` failure injection) + the agreement control
endpoints (`POST /_sim/cpq/agreements`, `PUT /_sim/cpq/agreements/{id}/state`,
admin JWT) + agreement seeding in `/seed` and `/reset` + the new agreement-path
and mis-routed order templates. Agreements are stored in the simulator's existing
on-demand DynamoDB table under a new key pattern (`pk = AGREEMENT#<id>`,
`sk = AGREEMENT`). Rejection recording is the delivered behavior (a non-retryable
target `4xx` is recorded with its TMF error body, not retried).

### Integration

| System | Direction | Transport | Auth | Behavior |
|---|---|---|---|---|
| **Agreement system** (CPQ simulator stands in; repointable to live) | outbound | hub `/invoke` seam, `rest-sync`, completion `sync`, operation `getAgreement` with `pathParams: {id: agreementId}` | registry entry `api-key` (`X-Api-Key`), secret in the hub-managed namespace | TMF651 read at intake; unreachable/timeout/5xx → hub `failed` (retryable) → intake `503`, nothing stored |
| product-catalog API | outbound | sync REST (delivered) | product-ordering M2M (ADR-0009) | catalog validation — unchanged |
| Event hub publish boundary | outbound | sync HTTP (delivered) | M2M | unchanged event types |

**Connector type:** `rest-sync` (delivered) — **no new transport** (the
proposal's constraint). **Mapping templates:** the `getAgreement` operation needs
**no request mapping** (the payload `{agreementId}` is consumed by path-param
substitution; a GET has no body) and **no response mapping** (the raw TMF651
Agreement response is returned as `data` — the agreement client parses it). If a
live system's Agreement dialect differs, a response mapping is the place to
normalize it (registry configuration, no deploy).

**Registry entry** `agreement-system` (seeded by
`scripts/register-agreement-simulator.py`, the NRM/inventory precedent):
`kind: agreement`, `mode: simulator`, `baseUrl` = the CPQ simulator API endpoint,
`auth: {type: api-key, headerName: X-Api-Key, secretArn: …/registry/agreement-system/api-key}`,
`callback: {mode: webhook, verification: hmac-sha256, secretArn: …}` (the
precedent's shape; unused for a sync read), `timeouts: {connectMs: 3000,
readMs: 15000}`, one operation `getAgreement` (`GET
/tmf-api/agreementManagement/v5/agreement/{id}`, completion `sync`,
`pathParams: {id: agreementId}`). Repointable to a live URL with no deploy
(change `baseUrl` + `mode`).

**Simulator scenarios for tests/demos:** agreement seeding (`agr-1` active with
contracted values, `agr-2` suspended, `agr-3` naming `cust-1`), agreement
state-change control, `agreementReads` failure injection (`fail` / `timeout`),
and the agreement-path / mis-routed / over-quantity order templates (below).

### MCP and agents

No new agents (proposal scope). The seam: product-ordering's OpenAPI contract is
the future MCP tool surface via AgentCore Gateway, and the `order-intake` agent
consumes those tools — the new rejection reasons (`IntakeRoutingRejected`,
`AgreementVerificationFailed`, `ContractedValueViolation`,
`AgreementSystemUnavailable`) surface through the same TMF-shaped `Error` the
agent's tools already return. The contract is kept strictly TMF-conformant
(Galaxy extensions clearly marked) so it doubles as the tool schema without
rework. No model-profile, guardrail or eval changes in this change.

### UI

No new screens (proposal scope). The order representation read by Studio's
order-operations cockpit carries `agreementReference`, `intakePath` and
`contractedValueValidation` (the `ProductOrder` resource grew those fields); rule
configuration is an API surface this change (a Studio screen for it is a later
change). No AppSync Events channel changes (the existing order-state channels are
unchanged; rejected orders emit no event).

### Security and IAM

- **Trust boundaries** (HLD Security, unchanged): internet → API Gateway
  (handler-side auth); SQS → consumer (IAM-only); Lambda → DSQL (IAM auth
  token); Lambda → product-catalog (M2M); **Lambda → hub `/invoke` (M2M token,
  `hub_caller` gate)**; **hub → agreement system (SSRF-guarded, registry
  credentials)**; Lambda → hub publish boundary; Lambda → Cognito JWKS / Verified
  Permissions.
- **AuthN:** Cognito JWT (delivered). The agreement read surface uses the
  registry entry's API key (`X-Api-Key`, D15) — the key lives only in Secrets
  Manager (the hub-managed registry namespace + the simulator's own secret path),
  never in code, the repo, the database, logs or step results.
- **AuthZ:** order commands require `manageProductOrder` (delivered); **rule
  configuration requires the new `manageIntakeRules` action** (Cedar, fail
  closed), granted to the `catalogManager` role (product ops) and admins. Rule
  **reads** are auth-only (consistent with the delivered read posture). A
  customer-project-manager attempting a rule command → `403`; no token → `401`.
- **Cedar:** add `manageIntakeRules` to the reference schema
  (`appliesTo: {principalTypes: [User], resourceTypes: [IntakeRoutingRule,
  ContractedValueValidationRule]}`) + a `catalogManagerManageIntakeRules` policy
  (`permit(principal, action == GalaxyIdentity::Action::"manageIntakeRules",
  resource) when { principal is User && principal.roles.contains("catalogManager") };`)
  — the `catalogManagerManageProductSpecification` pattern. Admins traverse the
  delivered `adminFullAccess` blanket permit. The `catalogManager` Cognito group
  already exists (product-catalog stack) — no new group.
- **SSRF:** the agreement read goes through the hub's SSRF guard (https only,
  registered host, no private/link-local/metadata ranges, re-checked per DNS
  resolution); path-param substitution happens **before** the guard, on the
  fully-substituted URL (host unchanged — a value can never redirect the call).
  No caller-supplied URL is ever fetched by product-ordering.
- **Input validation:** every payload (orders, rules, agreement reads, rule
  conditions) validated at the boundary (Pydantic v2); invalid → TMF `400`
  naming the field; SQL parameterized only. Routing/validation rule conditions
  are restricted typed predicates (no free-form expressions, no code — ADR-0019).
- **Data classification:** order payloads + agreement data carry enterprise
  customer references and contracted commercial values — business-confidential,
  not natural-person PII. Agreement payloads are never logged in full (redacted
  summaries + hashes, the hub's pattern).
- **Idempotency:** creation requires `Idempotency-Key` or `externalId`; a failed
  command (incl. a `503` agreement-read failure) does not consume its key, so a
  retry creates exactly one order; a routing rejection **is** persisted and
  replayed (D11).
- **Least-privilege IAM:** no new execution roles. The product-ordering function
  role gains nothing new for the hub call (it is an HTTPS call with the existing
  M2M bearer; egress needs no IAM grant). The CPQ simulator function role gains a
  scoped `GetSecretValue` on `galaxy/dev/cpq-simulator/api-key` (to verify
  `X-Api-Key`). The `hub_caller` row is data, not an IAM user.

### Configuration

**product-ordering** (additive env vars on the delivered function):

| Env var | Value | Source |
|---|---|---|
| `GALAXY_HUB_URL` | the IntegrationHub API base (`/invoke` + management) | `Galaxy-dev-IntegrationHub` `ApiUrl` output (the billing-bridge precedent) |
| `GALAXY_AGREEMENT_SYSTEM_ID` | `agreement-system` | deploy-time constant (the registry entry id) |

**integration-hub:** no new env vars (the substitution reads the registry
entry's `pathParams`).

**CPQ simulator:** no new env vars; the `agreementReads` config + agreements are
runtime data (DynamoDB), changed without redeployment. The stack creates the
`galaxy/dev/cpq-simulator/api-key` secret.

**SSM / feature flags:** none. The routing/agreement logic is behind the rule
set — disabling all rules restores accept-all (the HLD rollback path); no
deploy-time flag is needed.

**Stack changes (deploy order `IntegrationHub → ComponentIdentities →
ProductOrdering`, plus the CPQ simulator):**

- `Galaxy-dev-IntegrationHub` [additive]: invoke path-param substitution +
  save-time validation; `SystemKind` `agreement` (the `hub_system.kind` CHECK
  constraint gains `agreement` via `DROP CONSTRAINT` + `ADD CONSTRAINT … NOT
  VALID` + `ALTER TABLE ASYNC VALIDATE CONSTRAINT` — DSQL requires `NOT VALID`).
- `Galaxy-dev-ComponentIdentities`: **no change** — the product-ordering M2M
  client already exists in `PUBLISHER_REGISTRY`.
- `Galaxy-dev-ProductOrdering` [additive]: the rule tables + migrations +
  default-rule seed CR, the `manageIntakeRules` Cedar policy, `GALAXY_HUB_URL` +
  `GALAXY_AGREEMENT_SYSTEM_ID`, **and the product-ordering `hub_caller` seed**
  (`component: product-ordering`, `client_id` = product-ordering's M2M client,
  `mode: http`, `callback_url` / `receiver_secret_arn` null — the agreement read
  is synchronous, no callback; `enabled: true`), the billing-bridge seed pattern.
- `Galaxy-dev-CpqSimulator` [additive]: the agreement read surface (a second API
  route `/tmf-api/agreementManagement/v5/{proxy+}` → the same Lambda), the
  `api-key` secret, agreement seeding/control, the new templates.
- Registry entry `agreement-system` (seeded by the registration script, not CDK).

> **Deviation recorded (board m-1333 → factory arbitration m-1338, ACCEPTED;
> delivered in commit `2d602eba`).** The original plan (tasks.md 7.2 and this
> section's first draft) placed the product-ordering `hub_caller` seed in
> `Galaxy-dev-ComponentIdentities`. That forms a **CloudFormation stack cycle**:
> the `hub_caller` **table** is created by the IntegrationHub stack's migrations
> custom resource, and IntegrationHub already depends on ComponentIdentities
> (its `hubAudienceClientIds` folds in ComponentIdentities client-id tokens —
> the BB-DEV-1 / m-0857 lesson). Seeding from ComponentIdentities would require
> ComponentIdentities → IntegrationHub (the table must exist) on top of
> IntegrationHub → ComponentIdentities (the audience) — a cycle that fails the
> deploy. The **billing-bridge pattern** the task cites actually places the seed
> in the *component's own* stack, so the seed was implemented in
> `Galaxy-dev-ProductOrdering`: `HubCallerSeedFunction` reuses the
> integration-hub-seed asset with a new `GALAXY_HUB_CALLER_SYNC_READ=true` flag
> (the handler's http-mode validation requires a callback URL otherwise; the
> agreement read is synchronous, so `callback_url` / `receiver_secret_arn` are
> null), `productOrdering.addStackDependency(IntegrationHub)` orders the seed
> after the `hub_caller` table, and the product-ordering client id joins the
> hub's `hubAudienceClientIds` (bin/galaxy.ts — required for `/invoke` to accept
> its bearer). ComponentIdentities itself is unchanged. The design now matches
> the delivered infra.

### Error model

TMF `Error` schema (`code` + `reason` required, non-empty). New reasons:

| Reason | Status | When |
|---|---|---|
| `IntakeRoutingRejected` | 400 | an order **without** an `agreementReference` matches a rule requiring the agreement path (message names the fired rule + reason) |
| `AgreementVerificationFailed` | 400 | unknown / non-active agreement, customer not a party, no customer party, agreement system rejected the read (`target-4xx`) |
| `ContractedValueViolation` | 400 | an ordered value violates an active validation rule (message enumerates each: item, ordered, contracted) |
| `AgreementSystemUnavailable` | 503 | agreement system unreachable/timeout/5xx, malformed agreement payload, or a registry/configuration fault (unknown-system, ssrf-blocked, mapping-*) |
| `InvalidInput` | 400 | rule save-time validation (unknown condition field, invalid target path, invalid selector/pairing/comparison), payload validation (delivered) |

**Downstream → TMF mapping** (the agreement client, D13): hub `completed` →
proceed; hub `failed` + retryable → `503 AgreementSystemUnavailable`; hub
`failed` + non-retryable `target-4xx` → `400 AgreementVerificationFailed`; hub
`failed` + other non-retryable → `503 AgreementSystemUnavailable`. The hub's
`missing-path-param` (non-retryable) → `503 AgreementSystemUnavailable` (a
registry misconfiguration — the operation declares a path param the payload
lacks). Catalog failures keep the delivered `CatalogUnavailable` (503) /
`InvalidInput` (400) mapping.

### Test design hooks

**Simulator controls + seed data the tests need:**

- **Agreements:** seeded `agr-1` (active, contracted quantity 5 for `ps-1`,
  period ending 2027-06-30), `agr-2` (suspended), `agr-3` (names `cust-1`);
  `POST /_sim/cpq/agreements` to seed ad-hoc agreements;
  `PUT /_sim/cpq/agreements/{id}/state` to change state; `agreementReads.mode`
  (`fail` / `timeout`) + `latencyMs` for the clean-failure path.
- **Order templates:** `tpl-agreement-5site` (agreement-path, carries
  `agreementReference` → `agr-1`, quantity within contracted),
  `tpl-misrouted-12site` (12 sites, no reference — fires the site-count rule),
  `tpl-agreement-overqty` (agreement-path, quantity 8 > contracted 5).
  Submitted via `POST /_sim/cpq/submissions` with a `templateId` override over
  both sync and async channels (the delivered identity resolution keeps one
  `externalId` / `Idempotency-Key` per template across channels). **Per D14 an
  agreement-path integration order need only carry an `agreementReference` — it
  does not also have to match a complexity rule** (the reference is the trigger);
  the mis-routed template is the one that relies on a rule firing (12 sites >
  threshold, no reference).
- **Catalog seed:** the product specifications the templates + agreements
  reference (`ps-1`, …) must exist and be `active` (the catalog-validation
  seed), so agreement-path orders pass catalog validation.
- **Routing/validation rules:** the seeded default set (read via the rule
  collections); disable / re-threshold / reorder via `PATCH` for the
  no-redeploy scenarios.

**Traceability plan** (every spec scenario → an automated test; the test-engineer
builds these — the hooks above are what they need):

- *Routing rules configurable:* create (201 + retrievable), no-redeploy disable
  (12-site accepted after disable), accepted-orders-keep-path, invalid-rule
  (400, rule set unchanged), duplicate create (idempotent), unauthorized
  (403/401), default-rule-set coverage.
- *Mis-routed rejection:* sync 400 naming the rule, async rejection, revision
  crossing the threshold (400, original unchanged), custom-product rejection,
  idempotent re-submission returns the original rejection.
- *Agreement path:* accept with reference recorded (+ event carries it), unknown
  agreement (400), non-active (400), not-a-party (400), 503-retry-creates-one-order.
- *Contracted-value validation:* over-quantity rejection (enumerated), date
  outside term (400), fully-contracted accept (results recorded), rule-change
  no-redeploy, invalid-rule (400).
- *Hub path-params (ADR-0018):* substitution, URL-encoding, no-path-params
  unchanged, save-time 400, missing-payload non-retryable failure, no host
  redirect (SSRF guard on the substituted URL).
- *Simulator agreement surface:* seeded read (200 + contracted values),
  paginated collection (totals), unknown id (404), state change (no redeploy),
  repoint-to-live (registry config), read-failure → platform 503, admin-protected
  control (401/403), surface matches its published description.
- *Simulator templates:* agreement-path submitted + recorded, mis-routed
  recorded with the rejection reason (no retry), same identity over both channels.

**Test levels** (AGENTS.md §8.7): unit (pure routing/validation evaluation,
agreement-client mapping, hub substitution — the substitution is a pure string
operation testable in isolation); contract (Schemathesis against the updated
OpenAPI); integration (against the simulators — the agreement surface + the
hub seam); durable-workflow runner **N/A** (no durable execution in this change);
UI e2e unchanged; ADK evals unchanged.

### Resolved "For detailed design" questions

1. **Contracts** — pinned above: TMF630 shapes for both rule resources (paths,
   closed create/patch allowlists, `fields=` allow-lists, pagination headers),
   the `agreementReference` / `intakePath` / `contractedValueValidation`
   extension declarations on `ProductOrder`, the hub `pathParams` operation field
   + `SystemKind agreement` + `missing-path-param`, the CPQ simulator's TMF651
   read surface + seeding/control, and the AsyncAPI confirmation (no new channel;
   the payload schema reference carries the new fields).
2. **Data model** — DDL above for both rule tables + the `product_order` columns
   (DSQL rules respected: text+CHECK enums, async indexes, `NOT VALID` + async
   validate for the added CHECK), the default-rule seed shape (stable UUIDv5 ids,
   idempotent `ON CONFLICT DO NOTHING`), outbox unchanged, no new DynamoDB
   tables, no new OCC hot spots.
3. **Domain model** — the condition vocabulary (fields, operators incl. `gt`/
   `gte`/`lt`/`lte`, `condition_version`), first-match-wins evaluation (D9),
   save-time validation (unknown field → 400, invalid target path → 400), and
   the routing → catalog → agreement precedence.
4. **Agreement client** — the hub `/invoke` call shape (systemId resolution via
   `GALAXY_AGREEMENT_SYSTEM_ID`, operation `getAgreement`, payload
   `{agreementId}`, derived idempotency/correlation), the verification logic
   (exists/active/customer-is-party) and the 400/503 mapping (D13), and the
   contracted-value validation evaluation (D16 matching, violation enumeration).
5. **Hub path-params (ADR-0018)** — the substitution algorithm (resolve from the
   request payload, URL-encode with `quote(safe="")`, substitute before the SSRF
   guard), save-time validation, and the backward-compatibility behavior.
6. **IAM/stack** — the product-ordering `hub_caller` seed (`mode: http`, no
   callback), the `manageIntakeRules` Cedar action + `catalogManager` policy, and
   the additive stack config keys (`GALAXY_HUB_URL`, `GALAXY_AGREEMENT_SYSTEM_ID`).
7. **Tests** — the traceability plan above maps every spec scenario to an
   automated test, with the simulator controls + seed data the tests need.