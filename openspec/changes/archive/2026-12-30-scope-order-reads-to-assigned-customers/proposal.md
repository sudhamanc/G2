# Proposal

## Why

The owner requirement of 2026-12-29 was: "PMs should be able to search for orders that are assigned to them?" — and, after being told a project manager can currently list and open every customer's orders: "Fix access and also on the umbrella orders and orders page - there should be more attributes to search by."

This change fixes the access gap only. Requirement OM-SEC-02 (`docs/requirements/order-manager-requirements.md`) states that a customer project manager sees only assigned customers' data. Measured read-only in dev on 2026-12-29, user `galaxy-pm` (role `customerProjectManager`, assigned to `customer-a` only) listed all 384 product orders (263 with no customer, 60 customer-a, 27 cust-1, 17 customer-b, 17 party-acme) and opened another customer's order by id with 200. Product-order reads are authentication-only with no policy decision, and service-order access for that user was not established. Closing this gap (roadmap row 29) precedes the order search (row 30) and order contents (row 31) work, which must not expose other customers' orders either.

## What Changes

- Customer-scoped read rule (defined in `identity-access` and referenced by `product-ordering` and `service-ordering`): a user caller is customer-scoped when holding `customerProjectManager` or `programManager` and not holding `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`; a customer-scoped caller reads only orders belonging to assigned customers (for a program manager, the union of the customers of the project managers it oversees).
- Product-order reads — collection, single order, item relationships and cancellation reads — are authorized by the policy service and, for a customer-scoped caller, return only orders whose customer references include an assigned customer. Page totals (`X-Total-Count`, `X-Result-Count`) count only visible orders. Direct reads outside scope, including orders with no customer reference, are refused with a TMF-shaped 403; unknown ids remain 404.
- Service-order reads — collection, single order, cancellation reads and decomposition-status reads — get the same scoping. A service order belongs to the customer of the product order it was decomposed from, taken from that product order's customer references at read time (not the service order's own snapshot from decomposition). A `productOrderId` filter naming an unknown or out-of-scope product order is refused with 403 for a customer-scoped caller.
- Identity-access: order reads require a policy-service decision that fails closed (403 on deny, 503 when the policy service is unavailable). Administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers keep full read access, including orders with no customer; holders of `customerProjectManager` or `programManager` remain customer-scoped unless they also hold one of those four unrestricted roles.
- Read rules are updated: the read clauses of the product-ordering and service-ordering command requirements are replaced so reads require a policy-service allow and customer scoping; the service-ordering command requirement is restated (its auth-only scenario "Any authenticated caller can read" is removed).
- Product-order audit-history reads keep their existing authorization: a customer project manager is refused with 403 for every entity, even when assigned to the order's customer.
- No new role, endpoint, field or event. No write path, state transition or UI change.

Proposals of this change (not owner decisions): orders that carry no customer reference are not shown to customer-scoped callers (direct reads refused with 403); a revision that carries no customer reference of its own (allowed today for a revision of a transactional order) belongs to the customer of the order it supplements; a service order's scope follows the current customer references of the product order it was decomposed from at read time, not the service order's own `relatedParty` snapshot.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `product-ordering`: product-order reads are scoped to customer-scoped callers' assigned customers; customer attribution (stored references, revision inheritance), item-relationship, cancellation and audit-history reads follow the rule; non-scoped readers are unchanged; the order command requirement's read clause is updated.
- `service-ordering`: service-order reads (collection, item, cancellation, decomposition status) are scoped to customer-scoped callers' assigned customers, resolved from the originating product order at read time; non-scoped readers unchanged; the auth-only command requirement is removed and restated so reads require a token and a policy allow.
- `identity-access`: policy-service decision for order reads, fail closed; the customer-scoped order read definition used by both ordering capabilities; unrestricted caller set unchanged.

## Impact

- **APIs (TMF622 product-ordering, TMF641 service-ordering):**
  - `GET /tmf-api/productOrderingManagement/v5/productOrder`, `GET /productOrder/{id}`, `GET /productOrder/{id}/productOrderItemRelationship`, `GET /cancelProductOrder/{id}`, `GET /auditRecord`.
  - `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`, `GET /serviceOrder/{id}`, `GET /cancelServiceOrder/{id}`, `GET /decomposition/{productOrderId}`.
  - No new endpoints or fields; read responses add 403 (out of scope) and 503 (policy service unavailable); collection totals reflect scoping.
  - Contracts: `contracts/openapi/product-ordering.yaml`, `contracts/openapi/service-ordering.yaml` document 403/503 on read operations; `packages/api-clients` regenerated.
