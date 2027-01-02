# Design

## Context

See `proposal.md` — Why for the motivation and the verbatim roadmap row 33. This
section records only the current state and constraints that shape the approach.

**Delivered state this change builds on**

- `project-management`: a project is owned by one person or nobody
  (`project_customer_project.owner_user_id`, nullable `text`, the Cognito sub);
  the conditional `UPDATE … WHERE` is the ownership invariant; the shared
  unassigned queue is the partial index `WHERE owner_user_id IS NULL` and the
  read `GET /unassignedQueue`; `POST /customerProject/{id}/claim|assign|transfer`
  take a person target (`targetOwner`); `project_assignment_history` records
  `previous_owner_user_id`/`owner_user_id` (`NOT NULL` for the new owner) and the
  mode `claim|assign|transfer|rule`; `project_assignment_rule` maps
  `customer_external_id` to `target_user_id text NOT NULL`; a task's owner
  defaults to the project's owner and `project_task.owner` is nullable; the
  unassigned-queue resource and `myFollowUps`, `overdueTask` and the oversight
  reads are the delivered owner-reporting surfaces. The target-coverage guard
  (`validate_assignment_target`) uses `galaxy_common.directory` (the shared
  identity mirror) and fails closed 503.
- `identity-access`: the TMF672-shaped `user`, `userGroup`, `userGroupMember` and
  `userGroupAuthority` resources (ADR-0051, ADR-0052); `identity_user` mirrors
  `user_id`, `email`, `status` (no display name); `identity_user_group` holds the
  name (unique `name_normalized`), `identity_user_group_admin`/`_member`/`_customer`
  the admins, members and covered customers; `DELETE /userGroup/{id}` deletes a
  group and its children unconditionally today; the directory search matches
  `email` only and never discloses role assignments or direct customer
  assignments.
- `packages/py-common`: `galaxy_common.directory` resolves effective customer
  coverage (direct ∪ group) at decision time, `administered_group_ids`, and
  `galaxy_common.policy.authorize` (Cedar, fail closed, opt-in
  `administeredGroups`/`targetGroup`, reserved context keys).
- Events: `CustomerProjectAssignmentChangeEvent` and
  `ProjectTaskAssignmentChangeEvent` (flat bodies); the transactional outbox,
  the hub publish tail and the sweeper. The portal bridge
  (`infra/lambda/portal-events-bridge`) is the single hub listener for
  `component=project-management` (`sqs:portal-events`) and publishes to the
  AppSync Events channels `/projects/{projectId}` and
  `/users/{userId}/followups`; the subscription Lambda authorizer verifies the
  Cognito user JWT and enforces `sub == {userId}` and customer coverage;
  `Route /users/{userId}/*` and `/projects/{projectId}` are the only channels;
  the publish-side API key lives only in Secrets Manager (`galaxy/dev/appsync/events-api-key`).
- Hosting (ADR-0048): one private bucket and CloudFront distribution per app,
  one WAF web ACL, same-origin API paths, `/runtime-config.js` written by
  `infra/lib/web-hosting-stack.ts` (public identifiers only). The Portal already
  reads `VITE_APPSYNC_EVENTS_URL` from that file and keeps the "Live updates are
  not configured" banner and the ≤ 30 s fallback (`FALLBACK_POLL_MS`) when it is
  absent; the hosting stack never sets it. The Studio host forwards only the
  component API prefixes it calls; it has no `/tmf-api/event/*` entry and its
  runtime config does not name an event hub base address.
- Roadmap and scope constraints: `infra/bin/galaxy.ts` is **not** in this
  change's declared writes and is taken in turns by running features (coordinator
  rule, 2027-01-01); the coordinator's scope addition (2027-01-01) places the
  hosted-Studio event hub forwarding in this change; the director arbitration
  m-5250 keeps the delivered live-channel routing, channels, authorizer and
  publish key unchanged (no new fan-out); `apps/studio` must not change (the
  dead-letter screen is built in `wire-walking-skeleton-demo`); the validated
  requirements are settled (validation run 61162952, `validationRun`
  61162952-8943-4d3d-9505-7e3dcdd4355e:1).

**Design constraints that settle open points**

- One owner at a time: none, a user group or a person (m-5231). Assigning to a
  group clears a person owner and vice versa; a group target is not filtered by
  customer coverage (literal owner text); members remain held to coverage when
  they claim or are assigned.
- Group-admin authority: a group admin assigns only projects waiting in a queue
  of a group they administer, only to members of that group; non-member → 403;
  ineligible member → 400 `InvalidTarget`; outside the group's queue or a
  person-owned project → 403 (m-5232, VAL-5).
- A group that owns a project cannot be deleted until reassigned (409 naming the
  projects) (m-5259).
- A task on a group-owned project has no owner; task ownership is always a
  person; a group admin gains no task authority (m-5260).
- Owner labels come from the response's own display-name field carrying the
  directory display name (recorded name → email → identifier) (m-5260, VAL-4).
- Commands stay synchronous REST (ADR-0052 pattern): no queue, no new event
  type, no new consumer.

## Goals / Non-Goals

**Goals:**

- Realize the validated requirements of `specs/project-management`,
  `specs/project-portal`, `specs/identity-access` and `specs/studio` inside the
  delivered architecture: DSQL data model, Cedar authorization via
  `galaxy_common.policy`, directory mirror reads via `galaxy_common.directory`,
  TMF630 REST with the delivered `tmf_handler` envelope and idempotency.
- Fix every point the proposal left to the design: the ownership field shape,
  the display-name source, how eligible-target lists are computed and served,
  how a rule targets a group, the 409 group-deletion guard, the task default,
  and how the event hub endpoint and the live channel address reach
  `WebHostingStack` without widening this change's declared writes.
- Answer the project owner's question (via the coordinator) about the read-only
  `orderId` filter on `listMilestone` (ADV-2 of `wire-walking-skeleton-demo`).
- Keep the change additive: delivered permits, commands, events, routing and
  messages keep their behaviour; no new AWS resource, no hourly charge, no
  Studio screen, no agent or MCP surface.

**Non-Goals (design-level boundaries):**

- No new event type, channel, hub listener, queue or DLQ; the delivered bridge
  routes group assignments and claims as delivered (arbitration m-5250).
- No new M2M client identity or audience change (permissions stay one model:
  Cognito user JWT, forwarded caller token on the one cross-component read).
- No projection or cache of owner names or group names; no migration of
  existing projects' ownership; no bulk assignment; no notification changes.
- No account-lifecycle write path for a user's recorded name; no requirement
  that a seeded user display a name other than its email (the spec scenarios pin
  the emails and `pm-noemail`'s identifier).
- No change to `apps/studio`, no CORS change, no change to the AppSync publish
  key handling or the subscription authorizer.
- No durable workflow, no agent, no MCP tool, no simulator.

## Decisions

The architectural decision for group ownership, the group queue, the group-admin
assignment authority, display names, the rule target and the deletion guard is
recorded in **ADR-0055** (`docs/adr/0055-project-assignment-to-user-groups.md`).
The decisions below add the design-level choices that ADR-0055 does not carry,
with their rationale and rejected alternatives.

### D1. Ownership storage: one nullable group column beside the delivered person column

`project_customer_project.owner_group_id uuid` (nullable, no cross-component FK)
beside `owner_user_id`; `CHECK (owner_user_id IS NULL OR owner_group_id IS NULL)`;
the shared unassigned queue re-keyed to `WHERE owner_user_id IS NULL AND
owner_group_id IS NULL`; a partial index on `(owner_group_id, created_at) WHERE
owner_group_id IS NOT NULL` for the group queue and the deletion-guard read.
The conditional `UPDATE` matches the previous owner in either column. Detailed
rationale and rejected alternatives (owner object in `jsonb`, separate ownership
table, two owners) are in ADR-0055 decision 1.

Alternatives: **owner kind + owner id columns** (`owner_kind text`, `owner_id
text`) — one index, but it loses the typed, FK-able uuid of a group and forces a
`CHECK` pair instead of one nullable column, and every delivered read that keys
on `owner_user_id` would change; rejected. **A `project_owner_group` delta table**
— adds a join to the hot ownership read and a second OCC point; rejected.

### D2. Ownership invariants and concurrency

Claim: `UPDATE … WHERE id = %s AND owner_user_id IS NULL AND owner_group_id IS
NULL` (a loser re-reads and gets 409 `AlreadyClaimed`). Assign/transfer:
`UPDATE … WHERE id = %s AND state = 'active' AND ((owner_user_id IS NULL AND
owner_group_id IS NULL) OR owner_user_id = %s OR owner_group_id = %s)` with the
loaded previous owner carried in-txn (a mismatch re-evaluates to 409
`StateConflict`). Every mode writes its history row and its outbox event in the
same transaction; a rejected command rolls back and publishes nothing. Group
existence (for a group target) is validated before the transaction and re-checked
inside it (one `SELECT 1 FROM identity_user_group WHERE id = %s` through the
shared directory read) so a group deleted moments earlier yields 400/409 rather
than an orphaned owner; the residual write-skew race with a concurrent group
delete is accepted and recorded in **Risks** and for the threat model.

### D3. Command surface: the delivered claim/assign/transfer routes, additive body

- `POST /customerProject/{id}/assign` and `/transfer` gain an additive optional
  `targetGroupId` beside the delivered `targetOwner`; exactly one must be present
  (both or neither → 400). `targetOwner` keeps its name and its person meaning
  (existing clients unchanged); the portal's group picker sends `targetGroupId`.
- `POST /customerProject/{id}/claim` keeps its route and body: the caller claims
  for themselves. The decision is chosen **from the loaded row** (D4): an
  **unassigned** project keeps the delivered role-only `UnassignedQueue` decision;
  a **person-owned** project also keeps the delivered role-only decision so a
  staggered race loser still reaches the conditional update and its 409
  `AlreadyClaimed` (DEPLOY-09); a **group-owned** project is decided on `GroupQueue`
  by the **claim permit** requiring the caller's membership of the owning group
  (`memberGroups.contains(owner_group_id)`) **and**
  `!(context has targetUserGroups)` — a claim call passes neither
  `targetUserGroups` nor `administeredGroups`, while a group-owned assign/transfer
  always passes `targetUserGroups` present-even-empty, so the guard keeps a plain
  member's assign/transfer off the claim permit (m-5834: a member who is not a
  group admin is 403 on assign/transfer; only the group-admin assignment permit
  allows it). A non-member who covers the customer is refused 403 with no change,
  no history row and no event, and a member claims it (the conditional update
  clears `owner_group_id` and sets `owner_user_id`). The conditional `UPDATE`
  binds the caller's memberships too (ISS-1).
- `POST /projectTask/{id}/transfer` is unchanged (person target only); a value
  that resolves to a user group is refused 400 `InvalidTarget` with a message
  saying a task can only be assigned to a person.
- All commands keep `Idempotency-Key` (required), the delivered idempotency gate
  and the same-transaction history + outbox write.

Alternatives: **a separate `/assignGroup` route** — duplicates the envelope,
idempotency and history path and creates two commands that must keep one
invariant; rejected. **A polymorphic `target: {kind, id}` body** — breaks the
delivered `targetOwner` field for existing clients and the generated TypeScript
client; rejected. **Reusing `targetOwner` for a group id and inferring the kind**
— an id that is both a sub and a group uuid cannot be told apart safely and the
error messages would be ambiguous; rejected.

### D4. Group-admin assignment decision in Cedar, chosen by the loaded row

`manageProjectAssignment` gains the resource type `GroupQueue` and **two**
permits: the group-admin **assignment** permit (`principal is User`,
`resource is GroupQueue`, `context.administeredGroups.contains(context.targetGroup)`
and `context.targetUserGroups.contains(context.targetGroup)`) and the **claim**
permit (`principal is User`, `resource is GroupQueue`,
`context.memberGroups.contains(context.targetGroup)` **and
`!(context has targetUserGroups)`** — the caller claims for themselves from the
owning group's queue; a claim call passes neither `targetUserGroups` nor
`administeredGroups`, whereas a group-owned assign/transfer always passes
`targetUserGroups` present-even-empty (and `administeredGroups` via
`group_authority_scope`), so the guard keeps a plain member's assign/transfer
off the claim permit: a member who is not a group admin is 403 by absence on
assign/transfer (m-5834), the claim permit cannot match an assignment, and the
assignment permit cannot match a claim (m-5835 sibling note: a claim call omits
`administeredGroups`). Group targets are decided on the new resource type
`GroupTarget`, for which
**no** permit exists except the admin blanket — a program manager or group
admin naming a group is 403. The handler selects the decision from the loaded
row: a **group-owned** row decides on `GroupQueue` with
`targetGroup = owner_group_id` — claim uses the claim permit with the caller's
`memberGroups`, assign/transfer the assignment permit with the caller's
administered groups and the target's groups; a **person-owned** row decides on
the delivered `ProjectRecord` for assign/transfer and on the delivered
role-only `UnassignedQueue` for claim (the staggered race loser reaches its 409
`AlreadyClaimed`); an **unassigned** row decides on the delivered
`UnassignedQueue`. So the non-member claim 403 (ISS-1), the non-member target
403, the person-owned 403 and the outside-the-groups 403 all come from Cedar,
and the eligibility guard (active, project-manager role, covering the customer)
stays the delivered 400 `InvalidTarget` after Cedar. The opt-in context keys
(`memberGroups`, `targetUserGroups`) are resolved once per request through
`galaxy_common.directory` (one query each, sets always present even when empty)
and only by the call sites that opt in; every other caller keeps a byte-identical
Cedar context and zero extra queries.

Alternatives: a dedicated action `manageGroupProjectAssignment` — a second
assignment action to keep in sync with the delivered one; rejected in favour of
the one ownership action with an additional resource type. Handler-side
membership checks — rejected (ADR-0051). Passing the target user's groups through
`extra_context` — the reserved-key rule forbids it; the keys are helper-owned.

### D5. Group queue read: a summary collection on the project-management API

`GET /tmf-api/projectManagement/v5/groupQueue` — paged `GroupQueueEntry`
collection, FIFO by `created_at`, optional `groupId` filter. Authorized by the
delivered `readProjectData` action on the new resource type `GroupQueue` (new
permit: member, admin of the group, with `targetGroup`; or a caller with at least
one membership or administration when no group is named; and the admin blanket).
The collection row filter is the caller's covered groups (all groups for an
admin). It carries the summary and the owning group's name only and grants no
project access.

Alternatives: `GET /customerProject?ownerGroupId=…` — returns full project
resources and the delivered PM read permits would have to open on an
administration-only authority, breaking "the queue grants no project access";
rejected. Serving the queue from `identity-access` — wrong data owner; rejected.

### D6. Eligible-target lists served by `project-management` at decision time

