# ADR-0036: Setting the committed date is authorized by a dedicated Cedar action

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-four-date-model, HLD stage)
- **Change:** add-four-date-model
- **Applies to:** `identity-access` (policy store), `product-ordering` (`PATCH /productOrder/{id}`)

## Context

Order operations must be able to set the ProductOrder's `expectedCompletionDate` (the firm order commitment) while the order is `acknowledged` or `inProgress`. Today `PATCH /productOrder/{id}` requires the Cedar action `manageProductOrder`. The `orderOperations` role deliberately does **not** hold `manageProductOrder` — it holds `orchestrationCommand`, `viewOrchestrationData`, `operateNotifications` and `viewProductOrderData` — so an order-operations user gets 403 (validator finding SV-2). `manageProductOrder` also authorizes order intake and all other patchable fields, and is held by the CPQ intake client and admins.

The requirements: order operations (holding `orderOperations`) and administrators can set the committed date; other authenticated callers get 403; no token gets 401; the policy service decides and fails closed (unavailable → 503); no change and no event on any refusal.

## Decision

Add a **dedicated, least-privilege Cedar action** `setProductOrderCommitmentDate` on resource `ProductOrder`:

1. **Policy:** a role-keyed permit for User principals holding `orderOperations` (admins ride the delivered `adminFullAccess` blanket); moved into the policy store's schema as a reference-only action, like the other platform actions. No other principal is granted it (implicit deny → 403).
2. **Field-scoped decision in the PATCH handler:** field presence is parsed first. If `expectedCompletionDate` is present the handler decides `setProductOrderCommitmentDate`; if any **other** patchable field is present it also decides `manageProductOrder`. A mixed patch therefore requires **both** — there is no path that lets order operations write another field. `requestedCompletionDate` remains under the delivered `manageProductOrder`.
3. **Order of checks unchanged:** `fields=` → authorization → load → state guard → payload validation → apply, so an unauthorized caller receives 403 before any 404 and learns nothing about order existence; a malformed date by an authorized caller is 400; a final-state order is 409.
4. **Fail closed:** deny → 403, policy service error/timeout → 503, no valid token → 401, each TMF-shaped, with no state change, no audit-as-change and no event; denials and 503s are audited.

## Consequences

- **Positive:** least privilege — order operations gain exactly the commitment-date authority, not broad order-write or intake authority; the decision stays on the single fail-closed policy path; the audit trail records actor, old/new date and correlation id; no change to any existing permit.
- **Negative / risk:** one more action and policy to keep consistent with the schema and the handler; a mixed patch that also touches other fields is refused for order operations (accepted — the commitment date is set through its own merge-patch); the schema entry is reference-only (validation off), the delivered posture, so a schema mistake is caught by policy/store tests rather than by validation.
- **Neutral:** additive policy data only; no IAM change, no secret, no deployment of `identity-access` code.

## Alternatives considered

- **Grant `manageProductOrder` to `orderOperations`** — rejected: over-broadens intake authority to an operations role and would let it patch every order field; violates least privilege (SV-2 recommends a dedicated action).
- **Role check in the router code** — rejected: bypasses the platform policy service and breaks the single fail-closed authorization path.
- **Add order operations to a Cognito group that already holds `manageProductOrder`** — rejected: group membership is not the authorization instrument; it would not be auditable per field and again grants more than needed.
- **Reuse `orchestrationCommand`** — rejected: it authorizes orchestration commands, not product-order writes; conflating actions hides the intent from the policy store.
