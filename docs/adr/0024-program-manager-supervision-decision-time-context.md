# ADR-0024: Program-manager supervision scope resolved at decision time into the existing Cedar actions

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-pm-assignment-and-checklists, HLD stage)
- **Change:** add-pm-assignment-and-checklists
- **Applies to:** the `program-manager` role and every customer-scoped component
  that later wants to reuse supervision scoping (project-management now; the
  portal and future components benefit automatically)

## Context

The delivered `identity-access` capability scopes customer data with a
decision-time pattern: `identity_customer_assignment` rows in DSQL are the
single source of truth, and the shared `galaxy_common.policy.authorize` helper
reads the caller's assignments on every request and passes them as
`assignedCustomers` in the Cedar context (identity-access design Decision 4;
ADR-0011 fixes the join key as the system-of-record customer `external_id`).
Revocations take effect on the very next decision; no entity sync, no staleness
window, no redeployment. Roles ride the access token as Cognito group
membership (`cognito:groups`), and the TMF672-shaped admin API keeps the DSQL
role records and the directory groups in sync.

`add-pm-assignment-and-checklists` introduces a **program manager**: a role
that oversees a set of project managers and may read, assign and transfer the
projects of the PMs it oversees (spec: identity-access delta, "Program managers
oversee the projects of assigned project managers"). Supervision assignments are
admin-managed and "take effect for subsequent policy decisions without
redeployment". The question is how the oversight set reaches authorization
decisions.

Constraints:

- The delivered project-management Cedar permits
  (`readProjectData` / `manageProjectData` on `ProjectCollection` /
  `ProjectRecord`, keyed on `context.assignedCustomers.contains(context.targetCustomer)`)
  must keep working **unchanged in behavior** for PMs and order operations — the
  change's deltas are strictly additive.
- Enforcement must stay in the policy service and fail closed (AGENTS.md §8.6,
  identity-access "Authorization decisions are made by the policy service and
  fail closed").
- A program manager has **no customer assignments of its own**; its access is
  derived entirely from the PMs it oversees and their customer assignments.

## Decision

1. **New Cognito group `programManager`** (and `internalReadOnly`), seeded
   idempotently and manageable through the delivered TMF672 role API (role ↔
   group 1:1, as delivered). No new token-claim machinery.

2. **New assignment table `identity_program_assignment`**, owned by
   `identity-access` (same namespace and decision-time-read pattern as
   `identity_customer_assignment`): one row per (program manager, project
   manager) pair, unique per pair, managed only by admins through a new
   TMF630-conformant, idempotent `programAssignment` resource (list/create/
   delete), audited like the delivered assignment resources.

3. **The shared policy helper resolves supervision at decision time.** When —
   and only when — the caller's verified roles contain `programManager`,
   `galaxy_common.policy` additionally reads:
   - `identity_program_assignment` → the caller's `supervisedPMs` (user ids),
     added as a new Cedar context key;
   - those PMs' `identity_customer_assignment` rows → the **union with** the
     caller's own `assignedCustomers`, so a program manager's per-customer
     scoping is exactly the set of customers its supervised PMs cover.
   The helper change is backward compatible: callers without the role get the
   identical context as today, so every already-delivered component is
   unaffected. Unassignment revokes oversight on the very next decision — the
   delivered revocation semantics carry over.

4. **Cedar permits are extended additively, not replaced.** The delivered
   `readProjectData` / `manageProjectData` permits gain `programManager` in
   their role lists; the `assignedCustomers.contains(targetCustomer)` condition
   stays. A **new action `manageProjectAssignment`** on `ProjectRecord` covers
   the new ownership-sensitive commands (claim, assign, transfer, task
   recall/bypass/transfer/reassign, checklist-item completion, readiness,
   closure) and is permitted for:
   - a PM whose `assignedCustomers` cover the project's customer **and**
     `context.targetOwner == principal.sub` (the project's owner);
   - a program manager whose `supervisedPMs` contain `context.targetOwner`;
   - admins via the delivered `adminFullAccess` blanket permit.
   Claiming an unassigned project is permitted for any active project manager
   (the queue read decision plus the conditional-update invariant in
   `project-management` enforce the "unassigned" precondition; see the change's
   design decisions D1/D2).
   Handlers resolve `targetCustomer`/`targetOwner` from the loaded row and make
   the per-item decision, exactly as the delivered per-item pattern does.

5. **The unassigned queue gets its own resource type** (`UnassignedQueue`) with
   a permit for `customerProjectManager`, `programManager` and `admin` only —
   the queue is the shared claim pool and is deliberately not customer-scoped,
   and the spec requires refusal (403) for every other role, including the new
   internal-read-only role.

6. **The `internalReadOnly` role is read-only by absence of permits.** A new
   permit allows `internalReadOnly` the delivered read actions
   (`readProjectData` and the read actions of the same family) for **any**
   customer — no `assignedCustomers` condition, since the role has no
   assignments of its own. No mutation permit (`manageProjectData`,
   `manageProjectAssignment`, future command actions) lists the role, so every
   mutating command falls through the fail-closed default-deny to 403 with no
   special-case code in any handler. This gives the spec's "read access never
   implies write access" as a property of the policy set, testable against
   real Cedar, and unassignment/deactivation revokes both read and write on
   the next decision like everything else.

## Consequences

- Supervision changes (assign/unassign a PM to a program manager) take effect
  on the next policy decision with no redeployment and no entity sync — the
  spec requirement and the delivered revocation semantics in one mechanism.
- Program managers inherit the delivered customer-scoped project access
  automatically through the `assignedCustomers` union; no per-component rework
  is needed for them to read supervised PMs' projects.
- The ownership-sensitive commands are enforced in Cedar (not in handler
  `if`s), so "the previous owner loses modify rights immediately" and "transfer
  by a non-owner is refused" are policy decisions, testable against real Cedar
  (the m-0015 build-verification lesson) and audit-logged by the delivered deny
  path.
- Cost: the helper does one extra DSQL read per request **only** for callers
  holding `programManager`; the `py-common` change must stay backward
  compatible for every already-delivered component (its tests guard that).
- Admin-only maintenance of supervision assignments keeps the blast radius of a
  bad assignment small and auditable.

## Alternatives considered

- **Dedicated Cedar actions per new operation** (`assignProject`,
  `transferProject`, `completeChecklistItem`, …): finer-grained, but
  multiplies schema and policy surface for operations that share one
  authorization shape (owner-or-supervisor-or-admin). Rejected for showcase
  scale; the single `manageProjectAssignment` action can be split later without
  a contract change.
- **Verified Permissions entity policies** (PM→program-manager edges as Cedar
  entities, synced on assignment change): the natural VP idiom, but it
  reintroduces entity sync and a staleness window — exactly what the delivered
  decision-time pattern (and ADR-0011) replaced — and would need a sync
  mechanism for every assignment mutation. Rejected.
- **Handler-side ownership checks after the Cedar customer-scope decision:**
  works, but moves authorization out of the policy service, splitting the
  enforcement story across two places and weakening the fail-closed/audit
  guarantees for the new commands. Rejected.
- **Giving program managers their own customer assignments** (admin assigns
  customers to the PGM directly): duplicates the supervision resource, can
  drift from it, and does not express "oversees these PMs". Rejected.