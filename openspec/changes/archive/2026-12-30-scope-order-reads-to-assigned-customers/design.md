# Design

## Context

See `proposal.md` — Why. This section records only the state and constraints that shape the approach.

**Current state (verified in the checkout).**

- `product-ordering` read handlers are authentication-only: `list_product_orders` / `get_product_order` (`services/product-ordering/src/product_ordering/orders.py:439-479`, comment "auth-only — no Cedar call, D12"), item-relationship reads (`relationships.py` GET path), cancellation reads (`cancellation.py:get_cancellation`). `GET /auditRecord` is the one Cedar-guarded read (`viewProductOrderData` on `ProductOrderAudit`, granted to `orderOperations` + `integrationEngineer`; admins ride `adminFullAccess`; no PM). Order retrieval is auth-only.
- `service-ordering` read handlers are authentication-only: `list_service_orders` / `get_service_order` (`services/service-ordering/src/service_ordering/orders.py:368-427`, "auth-only — no Cedar call, D13"), cancellation reads (`cancellation.py:get_cancellation`), decomposition-status reads (`decomposition.py:get_decomposition_run`). Commands already call `authorize(manageServiceOrder, ServiceOrder)`.
- Cedar policy store: `infra/lib/identity-stack.ts` (`buildCedarSchema()` reference schema with validation OFF; `cedarPolicies` map; `adminFullAccess`, role-keyed permits including `productOrderAuditReadAccess`, `setProductOrderCommitmentDateAccess`; `orchestrationReadAccess`, `operateNotificationsAccess`). Component stacks carry client-id-pinned policies; identity-stack deploys before ProductOrdering and ServiceOrdering. `identity-access-stack.ts` is the identity-access HTTP API and has no `CfnPolicy`.
- Customer references live in `product_order.order_payload.relatedParty` (`role: "customer"`, id at `partyOrPartyRole.id` or entry `id`; `validation.customer_party_ids`, `validation.py:457-478`). Multiple customer references per order are possible (revision/child checks intersect sets, `validation.py:486-577`). `jsonb` is not indexable (AGENTS.md §8.4, `galaxy-dsql` rule 5); stored array columns are unsupported (`text[]` is runtime-only).
- Revisions link through `product_order_revision(original_order_id, revision_order_id)` (migration `0004`). Umbrella/child revisions must carry customer references intersecting the supplemented order; a **transactional** revision may carry none (`accept.py:1097-1128`, `validation.py`).
- `service_order.product_order_id` is a typed `text` column with async index `service_order_product_order_idx` (migration `0007`); the service order `order_payload` holds a decomposition-time `relatedParty` snapshot (`decomposition.py:854-862`).
- `relatedParty` is a patchable field on product-order and service-order PATCH in `acknowledged`/`inProgress`; `product-ordering` PATCH replaces `order_payload.relatedParty` via `update_order_content` in one transaction and emits `ProductOrderAttributeValueChangeEvent` only when a date field changed.
- Delivered authorization pattern (`project-management/reads.py`; `py-common/policy.py`; `py-common/directory.py`; ADR-0024): `authorize()` = one Verified Permissions `IsAuthorized` call, fail closed (ALLOW → proceed; deny → audited `denied` + TMF 403; policy error/timeout 3 s no retry → audited `failed` + TMF 503; audit-write failure → contained 500, request stays denied). User principal inline entity carries `roles` (`cognito:groups`) and `sub`; `assignedCustomers` is resolved per decision from `identity_customer_assignment` and, only for `programManager`, `identity_program_assignment` → supervised PMs' customers (`directory.customer_scope`: own + supervised union). Collection reads: one collection-typed decision + handler SQL row filter on the scope; direct item reads: load → per-item decision with `targetCustomer`.
- `infra/lib/product-ordering-stack.ts` and `service-ordering-stack.ts` already set `GALAXY_VP_POLICY_STORE_ID`, grant `verifiedpermissions:IsAuthorized` on `policyStoreArn`, and grant DSQL access to the shared Foundation cluster (`GALAXY_DSQL_HOST`, `admin` role). No VPC. Product-ordering runs a migrations custom resource (`infra/lambda/product-ordering-migrations`, content-hash triggered); service-ordering has its own.
- Dev data: the **2026-12-29 baseline snapshot** was 384 product orders (60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 with no customer) and 100 service orders (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer). Dev seed data drifts with release smokes (D1): the **2026-12-30 measured state** is 395 product orders (64 `customer-a`, 34 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 with no customer) and 185 service orders at idle (163 from no-customer product orders, 10 `customer-a`, 12 `party-acme`; 189 during the cloud-suite run including its throwaway orders); `product_order_customer` holds 132 own rows and 0 inherited rows (all 28 revisions are of no-customer orders). Dev expectations are therefore derived at runtime from live admin reads/projection, never pinned to a fixed snapshot.

**Constraints.**

- Specs are fixed (the three deltas in `specs/`; `specDigest 722909bf…`): customer-scoped caller = holds `customerProjectManager` or `programManager` and none of `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`; orders with no customer hidden from scoped callers; transactional revisions inherit the supplemented order's customer; service-order scope uses the product order's current references at read time; `productOrderId` filter on an unknown/out-of-scope product order refused 403 for scoped callers; every read requires a policy decision, fail closed (403/503).
- Out of scope (roadmap rows 30/31): no customer filter, search attributes, Studio/Portal pages, order contents, new endpoints, new fields, new roles, new events, writes, UI changes, audit changes. Agent/MCP: none exist for these components.
- AGENTS.md: §8.4 DSQL rules (parameterized SQL, `CREATE INDEX ASYNC`, promote filtered fields to typed columns, OCC retries, one DDL statement per transaction), §8.6 security (authenticated APIs, fail closed, verified authorizations, input validation), §2.4 events unchanged, §7 AWS constraints.
- Only `product-ordering`, `service-ordering`, `identity-access` (spec) and the shared `py-common` helper are touched; writes stay within the status owner's scope for this stage (`design.md`, `docs/adr/*`).

## Goals / Non-Goals

**Goals:**

- Close the OM-SEC-02 gap for every order read path of both components (collections, single orders, item relationships, cancellations, decomposition status) with one identical rule and one fail-closed policy path.
- Make customer scoping a queryable, indexed predicate so `X-Total-Count`, `X-Result-Count`, paging and the `state` filter count only visible orders, at showcase volume with growth headroom.
- Resolve order customer attribution exactly as the specs require: stored `relatedParty` customer references; transactional revision inheritance through `product_order_revision`; service-order scope from the product order's current references at read time; immediate effect of assignment, role and `relatedParty` PATCH changes.
- Keep audit-history authorization, unrestricted roles, machine callers, writes, events, contracts' resource shapes and both UIs unchanged apart from the new 403/503 read responses.

**Non-Goals (design-level):**

- No customer search filter, search attributes, Studio Orders/Umbrella pages, order contents or Portal changes (rows 30/31); no customer filter is added to either collection.
- No write-path redesign, no `relatedParty` validation change, no project-to-order customer reconciliation (accepted limitation kept).
- No event, endpoint, field, role, secret, queue or new always-on resource; no agent/MCP tool work.
- No cross-Region, VPC or paid standing infrastructure; no change to the identity directory tables or the existing Cedar permits.

## Decisions

### D1 — Order customer attribution and the queryable projection (ADR-0049)

**Decision.** A typed table `product_order_customer(product_order_id uuid, customer_key text, inherited boolean, created_at)` — primary key `(product_order_id, customer_key)`, `CREATE INDEX ASYNC` on `customer_key`, FK to `product_order(id)` — owned and written only by `product-ordering`, holding each order's **effective** customer set (the stored `relatedParty` `role: customer` ids, or the supplemented order's effective rows for a revision without its own customer reference). `product-ordering` filters its collection with `EXISTS (… c.product_order_id = po.id AND c.customer_key = ANY(%s))` and resolves item `targetCustomers` from the rows of the order. `service-ordering` joins its own `service_order.product_order_id` to the same table (read-only) for the collection/count predicate and resolves item/sub-resource `targetCustomers` by product order id. Rows are maintained **in the same transaction** as the order write: sync and async accept (both run the one accept module) insert own rows or the inherited copy at revision acceptance; `PATCH` with `relatedParty` replaces the order's rows and recopies the rows of revisions of that order that have `inherited = true` (via `product_order_revision`); an idempotent DML backfill populates existing orders and inherited revision rows. No rows for an order with no customer reference.

**Rationale.** `jsonb` cannot be indexed and stored arrays are unsupported, so filtering `order_payload` cannot drive scoped paged totals. A narrow projection serves both components with one indexed predicate, supports multiple customer references per order, and makes a `relatedParty` PATCH move the order and its service orders together on the next request with no event and no staleness. Service-ordering reading the projection read-only extends the already-sanctioned shared-cluster directory read pattern; it never reads `product_order` or its payload. See ADR-0049 for the rejected alternatives (typed array/`jsonb` column, JSON filter, HTTP N+1 to product-ordering, event-fed projection in service-ordering, snapshot-based scoping, read-time recursive inheritance).

### D2 — Dedicated Cedar actions, resource types and permits (ADR-0050)

**Decision.** Introduce two new Cedar actions, `readProductOrderData` and `readServiceOrderData` (do **not** reuse `viewProductOrderData`, which stays on `ProductOrderAudit` for `GET /auditRecord`), with new resource types `ProductOrderCollection`, `ServiceOrderCollection`, `ServiceOrderDecomposition` and reuse of existing record types `ProductOrder` and `ServiceOrder`. Schema actions/resource types and five additive permits live in `infra/lib/identity-stack.ts` (`buildCedarSchema()` and `cedarPolicies`): `orderReadUnrestricted` (User: `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`, or neither scoped role — covers mixed-role precedence and "none of the scoped roles"), `orderReadScopedCollections` (User: scoped roles and no unrestricted role; both collection types), `orderReadScopedProductOrderRecord` (`readProductOrderData` on `ProductOrder`, scoped roles, `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`), `orderReadScopedServiceOrderRecord` (`readServiceOrderData` on `ServiceOrder` or `ServiceOrderDecomposition`, same condition), `orderReadClient` (`principal is Client`, both actions, any resource; the unchanged `GALAXY_AUTH_AUDIENCE` lists are the registered-system boundary). Admin also rides `adminFullAccess`; no existing policy changes.

**Rationale.** One authored rule for both components prevents drift; separate actions keep audit-history and order-read permissions independent and testable; the overlap test in Cedar lets the policy service decide multi-customer orders without the handler choosing a customer; permits in identity-stack match where the policy store, schema and identity-owned role permits (`productOrderAuditReadAccess`) already live. Audit history stays exactly as delivered (PM refused, `orderOperations`/`integrationEngineer` allowed, clients denied). Alternatives rejected: reusing `viewProductOrderData`; one shared action; permits per component stack or in `identity-access-stack.ts`; named-client permits; handler-computed customer intersection.

### D3 — Shared decision helper and `targetCustomers` context

**Decision.** Add one shared helper in `packages/py-common` (e.g. `order_scope.py` / extension of `directory.py`) that (a) classifies a user caller as customer-scoped by the spec definition (roles check only — the rule `holds PM or PGM and none of admin/orderOperations/integrationEngineer/internalReadOnly`) and (b) returns the caller's assigned customer keys via the delivered `galaxy_common.directory.customer_scope` (own + supervised union; clients and unrestricted callers get no filter). Extend the single `authorize()` path to carry an optional `targetCustomers` set (a new context key converted with the existing `_to_cedar_value`, or passed via `extra_context`; the item decision always includes it, the empty set when the order has no customer). Both components call this helper and the same actions — no second implementation of the scoped definition.

**Rationale.** The "customer-scoped" precedence and the program-manager union are already resolved by `customer_scope`; a shared predicate prevents product-ordering and service-ordering from diverging (the SV-1 class of defect). Cedar `containsAny` on sets is a documented Cedar operator; if the deployed Verified Permissions engine does not support it, the fallback in py-common evaluates the item decision per distinct customer key and allows on the first ALLOW (semantics unchanged; flagged for build verification).

### D4 — Handler flow, order of checks and information-leak controls (identical for both components)

**Decision.** Every read handler follows the same sequence:

1. **Parse/validate** request: paging bounds (`offset ≥ 0`, `1 ≤ limit ≤ 1000`), `state` enum, `fields=` allow-list, UUID path id (malformed → 404), `productOrderId` UUID (malformed → 400) — as today, before any policy call; 400 for schema violations.
2. **Gate decision — always, before loading anything:** `authorize` on the collection resource (`readProductOrderData` / `ProductOrderCollection`, `readServiceOrderData` / `ServiceOrderCollection`, no target). Deny → TMF 403 with no order data; policy unavailable → TMF 503. This makes an unauthorized caller unable to probe existence and makes the outage fail closed before any load.
3. **Collection reads:** for a customer-scoped user apply the SQL row filter (`customer_key = ANY(%s)` on the projection via `EXISTS`) in the same predicate as the count and the page (`state` filter combined, newest-first order unchanged); unrestricted callers keep the existing query. Return scoped `X-Total-Count`/`X-Result-Count` and the page; never post-filter in Python. Empty scope returns 200 with 0 items and count 0.
4. **Single/sub-resource reads:** load the target by id (404 unknown). Then **item decision** on the record resource: `resource_id` = the record id (parent product-order id for item relationships and product-order cancellations; service-order id for service-order cancellations; product-order id for `ServiceOrderDecomposition`), `targetCustomers` = the effective customer keys of the parent order (projection rows; empty when none). Deny → TMF 403, no data (this is the no-customer and out-of-scope refusal). Allow → load children (items/relationships/cancellation/report) and return 200.
5. **`serviceOrder?productOrderId=` for a customer-scoped caller:** resolve the named product order's effective customer keys from the projection; if the product order is unknown (no rows) or shares no assigned customer → 403 TMF `Error`, no orders and no count (existence not disclosed). Intersecting → proceed with the filter plus the scoped predicate. Unrestricted callers keep today's behavior (unknown id yields an empty 200 list).
6. **Error bodies never carry order data:** TMF `Error` only (`code`, `reason`, `message`, `status`); messages are generic ("Access denied" / "Product order not found" / policy unavailable), never echo customer keys, external ids, items or payload fields. Denials and 503s reuse the existing `authorize()` audit entries (`denied` / `failed`, target = resource type[:id]); success reads write nothing.
7. **Audit-history reads (`GET /auditRecord`) untouched:** `viewProductOrderData` on `ProductOrderAudit`, existing permits, PM 403.

**Rationale.** Mirrors the delivered project-management order (collection decision + SQL row filter; load → per-item decision) and the `PATCH` precedent that authorizes before loading. Counts and pages share one predicate so totals are exact, never computed from a page. Two decisions per single read (gate + item) are required to fail closed before load; the cost is bounded (see NFRs).

### D5 — Unchanged paths (explicit)

