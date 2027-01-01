# ADR-0055: Project assignment to user groups — one owner at a time, group queues, group-admin assignment authority, directory display names, deletion guard

- **Status:** Accepted
- **Date:** 2027-01-01
- **Deciders:** solution-architect (factory HLD stage: `assign-projects-through-user-groups`; builds on ADR-0024, ADR-0047, ADR-0048, ADR-0051, ADR-0052)
- **Change:** `assign-projects-through-user-groups` (roadmap row 33)
- **Applies to:** `services/project-management`, `services/identity-access`,
  `packages/py-common` (`galaxy_common.directory`, `galaxy_common.policy`),
  `contracts/openapi/project-management.yaml`,
  `contracts/openapi/identity-access.yaml`,
  `contracts/asyncapi/project-management.yaml`,
  `infra/lib/project-management-stack.ts`, `infra/lib/identity-access-stack.ts`,
  `infra/lib/identity-stack.ts`, `apps/project-portal`, `packages/ui-kit`,
  `packages/api-clients`. Additive; delivered permits and commands keep their behaviour.

## Context

The project owner asked (2026-12-29) for project work to be assignable to **user
groups as well as to people**, for group admins to assign their group's queued
projects to members, for every assignment choice to come from a **searchable list
of names and groups** instead of a typed user identifier, and for owners to be
shown **by name** everywhere. `add-user-groups` (roadmap row 32, ADR-0051/0052)
delivered groups, group admins, covered customers and the shared effective
coverage; nothing yet owns a project by a group.

Delivered state that constrains the design:

- `project_customer_project.owner_user_id` is a nullable `text` column (the
  Cognito sub) and the conditional `UPDATE … WHERE` clause is the ownership
  invariant; the shared unassigned queue is the partial index
  `WHERE owner_user_id IS NULL`; `project_assignment_history` records
  `previous_owner_user_id`/`owner_user_id` (both `text NOT NULL` for the new
  owner); `project_assignment_rule` maps `customer_external_id` to
  `target_user_id text NOT NULL`; `project_task.owner` is nullable and a task on
  an unassigned project has no owner.
- Project reads carry `ownerUserId` only; tasks carry `owner` (the identifier).
  The identity directory mirror (`identity_user`, `identity_user_group`,
  `identity_user_group_member`, `identity_user_group_admin`,
  `identity_user_group_customer`, `identity_user_role`, `identity_role`,
  `identity_customer_assignment`) is the sanctioned shared read at decision time
  (`galaxy_common.directory`); project-management already uses it for the
  target-coverage guard, and the PM workspace never holds a directory read for
  other users. `identity_user` records an `email`; it records no display name.
- `CustomerProjectAssignmentChangeEvent` carries a **flat** body
  `{customerProjectId, customerExternalId?, assignment: {previousOwnerUserId,
  ownerUserId, mode, actorUserId, assignedAt}}`. The delivered portal bridge
  (`infra/lambda/portal-events-bridge`) routes project-management events from
  one hub listener (`sqs:portal-events`, `component=project-management`) to
  `/projects/{projectId}` and, for assignment and task-assignment events, to
  `/users/{owner}/followups` and `/users/{previousOwner}/followups`, **skipping
  non-string owners**; its registration covers every project-management event
  type (no type condition).
- Authorization is Verified Permissions (Cedar) decided by
  `galaxy_common.policy.authorize`, fail closed. The delivered group context
  (`administeredGroups`, `targetGroup`) is opt-in and resolved from
  `identity_user_group_admin`. Project ownership authority is the delivered
  `manageProjectAssignment` action on `ProjectRecord` (owning PM, supervising
  PGM) and `UnassignedQueue` (PM/PGM/admin); `admin` rides `adminFullAccess`.
- `infra/lib/identity-access-stack.ts` is constructed before the
  project-management stack in `infra/bin/galaxy.ts`, and `infra/bin/galaxy.ts`
  is a shared file taken in turns by running features (it is not in this change's
  declared writes). The project-management stack is the sole writer of the
  existing SSM parameter `/galaxy/<env>/project-management/api-endpoint`.
- Aurora DSQL: `jsonb` is not indexable, no `CREATE TYPE`, one DDL statement per
  transaction, `CREATE INDEX ASYNC`, parameterized SQL only, never read another
  component's tables.

## Decision

