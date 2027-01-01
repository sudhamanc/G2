# ADR-0051: Group administration and program-manager supervision are two orthogonal, decision-time authorities (one oversight model)

- **Status:** Accepted
- **Date:** 2026-12-30
- **Deciders:** solution-architect (factory: add-user-groups, HLD stage)
- **Change:** add-user-groups
- **Applies to:** `identity-access` (Cedar policy store, DSQL directory, handlers),
  `packages/py-common` (`galaxy_common.directory`, `galaxy_common.policy`), every
  customer-scoped component, `infra/lambda/portal-events-authorizer`,
  `apps/studio`. Additive.

## Context

The owner asked (2026-12-29) for user groups that drive project-manager
assignment: a group has a name, members, one or more **group admins** and covered
customers; a group admin adds and removes members of the groups they administer;
the platform admin configures everything else; group membership expands a
member's customer coverage everywhere access depends on assigned customers.

The delivered platform already has one oversight mechanism, **Program Manager
supervision** (ADR-0024): a `programManager` role holding
`identity_program_assignment` rows (program manager → project manager) that are
resolved at decision time into the Cedar context (`supervisedPMs` and the
supervised union of `assignedCustomers`), letting a program manager read, assign
and transfer the projects of the project managers it oversees. Roles ride the
Cognito `cognito:groups` claim (a 60-minute access token), while customer
coverage and supervision are DSQL rows read on every decision, so a revocation
takes effect on the next request.

The roadmap row 32 requires the design to decide how group admins relate to
Program Manager supervision **so there is one oversight model**, while row 33
(`assign-projects-through-user-groups`) is the change that will let groups and
their admins assign projects.

Constraints that shape the decision:

- Enforcement stays in the verified-permissions policy service and fails closed
  (AGENTS.md §8.6); no handler-side `if` replaces a Cedar permit.
- "Takes effect on the next request without redeployment" rules out token-claim
  authority (Cognito group membership is a claim with a token lifetime) and any
  entity sync (ADR-0024 rejected Verified Permissions entity policies for the
  same reason).
- The change's spec limits group admins to reading the groups they administer,
  searching the user directory, and adding/removing members of their own groups;
  it grants no project read or assignment right and forbids changing a group's
  name, admins or covered customers.
- Delivered permits (`readProjectData`, `manageProjectData`,
  `manageProjectAssignment`, the order-read permits) must keep their behaviour;
  this change is additive.
- Group administration must not become a second way for one person to act on
  another person's work.

## Decision

1. **Two independent authorities, both admin-configured DSQL data, both resolved
   at decision time into the Cedar request context — and nothing else.**
   - **Administration authority — group admin.** A row in
     `identity_user_group_admin(group_id, user_id)` designates a user as an admin
     of one group. It is **not** a role, not a Cognito group and carries no
     token claim. `galaxy_common.policy.authorize` resolves the caller's
     administered group ids into the reserved context key
     `context.administeredGroups` only when the call site opts in, and a new
     action `manageGroupMembership` is permitted when
     `context.administeredGroups` contains `context.targetGroup`. New read
     permits (`readUserGroup`, `searchDirectoryUsers`) use the same resolved
     set; the authority probe (`readUserGroupAuthority`) returns booleans only.
     This authority can read its own groups and change their membership —
     nothing else.
   - **Oversight authority — program manager supervision.** Unchanged from
     ADR-0024: `identity_program_assignment` rows resolved at decision time into
     `context.supervisedPMs` and the supervised union of
     `context.assignedCustomers`; the existing project permits
     (`readProjectData`, `manageProjectData`, `manageProjectAssignment`) keep
     their conditions. A program manager oversees **project managers** and acts
     on **their projects**.

   These are the two authorities of the model. Neither implies the other: a
   group admin is not a program manager of the group's members, and a program
   manager is not an admin of any group. A user may hold both; the abilities
   are additive and each is resolved from its own table.

2. **Customer coverage is one mechanism, not an authority.** Membership
   (`identity_user_group_member`) crossed with the group's covered customers
   (`identity_user_group_customer`) extends the **member's** customer coverage.
   `galaxy_common.directory` resolves effective coverage as direct assignments ∪
   group-covered customers and `customer_scope` feeds that set into the same
   `context.assignedCustomers` key every customer-scoped permit already checks
   (adding the supervised union over the PMs' effective coverage for a
   `programManager`). Coverage decides **which customers' data** a caller may
   see or target; it never grants group administration and never grants project
   oversight. Being a group admin does not make a user a member and gives no
   coverage.

