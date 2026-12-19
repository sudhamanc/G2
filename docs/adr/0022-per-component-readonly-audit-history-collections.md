# ADR-0022: Per-component read-only TMF630-style audit-history collections

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-entity-audit-trail)
- **Change:** `add-entity-audit-trail` (OM-PM-95, OM-NFR-52)

## Context

The three spec deltas each require a read-only audit-history query surface per capability, following TMF630 conventions: queryable by entity, action, actor and time window (orchestration also by order id), `offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=` selection, newest first. Two behavioral requirements shape the surface:

- **History of an unknown entity is 404** — an empty collection is not an acceptable answer for a nonexistent order item, site, task or plan; the component must verify the entity exists before answering.
- **Authorization inherits the component's existing read model** — product-ordering: the same order-read authorization as order retrieval (Cedar via `galaxy_common.policy.authorize`); project-management: PM scoping (a caller sees only entities under customers assigned to them, the delivered ICA-09 pattern — `assigned_customers` narrowing plus a per-item `readProjectData` decision, ADR-0011); orchestration: the same orchestration-read authorization as plan retrieval. History endpoints add no new role.

The proposal also rules out publishing audit entries as hub events (no consumer exists) and rules out a dedicated audit UI in this change.

## Decision

**Each component exposes one flat `AuditRecord` collection resource — Galaxy-internal, TMF630-style, read-only — on its existing API**, with:

- `GET /tmf-api/<componentApi>/v5/auditRecord` with query filters `entityId`, `entityType`, `action`, `actorId`, `actorType`, `createdFrom`, `createdTo` (+ `orderId` in orchestration);
- TMF630 collection conventions: `offset`/`limit`, `X-Total-Count` / `X-Result-Count`, `fields=` selection, entries ordered by `recorded_at` descending;
- **entity-existence check before the query**: an `entityId` that does not exist in the component yields a 404 TMF `Error` (the check runs after authorization, matching the delivered validation order `fields= (400) → authorize (403/503) → load (404)`);
- **no write operations exist** — no PATCH/POST/DELETE route is registered for audit entries; a write method is refused with a TMF-shaped `Error` (405), and no update/delete code path or DDL privilege exists (ADR-0021);
- authorization identical to the component's existing entity reads: product-ordering reuses the order-read Cedar action; project-management resolves the parent entity (site/task/RAID → project → `customer_external_id`), narrows by `assigned_customers` and makes the per-item `readProjectData` decision (unassigned caller → 403, no entries disclosed); orchestration reuses the plan-read authorization;
- **no AsyncAPI channels and no hub registration**: audit entries are not events.

The same resource shape and filter vocabulary is replicated on all three components (one contract pattern, three OpenAPI files), so any trail reads the same way and the Studio cockpit's existing audit-trail requirement gets one uniform data contract.

## Consequences

- **Positive:** no new capability, no new API surface beyond three GET operations per component; authorization and scoping logic is reused, not reinvented — the security reviewer's threat model reduces to "does the read inherit the existing decision path unchanged".
- **Positive:** a flat collection keeps the contract small and lets MCP tools (project-status, orchestration/fallout agents) wrap one read-only tool per component with the caller's own token, so agent reads inherit the same authorization.
- **Negative:** per-entity nested routes (`/productOrder/{id}/auditHistory`) would be more RESTful-looking but triple the operations with identical semantics and complicate `fields=`/paging; rejected for that reason.
- **Negative:** filtering by action/actor within an entity is a predicate over the `(entity_type, entity_id, recorded_at)` index scan rather than a dedicated index. Accepted at showcase volumes (see design NFRs); an extra async index is a cheap later addition if needed.

## Alternatives considered

1. **Nested sub-resource routes per audited entity.** Rejected: N entities × identical query semantics; the flat collection with `entityId`/`entityType` filters covers every scenario with one operation per component.
2. **A shared gateway-level audit API spanning components.** Rejected: cuts across §2.1 component ownership, cannot enforce per-component authorization models in one place, and duplicates the hub-boundary decision pattern (ADR-0001).
3. **Publish audit entries as TMF688 hub events for subscribers.** Rejected for this change (proposal Out of scope): no consumer exists; the notification-service change consumes domain events, not audit entries. The transactional write path leaves the door open — an outbox-style publisher could be added later without changing the record shape.
4. **Return an empty 200 collection for unknown entities.** Rejected: the spec scenarios explicitly require 404, which also avoids leaking nothing-vs-something about entity existence to unauthorized callers only after the authorization check.