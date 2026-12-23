# Proposal

## Why

Product specifications are retired as products evolve, yet the installed base keeps running those products for years — and enterprise managed-service orders are long-lived, often amended or disconnected well after a catalog version is retired. The delivered platform currently rejects **any** order citing a non-`active` version (blanket 400), so a legitimate change or disconnect order against the installed base fails even though the retired version's definition is immutable, complete and still readable. Stakeholder requirement OM-CAT-18 recorded this as divergence D2; the human decided it on 2026-12-12: **retired versions are accepted for change/disconnect lifecycle actions but remain blocked for new sales.**

## What Changes

- **BREAKING (behavioral refinement, intentional):** the blanket "version must be `active`" rule at order intake is refined. An order item whose TMF622 `action` is `modify` or `delete` (a lifecycle action against the installed base) MAY reference a product specification version in state `retired`; such items are accepted and validated like any other.
- New-sales items — `action` `add` or `noChange` — citing a `retired` version are still rejected, with a TMF-shaped 400 that names the item, the version, its state and the reason (retired versions are not available for new sales).
- Item characteristics on a `retired` version reference continue to be validated against that version's stored typed constraints (retired versions are immutable and their definitions remain readable).
- All-or-nothing order acceptance is preserved: if any single item fails the rule, the whole order is rejected and nothing is stored.
- The product-catalog spec sentence "only versions in state `active` MAY be referenced by orders" is modified to state the per-action reference rule, so the two capability specs stay consistent; retired versions remain readable and expose their `lifecycleStatus` so order intake can enforce the rule.
- Rules apply identically to sync and async intake and to revisions (a revision that modifies an item onto a retired version is accepted; a revision that adds a new-sale item onto a retired version is rejected, leaving the original order unchanged).

## Capabilities

### New Capabilities

- none

### Modified Capabilities

- `product-ordering`: the requirement "Orders are validated against the published catalog version they reference" changes from "the referenced version MUST be `active`" to the per-action rule: `retired` is acceptable only for `modify`/`delete` items; `add`/`noChange` and `draft`/`test` references are rejected as today.
- `product-catalog`: the requirement "Product specification lifecycle transitions are enforced" changes its reference sentence — retired versions may be referenced only by lifecycle order items (`modify`/`delete`), never by new-sales items.

## Impact

- **Contracts:** `contracts/openapi/product-ordering.yaml` — the create/revised-error descriptions for catalog validation and, if the rejection reason is surfaced as a distinct error code, the TMF `Error` shape for the retired-new-sales rejection (design decides). No new resources, no AsyncAPI change: accepted lifecycle orders publish exactly the existing `ProductOrderCreateEvent` / `ProductOrderStateChangeEvent` events.
- **Data:** no schema change. Retired versions are already stored and readable; the usage seam rows written at acceptance need no new shape.
- **Services:** `services/product-ordering` intake validation (the version-state check becomes action-aware); `services/product-catalog` needs no behavior change beyond what it already exposes (lifecycle status on read) — only its spec text is clarified.
- **Simulators:** the CPQ simulator gains a scenario that submits a lifecycle order citing a retired catalog version (accepted) and one that cites the same version for new sales (rejected), so the demo needs no hand-crafted payloads.
- **UIs / agents:** none. Order operations already shows intake rejections with their reason; no new screen or MCP tool.
- **Events:** unchanged — no new event types.

## Out of scope

- Retiring products automatically, re-activating retired versions, or retiring whole specification families (lifecycle transitions are untouched).
- The lifecycle action set itself (move, suspend/resume, soft disconnect, installed-base reads — changes 11/12 in the consolidation roadmap); this change only fixes *which catalog versions* those orders may cite.
- Decomposition/fulfillment behavior for retired references: orchestration and service catalog keep consuming whatever version the order cites, exactly as for active ones.
- Effective dates, environment promotion and reference data (changes 21/22 in the catalog cluster).
- Billing/charge behavior for lifecycle orders against retired products (billing-bridge decides charge start/stop from its own contracts).

## Assumptions

- "Lifecycle order" is decided per **order item** by the TMF622 `action` field (`add | modify | delete | noChange`), which the delivered create contract already requires — no new order-level flag is introduced. An order may mix lifecycle and unchanged items; it is lifecycle-citable per item.
- `noChange` items are treated like new sales for the retired rule: a `noChange` reference to a retired version is rejected. (Rationale: `noChange` conveys no installed-base work, and the human decision names change/disconnect actions specifically.)
- `draft` and `test` versions remain rejected for **all** actions — the relaxation is only for `retired`.
- Characteristic and version-string validation are unchanged: a retired version's stored constraints still apply, and a version-string mismatch is still a rejection.
- Rejection is synchronous and terminal for that submission: the 400 names the reason, no order is stored, and the idempotency semantics (duplicate re-submission returns the original result, including the rejection) apply as delivered.
- The product-catalog requirement text touched here ("only versions in state `active` MAY be referenced by orders") is inside the requirement "Product specification lifecycle transitions are enforced", which the concurrent catalog-cluster changes (#21 effective dates/promotion, #22 reference data) may also modify; this change edits only the reference sentence and is coordinated on the board.

## Demo story

A viewer retires a connectivity product spec version in Studio, then submits from the CPQ simulator (i) a **disconnect** order — item `action: delete` — citing that retired version: it is accepted, reaches `acknowledged`, publishes `ProductOrderCreateEvent`, and is trackable like any order; (ii) a **change** order — `action: modify` — citing the same version: also accepted. Then (iii) a new-sales order — `action: add` — citing the same retired version: it is rejected with a 400 that names the item, the version, its `retired` state and the reason. The same pair shown as a revision of an in-flight order completes the story: modify-onto-retired accepted, add-onto-retired rejected with the original order untouched.