**Decision.** No change to: product-order and service-order commands (POST accept, PATCH, hold/unhold, reports, cancellation, item-relationship POST, decomposition trigger), their authorization, state transitions or outbox events; the canonical audit-history read; the OpenAPI resource shapes, paths, parameters and fields of all read operations (only 403/503 responses and descriptions are added); any UI (Project Portal `HierarchyPanel` reads `GET /productOrder/{id}` for a project's umbrella/child orders; with the documented precondition that those orders carry the project's customer, reads stay 200 for the assigned PM; Studio order operations/admin reads stay 200); machine callers (service-ordering's product-order read during decomposition, notifications' `projectPm` resolution, project-management's order reads, orchestration) keep full access through the existing client-credentials audience entries and the new `orderReadClient` permit; MCP/agents (no order-read tools exist); identity-access tables/roles/assignments; no PATCH-time revalidation or project reconciliation (accepted limitation stands in `proposal.md`).

### D6 — Contracts and generated clients

**Decision.** In `contracts/openapi/product-ordering.yaml` and `service-ordering.yaml` add `403` and `503` TMF `Error` responses to the eight read operations (four per component: `GET /productOrder`, `/productOrder/{id}`, `/productOrder/{id}/productOrderItemRelationship`, `/cancelProductOrder/{id}`; `GET /serviceOrder`, `/serviceOrder/{id}`, `/cancelServiceOrder/{id}`, `/decomposition/{productOrderId}`), and replace the "Authentication only — any caller with a valid access token may read orders" descriptions with the policy-decision and customer-scoped rules (including the `productOrderId` 403 rule). `GET /auditRecord` and all command operations are untouched. Regenerate `packages/api-clients` (`contracts` → clients); `npx --yes @redocly/cli lint` clean. No AsyncAPI change.

### D7 — Infrastructure wiring, migrations and stack tests

**Decision.** Explicit wiring (all additive, no new resource):

- `infra/lib/identity-stack.ts`: add the two actions and three resource types to `buildCedarSchema()`; add the five `cedarPolicies` entries (VP names `name/orderReadUnrestricted`, `name/orderReadScopedCollections`, `name/orderReadScopedProductOrderRecord`, `name/orderReadScopedServiceOrderRecord`, `name/orderReadClient`), all with the `principal is User`/`is Client` guards (ICA-08) and existing audit/command policies untouched. The store `validationSettings.mode` stays `OFF`.
- `infra/lib/product-ordering-stack.ts`: **no env or IAM change needed** — `GALAXY_VP_POLICY_STORE_ID` (line 480), `verifiedpermissions:IsAuthorized` on `policyStoreArn` (lines 546-549) and DSQL `DbConnect`/`DbConnectAdmin` on the shared cluster (lines 538-541) are already present; the policy helper reads the identity directory on the same provider. The migrations custom resource (`MigrationFunction`, `contentHash: bundledContentHash(...)`, lines 312-348) re-runs because the bundled migration set changes (`infra/lambda/product-ordering-migrations` copies `services/product-ordering/migrations/` + outbox; parity test must pass). New migrations (proposed numbering, after `0036`): `0037_product_order_customer.sql` (CREATE TABLE), `0038_idx_product_order_customer_customer.sql` (CREATE INDEX ASYNC), `0039_backfill_product_order_customer.sql` (DML-only own refs), `0040_backfill_product_order_customer_revisions.sql` (DML-only inherited rows; one statement per file) — final numbering agreed with the factory at build.
- `infra/lib/service-ordering-stack.ts`: **no env or IAM change needed** — `GALAXY_VP_POLICY_STORE_ID` (line 331), `IsAuthorized` on `policyStoreArn` (lines 367-370), DSQL grants (lines 359-362) already present; no new migration (its queries join the product-ordering-owned projection via the existing `service_order_product_order_idx`; table existence guaranteed by the delivered deploy order ProductOrdering → ServiceOrdering). No audience change in either stack (existing consumer client ids already in `GALAXY_AUTH_AUDIENCE`: product-ordering line 493 includes service-ordering, project-management, orchestration, notifications; service-ordering line 337 includes orchestration and its own M2M client).
- `infra/lib/identity-access-stack.ts`: no change (HTTP API only; no `CfnPolicy`).
- Stack tests to update/extend: `infra/test/identity-stack.test.ts` (policy count 13 → 18; role-keyed count; `action ==` count; new policy statement assertions: scoped roles + negation, `containsAny(context.targetCustomers)`, `principal is Client`; schema actions/resources; existing `productOrderAuditReadAccess` unchanged; every new resource type has an entityType), `infra/test/product-ordering-stack.test.ts` (migrations bundle includes new files / content hash trigger; no new resource, env, secret, queue; `IsAuthorized` still on policy store ARN; no `events:PutEvents`), `infra/test/service-ordering-stack.test.ts` (same invariants; migration set unchanged or documented), `infra/test/identity-access-stack.test.ts` (assert no Cedar policy was added there / stack unchanged).

### D8 — Failure and recovery semantics

**Decision.** Fail closed at every decision: missing/invalid token → 401 (existing `tmf_handler`); policy deny → 403; policy service error/timeout (3 s, no retry) or identity-directory read failure inside `authorize()` → 503 TMF `Error`; audit write failure on a deny → contained 500 while staying denied (existing TM-05). Read-only handlers are retry-safe; no idempotency key is needed (existing GET bypass, ICA-13). The projection update shares the write transaction, so an OCC conflict (`40001`/`OC000`) or failure rolls back both order content and projection and is retried by the existing `galaxy_common.db.transaction()` (≤5 attempts, jittered backoff); order content and projection cannot diverge. A missing projection row (e.g. an un-backfilled legacy order) fails closed: the order has no customer keys, so a customer-scoped caller cannot see it and unrestricted callers still can. No queue, DLQ, outbox or event recovery is introduced.

## Risks / Trade-offs

- **`containsAny` availability in the deployed Verified Permissions Cedar engine** → build-stage verification against real VP (the m-0015 lesson) at dev smoke; fallback: py-common per-customer-key item decision loop with the existing `contains(targetCustomer)` condition, identical semantics and no spec/approach/task change (ADR-0050 §7).
- **Cross-component shared-table read deviates from the `galaxy-dsql` default "use its API or events"** → narrow projection only (order id, customer key, inherited flag), written only by `product-ordering`, documented in ADR-0049; any change to its columns is a shared-contract change. Alternative (HTTP N+1 / event-fed projection) breaks totals or read-time semantics.
- **Backfill correctness on existing dev data** → DML backfill extracted with the same rules as `validation.customer_party_ids`, idempotent, parity-tested; dev verification derives expected rows at runtime from live admin reads/projection (own rows = customer-bearing orders; inherited rows = revisions without own refs whose ancestor has references — 2026-12-30 measured 132 own, 0 inherited because all 28 revisions are of no-customer orders; the 2026-12-29 snapshot was 121 own) and asserts a backfill re-run is a no-op; a missed row fails closed (hidden from scoped callers, never leaked). Re-run is a no-op (`ON CONFLICT DO NOTHING`).
- **Latency/cost of two policy decisions per single read** → gate decision aborts on deny/outage before the second call; budgets in NFRs (≤2 `IsAuthorized`, ≤8 DSQL round trips per single read, ≤12 for a supervised PGM); VP is per-request priced, no standing charge.
- **`relatedParty` PATCH propagation to inheriting revisions adds projection writes and possible OCC contention** → same transaction with existing bounded retry; correctness scenarios (revision inheritance, revision with own ref, PATCH move, revision of no-customer order) covered by tests; revisions without own refs following the supplemented order is the spec's "belongs to the customer of the order it supplements" at read time.
- **Existing tests pin auth-only reads and will fail once the decision lands** → planned updates in `tests/contract/test_service_ordering_contract.py::test_service_ordering__any_authenticated_caller__can_read`, `tests/security/test_product_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`, `tests/security/test_service_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`; new contract/security/integration tests per scenario; zero remaining assertions of 200 on a policy deny.
- **Broad read for users holding none of the scoped roles (e.g. `catalogManager`) and 200-empty for an unassigned PM** → spec-mandated (assumption recorded in proposal); security reviewer sees the policy text; deny/allow still decided by VP.
- **Accepted limitation (out of scope): `relatedParty` PATCH on a project-linked order** → the old customer's PM receives 403 from the Portal hierarchy read while the project remains with the old customer; recorded in proposal Out of scope, no write/UI change.
- **Policy placement in identity-stack couples both components to one policy set** → intentional single rule; the customer-scoped definition and permits live in one file; component stacks' client-pinned policies untouched.
- **Schema validation is OFF** → schema/policy errors caught by `identity-stack.test.ts` assertions and real-Cedar dev smoke, the delivered posture.

## Migration Plan

1. **Identity stack** first (delivered deploy order): schema actions/types and five additive policies in the existing policy store. No endpoint behavior changes while handlers are still auth-only; new actions unused. Rollback: remove the additive policies/schema entries; no data change.
2. **ProductOrdering stack**: deploy new handler code and migration set (`0037`–`0040` through the existing migrations CR; content hash re-runs the idempotent migration runner). Backfill fills existing orders and inherited revision rows in the same deploy. Verify live dev counts (derived, not fixed: PM total = the live `customer-a` subset, admin total = all orders; 2026-12-30 measured 395 product orders with 64 `customer-a`; projection 132 own / 0 inherited rows), then the smoke script. Rollback of the stack is additive-safe for data (new table/rows may remain); reverting the handler code would restore auth-only reads and must be treated as a security regression, not a rollback option.
3. **ServiceOrdering stack**: handler code only (the projection table already exists because ProductOrdering deploys before ServiceOrdering); no migration, no env/IAM change. Verify PM service-order totals (30) and admin (100).
4. **Contracts/clients**: OpenAPI 403/503 edits, `packages/api-clients` regenerated, Redocly lint; no AsyncAPI change. Deploy smoke (`scripts/smoke_scope_order_reads.py` on dev with real Cedar) and performance measurement; docs runbook and demo note are a later stage's scope.
5. **Rollback strategy**: additive schema and policies; the only irreversible effect is the read-scoping behavior itself (reverting it reopens the OM-SEC-02 gap). Roll back individual stacks only for a non-security defect; never re-enable auth-only reads as "rollback". Backfill and migrations are idempotent and safe to re-run. No downtime: read paths change behavior on deploy; writes and events unchanged.

## Open Questions

- **Verified Permissions `containsAny` support** — verified at build with real Cedar; fallback in D3 preserves semantics and changes no spec, approach or task. (Deferrable verification, not a design choice.)
- **Policy and resource-type identifier spelling** (`readProductOrderData` / `readServiceOrderData`; `ServiceOrderDecomposition` vs another name for the decomposition-status record type) — cosmetic, fixed at detailed design and in the schema/stack-test assertions; no contract or behavior impact. `contracts/` and `tests/` may adjust names without changing this design.

Advisory spec wording (SV-10 audit-history phrasing, SV-11 "own assignments and the supervised union") does not change behavior; routed to the tech-writer at the docs stage as the validator recorded.

## High-level design

### Component view

```mermaid
flowchart LR
    subgraph UIs["UIs (existing, unchanged)"]
        PORTAL["Project Portal — PM<br/>HierarchyPanel GET /productOrder/{id}"]
        STUDIO["Galaxy Studio — orderOperations / admin<br/>orders and umbrella views"]
    end

    subgraph Clients["Machine callers (existing, unchanged)"]
        SO_CLIENT["service-ordering M2M client<br/>product-order read during decomposition"]
        NOTIF["notifications M2M client<br/>projectPm resolution"]
        PM_CLIENT["project-management M2M client<br/>order views"]
        ORCH["orchestration M2M client<br/>plan build / reads"]
    end

    subgraph Auth["AuthN / AuthZ (existing store, NEW actions and policies)"]
        COG["Cognito user pool + M2M clients<br/>groups: customerProjectManager, programManager,<br/>admin, orderOperations, integrationEngineer, internalReadOnly"]
        VP["Verified Permissions policy store<br/>NEW: readProductOrderData, readServiceOrderData,<br/>ProductOrderCollection, ServiceOrderCollection,<br/>ServiceOrderDecomposition + 5 additive permits"]
        DIR[("Identity directory tables (existing, shared DSQL)<br/>identity_customer_assignment,<br/>identity_program_assignment, identity_audit_entry")]
    end

    subgraph PO["product-ordering (existing component)"]
        POR["Router Lambda (existing)<br/>READ handlers CHANGED: list, item,<br/>item relationships, cancellation GET;<br/>NEW gate + item policy decisions and scoped SQL"]
        POMIG["Migrations CR + Lambda (existing)<br/>NEW migrations: product_order_customer,<br/>async index, 2 DML backfills"]
        PODB[("Aurora DSQL — product-ordering tables (existing)<br/>product_order, items, relationships,<br/>revision link, cancellations, audit<br/>NEW: product_order_customer (effective customer projection)")]
    end

    subgraph SO["service-ordering (existing component)"]
        SOR["Router Lambda (existing)<br/>READ handlers CHANGED: list, item,<br/>cancellation GET, decomposition run GET;<br/>same gate + item decisions and scoped SQL JOIN"]
        SODB[("Aurora DSQL — service-ordering tables (existing)<br/>service_order (typed product_order_id), items,<br/>decomposition_run, cancellations, revisions")]
    end

    subgraph Shared["packages/py-common (shared, CHANGED additively)"]
        PYC["policy.authorize (fail closed) +<br/>NEW order-scope helper (customer-scoped predicate,<br/>targetCustomers context)"]
    end

    subgraph Unchanged["Unchanged surfaces"]
        APIGW["API Gateway HTTP APIs (existing, handler-side JWT)"]
        AUDIT["GET /auditRecord (unchanged: viewProductOrderData,<br/>orderOperations/integrationEngineer only, no PM)"]
        BUS["EventBridge bus / outbox (NOT involved — no events)"]
    end

    PORTAL --> APIGW
    STUDIO --> APIGW
    SO_CLIENT --> APIGW
    NOTIF --> APIGW
    PM_CLIENT --> APIGW
    ORCH --> APIGW
    APIGW --> POR
    APIGW --> SOR
    PORTAL -.->|Portal hierarchy read| POR
    POR --> PYC
    SOR --> PYC
    PYC -->|"IsAuthorized (fail closed, 403/503)"| VP
    PYC -->|"decision-time reads (assignedCustomers, supervision)"| DIR
    PYC -->|"deny / failed audit entry"| DIR
    COG -.->|"JWT / roles"| PORTAL
    COG -.->|"M2M tokens"| SO_CLIENT
    POR --> PODB
    SOR --> SODB
    SOR -->|"READ-ONLY join on product_order_id (NEW shared-read seam, ADR-0049)"| PODB
    POR --> AUDIT
    POMIG --> PODB
    BUS -.->|"no new event; existing outbox unchanged"| POR
```

New (marked above): the `product_order_customer` projection and its three migrations; the two Cedar actions, three resource types and five permits; the py-common order-scope helper and `targetCustomers` context; the changed read handlers in both components; the read-only service-ordering → projection join. Existing and structurally untouched: API Gateway, Cognito, the policy store's other policies, identity directory tables, all other product-ordering/service-ordering tables, the event hub, both UIs, machine consumers, audit-history reads, writes.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-ordering` | Authorize and scope product-order reads: collection gate + row filter, single-order item decision, item-relationship and cancellation sub-resources; maintain `product_order_customer` in the accept/PATCH transactions; backfill existing rows | TMF622: `GET /productOrder`, `GET /productOrder/{id}`, `GET /productOrder/{id}/productOrderItemRelationship`, `GET /cancelProductOrder/{id}` (TMF630 paging/fields/errors) | `product-ordering` |
| `product-ordering` | Keep audit-history read authorization unchanged; keep writes and their authorization unchanged | TMF622 + TMF630 `auditRecord` (unchanged); `PATCH /productOrder/{id}` unchanged except projection maintenance in the same transaction | `product-ordering` |
| `service-ordering` | Authorize and scope service-order reads: collection gate + scoped join/count, single-order item decision, cancellation and decomposition-status sub-resources; `productOrderId` filter refusal 403 for scoped callers; resolve scope from the product order's current references via the projection | TMF641: `GET /serviceOrder`, `GET /serviceOrder/{id}`, `GET /cancelServiceOrder/{id}`, `GET /decomposition/{productOrderId}` (Galaxy extension; TMF630 conventions) | `service-ordering` |
| `identity-access` / Cedar policy store (`identity-stack.ts`) | Define the customer-scoped order-read rule as actions, resource types and additive permits; decision-time assignment and supervision context (delivered `customer_scope`), fail closed | TMF672-shaped role model (unchanged roles/groups); Verified Permissions policy set | `identity-access` |
| `packages/py-common` | One shared customer-scoped predicate, `targetCustomers` context and fail-closed `authorize()` path; `customer_scope` union reused | — | shared |
| Aurora DSQL (shared cluster) | Store order, service-order, identity directory and the new `product_order_customer` projection; indexed scoped predicates and OCC-safe projection writes | — | data |
| Project Portal / Galaxy Studio | No change; Portal keeps reading `GET /productOrder/{id}` under the documented precondition; Studio operations/admin unchanged | — | `project-portal`, `studio` |
| Machine consumers (`service-ordering`, `project-management`, `notifications`, `orchestration`) | No change; client-credentials calls pass the new `orderReadClient` permit and read all orders | — | existing |

No new TMF API, resource, field, event or endpoint is introduced. `403` and `503` TMF `Error` responses are documented on the read operations; `X-Total-Count`/`X-Result-Count` count visible orders only.

### Key flows

**Flow 1 — Sync main path: a customer-scoped PM lists product orders and opens an assigned order (allow).**

```mermaid
sequenceDiagram
    autonumber
    participant PM as galaxy-pm (Project Portal)
    participant GW as API Gateway + handler JWT auth (existing)
    participant PO as product-ordering router
    participant PC as py-common policy.authorize
    participant DIR as Identity directory (shared DSQL)
    participant VP as Verified Permissions (existing store, NEW actions/policies)
    participant DB as Aurora DSQL (product_order + NEW product_order_customer)

    PM->>GW: GET /productOrder?offset=0&limit=50 (Bearer JWT)
    GW->>PO: authenticated request (401 without token)
    PO->>PO: parse paging / state / fields (400 on schema violation)
    PO->>PC: authorize(readProductOrderData, ProductOrderCollection)
    PC->>DIR: customer_scope(sub=galaxy-pm, roles=[customerProjectManager])
    DIR-->>PC: assignedCustomers = [customer-a]
    PC->>VP: IsAuthorized(User, readProductOrderData, ProductOrderCollection, assignedCustomers)
    VP-->>PC: ALLOW (orderReadScopedCollections)
    PC-->>PO: allow
    PO->>PO: customer-scoped caller -> SQL row filter [customer-a]
    PO->>DB: COUNT + page WHERE EXISTS product_order_customer(customer_key = ANY(['customer-a']))
    DB-->>PO: total 60, page 50, all customer-a
    PO-->>PM: 200, 50 orders, X-Total-Count 60, X-Result-Count 50

    PM->>GW: GET /productOrder/po-a
    GW->>PO: authenticated request
    PO->>PO: parse fields + UUID
    PO->>PC: gate authorize(readProductOrderData, ProductOrderCollection)
    PC->>VP: IsAuthorized(gate)
    VP-->>PC: ALLOW
    PO->>DB: load product_order po-a + items
    DB-->>PO: order exists
    PO->>DB: SELECT customer_key FROM product_order_customer WHERE product_order_id = po-a
    DB-->>PO: [customer-a]
    PO->>PC: authorize(readProductOrderData, ProductOrder, resource_id=po-a, targetCustomers=[customer-a])
    PC->>VP: IsAuthorized(item, context.targetCustomers)
    VP-->>PC: ALLOW (orderReadScopedProductOrderRecord, containsAny)
    PO-->>PM: 200 with order and its 2 items
```

**Flow 2 — Async path: async intake maintains the projection, and a service-order read resolves scope from the projection at read time.**

```mermaid
sequenceDiagram
    autonumber
    participant CPQ as CPQ simulator (existing)
    participant IDQ as intake SQS queue + consumer (existing, one accept module)
    participant DB as Aurora DSQL (shared)
    participant PM as galaxy-pm (Project Portal)
    participant SO as service-ordering router
    participant PC as py-common policy.authorize
    participant VP as Verified Permissions

    CPQ->>IDQ: async ProductOrder message (externalId natural key)
    IDQ->>IDQ: accept module (same code as sync entry; no JWT/Cedar step)
    IDQ->>DB: txn: INSERT product_order + items + revision link (if revision) + audit + outbox
    IDQ->>DB: same txn: INSERT product_order_customer (own refs, or supplemented order's effective rows for a revision without relatedParty, inherited=true)
    DB-->>IDQ: commit (existing outbox event unchanged; no new event)
    Note over IDQ,DB: no projection staleness window and no event needed for scope

    PM->>SO: GET /serviceOrder?offset=0&limit=50
    SO->>PC: gate authorize(readServiceOrderData, ServiceOrderCollection)
    PC->>VP: IsAuthorized(gate)
    VP-->>SO: ALLOW
    SO->>DB: COUNT + page FROM service_order WHERE EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id = service_order.product_order_id AND c.customer_key = ANY(['customer-a']))
    DB-->>SO: total 30, 30 customer-a orders (40 no-customer and other customers excluded)
    SO-->>PM: 200, X-Total-Count 30, X-Result-Count 30

    PM->>SO: GET /serviceOrder/so-a
    SO->>PC: gate authorize(readServiceOrderData, ServiceOrderCollection)
    PC->>VP: IsAuthorized(gate)
    VP-->>SO: ALLOW
    SO->>DB: load service_order so-a (product_order_id = po-a)
    SO->>DB: SELECT customer_key FROM product_order_customer WHERE product_order_id = po-a
    DB-->>SO: [customer-a]
    SO->>PC: authorize(readServiceOrderData, ServiceOrder, resource_id=so-a, targetCustomers=[customer-a])
    PC->>VP: IsAuthorized(item, containsAny)
    VP-->>SO: ALLOW
    SO-->>PM: 200 service order and items
```

**Flow 3 — Write path that moves scope: `PATCH relatedParty` updates the order and its service orders synchronously (authorization unchanged).**

```mermaid
sequenceDiagram
    autonumber
    participant OPS as orderOperations / admin (Studio)
    participant PO as product-ordering router
    participant SO as service-ordering router
    participant VP as Verified Permissions
    participant DB as Aurora DSQL (shared)
    participant PMB as pm-b (customer-b)
    participant PMA as galaxy-pm (customer-a)

    OPS->>PO: PATCH /productOrder/po-a (merge-patch relatedParty = customer-b)
    PO->>VP: unchanged field-scoped decisions (manageProductOrder / setProductOrderCommitmentDate)
    VP-->>PO: ALLOW
    PO->>DB: txn: load po-a, state guard (acknowledged/inProgress), payload validation
    PO->>DB: same txn: UPDATE product_order order_payload
    PO->>DB: same txn: DELETE + INSERT product_order_customer for po-a -> [customer-b]
    PO->>DB: same txn: revisions of po-a with inherited rows -> recopy [customer-b]
    DB-->>PO: commit (audit update entry; date event only if a date changed)
    PO-->>OPS: 200 po-a

    PMB->>PO: GET /productOrder/po-a
    PO->>VP: gate ALLOW; item ALLOW (targetCustomers=[customer-b])
    PO-->>PMB: 200 po-a
    PMB->>SO: GET /serviceOrder/so-a
    SO->>VP: gate ALLOW; load so-a -> product_order_id po-a
    SO->>DB: SELECT customer_key FROM product_order_customer WHERE product_order_id = po-a
    DB-->>SO: [customer-b]
    SO->>VP: item ALLOW (targetCustomers=[customer-b])
    SO-->>PMB: 200 so-a

    PMA->>PO: GET /productOrder/po-a
    PO->>VP: gate ALLOW; item targetCustomers=[customer-b] -> IMPLICIT_DENY
    PO-->>PMA: 403 TMF Error, no order data
    PMA->>SO: GET /serviceOrder/so-a
    SO->>VP: gate ALLOW; item targetCustomers=[customer-b] -> IMPLICIT_DENY
    SO-->>PMA: 403 TMF Error, no data; so-a absent from PMA's collection
```

*(A service-order-only `PATCH relatedParty` does not touch `product_order_customer`, so scope is unchanged; the service order's own snapshot is data, not scope.)*

**Flow 4 — Failure path: policy-service outage (503), out-of-scope/no-customer deny (403) and unknown id (404).**

```mermaid
sequenceDiagram
    autonumber
    participant U as caller
    participant PO as router (product-ordering or service-ordering)
    participant PC as py-common policy.authorize
    participant VP as Verified Permissions
    participant DIR as Identity directory (shared DSQL)
    participant DB as Aurora DSQL

    U->>PO: GET read (list or item)
    PO->>PC: gate authorize(read*OrderData, *Collection)
    PC->>VP: IsAuthorized (3 s timeout, no retry)
    alt policy service unavailable (timeout / throttling / error)
        VP-->>PC: error/timeout
        PC->>DIR: INSERT identity_audit_entry (outcome=failed, correlation_id)
        PC-->>PO: TmfApiError(DOWNSTREAM_UNAVAILABLE, PolicyServiceUnavailable)
        PO-->>U: 503 TMF Error, no order data; failure logged with correlation id
    else gate allowed, item decision denies (out of scope or no customer)
        VP-->>PC: ALLOW (gate)
        PO->>DB: load by id (exists)
        PO->>DB: SELECT customer_key FROM product_order_customer WHERE product_order_id = ...
        DB-->>PO: [customer-b] or [] (no customer)
        PO->>PC: authorize(record, resource_id, targetCustomers)
        PC->>VP: IsAuthorized(item)
        VP-->>PC: IMPLICIT_DENY (containsAny false)
        PC->>DIR: INSERT identity_audit_entry (outcome=denied)
        PC-->>PO: TmfApiError(AUTHORIZATION)
        PO-->>U: 403 TMF Error, no order data
    else gate allowed, unknown id
        PO->>DB: load by id -> none
        PO-->>U: 404 TMF Error (no data)
    else gate allowed, policy deny on gate
        VP-->>PC: EXPLICIT_DENY / IMPLICIT_DENY
        PC->>DIR: INSERT identity_audit_entry (outcome=denied)
        PO-->>U: 403 TMF Error, no order data (no load performed)
    end
```

### Events and interfaces

**Events.** None produced or consumed by this change; reads emit no TMF event. Existing events through the outbox are unchanged (e.g. `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` only when `expectedCompletionDate`/`requestedCompletionDate` actually change; `PATCH relatedParty` emits no event, and scope change does not need one because it is applied transactionally to the projection and read at decision time).

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| — (none new in this change) | — | — | — |
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` (existing, unchanged) | product-ordering | existing consumers | date changes only; not related to customer scope |

**Interfaces (changed).**

| Interface | Operation / contract | Change |
|---|---|---|
| HTTP TMF622 | `GET /productOrder`, `GET /productOrder/{id}`, `GET /productOrder/{id}/productOrderItemRelationship`, `GET /cancelProductOrder/{id}` | Policy decision added (gate + item); 403/503 responses documented; scoped totals for customer-scoped users; unchanged resource shapes/params/fields |
| HTTP TMF641 | `GET /serviceOrder`, `GET /serviceOrder/{id}`, `GET /cancelServiceOrder/{id}`, `GET /decomposition/{productOrderId}` | Same; scoped `productOrderId` filter refusal 403 |
| HTTP `auditRecord` (`GET /auditRecord`) | Unchanged | `viewProductOrderData` on `ProductOrderAudit`, existing permits |
| Verified Permissions `IsAuthorized` | Actions `readProductOrderData`, `readServiceOrderData`; resource types `ProductOrderCollection`, `ProductOrder`, `ServiceOrderCollection`, `ServiceOrder`, `ServiceOrderDecomposition`; context `assignedCustomers`, `targetCustomers` (+ existing `supervisedPMs`, `targetCustomer`) | New actions/types/policies; IAM already granted |
| Aurora DSQL | `product_order_customer(product_order_id, customer_key, inherited)` PK + async index on `customer_key` | New table; read-only join from service-ordering |
| py-common | `authorize(..., target_customers=...)` / order-scope helper | Additive, backward compatible (non-order callers unchanged) |
| Events / AsyncAPI | — | No change |

### Data ownership

| Data | Owner | Read by this change | Notes |
|---|---|---|---|
| `product_order_customer` (effective customer keys: `product_order_id`, `customer_key`, `inherited`) | `product-ordering` (writer, migrations, backfill) | product-ordering; **service-ordering read-only join** | New narrow projection; derived from `product_order.order_payload.relatedParty` customer refs + `product_order_revision`; no payload columns |
| `product_order`, items, item relationships, `product_order_revision`, cancellations, audit records | `product-ordering` | product-ordering | Existing; unchanged writes except projection maintenance in the same transaction |
| `service_order` (typed `product_order_id`), items, `decomposition_run`, cancellations, revisions | `service-ordering` | service-ordering | Existing; no schema change; `order_payload.relatedParty` snapshot is data only, not scope |
| `identity_customer_assignment`, `identity_program_assignment`, `identity_user`/`identity_user_role`/`identity_role`, `identity_audit_entry` | `identity-access` | `py-common` policy/directory helper (shared DSQL) | Existing decision-time source; unchanged |
| Cedar policy store (schema, policies) | `identity-stack.ts` (identity) | Verified Permissions | New actions/types/policies additive |

**Projections / read models:** `product_order_customer` is the only materialized projection — maintained transactionally with the order write (no staleness window). Collection visibility (product and service orders) is a query-time predicate on that projection combined with the caller's scope; service-order ownership is derived at read time by joining `service_order.product_order_id` to the projection, never stored on `service_order`. `X-Total-Count`/`X-Result-Count` are computed from the same predicate as the page.

```mermaid
erDiagram
    product_order {
        uuid id PK
        text state
        jsonb order_payload "opaque; relatedParty read only at write time"
    }
    product_order_revision {
        uuid id PK
        uuid original_order_id FK
        uuid revision_order_id FK
    }
    product_order_customer {
        uuid product_order_id PK "FK to product_order"
        text customer_key PK "async indexed"
        boolean inherited
        timestamptz created_at
    }
    service_order {
        uuid id PK
        text product_order_id "typed; async indexed"
        text state
    }
    product_order ||--o{ product_order_customer : "effective customer projection"
    product_order ||--o{ product_order_revision : "supplements"
    service_order }o--|| product_order_customer : "read-only join on product_order_id"
```

### Integration

- **External systems:** none touched; no simulator change (no new outbound calls, no SSRF surface).
- **Internal transports:** all reads are sync REST (TMF HTTP APIs via API Gateway, handler-side JWT auth). No async read path exists; the only async touch point is the existing intake SQS consumer (shared accept module), which writes `product_order_customer` in its existing transaction. No new events, queues or callbacks.
- **Service-to-service:** `service-ordering` does not call `product-ordering`'s HTTP API for scoping; it reads the narrow projection in the shared DSQL cluster (ADR-0049). Its existing decomposition-time product-order read client is unchanged and now passes the `orderReadClient` permit via the existing audience entry.
- **Auth:** Cognito JWT (users) and client-credentials tokens (systems); every read requires a policy allow from Verified Permissions; fail closed 403/503; `GALAXY_VP_POLICY_STORE_ID` and `verifiedpermissions:IsAuthorized` already wired in both component stacks.
- **Identity resolution:** assignment and supervision resolved at decision time from the identity directory via `galaxy_common.directory.customer_scope` (same helper as Cedar context and row filter; no cache; changes take effect on the next request; role change requires a fresh token).
- **Test doubles needed:** existing injected VP client stub/fake (`deps.get_vp_client`) and forced-decision test helper (`set_policy('ALLOW'|'EXPLICIT_DENY'|'IMPLICIT_DENY')`), `GALAXY_POLICY_FORCE_FAIL=true` for the 503 path, the local Postgres/DSQL-subset migration harness for the new migrations and JSON backfill, dev DSQL for integration, existing dev seed data for smoke. No new simulator or external stub.

### Agents and MCP

No agent or MCP change. `product-ordering` and `service-ordering` expose no MCP tools today (only `services/project-management/mcp/tool-manifest.json` exists); no agent uses these read APIs. Any future MCP tool that calls these read endpoints with the caller's token inherits the same API rule (fail closed, customer-scoped, no order data on refusal) because the tool calls the API and cannot bypass the handler decision. No model profile, agent permission or eval change is required; agents never read these tables directly (§2.5).

### Security

Trust boundaries, for the security reviewer's threat model:

- **Boundary 1 — caller → API Gateway → handler:** handler-side RS256/JWKS authentication (`tmf_handler auth=AuthConfig`) is unchanged; 401 without a valid token; unchanged per-component `GALAXY_AUTH_AUDIENCE` (web client + the registered M2M clients listed in `product-ordering-stack.ts:493` / `service-ordering-stack.ts:337`).
- **Boundary 2 — handler → Verified Permissions:** every read makes one (collection) or two (single/sub-resource) `IsAuthorized` calls through `galaxy_common.policy.authorize`; IAM `verifiedpermissions:IsAuthorized` is already scoped to `policyStoreArn`; fail closed (deny 403, timeout/error 503, no retry); deny/503 audited in `identity_audit_entry`; audit-write failure keeps the request denied (contained 500, TM-05).
- **Boundary 3 — handler → shared Aurora DSQL:** IAM `DbConnect`/`DbConnectAdmin` on the shared Foundation cluster (existing); parameterized SQL only, identifiers validated through `galaxy_common.db` helpers; projection reads are narrow (order id, customer key, inherited flag). Service-ordering's read-only access to `product_order_customer` is the only new cross-component data seam (ADR-0049); it cannot write it and never reads `product_order` or `order_payload`.
- **Boundary 4 — policy store authoring (deploy-time):** Cedar schema actions/resource types and five permits in `identity-stack.ts`; validation mode OFF (reference schema) as delivered; policy statements asserted by stack tests and verified against real Cedar at dev smoke.

**Authentication and authorization.**

- **Customer-scoped definition (one source, identity-access spec):** a user caller is customer-scoped when holding `customerProjectManager` or `programManager` and none of `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`; enforced in the Cedar permits and in the shared py-common predicate used for the row filter. Unrestricted: those four roles, users holding neither scoped role, and Client principals; admins ride `adminFullAccess` and `orderReadUnrestricted`.
- **Decision layers:** gate decision on the collection resource type (role/client permit) before any load; item decision on the record resource type with `resource_id` and `targetCustomers` (`assignedCustomers.containsAny(targetCustomers)`), 403 for out-of-scope and no-customer orders; collection SQL row filter using the same `customer_scope` list (own + supervised union for `programManager`), backed by the `customer_key` async index. No write path is opened by the read actions.
- **Assignment/role immediacy:** assignments and supervision read per decision; unassignment/role change takes effect on the next request (role changes need a fresh token, per delivered behaviour).
- **No enumeration beyond the spec:** direct read of an unknown id is 404, existing-but-out-of-scope is 403 (spec requires the distinction); the `serviceOrder?productOrderId=` refusal returns 403 for both unknown and out-of-scope ids, so existence of a product order is not disclosed there.
- **Audit:** success reads write nothing; denials and 503s write the existing `identity_audit_entry` (`request.denied` / `request.unavailable`, actor, target resource type[:id], correlation id); order audit-history reads unchanged (`viewProductOrderData` on `ProductOrderAudit`; PM refused; `orderOperations`/`integrationEngineer` allowed; clients denied).

**Secrets and data classification.**

- No new secret, env var, IAM role or KMS key; M2M client secrets and the policy store id stay where they are (Secrets Manager / stack env); no secrets in code, logs, errors or context.
- Data touched: order payloads (existing), `relatedParty` customer party ids/names, customer keys (`customer-a`, `external_id` strings), order ids and state — internal business data; no PII beyond party identifier/name already stored; no payment data. Errors carry only TMF `Error` (`code`/`reason`/`message`/`status`), never order fields, customer ids, external ids or items; logs carry correlation id, action, target resource id and principal (existing helper), never payload. Correlation id is propagated (`X-Correlation-Id`) unchanged.
- **Threat-model inputs:** disclosure via scoped totals or state filter; sub-resource bypass (relationships, cancellations, decomposition status); `productOrderId` filter as an oracle; no-customer order visibility; transactional-revision inheritance; mixed-role precedence; role/assignment change timing; policy outage (fail closed); missing/partial backfill (fail closed hidden); projection tampering (only product-ordering writes); over-broad `orderReadUnrestricted` for non-scoped roles (spec-driven); accepted Portal limitation after `relatedParty` PATCH on a project-linked order.

### NFRs

| Area | Target / budget (measurable) |
|---|---|
| Sync read latency — collection (baseline-adjusted) | **Budget applies to baseline-adjusted service latency**: per request, `adjusted = max(0, HTTP round-trip ms − baseline_p50)`, where `baseline_p50` is the same-run median (p50) of unauthenticated API Gateway round trips (a 401 probe) to the same ordering API host (1 warm-up + ≥ 30 samples, `time.perf_counter_ns()`). Adjusted p50 ≤ 200 ms, adjusted p95 ≤ 600 ms on dev at `limit=50`; adjusted p95 ≤ 1000 ms at `limit=1000` (includes gate decision, directory read, count + page, scoped predicate). Raw client round-trip p50/p95 and the baseline p50/p95 are recorded alongside for transparency (raw includes the operator-host API Gateway/network baseline, ~137 ms p50 measured on 2026-12-30) |
| Sync read latency — single order / sub-resource (baseline-adjusted) | Same baseline-adjusted definition (same-run unauthenticated API Gateway 401 baseline p50 to the same ordering API host; `adjusted = max(0, sample − baseline_p50)`): adjusted p50 ≤ 150 ms, adjusted p95 ≤ 500 ms on dev (includes gate decision, load, effective-customer query, item decision). Raw client round-trip and baseline p50/p95 recorded alongside; measured handler-added p50 ≈ 46 ms single / ≈ 108 ms collection, raw p95 within every budget |
| Policy outage response | TMF 503 within one 3 s `IsAuthorized` timeout + audit write: p95 ≤ 5 s, never a 200 or partial data; API Lambda timeout stays 30 s |
| Policy decisions per read | Exactly 1 for a collection read; exactly 2 for a single/sub-resource read (gate + item); 0 only for malformed-path 404 (no resource addressed) — asserted in unit tests via a VP client spy |
| DSQL query budget | Collection read: the scope is resolved twice — once inside the gate `authorize()` context and once by the handler's `customer_scope_for_reads` for the SQL row filter; each resolution is 1 directory query for a PM and 3 for a supervised programManager (own assignments, supervised PM ids, supervised PMs' customers union). A PM collection read is therefore 2 directory queries + count + page = 4 round trips (≤ 5); a supervised PGM collection read is 6 directory queries + count + page = 8 round trips (≤ 8). Single/sub-resource read: 2 scope resolutions (gate + item decisions: 2 directory queries for a PM, 6 for a PGM) + load + effective customers (+ children) = ≤ 8 round trips (≤ 12 for PGM; measured PM 5 / 5 / 4 for single order / cancellation / decomposition and PGM 9 / 8). No per-row customer lookup (N+1) on collections |
| Paging bounds | `offset ≥ 0`, `1 ≤ limit ≤ 1000` as the contract; totals computed from the same SQL predicate as the page; scoped `X-Total-Count`/`X-Result-Count`; empty scope → 200, 0 items, count 0 |
| Showcase volumes | Dev seed figures are the **2026-12-29 baseline** (384 product orders: 60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 no customer; 100 service orders: 30/20/10/40; projection ≈ 121 own rows + inherited revision rows) and **drift with release smokes** — 2026-12-30 measured 395 product orders (64 `customer-a`, 34 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 no customer) and 185 service orders at idle (163 no customer, 10 `customer-a`, 12 `party-acme`), projection 132 own rows / 0 inherited rows (all 28 revisions are of no-customer orders). Smoke and dev tests derive expected counts from live admin reads/projection (never pin a snapshot). Growth headroom: 50× (≈ 20,000 product orders, 5,000 service orders, 50 PMs/PGMs), ≤ 1 customer reference typical, bounded by the order's `relatedParty` list. Indexed predicates (PK `(product_order_id, customer_key)`, async index `customer_key`; `service_order_product_order_idx`) |
| Availability / failure | Fail closed twice: authentication (401) and policy service (403 deny, 503 unavailable); identity-directory failure inside `authorize()` → 503; read-only retries are safe; OCC conflicts on projection writes retried by the existing helper (≤5 attempts, jitter), order content and projection atomic; missing projection row hides the order from scoped callers (never leaks) |
| Idle cost | **Near zero — no hourly-charged resource is added.** No new Lambda, queue, DLQ, scheduler, secret, log group, alarm, IAM role, VPC endpoint or Verified Permissions policy store (five policies are added to the existing store). Verified Permissions is request-priced (extra call per single read); Aurora DSQL is usage-based (storage for a few hundred to a few thousand projection rows, negligible). No always-on compute; no cost ADR required |
| Observability | Existing CloudWatch/X-Ray/Powertools logs and correlation id; denial/503 audit rows unchanged; no successful-read audit; metrics/logs carry action and target, never order data |

### Failure recovery

| Failure | Behaviour | Recovery |
|---|---|---|
| Verified Permissions timeout/throttling/error | Gate or item `authorize` raises TMF 503 (`PolicyServiceUnavailable`), audited `failed`, no data, correlation id logged | Client retries a read (safe, idempotent); no retry inside the helper (delays fail-closed); assigned/role changes need no re-deploy |
| Policy deny (out of scope, no customer, wrong role, forced deny) | TMF 403 TMF `Error`, no order data, `denied` audit entry | None needed; assignment/role change takes effect next request |
| Identity-directory read failure (inside `authorize`/`customer_scope`) | Fails closed: 503 (policy helper) / 403 or 503 path, never open | Retry after directory recovers |
| Deny/503 audit write failure | Contained TMF 500; request stays denied (TM-05) | Existing behaviour |
| OCC conflict (`40001`/`OC000`) on accept/PATCH with projection write, or concurrent reads | Whole transaction retried with jittered backoff by `galaxy_common.db.transaction()` (≤5); projection and order content commit together or not at all | Automatic; persistent conflict surfaces as TMF 503 (existing mapping) |
| Projection row missing (legacy/backfill gap) | Order treated as having no customer: hidden from customer-scoped callers, visible to unrestricted; no error | Re-run idempotent backfill migrations (no-op for present rows) |
| `relatedParty` PATCH clears customer refs / adds another customer | Projection rows replaced (or emptied for this order, and recopied for inheriting revisions) in the same transaction; next read reflects new scope | None; audit entry records the field change |
| Service-ordering reads before projection table exists | Prevented by delivered deploy order ProductOrdering → ServiceOrdering; a deploy-order regression would surface as a read 500 on dev smoke | Deploy ProductOrdering first; smoke gate |
| Migration/backfill failure at deploy | Custom resource fails, stack deploy fails; existing `schema_migrations` ledger leaves no partial version | Fix migration, re-deploy (idempotent runner) |
| Policy statement/schema mismatch (validation OFF) | Caught by `identity-stack.test.ts` assertions and real-Cedar dev smoke, not at deploy validation | Stack test + smoke gate before archive |

### Test criteria

Measurable gates for test (Stage 9), code/security review (Stage 10) and dev deploy/smoke (Stage 11):

| Gate | Criterion (measurable) |
|---|---|
| Spec traceability | Every scenario in `specs/product-ordering/spec.md`, `specs/service-ordering/spec.md`, `specs/identity-access/spec.md` for this change is mapped to at least one passing automated test in `factory/test-report.md`; 0 unmapped scenarios; 0 failing |
| Contract | `npx --yes @redocly/cli lint` clean on both OpenAPI files; all 8 read operations declare `403` and `503` TMF `Error` (schema `Error`, non-empty `code`/`reason`); contract tests assert, per read operation: 200 with `EXPLICIT_DENY` forced → 403 (no order fields in body), policy failure (`GALAXY_POLICY_FORCE_FAIL`) → 503, allow → 200; the three existing auth-only-pinning tests are updated (`tests/contract/test_service_ordering_contract.py::test_service_ordering__any_authenticated_caller__can_read`, `tests/security/test_product_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`, `tests/security/test_service_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`); 0 tests remain asserting 200 under a policy deny |
| Security / integration (scope) | Dev expectations are **derived at runtime from live admin reads/projection, not fixed seed counts (D1/D2)**. Dev and fixture data prove: PM product/service list `X-Total-Count` equals the live assigned-customer subset (with page `X-Result-Count` = `min(limit, remaining)`, offset paging and `state`-filter totals scoped to the same predicate); admin, orderOperations, `internalReadOnly`, `catalogManager` (none scoped), PM+orderOperations and machine clients equal all orders (oracle: admin total); a supervised PGM equals the union of its supervised PMs' customers; `pm-empty` 200 with counts 0; out-of-scope id 403 with body keys ⊆ TMF Error keys; no-customer order 403; unknown id 404; transactional revision inheritance (200 for right PM, 403 for other, counted in the `state` total after advancing the revision to `inProgress`); revision of no-customer order hidden; revision with own customer belongs to it; product-order `PATCH relatedParty` moves product order and its service orders on the next read; service-order-only `PATCH relatedParty` does not move scope; `serviceOrder?productOrderId=` unknown or out-of-scope → 403 for scoped caller, unchanged for unrestricted; item relationships and cancellations 200/403/404 by the same rule; decomposition status follows the product order's customer; unassignment → 403 on next request; role change with fresh token → unrestricted; audit-record unchanged (PM 403, orderOperations/integrationEngineer 200); Portal project-linked orders: 200 for in-scope linked orders carrying the project's customer, 403 for existing out-of-scope/no-customer linked orders, 404 for unknown linked ids (dev fixture limitation: no customer-a `umbrella`/`child`-classified orders on dev — all 26 umbrellas are `cust-1`, zero children; the umbrella/child rule stays covered by unit/contract/security fixtures) |
| Security (refusal integrity) | For every 403/503 response: JSON keys are TMF `Error` only; no substring of the order payload, customer id, external id or item ids appears; no `X-Total-Count`/`X-Result-Count` header with a count for a refused read; correlation id echoed; denial/503 audit rows exist with correlation id; 401 without token unchanged |
| Failure injection | At least one test per handler group (product list/item/relationships/cancellation; service list/item/cancellation/decomposition) asserts 503 on policy force-fail (and on injected VP timeout), before any load for the gate case, with no data and correlated log |
| Performance / budgets | Unit tests assert VP call counts (1/2) and DSQL query counts within the NFR budget via spies; the dev measurement script records raw client round-trip p50/p95, the same-run unauthenticated API Gateway baseline p50/p95 to the same ordering API host, and baseline-adjusted p50/p95 (`adjusted = max(0, sample − baseline_p50)`) for collection (limit 50 and 1000) and item reads, comparing the **adjusted** values against the NFR targets (n ≥ 30); raw, baseline and adjusted values recorded in the test report |
| Migration | Migration bundle parity test (`infra/lambda/product-ordering-migrations` vs `services/product-ordering/migrations`) passes; migrations are idempotent (re-run leaves row counts unchanged); backfill rows on dev equal the live admin-derived customer-bearing orders (own) and revisions without own refs whose ancestor has references (inherited) — 2026-12-30 measured 132 own / 0 inherited (all 28 revisions are of no-customer orders; the 2026-12-29 snapshot was 121 own) — and a re-run inserts nothing; `npx openspec validate --strict` passes |
| Infra | `identity-stack.test.ts` asserts 18 policies (count updated), the five new statements (scoped role conditions, `containsAny(context.targetCustomers)`, `principal is Client`), schema actions/resource types, existing audit/command permits unchanged; `product-ordering-stack.test.ts` / `service-ordering-stack.test.ts` assert no new env/secret/queue/scheduler/flag, `IsAuthorized` on the policy store ARN, DSQL grants, and the migration content hash; `identity-access-stack.test.ts` asserts no Cedar policy added there; `cdk synth` + cdk-nag clean |
| Dev smoke (Stage 11) | `scripts/smoke_scope_order_reads.py` against dev with real Verified Permissions exits 0 and proves, with every expected count derived at runtime from live admin reads/projection (no fixed seed counts; dev seed drift documented): `galaxy-pm` product list total equals the live `customer-a` subset, `po-a` 200, `po-b` 403, `po-n` 403, service-order list total equals the live `customer-a` subset; admin and orderOperations product list totals equal all orders and orderOperations service list total equals all orders; machine client totals equal all orders; `auditRecord` PM 403 and orderOperations 200; Portal project-linked orders spec-correct (200 for in-scope orders carrying the project's customer, 403 for existing out-of-scope/no-customer linked orders, 404 for unknown linked ids; dev fixture limitation recorded — no customer-a umbrella/child on dev); projection own rows = customer-bearing orders and inherited rows from revisions without own refs whose ancestor has references (0 on current dev); policy force-fail path not enabled in dev (verified in tests) |

### AWS / platform fit

Confirmed against AGENTS.md §7 and §5:

- **Region `us-east-2` only** — all changes are handler code, one table and async index in the existing Aurora DSQL cluster, and additive policies in the existing Verified Permissions store; no resource in `us-east-1` or any other Region; no cross-Region replication, keys, inference profiles or routing.
- **No VPC/NAT** — DSQL is reached through the existing IAM-auth connector from Lambdas without a VPC (as delivered); no VPC endpoint, ENI or NAT added.
- **Free-plan compatible** — no MSK, Kinesis, Neptune, MemoryDB, ElastiCache, Amazon MQ, Transit Gateway, Direct Connect, VPN or IAM Identity Center; no new service is introduced (Lambda, API Gateway HTTP API, Cognito, Verified Permissions, Aurora DSQL, DynamoDB idempotency, SQS, EventBridge are already in use).
- **Banned features** — no Lambda@Edge, no CloudFormation StackSets, no cross-Region feature.
- **Cost** — no hourly-charged resource; no new Lambda, queue, scheduler, secret, bucket or policy store; Verified Permissions request-based pricing for the added `IsAuthorized` call per single read; DSQL storage/requests for the projection negligible. Idle cost stays near zero, so no cost ADR is required. (See ADR-0049 and ADR-0050 for the two design decisions; neither introduces a standing charge.)
- **IAM and tagging** — no new IAM user, no new role; existing execution roles already carry `dsql:DbConnect`/`DbConnectAdmin`, `verifiedpermissions:IsAuthorized` and the M2M secrets; stack tags (`project=galaxy`, `env`, `component`) unchanged; `cdk-nag` stays clean.
- **Stack layout** — no new stack; `Galaxy-dev-Identity` (schema + permits) deploys first, `Galaxy-dev-ProductOrdering` (migrations + handler) then `Galaxy-dev-ServiceOrdering` (handler); no CFN dependency cycle is introduced (identity-stack permits reference no client id; the service-ordering read join is a runtime database read, not a stack reference).

## For detailed design

Questions the technical designer must answer (contracts, migrations, handlers, Cedar, IAM, error model, tests):

1. **Migration DDL, numbering and backfill SQL:** final file numbers for `product_order_customer` (CREATE TABLE with FK and PK), the `CREATE INDEX ASYNC` on `customer_key`, and the two DML-only backfill files (own refs from `order_payload->'relatedParty'` using `partyOrPartyRole.id`/`id` like `validation.customer_party_ids`; inherited rows for revisions via `product_order_revision`); confirm DSQL syntax for the JSON extraction and `ON CONFLICT DO NOTHING` in the dev/local harness, one statement per file; update the `infra/lambda/product-ordering-migrations` bundle and its parity test; confirm no service-ordering migration is needed.
2. **Projection write points and OCC:** exact insertion points in `accept.py` (create, revision branches, child/umbrella revisions, async consumer path) and `orders.py:update_product_order` (replace rows when `relatedParty` is present; clearing customer refs; reverting/recopying inheriting revisions through `product_order_revision` in the same transaction; bounded walk for revision chains); repository helpers and SQL; behaviour when the patch touches other fields only; OCC conflict handling and retry; failing-closed semantics on missing rows.
3. **py-common helper and `authorize()` extension:** names/signatures for the customer-scoped predicate and scope lookup (reusing `directory.customer_scope`), the `targetCustomers` context parameter/`extra_context` shape, empty-set serialization, backward-compatibility guard for every existing caller, and the verified fallback if `containsAny` is unsupported in the deployed Verified Permissions engine.
4. **Handler flows per endpoint:** precise order of parse/validate → gate decision → load → item decision → data load for the eight read operations (product list/item/relationships/cancellation; service list/item/cancellation/decomposition); which resource type and `resource_id` each decision uses; 400/404/403/503 mapping; scoped count/page SQL with `state` and (service) `productOrderId`; `productOrderId` filter refusal query for scoped callers (unknown and out-of-scope both 403) and unchanged unrestricted behaviour; empty-scope short-circuit; how `item_handler`/`item_business` splits GET (new path) from PATCH (unchanged).
5. **SQL and index usage:** final SELECT/COUNT statements (product-ordering `EXISTS` on `product_order_customer`; service-ordering `EXISTS` join on `s.product_order_id`), newest-first ordering preserved, bound parameters only, `galaxy_common.db` helpers for identifiers; verify planner uses the PK/async index at the dev order volume (2026-12-30 measured 395 product / 185 service, growing) and 50× volumes; confirm no per-row customer lookups on collections; exact query set for item effective customers.
6. **OpenAPI contracts and clients:** edit the eight read operations with component-level `403`/`503` TMF `Error` responses and updated descriptions (policy decision, customer scope, `productOrderId` 403 rule, optional `fields=` unchanged); keep resource schemas and parameters identical; regenerate `packages/api-clients`; Redocly lint; confirm no AsyncAPI change.
7. **Cedar statements and schema:** exact Cedar text for the two actions, three new resource types and five permits in `identity-stack.ts` (ICA-08 `principal is User`/`is Client` guards; scoped role condition with the unrestricted-role negation; `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`; `principal is Client`); policy names `name/…`; confirm `productOrderAuditReadAccess` and every existing permit untouched; update `identity-stack.test.ts` counts and add statement/schema assertions; verify real-Cedar decisions at dev smoke.
8. **Infra and IAM confirmation:** confirm no env/IAM/audience change is needed in `product-ordering-stack.ts` and `service-ordering-stack.ts` (policy store id, `IsAuthorized` ARN, DSQL grants, audiences already include all consumers); migration CR content-hash re-run; stack tests to update/extend and cdk-nag; no new props or stack edges.
9. **Error model and logging:** exact TMF `Error` codes/reasons/messages for 403 (policy deny; out-of-scope/no-customer item; scoped `productOrderId` filter), 404, 503 (policy unavailable); prove no order fields/customer ids in bodies; audit entry target format; correlation id echo; what is logged (action, target, principal, correlation id) and what is never logged.
10. **Tests and traceability:** scenario-to-test mapping for all three spec deltas; updates to the three existing auth-only tests; new contract (`tests/contract/test_scope_order_reads_to_assigned_customers.py`), integration (`tests/integration/...` dev) and security (`tests/security/test_scope_order_reads_to_assigned_customers.py`) suites; VP call-count and DSQL query-count assertions; 503 injection per handler group; policy/allocation spy setup; smoke script (`scripts/smoke_scope_order_reads.py`) acceptance checks and performance measurement method (n ≥ 30, p50/p95) for Stage 11.
11. **Demo, docs and accepted limitations:** runbook (`docs/runbooks/scope-order-reads-to-assigned-customers.md`) and demo note (`docs/demo/...`) content, CHANGELOG entry (tech-writer scope); Portal HierarchyPanel precondition; accepted limitation for `relatedParty` PATCH on a project-linked order; advisory wording SV-10/SV-11 at archive; no UI code change.

## Detailed design

Owned by the technical designer. Written against the high-level design above, ADR-0049, ADR-0050, AGENTS.md §8.1/§8.2/§8.4/§8.6 and the code verified in this checkout (`services/product-ordering`, `services/service-ordering`, `packages/py-common`, `infra/lib/identity-stack.ts`, `infra/lambda/product-ordering-migrations`, the contract and security test harnesses). Every "For detailed design" question (1–11) is answered here; the question map is:

| Question | Subsection |
|---|---|
| 1 — migration DDL, numbering, backfill SQL, bundle parity | Data model §§1–2 |
| 2 — projection write points, PATCH, OCC | Data model §§4–5 |
| 3 — py-common helper and `authorize()` extension | Handlers §py-common (and Handlers §shared flow) |
| 4 — handler flows per endpoint | Handlers |
| 5 — SQL and index usage | Data model §§3, 6 |
| 6 — OpenAPI contracts and clients | Contracts |
| 7 — Cedar statements and schema | Security and IAM §Cedar |
| 8 — infra and IAM confirmation | Security and IAM §Infrastructure; Configuration |
| 9 — error model and logging | Error model |
| 10 — tests and traceability | Test design hooks |
| 11 — docs, demo, accepted limitations | Docs, demo and accepted limitations |

Identifier spelling fixed (Open Question 2): actions `readProductOrderData` / `readServiceOrderData`; resource types `ProductOrderCollection`, `ServiceOrderCollection`, `ServiceOrderDecomposition`; existing `ProductOrder` and `ServiceOrder` reused; helpers `galaxy_common.order_scope.is_customer_scoped`, `galaxy_common.order_scope.customer_scope_for_reads`, `galaxy_common.order_scope.order_read_item_authorize`, `galaxy_common.policy.record_denial`; table `product_order_customer`, index `product_order_customer_customer_idx`.

### Contracts

**Files changed.**

- `contracts/openapi/product-ordering.yaml` — `info.version` `1.4.0` → **`1.5.0`**.
- `contracts/openapi/service-ordering.yaml` — `info.version` `1.0.0` → **`1.1.0`**.

**Versioning note.** The project precedent for this component pair (and every additive contract change in the repo, e.g. `add-intake-routing-and-agreement` bumping `product-ordering.yaml` `1.0.0` → `1.1.0`, `integration-hub.yaml` → `1.1.0`, `simulators/cpq.yaml` → `1.1.0`; `product-ordering.yaml` later reaching `1.4.0` by the same additive pattern) is a **minor bump per additive contract change**. This change only adds responses and descriptions; no operation, path, parameter, schema, field or example is removed or renamed, so both contracts take a minor bump. There is no major version change and no path version change (base paths stay `/tmf-api/productOrderingManagement/v5` and `/tmf-api/serviceOrderingManagement/v5`).

**Operations changed** (the eight read operations only):

| Contract | Operation | Added responses | Description change |
|---|---|---|---|
| `product-ordering.yaml` | `GET /productOrder` (`listProductOrder`) | `403` (`Forbidden`), `503` (`ServiceUnavailable`) | Policy allow on `readProductOrderData`/`ProductOrderCollection` before load, fail closed; customer-scoped collection, totals and `state` filter count only visible orders; empty scope → 200/0/0; unrestricted callers unchanged |
| `product-ordering.yaml` | `GET /productOrder/{id}` (`getProductOrder`) | `403`, `503` | Collection gate before load + record decision on `ProductOrder` with the order's effective customer references; out-of-scope and no-customer orders 403, unknown 404; revision inheritance |
| `product-ordering.yaml` | `GET /productOrder/{id}/productOrderItemRelationship` (`listProductOrderItemRelationship`) | `403`, `503` | Same gate + record decision on the parent `ProductOrder`; 403 with no relationships and no count; unknown order 404 |
| `product-ordering.yaml` | `GET /cancelProductOrder/{id}` (`getCancelProductOrder`) | `403`, `503` | Same gate + record decision on the cancellation's parent `ProductOrder`; 403 with no cancellation data |
| `service-ordering.yaml` | `GET /serviceOrder` (`listServiceOrder`) | `403`, `503` | Policy allow on `readServiceOrderData`/`ServiceOrderCollection`; customer scoping from the originating product order's current references at read time (not the service order snapshot); scoped totals and `state` filter; `productOrderId` filter refused 403 for a scoped caller when unknown or out of scope; unrestricted callers unchanged |
| `service-ordering.yaml` | `GET /serviceOrder/{id}` (`getServiceOrder`) | `403`, `503` | Gate + record decision on `ServiceOrder` with the product order's current customer references; out-of-scope/no-customer 403, unknown 404 |
| `service-ordering.yaml` | `GET /cancelServiceOrder/{id}` (`getCancelServiceOrder`) | `403`, `503` | Gate + record decision on the parent `ServiceOrder` |
| `service-ordering.yaml` | `GET /decomposition/{productOrderId}` (`getDecomposition`) | `403`, `503` | Gate + record decision on `ServiceOrderDecomposition` keyed by the product order id |

Also changed in the same two files (descriptions only, shared components):

- Component-level `Forbidden` (`403`) description now covers **both** command denials and read denials (collection gate, record decision, out-of-scope/no-customer, scoped `productOrderId` refusal), states that a read denial carries no data and no `X-Total-Count`/`X-Result-Count`, and adds read examples `readOutOfScope` (product-ordering) and `readOutOfScope` + `productOrderFilterRefused` (service-ordering); the existing generic `forbidden` example is retained.
- Component-level `ServiceUnavailable` (`503`) description notes the policy decision fail-closed behaviour applies to commands **and reads alike**, with a read refusal returning no data and no count; the existing `policyUnavailable` example (`reason: PolicyServiceUnavailable`) is retained.
- `ProductOrderFilter` (`productOrderId`) parameter description in `service-ordering.yaml` documents the scoped-caller 403 rule (unknown or out-of-scope product order → 403, no orders, no count) and that unrestricted callers keep the empty-page behaviour.
- Both contract top-level descriptions replace the "Reads require authentication only" paragraph with the policy-decision, customer-scope, revision-inheritance, audit-unchanged and no-event/no-idempotency rules.

**Untouched.** `GET /auditRecord` (still `viewProductOrderData` on `ProductOrderAudit`, existing `403`/`503`, no description change), every command operation (`POST /productOrder`, `PATCH /productOrder/{id}`, report/hold/unhold, item-relationship `POST`, `POST /cancelProductOrder`, `POST /decomposition`, `POST /serviceOrder/{id}/...`, `POST /cancelServiceOrder`, `PATCH /serviceOrder/{id}`), every resource schema, parameter, header, example and enum, and the existing response codes. No AsyncAPI file changes (`contracts/asyncapi/product-ordering.yaml`, `contracts/asyncapi/service-ordering.yaml` unchanged — no new or changed event).

**Lint.** Both files lint clean with `npx --yes @redocly/cli lint contracts/openapi/product-ordering.yaml contracts/openapi/service-ordering.yaml` after the edits (0 errors, 0 warnings).

**Generated clients.** `packages/api-clients` regeneration from these contracts is a Stage 7 `frontend-developer` task (not done in this stage). `tests/contract/test_product_ordering_contract.py` and `test_service_ordering_contract.py` (Schemathesis against the updated contracts) continue to pass because the harness policy fake allows by default; the new 403/503 shapes are asserted by the explicit tests listed in Test design hooks.

### Data model

**Verified starting state.** `services/product-ordering/migrations/` has 36 files; the highest is `0036_idx_product_order_classification.sql` (not `0036` free — `0037` onward is the next number). `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/` bundles byte-identical copies of `services/product-ordering/migrations/` (36) + `services/product-ordering/outbox/` (2) = 38 files. `service-ordering` migrations end at `0012_service_order_revision_revision_order.sql`; **no service-ordering migration is needed** (it reads the product-ordering-owned projection; its own `service_order.product_order_id` typed column and `service_order_product_order_idx` async index already exist — migration `0007`). DSQL facts verified against the Aurora DSQL docs: `json`/`jsonb` supported and not indexable; **all PostgreSQL JSON functions/operators are supported** (so `->>`, `->`, `jsonb_typeof`, `jsonb_array_elements` are valid); `INSERT … SELECT` and `INSERT … ON CONFLICT DO NOTHING` are supported; `WITH` (common table expressions) is supported; `UNION ALL`, `CROSS JOIN`, `LATERAL` are supported; foreign keys are supported; one DDL statement per transaction; **a transaction may modify at most 3,000 rows** (noted in §2); no `CREATE TYPE`, no `TRUNCATE`, no temporary tables.

#### 1. Migration files, DDL and backfill (Q1)

Four new files under `services/product-ordering/migrations/`, one statement each (the runner `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/migrate.py` executes each file in its own transaction and records `schema_migrations`), applied in version order:

`0037_product_order_customer.sql` — the projection table (ADR-0049 §Decision 1):

```sql
CREATE TABLE product_order_customer (
  product_order_id uuid NOT NULL REFERENCES product_order(id),
  customer_key     text NOT NULL,
  inherited        boolean NOT NULL DEFAULT false,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (product_order_id, customer_key)
);
```

- UUID foreign key to `product_order(id)` (same component); **no** `ON DELETE CASCADE` (component convention, pinned by `test_foreign_keys_are_plain_references_without_cascade`).
- Composite primary key `(product_order_id, customer_key)` serves every per-order lookup; `inherited` records whether the row was copied from the supplemented order; `created_at` is informational only (never filtered or indexed).
- Plain `CREATE TABLE` (no `IF NOT EXISTS` — the component convention; the `schema_migrations` ledger applies each file once).

`0038_idx_product_order_customer_customer_idx.sql` — the only index (DSQL rule 6, separate file):

```sql
CREATE INDEX ASYNC product_order_customer_customer_idx
ON product_order_customer (customer_key);
```

- Serves the `EXISTS (… c.customer_key = ANY(%s))` membership predicate in both components. `CREATE INDEX ASYNC` returns a job id; the migration runner's `_is_async_ddl` detects `create index async` and waits via `sys.wait_for_job` (existing behaviour).
- Never indexes `customer_key` with `DESC` or any jsonb column; the index name matches ADR-0049.

`0039_backfill_product_order_customer.sql` — DML-only idempotent backfill of each order's **own** customer references, extracted with exactly the rules of `product_ordering.validation.customer_party_ids` (`relatedParty` entries with `role == "customer"`, `partyOrPartyRole.id` when `partyOrPartyRole` is an object, else the entry's `id`; string and non-empty only; non-array `relatedParty` yields nothing):

```sql
INSERT INTO product_order_customer (product_order_id, customer_key, inherited)
SELECT DISTINCT
       po.id,
       CASE
         WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
           THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                     THEN entry->'partyOrPartyRole'->>'id'
                END
         ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                   THEN entry->>'id'
              END
       END AS customer_key,
       false
FROM product_order po
CROSS JOIN LATERAL jsonb_array_elements(
  CASE WHEN jsonb_typeof(po.order_payload->'relatedParty') = 'array'
       THEN po.order_payload->'relatedParty'
       ELSE '[]'::jsonb
  END
) AS e(entry)
WHERE jsonb_typeof(entry) = 'object'
  AND entry->>'role' = 'customer'
  AND (
    CASE
      WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
        THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                  THEN entry->'partyOrPartyRole'->>'id'
             END
      ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                THEN entry->>'id'
           END
    END
  ) <> ''
ON CONFLICT (product_order_id, customer_key) DO NOTHING;
```

- Mirrors the Python helper case by case: a `partyOrPartyRole` object with missing/non-string/empty `id` contributes nothing (never falls back to the entry `id`); a non-object `partyOrPartyRole` falls back to `entry.id`; a non-object array element is skipped (`jsonb_typeof(entry) = 'object'`); a missing/null/empty value fails the `<> ''` test (NULL comparison is not true). `SELECT DISTINCT` dedupes repeated customer references in one order's `relatedParty` (the runtime write path also dedupes).
- Idempotent: `ON CONFLICT (product_order_id, customer_key) DO NOTHING`; a re-run adds nothing.
- `jsonb_array_elements` is guarded by `jsonb_typeof(...) = 'array'` with an `'[]'::jsonb` fallback, so malformed payloads never raise. `%` never appears in the statement (satisfies the static-SQL guard tests).

`0040_backfill_product_order_customer_revisions.sql` — DML-only idempotent backfill of **inherited** rows for revisions that carry no customer reference of their own. It finds, for every revision, the nearest ancestor along `product_order_revision` that has own customer references (bounded to 4 hops, non-recursive CTEs — `WITH` is supported by DSQL, and avoiding `WITH RECURSIVE` removes an unverified dependency), and copies that ancestor's own keys to any revision that currently has no projection rows (so a revision with its own references — already populated by `0039` — is untouched):

```sql
WITH own AS (
  SELECT DISTINCT
         po.id AS product_order_id,
         CASE
           WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
             THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                       THEN entry->'partyOrPartyRole'->>'id'
                  END
           ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                     THEN entry->>'id'
                END
         END AS customer_key
  FROM product_order po
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(po.order_payload->'relatedParty') = 'array'
         THEN po.order_payload->'relatedParty'
         ELSE '[]'::jsonb
    END
  ) AS e(entry)
  WHERE jsonb_typeof(entry) = 'object'
    AND entry->>'role' = 'customer'
    AND (
      CASE
        WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
          THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                    THEN entry->'partyOrPartyRole'->>'id'
               END
        ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                  THEN entry->>'id'
             END
      END
    ) <> ''
),
hop1 AS (
  SELECT pr.revision_order_id AS rev, pr.original_order_id AS ancestor, 1 AS depth
  FROM product_order_revision pr
),
hop2 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 2 AS depth
  FROM hop1 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 1
),
hop3 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 3 AS depth
  FROM hop2 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 2
),
hop4 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 4 AS depth
  FROM hop3 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 3
),
ancestors AS (
  SELECT rev, ancestor, depth FROM hop1
  UNION ALL SELECT rev, ancestor, depth FROM hop2
  UNION ALL SELECT rev, ancestor, depth FROM hop3
  UNION ALL SELECT rev, ancestor, depth FROM hop4
),
candidates AS (
  SELECT a.rev AS product_order_id, o.customer_key, a.depth
  FROM ancestors a
  JOIN own o ON o.product_order_id = a.ancestor
),
nearest AS (
  SELECT c.product_order_id, c.customer_key
  FROM candidates c
  WHERE NOT EXISTS (
    SELECT 1 FROM candidates c2
    WHERE c2.product_order_id = c.product_order_id AND c2.depth < c.depth
  )
)
INSERT INTO product_order_customer (product_order_id, customer_key, inherited)
SELECT DISTINCT n.product_order_id, n.customer_key, true
FROM nearest n
WHERE NOT EXISTS (
  SELECT 1 FROM product_order_customer x
  WHERE x.product_order_id = n.product_order_id
)
ON CONFLICT (product_order_id, customer_key) DO NOTHING;
```

- Semantics match the runtime inheritance rule: a revision with own references stops the walk (it is in `own`, so any revision inheriting from it takes its keys, and it itself is skipped because it already has own rows); a revision with no own references takes the nearest ancestor with own references (a revision of an order with no customer gets nothing, remaining hidden from scoped callers).
- At dev volume the backfill inserts the customer-bearing orders' own rows plus inherited revision rows — 2026-12-30 measured 132 own rows and 0 inherited (all 28 revisions are of no-customer orders); the 2026-12-29 snapshot was ~121 own rows — far below DSQL's **3,000-row transaction limit**; a fresh cluster has zero existing rows and the migration writes nothing. Dev seed figures drift with release smokes (D1), so verification derives expected counts at runtime from live admin reads/projection (own = customer-bearing orders; inherited = revisions without own refs whose ancestor has references).
- **Accepted limitation / operational guard:** if a populated cluster ever exceeds 3,000 customer-bearing rows at upgrade time, the single `INSERT … SELECT` would hit the DSQL row limit and fail atomically (the migration is not recorded, nothing is partially written). Because the statement is idempotent, the fix is to split it into bounded id-range files (or apply the same statement in bounded batches by `product_order.id` range) and re-deploy; documented in the runbook. Not needed for the showcase data; no runner change.
- **Revision chains deeper than 4 hops** are not covered by the static backfill. Runtime accept copies the direct parent's **current** projection rows (so any depth is handled on the accept path), and runtime PATCH recopies the **full** revision graph with no depth cap (visited set, §2 below, TM-01); a chain deeper than 4 hops present at upgrade time stays un-projected only until its parent is patched (or another revision accept extends it) — it fails closed meanwhile (hidden from scoped callers, never widened). Documented in the runbook; not present in dev data.

**Migration bundle and parity (Q1).**

- Copy the four new files byte-identically into `infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/` (the bundle becomes 42 files: 40 migrations + 2 outbox). The `contentHash: bundledContentHash(migrationFunction.entry)` property in `infra/lib/product-ordering-stack.ts` changes with the bundled `src/`, so CloudFormation re-invokes the idempotent migration custom resource on deploy (`board m-2078` trigger — no property edit required).
- The parity test `infra/lambda/product-ordering-migrations/tests/test_migrations.py::test_bundled_sql_is_byte_identical_to_service_migrations` enforces the copy; update its hard-coded counts: `test_applies_all_bundled_migrations_in_order` expected files **38 → 42**, `ddl_statements` **23 → 25** (0037 `CREATE TABLE`, 0038 `CREATE INDEX ASYNC`; 0039/0040 are DML and not counted), `test_async_index_jobs_are_waited_on` waits **17 → 18**, `test_handler_create_runs_migrations` `applied: 38 → 42`. `run_migrations` itself is unchanged (DML files are executed as a normal statement in their own transaction; `_is_async_ddl` does not match them).
- `services/product-ordering/tests/test_product_ordering_migrations.py` updates: add `product_order_customer` to `EXPECTED_TABLES` (8 → 9), `EXPECTED_ASYNC_INDEXES` **13 → 14**, adjust `test_uuid_primary_keys_use_gen_random_uuid` (the projection table has a composite key `(product_order_id, customer_key)` and no `id` column — exclude it explicitly or assert its own PK), add SQL-parse assertions for the table shape, the `CREATE INDEX ASYNC … (customer_key)` normalised text, the two DML backfills (start with `INSERT INTO product_order_customer`, contain `ON CONFLICT (product_order_id, customer_key) DO NOTHING`, JSON extraction via `jsonb_array_elements`, no `%`, one `;` per file), and `test_migrate_applies_all_migrations_exactly_once` picks up the new files automatically. `test_no_cross_component_foreign_key_exists` still resolves to `{product_order, product_order_item}` (the new FK targets `product_order`). `test_dsql_unsupported_syntax_absent` passes (no `CREATE TYPE`/`TRUNCATE`/`temporary`/extension); `test_no_ttl_or_expiry_column_in_any_migration` passes (no forbidden column name).
- No `service-ordering` migration, no `service-ordering` migrations bundle change.

#### 2. Write points: accept and PATCH (Q2)

All projection writes run **inside the existing write transaction** (`db.transaction`, retried on `40001`/`OC000` with jittered backoff, ≤5 attempts) so order content and projection commit together or roll back together; no event, no outbox row, no queue is involved. The helper SQL is parameterized (`%s` only) and lives in `services/product-ordering/src/product_ordering/repository.py`:

```python
_DELETE_ORDER_CUSTOMERS = "DELETE FROM product_order_customer WHERE product_order_id = %s"
_INSERT_ORDER_CUSTOMER = (
    "INSERT INTO product_order_customer "
    "(product_order_id, customer_key, inherited) VALUES (%s, %s, %s)"
)
_SELECT_ORDER_CUSTOMERS = (
    "SELECT customer_key FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
_SELECT_ORDER_CUSTOMER_ROWS = (
    "SELECT customer_key, inherited FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
```

- `replace_order_customers(conn, order_id, customer_keys, *, inherited: bool = False) -> None`: `DELETE` all rows for `order_id`; then one `INSERT` per distinct key (caller dedupes with `dict.fromkeys`; keys are bound parameters). Empty `customer_keys` leaves the order with zero rows after the delete.
- `copy_order_customers(conn, *, source_order_id: str, target_order_id: str, inherited: bool = True) -> None`: `SELECT` the source order's current keys (the same simple query, one round trip) and `INSERT` each as a row of `target_order_id` with the given `inherited` flag (a Python loop inside the same transaction; the row set is bounded by the source's customer references — typically 1). No `INSERT … SELECT` and no conflict target needed (the target order is new or was just cleared). `ON CONFLICT` is reserved for the static backfill migrations.
- `list_order_customers(conn, order_id) -> list[str]`: `_SELECT_ORDER_CUSTOMERS`, sorted for deterministic context serialization.
- `list_order_customer_rows(conn, order_id) -> list[tuple[str, bool]]`: `_SELECT_ORDER_CUSTOMER_ROWS` — row provenance (`inherited`) for inspection/tests. The `inherited` flag is **not** used to decide whether a revision inherits: a revision with zero rows (supplemented order had no customer, or an un-backfilled chain) is still an inheriting revision, so inheritance is decided from the revision's own payload (below, TM-01).
- `load_order_payload(conn, order_id) -> dict[str, Any] | None`: `SELECT order_payload FROM product_order WHERE id = %s` (one row; `None` when unknown) — the light read the PATCH recopy uses to inspect a revision's own customer references.
- `list_revision_ids(conn, order_id) -> list[str]`: `SELECT revision_order_id FROM product_order_revision WHERE original_order_id = %s ORDER BY created_at` (the existing `_SELECT_REVISIONS_OF` literal as a public helper).
- **Inheriting-revision rule (TM-01).** A revision **inherits** iff it carries no customer reference of its own — `validation.customer_party_ids(revision_payload) == []` (the same extraction used at accept and by the revision-intersection guard) — **regardless of how many projection rows it currently has**. A revision with own references owns its rows and stops inheritance; zero rows on a no-own-reference revision means "the supplemented order currently has no customer", not "independent". This closes the counterexample: `po-n` (no customer) + transactional revision `po-rn` (no `relatedParty`, state `inProgress`, legal today) both start with zero rows; when an authorized writer `PATCH relatedParty` sets `po-n` to `customer-b`, `po-rn` is treated as inheriting and receives `[customer-b]` in the same transaction.
- `_recopy_inheriting_revisions(conn, *, root_order_id: str, effective_keys: list[str]) -> None` (a helper in `orders.py`, using `repository.list_revision_ids`, `repository.load_order_payload`, `validation.customer_party_ids` and `repository.replace_order_customers`): walk the `product_order_revision` graph from `root_order_id` with a `visited` set and **no depth cap** (the graph is acyclic by intake; the visited set is defensive and guarantees termination). For each child revision: load its payload; `own_refs = validation.customer_party_ids(payload or {})`.
  - `own_refs` non-empty → the revision owns its rows: leave its rows untouched and do **not** enqueue its descendants (they inherit from this unchanged revision, so a change above it does not reach them).
  - `own_refs` empty (an inheriting revision, **including one with zero current rows**) → `repository.replace_order_customers(rev_id, effective_keys, inherited=True)` (delete + insert; an empty `effective_keys` clears the rows to zero) and enqueue `rev_id` with the same `effective_keys`, so the whole inheriting chain below the patched order is recopied regardless of its depth.

**Accept points (`services/product-ordering/src/product_ordering/accept.py`, `_accept_core` → `work(conn)`):**

- Both entries share `_accept_core` (`create_product_order` for sync REST with the idempotency gateway; `accept_async` for the SQS consumer — no separate code path, no Cedar step on the async entry).
- After the order row exists — inside the same `work(conn)` transaction, after the items/relationships/revision-link block and before the create-event/outbox row is written — compute `own_keys = list(dict.fromkeys(validation.customer_party_ids(body_dict)))` (the payload's `relatedParty` `role: customer` ids, using the same helper that revision-intersection validation uses; `body_dict` is the validated submission).
  - `own_keys` non-empty (non-revision order, umbrella/child order, umbrella/child revision — the latter two are validated to carry intersecting own ids — or a transactional revision carrying its own references): `repository.replace_order_customers(conn, order_id, own_keys, inherited=False)`.
  - `own_keys` empty and `original_order_id is not None` (a transactional revision with no `relatedParty` of its own, or any revision without own references): `repository.copy_order_customers(conn, source_order_id=original_order_id, target_order_id=order_id, inherited=True)` — the supplemented order's **current** projection rows (already present in the same cluster; an un-backfilled legacy source with no rows copies nothing → the revision stays hidden from scoped callers, fail closed). A revision that ends with zero rows this way (supplemented order has no customer) is still an **inheriting** revision under the payload rule above: a later `PATCH relatedParty` on the supplemented order that gives it a customer populates this revision (and its inheriting descendants) in the same transaction.
  - `own_keys` empty and not a revision (a transactional order with no customer reference): nothing is inserted — zero rows.
- Placement relative to `repository.insert_revision`: the revision link is inserted just above; the projection rows are written in the same transaction, so the link and rows commit together. The existing audit entries, create event and umbrella roll-up hook are unchanged.
- A `UniqueViolation` on `external_id` still rolls back the whole transaction (projection rows included) and returns the original 201-shaped result; a routing/catalog/agreement/hierarchy rejection happens before `work(conn)` and writes no projection row.

**PATCH point (`services/product-ordering/src/product_ordering/orders.py`, `update_product_order` → `work(conn)`):**

- Validation order is unchanged: `fields=` (400) → field-scoped Cedar decisions (403/503) → load (404) → state guard (409) → closed-payload validation (400) → null check (400) → apply.
- Inside `work(conn)` **only when `"relatedParty" in present`** (a merge-patch that touches other fields leaves the projection untouched — no extra queries):
  1. `new_keys = list(dict.fromkeys(validation.customer_party_ids({"relatedParty": body.relatedParty})))` (a `relatedParty` list that drops the customer role yields `[]`; a `null` value was already rejected 400).
  2. If `new_keys` is non-empty: `repository.replace_order_customers(conn, order_id, new_keys, inherited=False)`; `effective = new_keys`. The order now owns its references, so it is no longer an inheriting revision.
  3. Else if the patched order is a revision (`order["original_order_id"]` is not `None`, from the load in this same transaction): `repository.replace_order_customers(conn, order_id, [], inherited=False)` then `repository.copy_order_customers(conn, source_order_id=original_order_id, target_order_id=order_id, inherited=True)`; `effective = repository.list_order_customers(conn, order_id)` — the revision reverts to a copy of the supplemented order's current effective rows (zero rows if the supplemented order has no customer).
  4. Else (a non-revision order whose customer references were cleared): `repository.replace_order_customers(conn, order_id, [], inherited=False)`; `effective = []`.
  5. `_recopy_inheriting_revisions(conn, root_order_id=order_id, effective_keys=effective)` — every revision of the patched order that carries no customer reference of its own (decided from its stored `order_payload` via `validation.customer_party_ids`, **not** from its row count; zero-row revisions included) takes the patched order's new effective set (`inherited=true`; zero rows if the patched order now has none), and the walk continues through its inheriting descendants with no depth cap until the graph is exhausted or `visited` stops it (TM-01). Revisions with own references are untouched and their inheriting descendants are not recopied (they follow the untouched own-reference revision).
- The `update_order_content` call, the `update` audit entry (old/new `relatedParty` map) and the date-change event logic are unchanged — `PATCH relatedParty` still emits no event (`ProductOrderAttributeValueChangeEvent` only when a date field actually changed).
- **OCC and consistency.** The order-row `UPDATE`, the projection `DELETE`/`INSERT`s and the revision recopy run in one transaction. A concurrent PATCH on the same order conflicts on the `product_order` row; a concurrent revision accept reading the patched order's projection rows conflicts with the recopy/delete; both whole transactions are retried by `galaxy_common.db.transaction()` with jittered backoff (≤5 attempts; exhaustion maps to TMF 503 `ServiceUnavailable`). There is no hot shared projection row: every write is keyed by `product_order_id`, so contention stays per order/revision family. A failed/rejected transaction rolls back both content and projection — they can never diverge. `service-ordering` never writes the table.

**Failing closed.** An order with no projection rows is treated as having no customer: hidden from customer-scoped callers' collections and refused 403 on direct reads, visible to unrestricted callers; no error is raised. Missing rows (legacy/backfill gap) never widen access. A zero-row revision with no own reference is not permanently hidden once its supplemented order gains a customer: the PATCH walk recopies it (TM-01); a miss in the static 4-hop backfill remains fail closed until a PATCH or re-run reaches it.

#### 3. Read SQL and predicate (Q5)

**Product-ordering collection** (`repository.list_orders`, new keyword-only `customer_scope: list[str] | None = None`; `None` = unrestricted, unchanged SQL):

```python
_LIST_SCOPED_CONDITION = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id = product_order.id "
    "AND c.customer_key = ANY(%s))"
)
```

- Conditions are assembled in fixed order `("state", "scope")`: `state = %s` when the `state` filter is present, then the fixed `EXISTS` literal when `customer_scope` is not `None`; the matching params tuple is `(state,)` + `(list(customer_scope),)` (**bound parameter — never interpolated**, per AGENTS.md §8.4 and threat-model T-7). `count_from("product_order", where=conditions)` and `select_from(_ORDER_COLUMNS, "product_order", where=conditions, order_by=("created_at DESC",), limit_offset=True)` use the **same** condition list and params prefix (page params `+ (limit, offset)`), so `X-Total-Count`/`X-Result-Count` and the page come from one predicate; ordering stays newest-first; `fields=` stays a post-query projection (SQL text unchanged by `fields=`).
- An empty scope list is short-circuited in the handler (200, 0 items, totals 0, no count/page query); if the repository is called with `[]`, `= ANY('{}')` matches nothing and returns `(0, [])` without error.
- Index usage: with the scoped predicate the async `product_order_customer_customer_idx` on `customer_key` drives the `EXISTS` membership (`customer_key = ANY(%s)`), then the PK `(product_order_id, customer_key)` probes `product_order.id`; the existing `product_order_created_at_idx` / `product_order_state_idx` still serve the order scan and the `ORDER BY created_at DESC`; no per-row customer lookup (N+1) exists on collections.

**Service-ordering collection** (`repository.list_service_orders`, new keyword-only `customer_scope: list[str] | None = None`; `None` = unrestricted, unchanged SQL):

```python
_LIST_SCOPED_CONDITION = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id::text = service_order.product_order_id "
    "AND c.customer_key = ANY(%s))"
)
```

- Conditions assembled in fixed order `("state", "product_order_id", "scope")` (`state = %s`, `product_order_id = %s`, the `EXISTS` literal), same params order; `count_from("service_order", where=conditions)` and `select_from(_ORDER_COLUMNS, "service_order", where=conditions, order_by=("created_at DESC",), limit_offset=True)` share the predicate.
- **Type rule:** `product_order_customer.product_order_id` is `uuid`, `service_order.product_order_id` is `text`. The comparison casts the projection side **`c.product_order_id::text`** so (a) the comparison is `text = text` and can never raise on a malformed legacy value, and (b) `service_order.product_order_id` stays uncast so the existing `service_order_product_order_idx` remains usable for probing `service_order` from the `customer_key` index-driven `EXISTS` subquery. `product_order_id` values are validated UUIDs at every write (`domain.validate_product_order_id` at the decomposition boundary).
- The scoped `productOrderId` filter check (`list_product_order_customers(conn, product_order_id)`) and the per-item lookups use the shared literal:

```python
_SELECT_PRODUCT_ORDER_CUSTOMERS = (
    "SELECT customer_key FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
```

  The bound string is a validated UUID (the filter path is UUID-validated by `domain.validate_product_order_id` before any query; the item path is the service order's stored `product_order_id`), so PostgreSQL infers the `uuid` parameter type from the comparison.

**Service-ordering other lookups:**

- `service_order_product_order_id(conn, service_order_id) -> str | None`: `SELECT product_order_id FROM service_order WHERE id = %s` (one row; used by the cancellation read to reach the parent product order without loading items).
- Decomposition-status read: `load_decomposition_run(conn, product_order_id)` (existing) then `list_product_order_customers(conn, product_order_id)`.
- Single read, cancellation read: reuse `load_service_order` (existing; order + items) / `load_cancellation` (existing) plus the projection lookup above.

**Product-ordering item/cancellation lookups:** `list_order_customers(conn, order_id)` by the target order id; cancellation read uses `load_cancellation` (existing) and its `order_id`.

**Round-trip budget (matches HLD NFRs; asserted by spies in `services/service-ordering/tests/test_order_read_scoping.py::test_dsql_round_trip_budget_and_no_per_row_customer_lookup` and its product-ordering counterpart; measured against task 4.4, red-flag m-4807):**

**Two scope resolutions per read (measured behaviour, accepted by factory decision m-4810).** Every read resolves the caller's customer scope **twice**: once inside the gate `authorize()` call (its `assignedCustomers` decision-time context) and once in the handler via `order_scope.customer_scope_for_reads` for the collection row filter; for a single/sub-resource read the two resolutions are the gate and item `authorize()` calls. Each resolution is **1 directory query for a PM** (`identity_customer_assignment` own rows) and **3 directory queries for a supervised programManager** (own assignments, `identity_program_assignment` supervised PM ids, and `identity_customer_assignment` of those PMs; a PGM with no supervision issues 2, i.e. +1 not +2). Hence a collection read is PM `2 + count + page = 4` round trips (≤ 5) and supervised PGM `6 + count + page = 8` round trips (≤ 8); an empty-scope short-circuit still performs the two scope resolutions but issues no count/page query (PM 2 / PGM 6). Single/sub-resource budgets stay ≤ 8 (PM) / ≤ 12 (PGM).

| Read | Directory queries (PM / PGM) | Total DSQL round trips (PM / PGM) | VP calls |
|---|---|---|---|
| Product collection | 2 / 6 (gate `authorize()` resolution + handler `customer_scope_for_reads` resolution; 1 each for PM, 3 each for supervised PGM) | 4 / 8 = directory + `COUNT(*)` + page (2 / 6 with the empty-scope short-circuit, no count/page) | 1 |
| Product single order | 2 / 6 (gate + item `authorize()` resolutions) | 8 / 12 = directory + load transaction `load_order` (5: order, items, relationships, original-of, revisions-of) + `list_order_customers` (1) | 2 |
| Product item relationships | 2 / 6 (gate + item resolutions) | 8 / 12 = directory + `load_order` (5) + `list_order_customers` (1) (relationships page derived from the loaded order's `relationships`, no extra query) | 2 |
| Product cancellation | 2 / 6 (gate + item resolutions) | 4 / 8 = directory + `load_cancellation` (1) + `list_order_customers` (1) | 2 |
| Service collection | 2 / 6 (+1 `list_product_order_customers` query, not directory, when `productOrderId` filter is present for a scoped caller) | 4 / 8 (5 / 9 with the scoped filter lookup) = directory + count + page; 2 / 6 with the empty-scope short-circuit (no count/page and no filter lookup); per-row item load unchanged | 1 |
| Service single order | 2 / 6 (gate + item resolutions) | 5 / 9 = directory + `load_service_order` (2: order + items) + `list_product_order_customers` (1) | 2 |
| Service cancellation | 2 / 6 (gate + item resolutions) | 5 / 9 = directory + `load_cancellation` (1) + `service_order_product_order_id` (1) + `list_product_order_customers` (1) | 2 |
| Service decomposition | 2 / 6 (gate + item resolutions) | 4 / 8 = directory + `load_decomposition_run` (1) + `list_product_order_customers` (1) (+1 revision row when `kind = revision`) | 2 |

Measured task 4.4 (service-ordering): PM collection non-item queries 4 (directory count 2, ≤ 5); supervised-PGM collection 8 (directory count 6); PM single/cancellation/decomposition 5/5/4 (≤ 8); PGM single/decomposition 9/8 (≤ 12). No customer filter parameter is added to either collection; `fields=` never reaches SQL; no per-row customer lookup on collections.

#### 4. Projection ownership and DSQL rules

- Owner/writer: `product-ordering` only (accept, PATCH, migrations). `service-ordering` read-only joins `product_order_customer`; it never writes it and never reads `product_order` or `order_payload`. A schema change to `product_order_customer` is a shared-contract change requiring both components' review (ADR-0049).
- No new table, index, queue, DynamoDB table or TTL for service-ordering, identity directory or idempotency; the existing DynamoDB idempotency table and outbox are untouched (reads emit no event and carry no idempotency key — the gateway bypasses read-only methods, ICA-13).
- All SQL is fixed literal text with `%s` parameters; identifier composition for the list queries goes through the existing `galaxy_common.db` `select_from`/`count_from` helpers; no f-string SQL, no temp tables, no `CREATE TYPE`, no `TRUNCATE`; `CREATE INDEX ASYNC` only.

### Workflows

No durable function, callback, wait-for-condition, saga, PONR, jeopardy timer or 1-year rollover guard is added or changed: the read paths are synchronous HTTP handlers and the projection writes are ordinary same-transaction DML. Existing durable executions (orchestration) and the event path are untouched.

The only multi-step state-changing sequence that changed is the projection write inside an existing transaction (not a durable workflow):

1. **Accept** (`_accept_core` → `work(conn)`): `INSERT product_order` → items, nested relationships, `product_spec_usage` → hierarchy columns/revision link → **projection rows** (own keys `inherited=false`; or, for a revision with no own customer reference, copy the supplemented order's current rows `inherited=true`) → audit entries → outbox `ProductOrderCreateEvent` → roll-up hook → commit → post-commit publish (failure absorbed). A failure in any step (including a non-retryable FK violation or an OCC conflict after ≤5 retries) rolls back the whole transaction; the SQS consumer's transient/permanent classification is unchanged (`consumer.py`).
2. **PATCH `relatedParty`** (`update_product_order` → `work(conn)`): load → state guard → payload validation → `update_order_content` → **replace own rows / copy supplemented rows for a reverting revision / clear rows** → **recopy every inheriting revision of the patched order (payload-based, zero-row revisions included, full graph walk with a visited set and no depth cap)** → audit `update` entry → optional `ProductOrderAttributeValueChangeEvent` (date fields only) → commit → post-commit publish → 200 read-back. Any failure rolls back content, projection, audit and outbox together.
3. **Read decision** (both components, every read): parse/validate (400/404, no policy call) → gate `authorize` on the collection resource (fail closed: 403/503 before any order load) → load (404 unknown) → item `authorize` on the record resource with `resource_id` and `targetCustomers` (403 deny/no-customer; 503 outage) → return data. No compensation is needed: reads write nothing, and the failure of the item decision returns no data.

Non-retryable errors: path/payload validation (`TmfApiError` 400/404), Cedar denies (403), missing target (404), 409 state/patch conflicts, FK violations, unique violations. Retryable: DSQL OCC conflicts (`40001`/`OC000`, whole-transaction retry ≤5) and connection errors (mapped 503). The policy-service call is **never retried** inside `authorize()` (a retry delays the fail-closed 503).

### Handlers

Constants shared by both components (in `orders.py` of each service):

| Constant | product-ordering | service-ordering |
|---|---|---|
| Read action | `readProductOrderData` | `readServiceOrderData` |
| Collection resource (gate) | `ProductOrderCollection` | `ServiceOrderCollection` |
| Record resource | `ProductOrder` | `ServiceOrder`; `ServiceOrderDecomposition` for the decomposition-status read |
| Command action/resource (unchanged) | `manageProductOrder` / `ProductOrder` | `manageServiceOrder` / `ServiceOrder` |
| Audit action/resource (unchanged) | `viewProductOrderData` / `ProductOrderAudit` | — |

**Shared handler flow (Q4)** — applies to all eight read operations, in this order:

1. **Parse/validate before any policy call.** Paging bounds (`offset ≥ 0`, `1 ≤ limit ≤ 1000`), `state` enum, `fields=` allow-list, optional `productOrderItemId` filter (product relationships) — all 400 `InvalidInput` as today; path id UUID: a malformed path id is **404** as today (product order, product cancellation, service order, service cancellation) and a malformed `productOrderId` path/query is **400** as today (`domain.validate_product_order_id` on the decomposition path and the `serviceOrder?productOrderId` filter). **No Cedar call and no SQL runs for a malformed path id** (the NFR's "0 decisions" case).
2. **Gate decision, always before loading anything.** `authorize(action=<read action>, resource=<collection resource>)` with `vp_client=deps.get_vp_client()` and `provider=deps.get_provider()` (no `resource_id` → entity id `"collection"`; no `targetCustomers` context). Deny (explicit or implicit) → TMF 403, audited `request.denied`, target `"ProductOrderCollection"`/`"ServiceOrderCollection"`; policy unavailable → TMF 503 `PolicyServiceUnavailable`, audited `request.unavailable`. An unauthorized caller cannot probe existence, and an outage fails closed before any order load.
3. **Load (404 unknown) in one transaction with the effective customer keys.** Single-order: `db.transaction` work function does `repository.load_order(conn, id)` (product) or `repository.load_service_order(conn, id)` (service) **and** the effective-customer lookup (`list_order_customers` / `list_product_order_customers` by the loaded product order id) in the same Repeatable-Read transaction (a consistent snapshot: the order and its scope source cannot diverge mid-request). `None` → TMF 404 (target loaded/checked before the item decision; no order data in the 404 body). Cancellation reads load the cancellation and its parent's effective keys in one transaction (`load_cancellation` + `list_order_customers(order_id)` for product; `load_cancellation` + `service_order_product_order_id` + `list_product_order_customers` for service; a missing parent service order on the cancellation is defensive 404). Relationships read loads the order (which already carries its items and relationships) and the effective keys in one transaction. Decomposition read loads the run row and the product order's effective keys in one transaction.
4. **Item decision on the record resource.** `order_read_item_authorize(action=<read action>, resource=<record resource>, resource_id=<id>, target_customers=<effective keys>, vp_client=..., provider=...)`:
   - `ProductOrder`: `resource_id` = the product order id; used by single read, item-relationship read and product cancellation read (parent order id).
   - `ServiceOrder`: `resource_id` = the service order id; used by single read and service cancellation read (its parent service order id).
   - `ServiceOrderDecomposition`: `resource_id` = the product order id (path id); used by the decomposition-status read.
   - `target_customers` = the **sorted distinct** effective customer keys of the parent order from the projection; the empty set when the order has no rows (no customer reference or a backfill gap). The context always carries `targetCustomers` (as a Cedar set, `{"set": []}` when empty); it is populated only from the projection, never from request input. A deny — out-of-scope customer or the empty set — is TMF 403, audited `request.denied` with target `<resource>:<resource_id>`, no order data; an unavailable policy service is TMF 503, audited `request.unavailable`.
   - Loaded rows from step 3 are discarded on a deny: they are never serialized, logged, audited or returned (no order fields, items, customer keys or external ids in the 403/503 body).
5. **Return data.** Allow → map the loaded rows to the TMF resource (as today), apply `fields=`, and return 200 with the normal headers (`X-Total-Count`/`X-Result-Count` for collections/sub-resource lists, `X-Correlation-Id` always). Success writes no audit entry and no order audit record.

**Per-endpoint summary.**

| # | Operation | Handler | Gate | Load + keys | Record decision (`resource_id`, `targetCustomers`) | Notes |
|---|---|---|---|---|---|---|
| 1 | `GET /productOrder` | `orders.list_product_orders` | `readProductOrderData` / `ProductOrderCollection` | — | — | `scope = customer_scope_for_reads()`; `None` → existing SQL; `[]` → 200/0/0 with no count/page query; else `list_orders(..., customer_scope=scope)` count+page in one transaction, scoped totals, `state` filter combined. |
| 2 | `GET /productOrder/{id}` | `orders.get_product_order` (`item_business` GET branch) | collection gate | `load_order` + `list_order_customers` (one transaction) | `ProductOrder`, order id, effective keys | Unknown → 404. Deny/no-customer → 403. Allow → resource. |
| 3 | `GET /productOrder/{id}/productOrderItemRelationship` | `relationships.list_relationships` (`relationship_business` GET branch) | collection gate | `load_order` + `list_order_customers` (one transaction) | `ProductOrder`, parent order id, effective keys | Unknown order → 404. Relationships page/total derived from the loaded order's `relationships` (and `items` for the key map), preserving `created_at` order and the either-side `productOrderItemId` filter; 403 returns no relationships and no count. |
| 4 | `GET /cancelProductOrder/{id}` | `cancellation.get_cancellation` (`cancel_item_business` GET branch) | collection gate | `load_cancellation` + `list_order_customers(order_id)` (one transaction) | `ProductOrder`, parent order id, effective keys | Unknown cancellation → 404. 403 returns no cancellation data. |
| 5 | `GET /serviceOrder` | `orders.list_service_orders` | `readServiceOrderData` / `ServiceOrderCollection` | — | — | Parse `state`/`productOrderId`/`fields`; gate; `scope = customer_scope_for_reads()`. If `productOrderId` is present **and** `scope is not None`: `list_product_order_customers(conn, product_order_id)`; keys empty or no key in `scope` → **403** (handler raises `TmfApiError(AUTHORIZATION)` after `record_denial` targeting `ServiceOrderCollection`; no orders, no count, existence not disclosed; an empty scope also fails this check). If no filter and `scope == []` → 200/0/0 without SQL. Otherwise `list_service_orders(..., customer_scope=scope)` (unrestricted callers: `scope=None`, unchanged including unknown `productOrderId` → empty 200 page). Existing per-row item load and `fields=` unchanged. |
| 6 | `GET /serviceOrder/{id}` | `orders.get_service_order` (`item_business` GET branch) | collection gate | `load_service_order` + `list_product_order_customers(product_order_id)` (one transaction) | `ServiceOrder`, service order id, product order's current keys | Unknown → 404. 403 for out-of-scope/no-customer; allow → resource with items. The service order's own `order_payload.relatedParty` snapshot is never the scope source. |
| 7 | `GET /cancelServiceOrder/{id}` | `cancellation.get_cancellation` (`cancel_item_business` GET branch) | collection gate | `load_cancellation` + `service_order_product_order_id(service_order_id)` + `list_product_order_customers(product_order_id)` (one transaction) | `ServiceOrder`, service order id, product order's current keys | Unknown cancellation → 404; 403 returns no cancellation data. |
| 8 | `GET /decomposition/{productOrderId}` | `decomposition.get_decomposition_run` (`decomposition_run_handler`) | collection gate | `load_decomposition_run` + `list_product_order_customers(product_order_id)` (one transaction) | `ServiceOrderDecomposition`, product order id (path id), product order keys | Path id UUID-validated 400 as today; no run → 404; 403 for out-of-scope/no-customer; allow → `_run_to_resource` (revision row lookup for `kind = revision` as today). |

**`item_business` split (Q4).** Both components keep the unchanged dispatch convention: `item_business(request)` checks `request.method.upper()` — `"GET"` → the new read path (`get_product_order` / `get_service_order`), `"PATCH"` → the unchanged `update_product_order` / `update_service_order`; anything else → 404. `relationship_business` does `"POST"` → `create_relationship` (unchanged) and `"GET"` → `list_relationships` (new policy flow); `cancel_item_business` does `"GET"` → `get_cancellation` (new policy flow); the decomposition-status handler is directly `decomposition_run_handler`. The `tmf_handler` wiring is unchanged (`item_handler` keeps `IdempotencySpec(required=False)` — GET is bypassed by the gateway; `relationship_handler` keeps `required=True` for POST and runs GET unwrapped; `cancel_item_handler` and `decomposition_run_handler` unchanged).

**py-common helpers and `authorize()` extension (Q3).**

New module `packages/py-common/src/galaxy_common/order_scope.py` (exported names):

```python
SCOPED_ROLES = frozenset({"customerProjectManager", "programManager"})
UNRESTRICTED_ORDER_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)

