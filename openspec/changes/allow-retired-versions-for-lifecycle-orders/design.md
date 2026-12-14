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
groups the HLD listed — §13 indexes each answer — and is the buildable source
for `tasks.md`. Every code fact below was verified against the delivered
tree; the contract edits in §2 are already applied and Redocly-lint clean.)*

### 1. The change point: `domain.validate_item_version` becomes action-aware (HLD Q1)

**Delivered today** (`services/product-ordering/src/product_ordering/domain.py`):

```python
def validate_item_version(
    *,
    item_label: str,
    spec_ref: Mapping[str, Any],
    version: Mapping[str, Any],
) -> None:
```

It raises `TmfApiError(VALIDATION, reason="InvalidInput")` when
`version["lifecycle_status"] != "active"` (message names the item label, the
version id and the state), then applies the version-string equality check
(message "…at a version that does not exist"). Its **single call site** is the
accept loop, `accept.py` step 5 — "Catalog validation — all items, BEFORE any
write (all-or-nothing)" — inside `accept_product_order`, which the sync router,
the async SQS consumer and revision creates all share.

**Change (HLD D1 — one function, one call site):**

```python
_RETIRED_LIFECYCLE_ACTIONS: frozenset[str] = frozenset({"modify", "delete"})

def validate_item_version(
    *,
    item_label: str,
    spec_ref: Mapping[str, Any],
    version: Mapping[str, Any],
    action: str,
) -> None:
```

The accept loop passes the item's already-validated TMF622 action:

```python
domain.validate_item_version(
    item_label=label,
    spec_ref={"id": spec_ref.id, "version": spec_ref.version},
    version={...unchanged...},
    action=item.action,   # ItemCreate.action — required Literal enum
)
```

`item.action` is the delivered closed-payload field
(`accept.py` `ItemCreate.action: Literal["add", "modify", "delete", "noChange"]`,
Pydantic v2 at the boundary; the same enum is a `CHECK` constraint on
`product_order_item.action`, migration `0002`). An unknown action never reaches
the predicate — no new validation is needed.

**The decision table (the whole rule):**

| `lifecycleStatus` | item `action` | outcome |
|---|---|---|
| `active` | any | state check passes → version-string check still applies (unchanged) |
| `retired` | `modify`, `delete` | state check passes → version-string check still applies (**new acceptance**) |
| `retired` | `add`, `noChange` | **400** `InvalidInput`, new message (below) |
| `draft`, `test` | any | **400** `InvalidInput`, message **byte-identical to today** |

`draft`/`test` (and any other non-`active`/non-`retired` state — unreachable in
practice, because `CatalogClient._LIFECYCLE_STATES` rejects unknown states at
parse time, `catalog_client.py`) keep the delivered rejection verbatim:

```
{item_label} references product specification version '{version_id}' which is in state '{state}'; only 'active' versions may be referenced
```

The contract example `nonActiveVersion` in `product-ordering.yaml` pins that
message byte-for-byte; the build must not drift it (the relaxation is carried
by the description text and the new example, not by re-wording this branch).

**The new retired-new-sales rejection** — delivered TMF `Error` shape, no new
machine-readable code (HLD D2): status `400`, `reason: InvalidInput`, state and
reason carried in the message, which names the item, the version id, its state
and the reason exactly as the spec scenarios require:

```
{item_label} references product specification version '{version_id}' which is in state 'retired'; retired versions are not available for new sales (item action '{action}')
```

Rendered example (matches the contract example added in §2):

```
productOrderItem[1] references product specification version 'ee2ff0aa-fe4d-5c52-a316-25bac14436df' which is in state 'retired'; retired versions are not available for new sales (item action 'add')
```

Stable substrings tests and the ops view assert on: `"which is in state 'retired'"`
and `"not available for new sales"`.

**Order of checks inside the predicate:** the state/action rule fires first,
then the version-string equality check — both unchanged for accepted legs. A
`retired` + `modify`/`delete` item with a mismatched `version` string is still
rejected ("…at a version that does not exist"); a `retired` + `add` item with a
mismatched string gets the new-sales rejection (state rule first). The spec
does not cover that compound combination; either way it is a 400 and nothing is
stored.

**What the rule does NOT touch:**