- **Events:** none emitted or changed; reads emit no TMF event.
- **Data:** no table or schema change expected; scoping filters on the order's customer references (`relatedParty` entries with role `customer`). A revision without its own customer reference resolves through the order it supplements; a service order resolves through the customer references of the product order it was decomposed from at read time (the decomposition-time snapshot is not the scope source). Design decides matching and any index, respecting DSQL constraints if a migration is needed.
- **UIs:** Project Portal `HierarchyPanel` reads `GET /productOrder/{id}` for a project's umbrella and child orders whose ids come from the scoped project milestone projection. While those orders reference the project's customer (a project requires a resolvable customer and child intake requires customer intersection), the reads remain 200 for the assigned PM. Accepted limitation: the `relatedParty` PATCH write path is unchanged and out of scope, so if a project-linked order's customer reference is changed to another customer, the original project manager receives 403 from the Portal read while the project remains with the original customer. Studio order operations (admin/orderOperations) unchanged. No UI change.
- **Integrations:** service-ordering's product-order read, notifications' project-PM resolution (`GET /productOrder/{id}`), project-management's order-view reads and other machine callers keep full access with client-credentials tokens. No simulator change.
- **Agents/MCP:** no product-ordering or service-ordering MCP tools exist today (`services/project-management/mcp/tool-manifest.json` only); any future tool that calls these read endpoints with a user's token inherits the API rule. No agent change.
- **Infra:** identity-access stack adds the Cedar schema action(s) and role-keyed permit(s) for the order read decision (customer-scoped permit matching assigned customers; unrestricted roles and machine callers permitted); identity-stack Cedar actions/types if added there; product-ordering-stack and service-ordering-stack already set `GALAXY_VP_POLICY_STORE_ID` and reach the shared identity directory — verify IAM for the policy call and any directory read, and update stack tests (`infra/test/product-ordering-stack.test.ts`, `infra/test/service-ordering-stack.test.ts`, `infra/test/identity-access-stack.test.ts`, `infra/test/identity-stack.test.ts`). No new queue, resource or secret.
- **Tests:** contract and security tests for reads must be updated: `tests/contract/test_service_ordering_contract.py::test_service_ordering__any_authenticated_caller__can_read`, `tests/security/test_product_ordering_security.py::test_d_reads_require_no_cedar_but_a_token` and `tests/security/test_service_ordering_security.py::test_d_reads_require_no_cedar_but_a_token` assert 200 under a policy deny today and must expect 403 on deny and 200 on allow (scoped). Contract tests cover the 403/503 read behaviour (`tests/contract/test_product_ordering_contract.py`, `tests/contract/test_service_ordering_contract.py`); integration and security tests prove the customer scope, page totals, filters, sub-resources, umbrella/child/revision orders (including transactional revision inheritance), the product-order change of customer reference moving service-order scope, Portal read, audit, and unchanged admin/operations/internal read-only/machine access.

## Out of scope

- Roadmap row 30 `add-customer-order-search`: new order search attributes, the Studio Orders and Umbrella orders pages, and server-side search beyond the current first page.
- Roadmap row 31 `show-order-items`: order contents, child-order navigation and the umbrella order page in Studio.
- Write paths, cancellation, revisions, holds, fulfillment status reports and their authorization.
- Changing an order's customer reference through the `relatedParty` PATCH write path, and reconciling a project's customer with its linked orders. Accepted limitation: if a project-linked order's customer reference is changed to another customer, the original project manager receives 403 from the Portal read while the project stays with the original customer.
- Project-management read scoping (already delivered) and the unassigned queue.
- AI agents and MCP tools (none exist for order reads today).

## Assumptions

- Orders with no customer reference are treated as belonging to no assigned customer and are hidden from customer-scoped callers (proposal of this change; the owner did not state it). Other callers see them unchanged.
- Program managers are scoped to the union of their supervised project managers' assigned customers, matching the delivered project-data scoping (ADR-0024); the owner did not state this.
- `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`, users holding none of the scoped roles and machine callers keep their current read access, including orders with no customer. `internalReadOnly` is not named by the owner; scoping it would hide every order because it has no customer assignments.
- A user holding a scoped role (`customerProjectManager` or `programManager`) and one of the unrestricted roles (`admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`) is not scoped; a holder of `customerProjectManager` or `programManager` without any of those four roles remains customer-scoped.
- An order's customer references are its `relatedParty` entries with role `customer`, taken as stored at the time of the read. A revision that carries its own customer reference belongs to that customer; a revision that carries none (allowed today for a revision of a transactional order) belongs to the customer of the order it supplements (proposal of this change; the owner did not state it).
- A service order belongs to the customer of the product order it was decomposed from, taken from that product order's current customer references at read time; the service order's own `relatedParty` snapshot copied at decomposition does not determine scope (proposal of this change; the owner did not state it). A `relatedParty` change on the product order therefore moves the product order and its service orders together; a `relatedParty` change on the service order alone does not change its scope.
- The product-order collection has no customer filter today (only `state`); the service-order collection supports `state` and `productOrderId`. Today only the service-order `productOrderId` filter can name a customer implicitly, and for a customer-scoped caller it is refused 403 when it names an unknown or out-of-scope product order. This change adds no customer filter; if roadmap row 30 adds one, it is expected to follow the same scoping and refuse an unassigned customer with 403.
- Service-order access for `galaxy-pm` was not measured in dev; tests must prove the service-order scope.
- Order reads now require a policy-service decision; when the policy service is unavailable the read fails closed with 503, per the platform authorization rule.
- **BREAKING** for any caller authenticating as a customer project manager that relied on reading every customer's orders; this is the intended fix. No other caller changes.

## Demo story

A customer project manager assigned to customer-a signs in to the Project Portal and opens a customer-a project: its umbrella order and child orders load as before. The same PM lists product orders and sees only customer-a's 60 orders with `X-Total-Count` 60 instead of 384, and opening another customer's order by id returns 403. Order operations, an administrator and a service-account caller still see all 384 orders, including those with no customer, and the audit history stays restricted to its existing roles.
