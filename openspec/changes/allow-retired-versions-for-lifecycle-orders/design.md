# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation (stakeholder requirement OM-CAT-18, divergence
D2, human decision 2026-12-12). What shapes the approach — the delivered
machinery this refinement lands in:

- **The single gate is one domain predicate.** Intake catalog validation lives
  in `services/product-ordering`: `accept.accept_product_order` runs
  closed-payload validation → routing → revision guard → **catalog validation
  of all items before any write** (all-or-nothing) → the acceptance
  transaction. The version-state check is the pure function
  `domain.validate_item_version` (`domain.py`): `lifecycle_status != "active"`
  → TMF 400 naming the version's state. It is the **only** version-state gate
  in the platform — `CatalogClient.get_version` already parses and returns
  `retired` (it is in `_LIFECYCLE_STATES`), service-ordering applies no
  lifecycle gate, and orchestration's catalog client explicitly keeps retired
  versions readable ("published and retired versions stay [readable]"). The
  item's TMF622 `action` (`add | modify | delete | noChange`) is already a
  required, typed field on the accepted item model and is stored on
  `product_order_item`.
- **Revisions and the async entry share the same accept module.** A revision
  create is validated exactly like a new order through the same loop (design D8
  of add-product-ordering); rejection happens before any write, so "the
  original order is unchanged" is structural. The async SQS consumer runs the
  same handler and classifies 400-class results as **permanent** (logged +
  acked, `domain.is_permanent`); failed commands do not consume their
  idempotency key, and a re-submission is deterministically re-rejected.
- **product-catalog already exposes everything the rule needs.** Reads return
  the full version with `lifecycleStatus`; `retired` is terminal and immutable
  (content edits on active/retired are 409; lifecycle transitions emit
  `ProductSpecificationStateChangeEvent`). No events, fields, screens or
  contracts change.
- **CPQ simulator mechanics.** Seven seeded scenario scripts
  (`ScenarioScript` data-defined items) each bind one seeded submission
  template (`SEED_TEMPLATES`); templates reference catalog specs by the
  deterministic UUIDv5 ids shared with `product_catalog.seed` (the
  `AGREEMENT_DEMO_PRODUCT_SPEC_ID` precedent). Adding a scenario is an
  **additive seeded-data change** — no runtime logic.
- **Decided architecture:** AGENTS.md §2.2 (orders cite published catalog
  versions; published versions are immutable), §2.4 (layered retry ownership:
  a permanent 400 is never redelivered), §8.1 (TMF630 error model), §8.2
  (sync + async entry, one idempotent handler). Board decisions m-1467
  (per-item `action` decides, adopted by this design) and the factory
  arbitration m-1476 (cluster archive order #28 → #22 → #21; these deltas
  stand as-is) bound the scope.

## Goals / Non-Goals

**Goals (design-level):**

- The version-state acceptance rule becomes **action-aware at its single
  existing change point**: `retired` is acceptable for `modify`/`delete` item
  actions, rejected for `add`/`noChange` with a reason-naming 400; `draft`/
  `test` remain rejected for all actions.
- The refinement is inherited **identically** by the sync REST entry, the
  async SQS entry and revision creates (one accept path), preserving
  all-or-nothing acceptance, the delivered idempotency/error-classification
  semantics and the `product_spec_usage` write seam.
- The catalog-side per-state reference rule is made normative in spec text
  only — no product-catalog code, event, field or UI change.
- The CPQ simulator gains seeded data so the demo (and integration tests) can
  exercise both legs — accepted lifecycle order, rejected new-sales order, and
  the revision pair — without hand-crafted payloads.

**Non-Goals:**

- No lifecycle redesign: transitions, retirement automation, re-activation and
  family retirement are untouched (out of scope per proposal).
- No new error codes, resources, event types, order-level flags, fields,
  screens or MCP tools.