- `validate_characteristics` — retired versions are immutable and their stored
  typed constraints remain fully enforced on accepted `modify`/`delete` items
  (spec scenario "Characteristics of a retired version are still validated").
- The catalog read itself — `CatalogClient.get_version` already parses and
  returns `retired` (`_LIFECYCLE_STATES`); the TTL cache stays as delivered
  (HLD D4; the bounded post-retirement staleness window is accepted, Risks).
- The acceptance transaction — `product_spec_usage` rows (one per distinct
  referenced version, `repository.py`) are written for retired references
  exactly as for active ones; the outbox row and `ProductOrderCreateEvent` are
  unchanged.

**Inheritance with zero additional code:** sync REST, the async SQS consumer
and revision creates all run `accept_product_order`, so all legs inherit the
rule. **Mixed orders are all-or-nothing by construction:** the step-5 loop
validates every item before any write; the first offending item raises, so a
mixed `modify`-retired + `add`-retired order is rejected whole (400 naming the
offending item) and the valid item produces no partial order. **Revisions:** a
revision create is validated through the same loop before any write, so
modify-onto-retired is accepted (original order unchanged apart from the
revision relationship) and add-onto-retired is rejected with the original
order untouched — structural, not a special case.

### 2. Contracts (HLD Q2)

All edits below are **already applied in this LLD stage** and were validated
with `npx --yes @redocly/cli lint` (clean). No operation, request/response
schema, security scheme or header changes anywhere; no AsyncAPI change (no new
events). Contract `version` fields stay at `1.0.0` — the repo's convention
tracks contract evolution through OpenSpec changes, and nothing here is
breaking (all edits are descriptions and an additive example; the cpq
scenario enum only gains values).

**`contracts/openapi/product-ordering.yaml`** (4 edits, all on the existing
`POST /productOrder` surface — revisions are creates carrying an
`orderRelationship`, so the same operation and error block cover both legs;
there is no separate revised operation):

1. `info.description` › "Catalog validation at acceptance" bullet — now states
   the per-action rule (must exist; `active` except `retired` acceptable for
   `modify`/`delete`; `add`/`noChange`-on-`retired` and any `draft`/`test`
   rejected), citing this change.
2. `POST /productOrder` description › validation step 2 — same per-action
   refinement (the whole-order-rejected and 503 sentences unchanged).
3. The `400` response's "Catalog validation (create)" bullet — enumerates the
   three rejections (unknown / `draft`/`test` / `retired`-for-`add`/`noChange`
   with the reason message) plus the unchanged characteristic violation.
4. **One additive example** on that `400`: `retiredNewSalesVersion` — the
   exact rendered message from §1 against the lifecycle-demo seed spec id
   (`ee2ff0aa-…`). Examples are documentation, not schema; Schemathesis and
   generated docs pick it up.

The `nonActiveVersion` (draft) example is intentionally **unchanged** — it
pins the byte-identical draft/test message (§1).

**`contracts/openapi/product-catalog.yaml`** (1 edit): the `info.description`
sentence "validates orders **against** active versions…" — now "against
published versions…", stating that a `retired` version stays readable with its
content unchanged and `lifecycleStatus` exposed and may be referenced only by
`modify`/`delete` lifecycle order items. That is the **only** place the catalog
contract states the reference rule (verified: no other occurrence — the delete
and transition descriptions talk about usage/immutability, not order
referenceability). The ADDED spec requirement's behavior (readable retired +
state exposed) is already what the delivered API does; no schema text changes.

⚠️ **Shared-checkout note:** change `add-reference-data-management` (#22,
catalog cluster) is editing this same file concurrently in this checkout. My
edit is a single `info.description` sentence in a block the other change does
not touch; it was lint-verified against `HEAD` in isolation because the
working tree carries #22's in-progress (temporarily unparseable) additions.
At archive time the two hunks merge trivially; whoever commits second re-reads
the file and keeps both. Coordination recorded on the board (decision message
of this LLD; thread m-1468 established the cluster channel).

**`contracts/openapi/simulators/cpq.yaml`** (additive, §6's seeded data must
match): the scenario-name enum — which appears in **6 places** (scenario
filter param, submission create/config schema properties, config update schema)
— gains the five new scenario names (§6); the `info.description` "Scripted,
deterministic scenarios" bullet and the `listScenarios` description list the
twelve names and explain the `retired-*` legs; one response example summary
("The seven seeded scenarios" → "The seeded scenario scripts"). No template
enum exists (templates are runtime data), no other schema change.