def is_customer_scoped(caller: Caller | None = None) -> bool: ...
def customer_scope_for_reads(
    provider: ConnectionProvider | None = None,
    directory_provider: ConnectionProvider | None = None,
) -> list[str] | None: ...
def order_read_item_authorize(
    *,
    action: str,
    resource: str,
    resource_id: str,
    target_customers: Iterable[str],
    vp_client: PolicyClient | None = None,
    provider: ConnectionProvider | None = None,
    directory_provider: ConnectionProvider | None = None,
) -> None: ...
```

- `is_customer_scoped(caller=None)` takes `current_caller()` when `caller` is `None`; returns `False` when the caller is `None` or `caller.kind != "user"` (M2M clients are never scoped); otherwise `True` iff the caller holds at least one `SCOPED_ROLES` **and** none of `UNRESTRICTED_ORDER_ROLES` (the spec's one definition, shared by both components — no second implementation).
- `customer_scope_for_reads(...)` returns `None` for an unrestricted caller (client, unrestricted role, or a user holding neither scoped role); for a customer-scoped caller it returns `galaxy_common.directory.customer_scope(caller.subject, caller.roles, provider=directory_provider or provider)[0]` — the caller's own assignments plus, only for `programManager`, the supervised PMs' customers union (order-preserving, deduplicated; the delivered union; zero extra queries for a project manager, two extra for a program manager with supervision). An empty list means a scoped caller with no assigned customers (collection short-circuit 200/0/0; item requests with any target are denied). No cache: assignments/supervision are read at decision time, so unassignment and role changes take effect on the next request (role changes require a fresh token). **Fail-closed mapping (TM-02):** any exception from the directory read is caught here, logged once as a warning (correlation id, no customer keys in the log), and re-raised as `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")` — the handler-side scope lookup failure is pinned to TMF `503` `PolicyServiceUnavailable`, not the generic DSQL `ServiceUnavailable`, and no audit write is attempted (the directory that would hold the entry is the one that failed; there is no row for this outcome — the refusal contract and the audit expectation are deterministic).
- `authorize()` extension in `packages/py-common/src/galaxy_common/policy.py`: add a keyword-only parameter `target_customers: Iterable[str] | None = None`. Context assembly order is changed so the dedicated keys are authoritative (TM-03): build the context from `extra_context` **first** (`{key: _to_cedar_value(value) …}`), then overlay the dedicated keys — `assignedCustomers` (always), `supervisedPMs` (for a `programManager` user), `targetCustomer` (when `target_customer is not None`), `targetCustomers` (when `target_customers is not None`, `_to_cedar_value(sorted(set(target_customers)))` which serializes an empty input to `{"set": []}`). `extra_context` may **not** carry a reserved key — `assignedCustomers`, `supervisedPMs`, `targetCustomer` or `targetCustomers` — and passing one raises `ValueError("extra_context must not carry reserved key …")` **before** the VP call and before any audit write (a programming error surfaces as the contained 500 with no detail; no VP call is recorded). The delivered call sites only pass non-reserved keys (`environment`, `purpose`, `sourceComponent`, `targetOwner`, `targetUserId`), so this is backward compatible; when `target_customers is None` and no reserved key is passed, the context is byte-identical to today (the existing context-equality tests in `packages/py-common/tests/test_policy.py` continue to pass unchanged; new tests assert the key is absent for non-order callers and present as a set for order callers, that dedicated values win over `extra_context`, and that a reserved key in `extra_context` is rejected before any VP call). **Directory-read failure mapping inside `authorize()` (TM-02):** the user `customer_scope(...)` read is wrapped in the same fail-closed treatment as the VP call — any exception sets `vp_failed = True` (logged as a warning, never an allow), goes through the existing `request.unavailable` audit write, and raises `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")`; if the audit write then fails (same directory outage), the existing TM-05 path re-raises as a contained 500 and the request stays denied. `target_customer` (singular) keeps its delivered meaning (item decision on one customer).
- `order_read_item_authorize(...)`: the single item-decision helper both components call. With `_CONTAINS_ANY = True` (the default, matching the `orderReadScoped*` permits) it makes exactly one call: `authorize(action=action, resource=resource, resource_id=resource_id, target_customers=sorted(set(target_customers)), vp_client=..., provider=..., directory_provider=...)`. **`containsAny` fallback (HLD Open Question 1 / D3, TM-04):** build-stage dev smoke proves `containsAny` on sets against real Verified Permissions; if the deployed engine rejects the operator, set `_CONTAINS_ANY = False` and replace the two record permits' last two conditions with `context has targetCustomer && context.assignedCustomers.contains(context.targetCustomer)` (the delivered `.contains` permit shape, with the `has` guard). The helper then: (a) for a non-empty target set loops over `keys = sorted(set(target_customers))`, calling `authorize(..., target_customer=key)` (no `target_customers` key) for each key and returning on the first ALLOW; if every key denies it re-raises the last `TmfApiError(AUTHORIZATION)`; the first 503 propagates immediately (fail closed); (b) for an **empty** target set makes exactly one `authorize(...)` call with **no** `targetCustomer` key and no `target_customers` key — the fallback record permits' `context has targetCustomer` guard is false, so a scoped caller is implicitly denied (403, audited `request.denied`, one VP call) while the unrestricted and Client permits still allow, exactly matching the `containsAny` empty-set semantics. **No `""` sentinel** is used, so the fallback does not depend on no assignment carrying an empty `customer_key` (belt-and-braces: `create_assignment` validates the target against `identity_demo_customer` and the seeded keys are non-empty, asserted in tests). The fallback makes one to N decisions (N = distinct customer keys, typically 1) and therefore up to N denied audit rows on a deny — noted for the test stage. The choice is a one-constant code switch, no spec, stack, environment or task change.
- `policy.record_denial(caller=None, *, action: str, resource: str, resource_id: str | None = None, provider=None, directory_provider=None) -> None`: exposes the existing `_write_audit_entry` path (same `identity_audit_entry` insert, `outcome="denied"`, `actor`/`actor_kind`/`correlation_id`, target `resource` or `resource:<id>`) so a handler-side refusal that is not a Cedar deny (the service-ordering `productOrderId` filter refusal) still writes the one audit trail entry. It uses the same transaction helper and wraps **any** audit-write exception (DSQL error included) into `RuntimeError("authorization audit write failed; request stays denied")` — the existing TM-05 shape, so the handler returns the contained generic 500 (never a 503 and never the refusal's success path), the request stays denied and no detail or order data is returned (TM-02). `authorize()` keeps its internal `_write_audit_entry` unchanged.

**Logging.** Existing Powertools structured logging and correlation id propagation are unchanged. What is logged on a refusal is the existing `authorize()` warning fields: `action`, `target` (`resource` or `resource:id`), `principal` (`caller.subject`), plus the correlation id from the logging context; the policy-call failure log includes `exc_info` (AWS-client details, never request data). Never logged: order payload fields, items, `relatedParty`, customer keys / `assignedCustomers` / `targetCustomers` values, external ids, tokens/secrets. Success reads log nothing beyond the platform request log; no order data is logged.

### Integration

- **Connectors/adapters/mappings:** none. No simulator, connector type, JSONata mapping, SSRF-guarded outbound call, queue, DLQ, callback or event is added or changed. No external system is touched.
- **Internal seams (existing):** Verified Permissions via `galaxy_common.policy.authorize` (`vp_client=deps.get_vp_client()`, IAM `verifiedpermissions:IsAuthorized` on the existing policy-store ARN); the identity directory read via `galaxy_common.directory.customer_scope` on the shared DSQL cluster (same provider; no dedicated cluster for either component, so `directory_provider` stays `None`); Aurora DSQL via `deps.get_provider()`.
- **Shared read seam (ADR-0049):** `service-ordering` reads `product_order_customer` on the same shared Foundation cluster through its existing `DbConnect`/`DbConnectAdmin` role (no new IAM, no HTTP call to product-ordering). Product-ordering's existing decomposition-time `GET /productOrder/{id}` client call is unchanged and now passes the `orderReadClient` permit via the existing `GALAXY_AUTH_AUDIENCE` entry.
- **Test doubles needed (no new simulator):** existing `deps.set_vp_client` fake, `GALAXY_POLICY_FORCE_FAIL=true` toggle, existing in-memory DSQL fakes (extended, see Test design hooks), the WSGI contract harness with an order-read policy evaluator, dev DSQL for the cloud integration suite, existing dev seed data for the smoke script.

### MCP and agents

No MCP tool, AgentCore Gateway registration, ADK agent, model profile, agent permission or evaluation case changes. `product-ordering` and `service-ordering` expose no MCP tools today (`services/project-management/mcp/tool-manifest.json` is the only manifest); no agent calls these read APIs. Any future tool calling these endpoints with a user's token inherits the same handler rule (policy decision, fail closed, customer-scoped, no order data on refusal) because the tool goes through the API and cannot bypass the decision. No model profile name applies to this change.

### UI

- **Routes/screens/components:** none changed. No new route, screen, component from `packages/ui-kit`, loading/empty/error state change, or authorization rule change in `apps/project-portal` or `apps/studio`.
- **Project Portal `HierarchyPanel`:** keeps calling `GET /productOrder/{id}` for a project's umbrella and child orders. Under the documented precondition — a project requires a resolvable customer and child intake requires customer intersection, so the umbrella and child orders carry the project's customer — the assigned PM's reads stay 200. When the precondition is broken (see accepted limitations: a project-linked order's `relatedParty` was patched to another customer), the endpoint now returns 403 and the panel surfaces its existing error state.
- **Galaxy Studio:** order operations, admin, `integrationEngineer` and `internalReadOnly` users see all orders unchanged; the operations cockpit, fallout queue and DLQ views are untouched.
- **Live updates:** AppSync Events channels, subscriptions and payloads are unchanged (no new event; scope is applied transactionally and read at decision time).
- **Authorization:** unchanged in the UIs (Cognito PKCE + Verified Permissions for the existing actions); the only new authorization is the API-side order-read decision described in Security and IAM.

