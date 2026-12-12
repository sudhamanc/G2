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
3. **[technical-designer] Exact condition vocabulary and field names** for
   routing/validation rules (the `itemCharacteristic.<name>`, `siteCount`,
   `productSpecification.id`, site-date fields; the operator set incl. `gt` for
   the site-count threshold).
4. **[technical-designer] Exact TMF651 Agreement schema** (state enum, engaged
   parties, agreement period, agreement-item contracted-value fields) for the
   simulator surface and the platform's read/verification.
5. **[technical-designer] Validation-results representation** on the order (a
   declared-extension field vs a related resource) and its shape.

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

*(Owned by the **technical-designer**, LLD stage. To be written — answers the
seven question groups above and is the buildable source for `tasks.md`.)*