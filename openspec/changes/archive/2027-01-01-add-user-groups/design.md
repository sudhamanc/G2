# Design

## Context

See `proposal.md` — Why, and the capability deltas in `specs/identity-access/spec.md`,
`specs/party-account/spec.md` and `specs/studio/spec.md`. This section records only the
delivered state and constraints that shape the approach.

**Delivered state (verified on branch `change/add-user-groups`):**

- **`identity-access`** (`services/identity-access`) is one router Lambda
  (`identity_access.router.handler`) over a single HTTP API
  (`/tmf-api/identityAccessManagement/v1`) serving the TMF672-shaped `role`,
  `userRole`, `user`, `customerAssignment`, `programAssignment` and `auditEntry`
  resources plus the customer-scoped `demoCustomer` / `demoCustomerRecord`
  demonstration resource. Every per-resource handler is a `tmf_handler` with
  handler-side Cognito JWT verification (`auth_config()`), a `manageIdentity`
  Cedar decision for admin resources, and Powertools idempotency
  (`Idempotency-Key` required). Commands write their change and the
  `identity_audit_entry` row in one DSQL transaction. The capability emits **no
  events** (no AsyncAPI contract).
- **Identity DSQL tables** (`services/identity-access/migrations/0001..0014`, applied
  by the Identity stack's `Custom::GalaxyMigrations` custom resource):
  `identity_role`, `identity_user_role`, `identity_user`, `identity_customer_assignment`,
  `identity_audit_entry`, `identity_demo_customer`, `identity_demo_customer_record`,
  `identity_program_assignment`. UUID primary keys, `text` + `CHECK` enums,
  `CREATE INDEX ASYNC` indexes, parameterized SQL only.
- **Cedar policy store `GalaxyIdentity`** (`infra/lib/identity-stack.ts`: `cedarPolicies`,
  `buildCedarSchema()`, 18 policies, schema validation OFF). `adminFullAccess` is an
  admin-only blanket (`principal is User && principal.roles.contains("admin")`);
  `manageIdentity` gates every delivered admin resource and has no explicit permit (admin
  passes through the blanket). The delivered PM demo permits and the order-read permits
  check `context.assignedCustomers.contains(...)` / `.containsAny(...)`.
  `infra/test/identity-stack.test.ts` asserts policy counts and statement shapes.
- **Shared decision-time resolution** (`packages/py-common/src/galaxy_common/policy.py`,
  `directory.py`): `authorize()` calls `directory.customer_scope(user, roles)` on every
  user principal — direct `identity_customer_assignment` rows, plus for a
  `programManager` the supervised union through `identity_program_assignment`
  (ADR-0024) — and passes `assignedCustomers` and (for PGM) `supervisedPMs` as Cedar
  context keys. `customer_scope` is also used by `project-management` and by
  `galaxy_common.order_scope.customer_scope_for_reads` (product-ordering,
  service-ordering). `directory.covers_customer(user, customer_key)` is the
  target-coverage check used by `project-management` claim/assign/rule validation.
  `directory.customers_for_users(ids)` is the set union used for PGM supervision.
- **Direct local filters outside `py-common` (to be switched to the shared resolution):**
  `services/party-account/src/party_account/reads.py` (`assigned_customers`,
  `_collection_row_filter`) and `resolution.py` (`_resolution_row_filter`) read
  `identity_customer_assignment` directly and do **not** apply the PGM supervised union;
  `services/identity-access/src/identity_access/demo.py` (`_assigned_customers`) does the
  same; `infra/lambda/portal-events-authorizer/src/galaxy_portal_events_authorizer/handler.py`
  resolves `customers_for_users` + `supervised_pm_ids` itself.
- **Studio** (`apps/studio`) is a React 19 SPA with TanStack Router/Query, a small role
  gate (`RoleGate`, `lib/roles.ts` reading `cognito:groups`) and `packages/ui-kit`
  (`AccessRefused`, `ErrorState`, `EmptyState`, `DataTable`, `ConfirmAction`, `Modal`);
  there is no searchable picker and no users/groups screen. Studio API paths go through
  the same-origin CloudFront hosting (ADR-0048) to each component's HTTP API; generated
  clients live in `packages/api-clients`.
- **Seed** (`infra/lambda/seed`): idempotent get-or-create for Cognito groups/users,
  user mirrors (`identity_user`) and the demo customer/record/assignment rows. It does
  **not** create `identity_role` / `identity_user_role` rows; `galaxy-pm` is only in the
  Cognito `customerProjectManager` group and has no role record, so
  `directory.is_active_project_manager` returns False today.
- **Live updates** — `infra/lambda/portal-events-authorizer` is the AppSync Events Lambda
  authorizer for `/users/{userId}/*` and `/projects/{projectId}` (ADR-0047); it verifies
  the user JWT and decides `/projects/{projectId}` by the subscriber's customer coverage
  with `ttlOverride: 0`.

**Constraints:**

- AGENTS.md §8.2 sync+async default (deviation for group commands recorded in
  ADR-0052), §8.4 Aurora DSQL rules (no `CREATE TYPE`, `jsonb` not indexable,
  `CREATE INDEX ASYNC`, OCC retry, small transactions, parameterized SQL), §8.6
  fail-closed authorization through Verified Permissions and same-transaction audit,
  §7 `us-east-2`, no VPC/NAT, Free-plan services, idle cost near zero.
- ADR-0024 (supervision resolved at decision time), ADR-0021/0029/0034 (sync-only
  precedent), ADR-0047 (live-channel authorizer), ADR-0048 (same-origin API hosting),
  ADR-0049/0050 (shared-cluster read pattern; dedicated Cedar actions for order reads).
- **Naming:** "user group" (`identity_user_group*` tables, `userGroup` API resource) is a
  Galaxy application-level group of users and covered customers. It is **not** a Cognito
  user-pool group: Cognito groups stay 1:1 with TMF672 `role` records (`admin`,
  `customerProjectManager`, `programManager`, …) and ride the access token's
  `cognito:groups` claim.

## Goals / Non-Goals

**Goals:**

- One decision-time resolution for a user's effective customer coverage (direct
  assignments ∪ group-covered customers; program-manager supervised union over that
  coverage), replacing the three local direct-assignment filters so there is no second
  implementation and every customer-scoped decision and target-coverage check inherits
  it on the next request.
- One oversight model: group-admin **membership administration** and program-manager
  **supervision** as two orthogonal, admin-configured, decision-time authorities, with
  coverage as a shared mechanism rather than an authority (ADR-0051).
- Group resources and handlers in `identity-access` that are TMF630-conformant,
  idempotent, Cedar-authorized (fail closed) and audited, with sync-only command entry
  recorded as an accepted §8.2 deviation (ADR-0052).
- A Studio Users and groups screen that is gated by a server-side **authority check
  returning no group or user data** (resolves validator advisory SV-4 without changing
  the spec wording), uses searchable pickers only, and renders 400/403/409/503 with
  reason and correlation id.
- Additive-only storage, Cedar, routes and seed; zero new always-on or hourly-charged
  infrastructure.

**Non-Goals:**

- Assigning projects to groups or people, group queues, assignment rules, or replacing
  the user-id box in assign/transfer/task transfer (roadmap row 33).
- Any product-code change in `project-management`, `product-ordering`,
  `service-ordering`, `notifications`, `integration-hub`, `service-catalog` or
  `apps/project-portal` (only listed test fakes/harnesses are aligned).
- User provisioning/deactivation/password management from the screen, model profiles,
  role-definition editing, program-assignment editing on the screen.
- Events, queues, simulators, MCP tools, agents, evals, or new Cognito groups.
- Editing delivered specs, proposal or roadmap (HLD owns `design.md` and ADRs only).

## Decisions

1. **Group resource model — `userGroup` + relation resource `userGroupMember` + probe
   `userGroupAuthority`.** Under the existing base path
   `/tmf-api/identityAccessManagement/v1` (TMF672-shaped Galaxy extension resources in
   TMF630 style):
   - `userGroup`: `POST` (201 + `Location`), `GET` collection/item, `PATCH` (merge-patch,
     200), `DELETE` (204). Carries `name`, `administrators` (user refs), `members` (user
     refs), `coveredCustomers` (customer refs). `PATCH` is **admin-only** (`manageUserGroup`)
     and replaces the arrays it names; this is the admin's "set admins, members and
     covered customers" surface.
   - `userGroupMember`: `POST` `{group, user}` (201 + `Location`), `DELETE /{id}` (204).
     The membership-change surface used by group admins (and admins); decided by a
     dedicated Cedar action with the target group in context, so a group admin is
     granted exactly membership of the groups they administer and nothing else. This
     gives the spec's 201-with-`Location` / 204 outcomes and a distinct audit action.
   - `userGroupAuthority`: read-only singleton probe returning only
     `{platformAdmin: bool, groupAdmin: bool}` — the authority check for the Studio screen
     (Decision 7).
   - Extended `GET /user` (search filter, Decision 7) for the member picker.
   - Alternatives rejected: a single `PATCH /userGroup/{id}` carrying all fields and
     deciding per-field authority in the handler (partial-authorization logic inside a
     handler, not testable as one Cedar decision; the spec's 403-on-customer-change and
     the 201-`Location` member-add scenarios fit separate operations better); separate
     `userGroupAdmin` / `userGroupCustomer` relation resources (more API surface for
     admin-only changes that the admin PATCH already expresses); embedding lists in one
     JSON blob (non-indexable in DSQL).

2. **Storage — four additive DSQL tables owned by `identity-access`** (new migrations
   continuing `services/identity-access/migrations/` and copied into
   `infra/lambda/migrations`): `identity_user_group` (uuid `id`, `name`, typed
   `name_normalized` with `UNIQUE`, timestamps), `identity_user_group_admin(id, group_id,
   user_id, UNIQUE(group_id, user_id))`, `identity_user_group_member(id, group_id,
   user_id, UNIQUE(group_id, user_id))`, `identity_user_group_customer(id, group_id,
   customer_key FK → `identity_demo_customer`, UNIQUE(group_id, customer_key))`. Every
   filter/join/unique key is a typed column with an async index (`user_id`, `group_id`,
   `customer_key`, `name_normalized`); UUID PKs; no `CREATE TYPE`. A group name is
   trimmed, non-empty, length-bounded, unique case-insensitively through
   `name_normalized` (duplicate → 409). Invariants (at least one admin; last-admin
   removal refused; only existing users/customers) are validated inside the
   OCC-retried write transaction; **every group mutation first updates the group row
   (`updated_at`) in the same transaction** so concurrent mutations of one group collide
   and re-validate on retry (per-group serialization; no global guard row needed at
   human-driven write volume), with the unique indexes as the hard backstop. A deletion
   removes the child rows and the group row and writes its audit row in one transaction.
   Alternatives rejected: `jsonb` arrays for admins/members/customers (not indexable in
   DSQL, cannot enforce uniqueness or serve the coverage query); a materialized
   `identity_effective_coverage` table (would need invalidation on every membership and
   covered-customer change — Decision 3); a single global guard row (unnecessarily hot;
   the group row is the natural serialization point).

3. **Effective customer coverage resolved at decision time, one implementation in
   `galaxy_common`.** The existing single query for a user's assignments becomes one
   resolution of **direct assignments ∪ group-covered customers** (via
   `identity_user_group_member` ⋈ `identity_user_group_customer`); `directory.customer_scope`
   returns that set and, only for a `programManager`, the union with the **effective
   coverage** of the supervised PMs (`customers_for_users` uses the same effective
   resolution). `covers_customer(user, customer_key)` checks the same effective coverage
   (direct ∪ group) so the delivered project claim/assign/rule target check inherits it
   without product-code changes; the claim/assign target must be an active project
   manager, so the supervision union is not part of a target check. The local filters
   in `party-account` (`reads.py`, `resolution.py`), `identity-access` (`demo.py`) and
   `portal-events-authorizer` are replaced by calls to the shared resolution
   (`customer_scope` where roles are available — party-account gets the program-manager
   union by this switch too; `covers_customer` in project-management). Callers holding
   neither group membership nor the program-manager role keep identical results (the
   union query returns the same keys; PGM path adds group keys to the supervised PMs'
   sets). No cache, no projection: a membership or covered-customer change is visible on
   the very next request, and removal revokes on the next request. `policy.authorize`
   keeps its signature; `directory_scope` reuse (one resolution per request) still
   applies. Alternatives rejected: calling `identity-access` over HTTP from each
   component (new network hop, audience wiring, 503 coupling; the sanctioned
   shared-cluster read pattern is already the delivered decision-time idiom — ADR-0024,
   ADR-0049); per-component SQL (the blocker SV-1 was exactly this drift); a materialized
   coverage projection (staleness/invalidation vs the "next request" requirement).