### 3. Data model

**No change — no DSQL migration, no new table, column, index or constraint.**
Verified: `product_order_item.action` already exists with the closed-enum
`CHECK` (`ck_product_order_item_action`, migration `0002`); the rule reads
`lifecycleStatus` from the catalog API response at validation time and
denormalizes nothing; `product_spec_usage` rows keep their delivered shape;
outbox rows are unchanged (no new events). No DynamoDB change — the idempotency
table and any callback-correlation keys are untouched. **No OCC hot spots:**
the acceptance transaction (the only writer in the path) is byte-for-byte the
delivered one; the rule adds no write. No `CACHE`/sequence considerations (no
new sequence).

### 4. Workflows

**Not applicable.** No durable function, plan-item execution, coordinator
logic, callback, jeopardy timer or rollover guard is touched: the changed
predicate runs synchronously inside the intake accept path, weeks before any
plan item exists. Orchestration and service catalog keep consuming whatever
version the order cites, exactly as for active ones (proposal out-of-scope;
confirmed no lifecycle gate exists there).

### 5. Handlers

**No new Lambda, no trigger change, no new input/output model.** The two
existing intake handlers (the API-router Lambda's create action and the SQS
consumer) keep their delivered wiring, idempotency keys
(`Idempotency-Key` / natural `externalId`), authN/authZ and events; the only
internal change is the one-kwarg call-site edit in §1 shared by both (one
accept module, §8.2). Events emitted by an accepted lifecycle order: exactly
the existing `galaxy.product-ordering.ProductOrderCreateEvent` (one per
accepted order) and the subsequent state-change events — no new event type.

### 6. Integration and seeded data (HLD Q3)

**No connector, registry, mapping or transport change.** No JSONata templates
(no payload mapping anywhere in this change); the CPQ simulator's target
channel stays configuration (sync REST + async SQS as delivered). The whole
integration delta is **additive seeded data** in two carriers, following the
`AGREEMENT_DEMO_PRODUCT_SPEC_ID` precedent exactly (deterministic UUIDv5 ids
derived the same way in both modules, `ON CONFLICT DO NOTHING` /
`put_*_if_absent` get-or-create seeds, no runtime logic).

#### 6.1 The lifecycle-demo catalog spec (product-catalog seed)

Extend `services/product-catalog/src/product_catalog/seed.py` (`seed()` runs
inside the existing ContentSeed custom resource — **no infra change**, the
same carrier re-seeds idempotently):

| Field | Value |
|---|---|
| spec name (id derivation) | `"product-spec:lifecycle-demo-connectivity"` |
| spec id | `uuid5(SEED_NAMESPACE, <name>)` = **`ee2ff0aa-fe4d-5c52-a316-25bac14436df`** (deterministic; `SEED_NAMESPACE` = `f1a2b3c4-d5e6-4f70-8192-a3b4c5d6e7f8`, the delivered ContentSeed namespace) |
| family_key / family_name | `lifecycle-demo-dia` / `Lifecycle Demo DIA` |
| version_number | `1` |
| name / description | `Enterprise DIA circuit (legacy)` / demo purpose, citing this change |
| lifecycle_status | `active` — **seeded active; the demo/test retires it later** through the delivered TMF620 transition (Studio for the demo, catalog API for smoke) |
| characteristic | `bandwidthMbps`, `integer`, required, cardinality 1..1, constraints `{"minValue": 10, "maxValue": 1000}` — deliberately the same constraint shape as the agreement-demo spec so the spec scenario "min 10, max 1000, value 5000 rejected" maps 1:1 onto the seeded spec; deterministic id `uuid5(SEED_NAMESPACE, "product-characteristic:lifecycle-demo-connectivity:bandwidthMbps")` |

One required characteristic is enough: the rule under test is the version
state, and the templates submit `bandwidthMbps: 1000` (valid) or `5000`
(out-of-range, for the "characteristics still validated" leg).

#### 6.2 CPQ simulator templates (five new `SEED_TEMPLATES` entries)