### Security and IAM

**Threat-boundary summary:** boundary 1 (caller → API Gateway → handler) unchanged (handler-side RS256/JWKS auth, unchanged audiences); boundary 2 (handler → Verified Permissions) now made for every read (one call for a collection, two for single/sub-resource; IAM already on `policyStoreArn`; fail closed); boundary 3 (handler → shared DSQL) IAM already on the shared cluster (parameterized SQL, narrow projection reads; service-ordering read-only on `product_order_customer`, never reads `product_order`/`order_payload`); boundary 4 (policy-store authoring in `identity-stack.ts`, validation OFF, asserted by stack tests and dev smoke).

**Cedar schema (`infra/lib/identity-stack.ts`, `buildCedarSchema()`)** — add two actions under `GalaxyIdentity.actions`:

```ts
readProductOrderData: {
  appliesTo: {
    principalTypes: ['User', 'Client'],
    resourceTypes: ['ProductOrderCollection', 'ProductOrder'],
  },
},
readServiceOrderData: {
  appliesTo: {
    principalTypes: ['User', 'Client'],
    resourceTypes: ['ServiceOrderCollection', 'ServiceOrder', 'ServiceOrderDecomposition'],
  },
},
```

and three entity types under `GalaxyIdentity.entityTypes`: `ProductOrderCollection: entityType()`, `ServiceOrderCollection: entityType()`, `ServiceOrderDecomposition: entityType()`. `ProductOrder` and `ServiceOrder` entity types already exist (lines 1247 / 1263). The action count becomes **54** (was 52). Validation mode stays `OFF` (reference schema; no change).