1. **One owner at a time, on the project record.** `project_customer_project`
   gains a nullable `owner_group_id uuid` beside `owner_user_id` (no
   cross-component FK, same convention as `owner_user_id`), with a `CHECK` that
   at most one of the two is set and two partial indexes: the shared unassigned
   queue on `(created_at) WHERE owner_user_id IS NULL AND owner_group_id IS
   NULL`, and the group queue / deletion-guard index on
   `(owner_group_id, created_at) WHERE owner_group_id IS NOT NULL`. The
   conditional `UPDATE` remains the invariant: a claim requires both owners
   NULL; an assign/transfer matches the previous owner **in either column** and
   an active project; assigning to a group clears `owner_user_id`, assigning to
   a person clears `owner_group_id`. A project owned by a group appears only in
   that group's queue and in no person's follow-ups or oversight view, because
   those reads key on `owner_user_id`. `project_assignment_history` gains
   `owner_group_id`/`previous_owner_group_id` and `owner_user_id` becomes
   nullable (the mode enum `claim|assign|transfer|rule` is unchanged).

2. **The assignment event carries a group as the new owner; the bridge is not
   changed.** `CustomerProjectAssignmentChangeEvent`'s assignment body gains
   `ownerGroupId` and `previousOwnerGroupId` (null when not applicable) and
   `ownerUserId`/`previousOwnerUserId` may be `null`. A group assignment sets
   `ownerUserId: null`, `ownerGroupId: <group>`; a claim from a group's queue
   sets `ownerUserId: <claimant>`, `previousOwnerGroupId: <group>`. The delivered
   bridge's owner routing skips `null` owners and its project channel is taken
   from `customerProjectId`, so it routes a group assignment to
   `/projects/{projectId}` only and a claim to `/projects/{projectId}` and
   `/users/{claimant}/followups` with **no routing change, no new event type, no
   new channel and no new listener**.