All five mirror the delivered template shape: `{{externalId}}` external
identifier (owner `cpq-simulator`), one `place` (Site A / `site-a`),
`relatedParty` customer `customer-a` "Acme Enterprises", `billingAccount`
`ba-acme`, requested dates like the delivered templates, and the product
reference `LIFECYCLE_DEMO_PRODUCT_SPEC_ID` = `ee2ff0aa-fe4d-5c52-a316-25bac14436df`
(hard-coded literal + keep-in-sync comment, the `AGREEMENT_DEMO_PRODUCT_SPEC_ID`
pattern), characteristic `bandwidthMbps: 1000`:

| Template id | Item `action` | `orderRelationship` | Leg |
|---|---|---|---|
| `tpl-retired-disconnect` | `delete` | — | accepted lifecycle (disconnect) |
| `tpl-retired-change` | `modify` | — | accepted lifecycle (change) |
| `tpl-retired-new-sales` | `add` | — | rejected new sales |
| `tpl-retired-revision-modify` | `modify` | `[{id: "{{relatedOrderId}}", relationshipType: "supplements"}]` | accepted revision leg |
| `tpl-retired-revision-add` | `add` | same supplements relationship | rejected revision leg |

**D5 decision on the revision pair: dedicated templates** (the HLD left it to
the LLD). Rationale: the revision mechanism's `{{relatedOrderId}}` placeholder
needs a template that carries the `orderRelationship`, and the existing
`tpl-ott-dia-revision` cites `ps-dia`, not the retired spec — reusing it would
exercise the wrong version state.

#### 6.3 CPQ simulator scenario scripts (five new)

**Rename `SEVEN_SCENARIOS` → `SCENARIO_SCRIPTS`** (`simulators/cpq/src/cpq_simulator/domain.py`):
the constant name stops being true at twelve scripts; `SCENARIO_NAMES`,
`validate_scenario_name`, the seed loop and the router's scenario lookup follow
mechanically — no behavior change beyond the closed set growing. (This is the
delivered mechanism for adding scenarios — the `invalid-payload` precedent —
not new machinery.)

| Scenario name | Template | `kind` / `identity` | `requiresRelatedOrderId` | Notes |
|---|---|---|---|---|
| `retired-disconnect` | `tpl-retired-disconnect` | `order` / `new` | false | accepted leg: 201 `acknowledged` |
| `retired-change` | `tpl-retired-change` | `order` / `new` | false | accepted leg |
| `retired-new-sales` | `tpl-retired-new-sales` | `order` / `new` | false | rejected leg — target returns the TMF 400; the simulator records the rejection and does **not** retry (the `invalid-payload` precedent) |
| `retired-revision` | `tpl-retired-revision-modify` | `order` / `new` | **true** | run against the lifecycle order created in the demo (its id is the `{{relatedOrderId}}`) |
| `retired-revision-rejected` | `tpl-retired-revision-add` | `order` / `new` | **true** | rejected revision leg; the original order is untouched |

No injection changes (latency 0, failure rate 0 — deterministic legs).

#### 6.4 Demo / smoke runbook sequence (docs/demo, tech-writer at docs stage)

1. **Retire** the lifecycle-demo spec v1 in Studio (delivered TMF620
   transition `active → retired`). *Retirement is terminal:* re-running the
   demo (or a smoke) finds it already `retired` — the PATCH answers 409 and is
   skipped; every later leg still works. The lifecycle legs are safe in either
   state (`modify`/`delete` are accepted for `active` too), but the
   new-sales leg only demonstrates the rejection **after** retirement — the
   runbook sequences the steps and says so (HLD Risks: demo fragility).
2. `retired-disconnect` → 201 `acknowledged` + exactly one
   `ProductOrderCreateEvent`.
3. `retired-change` → 201 `acknowledged`.
4. `retired-new-sales` → 400 naming item, version, state `retired` and the
   reason; no order stored.
5. `retired-revision` with `relatedOrderId` = the disconnect order's id → 201;
   the original order is unchanged apart from the revision relationship.
6. `retired-revision-rejected` (same related order) → 400; the original order
   is untouched.

Deploy carriers: `Galaxy-dev-ProductCatalog` (its seed custom resource) and
the CPQ simulator (its seed custom resource) re-seed idempotently; then
`Galaxy-dev-ProductOrdering` (the rule). No audience, registry or policy
change anywhere (HLD Migration Plan).