**Five additive permits in `cedarPolicies` (VP names `name/…`, exact statements to author, Q7):**

```ts
orderReadUnrestricted:
  'permit(principal, action in [\n' +
  '    GalaxyIdentity::Action::"readProductOrderData",\n' +
  '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
  '  ], resource)\n' +
  '  when { principal is User && (principal.roles.contains("admin") ' +
  '|| principal.roles.contains("orderOperations") ' +
  '|| principal.roles.contains("integrationEngineer") ' +
  '|| principal.roles.contains("internalReadOnly") ' +
  '|| (!principal.roles.contains("customerProjectManager") ' +
  '&& !principal.roles.contains("programManager"))) };',
orderReadScopedCollections:
  'permit(principal, action in [\n' +
  '    GalaxyIdentity::Action::"readProductOrderData",\n' +
  '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
  '  ], resource)\n' +
  '  when { principal is User ' +
  '&& (resource is ProductOrderCollection || resource is ServiceOrderCollection) ' +
  '&& (principal.roles.contains("customerProjectManager") ' +
  '|| principal.roles.contains("programManager")) ' +
  '&& !principal.roles.contains("admin") ' +
  '&& !principal.roles.contains("orderOperations") ' +
  '&& !principal.roles.contains("integrationEngineer") ' +
  '&& !principal.roles.contains("internalReadOnly") };',
orderReadScopedProductOrderRecord:
  'permit(principal, action == GalaxyIdentity::Action::"readProductOrderData", resource)\n' +
  '  when { principal is User && resource is ProductOrder ' +
  '&& (principal.roles.contains("customerProjectManager") ' +
  '|| principal.roles.contains("programManager")) ' +
  '&& !principal.roles.contains("admin") ' +
  '&& !principal.roles.contains("orderOperations") ' +
  '&& !principal.roles.contains("integrationEngineer") ' +
  '&& !principal.roles.contains("internalReadOnly") ' +
  '&& context has targetCustomers ' +
  '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
orderReadScopedServiceOrderRecord:
  'permit(principal, action == GalaxyIdentity::Action::"readServiceOrderData", resource)\n' +
  '  when { principal is User ' +
  '&& (resource is ServiceOrder || resource is ServiceOrderDecomposition) ' +
  '&& (principal.roles.contains("customerProjectManager") ' +
  '|| principal.roles.contains("programManager")) ' +
  '&& !principal.roles.contains("admin") ' +
  '&& !principal.roles.contains("orderOperations") ' +
  '&& !principal.roles.contains("integrationEngineer") ' +
  '&& !principal.roles.contains("internalReadOnly") ' +
  '&& context has targetCustomers ' +
  '&& context.assignedCustomers.containsAny(context.targetCustomers) };',
orderReadClient:
  'permit(principal is Client, action in [\n' +
  '    GalaxyIdentity::Action::"readProductOrderData",\n' +
  '    GalaxyIdentity::Action::"readServiceOrderData"\n' +
  '  ], resource);',
```

