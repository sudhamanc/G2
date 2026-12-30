# ADR-0050: Order reads use dedicated Cedar actions `readProductOrderData` / `readServiceOrderData` with role-keyed permits in the identity policy store

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** solution-architect (factory: scope-order-reads-to-assigned-customers, HLD stage)
- **Change:** scope-order-reads-to-assigned-customers
- **Applies to:** `identity-access` / the Cedar policy store (`infra/lib/identity-stack.ts`), `product-ordering`, `service-ordering`, `packages/py-common`

## Context

Product-order and service-order reads are authentication-only today (no Cedar call). The change requires every read of either component to be authorized by the policy service, fail closed (403 on deny, 503 when the policy service is unavailable), and scoped for customer-scoped callers (`customerProjectManager` or `programManager` without `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`), while keeping audit-history reads on their existing authorization (`viewProductOrderData` on `ProductOrderAudit`, granted to `orderOperations`/`integrationEngineer`, no PM).

The delivered pattern (project-management reads; ADR-0024; `py-common/policy.py`): one shared `authorize()` call per decision against Verified Permissions with the caller's decision-time `assignedCustomers` from `galaxy_common.directory.customer_scope` (own assignments plus, for `programManager`, the supervised PMs' union), an inline User principal carrying `roles` and `sub`, permits that check `context.assignedCustomers.contains(context.targetCustomer)` for record decisions, and a role-keyed or client-pinned permit per resource type. The policy store and schema live in `infra/lib/identity-stack.ts` (`buildCedarSchema()`; `cedarPolicies`), where identity-owned role permits (`adminFullAccess`, `productOrderAuditReadAccess`, `setProductOrderCommitmentDateAccess`) already live; each component stack adds its own client-pinned policies.

Constraints:

- No new role, no new endpoint, no new field, no new event; no change to the audit-history authorization; unrestricted callers (admin, orderOperations, integrationEngineer, internalReadOnly, users holding none of the scoped roles, client-credentials callers) keep full read access including orders with no customer; a customer-scoped caller reads only orders whose customer references include an assigned customer; orders with no customer are not readable by a scoped caller.
- An order may carry several customer references, so an item decision must test overlap of the order's references with the caller's assigned customers in the policy decision, not by picking one reference in the handler.
- `product-ordering` and `service-ordering` must be governed by the identical rule (one definition in `identity-access`, referenced by both) with no drift between their stacks.
- Verified Permissions policy-store validation mode is OFF (reference-only schema, the delivered posture); a policy mistake is caught by stack tests and deploy smoke, not by schema validation. The store is provisioned by Identity, which deploys before the component stacks; client-id-pinned policies cannot live there (CFN cycle rule, m-1143).

## Decision

1. **Two new Cedar actions, not a reuse of `viewProductOrderData`:** `readProductOrderData` and `readServiceOrderData`. `viewProductOrderData` keeps gating only `GET /auditRecord` on resource type `ProductOrderAudit`; reusing it would couple audit-history permission to order-read permission and its existing permit has no resource-type condition.

2. **New resource types in `buildCedarSchema()` (`infra/lib/identity-stack.ts`):** `ProductOrderCollection` and `ServiceOrderCollection` for the collection gate/collection reads; `ServiceOrderDecomposition` for the decomposition-status read (keyed by product order id). Existing record types are reused: `ProductOrder` (single order, item-relationship reads, cancellation reads — `resource_id` is the parent product order id) and `ServiceOrder` (single service order, cancellation reads, `resource_id` is the service order id). Actions:
   - `readProductOrderData`: principalTypes `['User', 'Client']`, resourceTypes `['ProductOrderCollection', 'ProductOrder']`;
   - `readServiceOrderData`: principalTypes `['User', 'Client']`, resourceTypes `['ServiceOrderCollection', 'ServiceOrder', 'ServiceOrderDecomposition']`.

3. **Five additive policies in `identity-stack.ts` (`cedarPolicies`, `name/`-prefixed VP names):**
   - `orderReadUnrestricted` — User; both actions, any resource; when `principal.roles.contains("admin") || orderOperations || integrationEngineer || internalReadOnly || (!customerProjectManager && !programManager)`. Covers unrestricted roles, users holding none of the scoped roles, and a holder of a scoped role plus an unrestricted role (the mixed-role precedence). Admin also rides `adminFullAccess`.
   - `orderReadScopedCollections` — User; both actions; `resource is ProductOrderCollection || resource is ServiceOrderCollection`; when `(customerProjectManager || programManager)` and none of the four unrestricted roles. Coarse collection allow; the handler's SQL row filter (shared `customer_scope`) narrows the rows.
   - `orderReadScopedProductOrderRecord` — User; `action == readProductOrderData`; `resource is ProductOrder`; scoped roles (same condition); `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`.
   - `orderReadScopedServiceOrderRecord` — User; `action == readServiceOrderData`; `resource is ServiceOrder || resource is ServiceOrderDecomposition`; scoped roles; same `targetCustomers` overlap condition.
   - `orderReadClient` — `principal is Client`; both actions, any resource. The component `GALAXY_AUTH_AUDIENCE` lists (unchanged) are the registered-system boundary; a client-credentials token for a registered consumer passes authentication and is permitted reads, matching the spec ("machine callers keep full read access").

   No other policy changes: `productOrderAuditReadAccess`, `adminFullAccess`, `manageProductOrder`, `manageServiceOrder`, `setProductOrderCommitmentDate`, the component stacks' client-pinned policies and every command permit are untouched. A customer-scoped PM gets no order-read action on any other resource type and no audit action; a denial is implicit deny → 403 fail closed.