- No decomposition/fulfillment behavior change for retired references —
  orchestration and service catalog keep consuming whatever version the order
  cites (proposal out-of-scope; confirmed: no lifecycle gate exists there).
- No change to the agreement-path contracted-value validation (which is
  orthogonal and runs after catalog validation on the agreement route).

## Decisions

- **D1 — The change point is the existing domain predicate
  `domain.validate_item_version`; the accept loop passes the item's `action`
  into it.** One function, one call site (`accept.py` step 5, inside the
  all-items-before-any-write loop). New rule: `active` → accept for any
  action; `retired` → accept **iff** `action ∈ {modify, delete}`, else 400
  naming item, version id, state `retired` and the reason ("retired versions
  are not available for new sales"); `draft`/`test` → reject for every action
  (message unchanged). The version-string mismatch check and characteristic
  validation are untouched and still apply to retired references. Because
  revisions and the async entry run the **same** accept module, all three
  legs (sync, async, revision) and mixed orders (one offending item → whole
  order rejected, nothing stored) inherit the rule with zero additional code.
  *Alternative rejected:* a check inside `CatalogClient` or the router —
  wrong layer (the client's job is fetch + parse; action-awareness is domain
  policy) and would duplicate the rule across entries. *Alternative rejected:*
  an order-level lifecycle flag — m-1467 decision 1 (redundant with `action`,
  breaks the closed-payload contract).
- **D2 — The rejection keeps the delivered TMF `Error` shape: status 400,
  `reason: InvalidInput`, and the state + reason carried in the message.** No
  new machine-readable error code. The spec scenarios require the body to name
  the item, the version, its state and the reason — all present in the
  message, as the delivered draft/test rejection already does for state. The
  async classification is unchanged for free (400 is permanent → logged +
  acked), and a re-submission is deterministically re-rejected with the same
  body, so "the original rejection result is returned again" holds without
  touching the idempotency gateway. *Alternative rejected:* a distinct reason
  value (e.g. `RetiredVersionNotOrderable`) — precedented but ripples into
  the OpenAPI error descriptions, the async classification table and any UI
  mapping, for a discriminator no consumer in this change needs; the
  contract change is therefore description-only.
- **D3 — product-catalog: spec text only, plus a pinning regression test.**
  The ADDED requirement ("retired remains readable with `lifecycleStatus`
  exposed") and the MODIFIED reference sentence describe behavior the service
  **already has** (auth-only reads return the full version in any state;
  `retired` is terminal). No code change is expected; the LLD adds a
  regression test that pins the readable-retired scenario so the normative
  text is test-backed, and updates the contract's error/description text for
  the reference rule if it is stated there.
- **D4 — The catalog-read TTL cache stays as delivered (staleness accepted).**
  The per-version, short-TTL in-memory cache is safe because versions are
  immutable in every state; the only staleness is the state field itself —
  an order submitted within the cache window right after retirement can still
  see `active`. This bounded window is the same posture the delivered D4
  accepted for activation, in the opposite direction, and is recorded under
  Risks rather than engineered away (a cache invalidation on
  `ProductSpecificationStateChangeEvent` would add an event consumer to a
  change whose proposal states it consumes no events).
- **D5 — The CPQ simulator exercises both legs through new seeded data: one
  dedicated lifecycle-demo catalog spec + new templates/scenarios; the demo
  retires the version in Studio.** Recommendation for the LLD: seed **one
  additional** product specification in the product-catalog demo content
  (deterministic UUIDv5 id, active v1, connectivity-flavored, mirroring the
  `AGREEMENT_DEMO_PRODUCT_SPEC_ID` pattern) so retiring it for the demo does
  not break the `happy`/agreement scenarios that reference the existing seed
  spec; then add CPQ-simulator seed templates — a lifecycle order (item
  `action: delete`/`modify` citing that spec, characteristics satisfying its
  constraints) and a new-sales order (`action: add` citing the same spec) —
  plus scenario scripts binding them, following the `invalid-payload`
  precedent for the rejected leg. The revision pair runs through the existing
  revision mechanism (`requiresRelatedOrderId`) against a lifecycle order
  created in the demo; whether it gets a dedicated seeded template is an LLD
  data-inventory choice. Demo script: retire the seeded version in Studio →
  run the lifecycle scenario (201 `acknowledged` + one
  `ProductOrderCreateEvent`) → run the new-sales scenario (400 naming item,
  version, `retired`, reason) → revision modify-onto-retired accepted /
  add-onto-retired rejected with the original untouched.
- **D6 — No ADR.** The change introduces no new service, pattern or
  deviation from AGENTS.md §2/§5/§7 — it refines one domain predicate inside
  delivered architecture (the scope decision itself is the human's D2
  decision, recorded in m-1467). The key design choices are recorded on the
  collaboration board as a `decision` message instead.

## Risks / Trade-offs

- **[Post-retirement staleness window]** A new-sales order submitted within
  the catalog client's short TTL cache window right after a retirement can
  still be accepted (the client caches the `active` read). → Bounded by the
  TTL (seconds), demo/test paths retire well before submitting, and the
  delivered posture already accepted the mirror-image window for activation
  (D4). Documented, not engineered away.
- **[Rejection discrimination is message-text, not a code]** Tests and the
  ops view distinguish the retired-new-sales rejection by message content
  ("retired", "not available for new sales"). → The delivered rejection
  shape is message-based already; tests assert stable substrings; if a
  consumer ever needs a machine-readable discriminator, it is an additive
  contract change (D2 alternative).
- **[Mixed orders reject the valid lifecycle item too]** A mixed
  lifecycle + new-sales order citing retired versions is rejected whole — the
  valid item produces no partial order (spec scenario). → Intended
  all-or-nothing semantics (delivered D-goal); the sender splits the order.
- **[Archive conflict with the catalog cluster (#21/#22)]** #21 may MODIFY
  the same product-catalog requirement block. → Factory arbitration m-1476
  fixes archive order #28 → #22 → #21 and routes the rebase to #21; this
  change's catalog-side deliverable is spec text only, so the rebase surface
  is small (board thread m-1468 tracks it).
- **[Demo fragility: the retired spec must exist and be retired before the
  legs run]** If the presenter runs the new-sales leg *before* the Studio
  retirement, the version is still `active` and the order is accepted — the
  demo story breaks. Running the lifecycle leg is safe in either state
  (`modify`/`delete` are accepted for `active` too), and the retired version's
  content can no longer drift (immutable). → The demo runbook sequences the
  steps; templates reference the dedicated seed spec so no other scenario
  depends on its state.
- **[Idempotent re-rejection relies on determinism]** The async/sync
  duplicate scenario returns "the original rejection result" via
  deterministic re-validation (same input → same 400), not via a stored
  rejection replay. → Equivalent observable outcome; if the LLD finds a path
  where the stored rejection *should* replay (e.g. gateway persistence of
  4xx bodies), that is a delivered-mechanism question, not a spec change.

## Migration Plan

Purely additive; no data migration, no schema change, no policy or stack
change.

1. **product-ordering:** extend `validate_item_version` (domain) + the accept
   loop call site; unit + integration tests for all 13 spec-delta scenarios;
   update the OpenAPI contract's create/revised error *descriptions*
   (description-only; no operation or schema change).
2. **product-catalog:** no code; spec text lands at archive; add the
   pinning regression test for the readable-retired scenario; contract
   description text if the reference rule is stated there.
3. **Seeds:** product-catalog demo content gains the lifecycle-demo spec
   (deterministic id, active v1); CPQ simulator gains the lifecycle/new-sales
   templates and scenario scripts (seeded data; existing deployments re-seed
   idempotently like the delivered seeders).
4. **Deploy:** redeploy `Galaxy-dev-ProductOrdering` (and the two seed
   carriers); no order for other stacks — no audience, registry or policy
   changes anywhere.
5. **Smoke:** lifecycle scenario → 201 `acknowledged` + exactly one
   `ProductOrderCreateEvent`; new-sales scenario → 400 naming item/version/
   state/reason and no order stored; async duplicate of the rejected order →
   same rejection, no order; revision pair → accepted/rejected with the
   original unchanged.
6. **Rollback:** redeploy the previous product-ordering build; the seeded
   templates/scenarios/spec are inert data (an un-retired demo spec breaks
   nothing). Nothing stored by the new rule needs reversing — accepted
   lifecycle orders are ordinary orders.

## Open Questions

- Exact seeded ids/names for the lifecycle-demo spec and the new
  templates/scenarios, and whether the revision pair gets a dedicated seeded
  template — LLD data-inventory choices (D5); they do not change the specs.
- Whether the product-catalog OpenAPI contract states the reference rule in a
  description string that must be re-worded — LLD checks the file.

## High-level design

### Component view

Modified elements are marked **[changed]**; everything else is delivered and
unchanged by this refinement. The change touches no external system, no event
and no data store shape.

```mermaid
flowchart TD
    subgraph Callers ["Callers"]
        CPQ["🧾 CPQ simulator<br/>[changed — new seeded templates +<br/>lifecycle / new-sales scenarios]"]
        STUDIO["🎛️ Galaxy Studio<br/>(demo step: retire the lifecycle-demo<br/>spec version — delivered screen)"]
    end

    subgraph PO ["☁️ product-ordering — [changed: intake validation rule]"]
        ACCEPT["🧩 accept module<br/>sync router Lambda + async consumer<br/>(one idempotent handler)"]
        DOMAIN["🧠 domain.validate_item_version<br/>[changed — action-aware version-state rule]"]
        ODB[("🗄️ product_order + items +<br/>product_spec_usage + outbox — DSQL<br/>(no shape change)")]
    end

    subgraph Existing ["Delivered platform — consumed unchanged"]
        PC["📚 product-catalog API<br/>(readable retired versions,<br/>lifecycleStatus exposed — no code change)"]
        COG["🔑 Cognito / 🛡️ Verified Permissions"]
        HUB["🔌 event-hub publish boundary"]
        BUS[["📨 EventBridge bus galaxy-events"]]
    end

    CPQ -->|"POST /productOrder (sync)<br/>+ SQS (async)"| ACCEPT
    STUDIO -->|"PATCH lifecycleStatus → retired<br/>(delivered TMF620 transition)"| PC
    ACCEPT --> DOMAIN
    ACCEPT -->|"GET /productSpecification/{id}<br/>(own M2M token, TTL cache — unchanged)"| PC
    ACCEPT --> ODB
    ACCEPT -->|"ProductOrderCreateEvent<br/>(existing event, unchanged)"| HUB --> BUS

    classDef changed fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    class CPQ,DOMAIN,ACCEPT changed
    class PC,STUDIO,COG,HUB,BUS,ODB existing
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-ordering` **[changed]** | Action-aware version-state acceptance in the intake catalog validation (sync + async + revisions, one handler): `retired` accepted for `modify`/`delete`, rejected with a reason-naming TMF 400 for `add`/`noChange`; everything else (all-or-nothing, idempotency, usage rows, events) unchanged | TMF622 v5 `productOrder` create / revision create (`productOrderItem.action`) | `product-ordering` |
| `product-catalog` (delivered, **spec text only**) | Normative per-state reference rule + readable-retired guarantee; **no code, event, field or contract-schema change** — reads already return retired versions with `lifecycleStatus` | TMF620 v5 `productSpecification` (read) | `product-catalog` |
| `simulators/cpq` **[changed: seeded data]** | New lifecycle-demo templates + scenario scripts so both legs (accepted lifecycle order, rejected new-sales order) and the revision pair run from the simulator | TMF622 v5 as client | `simulators` |
| `event-hub`, `identity-access`, everything else | Untouched — accepted lifecycle orders publish exactly the existing events under the existing auth | — | — |

### Key flows

All flows run inside the delivered accept pipeline (closed-payload validation
→ routing → revision guard → catalog validation → acceptance transaction);
only the version-state step of catalog validation changes.

**Flow 1 — Sync, accepted lifecycle leg (disconnect / change citing `retired`).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant FN as 🧩 product-ordering accept (router Lambda)
    participant PC as 📚 product-catalog API
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub

    Note over CPQ,PC: Prerequisite: demo presenter retired the lifecycle-demo<br/>spec version in Studio (delivered TMF620 transition)
    CPQ->>FN: POST /productOrder — item action delete|modify,<br/>spec ref = retired version + Bearer M2M JWT + Idempotency-Key
    FN->>FN: auth + Cedar manageProductOrder + idempotency (as delivered)
    FN->>PC: GET /productSpecification/{id} (own M2M token, TTL cache)
    PC-->>FN: 200 — lifecycleStatus retired + stored characteristics
    FN->>FN: validate_item_version(action=delete|modify, state=retired)<br/>→ ACCEPTED (lifecycle action against installed base);<br/>version-string + characteristic checks still apply
    FN->>DB: transaction: order acknowledged + items +<br/>product_spec_usage rows + outbox(ProductOrderCreateEvent) — unchanged
    FN->>HUB: publish after commit (existing event)
    FN-->>CPQ: 201 + ProductOrder acknowledged; retired reference retrievable
```

**Flow 2 — Sync, rejected new-sales leg (`add`/`noChange` citing `retired`), mixed orders and revisions.**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant FN as 🧩 product-ordering accept
    participant PC as 📚 product-catalog API
    participant DB as 🗄️ DSQL

    Note over CPQ,DB: A — new-sales rejection
    CPQ->>FN: POST /productOrder — item action add,<br/>spec ref = retired version
    FN->>PC: GET version → lifecycleStatus retired
    FN-->>CPQ: 400 TMF Error naming item, version id, state retired,<br/>reason "not available for new sales"; NOTHING stored,<br/>idempotency key not consumed

    Note over CPQ,DB: B — mixed order is all-or-nothing
    CPQ->>FN: POST /productOrder — item[0] modify (retired) ∥<br/>item[1] add (same retired version)
    FN-->>CPQ: 400 identifying the offending item[1];<br/>item[0] produces NO partial order; nothing stored

    Note over CPQ,DB: C — revision pair (same accept path)
    CPQ->>FN: revision referencing in-progress order,<br/>item action modify citing retired version
    FN->>FN: same rule → accepted; original order unchanged<br/>apart from the revision relationship
    CPQ->>FN: revision whose new item action add cites retired version
    FN-->>CPQ: 400 naming item + version state; original<br/>order unchanged (rejection precedes any write)
```

**Flow 3 — Async entry (same rule, delivered classification).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant Q as 📥 SQS order-intake queue (+ DLQ)
    participant FN as 📥 consumer Lambda (same accept module)
    participant PC as 📚 product-catalog API

    CPQ->>Q: SendMessage — lifecycle order citing retired version<br/>(or new-sales order citing it)
    Q->>FN: ESM batch → accept_product_order (identical handler)
    alt lifecycle leg (modify/delete + retired)
        FN->>PC: GET version → retired
        FN->>FN: rule accepts → order stored + existing event; ack
    else new-sales leg (add/noChange + retired)
        FN->>PC: GET version → retired
        FN-->>Q: permanent 400-class result — logged + acked<br/>(domain.is_permanent; never redelivered, DLQ untouched)
    end
    Note over CPQ,Q: Re-send of the identical rejected submission (same<br/>Idempotency-Key / externalId) → the same rejection result again,<br/>no order created (deterministic re-rejection, D2)
```

**Flow 4 — Failure paths (unchanged guard rails, restated for completeness).**

```mermaid
sequenceDiagram
    participant CPQ as 🧾 CPQ simulator
    participant FN as 🧩 product-ordering accept
    participant PC as 📚 product-catalog API

    Note over CPQ,PC: Catalog unavailable — orthogonal to this change
    CPQ->>FN: POST /productOrder (any action)
    FN->>PC: GET version
    PC--xFN: unreachable / 5xx
    FN-->>CPQ: 503 CatalogUnavailable; nothing stored;<br/>key not consumed; async leg → redelivery → DLQ (as delivered)

    Note over CPQ,PC: draft/test still rejected for ALL actions
    CPQ->>FN: item action delete citing a DRAFT version
    FN->>PC: GET version → lifecycleStatus draft
    FN-->>CPQ: 400 naming item + state draft<br/>(the relaxation is only for retired)

    Note over CPQ,PC: Unknown version / version-string mismatch — unchanged
    CPQ->>FN: item citing a nonexistent version id
    FN-->>CPQ: 400 "does not exist in the published catalog"
```

### Events

**None new.** Accepted lifecycle orders publish exactly the delivered events;
rejections publish nothing (validation precedes the acceptance transaction).

| Direction | CloudEvents `type` | Producer | Consumers | Purpose in this change |
|---|---|---|---|---|
| Produced | `galaxy.product-ordering.ProductOrderCreateEvent` | `product-ordering` (unchanged) | Any hub listener; service-ordering | Exactly one per accepted lifecycle order — identical shape to any accepted order |
| Produced | `galaxy.product-ordering.ProductOrderStateChangeEvent` | `product-ordering` (unchanged) | Any listener | Lifecycle orders progress through the same state machine as any order |
| Produced | `galaxy.product-catalog.ProductSpecificationStateChangeEvent` | `product-catalog` (unchanged) | None consumes it today | The demo's retirement transition — already emitted; no new consumer is introduced (D4: no cache invalidation wired to it) |
| Consumed | — | — | — | This change consumes no events (as delivered) |

### Data ownership

**No schema change and no new ownership.** Retired versions are already
stored and readable (owned by `product-catalog`); `product_order_item` already
stores the item's `action` and the spec reference (owned by `product-ordering`);
the `product_spec_usage` seam rows written at acceptance keep their delivered
shape (one per distinct referenced version, retired or not). The rule reads
`lifecycleStatus` from the catalog API response at validation time — nothing
about version state is denormalized into product-ordering's tables. No
projections or read models are added.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| CPQ simulator **[changed: seeded data]** | inbound (client) | sync REST + async SQS (delivered channels) | Its delivered M2M client (unchanged) | New lifecycle / new-sales templates + scenarios cite the lifecycle-demo spec; no runtime-logic change, target stays configuration |
| product-catalog API | outbound | sync REST `GET /productSpecification/{id}` (delivered client, TTL cache) | product-ordering's own M2M token (unchanged) | Same read; now returns `retired` states that the rule accepts or rejects per action; 503 semantics unchanged |
| Galaxy Studio (delivered UI) | inbound (human) | delivered TMF620 lifecycle transition | delivered user authZ | Demo prerequisite: retire the lifecycle-demo version — no screen change |
| Everything else (hub, Cognito, VP, DSQL, bus) | — | — | — | Unchanged |

### Agents and MCP

**None** (proposal scope: no new screen, no new MCP tool). The component's
OpenAPI contract remains the future MCP tool surface; only the
create/revised error *descriptions* may be re-worded (D2), which keeps the
`order-intake` agent's future tool schema accurate without a tool change.

### Security

The security reviewer builds the threat model from this section; the delta is
small.

- **Trust boundaries:** unchanged — the rule executes inside the existing
  accept path behind the same authN (Cognito JWT / IAM-only queue) and authZ
  (fail-closed Cedar `manageProductOrder`) as every intake command. No new
  edge, endpoint, secret or outbound call.
- **Input validation:** the item `action` feeding the rule is the delivered
  closed-payload typed field (`add | modify | delete | noChange`, Pydantic
  v2 at the boundary) — the rule cannot be steered by an unvalidated value;
  an unknown action never reaches the predicate.
- **Authorization semantics:** the relaxation widens what the *existing*
  `manageProductOrder` principals (CPQ simulator client, admin) may submit —
  it grants no principal anything new. A caller cannot reach the `retired`
  acceptance without presenting a valid token and passing Cedar exactly as
  before.
- **Error content:** the 400 message names item index, spec/version id and
  lifecycle state — catalog identifiers, no customer data, no secrets
  (redaction filters unchanged).
- **Data classification:** unchanged — retired-version reads carry catalog
  definitions only; no PII enters the rule or the error body.

### NFRs

- **Latency (sync):** unchanged — the rule adds no I/O (it consumes the
  catalog read the pipeline already performs); create stays p95 ≤ 500 ms as
  delivered. Rejections are marginally *faster* (no acceptance transaction).
- **Showcase volumes:** unchanged (≤ 1,000 orders, ≤ 10,000 items/day-scale) —
  trivial; no batching, caching or capacity change.
- **Availability:** unchanged — the same catalog-unavailable 503 posture;
  nothing always-on is introduced.
- **Idle cost ≈ $0:** no new resource of any kind — no service, table, queue,
  schedule or secret is added; only code and seeded data ship. No
  hourly-charged service anywhere in this change (nothing to ADR).

### AWS fit

- **Region:** no new AWS resource; the touched stacks deploy in `us-east-2`,
  profile `aws-toolkit`, tagged `project=galaxy`, `env=dev`,
  `component=product-ordering` / `component=cpq-simulator`.
- **Constraints:** no VPC/NAT, no cross-Region feature, no Free-plan-blocked
  service, no us-east-1 resource, no IAM user or team-member role — the
  change adds no infrastructure at all; existing Lambda/IAM grants are
  untouched, `cdk-nag` stays clean by construction.

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Domain rule shape:** the exact signature change to
   `validate_item_version` (action parameter + the `retired` acceptance set),
   the precise 400 message wording for the retired-new-sales rejection (must
   name item, version id, state `retired` and the reason), and confirmation
   that `draft`/`test` messages stay byte-identical (existing tests pin them).
2. **Contracts:** the description-only edits to
   `contracts/openapi/product-ordering.yaml` (create + revised error
   descriptions) and whether `contracts/openapi/product-catalog.yaml` states
   the reference rule anywhere; confirm no schema/operation change and that
   the Redocly lint stays clean.
3. **Seeds:** the deterministic UUIDv5 id + name for the lifecycle-demo
   catalog spec (kept in sync across `product_catalog.seed` and
   `cpq_simulator.seed`, the `AGREEMENT_DEMO_PRODUCT_SPEC_ID` pattern), the
   new template payloads (items' `action`, characteristics satisfying the
   spec's constraints), the new scenario-script names/entries, and whether
   the revision pair gets a dedicated seeded template or reuses the existing
   revision mechanism against a lifecycle order (D5).
4. **Tests:** the traceability plan mapping all 13 product-ordering delta
   scenarios + the product-catalog ADDED scenario to automated tests
   (including the async leg's rejection-result scenario and the idempotent
   re-submission), and the pinning regression test for readable-retired
   catalog reads (D3).
5. **Async observability:** where the rejected-permanent metric/log for the
   new rejection surfaces (delivered `outcome=rejected-permanent` dimension is
   expected to suffice — confirm, no new metric).

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the five question
groups the HLD listed and is the buildable source for `tasks.md`.)*