- Every User permit carries the ICA-08 `principal is User` guard (`principal.roles` is never evaluated for a Client); `orderReadClient` is the only Client principal and carries no role attribute access.
- Role semantics: admin / orderOperations / integrationEngineer / internalReadOnly → `orderReadUnrestricted` (any resource, both actions); a user with a scoped role **and** an unrestricted role matches `orderReadUnrestricted` and misses the scoped permits (negation) → unrestricted; a user with neither scoped role → `orderReadUnrestricted`; a user with only `customerProjectManager`/`programManager` → scoped permits only (collection permit ignores `targetCustomers`; record permits require `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)` — the empty set denies). A customer-scoped PM gets no audit action and no write action.
- `adminFullAccess`, `productOrderAuditReadAccess`, `manageProductOrder`, `manageServiceOrder`, `setProductOrderCommitmentDate`, `orchestrationReadAccess`, and every other existing permit (and the client-id-pinned component policies) are **unchanged** — append-only edit. `productOrderAuditReadAccess` remains the only `viewProductOrderData` grant.
- **Cedar syntax verified against delivered code:** `principal.roles.contains("…")`, `principal is User`, `principal is Client`, `resource is <Type>` (bare type name in the `when` clause), `context has <key>`, `context.assignedCustomers.contains(context.targetCustomer)`, `!` unary negation (`!(context has targetCustomer)` in `project-management-stack.ts`) and `action in [ … ]` (multi-action permit) are all in use today. `containsAny` on sets is the one new operator; the fallback changes the two record permits to `context has targetCustomer && context.assignedCustomers.contains(context.targetCustomer)`.
- **Schema/stack test updates (`infra/test/identity-stack.test.ts`):** policy count **13 → 18** (line 132), role-keyed statements (`principal.roles.contains`) **11 → 15** (line 149; four new role-keyed permits; `orderReadClient` has no roles), `action ==` statements **10 → 12** (line 165; the two record permits; the other three use `action in`), schema action count **52 → 54** (line 1294); the exact-names list in "delivered Cedar policy texts are unchanged" (lines 1152–1170) gains the five new names (sorted) while the delivered ten statements stay byte-identical; add a new describe block asserting the five statements byte-identical to the texts above, `context has targetCustomers`, `containsAny(context.targetCustomers)`, the four role negations on the scoped permits, `principal is Client` on `orderReadClient` and its absence elsewhere on the new permits, `principal is User` on every new role permit, the two new schema actions' `appliesTo` (principal/resource types), and `entityTypes` for `ProductOrderCollection`, `ServiceOrderCollection`, `ServiceOrderDecomposition`. The existing `productOrderAuditReadAccess` tests and "only one policy mentions viewProductOrderData" test continue to pass unchanged.