4. **Decision context:** the handler always passes `targetCustomers` (the order's effective customer keys as a set — empty set when the order has no customer) in the item decision's context, via a py-common extension of `authorize()` (parameter or `extra_context`, detail design) so the record permit evaluates `assignedCustomers.containsAny(targetCustomers)`. Collection/gate decisions pass no target key. `targetCustomers` is only ever populated from the product-order projection, never from request input.

5. **Two decisions per single/sub-resource read, one per collection read:** parse/validate → gate decision on the collection resource type (role/client permit; fail closed before any load, so an unauthorized caller cannot probe existence and an outage returns 503) → load (404 unknown) → item decision on the record resource type with `resource_id` and `targetCustomers` (403 out of scope or no customer) → return data. Sub-resources authorize on the parent record (`ProductOrder` = parent product order id; `ServiceOrder` = service order id; `ServiceOrderDecomposition` = product order id). For `service-order` collection reads the gate decision is followed by the scoped SQL predicate; for the `productOrderId` filter a scoped caller whose named product order is unknown or out of scope gets 403 from the handler (not 404), so existence is not disclosed.

6. **Collection row filter is handler-side (as delivered for project-management):** for a customer-scoped user the handler obtains the same assigned-customer list through `galaxy_common.directory.customer_scope` (own + supervised union) and applies it as a bound `customer_key = ANY(%s)` predicate in the count and the page query; unrestricted callers get no predicate. Fail closed: an empty scope yields zero rows and zero totals (200, as the spec requires for a PM with no assignments).

7. **Build-stage Cedar verification** (the m-0015 lesson): the policy statements are verified against real Verified Permissions at dev smoke — scoped PM allow/deny, no-customer deny, mixed-role allow, client allow, forced deny 403, outage 503. `containsAny` on sets is standard Cedar; its support in the deployed Verified Permissions engine is confirmed at build. Fallback (semantically identical, no spec or approach change): py-common loops the item decision over the order's distinct customer keys with the existing `contains(context.targetCustomer)` permit, allowing on the first ALLOW and raising 403 when all deny / 503 on failure.

## Consequences

- One place (identity-stack) defines the order-read rule for both components; the customer-scoped definition cannot drift between product-ordering and service-ordering.
- Audit-history authorization is unchanged, including the PM refusal; the new actions open no audit or write path (no mutation permit lists them, and no command action is granted by these permits).
- Two Cedar calls on a single-order read keep fail-closed behavior before any data load and make out-of-scope/no-customer refusal a policy decision; cost is one extra `IsAuthorized` call per single read (per-request pricing, no standing charge) and one extra directory read per decision, within the NFR budgets.
- A caller holding only `customerProjectManager` with no assignment can still pass the collection gate and receives 200 with zero items; a caller with `catalogManager` (not a scoped role) passes the unrestricted permit and reads all orders — both are the spec's intent and are recorded for the security reviewer.
- Adding these policies changes the hard-coded policy counts in `infra/test/identity-stack.test.ts` (policies 13 → 18; role-keyed and `action ==` statement counts); the test must be updated and extended to assert the new statements, the scoped condition, and the untouched audit/command policies.
- The schema stays reference-only (validation OFF): a mismatch is caught by stack tests and dev smoke, not at deploy validation.

## Alternatives considered

- **Reuse `viewProductOrderData` for order reads:** its existing permit grants `orderOperations`/`integrationEngineer` without a resource-type condition, and the audit resource type would have to carry `targetCustomers`; adding a PM record permit with the same action risks opening `ProductOrderAudit`, and the policy would no longer say what audit means. Rejected.
- **One shared action `readOrderData` for both components:** fewer policies, but the action no longer distinguishes the two capabilities, future per-component changes would be coupled, and per-component tests cannot target an action. Two actions with shared permits keep the separation. Rejected.
- **Permits in each component stack:** matches project-management's `readProjectData` placement, but duplicates the six-role condition and the `targetCustomers` overlap in two files with real drift risk, and client-id-pinned permits cannot cover the shared role rule. Rejected.
- **Permits in `identity-access-stack.ts`:** that stack is the identity-access HTTP API today (no `CfnPolicy`); the policy store, schema and identity-owned role permits live in `identity-stack.ts`. Rejected for placement consistency.
- **Handler-side role checks without a Cedar permit for unrestricted/none-scoped users:** bypasses the policy service and breaks the "every read has a decision" rule (spec). Rejected.
- **Named-client permits per component instead of `principal is Client`:** tighter, but requires enumerating ComponentIdentities client ids in component stacks for every current and future consumer and contradicts the spec's generic machine-caller rule; the audience allowlist is the registry boundary. Rejected (can be tightened later without a contract change).
- **Handler picks one matching customer as `targetCustomer` after computing the intersection:** makes the overlap decision in code instead of Cedar. Rejected; the policy service must decide.
- **Filter reads in memory after loading all rows:** breaks `X-Total-Count` and paging. Rejected.