3. **Group-admin assignment is a third use of the ADR-0051 two-authority model,
   enforced in Cedar.** A group admin may assign only a project waiting in the
   queue of a group they administer, and only to a member of that same group.
   `galaxy_common.policy.authorize` gains opt-in decision-time context keys
   `memberGroups` (the caller's `identity_user_group_member` groups) and
   `targetUserGroups` (the named target user's groups), both Cedar sets present
   even when empty, beside the delivered `administeredGroups`/`targetGroup`.
   `manageProjectAssignment` gains the resource type `GroupQueue` with one new
   permit: `context.administeredGroups.contains(targetGroup)` and
   `context.targetUserGroups.contains(targetGroup)`. The handler picks the
   decision from the loaded row: a group-owned project decides on `GroupQueue`
   with `targetGroup = owner_group_id`; a person-owned project keeps the
   delivered `ProjectRecord` decision (a group admin is implicit-denied → 403);
   an unassigned project keeps the delivered `UnassignedQueue` decision. A
   **group target** is decided on a new resource type `GroupTarget` for which
   only `adminFullAccess` permits — a program manager or group admin naming a
   group is refused 403. Target **eligibility** (active, holds the project-manager
   role, covers the project's customer) stays the delivered handler-side guard
   (400 `InvalidTarget`); a target who is **not a member** of the administered
   group fails the Cedar permit (403). No handler-side membership `if` replaces a
   Cedar permit.

4. **A group's queue is a project-management summary read, like the unassigned
   queue.** `GET /tmf-api/projectManagement/v5/groupQueue` (paged collection,
   optional `groupId` filter) returns `GroupQueueEntry` summaries (project id,
   name, description, customer reference, state, readiness, owning group id and
   name, timestamps — no sites, tasks or other detail). It authorizes
   `readProjectData` on the new resource type `GroupQueue` with the caller's
   resolved group sets and `targetGroup` when a single group is named: a member
   or an admin of the group, or a platform admin, reads it; every other caller is
   403. The collection row filter is the caller's covered groups. Reading the
   queue grants **no project access**: the delivered per-project decision is
   unchanged.

5. **Eligible-target lists are computed and served by project-management, from
   the shared directory mirror.** `GET /tmf-api/projectManagement/v5/assignmentTarget`
   takes exactly one of `customerProjectId` or `projectTaskId`, optional
   `kind` (`person|group`) and `search` (1–100 characters, escaped `LIKE`,
   matching display names and group names), and returns `AssignmentTargetEntry`
   entries — `id`, `kind`, `displayName`, and for a person the names of the
   groups they belong to. The list is authorized by the **same** decision the
   corresponding assignment or transfer would take (the handler derives it from
   the loaded row): owning PM/supervising PGM/admin for a person-owned project,
   admin or the group admin of the owning group for a group-owned project, the
   delivered unassigned-queue role set for an unassigned project, and the
   delivered task-transfer decision (project owner-aware) for a task. Person
   entries are active holders of the project-manager role whose **effective**
   coverage (direct ∪ group) covers the project's customer (for a group admin,
   only members of the addressed group); task entries are active users other
   than the current owner; `kind=group` entries (every group by name) are
   returned only to a platform admin. Only eligible entries are computed, never
   filtered in the browser, and the search never discloses role assignments or
   direct customer assignments. A new read action `readAssignmentTarget` on
   `AssignmentTarget` covers the callers who are not already decided by the
   assignment permits; a directory failure is 503.

6. **Owners are shown by name from the directory mirror, resolved at read
   time.** `identity_user` gains a nullable `display_name` column (the recorded
   name; additive migration) and `galaxy_common.directory` owns one resolution:
   display name = recorded name when present, otherwise `email`, otherwise the
   user identifier (`pm-noemail` displays as its identifier — no email is
   fabricated). Owner display names are **not stored on the project**: every
   read that reports an owner resolves the display name (person) or the group
   name (group) in one batched parameterized query per page, in the same DSQL
   connection as the page; a directory read failure fails closed (503). The
   project, task, queue, oversight, follow-up and overdue resources gain an own
   display-name field (`ownerDisplayName`, or `ownerGroupName` for the owning
   group), beside the identifier; the Portal renders that field and never the
   identifier in its place. No write path records a user's name in this change
   (account lifecycle is out of scope); the column exists so the precedence
   rule is total and testable, and the seeded users keep displaying by email.

7. **A rule may target a group; only a platform admin maintains one.**
   `project_assignment_rule` gains a nullable `target_group_id uuid`,
   `target_user_id` becomes nullable, and a `CHECK` requires **exactly one** of
   the two. The rule CRUD passes `targetGroup` (and the rule's customer) as Cedar
   context for a group target; the delivered program-manager rule permit
   references `targetUserId` only, so it is guarded with `context has
   targetUserId` (behaviour for person-target rules byte-identical) and matches
   no group-target rule: a program manager's attempt is 403, an admin's rides
   `adminFullAccess`. At project creation the rule path stays **fail-safe** after
   commit: a group target whose group no longer exists, or a directory failure,
   leaves the project unassigned and emits
   `assignment_rule_skipped` with a group-specific reason; membership and
   customer coverage are **not** checked for a group target (the owner's text:
   an admin assigns any project to any user group; members are held to coverage
   when they claim or are assigned). The rule path writes mode `rule` with the
   rule's id as actor, the group as owner, and the same assignment event.

8. **A group that owns a project cannot be deleted (409), enforced by a
   forwarded-token read of project-management.** `DELETE /userGroup/{id}` in
   `identity-access` first reads
   `GET {project-management api endpoint}/customerProject?ownerGroupId=<id>`
   with the caller's forwarded bearer token, `X-Correlation-Id` and
   `traceparent` (the ADR-0035 forwarded-token pattern for a human-initiated
   cross-component read: no new M2M identity, no audience change). The endpoint
   is read from the delivered SSM parameter
   `/galaxy/<env>/project-management/api-endpoint` (the project-management stack
   is its sole writer; identity-access holds an exact-ARN `ssm:GetParameter`
   grant and caches the value per execution environment). A non-empty result
   refuses the delete with TMF 409 `GroupOwnsProjects` naming the owned projects;
   an unreachable project-management fails closed 503 and deletes nothing; an
   empty result runs the delivered delete transaction unchanged. `listCustomerProject`
   gains the additive `ownerGroupId` filter. The delete re-checks immediately
   before its own transaction; the sub-second write-skew window against a
   concurrent assignment is accepted at showcase volume and recorded for the
   threat model; recovery is the platform admin reassigning the project.

9. **A task on a group-owned project has no owner; task ownership is a person.**
   The delivered task-default already copies the project's `owner_user_id`,
   which is `NULL` for a group-owned project, so the default yields no owner with
   no code change beyond the spec restatement. A task transfer target is a
   person: a value that resolves to a user group is refused 400 `InvalidTarget`
   with a message saying a task can only be assigned to a person. A group admin
   gains no task authority (the delivered project-owner-aware decision applies,
   so a task on a group-owned project is reassignable by a platform admin only).

10. **Guarding delivered permits that read an optional context key.** The
    handler omits `targetOwner` when the project has no person owner (a
    group-owned project). Every delivered permit that dereferences an optional
    key (`targetOwner`, `targetUserId`) gains a `context has <key>` guard so the
    decision is an implicit deny (403) by absence rather than a Cedar evaluation
    error; for every call that supplies the key the decision is unchanged. The
    Cedar reference schema registers the new resource types (`GroupQueue`,
    `GroupTarget`, `AssignmentTarget`, plus `GroupQueue` on `readProjectData` and
    `manageProjectAssignment`) and the new action `readAssignmentTarget`.

11. **No new AWS resource, no new event, no new agent surface.** Commands stay
    synchronous REST with `Idempotency-Key` (ADR-0052 precedent),
    `Code`/`Reason`/`Message` TMF errors whose message names the target and the
    failing condition, `X-Correlation-Id` on every request, same-transaction
    audit/denial records. Nothing is added to the event bus, the queues, the
    agent/MCP surface or the simulators. Idle cost stays near zero.

## Consequences

- **Positive:** the owner's one-owner model is enforced where the data lives —
  one column pair, one `CHECK`, one conditional `UPDATE` — so the shared
  unassigned queue and a group's queue are disjoint by construction and a
  concurrent claim still resolves to exactly one winner.
- **Positive:** the live path needs no new fan-out: the delivered bridge already
  routes a group assignment to `/projects/{projectId}` and a claim to the
  claimant's follow-ups, because it skips a `null` owner. Connecting the hosted
  Portal to its live channel is therefore a hosting configuration change only.
- **Positive:** group-admin authority stays in the policy service (fail closed,
  audited, revoked on the next request) and reuses the ADR-0051 data-resolved
  context instead of a new role or a second oversight model.
- **Positive:** owner display names follow the directory on the next request with
  no projection to invalidate; the forbidden "raw identifier instead of a
  recorded name" is unrepresentable because the resolution is one shared helper.
- **Positive:** the deletion guard needs no new identity, secret or stack prop —
  it reuses the delivered endpoint parameter and the caller's own token.
- **Negative (accepted):** every owner-reporting read adds one batched directory
  query per page (two when both names and groups are resolved); display names
  are resolved per request rather than cached.
- **Negative (accepted):** `identity_user.display_name` has no writer in this
  change; a future account-lifecycle change provides it. Seeded users show by
  email (`pm-noemail` by identifier).
- **Negative (accepted):** the eligible-target list discloses which users are
  active project managers covering a customer to callers who may already assign
  that project; it discloses no roles and no direct customer assignments.
- **Negative (accepted):** a sub-second race can assign a project to a group
  whose deletion commits concurrently; the guard refuses the common case and the
  platform admin reassigns. Flagged for the threat model.
- **Negative (accepted):** the deletion guard makes one synchronous cross-component
  read inside a human-initiated admin command; a project-management outage turns
  a group delete into 503 (fail closed).

## Alternatives rejected

- **A group as an attribute beside a person owner (two owners):** ambiguous
  ownership, a project in two queues at once, and every read would have to pick
  a winner. Rejected (board m-5231).
- **A separate ownership table (`project_owner(project_id, kind, owner_id)`):**
  adds a join to every ownership read, makes the ownership row an OCC hot spot
  beside the project row, loses the single conditional `UPDATE` invariant and
  needs a second partial index for the queues. Rejected.
- **An owner object in a `jsonb` column:** `jsonb` is not indexable in Aurora DSQL
  and the queue queries would scan. Rejected.
- **Filtering group targets by covered customers:** contradicts the owner's
  clause that an admin assigns any project to any user group; members are still
  held to coverage on claim/assign, with a refusal naming it. Rejected (m-5231).
- **A group-admin Cognito group or role:** a token claim cannot express "admin of
  group X only" and would take effect only at token refresh. Rejected (ADR-0051).
- **Handler-side membership checks instead of Cedar:** splits the fail-closed,
  audited decision across code paths. Rejected (ADR-0051).
- **Giving group admins the owning-PM or program-manager authority:** would grant
  project reads and oversight the owner did not ask for. Rejected.
- **A new M2M client for identity-access → project-management:** needs a new
  identity in `component-identities-stack.ts` (outside this change's writes) and
  an audience change for a human-initiated read; the forwarded-token pattern
  (ADR-0035) is the delivered precedent. Rejected.
- **Storing the owner display name on the project at assignment time:** a copy
  that goes stale when a directory record changes, and a second source of truth
  for the directory. Rejected.
- **Computing eligible targets in the Portal from the identity-access user
  search:** would disclose coverage/directory data to the browser and put an
  authorization rule in the client. Rejected.
- **A new event type or a new live channel for group queues:** out of scope
  (director arbitration m-5250); the group queue's own view updates from the
  command response and other viewers converge on the delivered ≤ 30 s fallback.
  Rejected.
- **Refusing deletion while an assignment rule targets the group:** not needed;
  the delivered invalid-target rule already leaves a project unassigned when the
  rule's group is gone. Rejected (board m-5259).