4. **Group-admin authority is a per-group DSQL designation resolved into an opt-in Cedar
   context key.** See ADR-0051. A new group-admin table read
   (`identity_user_group_admin` → the caller's administered group ids) runs **only when a
   call site opts in** (the identity-access group handlers), and the ids are passed as
   the reserved context key `administeredGroups`; the target group is passed as the
   reserved key `targetGroup`. Both are added to `policy._RESERVED_CONTEXT_KEYS` so a
   call site cannot supply them through `extra_context`. New additive Cedar actions and
   permits in `identity-stack.ts` (schema entries reference-only, validation OFF):
   - `manageUserGroup` (admin-only — no explicit permit; admin passes through
     `adminFullAccess`), applied to `POST/PATCH/DELETE /userGroup`;
   - `manageGroupMembership`: `permit(principal is User, action == …, resource) when
     { context.administeredGroups.contains(context.targetGroup) }` (admin via the
     blanket) — `POST/DELETE /userGroupMember`;
   - `readUserGroup`: admin, or a group admin over the group(s) they administer — list
     when the caller administers at least one group (handler row-filters the page to
     administered groups), item when `context.administeredGroups` contains
     `context.targetGroup`;
   - `searchDirectoryUsers`: admin, or a caller administering at least one group;
   - `readUserGroupAuthority`: any authenticated `User` principal (booleans only, no
     group or user data).
   No existing permit is changed. A Cedar evaluation needs an explicit `ALLOW`; a policy
   outage is TMF 503 and a deny is TMF 403, both audited by the delivered helper. The
   exact set predicate for "administers at least one group" and the Cedar/VP engine's
   support for it are verified against current Verified Permissions documentation at
   detail design/build (ADR-0050's build-stage verification pattern). Alternatives
   rejected: a Cognito `groupAdmin` group (cannot express per-group authority, 60-minute
   token staleness); handler-side checks (splits enforcement, not Cedar-testable);
   reusing `manageIdentity` for group-admin membership (would open all admin resources).

5. **Oversight model — recorded in ADR-0051.** Group administration (membership
   management of one administered group) and Program Manager supervision (oversight of
   supervised project managers' projects, ADR-0024) are two orthogonal authorities;
   customer coverage is a shared mechanism, not an authority; group administration
   grants no project read or assignment right; row 33 builds on this split.

6. **Sync-only group commands — recorded in ADR-0052.** All group commands are
   synchronous REST only (deviation from AGENTS.md §8.2 by precedent ADR-0021 decision 6,
   ADR-0029, ADR-0034). `Idempotency-Key` required, single idempotent handler, TMF
   `Error`, fail-closed Cedar, same-transaction audit; no queue, no DLQ, no consumer, no
   events; seam preserved for a later async entry.

7. **Studio gate via an authority check that returns no group or user data (SV-4).** The
   screen's first and only request for a caller without authority is
   `GET /userGroupAuthority`, which returns two booleans (`platformAdmin`, `groupAdmin`)
   and **no** group or user data; the spec's "issues no request for group or user data"
   holds as written (no spec wording change needed). The screen renders a skeleton while
   the probe runs, an error state with correlation id and retry on failure, and
   `AccessRefused` when both flags are false without issuing any `/userGroup` or `/user`
   read. A 403 on any later read renders `AccessRefused` with reason and correlation id
   and clears group/user data; access changes take effect on the next load because the
   probe and every read are uncached, decision-time server decisions. Admin view
   (`platformAdmin: true`) loads `/userGroup`, `/user`, `/role`, `/userRole`,
   `/customerAssignment` and the `demoCustomer` registry (customer picker) and offers
   all admin controls; group-admin view (`groupAdmin: true` and not admin) loads only
   `/userGroup` (server returns administered groups only), shows admins/covered
   customers read-only or absent, offers member add/remove and member search via
   `GET /user?search=`, and has **no** role or direct-customer field or request. A user
   who is both gets the admin view. The screen is a separate route
   (`/admin/users-and-groups`, new "Users and groups" nav entry), not wrapped in the
   role-only `RoleGate` (group-admin authority is data, not a token claim). Every
   choice of users, customers, roles, admins and members is a searchable picker listing
   entries by label (shared `SearchablePicker` in `packages/ui-kit`); the picker's text
   input is search-only and the selected value is always an option's identifier, so no
   field accepts a typed identifier. Alternatives: reuse `GET /userGroup` as the gate
   (would request group data for a refused caller — violates the spec); trust the token
   roles client-side (cannot know group-admin authority; would make the UI the gate).

8. **Covered customers come from the identity customer registry.** Group covered
   customers are validated against `identity_demo_customer` (the same registry
   `customerAssignment` validates against and `demoCustomer` reads; keys are the
   `customer_key` external ids used as Cedar `targetCustomer`), and the admin picker
   lists that registry by `name` through the delivered `GET /demoCustomer`. No new
   customer-picker endpoint. The group-admin view never opens the customer picker.

9. **Seed adds `galaxy-pm`'s role record idempotently.** Extend `infra/lambda/seed`'s
   `SeedStore` protocol/implementation with get-or-create for the
   `customerProjectManager` role row (`identity_role`, `is_system = true`) and the
   `galaxy-pm` `identity_user_role` row; re-running the seed inserts nothing twice. The
   seed does not create new users or change which users it creates. The seed custom
   resource's content hash already re-triggers the seed when the bundled code changes.

10. **Contract and error model.** `contracts/openapi/identity-access.yaml` gains the
    `userGroup`, `userGroupMember`, `userGroupAuthority` paths/schemas, the `user` search
    parameter and the new error/documentation text; its `info.version` is bumped
    (1.2.0 → 1.3.0); `packages/api-clients` is regenerated. `party-account.yaml` gets the
    coverage-basis documentation only (no path/shape change; contract tests updated).
    Status mapping (the Detailed design error model is the single owner of the per-status
    table): malformed/blank/empty/invalid field, unknown or disabled user, or unknown
    customer in a create/patch/member payload → 400 `InvalidInput` with no change and no
    audit row (the spec's "Invalid group payload is refused" and "Group admin adds an
    unknown user or an existing member" scenarios, and the proposal's Assumptions); 403
    is reserved for a **Cedar denial** (non-admin on admin operations such as
    `manageUserGroup`; group admin on a non-administered or unknown group read or
    membership write, decided **before** any load so there is no existence oracle;
    caller with neither authority on group read or user search; client token on
    user-only permits) with no change, no data and the `request.denied` audit row
    written by the decision helper; duplicate group name, duplicate membership, removing
    the last admin → 409 with no change; removing a non-member → 404 (per design; the
    spec allows 404 or 409), and an admin gets 404 for an unknown group or member id;
    policy service or DSQL unavailable → 503 fail closed; idempotent replay → the
    original status/body, no second write.

11. **AI/MCP, events, agents unchanged.** No event is produced or consumed; no MCP tool,
    agent, eval or simulator changes; no new secret.

## Risks / Trade-offs

- **[Group admin adds any active user (including themselves) to a group they administer,
  granting coverage of that group's admin-set customers]** → inherent in the owner's
  model: the group admin manages the roster, the platform admin controls the group's
  covered customers. Mitigation: every change is audited (actor, action, target group,
  outcome, correlation id); the admin can remove the member or the customer at any time;
  recorded for the security reviewer. Forbidding self-add would change the specs.
- **[Decision-time coverage adds a DSQL read to every user request]** → the union query
  replaces the delivered single assignment query (same one-query shape, one transaction);
  the program-manager path's extra queries are delivered behaviour; `directory_scope`
  reuse keeps one resolution per request where a handler needs it twice; no cache per
  the next-request requirement. Budget in NFRs.
- **[Concurrent group writes race on invariants (last admin, duplicate name/member)]** →
  every mutation updates the group row first in the OCC-retried transaction (per-group
  serialization), unique indexes backstop duplicates; the retry re-validates and returns
  a clean 409/400 naming the conflict. OCC exhaustion → 503, no change.
- **[Policy store validation is OFF; a wrong policy statement could deny everything or
  open an action]** → additive policies asserted by `infra/test/identity-stack.test.ts`
  and proven against real Verified Permissions at dev smoke (admin allow, group-admin
  allow/deny, non-admin deny, non-administered group deny, outage 503), the ADR-0050
  build-stage verification pattern.
- **[Group admin sees email addresses in the member picker]** → required by the spec;
  the group-admin search returns active users' directory data only (`User` resource:
  id, email, status) and never roles or direct customer assignments; those remain on
  admin-only resources (`userRole`, `customerAssignment`).
- **[`covers_customer` has no roles parameter, so a target's supervision union is not
  applied]** → deliberate: target validation requires an active project manager, whose
  coverage is own effective coverage (direct ∪ group); program managers oversee PMs, they
  are not PM assignment targets. Documented in `directory` docstrings and tests.
- **[No events for group changes]** → other components resolve coverage at decision time
  and have no projection to update; an event would add an AsyncAPI contract, outbox and
  sweeper for no consumer and would reintroduce a staleness path.
- **[Studio admin view loads all groups/users/roles/assignments]** → showcase volume is
  bounded (NFRs); lists use the delivered paging and `DataTable`; no new read model.
- **[A group admin's screen state can be stale after losing the admin designation]** →
  every save and read is re-decided server-side; a 403 renders `AccessRefused`/reason +
  correlation id, refreshes, and takes effect on the next load.

## Migration Plan

Ordered deployment (the delivered stack dependencies already sequence Identity →
IdentityAccess → Web hosting):

1. **Contracts:** extend `contracts/openapi/identity-access.yaml` (bump version), document
   the coverage basis in `party-account.yaml`; lint with Redocly; regenerate
   `packages/api-clients`.
2. **Migrations:** add the four `identity_user_group*` tables and their async indexes as
   new numbered files in `services/identity-access/migrations/` (one DDL statement per
   transaction), copied byte-identically into `infra/lambda/migrations`; the Identity
   stack's `Custom::GalaxyMigrations` resource applies them before the seed (existing
   dependency). No backfill (additive tables only).
3. **Shared library:** update `packages/py-common` (`directory` effective coverage,
   `covers_customer`, `customers_for_users`, `customer_scope`; `policy` opt-in group
   authority, reserved keys); switch the call sites in `party-account`, `identity-access`
   `demo.py` and `portal-events-authorizer`; align the listed test fakes/harnesses.
4. **Cedar:** additive actions/permits and schema entries in `infra/lib/identity-stack.ts`;
   update `identity-stack.test.ts` counts/statements; extend smoke assertions.
5. **`identity-access` API:** new handlers and router dispatch keys (`userGroup`,
   `userGroupMember`, `userGroupAuthority`), extended `user` search; wire the new routes
   in `infra/lib/identity-access-stack.ts` (IAM unchanged — same DSQL cluster, idempotency
   table and policy store grants); update `identity-access-stack.test.ts`.
6. **Seed:** extend `SeedStore` and the seed custom resource for the `galaxy-pm` role
   record; seed tests.
7. **UI:** `SearchablePicker` in `packages/ui-kit`; Users and groups screen and route/nav
   in `apps/studio`; unit and e2e tests.
8. **Verification and docs:** contract, integration, security, live-channel, UI and smoke
   tests; demo (`docs/demo/add-user-groups.md`), runbook (`docs/runbooks/user-groups.md`),
   `CHANGELOG.md`; deploy to dev and run the smoke script per the factory pipeline.

**Rollback:** every change is additive (tables, routes, Cedar actions/permits, helper
functions with unchanged signatures). Redeploying the previous stack versions restores
the prior behaviour; the new tables and their rows remain harmlessly (no other component
writes them); the seed re-run is idempotent; removing the additive permits fails closed
(group-admin operations deny) rather than opening anything. No data migration down is
required. Dev teardown removes everything as delivered.

## Open Questions

None. All decisions needed to fix the contracts and the task breakdown are recorded above
(the group-admin/program-manager oversight relation in ADR-0051; the sync-only deviation
in ADR-0052; the Studio authority gate resolving advisory SV-4 without a spec change).

## High-level design

### Component view

New elements are yellow, extended/changed elements are blue, untouched delivered
elements are green.

```mermaid
flowchart LR
    subgraph Actors["Actors"]
        ADM["Platform admin"]
        GADM["Group admin<br/>identity_user_group_admin"]
        PM["Customer PM / program manager"]
        OTHER["Other authenticated user"]
    end

    subgraph Studio["Galaxy Studio EXISTING + NEW screen"]
        SCREEN["Users and groups screen NEW<br/>route /admin/users-and-groups"]
        PROBE["Authority gate NEW<br/>GET /userGroupAuthority"]
        PICKER["SearchablePicker NEW<br/>packages/ui-kit"]
        SCREEN --> PROBE
        SCREEN --> PICKER
    end

    subgraph Edge["CloudFront + API Gateway EXISTING"]
        CF["Same-origin API paths<br/>ADR-0048"]
        APIGW["galaxy-dev-identity-access<br/>HTTP API"]
        CF --> APIGW
    end

    subgraph Identity["Galaxy-dev-Identity / IdentityAccess EXISTING stacks EXTENDED"]
        LAMBDA["identity-access router Lambda<br/>EXTENDED dispatch"]
        GROUP["userGroup / userGroupMember /<br/>userGroupAuthority handlers NEW"]
        AUDIT["identity_audit_entry<br/>same-transaction audit EXISTING pattern"]
        VP["Verified Permissions GalaxyIdentity<br/>5 additive actions / permits NEW"]
        DIR["galaxy_common.directory + policy<br/>effective coverage + group authority NEW"]
        LAMBDA --> GROUP
        GROUP --> VP
        GROUP --> AUDIT
        GROUP --> DIR
    end

    subgraph Consumers["Consumers of shared coverage"]
        PA["party-account reads + resolution<br/>CODE SWITCH"]
        AUTHZ["portal-events-authorizer<br/>CODE SWITCH"]
        PMD["project-management reads / target check<br/>UNCHANGED CODE inherits"]
        ORD["product-ordering / service-ordering reads<br/>UNCHANGED CODE inherits"]
    end

    subgraph Live["AppSync Events EXISTING"]
        CH["/projects projectId channel"]
    end

    subgraph Data["Aurora DSQL shared cluster EXISTING"]
        NEWT[("identity_user_group, identity_user_group_admin,<br/>identity_user_group_member,<br/>identity_user_group_customer NEW")]
        OLDT[("identity_customer_assignment, identity_program_assignment,<br/>identity_user, identity_role, identity_user_role,<br/>identity_audit_entry, identity_demo_customer EXISTING")]
    end

    subgraph Seed["Deploy-time custom resources EXISTING EXTENDED"]
        MIG["Migrations CR<br/>new DDL files NEW"]
        SEED["Seed CR<br/>galaxy-pm role record NEW"]
    end

    ADM --> SCREEN
    GADM --> SCREEN
    OTHER --> SCREEN
    SCREEN --> CF
    APIGW --> LAMBDA
    DIR --> NEWT
    DIR --> OLDT
    GROUP --> NEWT
    GROUP --> OLDT
    PM --> PA
    PM --> AUTHZ
    PA --> DIR
    AUTHZ --> DIR
    AUTHZ --> CH
    PMD --> DIR
    ORD --> DIR
    MIG --> NEWT
    SEED --> OLDT

    classDef clsNew fill:#fff8e1,stroke:#f57f17,color:#4a2c00
    classDef clsExt fill:#e3f2fd,stroke:#1565c0,color:#0d2a4a
    classDef clsOld fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    class SCREEN,PROBE,PICKER,GROUP,DIR,NEWT,MIG,SEED clsNew
    class LAMBDA,VP,AUDIT,PA,AUTHZ,CF,APIGW clsExt
    class ADM,GADM,PM,OTHER,OLDT,PMD,ORD,CH clsOld
```

Legend: yellow = new; blue = delivered element extended or switched by this change; green =
delivered, untouched. `identity-access` and `portal-events-authorizer` run on the shared
DSQL cluster without a VPC; no new AWS resource is introduced.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | Interface or resource | TMF API / resource | Capability |
|---|---|---|---|---|
| `identity-access` (new group handlers) | Admin CRUD of groups, admins, covered customers, members; group-admin own-group read and membership add/remove; authority probe; user directory search; audit of every change and denial | `POST/GET/PATCH/DELETE /userGroup`, `GET /userGroup/{id}`, `POST /userGroupMember`, `DELETE /userGroupMember/{id}`, `GET /userGroupAuthority`, `GET /user?search=` (base `/tmf-api/identityAccessManagement/v1`) | TMF672 (User Roles & Permissions) — Galaxy extension resources `userGroup`, `userGroupMember`, `userGroupAuthority` in TMF630 style; delivered `role`, `userRole`, `customerAssignment`, `programAssignment`, `auditEntry` unchanged | `identity-access` |
| `identity-access` (delivered, restated) | Customer-scoped demo collection and customer registry keep paths/shapes; `demoCustomerRecord` row filter switches to shared effective coverage | `GET /demoCustomerRecord`, `GET /demoCustomer` | TMF672 Galaxy extension (delivered) | `identity-access` |
| `identity-access` (seed) | Seed `customerProjectManager` role row and `galaxy-pm` role record idempotently | Seed custom resource → `identity_role`, `identity_user_role` | — | `identity-access` |
| `packages/py-common` | One decision-time resolution of effective coverage (direct ∪ groups; PGM union over that coverage) and target check; opt-in group-authority scope + reserved context keys | `galaxy_common.directory` (`customer_scope`, `covers_customer`, `customers_for_users`, effective coverage), `galaxy_common.policy.authorize` | — | `py-common` |
| `party-account` | Customer, party-role and account collections/item reads and party-context resolution scoped by shared coverage (incl. PGM union) | `GET` TMF629/632/666 collections/items, `POST /galaxy/party-account/v1/resolvePartyContext`, `GET /reference/{type}/{id}` | TMF629 Customer, TMF632 Party, TMF666 Account | `party-account` |
| `infra/lambda/portal-events-authorizer` | `/projects/{projectId}` subscribe decision uses shared coverage (members, PGM supervised union, admins pass) | AppSync Events Lambda authorizer (connect, subscribe) | — (live-channel interface, ADR-0047) | `project-portal` (live updates) |
| `project-management` (code unchanged) | Claim/assign/rule target check (`covers_customer`) and project scoping (`customer_scope`) inherit group coverage and the PGM union | `covers_customer`, `customer_scope` | TMF701 / `customerProject` (delivered) | `project-management` |
| `product-ordering`, `service-ordering` (code unchanged) | Customer-scoped order reads inherit group coverage and the PGM union through `customer_scope_for_reads` | TMF622 / TMF641 reads | TMF622 Product Ordering, TMF641 Service Ordering | `product-ordering`, `service-ordering` |
| `apps/studio` + `packages/ui-kit` | Users and groups screen, role/group-admin views, authority gate, searchable pickers, refusal/error states | Route `/admin/users-and-groups`; `SearchablePicker` | — | `studio` |
| Cedar policy store (Identity stack) | Additive actions/permits for group administration, membership, group read, user search, authority probe | `GalaxyIdentity::Action::*`, new resource types | — | `identity-access` |
| Migrations/Seed custom resources (Identity stack) | New DDL for the four group tables; `galaxy-pm` role record | DSQL | — | `identity-access` |

### Key flows

No asynchronous command entry exists for these operations (ADR-0052). The sync path is
the group administration flow; the "async" side affected by the change is the event-fed
live-channel subscription authorizer and every other component that resolves coverage at
its own next request. Three flows cover them: the sync write path, the next-request live
path (including the AppSync subscribe decision), and the main failure path.

**Flow 1 — sync path: admin creates a group, group admin adds a member.**

```mermaid
sequenceDiagram
    actor ADM as Platform admin in Studio
    actor GADM as Group admin in Studio
    participant UI as Users and groups screen
    participant API as API Gateway HTTP API
    participant FN as identity-access Lambda
    participant VP as Verified Permissions
    participant DB as Aurora DSQL

    ADM->>UI: open Users and groups screen
    UI->>API: GET /userGroupAuthority with Bearer JWT
    API->>FN: proxy event with X-Correlation-Id
    FN->>FN: verify JWT RS256 JWKS, iss, aud, exp, token_use=access
    FN->>VP: IsAuthorized readUserGroupAuthority
    VP-->>FN: ALLOW
    FN->>DB: read identity_user_group_admin for caller sub
    DB-->>FN: 0 rows
    FN-->>UI: 200 platformAdmin=true groupAdmin=false
    ADM->>UI: create group Connectivity PMs, admin pm-1, covered customer Customer B
    UI->>API: POST /userGroup with Idempotency-Key
    API->>FN: proxy event
    FN->>VP: IsAuthorized manageUserGroup
    VP-->>FN: ALLOW via adminFullAccess
    FN->>DB: one transaction validate refs, insert group, admins, customers, audit
    DB-->>FN: committed
    FN-->>UI: 201 Created Location /userGroup/g-1
    GADM->>UI: open screen, pick pm-2 in member picker, save
    UI->>API: POST /userGroupMember group g-1 user pm-2 with Idempotency-Key
    API->>FN: proxy event
    FN->>VP: IsAuthorized manageGroupMembership targetGroup=g-1 context.administeredGroups
    VP-->>FN: ALLOW administeredGroups contains g-1
    FN->>DB: one transaction validate active user, insert membership + audit
    DB-->>FN: committed
    FN-->>UI: 201 Created Location /userGroupMember/m-1
    Note over FN,DB: delivered tmf_handler idempotency wrapper runs before the handler and returns the original response on replay
```

**Flow 2 — next request: coverage is resolved at decision time by the shared resolution
(party-account read, project claim target check, AppSync live subscription).**

```mermaid
sequenceDiagram
    actor PM as pm-2 browser
    participant PA as party-account Lambda
    participant PMD as project-management Lambda
    participant AUTHZ as portal-events-authorizer Lambda
    participant DIR as galaxy_common.directory shared
    participant DB as Aurora DSQL
    participant VP as Verified Permissions

    PM->>PA: GET customer collection with Bearer JWT
    PA->>DIR: customer_scope(pm-2, roles)
    DIR->>DB: one transaction direct assignments UNION group-covered customers
    DB-->>DIR: customer-b
    DIR-->>PA: scope
    PA->>VP: IsAuthorized readPartyData assignedCustomers=[customer-b]
    VP-->>PA: ALLOW collection
    PA-->>PM: 200 only customer-b references
    PM->>PMD: claim unassigned project proj-b of customer-b with Idempotency-Key
    PMD->>DIR: covers_customer(pm-2, customer-b)
    DIR->>DB: EXISTS over direct UNION group-covered
    DB-->>DIR: true
    DIR-->>PMD: covered
    PMD-->>PM: 200 project owned by pm-2
    PM->>AUTHZ: AppSync Events subscribe /projects/proj-b with token
    AUTHZ->>AUTHZ: verify user JWT
    AUTHZ->>DIR: customer_scope(pm-2, roles)
    DIR->>DB: same shared resolution
    AUTHZ->>DB: read project customer for proj-b
    DB-->>AUTHZ: customer-b
    AUTHZ-->>PM: isAuthorized true ttlOverride 0
    Note over DB,AUTHZ: No event, projection or redeploy. For a programManager customer_scope unions the effective coverage of the supervised PMs (ADR-0024 shape unchanged). Removal revokes on the next decision because ttlOverride is 0.
```

**Flow 3 — main failure path: policy deny, policy outage, validation conflict, and the
screen rendering the refusal.**

```mermaid
sequenceDiagram
    actor GADM as Group admin removed concurrently
    participant UI as Users and groups screen
    participant API as API Gateway HTTP API
    participant FN as identity-access Lambda
    participant VP as Verified Permissions
    participant DB as Aurora DSQL

    GADM->>UI: save member change on group g-1
    UI->>API: POST /userGroupMember group g-1 user pm-3 with Idempotency-Key
    API->>FN: proxy event
    FN->>VP: IsAuthorized manageGroupMembership targetGroup=g-1
    alt Cedar deny
        VP-->>FN: EXPLICIT_DENY or IMPLICIT_DENY
        FN->>DB: INSERT identity_audit_entry outcome=denied request.denied
        FN-->>API: 403 TMF Error
        API-->>UI: 403 reason Forbidden correlation id
        UI-->>GADM: Access refused with reason and correlation id, refresh, no change shown
    else policy service unavailable or timeout (3 s, no retry)
        VP--xFN: error or timeout
        FN->>DB: INSERT identity_audit_entry outcome=failed request.unavailable
        FN-->>API: 503 TMF Error PolicyServiceUnavailable
        API-->>UI: 503 correlation id
        UI-->>GADM: error state with correlation id and retry, entered values kept
    else ALLOW then validation
        VP-->>FN: ALLOW
        FN->>DB: one transaction validate and write change + audit
        alt duplicate member, duplicate group name, or last admin removal
            DB-->>FN: conflict
            FN-->>API: 409 TMF Error Conflict, no change
            API-->>UI: 409 reason Conflict correlation id
            UI-->>GADM: refusal reason and correlation id, change unapplied, list refreshed
        else unknown user or customer, or invalid payload
            DB-->>FN: validation result
            FN-->>API: 400 TMF Error InvalidInput, no change
        else DSQL error or audit write failure
            DB--xFN: error
            FN-->>API: 503 TMF Error, transaction rolled back, no partial change
        end
    end
```

### Events and interfaces

**Events produced:** none. **Events consumed:** none.

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| — none new — | — | — | `identity-access` emits no events (no AsyncAPI contract); group changes are recorded as `identity_audit_entry` rows only. Delivered `party-account` events (`PartyRoleCreateEvent`, `PartyRoleAttributeValueChangeEvent`) are unchanged. Coverage takes effect at the next decision via the shared directory read, so no consumer needs an event. |

**HTTP interfaces (new or extended):** under
`/tmf-api/identityAccessManagement/v1` (TMF630 conventions: `id`/`href`/`@type`,
`offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`,
`application/merge-patch+json` PATCH, TMF `Error`, `Idempotency-Key` on commands,
`X-Correlation-Id`).

| Operation | Method and path | Cedar action | Notes |
|---|---|---|---|
| List user groups | `GET /userGroup` | `readUserGroup` | Admin: all; group admin: administered groups only (row-filtered); non-authority: 403 |
| Create user group | `POST /userGroup` | `manageUserGroup` | Admin only; 201 + `Location`; name unique; ≥1 admin; existing users/customers |
| Read user group | `GET /userGroup/{id}` | `readUserGroup` (targetGroup) | Admin any; group admin own group only (403 otherwise, before load) |
| Update user group | `PATCH /userGroup/{id}` | `manageUserGroup` | Admin only; name, administrators, members, coveredCustomers |
| Delete user group | `DELETE /userGroup/{id}` | `manageUserGroup` | Admin only; 204; removes admins, members, customers; coverage revoked next request |
| Add member | `POST /userGroupMember` | `manageGroupMembership` (targetGroup) | Admin or group admin of that group; 201 + `Location`; existing active user; 409 duplicate |
| Remove member | `DELETE /userGroupMember/{id}` | `manageGroupMembership` (targetGroup from row) | Admin or group admin of that group; 204; 404 non-member |
| Authority probe | `GET /userGroupAuthority` | `readUserGroupAuthority` | Any authenticated User; `{platformAdmin, groupAdmin}` booleans only, no group/user data |
| Search users | `GET /user?search=…` (extended) | `searchDirectoryUsers` | Admin: all matching users; group admin: matching active users; `User` resource (id, email, status) only; no roles/direct customers |
| Delivered admin resources (`role`, `userRole`, `customerAssignment`, `programAssignment`, `auditEntry`, `GET /user/{id}`, deactivate) | unchanged | `manageIdentity` | Admin only; unchanged |
| `party-account` TMF629/632/666 reads, `resolvePartyContext`, `GET /reference` | unchanged paths/shapes | delivered `readPartyData` | Coverage basis documented in `party-account.yaml` |
| AppSync Events `EVENT_CONNECT` / `EVENT_SUBSCRIBE /projects/{projectId}` | unchanged | delivered authorizer | Coverage via shared resolution; `ttlOverride` 0 |

**Shared library interface (`packages/py-common`):** `galaxy_common.directory` —
`customer_scope(user_id, roles)` (effective coverage + PGM supervised union),
`customers_for_users(ids)` (union of effective coverage), `covers_customer(user_id,
customer_key)` (effective coverage EXISTS), plus the effective-coverage helper used by
the row filters; `galaxy_common.policy.authorize(..., group_authority=True,
target_group=…)` resolves `administeredGroups` into the reserved context key and adds
`targetGroup`; `administeredGroups` and `targetGroup` join `_RESERVED_CONTEXT_KEYS`.
Existing signatures of `customer_scope`, `covers_customer`, `customers_for_users` and
`authorize` are unchanged; the group-authority scope is opt-in (default off → zero extra
queries, byte-identical context for all other callers).

### Data ownership

| Data | Owner | Store / resource | Read by | Notes |
|---|---|---|---|---|
| User group, its admins, members, covered customers | `identity-access` | `identity_user_group`, `identity_user_group_admin`, `identity_user_group_member`, `identity_user_group_customer` | `identity-access` handlers; the shared directory resolution (sanctioned shared-cluster read pattern) | Only `identity-access` writes these tables; other components read via `galaxy_common.directory` (same pattern as `identity_customer_assignment`) |
| Direct customer assignments, program-manager supervision, users, roles, user roles, audit trail, demo customer registry | `identity-access` (delivered) | `identity_customer_assignment`, `identity_program_assignment`, `identity_user`, `identity_role`, `identity_user_role`, `identity_audit_entry`, `identity_demo_customer` | Shared directory helpers; handlers | Unchanged; seed adds the `galaxy-pm` role record |
| **Effective customer coverage (direct ∪ group; PGM union)** | Not stored — derived | Computed at every decision from the two rows above | `galaxy_common.policy`, `party-account`, `portal-events-authorizer`, `project-management`, order components | Single resolution in `galaxy_common.directory`; no projection, no cache — next-request effect is structural |
| Group-admin authority (`administeredGroups`) | Not stored — derived | `identity_user_group_admin` read at decision time | Cedar context of `identity-access` group handlers | Opt-in resolution; grants membership administration only (ADR-0051) |
| Customer, party-role, account projections | `party-account` (delivered) | `party_account*` tables | party-account reads | Scoped by the shared coverage; no schema change |
| Projects, target coverage | `project-management` (delivered) | `project_customer_project` etc. | project-management reads, portal-events-authorizer (project customer read) | Product code unchanged; inherits coverage |
| Studio screen data (users with roles, direct customers, memberships; groups with admins/members/customers) | Derived view | None — composed in the browser from the API resources (`userGroup`, `user`, `role`, `userRole`, `customerAssignment`, `demoCustomer`) | Studio only | Read model is a client-side join, no new table; group-admin view omits roles/direct customers and only sees administered groups |

### Integration

- **External systems:** none. No simulator, no outbound connector, no secret and no SSRF
  surface is added (no external HTTP call in this change).
- **Internal systems and transport:**
  - Studio SPA → CloudFront same-origin `/tmf-api/…` paths (ADR-0048) → API Gateway HTTP API
    → `identity-access` router Lambda: HTTPS REST sync for every screen operation.
  - `identity-access` Lambda → Verified Permissions (`IsAuthorized`, ~3 s timeout, no
    retry, fail closed) and → Aurora DSQL (IAM auth token, shared cluster, no VPC).
  - `party-account`, `project-management`, `product-ordering`, `service-ordering` →
    shared DSQL directory tables via `galaxy_common.directory` (read at decision time).
  - `portal-events-authorizer` Lambda → DSQL (directory coverage + project customer read)
    for AppSync Events connect/subscribe; AppSync Events channel `/projects/{projectId}`
    unchanged.
  - Seed and migrations custom resources (deploy time) → DSQL.
- **Authentication:** Cognito JWT RS256 verified handler-side on every route (delivered);
  M2M client tokens are refused for group operations because the new permits require
  `principal is User`; DSQL IAM authentication; AppSync subscriber token verified by the
  authorizer.
- **Test doubles needed:** existing in-memory identity DB fakes/harnesses updated to carry
  the group tables and coverage resolution (`tests/contract/identity_wsgi.py`,
  `tests/contract/project_management_wsgi.py`, `tests/service_catalog/sc_harness.py`,
  `services/*/tests` fakes listed in the proposal); injectable Verified Permissions
  client (`vp_client`) for policy tests; injectable DSQL provider (`set_provider`) for
  the authorizer; local PostgreSQL restricted to the DSQL subset for integration tests;
  Studio fetch mocks/Playwright for screen states. No new simulator.

### Agents and MCP

None. `identity-access` and `party-account` expose no MCP tools for these resources today;
no operation of this change becomes an MCP tool, and no agent, eval set or AgentCore
Gateway target changes. The proposal records this as out of scope; any future MCP
exposure follows the delivered OpenAPI-to-Gateway pattern in a later change.

### Security

**Trust boundaries:**

1. **Browser (Studio SPA, untrusted) → CloudFront / API Gateway:** TLS; Cognito access
   token from the authorization-code + PKCE flow kept in memory only; all input treated
   as hostile and validated server-side (Pydantic boundary models, parameterized SQL).
2. **API Gateway → `identity-access` Lambda:** handler-side JWT verification (RS256/JWKS,
   issuer, audience, expiry, `token_use=access`); unauthenticated → TMF 401; no gateway
   authorizer (delivered posture).
3. **`identity-access` Lambda → Verified Permissions (Cedar):** one decision per request
   before any data access, fail closed; deny → TMF 403; outage/timeout → TMF 503; deny
   and outage audited. `assignedCustomers`, `targetCustomers`, `supervisedPMs`,
   `administeredGroups` and `targetGroup` are reserved context keys the call site cannot
   set through `extra_context`.
4. **`identity-access` Lambda → Aurora DSQL:** IAM auth token, no VPC; parameterized SQL
   only; each change and its audit row commit in one transaction; the audit write failure
   aborts the change (deny path: contained 500 while the request stays denied, TM-05).
5. **AppSync Events subscription (browser WebSocket) → authorizer Lambda:** user JWT
   verified; coverage evaluated on connect and subscribe with `ttlOverride: 0`; fail
   closed; the shared AppSync API key is publish-side only and never in the browser.
6. **Directory reads from other components → DSQL:** the sanctioned shared-cluster read
   pattern (ADR-0024, ADR-0049); shared helper only, no ad-hoc SQL; a directory read
   failure fails the decision closed (503).

**Authentication and authorization:**

- Authenticated: Cognito user JWT on every API route; machine client tokens authenticate
  but hold no permit for any new group action (implicit deny → 403).
- New Cedar actions/permits (additive; no delivered permit changed): `manageUserGroup`
  (admin only through `adminFullAccess`), `manageGroupMembership` (admin or
  `context.administeredGroups.contains(context.targetGroup)`), `readUserGroup` (admin or
  group admin of the targeted/administered group; handler row-filters the collection),
  `searchDirectoryUsers` (admin or any group admin), `readUserGroupAuthority` (any
  authenticated User, booleans only).
- Group-admin isolation: decided before any load (target group from path/body, or from
  the loaded member row for delete), so a non-administered or unknown group returns 403
  with no existence oracle; only membership add/remove is permitted; name, admins and
  covered customers are `manageUserGroup` (admin only); roles and direct customers remain
  on `manageIdentity` (admin only); the group-admin view omits them (absent, not
  read-only).
- `adminFullAccess` unchanged; no new Cognito group, no user provisioning, no role
  definition change.
- Next-request effect: every authority, coverage and actor role is read at decision time
  (no cache); removing a group admin, member or covered customer revokes on the next
  decision; the Studio probe has no cache.

**Secrets and data classification:**

- No secret is added or used; no API key, password or credential is involved; no outbound
  call (SSRF guard not applicable).
- Data classification internal: user identifiers (Cognito `sub`), email addresses
  (directory data, personal data shown to admins and — active users only — to group
  admins in the member picker per spec), group names, customer keys. No credentials, no
  payment data, no customer content beyond keys/names.
- Logging/audit: structured logs carry correlation id and resource ids only — never
  tokens, claims, emails or full payloads. `identity_audit_entry` records actor, action
  (`userGroup.create`, `userGroup.update`, `userGroup.delete`, `userGroup.member.add`,
  `userGroup.member.remove`, …), target group (and member id), outcome
  (`success`/`denied`/`failed`), timestamp and correlation id; refusals (Cedar `request.denied`,
  handler-side `record_denial`, policy `request.unavailable`) are recorded as denied/failed;
  audit reads stay admin-only.

**Threat notes for the security reviewer:** group-admin IDOR (own-group check in Cedar,
pre-load decision), horizontal/vertical escalation (group admin cannot rename, change
admins/customers, roles or assignments), admin-only resources unchanged, self-add by a
group admin (accepted owner model, audited, mitigation recorded), enumeration through
responses (403 without existence oracle; user search limited to directory fields),
email disclosure scope, race on last-admin/membership (per-group serialization + unique
constraints), idempotency replay (principal-scoped keys), audit integrity (same
transaction, append-only, admin read), API throttling (delivered 100 rps / 50 burst),
input bounds (closed models, length limits, non-empty ids).

### NFRs

Measurable budgets for the showcase (dev) environment:

| Aspect | Target / budget |
|---|---|
| Sync latency | `GET /userGroupAuthority` p95 ≤ 200 ms; `GET /userGroup` (≤ 50 groups) p95 ≤ 300 ms; `GET /user?search=` (≤ 100 users) p95 ≤ 300 ms; group/member write p95 ≤ 500 ms; p99 ≤ 1.5 s for all. One Cedar `IsAuthorized` call per request (3 s timeout, no retry). Lambda timeout 30 s (delivered). |
| Decision-time resolution | ≤ 1 DSQL transaction per request; one union query for a non-PGM caller; PGM adds supervision queries (delivered); group-authority lookup adds one query only for the identity-access group handlers (opt-in). Added identity overhead ≤ 30 ms p95; one resolution per request where a handler needs it twice (`directory_scope`). No cache. |
| Availability / fail-closed | Serverless, multi-AZ managed services; policy or directory outage → 503 (never allow); Cedar deny → 403; change + audit atomic. No availability SLO beyond delivered (showcase). |
| Expected volumes | ≤ 50 users, ≤ 20 groups, ≤ 10 covered customers per group, ≤ 5 groups per user, ≤ 2,000 rows total across the four tables; ≤ 10 writes/min (human-driven); ≤ 20 rps sustained, 50 burst (delivered HTTP API throttle 100 rps / 50 burst). Payloads small (≤ 200 references per write bound at detail design). |
| Resource budgets | Existing `identity-access` Lambda, shared DSQL cluster, `galaxy-idempotency` DynamoDB table, Verified Permissions store, Cognito pool, CloudFront; no new resource, no new queue or secret. Table storage < 1 MB. |
| Cost / idle note | **Idle cost ≈ $0.** All used services are usage-based / on-demand (Lambda, API Gateway HTTP API, DSQL ACU-seconds, DynamoDB on-demand, Verified Permissions per request, Cognito, CloudFront). **No hourly-charged or always-on service is introduced** (no VPC, NAT, ElastiCache, MSK, Kinesis, MQ, RDS, AppSync change, no new secret). Per-decision cost is one Cedar request + one small DSQL transaction — negligible at showcase volume. |

### Platform fit (AWS fit)

- **Services used:** the delivered `identity-access` Lambda (Python 3.13, arm64) and HTTP API
  Gateway route set; the shared Aurora DSQL cluster; the shared `galaxy-idempotency`
  DynamoDB table; the existing Verified Permissions policy store (`GalaxyIdentity`,
  additive static policies only); existing Cognito user pool (no new group);
  `portal-events-authorizer` Lambda and AppSync Events (code change only); existing
  CloudFront/S3 hosting for Studio. No new stack, no new Lambda, no new API, no queue,
  no event bus rule, no secret.
- **Constraints confirmation:** every resource stays in `us-east-2`; no VPC, NAT, VPC-bound
  service or cross-Region feature; Free-plan services only (no MSK, Kinesis, MQ,
  ElastiCache); no hourly charge (idle ≈ $0); tagging via the existing app aspect
  (`project=galaxy`, `env=dev`, `component=identity-access` / `identity` / `studio`);
  `cdk-nag` clean with no new suppressions expected (the new policies are the existing
  `CfnPolicy` pattern; the router Lambda and custom resources are extended in place).
- **DSQL compliance:** new tables use UUID PKs, `text` + `CHECK` where needed, typed
  filter/join/unique columns, `CREATE INDEX ASYNC`, one DDL statement per transaction,
  parameterized SQL only, small OCC-retried transactions; no `CREATE TYPE`, no temp tables,
  no `TRUNCATE`.

### Failure recovery

- **Cedar deny** → TMF 403 with `code`/`reason`, no change, denied audit row written by
  the decision helper; the Studio screen renders access refused with reason and
  correlation id and clears data.
- **Policy service outage/timeout** → TMF 503 `PolicyServiceUnavailable` (fail closed), no
  change, failed audit row; screen shows an error state with correlation id and a retry
  action keeping the entered form values.
- **Invalid payload / unknown user or customer / blank name** → TMF 400 with no change.
- **Duplicate group name, duplicate member, removing the last admin** → TMF 409 with no
  change; retry after a concurrent writer re-validates on the re-read state; screen
  shows reason and correlation id and refreshes the list without applying the change.
- **Removing a non-member** → TMF 404 with no change (allowed by the spec).
- **Idempotent replay** → the delivered `tmf_handler` idempotency gate returns the stored
  original response with no second write; a failed command does not consume its key, so
  the user can retry the same `Idempotency-Key` after a 503.
- **DSQL error / OCC exhaustion (≤ 5 jittered retries) / audit write failure** → the
  single transaction rolls back (no partial change), TMF 503/contained 500 fail closed;
  the change is never applied without its audit row.
- **Stale group-admin authority while the screen is open** → the next save/read is denied
  by Cedar → 403, screen shows access refused with reason and correlation id, refreshes;
  the next load shows the access-refused state (probe) with no group or user data.
- **Live channel subscription after removal** → next connect/subscribe decision denies
  (`ttlOverride: 0`, no cache); existing connections re-decide on the next subscribe.
- **Rollback** → additive-only change; redeploy previous stack versions; new tables and
  rows remain harmlessly; the seed is idempotent; removed additive permits fail closed.

### Test criteria

A change is verifiably complete when every spec scenario in `specs/identity-access`,
`specs/party-account` and `specs/studio` maps to at least one passing automated test
(traceability matrix in `factory/test-report.md`), lint, type checks, contract lint and
`npx openspec validate add-user-groups --strict` pass, and coverage is ≥ 80 % on changed
packages. Minimum suites:

- **Contract tests** (Schemathesis + contract suites): `tests/contract/test_identity_access_contract.py`
  updated for the new paths and `GET /user?search=` (including 400 on empty/invalid
  filter); `tests/contract/test_user_groups.py` new — status codes, `Location`/204,
  `X-Total-Count`/`X-Result-Count`, `Idempotency-Key` required, `Error` schema, 401/403/400/404/409/503;
  `tests/contract/test_party_account_contract.py` updated (coverage basis documented).
- **Security tests** (`tests/security/test_user_groups.py`, updated
  `tests/security/test_party_account_security.py`): non-admin denied on every admin
  operation; group admin allowed only on own group membership and refused (403, no change,
  denied audit) on rename, admins, covered customers, other groups and unknown groups;
  caller with neither authority 403 with no data; group admin user search carries no
  roles/direct customers; group-admin authority and membership never open
  `userRole`/`customerAssignment`/`auditEntry`; policy outage → 503 no change; audit
  entry for every success and refusal; M2M token denied; no existence oracle.
- **Integration tests** (`tests/integration/test_user_groups.py`,
  `tests/integration/test_pm_assignment_local.py`,
  `tests/integration/test_pm_assignment_target_coverage.py`): membership add grants
  group customer coverage on the next request and removal revokes it; group customer
  change and member of several groups union; group admin who is not a member gets no
  coverage; group coverage extends the program-manager supervised union; demo collection
  row filter; party-account collections, item reads and party-context resolution follow
  coverage; claim/assign target check accepts a group-covered PM; the seeded `galaxy-pm`
  role record permits claim; seed idempotency; local DSQL subset for migrations/indexes.
- **Live-channel tests** (`infra/lambda/portal-events-authorizer/tests/test_handler.py`):
  member and supervised group member authorized on `/projects/{projectId}`; removal
  refused; admin unchanged; unknown/uncovered refused; fail closed.
- **Shared-helper unit tests** (`packages/py-common/tests`): effective coverage union and
  PGM union; `covers_customer` group coverage; byte-identical context and no extra query
  for callers without groups or PGM; reserved context keys reject `extra_context`
  injection; opt-in group-authority context.
- **Infra tests** (`infra/test/identity-stack.test.ts`, `identity-access-stack.test.ts`,
  `party-account-stack.test.ts`): policy count and statement assertions for the new
  actions/permits; new routes wired to the router Lambda; existing DSQL/idempotency/VP
  grants sufficient (no new IAM statement or resource); `cdk-nag` clean.
- **UI tests** (Vitest + Testing Library, `packages/ui-kit` picker tests, Playwright
  `tests/e2e/users-and-groups.spec.ts`): admin creates group with pickers, sees saved
  state, re-open persists; admin sets roles and direct customers; admin sees group
  memberships; delete group; 409 and 503 rendering with reason/correlation id and form
  preservation/retry; picker filters and no-match; no field accepts a typed identifier;
  caller with no authority sees access refused and the test asserts no request to
  `/userGroup` or `/user` was issued; group-admin view lists administered group only, has
  no role/direct-customer fields, adds/removes a member; stale-admin 403 renders reason
  and correlation id and refreshes; access change takes effect on the next load.
- **Smoke and demo** (`scripts/smoke_user_groups.py`): deployed admin creates a group,
  adds a member as group admin, the member reads a covered customer next request and the
  group admin is refused on customers; `docs/demo/add-user-groups.md` walks the showcase
  story.

### For detailed design

Questions the technical designer must answer (HLD leaves these to `## Detailed design`):

1. **OpenAPI 3.1 contract (identity-access 1.3.0):** exact schemas for `UserGroup`,
   `UserGroupCreate`, `UserGroupUpdate` (merge-patch semantics for the arrays),
   `UserGroupCollection`, `UserGroupMember`, `UserGroupMemberCreate`,
   `UserGroupAuthority` (singleton shape, `id`/`href` treatment), the `user` search query
   parameter name and matching rule (case-insensitive substring on email, `minLength: 1`,
   interaction with `status`), examples, all error responses, and Redocly lint clean.
2. **DSQL DDL:** exact migration files (continue numbering from 0014), one DDL statement
   per transaction, column types, `CHECK` constraints, foreign keys, unique indexes
   (`identity_user_group.name` / `name_normalized`, `(group_id, user_id)` twice,
   `(group_id, customer_key)`, `(user_id, group_id)`), async index list, and the
   byte-identical copy into `infra/lambda/migrations`. Verify DSQL support for the chosen
   query shapes (UNION vs two statements, joins on the async indexes, `ANY(%s)`,
   `gen_random_uuid()`) against current Aurora DSQL docs.
3. **Shared resolution SQL:** exact parameterized queries for effective coverage,
   `customers_for_users`, `covers_customer`, `customer_scope` (PGM union over effective
   coverage), the helper for group-admin ids, `directory_scope` reuse, fail-closed mapping
   and tests guarding backward compatibility for callers without groups or PGM.
4. **Policy helper change:** parameter name/shape for the opt-in group-authority
   resolution, `target_group` argument, reserved-key additions, behavior when the
   group-admin read fails (fail closed 503, audit), and interaction with `directory_scope`.
5. **Cedar schema and statements:** exact text and resource types for `manageUserGroup`,
   `manageGroupMembership`, `readUserGroup`, `searchDirectoryUsers`,
   `readUserGroupAuthority`; the set predicate for "administers at least one group" (verify
   the operator against the deployed Verified Permissions engine; record fallback);
   policy-count/statement stack tests and build-stage dev smoke assertions.
6. **Handler sequencing and error mapping:** authorize-before-load, validation order
   (blank name/unknown user/customer → 400, duplicate name/last-admin/duplicate member →
   409, non-member removal → 404, non-administered/unknown group for non-admin → 403),
   `Idempotency-Key` requirement, member resource id derivation, `PATCH` replacement
   semantics, per-group serialization via the group row update inside the OCC-retried
   transaction, unique-violation mapping to 409, audit action strings and target values,
   and which refusals call `record_denial`.
7. **Seed:** `SeedStore` protocol additions (`get_or_create_role`, `get_or_create_user_role`),
   `is_system`/description values, role lookup by name, `galaxy-pm` sub lookup, idempotent
   SQL, contentHash re-trigger, seed tests.
8. **Routes and stack wiring:** `identity-access-stack.ts` route list and methods,
   router dispatch keys (`userGroup`, `userGroupMember`, `userGroupAuthority`), route
   matching order, IAM confirmation (no new grant), stack tests, policy count updates in
   `identity-stack.test.ts`.
9. **Call-site switches:** exact function edits in `party-account` `reads.py` /
   `resolution.py`, `identity-access` `demo.py`, `portal-events-authorizer` handler; which
   tests and in-memory fakes are aligned; confirmation that `project-management`,
   `product-ordering`, `service-ordering` product code stays untouched and their fakes
   carry the new tables.
10. **Studio screen and picker:** route file/component layout, nav entry, probe-first gate
    with no data requests, admin versus group-admin views and absent fields, query keys and
    invalidation after save, `SearchablePicker` API (search-only input, option selection,
    keyboard/a11y, loading/empty/no-match), 400/403/409/503 rendering with reason and
    correlation id, form preservation on error, generated client usage.
11. **Idempotency interactions:** delivered `tmf_handler` idempotency gate behavior on
    replay and after failure for the new POST/PATCH/DELETE routes; tests.
12. **Observability and non-functional verification:** Powertools logs/metrics without PII,
    correlation propagation, X-Ray, what the smoke script asserts for latency/fail-closed
    behavior; test plan details and traceability to every spec scenario.

## Detailed design

This section is owned by the technical designer and answers the twelve "For detailed design"
questions above. The change introduces **no durable workflow, no event, no MCP tool, no agent,
no simulator, no outbound connector and no secret** — those subsections state that explicitly.

### Contracts

**Files changed** (both linted with `npx --yes @redocly/cli lint`, clean):

| File | Version | Change |
|---|---|---|
| `contracts/openapi/identity-access.yaml` | 1.2.0 → **1.3.0** (additive minor) | New paths `userGroup`, `userGroup/{id}`, `userGroupMember`, `userGroupMember/{id}`, `userGroupAuthority`; new schemas `UserGroup`, `UserGroupCreate`, `UserGroupUpdate`, `UserGroupCollection`, `UserGroupMember`, `UserGroupMemberCreate`, `UserGroupMemberRef`, `UserGroupAuthority`; new path parameters `UserGroupId`, `UserGroupMemberId`; additive `search` query parameter on `GET /user`; tags and descriptive text; three additive resources under the existing base path `/tmf-api/identityAccessManagement/v1` (TMF630 style). No delivered path, schema, parameter or response changed. |
| `contracts/openapi/party-account.yaml` | 1.0.0 → **1.0.1** (documentation only) | Coverage-basis wording only: effective coverage = direct assignments plus user-group-covered customers (program manager: supervised union), resolved at decision time. No path, parameter, schema or error change. |

`party-account`'s read paths and shapes do not change; its program-manager supervised union is
enforced by two additive `programManager` `readPartyData` permits in
`infra/lib/party-account-stack.ts` (see Security and IAM › party-account Cedar, m-5097).

**No AsyncAPI change**: `identity-access` emits no events (ADR-0052); `party-account` events are
unchanged. `packages/api-clients` is regenerated by the build
(`npm run codegen --workspace @galaxy/api-clients`) — `src/generated/identity-access.ts` gains the
new paths/schemas; no hand-written API types.

**Operations added or extended** (base `/tmf-api/identityAccessManagement/v1`; every operation
carries `X-Correlation-Id`; commands require `Idempotency-Key`; errors are the TMF `Error`):

| Method & path | operationId | Command | Cedar action | Success | Error responses declared |
|---|---|---|---|---|---|
| `GET /userGroup` | `listUserGroup` | read | `readUserGroup` on `UserGroupCollection` | `200` + `X-Total-Count` / `X-Result-Count` | 400, 401, 403, 500, 503 |
| `POST /userGroup` | `createUserGroup` | command | `manageUserGroup` | `201` + `Location` | 400, 401, 403, 409, 500, 503 |
| `GET /userGroup/{id}` | `getUserGroup` | read | `readUserGroup` on `UserGroup` (`targetGroup`) | `200` | 401, 403, 404, 500, 503 |
| `PATCH /userGroup/{id}` | `patchUserGroup` | command | `manageUserGroup` | `200` | 400, 401, 403, 404, 409, 500, 503 |
| `DELETE /userGroup/{id}` | `deleteUserGroup` | command | `manageUserGroup` | `204` | 400, 401, 403, 404, 500, 503 |
| `POST /userGroupMember` | `createUserGroupMember` | command | `manageGroupMembership` (`targetGroup`) | `201` + `Location` | 400, 401, 403, 404, 409, 500, 503 |
| `DELETE /userGroupMember/{id}` | `deleteUserGroupMember` | command | `manageGroupMembership` (`targetGroup` from row) | `204` | 400, 401, 403, 404, 500, 503 |
| `GET /userGroupAuthority` | `getUserGroupAuthority` | read | `readUserGroupAuthority` | `200` | 400, 401, 403, 500, 503 |
| `GET /user?search=…` | `listUser` (extended) | read | `searchDirectoryUsers` when `search` present; delivered `manageIdentity` when absent | `200` + paging headers | 400, 401, 403, 500, 503 |

**Contract decisions (Q1):**

- `UserGroup` carries `name` (`minLength: 1`, `maxLength: 200`), `administrators` (`minItems: 1`,
  `Reference` to `User`), `members` (`UserGroupMemberRef[]`), `coveredCustomers` (`Reference` to
  `DemoCustomer`), `createdAt`, `updatedAt`, plus `id`/`href`/`@type`/optional
  `@baseType`/`@schemaLocation`.
- `UserGroupCreate` requires `name` and `administrators` (`minItems: 1` → no admin is a schema
  `400`, matching the spec's "no admin → 400"); `members` and `coveredCustomers` are optional
  (default empty).
- `UserGroupUpdate` is the merge-patch payload (`application/merge-patch+json`): absent field =
  unchanged; present array **replaces** the set (`[]` clears `members`/`coveredCustomers`); `null`
  is rejected `400`. `administrators` has no `minItems` in the update schema so an empty array
  reaches the handler and is refused `409` (the design's last-admin conflict invariant, Decision
  10). `UserGroup.members` output entries are `UserGroupMemberRef`
  (`{id, href, @type: "UserGroupMember", user: Reference, addedAt?}`) — the entry's `id` is the
  membership resource id used by `DELETE /userGroupMember/{id}` and `user` identifies the member.
  `UserGroupCreate.members` / `UserGroupUpdate.members` take **user** references (Cognito `sub`).
  This refines the HLD's "members (user refs)" into a membership reference that carries the user
  reference so the group-admin screen can remove a member without a typed identifier or an extra
  list endpoint; the group read still lists each member's user reference.
- `UserGroupMember` = `{id, href, @type, group: Reference, user: Reference, addedAt}`;
  `UserGroupMemberCreate` = `{group, user}` (both required). `group` is the group id, `user` the
  Cognito `sub`.
- `UserGroupAuthority` is a singleton: `id` is the constant `"authority"`, `href` is the singleton
  path `/tmf-api/identityAccessManagement/v1/userGroupAuthority` (no `{id}` address exists),
  `@type` `UserGroupAuthority`, required booleans `platformAdmin` and `groupAdmin`, no other
  fields.
- `GET /user` gains the `search` query parameter (`type: string`, `minLength: 1`, `maxLength: 100`).
  **Matching rule:** the value is trimmed; empty or whitespace-only or longer than 100 characters
  is `400 InvalidInput`; matching is a case-insensitive substring of `email` only (never `id`,
  roles or assignments); users with `email IS NULL` never match when `search` is present.
  `search` combines with `status` by AND; for a non-admin (group-admin) caller the effective status
  is `active` (so `search=…&status=disabled` is `200` empty). With `search` absent the delivered
  `manageIdentity` admin-only list is unchanged (including its response example).
- `UserGroupAuthority` is the only operation permitting any authenticated `User`; a client (M2M)
  token is rejected `403` by the permits' `principal is User` guard.

### Data model

**Migrations** (new numbered files continuing `services/identity-access/migrations/` to `0014`;
one DDL statement per file per DSQL rule 9; byte-identical copies in
`infra/lambda/migrations/src/galaxy_migrations/sql/` — the parity test
`infra/lambda/migrations/tests/test_migrations.py` enforces it; the migration custom resource
applies them before the seed; no backfill because all four tables are additive):

`0015_identity_user_group.sql`

```sql
-- 0015 — Galaxy user groups (userGroup resource). name_normalized is the
-- case-folded unique key; name is the display text. No jsonb: every
-- filter/unique key is a typed column.
CREATE TABLE identity_user_group (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name            text NOT NULL,
  name_normalized text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_identity_user_group_name CHECK (length(name) BETWEEN 1 AND 200),
  CONSTRAINT ck_identity_user_group_name_norm CHECK (length(name_normalized) BETWEEN 1 AND 200),
  CONSTRAINT uq_identity_user_group_name_normalized UNIQUE (name_normalized)
);
```

`0016_identity_user_group_admin.sql`

```sql
-- 0016 — group administrators (the administeredGroups context source, ADR-0051).
-- user_id is the Cognito sub, validated as an existing active user by the
-- handler (no FK to identity_user: the delivered identity_customer_assignment
-- pattern). FK violations are non-retryable; the handler deletes children
-- before the group row.
CREATE TABLE identity_user_group_admin (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id   uuid NOT NULL REFERENCES identity_user_group(id),
  user_id    text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_admin UNIQUE (group_id, user_id)
);
```

`0017_identity_user_group_member.sql`

```sql
-- 0017 — group members; membership crossed with identity_user_group_customer
-- yields the member's group-covered customers.
CREATE TABLE identity_user_group_member (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id   uuid NOT NULL REFERENCES identity_user_group(id),
  user_id    text NOT NULL,
  added_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_member UNIQUE (group_id, user_id)
);
```

`0018_identity_user_group_customer.sql`

```sql
-- 0018 — the customers a group covers (customer_key references the identity
-- customer registry, the same registry customerAssignment validates against).
CREATE TABLE identity_user_group_customer (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id     uuid NOT NULL REFERENCES identity_user_group(id),
  customer_key text NOT NULL REFERENCES identity_demo_customer(customer_key),
  added_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_customer UNIQUE (group_id, customer_key)
);
```

Async indexes (`CREATE INDEX ASYNC`; the unique constraints' own indexes already serve lookups
leading with `group_id` — `(group_id, user_id)` for admins/members and `(group_id, customer_key)`
for customers — and `name_normalized` is unique):

`0019_idx_identity_user_group_admin_user.sql`

```sql
-- 0019 — the caller's administered group ids (policy helper opt-in read).
CREATE INDEX ASYNC idx_identity_user_group_admin_user ON identity_user_group_admin (user_id);
```

`0020_idx_identity_user_group_member_user.sql`

```sql
-- 0020 — the effective-coverage join: memberships by user, carrying group_id.
CREATE INDEX ASYNC idx_identity_user_group_member_user ON identity_user_group_member (user_id, group_id);
```

`0021_idx_identity_user_group_customer_customer.sql`

```sql
-- 0021 — reverse lookup: which groups cover a customer (target checks/diagnosis).
CREATE INDEX ASYNC idx_identity_user_group_customer_customer ON identity_user_group_customer (customer_key);
```

**DSQL verification notes (checked against the current Aurora DSQL docs):**

- `UNION` is supported **only as `UNION ALL`** (`INTERSECT ALL` / `EXCEPT ALL` likewise); plain
  `UNION` (distinct) is not listed. All coverage queries therefore use `UNION ALL` and deduplicate
  in Python preserving order (`dict.fromkeys`), as the delivered PGM union already does.
- `JOIN … ON`, `INNER/LEFT/RIGHT/FULL OUTER JOIN`, `ANY(%s)`, `LIMIT`, `DISTINCT`,
  `GROUP BY`, `WITH` (CTEs), `COUNT(*)`, `UPDATE … WHERE`, `DELETE … WHERE`, `INSERT … VALUES`,
  `ON CONFLICT`, `gen_random_uuid()` and foreign-key constraints (`REFERENCES`, optional
  `ON DELETE/UPDATE`) are supported (PostgreSQL 16 base). FKs are enforced; violations are
  non-retryable (`23503`), so handlers validate references inside the transaction and delete
  children before the group row (no `ON DELETE CASCADE`, bounded cardinality). Transaction
  mutation limit 3,000 rows — payload arrays are bounded at 200 references per write, so a group
  delete (≤ 3 × 200 children + 1 group + 1 audit) stays far below it.
- `lower(text) LIKE %s ESCAPE '\'` is core PostgreSQL 16 string behaviour (DSQL promises
  equivalent string operations); verify the `LIKE … ESCAPE` predicate on the local DSQL-subset
  Postgres and the dev cluster at build (fallback: filter the ≤ 50-row mirror in Python when the
  mirror is small — same observable result).
- `CHECK (length(name) BETWEEN 1 AND 200)` uses the core `length` function; confirm at build
  against the dev cluster (fallback: `CHECK (name <> '')`, with the 200-character bound enforced
  in the handler).
- No `CREATE TYPE`, no `jsonb`, no temp tables, no `TRUNCATE`, no sequence, no index sort order.

**Keys, constraints, invariants.** `name` is stored trimmed; `name_normalized =
unicodedata.normalize("NFKC", name.strip()).casefold()`. At least one administrator; members and
administrators must be existing **active** users (`identity_user.status = 'active'`);
`coveredCustomers` must be existing `identity_demo_customer.customer_key` rows (Decision 8).
Duplicate ids inside one payload array are collapsed (order preserved; reads sort
deterministically: administrators/members by `user_id`, covered customers by `customer_key`,
groups by `name_normalized`). Child rows keep their ids across a PATCH that retains them (update
diffs the sets), so membership ids are stable for the UI.

**Outbox / events:** none — `identity-access` has no outbox and emits no events (ADR-0052);
group changes are `identity_audit_entry` rows only.

**DynamoDB:** no new table, key or TTL. Commands use the existing shared `galaxy-idempotency`
table through the delivered Powertools gateway: record key `galaxy-idempotency#<sha256(effective
key)>`, effective key `{handler}#{principal}#{sha256(Idempotency-Key)}` (principal = verified
`sub`/`client_id`), retention 24 h (`expires_after_seconds=86400`); handler names are
`userGroup` and `userGroupMember` (`userGroupAuthority` is a read and never wrapped). No
callback-correlation table is added (no callbacks or waits).

**OCC hot spots and retry strategy:**

- The **group row** (`identity_user_group`) is the per-group serialization point: every mutation
  (create is an insert; PATCH, DELETE, member add, member remove) first writes/updates the group
  row (`UPDATE identity_user_group SET updated_at = now() WHERE id = %s`, plus the name columns
  for a PATCH that changes the name) in the same OCC-retried transaction as the child writes,
  invariant re-checks and audit insert. Concurrent mutations of one group collide on that row and
  the loser re-runs validation on the re-read state (`galaxy_common.db.transaction`: whole
  transaction, ≤ 5 attempts, jittered full backoff 50 ms–2 s, exhaustion `OccExhaustedError` →
  TMF 503). No global guard row; different groups do not contend.
- Unique constraints are the hard backstop: a `unique_violation` (SQLSTATE `23505`) maps through
  `galaxy_common.tmf.map_exception` to `409 AlreadyProcessed`; the handler's in-transaction
  pre-check raises `409 Conflict` (preferred when reached).
- Deletion removes child rows, then the group row, then writes the audit row in the same
  transaction (invariants: group exists; audit failure aborts the change).
- Coverage reads (directory) are read-only, one transaction per resolution, small tables (≤ 2,000
  rows total across the four tables per NFRs); no hot row, no cache — removal is visible on the
  next request.
- A fault injection (`FakeDSQL` OCC conflict on first attempt) covers retry re-validation.

### Workflows

**None.** There is no Lambda Durable Functions execution, coordinator, outbox, queue, DLQ or
scheduled job in this change. All user-group commands are synchronous REST handled by the
`identity-access` router Lambda (ADR-0052 records the §8.2 deviation); the only retry mechanisms
are:

1. whole-transaction OCC retry (≤ 5 attempts, jittered backoff) in `galaxy_common.db.transaction`,
   exhaustion → TMF 503;
2. the delivered idempotency gateway's bounded wait for a concurrent same-key duplicate
   (`GALAXY_IDEMPOTENCY_WAIT_SECONDS`, default 30 s → 503 `CommandInProgress`).

No steps, callbacks, wait-for-condition polling, per-step retry policy, compensation, PONR,
jeopardy timer, 1-year rollover guard, invocation type or qualified alias apply. Non-retryable
outcomes: validation (400), Cedar deny (403), not found (404), conflict (409), FK violation
(23503), policy outage (503, one VP call, 3 s timeout, no retry) and OCC exhaustion (503).

### Shared resolution and policy helper (`packages/py-common`, Q3/Q4)

**`galaxy_common.directory` — one effective-coverage implementation.**

New/changed functions (existing signatures of `customer_scope`, `customers_for_users`,
`covers_customer`, `supervised_pm_ids`, `assigned_customers`, `is_active_user`,
`is_active_project_manager` are unchanged):

| Function | SQL (parameterized only) | Notes |
|---|---|---|
| `_effective_coverage_query` (internal) | `SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s UNION ALL SELECT c.customer_key FROM identity_user_group_member m JOIN identity_user_group_customer c ON c.group_id = m.group_id WHERE m.user_id = %s` | params `(user_id, user_id)`; `UNION ALL` only (DSQL); dedupe with `dict.fromkeys` preserving order. One transaction. |
| `_effective_coverage_for_users_query` | same with `user_id = ANY(%s)` twice | params `(list(ids), list(ids))`; empty input returns `[]` without a query (delivered guard). |
| `covers_customer(user_id, customer_key)` | `SELECT 1 FROM identity_customer_assignment WHERE user_id = %s AND customer_key = %s UNION ALL SELECT 1 FROM identity_user_group_member m JOIN identity_user_group_customer c ON c.group_id = m.group_id WHERE m.user_id = %s AND c.customer_key = %s LIMIT 1` | returns `bool(rows)`; target check = direct ∪ group (no supervision union — a claim/assign target is an active project manager, whose own coverage is direct ∪ group). |
| `customers_for_users(ids)` | effective union query | returns deduped union (used by PGM union). |
| `administered_group_ids(user_id)` | `SELECT group_id FROM identity_user_group_admin WHERE user_id = %s` | returns `[str(row[0]) ...]` (group ids). Opt-in group-authority read. |
| `DirectoryScope` (frozen dataclass) | fields `assigned_customers: list[str]`, `supervised_pm_ids: list[str]`, `administered_groups: list[str]` | returned by `resolve_scope`. |
| `resolve_scope(user_id, roles, *, include_administered_groups=False, provider=None) -> DirectoryScope` | one `transaction`: effective coverage for the user (1 query); if `programManager`: supervised ids (`SELECT project_manager_user_id FROM identity_program_assignment WHERE program_manager_user_id = %s`) then effective coverage for `ANY(supervised)`; if `include_administered_groups`: `administered_group_ids` query | the only combined scope read; called by the identity-access group handlers and passed to `policy.authorize`, so Cedar context and handler row-filtering share one read. |
| `customer_scope(user_id, roles, provider=None)` | delegates to the same query helpers | returns `(scope.assigned_customers, scope.supervised_pm_ids)`; non-PGM = 1 query (was 1 query); no-group callers get the identical set; PGM = 3 queries (as delivered). |
| `supervised_pm_ids(user_id)` | unchanged | — |

**Backward-compatibility guards:** a user with no group membership and no `programManager` role
gets the same customer keys and Cedar context as before, with no extra query on the non-PGM path
(one query replaces one query); `resolve_scope(..., include_administered_groups=False)` adds no
query; every helper raises on a directory failure so the caller fails closed (503). Unit tests
in `packages/py-common/tests` assert SQL text + params, UNION ALL + Python dedupe, the PGM union
over effective coverage, no-extra-query for callers without groups/PGM, and `administered_group_ids`.

**`galaxy_common.policy.authorize` — opt-in group authority (Q4).**

- New keyword-only parameters (all default to the delivered behaviour): `group_authority: bool =
  False`, `target_group: str | None = None`, `group_authority_scope: Sequence[str] | None =
  None`.
- `_RESERVED_CONTEXT_KEYS` gains `"administeredGroups"` and `"targetGroup"` (a call site passing
  either through `extra_context` raises `ValueError` before any VP call or audit, like the
  delivered keys).
- For a `user` principal (a client gets no group context and no `principal is User` permit):
  - when `group_authority_scope is not None`, the administered ids are taken as given (already
    resolved by `directory.resolve_scope` — one read per request);
  - else when `group_authority=True`, read `directory.administered_group_ids(caller.subject,
    provider=dir_provider)`; a read exception sets the existing `directory_failed` flag → the
    delivered fail-closed path (`request.unavailable` audit + TMF 503
    `PolicyServiceUnavailable`, one audit write attempt, contained 500 if that write fails);
  - when `group_authority` or `group_authority_scope is not None`, add
    `context["administeredGroups"] = _to_cedar_value(administered_groups)` (a Cedar set, present
    even when empty — the permits test `!isEmpty()`/`contains`);
  - when `target_group is not None`, add `context["targetGroup"] = _to_cedar_value(target_group)`
    (string). Collection decisions pass no `target_group`, so the key is absent.
- When the new parameters are at their defaults the context map is **byte-identical** to the
  delivered helper (no `administeredGroups`/`targetGroup` keys, zero extra queries) — guarded by
  tests. `directory_scope` (the existing 2-tuple of assigned customers + supervised PMs) still
  avoids a second customer-scope read; `group_authority_scope` is its companion for the group
  handlers (one `resolve_scope` transaction serves both).
- `record_denial` is unchanged. The policy helper keeps its fail-closed mapping: deny → 403
  (`request.denied` audit), outage → 503 (`request.unavailable` audit).

**Call-site switches (Q9)** — the three local direct-assignment filters are deleted/replaced; no
second coverage implementation remains:

| File | Change |
|---|---|
| `services/party-account/src/party_account/reads.py` | `assigned_customers(user_sub, roles)` now calls `directory.customer_scope(user_sub, roles, provider=deps.get_provider())[0]` (no `identity_customer_assignment` SQL here); `_collection_row_filter(caller)` resolves the scope once; the list handlers pass `directory_scope=(scope[0], scope[1])` into `_authorize_collection` so the Cedar context and row-filter share one read. `authorize_item` unchanged (per-item decisions inherit coverage). `row_filter_applies()` unchanged (non-admin user; admins/M2M see all). |
| `services/party-account/src/party_account/resolution.py` | `_resolution_row_filter()` calls `reads.assigned_customers(caller.subject, caller.roles)` — the same helper, so a program manager's resolution now gets the supervised union too (the delivered local filter lacked it). |
| `services/identity-access/src/identity_access/demo.py` | `_assigned_customers(user_sub)` becomes `directory.customer_scope(user_sub, roles)[0]` (or is removed and inlined); `list_demo_customer_record` resolves the scope once for a non-admin user and passes `directory_scope` to `authorize`; `get_demo_customer_record` per-item `authorize` unchanged; `_row_filter_applies()` unchanged. |
| `infra/lambda/portal-events-authorizer/src/galaxy_portal_events_authorizer/handler.py` | `_customer_covered` becomes `assigned, _supervised = directory.customer_scope(caller.subject, caller.roles, provider=provider); return customer in assigned` (imports `customer_scope`; removes `customers_for_users`/`supervised_pm_ids` imports). Admin pass, deny reasons, fail-closed wrapper and `ttlOverride: 0` unchanged. |
| `services/project-management`, `services/product-ordering`, `services/service-ordering` | **Product code unchanged**: they already call `directory.customer_scope` / `directory.covers_customer` / `order_scope.customer_scope_for_reads` (which calls `directory.customer_scope`), so they inherit group coverage and the PGM union with no edit. |
| Test fakes/harnesses aligned (no product code): | `tests/contract/identity_wsgi.py`, `tests/contract/party_account_wsgi.py`, `tests/contract/project_management_wsgi.py`, `tests/service_catalog/sc_harness.py`, `services/identity-access/tests/identity_access_fakedb.py`, and the identity-table fakes in `services/{party-account,project-management,product-ordering,service-ordering,notifications,integration-hub,service-catalog}/tests` gain the four tables and the effective-coverage SQL (or stub `directory` at the same seam). |

Because the delivered `party-account` Cedar permits named only `customerProjectManager`, the same
change adds two additive `programManager` `readPartyData` permits in
`infra/lib/party-account-stack.ts` so a program manager's collection and per-item decisions are
allowed over `context.assignedCustomers` (the supervised union that `customer_scope` now
returns) — see Security and IAM › party-account Cedar (m-5097).

### Handlers and modules

**Trigger and wrapper (all identity-access handlers).** API Gateway HTTP API v2 proxy →
`identity_access.router.handler` → the per-resource `tmf_handler(..., idempotency=IdempotencySpec(
required=False), handler_name=<name>, auth=auth_config())`. `tmf_handler` parses the event,
verifies the Cognito JWT (RS256/JWKS/issuer/audience/expiry/`token_use=access`; 401), wraps
commands in the delivered Powertools idempotency gateway, maps `TmfApiError` and `map_exception`,
and always sets `x-correlation-id` and lower-cased header keys. Commands call
`require_idempotency_key(request)` in the business dispatcher (missing header → 400
`MissingIdempotencyKey`). No events are emitted.

**Router dispatch (`router.py`).** `_DISPATCH` gains `"userGroup": groups.handler`,
`"userGroupMember": group_members.handler`, `"userGroupAuthority": group_authority.handler`.
Matching is the first path segment equal to a key (exact segment match): `userGroup` never
collides with `userGroupMember`, `userGroupAuthority` or `user`; no ordering dependency.

**Modules.** `identity_access/groups.py` (`UserGroupCreate`, `UserGroupUpdate`, `groups.handler`,
`user_group_business`, domain write/read helpers, SQL constants);
`identity_access/group_members.py` (`UserGroupMemberCreate`, `group_members.handler`,
`user_group_member_business`); `identity_access/group_authority.py` (`user_group_authority(
request)` GET); `identity_access/users.py` extended `list_user` + `_search_users`; shared
`identity_access/tmf_helpers.py` additions:
`_ROUTE_SEGMENT_BY_TYPE["UserGroup"]="userGroup"`, `_ROUTE_SEGMENT_BY_TYPE["UserGroupMember"]=
"userGroupMember"`; `_REQUIRED_BY_TYPE["UserGroup"]=("name","administrators","members",
"coveredCustomers")`, `["UserGroupMember"]=("group","user")`, `["UserGroupAuthority"]=
("platformAdmin","groupAdmin")`; `identity_access/audit.py` reused unchanged.

**Authorization helper (`_authorize_group` in a small `identity_access/group_auth.py` or
`groups.py`).** All group handlers decide through one helper so there is one Cedar call shape:

- user caller **without** `admin`: resolve `scope = directory.resolve_scope(caller.subject,
  caller.roles, include_administered_groups=True, provider=deps.get_provider())` (one DSQL
  transaction, fail closed) then `authorize(action=…, resource=…, resource_id=…,
  target_group=…, group_authority=True, group_authority_scope=scope.administered_groups,
  directory_scope=(scope.assigned_customers, scope.supervised_pm_ids), provider=…,
  vp_client=deps.get_vp_client())`; returns `scope` for row-filtering;
- `admin` user (or any other kind): `authorize(action=…, resource=…, resource_id=…,
  target_group=…, provider=…, vp_client=deps.get_vp_client())` (no administeredGroups read;
  admin passes via `adminFullAccess`; a client has no permit → 403).

Cedar evaluates **before any group/user load** for `GET /userGroup/{id}`, `PATCH/DELETE
/userGroup/{id}`, `GET /userGroup`, `GET /user?search=` and `POST /userGroupMember` (the target
group is the request's `group.id`). For `DELETE /userGroupMember/{id}` the target group is
necessarily read from the membership row (Decision 10); an absent row leaves `targetGroup` absent
from the context, which the Cedar permit requires, so a non-admin caller gets 403 in both the
unknown and the other-group case (no existence oracle); only an admin reaches the `404`.

**Operation sequencing (Q6).**

1. **`GET /userGroupAuthority`** — `authorize(action="readUserGroupAuthority",
   resource="UserGroupAuthority")` (any `User` → ALLOW; client → 403; policy outage → 503 before
   any read); then `administered = directory.administered_group_ids(caller.subject,
   provider=deps.get_provider())`; body `{id:"authority", href:"/tmf-api/identityAccessManagement/
   v1/userGroupAuthority", "@type":"UserGroupAuthority", platformAdmin: "admin" in
   caller.roles, groupAdmin: len(administered) > 0}`; 200, `apply_fields_one`. No group/user data.
2. **`GET /userGroup`** — `scope = _authorize_group("readUserGroup", "UserGroupCollection")`
   (group admin permitted only when `administeredGroups` is non-empty; non-authority/Cedar
   outage → 403/503 before data); `parse_paging` (400). Admin: `SELECT COUNT(*) FROM
   identity_user_group` and `SELECT id, name, created_at, updated_at FROM identity_user_group
   ORDER BY name_normalized LIMIT %s OFFSET %s`. Group admin: `… WHERE id = ANY(%s)` with
   `[uuid.UUID(g) for g in scope.administered_groups]` (same ORDER BY/LIMIT/OFFSET; count with
   the same WHERE); empty administered set never reaches here (Cedar denied). In the same read
   transaction, three child selects for the page's group ids: `SELECT group_id, user_id FROM
   identity_user_group_admin WHERE group_id = ANY(%s) ORDER BY user_id`; `SELECT id, group_id,
   user_id, added_at FROM identity_user_group_member WHERE group_id = ANY(%s) ORDER BY user_id`;
   `SELECT group_id, customer_key FROM identity_user_group_customer WHERE group_id = ANY(%s)
   ORDER BY customer_key`. Assemble `members` as `UserGroupMemberRef` entries; `apply_fields`
   (keeps `name`+arrays via `_REQUIRED_BY_TYPE`); 200 + `X-Total-Count`/`X-Result-Count`.
3. **`GET /userGroup/{id}`** — `group_id = path_id(request, "userGroup")` (raw string);
   `_authorize_group("readUserGroup", "UserGroup", resource_id=group_id, target_group=group_id)`
   → a group admin gets 403 before any load for another or an unknown id; non-authority 403.
   Then `uuid_or_404(group_id)` (admin malformed/unknown → 404), load the group row and its three
   child sets in one transaction; absent → 404; assemble; `apply_fields_one`; 200.
4. **`POST /userGroup`** — dispatch requires `Idempotency-Key`; `authorize(action="manageUserGroup",
   resource="UserGroup")` (admin only → 403 before parsing; group admin/non-admin 403). Validate
   `UserGroupCreate` (Pydantic error → 400 `InvalidInput`); `name = name.strip()`; empty or
   `len(name) > 200` → 400; dedupe arrays; `administrators` empty → 400 (schema `minItems: 1`);
   `name_normalized = NFKC(casefold(name))`. One OCC transaction: validate all referenced users
   (`SELECT user_id FROM identity_user WHERE user_id = ANY(%s) AND status = 'active'` — the
   union of admins ∪ members; a missing id → 400 `InvalidInput` naming the first missing id, no
   write) and customers (`SELECT customer_key FROM identity_demo_customer WHERE customer_key =
   ANY(%s)`; missing → 400); duplicate name check `SELECT id FROM identity_user_group WHERE
   name_normalized = %s` → 409 `Conflict`; `INSERT INTO identity_user_group (id, name,
   name_normalized) VALUES (%s, %s, %s)` (app `uuid.uuid4()`); insert admin/member/customer rows
   (`INSERT INTO identity_user_group_admin (id, group_id, user_id) VALUES (%s, %s, %s)`, same
   for member with `added_at` default, `INSERT INTO identity_user_group_customer (id, group_id,
   customer_key) VALUES (%s, %s, %s)`); `write_audit_entry(conn, action="userGroup.create",
   target=str(group_id))`. A `23505` backstop maps to 409 (`map_exception`). Reload the group and
   children, 201 with `Location` = `href` and the `UserGroup` body.
5. **`PATCH /userGroup/{id}`** — dispatch key gate; `authorize(action="manageUserGroup",
   resource="UserGroup", resource_id=path_id)` (admin only; group admin 403 before load).
   `group_id = uuid_or_404(path_id)`. Parse `UserGroupUpdate` (JSON merge patch: unknown members
   ignored per RFC 7386; `null` on `name`/arrays → 400 via Pydantic; present arrays must be lists
   of `{id: non-empty string}`; dedupe). `name` present: strip/blank/length → 400; compute
   normalized. `administrators` present and empty → **409 `Conflict`** (last-admin invariant).
   One OCC transaction: serialization write `UPDATE identity_user_group SET updated_at = now()
   WHERE id = %s` (or with `name = %s, name_normalized = %s` when renaming — fixed SQL constants);
   read the row `SELECT id, name, name_normalized FROM identity_user_group WHERE id = %s`, absent
   → 404 (admin only; rollback); if renaming: duplicate check `SELECT id FROM identity_user_group
   WHERE name_normalized = %s AND id <> %s` → 409; validate references (active users for
   administrators ∪ members, known customers) inside the transaction → 400; read current child
   sets (`SELECT id, user_id FROM identity_user_group_admin WHERE group_id = %s`, members with
   `id, user_id, added_at`, customers); diff: delete removed (`DELETE FROM
   identity_user_group_admin WHERE group_id = %s AND user_id = %s` etc.), insert added with
   `uuid.uuid4()` (retained members keep their ids), keep unchanged; verify at least one admin
   remains (`SELECT COUNT(*) FROM identity_user_group_admin WHERE group_id = %s` → 0 → 409,
   defense); write one audit row per changed aspect — `userGroup.rename`,
   `userGroup.admins.update`, `userGroup.members.update`, `userGroup.customers.update` — each
   with `target=str(group_id)` (a PATCH with no effective change writes no audit row and returns
   200 with the current resource). Commit; reload; `apply_fields_one`; 200.
6. **`DELETE /userGroup/{id}`** — dispatch key gate; `authorize(action="manageUserGroup",
   resource="UserGroup", resource_id=path_id)` (admin; group admin/non-admin 403 before load);
   `uuid_or_404(path_id)`. One OCC transaction: `UPDATE identity_user_group SET updated_at =
   now() WHERE id = %s` (serialize); `SELECT id FROM identity_user_group WHERE id = %s` — absent
   → 404 (rollback, no audit); `DELETE FROM identity_user_group_admin WHERE group_id = %s`,
   `…_member …`, `…_customer …`; `DELETE FROM identity_user_group WHERE id = %s`;
   `write_audit_entry(conn, action="userGroup.delete", target=str(group_id))`. 204, no body.
7. **`POST /userGroupMember`** — dispatch key gate. Extract `target_group` defensively from the
   raw JSON body (`body["group"]["id"]` when it is a non-empty string, else `None`) and call
   `_authorize_group("manageGroupMembership", "UserGroupMember", target_group=target_group)`
   **before** full validation/load: a group admin is allowed only when `administeredGroups`
   contains the body's group id; a malformed body without a group id is denied for non-admins
   (403); an admin passes the blanket. Then parse `UserGroupMemberCreate` (400 if invalid/missing
   `group.id`/`user.id`). One OCC transaction: `UPDATE identity_user_group SET updated_at =
   now() WHERE id = %s`; verify the group exists (`SELECT id FROM identity_user_group WHERE id =
   %s`; absent → 404, admin only, rollback); verify the user is active (`SELECT user_id FROM
   identity_user WHERE user_id = %s AND status = 'active'`; absent → 400 `InvalidInput`);
   duplicate check `SELECT id FROM identity_user_group_member WHERE group_id = %s AND user_id =
   %s` → 409 `Conflict`; `INSERT INTO identity_user_group_member (id, group_id, user_id) VALUES
   (%s, %s, %s)` (`uuid.uuid4()`); `write_audit_entry(conn, action="userGroup.member.add",
   target=str(group_id))`. Commit; reload the row; 201 with `Location` and the
   `UserGroupMember` body.
8. **`DELETE /userGroupMember/{id}`** — dispatch key gate; `member_id = uuid_or_404(path_id)`
   (malformed → 404; no resource can exist). Read the row in one transaction: `SELECT id,
   group_id, user_id, added_at FROM identity_user_group_member WHERE id = %s`; `target_group =
   str(row[1])` when found, else `None`. `_authorize_group("manageGroupMembership",
   "UserGroupMember", resource_id=str(member_id), target_group=target_group)`: a non-admin with
   an absent row or another group's row is 403 (no existence oracle); an admin is allowed. If
   the row was absent (admin only) → 404. One OCC transaction: `UPDATE identity_user_group SET
   updated_at = now() WHERE id = %s` (serialize on the group); `SELECT group_id FROM
   identity_user_group_member WHERE id = %s` (concurrently removed → 404, rollback); `DELETE
   FROM identity_user_group_member WHERE id = %s`; `write_audit_entry(conn,
   action="userGroup.member.remove", target=target_group)`. 204, no body. Removing a non-member
   is therefore the 404 the design chose (existence of the membership row).
9. **`GET /user?search=…`** — `search = request.query.get("search")`. Absent: delivered
   `manageIdentity` authorize + delivered query (unchanged). Present: trim; empty or `len > 100`
   → 400 `InvalidInput`; `validate_enum_param(query, "status", ("active","disabled"))`;
   `_authorize_group("searchDirectoryUsers", "UserDirectory")` (admin passes the blanket; a
   group admin passes when `administeredGroups` is non-empty; non-authority 403; client 403;
   outage 503). SQL: base `SELECT id, user_id, email, status, created_at, updated_at FROM
   identity_user WHERE lower(email) LIKE %s ESCAPE '\'` with pattern `'%' + escape_like(search.
   casefold()) + '%'` (`escape_like` escapes `\`, `%`, `_`); admin adds `AND status = %s` when
   `status` is given; non-admin uses effective status `requested status if given else 'active'`
   — if that effective status is not `'active'` the page is `200` empty (COUNT 0, no query);
   otherwise adds `AND status = 'active'`. Count with the same WHERE (`SELECT COUNT(*) …`), page
   with `ORDER BY user_id LIMIT %s OFFSET %s`; `apply_fields`; 200 + paging headers. A user with
   `email IS NULL` never matches `LIKE`. Response items are `User` resources only (id, email,
   status, timestamps) — no roles or customer assignments are joined or returned.

**Audit action strings and targets (Q6):** `userGroup.create` (target new group id),
`userGroup.rename`, `userGroup.admins.update`, `userGroup.members.update`,
`userGroup.customers.update`, `userGroup.delete`, `userGroup.member.add`,
`userGroup.member.remove` (all target the group id — the spec's audit scenarios assert the
target is `g-1`; `identity_audit_entry` has a single `target` column, so the member id is not a
separate column; the membership row id is the resource id returned on add). `write_audit_entry`
runs inside the same DSQL transaction (actor from the verified caller, correlation id from the
request). **Refusals:** all authorization refusals are Cedar outcomes written by
`authorize()` — `request.denied` (target `UserGroup:<id>`, `UserGroupMember:<id>`,
`UserGroupCollection`, `UserDirectory` or `UserGroupAuthority`) and `request.unavailable`
(outage/failed audit on the deny path). Handler-side validation/conflict refusals (400/404/409,
including removing a non-member) write **no** audit row — the delivered `assignments.py` pattern
(duplicate assignment 409 and unknown customer 400 write no audit); the new handlers do **not**
call `record_denial` (no authorization refusal bypasses Cedar).

**Idempotency interactions (Q11):** command handlers use the delivered
`tmf_handler(idempotency=IdempotencySpec(required=False))` + `require_idempotency_key` guard (the
same posture as every delivered identity-access resource). A POST/PATCH/DELETE carrying
`Idempotency-Key` runs inside the Powertools gateway (principal-scoped effective key, 24 h
record): a replay with the same key returns the stored proxy response — original status, body
and headers (including `Location`) — with the **current** request's `x-correlation-id`, and
performs no second write. A failed command (`TmfApiError`, including 400/403/409/503) propagates
out of the decorated core, so Powertools deletes the IN_PROGRESS record: the key is not consumed
and the client may retry the same key after a transient 503 (the Studio form does). A
concurrent duplicate already in progress waits (bounded by `GALAXY_IDEMPOTENCY_WAIT_SECONDS`,
default 30 s) then replays or returns 503 `CommandInProgress`; a stranded IN_PROGRESS record
with a passed invocation expiry self-heals. Replays carry the stored headers through
`assert_no_secrets`. Tests: replay of create (one group, same 201 body/`Location`), replay of
member add (one membership), same key after a forced 503 executes once, different
principal with the same key gets an independent record, GET with an `Idempotency-Key` is never
wrapped (delivered read-only rule).

**Seed (`infra/lambda/seed`, Q7).** `SeedStore` protocol gains
`get_or_create_role(name: str, description: str | None, is_system: bool) -> str` (returns the
role id) and `get_or_create_user_role(user_id: str, role_id: str) -> None`. `DsqlSeedStore`:
`SELECT id FROM identity_role WHERE name = %s`; if absent `INSERT INTO identity_role (name,
description, is_system) VALUES (%s, %s, %s)` then re-read the id (or `INSERT … RETURNING id`);
`SELECT id FROM identity_user_role WHERE user_id = %s AND role_id = %s`; if absent `INSERT INTO
identity_user_role (user_id, role_id) VALUES (%s, %s)` — all parameterized, the delivered
get-or-create pattern (autocommit connection; no SAVEPOINT). `run_seed` after mirroring users:
`PROJECT_MANAGER_ROLE = "customerProjectManager"`, description `"Customer project manager — sees
only assigned customers' data."`, `is_system=True`, then
`store.get_or_create_user_role(pm.sub, role_id)`. No new users/groups; `galaxy-pm` keeps its
Cognito `customerProjectManager` group membership and now gains the `identity_role` /
`identity_user_role` record so `directory.is_active_project_manager` is true. The seed custom
resource's `contentHash` (`bundledContentHash(seedFunction.entry)`) already re-triggers on the
code change; it still depends on the migration CR. `infra/lambda/seed/tests/test_seed.py` fake
store gains both methods; new tests: role row and membership created once, re-run adds nothing,
`galaxy-pm` holds `customerProjectManager`, `galaxy-admin` does not, existing seeds unchanged.

**Stack wiring and routes (Q8).** `infra/lib/identity-access-stack.ts` adds eight routes to the
existing base `/tmf-api/identityAccessManagement/v1` on the one router Lambda:
`GET|POST /userGroup`, `GET|PATCH|DELETE /userGroup/{id}`, `POST /userGroupMember`,
`DELETE /userGroupMember/{id}`, `GET /userGroupAuthority` (delivered `/user` GET is already
wired). **No IAM change:** the router's existing grants already cover the new tables (same DSQL
cluster, `dsql:DbConnect`+`DbConnectAdmin`), the same policy store (`verifiedpermissions:
IsAuthorized`), the same `galaxy-idempotency` table and the same Cognito actions; environment
variables are unchanged (the pinned env list in `identity-access-stack.test.ts` is unchanged).
`infra/test/identity-access-stack.test.ts` updates: the expected `RouteKey` set gains the eight
shared routes → `AWS::ApiGatewayV2::Route` 25 → 33 and `AWS::Lambda::Permission` 25 → 33; the
stack inventory keeps 1 API, 1 integration, 1 stage, 1 Lambda, 1 role, 1 policy, 2 log groups.
`infra/lib/identity-stack.ts` adds the Cedar schema entries and five policies (see below); its
custom resources are untouched except the bundled seed/migration code. `infra/lib/party-account-
stack.ts` is unchanged (shared Foundation cluster grant already covers the identity tables; add
a stack-test assertion that the API/sync roles' `dsql:DbConnect`/`DbConnectAdmin` target the
shared cluster hosting `identity_user_group*` and that no new grant/statement appears).
`infra/lib/portal-events-stack.ts` unchanged (authorizer env/grant already on the shared
cluster). `infra/lib/web-hosting-stack.ts`: add `identityAccess` to the **Studio** app's `apis`
pick (the Portal already forwards it) so `/tmf-api/identityAccessManagement/*` is same-origin
for Studio (ADR-0048); `infra/test/web-hosting-stack.test.ts` expected Studio path list gains
`/tmf-api/identityAccessManagement/*`; CSP `connect-src 'self'` unchanged; optional
`VITE_IDENTITY_ACCESS_API_BASE_URL: '/'` in the runtime config.

### Integration

No external system, connector type, mapping template (JSONata) or simulator is added or changed
(no outbound HTTP call, no SSRF surface, no secret). The integration points are internal:

- Studio SPA → CloudFront same-origin `/tmf-api/identityAccessManagement/*` → API Gateway →
  `identity-access` router Lambda (HTTPS, sync REST).
- `identity-access` → Verified Permissions (`IsAuthorized`, ~3 s timeout, no retry, fail closed)
  and → Aurora DSQL (IAM auth via the connector, shared Foundation cluster, no VPC).
- `party-account`, `portal-events-authorizer`, `project-management`, `product-ordering`,
  `service-ordering` → the shared `identity_*` tables through `galaxy_common.directory` (read at
  decision time; no network hop to identity-access). `portal-events-authorizer` also reads the
  project's customer row as delivered.

**Test doubles/simulators needed:** none new. Existing fakes are aligned: the identity
in-memory DB (`services/identity-access/tests/identity_access_fakedb.py`,
`tests/contract/identity_wsgi.py`) gains the four tables and the new statements
(`UNION ALL`/`JOIN`/`ANY`/`LIKE … ESCAPE` support or a stubbed `directory` seam), the
contract WSGI apps (`tests/contract/party_account_wsgi.py`, `project_management_wsgi.py`,
`tests/service_catalog/sc_harness.py`) and the listed service fakes gain the tables/coverage;
injectable `vp_client` (policy tests) and `set_provider` (authorizer tests) are used as
delivered; local PostgreSQL restricted to the DSQL subset (async index DDL adapted) for the
migration/coverage integration run; Playwright route mocks for the Studio states.

### MCP and agents

**None.** No MCP tool, AgentCore Gateway target, agent, model profile, prompt, guardrail or eval
case changes; `identity-access` and `party-account` expose no MCP tools for these resources
today. No agent description or tool schema mentions user groups. No new secret/model profile.

### UI

**Route and navigation.** New route `/admin/users-and-groups` in `apps/studio/src/router.tsx`
(`usersAndGroupsRoute`, component `UsersAndGroupsScreen`), a "Users and groups" link in
`RootLayout.tsx` primary nav (visible to every signed-in user — authority is data, not a token
claim, so the nav entry cannot be role-gated; the screen itself is gated by the probe). The
screen is **not** wrapped in `RoleGate`.

**Components/files.**

- `packages/ui-kit/src/SearchablePicker.tsx` (+ tests, exported from `index.ts`):
  `SearchablePickerOption = { id: string; label: string; description?: string }` (label is the
  human name/email; `id` is the value). Props: `label`, `options`, `selected: string[]`,
  `onChange(ids: string[])`, `multiple?` (default true), `searchQuery?`, `onSearchChange?(q)`,
  `isLoading?`, `error?`, `onRetry?`, `emptyMessage?`, `testId` (default `searchable-picker`).
  The internal `<input>` is **search-only**: it filters `options` by case-insensitive substring
  of `label`/`description` (client mode) or calls `onSearchChange` (server mode used by the
  group-admin member picker with `GET /user?search=`); its text never becomes a selection. Options
  render in a listbox (`role="listbox"`, `aria-multiselectable`, options `role="option"` with
  `aria-selected`); click/Enter toggles selection; ArrowUp/ArrowDown move the active option;
  selected entries render as removable chips (`aria-label` on the remove button); keyboard focus
  is visible; loading shows `Skeleton`; error shows `ErrorState` with retry; no match shows the
  empty message and nothing selectable. Test ids: `${testId}-search`, `${testId}-option-${id}`,
  `${testId}-selected-${id}`, `${testId}-remove-${id}`, `${testId}-empty`. WCAG 2.2 AA (axe in
  component tests).
- `apps/studio/src/features/users-and-groups/UsersAndGroupsScreen.tsx` — orchestrator: probe
  first, then admin view or group-admin view; tabs/sections Groups and Users (Users only in the
  admin view).
- `.../usersAndGroupsQueries.ts` — TanStack Query hooks over the generated `identity-access`
  client (`createIdentityAccessClient`), with `idempotencyKey()` on commands and
  `application/merge-patch+json` PATCH bodies. Query keys: `['identity','authority']`,
  `['identity','groups']`, `['identity','users']`, `['identity','userSearch', term]`,
  `['identity','roles']`, `['identity','userRoles']`, `['identity','customerAssignments']`,
  `['identity','customers']`. Saves invalidate the affected keys (`groups`, `users`,
  `userRoles`, `customerAssignments`); no polling.
- `.../GroupEditorDialog.tsx` (admin: `Modal` with name text input — the only free-text field,
  a group **name**, not an identifier — and `SearchablePicker`s for administrators, members and
  covered customers), `.../UserEditorDialog.tsx` (admin: `SearchablePicker`s for roles and
  direct customers; save issues `POST`/`DELETE /userRole` and `POST`/`DELETE
  /customerAssignment`), `.../GroupMembersDialog.tsx` (group-admin: members list with remove
  buttons calling `DELETE /userGroupMember/{id}`, member `SearchablePicker` fed by
  `GET /user?search=` calling `POST /userGroupMember`). Delete via `ConfirmAction` (destructive)
  for the admin.
- `apps/studio/src/lib/api/clients.tsx` + `lib/auth/config.ts`: add `identityAccess` client on
  `IDENTITY_ACCESS_TMF_BASE = '/tmf-api/identityAccessManagement/v1'` with base URL
  `env.identityAccessApiBaseUrl ?? ''` (same-origin); `StudioEnv` gains
  `identityAccessApiBaseUrl` from `VITE_IDENTITY_ACCESS_API_BASE_URL ?? ''`. Token and
  `X-Correlation-Id` are added by the existing auth fetch wrapper; non-2xx throws `ApiError`
  carrying the TMF reason and the response correlation id.

**States (all screens).**

- **Probe loading** — `Skeleton` (`data-testid="users-and-groups-probe-loading"`); the probe is
  the only request; no `/userGroup`, `/user`, `/role`, `/userRole`, `/customerAssignment` or
  `/demoCustomer` call is issued.
- **Probe error** — `ErrorState` with correlation id and Retry (refetch probe only); no data
  request.
- **Access refused (probe both false)** — `AccessRefused` (`data-testid="users-and-groups-
  access-refused"`) with message naming the required authority (platform admin or group
  administrator); no group or user data requested or rendered.
- **Admin view** (`platformAdmin: true`): loads `/userGroup` (limit 200), `/user` (limit 200),
  `/role`, `/userRole`, `/customerAssignment`, `/demoCustomer`. Groups `DataTable` (name,
  administrators, members, covered customers, Edit/Delete) with "New group"; users `DataTable`
  (email, roles, direct customers, group memberships, Edit). Empty states with the next action
  (`EmptyState` + "New group"). Loading skeleton via `DataTable`.
- **Group-admin view** (`groupAdmin: true` and not `platformAdmin`): loads **only**
  `/userGroup` (the server returns administered groups only). Groups `DataTable` (name,
  administrators, members, covered customers); only "Manage members" is offered. Administrators
  and covered customers are rendered read-only text (no picker, no rename control, no admin
  picker). There is **no** Users section, role picker, direct-customer picker or any user
  roles/direct-customer value anywhere (absent, not read-only). Members editor: remove buttons
  and member `SearchablePicker` over `GET /user?search=`.
- **Refusal/error rendering**: a 403 on any later read or save renders `AccessRefused` with the
  TMF `reason` and `correlationId`, clears group/user data and refreshes the probe; a 409/400
  save refusal renders an inline alert in the dialog (`data-testid="users-and-groups-save-error"`)
  with `reason` and `correlationId`, leaves the change unapplied and reloads the list; a 503
  renders `ErrorState` with correlation id and Retry, keeping the entered form values (the retry
  re-submits the same body with the **same** `Idempotency-Key` that the failed attempt used,
  since a failed command does not consume its key).
- **Access changes on next load**: the probe query is uncached (`staleTime: 0`,
  `refetchOnMount: 'always'`, `gcTime: 0`) and the screen issues no other request before the
  probe resolves; a browser reload / re-open re-probes and a newly appointed group admin sees
  their group, a removed one sees `AccessRefused`.
- **Live updates**: none needed for this screen (no AppSync channel, no polling); saves
  invalidate local queries. `data-testid` hooks as listed; stable ids for Playwright.

### Security and IAM

**Cedar schema and policies (Q5)** — all additive in `infra/lib/identity-stack.ts`
(`cedarPolicies` and `buildCedarSchema()`; validation stays OFF):

| Action | appliesTo principalTypes | appliesTo resourceTypes | Permit |
|---|---|---|---|
| `manageUserGroup` | `["User"]` | `["UserGroup"]` | none explicit — platform admin via the delivered `adminFullAccess` blanket |
| `manageGroupMembership` | `["User"]` | `["UserGroupMember"]` | `groupAdminManageMembership` |
| `readUserGroup` | `["User"]` | `["UserGroup", "UserGroupCollection"]` | `groupAdminReadUserGroup` (item) + `groupAdminReadUserGroupCollection` (list) |
| `searchDirectoryUsers` | `["User"]` | `["UserDirectory"]` | `groupAdminSearchDirectoryUsers` |
| `readUserGroupAuthority` | `["User"]` | `["UserGroupAuthority"]` | `userGroupAuthorityRead` |

New entity types: `UserGroup`, `UserGroupCollection`, `UserGroupMember`, `UserDirectory`,
`UserGroupAuthority` (empty attribute records, reference-only like the delivered decision
resources). New policies (exact statements):

```cedar
// groupAdminManageMembership
permit(principal is User, action == GalaxyIdentity::Action::"manageGroupMembership", resource)
  when { context has targetGroup && context has administeredGroups &&
         context.administeredGroups.contains(context.targetGroup) };

// groupAdminReadUserGroupCollection — "administers at least one group" as a set predicate
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)
  when { resource is UserGroupCollection && context has administeredGroups &&
         !context.administeredGroups.isEmpty() };

// groupAdminReadUserGroup — own group only (targetGroup decided before any load)
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)
  when { resource is UserGroup && context has targetGroup && context has administeredGroups &&
         context.administeredGroups.contains(context.targetGroup) };

// groupAdminSearchDirectoryUsers
permit(principal is User, action == GalaxyIdentity::Action::"searchDirectoryUsers", resource)
  when { resource is UserDirectory && context has administeredGroups &&
         !context.administeredGroups.isEmpty() };

// userGroupAuthorityRead — any authenticated User, booleans only (mirrors modelRegistryRead)
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroupAuthority", resource);
```

- The set predicate for "administers at least one group" is Cedar's `.isEmpty()` (Cedar reference:
  `.isEmpty()` on a set evaluates true iff the set is empty; `.contains()` checks a single element)
  guarded by `context has administeredGroups` (short-circuit guard, the delivered
  `context has targetCustomers` pattern). Build-stage verification against the deployed Verified
  Permissions engine (ADR-0050 pattern): group-admin allow/deny on the four collection/item
  paths, empty-set deny, missing-context deny, outage 503. **Fallback (semantically identical,
  no policy-shape or spec change):** replace `!context.administeredGroups.isEmpty()` with
  `context.administeredGroups.containsAny(context.administeredGroups)` (true iff the set is
  non-empty; `containsAny` is already used by the delivered order-read permits and verified on
  the deployed engine).
- `manageUserGroup` has no explicit permit (admin passes the unchanged `adminFullAccess` blanket;
  a non-admin or client gets implicit deny → 403). No delivered identity-stack permit is changed;
  the five new policies do not mention `principal.roles` (the `principal is User` guard prevents a
  client evaluation error). The only Cedar change outside `identity-stack.ts` is the pair of
  additive `programManager` `readPartyData` permits in `infra/lib/party-account-stack.ts`
  recorded below; the delivered `party-account` statements stay byte-identical.
- **Policy-count / statement tests to update:** `infra/test/identity-stack.test.ts` — policy
  total 18 → **23**, exact `name/…` list gains the five names, `action ==` statements 12 → **17**
  (all five use `action ==`), role-keyed statements stay 15, schema action count 54 → **59**,
  plus new assertions for the five statements' text, `appliesTo` and the five entity types;
  `infra/test/capability-routing-stack.test.ts` (lines ~465 and ~487 synth the Identity stack) 18
  → **23**; `infra/test/pm-assignment-config.test.ts` (line ~723) 18 → **23**;
  `infra/test/identity-access-stack.test.ts` route/permission counts 25 → **33** and the route-key
  list; `infra/test/web-hosting-stack.test.ts` Studio path list; `infra/test/party-account-stack.test.ts`
  policy count 7 → **9** and the two new `programManager` statements (below).

**party-account Cedar — two additive `programManager` `readPartyData` permits (m-5097).** The
`party-account` spec delta defines the coverage basis to include "(for a program manager, its
supervised union)" for the customer, party-role and account collections, item reads and
party-context resolution, and its scenario "Group coverage extends a program manager's supervised
union for party data" has `pgm-1` hold **only** `programManager` and query the customer collection
for a `200` with `customer-b`'s references. The delivered `infra/lib/party-account-stack.ts`
permits (`PartyReadCollection`, `PartyReadAssignedRecord`) name only
`principal.roles.contains("customerProjectManager")`; `adminFullAccess` requires `admin` and the
named-Client pins cover only the M2M clients. A `programManager`-only caller would therefore be
denied by Cedar (403) before `reads.py`'s row filter — the handler switch (task 4.1) gives the
caller `context.assignedCustomers` = the supervised union, but no policy admits the role.
**Decision: add two additive permits** in `infra/lib/party-account-stack.ts` (entries in its
`cedarPolicies` map, same `GalaxyIdentity` policy store as the delivered party-account policies;
no new action, resource type, schema entry, IAM grant, environment variable or AWS resource —
the `readPartyData` action in `identity-stack.ts` already applies to `["User", "Client"]` and
`["PartyCollection", "PartyRecord"]`):

```cedar
// PartyReadCollectionProgramManager -> name/partyReadCollectionProgramManager
permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource)
  when { principal is User && resource is PartyCollection &&
         principal.roles.contains("programManager") };

// PartyReadAssignedRecordProgramManager -> name/partyReadAssignedRecordProgramManager
permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource)
  when { principal is User && resource is PartyRecord &&
         principal.roles.contains("programManager") &&
         context.assignedCustomers.contains(context.targetCustomer) };
```

- **Shape and conditions:** follow the delivered statements exactly — the `resource` slot is the
  variable and the type constraint sits in the `when` clause with the bare type name
  (`resource is PartyCollection` / `resource is PartyRecord`), because Verified Permissions
  matches the request's `entityType` string literally (the delivered deploy fixes). The only
  difference from the delivered PM permits is the role predicate (`programManager` instead of
  `customerProjectManager`). Both carry `principal is User` (a Client principal never evaluates
  `principal.roles`; no Client is granted — the named-Client pins are unchanged). No
  `context has` guard is needed for `assignedCustomers`/`targetCustomer`: the delivered policy
  helper always passes `assignedCustomers` (even empty) and passes `targetCustomer` on every
  `PartyRecord` decision; that is the same shape the delivered PM record permit uses.
- **Context condition and one union:** `policy.authorize` passes `assignedCustomers` from
  `directory.customer_scope`, which for any caller holding `programManager` is the union of the
  caller's own effective coverage (direct ∪ group) with the **effective** coverage of its
  supervised PMs (direct ∪ group, via `customers_for_users`/`resolve_scope`). The collection
  permit admits the role and the handler then row-filters on the same set; the per-item permit
  allows `PartyRecord` only when `context.assignedCustomers.contains(context.targetCustomer)` (the
  same reserved key and condition the delivered PM permit uses). `resolveReferenceByExternalId`
  uses that per-item decision; `resolvePartyContext` is authentication-only and row-filters with
  the same supervised union in `resolution._resolution_row_filter`. There is no second union and
  no handler-side role check.
- **Additive and fail closed:** the delivered `PartyReadCollection` / `PartyReadAssignedRecord`
  statements are byte-identical; no permit is narrowed, replaced or removed; `adminFullAccess`
  unchanged. A caller holding `programManager` plus `admin` rides the blanket; a caller holding
  both `customerProjectManager` and `programManager` resolves the same union in `customer_scope`
  (delivered ADR-0024 behaviour) and passes either permit; a user with neither role keeps the
  delivered implicit deny; a Client gets no permit; VP or directory unavailability stays 503
  (policy helper fail closed) and a deny writes `request.denied`. Only the `programManager` role
  membership rides the token as delivered (`cognito:groups`, ~60-minute lifetime); coverage and
  supervision remain decision-time DSQL reads (next-request effect unchanged).
- **No spec change:** the `party-account` spec delta is the oracle and the scenario stands
  unchanged; this closes the gap between the HLD's "`party-account` gets the program-manager
  union by this switch too" and the delivered Cedar set. ADR-0051's list of delivered permits
  kept unchanged (`readProjectData`, `manageProjectData`, `manageProjectAssignment`, the
  order-read permits) does not list `party-account`'s permits; the two new ones are additive
  using the ADR-0024 decision-time context pattern, so no ADR or architecture change is needed.
- **Task 5.4 pin change (tasks.md is delivery-planner-owned):** task 5.4 currently pins "the
  component keeps no Cedar policy of its own for group coverage". That pin is superseded for the
  program-manager read path: the delivery planner (or the factory when routing this LLD) updates
  task 5.4's wording and its `infra/test/party-account-stack.test.ts` assertion to "party-account
  keeps **no Cedar policy for group administration or group-coverage context keys**
  (`manageUserGroup`, `manageGroupMembership`, `readUserGroup`, `searchDirectoryUsers`,
  `readUserGroupAuthority`, `UserGroup`, `UserDirectory`, `administeredGroups`, `targetGroup`
  absent) and adds only the two additive `programManager` `readPartyData` permits
  (`partyReadCollectionProgramManager`, `partyReadAssignedRecordProgramManager`)". Task 8.3's
  `tests/security/test_party_account_security.py` addition is the deployed-Cedar-semantics update
  in Test design hooks; no other task text changes.
- **Build-stage verification:** against the deployed store (ADR-0050 pattern),
  `programManager`-only allow on the collection and on an in-coverage `PartyRecord`, deny on an
  out-of-coverage `PartyRecord`, deny for a user with no role, deny for a Client other than the
  named pins, outage 503.

**Least-privilege permissions per function (unchanged IAM):**

| Function / resource | Grants | Change |
|---|---|---|
| `Galaxy-dev-IdentityAccess` router Lambda | `verifiedpermissions:IsAuthorized` on the policy store ARN; `dsql:DbConnect` + `dsql:DbConnectAdmin` on the shared Foundation cluster ARN; `dynamodb:GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem` on `galaxy-idempotency`; the delivered scoped Cognito admin actions on the user pool | **none** — new tables are on the same cluster, idempotency records in the same table, decisions in the same policy store; env vars unchanged |
| `Galaxy-dev-Identity` migrations CR | `dsql:DbConnect` + `DbConnectAdmin` on the cluster | none (applies `0015–0021`) |
| `Galaxy-dev-Identity` seed CR | `dsql:DbConnect` + `DbConnectAdmin`; delivered Cognito/Secrets grants | none (adds the role-record DML) |
| `Galaxy-dev-PortalEvents` authorizer Lambda | DSQL connect on the shared cluster (as delivered) | none (code switch only) |
| `Galaxy-dev-PartyAccount` API/sync/consumer/migration Lambdas | DSQL connect on the shared cluster (as delivered) | **no IAM/env/audience change**; reads the new tables via the shared directory helper; Cedar adds the two additive `programManager` `readPartyData` policies on the same policy store (above) |
| CloudFront Studio distribution | new `additionalBehaviors['/tmf-api/identityAccessManagement/*']` → identity-access API origin | new path behavior on the existing Studio distribution; no new distribution, WAF rule or CSP entry (`connect-src 'self'`) |
| Secrets Manager | none | no new secret; no value in code, env, database, logs or step results |

**Secrets and data classification:** no secret is added or used (no outbound call). Internal
data: Cognito `sub`, email addresses (shown to platform admins and — active users only — to group
admins in the member picker per spec), group names, customer keys. Structured logs carry
correlation id, method/path, action/target and resource ids only — never tokens, claims, emails
or payloads. Audit entries carry actor (`sub`), action, target group id, outcome (`success`,
`denied` on Cedar deny, `failed` on policy/directory outage), timestamp and correlation id.

**Callback authentication:** none (no callbacks or waits). **Trust boundaries** as in the HLD
Security section (browser → CloudFront/API; handler-side JWT; Cedar before data; parameterized
SQL and same-transaction audit; authorizer fail closed; directory reads fail closed).

**Threat-model notes carried to the reviewer:** group-admin IDOR closed by Cedar before load
(403 with no existence oracle on reads/membership writes; admin 404); group admin cannot rename,
change admins/covered customers, roles or direct assignments; self-add by a group admin is the
accepted owner model (audited, admin can remove member/customer); user search for group admins
returns only active users' directory fields; LIKE wildcards escaped (no pattern injection);
pagination/filter parameters validated; unique constraints + per-group serialization close
concurrent last-admin/duplicate races; M2M tokens denied on user-only permits; idempotency keys
principal-scoped.

### Configuration

- **identity-access, seed, migrations, portal-events-authorizer, party-account:** no new
  environment variable, SSM parameter or feature flag; the delivered values are reused
  (`GALAXY_DSQL_HOST/REGION/USER`, `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER/JWKS_URL/
  AUDIENCE`, `IDEMPOTENCY_TABLE_NAME`, `GALAXY_IDEMPOTENCY_WAIT_SECONDS` default 30,
  `GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES` default 262144, `GALAXY_OCC_*` retry defaults,
  `POWERTOOLS_METRICS_NAMESPACE`).
- **Studio:** `VITE_IDENTITY_ACCESS_API_BASE_URL` (optional, default `''` / same-origin via
  CloudFront; runtime-config may set `/`). Public identifier only; no secret.
- **Test-only:** `GALAXY_POLICY_FORCE_FAIL=true` (existing, forces the fail-closed 503 path;
  never set by any stack or API); fakes inject `vp_client`, `provider` and `set_provider`.
- No new SSM parameter; no feature flag; no secret.

### Error model

| Status / `reason` | When | Change written / audit |
|---|---|---|
| `400 InvalidInput` | Malformed body, wrong types, `null` in a merge patch, blank/too-long name, empty `administrators` on create (`minItems: 1`), empty/whitespace/>100-char `search`, invalid `status`/paging/`fields`, unknown user (admin/member), unknown customer (covered customer), duplicate ids invalid shape | none — no audit row (delivered 400 pattern) |
| `400 MissingIdempotencyKey` | Command without `Idempotency-Key` (delivered guard) | none |
| `401 Unauthorized` | Missing/expired/malformed/tampered token (delivered `auth_config`) | none |
| `403 Forbidden` | Cedar deny: non-admin `manageUserGroup` (create/patch/delete); group admin on a non-administered or unknown group read / membership write; caller with neither authority on `GET /userGroup` or `GET /user?search=`; client token on user-only permits; unchanged delivered `manageIdentity` denials; direct customer-scoped read outside effective coverage (delivered permits) | none; `authorize()` writes `request.denied` (target `<Resource>` or `<Resource>:<id>`) |
| `404 NotFound` | Admin: unknown/malformed group id on GET/PATCH/DELETE `/userGroup/{id}`; unknown group or unknown/removed membership on `POST /userGroupMember` / `DELETE /userGroupMember/{id}`; removing a non-member (the membership row is the resource); unknown route (router) | none (rollback) |
| `409 Conflict` | Duplicate group name (case-insensitive); duplicate membership (new key); PATCH `administrators` leaving zero admins (last-admin invariant); unique-violation backstop (`map_exception` maps `23505` to `409 AlreadyProcessed`) | none (rollback) |
| `503 PolicyServiceUnavailable` | Verified Permissions timeout/error (one call, 3 s, no retry); directory read failure inside `authorize`/`resolve_scope`; DSQL unavailable; OCC retries exhausted (`OccExhaustedError`) | none (rollback); `request.unavailable` audit when the audit write succeeds (audit-write failure → contained 500, request stays denied, TM-05) |
| `503 CommandInProgress` | Concurrent duplicate on the same `Idempotency-Key` beyond the wait budget (delivered gateway) | none; key not consumed |
| `500 InternalServerError` | Contained unexpected failure (no internal detail; logged with correlation id) | none |

Downstream mapping (`galaxy_common.tmf.map_exception`): Pydantic `ValidationError` → 400;
`OccExhaustedError` → 503; psycopg `UniqueViolation`/SQLSTATE `23505` → 409 `AlreadyProcessed`;
`psycopg.OperationalError` → 503; throttled/timed-out boto3 `ClientError` → 503; anything else →
contained 500. FK violation `23503` is non-retryable and never expected (references validated in
the transaction; child rows deleted before the group row). Idempotent replay returns the stored
original status/body/headers with the current request's correlation id; a failed command does not
consume its key.

### Test design hooks

**Seed data available to tests** (deployed seed): users `galaxy-admin` (`admin`),
`galaxy-pm` (`customerProjectManager`, now with the `identity_role`/`identity_user_role`
record), `pm-1`, `pm-2`, `pm-3` (active, `customerProjectManager`, emails
`pm-N@example.internal`), `pm-noemail` (active, `email NULL` in the mirror), `ops-1`
(`orderOperations`); customers `customer-a`, `customer-b` in `identity_demo_customer`; demo
records for both; `galaxy-pm` → `customer-a` direct assignment. No group is seeded — each test
creates its groups through the API (or through the fake store for unit tests).

**Fakes and controls.**

- `services/identity-access/tests/identity_access_fakedb.py`: extend `FakeDSQL` for the four
  tables and the new queries (JOIN + `UNION ALL`, `ANY(%s)` on uuid/text lists, `LIKE … ESCAPE`,
  `lower()`, multi-column `ORDER BY`, `COUNT(*)` with the search WHERE), or stub the
  `directory.resolve_scope`/`administered_group_ids` seam; `identity_access_principals.py`
  policy fake accepts `administeredGroups`/`targetGroup` and returns ALLOW/deny/outage;
  OCC conflict injection (raise `sqlstate="40001"` once) for retry tests.
- `packages/py-common/tests`: directory fake executor records SQL/params (assert `UNION ALL`
  + dedupe, query counts, backward-compatible sets, `covers_customer` group case,
  `administered_group_ids`); policy tests with an injected `PolicyClient` (context keys
  present only with opt-in; reserved-key rejection for `administeredGroups`/`targetGroup`;
  directory fault → 503 + `request.unavailable` audit; one scope read via `directory_scope`).
- `tests/contract/identity_wsgi.py` + new `tests/contract/test_user_groups.py`: WSGI app over
  the fake DB/VP (Schemathesis + explicit cases: status codes, `Location`, 204 bodyless, paging
  headers, `fields=`, merge-patch semantics, `Idempotency-Key` required/replay, `Error`
  schema, 401/403/400/404/409/503, GET with `Idempotency-Key` not persisted).
  `tests/contract/test_identity_access_contract.py` updated for `/user?search=` (400 on empty,
  whitespace and >100 chars; status interaction).
- `tests/contract/party_account_wsgi.py`, `tests/contract/test_party_account_contract.py`,
  `tests/security/test_party_account_security.py`: coverage-basis cases (group membership
  grants customer/party-role/account reads and `resolvePartyContext`, removal revokes next
  request, PGM supervised union includes group coverage, direct read outside coverage 403).
  `party_account_wsgi.py` adds a `PGM_CALLER` (`kind="user"`, `roles=("programManager",)`) for
  the PGM caller cases.
- `tests/security/test_party_account_security.py` deployed-Cedar semantics for the two new
  permits (task 8.3): `DeployedCedarSemantics` gains the `programManager` branches (`readPartyData`
  on `PartyCollection` → ALLOW for a `User` with `programManager`; on `PartyRecord` → ALLOW iff
  `targetCustomer` is in `context.assignedCustomers`, else `IMPLICIT_DENY`; any Client other than
  the named pin stays denied); `_DEPLOYED_POLICY_TEXT` gains the two statements (mirroring the
  stack text) and `test_cedar_policy_text_matches_the_stack` adds the fragment
  `principal.roles.contains("programManager")`; `_build_cedar_engine` adds a `pgm-1` User entity
  with `roles: ["programManager"]`; the real-Cedar test adds PGM collection ALLOW, PGM
  `PartyRecord` ALLOW with `assignedCustomers` carrying the supervised/group-covered customer and
  matching `targetCustomer`, PGM `PartyRecord` DENY for a target outside `assignedCustomers`,
  non-PGM/non-admin User DENY, Client DENY (named pin unchanged); the existing PM allow/deny,
  admin, named-Client and interaction/sync cases stay green. The test-local
  `_ProgramManagerPolicyClient` stand-in in `services/party-account/tests/test_reads.py` mirrors
  the two deployed permits (PGM collection allow; per-item condition on `assignedCustomers`) — no
  service code change.
- `infra/test/party-account-stack.test.ts` (task 5.4 pin updated per Security and IAM): the
  policy-name assertion becomes nine names including `name/partyReadCollectionProgramManager` and
  `name/partyReadAssignedRecordProgramManager`; the resource inventory
  `AWS::VerifiedPermissions::Policy` 7 → **9**; new exact-statement assertions (both contain
  `readPartyData`, `principal is User`, `principal.roles.contains("programManager")`,
  `resource is PartyCollection` / `resource is PartyRecord`, and — on the record permit —
  `context.assignedCustomers.contains(context.targetCustomer)`; neither contains
  `principal is Client` or a group-coverage keyword); the seven delivered statements stay
  byte-identical; the "no Cedar policy of its own for group coverage" assertion becomes "no
  policy for group administration or group-coverage context keys (`manageUserGroup`,
  `manageGroupMembership`, `readUserGroup`, `searchDirectoryUsers`, `readUserGroupAuthority`,
  `UserGroup`, `UserDirectory`, `administeredGroups`, `targetGroup` absent)"; the shared-cluster
  DSQL/env/audience pins stay unchanged.
- `tests/security/test_user_groups.py`: non-admin denied on every admin op; group admin allowed
  only on own-group read and own-group membership; refused on rename/admins/customers/other
  groups; no existence oracle (unknown id 403 for group admin, 404 for admin); caller with
  neither authority 403 with no data; group-admin user search returns active users with email
  only (no roles/direct customers, `status=disabled` empty); M2M token 403 on every new route;
  policy outage → 503 no change (injected VP failure / `GALAXY_POLICY_FORCE_FAIL`); denied audit
  entry for a Cedar denial (actor, target, outcome denied, correlation id); audit reads remain
  admin-only.
- `tests/integration/test_user_groups.py`, `tests/integration/test_pm_assignment_local.py`,
  `tests/integration/test_pm_assignment_target_coverage.py`: local PostgreSQL restricted to the
  DSQL subset applies migrations 0015–0021 (async index DDL adapted); membership add grants
  group customers on the next request and removal revokes; group-customer change and multi-group
  union; group admin not a member gets no coverage; PGM supervised union includes group coverage;
  demo collection row filter; claim/assign target check accepts a group-covered PM; seeded
  `galaxy-pm` role record permits claim; seed idempotency; **sequential** against cloud — dev
  Lambda concurrency is limited to 10, so tests make at most ~5 concurrent live calls and reuse
  one session/token; all fan-out is against local fakes.
- `infra/lambda/portal-events-authorizer/tests/test_handler.py`: injected provider fake with
  group tables — group member allowed on `/projects/{projectId}`, supervised PGM of a group
  member allowed, removed member denied, admin unchanged, unknown/uncovered denied, directory
  error fails closed, `ttlOverride: 0`.
- `infra/lambda/seed/tests/test_seed.py`: fake store implements
  `get_or_create_role`/`get_or_create_user_role`; tests for create-once, idempotent re-run,
  `galaxy-pm` holds the role, admin does not; updated protocol fakes.
- `infra/test/*`: policy counts/statements (five new policies, schema 59 actions),
  identity-access routes 33 / Lambda permissions 33, web-hosting Studio paths, party-account
  shared-cluster DSQL assertion; `cdk-nag` clean with no new suppressions.
- Studio: Vitest + Testing Library + axe for `SearchablePicker` (filter, select/toggle, no-match,
  loading/error, keyboard/aria) and `UsersAndGroupsScreen` (probe loading/error/refused with no
  data request assertion; admin view create/rename/edit group and user roles/direct customers
  with pickers; delete with confirm; group-admin view only administered groups, no
  role/direct-customer values or controls, add/remove member; 409/403/503 rendering with reason
  and correlation id; 503 keeps the form and retries with the same key; reload re-probes).
  Playwright `tests/e2e/users-and-groups.spec.ts` (critical flows; refusal/no-data assertion via
  route interception; live smoke stays sequential).
- `scripts/smoke_user_groups.py` (post-deploy, sequential, few calls): admin probe 200; create
  group with admin + covered customer `customer-b`; add member; the member reads a
  `customer-b` demo record / party customer on the next request and `galaxy-pm` claims a
  covered project (if seeded state allows); group admin probe true; group admin member add 201
  and PATCH covered customer 403 with TMF `Error` + correlation id; delete group 204; assert
  fail-closed status mapping (503) is covered locally, not by forcing failure in dev.
- **Traceability:** tests named `test_<capability>__<requirement_slug>__<scenario_slug>`; every
  scenario in `specs/identity-access`, `specs/party-account`, `specs/studio` maps to at least
  one test in `factory/test-report.md`.

### Resolution map for the HLD "For detailed design" questions

| Q | Answered in |
|---|---|
| 1 OpenAPI 1.3.0 schemas, search rule, errors | Contracts |
| 2 DSQL DDL, migrations, indexes, DSQL-verified query shapes | Data model |
| 3 Shared resolution SQL (`UNION ALL`, `covers_customer`, `customers_for_users`, `customer_scope`, administered groups, `directory_scope`) | Shared resolution and policy helper; Data model |
| 4 Policy helper opt-in group authority, reserved keys, fail closed | Shared resolution and policy helper |
| 5 Cedar schema/statements, `isEmpty` predicate + fallback, policy-count tests, smoke | Security and IAM |
| 6 Handler sequencing, validation order, member id, PATCH semantics, serialization, audit, `record_denial` | Handlers and modules; Error model |
| 7 Seed protocol/schema values/idempotent SQL/tests | Handlers and modules (Seed) |
| 8 Routes, dispatch, IAM confirmation, stack tests, policy counts | Handlers and modules (Stack wiring); Security and IAM |
| 9 Call-site switches, fakes, untouched product code | Shared resolution and policy helper (Call-site switches); Integration |
| 10 Studio route/components/picker/gate/views/query keys/errors | UI |
| 11 Idempotency replay/after-failure behavior and tests | Handlers and modules (Idempotency interactions) |
| 12 Observability, NFR verification, smoke, test plan | Handlers and modules (wrapper/observability note); Test design hooks; Security and IAM (no PII logs) |