**Infrastructure confirmation (Q8, verified in the checkout):**

- `infra/lib/product-ordering-stack.ts`: the **API function** environment carries `GALAXY_VP_POLICY_STORE_ID` (line 480) and `GALAXY_AUTH_AUDIENCE` (line 493 — web client + CPQ simulator + service-ordering, project-management, orchestration and notifications M2M clients). The **consumer** (`product_ordering.consumer.handler`) deliberately **drops** `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL` and `IDEMPOTENCY_TABLE_NAME` per the delivered TM-PO-01 env split (stack lines 689–692): the queue path runs the shared accept module with no JWT/Cedar/idempotency step, so it needs no policy store id and no audience. `verifiedpermissions:IsAuthorized` is granted on `props.policyStoreArn` on the API role (lines 547–549); `dsql:DbConnect`/`DbConnectAdmin` on the shared cluster are present on the API, consumer and migration roles. **No env, IAM or audience change.** The migrations custom resource (lines 312–348) keeps `contentHash: bundledContentHash(migrationFunction.entry)` and re-runs because the bundled `sql/` changes. No new policy in this stack: it keeps exactly its three Cedar policies (`orderIntakeProductOrder`, `productOrderingPublishBinding`, `catalogManagerManageIntakeRules`).
- `infra/lib/service-ordering-stack.ts`: `GALAXY_VP_POLICY_STORE_ID` (line 331), `IsAuthorized` on `policyStoreArn` (lines 368–369), DSQL grants, and `GALAXY_AUTH_AUDIENCE` (line 337: web client + own M2M client + orchestration M2M client) already present. **No env, IAM, audience or migration change.** Still exactly its three Cedar policies (`serviceOrderingCommand`, `serviceOrderingRegisterHub`, `serviceOrderingPublishBinding`).
- `infra/lib/identity-access-stack.ts`: unchanged (HTTP API; carries no `CfnPolicy`).
- `infra/test/product-ordering-stack.test.ts`: the delivered API-only split is already pinned and needs no stack/test change — the existing tests assert the **API** environment carries `GALAXY_VP_POLICY_STORE_ID` and the exact unchanged six-client `GALAXY_AUTH_AUDIENCE`, the **consumer**'s `GALAXY_VP_POLICY_STORE_ID` and `GALAXY_AUTH_AUDIENCE` are `undefined`, the exact API and consumer env key sets are unchanged, and `GALAXY_POLICY_FORCE_FAIL` is undefined on every Lambda. Keep those pins unchanged and add only: the API role still grants `IsAuthorized` on the policy-store ARN and DSQL, the consumer still has no `verifiedpermissions:` grant (TM-PO-01 split), the Cedar policy count/names stay the three above (no read-scoping permit added to the component stack), the migrations CR `contentHash` shape is unchanged, and no new SQS/secret/table/scheduler/url resource appears. `infra/test/service-ordering-stack.test.ts`: same invariants (audience still web + own M2M + orchestration; policy count 3; `IsAuthorized` on ARN; no `GALAXY_POLICY_FORCE_FAIL`; no new resource). `infra/test/identity-access-stack.test.ts`: keep asserting no Cedar policy is added there (the new permits live in `identity-stack.ts`). `cdk synth`/`cdk-nag` stay clean (no new resource, policy statements are CfnPolicy static strings, no wildcard IAM).
- **Secrets:** none new. No secret value enters code, logs, errors, context or step results. Existing Secrets Manager paths unchanged (M2M client secrets read at runtime). Customer keys in `assignedCustomers`/`targetCustomers` are business identifiers, not secrets; they are not logged or returned in errors.
- **Input validation:** unchanged paging/fields/state/UUID validation; no request value reaches `targetCustomers`; SQL is parameterized; the projection table is owner-only write; SSRF guard untouched (no outbound call added).
- **Fail-closed failure mapping (TM-02, pinned):** a decision-context failure — the VP call, the identity-directory read inside `authorize()`, or the handler's `order_scope.customer_scope_for_reads` — is TMF `503` with reason `PolicyServiceUnavailable` (`{"code":"503","reason":"PolicyServiceUnavailable","status":"503"}`), never a 200 and never partial data; decisions are never retried inside `authorize()`. An order-store DSQL failure (the load/projection read transaction, OCC retries exhausted, connection loss) is TMF `503` with reason `ServiceUnavailable` via the existing `map_exception` (unchanged behaviour, distinct from the policy decision context). A deny-path audit write failure — inside `authorize()` or inside `policy.record_denial` — is wrapped as the contained generic 500 and the request stays denied (TM-05); no order data is returned. The three mappings are asserted by tests (Test design hooks).
- **Context integrity (TM-03):** `authorize()` rejects reserved keys (`assignedCustomers`, `supervisedPMs`, `targetCustomer`, `targetCustomers`) in `extra_context` with `ValueError` before any VP call and overlays the dedicated keys after the extra-context merge, so a future call site cannot override the decision-time customer scope or target through `extra_context`. No request input reaches `extra_context` today.

### Configuration

- **No new environment variable, SSM parameter, feature flag or secret** in any stack. Existing configuration used and unchanged: `GALAXY_VP_POLICY_STORE_ID` and `verifiedpermissions:IsAuthorized` (product-ordering **API** function and service-ordering API function; the product-ordering consumer drops them per the TM-PO-01 env split), `GALAXY_DSQL_HOST`/`GALAXY_DSQL_REGION`/`GALAXY_DSQL_USER` (both stack API functions, the product-ordering consumer and migration functions; shared cluster admin role), `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`/`GALAXY_AUTH_AUDIENCE` (product-ordering **API** function only — the consumer drops them per TM-PO-01 — and the service-ordering API function; audience lists unchanged), `IDEMPOTENCY_TABLE_NAME` (API functions for commands; reads bypass the gateway; dropped by the product-ordering consumer), `PROJECT_MANAGEMENT_BASE_URL_PARAM` (existing accept path only), `GALAXY_POLICY_FORCE_FAIL` (test-only toggle; **never** set by a stack — stack tests assert its absence in both ordering stacks).
- No `GALAXY_CEDAR_TARGET_ANY_MODE` flag: the `containsAny` fallback is a code constant in `order_scope.py`, not configuration (no deploy-time switch).
- `products/api-clients` regeneration and any UI env are Stage 7 scope; no configuration there for this change.

### Error model

| Outcome | Status | Body (`TmfError` shape) | Headers | Audit (`identity_audit_entry`) |
|---|---|---|---|---|
| Policy deny (gate or record; out-of-scope; no customer; scoped `productOrderId` filter) | 403 | `{"code":"403","reason":"Forbidden","status":"403"}` (the shared `TmfApiError(AUTHORIZATION)` body; optional `message` omitted — no generic message can leak data) | `X-Correlation-Id` echoed; **no** `X-Total-Count`/`X-Result-Count` | `action="request.denied"`, `outcome="denied"`, `target` = `ProductOrderCollection` / `ServiceOrderCollection` / `ProductOrder:<id>` / `ServiceOrder:<id>` / `ServiceOrderDecomposition:<id>`, `actor` = caller subject, `actor_kind`, `correlation_id` = request correlation id |
| Decision context unavailable inside `authorize()`: VP timeout/throttling/error (3 s, no retry), `GALAXY_POLICY_FORCE_FAIL=true`, **or** the identity-directory read (`customer_scope`) failing (TM-02) | 503 | `{"code":"503","reason":"PolicyServiceUnavailable","status":"503"}` | `X-Correlation-Id` echoed; no count | `action="request.unavailable"`, `outcome="failed"`, same target format — when the audit write succeeds; if the same directory outage makes the audit write fail, the contained 500 row below applies (TM-05) |
| Handler-side customer-scope read fails (`order_scope.customer_scope_for_reads` directory read) (TM-02) | 503 | `{"code":"503","reason":"PolicyServiceUnavailable","status":"503"}` | `X-Correlation-Id` echoed; no count | **none** (no audit write is attempted — the directory holding the audit row is the one that failed; the refusal is logged with the correlation id and `action`/`target`, never customer keys) |
| Unknown target (order, cancellation, decomposition run; malformed path id) | 404 | `{"code":"404","reason":"NotFound","status":"404"}` | `X-Correlation-Id` echoed; no count | none (gate decision already allowed; success-path handler 404 writes no audit) |
| Malformed `productOrderId` (decomposition path / `serviceOrder?productOrderId`) or schema violation (paging/state/fields/item filter) | 400 | `{"code":"400","reason":"InvalidInput", …}` existing messages naming the field | `X-Correlation-Id` echoed; no count | none (validation runs before any policy call) |
| Missing/invalid token | 401 | existing `MissingToken`/`InvalidToken`/… body | `X-Correlation-Id` echoed | none (authentication precedes the handler) |
| Deny-path audit write failure — inside `authorize()` or inside `policy.record_denial` (TM-02) | contained 500 | generic `{"code":"500","reason":"InternalServerError","message":"Internal service error","status":"500"}` | `X-Correlation-Id` echoed; no count | audit row lost; the request stays denied and no order data is returned (TM-05, unchanged) |
| Order-store DSQL failure: load/projection read transaction, OCC retries exhausted, connection loss | 503 | `{"code":"503","reason":"ServiceUnavailable","status":"503"}` (existing `map_exception`; **not** `PolicyServiceUnavailable`) | `X-Correlation-Id` echoed; no count | none beyond the existing mapping |

- **No order data in any refusal body:** the body is built only by `tmf_error_response` from `TmfError` (`code`, `reason`, `message` optional, `status`, `referenceError` optional, `@type` optional) — never order fields, items, relationships, cancellation data, `relatedParty`, customer keys, external ids, order ids (for 403/503; a 404 body carries no id), or exception text. A refused collection/filter read carries no `X-Total-Count`/`X-Result-Count` headers (the exception path builds no page headers).
- **Refusal integrity is asserted** for every read operation on 403 and 503: JSON keys ⊆ `{code, reason, message, status, referenceError, @type}`, none of the fixture order's `id`/external id/customer keys/items appear in the body, count headers absent, correlation id echoed, and the matching audit row exists.
- **Error mapping in handlers (pinned, TM-02):** two distinct 503 reasons are never mixed. **Decision-context failures** — the VP call in `authorize()`, the identity-directory read inside `authorize()` (wrapped into the existing `vp_failed` fail-closed path: audit `request.unavailable` attempted, then `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")`), and the handler-side `order_scope.customer_scope_for_reads` (wrapped in `order_scope` to `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")`, no audit write) — answer `503` `PolicyServiceUnavailable`. **Order-store DSQL failures** (the read transaction loading the order/projection rows, projection writes, OCC exhaustion, connection loss) propagate to `tmf_handler` and map through the existing `galaxy_common.tmf.map_exception` to `503` `ServiceUnavailable` (`OccExhaustedError` / `psycopg.OperationalError`); unique violation → 409 `AlreadyProcessed`; Pydantic → 400. **Audit-write failures** on the deny path (`authorize()`'s or `policy.record_denial`'s `identity_audit_entry` insert) are wrapped as `RuntimeError` → contained generic 500 while the request stays denied (TM-05; the refusal response is not returned, and no detail or order data leaks). Handler code raises `TmfApiError` with `TmfErrorKind.AUTHORIZATION` (via `authorize()` or the filter refusal after `policy.record_denial`) or lets those helpers raise the mapped errors; `tmf_handler` maps `TmfApiError` to the status/body above. No new TMF `Error` reason is introduced for reads (403 stays `Forbidden`; 503 stays `PolicyServiceUnavailable` for the decision context and `ServiceUnavailable` for the order store).

### Test design hooks

**Traceability approach.** The test engineer maps every `#### Scenario` in `specs/product-ordering/spec.md`, `specs/service-ordering/spec.md` and `specs/identity-access/spec.md` to at least one test node id in `openspec/changes/scope-order-reads-to-assigned-customers/factory/test-report.md` (one row per scenario, requirement name + scenario name → module::test, 0 unmapped, 0 failing). The mapping uses the scenario names verbatim; contract/security suites carry a docstring naming the requirement/scenario they pin (the existing contract-test convention).

**Suite layout.**

- `packages/py-common/tests/test_order_scope.py` (new): `is_customer_scoped` truth table (PM, PGM, PM+orderOperations, admin, internalReadOnly, integrationEngineer, catalogManager — none scoped, client); `customer_scope_for_reads` returns `None` for unrestricted/clients and the `customer_scope` list for scoped callers (seeded `identity_customer_assignment` / `identity_program_assignment` rows in the `FakeProvider`; PGM union; empty scope `[]`; unassignment next call); **`customer_scope_for_reads` failure (TM-02):** a provider whose directory read raises (`psycopg.OperationalError`, `OccExhaustedError`, `RuntimeError`) → `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")`, never any customer list; `order_read_item_authorize` context shape (`targetCustomers` sorted set; empty set; no `targetCustomer` key; no `targetCustomers` key when fallback path with per-key loop); fallback path test (force `_CONTAINS_ANY = False` via monkeypatch, assert first-ALLOW short-circuit, all-deny raises 403, first-key 503 propagates, **empty target set makes one `authorize` call with no `targetCustomer` key and no `target_customers` key** — the `context has targetCustomer` guard denies a scoped caller (403, audited denied) and allows an unrestricted/Client caller; no `""` sentinel is used — TM-04).
- `packages/py-common/tests/test_policy.py` (extend): `target_customers=["b","a","a"]` → `context["targetCustomers"] == {"set":[{"string":"a"},{"string":"b"}]}`; `target_customers=[]` → `{"set": []}`; default (`None`) omits the key and every existing context-equality test stays green; existing `target_customer` plus `target_customers` combination; client principal context gains `targetCustomers` but no assignments; **TM-03:** `extra_context={"purpose": "demo"}` still merges, while `extra_context` carrying any reserved key (`assignedCustomers`, `supervisedPMs`, `targetCustomer`, `targetCustomers`) raises `ValueError` before the VP client is called (assert `vp.calls == []` and no audit row), and the dedicated `target_customers`/`target_customer` values are applied after the extra-context merge (dedicated value wins — asserted on the recorded context); **TM-02:** `authorize()` with a provider whose directory read raises → `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")`, one `request.unavailable` audit row when the audit write succeeds, and the contained 500 (audit-write `RuntimeError`) when the directory failure also breaks the audit write; `policy.record_denial` audit-write failure (failing provider / failing audit insert) raises `RuntimeError` (→ contained 500) and never returns allow/success. Existing `test_directory.py` unchanged.
- `services/product-ordering/tests/` (extend/add): new `test_order_read_scoping.py` (gate/item flows through the real router with a policy stand-in that evaluates the order-read permits — roles/restrictions/`targetCustomers` intersection/Client — and `vp.calls` for counts; out-of-scope 403, no-customer 403, unknown 404, malformed id 404 with **0** VP calls, empty scope 200/0/0, PGM union, mixed-role unrestricted, machine client, admin/orderOperations/internalReadOnly/catalogManager all-orders unrestricted behavior on fixture data, state filter totals, relationships/cancellation flows, `item_business` GET vs PATCH, 503 on gate and on item decision with no order load SQL after the gate outage; **TM-02:** provider failing the `identity_customer_assignment` read inside the gate `authorize()` → 503 `PolicyServiceUnavailable` plus `request.unavailable` audit row; provider failing only the handler-side `customer_scope_for_reads` lookup (monkeypatch `galaxy_common.order_scope.customer_scope` to raise, or provider fail-on-call) → 503 `PolicyServiceUnavailable`, no audit row, no order data, correlation id logged; order-store DSQL failure (`psycopg.OperationalError` / `_fail_on` on the load SQL) → 503 `ServiceUnavailable`); new `test_order_customer_projection.py` (accept writes own rows sync and async via the shared `_accept_core`; revision with own refs owns rows; revision without own refs copies supplemented rows `inherited=true` and inherits the supplemented order's future change; order with no refs writes zero rows; transactional revision of a no-customer order writes zero rows; PATCH `relatedParty` replaces rows, clears rows, reverts an inheriting revision to the supplemented order's rows, recopies inheriting revisions (including a two-hop chain), leaves revisions with own refs untouched, leaves projection untouched on a non-relatedParty PATCH; **TM-01 cases:** (a) no-customer parent `po-n` + zero-row transactional revision `po-rn` (no own `relatedParty`): `PATCH po-n relatedParty=customer-b` → `po-rn` receives inherited `[customer-b]` rows, is readable by `pm-b` (200) and counted in `pm-b`'s collection while absent/403 for `pm-a`; (b) a **five-hop** revision chain `po-n ← r1 ← r2 ← r3 ← r4 ← r5` (all no own refs, zero rows): `PATCH po-n` to `customer-b` → all five receive `[customer-b]` inherited rows (no depth cap, visited set) and are readable/counted; (c) clearing the parent's customer refs (`PATCH relatedParty=[]`/non-customer) clears every inheriting descendant to zero rows (including formerly zero-row ones) and hides them from scoped callers; (d) a revision with own refs in the chain is untouched and stops propagation (its inheriting descendants are not recopied from above); (e) a seeded cycle in `product_order_revision` (if the fakedb permits) terminates via the visited set with deterministic writes; projection writes roll back with the transaction; `ON CONFLICT`/OCC retry not exercised beyond the shared transaction helper); extend `test_orders.py`/`test_order_hierarchy_retrieval.py` read tests (currently `as_caller(PM)` — switch those retrieval tests to `ORDER_OPERATIONS`, which is the unrestricted caller they intend to exercise, and keep scoped behavior in the new module), and add SQL goldens in `test_product_ordering_repository.py` for `list_orders` scoped/unscoped, `load_order_payload`, `list_revision_ids` and the projection helpers.
- `services/service-ordering/tests/` (extend/add): new `test_order_read_scoping.py` (gate/item flows with the evaluating policy stand-in; service order scope from `product_order_customer` rows of `service_order.product_order_id`, seeded directly; own `relatedParty` snapshot ignored; scoped `productOrderId` filter unknown/out-of-scope → 403 with no orders/count and audit row; in-scope filter → page; unrestricted unknown filter → empty 200; empty scope 200/0/0 without filter and 403 with filter; single/cancellation/decomposition scope; 503 gate/item with load assertions; VP call counts 1/2 and 0 for malformed id; **TM-02:** filter refusal with the audit insert failing (`_fail_on = "INSERT INTO identity_audit_entry"` / failing provider) → contained generic 500, no orders, no count, no order data (the refusal stays denied); handler-side scope lookup failure → 503 `PolicyServiceUnavailable`, no audit row; order-store DSQL failure → 503 `ServiceUnavailable`); update the read tests in `test_orders.py` that run `as_caller(PM)` to `ORDER_OPERATIONS`; rewrite `test_router.py::test_reads_require_no_cedar_call` (asserts `vp.calls == []` and 200 on deny today) to assert the gate decision is made and deny → 403; add repository goldens for the scoped `list_service_orders` predicate and `list_product_order_customers` (existing `test_list_service_orders_sql_goldens_are_byte_identical` calls keep working via the new `customer_scope=None` default; add scoped/unrestricted goldens).
- **Fake DSQL extensions (test-only, both `services/product-ordering/tests/product_ordering_fakedb.py`, its contract copy loaded by `tests/contract/product_ordering_wsgi.py`, and `services/service-ordering/tests/fakedb.py`):**
  - product-ordering fakedb: support `DELETE FROM product_order_customer WHERE product_order_id = %s` (removes matching rows); the projection inserts already match `_INSERT_RE` (`_JSONB_COLUMNS` unchanged). Extend `_apply_where` to split conditions on top-level `AND` only (parenthesis-depth-aware) and to recognise the scoped `EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id = product_order.id AND c.customer_key = ANY(%s))` fragment (consumes the `ANY` list param, keeps rows whose `id` has a `product_order_customer` row with `customer_key` in the list). Add test helpers `seed_customer_assignment(user_id, customer_key)`, `seed_program_assignment(pgm, pm)`, `seed_order_customer(order_id, customer_key, inherited=False)`.
  - service-ordering fakedb: same top-level split; recognise `EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id::text = service_order.product_order_id AND c.customer_key = ANY(%s))` (keeps service orders whose `product_order_id` has a matching `product_order_customer` row). `product_order_customer` is seeded via `conn.seed("product_order_customer", […])`; the generic `SELECT customer_key FROM product_order_customer WHERE product_order_id = %s` and `SELECT product_order_id FROM service_order WHERE id = %s` work through the existing reader.
  - `tests/contract/product_ordering_wsgi.py` / `tests/contract/service_ordering_wsgi.py`: extend `_ScriptedPolicyClient` with an order-read evaluator used when no scripted `decision`/`raises` is set (Client → ALLOW; admin/orderOperations/integrationEngineer/internalReadOnly or neither PM/PGM → ALLOW; PM/PGM: collection resource type → ALLOW; `ProductOrder`/`ServiceOrder`/`ServiceOrderDecomposition` → ALLOW iff `assignedCustomers` set intersects the non-empty `targetCustomers` set; otherwise `IMPLICIT_DENY`); add `set_policy(decision=..., raises=..., on_call: int | None = None)` so a test can fail only the gate call or only the item call; expose `policy_calls()` (already present) and `reset_harness()` clears calls. The existing default `ALLOW` keeps every existing contract generator test green.