`GET /tmf-api/projectManagement/v5/assignmentTarget` with `customerProjectId` xor
`projectTaskId`, `kind` (`person|group`) and `search` (1–100 characters,
escaped with the one shared `galaxy_common.directory.escape_like` helper and a
bound `ILIKE %s ESCAPE '\'` pattern — ADV-2, see Data model › Repository and
domain SQL — matching the display-name expression and group names, never the
user identifier for a person with a recorded label). One count query and one
page query with the eligibility predicates in SQL (active user, project-manager
role hold, effective coverage `EXISTS` direct ∪ group; for a group admin the
target group's membership `EXISTS`; for groups, an admin-only path), plus one
batched query for the group names of the page. Authorization reuses the
assignment decision for the loaded row (see D4) and adds the read action
`readAssignmentTarget` on `AssignmentTarget` for callers not already decided by
it. Directory failure → 503.

Alternatives: returning every user and filtering in the Portal — discloses
directory data, cannot know coverage without exposing it; rejected. A new
identity-access endpoint that answers "who covers customer X" — crosses the data
owner and duplicates the coverage resolution; rejected.

### D7. Display names: one shared resolution, read at response time, never stored

`identity_user.display_name text` (nullable, additive migration) is the recorded
name. The single resolution lives in `galaxy_common.directory` (one SQL expression
and a Python helper) and is reused by: the identity-access `user` read/search,
the group read's members, the project-management owner fields, the eligible-target
entries and the group names. Owner names are resolved in one batched read per
page in the same connection, and a failure fails closed 503.

Alternatives: storing `owner_display_name` on the project — stale on a directory
change, duplicate source of truth; rejected. Resolving names in the Portal —
the Portal cannot read the directory for another user and would need a new
directory grant; rejected.

### D8. Assignment rule target: exactly one of a person or a group

`project_assignment_rule.target_user_id` nullable + `target_group_id uuid`
nullable + `CHECK` exactly one; the rule resource gains `targetGroupId`; PATCH
merge validates the resulting pair. The rule CRUD passes the **dedicated
`target_group=` keyword parameter** for a group target (a reserved context key —
never through `extra_context`, which raises `ValueError` before any policy call
or audit write); the delivered program-manager rule permit gains the
`context has targetUserId` guard and therefore matches no group-target rule (PGM
→ 403, admin → blanket). A person-target rule keeps
`extra_context={"targetUserId": target}` (a non-reserved key, delivered,
byte-identical). Rule application stays fail-safe after commit: a missing
group (or directory failure) skips, metrics/log, and leaves the project
unassigned; a group target skips the coverage check; the rule path writes mode
`rule` with the rule id as actor.

Alternatives: a second rule table for group rules — two first-match orders; a
`target_kind` + `target_id` pair — loses the typed uuid and the FK-less id
convention; rejected. Failing project creation on a dangling group target —
contradicts the delivered fail-safe rule path; rejected.

### D9. Group-deletion guard: a forwarded-token read of the project-management API

`DELETE /userGroup/{id}` in `identity-access` calls
`GET {project-management api endpoint}/customerProject?ownerGroupId=<id>` with
the caller's forwarded bearer token, `X-Correlation-Id` and `traceparent` — the
ADR-0035 forwarded-token pattern for a human-initiated read. The base URL comes
from the existing SSM parameter `/galaxy/<env>/project-management/api-endpoint`
(read with an exact-ARN `ssm:GetParameter` grant, cached per execution
environment; the project-management stack stays its sole writer). Result:
non-empty → 409 `GroupOwnsProjects` naming the owned projects (ids and names,
bounded, count from `X-Total-Count`); empty → the delivered delete transaction;
unreachable/denied/timeout → 503, no delete. `listCustomerProject` gains the
additive `ownerGroupId` filter (PM row-filtered as delivered; the caller is a
platform admin, whose blanket permits the collection read).

Alternatives: reading the project tables directly — forbidden (never read another
component's tables); a new M2M client — outside this change's writes and
unnecessary for a human read (ADR-0035); a projection of "group owns projects" in
`identity-access` — a second copy to keep consistent with every assignment;
rejected. Recorded in ADR-0055 decision 8; the sub-second concurrent-assignment
race is accepted (Risks).

### D10. Task default: no change to the defaulting code, a restated rule

The delivered task creation copies the project's `owner_user_id`; a group-owned
project has `owner_user_id` NULL, so a task created on it has no owner with no
code change. The task transfer target validation adds the "a task can only be
assigned to a person" refusal (D3).

Alternatives: defaulting a task to the group's admin — invents an authority the
spec denies (a group admin has no task authority); rejected.

### D11. Hosting: two `WebHostingStack` props, one tiny last task in `infra/bin/galaxy.ts`

`WebHostingStackProps` gains:

- `eventHubApiEndpoint: string` — the event hub HTTP API endpoint
  (`eventHub.apiEndpoint`), added to the Studio distribution as the
  `/tmf-api/event/*` behavior (same uncached, `ALL_VIEWER_EXCEPT_HOST_HEADER`
  behavior as the other API prefixes, so `Authorization` and the event hub's own
  authentication and `Error` responses are unchanged), and to `WebHostingApis` as
  the `eventHub` prefix.
- `portalLiveChannelUrl?: string` — the AppSync Events realtime endpoint
  (`portalEvents.eventsRealtimeEndpoint`, a `wss://…/event/realtime` public
  identifier). When present, the Portal's `/runtime-config.js` carries
  `VITE_APPSYNC_EVENTS_URL` and the Portal's Content-Security-Policy `connect-src`
  adds exactly that host; when absent the key is omitted, so the delivered banner
  and ≤ 30 s fallback stand (the spec's "no channel address" scenario is real).

The Studio runtime config carries `VITE_EVENT_HUB_API_BASE_URL: '/'` (the
delivered `VITE_*_API_BASE_URL` naming; `apps/studio` is not in this change, so
the key is the contract `wire-walking-skeleton-demo`'s dead-letter screen reads).
The Portal distribution does **not** forward `/tmf-api/event/*`. No CORS rule is
added; the event hub is reachable only on the Studio's own origin (ADR-0048), and
the Portal's live socket is the only new `connect-src` entry. No secret enters
either runtime config; the publish-side key stays in Secrets Manager and in the
bridge Lambda only.

**How the values reach the stack.** `WebHostingStack` already receives every API
endpoint as a prop from `infra/bin/galaxy.ts`; the two new values follow the same
route. Because `infra/bin/galaxy.ts` is not in this change's declared writes and
is taken in turns, the edit is recorded as **the change's own LAST infrastructure
task**: two additive property lines inside the existing `new WebHostingStack(...)`
call (`eventHubApiEndpoint: eventHub.apiEndpoint`,
`portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint`), nothing reformatted;
the edit happens only when the director has the coordinator's turn for the file
and only when every other task is built and tested — everything else builds and
tests with the two props passed directly by the stack tests. The constant is
recorded in **Open Questions** as an assumption, not a spec change.

Alternatives rejected: **an SSM parameter read at synth time** — the event hub
stack is not in this change's writes and cannot publish one, and a
`{{resolve:ssm:…}}` dynamic reference cannot be split into an origin host inside
`Fn.split` reliably; **a CloudFormation export/import** exported by the
portal-events stack (which happens to receive the hub URL) — makes the bridge
stack the exporter of another component's endpoint, couples `WebHostingStack` to
an export name and leaves deploy ordering to chance; **hard-coding the addresses**
— breaks the no-deploy configuration rule and the "no address keeps the banner"
scenario; **a new runtime-config custom resource** — a new Lambda and resource
for two values the parent stack already holds.

### D12. ADV-2: the read-only `orderId` filter on `listMilestone` is **not** needed

The project owner asked (via the coordinator) whether connecting the hosted
Portal to its live channel really needs the read-only `orderId` filter on
`listMilestone` suggested by `wire-walking-skeleton-demo`'s threat model (ADV-2).
**It is not needed and is left out of this change.** Evidence from the delivered
code:

- `infra/lambda/portal-events-bridge/src/galaxy_portal_events_bridge/handler.py`
  consumes only project-management events; its registration is the single
  component-scoped listener `sqs:portal-events`, `component=project-management`,
  with no event-type condition and no product-ordering subscription. It routes
  from the payload alone: `customerProjectId` (or `assignment`'s project id and
  the `subject` fallback) for `/projects/{projectId}` and the new/previous owner
  ids for `/users/{userId}/followups`, skipping `null`.
- The order → project resolution ADR-0047's amendment pinned (a read-only
  `orderId` filter on `listMilestone`) exists only for routing **product-ordering**
  events (`ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent`)
  to `/projects/{projectId}`. That fan-out is not delivered and this change adds
  no fan-out (director arbitration m-5250): the bridge's routing, channels,
  subscription authorizer and publish key keep their behaviour.
- Every flow in this change's specs needs no order→project lookup: a claim or
  assignment is a project-management event carrying `customerProjectId`; the
  claimant's live update uses `/users/{claimant}/followups` (the event carries
  the new owner's id); a covered viewer's open project view uses
  `/projects/{projectId}` with the id the Portal already holds from the
  project-management response; a third-party queue row rides the delivered ≤ 30 s
  fallback.
- `listMilestone` in `contracts/openapi/project-management.yaml` and `reads.py`
  has no `orderId` filter today, and the delivered project-management reads stay
  ordered-project-keyed as delivered. Adding the filter here would be an unused
  read surface, a contract change outside the requirements and a write outside
  the row's needs.

`wire-walking-skeleton-demo` remains the owner of the filter if it wires
product-ordering events to the channel; this change neither adds it nor blocks
it.

### D13. Refusal statuses and messages

Kept from the deliverable: 400 for an invalid target or input, 403 for a caller
without authority (including a group admin naming a non-member, a non-member of
an administered group's queue, a group admin naming a person-owned project, a
program manager on a group-target rule), 409 for a state conflict (`ProjectClosed`,
`AlreadyClaimed`, `StateConflict`, and `GroupOwnsProjects` on the deletion
guard), 401 unauthenticated, 503 when the directory, the policy service or (for
the deletion guard) project-management cannot be reached. Every refusal is a TMF
`Error` whose `reason` names the condition and whose `message` names the target
and the condition in words; the Portal renders `reason`, `message` and the
correlation id and never only a bare status. A refusal publishes nothing and
changes no owner.

### D14. No new contract surface beyond additive fields and the new reads

- `project-management` (version bumped): `CustomerProject` additive
  `ownerGroupId`, `ownerGroupName` (group-owned only), `ownerDisplayName` (the
  owner label, person or group; null unassigned); `ProjectTask` additive
  `ownerDisplayName`; `ownerDisplayName` on the queue entry, oversight entry,
  my-follow-ups entry and overdue-task entry; the new `groupQueue` collection and
  `assignmentTarget` collection; the `targetGroupId` command field; the
  `ownerGroupId` filter on `listCustomerProject`; `ProjectAssignmentRule`
  `targetGroupId` and nullable `targetUserId`.
- `identity-access` (version bumped): `User` additive `displayName` and
  `userGroups` (id + name); the group read's members carry `displayName`; the
  `409` on group deletion documented; the `GET /user?search=` result includes
  the display name and group names, matching the recorded name or the email (the
  user identifier still never matches) and still disclosing no role assignments
  and no direct customer assignments.
- `asyncapi/project-management.yaml` (version bumped): the assignment event body
  carries `ownerGroupId`/`previousOwnerGroupId` and nullable person owner fields;
  no new type or channel.

## Risks / Trade-offs

- **Concurrent assignment vs group deletion** (sub-second write skew): the
  deletion guard's read is not in the same transaction as the project write →
  Mitigation: the guard re-checks immediately before its delete transaction; the
  assignment path re-checks group existence inside its own transaction; recovery
  is the platform admin reassigning the project; residual accepted at showcase
  volume and flagged for the threat model.
- **Directory queries added to owner-reporting reads** (one or two batched queries
  per page) → Mitigation: one query for all distinct owner ids of the page (`ANY(%s)`),
  no per-row lookup; budgets in NFRs; no cache to invalidate.
- **A group-owned project's members cannot work it until someone claims or is
  assigned** (no member covers the customer) → Mitigation: the queue is visible to
  the group's admins, the refusal names the missing coverage, and a platform
  admin can always reassign; no group target filter by coverage (m-5231).
- **Eligible-target list discloses who covers a customer** → Mitigation: computed
  only for callers who may already assign or transfer that specific project;
  never role assignments or direct customer assignments; failure 503.
- **Cedar evaluation error instead of deny on an omitted context key** (a
  group-owned project has no `targetOwner`; a group-target rule has no
  `targetUserId`) → Mitigation: `context has <key>` guards on the delivered
  permits that dereference optional keys (D4, D8, ADR-0055 decision 10) plus
  tests asserting 403 by absence.
- **The `infra/bin/galaxy.ts` turn is unavailable when the rest is done** →
  Mitigation: the two props are optional and the whole change except the few
  additive lines builds, tests and synths with stack tests passing props directly;
  the deploy task waits for the turn; if the coordinator cannot grant it, the
  recorded fallback is the exported-value alternative in D11 (not chosen first
  because of its coupling).
- **Display-name column without a writer** → Mitigation: the column is nullable
  and the resolution is total (email, then identifier); seeded users and all spec
  scenarios pass unchanged; the recorded name is exercised by tests that write the
  column; a future account-lifecycle change adds the write path.
- **The Portal's CSP gains a `wss://` host** → Mitigation: exactly the configured
  live-channel host, only when the prop is passed; the stack test asserts the
  `connect-src` entries are the Portal's origin, sign-in, the documents host and
  that one host, and the runtime config carries no key.
- **`identity-access` now depends on project-management availability for group
  delete** → Mitigation: fail closed 503 with a named reason; the delivered
  delete path is unchanged when the read returns empty; the parameter read is
  cached per execution environment.
- **Two schema fields for the same label on a group-owned project**
  (`ownerDisplayName` and `ownerGroupName`) → Mitigation: documented in the
  contract as the label versus the owning group's name; the Portal reads the
  label for display and the group id/name for queue grouping; `fields=` selects
  either.

## Migration Plan

Additive only; deployable in one release by `node scripts/release.mjs apply --target=dev`
after the single `infra/bin/galaxy.ts` task takes its turn.

1. **Migrations (DSQL, one DDL statement per file; byte-identical copies into
   `infra/lambda/project-management-migrations` and `infra/lambda/migrations`):**
   - project-management: `ALTER TABLE project_customer_project ADD COLUMN
     owner_group_id uuid`; the two `CHECK` constraints (`NOT VALID`, then
     `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` — existing rows satisfy them); the
     new unassigned-queue partial index and the group index (`CREATE INDEX
     ASYNC`); the superseded unassigned index dropped in its own file (verify the
     local DSQL subset first; keeping it is harmless if the drop is refused);
     `project_assignment_history` group columns and `owner_user_id DROP NOT NULL`;
     `project_assignment_rule` `target_group_id` and `target_user_id DROP NOT
     NULL` plus the exactly-one `CHECK`.
   - identity-access: `ALTER TABLE identity_user ADD COLUMN display_name text`.
   - Where a `CHECK` spans two columns DSQL's supported form is verified against
     the current DSQL documentation and the local subset before build; the
     fallback is enforcement inside the single conditional `UPDATE` plus a
     validation read (recorded as a build-stage check, not a spec change).
2. **Cedar (Identity stack reference schema; project-management stack policies):**
   the new resource types and `readAssignmentTarget`; the `GroupQueue`
   assignment and **claim** permits, the `GroupQueue`-read permits, `GroupTarget`
   (no permit beyond the blanket); the `has`-guards on the delivered permits
   that dereference optional keys; the policy-instance count asserted in the
   stack tests.
3. **Identity-access:** the `displayName`/`userGroups` fields, member display
   names, the group-deletion guard client and its exact-ARN `ssm:GetParameter`
   grant, the environment variable naming the parameter.
4. **Project-management:** the ownership columns in the domain and repository,
   the new commands' target kinds, the `groupQueue` and `assignmentTarget`
   handlers, owner display names on the delivered reads, the rule target and
   fail-safe application, the `ownerGroupId` filter.
5. **Contracts and clients:** the two OpenAPI files and the AsyncAPI file, lint,
   generated `packages/api-clients`.
6. **Portal and `packages/ui-kit`:** the group-queue view, the searchable
   eligible-target pickers replacing the typed identifier boxes, owner display
   names everywhere, refusal rendering with reason and correlation id.
7. **Hosting:** the two `WebHostingStack` props and their behaviour (Studio
   `/tmf-api/event/*`, Studio runtime key, Portal live-channel key and CSP).
8. **The last task:** the two additive lines in `infra/bin/galaxy.ts` once the
   coordinator grants the turn, then the full test run, the smoke script and the
   dev release.

**Rollback:** redeploy the previous stack versions. The additive columns,
constraints and indexes stay and are harmless (the previous code ignores them;
`owner_group_id` stays null); the additive Cedar policies are removed with the
stack version; the hosting revert removes the `/tmf-api/event/*` behavior and the
runtime-config keys, so the Portal returns to the banner and the ≤ 30 s fallback
and the Studio dead-letter path returns a 404 (no screen uses it yet); the seed
is untouched and idempotent.

## Open Questions

- **`infra/bin/galaxy.ts` turn (assumption, coordinator-controlled).** The last
  infra task needs the coordinator's turn for `infra/bin/galaxy.ts` to add the
  two prop lines (D11). This is a delivery-sequencing assumption the director
  manages; it changes neither the specs nor the approach. If the coordinator
  cannot grant the file before release, the director decides between waiting and
  the routed fallback in D11.
- **Whether `wire-walking-skeleton-demo` keeps the `orderId` filter on its own
  plan.** D12 concludes it is not needed here and leaves it out; the demo change
  owns it for any product-ordering → project channel fan-out it adds.

## High-level design

New elements are yellow, extended elements blue, delivered untouched elements
green.

### Component view

```mermaid
flowchart LR
    subgraph Actors["Actors"]
        ADM["Platform admin<br/>admin"]
        GADM["Group admin<br/>identity_user_group_admin"]
        PM["Customer PM<br/>group member or project owner"]
        PGM["Program manager<br/>supervision"]
        OTHER["Other authenticated user<br/>internalReadOnly"]
    end

    subgraph Portal["Project Portal EXISTING app EXTENDED"]
        PORTAL_UI["Group queue view, eligible-target<br/>pickers, owners by name, refusals NEW"]
        LIVE["LiveEventsProvider EXISTING code<br/>followups + project channels"]
        PORTAL_CFG["runtime-config.js EXTENDED<br/>VITE_APPSYNC_EVENTS_URL"]
        PORTAL_UI --> LIVE
        PORTAL_CFG --> LIVE
    end

    subgraph Studio["Galaxy Studio EXISTING app UNCHANGED"]
        STUDIO_CFG["runtime-config.js EXTENDED<br/>VITE_EVENT_HUB_API_BASE_URL /"]
    end

    subgraph Hosting["CloudFront + WAF EXISTING EXTENDED"]
        P_CF["Portal distribution<br/>CSP connect-src + wss host EXTENDED<br/>projectManagement, identityAccess, productOrdering"]
        S_CF["Studio distribution<br/>/tmf-api/event/* NEW behavior<br/>its API prefixes + event hub"]
    end

    subgraph Sync["Sync REST over HTTPS"]
        PM_API["project-management HTTP API<br/>EXTENDED routes"]
        IA_API["identity-access HTTP API<br/>EXTENDED routes"]
    end

    subgraph PMComp["project-management Lambda EXTENDED"]
        PM_H["claim assign transfer<br/>groupQueue, assignmentTarget NEW<br/>owner display names EXTENDED"]
        PM_DOM["domain.assignment EXTENDED<br/>one owner at a time, rule group target"]
        PM_DB[("project_customer_project<br/>project_assignment_history<br/>project_assignment_rule EXTENDED")]
        PM_H --> PM_DOM
        PM_DOM --> PM_DB
    end

    subgraph IAComp["identity-access Lambda EXTENDED"]
        IA_H["user displayName + userGroups<br/>DELETE userGroup 409 guard NEW"]
        IA_DB[("identity_user (+display_name)<br/>identity_user_group, _admin<br/>_member, _customer EXTENDED")]
        IA_H --> IA_DB
    end

    subgraph Shared["packages/py-common EXTENDED"]
        DIR["galaxy_common.directory<br/>display name, member groups,<br/>target user groups, group names"]
        POL["galaxy_common.policy<br/>opt-in memberGroups,<br/>targetUserGroups, targetGroup"]
        DIR --> IA_DB
        POL --> DIR
    end

    subgraph Auth["Identity stack EXTENDED"]
        VP["Verified Permissions GalaxyIdentity<br/>GroupQueue, GroupTarget,<br/>AssignmentTarget, readAssignmentTarget"]
        SSM["SSM parameter<br/>/galaxy/dev/project-management/<br/>api-endpoint EXISTING"]
    end

    subgraph Hub["Event hub EXISTING UNCHANGED"]
        EB["EventBridge bus + TMF688 hub"]
        BR["portal-events-bridge Lambda<br/>routing unchanged"]
        APPSYNC["AppSync Events API + authorizer<br/>/projects, /users channels"]
        EB --> BR
        BR --> APPSYNC
    end

    ADM --> P_CF
    ADM --> S_CF
    GADM --> P_CF
    PM --> P_CF
    PGM --> P_CF
    OTHER --> P_CF
    P_CF --> PORTAL_UI
    P_CF --> PM_API
    P_CF --> IA_API
    S_CF --> IA_API
    S_CF --> EB
    PM_API --> PM_H
    IA_API --> IA_H
    PM_H --> POL
    IA_H --> POL
    POL --> VP
    IA_H --> DIR
    PM_DOM --> DIR
    IA_H --> SSM
    IA_H -->|forwarded token read ownerGroupId| PM_API
    PM_DOM --> EB
    APPSYNC --> LIVE
    LIVE --> PORTAL_UI
    STUDIO_CFG --> S_CF

    classDef clsNew fill:#fff8e1,stroke:#f57f17,color:#4a2c00
    classDef clsExt fill:#e3f2fd,stroke:#1565c0,color:#0d2a4a
    classDef clsOld fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    class PORTAL_UI,PORTAL_CFG,STUDIO_CFG,S_CF,PM_H,IA_H,VP,SSM clsNew
    class PM_API,IA_API,PM_DOM,PM_DB,IA_DB,DIR,POL,P_CF,LIVE clsExt
    class ADM,GADM,PM,PGM,OTHER,EB,BR,APPSYNC clsOld
```

Legend: yellow = new or newly configured by this change; blue = delivered element
extended; green = delivered, untouched. Every component runs on the shared
Aurora DSQL cluster without a VPC; no new AWS resource, queue, secret or stack is
introduced.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | Interface or resource | TMF API / resource | Capability |
|---|---|---|---|---|
| `project-management` (commands) | Admin assigns any project to any group or eligible person; group admin assigns a queued project to a group member; member claims from a group's queue; transfer; task transfer | `POST /customerProject/{id}/claim`, `/assign`, `/transfer` (`targetOwner` or `targetGroupId`), `POST /projectTask/{id}/transfer` | TMF701 / `customerProject`, `projectTask` (Galaxy extension resources, TMF630) | `project-management` |
| `project-management` (reads) | Group queue summary; eligible-target lists for a project and a task; owner display names on project, task, queue, oversight, follow-up and overdue responses; `ownerGroupId` filter on the project collection | `GET /groupQueue`, `GET /assignmentTarget`, `GET /customerProject?ownerGroupId=`, delivered reads with additive fields | TMF701 / `customerProject`, `projectTask`; Galaxy `groupQueue`, `assignmentTarget` | `project-management` |
| `project-management` (rules) | Rules map a customer to a person or a group; first match at creation; fail-safe skip on a dangling group | `GET/POST/PATCH/DELETE /projectAssignmentRule` (additive `targetGroupId`) | TMF701 extension `projectAssignmentRule` | `project-management` |
| `identity-access` (directory) | Display name for every user (recorded name → email → identifier), the groups a user belongs to, group members by display name | `GET /user`, `GET /user?search=`, `GET /userGroup/{id}` (additive fields) | TMF672 / Galaxy `user`, `userGroup` | `identity-access` |
| `identity-access` (group delete) | Refuse deleting a group that owns a project with 409 naming the projects; otherwise delete as delivered | `DELETE /userGroup/{id}`; forwarded-token `GET {pm}/customerProject?ownerGroupId=` | TMF672 / `userGroup` | `identity-access` |
| `packages/py-common` | One display-name resolution; member-group and target-user-group lookups; opt-in Cedar context keys; group names | `galaxy_common.directory`, `galaxy_common.policy` | — | `py-common` |
| `project-portal` + `packages/ui-kit` | Group queue view, searchable eligible-target pickers (people with names and groups, groups for admins), owners by name, refusals with the reason | Portal routes; delivered `SearchablePicker` | — | `project-portal` |
| `project-portal` hosting | Portal runtime config carries the live channel address; CSP permits that one `wss://` host | `infra/lib/web-hosting-stack.ts` | — | `project-portal` |
| `studio` hosting | Studio public address forwards `/tmf-api/event/*` to the event hub; Studio runtime config sets the event hub base address to `/` | `infra/lib/web-hosting-stack.ts` | TMF688 interface (hub, publish, deadLetter, redrive) over the delivered event-hub API | `studio` |
| Cedar policy store (Identity + project-management stacks) | Additive actions, resource types, permits and a permission-relevant `has`-guard set | `GalaxyIdentity::Action::*` | — | `identity-access`, `project-management` |
| migrations custom resources (existing) | Additive DDL: owner group column and indexes, history and rule columns, `identity_user.display_name` | DSQL | — | `project-management`, `identity-access` |

### Key flows

Seven flows cover the change: the two synchronous write paths, the asynchronous
live delivery, the failure path, the group-deletion guard, the rule path at
project creation and the hosted Studio path to the event hub. No asynchronous
command entry exists for these commands (ADR-0052 pattern).

**Flow 1 — sync path: a platform admin assigns an unassigned project to a user
group.**

```mermaid
sequenceDiagram
    participant U as Platform admin browser
    participant CF as Portal CloudFront
    participant API as project-management API
    participant VP as Verified Permissions
    participant DB as Aurora DSQL
    participant DIR as galaxy_common.directory
    participant HUB as EventBridge hub
    U->>CF: POST /customerProject/{id}/assign targetGroupId g-1 Idempotency-Key
    CF->>API: same origin forwards Authorization
    API->>API: tmf_handler authenticate + idempotency gate
    API->>DB: load project row
    API->>VP: IsAuthorized manageProjectAssignment ProjectRecord targetOwner absent admin role
    VP-->>API: ALLOW via adminFullAccess
    API->>DIR: group exists for targetGroupId g-1
    DIR-->>API: group g-1 present
    API->>DB: one transaction - conditional UPDATE owner_group_id g-1 owner_user_id null, history row, outbox event
    DB-->>API: committed
    API->>DIR: owner group name for the response
    API-->>U: 200 CustomerProject ownerGroupId g-1 ownerGroupName Connectivity PMs ownerDisplayName Connectivity PMs ownerUserId null
    API->>HUB: publish after commit - CustomerProjectAssignmentChangeEvent ownerGroupId g-1 ownerUserId null
```

**Flow 2 — sync path: a group admin assigns a queued project to a member.**

```mermaid
sequenceDiagram
    participant U as Group admin browser
    participant API as project-management API
    participant VP as Verified Permissions
    participant DIR as galaxy_common.directory
    participant DB as Aurora DSQL
    U->>API: POST /customerProject/{id}/assign targetOwner sub-pm-2 Idempotency-Key
    API->>DB: load project row owner_group_id g-1
    API->>DIR: resolve caller memberGroups and administeredGroups
    API->>DIR: resolve target user groups for sub-pm-2
    API->>VP: IsAuthorized manageProjectAssignment GroupQueue targetGroup g-1 targetUserGroups
    VP-->>API: ALLOW when caller administers g-1 and target is a member
    API->>DIR: target active, project-manager role, covers customer
    DIR-->>API: eligible
    API->>DB: one transaction - conditional UPDATE owner_user_id sub-pm-2 owner_group_id null, history, outbox
    DB-->>API: committed
    API->>DIR: owner display name for sub-pm-2
    API-->>U: 200 CustomerProject ownerUserId sub-pm-2 ownerDisplayName pm-2@example.internal ownerGroupId null
    API->>HUB: publish CustomerProjectAssignmentChangeEvent ownerUserId sub-pm-2 previousOwnerGroupId g-1
```

**Flow 3 — asynchronous path: the assignment reaches the hosted Portal live.**

```mermaid
sequenceDiagram
    participant OUT as project-management outbox
    participant HUB as EventBridge hub and bus
    participant Q as SQS sqs:portal-events
    participant BR as portal-events-bridge Lambda
    participant AUTH as AppSync Events authorizer Lambda
    participant AS as AppSync Events API
    participant P as Hosted Portal browser
    OUT->>HUB: publishEvent with project-management M2M token
    HUB->>Q: listener delivery component=project-management
    Q->>BR: batch of CloudEvents
    BR->>BR: channels_for_event - project id from customerProjectId, owner and previous owner ids skipping null
    BR->>AS: publish to /projects/{projectId} and /users/{owner}/followups with API key from Secrets Manager
    P->>AUTH: WebSocket connect and subscribe with Cognito user JWT
    AUTH->>AUTH: JWT verify, sub equals path userId, customer coverage for project channel
    AUTH-->>AS: allow or deny
    AS-->>P: data frame on the subscribed channel
    P->>P: invalidate and re-read the projection - owner shown by name without reload
```

**Flow 4 — failure path: directory or policy outage, and an undelivered live event.**

```mermaid
sequenceDiagram
    participant U as Caller
    participant API as project-management API
    participant VP as Verified Permissions
    participant DIR as galaxy_common.directory
    participant DB as Aurora DSQL
    participant BR as portal-events-bridge
    U->>API: POST /customerProject/{id}/assign targetGroupId g-1
    API->>VP: IsAuthorized
    VP-->>API: timeout or error
    API->>DB: audit failed row in same connection
    API-->>U: 503 PolicyServiceUnavailable owner unchanged no event
    U->>API: retry after recovery, same Idempotency-Key
    API->>DIR: eligibility and group existence
    DIR-->>API: directory error
    API-->>U: 503 ServiceUnavailable owner unchanged no event
    Note over BR: publish or channel delivery failure
    BR-->>BR: record acknowledged without publish or SQS redelivery then DLQ after 5
    U->>U: Portal keeps the assigned row via its own view or the 30 s fallback poll
    U->>API: re-read after recovery - outbox sweeper republished the event within one minute
```

**Flow 5 — sync path: the group-deletion guard.**

```mermaid
sequenceDiagram
    participant U as Platform admin browser
    participant IA as identity-access API
    participant VP as Verified Permissions
    participant SSM as SSM parameter project-management api-endpoint
    participant PM as project-management API
    participant DB as Aurora DSQL
    U->>IA: DELETE /userGroup/{id} Idempotency-Key
    IA->>VP: IsAuthorized manageUserGroup UserGroup
    VP-->>IA: ALLOW via adminFullAccess
    IA->>SSM: GetParameter cached per execution environment
    SSM-->>IA: project-management base URL
    IA->>PM: GET /customerProject?ownerGroupId g-1 fields id name with forwarded token
    PM->>VP: IsAuthorized readProjectData ProjectCollection
    VP-->>PM: ALLOW admin
    PM-->>IA: entries or empty list with X-Total-Count
    alt group owns projects
        IA-->>U: 409 GroupOwnsProjects message names the owned projects
    else owns none
        IA->>DB: delete children then group in one transaction plus audit
        IA-->>U: 204
    end
    Note over IA,PM: unreachable or denied read fails closed as 503 and deletes nothing
```

**Flow 6 — automatic assignment at project creation with a group-target rule.**

```mermaid
sequenceDiagram
    participant SRC as project creation path
    participant DB as Aurora DSQL
    participant DIR as galaxy_common.directory
    participant HUB as EventBridge hub
    SRC->>DB: creation transaction commits project unassigned
    SRC->>DB: read active rules by priority
    SRC->>DIR: first match targets group g-1 - does the group exist
    DIR-->>SRC: present or missing
    alt group present
        SRC->>DB: one transaction - conditional UPDATE owner_group_id g-1, history mode rule actor rule id, outbox
        SRC->>HUB: publish CustomerProjectAssignmentChangeEvent ownerGroupId g-1 mode rule
    else group deleted or directory error
        SRC->>SRC: emit assignment_rule_skipped metric and log, project stays unassigned
    end
```

**Flow 7 — hosted Studio reaches the event hub on its own address.**

```mermaid
sequenceDiagram
    participant B as Studio browser
    participant CF as Studio CloudFront
    participant EH as event-hub API
    B->>CF: GET /tmf-api/event/v4/deadLetter with sign-in token
    CF->>EH: forward as /tmf-api/event/* behavior with Authorization
    EH->>EH: verify the token as delivered
    EH-->>CF: status and body unchanged
    CF-->>B: same origin response, no cross-origin request, no CORS
```

### Events and interfaces

| Event (CloudEvents type) | Producer | Consumers | Purpose in this change |
|---|---|---|---|
| `galaxy.project-management.CustomerProjectAssignmentChangeEvent` (existing type, additive body) | `project-management` (outbox, same transaction as the ownership update; published after commit; sweeper recovers) | delivered hub; the delivered portal-events bridge; no new consumer | Carries a group as the new owner (`ownerGroupId`, `previousOwnerGroupId`, `ownerUserId`/`previousOwnerUserId` nullable). The bridge routes a group assignment to `/projects/{projectId}` only and a claim to the project channel plus the claimant's `/users/{userId}/followups` with no routing change. Published for claim, assign, transfer and rule; never for a refused command. |
| `galaxy.project-management.ProjectTaskAssignmentChangeEvent` (existing) | `project-management` | delivered hub, bridge | Unchanged; a task owner is always a person. |
| all other project-management events (14 types) | `project-management` | delivered hub, bridge | Unchanged. |

- **Consumed events:** none new. No new event type, no new AsyncAPI channel, no
  hub registration, no queue or DLQ.
- **Interfaces (sync):** the new and extended `project-management` and
  `identity-access` REST operations in D14; `X-Correlation-Id` on every request
  and response, `Idempotency-Key` on every command, `offset`/`limit` with
  `X-Total-Count`/`X-Result-Count`, `fields=`, TMF `Error` bodies.
- **Live channel interface:** unchanged (ADR-0047): channels `/users/{userId}/*`
  and `/projects/{projectId}`; the user JWT is presented to the Lambda authorizer;
  the publish key is the bridge's only secret.
- **Configuration interfaces:** the existing SSM parameter
  `/galaxy/<env>/project-management/api-endpoint` (read-only from
  `identity-access`); the Studio and Portal `/runtime-config.js` files (the new
  `VITE_EVENT_HUB_API_BASE_URL: "/"` and `VITE_APPSYNC_EVENTS_URL` keys).

### Data ownership

| Data | Owner | Read by | Notes |
|---|---|---|---|
| Project ownership (`owner_user_id`, `owner_group_id`), assignment history, assignment rules (`target_user_id`, `target_group_id`) | `project-management` | `project-management` reads; `identity-access` only through the `ownerGroupId` filter with the caller's token | One owner at a time; history is append-only; only `project-management` writes. |
| User directory (`identity_user` incl. `display_name`, roles, assignments), groups, admins, members, covered customers | `identity-access` | every component through the shared decision-time directory mirror (`galaxy_common.directory`), read-only | The mirror is the sanctioned shared read; no component writes another component's tables. |
| Audit entries (`identity_audit_entry`, `project_audit_record`) | `identity-access` / `project-management` (shared audit pattern) | the audit reads | Denials and outages recorded by the policy helper; successful commands record one entry in the command transaction. |

**Derived views (read models, no stored copy):** the shared unassigned queue and
the group queue (queries over the project rows, disjoint by the one-owner
invariant); the eligible-target list (computed from the directory mirror at
request time, bound to the loaded project or task); owner display names and
group names (resolved per response from the directory mirror, batched per page);
the Portal's TanStack Query caches (invalidated by the command response and by
the live channel). No new projection table, no projection consumer, no cache.
`project-management`'s reads grant no access by listing: the per-project decision
is unchanged.

### Integration

- **Systems touched:** none external; no simulator change (the directory and the
  e2e identity are in-repo). The one component-to-component edge is
  `identity-access → project-management` (synchronous REST read, caller's
  forwarded bearer token, `X-Correlation-Id`, `traceparent`, fixed base URL from
  the SSM parameter, 1 s connect / 10 s total timeout, response size cap, no
  redirects, no retries, closed parsing, the token never logged). Every transport,
  timeout, 5xx, 403 or malformed response maps to a TMF-shaped 503 naming
  project-management, deleting nothing (ADR-0035 client discipline).
- **Transport summary:** sync REST (TMF630) for commands and reads; async
  one-way event delivery through the delivered hub → SQS → bridge → AppSync
  Events (unchanged); no callback, no polling added.
- **Authentication:** Cognito user JWT on every API call (API Gateway authorizer),
  Cognito M2M token for the component publishers (existing), Cognito user JWT for
  the AppSync subscribe authorizer (existing); the deletion guard forwards the
  caller's own token.
- **Test doubles needed:** the delivered directory/policy fakes in
  `packages/py-common/testing.py` extended with the new lookups and context keys;
  an injectable HTTP transport for the deletion-guard client; the DSQL-backed
  WSGI contract harness for both APIs; the AppSync transport fake for the Portal;
  CloudFormation template assertions for the hosting props; no new simulator.

### Agents and MCP

None. No MCP tool, ADK agent, eval set, AgentCore Gateway target or model profile
changes; the `ai-agents` capability is untouched. Every new operation is a human
UI or REST action. Agents keep acting only through existing tools; this change
adds no tool that would let an agent assign a project to a group.

### Security

**Trust boundaries.**

| Boundary | Crossing | Enforcement |
|---|---|---|
| Browser → Portal/Studio CloudFront | user token, requests | WAF web ACL (delivered), HTTPS only, same-origin API paths (ADR-0048), strict CSP; no CORS added |
| CloudFront → API Gateway → component Lambda | `Authorization`, `X-Correlation-Id` | Cognito JWT authorizer (delivered), delivery `tmf_handler` authentication |
| Component → Verified Permissions | principal, action, resource, context | `galaxy_common.policy.authorize`, fail closed: explicit ALLOW only; deny → 403, outage → 503, both audited with correlation id |
| Component → shared DSQL | IAM auth token, parameterized SQL | IAM-authenticated public endpoint, no VPC; directory mirror read-only; own tables only |
| `identity-access` → `project-management` | forwarded admin token, `ownerGroupId` UUID | fixed host from SSM, **validated `https://` on the expected `*.execute-api.us-east-2.amazonaws.com` project-management host pattern before the token is sent (ADV-3; otherwise 503, no request)**, no user input in the URL, no redirects, bounded response, project-management re-decides the read with its own Cedar permit |
| `project-management` → hub | M2M token | existing publisher binding `sourceComponent == project-management` |
| Bridge → AppSync publish | publish-side API key | Secrets Manager only, bridge Lambda role only, never in a bundle or runtime config |
| Browser → AppSync Events | Cognito user JWT | delivered Lambda authorizer: JWT verify, `sub` path match, customer coverage; authorizer result caching disabled (TTL 0) |
| Browser → Studio `/tmf-api/event/*` | user token | CloudFront forwards `Authorization`; event-hub token authentication and `Error` responses unchanged; same origin, no new CSP host |

**Authentication and authorization.** Every new route is authenticated (401
without a token; API Gateway authorizer before the handler). Authorization is
decided per request by Cedar, fail closed, before work:

- group-admin assignment: `manageProjectAssignment` on `GroupQueue` with
  `administeredGroups.contains(targetGroup)` **and**
  `targetUserGroups.contains(targetGroup)`; a non-member target is 403 by absence
  of the permit;
- claim of a project owned by a user group: `manageProjectAssignment` on
  `GroupQueue` with `targetGroup = owner_group_id` and `memberGroups` (the
  **claim** permit `memberGroups.contains(targetGroup)` **and
  `!(context has targetUserGroups)`**); a non-member who covers the customer —
  and a group admin who is not a member — is 403 by absence of the permit
  (ISS-1); a claim on an unassigned or person-owned row keeps the delivered
  role-only `UnassignedQueue` decision (race semantics preserved); a plain
  member's assign/transfer on a group-owned row is denied because that call
  supplies `targetUserGroups` (m-5834);
- a group target: `manageProjectAssignment` on `GroupTarget`, permitted only by
  `adminFullAccess` (admin); program managers and group admins are 403;
- the group queue read: `readProjectData` on `GroupQueue` (member, admin of the
  group, or admin) with the collection row filter on the caller's covered groups;
- the eligible-target read and the deleted-rule guard: the same decision the
  corresponding command would take plus `readAssignmentTarget` on
  `AssignmentTarget`;
- the rule CRUD keeps the delivered permit (`has`-guarded); only the admin
  blanket matches a group target;
- `internalReadOnly` stays absent from every mutation permit (delivered
  deny-by-absence invariant).

Changes take effect on the very next request: membership, administration,
coverage and group existence are DSQL rows read at decision time, never token
claims; a removed group admin's next command is 403 (tested). Admin authority is
not narrowed: `adminFullAccess` covers the new actions.

**Secrets and data classification.**

- Secrets: the AppSync Events publish key and the component M2M secrets stay in
  Secrets Manager; none is added to a runtime config, bundle, log, event or step.
  The live channel address, the event hub base address (`/`) and the API bases
  are public identifiers. No new secret is created.
- Directory data: user identifiers (Cognito subs) and email addresses are the
  only person data read; display names are returned only to callers authorized
  for the surface; logs and metrics carry resource ids, reasons and the
  correlation id — never display names, emails or tokens. The new logs add store
  ids, never payloads.
- Eligible-target lists disclose active project-manager status and coverage for a
  specific project to callers who may already assign that project; they disclose
  no role assignments and no direct customer assignments (delivered rule kept).
  The group list (`kind=group`) is admin-only.
- Group names and project summaries in the group queue are disclosed only to the
  group's members, its admins and platform admins; the queue grants no project
  access (403 on the project itself, tested).

**Input validation and abuse controls.** Closed Pydantic boundary models (`extra
forbid`); `targetGroupId` validated as a UUID; `search` 1–100 characters with
`LIKE` metacharacters escaped by the one shared `escape_like` helper in
`galaxy_common.directory` and bound as `ILIKE %s ESCAPE '\'` (ADV-2); `offset`/`limit` caps as delivered;
`fields=` allow-lists; group ids and user ids are parameterized values only; the
deletion-guard client accepts no request-supplied URL; the existing API Gateway
throttle is the rate control; a refused command writes no history row, publishes
no event and no owner changes.

**Threat-model notes for the security reviewer.** (a) sub-second write skew
between a concurrent assignment and group deletion (accepted, recovery by
reassignment); (b) display-name/coverage disclosure through the eligible-target
list (bounded to assigners of that project, no role or assignment fields);
(c) the forwarded-token read (no privilege gain: the admin may already read the
collection; project-management decides the read independently); (d) the Portal
CSP `connect-src` widening to exactly one `wss://` host, judged against the
delivered ADR-0047 authorizer; (e) the Studio event hub path behavior exposing
the event hub interface only through the Studio origin with the event hub's own
authentication unchanged.

### NFRs

Measurable budgets for the showcase (dev) environment:

| Aspect | Target / budget |
|---|---|
| Sync commands | claim / assign / transfer / group assign / task transfer: p95 ≤ 1 s, p99 ≤ 2 s end-to-end at the API (one Cedar call ≤ 3 s timeout no retry, ≤ 5 DSQL round trips: load row, eligibility directory reads, one group-scope directory read for the group-aware call sites — the claim's `member_group_ids` — one write transaction including the response owner-label read; zero group-scope reads for callers that do not opt in). One `IsAuthorized` call per request. |
| Sync reads | owner-reporting reads (project detail, group queue, unassigned queue, oversight, my follow-ups, overdue) p95 ≤ 500 ms for a 50-entry page (OM-NFR-11 shape), p95 ≤ 3 s for a 200-entry oversight page (OM-NFR-12 shape). At most **one** batched directory query per page for owner names or group names (two when both kinds are resolved); no per-row lookup. |
| Eligible-target read | p95 ≤ 1 s for a 50-entry page over ≤ 200 directory users: one count query, one page query with the eligibility predicates, one batched group-name query. |
| Group-deletion guard | `DELETE /userGroup/{id}` p95 ≤ 1 s including the forwarded read (1 s connect / 10 s total timeout, no retry); a project-management outage is 503 within the timeout. |
| Live delivery | assignment event → the claimant's open follow-ups or a covered viewer's open project view updates **p95 ≤ 5 s** after commit ("within a few seconds"); third-party queue rows and any undelivered event converge at the delivered fallback of ≤ 30 s (`FALLBACK_POLL_MS`); the outbox sweeper republishes an undelivered event within 1 minute. |
| Decision-time resolution | ≤ 1 DSQL transaction per directory resolution; member/administered groups in one `UNION ALL` query with a literal kind discriminator; target user groups one query; opt-in only, zero extra queries for callers that do not opt in. |
| Expected volumes | showcase: ≤ 50 user groups, ≤ 200 directory users, ≤ 5 members per group, ≤ 100 eligible targets per project, ≤ 50 waiting rows per group queue, ≤ 500 projects, ≤ 20 assignment rules; ≤ 10 assignment writes/min human-driven; ≤ 20 rps sustained, 50 burst (delivered HTTP API throttle). Payloads small (≤ 200 references per write). |
| Availability / fail-closed | serverless, multi-AZ managed services; OM-NFR-20/21 inherited (no new SLO); policy, directory or (for the guard) project-management outage → 503, never allow or partial; Cedar deny → 403; owner change + history + outbox atomic in one transaction. RPO/RTO unchanged (DSQL and DynamoDB managed). |
| Resource budgets | **no new AWS resource**: existing `project-management` and `identity-access` Lambda and HTTP APIs, shared Foundation DSQL cluster, `galaxy-idempotency` DynamoDB table, Verified Permissions store, Cognito pool, EventBridge bus, SQS queue + DLQ, portal-events bridge and AppSync Events API (unchanged), existing CloudFront distributions and WAF ACL, existing SSM parameter. New storage: two typed nullable columns and three indexes on existing tables, one nullable column on `identity_user`, one batched read per owner page; estimate < 1 MB of new table data at showcase volume and idle DSQL cost dominated by the delivered baseline. |
| Cost / idle note | **Idle cost ≈ $0** beyond the delivered baseline. Every service touched is usage-based: Lambda, API Gateway HTTP API, DSQL DPU requests, DynamoDB on-demand, Verified Permissions per request, CloudFront/S3, AppSync Events (connection minutes + messages), SQS, SSM standard parameter. **No hourly-charged or always-on service is added** (no VPC, NAT, ElastiCache, MSK, Kinesis, MQ, RDS, AppSync Event API, no new secret). The delivered WAF web ACL charge (~8 USD/month, ADR-0048, owner-approved) is unchanged. |

### Platform fit (AWS fit)

- **Services used:** the existing `project-management` and `identity-access`
  Lambdas (Python 3.13, arm64) and their API Gateway HTTP APIs; the shared Aurora
  DSQL cluster; the existing DynamoDB idempotency table; the existing Verified
  Permissions policy store (`GalaxyIdentity` static policies and reference schema);
  the existing Cognito user pool (no new group, no new client); the existing
  EventBridge bus, SQS queue/DLQ, portal-events bridge and AppSync Events API and
  authorizer; the existing CloudFront distributions and WAF web ACL; the existing
  SSM parameter; existing CloudFront Functions and response headers policies.
- **No new stack, no new Lambda, no new API, no new queue, no new secret, no new
  M2M identity or audience.**
- **Constraints confirmation (AGENTS.md §7):** every regional resource stays in
  `us-east-2`; no `us-east-1` resource is added (the web ACL is an existing WAF
  API custom resource); no VPC, NAT, VPC-bound service, PrivateLink or cross-Region
  feature; Free-plan services only (no MSK, Kinesis, MQ, ElastiCache, Neptune,
  MemoryDB); no hourly charge (idle ≈ $0); tagging rides the existing aspects
  (`project=galaxy`, `env=dev`, `component=<existing>`); `cdk-nag` clean with no
  new suppression expected (CloudFront behavior addition, response headers
  policy update, SSM read grant, Cedar `CfnPolicy` additions — all delivered
  patterns).
- **DSQL compliance:** additive columns/`CHECK`s/partial indexes with
  `CREATE INDEX ASYNC`, one DDL statement per transaction, no `CREATE TYPE`
  (`text` + `CHECK`), no `jsonb` for filterable fields, UUID keys, parameterized
  SQL only (no f-string or composed SQL), small OCC-retried transactions, one
  transaction per write, `ALTER COLUMN … DROP NOT NULL` as delivered.
- **No banned feature:** no Lambda@Edge (a CloudFront *function* is delivered and
  unchanged), no StackSets, no cross-Region anything.

### Failure recovery

- **Cedar deny** → TMF 403, no change, one denied audit row by the policy helper;
  the Portal shows an access-refused message with reason and correlation id.
- **Policy service outage/timeout** → TMF 503 `PolicyServiceUnavailable`, no change,
  failed audit row; the Portal shows the error with the correlation id and keeps
  the entered form.
- **Identity directory unreachable** → commands 503 before any write (never assign
  unvalidated); owner-reporting reads and the eligible-target list 503; the rule
  path fails safe to unassigned (skipped metric + log). Recovery: retry.
- **Invalid target / non-member / ineligible member** → 400 `InvalidTarget` or
  403 naming the failing condition; owner unchanged; no event; the Portal renders
  the message.
- **Concurrent claim or ownership change** → one winner; the loser re-reads and
  gets 409 `AlreadyClaimed` or `StateConflict`; owner change + history + outbox
  atomic in one transaction; OCC exhaustion after ≤ 5 jittered retries → 503, the
  transaction rolled back and no partial change.
- **Closed project** → 409 `ProjectClosed` after Cedar, before any write.
- **Dangling group target in a rule** (group deleted) → the rule path skips, emits
  `assignment_rule_skipped`, the project stays unassigned in the shared queue;
  project creation succeeds.
- **Group deletion** → owning projects → 409 `GroupOwnsProjects` naming the
  projects, group and its children intact; project-management unreachable → 503
  and nothing deleted; after reassignment the delete runs as delivered (204).
- **Idempotent replay** → the delivered gate returns the stored original response
  and performs no second write; a failed command does not consume its key.
- **Event publish failure** → the command still succeeds (publish after commit);
  the outbox sweeper republishes within one minute; consumers deduplicate on the
  event id; a bridge publish failure is redelivered by SQS then DLQ'd after 5.
- **Live channel not configured or subscription denied** → the Portal shows the
  delivered banner and re-reads at most every 30 s; a viewer who does not cover the
  project's customer is denied the project channel by the delivered authorizer;
  an open third-party queue row converges by the fallback poll.
- **Stale authority** (removed group admin, changed memberships, deleted group) →
  the next request is decided from the current DSQL rows: 403 or an unassigned
  rule skip, never stale access. In particular a member removed from the owning
  group is refused 403 on their next claim of that group's queue (the
  `memberGroups` context is read at decision time, no cache), and a group
  removed from the caller's memberships fails the SQL `ANY(%s)` predicate too
  (ISS-1).
- **Hosting props missing** (a deploy without the live channel address) → the key
  is omitted from the Portal runtime config; the banner and 30 s refresh stand;
  the Studio event hub behavior is only added when the prop is passed.
- **Rollback** → additive migrations and policies; redeploying the previous stack
  versions leaves the new columns and indexes harmlessly in place (see Migration
  Plan).

### Test criteria

A change is verifiably complete when every scenario in
`specs/project-management`, `specs/project-portal`, `specs/identity-access` and
`specs/studio` maps to at least one passing automated test (traceability matrix
in `factory/test-report.md`), lint, type checks, contract lint and
`npx openspec validate assign-projects-through-user-groups --strict` pass, and
line coverage is ≥ 80 % on changed packages. Minimum suites (files per the
proposal's Impact):

- **Contract tests** (Schemathesis + suites): `tests/contract/test_project_management_contract.py`,
  `test_identity_access_contract.py` updated for the additive fields, the new
  paths and the `409`, `test_assign_through_groups.py` new — the
  `ownerGroupId` filter, `targetGroupId` commands (400 on both/neither target),
  `groupQueue` paging headers and `fields=`, `assignmentTarget` one-of-scope and
  search bounds, error `Error` bodies, `401`; WSGI harnesses
  `project_management_wsgi.py`, `identity_wsgi.py`; Redocly lint clean.
- **Unit tests** (`services/project-management/tests`, `services/identity-access/tests`,
  `packages/py-common/tests`): conditional ownership updates for the six
  transitions (none→group, group→group, group→person, person→group, none→person,
  claim from group) including their 409s; history mode and event body per mode;
  the exactly-one-target `CHECK`; rule merge validation; the fail-safe rule path
  with a missing group; display-name precedence (recorded name, email, identifier,
  blank trim); member/administered/target group lookups and the sets-present-even-
  when-empty contract; reserved context keys (dedicated keyword parameters, no
  reserved key via `extra_context`); **the claim permit excludes an assignment
  call (`!(context has targetUserGroups)`): a plain member's assign/transfer on a
  group-owned row is denied while the member's claim and a group admin's
  assignment allow (the `FakePolicyClient` evaluator models the guard, m-5834)**;
  zero extra queries for non-opt-in callers; the deletion-guard client
  (200/404/403/500/timeout mapping, no redirects, response cap); the event bridge
  routing for a group assignment (project channel only) and a claim (project plus
  claimant follow-ups).
- **Security tests** (`tests/security/test_assign_through_groups.py`, updated
  `test_pm_assignment_policy.py`): Cedar matrix — a non-member `customerProjectManager`
  who covers the project's customer claims a project waiting in a group's queue
  → **403**, owner unchanged, no history row, no outbox row, no event (ISS-1); a
  group admin who is not a member cannot claim either → 403; a member claims →
  200 with `owner_group_id` cleared and `owner_user_id` set; two members claiming
  concurrently → one 200 and one 409 `AlreadyClaimed`; an unassigned claim is
  unchanged; a claim on a person-owned project → 409 `AlreadyClaimed`; a
  program manager non-member cannot claim from a group queue; a non-member claim
  refusal names the failing condition in words without the group's identity
  (`Caller is not a member of the user group that owns project '<id>'` — ADV-7,
  keeping ADV-1: no group name, no group id) and the message to a
  non-administrator never names the owning group; **a plain member (not a group
  admin) of the owning group assigning or transferring a group-owned project is
  denied 403 (m-5834 — the claim permit's `!(context has targetUserGroups)` guard
  keeps the member's assign/transfer off it; owner unchanged, no history row, no
  event), while a group admin's assignment and a member's claim still allow;
  group admin non-member target 403, ineligible member 400, outside-the-groups
  403, person-owned 403, removed admin 403 on the next request, group admin
  cannot reassign a task on a group-owned project, non-owner PM transfer 403,
  program manager group-target rule 403, outsider group queue 403 and no
  existence oracle, unauthenticated 401, `internalReadOnly` denied on every
  mutation and on the group queue, queue read grants no project access,
  eligible-target list refuses non-assigners and discloses no roles or direct
  customer assignments, refusal publishes no event, policy/directory outage →
  503, deletion guard 409 / 503 and nothing deleted, M2M token denied on the new
  user routes, no secret in any runtime config or bundle. The group-deletion
  guard's resolved base URL is `https://` on the expected project-management
  execute-api host pattern; anything else is a 503 and no request carrying the
  admin token is sent (ADV-3).
- **Integration tests** (local DSQL subset + dev): `tests/integration/test_assign_through_groups.py`
  — group assignment moves a project between queues; a member claims from a
  group queue and a non-member covering PM's claim is refused 403 with the
  project still waiting in the queue (ISS-1); group admin assigns a member who
  then sees the project in my follow-ups; a group-owned project is absent from
  every user's follow-ups view (the follow-ups query keys on `owner_user_id`)
  while the delivered customer-scoped project collection (the PGM oversight
  view) still lists a group-owned project of a covered customer with the group
  as its owner (`ownerDisplayName` = the group name; the delivered row filter
  is customer-scoped, not owner-scoped — ADV-5); task default on a group-owned
  project is empty; rule to group at creation and skip on a deleted group;
  display names on every owner-reporting read; the deletion guard end-to-end
  against a WSGI project-management stub.
- **Live-channel and hosting tests** (`infra/test/web-hosting-stack.test.ts`,
  `infra/test/portal-events-stack.test.ts`, `tests/e2e/hosted-live-updates.spec.ts`):
  Studio forwards `/tmf-api/event/*` to the event hub origin with the delivered
  uncached behavior and `Authorization` forwarded; Studio runtime config carries
  `VITE_EVENT_HUB_API_BASE_URL: "/"`; Portal runtime config carries
  `VITE_APPSYNC_EVENTS_URL` only when the prop is passed; Portal `connect-src`
  names the Portal origin, sign-in, the documents host and exactly one `wss:` host
  (and none without the prop); no publishing key anywhere; the Portal does not
  forward the event hub path; the delivered bridge routing, channels, authorizer
  and publish key assertions are re-run unchanged; the hosted Portal shows the
  live indicator, no banner, a claim appears live in the claimant's follow-ups,
  a covered viewer's open project view updates live, a third-party queue row
  converges at ≤ 30 s, and a no-address deployment keeps the banner.
- **Infra/stack tests** (`infra/test/project-management-stack.test.ts`,
  `identity-access-stack.test.ts`, `identity-stack.test.ts`): the new Cedar
  action, resource types and permits and the `has`-guards; policy counts; the
  identity-access SSM read grant is the exact ARN and the env names the
  parameter; migrations bundled byte-identically; no new IAM statement for
  route additions beyond the SSM read; `cdk-nag` clean.
- **UI tests** (Vitest + Testing Library, Playwright
  `tests/e2e/project-assignment.spec.ts`, updated
  `tests/e2e/project-portal-pm-workspace.spec.ts`): the demo story — admin picks
  a group from a searchable list, group admin picks a member from a list showing
  display name and groups, the member sees the project in My follow-ups; no
  dialog accepts a typed user or group identifier; pickers show no ineligible
  entry and a no-match shows nothing selectable; owners shown by name; a refusal
  shows the reason and correlation id; group queue view per role (member, group
  admin, admin, no-authority); the browser observes the update without a reload
  for the actor and within the fallback for a third party.
- **Smoke and demo** (`scripts/smoke_assign_through_groups.py`,
  `scripts/seed_pm_assignment_and_checklists.py`,
  `docs/demo/assign-projects-through-user-groups.md`): deployed smoke asserts the
  group assignment, the group-admin assignment, the deletion guard 409 and the
  hosted Portal banner gone; the seed prepares a group with an admin and members
  and a waiting project idempotently.

### For detailed design

Questions the technical designer must answer (HLD leaves these to `## Detailed design`):

1. **Contracts (OpenAPI 3.1, version bumps, generated clients):** exact schemas for
   `GroupQueueEntry`, `AssignmentTargetEntry`, the `groupQueue` and
   `assignmentTarget` collections and their query parameters and caps, the
   additive `CustomerProject`/`ProjectTask`/queue/oversight/follow-ups/overdue
   fields and their `fields=` allow-lists, the `assign`/`transfer` body with
   `targetOwner` xor `targetGroupId`, the `ProjectAssignmentRule` `targetGroupId`
   and nullable `targetUserId`, the user `displayName`/`userGroups` and member
   `displayName`, the `ownerGroupId` filter, every new error response (status,
   `reason`, `message` wording), examples, and rules for naming the target in a
   message without leaking data; AsyncAPI body change; Redocly lint; `packages/api-clients`
   regeneration.
2. **DSQL DDL:** exact migration files and numbers (project-management after
   `0159`, identity-access after `0021`), one DDL statement per file, the `CHECK`
   syntax verified on DSQL (two-column exactly-one and at-most-one; `NOT VALID`
   and `VALIDATE CONSTRAINT`), the partial indexes and the drop of the superseded
   unassigned index, `ALTER COLUMN … DROP NOT NULL`, the byte-identical copies into
   `infra/lambda/project-management-migrations` and `infra/lambda/migrations`, and
   the local DSQL subset check.
3. **Repository and domain SQL:** the exact conditional `UPDATE` statements for
   each mode and target kind (including the in-transaction group existence
   re-check), the history insert, the rule SQL with the two target columns, the
   group queue query and its count, the eligibility count and page queries
   (coverage `EXISTS`, role join, group-name `EXISTS` for the search, admin-only
   group branch), the batched display-name and group-name queries, and the SQL
   constant convention (`test_no_fstring_sql.py`).
4. **Query plan and budgets:** confirm the new and reused indexes serve the group
   queue, the deletion-guard filter and the unassigned queue; page sizes; the
   exact number of DSQL queries per endpoint; how the batched name query behaves on
   an empty page.
5. **Shared helper API (`packages/py-common`):** the signature and SQL of the
   display-name resolution, `member_group_ids`, `target_user_group_ids`,
   `group_names`, group existence, and the policy helper's opt-in parameters and
   reserved keys (how a call site supplies `targetGroup` and requests
   `memberGroups`/`targetUserGroups`), the sets-always-present guarantee, the fail
   mapping (503) and the no-extra-query guard for existing callers.
6. **Cedar texts:** the exact statements for the `GroupQueue` assignment permit,
   the `GroupQueue` read permit (group-named and collection forms, including the
   set-not-empty predicate verified against the deployed Verified Permissions
   engine and the recorded fallback), `GroupTarget` (no permit beyond the
   blanket), `readAssignmentTarget` and its permits, the `has`-guards added to
   `ProjectManagementManageAssignmentRecord` and `ProjectManagementAssignmentRuleScope`;
   schema additions; policy counts and the deploy-time real-Cedar smoke
   assertions.
7. **Handler sequencing and error mapping:** the order of authenticate →
   idempotency → load → authorize (row-derived decision) → closed guard → group
   existence → eligibility guard → transaction → response name resolution →
   publish-after-commit for each route; which 400/403/409/503 each refusal
   returns and whether it calls `record_denial`; the exact refusal message
   wording for each failing condition (inactive, no project-manager role, no
   coverage naming the customer, not a member naming the group, not in an
   administered group's queue, may not transfer, task target is not a person,
   closed, already claimed, group owns projects).
8. **Rule path:** the exact changes to `apply_assignment_rules` (two target kinds,
   the `CHECK`/merge validation, the skip reason dimension for a missing group,
   the actor value, the metric/log fields) and the rule CRUD context for a group
   target (what the handler passes and how reads keep their no-context shape).
9. **Deletion-guard client and stack wiring:** the client module, transport
   injection, timeout/response-cap constants, SSM resolution and caching, the
   environment variable and exact-ARN grant in `identity-access-stack.ts`, the
   `listCustomerProject` filter implementation and its authorization, and the
   bounded message format (ids, names, count, truncation).
10. **Portal and `packages/ui-kit`:** the group-queue view and its query keys and
    invalidation after claim/assign; the picker components reusing the delivered
    `SearchablePicker` for people (with group names) and for groups (admins);
    the fields shown per role; owner-by-name rendering from `ownerDisplayName`;
    refusal rendering with `reason`, `message` and correlation id; the
    no-typed-identifier rule and its tests; the delivered live provider wiring
    unchanged.
11. **Web hosting:** the exact `WebHostingStackProps` additions, the
    `/tmf-api/event/*` behavior entry and origin host extraction, the Studio and
    Portal runtime-config keys, the CSP `connect-src` composition from the live
    channel URL, the no-address path, the CloudFront test assertions, and the
    exact two lines to add to `infra/bin/galaxy.ts` as the last task (with the
    turn-taking note for `tasks.md`).
12. **Observability and verification:** Powertools logs/metrics for the new
    commands (no display names or emails; ids, reasons, correlation id), the
    `assignment_rule_skipped` group reason, X-Ray, smoke-script assertions
    (latency, fail closed, banner gone), and the traceability matrix detail for
    every scenario across the four spec deltas.

## Detailed design

This section resolves the twelve "For detailed design" questions above. Every
table, index, SQL constant, Cedar statement, handler sequence, error wording
and component named here is the buildable specification. Where a point needs a
build-stage verification against the deployed service it is named with its
recorded fallback. Nothing here contradicts the validated requirements or the
HLD decisions D1–D14.

### Contracts

Answers HLD question 1. Three files changed, all additive and version-bumped;
no delivered operation, path, response status, schema field or example was
removed or renamed. ADV-2 is honoured: **no `orderId` filter was added to
`listMilestone`** (neither contract nor design asks for it).

#### `contracts/openapi/project-management.yaml` — 1.5.0 → 1.6.0

- **Schemas (additive):**
  - `CustomerProject`: `ownerGroupId` (uuid|null, readOnly), `ownerGroupName`
    (string|null, readOnly — the owning group's name), `ownerDisplayName`
    (string|null, readOnly — the owner label: directory display name for a
    person, group name for a group, null unassigned). `ownerUserId` description
    now says null when group-owned.
  - `ProjectTask`: `ownerDisplayName` (string|null, readOnly). `owner`
    description: null on an unassigned or group-owned project; ownership is
    always a person.
  - `OverdueTask`, `MyFollowUpProject`, `MyFollowUpTask`: `ownerDisplayName`
    (string|null, readOnly). The oversight view is the delivered scoped
    project/task/overdue reads (`listCustomerProject`, `listProjectTask`,
    `listOverdueTask`), so these fields plus `CustomerProject`/`ProjectTask`
    cover it; no separate oversight resource exists and none is added.
  - **`GroupQueueEntry`** (new): `id`, `href`, `@type` const
    `GroupQueueEntry`, `name`, `description`, `customerExternalId`, `state`
    (`active|closed`), `executionReadiness` (`pending|ready`), `ownerGroupId`,
    `ownerGroupName`, `ownerDisplayName` (equal to `ownerGroupName`),
    `createdDate`, `lastUpdated`; required: `id`, `href`, `@type`, `name`,
    `customerExternalId`, `state`, `ownerGroupId`, `ownerGroupName`,
    `createdDate`. `GroupQueueEntryCollection` array.
  - **`AssignmentTargetEntry`** (new): required `id`, `kind`
    (`person|group`), `displayName`; optional `userGroups` array of
    **`UserGroupNameRef`** (`id`, `name`). `AssignmentTargetEntryCollection`
    array. `id` is the value sent as `targetOwner` (person) or `targetGroupId`
    (group).
  - **`ProjectAssignmentCommand`**: `targetOwner` and `targetGroupId` both
    optional in the schema, payload still closed
    (`additionalProperties: false`); the exactly-one rule is prose plus the
    handler's Pydantic validator (OpenAPI `oneOf` would make `targetOwner`
    optional in the generated client and break existing callers). `targetOwner`
    keeps its person meaning; `targetGroupId` is `format: uuid`.
  - `ProjectTaskTransferCommand`: description only — target is a person; a
    value that resolves to a user group is 400 `InvalidTarget`.
  - `ProjectAssignmentRule`: `targetUserId` and `targetGroupId` both
    `[string, "null"]`; `targetUserId` removed from `required`; description
    states exactly one is set. `ProjectAssignmentRuleCreate`: `targetGroupId`
    added, `targetUserId` optional, `required: [priority, customerExternalId]`.
    `ProjectAssignmentRulePatch`: `targetUserId`/`targetGroupId`
    `[string, "null"]`; description states the merged pair must carry exactly
    one.
- **Paths (additive):**
  - **`GET /tmf-api/projectManagement/v5/groupQueue`** (`listGroupQueue`):
    parameters `CorrelationId`, `Offset`, `Limit`, `GroupQueueEntryFields`,
    `GroupQueueIdFilter` (`groupId`, uuid); 200 `GroupQueueEntryCollection`
    with `X-Total-Count`/`X-Result-Count`/`X-Correlation-Id` and a page
    example; 400/401/403/500/503. Tag `projectAssignment`.
  - **`GET /tmf-api/projectManagement/v5/assignmentTarget`**
    (`listAssignmentTarget`): parameters `CorrelationId`, `Offset`, `Limit`,
    `AssignmentTargetFields`, `CustomerProjectIdFilter`,
    `ProjectTaskIdFilter` (`projectTaskId`), `AssignmentTargetKindFilter`
    (`kind`, enum `[person, group]`, default `person`),
    `AssignmentTargetSearch` (`search`, 1–100 characters); 200
    `AssignmentTargetEntryCollection` with paging headers and two examples
    (`projectPeople`, `groupTargets`); 400/401/403/404/500/503.
- **Extended operations:** `listCustomerProject` gains the `ownerGroupId`
  filter (`OwnerGroupIdFilter`); `claimCustomerProject`,
  `assignCustomerProject`, `transferCustomerProject` descriptions restated;
  `createProjectAssignmentRule`/`patchProjectAssignmentRule`/
  `deleteProjectAssignmentRule` descriptions restated (group target admin-only;
  patch validates the resulting pair); `transferProjectTask` description
  restated. Request examples added: `assignGroup`, `assignMember`,
  `transferGroup`, `ruleGroup`. 200 example `assignedGroup` added to `assign`.
- **Parameters:** new `OwnerGroupIdFilter`, `ProjectTaskIdFilter`,
  `GroupQueueIdFilter`, `AssignmentTargetKindFilter`,
  `AssignmentTargetSearch`, `GroupQueueEntryFields`, `AssignmentTargetFields`.
  Allow-lists extended: `CustomerProjectFields` (+`ownerGroupId`,
  `ownerGroupName`, `ownerDisplayName`), `ProjectTaskFields`
  (+`ownerDisplayName`), `OverdueTaskFields` (+`ownerDisplayName`),
  `ProjectAssignmentRuleFields` (+`targetGroupId`).
  `UnassignedQueueEntryFields` is unchanged — an unassigned project has no
  owner to label.
- **Shared error responses extended (examples + wording):** `BadRequest`
  (adds `assignmentTargetRequired`, `invalidTargetInactive`,
  `invalidTargetNoRole`, `invalidTargetNoCoverage`,
  `invalidTargetGroupUnknown`, `taskTargetNotPerson`,
  `assignmentTargetScopeRequired`, `assignmentTargetGroupOnTask`);
  `Forbidden` (adds `forbiddenNotMemberOfGroup`, `forbiddenOutsideGroups`,
  `forbiddenPersonOwned`, `forbiddenTransferNotOwner`, `forbiddenGroupTarget`,
  `forbiddenQueueOutsider`); `Conflict` (adds `projectClosed`,
  `alreadyClaimed`, `stateConflictOwnershipChanged`); `ServiceUnavailable`
  (adds `directoryUnavailable`). Each example's `reason` is the machine code
  the handler emits and its `message` names the target and the condition
  (see **Error model**).
- **Contract tests:** `tests/contract/test_project_management_contract.py`
  updated for the additive fields/paths; `tests/contract/test_assign_through_groups.py`
  new; WSGI harness `tests/contract/project_management_wsgi.py` extended.

#### `contracts/openapi/identity-access.yaml` — 1.3.0 → 1.4.0

- `User`: `displayName` (string, readOnly) and `userGroups` (array of
  `UserGroupNameRef`; new schema `id`+`name`); description notes role and
  direct customer assignments are never returned.
- `UserGroupMemberRef` and `UserGroupMember`: `displayName` (string, readOnly);
  the `getUserGroup` and `createUserGroupMember` examples show it.
- `getUser`: 200 example `userWithGroups`; description restated.
- `listUser`: description restated (results carry `displayName` and
  `userGroups`; the `search` matches recorded name or email, never the user
  identifier; no role assignments, no direct customer assignments); `search`
  parameter description restated.
- `deleteUserGroup`: description restated with the guard; **new `409`**
  response (reason `GroupOwnsProjects`, message naming the owned projects,
  example `groupOwnsProjects`). The shared `Conflict` response gains the same
  example and wording.
- No other route or schema changed; `/role`, `/userRole`, `/user/{id}`,
  `/user/{id}/deactivate`, `/userGroup` (get/patch/create/list),
  `/userGroupMember`, `/userGroupAuthority`, `/customerAssignment`,
  `/programAssignment`, `/auditEntry`, `/demoCustomer`,
  `/demoCustomerRecord` keep their paths and shapes.

#### `contracts/asyncapi/project-management.yaml` — 1.3.0 → 1.4.0

- `CustomerProjectAssignmentChangeEventBody.assignment`: `previousOwnerGroupId`
  and `ownerGroupId` added (`[string, "null"]`, in `required` together with the
  nullable `previousOwnerUserId`/`ownerUserId`); `ownerUserId` description now
  says null when the new owner is a user group; `actorUserId` description adds
  "or the assignment rule's id for a rule-based assignment". Examples: the
  delivered `claimed` example gains the two null group fields; new
  `groupAssigned` and `claimedFromGroupQueue` examples. Message description,
  channel `customerProjectAssignmentChange` description, the
  `publishCustomerProjectAssignmentChange` operation description and the info
  description bullet restated. **No new channel, message, event type or
  consumer**; all other event types and the `ProjectTaskAssignmentChangeEvent`
  body are unchanged.
- `contracts/asyncapi/event-hub.yaml` and every other contract are untouched.

#### Lint, validation and clients (results of this stage)

| Check | Command | Result |
|---|---|---|
| Project-management OpenAPI | `npx --yes @redocly/cli lint contracts/openapi/project-management.yaml` | valid; 2 warnings — the pre-existing `projectAcceptance` `PATCH`/`DELETE` `operation-2xx-response` warnings present at the base revision, not introduced here |
| Identity-access OpenAPI | `npx --yes @redocly/cli lint contracts/openapi/identity-access.yaml` | valid; 0 warnings |
| Project-management AsyncAPI | `npx --yes @asyncapi/cli validate contracts/asyncapi/project-management.yaml` | valid; 0 errors, 0 warnings, 1 pre-existing info (`asyncapi-latest-version`) |
| OpenSpec | `npx openspec validate assign-projects-through-user-groups --strict` | valid |

`packages/api-clients` regeneration is a build task:
`npm --prefix packages/api-clients run codegen` (script `codegen` →
`node scripts/codegen.mjs`), regenerating `src/generated/project-management.ts`
and `src/generated/identity-access.ts`. The generated types are additive except
`ProjectAssignmentCommand` (`targetOwner` becomes optional in the type; callers
still send it) and `ProjectAssignmentRule.targetUserId` (nullable). No
hand-written API type is added.

### Data model

Answers HLD questions 2, 3, 4 and 5.

#### DSQL migrations — project-management (after `0159`)

One DDL statement per file; the runner records versions and waits on async
index jobs (`CREATE INDEX ASYNC`). Byte-identical copies go into
`infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/sql/`.

| File | Statement |
|---|---|
| `0160_project_customer_project_owner_group_id.sql` | `ALTER TABLE project_customer_project ADD COLUMN owner_group_id uuid;` |
| `0161_ck_project_customer_project_one_owner.sql` | `ALTER TABLE project_customer_project ADD CONSTRAINT ck_project_customer_project_one_owner CHECK (owner_user_id IS NULL OR owner_group_id IS NULL) NOT VALID;` |
| `0162_validate_ck_project_customer_project_one_owner.sql` | `ALTER TABLE ASYNC project_customer_project VALIDATE CONSTRAINT ck_project_customer_project_one_owner;` |
| `0163_idx_project_customer_project_group_queue.sql` | `CREATE INDEX ASYNC idx_project_customer_project_group_queue ON project_customer_project (owner_group_id, created_at) WHERE owner_group_id IS NOT NULL;` |
| `0164_idx_project_customer_project_unassigned_v2.sql` | `CREATE INDEX ASYNC idx_project_customer_project_unassigned_v2 ON project_customer_project (created_at) WHERE owner_user_id IS NULL AND owner_group_id IS NULL;` |
| `0165_drop_idx_project_customer_project_unassigned.sql` | `DROP INDEX idx_project_customer_project_unassigned;` |
| `0166_project_assignment_history_group_owner.sql` | `ALTER TABLE project_assignment_history ADD COLUMN owner_group_id uuid, ADD COLUMN previous_owner_group_id uuid, ALTER COLUMN owner_user_id DROP NOT NULL;` |
| `0167_project_assignment_rule_target_group.sql` | `ALTER TABLE project_assignment_rule ADD COLUMN target_group_id uuid, ALTER COLUMN target_user_id DROP NOT NULL;` |
| `0168_ck_project_assignment_rule_one_target.sql` | `ALTER TABLE project_assignment_rule ADD CONSTRAINT ck_project_assignment_rule_one_target CHECK ((target_user_id IS NOT NULL AND target_group_id IS NULL) OR (target_user_id IS NULL AND target_group_id IS NOT NULL)) NOT VALID;` |
| `0169_validate_ck_project_assignment_rule_one_target.sql` | `ALTER TABLE ASYNC project_assignment_rule VALIDATE CONSTRAINT ck_project_assignment_rule_one_target;` |

Notes and DSQL rules:

- `ADD COLUMN` is nullable (DSQL supports no `NOT NULL`/`DEFAULT` on
  `ADD COLUMN`); `owner_group_id` is null for every existing row, so the
  two-column `CHECK` is satisfied by all existing rows and `VALIDATE CONSTRAINT`
  passes.
- **Two-column `CHECK` verification (build check):** the Aurora DSQL `ALTER
  TABLE` reference lists `ADD table_constraint NOT VALID` with `CHECK
  (expression)` and `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` (the delivered
  `0050`/`0152` and `0031` precedents use both forms; `CHECK (expression)` is a
  general boolean expression over the row). Verified at build against the
  current DSQL documentation and the local DSQL subset before the migration is
  merged. **Recorded fallback if a two-column `CHECK` is refused:** enforce the
  invariant inside the single conditional `UPDATE` (the `WHERE` clause is
  already the invariant) plus a validation read in the same transaction, and
  keep the column pair — recorded as a build-stage check, not a spec change.
- `0165` uses the `DROP INDEX` form (DSQL documents `DROP INDEX` cancels an
  index job and drops the index). **Recorded fallback:** if the runner or the
  local subset refuses the drop, the delivered index
  `idx_project_customer_project_unassigned` stays and is harmless — the new
  unassigned query's predicate is a subset of its rows and the planner may use
  it (the `_v2` index is the efficient one).
- No cross-component foreign key on `owner_group_id` / `target_group_id`
  (same convention as `owner_user_id`); group existence is checked through
  `galaxy_common.directory`.
- `project_task` is unchanged: `owner` is already nullable, so a task created
  on a group-owned project (owner `NULL`) has no owner with no code change
  (D10).
- `identity_user.display_name` is nullable and has **no writer in this change**
  (ADR-0055 decision 6): seeded users keep displaying by email, `pm-noemail` by
  its identifier; tests write the column directly to exercise the precedence.

#### DSQL migrations — identity-access (after `0021`)

| File | Statement |
|---|---|
| `0022_identity_user_display_name.sql` | `ALTER TABLE identity_user ADD COLUMN display_name text;` |

Byte-identical copy into
`infra/lambda/migrations/src/galaxy_migrations/sql/`.

#### Outbox, DynamoDB, consistency

- **Outbox:** the delivered `project_outbox` table is unchanged. The
  `CustomerProjectAssignmentChangeEvent` outbox row is written in the same
  transaction as the conditional ownership update and the
  `project_assignment_history` row (delivered `events.write_project_assignment_change_event`);
  its `payload` `jsonb` now carries the additive `ownerGroupId` /
  `previousOwnerGroupId` and the nullable person owner fields. The delivered
  publish tail and the scheduled sweeper are unchanged (republish within 1
  minute). A rejected command rolls back and writes no outbox row.
- **DynamoDB:** no new table, item or TTL. The delivered `galaxy-idempotency`
  table and principal-scoped `IdempotencyGateway` gate the four commands
  (`claim`, `assign`, `transfer`, task `transfer`); the two new reads
  (`groupQueue`, `assignmentTarget`) take no `Idempotency-Key`. There is no
  callback in this change, so no callback-correlation table is used.
- **OCC hot spots and retry strategy:** the single hot row per project is
  `project_customer_project` (the ownership `UPDATE`). Transactions are small
  and short: in-txn re-load + conditional `UPDATE` + history insert + outbox
  insert + (group target) one `SELECT 1 FROM identity_user_group` + (response
  label) one batched directory read. `galaxy_common.db.transaction` retries
  serialization conflicts (`40001`/`OC000`) with jittered exponential backoff,
  at most 5 attempts; exhaustion is a contained 503 `ServiceUnavailable` and
  the transaction rolled back (no partial change). The rule path's second
  transaction conflict fails safe to unassigned. Read-only transactions (queues,
  lists) do not conflict. `identity_user_group` is read in the assignment
  transaction; a concurrent group deletion touches the group row — the residual
  sub-second write skew is accepted (Risks) and its recovery is reassignment.

#### Query plan and budgets (HLD question 4)

| Query | Index used | Queries per request (DSQL round trips) |
|---|---|---|
| Shared unassigned queue (`WHERE owner_user_id IS NULL AND owner_group_id IS NULL ORDER BY created_at`) | `idx_project_customer_project_unassigned_v2` | 2 (count + page); no name query (no owner) |
| Group queue, `groupId` named (`WHERE owner_group_id = %s ORDER BY created_at`) | `idx_project_customer_project_group_queue` exact seek | 3 (count + page + 1 batched group-name query; 2 when the page is empty) |
| Group queue, caller-scoped (`WHERE owner_group_id = ANY(%s) ORDER BY created_at`) | `idx_project_customer_project_group_queue` | 3 (2 when page empty) |
| Group queue, platform admin (`WHERE owner_group_id IS NOT NULL ORDER BY created_at`) | index scan of `idx_project_customer_project_group_queue` with a bounded sort | 3 (2 when page empty) |
| Deletion-guard / `ownerGroupId` filter (`WHERE owner_group_id = %s`) | `idx_project_customer_project_group_queue` exact seek | 2 (count + page) |
| Active assignment rules (`ORDER BY priority`) | delivered `idx_project_assignment_rule_active` | 1 |
| Owner-reporting read page (project detail/list, tasks, overdue, follow-ups) | delivered project/task indexes | 1 page + ≤ 1 batched person display-name query (`user_id = ANY(%s)`) + ≤ 1 batched group-name query (`id = ANY(%s)`) — the signposted maximum is 3, and 0 name queries for an empty page or a page with no owner of that kind; no per-row lookup |
| Eligible-target list, `kind=person` | `identity_user` unique `user_id`, `identity_user_role` unique `(user_id, role_id)`, `identity_role.name` unique, `identity_customer_assignment` unique `(user_id, customer_key)`, `idx_identity_user_group_member_user`, `idx_identity_user_group_customer_customer` | 1 count + 1 page + 1 batched group-name query for the page (0 when page empty) + authorization directory reads (≤ 2: caller scope, group-authority scope for the group-owned case) — ≤ 5 |
| Eligible-target list, `kind=group` | `identity_user_group.name_normalized` unique | 2 (count + page); no directory read (admin blanket) |
| Claim from a group's queue | `project_customer_project` primary key + the group-ownership index for the in-txn re-read | 1 load + 1 member-group directory query (`member_group_ids`, reused for Cedar `memberGroups` and the SQL `ANY(%s)`) + the caller eligibility reads + 1 write transaction (re-load, UPDATE with the membership predicate, history, outbox, label read) — no separate response-name round trip |

- Page sizes: delivered `Offset`/`Limit` (default 50, max 1000, threat-model
  D-2 convention); eligible-target `search` 1–100 characters (escaped with the
  shared `galaxy_common.directory.escape_like`, bound as `ILIKE %s ESCAPE '\'`,
  case-insensitive). The deletion guard reads
  `fields=id,name&limit=10` so its message is bounded (total from
  `X-Total-Count`).
- The batched search predicate matches the **display-label expression** and the
  names of the groups a person belongs to (`EXISTS` over
  `identity_user_group_member ⋈ identity_user_group`); for a person with a
  recorded name or email the identifier is not part of the expression, so it
  never matches; a user with neither matches by its identifier (its label *is*
  the identifier). Group targets search `identity_user_group.name`.
- Empty page: every batched name/group query short-circuits in the helper
  (`if not ids: return {}` — zero queries), which the tests assert.
- Budgets from the HLD NFRs hold: the reads add at most one batched directory
  query per page (two when both person and group owners are on the page); the
  eligible-target read is 3 SQL queries plus authorization; commands are ≤ 1
  write transaction (including the in-txn label read) plus load, the eligibility
  directory reads, one group-scope directory read for the group-aware call
  sites (the claim resolves `member_group_ids` once, reusing it for Cedar and
  the SQL `ANY(%s)`), and one policy call.

#### Repository and domain SQL (HLD question 3)

All SQL is module-level uppercase constant strings or `select_from`/
`count_from` builder calls, `%s`-bound only; **no f-string or string
concatenation with caller input** (only constants are concatenated, e.g. the
shared display-label constant and optional constant predicate fragments). The
delivered `test_no_fstring_sql.py` convention covers the new modules.

**Project columns:** `_PROJECT_COLUMNS` gains `owner_group_id` (and reads
select it). `_SELECT_PROJECT_BY_ID`, `_SELECT_UNASSIGNED` and
`_COUNT_UNASSIGNED` use the new predicates:

```python
_UNASSIGNED_WHERE = ("owner_user_id IS NULL", "owner_group_id IS NULL")
_COUNT_UNASSIGNED = count_from("project_customer_project", where=_UNASSIGNED_WHERE)
```

**Claim (unassigned or from a group's queue) — one conditional UPDATE:**
the `WHERE` clause carries the membership predicate as well as the owner
predicate (ISS-1 defence in depth: even if a row is reassigned to another group
between the load and the update, the update cannot move a project out of a
group the caller is not a member of):

```sql
UPDATE project_customer_project
SET owner_user_id = %s, owner_group_id = NULL, updated_at = now()
WHERE id = %s AND owner_user_id IS NULL
  AND (owner_group_id IS NULL OR owner_group_id = ANY(%s))
```

Params: `(caller_sub, project_id, caller_member_group_ids)`. The third
parameter is the caller's `identity_user_group_member` group ids, resolved
**once per request** by `galaxy_common.directory.member_group_ids(caller.subject)`
(one query) and reused as the Cedar `member_groups` context for the group-owned
row (the claim permit). Passing `ANY('{}')` (the caller in no group) makes the
group branch false, so only an unassigned row (`owner_group_id IS NULL`) can
match; when the caller is a member of the owning group the loaded branch
`owner_group_id = ANY(member_groups)` matches. A concurrent claim by another
caller, a reassignment to a group the caller is not a member of, or a claim on
a person-owned project (`owner_user_id IS NULL` false) makes the rowcount 0 →
re-read → 409 `AlreadyClaimed` (`Project '<id>' is already owned`). In-txn,
before the update: re-load, `ensure_project_open`. The row's `owner_group_id`
is not otherwise used by the UPDATE: the Cedar decision (group-owned row →
membership of the loaded `owner_group_id`) already refused a non-member 403
before the transaction, so a non-member never reaches the UPDATE and writes no
history row, no outbox row and no event.

**Assign/transfer to a person** (clears group ownership):

```sql
UPDATE project_customer_project
SET owner_user_id = %s, owner_group_id = NULL, updated_at = now()
WHERE id = %s AND state = 'active'
  AND ((owner_user_id IS NULL AND owner_group_id IS NULL)
       OR owner_user_id = %s OR owner_group_id = %s)
```

Params: `(target_owner, project_id, loaded_owner_user_id, loaded_owner_group_id)`.

**Assign/transfer to a group** (clears person ownership):

```sql
UPDATE project_customer_project
SET owner_group_id = %s, owner_user_id = NULL, updated_at = now()
WHERE id = %s AND state = 'active'
  AND ((owner_user_id IS NULL AND owner_group_id IS NULL)
       OR owner_user_id = %s OR owner_group_id = %s)
```

Params: `(target_group_id, project_id, loaded_owner_user_id, loaded_owner_group_id)`.
A rowcount of 0 re-reads and raises 409 `StateConflict` ("ownership changed
concurrently; re-submit"). Inside the same transaction, before the update, the
group existence re-check runs on the same connection:

```python
# galaxy_common.directory.group_exists_in(conn, group_id)
_SELECT_GROUP_EXISTS = "SELECT 1 FROM identity_user_group WHERE id = %s"
```

False → roll back and raise 400 `InvalidTarget` (`User group '<id>' does not
exist`).

**History insert** (one row per mode, in the same transaction):

```sql
INSERT INTO project_assignment_history
  (customer_project_id, previous_owner_user_id, previous_owner_group_id,
   owner_user_id, owner_group_id, mode, actor_user_id, acted_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
```

Previous pair from the loaded row; new pair one of `(caller, None)`,
`(target_owner, None)`, `(None, target_group_id)`; `mode` one of
`claim|assign|transfer|rule`; `acted_at = now()` from the transaction.

**Rules:** `_RULE_COLUMNS` gains `target_group_id`; `_SELECT_ACTIVE_RULES`,
`_SELECT_RULE_BY_ID` select it; the insert/update carry both target columns:

```sql
INSERT INTO project_assignment_rule
  (id, priority, customer_external_id, target_user_id, target_group_id, active)
VALUES (%s, %s, %s, %s, %s, %s)

UPDATE project_assignment_rule
SET priority = %s, customer_external_id = %s, target_user_id = %s,
    target_group_id = %s, active = %s, updated_at = now()
WHERE id = %s
```

The rule CRUD's Pydantic validator enforces exactly one target on create and
on the merged patch result, and the DB `CHECK` is the backstop.

**Group queue (count + page + batched group names):**

```python
_GROUP_QUEUE_ALL_WHERE = ("owner_group_id IS NOT NULL",)
_GROUP_QUEUE_SCOPED_WHERE = ("owner_group_id = ANY(%s)",)
_GROUP_QUEUE_ONE_WHERE = ("owner_group_id = %s",)
# select_from(_PROJECT_COLUMNS, "project_customer_project", where=…,
#             order_by=("created_at ASC", "id ASC"), limit_offset=True)
# count_from("project_customer_project", where=…)
```

and the batched group names for the page's distinct `owner_group_id`s:
`galaxy_common.directory.group_names(ids)` →
`SELECT id, name FROM identity_user_group WHERE id = ANY(%s)`. A missing group
row (should not occur while it owns a project) falls back to the identifier as
the label.

**Deletion-guard filter / `ownerGroupId` filter on `listCustomerProject`:**
the delivered collection query gains an optional constant predicate
`owner_group_id = %s` (composed from constants only) and the matching count;
the delivered PM row filter and `readProjectData` authorization are unchanged.
The guard sends `fields=id,name&limit=10`.

**Eligible-target SQL (kind=person, project):**

```python
_DISPLAY_NAME_SQL = (
    "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
)
_ELIGIBLE_PERSON_WHERE = (
    "u.status = 'active' "
    "AND EXISTS (SELECT 1 FROM identity_user_role ur "
    "JOIN identity_role r ON r.id = ur.role_id "
    "WHERE ur.user_id = u.user_id AND r.name = 'customerProjectManager') "
    "AND (EXISTS (SELECT 1 FROM identity_customer_assignment ca "
    "WHERE ca.user_id = u.user_id AND ca.customer_key = %s) "
    "OR EXISTS (SELECT 1 FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = u.user_id AND c.customer_key = %s))"
)
_ELIGIBLE_PERSON_GROUP_PREDICATE = (
    " AND EXISTS (SELECT 1 FROM identity_user_group_member gm "
    "WHERE gm.user_id = u.user_id AND gm.group_id = %s)"
)
_ELIGIBLE_PERSON_SEARCH_PREDICATE = (
    " AND (" + _DISPLAY_NAME_SQL + " ILIKE %s ESCAPE '\\' "
    "OR EXISTS (SELECT 1 FROM identity_user_group_member sm "
    "JOIN identity_user_group g ON g.id = sm.group_id "
    "WHERE sm.user_id = u.user_id AND g.name ILIKE %s ESCAPE '\\'))"
)
# count:  "SELECT count(*) FROM identity_user u WHERE " + WHERE (+ fragments)
# page:   "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name
#          FROM identity_user u WHERE " + WHERE (+ fragments)
#          + " ORDER BY display_name ASC, u.user_id ASC LIMIT %s OFFSET %s"
```

- `_ELIGIBLE_PERSON_GROUP_PREDICATE` is appended only for a group-owned
  project read by the owning group's administrator (target group = owner group).
- `_ELIGIBLE_PERSON_SEARCH_PREDICATE` is appended only when `search` is
  present; the pattern is `%{escape_like(search)}%` where **`escape_like` is the
  one shared helper in `packages/py-common/src/galaxy_common/directory.py`**
  (`escape_like(value: str) -> str`: escapes `\`, `%`, `_`; exported in
  `__all__`; the local copy in `services/identity-access/.../users.py` is
  replaced by an import from `galaxy_common.directory`, behaviour unchanged —
  ADV-2). The escaped pattern is bound as a parameter; the SQL constant carries
  `ILIKE %s ESCAPE '\'`, so the pattern is never composed into SQL text and
  both components share one escaping rule.
- Parameters in order: project customer twice, optional group id, optional
  search pattern twice, `limit`, `offset`. (SQL text is composed from constants
  only; the repository binds parameters positionally.)
- Task targets:

```python
_ELIGIBLE_TASK_WHERE = "u.status = 'active' AND u.user_id <> COALESCE(%s, '')"
```

  (the task's current owner, or `None` → `''`, excludes the current owner;
  plus the same optional search predicate with `ESCAPE '\'`). Active users only
  — no role or coverage condition.
- Group targets (`kind=group`, platform admin only):

```python
# count: "SELECT count(*) FROM identity_user_group g"
#        (+ optional " WHERE g.name ILIKE %s ESCAPE '\\'")
# page:  "SELECT g.id, g.name FROM identity_user_group g"
#        (+ optional " WHERE g.name ILIKE %s ESCAPE '\\'")
#        + " ORDER BY g.name_normalized ASC, g.id ASC LIMIT %s OFFSET %s"
```
- Batched group names for the eligible person page:
  `galaxy_common.directory.group_names_for_users(ids)`:
  `SELECT m.user_id, g.id, g.name FROM identity_user_group_member m JOIN identity_user_group g ON g.id = m.group_id WHERE m.user_id = ANY(%s) ORDER BY m.user_id, g.name_normalized ASC, g.id ASC`
  (empty page → no query).

**Batched owner display names (owner-reporting reads):**

```python
# galaxy_common.directory.display_names(ids)
_SELECT_DISPLAY_NAMES = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE u.user_id = ANY(%s)"
)
# galaxy_common.directory.group_names(ids)
_SELECT_GROUP_NAMES = "SELECT id, name FROM identity_user_group WHERE id = ANY(%s)"
```

One query for all distinct person owner ids on the page, one for all distinct
group owner ids (each only when non-empty); the resource mapper falls back to
the identifier when a directory row is absent (total resolution). Both run on
the same DSN connection as the page query (one read transaction), and a
directory failure propagates as 503.

#### Shared helper API — `packages/py-common` (HLD question 5)

**`galaxy_common.directory` (additive; delivered functions unchanged):**

| Function | Signature | SQL / behaviour |
|---|---|---|
| `DISPLAY_NAME_SQL` | constant (alias `u`) | `COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)` — the single SQL expression; `u` alias convention documented |
| `display_name` | `(recorded: str \| None, email: str \| None, user_id: str) -> str` | Python mirror: trimmed non-blank recorded name, else trimmed non-blank email, else `user_id` (never fabricates an email) |
| `member_group_ids` | `(user_id: str, provider=None) -> list[str]` | `SELECT group_id FROM identity_user_group_member WHERE user_id = %s`; own read transaction; raises on failure |
| `target_user_group_ids` | `(user_id: str, provider=None) -> list[str]` | same query/constant for a **target** user; documented alias over the one query so no second SQL implementation exists |
| `group_authority_scope` | `(user_id: str, provider=None) -> tuple[list[str], list[str]]` | one `UNION ALL` query with a literal kind discriminator: `SELECT group_id, 'member' FROM identity_user_group_member WHERE user_id = %s UNION ALL SELECT group_id, 'admin' FROM identity_user_group_admin WHERE user_id = %s` → `(member_ids, admin_ids)` |
| `group_exists` | `(group_id: str, provider=None) -> bool` | `SELECT 1 FROM identity_user_group WHERE id = %s` (own transaction; pre-transaction existence check) |
| `group_exists_in` | `(conn: Executor, group_id: str) -> bool` | same statement on the caller's open connection (in-transaction re-check) |
| `group_names` | `(group_ids: Sequence[str], provider=None) -> dict[str,str]` | `SELECT id, name FROM identity_user_group WHERE id = ANY(%s)`; empty input → `{}` with **no query** |
| `display_names` | `(user_ids: Sequence[str], provider=None) -> dict[str,str]` | `SELECT u.user_id, <DISPLAY_NAME_SQL> FROM identity_user u WHERE u.user_id = ANY(%s)`; empty → `{}` no query; missing rows omitted |
| `group_names_for_users` | `(user_ids: Sequence[str], provider=None) -> dict[str, list[tuple[str,str]]]` | the eligible-target page query above; empty → `{}` no query |
| `escape_like` | `(value: str) -> str` | the one shared `LIKE` escaping helper (ADV-2): escapes `\`, `%`, `_` so the caller binds `%{escape_like(search)}%` as a parameter to `ILIKE %s ESCAPE '\'`; `services/identity-access/.../users.py` imports it instead of keeping its local copy |

Every helper is fail-closed by construction (a missing row returns `False`/an
empty result; an infrastructure error propagates so the caller maps it to 503
`ServiceUnavailable`). No helper swallows an exception.

**`galaxy_common.policy.authorize` (additive, opt-in):** two new parameters
beside the delivered keyword-only parameters (`target_customer`,
`target_customers`, `target_group`, `group_authority`,
`group_authority_scope`, `extra_context`, `directory_scope`):

```python
member_groups: Sequence[str] | None = None,
target_user_groups: Sequence[str] | None = None,
```

- `member_groups` not `None` → `context["memberGroups"] = {"set": [{"string": g} for g in member_groups]}`
  — a Cedar **set present even when empty**.
- `target_user_groups` not `None` → `context["targetUserGroups"]` — same set
  encoding, present even when empty.
- **Reserved keys are supplied only through the dedicated keyword parameters**
  (`assignedCustomers` via the caller's assignments, `supervisedPMs` via
  supervision resolution, `targetCustomer`/`targetCustomers` via
  `target_customer`/`target_customers`, `targetGroup` via **`target_group=`**,
  `administeredGroups` via `group_authority`/`group_authority_scope`,
  `memberGroups` via `member_groups`, `targetUserGroups` via
  `target_user_groups`). `extra_context` carries **only non-reserved keys** —
  `targetOwner` (the delivered `ProjectRecord` assignment and task decisions),
  `targetUserId` (the delivered rule-scope permit), `environment` where
  required. A reserved key in `extra_context` raises `ValueError` before any
  Verified Permissions call or audit write (delivered guard; `memberGroups`,
  `targetUserGroups`, and the delivered `targetGroup` are all in
  `_RESERVED_CONTEXT_KEYS` — never pass them via `extra_context`; m-5733).
- Defaults (`None`) leave the Cedar context **byte-identical** to the delivered
  helper and run **zero extra queries** — asserted by a py-common test that
  stubs the directory.
- Fail mapping: the new keys are supplied already resolved, so this helper runs
  no directory read for them; the call site's resolution runs through
  `galaxy_common.directory` in the delivered search-per-request pattern and a
  failure takes the delivered fail-closed path (`request.unavailable` audit →
  TMF 503 `PolicyServiceUnavailable`). (The call site resolves the group scopes
  before `authorize`, catching a directory error and mapping it to 503
  `ServiceUnavailable`, the same mapping the reads use.)
- Call-site rule: resolve group scopes **once per request** via
  `group_authority_scope(caller)` (one query) and `target_user_group_ids(target)`
  (one query when a target person exists); pass `member_groups`,
  `group_authority_scope`, `target_group`, `target_user_groups`.
  - **Claim:** resolve `member_group_ids(caller.subject)` once (one query) and
    reuse the result as the bound `ANY(%s)` parameter of the claim `UPDATE`;
    pass `member_groups` (and `target_group = owner_group_id`) to Cedar **only
    when the loaded row is group-owned** (the claim permit). Unassigned and
    person-owned rows keep no opt-in context.
  - **Assign/transfer to a person on a group-owned row:** `member_groups` (set
    present even when empty, as part of the same resolved scope), the caller's
    `group_authority_scope`, `target_group = owner_group_id` and the target's
    `target_user_groups`.
  - **Group-owned `assignmentTarget` read (group admin):**
    `group_authority_scope(caller)` → `member_groups`, `group_authority_scope`,
    `target_group = owner_group_id`, action `readAssignmentTarget`.
  - **Group-queue read:** `group_authority_scope(caller)` → `member_groups`,
    `group_authority_scope`, and `target_group` when `groupId` is named.
  - **Rule CRUD:** a group-target rule passes the delivered dedicated
    `target_group=target_group_id` parameter and no `targetUserId` (never
    `extra_context` — `targetGroup` is reserved; see Rule path below); a
    person-target rule keeps `extra_context={"targetUserId": target}`.
  - Every other call site (delivered reads, task transfer, `kind=group`) passes
    none of the new parameters and keeps a byte-identical context with zero
    extra queries; the rule CRUD's group target uses the delivered
    `target_group=` parameter (not a new parameter) as above.

### Workflows

There is **no Lambda Durable Function, no durable execution, no callback,
wait-for-condition, sagas, compensation, PONR, jeopardy timer or rollover guard
in this change**: the four commands and the two reads stay synchronous REST
(ADR-0052/ADR-0055 decision 11), and the rule path runs after the delivered
creation commit. The flows below are the synchronous sequences; the state
transition is the single ownership change `none|group|person → group|person`
with the conditional `UPDATE` as the invariant.

#### Common command envelope (HLD question 7)

Order for `claim`, `assign`, `transfer`, task `transfer` — the answer to "which
handler step, which status, which audit":

1. **Authenticate** (`tmf_handler` + Cognito JWT authorizer): missing/invalid →
   401 (`MissingToken`/`InvalidToken`/`ExpiredToken`/`InvalidTokenType`/
   `InvalidAudience`).
2. **Idempotency** (`Idempotency-Key` required; delivered principal-scoped
   `IdempotencyGateway`): absent → 400 `MissingIdempotencyKey`; replay → the
   stored original status and body, no second write; a refused command does
   not consume the key.
3. **Boundary validation** (closed Pydantic models, `extra="forbid"`, UUID path
   id): malformed input → 400 `InvalidInput` naming the field; `targetGroupId`
   not a UUID → 400 `InvalidInput`; both targets present or neither → 400
   `InvalidInput` (`Exactly one of targetOwner or targetGroupId is required`);
   blank target → 400 `InvalidInput`.
4. **Load the row** (project; task+project for task transfer): absent → 404
   `NotFound` (the delivered accepted existence oracle).
5. **Authorize** (Cedar fail closed, `galaxy_common.policy.authorize`), decision
   **selected from the loaded row**:
   - **claim** → decision from the loaded row (ISS-1):
     - **unassigned** row or **person-owned** row → `manageProjectAssignment` on
       **`UnassignedQueue`** (role-only; delivered DEPLOY-09 — a staggered loser
       that loads a now-owned row still reaches the conditional update and its
       409 `AlreadyClaimed`), `target_customer` = row customer;
     - **group-owned** row → `manageProjectAssignment` on **`GroupQueue`** with
       `targetGroup = owner_group_id` and `member_groups` = the caller's
       memberships resolved once for the request (a Cedar set present even when
       empty; the `GroupQueue` **claim permit** requires
       `memberGroups.contains(targetGroup)`). A non-member who covers the
       customer — and a group administrator who is not a member — is a Cedar
       deny → 403 by absence of the permit: owner unchanged, no history row, no
       outbox row, no event. The `GroupQueue` assignment permit is not matched
       for a claim because the claim call passes no `target_user_groups`;
       `adminFullAccess` still allows a platform admin (admin authority is not
       narrowed — a platform admin may already assign any project to any
       eligible person including themselves, and the eligibility guard still
       applies to the admin as the claimant); `target_customer` = row customer.
   - assign/transfer with `targetOwner`:
     - unassigned row → `manageProjectAssignment` on **`UnassignedQueue`**
       (delivered role set);
     - person-owned row → `manageProjectAssignment` on **`ProjectRecord`** with
       `targetOwner` = `owner_user_id` (delivered owning-PM / supervising-PGM
       permits; `has`-guarded; `targetOwner` is a **non-reserved** key passed
       through `extra_context` as delivered);
     - **group-owned row** → `manageProjectAssignment` on **`GroupQueue`** with
       `targetGroup` = `owner_group_id` (the dedicated `target_group=`
       parameter, never `extra_context`), `member_groups` (caller),
       `group_authority_scope` (caller's administered groups),
       `target_user_groups` = the target person's groups. No `targetOwner` is
       passed for a group-owned row (the delivered `ProjectRecord` permit's
       `has`-guard makes an omitted key a deny, not a Cedar error).
   - assign/transfer with `targetGroupId` (any row) →
     `manageProjectAssignment` on **`GroupTarget`** — no permit beyond
     `adminFullAccess`; no group context needed.
   - task transfer → `manageProjectAssignment` on **`ProjectRecord`** with
     `targetOwner` = project `owner_user_id` when present, via `extra_context`
     (non-reserved; omitted for a group-owned or unassigned project → the guard
     denies non-admins; admin rides the blanket).
   - **Context mechanism (all cases):** every reserved key
     (`targetGroup`, `memberGroups`, `targetUserGroups`, `administeredGroups`,
     `targetCustomer`/`targetCustomers`, `assignedCustomers`, `supervisedPMs`)
     is supplied through the dedicated `authorize()` keyword parameters
     (`target_group=`, `member_groups=`, `target_user_groups=`,
     `group_authority_scope=`, `target_customer=`); `extra_context` carries only
     the non-reserved keys `targetOwner` and `targetUserId`. No reserved key is
     ever placed in `extra_context` — it raises `ValueError` before any VP call
     or audit write (m-5733).
   - Result: deny → 403 `Forbidden` with the message chosen from the resolved
     context (below); VP outage/timeout → 503 `PolicyServiceUnavailable`.
     **`record_denial`:** the policy helper already writes the `denied` /
     `failed` audit row before raising; the handler's 403 message override runs
     after that and writes no second row.
6. **Closed guard** (after Cedar, before any write): `ensure_project_open(row)`
   → 409 `ProjectClosed` (`Project '<id>' is closed and cannot be modified`).
7. **Group existence** (only for `targetGroupId`):
   `directory.group_exists(target_group_id)` before the transaction — false →
   400 `InvalidTarget` (`User group '<id>' does not exist`); directory failure →
   503 `ServiceUnavailable`; no write.
8. **Eligibility guard:**
   - person target: active → `customerProjectManager` role hold → effective
     coverage (direct ∪ group) of the project's customer, each reported with
     its own message; any failure → 400 `InvalidTarget`; directory failure →
     503 `ServiceUnavailable` (`The identity directory is unreachable; the
     assignment target cannot be validated`).
   - claim: the same guard on the caller — after Cedar, so a non-member of an
     owning group was already refused 403 and never reaches the guard; a member
     whose effective coverage (direct ∪ the owning group's covered customers)
     covers the project's customer passes; a member who does not cover it gets
     400 `InvalidTarget` naming the customer.
   - group target: **no** eligibility/coverage test (m-5231 — any existing
     group).
   - task transfer: the target is parsed as a UUID and, if it is an existing
     user group (`directory.group_exists`), refused **first** with 400
     `InvalidTarget` (`User group '<id>' is not a person; a task can only be
     assigned to a person`); otherwise the delivered active-user check → 400
     `InvalidTarget` (`User '<id>' is not an active user`).
9. **One DSQL transaction** (OCC-retried): re-load + open guard in-txn; (group
   target) `group_exists_in` → false → 400 `InvalidTarget`; the conditional
   `UPDATE` (above); rowcount 0 → re-read → claim: 409 `AlreadyClaimed`
   (`Project '<id>' is already owned`); assign/transfer: 409 `StateConflict`
   (`Project '<id>' ownership changed concurrently; re-submit`); insert the
   history row; insert the outbox event row; resolve the **response owner
   label** on the same connection (one batched `display_names` or
   `group_names` query — a directory failure rolls the transaction back to 503
   `ServiceUnavailable`, owner unchanged); commit.
10. **Publish after commit** (`events.publish_rows`): a publish failure never
    fails the command; the outbox sweeper republishes within 1 minute.
11. **Respond 200** with the refreshed `CustomerProject` / `ProjectTask`
    carrying the owner fields and `ownerDisplayName`/`ownerGroupName`.

A handler-side 400/409 refusal (`InvalidTarget`, `ProjectClosed`,
`AlreadyClaimed`, `StateConflict`, `GroupOwnsProjects`, `InvalidInput`) does
**not** call `record_denial`: it logs one structured warning (operation,
resource ids, reason, correlation id — never names or emails), writes no
history/outbox row and changes no owner. Only a Cedar deny or a policy/directory
outage is audited by the policy helper.

The 403 message is chosen by a handler-side `_denial_message(...)` helper from
the context already resolved (the denial itself comes from Cedar; the helper
takes the already-resolved `administeredGroups`, `targetGroup`, the loaded row,
the target user and the target user's groups — it does not re-read the
directory). **Message selection rule (ADV-1, with ADV-7):**
- A message that **names** a user group — the owning group's name or the named
  target group's name — is emitted only when the caller's resolved authority
  contains that group, i.e. the caller's `administeredGroups` (from
  `group_authority_scope(caller)`) contains the `targetGroup` in question.
  Otherwise the generic `Access denied by policy` is returned, so a
  non-administrator never learns a group's name or whether a specific group
  exists.
- A message that names only the failing condition in words and the project or
  task id the caller already loaded — **no group name, no group id** — is safe
  for any caller and is emitted for every caller. In particular the **claim
  refusal on a group-owned project (ADV-7, ISS-1)** says `Caller is not a member
  of the user group that owns project '<id>'`: it names the failing condition
  in words without the owning group's identity, satisfying ADV-1 and the spec's
  "the message names the target and the condition in words".
- The "outside the caller's groups' queues" and "person-owned project" messages
  are emitted when the caller administers at least one group
  (`administeredGroups` non-empty); they name the caller, not the owning group.

| Case (Cedar deny) | 403 `message` |
|---|---|
| **claim of a project owned by a user group (ISS-1)** — a non-member, or a group admin who is not a member | `Caller is not a member of the user group that owns project '<id>'` (ADV-7; no group name or id; emitted for any caller) |
| a claim denied on an unassigned or person-owned row (a caller without the role set) | generic `Access denied by policy` |
| group admin names a person who is not a member of the owning group (only when `administeredGroups` contains `targetGroup` — the caller administers the group) | `User '<target>' is not a member of user group '<group name>'` |
| a caller who administers at least one group acts on a project outside their groups' queues (the owning group is not in `administeredGroups`; owning group not named) | `Project '<id>' is not in the queue of a user group '<caller>' administers` |
| a caller who administers at least one group acts on a person-owned project (owning group not applicable; not named) | `Project '<id>' is owned by a person, not by a user group '<caller>' administers` |
| non-admin names a group target (only when `administeredGroups` contains the named `targetGroup`; otherwise generic) | `Assigning a project to user group '<group name>' requires the admin role` |
| transfer by a caller who neither owns nor oversees the project (person-owned row) | `<caller> may not transfer a project it does not own or oversee` |
| caller may not read a group queue (no group named) | `Caller is not a member or administrator of any user group` |
| caller names a group queue they do not belong to / administer | `Caller is not a member or administrator of that user group` |
| caller may not list eligible targets for the project/task | `Caller may not assign or transfer project '<id>'` (or task `'<id>'`) |
| anything else | delivered `Access denied by policy` |

The message wording is asserted by the security tests
(`tests/security/test_assign_through_groups.py`, task 9.3) and matches the
contract `Forbidden` examples (`forbiddenClaimNonMember`,
`forbiddenNotMemberOfGroup`, `forbiddenOutsideGroups`, `forbiddenPersonOwned`,
`forbiddenGroupTarget`, `forbiddenTransferNotOwner`, `forbiddenQueueOutsider`).
In particular a non-member probing a group-owned project by claim gets the
ADV-7 message, which does not reveal the group's name or id (ADV-1).

#### Rule path — `apply_assignment_rules` (HLD question 8)

- Runs after the project-creation transaction commits (delivered); **fail-safe**
  (never raises into the creator, never blocks creation).
- Load active rules ordered by `priority` (`_SELECT_ACTIVE_RULES` with
  `target_group_id`); first match on `customer_external_id`; none →
  `assignment_rule_skipped{reason=noRuleMatch}`.
- **Person target** (`target_user_id` not null): delivered validation (active
  PM + coverage) — skipped `targetNotActivePm` / `targetNotCovering` /
  `targetLookupFailed`; then the group-clear conditional assign in transaction
  2 (mode `rule`).
- **Group target** (`target_group_id` not null): `directory.group_exists`
  (no membership or coverage check — m-5231); missing → **new skip reason
  `targetGroupMissing`** (added to the pinned reason list: `noRuleMatch`,
  `targetNotActivePm`, `targetNotCovering`, `targetGroupMissing`,
  `targetLookupFailed`, `assignmentConflict`) + the `assignment_rule_skipped`
  metric and one warning log (`reason=targetGroupMissing`, project id,
  customer, rule id); directory error → `targetLookupFailed`; then the
  group-owning conditional assign (previous pair `(None, None)`) in
  transaction 2 with an in-txn `group_exists_in` re-check — false → skip
  `targetGroupMissing` (rolls back).
- Actor: **`actor_user_id = str(rule["id"])`** for both target kinds
  (ADR-0055 decision 7 and HLD D8; the delivered person-rule path recorded the
  target user id — this change records the rule id). The bridge does not read
  `actorUserId`, and the event contract's `actorUserId` description now names
  both. The delivered integration test
  `tests/integration/test_pm_assignment_target_coverage.py` asserts the old
  rule-mode actor at line 472 (`history[0]["actor_user_id"] == PM_CALLER.subject`)
  and is updated **in this change** (test-engineer) to assert the seeded rule id
  exactly — `r0000000-0000-4000-8000-000000000001` for the priority-1 rule that
  test seeds. `mode = "rule"`; the event carries the group or person owner pair.
- Conflict (rowcount 0, the project was claimed concurrently) → skip
  `assignmentConflict`; publish-after-commit wrapped so a publish error never
  fails creation.
- Rule CRUD context: `_authorize_rule_values(customer, target_user_id,
  target_group_id, rule_id)`:
  - a **person target** passes `extra_context={"targetUserId": target}`
    (delivered, byte-identical — `targetUserId` is a non-reserved context key);
  - a **group target** passes the **dedicated `target_group=target_group_id`
    keyword parameter** of `galaxy_common.policy.authorize()` (it adds
    `context["targetGroup"]`) and **no `targetUserId`**. `targetGroup` is in
    `_RESERVED_CONTEXT_KEYS`, so it must **never** be passed through
    `extra_context`: `authorize()` raises `ValueError` before any Verified
    Permissions call or audit write (m-5733). The delivered PGM permit's new
    `context has targetUserId` guard then fails → PGM 403; admin rides
    `adminFullAccess` (which reads no context).
  `patch` loads the rule, merges the body, validates the **resulting pair**
  (exactly one → else 400 `InvalidInput`), and authorizes on the resulting
  customer + resulting target (dedicated `target_group=` for a group result,
  `extra_context={"targetUserId": …}` for a person result); `delete` authorizes
  on the stored row; reads keep the delivered no-context call.

#### Deletion-guard flow — `DELETE /userGroup/{id}` (HLD question 9)

1. Authenticate; `Idempotency-Key`; validate the group id UUID.
2. Authorize `manageUserGroup` on `UserGroup` (delivered admin blanket) **before
   any load**; non-admin 403 `Forbidden`.
3. Load the group (404 unknown group for an admin).
4. Resolve the base URL: SSM `GetParameter` for the parameter named by the
   environment variable `GALAXY_PM_API_ENDPOINT_PARAMETER`
   (`/galaxy/<env>/project-management/api-endpoint`); missing env var / SSM
   error → 503 `ServiceUnavailable`, nothing deleted. The parameter is read,
   never written (the project-management stack stays its sole writer).
   **Validate the resolved value before any token is sent (ADV-3):** it must be
   exactly an `https://` URL whose host matches the expected project-management
   execute-api host pattern for the region every Galaxy resource lives in —
   `^https://[0-9a-z]{10}\.execute-api\.us-east-2\.amazonaws\.com/?$` (API
   Gateway's API-id host), with no userinfo, no port, no path beyond an optional
   trailing slash, no query and no fragment (the client appends
   `/tmf-api/projectManagement/v5/customerProject`). A value that is not
   `https://` or does not match the pattern is refused: 503 `ServiceUnavailable`
   (`The policy configuration is unavailable`), nothing deleted, **no request
   is made and the admin's bearer token is never sent to any host**, one error
   log carrying the parameter name and the correlation id (never the token or
   the malformed value). Only a validated value is cached per execution
   environment (module-level cache, first call per cold start).
5. Forwarded-token read (new module
   `services/identity-access/src/identity_access/project_management_client.py`,
   injectable transport with a default on `urllib.request` — no new
   dependency, the delivered `events.py` transport precedent):
   `GET {base}/tmf-api/projectManagement/v5/customerProject?ownerGroupId=<uuid>&fields=id,name&limit=10`
   with `Authorization: Bearer <the caller's forwarded access token>`,
   `X-Correlation-Id` = the request's correlation id, and `traceparent`
   propagated. Client constants: connect timeout 1 s, total timeout 10 s,
   response body cap 256 KiB, `allow_redirects=False` (no redirect following),
   no retries, closed parsing (only `id`, `name`, the `X-Total-Count` header
   are extracted), the token never logged and never placed in an error
   message. The URL contains only the fixed base and the group UUID (no
   request-supplied URL; the SSRF surface is a fixed host).
6. Result mapping:
   - 200 and `X-Total-Count` 0 (empty list) → proceed to the delete.
   - 200 and non-empty → **409 `GroupOwnsProjects`**, message bounded:
     `User group '<name>' owns projects: <id1> (<name1>), <id2> (<name2>)[, and N more]`
     — at most 10 projects listed, each name truncated to 120 characters,
     `N = total − listed` from `X-Total-Count`; nothing deleted, the caller
     may reassign and retry. No `record_denial` (not a policy denial), one
     warning log (group id, count, correlation id).
   - any other status (401/403/404/5xx), timeout, connection error, malformed
     body → **503 `ServiceUnavailable`** (`The project-management service is
     unreachable; the user group was not deleted`), nothing deleted.
7. Empty result → the delivered delete transaction unchanged (children then
   group row + one audit entry in one transaction); the guard's read is
   immediately before it (the sub-second write-skew window against a concurrent
   assignment is accepted and flagged for the threat model).

### Handlers

Every handler stays thin: parse → call the domain service → map the result.

| Entry point (Lambda → route) | Trigger | Input / output | Domain service | Authorization | Idempotency | Events emitted |
|---|---|---|---|---|---|---|
| `project-management` router: `listGroupQueue` → `GET /groupQueue` | HTTP API, Cognito JWT | query `offset`,`limit`,`fields`,`groupId` → `GroupQueueEntryCollection` | `domain.assignment.list_group_queue` (scope = member ∪ administered groups; admin all) | `readProjectData` on `GroupQueue` (member/admin/admin; `targetGroup` when `groupId` named) | none | none |
| `listAssignmentTarget` → `GET /assignmentTarget` | HTTP API | query `customerProjectId` xor `projectTaskId`, `kind`, `search`, `offset`,`limit`,`fields` → `AssignmentTargetEntryCollection` | `domain.assignment.list_eligible_targets` (SQL above) + `directory.group_names_for_users` | row-derived assignment decision; group-owned → `readAssignmentTarget` on `AssignmentTarget`; `kind=group` → `manageProjectAssignment` on `GroupTarget` (admin only) | none | none |
| `listCustomerProject` → `GET /customerProject` | HTTP API | adds `ownerGroupId` filter | delivered domain read + `ownerGroupId` predicate + `display_names`/`group_names` label batch | delivered `readProjectData` on `ProjectCollection` | none | none |
| `claimCustomerProject` → `POST /customerProject/{id}/claim` | HTTP API | no body → `CustomerProject` | `domain.assignment.claim_project` (group-clearing conditional update with the membership predicate) | row-derived (ISS-1): unassigned/person-owned → delivered `UnassignedQueue` role-only (race semantics); group-owned → `manageProjectAssignment` on `GroupQueue` with `targetGroup = owner_group_id` and `member_groups` (claim permit — non-member 403); eligibility guard on the caller | `Idempotency-Key` required | exactly one `CustomerProjectAssignmentChangeEvent` on success |
| `assignCustomerProject` → `POST /customerProject/{id}/assign` | HTTP API | `ProjectAssignmentCommand` → `CustomerProject` | `domain.assignment.assign_project` (person or group target) | row-derived (`UnassignedQueue`/`ProjectRecord`/`GroupQueue`/`GroupTarget`) | `Idempotency-Key` required | one `CustomerProjectAssignmentChangeEvent` on success |
| `transferCustomerProject` → `POST /customerProject/{id}/transfer` | HTTP API | `ProjectAssignmentCommand` → `CustomerProject` | `domain.assignment.transfer_project` (person or group target) | row-derived (as assign) | `Idempotency-Key` required | one `CustomerProjectAssignmentChangeEvent` on success |
| `transferProjectTask` → `POST /projectTask/{id}/transfer` | HTTP API | `ProjectTaskTransferCommand` → `ProjectTask` | delivered `workspace_domain.transfer_task` | delivered `ProjectRecord` decision (`has`-guarded) | `Idempotency-Key` required | one `ProjectTaskAssignmentChangeEvent` (unchanged) |
| `getCustomerProject`, `listProjectTask`, `getProjectTask`, `listOverdueTask`, `listMyFollowUps` | HTTP API | additive `ownerDisplayName` / `ownerGroupName` | delivered reads + `display_names`/`group_names` batch | delivered | none | none |
| `createProjectAssignmentRule`, `getProjectAssignmentRule`, `listProjectAssignmentRule`, `patchProjectAssignmentRule`, `deleteProjectAssignmentRule` | HTTP API | rule with `targetUserId` xor `targetGroupId` | `domain.assignment` rule CRUD; `_authorize_rule_values` | delivered permit with `has`-guards; group target admin-only | `Idempotency-Key` on mutations | none (audit entry per mutation, delivered) |
| project creation path (order-fed and manual) | delivered creation trigger | project row | `domain.assignment.apply_assignment_rules` after commit | no Cedar (system path) | delivered | one `CustomerProjectAssignmentChangeEvent` (mode `rule`, actor = rule id) on assignment; none on skip |
| `createProjectTask` | HTTP API | unchanged | delivered defaulting (copies `owner_user_id` → null on group-owned) | delivered | `Idempotency-Key` | unchanged |
| `identity-access` router: `listUser`, `getUser` | HTTP API | additive `displayName`, `userGroups` | `users.py` + `directory.display_names`/`group_names_for_users`; search over `display_name`/`email` only | delivered `manageIdentity`/`searchDirectoryUsers` | none | none |
| `getUserGroup` (and list/create/patch group) | HTTP API | members carry `displayName` | `groups.py` + batched `display_names` of the page's member ids | delivered | commands `Idempotency-Key` | none (unchanged) |
| `createUserGroupMember` | HTTP API | `UserGroupMember` carries `displayName` | `group_members.py` + one `display_names` read | delivered `manageGroupMembership` | `Idempotency-Key` | none |
| `deleteUserGroup` | HTTP API | `204` or `409`/`503` | guard client + delivered delete | delivered `manageUserGroup` + guard | `Idempotency-Key` | none |

Reads resolve owner labels in one batched query per page in the same
connection; a directory failure fails closed 503. The response label of a
command is resolved inside its write transaction (step 9) so a directory
failure rolls back.

### Integration

- **Systems touched:** none external; no simulator, no integration-hub system
  record or connector is added (the deletion guard is an internal component-to-
  component client, not an integration-hub transport: fixed host from SSM, no
  user-supplied URL, no mapping, no JSONata template).
- **The one component edge — `identity-access → project-management`:** one
  synchronous REST read, the caller's forwarded bearer token (ADR-0035),
  `X-Correlation-Id` and `traceparent` propagated, fixed base URL from the
  SSM parameter **validated to `https://` on the expected project-management
  execute-api host pattern before use (ADV-3; else 503, no request, no token
  sent)**, 1 s connect / 10 s total timeout, 256 KiB response cap, no
  redirects, no retries, closed parsing, token never logged. Every transport
  error, timeout, 401/403/404/5xx or malformed body maps to a TMF-shaped 503
  naming project-management and deletes nothing.
- **Mappings:** none (JSONata not used; no TMF↔system mapping in this change).
- **Test doubles needed:** the delivered `packages/py-common/testing.py`
  directory/policy fakes extended with `member_group_ids`,
  `target_user_group_ids`, `group_authority_scope`, `group_exists`,
  `group_exists_in`, `group_names`, `display_names`, `group_names_for_users`
  and the `memberGroups`/`targetUserGroups` context keys; an injectable HTTP
  transport for the deletion-guard client (200/empty/non-empty, 401, 403, 404,
  500, timeout, oversize, malformed body); the DSQL-backed WSGI contract
  harnesses for both APIs (`tests/contract/project_management_wsgi.py`,
  `identity_wsgi.py`) extended with the new tables/columns; the delivered
  AppSync transport fake for the Portal; CloudFormation template assertions
  for the hosting props; a WSGI project-management stub for the deletion-guard
  end-to-end integration test. No new simulator.

### MCP and agents

None. No MCP tool, ADK agent, eval set, AgentCore Gateway target, model
profile or `ai-agents` capability change; no agent can assign a project to a
group through any tool, because no new tool is exposed and the new operations
are human REST/UI actions only.

### UI

#### Project Portal (`apps/project-portal`) — answers HLD question 10

Route tree (TanStack Router) gains **`/group-queue`** → `GroupQueueView`
(nav label "Group queues"). Delivered routes, guards and `LiveEventsProvider`
wiring are unchanged.

- **GroupQueueView** (`routes/GroupQueueView.tsx`):
  - Data: `GET /groupQueue` (`useGroupQueue` hook, `queryKey: ['groupQueue']`,
    `refetchInterval: FALLBACK_POLL_MS` ≥ 30 s). A segmented group selector
    (delivered `SearchablePicker`/segmented control pattern over the returned
    `ownerGroupName`s, or `groupId=` per group) filters to one group; the
    default shows the caller's covered groups (all groups for a platform admin,
    grouped by owning group name).
  - Columns (`DataTable`): Project (`name`), Customer (`customerExternalId`),
    Owning group (`ownerGroupName`), Created (`createdDate`). **No sites, tasks
    or other detail** (the queue grants no access; a row links to
    `/projects/$projectId` only when the viewer covers the customer, otherwise
    the API's 403 renders as `AccessRefused`).
  - Actions per row: **Claim** (`ConfirmAction`) offered to a caller holding
    `customerProjectManager` and `internalReadOnly` hidden via
    `useCapabilities().can('claim')` — the API's row-derived decision is the
    enforcement: a member of the owning group whose coverage covers the project
    claims (200, the row leaves the queue); a non-member who covers the customer
    is refused 403 rendered as access refused (generic message, never the
    group's name); a member whose group does not cover the customer gets 400
    naming the customer; **Assign** offered to a group administrator of the
    owning group or a platform admin (opens the eligible-people dialog; a
    platform admin's dialog additionally offers the user-group tab);
    **Transfer** for a platform admin (people or group picker). A group admin
    sees only the queues they administer (the API's row filter enforces it).
  - States: loading skeleton (`DataTable` `isLoading`), empty
    (`EmptyState`: "No projects are waiting in a group queue"), error
    (`ErrorState` with retry and the correlation id), permission-denied
    (`AccessRefused` from `@galaxy/ui-kit` when the API returns 403 — e.g. a
    caller with no group membership and not an admin).
  - After claim/assign/transfer: invalidate `['groupQueue']`, `['queue']`,
    `['followUps']`, `['oversight']`, `['overdue']`, `['project', projectId]`
    (extend the delivered invalidation in `hooks/queries.ts`), so the row leaves
    the assigning user's own view without a reload.
- **Eligible-target pickers replace the typed user-id box**
  (`components/TargetOwnerDialog.tsx` → reworked as `EligibleTargetDialog`):
  - One searchable list built on the delivered `SearchablePicker` in **server
    mode** (`onSearchChange` debounced → `GET /assignmentTarget?customerProjectId=<id>&kind=person&search=<text>&limit=50`;
    `multiple={false}`; options `{ id: entry.id, label: entry.displayName,
    description: entry.userGroups.map(g => g.name).join(', ') }`). Only the
    returned eligible entries appear; a no-match shows `SearchablePicker`'s
    empty message and nothing selectable; the search input is search-only and
    never becomes a selection. The selected id is sent as `targetOwner`.
  - Group picker (platform admin, project assign/transfer and group-queue
    assign): `GET /assignmentTarget?customerProjectId=<id>&kind=group&search=<text>`,
    options `{ id: entry.id, label: entry.displayName }`; the selected id is
    sent as `targetGroupId`.
  - Task transfer dialog (`ProjectDetailView` task actions → `transferProjectTask`
    hook, `queryKey: ['projectTasks', projectId]`): people-only picker with
    `GET /assignmentTarget?projectTaskId=<id>&kind=person&search=<text>`; the
    task's current owner is excluded server-side; the selected id is sent as
    `targetOwner`. No dialog or screen accepts a typed user or group identifier
    (asserted by UI tests).
  - Loading, empty, error states come from `SearchablePicker`'s delivered
    `isLoading`/`error`/`onRetry`/`emptyMessage` props.
- **Owners shown by name:** every surface that shows an owner renders
  `ownerDisplayName` (project detail, `/queue`, `/group-queue`, `/oversight`,
  `/follow-ups`, `/overdue`, task lists) — the server always fills it for an
  owner (identifier fallback only when the directory records neither a name nor
  an email). The UI never substitutes `ownerUserId`/`owner` for a missing
  label and never builds a label from the identifier; a group-owned project
  shows `ownerGroupName` (`ownerDisplayName` = the group name). Types come from
  the regenerated client.
  **`apps/project-portal/src/routes/OversightView.tsx` (ADV-5):** its owner
  column renders `ownerDisplayName` (today it renders `ownerUserId`) — the
  oversight list is the delivered customer-scoped `listCustomerProject` read
  (not owner-filtered), so a group-owned project of a covered customer appears
  in it with the group as its owner and must render the group's name; no owner
  filter is added to the read (the delivered row filter is unchanged and not a
  security boundary). The stale proposal assumption (proposal.md:73 "group-owned
  projects are not part of oversight") is corrected by this design wording; the
  spec delta's oversight statements are read as "a group-owned project is absent
  from every user's follow-ups view (keyed on `owner_user_id`)" and the group
  queue grants no project access.
- **Refusals say what is wrong:** add `components/RefusalNotice.tsx` (or extend
  the dialog error block) rendering `ApiError.parsed`: the `message` (which
  names the target and the failing condition), the `reason` and the
  `correlationId` (`data-testid`s `refusal-message`, `refusal-reason`,
  `refusal-correlation-id`); `errors.ts` keeps `parseTmfError` and prefers the
  API's `message`. The delivered `REASON_MESSAGES` fallbacks remain only for a
  message-less response. A 403 renders as the access-refused variant with
  `reason` and correlation id (spec scenario).
- **Live updates:** the delivered `LiveEventsProvider` reads
  `VITE_APPSYNC_EVENTS_URL` from `window.__GALAXY_CONFIG__`; when configured
  it opens the connection and shows the live indicator (the "Live updates are
  not configured" banner disappears); when absent the delivered banner and
  `FALLBACK_POLL_MS` polling stand. The delivered invalidation map extends the
  `CustomerProjectAssignmentChangeEvent` case to also invalidate
  `['groupQueue']` and `['queue']` (and the addressee's `['followUps']` on the
  follow-ups channel, existing) using `customerProjectId`,
  `ownerUserId`/`ownerGroupId`, `previousOwnerUserId`/`previousOwnerGroupId`
  (skip nulls). Channels, authorizer and publish key are unchanged. A
  third-party viewer's open queue/group-queue row rides the delivered ≤ 30 s
  fallback.
- **Authorization in the UI:** role/group affordances gate rendering only; the
  API's Cedar decision is the enforcement. `useCapabilities()` hides mutating
  controls for `internalReadOnly`; the group queue view offers claim to
  `customerProjectManager` holders and assign to group admins/platform admins.

#### Hosting — `WebHostingStack` (answers HLD question 11)

`infra/lib/web-hosting-stack.ts`:

- `WebHostingApis` gains `readonly eventHub: string`; `PREFIX` gains
  `eventHub: '/tmf-api/event/*'`.
- `WebHostingStackProps` gains:
  - `readonly eventHubApiEndpoint: string` — the event hub HTTP API endpoint
    (`eventHub.apiEndpoint`). The Studio distribution's behaviors add the
    `PREFIX.eventHub` entry with the delivered uncached behavior
    (`ALLOW_ALL`, `CACHING_DISABLED`, `ALL_VIEWER_EXCEPT_HOST_HEADER`,
    `HTTPS_ONLY`) so `Authorization` and the event hub's own authentication and
    `Error` responses pass through unchanged. The Portal distribution does
    **not** get this behavior.
  - `readonly portalLiveChannelUrl?: string` — the AppSync Events realtime
    endpoint (`portalEvents.eventsRealtimeEndpoint`, a public
    `wss://<host>/event/realtime` identifier). When present the Portal
    `/runtime-config.js` carries `VITE_APPSYNC_EVENTS_URL` and the Portal's
    CSP `connect-src` adds exactly `wss://<host>` where host =
    `Fn.select(2, Fn.split('/', portalLiveChannelUrl))`; when absent the key is
    omitted and no host is added, so the delivered banner and ≤ 30 s fallback
    stand.
- Studio runtime config: `runtimeConfig({ ...baseConfig,
  VITE_IDENTITY_ACCESS_API_BASE_URL: '/', VITE_EVENT_HUB_API_BASE_URL: '/' })`
  — the event hub base address is the Studio's own origin.
- Studio behaviors: `pick({ ...props.apis, eventHub: props.eventHubApiEndpoint },
  ['identityAccess', 'orchestration', 'productOrdering', 'productCatalog',
  'serviceCatalog', 'eventHub'])`.
- Portal runtime config: `runtimeConfig({ ...baseConfig, ...(props.portalLiveChannelUrl ?
  { VITE_APPSYNC_EVENTS_URL: props.portalLiveChannelUrl } : {}) })`.
- Portal `connect`: `[signIn, documents]` plus, only when the prop is present,
  `wss://${host}` (the one new `connect-src` entry). No CORS change (ADR-0048);
  the Studio reaches the event hub on its own origin; no new secret enters any
  runtime config; the publish-side key stays in Secrets Manager and the bridge
  Lambda only.
- `infra/test/web-hosting-stack.test.ts` passes the props directly and asserts:
  the Studio has the `/tmf-api/event/*` behavior to the event hub host with the
  delivered caching/origin-request settings; the Portal has no event-hub
  behavior; the Studio runtime config carries
  `VITE_EVENT_HUB_API_BASE_URL: '/'`; the Portal runtime config carries
  `VITE_APPSYNC_EVENTS_URL` only when the prop is passed; the Portal
  `connect-src` is the origin, sign-in, the documents host and exactly one
  `wss://` host (and none without the prop); no key/secret value appears in
  either config. `infra/test/portal-events-stack.test.ts` re-runs the delivered
  bridge routing/channels/authorizer/publish-key assertions unchanged and
  asserts `eventsRealtimeEndpoint` is the `wss://…/event/realtime` public
  identifier. `tests/e2e/hosted-live-updates.spec.ts` covers the live indicator,
  no banner, the live claim and covered-viewer update, the third-party ≤ 30 s
  fallback and the no-address banner path.
- **`apps/studio` is not changed**: the `VITE_EVENT_HUB_API_BASE_URL` key is
  the contract the `wire-walking-skeleton-demo` dead-letter screen reads.

#### Galaxy Studio (`apps/studio`)

No screen change. The only Studio-facing change is the hosted runtime config
key above; the Studio distribution forwards `/tmf-api/event/*`.

#### Final task note — `infra/bin/galaxy.ts` (last task, coordinator turn)

`infra/bin/galaxy.ts` is **not** in this change's declared Writes and is taken
in turns by running features. The only edit is **the change's own LAST
infrastructure task** — two additive property lines inside the existing
`new WebHostingStack(...)` call (around line 996), nothing reformatted:

```ts
  eventHubApiEndpoint: eventHub.apiEndpoint,
  portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,
```

The two variable names are the delivered ones in that file (`eventHub` is the
`EventHubStack`; `portalEvents` is the `PortalEventsStack`, whose
`eventsRealtimeEndpoint` is a `wss://…/event/realtime` public identifier). The
prop `eventHubApiEndpoint` is required by `WebHostingStackProps`, so the file
must be edited before a deploy succeeds — every other task builds, tests and
synths with the stack tests passing the props directly. The edit happens only
when the director has the coordinator's turn for the file and only after every
other task is built and tested; `tasks.md` records it as the final task with
this note. It may not be edited earlier, and it is not added to the change's
declared Writes.

### Security and IAM

#### Cedar reference schema and policies — answers HLD question 6

**Reference schema (`infra/lib/identity-stack.ts`, validation OFF,
reference-only):**

- Actions: add
  `readAssignmentTarget: { appliesTo: { principalTypes: ['User'], resourceTypes: ['AssignmentTarget'] } }`;
  `readProjectData.appliesTo.resourceTypes` adds `'GroupQueue'`;
  `manageProjectAssignment.appliesTo.resourceTypes` adds `'GroupQueue'`,
  `'GroupTarget'`.
- Resource types (`resources`): add `GroupQueue: entityType()`,
  `GroupTarget: entityType()`, `AssignmentTarget: entityType()`.

**Project-management stack statement additions (`infra/lib/project-management-stack.ts`):**

```cedar
// ProjectManagementGroupQueueAssign — a group admin assigns a queued project
// to a member of that same group.
permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && context has administeredGroups
    && context has targetUserGroups
    && context.administeredGroups.contains(context.targetGroup)
    && context.targetUserGroups.contains(context.targetGroup) };
```

```cedar
// ProjectManagementGroupQueueClaim — a member of the owning group claims a
// project waiting in that group's queue (the caller claims for themselves;
// ISS-1: a non-member who covers the customer is denied by absence; m-5834:
// `!(context has targetUserGroups)` keeps a group-owned assign/transfer call —
// which always supplies targetUserGroups present-even-empty — off this permit,
// so a plain member (not a group admin) cannot assign or transfer the project).
permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && context has memberGroups
    && !(context has targetUserGroups)
    && context.memberGroups.contains(context.targetGroup) };
```

- **Claim/assignment permit separation (m-5834):** the claim call passes
  `targetGroup = owner_group_id`, `member_groups` (present even when empty) and
  **neither `targetUserGroups` nor `administeredGroups`**; the group-owned
  assign/transfer call passes `targetGroup = owner_group_id`, `member_groups`,
  `group_authority_scope` (`administeredGroups`) and `target_user_groups`
  (present even when empty). Without the guard the claim permit would also match
  a plain member's assign/transfer, letting a non-admin member assign the queued
  project to a non-member eligible person (contrary to the spec: only group
  admins assign to members). With `&& !(context has targetUserGroups)`:
  - a **member's claim** — `memberGroups.contains(targetGroup)` true,
    `targetUserGroups` absent → ALLOW;
  - a **plain member's assign/transfer** on a group-owned row — `targetUserGroups`
    present (empty or not) → the claim permit does not match; the assignment
    permit fails `administeredGroups.contains(targetGroup)` → **deny → 403**, no
    change, no history row, no outbox row, no event;
  - a **group admin's assignment** — assignment permit matches
    (`administeredGroups` and `targetUserGroups` both contain `targetGroup`) →
    ALLOW; the claim permit does not match (`targetUserGroups` present);
  - a **claim by a group admin who is not a member** — `memberGroups` lacks
    `targetGroup`, `targetUserGroups` absent (so the assignment permit's
    `context has targetUserGroups` fails too) → deny;
  - a **platform admin** at any call → ALLOW through `adminFullAccess`.
  The `FakePolicyClient` evaluator models the guard (`_evaluate_group_queue_assignment`
  requires `!(context has targetUserGroups)` for the claim leg), the policy-text
  stack test asserts the `&& !(context has targetUserGroups)` line, and the
  real-Cedar suite asserts `member assign on a group-owned row → deny` and
  `member claim → ALLOW`.

```cedar
// ProjectManagementGroupQueueReadGroup — a member or an admin of the named group.
permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && ((context has administeredGroups && context.administeredGroups.contains(context.targetGroup))
        || (context has memberGroups && context.memberGroups.contains(context.targetGroup))) };
```

```cedar
// ProjectManagementGroupQueueReadCollection — a caller with at least one
// membership or administration, when no group is named.
permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { resource is GroupQueue
    && !(context has targetGroup)
    && ((context has administeredGroups && !context.administeredGroups.isEmpty())
        || (context has memberGroups && !context.memberGroups.isEmpty())) };
```

```cedar
// ProjectManagementReadAssignmentTarget — a group admin of the owning group
// lists the eligible members of that group (the group-owned project read).
permit(principal is User, action == GalaxyIdentity::Action::"readAssignmentTarget", resource)
  when { resource is AssignmentTarget
    && context has targetGroup
    && context has administeredGroups
    && context.administeredGroups.contains(context.targetGroup) };
```

- **Set-not-empty predicate (build/deploy verification):** the delivered
  `GroupQueue`-read collection and the delivered user-group permits already use
  Cedar's `!set.isEmpty()` guarded by `context has …` (Verified Permissions
  runs Cedar 4.5). If the deployed engine rejects `.isEmpty()`, the recorded
  fallback is the delivered equivalence
  `context.memberGroups.containsAny(context.memberGroups)` /
  `context.administeredGroups.containsAny(context.administeredGroups)` — a
  policy-text change only, no policy-shape or spec change.
- **`GroupTarget` has no statement at all**: only `adminFullAccess` permits
  `manageProjectAssignment` on it; a program manager or group admin naming a
  group is implicit deny → 403. The stack test asserts no policy text mentions
  `GroupTarget` (the reference schema declares the type only).
- **In-place edits to two delivered statements** (no behaviour change for
  every call that supplies the key):
  - `ProjectManagementManageAssignmentRecord` gains `&& context has targetOwner`
    before the legs that dereference `context.targetOwner` (so a group-owned
    project, where the handler omits the key, is an implicit deny instead of a
    Cedar evaluation error).
  - `ProjectManagementAssignmentRuleScope` gains `&& context has targetUserId`
    (so a group-target rule, which passes no `targetUserId`, matches no
    program-manager permit → PGM 403; admin rides the blanket). The delivered
    read permit's `!(context has targetCustomer) && !(context has targetUserId)`
    guards are unchanged.
- **Policy counts:** identity stack `CfnPolicy` count unchanged (schema-only
  edits); project-management stack gains **5** policies
  (`ProjectManagementGroupQueueAssign`,
  `ProjectManagementGroupQueueClaim`,
  `ProjectManagementGroupQueueReadGroup`,
  `ProjectManagementGroupQueueReadCollection`,
  `ProjectManagementReadAssignmentTarget`) — the stack tests assert the exact
  count and statement texts. `internalReadOnly` remains absent from every
  mutation permit and outside the `GroupQueue` read permits.
- **Deploy-time real-Cedar smoke assertions** (the delivered real-Cedar smoke
  suite extended): **a member claiming a group-owned row (GroupQueue with
  `targetGroup` = owning group and `memberGroups` containing it, no
  `targetUserGroups`/`administeredGroups`) → ALLOW; a non-member covering PM
  claiming the same row → deny; a group administrator who is not a member
  claiming it → deny; a plain member's assign/transfer on a group-owned row
  (GroupQueue with `targetGroup`, `memberGroups`, `administeredGroups` and
  `targetUserGroups` present) → deny (m-5834 — the claim permit's
  `!(context has targetUserGroups)` guard); a group admin's assign to a member
  (administeredGroups and targetUserGroups contain the owning group) → ALLOW;
  the claim call omitting `targetUserGroups` does not match the assignment
  permit**; group admin assign to a non-member → deny; assign on a project
  outside their groups → deny; group admin on a person-owned project → deny;
  member reading the group queue (named and collection) → ALLOW; outsider →
  deny; group admin reading `AssignmentTarget` for the owning group → ALLOW, a
  member → deny; PGM/group admin naming `GroupTarget` → deny; PGM on a
  group-target rule → deny; admin on all → ALLOW (including member assign and
  claim); omitted `targetOwner` on `ProjectRecord` → deny (not an evaluation
  error); `internalReadOnly` denied on every mutation and on the group queue.

#### Least-privilege permissions per function

- **project-management Lambda:** no new IAM action beyond the existing routes
  (the new routes attach to the same Lambda and integration; the existing
  `verifiedpermissions:IsAuthorized`, `dsql:DbConnect*`,
  `dynamodb:*` idempotency and hub/M2M grants cover them). No new SSM, secret
  or queue grant.
- **identity-access Lambda:** add one IAM statement —
  `ssm:GetParameter` on the **exact ARN**
  `arn:aws:ssm:${region}:${account}:parameter/galaxy/${ssmEnv}/project-management/api-endpoint`
  (no wildcard, no `ssm:GetParameters`, no `DescribeParameters`) — and one
  environment variable `GALAXY_PM_API_ENDPOINT_PARAMETER` naming the parameter
  (`/galaxy/${ssmEnv}/project-management/api-endpoint`). No new egress
  permission is needed (the Lambda has public internet egress to the fixed
  API host). Keep `db.transaction` and the delivered grants unchanged. The
  30 s Lambda timeout accommodates the 10 s client total timeout.
- **Web hosting:** the existing CloudFront behaviors and web ACL cover the new
  `/tmf-api/event/*` behavior; no new IAM, WAF rule or distribution.

#### Secrets and data classification

- No new secret. The AppSync Events publish key stays in Secrets Manager in the
  bridge Lambda only; the component M2M secrets are unchanged. No secret enters
  a runtime config, bundle, log, event or durable state. The live-channel
  address, the event-hub base (`/`) and API bases are public identifiers.
- Directory data read: user ids (Cognito subs), display names and emails only
  to authorized surfaces; logs and metrics carry ids, reasons and the
  correlation id — never display names, emails, tokens or payloads. The
  deletion guard never logs the forwarded token; error messages carry the group
  name and project ids/names only.
- Eligible-target lists disclose active project-manager status and coverage for
  a specific project to callers who may already assign that project; no role
  assignments, no direct customer assignments; the group list is admin-only.
- Group-queue entries disclose project summaries and the owning group's name to
  the group's members/admins and platform admins only and grant no project
  access.
- Input validation: closed Pydantic boundary models (`extra="forbid"`),
  `targetGroupId` UUID, `search` 1–100 characters escaped with the shared
  `galaxy_common.directory.escape_like` and bound as `ILIKE %s ESCAPE '\'` (ADV-2), ids as
  parameterized values only, `fields=` allow-lists, no request-supplied URL in
  the guard client, existing API Gateway throttling.

#### Callback authentication

Not applicable — this change adds no callback or listener. The delivered
callback and live-channel authentication (AppSync Lambda authorizer over the
Cognito user JWT, publish key in Secrets Manager) is unchanged; the event hub's
own token authentication is unchanged behind the Studio's `/tmf-api/event/*`
behavior.

### Configuration

**Environment variables (additive only):**

| Component | Variable | Value | Purpose |
|---|---|---|---|
| `identity-access` Lambda | `GALAXY_PM_API_ENDPOINT_PARAMETER` | `/galaxy/<env>/project-management/api-endpoint` | the SSM parameter **name** the deletion-guard client reads at invocation (cached per execution environment) |
| Studio runtime config | `VITE_EVENT_HUB_API_BASE_URL` | `/` | the event hub base address on the Studio's own origin (for the dead-letter screen of `wire-walking-skeleton-demo`) |
| Portal runtime config | `VITE_APPSYNC_EVENTS_URL` | `wss://<host>/event/realtime` (only when `portalLiveChannelUrl` is passed) | the live event channel's public address; omitted → banner + ≤ 30 s fallback |

**SSM parameters:** the delivered
`/galaxy/<env>/project-management/api-endpoint` (written only by the
project-management stack) is read by `identity-access` with an exact-ARN
`ssm:GetParameter` grant. No new parameter is created.

**WebHostingStack props:** `eventHubApiEndpoint` (required, the event hub API
endpoint) and `portalLiveChannelUrl` (optional, the AppSync Events realtime
endpoint) — see the Hosting section; the final `infra/bin/galaxy.ts` task wires
both.

**Feature flags:** none. No toggle changes behaviour: the live indicator depends
only on the presence of `VITE_APPSYNC_EVENTS_URL` in the runtime config, and
the Studio event-hub path on the required prop.

### Error model

TMF `Error` (`code` = the status string, `reason` = the machine code, `message`
= the words naming the target and condition, `status`). Mapping:

| Status | `reason` | Trigger | `message` wording |
|---|---|---|---|
| 400 | `MissingIdempotencyKey` | command without `Idempotency-Key` (delivered) | `Idempotency-Key header is required for this command` |
| 400 | `InvalidInput` | malformed body/query, both/neither target, blank target, non-UUID `targetGroupId`/`groupId`, `search` out of 1–100, `kind=group` with `projectTaskId`, unknown `fields=` attribute, non-patchable field, patch leaving the rule's target pair invalid | `Exactly one of targetOwner or targetGroupId is required`; `Exactly one of customerProjectId or projectTaskId is required`; `kind=group is only offered for a customer project`; `search must be between 1 and 100 characters`; `targetGroupId must be a UUID`; field-specific wording otherwise |
| 400 | `InvalidTarget` | person target inactive / lacks `customerProjectManager` / does not cover the project's customer; unknown user group; task transfer target is a group or not an active user (claim: the caller is the target) | `User '<id>' is not active`; `User '<id>' does not hold the project-manager role`; `User '<id>' does not cover customer '<customer>'`; `User group '<id>' does not exist`; `User group '<id>' is not a person; a task can only be assigned to a person`; `User '<id>' is not an active user` (task) |
| 401 | `MissingToken`/`InvalidToken`/`ExpiredToken`/`InvalidTokenType`/`InvalidAudience` | missing/invalid JWT (delivered) | delivered wording |
| 403 | `Forbidden` | Cedar deny: **a non-member claiming a project waiting in a group's queue** (ISS-1; a group admin who is not a member too); **a plain member's assign/transfer on a group-owned row** (m-5834 — the claim permit's `!(context has targetUserGroups)` guard); group admin naming a non-member; a non-member/outsider reading a group queue; group admin acting outside their groups' queues or on a person-owned project; non-admin naming a group target; PGM/group admin on a group-target rule; caller not allowed to transfer; caller not allowed to list eligible targets; read-only role on any mutation | the `_denial_message` table above: the claim refusal names the failing condition without the group's identity (`Caller is not a member of the user group that owns project '<id>'`, ADV-7); any message naming a group only when `administeredGroups` contains the group, otherwise `Access denied by policy` (ADV-1) |
| 409 | `ProjectClosed` | closed project on any ownership command | `Project '<id>' is closed and cannot be modified` |
| 409 | `AlreadyClaimed` | claim lost the OCC race (a person owns it now or the group changed) | `Project '<id>' is already owned` |
| 409 | `StateConflict` | assign/transfer lost the race (owner changed concurrently); delivered state-machine conflicts | `Project '<id>' ownership changed concurrently; re-submit`; delivered wording |
| 409 | `GroupOwnsProjects` (identity-access) | delete of a group that owns a project | `User group '<name>' owns projects: <id> (<name>)[, ...][, and N more]` (≤ 10 listed, names truncated to 120 chars) |
| 404 | `NotFound` | unknown project/task/group id (delivered accepted existence oracle) | delivered wording |
| 503 | `PolicyServiceUnavailable` | Verified Permissions timeout/error (fail closed) | `The policy service is unavailable` |
| 503 | `ServiceUnavailable` | identity directory unreachable (reads, eligible targets, commands); OCC retries exhausted; deletion guard's project-management read unreachable/denied/malformed/timed out; SSM parameter unreadable/missing env var | `The identity directory is unreachable`; `The identity directory is unreachable; the assignment target cannot be validated`; `The project-management service is unreachable; the user group was not deleted`; `The policy configuration is unavailable` (guard SSM failure); delivered `ServiceUnavailable` wording |
| 500 | `InternalServerError` | contained unexpected failure (delivered) | delivered wording |

- Downstream mapping: Cedar deny → 403; VP outage → 503 `PolicyServiceUnavailable`;
  directory failure → 503 `ServiceUnavailable` (command/read/eligible-list) or
  the rule-path fail-safe skip; project-management failure in the guard →
  503; exhaustion of DSQL OCC retries → 503 `ServiceUnavailable`.
- Every refusal changes no owner, records no history, writes no outbox row and
  publishes no event; the Portal renders `reason`, `message` and the
  correlation id (never a bare status).

### Test design hooks

- **Seed data** (`scripts/seed_pm_assignment_and_checklists.py`, idempotent,
  dev only): user group "Connectivity PMs" (`g-1`) with an admin (`pm-1`), a
  member `pm-2` (display by email; optional second member), a covered customer,
  a second group "Field Services" (`g-2`); projects: `proj-1` unassigned,
  `proj-2` waiting in `g-1`'s queue, `proj-3` owned by `pm-1`, a closed
  project, an overdue task; a user `pm-noemail` with neither name nor email;
  `ops-1` holding only `orderOperations`; a deactivated `u-9`. A test-only
  writer sets `identity_user.display_name` for the recorded-name precedence
  cases (the product has no writer path in this change).
- **Directory/policy fakes** (`packages/py-common/testing.py`): the extended
  fakes above; a stub VP client returning `ALLOW`/`EXPLICIT_DENY`/`IMPLICIT_DENY`
  and raising on demand; a directory fake recording whether the new group
  queries ran (for the zero-extra-query test) and able to raise (for the
  fail-closed 503 tests).
- **Simulator controls:** none (no simulator touched).
- **Guard client doubles:** an injectable transport returning: 200 empty with
  `X-Total-Count: 0`; 200 with one/ten/eleven projects and a larger
  `X-Total-Count` (bounded message and truncation); 401; 403; 404; 500;
  timeout; oversize body; malformed JSON; a 302 redirect (must not follow);
  timeout of the SSM lookup; missing env var. **SSM value shapes (ADV-3):** the
  valid `https://<api-id>.execute-api.us-east-2.amazonaws.com` passes and is
  cached; a `http://` value, another host (e.g. an attacker-looking
  `https://evil.example`), a host with a port, userinfo, a path or a query, and
  a non-URL string are each a 503 with **no request made and no token sent**,
  and nothing deleted; the malformed value is not cached.
- **Contract tests:** Schemathesis against the two OpenAPI files (the additive
  surface must not break delivered examples), plus `test_assign_through_groups.py`
  (`ownerGroupId` filter, `targetGroupId` commands with both/neither → 400,
  `groupQueue` paging headers and `fields=`, `assignmentTarget` one-of-scope
  and `search` bounds, `Error` bodies, `401`); WSGI harnesses extended.
- **Unit test hooks:** the six ownership transitions with their 409s
  (`none→group`, `group→group`, `group→person`, `person→group`, `none→person`,
  `claim from group`); **claim authorization per loaded row (ISS-1):** group-owned
  row → Cedar `manageProjectAssignment` on `GroupQueue` with `target_group` =
  owning group and the caller's `member_groups` (present even when empty); a
  non-member is denied before the transaction (no UPDATE, no history, no outbox);
  a member's claim clears `owner_group_id`; the claim `UPDATE` binds the caller's
  member ids (`owner_group_id = ANY(%s)`), so a row reassigned to another group
  between load and update matches nothing → 409 `AlreadyClaimed`, and an empty
  membership list matches only an unassigned row; unassigned and person-owned
  rows keep the role-only `UnassignedQueue` decision and the person-owned row
  yields 409 `AlreadyClaimed`; two members claiming concurrently → one 200, one
  409; history mode/actor/owner pair and event body per mode
  (including the nullable group fields and mode `rule` with actor = rule id);
  the exactly-one DB `CHECK` and the merged-patch validation; the fail-safe rule
  path with a missing group (`targetGroupMissing`); display-name precedence
  (recorded name, email, identifier, blank trim); `member_group_ids`,
  `target_user_group_ids`, `group_authority_scope`, `group_names`,
  `group_exists`, `display_names`, `group_names_for_users`, and the shared
  `escape_like` (`\`, `%`, `_` escaped; `ILIKE %s ESCAPE '\'` predicate — ADV-2,
  asserted by the no-f-string SQL test and an escape-behaviour test); sets
  present even when empty; reserved keys — a reserved key in `extra_context`
  raises `ValueError` before any VP call or audit write, and every reserved
  context key (`targetGroup`, `memberGroups`, `targetUserGroups`,
  `administeredGroups`, …) reaches the context only through its dedicated
  keyword parameter, while `targetOwner`/`targetUserId` stay in
  `extra_context` (the rule CRUD passes `target_group=` for a group target and
  no `targetUserId` — m-5733); zero extra queries for non-opt-in callers; the
  guard client mapping and the SSM base-URL validation (ADV-3); the bridge
  routing for a group assignment (project channel only) and a claim (project
  plus claimant follow-ups) — the delivered bridge tests re-run.
- **Security test hooks** (`tests/security/test_assign_through_groups.py`):
  the Cedar matrix in the real-Cedar smoke assertions above; **a non-member
  covering PM claims a project waiting in a group's queue → 403, owner
  unchanged, no history row, no outbox row, no event; the 403 body is the ADV-7
  message `Caller is not a member of the user group that owns project '<id>'` —
  it names the failing condition and does not contain the group's name or id
  (ADV-1, ADV-7); a group admin who is not a member claiming → 403; a member
  claiming → 200 with `owner_group_id` cleared; two members concurrently → one
  200 and one 409; an unassigned claim unchanged; a claim on a person-owned
  project → 409 `AlreadyClaimed`; a PGM non-member cannot claim from a group
  queue; a plain member (not a group admin) of the owning group assigning or
  transferring the group-owned project → 403 (m-5834 — the claim permit's
  `!(context has targetUserGroups)` guard keeps the member's assign/transfer
  off it; owner unchanged, no history row, no outbox row, no event), while a
  group admin's assignment to a member still ALLOWs and a platform admin's
  assignment ALLOWs; the remaining refusal messages match the `_denial_message`
  table (group-scoped wording only when `administeredGroups` contains the
  group, otherwise generic); the deletion guard's SSM base URL validation
  (non-`https://`/wrong host → 503, no request, no token sent, nothing deleted —
  ADV-3)**; removed group admin 403 on the next request; non-owner PM transfer
  403; program manager group-target rule 403; outsider group-queue 403 with no
  existence oracle; queue read grants no project access (direct project read 403
  after a queue read); eligible-target list refuses non-assigners and discloses
  no roles or direct customer assignments; refusal publishes no event;
  policy/directory outage → 503; deletion guard 409/503 and nothing deleted; M2M
  token denied on the new user routes; no secret in any runtime config or
  bundle.
- **Hosting test hooks:** the CloudFormation assertions listed in the Hosting
  section; `cfn`/synth with the two props passed directly (no `galaxy.ts` edit
  needed for the rest of the change); the `infra/bin/galaxy.ts` edit is the
  final task only.
- **Test traceability:** the traceability matrix in `factory/test-report.md`
  maps every scenario of the four spec deltas to a named passing test.
- **Observability hooks:** Powertools logs/metrics for the new commands and
  reads — `assignment_command` metric with `mode` and `outcome` dimensions
  (ids/reasons/correlation id only, never display names or emails); the
  `assignment_rule_skipped` metric gains the `targetGroupMissing` reason;
  `group_deletion_blocked` metric for the 409 guard; X-Ray on the guard's
  outbound request; smoke script `scripts/smoke_assign_through_groups.py`
  asserts the group assignment, the group-admin assignment, the deletion guard
  409 and the hosted Portal banner gone.