3. **Group administration is administration, not oversight.** A group admin's
   authority is bounded by the administered group and by the action list
   (membership add/remove, own-group read, directory search). It cannot read
   projects, assign or transfer projects, change a group's admins, name or
   covered customers, or read other users' roles and direct customer
   assignments (those remain admin-only on the delivered
   `manageIdentity`-gated resources). Project oversight stays exactly where
   ADR-0024 put it.

4. **All other group configuration is platform-admin only.** Creating, renaming
   and deleting groups and changing admins, members or covered customers through
   the group resource, plus role and direct-customer assignment in Studio, run
   through the delivered admin blanket (`adminFullAccess`) and the
   `manageUserGroup` / `manageIdentity` actions. Admin authority is not
   narrowed.

5. **Row 33 builds on this split without changing it.** Assigning projects to
   groups or to group admins will use the existing project-assignment permits
   (owner/supervisor/admin, ADR-0024) and resolve "group → eligible members"
   from these same tables; it will not introduce a third oversight layer or
   amend the group-admin action set unless a later OpenSpec change decides so.

## Consequences

- **Positive:** one decision-time mechanism for both authorities and one
  resolution for coverage — no entity sync, no staleness window, no new Cognito
  group or role, and revocation of either authority takes effect on the very
  next decision.
- **Positive:** the blast radius of a bad group-admin designation is small: the
  holder can only add/remove members of the groups an admin assigned them to and
  whose covered customers an admin set; every change is audited.
- **Positive:** the delivered program-manager permits, project permits and
  order-read permits are untouched; a program manager automatically sees a
  supervised PM's group-covered customers through the shared union (the spec
  scenario "Group coverage extends a program manager's supervised union").
- **Positive:** the authority is opt-in in the policy helper (`administeredGroups`
  is resolved only for the identity-access group call sites), so every other
  component and every delivered handler keeps a byte-identical Cedar context and
  zero extra queries.
- **Negative (accepted):** group admin is a data designation, not a role, so it
  is invisible in the access token and the Studio screen must ask the server for
  the caller's authority (a booleans-only authority probe) — the UI cannot gate
  by `cognito:groups` alone.
- **Negative (accepted):** a group admin can add any existing active user,
  including themselves, as a member of a group they administer, which gives that
  user coverage of the customers the platform admin put in the group. This is
  inherent in the owner's model (the group admin manages membership; the admin
  controls covered customers) and is recorded for the security reviewer;
  mitigation is the audit trail and the admin's ability to remove the member or
  the customer at any time.
- **Negative (accepted):** two DSQL tables carry administrative authority
  (`identity_user_group_admin` and `identity_program_assignment`) instead of
  one; they answer different questions (who manages a group's roster vs who
  oversees a project manager's work) and merging them would conflate the two
  authorities the owner asked to keep clear.

## Alternatives rejected

- **Give group admins the `programManager` role, or define a new oversight
  relation from group admin to members' projects:** would let group admins read,
  assign and transfer members' projects — a right the owner did not ask for,
  contradicts the spec ("group administration grants no project read or
  assignment rights on its own") and duplicates ADR-0024's supervision edge with
  a second path to the same permits. Rejected; row 33 owns group-based project
  assignment.
- **A global `groupAdmin` Cognito group / role:** cannot express "admin of group
  X only" (a token claim is per user, not per group) and a dynamic Cognito group
  per application group would copy the role-rename complexity and give a token
  lifetime (60 minutes) to a revocation that the spec requires on the next
  request. Rejected.
- **Handler-side group-admin checks instead of Cedar:** moves authorization out
  of the policy service, splits the fail-closed/audit story across code paths
  and cannot be tested against real Cedar (same rejection as ADR-0024's
  handler-side ownership checks). Rejected.
- **Verified Permissions entity policies for group-admin edges:** reintroduces
  entity sync and a staleness window; rejected by ADR-0024 for supervision and
  here for the same reason.
- **Reuse `manageIdentity` for group-admin membership changes:** `manageIdentity`
  is the admin-only action behind every delivered admin resource; granting it
  to a non-admin would open roles, direct assignments, program assignments and
  user deactivation. Rejected; membership gets its own action conditioned on
  the administered group.
- **Materialize group coverage into a stored projection:** violates "takes
  effect on the next request" and adds an invalidation surface (see ADR-0050's
  and the design's coverage decision). Rejected.
- **Let group admins change the covered customers or admins of their group:**
  contradicts the owner's decision and would let a group admin widen the
  customer set of a group and thereby cover any customer. Rejected.