- **The three named existing tests (must be updated, not deleted):** `tests/contract/test_service_ordering_contract.py::test_service_ordering__any_authenticated_caller__can_read` → assert 403 on a scripted deny and 200 on allow (scoped PM with an assigned customer seeded; rename/docstring to the new requirement scenario), `tests/security/test_product_ordering_security.py::test_d_reads_require_no_cedar_but_a_token` → same (collection + item + sub-resource), `tests/security/test_service_ordering_security.py::test_d_reads_require_no_cedar_but_a_token` → same. Zero tests remain asserting 200 on a policy deny (grep gate in review). The unit test `services/service-ordering/tests/test_router.py::test_reads_require_no_cedar_call` is the fourth auth-only pin and is rewritten (above).
- **New contract suite** `tests/contract/test_scope_order_reads_to_assigned_customers.py`: Schemathesis-conformance for the updated contracts is already in the two existing contract modules (the generated cases now accept 403/503); the new explicit tests assert per read operation: allow → 200, scripted deny → 403 (keys ⊆ TMF Error keys, no order fields), `GALAXY_POLICY_FORCE_FAIL=true` → 503 `PolicyServiceUnavailable`, item-decision outage (`on_call=2`) → 503 with no order data, malformed path 404 with zero policy calls, empty-scope `pm-empty` 200/0/0, `productOrderId` unknown/out-of-scope 403 without count headers, scoped totals/`state` totals and paging for product and service collections, HEADERS, and `X-Correlation-Id` echo.
- **New security suite** `tests/security/test_scope_order_reads_to_assigned_customers.py`: refusal integrity (above), threat-model scenarios: disclosure via totals/state filter (assert no out-of-scope order or count leaks), sub-resource bypass (relationships/cancellations/decomposition 403 with no data and no count), `productOrderId` as an oracle (unknown and out-of-scope produce the identical 403 body shape and status; no count), no-customer order visibility (PM 403, unrestricted 200), transactional-revision inheritance (PM 200 for the inheriting revision, other PM 403, counted in list; revision of no-customer order hidden; revision with own customer only for its customer), **TM-01:** zero-row transactional revision of a no-customer order becomes readable/counted for the new customer's PM (and 403/absent for the other PM) after `PATCH relatedParty` gives the parent a customer, and a five-hop revision chain under a patched root is readable/counted in full; mixed-role precedence (PM+orderOperations unrestricted), unassignment/role change timing (fresh caller/next request; role change with fresh token), policy outage fail closed (gate and item), **TM-02:** refusal-status matrix (VP outage → 503 `PolicyServiceUnavailable` + `request.unavailable` audit; directory read failure inside authorize → 503 `PolicyServiceUnavailable` when the audit write succeeds and contained 500 when both fail; handler-side scope lookup failure → 503 `PolicyServiceUnavailable` with no audit row; filter-refusal audit write failure → contained 500; order-store DSQL failure → 503 `ServiceUnavailable`), audit rows for deny/503 (query the fakedb `identity_audit_entry` rows: action/outcome/target/correlation id; success reads write none), `GET /auditRecord` unchanged (PM 403 even when assigned, orderOperations/integrationEngineer 200, no M2M grant).
- **VP call-count and DSQL round-trip assertions:** assert via `vp.calls` / `policy_calls()`: collection read exactly 1 call (resource entityType `ProductOrderCollection`/`ServiceOrderCollection`, entityId `"collection"`, action id, no `targetCustomers` in context); single/sub-resource exactly 2 calls ([collection gate, record] with record entityType/id and `context["targetCustomers"]` as the Cedar set of effective keys — `{"set": []}` for no customer); malformed path id 0 calls; denied item aborts after 2 calls (no third); no VP call for a reserved-key `extra_context` programming error (py-common test). Assert via `dsql().executed` the query counts per the round-trip table: **collection read** — two scope resolutions, PM 2 directory queries + count + page = 4 round trips (≤ 5), supervised PGM 6 directory queries (two 3-query `customer_scope` resolutions) + count + page = 8 round trips (≤ 8); empty-scope short-circuit performs only the directory queries (PM 2 / PGM 6) with no count/page; **single/sub-resource** — PM ≤ 8 (measured single/cancellation/decomposition 5/5/4), PGM ≤ 12 (measured single/decomposition 9/8), with `SELECT customer_key FROM identity_customer_assignment …` / `identity_program_assignment` query counts matching; no `SELECT … FROM product_order` before the gate decision on a gate outage, exactly one `SELECT customer_key FROM product_order_customer …` per single read, no per-row customer lookup on collections, count and page carry the same scope parameter; the PATCH recopy reads each visited revision's payload once and no revision payload is read twice — visited set. These are the assertions in `services/service-ordering/tests/test_order_read_scoping.py::test_dsql_round_trip_budget_and_no_per_row_customer_lookup` (and the product-ordering scoping suite).
- **503 injection per handler group:** product list/item/relationships/cancellation; service list/item/cancellation/decomposition — each with `set_policy(raises=…)` at the gate (assert 503 `PolicyServiceUnavailable`, no order-load SQL) and, for the single/sub-resource groups, an item-only injection (`on_call=2`) asserting the gate allowed, the item decision failed closed, 503 `PolicyServiceUnavailable` with no data and correlated log capture (caplog) with action/target/principal and no order data. Plus the **TM-02 failure matrix** (directory failure inside authorize, handler-side scope lookup failure, record_denial audit failure, order-store DSQL failure) asserted per read group and in `packages/py-common/tests/test_policy.py`/`test_order_scope.py`.
- **TM-04 build verification (dev smoke, real Cedar):** `scripts/smoke_scope_order_reads.py` (or the dev step) asserts the real Verified Permissions store accepts `containsAny` on sets: scoped PM allowed for an assigned target set (including multi-customer order sets), denied for a disjoint set, denied for the empty target set, unrestricted/mixed-role allowed, Client allowed; if the operator is unsupported, switch `_CONTAINS_ANY = False`, apply the `.contains` fallback permit texts (with `context has targetCustomer`), re-lint the stack tests (record permit texts change), and re-run the same smoke assertions (now per-key; empty set makes one no-target call that denies through the `has` guard) — no `""` sentinel. In addition, `services/identity-access/tests/test_assignments.py` asserts `create_assignment` rejects an empty/unknown customer key (`""` not in `identity_demo_customer`) with 400 and that seeded/fixture `identity_customer_assignment.customer_key` values are non-empty (no assignment row ever carries `""`).
- **Migration tests:** `infra/lambda/product-ordering-migrations/tests/test_migrations.py` counts updated (42 files, 25 DDL, 18 waits, handler `applied: 42`), parity test green after copying the four files, plus a new unit test running `0039`/`0040` SQL text checks (no `%`, one `;`, contains `ON CONFLICT (product_order_id, customer_key) DO NOTHING`, `jsonb_array_elements`, `jsonb_typeof`); `services/product-ordering/tests/test_product_ordering_migrations.py` updates listed in Data model §1; the service-ordering migration bundle `infra/lambda/service-ordering-migrations` is unchanged (14 SQL files: the 12 `services/service-ordering/migrations/` files + 2 outbox files; `services/service-ordering/tests/test_migrations.py` unchanged).
- **Dev/cloud integration suite** `tests/integration/test_scope_order_reads_to_assigned_customers.py` (marked `cloud`, skipped unless `GALAXY_RUN_CLOUD_TESTS=1`, following `test_service_ordering_dev.py`; the delivered suite path — CR-5): real Verified Permissions against dev. **No fixed dev counts (D1/D2):** every expected total is derived at runtime from live admin reads and the decision-time DSQL state — the live product-order and service-order distributions (service orders classified by their originating product order's current customer references), the assigned-customer subset totals for the test PM(s), all-orders totals for `admin`/`orderOperations`/`internalReadOnly`/`catalogManager`/PM+orderOperations/machine client, the PGM supervised-union total, `pm-empty` 200/0/0, and the projection (own rows = customer-bearing orders; inherited rows = revisions without own refs whose ancestor has references — dev has none such). Assertions: scoped list totals and page math (limit/offset, `state` totals scoped to the same predicate); out-of-scope/no-customer single read 403 with body keys ⊆ TMF Error keys; unknown 404; transactional revision inheritance (the revision is advanced to `inProgress` before asserting the `inProgress` total from admin state); product-order `PATCH relatedParty` moves the product order and its service orders on the next read; service-order-only `PATCH relatedParty` does not; `serviceOrder?productOrderId=` unknown/out-of-scope 403 for scoped and unchanged for unrestricted; sub-resources; decomposition follows the product order customer; unassignment/role change with fresh-token checks; audit-record unchanged; `GALAXY_POLICY_FORCE_FAIL` never set in dev. **Portal check:** discovers the customer-a project's milestone-linked order ids from the project API and classifies each from live admin product reads — existing in-scope order carrying the project's customer → 200 for the assigned PM; existing out-of-scope or no-customer linked order → 403 TMF Error (asserted whenever such linked orders exist; 2026-12-30 dev has none, the separate single-read leg covers 403); unknown linked id (not present in product-ordering) → 404 (2026-12-30 dev: 26 linked ids, 12 in-scope 200, 14 unknown 404). **Dev fixture limitation recorded:** no customer-a `umbrella`/`child`-classified orders exist on dev (all 26 umbrellas are `cust-1`, zero children), so the umbrella/child spec scenario remains covered by the unit/contract/security fixtures. **Cleanup:** removes the throwaway test orders/cancellations/sub-resources via admin DSQL and the throwaway PM/PGM test users with their customer-assignment and program-assignment rows (pre-run counts restored — 2026-12-30: 5 customer assignments, 2 program assignments), re-runnable. Measured during the 2026-12-30 re-test run: 395 product / 189 service orders, 132 own / 0 inherited projection rows; the cloud-gated suite passed 12/12.
- **Smoke script `scripts/smoke_scope_order_reads.py` (Stage 11, `devops-engineer`):** mirrors `scripts/smoke_pm_assignment_and_checklists.py` (argparse, `--self-check` against an in-process fake API, live mode with tokens from programmatic sign-in / Secrets Manager at run time, exit 0/1/2, never deploys). Live acceptance (every expected count **derived at runtime from live admin reads/projection — no fixed dev counts**; the 2026-12-29 figures 384 product / 60 customer-a / 100 service / 30 customer-a / 121 own / PGM 77 were a snapshot that drifted by the 2026-12-30 smoke, see D1/D2): `galaxy-pm` product list `X-Total-Count` equals the live `customer-a` subset and every item is customer-a (paging math and `state` totals scoped to the same predicate), `GET /productOrder/{po-a}` 200, out-of-scope `po-b` 403, no-customer `po-n` 403, service-order list total equals the live `customer-a` subset; admin and orderOperations product list totals equal all orders and orderOperations service list total equals all orders; machine client (service-ordering M2M) totals equal all orders; `auditRecord` PM 403 and orderOperations 200; Portal project-linked orders spec-correct per admin-classified order (existing in-scope carrying the project's customer 200; existing out-of-scope/no-customer 403; unknown 404) with the dev fixture limitation recorded (no customer-a `umbrella`/`child` on dev — all 26 umbrellas are `cust-1`; the umbrella/child scenario remains covered by unit/contract/security fixtures); projection own rows = customer-bearing orders and inherited rows from revisions without own refs whose ancestor has references (0 on current dev; 2026-12-30 measured 132 own / 0 inherited); policy outage path not enabled in dev. The script discovers `po-a`/`po-b`/`po-n` from an admin read (by customer reference/none) so it is not brittle to ids. **Performance measurement (baseline-adjusted service latency, deploy finding D4 / board m-4883):** one warm-up request per shape, then ≥30 measured requests each for: product collection `limit=50`, product collection `limit=1000`, product single order, product item relationships, service collection `limit=50`, service single order — monotonic timing (`time.perf_counter_ns()`) around the HTTP round trip. In the **same run**, collect a baseline of unauthenticated API Gateway round trips to the **same ordering API host** (an unauthenticated `GET` on the same base path answering the TMF `401`; 1 warm-up + ≥30 samples); `baseline_p50` is that sample set's median (and `baseline_p95` is recorded). For each measured shape derive per-sample adjusted latency `adjusted = max(0, sample_ms − baseline_p50)`, compute adjusted p50/p95, and compare the **adjusted** p50/p95 against the NFR budgets (collection p50 ≤ 200 ms, p95 ≤ 600 ms at `limit=50`, p95 ≤ 1000 ms at `limit=1000`; single/sub-resource p50 ≤ 150 ms, p95 ≤ 500 ms); record raw client round-trip p50/p95 and baseline p50/p95 alongside (raw includes the operator-host API Gateway/network baseline, ~137 ms p50 measured 2026-12-30; measured handler-added p50 ≈ 108 ms collection / ≈ 46 ms single, raw p95 within every budget). Values recorded in `factory/test-report.md`/deploy evidence. The script's `--self-check` covers both an adjusted **pass** case and an adjusted **fail** case (e.g. injected latency above budget with baseline subtraction applied), plus raw/baseline reporting. (devops-engineer implements the script change under run 336d3cba; this design line defines the measurement.)
- **Commands (per package):**
  - `uv run pytest packages/py-common/tests -q`
  - `uv run pytest services/product-ordering/tests -q`
  - `uv run pytest services/service-ordering/tests -q`
  - `uv run pytest services/identity-access/tests -q` (TM-04: `create_assignment` rejects an empty/unknown customer key; seeded assignment keys non-empty)
  - `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py tests/contract/test_service_ordering_contract.py tests/contract/test_scope_order_reads_to_assigned_customers.py -q`
  - `uv run pytest tests/security/test_product_ordering_security.py tests/security/test_service_ordering_security.py tests/security/test_scope_order_reads_to_assigned_customers.py -q`
  - `cd infra/lambda/product-ordering-migrations && uv run pytest tests -q`
  - `npm test --workspace @galaxy/infra -- --runInBand test/identity-stack.test.ts test/product-ordering-stack.test.ts test/service-ordering-stack.test.ts test/identity-access-stack.test.ts`
  - `npx --yes @redocly/cli lint contracts/openapi/product-ordering.yaml contracts/openapi/service-ordering.yaml`
  - `npx openspec validate scope-order-reads-to-assigned-customers --strict`
  - `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_scope_order_reads_to_assigned_customers.py -q` (cloud)
  - `python scripts/smoke_scope_order_reads.py --self-check` (local), live run at Stage 11.

**Seed/fixture data the tests need** (unit/contract fakes): principals `galaxy-pm` (`customerProjectManager`), `pm-b` (`customerProjectManager`), `pm-ops` (`customerProjectManager` + `orderOperations`), `pgm-1` (`programManager`), `pm-empty` (`customerProjectManager`), `admin-1`, `ops-1`, `ro-1` (`internalReadOnly`), `cat-1` (`catalogManager`), `client-service-ordering-m2m`; assignments `galaxy-pm→customer-a`, `pm-b→customer-b`, `pm-1→customer-a`, `pm-2→customer-b`; supervision `pgm-1→pm-1`, `pgm-1→pm-2`; product orders `po-a` (customer-a, `inProgress`, 2 items, 2 relationships), `po-b` (customer-b), `po-n` (no `relatedParty`), `po-t` (customer-a transactional), `po-r` (revision of `po-t`, no `relatedParty` → inherited customer-a), `po-rn` (transactional revision of `po-n`, no `relatedParty` → **zero projection rows**, the TM-01 counterexample fixture), `po-r2` (revision of `po-t` with customer-b, own rows), a five-hop zero-row chain under `po-n` (`po-n ← po-h1 ← po-h2 ← po-h3 ← po-h4 ← po-h5`, each a revision with no `relatedParty`, all zero rows — TM-01 depth fixture), a chain with an own-reference revision in the middle (`po-t ← po-m1` (no own refs, inherited) `← po-m2` (own ref to customer-b) `← po-m3` (no own refs, inheriting from `po-m2`)) for the propagation-stop fixture, `po-u` (umbrella customer-a), `po-c` (child customer-a), `po-u2` (umbrella customer-b); projection rows for each in `product_order_customer` (own vs inherited; zero for `po-n`, `po-rn`, `po-h1..po-h5`). The integration/cloud suite and smoke script use live dev data but derive every expected count at runtime from live admin reads/projection — never fixed seed figures: the 2026-12-29 snapshot (384 product orders: 60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 none; 100 service orders: 30/20/10/40; 121 own rows) drifted by 2026-12-30 to 395 product orders (64 `customer-a`, 34 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 none) and 185 service orders at idle (163 no customer, 10 `customer-a`, 12 `party-acme`; 189 during the cloud-suite run with its throwaway orders), projection 132 own / 0 inherited (all 28 revisions are of no-customer orders).

### Docs, demo and accepted limitations

Tech-writer scope (Stage "docs"; no UI code change):

- **Runbook** `docs/runbooks/scope-order-reads-to-assigned-customers.md`: what changed (all product-order and service-order reads now policy-decided, fail closed, customer-scoped; audit history and writes unchanged); the customer-scoped definition and unrestricted set; the projection `product_order_customer` (owner product-ordering, service-ordering read-only join) and how to inspect it (DSQL queries for row counts, per-order rows); deploy order (Identity → ProductOrdering → ServiceOrdering) and rollback guidance (additive; never re-enable auth-only reads as "rollback"); how assignment/role changes take effect (assignment at next request; role needs a fresh token); how to re-run the idempotent backfill and the >3,000-row chunking procedure; the revision-inheritance rules (payload-based: a revision with no own customer reference inherits, zero-row revisions included; runtime PATCH recopies the full revision graph with no depth cap; the static backfill covers 4 hops, so a deeper legacy chain is fixed by the next PATCH or a re-run); troubleshooting 403 vs 404 vs 503 vs 500 (including checking `identity_audit_entry` for `request.denied`/`request.unavailable`, correlation id; `503 PolicyServiceUnavailable` = VP or identity directory, `503 ServiceUnavailable` = order-store DSQL, contained `500` = audit-write failure with the refusal standing) and the `containsAny` build-verification note/fallback (with the no-sentinel empty-set path); evidence commands (migration parity, pytest commands, contract lint, smoke script, performance measurement).
- **Demo note** `docs/demo/scope-order-reads-to-assigned-customers.md`: the proposal demo story step-by-step with **dynamic live counts** (signed in as `galaxy-pm` assigned to `customer-a`: Portal project-linked orders read spec-correct — 200 in-scope carrying the project's customer, 403 for no-customer/out-of-scope, 404 unknown; product-order list shows only the live `customer-a` subset with `X-Total-Count` equal to that subset; `GET /productOrder/{po-b}` and `/po-n` return 403 with no data; service-order list shows the live `customer-a` subset; admin / orderOperations / machine client see all orders including no-customer orders; `auditRecord` stays PM-403 / orderOperations-200; optional `PATCH relatedParty` demo that moves an order and its service orders to `customer-b` and flips the two PMs' access), noting the 2026-12-29 story figures (60 / 384 / 30 / 100) as a snapshot that drifted (2026-12-30 measured 395 product / 64 customer-a / 185 idle service / 10 customer-a / 132 own / 0 inherited) and instructing presenters to read live totals from the API rather than hard-code them; reset notes (restore the order's `relatedParty`) and the accepted limitations to call out (including the dev umbrella/child fixture limitation).
- **CHANGELOG** entry (tech-writer): product-ordering/service-ordering read authorization and customer scoping, new Cedar actions/resource types/permits, `product_order_customer` projection + migration bundle (0037–0040), OpenAPI `1.5.0`/`1.1.0` (`403`/`503` on the eight read operations), no AsyncAPI change; `packages/api-clients` regenerated in Stage 7.
- **Architecture/ADRs:** ADR-0049 and ADR-0050 already recorded; `docs/architecture/architecture-brief.md` data-model/API text may be updated to mention `product_order_customer` and the read policy decision if the tech-writer maintains that table (docs-only, no behaviour).
- **Advisory wording (SV-10 / SV-11):** the spec validator's advisory wording notes (SV-10 audit-history phrasing; SV-11 "own assignments and the supervised union") are documentation clarification only; the tech-writer applies the wording at archive without changing behaviour (the specs are synced by archive, not edited by this stage).

**Accepted limitations (recorded, no code/UI change):**

1. **`relatedParty` PATCH on a project-linked order (out of scope):** the write path is unchanged and does not reconcile the project's customer with the order's. If a project-linked umbrella/child order's customer reference is patched to another customer, the original project manager receives 403 from the Portal `HierarchyPanel`'s `GET /productOrder/{id}` while the project stays with the original customer. The Portal hierarchy precondition is documented in the runbook.
2. **No customer search filter or order search attributes / Studio Orders & Umbrella pages / order contents:** roadmap rows 30 and 31; this change adds no filter parameter, no screen, no column.
3. **No event / staleness window:** scope is applied transactionally to the projection and read at decision time; no event is published for a scope change (the existing date-only `ProductOrderAttributeValueChangeEvent` is unchanged).
4. **Backfill bounds:** single-statement DML backfill is sized for existing data (2026-12-29 baseline 121 own rows + inherited rows; 2026-12-30 measured 132 own / 0 inherited); a populated cluster above the DSQL 3,000-row transaction limit needs the documented id-range chunking; revision chains deeper than 4 hops are not covered by the static backfill (runtime accept copies the direct parent's current rows at any depth and runtime PATCH recopies the full revision graph with no depth cap, so a deeper legacy chain is corrected by the next PATCH of its parent or a backfill re-run); a missed row fails closed (hidden from scoped callers, never widened). Zero-row no-own-reference revisions inherit under the payload rule and are populated by a parent PATCH (TM-01).
5. **Service-ordering deploy order:** service-ordering's reads depend on `product_order_customer` existing (ProductOrdering deploys before ServiceOrdering, the delivered order; a deploy-order regression would surface as a 500 on dev smoke — the smoke gate catches it).
6. **Cedar `containsAny` build verification (TM-04):** verified against real Verified Permissions at deploy/dev smoke — the 2026-12-30 live smoke passed 5/5 (assigned/multi-customer set allow, disjoint deny, empty target set deny, mixed-role allow, Client allow); the fallback (`_CONTAINS_ANY = False` + `context has targetCustomer && context.assignedCustomers.contains(context.targetCustomer)` permits + per-key item loop over the distinct customer keys, with an empty target set making one no-target call that denies via the `has` guard — **no `""` sentinel**) preserves semantics and is recorded if invoked. Assignment creation validates the customer against `identity_demo_customer` and the seeded customer keys are non-empty, asserted in the identity-access tests.
7. **Policy placement:** the order-read permits live in `identity-stack.ts` (one rule for both components, validation OFF as delivered); a schema/policy mismatch is caught by `identity-stack.test.ts` and dev smoke, not deploy-time validation.
8. **No MCP/agent integration:** no order-read tools exist; agents never read these tables directly.
9. **Dev fixture limitation (D2):** the dev product-ordering seed has no customer-a `umbrella`/`child`-classified orders (all 26 umbrellas are `cust-1`, zero children), and the customer-a project's milestone-linked orders include no-customer/deleted ids. Product behavior is asserted per linked order from admin reads (in-scope carrying the project's customer 200; existing out-of-scope/no-customer 403; unknown 404); the umbrella/child/revision rule itself remains covered by the unit/contract/security fixtures and is not re-seeded on dev (no destructive reseed approved).