### 7. MCP and agents

**None.** No new MCP tool, no agent change, no gateway change (proposal
scope). The `order-intake` agent's future tool surface is generated from
`product-ordering.yaml`; the §2 description/example edits flow into it on the
next regeneration with **no tool-schema change** (no operation or schema
changed), keeping the agent's view of the create contract accurate.

### 8. UI

**None.** No route, screen, component, live-update channel or authorization
rule changes. Order operations already surfaces intake rejections with their
message (§11 carries the stable substrings the ops view can show verbatim);
the Studio lifecycle screen already performs and shows the retirement the demo
needs.

### 9. Security and IAM

**No policy, secret, audience or permission change — the delta is small
(HLD › Security):**

- The rule executes inside the existing accept path behind the same authN
  (Cognito JWT / IAM-only queue) and fail-closed Cedar `manageProductOrder`;
  the relaxation widens what existing principals MAY submit, granting no
  principal anything new.
- The `action` feeding the rule is the closed Pydantic `Literal` enum on the
  create payload (rejecting unknown values at the boundary) — the rule cannot
  be steered by an unvalidated value.
- The 400 message carries catalog identifiers only (item index, spec/version
  id, lifecycle state) — no customer data, no secrets; redaction filters
  unchanged. Data classification unchanged.

### 10. Configuration

**No new environment variables, SSM parameters or feature flags.** The seeds
ride the existing ContentSeed (product-catalog) and simulator seed
(custom-resource) carriers; the rule is unconditional code, not a toggle (a
flag would contradict the human decision — the rule IS the decided behavior).

### 11. Error model

One new rejection, delivered shape (HLD D2 — no new error code; the reason is
carried in the message, as the delivered draft/test rejection already carries
its state):

| Condition | Status | `reason` | Message content | Change |
|---|---|---|---|---|
| `add`/`noChange` item cites a `retired` version | 400 | `InvalidInput` | item, version id, state `retired`, "retired versions are not available for new sales (item action '…')" | **new** |
| any action cites `draft`/`test` | 400 | `InvalidInput` | unchanged (byte-identical) | none |
| version does not exist | 400 | `InvalidInput` | unchanged | none |
| version-string mismatch | 400 | `InvalidInput` | unchanged | none |
| characteristic violates constraints (incl. on retired refs) | 400 | `InvalidInput` | unchanged | none |
| catalog unreadable | 503 | (delivered `CatalogUnavailable` posture) | unchanged | none |

**Async mapping (free, unchanged):** the rejection is a `TmfApiError` with
status 400 ∈ `PERMANENT_STATUSES`, so the consumer's delivered
`domain.is_permanent` path classifies it **permanent**: structured log
`outcome=rejected-permanent` + the metric dimension, message acked, never
redelivered, DLQ untouched (AGENTS.md §2.4 layered retry: a permanent 400 is
never retried). **Idempotent re-rejection:** a failed command does not consume
its idempotency key, and re-validation of the identical payload is
deterministic — the same 400 body comes back, no order created (spec scenario
"the original rejection result is returned again"; HLD Risks: equivalence is
observable-outcome-based, not stored-rejection replay). **Downstream errors:**
no mapping changes — this rule consumes only the catalog's own read result.

### 12. Test design hooks (HLD Q4, Q5)

**HLD Q5 confirmed:** the delivered consumer already logs and metrics-dimensions
every permanent rejection (`outcome=rejected-permanent`,
`consumer.py`); the new 400-class rejection rides that exact path — **no new
metric, dimension or log field**.

**Traceability matrix — all 12 product-ordering delta scenarios + the 1
product-catalog ADDED scenario** (the HLD's "13" = these; the first three are
re-pinned delivered behavior, the rest are new):

