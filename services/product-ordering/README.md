# `services/product-ordering` — the product-ordering component (TMF622 order intake)

The Galaxy TMF622 order-intake edge (change `add-product-ordering`, change 4
of the order-walking-skeleton initiative): enterprise `ProductOrder` resources
arrive from the CPQ simulator over **sync REST and an async SQS channel that
share one idempotent handler**, are validated against the **published product
catalog** (active versions + typed characteristic constraints), and are tracked
through the full TMF622 state machine — progression, cancellation, revisions
(supplements) and item relationships — with every state change published as an
event through the transactional outbox. Change 5 (service-ordering) consumes
`ProductOrderCreateEvent` to decompose; change 6 (orchestration) drives state
progression through the status-report seam.

Change `add-intake-routing-and-agreement` extends the edge with
**complexity-first intake routing** (a product-ops rule set decides the intake
path of a submission; mis-routed orders are rejected with a reason), the
**agreement path** (a TMF651 Agreement read from a registered agreement system
at intake, with verification and **contracted-value validation**) — see
[Intake routing and the agreement path](#intake-routing-and-the-agreement-path-add-intake-routing-and-agreement).

Change `allow-retired-versions-for-lifecycle-orders` refines the catalog
validation's version-state check into the **action-aware version-state rule**:
a `retired` product-specification version is accepted for `modify`/`delete`
lifecycle items (the installed base keeps running retired products) and
rejected with a reason-naming TMF 400 for `add`/`noChange` new-sales items —
see [The action-aware version-state rule](#the-action-aware-version-state-rule-allow-retired-versions-for-lifecycle-orders).

Change `add-installed-base-read-and-adopt` adds **lifecycle installed-base
validation**: TMF622 orders whose items carry `action: modify | delete` must
reference an installed-base entry that exists and is `active` — read live from
the assigned source of truth through [inventory-sync](../inventory-sync/README.md)
at intake, on both entries over the one idempotent handler — see
[Lifecycle installed-base validation](#lifecycle-installed-base-validation-add-installed-base-read-and-adopt).

Change `add-four-date-model` adds the **committed (FOC) completion date**:
`expectedCompletionDate` on the ProductOrder (merge-patchable while
`acknowledged` or `inProgress`, exposed on every read), the
`ProductOrderAttributeValueChangeEvent` published once per date-changing patch,
and the dedicated Cedar action `setProductOrderCommitmentDate` for order
operations — see
[The four-date model: committed date and attribute-change event](#the-four-date-model-committed-date-and-attribute-change-event-add-four-date-model).

Change `add-project-hierarchy-model` adds the **release-driven project
hierarchy**: every order is classified at intake (`orderClassification`), an
agreement-path order with no parent/project reference is the project's
**umbrella** order whose state **rolls up from its child orders** (two
internal-only transitions on the TMF622 state machine), and **child orders**
carry the agreement, parent-order and project references and target only
**released** sites of their project — see
[Project hierarchy model](#project-hierarchy-model-add-project-hierarchy-model).

Change `scope-order-reads-to-assigned-customers` makes every product-order read
**policy-decided, fail-closed and customer-scoped**: a caller holding
`customerProjectManager` or `programManager` and none of `admin`,
`orderOperations`, `integrationEngineer` or `internalReadOnly` reads only
orders of assigned customers, and page totals and the `state` filter count only
visible orders — see
[Order-read authorization and customer scoping](#order-read-authorization-and-customer-scoping-scope-order-reads-to-assigned-customers).

Contracts: [`contracts/openapi/product-ordering.yaml`](../../contracts/openapi/product-ordering.yaml)
1.5.0 (the API — 1.5.0 adds `403`/`503` TMF `Error` responses and the
policy/scoping rules to the four read operations only) and
[`contracts/asyncapi/product-ordering.yaml`](../../contracts/asyncapi/product-ordering.yaml)
1.1.0 (the five event types — the parent roll-up rides the existing
`ProductOrderStateChangeEvent`; no new event type). Spec deltas:
[`openspec/changes/archive/2026-12-06-add-product-ordering/specs/product-ordering/spec.md`](../../openspec/changes/archive/2026-12-06-add-product-ordering/specs/product-ordering/spec.md)
(12 requirements / 36 scenarios; delivered behavior now in
[`openspec/specs/product-ordering/spec.md`](../../openspec/specs/product-ordering/spec.md)) and
[`openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/specs/product-ordering/spec.md`](../../openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/specs/product-ordering/spec.md).
Design: [`openspec/changes/archive/2026-12-06-add-product-ordering/design.md`](../../openspec/changes/archive/2026-12-06-add-product-ordering/design.md)
and [`openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/design.md`](../../openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/design.md).

## Resources — the 20-operation API surface

Base path `/tmf-api/productOrderingManagement/v5`, dispatched by the single
Lambda entry point `product_ordering.router.handler` (an unknown route gets a
TMF-shaped 404). **Galaxy extensions** (not published TMF622 operations) are
marked.

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listProductOrder` | `GET /productOrder` (`offset`/`limit`, `fields=`, filter `state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProductOrderData` on `ProductOrderCollection` (fail closed; customer-scoped — see below) |
| `createProductOrder` | `POST /productOrder` → `201` + `Location` (the sync entry; the async SQS entry runs the same accept module) | **required** | `manageProductOrder` |
| `getProductOrder` | `GET /productOrder/{id}` | n/a (read) | `readProductOrderData`: `ProductOrderCollection` gate + `ProductOrder` record with the order's effective customer references (fail closed) |
| `updateProductOrder` | `PATCH /productOrder/{id}` (`application/merge-patch+json`, closed patchable allowlist) | optional | field-scoped: `setProductOrderCommitmentDate` when the patch carries `expectedCompletionDate`; `manageProductOrder` for any other patchable field (a mixed patch needs both) |
| `reportFulfillmentStatus` | `POST /productOrder/{id}/fulfillmentStatusReport` (**Galaxy extension**) | **required** | `manageProductOrder` |
| `holdProductOrder` | `POST /productOrder/{id}/hold` (**Galaxy extension**) | optional | `manageProductOrder` |
| `unholdProductOrder` | `POST /productOrder/{id}/unhold` (**Galaxy extension**) | optional | `manageProductOrder` |
| `createProductOrderItemRelationship` | `POST /productOrder/{id}/productOrderItemRelationship` (**Galaxy extension path**) | **required** | `manageProductOrder` |
| `listProductOrderItemRelationship` | `GET /productOrder/{id}/productOrderItemRelationship` (filter `productOrderItemId`, matches from either side) | n/a (read) | `readProductOrderData`: `ProductOrderCollection` gate + `ProductOrder` record on the parent order (fail closed) |
| `createCancelProductOrder` | `POST /cancelProductOrder` → `201` + `Location` + `X-ProductOrderState` | **required** | `manageProductOrder` |
| `getCancelProductOrder` | `GET /cancelProductOrder/{id}` (includes the `pastPonrReport`) | n/a (read) | `readProductOrderData`: `ProductOrderCollection` gate + `ProductOrder` record on the parent order (fail closed) |
| `listIntakeRoutingRule` | `GET /intakeRoutingRule` (`offset`/`limit`, `fields=`, filters `enabled`/`targetPath`; stored evaluation order) | n/a (read) | auth-only |
| `createIntakeRoutingRule` | `POST /intakeRoutingRule` → `201` + `Location` (**Galaxy extension** — closed payload, save-time condition validation) | **required** | `manageIntakeRules` |
| `getIntakeRoutingRule` | `GET /intakeRoutingRule/{id}` | n/a (read) | auth-only |
| `updateIntakeRoutingRule` | `PATCH /intakeRoutingRule/{id}` (`application/merge-patch+json`, closed allowlist — the disable / re-threshold / reorder surface) | optional | `manageIntakeRules` |
| `listContractedValueValidationRule` | `GET /contractedValueValidationRule` (`offset`/`limit`, `fields=`, filter `enabled`) | n/a (read) | auth-only |
| `createContractedValueValidationRule` | `POST /contractedValueValidationRule` → `201` + `Location` (**Galaxy extension** — closed payload, selector/pairing validation) | **required** | `manageIntakeRules` |
| `getContractedValueValidationRule` | `GET /contractedValueValidationRule/{id}` | n/a (read) | auth-only |
| `updateContractedValueValidationRule` | `PATCH /contractedValueValidationRule/{id}` (merge-patch, closed allowlist) | optional | `manageIntakeRules` |
| `listAuditRecord` | `GET /auditRecord` (**Galaxy extension** — read-only entity audit trail; write methods → TMF-shaped 405) | n/a (read) | `viewProductOrderData` (fail closed) |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (a post-query projection allow-list — it never reaches the SQL text;
an unknown attribute → 400), `PATCH` with `application/merge-patch+json`, the
TMF `Error` schema on every failure, and `X-Correlation-Id` (a substitution
rule — a malformed value is replaced, never rejected, so no `maxLength` is
declared).

**Closed payloads** (threat-model T-5/T-6): the create payload is closed
(`additionalProperties: false`) against `{externalId, description, category,
priority, requestedStartDate, requestedCompletionDate, productOrderItem,
place, relatedParty, billingAccount, orderRelationship, agreementReference,
parentOrderReference, projectReference}`
+ the optional `@type` — `state`, `id`, `href`, `creationDate`, `intakePath`,
`contractedValueValidation`, `orderClassification` (server-assigned at
acceptance) or any other key → 400 naming the key. The PATCH
payload is closed against the patchable allowlist `{description,
category, priority, requestedStartDate, requestedCompletionDate,
expectedCompletionDate, place, relatedParty, billingAccount}` (`null` → 400) —
`agreementReference`, `intakePath`, `contractedValueValidation`,
`orderClassification` and the hierarchy references are **not** patchable. The
cancel payload is closed against
`{productOrder, cancellationReason, requestedCancellationDate}`.

## Domain model

- **State machine** (design › D5; extended by `add-project-hierarchy-model`):
  one `ALLOWED_TRANSITIONS` map over the full
  11-state set (`pending`, `held`, `acknowledged`, `inProgress`,
  `assessingCancellation`, `pendingCancellation`, `partial`, `completed`,
  `failed`, `rejected`, `cancelled`); every state mutation goes through it, a
  disallowed transition is a TMF `409` (`StateConflict`) with state unchanged
  and **no event**. The umbrella roll-up adds exactly two **internal-only**
  transitions — `acknowledged → failed` and `inProgress → cancelled`
  (`ALLOWED_ROLLUP_TRANSITIONS`, design › Workflows › roll-up applier): a
  roll-up may apply them without a 409, but a **command-driven** transition to
  either target still rejects `409 StateConflict` (the exceptions are never
  command-settable; the roll-up state is never settable through an update).
  Final states (`partial`, `completed`, `failed`, `rejected`,
  `cancelled`) have no outgoing edges. **No aging, TTL or closure logic exists
  anywhere** — the order tables carry no TTL and no component computes age, so
  an order open for more than 12 months stays valid by construction (the
  1-year rollover guard is a plan-item concern, change 6).
- **Acceptance** (design › §3.4; extended by `add-intake-routing-and-agreement`
  and `add-installed-base-read-and-adopt`):
  boundary validation → natural-key extraction → revision guard → **routing
  evaluation (pure, first — a mis-routed order is rejected before any read)** →
  catalog validation (all items, **before any write**) → **iff the order has ≥ 1
  item with `action: modify | delete`: lifecycle installed-base validation** →
  **iff the order carries an `agreementReference`: agreement read +
  contracted-value validation** → one DSQL transaction (order `acknowledged` +
  items + item relationships + `product_spec_usage` rows + revision row +
  outbox) → post-commit publish → `201` + `Location`.
- **Catalog validation** (design › D4; the version-state check is
  **action-aware** — `allow-retired-versions-for-lifecycle-orders`): every
  item's referenced product specification version must exist, its state must
  pass the [action-aware version-state rule](#the-action-aware-version-state-rule-allow-retired-versions-for-lifecycle-orders)
  (`active` for any action; `retired` only for `modify`/`delete`), the
  reference's version string must match, and characteristics must satisfy the
  version's typed constraints (required, valueType, cardinality, allowedValues,
  min/max) — each violation is a 400 naming the item and reason, nothing
  stored. The catalog is read over REST with the component's own M2M token (one
  GET per distinct referenced version, 60 s per-environment cache keyed by
  version id, negative results never cached, no in-path retries); catalog
  unreachable/5xx → `503` `CatalogUnavailable`, nothing stored (the sender
  retries with the same key); a catalog 404 means the version does not exist →
  400.
- **Status reports** (design › D6, the Galaxy-extension endpoint): a closed
  payload `{signal, pastPONR?, pastPonrDetails?}` mapped to order states in
  the domain layer (`firstActivity` → `inProgress`; `workComplete`/`workFailed`/
  `workPartial` → `completed`/`failed`/`partial`; `informationRequired` →
  `pending`; `informationProvided` → `inProgress`; `orderRejected` →
  `rejected`; `workMustStop`/`assessmentComplete`/`cancellationConfirmed` drive
  the cancellation flow). A report whose mapped transition is not allowed —
  including **any state-changing report while `held`** — is a 409. Idempotent:
  a redelivered report (same key) returns the original result, no second state
  change, no second event.
- **PONR** (design › D7): `pastPONR` is an orthogonal **fact**, never a
  decision. When `true` it requires an active cancellation (else 409) and is
  attached to the cancellation record (`pastPonrReport`, retrievable via
  `GET /cancelProductOrder/{id}`) for follow-on handling — a
  `cancellationConfirmed` report carrying it does **not** move the order to
  `cancelled`. The PONR decision belongs to orchestration (change 6).
- **Cancellation** (design › D7): `POST /cancelProductOrder` creates a
  cancellation record and moves the order — `acknowledged` (no fulfillment
  work) → `cancelled` immediately; `inProgress` → `pendingCancellation` (or
  `assessingCancellation` via the `workMustStop` signal when work must first be
  stopped); final state or an active cancellation → 409. Downstream confirms
  via the `cancellationConfirmed` status report.
- **Revisions** (design › D8): a create carrying
  `orderRelationship[].relationshipType: "supplements"` is a new `ProductOrder`
  referencing the original — validated exactly like a new order; a
  final-state original → 409; the relationship is retrievable from both orders
  (the original's read synthesizes the reverse `supplementedBy` entries). The
  original is never mutated in place.
- **Item relationships** (design › D9): TMF622 `productOrderItemRelationship`
  resources — declared nested at order creation (pure TMF622 v5) or via the
  marked Galaxy-extension sub-resource. Both items must exist **in the same
  order** (else 400 naming the item); a duplicate pair + type → 409
  `AlreadyProcessed`; the list filter matches from either side.

## The action-aware version-state rule (allow-retired-versions-for-lifecycle-orders)

Enterprise orders stay open for months — and can exceed 12 months — while
product-specification versions are retired as products evolve. The version-state
check in catalog validation (`domain.validate_item_version`, the single
version-state gate in the platform) is therefore **action-aware**: it keys on
the item's already-validated closed TMF622 `action` (`add | modify | delete |
noChange`).

| `lifecycleStatus` | item `action` | outcome |
|---|---|---|
| `active` | any | state check passes → the version-string check still applies (unchanged) |
| `retired` | `modify`, `delete` | state check passes → the version-string check still applies (**lifecycle action against the installed base**) |
| `retired` | `add`, `noChange` | **400** `InvalidInput` — message names the item, the version id, the state `retired` and the reason: *"retired versions are not available for new sales (item action '…')"* |
| `draft`, `test` | any | **400** `InvalidInput` — message **byte-identical to the delivered rejection** (the contract's `nonActiveVersion` example pins it) |

- **One rule, inherited everywhere:** the predicate runs inside the accept
  loop's all-items-before-any-write step, which the sync REST entry, the async
  SQS consumer and revision creates all share — all three legs inherit the rule
  with zero additional code. **All-or-nothing is preserved:** one offending
  item rejects the whole order and nothing is stored (no order, no usage row,
  no outbox row, no event).
- **Characteristics of a retired version are still validated** against its
  stored typed constraints (retired versions are immutable and their
  definitions remain readable); a version-string mismatch on a retired
  reference is still a 400.
- **Revisions:** a revision `modify`-ing an item onto a retired version is
  accepted (the original unchanged apart from the revision relationship); a
  revision `add`-ing a new-sale item onto a retired version is rejected with
  the original untouched — structural (rejection precedes any write), not a
  special case.
- **Async:** the rejection is a 400 ∈ permanent statuses — the consumer logs
  `outcome=rejected-permanent` and acks (never redelivered, DLQ untouched); a
  re-submission of the identical payload is deterministically re-rejected with
  the same body. No new metric, dimension or log field.
- **No new surface:** no new error code (the reason rides the TMF `Error`
  message), no new event type (accepted lifecycle orders publish exactly the
  existing `ProductOrderCreateEvent`), no schema change, no feature flag.
- Demo:
  [`docs/demo/allow-retired-versions-for-lifecycle-orders.md`](../../docs/demo/allow-retired-versions-for-lifecycle-orders.md);
  dev e2e: `tests/integration/test_retired_versions_dev.py`.

## Intake routing and the agreement path (add-intake-routing-and-agreement)

Complexity-first routing: the intake path (transactional vs agreement) of a
submitted order is decided by a **product-ops rule set**, and agreement-path
orders are read against a TMF651 agreement at intake. Design decisions D9
(first-match-wins), D11 (idempotency split), D13 (failure mapping), D14
(reference is the trigger), D16 (item matching); ADRs
[0018 — hub invoke path-parameter substitution](../../docs/adr/0018-hub-invoke-path-parameter-substitution.md)
and [0019 — routing-rule conditions](../../docs/adr/0019-intake-routing-rule-conditions.md).

### Intake routing rules (design › D4/D8/D9, ADR-0019)

- **The shipped default rule set** is seeded as DSQL data (the
  service-catalog `ContentSeed` pattern — deterministic UUIDv5 ids,
  `ON CONFLICT DO NOTHING`, `seeded = true`; re-seeding never clobbers a
  product-ops edit): five routing rules, all `targetPath: agreement` —
  custom product, custom SOW, build-required dedicated connectivity,
  staggered/customer-driven site dates (item-characteristic conditions) and
  **site count** (`siteCount gt 10`, the threshold re-settable via PATCH);
  two contracted-value validation rules — `itemQuantity` ≤
  `agreementItemQuantity` and `requestedCompletionDate` ≤
  `agreementPeriodEnd`.
- **Condition vocabulary** (v1.0, restricted typed predicates — no
  free-form expressions, no code): fields `productSpecification.id`,
  `itemCharacteristic.<name>`, `siteCount`, `requestedStartDate`,
  `requestedCompletionDate`; operators `eq`, `in`, `between`, `gt`, `gte`,
  `lt`, `lte`. Unknown field / bad operator / type-mismatched value /
  `targetPath` outside `{transactional, agreement}` → `400 InvalidInput`
  naming the field, rule set unchanged (save-time validation on create and
  PATCH).
- **Evaluation** (`routing.py` — one shared pure, dependency-free module):
  enabled rules in stored order (`priority` ASC, `created_at` ASC), implicit
  AND within a rule, **first-match-wins** — the first matching rule's
  `targetPath` is the required path; no match → default `transactional`.
  Pure: no I/O, no catalog read, no clock — so a mis-routed order is
  rejected before any catalog or agreement read.
- **Mis-routed rejection:** a transactional order (no `agreementReference`)
  that matches a rule requiring the agreement path is rejected `400
  IntakeRoutingRejected` naming the fired rule — over **sync, async and
  revision** entries; no order is created. The sync entry **returns** the 400
  so `@idempotent` persists it: a re-submission with the same key replays the
  **original rejection** (D11). The async entry logs the rejection and acks
  (permanent). Accepted orders record `intakePath` (server-assigned;
  `agreement` iff a reference is carried, D12/D14).
- **Rule changes take effect for subsequent submissions with no redeployment**
  and never alter accepted orders: disable (`enabled: false`), re-threshold
  (`condition`), reorder / override (`priority` — first-match-wins changes
  with it), create. There is no delete — disabling is the removal.
  Configuration runbook:
  [`docs/runbooks/intake-routing-and-agreement.md`](../../docs/runbooks/intake-routing-and-agreement.md).

### Agreement path — TMF651 read + contracted-value validation (design › D13/D14/D16)

The agreement reference is a **declared extension** `agreementReference`
(`{id, href, @type: AgreementRef}`) on the ProductOrder — TMF622 v5 has no
native agreement field. **Carrying the reference is the trigger** (D14): the
agreement read + validation run iff the order carries one, regardless of any
rule match; the rules' job is rejecting mis-routed reference-less orders.

- **The read** (`agreement.py`) goes through the integration-hub `/invoke`
  seam (D5): `systemId` = `GALAXY_AGREEMENT_SYSTEM_ID` (the `agreement-system`
  registry entry), operation `getAgreement`, payload `{agreementId}` — the
  hub substitutes the `{id}` path parameter (ADR-0018) and `GET`s the TMF651
  Agreement. The platform resolves by `agreementReference.id` **only** — the
  `href` is never fetched.
- **Verification** after `completed`: exists, `status == "active"`, and the
  order's customer `relatedParty` ids an `engagedParty` — each failure a
  `400 AgreementVerificationFailed` naming the reason, nothing stored.
- **Contracted-value validation** (`validation.py`): active validation rules
  in `priority` order; order items matched to agreement items by
  `productSpecification.id` (D16 — an order item with no matching agreement
  item is a violation); `orderedValue comparison contractedValue` for
  `lte`/`gte`/`eq`/`between`/`in`. **All** violations are collected and the
  order rejected `400 ContractedValueViolation` enumerating each (item,
  ordered value, contracted value); incomparable/type-mismatched values (incl.
  mixed datetime awareness) are violations — fail closed, never a silent
  pass. On success the **passing checks are recorded** on the order
  (`contractedValueValidation` — `{validatedAt, agreementId, checks[]}`).
- **Failure mapping** (D13): hub `failed` + retryable (timeout, 5xx, 429,
  connection error, rate limit) or a malformed agreement payload or a
  registry/configuration fault → `503 AgreementSystemUnavailable`, **nothing
  stored and the idempotency key not consumed** (a 503-retry with the same
  key creates exactly one order). Hub `failed` + non-retryable `target-4xx`
  (incl. the unknown-agreement 404) → `400 AgreementVerificationFailed`. The
  agreement system's response body and internal detail never appear in a TMF
  message.

## Lifecycle installed-base validation (add-installed-base-read-and-adopt)

Changes to **live** services (change, move, suspend/resume, disconnect) arrive
as TMF622 orders whose items carry `action: modify | delete`. Such an item is a
**lifecycle item** and MUST carry an `installedBaseReference` (the declared
Galaxy extension `{id, inventoryType}` — contract 1.3.0, the
`agreementReference` precedent): the platform reads the referenced entry **live
from the assigned source of truth** at intake and validates it against reality
— a stale or empty installed base is never accepted as validation input.

- **Pipeline position:** routing → catalog → **lifecycle installed-base** →
  agreement → transaction. The step runs **only** when the order has ≥ 1 item
  with `action: modify | delete` (`add`/`noChange`-only orders skip it entirely
  — new-sale intake pays no extra hop), after catalog validation and **before
  any write**. Revisions (`supplements`) are gated identically through the
  shared core.
- **The client** (`installed_base.py`, mirrors `agreement.py`):
  `InstalledBaseClient.read_by_id(entry_id, inventory_type)` →
  `GET {GALAXY_INVENTORY_SYNC_API_URL}/tmf-api/inventorySyncManagement/v5/
  installedBase/{type}Inventory/{entry_id}` with the component's M2M bearer
  (its client id joins inventory-sync's audience), `X-Correlation-Id`, **no
  redirects**, timeout `GALAXY_INVENTORY_READ_TIMEOUT_S` (default 10 s — a
  hanging read fails intake cleanly, it never stalls). Pydantic v2 validation
  at the boundary (a malformed entry → fail-closed 503); the read is **by id
  only** — the entry's `href` is never fetched, and the id is percent-encoded
  into the path (RC-IB-2 fix).
- **Per-item validation** (sequential; the first failure rejects the **whole
  order** — no order is created and the `Idempotency-Key` is **not consumed**):

  | inventory-sync outcome | product-ordering result |
  |---|---|
  | item carries no `installedBaseReference` | `400 InstalledBaseValidationFailed` naming the item (no read needed) |
  | 200, entry state `active` (product `status` / service `state` / resource `usageState`) | validated — accept |
  | 200, entry in another state | `400` naming the item, the entry **and its state** (e.g. `terminated`) |
  | 404 (the source gave a definitive verdict) | `400` naming the item + the unknown entry |
  | 400 `NoSourceOfTruthAssigned` (platform configuration fault) | `503 InstalledBaseUnavailable` naming the type — fail closed, never the sender's fault |
  | 503 / any other non-2xx / transport failure / malformed entry | `503 InstalledBaseUnavailable` (transient) |

  Error bodies name the item, the entry and the reason class only — never the
  target's response body (TM-20 leak test).
- **Both entries, one idempotent handler:** the validation step lives inside
  the delivered `_accept` core, so the sync entry and the async consumer run it
  identically. Async classification: a 400 `InstalledBaseValidationFailed` is
  **permanent** (logged + acked; a duplicate key over either entry replays the
  original rejection); a 503 `InstalledBaseUnavailable` is **transient**
  (batch-item failure → redelivery → DLQ after 5). A retry with the same key
  after recovery creates **exactly one** order.
- **Recording:** on acceptance the validated reference (entry id, inventory
  type, source system, read timestamp) is written in the **same transaction**
  as the order (four nullable typed columns on `product_order_item` — text, not
  a foreign key; the entry lives in another component's source of truth) and is
  retrievable from the order; `installedBaseReference` rides the item in
  `ProductOrderCreateEvent` (inherited via the OpenAPI `ProductOrder` schema
  ref — no asyncapi edit).
- **"New orders, never edits" (OM-INV-04): no new mechanism.** The delivered
  final-state guards enforce it — PATCH on a final-state order → 409, revision
  of a final-state order → 409, transitions out of a final state → 409. The
  supported path for a change to a live service is a **new** lifecycle order
  referencing the installed-base entry; the original order is never edited
  (pinned by tests for the live-service case).
- **Boundary:** reference-level validation only — which actions are allowed per
  item, move coordination and lifecycle-action semantics belong to roadmap
  change 12 `add-lifecycle-action-set`.
- Demo:
  [`docs/demo/add-installed-base-read-and-adopt.md`](../../docs/demo/add-installed-base-read-and-adopt.md);
  dev e2e: `tests/integration/test_installed_base_dev.py`.

## The four-date model: committed date and attribute-change event (add-four-date-model)

The `add-four-date-model` change makes the order the source of truth for the
**committed completion date** (the firm order commitment, FOC) and announces
date changes so orchestration and project-management refresh their projections
without a rebuild. Design: `openspec/changes/archive/2026-12-28-add-four-date-model/design.md`;
ADRs [0039](../../docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md)
(the shared scheduling defaults), [0040](../../docs/adr/0040-shared-four-date-derivation-rules.md)
(the shared derivation rules), [0041](../../docs/adr/0041-dedicated-cedar-action-for-committed-date.md)
(the dedicated Cedar action), [0042](../../docs/adr/0042-per-component-scheduled-derived-date-evaluation.md)
and [0043](../../docs/adr/0043-jeopardy-as-or-of-reason-sources.md).

- **`expectedCompletionDate`** — the ProductOrder's committed (FOC) date, a
  nullable RFC 3339 `date-time` on the resource (exposed on `listProductOrder`
  and `getProductOrder`, `null` when unset). Accepted in a merge-patch while
  the order is `acknowledged` or `inProgress`; any other state (including
  `held` and every final state) is a `409 StateConflict` — order unchanged, no
  event. A bare date (e.g. `2027-02-20`), a naive timestamp or a malformed
  value is a `400 InvalidInput` naming the field; an offset timestamp is
  accepted and normalised to a UTC instant. The date is never settable through
  create (the create payload stays closed) and has no other write path.
- **`ProductOrderAttributeValueChangeEvent`** — the fifth order-scoped event
  (`type = galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`,
  `subject` = the order id, `orderid` and `correlationid` populated). A
  merge-patch that **changes** `expectedCompletionDate` or
  `requestedCompletionDate` writes **one** outbox row in the same DSQL
  transaction as the update; the payload is
  `{"productOrder": {"id", "expectedCompletionDate", "requestedCompletionDate",
  "changedFields"}}`. A patch that changes no date (e.g. `description` only),
  a rejected patch (`400`/`409`) and an `Idempotency-Key` replay publish
  nothing; the event is at-least-once and consumers dedupe on `eventId`.
  Orchestration's coordinator and project-management's projection consume it
  and re-read the current order (ADR-0015 — the event is a trigger, not a data
  source).
- **Field-scoped authorization (ADR-0041, fail closed)** — setting
  `expectedCompletionDate` is authorized by the new Cedar action
  **`setProductOrderCommitmentDate`**, permitted to `User` principals holding
  the `orderOperations` role (admins ride the delivered `adminFullAccess`
  blanket; the schema entry is reference-only). Field presence is read from
  the raw request body before the order load: a body carrying
  `expectedCompletionDate` decides `setProductOrderCommitmentDate`; a body
  carrying any **other** patchable field, carrying no `expectedCompletionDate`,
  or not being a JSON object also decides `manageProductOrder`. A mixed patch
  therefore needs **both** decisions (no escalation through a mixed payload);
  `requestedCompletionDate` stays under `manageProductOrder`. Check order:
  authenticate (`401`) → `fields=` (`400`) → field-scoped authorization
  (`403`/`503`) → load (`404`) → state guard (`409`) → closed-payload
  validation (`400`) → apply + audit + outbox (`200`). Deny → `403`,
  policy service unavailable/timeout → `503`, no token → `401`, each a TMF
  `Error` with no change and no event.
- **Audit** — the existing `update` audit entry records the actor, old and new
  dates and the correlation id; a rejected patch writes no `update` entry.
- **Data** — `product_order.expected_completion_date timestamptz` (migration
  `0026`) and `CREATE INDEX ASYNC product_order_expected_completion_date_idx`
  (migration `0027`) — the migration range **0026–0027** used by
  `add-four-date-model`. Nullable, no `DEFAULT`, no new table
  or `CHECK`; legacy orders read `null`. The outbox and idempotency tables are
  unchanged.
- **No new surface:** no new route, no new secret, no agent/MCP, UI or
  simulator change; `packages/api-clients` is regenerated from contract 1.4.0.

```mermaid
sequenceDiagram
    autonumber
    participant OPS as Order operations
    participant PO as product-ordering router
    participant VP as Verified Permissions
    participant DB as product-ordering DSQL
    participant HUB as event-hub
    participant C as orchestration coordinator
    participant PM as project-management consumer
    OPS->>PO: PATCH /productOrder/{id} {expectedCompletionDate}
    PO->>VP: IsAuthorized setProductOrderCommitmentDate
    VP-->>PO: allow
    PO->>DB: one transaction — state guard, update, audit, outbox row
    PO-->>OPS: 200 ProductOrder (expectedCompletionDate)
    PO->>HUB: publish ProductOrderAttributeValueChangeEvent (failure absorbed)
    HUB--)C: event (orchestration-po queue) → refresh committed/requested dates
    HUB--)PM: event (component=product-ordering queue) → refresh site/milestone dates
```

The orchestration and project-management sides are documented in
`services/orchestration/README.md` and
`services/project-management/README.md`.

## Project hierarchy model (add-project-hierarchy-model)

The release-driven hierarchy: orders are classified at intake, an umbrella
order rolls up its status from child orders, child orders reference the
agreement, parent order and project and target only released sites, and
revisions follow the site release lifecycle path. Design › Contracts /
Workflows; ADR-0044/0045 (revision); spec delta
[`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/product-ordering/spec.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/product-ordering/spec.md).

### Order classification and hierarchy references

- **`orderClassification`** — a declared Galaxy extension on `ProductOrder`,
  **server-assigned at acceptance**, never accepted on a create payload and
  never patchable (the closed `ProductOrderCreate`/`ProductOrderUpdate`
  allowlists reject it → 400). Six values: `umbrella | umbrellaRevision |
  child | childRevision | transactional | transactionalRevision`.
- **Classification (pure, no I/O):** a `supplements` relationship ⇒ revision
  classified by the order it supplements (never a new umbrella); else a
  `parentOrderReference` or `projectReference` ⇒ **child**; else
  agreement-path ⇒ **umbrella**; else **transactional**. A `projectReference`
  without a `parentOrderReference` is an **incomplete child**, not an umbrella
  (rejected for the missing parent-order reference).
- **Hierarchy references** (declared extensions; TMF622 v5 has no native
  parent/child field): `parentOrderReference` (`ParentOrderReference` —
  `{id, href, @type: ProductOrderRef}`) and `projectReference`
  (`ProjectReference` — `{id, href, @type: CustomerProjectRef}`, the id being
  the project-management `customerProject.id`). Both are present on child
  orders and child-order revisions only, accepted on the create payload, and
  **retrievable** on the accepted order (`GET /productOrder/{id}`, `fields=`
  allow-list extended with the three new field names) and carried on its
  `ProductOrderCreateEvent`. The agreement reference stays the delivered
  `agreementReference`; a child order carries the **parent's** agreement.

### Umbrella roll-up

An **umbrella order** is an agreement-path order with neither a parent-order
nor a project reference and not a revision. It is **not fulfilled itself** —
service-ordering excludes it and its revisions from decomposition (no service
orders, no orchestration plan), so its scope is fulfilled only through its
child orders. Its state is the **roll-up** of its child orders (orders
referencing it as parent that are not revisions):

- **Mapping (pure `map_rollup`):** zero children ⇒ never a completion
  outcome; any non-final child ⇒ `inProgress`; an umbrella still
  `acknowledged` reports `acknowledged` while it has no child or every child
  is `acknowledged`; all final ⇒ `completed` (all `completed`), `cancelled`
  (all `cancelled`), `failed` (no `completed`/`partial`, ≥ 1 `failed` or
  `rejected`), else `partial`.
- **Two internal-only transitions:** `acknowledged → failed` and
  `inProgress → cancelled` — the roll-up applies them without a 409; a
  command-driven transition to either target still rejects `409
  StateConflict`. The roll-up never moves `inProgress` back to `acknowledged`.
- **Guards:** the umbrella's own TMF622 flow states (`pending`, `held`, the
  cancellation states, `cancelled`, `rejected`) and the final roll-up states
  (`completed`, `failed`, `partial`) are **never overwritten**; accepting a
  child order while the umbrella is `held` or `pending` moves nothing and
  publishes no parent event.
- **Re-evaluation triggers** (`rollup.py` `apply_rollup` /
  `apply_child_rollup`, applied synchronously inside the triggering
  transaction): each child order state change, each child order acceptance,
  and immediately after the umbrella leaves an own-flow state to `inProgress`
  (hold released, `informationProvided`) — the delivered transition applies
  first, then a differing mapped state follows with one event. A non-changing
  roll-up, a redelivered child change and a rejected command publish nothing.
- **Parent event:** every roll-up change publishes exactly one parent
  `ProductOrderStateChangeEvent` (umbrella id as `subject`/`orderid`,
  populated `correlationid`) committed in the **same** transaction as the
  child's own event — see [Events](#events).

### Child-order intake: references and the released-site gate

Both entries (sync REST + async SQS) run the same idempotent accept core:

1. **Reference validation** (local reads + one bounded `ProjectClient` read):
   the parent exists, is an umbrella (not a child/revision), **belongs to the
   order's customer** (the parent's `relatedParty` `role: customer` ids
   compared with the child's — a local read; mismatch ⇒ `400 InvalidReference`
   naming the parent), its roll-up is not final (local read ⇒ `409
   ParentRollupFinal` naming the parent and its state), the agreement is the
   parent's (`400`), the project exists / belongs to the customer / `active`
   (PM read ⇒ `400`), and a `projectReference` without a `parentOrderReference`
   is an incomplete child (`400`).
2. **Released-site gate:** a child order MUST name at least one site and every
   `place` MUST be a site of the referenced project in release state
   `released` (one bounded `ProjectClient` release-view read) — a place that is
   not a site of the project rejects with a TMF-shaped `400` naming the site;
   a site that is not `released` rejects with a TMF-shaped `409 SiteNotReleased`
   naming the site and its release state; a child order with no place rejects
   `400` naming the missing site. A rejected submission creates no order and
   publishes nothing.
3. **Fail closed:** an unavailable reference lookup (or a missing/unreadable
   SSM base-URL parameter — see [Configuration](#configuration)) fails intake
   cleanly with `503 ProjectManagementUnavailable`, nothing stored, and a retry
   under the same `Idempotency-Key` creates exactly one order.

### Revision classification and the umbrella-revision path check

A revision (`supplements`) is classified by the order it supplements and is
never a new umbrella. A child-order revision **inherits** the original child's
parent-order, agreement and project references (a different parent, agreement
or project ⇒ `400` naming the reference) and is excluded from every roll-up.
Only **umbrella-order revisions** read site release state (from the PM release
view): the order-level item digest and the `place[].code` set of the original
and the revision determine each site's ordered scope; for each changed-scope
site — `unreleased` ⇒ accepted **in place**; `released` (not live) ⇒ `409
SiteChangePathRequired` naming the site, its state and `inFlightChange`; live
⇒ `409` naming `changeOrder` (the first offending site, sorted by site code, is
named). A revision adding a brand-new place that is not yet a project site is
treated as unreleased scope and accepted in place. Child/transactional
revisions keep the delivered rules and make no PM call.

### The `ProjectClient` (SSM config seam)

`project_client.py` reads
`GET {endpoint}/tmf-api/projectManagement/v5/customerProject/{id}/releaseView`
with the component's **own** M2M client-credentials token (the delivered
secret is reused — no new secret). The base URL is resolved **at invocation**
from the SSM parameter named by `PROJECT_MANAGEMENT_BASE_URL_PARAM`
(`/galaxy/<env>/project-management/api-endpoint`) via the platform's
**Parameters mechanism** (a cached boto3 `GetParameter` read) — **base URL
cached per execution environment, response never cached** (site release state
is read fresh at every intake; ADR-0045). Connect 2 s / read 10 s, **no retries
in the request path** (the caller's idempotent retry is the retry layer). The
project id is canonicalised and percent-encoded; the referenced project's
`href` is never fetched (no SSRF surface — the parameter is
infrastructure-written configuration, never request- or event-derived). Error
mapping: a missing/unreadable parameter, connection error, timeout, 5xx or any
unexpected status ⇒ `503 ProjectManagementUnavailable` (fail closed, nothing
stored); a PM `404` for the named project is a **permanent** validation
failure ⇒ `400 InvalidReference` (never a retry).

- Demo:
  [`docs/demo/add-project-hierarchy-model.md`](../../docs/demo/add-project-hierarchy-model.md);
  unit tests: `tests/test_rollup.py`, `tests/test_child_intake.py`,
  `tests/test_site_gate.py`, `tests/test_umbrella_revisions.py`,
  `tests/test_project_client.py`, `tests/test_order_hierarchy_retrieval.py`.

## Dual-entry idempotency model (design › D3)

One accept module (`accept.py`) serves both entries; a duplicate on either
entry never creates a second order:

- **Sync entry** — wrapped in the delivered `IdempotencyGateway`
  (principal-scoped `Idempotency-Key` on the shared `galaxy-idempotency`
  table): a repeated key replays the original result; a **failed** command does
  not consume its key (the 503-then-same-key-retry scenario holds).
- **Async entry** — the SQS consumer skips the gateway (no caller principal on
  the channel; the queue's IAM policy is the authorization boundary) and relies
  on the DSQL `UNIQUE(external_id)` constraint: the `externalId` message
  attribute is **required** and authoritative (absent → permanent 400-class
  rejection, logged + acked; attribute/body mismatch → 400), so every accepted
  async order carries a natural key and a redelivered message always resolves
  to the original via the unique constraint (TM-PO-02).
- **Cross-entry** — a sync submission and an async message carrying the same
  `externalId` converge on exactly one order: the loser of the insert race gets
  a `UniqueViolation` (non-retryable by design), loads the original and returns
  the original 201-shaped result.

Async error classification (design › §3.5): permanent TMF errors
(400/401/403/404/409) are logged + acked (retrying cannot help); transient
failures (503 catalog/policy/OCC, unexpected 500) are reported as batch item
failures → SQS redelivery → DLQ after `maxReceiveCount` 5, where the change-9
Studio redrive picks them up.

## Events

Five **order-scoped** event types (CloudEvents 1.0, contract
`contracts/asyncapi/product-ordering.yaml` 1.1.0):

| Event | `data.event` body | Written when |
|---|---|---|
| `galaxy.product-ordering.ProductOrderCreateEvent` | `{"productOrder": <full accepted resource>}` | acceptance (either entry), exactly one per acceptance |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` | `{"productOrder": {"id", "state"}}` | every successful state change — **and** on each umbrella roll-up change (the parent roll-up emission, `add-project-hierarchy-model`: a child state change that moves the umbrella publishes one additional event of this existing type with the **umbrella's** id as `subject`/`orderid`, committed in the same transaction; no new event type) |
| `galaxy.product-ordering.CancelProductOrderCreateEvent` | `{"cancelProductOrder": {"id", "state", "productOrder": {"id"}, "creationDate"}}` | cancellation acceptance |
| `galaxy.product-ordering.CancelProductOrderStateChangeEvent` | `{"cancelProductOrder": {"id", "state", "productOrder": {"id"}}}` | every cancellation state change (incl. `done`) |
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` | `{"productOrder": {"id", "expectedCompletionDate", "requestedCompletionDate", "changedFields"}}` | a merge-patch that **changes** `expectedCompletionDate` or `requestedCompletionDate` — one per patch (add-four-date-model) |

The attribute-value-change event is written in the same transaction as the
update and carries only the order id, the two post-change dates and
`changedFields` (`["expectedCompletionDate"]`, `["requestedCompletionDate"]`
or both); a patch that changes no date, a rejected patch and an idempotency
replay write no row. It is a trigger, not a data source: consumers re-read the
order (ADR-0015).

Envelope invariants (enforced at the hub boundary, ADR-0001; hub ruling
m-0025): `subject` = the **order** id (including both cancellation events, and
the parent roll-up event — the umbrella's id), `orderid` and `correlationid`
extensions required and preserved end to end, `source =
urn:galaxy:product-ordering`, `data.eventId` == envelope `id` (consumers
dedupe on it). Exactly one event per successful state change, zero for
rejected transitions (the 409 path writes nothing). **Rejected orders emit
no event** (a routing / agreement / contracted-value rejection is observable
in the TMF-shaped 400 and in the CPQ simulator's submission record); for
agreement-path orders the `ProductOrderCreateEvent` payload (the ProductOrder
resource) carries `agreementReference`, `intakePath` and
`contractedValueValidation` — no new event type (D6). For **child orders** the
`ProductOrderCreateEvent` additionally carries `orderClassification`,
`parentOrderReference` and `projectReference` (`add-project-hierarchy-model`);
a child-order revision is excluded from every roll-up and publishes no parent
event.

The outbox row (`product_ordering_outbox`) is written in the **same DSQL
transaction** as the state change (`OutboxWriter`, `assert_no_secrets` before
the row; row `id` == envelope `eventId`), then published after commit through
the hub publish boundary with the component's **dedicated M2M client**
(ADR-0003/0004 — the secret lives only in Secrets Manager,
`galaxy/dev/product-ordering/m2m-client-secret`, read at run time, cached 55
min per warm environment, never logged). Publication is at-least-once: a
publish failure is absorbed (the response is unaffected, a `PublishFailures`
metric is recorded) and the hub outbox sweeper recovers the row via the
additive `GALAXY_OUTBOX_TABLES` registry entry — no retry in the API path
(retry ownership is layered, AGENTS.md §2.4). The immediate-cancel transaction
writes **three** outbox rows (create + cancellation state change + order state
change) in one transaction.

## Authentication and authorization model (design › D12)

**Authentication — handler-side JWT (Cognito).** Every route is built with
`tmf_handler(fn, auth=AuthConfig(...))` — required-by-default, RS256/JWKS
against the Cognito pool, audience = the PKCE web client and the registered M2M
clients (`GALAXY_AUTH_AUDIENCE`: the CPQ simulator, service-ordering,
project-management, orchestration and notifications — unchanged; auth is at
the handler, not the gateway, so 401s keep the TMF `Error` body).

**Authorization — Cedar via Verified Permissions, fail closed.** Every command
makes `galaxy_common.policy.authorize` decisions before any work —
`manageProductOrder`, `manageIntakeRules` for the intake-routing /
contracted-value rule commands, or the field-scoped
`setProductOrderCommitmentDate` decision on `PATCH /productOrder/{id}` (ADR-0041;
see [The four-date model](#the-four-date-model-committed-date-and-attribute-change-event-add-four-date-model)):
deny → TMF `403` + `denied` audit entry; policy service unavailable → TMF `503`
`PolicyServiceUnavailable` + `failed` audit entry (never allow).
`setProductOrderCommitmentDate` is granted to User principals holding the
`orderOperations` role only (admins ride the `adminFullAccess` blanket); a
patch carrying `expectedCompletionDate` plus another patchable field needs both
this action and `manageProductOrder`. `manageIntakeRules` is granted to the `catalogManager` role
(product ops) and admins (`catalogManagerManageIntakeRules` policy); rule
**reads** are auth-only. The CPQ simulator's M2M client is granted the action by the
`name/orderIntakeProductOrder` policy pinning its client id (the
publish-binding pattern — an external-system identity, deliberately not a user
role); admins are covered by the delivered `adminFullAccess` blanket permit.

**Order reads are policy-decided (change `scope-order-reads-to-assigned-customers`).**
Every read operation (`listProductOrder`, `getProductOrder`,
`listProductOrderItemRelationship`, `getCancelProductOrder`) makes a
`readProductOrderData` decision through the same `authorize()` path: a
collection **gate** on `ProductOrderCollection` before any order load, then —
for a single or sub-resource read — a **record** decision on `ProductOrder`
with `resource_id` and `targetCustomers` (the order's effective customer keys
from the `product_order_customer` projection; the empty set when none). Deny →
TMF `403 Forbidden` with no order data and no count headers; policy or
directory unavailable → TMF `503 PolicyServiceUnavailable`; a deny/503
audit-write failure → the contained generic `500` while the request stays
denied; an order-store DSQL failure → TMF `503 ServiceUnavailable`; unknown
ids stay `404`. Machine callers that read orders are covered by the additive
`orderReadClient` permit in the same policy store (the unchanged audience
lists are the registered-system boundary). Details, scope rules and the
projection:
[Order-read authorization and customer scoping](#order-read-authorization-and-customer-scoping-scope-order-reads-to-assigned-customers).
The async consumer runs no JWT/Cedar step — the intake queue's IAM policy
(SendMessage only from the CPQ simulator's execution role) is the authorization
boundary for that entry.

## Order-read authorization and customer scoping (scope-order-reads-to-assigned-customers)

Every product-order read is decided by Amazon Verified Permissions and fails
closed. The Cedar schema and statements live in `infra/lib/identity-stack.ts`
(ADR-0050): the action `readProductOrderData` applies to the resource types
`ProductOrderCollection` and `ProductOrder`; the additive permits
`orderReadUnrestricted`, `orderReadScopedCollections`,
`orderReadScopedProductOrderRecord` and `orderReadClient` grant the rules
below. No existing permit (including `viewProductOrderData` /
`productOrderAuditReadAccess` and `adminFullAccess`) is changed.

**Decision flow.**

1. Validate first: paging bounds, `state`, `fields=` and the path UUID — a
   malformed path id is `404` with **0 policy calls** and no SQL.
2. Collection **gate**: `authorize(action="readProductOrderData",
   resource="ProductOrderCollection")` before any order load. Deny → `403`;
   unavailable → `503`. An unauthorized caller cannot probe existence.
3. Collection reads: a customer-scoped caller gets the SQL row filter
   `EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id =
   product_order.id AND c.customer_key = ANY(%s))` in the same predicate as
   the count and the page, so `X-Total-Count`, `X-Result-Count` and the
   `state` filter count only visible orders. An empty scope returns `200` with
   0 items and totals 0 (no count/page query); unrestricted callers keep the
   existing query.
4. Single and sub-resource reads (`getProductOrder`,
   `listProductOrderItemRelationship`, `getCancelProductOrder`): load the
   target (unknown → `404`), then the **record** decision
   `authorize(action="readProductOrderData", resource="ProductOrder",
   resource_id=<order id>, targetCustomers=<effective keys>)` — the parent
   order id for item relationships and product-order cancellations. Deny
   (out-of-scope customer, or the order has no customer reference) → `403`
   with no data and no count headers; unavailable → `503`. Loaded rows are
   discarded on a deny.

**Who is customer-scoped.** A user caller holding `customerProjectManager` or
`programManager` and **none** of `admin`, `orderOperations`,
`integrationEngineer`, `internalReadOnly`. A program manager's scope is its
own customer assignments unioned with the customers of the project managers it
supervises (`galaxy_common.directory.customer_scope`). Unrestricted: those four
roles (a mixed role such as `customerProjectManager` + `orderOperations` is
unrestricted), users holding neither scoped role, and M2M `Client` principals
(the unchanged `GALAXY_AUTH_AUDIENCE` lists plus `orderReadClient`).
Assignments and supervision are read at decision time: an assignment change
takes effect on the next request; a role change needs a fresh token.

**Customer attribution and the projection.** An order's customer references are
its stored `relatedParty` entries with `role: customer` (id at
`partyOrPartyRole.id` when it is an object, else the entry `id`; non-empty
string only). The effective set is materialized in
`product_order_customer(product_order_id, customer_key, inherited)` — owned and
written only by this component, in the same DSQL transaction as the order write
(sync REST accept and the async SQS consumer through the shared accept module,
`PATCH relatedParty` including recopy of inheriting revisions, and migrations
`0037`–`0040`). A revision with no customer reference of its own inherits the
supplemented order's keys (`inherited = true`; zero-row revisions included); a
revision with its own reference belongs to that customer; an order with no
customer reference has no rows and is hidden from customer-scoped callers
(403 on direct reads, absent from collections and totals), while unrestricted
callers still see it. `service-ordering` reads the table read-only (see its
README); no event is published for a scope change and there is no staleness
window. See ADR-0049.

**Refusal model.** `403 Forbidden` (`{"code":"403","reason":"Forbidden",
"status":"403"}`) is a policy deny and writes one `identity_audit_entry` row
(`request.denied`, outcome `denied`, target `ProductOrderCollection` or
`ProductOrder:<id>`, actor subject, correlation id); `503 PolicyServiceUnavailable`
is a failed decision context (Verified Permissions timeout/throttling/error
after 3 s with no retry, or the identity-directory read failing inside
`authorize()`) and writes `request.unavailable` / `failed`; a handler-side
scope-lookup failure also returns `503 PolicyServiceUnavailable` with no audit
row; a deny/503 audit-write failure is the contained generic `500`
(`InternalServerError`, no detail) while the request stays denied; an
order-store DSQL failure is `503 ServiceUnavailable`. Every refusal carries
only TMF `Error` keys — no order fields, items, customer references or external
ids — no `X-Total-Count`/`X-Result-Count` header, and an echoed
`X-Correlation-Id`. Success reads write no audit row. `GET /auditRecord` keeps
its own `viewProductOrderData` authorization (below).

Runbook: [`docs/runbooks/scope-order-reads-to-assigned-customers.md`](../../docs/runbooks/scope-order-reads-to-assigned-customers.md).
Demo: [`docs/demo/scope-order-reads-to-assigned-customers.md`](../../docs/demo/scope-order-reads-to-assigned-customers.md).
Contract: `contracts/openapi/product-ordering.yaml` 1.5.0 (the four read
operations add `403`/`503`; AsyncAPI unchanged).

## Data model and migrations

Nine tables in the shared DSQL cluster (Foundation stack), all owned by
`product-ordering`:

| Table | Contents |
|---|---|
| `product_order` | one row per order; `external_id` **UNIQUE** (the cross-entry natural-key guard, nullable); typed `state` column + CHECK enum; `order_payload` jsonb (never filtered on); **no TTL, no expiry column anywhere**; agreement-path additions: `agreement_reference_id` / `agreement_reference_href` (typed), `intake_path` (text + CHECK enum), `contracted_value_validation` (jsonb results blob — never filtered on); `expected_completion_date timestamptz` (nullable, async-indexed — the committed date, add-four-date-model); hierarchy additions (`add-project-hierarchy-model`): `order_classification` (text + CHECK over the six-value enum), `parent_order_id` (uuid — the roll-up key, same-component FK to `product_order(id)`, **never a cross-component FK**), `project_external_id` (text — carries project-management's `customerProject.id`, never an FK); two async indexes (`product_order_parent_idx` on `(parent_order_id, order_classification)` — the roll-up child load; `product_order_classification_idx`) |
| `product_order_item` | typed spec-ref columns (validation + usage registration); `item_key` unique per order; item payload jsonb |
| `product_order_item_relationship` | same-order constraint enforced in the domain layer; self-reference CHECK |
| `product_order_revision` | original↔revision link, retrievable from both orders |
| `product_order_cancellation` | the cancellation record; `ponr_report` jsonb (the PONR fact storage); one active cancellation per order enforced in the domain layer |
| `product_ordering_outbox` | py-common `OUTBOX_DDL` renamed per the m-0027 resolution (a parity unit test proves the derivation) |
| `intake_routing_rule` | the intake routing rules — `condition` jsonb (opaque predicate list, never filtered), `target_path` text+CHECK, `enabled` + `priority` typed (the evaluation read), `condition_version`, `seeded` |
| `contracted_value_validation_rule` | the contracted-value validation rules — `ordered_value` / `contracted_value` selector jsonb, `comparison` text+CHECK, `enabled` + `priority`, `seeded` |
| `product_order_customer` | the effective customer projection (`scope-order-reads-to-assigned-customers`, ADR-0049): `product_order_id uuid NOT NULL REFERENCES product_order(id)` (plain FK, no cascade) + `customer_key text NOT NULL`, composite PK `(product_order_id, customer_key)`, `inherited boolean NOT NULL DEFAULT false`, `created_at timestamptz`; `CREATE INDEX ASYNC product_order_customer_customer_idx` on `customer_key` (the only index); **owned and written only by `product-ordering`** (accept sync+async, `PATCH relatedParty`, migrations `0037`–`0040`); `service-ordering` joins it read-only on `c.product_order_id::text = service_order.product_order_id`; a schema change is a shared-contract change |

`migrations/0001..0040` (the tables + async indexes; `0013..0019` the
intake-routing/agreement additions — both rule tables, the `product_order`
columns, the `intake_path` CHECK added `NOT VALID` then validated
asynchronously; `0020..0023` the four nullable installed-base columns on
`product_order_item`; `0024..0025` the audit trail; `0026..0027` the
`expected_completion_date` column and its async index; `0028..0036` the
project-hierarchy additions — plain `ADD COLUMN` for the three new columns,
each constraint added `NOT VALID` then validated asynchronously per the DSQL
conformant pattern, two `CREATE INDEX ASYNC`; `0037` the `product_order_customer`
table, `0038` its async `customer_key` index, `0039`/`0040` the DML-only
idempotent own-reference and 4-hop inherited-revision backfills —
`scope-order-reads-to-assigned-customers`; next free `0041`; 14 async indexes
in total) and `outbox/0001..0002`
hold one DDL statement per file, applied by the
`Galaxy-dev-ProductOrdering`
stack's migration custom resource (byte-identical bundled copies, parity
enforced by a unit test; `schema_migrations` ledger — re-deploys are no-ops;
the backfill is idempotent and a re-run is a no-op for rows already present).
No new DynamoDB tables: idempotency uses the shared `galaxy-idempotency` table.

## Error model

| Failure | Status | `reason` |
|---|---|---|
| Missing / invalid / expired token, wrong audience | 401 | `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` |
| Cedar deny on a command (no `manageProductOrder`; on a merge-patch carrying `expectedCompletionDate`, no `setProductOrderCommitmentDate`, or a mixed patch missing either decision) | 403 | `Forbidden` (+ `denied` audit) — no change, no event |
| VP unavailable on a command | 503 | `PolicyServiceUnavailable` (+ `failed` audit — fail closed) |
| Cedar deny on a read (collection gate, or record decision for an out-of-scope customer or an order with no customer reference) | 403 | `Forbidden` (+ `request.denied` audit) — TMF `Error` only, no order data, no `X-Total-Count`/`X-Result-Count` |
| Decision context unavailable on a read — Verified Permissions timeout/throttling/error (3 s, no retry), the identity-directory read inside `authorize()`, or the handler-side scope lookup (`order_scope.customer_scope_for_reads`, which writes no audit row) | 503 | `PolicyServiceUnavailable` (+ `request.unavailable` / `failed` audit inside `authorize()`) — fail closed, no order data |
| Deny/503 audit-write failure (inside `authorize()` or `policy.record_denial`) | 500 | `InternalServerError` — contained (`message: "Internal service error"`), no detail; the request stays denied |
| Order-store DSQL failure on a read (load/projection transaction, OCC retries exhausted, connection loss) | 503 | `ServiceUnavailable` — distinct from `PolicyServiceUnavailable`, retryable |
| Unknown order / cancellation id (or a malformed path id on a read — `404` with 0 policy calls) | 404 | `NotFound` |
| Invalid payload (closed-payload key, missing required field, bad `action`, `null` in a merge-patch, unknown `fields=` attribute, unknown `signal`, duplicate `item_key`, non-`supplements` `orderRelationship`, async message missing the `externalId` attribute or attribute/body mismatch, catalog-validation violation — each names the offending field/item/characteristic) | 400 | `InvalidInput` |
| Malformed `expectedCompletionDate` / `requestedCompletionDate` in a merge-patch — a bare date (`2027-02-20`), a naive timestamp or a non-date-time value (an offset timestamp is accepted and normalised to UTC) — nothing changed, no event | 400 | `InvalidInput` (message names the field) |
| Retired new-sales reference — an `add`/`noChange` item cites a `retired` version; the message names the item, the version id, the state `retired` and the reason *"retired versions are not available for new sales"* (the action-aware rule accepts `retired` for `modify`/`delete` items only) | 400 | `InvalidInput` |
| Rule save-time validation (unknown condition field, `op` outside the operator set, value type mismatched to field/operator, `targetPath` outside `{transactional, agreement}`, invalid validation-rule selector/pairing/`comparison`, closed-payload key on a rule) — each names the field; the rule set is unchanged | 400 | `InvalidInput` |
| Command without `Idempotency-Key` (create, report, cancel, relationship, rule create) | 400 | `MissingIdempotencyKey` |
| Child-order hierarchy reference missing/invalid (missing or invalid parent, agreement or project reference; **a parent order belonging to another customer** — the parent's customer ids are compared with the child's, a local read; a place that is not a site of the referenced project; a child order with no place; a revision naming a different parent/agreement/project) — message names the reference and the reason | 400 | `InvalidReference` |
| Invalid state transition (final state, disallowed report, any state-changing report while `held`, patch outside `acknowledged`/`inProgress`), cancellation on a final-state order or with an active cancellation, revision of a final-state original, `pastPONR` without an active cancellation, **a command-driven transition to a roll-up exception target** (the two umbrella roll-up transitions `acknowledged → failed` / `inProgress → cancelled` are internal-only) | 409 | `StateConflict` — state unchanged, no event |
| Child order naming an umbrella whose roll-up state is `completed`/`failed`/`partial` — message names the parent order and its state | 409 | `ParentRollupFinal` |
| Child order targeting a site in release state `unreleased` — message names the site and its release state | 409 | `SiteNotReleased` |
| Umbrella revision changing a released/live site's ordered scope — message names the site, its release state and the required path (`inFlightChange`, or `changeOrder` for a live site) | 409 | `SiteChangePathRequired` |
| Duplicate item relationship (same pair + type) | 409 | `AlreadyProcessed` |
| Catalog unreachable / 5xx / timeout / own-token error at acceptance | 503 | `CatalogUnavailable` — **nothing stored**, sender retries with the same key |
| Mis-routed transactional order (a rule requiring the agreement path fired, no `agreementReference`) — message names the fired rule; sync re-submission with the same key replays the original rejection (D11) | 400 | `IntakeRoutingRejected` |
| Agreement verification failure (unknown agreement, non-active agreement, customer not a party, order names no customer party, agreement system's definitive `target-4xx` verdict) — message names the agreement + reason, never the target's body | 400 | `AgreementVerificationFailed` |
| Contracted-value violation — message enumerates each violation (item, ordered value, contracted value) | 400 | `ContractedValueViolation` |
| Lifecycle installed-base validation failure (`action: modify\|delete` item with no `installedBaseReference`, referencing an unknown entry, or referencing an entry not in state `active` — message names the item, the entry and (for a non-active entry) its state; **the whole order**, no order created, the key not consumed — a same-key re-submission replays the original rejection) | 400 | `InstalledBaseValidationFailed` |
| Installed-base read unavailable (inventory-sync 503 / its `NoSourceOfTruthAssigned` config fault / transport failure / malformed entry) — **nothing stored, idempotency key not consumed** (a retry after recovery creates exactly one order) | 503 | `InstalledBaseUnavailable` |
| Agreement system unavailable (unreachable/timeout/5xx, malformed agreement payload, registry/configuration fault incl. `missing-path-param`) — **nothing stored, idempotency key not consumed** (a retry creates exactly one order) | 503 | `AgreementSystemUnavailable` |
| Project-management reference-lookup / release-view read unavailable (connection error, timeout, 5xx, unexpected status) **or the SSM base-URL parameter (`/galaxy/<env>/project-management/api-endpoint`) missing/unreadable** — fail closed, **nothing stored**, idempotent retry (a same-key retry after recovery creates exactly one order) | 503 | `ProjectManagementUnavailable` |
| OCC retries exhausted | 503 | `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `CommandInProgress` |
| Any unexpected failure | 500 | `InternalServerError` — contained, no internal detail |

A hub publish failure is **not** an API error — it is absorbed post-commit and
recovered by the sweeper. A refused read carries no order data and no
`X-Total-Count`/`X-Result-Count` headers; success reads write no audit row.

## The `product_spec_usage` writer seam (design › D10, ADR-0009)

This component is the **writer** of the change-1 seam table
`product_spec_usage` (owned by product-catalog): one row per distinct
referenced product-specification version, inserted **directly in the same DSQL
transaction** as order acceptance (`consumer_component = 'product-ordering'`,
`external_ref` = the order id — seam columns only; the writer never reads or
deletes the table). The delete guard on the catalog reads it: a referenced
version cannot be deleted, only retired. A parity unit test pins the write
shape; if the catalog later changes the table, this writer breaks loudly
(constraint violation), never silently.

## Entity audit trail (add-entity-audit-trail)

Every change to a product order and its items is recorded as an immutable
audit entry — append-only, written **in the same DSQL transaction** as the
state change it describes (outbox-consistent), PII-redacted and
secret-guarded by the shared `galaxy_common.audit` library (see
`packages/py-common/README.md` › audit).

- **Table:** `audit_record` (migrations `0024_audit_record.sql` +
  `0025_idx_audit_record_entity.sql`; `CREATE INDEX ASYNC
  (entity_type, entity_id, recorded_at)`). No foreign keys — a reject entry
  references an order that was never stored, and a DSQL FK violation is
  non-retryable: the trail must never fail a state change. Vocabularies:
  `entityType` ∈ `productOrder | productOrderItem`, `action` ∈
  `create | update | stateChange | revise | reject`, `actorType` ∈
  `human | system | agent`. `entity_id` is the caller-facing business handle —
  an order's `externalId`, an item's `item_key`; `order_id` is the internal
  uuid (NULL only for reject-only entities).
- **Write hooks** (`src/product_ordering/audit.py` — one `audit.write()` call
  inside each existing OCC-guarded transaction; the reject entry is the one
  deliberate exception):

  | Transaction | Entry |
  |---|---|
  | `accept._accept` step-7 acceptance | `create` — one for the order (`newValues {state, intakePath}`) + one per item (`newValues {action, quantity, productSpecification}`) |
  | `accept._accept` revision branch | `revise` on the **original** order (`context {revisionOrderId, changes}` — changed/added items only) + per-item `update` entries for **modified** items (m-2088 ruling below); added items ride the generic per-item `create` |
  | `orders.update_product_order` PATCH | `update` with the changed-field old/new map (an empty merge-patch writes **no** entry — RC-AUD-2) |
  | `reports.py` / `cancellation.py` transitions | `stateChange` per accepted transition (old/new state; the final cancellation entry carries the reason in `context`) |
  | intake rejections (routing / catalog / agreement / contracted-value 400s) | ONE `reject` entry (`context {reasonCode}`) in its own short transaction inside the idempotent handler body — **conditional INSERT** (`write_if_absent`) folded on `(entity_id, action='reject', reasonCode)`: a same-payload replay folds into the first entry, a genuinely different rejection (different reason) is still recorded (RC-AUD-1 ruling m-2139). 503s are retryable, not rejections — no entry |

- **The per-item revision diff (m-2088 ruling):** an item's requested
  completion date lives as a `productCharacteristic` named
  `requestedCompletionDate` inside `item_payload` — TMF622 items carry no
  native date field, and no schema or contract change was made. The diff
  (`accept.revision_item_diffs`, computed once in the acceptance transaction)
  compares typed `action` / `quantity` / `product_specification_id` **plus
  each `productCharacteristic` by name**; every changed key yields one
  old/new pair, an **empty diff yields no entry** (no fabricated changes). A
  characteristic whose name equals a typed field name shadows that typed key
  (deterministic). The entry is keyed on `item_key` with the **original**
  order's uuid and `context {revisionOrderId}`; the actor is the revision's
  submitter.
- **Actor attribution:** HTTP paths resolve from the **verified** caller
  (`actor_for`); the JWT-less async intake consumer uses `async_actor()` —
  the configured submitting-system identity (`GALAXY_ASYNC_INTAKE_SYSTEM_ID`,
  a deploy-time constant; the intake queue is structurally pinned to the CPQ
  simulator's IAM role), falling back to the component id. **Never anonymous.**
- **Read surface:** `GET /auditRecord` (`listAuditRecord`, contract 1.3.0) —
  `recorded_at` descending, filters `entityId` / `entityType` / `action` /
  `actorId` / `actorType` / `createdFrom` / `createdTo`, TMF630 paging
  (`offset`/`limit`, `X-Total-Count`/`X-Result-Count`, limit capped at 1000)
  and `fields=` selection (post-query projection, never a SQL fragment).
  **Write methods are refused router-side with a TMF-shaped 405**
  (`MethodNotAllowed`, TMF `Error` body) — the contracts deliberately declare
  GET only, so "no write operation exists anywhere" stays literally true.
  Validation order: `fields=`/filter validation (400) → authorize (403/503) →
  entity existence (404) → query (200). The existence check resolves an
  `entityId` as a `product_order` row (by uuid **or** `externalId`), a
  `product_order_item` row (by `item_key`) or **≥ 1 audit row for the entity**
  (the reject-only case — an intake-rejected order is audited but never
  stored, so its trail is still reachable by its `externalId`; the check runs
  after authorization and leaks nothing).
- **Authorization:** the Cedar action **`viewProductOrderData`** (resource
  type `ProductOrderAudit`) gates **only** the history read (fail closed: no
  permit → 403, VP outage → 503, **zero entries disclosed** on any deny).
  Permit: `productOrderAuditReadAccess` — orderOperations + integrationEngineer
  users in `infra/lib/identity-stack.ts`; admin rides the `adminFullAccess`
  blanket; no M2M grant; a caller holding only `customerProjectManager` is
  refused 403 even when assigned to the order's customer (a mixed
  `customerProjectManager` + `orderOperations` holder is unrestricted). Order
  retrieval is a separate action (`readProductOrderData`) and is
  policy-decided and customer-scoped since `scope-order-reads-to-assigned-customers`
  — see
  [Order-read authorization and customer scoping](#order-read-authorization-and-customer-scoping-scope-order-reads-to-assigned-customers);
  the history read is unchanged by that change.

## Configuration

Environment variables (set by the `Galaxy-dev-ProductOrdering` stack; no secret
values in config — design › §10; `add-project-hierarchy-model` adds one
**read-only** SSM consumer — the parameter below is written by the
project-management stack, this component only reads it):

| Variable | API function | Consumer function | Purpose |
|---|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | ✓ | ✓ | DSQL connection (user `admin`, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | ✓ | — | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | ✓ | — | JWT verification (audience = the PKCE web client + the CPQ simulator, service-ordering, project-management, orchestration and notifications M2M clients — unchanged) |
| `IDEMPOTENCY_TABLE_NAME` | ✓ | — | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | ✓ | ✓ | hub-boundary publish endpoint |
| `GALAXY_HUB_URL` | ✓ | ✓ | IntegrationHub API base — the `/invoke` seam the agreement read goes through (D5; billing-bridge precedent) |
| `GALAXY_AGREEMENT_SYSTEM_ID` | ✓ | ✓ | the agreement-system registry entry id the agreement client resolves (`agreement-system`) |
| `GALAXY_CATALOG_API_URL` | ✓ | ✓ | catalog read base URL (fixed — no SSRF surface) |
| `GALAXY_INVENTORY_SYNC_API_URL` | ✓ | ✓ | the inventory-sync HTTP API base URL for the lifecycle-intake installed-base read (absolute https URL; a missing value fails the validation with a clean 503 — the `GALAXY_HUB_URL` precedent) |
| `GALAXY_INVENTORY_READ_TIMEOUT_S` | ✓ | ✓ | the installed-base read client's timeout (default 10 s — sits below the 30 s API function budget) |
| `GALAXY_M2M_CLIENT_ID` | ✓ | ✓ | the dedicated publisher/catalog client (consumed from ComponentIdentities, ADR-0004) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | ✓ | ✓ | client-credentials token exchange |
| `GALAXY_ASYNC_INTAKE_SYSTEM_ID` | — | ✓ | the async intake consumer's actor identity for `create` entries (the CPQ simulator's registered system identity, demo `cpq-sim`; a deploy-time constant — fallback when unset is the component id, never anonymous). *Pending:* wired by the held group-7 infra task; until then the consumer falls back to the component id |
| `PROJECT_MANAGEMENT_BASE_URL_PARAM` | ✓ | ✓ | **the name** (not the URL) of the SSM parameter `/galaxy/<env>/project-management/api-endpoint` — the project-management API base URL the `ProjectClient` resolves **at invocation** via the platform's Parameters mechanism (base URL cached per execution environment, response never cached; ADR-0045 revision). The project-management stack is the **sole writer**; this component holds a read-only `ssm:GetParameter` grant scoped to the parameter ARN constructed from account/region context. A missing/unreadable parameter fails closed with `503 ProjectManagementUnavailable` |
| `GALAXY_POLICY_FORCE_FAIL` | never | never | **test-only** fail-closed toggle |

**The SSM config seam (board m-4084, ADR-0045 revision):** there is **no
stack-level PO → PM reference** — no CDK import of the project-management
stack, no `cdk.Lazy`, no `Fn.importValue`/`exportValue` — which breaks the CDK
`DependencyCycle` the delivered project-management → product-ordering edge
(`PRODUCT_ORDERING_BASE_URL`) would otherwise close. The stack deploy order is
**unchanged** (ProductOrdering before ProjectManagement); the SSM seam removes
the reverse edge instead of reordering the stacks. Until the project-management
stack has deployed and written the parameter, child-order intake fails closed
with `503 ProjectManagementUnavailable` (operator gate:
[`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) › §3t).

The consumer retains the M2M/token/hub/catalog vars because the shared accept
module reads the M2M secret for catalog validation and post-commit hub publish
on the queue path too (TM-PO-01); it drops only the JWT/Cedar/idempotency vars.

Secrets: `galaxy/dev/product-ordering/m2m-client-secret` (Secrets Manager
only — provisioned by the `Galaxy-dev-ComponentIdentities` registry, read at
run time; the value is never logged, cached or returned). Feature flags: none.

`scope-order-reads-to-assigned-customers` adds no environment variable, IAM
grant, audience entry, secret or feature flag: the API function's existing
`GALAXY_VP_POLICY_STORE_ID` and `verifiedpermissions:IsAuthorized` grant on the
policy-store ARN serve the read decisions, and the consumer still drops the
JWT/Cedar vars (the queue path has no policy decision).

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). The `add-four-date-model` units are
`tests/test_product_ordering_committed_date.py`,
`tests/test_product_ordering_events.py` and
`tests/test_product_ordering_migrations.py`. The
`scope-order-reads-to-assigned-customers` units are
`tests/test_order_read_scoping.py` and `tests/test_order_customer_projection.py`
(plus the `0037`–`0040` assertions in
`tests/test_product_ordering_migrations.py`). The contract suite (Schemathesis
against `contracts/openapi/product-ordering.yaml`), the security suite and the
real-AWS integration suites (`GALAXY_RUN_CLOUD_TESTS=1`, run **after deploy** —
`tests/integration/test_product_ordering_dev.py`, incl. the routing /
agreement-path scenarios, `tests/integration/test_retired_versions_dev.py`,
the action-aware retired-version rule, and the lifecycle installed-base legs of
`tests/integration/test_installed_base_dev.py`) live under `tests/contract/`,
`tests/security/` and `tests/integration/` at the repo root.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3i, §3t, §5).
Rule-configuration / agreement-system runbook:
`docs/runbooks/intake-routing-and-agreement.md`. Order-read scoping runbook:
`docs/runbooks/scope-order-reads-to-assigned-customers.md`.
Demo notes: `docs/demo/add-product-ordering.md`,
`docs/demo/add-intake-routing-and-agreement.md`,
`docs/demo/add-project-hierarchy-model.md`,
`docs/demo/scope-order-reads-to-assigned-customers.md`.

## Seams for later changes (not built here)

- **Change 5 (service-ordering):** consumes `ProductOrderCreateEvent` (the
  full accepted resource — no read-back hop) to decompose into service orders.
- **Change 6 (orchestration):** the **status-report endpoint is the seam** —
  the plan coordinator will call `POST /productOrder/{id}/fulfillmentStatusReport`
  to drive progression and cancellation confirmation; the PONR *decision* and
  the 1-year rollover live there, not here. Seam note: a state-changing report
  delivered while an order is `held` is rejected 409 — the coordinator must
  **re-report after a hold release** (the spec's chosen semantics, not worked
  around).
- **Change 9 (UI):** the four events are the feed the Studio ops cockpit and
  Project Portal status projections will consume; the contract is the
  generated-client source for `packages/api-clients`; the intake DLQ's redrive
  is a Studio operation.
- **T-13 forward obligation (agents/MCP):** the OpenAPI contract is kept
  strictly TMF622/TMF630-conformant (Galaxy extensions clearly marked) so it
  doubles as the future `order-intake` agent's MCP tool surface via AgentCore
  Gateway without rework. When that agent lands: order and event payloads are
  **untrusted tool output** (prompt-injection safe), and every agent write
  traverses this same Cedar-gated API — never direct database access.

## Links

- Contracts: `contracts/openapi/product-ordering.yaml` (1.5.0 — includes
  `expectedCompletionDate`, the field-scoped PATCH authorization, the read-only
  `auditRecord` collection, the `installedBaseReference` extension on order
  items, the `orderClassification` / `parentOrderReference` /
  `projectReference` hierarchy extensions, and the `403`/`503` TMF `Error`
  responses and policy/scoping rules on the four read operations),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0 — includes
  `ProductOrderAttributeValueChangeEvent`; the parent roll-up emission is
  documented on the existing `ProductOrderStateChangeEvent`)
- Spec deltas: `openspec/changes/archive/2026-12-06-add-product-ordering/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-23-allow-retired-versions-for-lifecycle-orders/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-23-add-entity-audit-trail/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/product-ordering/spec.md`,
  `openspec/changes/archive/2026-12-28-add-four-date-model/specs/product-ordering/spec.md`,
  `openspec/changes/scope-order-reads-to-assigned-customers/specs/product-ordering/spec.md`
  (read authorization and customer scoping — delta for this change)
- Changes: `openspec/changes/archive/2026-12-06-add-product-ordering/`,
  `openspec/changes/archive/2026-12-13-add-intake-routing-and-agreement/` (proposal, design, tasks,
  `factory/threat-model.md`),
  `openspec/changes/archive/2026-12-23-allow-retired-versions-for-lifecycle-orders/` (the
  action-aware version-state rule),
  `openspec/changes/archive/2026-12-23-add-entity-audit-trail/` (the entity audit trail),
  `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/` (lifecycle intake
  validation),
  `openspec/changes/archive/2026-12-28-add-four-date-model/` (committed date, date-change event,
  Cedar action),
  `openspec/changes/archive/2026-12-29-add-project-hierarchy-model/` (the release-driven project
  hierarchy: roll-up, child-order intake, revision paths),
  `openspec/changes/scope-order-reads-to-assigned-customers/` (policy-decided,
  fail-closed, customer-scoped order reads; the `product_order_customer`
  projection)
- ADRs: `docs/adr/0003-per-component-m2m-publisher-identity.md` (the dedicated
  publisher identity), `docs/adr/0004-component-identities-registry.md` (the
  registry that provisions it), `docs/adr/0001-hub-boundary-publish-api.md`
  (the publish boundary this component calls),
  `docs/adr/0009-product-ordering-catalog-consumption.md` (catalog reads with
  the component's own M2M identity + the `product_spec_usage` writer seam),
  `docs/adr/0018-hub-invoke-path-parameter-substitution.md` (the agreement
  read's path-parameter substitution),
  `docs/adr/0019-intake-routing-rule-conditions.md` (the routing condition
  vocabulary),
  `docs/adr/0021-per-component-transactional-audit-trail.md` (the audit
  trail's per-component transactional store),
  `docs/adr/0044-umbrella-rollup-synchronous-internal-transitions.md` (the
  umbrella roll-up's synchronous application and its two internal-only
  transitions),
  `docs/adr/0045-intake-hierarchy-reference-lookup-sync-project-management.md`
  (the child-order reference lookup and the SSM config seam / fail-closed
  semantics, as amended by this change),
  `docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md`,
  `docs/adr/0040-shared-four-date-derivation-rules.md`,
  `docs/adr/0041-dedicated-cedar-action-for-committed-date.md`,
  `docs/adr/0042-per-component-scheduled-derived-date-evaluation.md`,
  `docs/adr/0043-jeopardy-as-or-of-reason-sources.md` (the four-date model
  decisions),
  `docs/adr/0049-order-customer-scoping-projection-and-shared-read.md` (the
  `product_order_customer` projection and the shared read seam),
  `docs/adr/0050-dedicated-cedar-actions-and-permits-for-order-reads.md` (the
  dedicated read actions, resource types and additive permits)
- Contracts touched by `scope-order-reads-to-assigned-customers`:
  `contracts/openapi/product-ordering.yaml` (1.5.0) and
  `contracts/openapi/service-ordering.yaml` (1.1.0) — `403`/`503` TMF `Error`
  responses and policy/scoping descriptions on the eight read operations;
  `packages/api-clients` regenerated; no AsyncAPI change
- Contracts touched by `add-four-date-model`:
  `contracts/openapi/product-ordering.yaml` (1.4.0),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0),
  `contracts/openapi/orchestration.yaml` (1.2.0),
  `contracts/asyncapi/orchestration.yaml` (1.1.0),
  `contracts/openapi/project-management.yaml` (1.5.0),
  `contracts/asyncapi/project-management.yaml` (1.3.0)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`
- Rule-configuration / agreement-system runbook:
  `docs/runbooks/intake-routing-and-agreement.md`
- Order-read scoping runbook:
  `docs/runbooks/scope-order-reads-to-assigned-customers.md`
- Demo notes: `docs/demo/add-product-ordering.md`,
  `docs/demo/add-intake-routing-and-agreement.md`,
  `docs/demo/add-entity-audit-trail.md`,
  `docs/demo/allow-retired-versions-for-lifecycle-orders.md`,
  `docs/demo/add-installed-base-read-and-adopt.md`,
  `docs/demo/add-project-hierarchy-model.md`,
  `docs/demo/scope-order-reads-to-assigned-customers.md`