| # | Spec scenario | Automated test (level — file) |
|---|---|---|
| PO-1 | unknown version rejected | delivered unit/accept test (re-run; message pinned in accept layer) |
| PO-2 | invalid characteristic rejects whole order | delivered accept test (re-run) |
| PO-3 | `draft` version rejected | delivered `test_non_active_version_is_400_naming_the_state` (re-run) + new matrix pins the draft/test message byte-identical |
| PO-4 | disconnect (`delete`) + retired accepted | unit: domain matrix retired×delete passes · accept integration (fake catalog): 201 `acknowledged`, usage row, exactly one outbox `ProductOrderCreateEvent` · e2e: `retired-disconnect` scenario |
| PO-5 | change (`modify`) + retired accepted | same triple for `modify`; "retired reference retrievable" — GET the accepted order, item cites the retired version |
| PO-6 | new-sales (`add`) + retired rejected with reason | unit: 400 + stable substrings (§1) · accept integration: nothing stored (no order, no usage row, no outbox) · e2e: `retired-new-sales` |
| PO-7 | `noChange` + retired rejected | unit: retired×noChange 400 · accept integration |
| PO-8 | one offending item rejects the whole order | accept integration: item[0] `modify`-retired ∥ item[1] `add`-retired → 400 naming `productOrderItem[1]`; zero orders/usage/outbox rows |
| PO-9 | retired version's characteristics still validated | accept integration: retired version, `bandwidthMbps` 5000 > 1000 → 400 naming item + characteristic |
| PO-10 | revision `modify`-onto-retired accepted | accept integration (orderRelationship path): 201, references the original, original unchanged apart from the relationship |
| PO-11 | revision `add`-onto-retired rejected | accept integration: 400 naming item + state; original order unchanged |
| PO-12 | async intake applies the same rule; re-submission returns the original rejection | consumer integration: same payload over the SQS record → permanent 400 logged `outcome=rejected-permanent` + acked, no order; re-send with the same key/`externalId` → same 400 body, no order |
| PC-1 | retired version remains readable with state exposed | **catalog pinning regression test (D3)** — product-catalog: transition a spec to `retired` via the delivered PATCH, then GET it (auth-only): 200, full stored content unchanged, `lifecycleStatus` `retired` |

Supporting test hooks:

- **Domain rule matrix (unit, `test_product_ordering_domain.py`):** every
  state × action combination — `active`×4 pass; `retired`×{modify,delete} pass;
  `retired`×{add,noChange} 400 with the §1 substrings; `draft`/`test`×4 400
  with the byte-identical message; version-string check on a retired+modify
  ref still rejects on mismatch.
- **Contract tests:** Schemathesis against the updated
  `product-ordering.yaml` (the new `retiredNewSalesVersion` example must match
  the delivered error shape); cpq simulator contract test — `GET /scenarios`
  returns the twelve names and the config schema accepts them (the §2 enum
  edits).
- **Seed tests:** `test_product_catalog_seed.py` gains the lifecycle-demo spec
  (deterministic id, active v1, characteristic constraints, idempotent
  re-run); cpq seed test gains the five templates/scenarios (get-or-create).
- **Dev smoke / e2e:** the §6.4 sequence — retire via the catalog API (or
  Studio), run the five scenarios, assert 201/400 bodies and the event.
  Integration tests that must not depend on demo state inject the retired
  version through the delivered fake-catalog pattern (the delivered accept
  tests already build version fixtures with any `lifecycle_status`).

### 13. Answers to the HLD's "For detailed design" questions

| HLD question | Answer |
|---|---|
| 1. Domain rule shape (signature, message wording, draft/test byte-identity) | §1 — `action: str` kwarg + `_RETIRED_LIFECYCLE_ACTIONS`; exact new message pinned; draft/test branch untouched |
| 2. Contracts (product-ordering description edits; does product-catalog state the rule; lint) | §2 — 4 description/example edits; the catalog contract states it in exactly one `info.description` sentence (edited); all Redocly-clean; no schema/operation/AsyncAPI change |
| 3. Seeds (spec id/name, template payloads, scenario names, revision-pair choice) | §6 — `ee2ff0aa-fe4d-5c52-a316-25bac14436df` / `product-spec:lifecycle-demo-connectivity`; five templates + five scenarios; revision pair gets **dedicated templates** (D5 choice); `SEVEN_SCENARIOS` → `SCENARIO_SCRIPTS` |
| 4. Tests (13-scenario traceability + catalog pinning regression) | §12 — full matrix PO-1…PO-12 + PC-1 |
| 5. Async observability (rejected-permanent suffices?) | §11/§12 — confirmed; delivered `outcome=rejected-permanent` log + metric dimension, no new metric |