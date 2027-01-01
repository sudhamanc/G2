# Changelog

One entry per change, newest first. Capability names follow the OpenSpec
spec folders (AGENTS.md §2.1).

## assign-projects-through-user-groups (2027-01-01)

### Added

- **project-management, ownership and queues:** a project is now owned by
  exactly one of no one, a user group (`owner_group_id`) or a person
  (`owner_user_id`); assigning to a group clears the person owner and puts the
  project in that group's queue (out of the shared unassigned queue),
  assigning to a person clears the group. `GET /groupQueue` lists a group's
  waiting projects as summary-only entries (no sites or tasks) to its
  members, its admins and platform admins and grants no project access;
  `GET /customerProject` gains the optional `ownerGroupId` filter.
- **project-management, assignment:** `POST /customerProject/{id}/assign` and
  `/transfer` accept `targetOwner` **or** `targetGroupId` (both/neither is
  `400 InvalidInput`). A platform admin assigns any project to any existing
  user group or any eligible person, including themselves when eligible; a
  group admin assigns projects waiting in their group's queue to members of
  that group only (non-member target `403`, ineligible member `400
  InvalidTarget`, outside their groups or a person-owned project `403`); a
  group-target rule is admin-only; a task on a group-owned project has no
  owner (task ownership is always a person). Claim authorization is chosen
  from the loaded row — a group-owned project requires membership of the
  owning group and the conditional update binds the caller's groups (ISS-1),
  and `!(context has targetUserGroups)` keeps a plain member's assign/transfer
  off the claim permit (m-5834).
- **project-management, eligible-target lists and names:** `GET
  /assignmentTarget` serves searchable eligible targets for a project or a
  task (`kind=person|group`, `search` trimmed 1–100 with `LIKE` metacharacters
  escaped, admin-only group list), offering only active project managers
  covering the project's customer (or a group admin's eligible group members;
  active users minus the current owner for a task) with display names and
  group names. Every owner-reporting read carries `ownerDisplayName` /
  `ownerGroupName` resolved at read time as recorded name → email → identifier
  (a group by its name; `pm-noemail` by its identifier). Refusals carry the
  failing condition in the TMF `Error` `reason` and `message` (generic
  `Access denied by policy` for non-administrators; the non-member claim
  message names the condition without the group's identity — ADV-1, ADV-7).
  Assignment rules may target a user group and fail safe with
  `targetGroupMissing`.
- **identity-access:** `User` gains read-only `displayName` and `userGroups`,
  group reads show members by `displayName`, and `GET /user?search=` includes
  display name and group names without disclosing roles or direct customer
  assignments. Deleting a user group that owns projects is refused `409
  GroupOwnsProjects` naming the owned projects (bounded message); the guard
  reads the project-management API with the caller's forwarded token,
  validates the SSM base URL against the `https://…execute-api.us-east-2…`
  host pattern before sending any token (ADV-3), and fails closed `503` with
  nothing deleted. The identity-access Lambda adds exactly one exact-ARN
  `ssm:GetParameter` grant and `GALAXY_PM_API_ENDPOINT_PARAMETER`.
- **data:** project-management migrations **0160–0169** (owner-group column,
  one-owner two-column `CHECK` NOT VALID + `ALTER TABLE ASYNC … VALIDATE`,
  group-queue and `unassigned_v2` partial indexes, `DROP INDEX` of the
  superseded unassigned index, assignment-history group columns and nullable
  `owner_user_id`, rule `target_group_id` and nullable `target_user_id` with
  the exactly-one `CHECK`) and identity-access **0022**
  (`identity_user.display_name`), with byte-identical copies in the
  `infra/lambda/*-migrations` bundles. Additive only; recorded DSQL fallbacks
  for a refused two-column `CHECK` or `DROP INDEX`.
- **Cedar:** five additive project-management policies in the existing policy
  store — `ProjectManagementGroupQueueAssign`,
  `ProjectManagementGroupQueueClaim`, `ProjectManagementGroupQueueReadGroup`,
  `ProjectManagementGroupQueueReadCollection`,
  `ProjectManagementReadAssignmentTarget` (count **15 → 20**); two in-place
  `has`-guards on delivered statements (`context has targetOwner` on
  `ProjectManagementManageAssignmentRecord`, `context has targetUserId` on
  `ProjectManagementAssignmentRuleScope`); the identity reference schema adds
  `GroupQueue`, `GroupTarget`, `AssignmentTarget` and the
  `readAssignmentTarget` action. `GroupTarget` has no permit beyond the admin
  blanket; `internalReadOnly` remains excluded from mutations and the group
  queue. `.isEmpty()` was accepted on the deployed engine by `add-user-groups`;
  this change records the deploy-stage re-check and the `containsAny`
  fallback.
- **project-portal:** a **Group queues** view (`/group-queue`) with claim for
  members and assign for group admins per role; searchable eligible-target
  pickers replace the user-id box in assign, transfer, group assign and task
  transfer (options show display name and group names; platform admin gets a
  user-group tab; no field accepts a typed identifier); owners render by name
  across project detail, queues, oversight, my follow-ups, overdue and task
  lists; refusals render the message, reason and correlation id. The hosted
  Portal's runtime config carries the live-channel address
  (`VITE_APPSYNC_EVENTS_URL`, a public identifier) and its CSP `connect-src`
  adds exactly that `wss://` host (ADV-4); the not-configured banner is gone
  and the claimant's/covered viewer's views update live, while a third-party
  queue row keeps the delivered ≤ 30 s fallback. A deployment without the
  address keeps the banner; no publishing key or secret enters the config or
  bundle.
- **hosting, Studio event hub path:** `WebHostingStack` gains
  `eventHubApiEndpoint` and optional `portalLiveChannelUrl`; the Studio
  distribution forwards `/tmf-api/event/*` to the event hub same-origin
  (uncached, `Authorization` forwarded, event hub auth and `Error` responses
  unchanged; no CORS, no Portal forwarding) and the Studio runtime config
  carries `VITE_EVENT_HUB_API_BASE_URL: '/'` for the dead-letter screen of
  `wire-walking-skeleton-demo`. `infra/bin/galaxy.ts` gains its two additive
  prop lines in the coordinator's turn. **`apps/studio` is not changed.**
- **contracts and clients:** `contracts/openapi/project-management.yaml`
  **1.6.0**, `contracts/openapi/identity-access.yaml` **1.4.0** and
  `contracts/asyncapi/project-management.yaml` **1.4.0** (additive fields,
  the two new reads, the `targetGroupId` command field, the rule
  `targetGroupId`, `displayName`/`userGroups`, the deletion `409`, the
  assignment event's group fields); `packages/api-clients` regenerated.
- **scripts:** `scripts/seed_pm_assignment_and_checklists.py` gets the
  group-assignment fixtures ("Connectivity PMs", "Field Services", the four
  demo projects, overdue task, `pm-3`/`pm-noemail`/`ops-1`/`u-9`) with
  `--self-check`; new `scripts/smoke_assign_through_groups.py` (nine live
  legs, `--self-check`, temporary group always deleted, no order submitted).

### Notes

- ADR-0053 records group ownership, the group queue, group-admin authority,
  display names, the rule target and the deletion guard. No new event type,
  channel, queue, DLQ, secret, table, Lambda, agent, MCP tool, connector or
  simulator; idle cost stays ≈ $0.
- **Dev status: not yet deployed.** The release gate
  ([`docs/runbooks/deploy-dev.md`](docs/runbooks/deploy-dev.md) › §3v), the
  task 10.1 `infra/bin/galaxy.ts` turn, the live seed and the live smoke are
  pending the deploy stage; the dev smoke status is **pending** until
  `factory/deploy-report.md` records it. Offline at the docs stage on
  2027-01-01: seed `--self-check` 45 PASS, smoke `--self-check` 23 PASS,
  migration bundle parity 17 + 13 passed, `identity-access` 433 passed,
  `project-management` 1418 passed, `py-common` 738 passed, OpenAPI lint valid
  and `openspec validate --strict` valid.

## Factory traces reach Langfuse again (2026-12-31)

### Fixed

- **factory tracing:** traces were lost without an error whenever another
  tracing connection was registered first in the same OpenCode server. The
  plugin now uses its own, sends after every subagent, and reports "off" on the
  dashboard when Langfuse refuses the traces.
- **release:** stops at the start when the installed packages differ from
  `package-lock.json`. A newer AWS CDK, installed by a test tool, had stopped a
  release near its end.
- **secret scan:** text that masking already redacted is no longer reported
  again, a real value beside it still fails, and the scan waits when Langfuse
  limits its requests.

## Faster builds, releases and reads (2026-12-31)

### Changed

- **build:** TypeScript typechecks reuse an incremental build cache in
  `node_modules/.cache/galaxy-ts` (repeat typechecks are faster in both apps,
  the shared packages and infra). Both SPAs emit stable vendor and Radix
  chunks, so app-only releases keep the third-party code cached in the browser.
- **releases:** the plan fetches live stack metadata in one `describe-stacks`
  call and the templates with 12 parallel `get-template` calls (parsing either
  the JSON string or object CloudFormation returns). Changed stacks deploy in
  dependency waves (up to 4 at once; override with `GALAXY_DEPLOY_CONCURRENCY`),
  and stack completion is polled every 1–8 seconds instead of `aws
  cloudformation wait`'s 30-second cadence. The post-deploy smoke test runs
  agreement and web-hosting checks concurrently.
- **project-management:** the milestone collection loads the page's orders and
  items in two batched queries in the same transaction, the document
  requirement status reads its independent inputs in one transaction, and the
  delivered-specification read-forward issues up to 4 order reads concurrently
  with one shared M2M token refresh.
## add-user-groups (2026-12-31)

### Added

- **identity-access:** user groups and group-admin membership administration
  under `/tmf-api/identityAccessManagement/v1`: `userGroup` (`GET`/`POST`
  collection, `GET`/`PATCH`/`DELETE` item, PATCH is
  `application/merge-patch+json`), `userGroupMember` (`POST {group, user}` →
  201 + `Location`; `DELETE /{id}` → 204), the read-only authority probe
  `userGroupAuthority` (`GET /userGroupAuthority` → `{platformAdmin,
  groupAdmin}` booleans only, no group or user data) and the extended
  `GET /user?search=` (trimmed, case-insensitive substring of the email only,
  ≤ 100 characters, active users only for group admins, `User` fields only).
  Commands require `Idempotency-Key` (24 h principal-scoped replay); every
  change and its audit entry commit in one DSQL transaction with the actions
  `userGroup.create`, `userGroup.rename`, `userGroup.admins.update`,
  `userGroup.members.update`, `userGroup.customers.update`,
  `userGroup.delete`, `userGroup.member.add`, `userGroup.member.remove`
  (all targeting the group id); Cedar denials write `request.denied` and
  outages `request.unavailable`; audit reads stay admin-only. Contract
  `contracts/openapi/identity-access.yaml` 1.2.0 → **1.3.0**.
- **identity-access, data:** four DSQL tables (`identity_user_group`,
  `identity_user_group_admin`, `identity_user_group_member`,
  `identity_user_group_customer`) and migrations **0015–0021** (the four
  tables plus three `CREATE INDEX ASYNC` indexes), copied byte-identically
  into `infra/lambda/migrations`.
- **py-common, coverage:** one decision-time effective-customer-coverage
  resolution in `galaxy_common.directory` — direct assignments ∪
  group-covered customers, and for a `programManager` the supervised union
  over that coverage — with `covers_customer` and `customers_for_users` on
  the same rule. `galaxy_common.policy.authorize` gains the opt-in group
  authority: `administeredGroups` and `targetGroup` join the reserved context
  keys, resolved only by the identity-access group call sites; other callers
  keep an identical context and zero extra queries. The three local
  direct-assignment filters switch to the shared resolution:
  `party-account` (`reads.py`, `resolution.py`), `identity-access`
  (`demo.py`) and `portal-events-authorizer` (live `/projects/{projectId}`
  subscriptions, `ttlOverride: 0`). `project-management`,
  `product-ordering`, `service-ordering`, `notifications`,
  `integration-hub`, `service-catalog` and the Project Portal keep their
  product code and inherit coverage. Changes take effect on the next
  request: no cache, no projection, no redeploy.
- **Cedar:** five additive actions, five entity types and five policies in
  `infra/lib/identity-stack.ts` for group administration, own-group read,
  membership, directory search and the authority probe (policies 18 → **23**,
  `action ==` statements 12 → 17, role-keyed 15 unchanged, schema actions
  54 → 59; policy validation stays `OFF`; `manageUserGroup` has no explicit
  permit — admin via the unchanged `adminFullAccess`; every new permit is
  `principal is User`, so M2M client tokens get 403 on every new route and
  the probe). Two additive `programManager` `readPartyData` permits in
  `infra/lib/party-account-stack.ts` (`partyReadCollectionProgramManager`,
  `partyReadAssignedRecordProgramManager`; policies 7 → **9**; the delivered
  seven statements stay byte-identical; no new action, resource type, schema
  entry, IAM grant, environment variable or AWS resource).
- **identity-access, seed:** the deployed seed get-or-creates the
  `customerProjectManager` role row (`is_system = true`) and `galaxy-pm`'s
  `identity_user_role` row idempotently (the `galaxy-pm` seed role record),
  so `galaxy-pm` is an active project manager and a valid claim/assign
  target; a re-run adds nothing and `galaxy-admin` does not get the role.
- **studio, ui-kit:** the separate **Users and groups** screen at
  `/admin/users-and-groups` with a nav entry visible to every signed-in user,
  a server-side booleans-only authority probe as its first request, an admin
  view (every group and user; create/rename/delete groups; admins, members,
  covered customers; assign and remove roles and direct customers) and a
  group-admin view (administered groups only, member add/remove, no user
  roles or direct customers), the `GroupEditorDialog`, `UserEditorDialog`
  and `GroupMembersDialog`, and the reusable `SearchablePicker` in
  `packages/ui-kit` (the text input is search-only; a selection is always an
  option id). Refusals render the TMF reason and correlation id (400/409
  inline, 403 access refused, 503 error state with retry on the same
  `Idempotency-Key`). The CloudFront Studio distribution forwards
  `/tmf-api/identityAccessManagement/*` same-origin and the Studio runtime
  config carries `VITE_IDENTITY_ACCESS_API_BASE_URL` (`/` in dev).
- **contracts and clients:** `contracts/openapi/party-account.yaml`
  1.0.0 → **1.0.1** documents the coverage basis only (no path, parameter,
  schema or error change); `packages/api-clients` regenerated from both
  updated contracts.

### Changed

- **identity-access, party-account:** the delivered customer-scoped reads
  (`party-account` customer, party-role and account collections and items,
  `resolvePartyContext`; `identity-access` `demoCustomerRecord`) and the
  project claim/assign target check now use the shared coverage: a member
  covers the customers of every group they belong to, being a group admin
  alone gives no coverage, a group admin who is not a member covers nothing,
  and removal revokes on the next request. Callers with no group membership
  and no `programManager` role keep identical results.

### Notes

- Commands are sync-only per ADR-0052 (deliberate §8.2 exception); group
  administration and program-manager supervision are two orthogonal
  decision-time authorities per ADR-0051. No events, queues, DLQ, workflows,
  simulators, connectors, mappings, agents, MCP tools, secrets, SSM
  parameters, feature flags or new AWS resources; idle cost stays near zero.
- **Dev status:** not yet deployed. The dev release
  (`node scripts/release.mjs apply --target=dev`, order Identity →
  IdentityAccess → WebHosting) and the live smoke
  (`scripts/smoke_user_groups.py`) are pending the deploy stage gate. Local
  suites, contract lint and the smoke `--self-check` (47 checks) pass on
  2026-12-31.

## Factory upgrade to `9b48189` (2026-12-30)

### Changed

- **Coordinator:** a new `coordinator` agent is the OpenCode default. It answers questions, plans features and starts them after approval. `factory` now directs one feature only.
- **One factory model:** features run on `model` in `.factory/config.json`, set to DeepSeek V4.1 Flash at high effort. The model picked in OpenCode is the coordinator's.
- **Fewer stalls:** unattended agents are refused folders outside their checkout instead of waiting for an answer.
## Faster project reads and builds (2026-12-30)

### Changed

- **project-management, py-common:** a collection read looks up the caller's customers once instead of twice or more, in one transaction. A failed lookup is still an audited 503.
- **Releases:** unchanged Lambda packages are reused, so a repeat synth takes about 2 seconds instead of 10. The next release updates every Python Lambda once, because package names now come from their inputs.
- **Scripts:** outputs refresh with one AWS call, both web apps build at the same time, and the slowest test suites start first.

## scope-order-reads-to-assigned-customers (2026-12-30)

### Changed

- **product-ordering, service-ordering:** every order read is now a fail-closed
  Verified Permissions decision. A caller holding `customerProjectManager` or
  `programManager` and none of `admin`, `orderOperations`, `integrationEngineer`
  or `internalReadOnly` reads only orders of assigned customers — collections,
  single orders, item relationships, cancellations and decomposition status —
  with totals and the `state` filter counting only visible orders; out-of-scope
  and no-customer reads return 403 with no data. Assignments take effect on the
  next request. Audit history (`GET /auditRecord`) and every write path are
  unchanged.
- **identity-access:** two Cedar actions (`readProductOrderData`,
  `readServiceOrderData`), three resource types (`ProductOrderCollection`,
  `ServiceOrderCollection`, `ServiceOrderDecomposition`) and five additive
  permits (`orderReadUnrestricted`, `orderReadScopedCollections`,
  `orderReadScopedProductOrderRecord`, `orderReadScopedServiceOrderRecord`,
  `orderReadClient`) in `infra/lib/identity-stack.ts`. See ADR-0050.
- **data:** the `product_order_customer` projection (owned by product-ordering,
  read-only joined by service-ordering), maintained in the accept and
  `PATCH relatedParty` transactions; migrations 0037–0040 (table, async
  `customer_key` index, own-reference and 4-hop inherited-revision backfills).
  See ADR-0049.
- **contracts:** `contracts/openapi/product-ordering.yaml` 1.5.0 and
  `contracts/openapi/service-ordering.yaml` 1.1.0 add 403 and 503 TMF `Error`
  responses to the eight read operations (`GET /productOrder`,
  `/productOrder/{id}`, `/productOrder/{id}/productOrderItemRelationship`,
  `/cancelProductOrder/{id}`; `GET /serviceOrder`, `/serviceOrder/{id}`,
  `/cancelServiceOrder/{id}`, `/decomposition/{productOrderId}`).
  `packages/api-clients` regenerated. No AsyncAPI change; no UI or write-path
  change.

Released to dev and checked live on 2026-12-30 (37 of 37 smoke checks).

## Project Portal commands (2026-12-29)

### Fixed

- **project-portal:** claiming, assigning, transferring and every other change failed
  with 400, because the app dropped the `Idempotency-Key` header. Refusals now say why.

## add-pm-assignment-and-checklists (2026-12-29)

### Added

- **project-management:** an unassigned queue for new projects, with claim, assign,
  transfer and rule-based assignment; handoff and closure checklists that block
  readiness and closure while mandatory items are open; customer acceptance records;
  task recall, bypass and transfer; "my follow-ups" and overdue-task reads.
- **identity-access:** the Program Manager role, which sees the projects of the
  project managers it supervises.
- **project-portal:** screens for the queue, checklists and follow-ups.

Released to dev, where all ten live checks passed. See ADR-0024.

## Roadmap and release records (2026-12-29)

### Changed

- **add-capability-registry** is archived. Its last check, routing a real order by
  capability, moved to `wire-walking-skeleton-demo`.
- **add-vertical-slice-ui** is archived. Both apps are live in dev and passed the
  sign-in check.
- **Roadmap:** three changes are planned. `scope-order-reads-to-assigned-customers`
  stops project managers reading other customers' orders through the API.
  `add-customer-order-search` and `show-order-items` follow it.

## add-web-hosting (2026-12-28)

### Added

- **studio, project-portal:** both apps have a public address in dev, with sign-in.
  Studio is at https://d3ilccxboutahx.cloudfront.net and the Project Portal at
  https://d1c89ifg7dyng9.cloudfront.net. Each address also serves the API paths its
  app calls, behind one web firewall (about 8 USD a month). See ADR-0048.

### Fixed

- **project-management:** presigned document upload URLs now use the virtual-hosted
  documents bucket host
  (`https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/…`),
  the exact host the portal's content security policy allows. Path-style URLs were
  blocked by the browser before the upload was sent (TM-1); the S3 client pins
  virtual-hosted addressing and a unit regression test asserts the presigned PUT
  host.

Released to dev with the pre-approved release command
(`node scripts/release.mjs apply --target=dev`) on 2026-12-29: the hosting smoke
checks passed and the project owner signed in on both apps as `galaxy-admin`. The
upload fix was released on 2026-12-30, and a document upload from the hosted Portal
passed. Code and security reviews are both PASS.

## Reconciliation of the parallel features (2026-12-28)

### Changed

- **Dashboard:** the redesigned Factory dashboard, with Home, Features, Agents,
  Threads and Costs views, and stale items folded away. Start it with
  `node scripts/factory-dashboard.mjs`. Factory now estimates cost at OpenRouter
  prices. The script fills in what it needs for Galaxy: the model of sub-agent
  sessions, the local `cmaclab` provider and missing cache prices.
- **Factory:** pinned to the shared Factory revision `3233c44` and regenerated.
  Every finished feature branch is merged to `main`.
- **ADR numbers:** parallel branches had taken the same numbers. The capability
  registry's 0034–0036 became 0036–0038, the four-date model's 0034–0038 became
  0039–0043, the project hierarchy's 0034–0036 became 0044–0046, and the
  vertical-slice UI's 0034 became 0047. The archetype registry keeps 0034–0035.
  Factory records and board messages written before the merge keep the old
  numbers.
- **Migration numbers:** the four-date model's orchestration migrations
  0025–0035 became 0034–0044. The project hierarchy's product-ordering
  migrations 0026–0034 became 0028–0036, and its project-management migrations
  0123–0137 became 0145–0159. None of the renumbered files had run anywhere.
- **Studio routes:** the orders list stays at `/operations/orders`. The
  umbrella-order cockpit moved to `/operations/umbrella-orders` with its own
  navigation link.

### Fixed

- **Release script:** a stack that is already up to date no longer stops the
  release, so a release that failed part-way can be run again.
- **project-management:** `GET /auditRecord` answered 500 in dev, because a
  database UUID went into the JSON response unconverted.
- **Smoke scripts:** the dev smokes and integration tests declare the archetype
  that every product specification now needs. The local smoke-script tests no
  longer run live checks against dev.
- **Factory tracing:** runs in worktrees reach Langfuse again. The plugin's packages
  were only installed in the main checkout, so it had switched itself off in every
  worktree since 24 December. The dashboard now warns when tracing is off.
- **CPQ simulator:** the revision scenario names an installed-base entry. Order
  intake has refused change items without one since installed-base validation.
- **notifications:** deadline-sweep notifications carry a correlation id. The
  event hub rejected them without one, and recovery retried the same rows every
  minute. Migration 0019 repairs the rows already stuck.
- **orchestration:** migration 0025 no longer puts a `CHECK` inside
  `ADD COLUMN`, which Aurora DSQL rejects. Migrations 0045–0048 add and
  validate the two checks. A repository test now covers every component's
  migrations.
- **orchestration:** completing a manual task now records the item's actual
  date, clears its jeopardy and publishes the same events as an automated
  completion. Neither the capability registry nor the four-date model covered
  that combination on its own.
- **project-management:** an umbrella order's milestone forecast follows its
  child orders. Before the merge it was computed from the umbrella's own items,
  which are never fulfilled.

## add-vertical-slice-ui (2026-12-28)

Built, tested and reviewed. The apps are not hosted yet, see
[order walking skeleton](docs/roadmap/order-walking-skeleton.md) row 8b.

### Added

- **studio:** order operations for `orderOperations` and `admin`: an orders list
  with open-by-identifier, an order detail with the live plan graph (states,
  dependencies, PONR, jeopardy) and a fallout queue with confirmed retry, skip
  and compensate.
- **project-portal:** a project status view with sites, the services at each
  site and milestones with jeopardy reasons.
- Both read event-fed projections only and update in place from AppSync Events.
  Without a live connection they show a stale banner and poll every 30 seconds
  (ADR-0047).

## add-project-hierarchy-model (2026-12-28)

### Added

- **product-ordering:** an agreement-path order without a parent or project
  reference is an **umbrella order**. It is not fulfilled itself, and its state
  rolls up from its child orders in the same transaction (ADR-0044). A child
  order must carry its parent, agreement and project references, all validated at
  intake (ADR-0045).
- **project-management:** **rollout groups** (sub-projects with an optional own
  project manager) and **releases** (batches of sites released atomically), a
  release state on every site and the derived change path (ADR-0046).
  Transactional-path orders release their sites automatically. Five new events.
- **studio / project-portal:** the umbrella-order cockpit, and the project's
  hierarchy panel with release state per site.

## add-four-date-model (2026-12-28)

### Added

- **orchestration:** requested, committed, forecast and actual dates on every
  plan item. The SLA basis is the committed date, or acceptance plus the
  product's lead time until one is set (platform default 14 days, configurable
  without a deploy, ADR-0039). A late completion recomputes every downstream
  forecast. Derived **At-Risk** and **Overdue** raise and clear jeopardy
  (ADR-0040, ADR-0043).
- **product-ordering:** `expectedCompletionDate` (the FOC) can be set by order
  operations through its own Cedar action (ADR-0041) and publishes
  `ProductOrderAttributeValueChangeEvent`.
- **project-management:** the four dates, SLA basis and derived status on site
  services and milestones, an audited project-manager forecast override, and
  `SiteStateChangeEvent`.

## add-capability-registry (2026-12-28)

### Added

- **integration-hub:** a capability vocabulary, adapters that bind a capability
  to a registered system's operation, and effective-dated routing rules over
  vendor, product, region and customer. Resolution is deterministic and falls
  back to a manual adapter (ADR-0037).
- **fulfillment-patterns:** a `callSystem` step can name a capability instead of
  a fixed system operation (ADR-0036).
- **orchestration:** routing is resolved when a plan item is created and pinned
  for its lifetime. A manual resolution becomes a `manualTask`, and completing
  it continues the workflow (ADR-0038).

## add-archetype-registry (2026-12-28)

### Added

- **service-catalog:** six seeded fulfillment archetypes and eight modifiers.
  Each archetype maps modifier combinations to published pattern variants and
  sets the soft-PONR milestone (ADR-0034).
- **product-catalog:** a product specification version must declare one active
  archetype and a value for each modifier that applies, checked against the
  registry (ADR-0035).

## refactor-shared-outbox-sweeper (2026-12-28)

### Changed

- **py-common:** one shared outbox publish tail replaces ten component copies,
  and one helper composes SQL from validated identifiers. A repository check
  rejects SQL built with f-strings or concatenation.
- **orchestration** now emits the publish-failure metric like the other
  components. No API, event or schema change.

## add-factory-command-center (2026-12-28)

### Added

- One connected factory dashboard at http://localhost:4711: Overview, Kanban,
  Project Plan, Threads, Agents and Insights, with audited pause, resume and
  retry. See the [runbook](docs/runbooks/factory-command-center.md).

## Shared Factory migration and upgrade (2026-12-25)

### Changed

- `migrate-shared-factory` replaced the in-repo factory with the pinned shared
  Factory. `upgrade-shared-factory` added the independent, read-only spec
  validator and project-local review lessons.

## allow-retired-versions-for-lifecycle-orders (2026-12-23)

### Changed

- **product-ordering:** `modify` and `delete` items may reference a `retired`
  product specification version. `add` and `noChange` items still may not.

## identity-access-migration-fix (2026-12-23)

### Fixed

- **identity-access:** a migration defect found while deploying to dev. The
  record is in the
  [archived change](openspec/changes/archive/2026-12-23-identity-access-migration-fix/).

## add-project-documents-and-notes (2026-12-21)

### Added

- **project-management** (modified capability — strictly additive): the
  **Document** resource (TMF667-shaped: typed against a controlled vocabulary
  — `sow`/`bom`/`msa`/`handoffForm`/`permit` + configured custom types —
  versioned per normalized name + type + scope with OCC header bumps and
  immutable version rows, scoped to a project / site / order, two-step
  presigned S3 upload per ADR-0023: intent (Cedar + policy before any URL) →
  browser PUT → confirm with stored-type-wins HEAD re-check, server-generated
  keys, 15-min presigned downloads); **upload-policy configuration** — one
  SSM JSON parameter (`/galaxy/dev/project-management/document-policy`,
  seeded once by the RC-PD-1 custom resource so operator edits survive
  redeploys; 30 s TTL, last-known-good, fail-closed `PolicyUnavailable`);
  **required-document configuration** (admin-only `documentRequirement`
  rows keyed to product specifications) and the **computed checklist status**
  (`GET /documentRequirementStatus` — read-forward to product-ordering,
  fail-closed `UpstreamUnavailable`, never stored); the generic **Note**
  resource (immutable, author = verified JWT sub, author-or-admin delete);
  four events (`DocumentCreateEvent`, `DocumentVersionCreateEvent`,
  `NoteCreateEvent`, `NoteDeleteEvent`); new 400/503 reasons (`FileTooLarge`,
  `UnsupportedMimeType`, `UnknownDocumentType`, `ScopeTargetNotInProject`,
  `UploadNotFound`, `SecretPatternContent`, `UpstreamUnavailable`,
  `PolicyUnavailable`). New tables `project_document`,
  `project_document_version`, `project_document_requirement`, `project_note`
  (migrations 0060–0073); staging-prefix 1-day lifecycle rule; additive
  documents-bucket grants.
- **project-portal** (modified capability — strictly additive): the documents
  area (`/projects/:id/documents` — typed list with filters, the three-leg
  upload dialog with per-leg error surfaces, version-history drawer +
  per-version download), required-document **gap indicators** (project banner
  + target-generic site badge, `data-state` never color alone) and **notes
  panels** (project-level composer/list/delete; AppSync live bridge for the
  four new events).
- **Docs:** component README extended (the 17 new operations, the upload
  protocol, the SSM policy parameter, the error model); runbook
  `docs/runbooks/deploy-dev.md` §3o (the additive extension + the
  "Editing the document upload policy" no-deploy procedure with the TM-3
  tightening caveat) and §5 (rollback + teardown additions); demo script
  `docs/demo/add-project-documents-and-notes.md`.

## add-catalog-effective-dates-and-promotion (2026-12-20)

### Added

- **product-catalog** (modified capability — strictly additive): **effective
  dates** on product specification versions (`validFrom`/`validTo`, patchable
  only while `draft`/`test`, the `test → active` gate `409 NotYetEffective`
  naming the date); the **expiry sweep** (scheduled Lambda retiring expired
  `active` versions — conditional update, exactly one retirement + one
  `ProductSpecificationStateChangeEvent`, audit row `expiryRetired`);
  **environments** (`dev`/`test`/`prod`, immutable, filterable; dev-only
  direct authoring via the `has`-guarded fail-closed Cedar forbid,
  `test`/`prod` promotion-only); the **`promotionRequest`** family
  (`pendingApproval → promoted | rejected | cancelled | rolledBack`,
  one-pending-per-family, admin-only approval with `SelfApprovalDisallowed`
  separation, atomic apply, most-recent-only rollback with a recorded
  rollback point); the read-only **`auditRecord`** collection (405 on every
  write method); `PromotionStateChangeEvent`; new 409 reasons
  (`NotYetEffective`, `SourceExpired`, `SelfApprovalDisallowed`,
  `PendingPromotionExists`, `NotPendingApproval`, `NotMostRecentPromotion`,
  `AlreadyRolledBack`). New tables `product_promotion_request`,
  `product_promotion_family_guard`, `product_catalog_audit_record`
  (migrations 0011–0029); sweep schedule via stack context
  `expirySweepIntervalMinutes` (default 15).
- **service-catalog** (modified capability — strictly additive): the same
  six behaviors for service specification versions **and** decomposition
  rules — effective dates on specs only (rules inherit effective behavior
  through promotion), environments on specs and rules, the promotion family
  with the `sourceType` discriminator (`specification` |
  `decompositionRule`; rule apply copies rule + ordered targets and upserts
  the rule head), the environment-aware rule resolution (highest-environment
  active rule) and the sweep **reference-guard** (an expired spec targeted by
  an active rule in the same environment is not retired). New tables
  `service_catalog_promotion_request`, `service_catalog_promotion_family_guard`,
  `service_catalog_audit_record` and the rule-head key widening
  (migrations 0025–0054).
- **Docs:** runbook `docs/runbooks/catalog-promotion-and-expiry.md`
  (promotion lifecycle, expiry sweep and interval tuning, 403/409/503
  troubleshooting, event recovery); demo script
  `docs/demo/add-catalog-effective-dates-and-promotion.md`.

## add-installed-base-read-and-adopt (2026-12-19)

### Added

- **inventory-sync** (modified capability): the **installed-base read
  surface** — TMF630-style Galaxy-extension reads over the **assigned**
  source of truth (`GET /installedBase/{product|service|resource}Inventory`
  + by-id; filters `customerId`/`siteId`/`specificationId`/`state`, paging +
  totals, `sourceSystem`/`readAt` stamps; 400 unassigned / 503
  `SourceSystemUnavailable` naming the source; **never projection-served**;
  fail-closed Cedar `readInstalledBase`, the product-ordering M2M client
  pinned) and the **bulk adopt-existing surface** — the `adoptionBatch` /
  `adoptionEntry` family (TMF630-style batch with state
  `accepted → inProgress → completed | partial | failed` / `cancelled` before
  dispatch, per-entry results `pending → dispatched → adopted | failed` +
  terminal `rejected`, dual sync+async entry over one idempotent handler,
  per-entry key `<batchId>#e<index>`, cancel-before-dispatch vs PONR,
  operator retry with the same key, fallout items, guarded rollup recomputed
  from fresh entry states, `InventoryAdoptionStateChangeEvent` + per-type
  state events with the batch reference). Adoption creates **inventory only**
  — no product order, service order, orchestration plan or fulfillment
  instruction; it runs as plain Lambdas + the extended reconciliation sweeper
  (ADR-0012 extension — no durable execution, a batch may sit open for months).
  New tables `adoption_batch`/`adoption_entry` (migrations 0014–0033);
  additive fallout/projection columns; new `galaxy-dev-inventory-adoption-intake`
  queue + DLQ + consumer; four fail-closed Cedar actions
  (`readInstalledBase`, `submitAdoptionBatch`, `manageAdoptionBatch`,
  `viewAdoptionBatch` — the latter excluding `customerProjectManager` and
  system clients, SR-TM-1).
- **product-ordering** (modified capability — strictly additive): **lifecycle
  intake validation** — TMF622 items with `action: modify | delete` must carry
  an `installedBaseReference` (declared Galaxy extension, contract 1.3.0) and
  the referenced entry must exist and be `active`, read live from the assigned
  source of truth through inventory-sync at intake (routing → catalog →
  lifecycle → agreement → transaction; `add`/`noChange`-only orders skip the
  hop). Whole-order 400 `InstalledBaseValidationFailed` naming item + entry +
  state; clean 503 `InstalledBaseUnavailable` with the key not consumed (a
  same-key retry after recovery creates exactly one order); both entries over
  the one idempotent handler. The validated reference is recorded on the order
  item in the same transaction and rides `ProductOrderCreateEvent`. The
  "new orders, never edits" rule (OM-INV-04) is enforced by the delivered
  final-state guards — no new mechanism.
- **integration-hub** (modified capability — additive, ADR-0025): **invoke
  query-parameter substitution** — a registry operation may declare
  `queryParams: {<name>: <payloadField>}`; at invoke (pipeline step 4c) the
  hub appends each parameter whose payload field is present and non-empty
  (the integer `0` counts as present — `offset=0` appended, SR-TM-2),
  URL-encodes values, and the SSRF guard validates the fully-built URL.
  Save-time validation mirrors `pathParams` (name charset
  `^[A-Za-z0-9._-]{1,64}$`, queue transport excluded); operations without
  `queryParams` are unchanged; no new invoke error code. Makes filtered,
  paginated collection reads expressible — the installed-base reads ride it.
- **simulators** (modified capability — additive): the **inventory simulator
  read surface** — `GET` on the three TMF637/638/639 collections (filters
  `customerId`/`siteId`/`specificationId`/`state`, paging + totals,
  side-effect-free and idempotent, `X-Api-Key` auth), admin-protected seeding
  (`POST /_sim/inventory/seed` — 1–500 pre-existing entries, merge-by-id,
  cleared by reset), read-behavior scenarios on the existing scenario control
  (`happy-path`/`reject`/`timeout`; `late-confirm` serves reads normally) and
  adoption-create keying (batch-reference tuple + `galaxyCustomerId` index;
  adopted entries readable with their adoption reference, failed/rejected
  entries never held as adopted). CPQ simulator: the lifecycle change-order
  demo templates (`tpl-lifecycle-change-active`/`-unknown`/`-terminated`) and
  the 50-entry migration adoption payload (`tpl-adoption-migration-50`).

### Changed

- **docs**: component READMEs (inventory-sync, product-ordering,
  integration-hub, inventory simulator), `docs/runbooks/deploy-dev.md` (§3s
  deploy + smoke + adoption operations; teardown additions), demo script
  `docs/demo/add-installed-base-read-and-adopt.md`.

## add-fulfillment-simulators (2026-12-19)

### Added

- **simulators** (modified capability — planned baseline refined with the
  delivered fulfillment-simulator behavior): the **Cosmos** and **OSO**
  fulfillment simulators (`simulators/cosmos`, `simulators/oso`; stacks
  `Galaxy-dev-CosmosSimulator` / `Galaxy-dev-OsoSimulator`; contracts
  `contracts/openapi/simulators/{cosmos,oso}.yaml` — 13 operations each, no
  AsyncAPI: the simulators emit no platform events). The last missing leg of
  the walking skeleton's fulfillment edge: Act-3 plan items now have a
  vendor-like target to call.
  - **Shared engine** `packages/fulfillment-core` (package
    `galaxy-fulfillment-core`): one engine parameterized by a validated
    `VendorProfile`, two thin shells, one conformance suite run against both
    voices (92% line coverage each).
  - **Vendor-style work APIs** (deliberately not TMF-shaped): idempotent
    acceptance of activation/termination/amend work per order item and site
    (6 Cosmos + 9 OSO seeded work types — data, not code), external work
    references, status progressing through **plausible transitions only**
    (a pure materialization function feeding the status read, the listing,
    the callback delivery and the record read), completed work retrievable.
  - **Signed callbacks to the hub** (ADR-0021 two lanes): fast lane (SQS
    delay ≤ 900 s) + `rate(1 minute)` backstop over GSI2; HMAC-SHA256 over
    `"<epochSeconds>.<rawBody>"` with the registry entry's callback-hmac
    secret (read at delivery time, never logged); conditional delivery mark,
    5-attempt bound, `suppressed` when `callbackUrl` is unset; **M-1
    early-callback hardening** — an early-surfacing fast-lane message performs
    no POST and leaves the work `scheduled`.
  - **Pollable status fallback** — a plan item whose callback is late or lost
    completes from polled status; the late callback arrives to a no-op
    (exactly-once wait resolution).
  - **Six scripted, deterministic scenarios** (`happy-path`,
    `partial-failure`, `timeout`, `late-callback`,
    `rejection-after-accept`, `fail-first-succeeds-on-retry`) + the
    `failureRate` overlay (call-counter-keyed — a rejected call never poisons
    its idempotency key). Determinism by construction: one sha256 `frac`
    derivation, deterministic ids, no `random` module (grep-pinned); the
    `demo-seed-1` partial-failure mix is pinned exactly (site-a/b completed,
    site-c failed).
  - **Configurable without redeployment**: scenario, seed, latency
    (0–25 000 ms), failure rate (0–100), callback delay (unbounded —
    ADR-0021) and the callback endpoint via the admin-protected control API
    (`/_sim/cosmos`, `/_sim/oso`; Cognito JWT + `admin`, handler-side);
    invalid config → TMF `400`, previous config in effect; merge semantics;
    `callbackUrl` read at delivery time (a repoint applies to every
    undelivered callback).
  - **Work history**: every work request and callback delivery recorded and
    retrievable by id and as a paginated collection
    (`X-Total-Count`/`X-Result-Count`, `fields=` with required-field identity
    keys); reset clears the run state and **preserves `callbackUrl`**.
  - **Split-secret topology**: the router role reads the api-key secret only;
    the dispatcher role reads the registry callback-hmac secret only; the
    seed function has `GetItem`+`PutItem` only. No M2M client (targets, not
    clients), no hub-event permissions, no DSQL.

## add-appointment-flowback (2026-12-19)

### Added

- **integration-hub** (modified capability — strictly additive delta, 3
  requirements / 8 scenarios; ADR-0030): an **inbound appointment-notification
  ingress** — the hub's first inbound event surface and first event
  production. A registered system delivers appointment scheduling
  notifications (booked / rescheduled / state change) to
  `POST /notifications/{systemId}`, authenticated with the delivered
  callback rules via one shared `verify_inbound` helper (per-entry HMAC with a
  5-minute replay window, or OAuth bearer — never user tokens). The registry
  gains an optional `inbound.notification` declaration and mappings a third
  `notification` direction (the lifecycle `proposed → active → retired` is
  reused: **activating a version takes effect on the very next delivery, no
  deploy**). Each delivery is mapped through the system's **active** JSONata
  mapping to the internal appointment shape, validated against a closed model,
  and — in one OCC-retried DSQL transaction — audited + deduped on the
  `(system_id, external_ref, notification_id)` triple + written to a
  transactional `hub_outbox`. The hub then publishes **exactly one** TMF646-named
  event per accepted notification (`AppointmentCreateEvent` /
  `AppointmentStateChangeEvent`, `source = urn:galaxy:integration-hub`,
  extensions `systemid`/`externalid`/`correlationid`, no `orderid`) through a
  dedicated M2M publisher identity bound by a source-scoped Cedar
  `publishEvent` permit. Re-deliveries ack `200 duplicate` with no second
  event; unregistered systems 404; unsigned deliveries 401; payloads failing
  the mapping are rejected (400) and audited (payload hash, never the body);
  a publish failure answers retryable 503 and converges on the dedupe branch.
- **project-management** (modified capability — strictly additive delta, 4
  requirements / 11 scenarios; ADR-0031): the **appointment flowback leg** —
  externally scheduled appointments flow back into the single appointment view
  **without re-entry**. A new flowback consumer (a fourth Lambda, over a
  pre-provisioned `project-management-flowback` queue + DLQ fed by a second
  deploy-time hub listener registration, query `component=integration-hub`)
  ingests the hub events idempotently (eventId claim + match-first by
  `(source_system_id, source_external_ref)` + unique-index backstop), creating
  or updating **one record per external appointment** with additive readOnly
  source-attribution fields (`source` / `sourceSystemId` / `sourceExternalRef`)
  — served in the same project/site-filtered list as native appointments under
  unchanged scoping (zero new Cedar policy). A pure flowback transition policy
  (forward-only TMF646 machine; reschedules apply while `initialized` **or**
  `confirmed`; terminal records refuse resurrection) applies external
  lifecycle changes; unresolvable / disallowed notifications are rejected and
  audited in a new `project_flowback_rejection` table (closed reason set) and
  publish nothing. First ingestion and each applied state change announce
  exactly-once via the delivered `project_outbox` writers with the inbound
  event's `correlationid` carried. **Native mutation of an externally sourced
  appointment is refused** (`PATCH` → 409 `StateConflict`, the external system
  is authoritative; commits nothing, publishes no event) — native-path behavior
  is bit-for-bit unchanged.
- **Docs:** `services/integration-hub/README.md` › Inbound appointment
  notifications; `services/project-management/README.md` › Appointment
  flowback; runbook `docs/runbooks/appointment-flowback.md` (flowback DLQ
  redrive + `hub_outbox` quarantine redrive, tm-4); demo
  `docs/demo/add-appointment-flowback.md` (scripted per board m-1524 option b
  — registered `ext-sched` entry + signed deliveries; re-cuts against the
  Cosmos simulator when skeleton #8 lands, no platform change).

## add-reference-data-management (2026-12-19)

### Added

- **product-catalog / service-catalog** (modified capabilities — strictly
  additive deltas, 10 requirements / 27 scenarios each): an operational
  **reference-data registry** — the vocabulary the platform runs on
  (vendors, access providers, reason codes; milestone and jeopardy codes) —
  maintained by operations **without a code release** (OM-CAT-19 governance
  for downstream capability routing, jeopardy reporting and fallout reasons).
  - **One `referenceData` TMF630-style resource family per component**
    (Galaxy extension under the existing TMF620/TMF633 API bases; ADR-0021):
    product-catalog owns `vendor` / `accessProvider` / `reasonCode`,
    service-catalog owns `milestoneCode` / `jeopardyCode` — fixed per
    component in code; entries within a type are pure data. Create (closed
    payload, `Idempotency-Key` required), read, filterable collection
    (`type`/`status`, `fields=`, `X-Total-Count` = filtered total) and
    merge-patch incl. retirement; **no DELETE route exists** —
    retire-never-delete is structural.
  - **No catch-all values (OM-CAT-19):** one shared `py-common` validator
    (`galaxy_common.reference_data`) rejects a reserved token in `code` or
    `name` (case-insensitive after NFKC + Cc/Cf-strip + trim normalization —
    `GENERIC`, `Ｕｎｋｎｏｗｎ`, zero-width-injected and padded variants all
    caught; comparison-only, so the case-sensitive `UNIQUE (type, code)` is
    unaffected) with a TMF 400 naming the offending value; nothing stored,
    no event. The reserved list is tunable by config only
    (`GALAXY_REFERENCE_DATA_RESERVED_TOKENS`, read per call), never by API.
  - **Retire-never-delete lifecycle:** `active → retired` is the only
    transition (guarded conditional update + outbox row in the same
    transaction — concurrent retires are effect-free); retired entries stay
    readable with their status exposed; reactivation is refused (409);
    re-applying the current status is a 200 no-op; content-only patches
    publish nothing.
  - **Events:** exactly one `ReferenceDataStateChangeEvent` per accepted
    create/retirement (`galaxy.product-catalog.` /
    `galaxy.service-catalog.ReferenceDataStateChangeEvent`; subject = entry
    id, `correlationid` extension, no `orderid`) via the transactional
    outbox + hub boundary (both outbox tables already sweeper-registered —
    zero hub change); zero events on every rejection path.
  - **Auth:** mutations gated by a fail-closed Cedar action
    `manageReferenceData` (`order-operations` + admin, `principal is User`
    only — no M2M client can mutate); reads auth-only. New DSQL tables
    `product_catalog_reference_data` / `service_catalog_reference_data`
    (migrations 0008–0010 / 0022–0024). No cache, no projection — entries
    are visible to every reader immediately. Docs:
    `docs/runbooks/reference-data-operations.md`,
    `docs/demo/add-reference-data-management.md`.

## add-entity-audit-trail (2026-12-17)

### Added

- **product-ordering / project-management / orchestration** (modified
  capabilities — strictly additive deltas): a homogeneous, queryable,
  **immutable entity audit trail** across the four levels a real audit is
  asked about — order, item, site, task (OM-PM-95 / OM-NFR-52).
  - **One shared record shape** (`galaxy_common.audit` in py-common):
    `AuditEntry` (entity type/id, action, actor id + type — human/system/
    agent, never anonymous — timestamp, old/new field values, correlation id,
    order id where applicable), `AuditWriter` writing **redact →
    `assert_no_secrets` → parameterized INSERT** inside the caller's DSQL
    transaction (a secret-shaped value aborts the whole state change — no
    silent audit gap), `resolve_actor` from the verified caller only, and the
    v1 PII redaction list (case-insensitive substring field-name patterns at
    any depth; `contactEmail`/`phoneExtension` matched; addresses deliberately
    not redacted; injectable classifier for change #9's data-driven
    classifications).
  - **Write hooks** in the existing OCC-guarded transactions: product-
    ordering intake `create` (sync + async, the async actor from
    `GALAXY_ASYNC_INTAKE_SYSTEM_ID`), per-item revision diffs (the m-2088
    ruling — the item date rides a `requestedCompletionDate`
    `productCharacteristic`; empty diff → no entry), order `update`,
    cancellation `stateChange` chain, and the intake `reject` entry (conditional
    INSERT folded on `(entity_id, reject, reasonCode)` — RC-AUD-1);
    project-management site/task/RAID `create`/`update`/`stateChange` incl.
    milestone due-date changes per linked site; orchestration plan/item
    `stateChange`, fallout operator actions (`retry`/`skip`/`compensate`/
    `cancel`), jeopardy raise/clear (incl. the wait-timeout raise-jeopardy
    durable step), and the five per-item `revision*` amendment classifications
    (backed by the new `orchestration_plan_item.input_values` column).
  - **Read surfaces** — `GET /auditRecord` on all three components (TMF630
    conventions: filters, `offset`/`limit` + totals headers, `fields=`;
    orchestration adds `orderId`): append-only (write methods refused
    router-side with a TMF-shaped **405**), fail-closed authorization
    (`viewProductOrderData` — new Cedar action, permit pending the group-7
    infra; `readProjectData` + ICA-09 scoping with collection row-filter;
    `viewOrchestrationData`), zero entries disclosed on any deny, and the
    reject-only order reachable by its `externalId`.
  - Entries never enter the outbox and are never published; no new service,
    queue, endpoint or secret (rows in existing DBs, routes on existing APIs,
    one env var). ADR-0021.

## add-notification-service (2026-12-16)

### Added

- **notifications** (new capability — the shared event-driven notification
  service; ADR-0026/0027/0028): a pure hub-event consumer + scheduled
  deadline sweep turning **rules-as-data** into per-recipient in-app and
  email notifications for internal users within the OM-NFR-14 propagation
  bound (p95 ≤ 30 s).
  - **TMF630-style API** (`/tmf-api/notificationManagement/v1`): rule
    management (`notificationRule` list/create/read/patch — enable/disable is
    a PATCH of `enabled`, rules are never deleted), the **owner-scoped** user
    surface (`notification` list/get/unreadCount/mark-read — the recipient is
    always the verified token subject; foreign ids are indistinguishable
    404s) and the operations surface (`notificationDelivery` failed worklist
    + **audited resend**, `notificationUnresolvedResolution`, on-demand
    `deadlineSweep` trigger). Cedar fail closed (`manageNotificationRules`
    admin / `operateNotifications` ops; VP outage → 503, never open); async
    rule-command queue entry sharing the same handlers + idempotency + Cedar
    decisions as REST.
  - **Six seeded rules, all enabled** (jeopardy, milestone-reached, PO-sent
    with recipient specifier `role:orderOperations` — the delivered TMF role
    name, matched exactly; task-due, overdue, and at-risk **enabled** on
    `PlanItemAtRiskRaisedEvent`, whose producer ownership remains
    `add-four-date-model`), seeded idempotently by a deploy-time CR; rule
    edits take effect on the next event with **no deploy**.
  - **Hub-event consumption** as three component-scoped TMF688 listeners
    (product-ordering / orchestration / project-management) with the
    **two-layer dedup** — a post-commit DynamoDB skip-cache marker (TM-2
    ordering) over the authoritative DSQL unique key
    `(source_event_id, recipient_user_id, channel)` — the TM-7
    component-prefix check, the closed-task freshness leg, and the bounded
    **stranded-pending recovery sender** on all three stranding paths.
  - **Checkpointed deadline sweep** (hourly + on-demand + daily retention):
    once per category per due date (UTC day boundary), checkpoints exempt
    from age-based retention (TM-3); 180-day retention loops over
    notifications / delivery attempts / unresolved records.
  - **Email delivery** via the configured transport (`ses` execution-role or
    `capture` simulator; fixed stack config — no SSRF surface), plain-text
    only with CR/LF stripping (TM-5), bounded 3 in-invocation retries →
    `failed` + last error → audited operations resend; delivery outcomes
    mirror to the in-app sibling (`emailDelivery` summary).
  - **Events:** consumes seven types — six existing plus
    `PlanItemAtRiskRaisedEvent` through the enabled at-risk rule (producer
    ownership remains `add-four-date-model`); announces
    `NotificationCreateEvent` / `NotificationStateChangeEvent` through the
    transactional outbox (never carrying email addresses — structural) plus
    a best-effort per-user AppSync Events publish (fail-open, D7).
  - **Scoped MCP tool mapping:** `list_my_notifications` → `GET
    /notification` (structural scoping; gateway registration + eval cases
    carry to roadmap #8/#13).
- **simulators** (modified capability): the **email-capture simulator** —
  records sent messages for tests/demos (`POST/GET /v1/emails`, API-key
  authenticated, constant-time comparison, key only in Secrets Manager) with
  an admin-protected control API (`/_sim/email/config` scenarios
  `happy`/`reject-all`/`slow` + latency, `/_sim/email/reset`), mid-run
  switchable.

## add-intake-routing-and-agreement (2026-12-13)

### Added

- **product-ordering** (modified capability — intake routing + the agreement
  path, additive to the delivered TMF622 edge; contract 1.1.0):
  - **Configurable intake routing rules** (`intakeRoutingRule`, TMF630-style,
    `manageIntakeRules` Cedar action for product ops / catalogManager):
    conditions over product-spec references, item characteristics, site count
    and requested dates (restricted typed predicates — ADR-0019, no
    free-form expressions), `targetPath` `transactional|agreement`,
    **first-match-wins** over the stored rule order (D9). The shipped default
    rule set (five rules: custom product, custom SOW, build-required
    connectivity, staggered site dates, site count `gt 10`) is seeded as DSQL
    data (idempotent, `seeded: true`, edits never clobbered). Rule changes
    take effect for subsequent submissions with **no redeployment**.
  - **Mis-routed rejection**: a transactional order (no `agreementReference`)
    matching a rule requiring the agreement path is rejected `400
    IntakeRoutingRejected` naming the fired rule — sync, async and revision
    entries; the sync rejection is persisted and replayed on the same
    idempotency key (D11); no order is created.
  - **Agreement path at intake**: the `agreementReference` declared extension
    on ProductOrder (TMF622 v5 has no native agreement field) triggers a
    **TMF651 Agreement read** through the integration-hub `/invoke` seam
    (D5/ADR-0018) — verification (exists / `active` / customer-is-party;
    `400 AgreementVerificationFailed`) and **contracted-value validation**
    (`400 ContractedValueViolation` enumerating every violation; passing
    checks recorded on the order). Agreement-system faults fail intake cleanly
    with `503 AgreementSystemUnavailable`, nothing stored, the idempotency key
    not consumed (a retry creates exactly one order; D13). Accepted orders
    record `intakePath` + the reference; `ProductOrderCreateEvent` carries
    them — no new event type (D6).
  - **Data**: `intake_routing_rule` + `contracted_value_validation_rule`
    tables and the `product_order` agreement/reference/validation columns
    (migrations 0013–0019); two new config vars (`GALAXY_HUB_URL`,
    `GALAXY_AGREEMENT_SYSTEM_ID`); the product-ordering `hub_caller` seed
    (http mode, synchronous read — m-1338 arbitration).
- **integration-hub** (modified capability — additive, ADR-0018; contract
  1.1.0): **invoke path-parameter substitution** — an operation declares
  `pathParams: {placeholder: payloadField}`; the hub resolves, URL-encodes
  (`quote(safe="")`) and substitutes **before** the SSRF guard validates the
  fully-substituted URL; missing/empty value → non-retryable
  `missing-path-param` with no request sent; save-time validation of the
  declarations (`400` naming the operation). Backward compatible — no
  `pathParams` ⇒ verbatim path; the `InvokeRequest` wire shape is unchanged.
  The registry's `SystemKind` enum gains **`agreement`** (first-class,
  filterable); the target's HTTP status is logged distinctly on failure.
- **simulators** (modified capability — the CPQ simulator also stands in for
  the external agreement system; contract 1.1.0): **TMF651 Agreement read
  surface** (`GET /tmf-api/agreementManagement/v5/agreement[/{id}]`,
  `X-Api-Key` auth **independently enforced** from the control API's admin
  JWT) over seeded agreements (`agr-1` active with contracted values, `agr-2`
  suspended, `agr-3`), **seedable and state-changeable without redeployment**
  (`POST /_sim/cpq/agreements`, `PUT /_sim/cpq/agreements/{id}/state`), with
  `agreementReads` failure injection; three agreement-aware order templates
  (`tpl-agreement-5site`, `tpl-misrouted-12site`, `tpl-agreement-overqty`)
  carrying the `agreementReference` extension; non-retryable target 4xx
  recorded with its TMF error body, never retried.
- **Infra** (additive): the `Galaxy-dev-ProductOrdering` rule tables +
  default-rule seed + `manageIntakeRules` Cedar policy + hub config; the
  `Galaxy-dev-CpqSimulator` agreement route + the scoped
  `galaxy/dev/cpq-simulator/api-key` secret; `scripts/register-agreement-simulator.py`
  (idempotent registration of the `agreement-system` registry entry —
  repointable to a live URL with no deploy). No VPC, no hourly-charged
  service; idle cost ≈ $0 (+ two Secrets Manager secrets ~$0.80/month).
- **Docs:** the three component READMEs updated; runbook
  `docs/runbooks/intake-routing-and-agreement.md` (rule configuration,
  registry repoint-to-live, troubleshooting); demo
  `docs/demo/add-intake-routing-and-agreement.md`.
## add-orchestration (2026-12-12)

### Added

- **orchestration** (§2.1 capability — roadmap #6, the catalog-driven
  orchestration core; new `services/orchestration` component and the new
  `Galaxy-dev-Orchestration` stack — the repository's **first Lambda Durable
  Functions** use, ADR-0020):
  - **Plan building** — each created service order becomes a persisted
    orchestration plan (the dependency graph of plan items) by expanding each
    service item's **published** fulfillment-pattern version with the shared
    pure expander (`galaxy_fulfillment_dsl.expand()` — the same function the
    catalog dry run uses, so preview and execution cannot drift), including
    per-site fan-out. Triggered asynchronously from the
    `ServiceOrderCreateEvent` and synchronously over REST, sharing **one
    idempotent handler** keyed on the service order id (one plan per service
    order; a duplicate returns the original and publishes nothing further).
    **New products need catalog data and patterns, not code.**
  - **Plan-item durable executions** — one long-lived durable execution per
    plan item (never one at order level, so orders stay open past 12 months):
    invoke the target system through the integration hub, wait for a callback
    with a polling fallback, honour the one-year rollover guard (persist state
    and restart as a fresh generation `g+1`, `rolled_over` continuation), and
    run saga compensations in reverse order before PONR. Named-execution
    idempotency + the coordinator's state guard make duplicate starts
    structurally impossible.
  - **Plan coordinator** — a plain, event-driven Lambda (SQS ESM) that starts
    newly eligible items, rolls plan/order state up from committed rows
    (OCC-retried, outbox-committed), diffs revisions and cancellations against
    the running plan (generation increment, PONR-aware), and reports progress
    upstream. **Events are triggers, not data sources** — every branch re-reads
    state from DSQL; envelope validation is pinned (TM-ORCH-04).
  - **Upstream reporting** — orchestration **reports, never writes**, order
    state: `fulfillmentStatusReport` signals (`firstActivity`, `workComplete`,
    `workPartial`/`workFailed`, `workMustStop` → `assessmentComplete` →
    `cancellationConfirmed`) with per-item PONR facts and an `Idempotency-Key`;
    a `409` is retried via redelivery, never fatal (the owning component's
    state machine is the authority).
  - **Amendments and cancellation** — on a revision, diff against the running
    plan (unchanged items untouched, new items added, pre-PONR items amended or
    cancelled in place via control callbacks, post-PONR changes realized as
    follow-on items or rejected with a TMF-shaped report); on cancellation,
    stop the plan, cancelling pre-PONR items in place and **reporting post-PONR
    items rather than silently dropping them**.
  - **Jeopardy and fallout** — jeopardy raised on step timers and a scheduled
    sweeper (rate 5 min), cleared on recovery, rolled up to plan and order;
    items that exhaust their step retries become fallout tasks with retry /
    skip / compensate / cancel actions (idempotent, `Idempotency-Key`
    required). Retries are layered (durable step retries → SQS redelivery →
    fallout), never doubled.
  - **Control-callback validation** — every control callback is re-validated by
    the execution against its own phase and PONR position on receipt (the PONR
    TOCTOU rule, TM-ORCH-02); an invalid command is a no-op + audit, never a
    state change.
  - **TMF701 exposure** — plans as `processFlow` resources and plan items as
    `job` resources under `/tmf-api/processFlowManagement/v4` (TMF701 v4,
    TMF630 conventions), with Galaxy-extension commands (plan-building trigger,
    amendment, cancellation, hold/unhold, `falloutTask` + actions). **14
    operations**; reads gated by the new `viewOrchestrationData` Cedar action
    and commands by `orchestrationCommand` (both fail closed; reads
    deliberately **not** granted to customerProjectManager — m-1129/TM-ORCH-01).
  - **Seven events** (`galaxy.orchestration.*`: plan create/state change, item
    state change, fallout, jeopardy raised/cleared, milestone reached) in the
    platform convention — CloudEvents 1.0, `source=urn:galaxy:orchestration`,
    `correlationid` **and** `orderid` always, outbox-committed in the same
    transaction as the change; status served from event-fed projections, never
    by querying executions.
  - **Security** — external-origin data redacted before persistence/logging
    (TM-ORCH-06); named-Client report grants (never a blanket `principal is
    Client`, TM-ORCH-05); the cross-stack hub→plan-item callback grant is
    ARN-only (TM-ORCH-03); the delivery queue follows the producer-trust
    invariant (m-0919/m-1119).

## add-project-reporting-and-appointments (2026-12-11)

### Added

- **project-management** (§2.1 capability — roadmap #7, additive extension of
  the delivered customer-project core; `services/project-management`,
  `Galaxy-dev-ProjectManagement` extended additively — no new stack):
  - **Appointments (TMF646 v4)** — a TMF630-conformant `appointment`
    resource under `/tmf-api/projectManagement/v5` (list/get/create/patch),
    booked against a customer project and optionally one of its sites, with
    participants, place, category and a required time window. The TMF646
    lifecycle (`initialized → confirmed → completed | failed`, cancellable
    before completion) is validated **inside** the DSQL transaction with
    whole-transaction OCC retry; every accepted transition appends a
    server-side `{from, to, at, by}` entry and sets its timestamp column.
    **ADR-0018:** rescheduling (`validFor`/`relatedPlace`/`relatedParty`) is
    allowed **only while `initialized`** — on `confirmed` it is a clean 409
    `StateConflict` (cancel-and-rebook is the intended path); terminal states
    reject any patch. Commands are idempotent under `Idempotency-Key`;
    `created_by` comes from the verified JWT `sub`, never the payload;
    `customerProjectId`/`siteId` are non-patchable (mass-assignment 400).
  - **Project jeopardy roll-up** — `GET /customerProject/{id}/jeopardySummary`:
    a **read-time aggregation** over #6's milestone jeopardy (no new table, no
    new event), grouping every milestone in jeopardy with its reason by the
    site(s) its order covers (multi-site order → milestone under each covered
    site); entries clear automatically on recovery.
  - **Exportable status reports** — `POST /statusReport` (Idempotency-Key
    required) records an **immutable snapshot instance** (project health,
    per-site progress, milestones, jeopardy roll-up, open RAID, upcoming
    appointments); regenerating produces a new instance, never a mutation.
    `POST /statusReport/{id}/export` renders the stored snapshot with
    **fpdf2 plain-text APIs only** (never `write_html` on untrusted strings;
    Pydantic length caps on every free-text field) and returns a **presigned
    GET URL (15-min TTL, single object, never logged)** for the PDF stored
    under the **server-generated key `project-reports/{projectId}/{reportId}.pdf`**
    (ids UUID-validated before key construction — no caller-influenced key, no
    SSRF surface). Re-export is effect-free.
  - **Async command entry (sync + async on every edge)** — the SQS command
    queue `project-management-commands` (+ DLQ, `maxReceiveCount` 5, ESM,
    batch 10, `ReportBatchItemFailures`) and a command-consumer Lambda
    invoking the **same** handlers the REST router uses through the **shared**
    principal-scoped idempotency gateway (entry-independent record key). The
    closed envelope carries `command`/`payload`/`idempotencyKey`/
    `correlationId`/`principal`; the **R1 trust invariant** (the envelope
    `principal` is an assertion by a trusted producer — `sqs:SendMessage` is
    CDK-restricted to trusted internal principals) is stated in `commands.py`
    and pinned with a test; the consumer **fails closed** on malformed
    envelopes and makes the **same Cedar decision on every message** (no
    internal-command shortcut). Permanent outcomes are acked; transient
    failures redeliver → DLQ after 5.
  - **Events:** two new `galaxy.project-management.*` types —
    `AppointmentCreateEvent` (full created resource) and
    `AppointmentStateChangeEvent` (`{appointment: {id, status}}`) — through
    the existing `project_outbox`, committed in the same DSQL transaction;
    envelope invariants: `subject` = the appointment id, `correlationid`
    always, **no `orderid`** (appointments carry no order tie),
    `data.eventId` == envelope `id`; a rejected change or a reschedule
    publishes nothing.
  - **Scoping extended** to appointments and reports (no new Cedar actions):
    collection row-filter + per-item `readProjectData`/`manageProjectData`
    decisions; an unassigned PM gets a clean TMF 403 with **no data** on all
    nine new operations; fail-closed 503 when the policy service is
    unavailable.
  - **Data:** two DSQL tables (`project_appointment`, `project_status_report`;
    migrations `0021`–`0028`, typed filter/sort columns + `CREATE INDEX ASYNC`,
    `jsonb` only for opaque payloads) — no existing table changes.
  - Infrastructure: additive entries to `Galaxy-dev-ProjectManagement` —
    command queue + DLQ + ESM, command-consumer Lambda + least-privilege role,
    documents bucket `galaxy-dev-project-management-documents`
    (`project-reports/` prefix, `autoDeleteObjects`), router env
    (`DOCUMENTS_BUCKET_NAME`, `REPORT_DOWNLOAD_TTL_SECONDS` default 900) +
    `project-reports/*` S3 grant. No new stack, no new secret, no VPC, no
    hourly-charged service; idle cost ≈ $0.
  - Docs: `services/project-management/README.md` (extended),
    `docs/demo/add-project-reporting-and-appointments.md`,
    `docs/runbooks/deploy-dev.md` (§3o #7 extension note, §5 #7 rollback).

### Changed

- **project-management** (planned baseline → delivered): the "Status reports
  are generated from live data" requirement moves from planned baseline to
  delivered, exportable behavior (snapshot incl. jeopardy roll-up + upcoming
  appointments); the assigned-customer scoping requirement is extended to name
  appointments and reports. The #6 README's "hard #7 boundary" is lifted — the
  API surface is now 25 operations. Portal screens (#22–23) and the
  project-status agent (#13) consume the delivered APIs/events/contract
  without rework.

## add-project-management-core (2026-12-09)

### Added

- **project-management** (§2.1 capability — refined from its planned baseline
  into delivered core behavior): the customer-project core (`services/
  project-management`, `Galaxy-dev-ProjectManagement`: HTTP API
  `galaxy-dev-project-management`, contracts
  `contracts/openapi/project-management.yaml` +
  `contracts/asyncapi/project-management.yaml`).
  - **16-operation API surface** under TMF630 conventions: the Galaxy-custom
    **`customerProject`** resource (list/get/create/patch — clearly marked;
    no published TMF schema exists for a customer project) with its
    sub-resources `projectSite` / `milestone` (read-only, event-fed) and
    `raItem` / `projectTask` (PM-managed create/patch). Closed command
    payloads; required `Idempotency-Key` on the six commands; TMF `Error`
    bodies on every failure (401/403/404/400/409/503). **The #7 boundary is
    hard:** no appointment (TMF646) and no exportable-report resource —
    exactly the 16 contracted operations (appointments/reports are roadmap
    #7 `add-project-reporting-and-appointments`).
  - **Event-fed projection:** an accepted product order (TMF622) creates or
    joins the customer's single active `orderFeed` project (partial unique
    index), registers the order's `place[]` sites deduplicated by
    `(project, site_code)`, links the order + one item row per item and
    derives one milestone per order (`due_date = requestedCompletionDate`).
    Events are **triggers, not data sources** — the consumer reads the
    current order back from product-ordering with its M2M identity and
    resolves the order's customer through party-account (unresolvable →
    transient → DLQ, never a phantom project). Per-site roll-up (cancelled
    items excluded) and milestone re-evaluation follow order state changes;
    feeding never blocks or fails order acceptance.
  - **Milestone jeopardy roll-up (forward seam):** the orchestration jeopardy
    signal (`{orderId, orderItemId, jeopardy, reason, at}` — pinned inline in
    the AsyncAPI contract) flags/clears item jeopardy and re-evaluates the
    milestone's jeopardy **from the projection rows**, never the raw signal.
    The producer lands with orchestration (skeleton #6); until then the leg
    is inert and the test suite seeds the signal directly.
  - **RAID and task management** with server-side timestamped transitions
    (`open → inProgress → closed` / `completed`; terminal → 409), owner, due
    date and site link.
  - **PM assigned-customer scoping:** two new Cedar actions
    (`readProjectData` / `manageProjectData`) through the delivered policy
    helper — collection row-filter + per-item decisions, 403 with **no data**,
    fail-closed 503 when the policy service is unavailable.
  - **Events:** five `galaxy.project-management.*` event types
    (`CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`,
    `MilestoneStateChangeEvent`, `RaItemStateChangeEvent`,
    `ProjectTaskStateChangeEvent`) through the transactional outbox
    (`project_outbox`, additive sweeper-registry entry), published via the
    hub boundary with the dedicated M2M client bound to
    `sourceComponent == "project-management"`; a rejected change publishes
    nothing.
  - **Data:** eight DSQL tables (`project_customer_project`, `project_site`,
    `project_order`, `project_order_site`, `project_order_item`,
    `project_milestone`, `project_ra_item`, `project_task`) +
    `project_outbox` + async indexes; consumer dedupe on the platform
    event-dedupe table (redelivery / sweeper republish / DLQ redrive are
    effect-free).
  - Infrastructure: `Galaxy-dev-ProjectManagement` stack (HTTP API + router /
    consumer Lambdas — plain event-driven, no durable executions, delivery
    queue `galaxy-eventhub-project-management` + DLQ + ESM, migration custom
    resource, deploy-time hub-listener registration, five additive Cedar
    policies) plus **additive** entries (ComponentIdentities
    `PUBLISHER_REGISTRY`, Identity Cedar-schema actions + entity types,
    EventHub outbox registry, PartyAccount named-Client resolve permit,
    ProductOrdering audience extension — the PM-DEFECT-2 fix). No VPC, no
    hourly-charged service; idle cost ≈ $0 (+ one secret ~$0.40/month).
  - Docs: `services/project-management/README.md`,
    `docs/demo/add-project-management-core.md`,
    `docs/runbooks/deploy-dev.md` (§3o deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal).

### Changed

- **project-management** (planned baseline → delivered): the combined
  "RAID, tasks and appointments" requirement is narrowed to RAID and tasks —
  appointments (TMF646) and exportable status reports move out to roadmap #7;
  the status-report requirement stays planned-baseline until #7. The
  Project Portal screens (#20–23) and the project-status agent (#13) consume
  the delivered APIs/events/contract without rework.

## add-model-registry (2026-12-08)

### Added

- **model-registry** (§2.1 capability — internal, no TMF number): the
  platform's bring-your-own-model registry (`services/model-registry`,
  `Galaxy-dev-ModelRegistry`: HTTP API `galaxy-dev-model-registry`, base path
  `/tmf-api/modelRegistryManagement/v1`, contract
  `contracts/openapi/model-registry.yaml` — 16 operations;
  `contracts/asyncapi/model-registry.yaml` — 2 events).
  - **Named model profiles** (`modelProfile`): provider, base URL, model id,
    auth type, timeout, max tokens and an optional fallback — admin-managed
    CRUD + activate/deactivate, unique names, validated at create/patch.
  - **Name-keyed runtime resolution** (`GET /modelProfileResolution/{name}`):
    the agent-facing operation feeding ADK's LiteLLM wrapper (change 8),
    with three distinguishable failures (`404 ProfileNotFound`,
    `409 ProfileDeactivated`, `409 SecretReferenceMissing`).
  - **Secret-reference-only credentials**: profiles store Secrets Manager
    ARNs (scoped to the `galaxy-model-` prefix), never values; a submitted
    credential value is `400` and never stored/echoed; rotation is a
    reference update, audited as identifiers only.
  - **Cycle-safe fallbacks**: fallback chains validated acyclic at
    create/patch (`400` reporting the cycle); resolution carries the
    fallback name for the runtime's retry (change 8).
  - **Agent-to-profile bindings** (`agentModelBinding`): unique per agent,
    rebindable at runtime with **no deploy**; validated against existing
    profiles; admin-managed and audited.
  - **Connectivity testing** (`POST /modelProfile/{id}/test`, admin): the
    one value-touching path — SSRF-guarded (pre-connect), bounded (one
    attempt, ≤ 10 s), in-memory-only credential, fixed reason set, value
    released after the probe (threat-model R2/T-2).
  - **Append-only audit trail** (`registryAuditEntry`, admin-readable):
    every profile/binding mutation in the same DSQL transaction, changed
    fields old/new, never a secret value.
  - **Two hub events** (`ModelProfileStateChangeEvent`,
    `AgentModelBindingChangeEvent`) via the transactional outbox
    (`model_registry_outbox`, EventHub sweeper registry entry), published
    with the dedicated `galaxy-dev-model-registry-m2m` client; envelope
    invariants per `contracts/asyncapi/model-registry.yaml`.
  - **Cedar actions** (Identity): `readModelRegistry`, `manageModelProfile`,
    `manageAgentModelBinding`, `testModelProfile`,
    `readModelRegistryAudit`; admin-only mutations/test/audit fail closed
    (`503` on policy outage).
- **Docs:** `services/model-registry/README.md`, demo script
  `docs/demo/add-model-registry.md`, runbook §3n
  (`docs/runbooks/deploy-dev.md` — deploy, smoke, secret rotation, common
  failures, teardown).

## add-nrm-simulator-and-billing-bridge (2026-12-08)

### Added

- **billing-bridge** (§2.1 capability — refined from its planned baseline
  into delivered behavior): Galaxy's billing edge — the order-to-bill
  connection to NRM (Netcracker Revenue Management), which is not built here
  (integrated + simulated; Galaxy updates NRM, does not own it).
  `services/billing-bridge` (`Galaxy-dev-BillingBridge`: HTTP API
  `galaxy-dev-billing-bridge`, base path
  `/tmf-api/billingBridgeManagement/v5`, contract
  `contracts/openapi/billing-bridge.yaml` — 10 operations; AsyncAPI
  `contracts/asyncapi/billing-bridge.yaml` — 2 event types).
  - **Charge-start / charge-stop instructions** (TMF666/TMF678 shapes; the
    `billingInstruction` / `billingState` / `billingFallout` resources are
    TMF630-styled Galaxy extensions) with the state machine
    `accepted → sent → confirmed | failed` (or `cancelled` before dispatch —
    **PONR at dispatch**); a per-order-item billing-state projection
    (`not-billable | pending | active | stopped | failed`) updated only
    inside the confirmation transaction.
  - **Dual entry, one idempotent handler:** sync REST (`Idempotency-Key`
    required) + the async SQS channel; three idempotency layers (principal-
    scoped `IdempotencyGateway`, DSQL `UNIQUE(idempotency_key)`, the billing
    system's own key) — retries never use a new key, so no double-charge.
  - **Registry-resolved billing system:** the single live integration-hub
    registry entry of kind `billing` (resolved at submission, 30 s cache;
    `400 BillingSystemNotRegistered` / `AmbiguousBillingSystem` otherwise) —
    switching simulator → live NRM is configuration, no deploy. Dispatch via
    the hub seam (`/invoke` + `/poll`), JSONata mappings for the TMF ↔ vendor
    translation.
  - **Fallout with bounded retries:** rejections/timeouts retry within the
    configured policy with the same key, then become `failed` + a fallout item
    naming the order item, instruction and reason; operator retry
    (`POST /billingInstruction/{id}/retry`, user-principal gated) re-dispatches
    with the same key.
  - **Events:** `BillingInstructionStateChangeEvent` per committed transition
    and `CustomerBillStateChangeEvent` (TMF678) per confirmed billing-state
    change, via the transactional outbox (`billing_bridge_outbox`).
  - **Reconciliation sweeper** (Scheduler `rate(1 minute)`, plain Lambda —
    ADR-0012, no durable executions): poll-first confirmation retrieval,
    dispatch retries, idempotent by construction.
  - **Security:** handler-side JWT + fail-closed Cedar
    (`submitBillingInstruction` / `manageBillingInstruction`); HMAC callback
    receiver (5-minute replay window, constant-time) with the **split
    callback-secret topology** (TM-IS-01/04 — the receiver secret is held only
    by the hub and the API function); the submitted `billingAccountId`
    recorded **verbatim** for audit (m-0778, threat-model T-14).

- **simulators** (§2.1 capability — the NRM simulator added):
  `simulators/nrm` (`Galaxy-dev-NrmSimulator`, contract
  `contracts/openapi/simulators/nrm.yaml`) — a vendor-style billing API
  (billing accounts, idempotent charge start/stop, status read, charge
  listing; vendor `VendorError` data surface) plus an admin-protected TMF-
  shaped control API (`/_sim/nrm`: config, scenarios, seed, reset, charge
  history). Five scripted deterministic scenarios (`happy`, `slow`,
  `reject-charge-start`, `late-confirmation`, `down`), deterministic seeded
  replay, split-secret callback signing (the registry entry's secret — never
  the receiver secret), the CPQ `url_guard` callback-URL guard, and a
  resettable charge history. Registered in the hub registry as
  `nrm-simulator` (kind `billing`) via `scripts/register-nrm-simulator.py`.

### Changed

- **event-hub:** the sweeper's `GALAXY_OUTBOX_TABLES` registry gains
  `billing_bridge_outbox` (additive).
- **identity-access:** the Cedar schema gains the
  `submitBillingInstruction` / `manageBillingInstruction` actions (additive).
- **component-identities:** `PUBLISHER_REGISTRY` gains the `billing-bridge`
  M2M entry (additive; its client id folds into the hub audience).

## add-integration-hub (2026-12-07)

### Added

- **integration-hub** (§2.1 capability — refined from its planned baseline
  into delivered behavior): Galaxy's single outbound/inbound edge
  (`services/integration-hub`, `Galaxy-dev-IntegrationHub`: HTTP API
  `galaxy-dev-integration-hub`, management base path
  `/tmf-api/integrationHubManagement/v5`, contract
  `contracts/openapi/integration-hub.yaml` — 19 operations; **no AsyncAPI
  file**: the hub emits and consumes no bus events, design D13).
  - **System registry** with TMF630-style management: versioned, audited
    entries (kind/mode/baseUrl/auth/callback/timeouts/retry/rateLimit/
    operations/health; caller-chosen kebab-case ids; soft delete), save-time
    validation (conditional field requirements, closed PATCH allow-list
    excluding read-only fields — TM-IH-25), secret **ARN references only**
    (inline values → `400 InlineSecretValue`; ARNs outside the hub-managed
    namespace → `400`), version history as the audit trail (actor + changed
    fields).
  - **The GALAXY_HUB_SEAM contract** (ADR-0016, fixed by the delivered
    consumer-side adapter): `POST /invoke` + `POST /poll` — every business
    outcome is a `200` envelope (`completed|accepted|failed` /
    `confirmed|pending|failed`) with a classified retryable/non-retryable
    error; M2M bearer + the CDK-seeded `hub_caller` registry gate
    (`403 CallerNotRegistered`); principal-scoped idempotency (failed
    results do not consume the key) with the key forwarded to the target.
  - **Four generic connector transports** selected by data (`rest-sync`,
    `rest-callback`, `rest-poll`, `queue` — SQS/EventBridge destinations
    save-time-validated against the account/region-pinned `galaxy-*`
    pattern, F-02); at most one immediate connection retry — durable steps
    own retries.
  - **Callback receiver** (`POST /callbacks/{systemId}`): per-entry HMAC
    (HMAC-SHA256 over `"<timestamp>.<raw body>"`, 5-minute replay window) or
    pinned OAuth bearer — never user tokens (TM-IH-03); correlation by
    `systemId#externalRef` in the TTL'd completion store with an
    **exactly-once** conditional completion (duplicates acked, unknown/late
    refs stored for audit with `202`, late-registration adoption);
    completions routed to http-mode callers as **signed POSTs** (fast path +
    delivery sweeper with bounded backoff) or to durable callers (change 6)
    as Durable Functions wait completions via `callbackId` (honored only for
    `hub_caller.mode='durable'` rows — F-06; ADR-0017).
  - **JSONata mappings** (`jsonata-python`, data-only): versioned
    `proposed → active → retired` lifecycle, compile-validated at save,
    evaluated with timeout/stack/sequence guardrails; proposed mappings (the
    future onboarding agent's only write path) are never used until a human
    activates them; the active version resolves at call time (no
    invoke-path cache — edits take effect on the next call, no deploy).
  - **Onboarding-wizard backend**: OpenAPI upload (1 MiB cap + alias/depth
    guards, S3 storage, `nosniff` retrieval — F-05) and an audited test call
    (`HubTestCall` metric + structured log — F-08) running the identical
    invoke pipeline.
  - **SSRF pinning guard** on every outbound call (design D8): https only,
    registered-host pinning in both modes, resolve-validate-pin (private/
    loopback/link-local/metadata/reserved/multicast/unspecified + the
    explicit 6to4 `2002::/16` deny prefix), fresh resolution per call, no
    connection reuse, redirects never followed; token/introspection endpoints
    pinned to the registered host (F-04).
  - **Rate limiting** (per-system DynamoDB token bucket; throttled calls
    rejected as retryable) and **health checks** (one 1-minute sweeper,
    per-entry intervals as data; unhealthy warns but never blocks calls).
  - **Auth**: handler-side Cognito JWT + fail-closed Cedar on management
    commands **and reads** (`manageIntegrationSystem`/`manageMapping`/
    `viewIntegrationSystem`/`viewMapping`; the read actions are not granted
    to `customerProjectManager` — F-01); `integrationEngineer` group + role
    seeded additively; API Gateway throttling on the unauthenticated
    callback receiver (F-07).
  - Infrastructure: `Galaxy-dev-IntegrationHub` (HTTP API + router Lambda +
    health/delivery sweeper Lambdas + two Scheduler rules, DSQL migrations +
    `hub_caller` seed, two DynamoDB tables, S3 bucket) and
    `Galaxy-dev-IntegrationHubStub` (test-scoped vendor-like target, D15 —
    retired or absorbed when the change-8 simulators land). The
    `hub_caller` seed + audience wiring are **deferred to the factory-scheduled
    merge of `change/add-inventory-sync`** (D16; the inventory-sync seam flip
    runbook — `GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` — is in
    `docs/runbooks/deploy-dev.md` §5, resolving board red-flag m-0345).
    No VPC, no hourly-charged service; idle cost ≈ $0 (+ a handful of
    Secrets Manager secrets ~$0.40/month each).
  - Docs: `services/integration-hub/README.md`,
    `docs/demo/add-integration-hub.md`,
    `docs/runbooks/deploy-dev.md` (§3j deploy + smoke, §5 teardown incl. the
    explicit registry-secret removal, the D16 seam-flip runbook and the
    change-8 retirement note).
## add-langfuse-observability (2026-12-07)

### Added

- **ai-agents** (observability delta on the planned baseline): every agent
  execution emits a Langfuse trace — trace name, model-profile name, token
  usage, latency, correlation/order ids as metadata, session grouping,
  user attribution; supervisor→component routing nests without duplicate
  nodes; traces exclude secrets (placeholder form only); credentials resolve
  at runtime from the `galaxy/langfuse` Secrets Manager secret; tracing fails
  open; one shared foundation — `packages/agent-tracing`
  (`setup_tracing` at startup, `run_agent` as the only ADK entry point, zero
  per-agent tracing code, shared fail-closed masking pattern list 1–10).
- **factory-observability** (new capability): the local opencode plugin
  `.opencode/plugins/galaxy-factory-tracing/` traces factory runs to the same
  Langfuse project — one tagged trace per `(change, stage)` segment with a
  deterministic, factory-log-recomputable trace id; each dispatched subagent
  a distinctly named `agent` observation with nested tool/model calls;
  placeholder-only secrets; fail-open; disableable by configuration.

## add-party-account (2026-12-07)

### Added

- **party-account** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the read-only TMF party reference registry
  (`services/party-account`, `Galaxy-dev-PartyAccount`: HTTP API
  `galaxy-dev-party-account`, contracts
  `contracts/openapi/party-account.yaml` +
  `contracts/asyncapi/party-account.yaml`).
  - **13-operation API surface** under TMF630 conventions: six TMF reads over
    the three TMF base paths (`customerManagement` TMF629 `customer`,
    `partyManagement` TMF632 `partyRole`, `accountManagement` TMF666
    `account` — list with paging/totals/`fields=`/filters + get) plus seven
    marked Galaxy extensions: `resolveReferenceByExternalId` (unknown id →
    TMF 404 naming the id; no reference invented), `resolvePartyContext`
    (an order's `relatedParty` + `billingAccount` → `{resolved, unresolvable}`
    with a reason each; pure read), `createPartyInteraction` /
    `listPartyInteraction` (idempotent recording, admin + order-operations
    only), `triggerSyncRun` / `listSyncRun` / `getSyncRun` (admin-only
    on-demand refresh, synchronous). Closed command payloads; TMF `Error`
    bodies on every failure.
  - **Projection sync from the sources of truth**: scheduled sweep
    (EventBridge Scheduler, deployment-configured interval) + on-demand
    refresh share one routine — pull all three listings before any upsert,
    batched idempotent upserts keyed on `(system_of_record, external_id)`,
    sync-run records (`running` → `completed`/`failed`), and **failure
    isolation**: a source outage records `SourceOfTruthUnavailable` and
    touches no projection row (last-known-good intact; next schedule retries).
  - **PM visibility scoping** on party-account's own collections: collection
    row-filter + per-item Cedar decisions (`readPartyData`) — an unassigned PM
    gets a TMF 403 with no item data; `resolvePartyContext` reports
    out-of-scope references `unresolvable` `notFound` (no existence leak).
    Assignment management stays with the delivered `identity-access`.
  - **Events**: `PartyRoleCreateEvent` + `PartyRoleAttributeValueChangeEvent`
    (TMF632 party-role changes only — customer/account changes publish no hub
    event by design), written through the transactional outbox
    (`party_account_outbox`, additive sweeper-registry entry) and published
    via the hub boundary with the dedicated M2M publisher client bound to
    `sourceComponent == "party-account"` (ADR-0003/4).
  - **Async channel**: one SQS queue + DLQ (`maxReceiveCount` 5) carries the
    three commands (`command` discriminator + required `Idempotency-Key`);
    the consumer runs the same idempotent handlers as the sync REST entries
    (queue-path dedupe; permanent 400-class messages logged + acked, transient
    failures redelivered to the DLQ).
  - **Data**: five DSQL tables (`party_customer`, `party_role`,
    `party_account`, `party_interaction`, `party_sync_run`) +
    `party_account_outbox` + async indexes.
  - Infrastructure: `Galaxy-dev-PartyAccount` stack (HTTP API + router /
    consumer / sync Lambdas, commands queue/DLQ, scheduler sweep, migration
    custom resource, six additive Cedar policies incl. the named-Client
    resolve permit) plus three **additive** entries (ComponentIdentities
    `PUBLISHER_REGISTRY`, Identity Cedar-schema actions + `orderOperations`
    role seed, EventHub outbox registry + audience). No VPC, no
    hourly-charged service; idle cost ≈ $0 (+ one secret ~$0.40/month).
  - Docs: `services/party-account/README.md`,
    `docs/demo/add-party-account.md`,
    `docs/runbooks/deploy-dev.md` (§3j deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal and the D10 live-swap seam).

- **simulators** (§2.1 capability — second delivered instance): the party
  simulator (`simulators/party`, `Galaxy-dev-PartySimulator`: contract
  `contracts/openapi/simulators/party.yaml`) — the **customer source of
  truth** stand-in the party-account sync pulls from.
  - **Vendor-style data API** (unauthenticated, by design — it stands in for
    a real source-of-truth API): customers, party roles and billing accounts
    with lookup by id and external id, mutation (create, rename incl. party
    role characteristics), state retention.
  - **Scripted, deterministic scenarios** switched mid-run with no
    redeployment: `happy` (live records), `stale-data` (serve-seed — the
    pre-mutation snapshots), `down` (every data call rejected — the
    source-outage demo).
  - **Admin-protected control API** (`/_sim/party/*` — handler-side Cognito
    JWT + the delivered `admin` role): config (invalid values → TMF 400,
    previous config retained), scenarios, idempotent seeding, reset.
  - **Demo-key alignment**: seeded customer external ids match the
    identity-access demo customer keys (`customer-a`, `customer-b`), so the
    delivered PM→customer-A assignment scopes party-account's data with no
    change to identity-access (D7/ADR-0011).
  - Infrastructure: `Galaxy-dev-PartySimulator` stack (HTTP API + router
    Lambda, `party-simulator-state` DynamoDB single table, seed custom
    resource; least-privilege IAM — no M2M, no DSQL, no VP). Swapping the
    simulator for a live party system is a `PARTY_SYSTEM_BASE_URL`
    configuration change (D10 — live onboarding).

### Changed

- **party-account** (planned-baseline refinement): two baseline requirements
  moved out with reason — "Customer-to-project assignment is authoritative
  for visibility" (owned by the delivered `identity-access` capability) and
  "Orders carry resolved party context" (acceptance enforcement is
  `product-ordering`'s obligation; this change re-adds the resolution side
  with explicit unresolvable reporting).
## add-service-ordering (2026-12-07)

### Added

- **service-ordering** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the TMF641 v5 service-order edge
  (`services/service-ordering`, `Galaxy-dev-ServiceOrdering`: HTTP API
  `galaxy-dev-service-ordering`, base path
  `/tmf-api/serviceOrderingManagement/v5`, contracts
  `contracts/openapi/service-ordering.yaml` +
  `contracts/asyncapi/service-ordering.yaml`).
  - **10-operation API surface** under TMF630 conventions: `serviceOrder`
    (list with paging/totals/`fields=`/`state` + `productOrderId` filters,
    get, merge-patch on a closed patchable allowlist), `cancelServiceOrder`
    (create + get incl. the `pastPonrReport`), and four marked Galaxy
    extensions (decomposition command + per-order run/failure-report read,
    fulfillment status report, hold/unhold). Closed decomposition/report/
    cancel payloads (mass-assignment guard); TMF `Error` bodies on every
    failure; no direct `POST /serviceOrder` — decomposition is the only
    creation path.
  - **Rule-driven, per-site decomposition with dual entry, one idempotent
    handler**: the sync REST command and the hub-delivered
    `ProductOrderCreateEvent` (acceptance and revisions) run the same
    module; the service catalog's single `active` decomposition rule version
    per product spec version is evaluated via the delivered
    `POST /decompositionEvaluation` seam — per-site targets expand one result
    per site, per-item targets produce exactly one; every item is traceable
    (source product order item id, rule version id + number, mapped
    characteristics, site, applied revision). Cross-entry idempotency:
    `decomposition_run UNIQUE(product_order_id)` + the principal-scoped
    `Idempotency-Key` gateway — a duplicate trigger on either entry returns
    the original result; transient failures (503) store nothing, so a retry
    produces exactly one set.
  - **Whole-order failure semantics**: a missing rule, a condition matching
    no item or a non-fulfillable target fails the whole order — TMF-shaped
    error naming the item, no partial service orders, a durable failure
    report retrievable per product order and exactly one
    `DecompositionFailedEvent` (component event, subject = product order id).
  - **TMF641 state machine** over the full 11-state set (409 on any
    disallowed transition, no event); **the 12-month rule is structural** —
    no TTL/aging/expiry anywhere. Progression driven by fulfillment status
    reports (Galaxy extension, signal → state mapping, idempotent); hold
    freezes reports (409) until released; PONR is a reported fact per item,
    never decided here.
  - **Revision and cancellation propagation, PONR-aware**: a revision
    (`orderRelationship supplements`) diffs against the current items —
    pre-PONR work updated in place stamped with the revision id, post-PONR
    work reported, never modified; an order fully past PONR is reported as
    not amendable in place. Product-order cancellation propagates to every
    cancellable service order (`acknowledged` → `cancelled` immediately,
    `inProgress` → `pendingCancellation` → `cancelled` on confirmation);
    items past PONR are reported (`pastPonrReport`), not silently cancelled.
  - **Events**: five produced types (`ServiceOrderCreateEvent`,
    `ServiceOrderStateChangeEvent`, `CancelServiceOrderCreateEvent`,
    `CancelServiceOrderStateChangeEvent`, `DecompositionFailedEvent`) via
    the transactional outbox (`service_ordering_outbox`) → hub boundary;
    all carry `orderid` + `correlationid` extensions, `source` =
    `urn:galaxy:service-ordering`, `data.eventId` == envelope `id`.
  - **Auth**: handler-side Cognito JWT; one fail-closed Cedar action
    (`manageServiceOrder`) on every command; reads auth-only; dedicated M2M
    client (`galaxy-dev-service-ordering-m2m`) bound to
    `sourceComponent == "service-ordering"` at the hub and granted the
    ProductOrdering/ServiceCatalog audience entries for its order/catalog
    reads (additive entries in ComponentIdentities, Identity, EventHub,
    ProductOrdering and ServiceCatalog stacks).
  - **Async consumer**: hub-registered listener (`component=product-ordering`)
    over a pre-provisioned delivery queue + DLQ (`maxReceiveCount` 5) + SQS
    ESM; dedupe on `eventId` (shared dedupe table); permanent failures
    logged + acked, transient failures redelivered to the DLQ.
- **Docs**: `services/service-ordering/README.md` (full component README),
  `docs/demo/add-service-ordering.md` (Act-5 demo script),
  `docs/runbooks/deploy-dev.md` §3j (deploy + smoke) and the service-ordering
  teardown section.

### Changed

- **event-hub** (config only): sweeper `GALAXY_OUTBOX_TABLES` registry gains
  `service_ordering_outbox` (additive entry; no behavior change).
- **identity-access** (config only): Cedar schema gains the
  `manageServiceOrder` action (additive).
- **product-ordering / service-catalog** (config only): `GALAXY_AUTH_AUDIENCE`
  gains the service-ordering M2M client id (additive audience entries).
## fix-event-hub-followups (2026-12-06)

### Changed

- **event-hub** (modified capability — registration guarantees; no new API
  surface, no new events, no schema change):
  - **Registration is acknowledged only when delivery is verified active**
    (ADR-0013; board m-0082): the delivery rule is provisioned targeting a
    shared probe queue first, then verified in a bounded activation window
    (`GALAXY_EVENTHUB_ACTIVATION_BUDGET_S`, default 20 s — rule `ENABLED` +
    an end-to-end canary observed on the probe queue) before the consumer
    target is attached and the `201` is sent. An `eventType`-filtered
    listener can no longer silently miss a matching event published after
    acknowledgment. A failed verification leaves nothing behind — TMF-shaped
    `503` (`DeliveryActivationTimeout` / `DeliveryPolicyNotApplied`), rule
    deleted, row retired, and the `Idempotency-Key` **not consumed** so the
    client retry converges.
  - **Unregistration removes the hub-owned delivery rule** (ADR-0014; board
    m-0093): `DeleteRule` replaces `DisableRule` — no orphaned rules
    accumulate, and re-registration with a different query converges.
  - **Sweeper orphan-rule reconciliation** (ADR-0014): the existing 1-minute
    sweeper also deletes `galaxy-eventhub-*` rules tagged `owner=event-hub`
    whose consumer has no active row (`OrphanRulesDeleted` metric;
    `ReconcileErrors` never affects republish totals).
  - **Infrastructure (additive):** shared probe queue `galaxy-eventhub-_probe`
    (CFN-managed, 300 s retention, no DLQ); new API env vars
    `GALAXY_EVENTHUB_ACTIVATION_BUDGET_S` and `GALAXY_EVENTHUB_PROBE_QUEUE`;
    `events:DeleteRule`/`events:RemoveTargets` added and
    `events:DisableRule` removed (least privilege). The demo consumer skips
    canary probes before the dedupe claim (TM-F1).
  - Docs: `services/event-hub/README.md` updated; demo
    `docs/demo/fix-event-hub-followups.md`; teardown runbook
    `docs/runbooks/deploy-dev.md` (probe queue + orphaned-rule cleanup).

### Changed (repo tooling — dev-only, no runtime impact)

- **Bare root `uv run pytest` collects the full suite with zero collection
  errors** (board m-0066 remainder; was 31 errors): the root dev group now
  provides the workspace members' dependencies (uv `workspace = true`
  sources) and every colliding test-module basename / `fakedb` /
  `principals` helper is renamed with a service prefix. Per-workspace runs
  (`uv run pytest services/<c>/tests`) unchanged; combined-run failures from
  the pre-existing auth-fake interference stay board m-0200, tracked
  separately (factory arbitration, board m-0309).
## add-inventory-sync (2026-12-07)

### Added

- **inventory-sync** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the inventory-update lifecycle that closes the
  order-to-activate loop (`services/inventory-sync`,
  `Galaxy-dev-InventorySync`: HTTP API `galaxy-dev-inventory-sync`, base path
  `/tmf-api/inventorySyncManagement/v5`, contracts
  `contracts/openapi/inventory-sync.yaml` +
  `contracts/asyncapi/inventory-sync.yaml`).
  - **13-operation API surface** under TMF630 conventions: `inventoryUpdate`
    (list with paging/totals/`fields=`/filters, create, get, cancel, retry —
    the last two marked Galaxy extensions), `inventoryProjection` (list/get
    by order, order item, site and inventory type), `inventoryAssignment`
    (list/get + a marked Galaxy-extension `PUT` replace), `inventoryFallout`
    (list/get) and the internal HMAC-authenticated callback receiver
    (`POST /callbacks/inventory-sync`). Closed create/PUT payloads
    (mass-assignment guard, T-5/T-6); TMF `Error` bodies on every failure.
  - **Dual entry, one idempotent handler**: sync REST create and an async SQS
    channel (standard queue + DLQ, `maxReceiveCount` 5) share one accept
    module; dedupe on the principal-scoped `Idempotency-Key` gateway **and**
    the global `UNIQUE(idempotency_key)` constraint — cross-entry,
    cross-principal duplicates return the original result, never a second
    instruction; failed commands do not consume their key.
  - **Instruction lifecycle** `accepted → sent → confirmed | failed`,
    `cancelled` before dispatch (**PONR = dispatch** — cancel past it is a 409
    `PastPointOfNoReturn`, the update never recalled; a post-confirmation
    cancellation sends a new `terminate` instruction), operator retry from
    `failed` with the **same idempotency key**; every mutation a guarded
    atomic transition; the cancel-vs-dispatch divergence is recorded (log +
    `InventorySyncDivergence` metric + fallout), never dropped silently.
  - **Dispatch through the integration-hub seam** (`hub_adapter.py` — the
    only code that touches the hub): invoke with the caller's idempotency key,
    signed HMAC callback receiver (5-minute replay window, constant-time
    compare), status poll; outbound **TMF637 v4 `Product` / TMF638 v4
    `Service` / TMF639 v4 `Resource`** bodies built from the instruction
    (order item via `galaxyOrderItemRef`). Test-scoped hub stub until
    skeleton change 7; retirement = `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL`.
  - **Per-type source-of-truth assignment** (product/service/resource): one
    `inventoryAssignment` entry per type naming a registered hub system id
    (never a URL or credential); resolution at submission (unassigned → 400
    `NoSourceOfTruthAssigned`, no instruction created); switching redirects
    subsequent updates with **no code change**; system clients excluded from
    assignment changes by design.
  - **Confirmed-state projection**: updated only after the source of truth
    confirms (same transaction), grain order item × type × site, `pending` →
    `active`/`terminated` with the confirmation timestamp; failed/cancelled/
    unconfirmed updates never touch it.
  - **Failure handling**: bounded retries with the same key (configured
    policy: 3 attempts, jittered exponential backoff, 30 s confirmation
    deadline), permanent rejections exhausted at attempt 1, exhausted policy →
    `failed` + a visible `inventoryFallout` item naming the order item, system
    and reason; operator retry resolves the fallout on confirmation.
  - **Reconciliation sweeper** (ADR-0012 — **no durable executions**): plain
    Lambda on `rate(1 minute)`, bounded-page scan of past-deadline
    `accepted`/`sent` instructions, poll-first confirmation fallback,
    same-key re-dispatch, guarded transitions only (no locks).
  - **Events**: exactly one `InventoryUpdateStateChangeEvent` per committed
    transition (including the initial `accepted`) plus
    `ProductStateChangeEvent`/`ServiceStateChangeEvent`/
    `ResourceStateChangeEvent` on confirmation — all order-scoped
    (`orderid` + `correlationid` extensions), written through the
    transactional outbox (`inventory_sync_outbox`, additive sweeper-registry
    entry) and published via the hub boundary with the dedicated M2M
    publisher client (ADR-0003/4).
  - **Auth**: handler-side Cognito JWT; fail-closed Cedar per command —
    `submitInventoryUpdate` (order-operations + pinned system clients) and
    `manageInventoryAssignment` (admin/order-operations **only**); reads
    auth-only; the async entry's boundary is the queue's IAM policy
    (SendMessage only from the submitter role — AR-1).
  - **Data**: five DSQL tables (`inventory_update`, `inventory_projection`,
    `inventory_assignment`, `inventory_fallout`, `inventory_sync_outbox`) +
    nine async indexes; no TTL/expiry on the instruction table
    (audit-relevant); the migration seeds the three assignments.
  - Infrastructure: `Galaxy-dev-InventorySync` stack (HTTP API + router +
    consumer + sweeper Lambdas, intake queue/DLQ, submitter role, migration
    custom resource, three additive Cedar policies, receiver callback secret
    scoped to the API role — TM-IS-01/TM-IS-04 split) plus three **additive**
    entries (ComponentIdentities `PUBLISHER_REGISTRY`, Identity Cedar-schema
    actions, EventHub outbox registry). No VPC, no hourly-charged service;
    idle cost ≈ $0 (+ four Secrets Manager secrets ≈ $1.60/month).
- **simulators** (§2.1 capability — second delivered instance): the inventory
  simulator (`simulators/inventory`, `Galaxy-dev-InventorySimulator`) — the
  product/service/resource inventory **sources of truth** stand-in:
  - TMF637/638/639 v4 conformant endpoints (`POST` apply keyed on the order
    item reference, **idempotent on `Idempotency-Key`** — a duplicate returns
    the original result and applies nothing; `GET /{id}` the polling target;
    `PATCH /{id}` for conformance); deterministic item ids
    (`inv-<sha256(seed|type|orderId|orderItemId|siteId)[:12]>`).
  - **Four scripted, deterministic scenarios** (`happy-path`, `reject`,
    `timeout`, `late-confirm`); seeded RNG from `(seed, scenario, counter,
    attempt)` — same seed + scenario replays the same outcome pattern.
  - **Configurable without redeployment**: scenario, seed, latency, failure
    rate, callback delay, completion mode and callback URL through the
    admin-protected `/_sim/inventory` control API (config, scenario
    selection, update history, items, reset); invalid config → 400 with the
    previous config kept.
  - **Split callback-secret topology** (TM-IS-01): the simulator signs its
    callback to the hub receiver with the **registry entry's** secret
    (`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`,
    hub-managed namespace — created by this stack until change 7's hub adopts
    it) and **never** holds the receiver secret; `X-Api-Key` registry auth
    with constant-time comparison (TM-IS-05); SSRF-guarded `callbackUrl`
    (TM-IS-03, the CPQ `url_guard` pattern at config-write and every send).
  - Publishes **no** hub events (CPQ precedent); no M2M client (a target, not
    a client); DynamoDB run-state table with TTL.
  - Infrastructure: `Galaxy-dev-InventorySimulator` stack (HTTP API + router
    Lambda, state table, two scoped secrets). Independent of InventorySync.
  - Docs: `services/inventory-sync/README.md`,
    `simulators/inventory/README.md`,
    `docs/demo/add-inventory-sync.md`,
    `docs/runbooks/deploy-dev.md` (§3j deploy + smoke + operations knobs, §5
    teardown incl. the explicit M2M client/secret removal and the change-7
    handover note).

## add-product-ordering (2026-12-06)

### Added

- **product-ordering** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the TMF622 v5 order-intake edge
  (`services/product-ordering`, `Galaxy-dev-ProductOrdering`: HTTP API
  `galaxy-dev-product-ordering`, base path
  `/tmf-api/productOrderingManagement/v5`, contracts
  `contracts/openapi/product-ordering.yaml` +
  `contracts/asyncapi/product-ordering.yaml`).
  - **11-operation API surface** under TMF630 conventions: `productOrder`
    (list with paging/totals/`fields=`/`state` filter, create, get,
    merge-patch on a closed patchable allowlist), `cancelProductOrder`
    (create + get incl. the `pastPonrReport`), `productOrderItemRelationship`
    (Galaxy-extension sub-resource), and three marked Galaxy extensions
    (fulfillment status report, hold/unhold). Closed create/cancel payloads
    (mass-assignment guard, T-5/T-6); TMF `Error` bodies on every failure.
  - **Dual entry, one idempotent handler**: sync REST create and an async SQS
    channel (standard queue + DLQ, `maxReceiveCount` 5) share one accept
    module; dedupe on the principal-scoped `Idempotency-Key` gateway **and**
    the DSQL `UNIQUE(external_id)` natural key — cross-entry,
    cross-principal duplicates return the original result, never a second
    order; failed commands do not consume their key.
  - **Catalog validation at acceptance** (design › D4/ADR-0009): every item's
    referenced product-specification version must exist and be `active` and
    characteristics must satisfy the version's typed constraints —
    all-or-nothing, 400 naming the item; catalog outage → 503
    `CatalogUnavailable`, nothing stored. Reads use the component's own M2M
    identity (additive ProductCatalog audience entry).
  - **TMF622 state machine** over the full 11-state set (409 on any
    disallowed transition, no event); **the 12-month rule is structural** —
    no TTL/aging/expiry anywhere. Progression driven by fulfillment status
    reports (Galaxy extension, signal → state mapping, idempotent);
    `pastPONR` is a reported fact attached to the cancellation record, never
    a silent `cancelled` (the decision belongs to orchestration, change 6).
  - **Cancellation** (TMF622 `cancelProductOrder`): `acknowledged` →
    `cancelled` immediately; `inProgress` → `pendingCancellation` (or
    `assessingCancellation` via `workMustStop`) → `cancelled` on the
    `cancellationConfirmed` report; final-state/active-cancellation → 409.
  - **Revisions** (supplements): a new `ProductOrder` referencing the
    original via `orderRelationship[].relationshipType: "supplements"` —
    validated like a new order, relationship retrievable from both orders;
    final-state original → 409. **Item relationships**: TMF622
    `productOrderItemRelationship` (same-order constraint; duplicate pair +
    type → 409).
  - **Events**: exactly one `ProductOrderStateChangeEvent` per state change,
    `ProductOrderCreateEvent` per acceptance (full resource),
    `CancelProductOrderCreateEvent` + `CancelProductOrderStateChangeEvent` —
    all order-scoped (`subject` = order id, `orderid` + `correlationid`
    extensions), written through the transactional outbox
    (`product_ordering_outbox`, additive sweeper-registry entry) and published
    via the hub boundary with the dedicated M2M publisher client (ADR-0003/4).
  - **Auth**: handler-side Cognito JWT; one fail-closed Cedar action
    (`manageProductOrder`, new schema registration) gates every command — the
    CPQ simulator's M2M client is granted it by a client-id-pinned policy;
    reads auth-only. Async entry: the intake queue's IAM policy (SendMessage
    only from the CPQ simulator role) is the authorization boundary.
  - **Data**: six DSQL tables (`product_order`, `product_order_item`,
    `product_order_item_relationship`, `product_order_revision`,
    `product_order_cancellation`, `product_ordering_outbox`) + seven async
    indexes; writer of the `product_spec_usage` seam (D10/ADR-0009 — direct
    insert in the acceptance transaction, seam columns only).
  - Infrastructure: `Galaxy-dev-ProductOrdering` stack (HTTP API + router
    Lambda + SQS intake queue/DLQ + consumer Lambda, migration custom
    resource, two additive Cedar policies) plus four **additive** entries
    (ComponentIdentities `PUBLISHER_REGISTRY`, Identity Cedar-schema action,
    EventHub outbox registry, ProductCatalog audience). No VPC, no
    hourly-charged service; idle cost ≈ $0 (+ one secret ~$0.40/month).
  - Docs: `services/product-ordering/README.md`,
    `docs/demo/add-product-ordering.md`,
    `docs/runbooks/deploy-dev.md` (§3i deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal and the change-6 status-report seam
    note).

## add-cpq-simulator (2026-12-06)

### Added

- **simulators** (§2.1 capability — first delivered instance): the CPQ
  simulator (`simulators/cpq`) — a deployable stand-in for the sales CPQ
  system (`Galaxy-dev-CpqSimulator`: HTTP API `galaxy-dev-cpq-simulator`,
  control API base path `/_sim/cpq`, contract
  `contracts/openapi/simulators/cpq.yaml`; no AsyncAPI — the simulator emits
  no events, HLD D10).
  - TMF622 v5 **as a client**: multi-site enterprise `ProductOrder`
    submissions built from seeded, data-defined order templates (the
    walking-skeleton "OTT Security + DIA bundle"), over sync REST and an
    async channel (SQS default, EventBridge by config) carrying the same
    body and identity.
  - **Idempotent submission**: stable target-facing `externalId` +
    `Idempotency-Key`; retries reuse the pair; re-submission returns the
    target's original result (two-layer idempotency — the control command's
    own required `Idempotency-Key` is distinct).
  - **Seven scripted, deterministic scenarios** (`happy`,
    `invalid-payload`, `duplicate-submission`, `revision`, `cancellation`,
    `slow`, `downstream-error`); seeded RNG derived from
    `(seed, scenario, counter, attempt)` — same seed + scenario replays the
    same outcome pattern; injected failures are synthetic (replayable).
  - **Configurable without redeployment**: scenario, seed, latency, failure
    rate, retry policy (bounded, 270 s budget guard + the API Gateway 30 s
    caveat), read timeout and the **target endpoint** (SSRF-guarded,
    https-only) change through the admin-protected control API; invalid
    config → 400 with the previous config kept.
  - **Submission history**: every submission recorded (request, response,
    order id, attempt log, timestamps; written before the first attempt so
    history survives a timeout), paginated collection with TMF630 totals
    headers, reset and seed controls.
  - Auth: handler-side Cognito JWT + the delivered `admin` role gate (no new
    role, no new Cedar policy — HLD D7); 401/403 TMF-shaped, no state
    change. Outbound identity: dedicated M2M client
    `galaxy-dev-cpq-simulator-m2m` (ComponentIdentities `SIMULATOR_REGISTRY`,
    kept out of the hub audience), secret only in Secrets Manager, never
    logged or recorded.
  - Test-scoped stub receiver (`tests/stubs/order-intake`,
    `Galaxy-dev-OrderIntakeStub`): contract-conformant stand-in for the
    product-ordering edge (idempotent accept on key + `externalId`, TMF 400
    validation naming the item, 201 `acknowledged`, SQS async recorder);
    retired when change 4 lands.
  - Infrastructure: `Galaxy-dev-CpqSimulator` + `Galaxy-dev-OrderIntakeStub`
    stacks (Lambda + HTTP API, DynamoDB run-state tables with TTL, seed
    custom resource, cross-stack SQS grant); additive ComponentIdentities
    `SIMULATOR_REGISTRY` entry. No DSQL, no VPC, idle cost ≈ $0.
  - Docs: `simulators/cpq/README.md`,
    `tests/stubs/order-intake/README.md`,
    `docs/demo/add-cpq-simulator.md`,
    `docs/runbooks/deploy-dev.md` (§3h deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal and the change-9 repoint seam).

## add-service-catalog (2026-12-06)

### Added

- **service-catalog** + **fulfillment-patterns** (§2.1 capabilities): the
  service-catalog component — one HTTP API (`galaxy-dev-service-catalog`,
  TMF633 v5 base path `/tmf-api/serviceCatalogManagement/v5`), contracts
  `contracts/openapi/service-catalog.yaml` + event contract
  `contracts/asyncapi/service-catalog.yaml`.
  - TMF633 v5 `serviceSpecification` (CFS/RFS): version-as-row
    (`UNIQUE(family_key, version_number)`), enforced lifecycle
    `draft → test → active → retired`, typed characteristics, derived
    `fulfillable` flag, attach/detach of a published pattern
    (`/fulfillmentPatternRef`), delete/retire guards.
  - Versioned **decomposition rules** keyed on a product specification
    version: restricted typed conditions (`eq`/`in`/`between`, AND —
    ADR-0007), ordered targets with per-item/per-site multiplicity and
    characteristic mappings, exactly one active version per product spec
    version (guard row, D9), deterministic `POST /decompositionEvaluation`
    (`MATCHED` / `NO_APPLICABLE_RULE` / `NO_ACTIVE_RULE`).
  - Versioned **fulfillment patterns** (DSL 1.0, ADR-0006): seven step
    kinds, retry/timeout/jeopardy/PONR policies, six-phase validator with
    `errors[]` (`stepId`/`field`/`code`, secret-shaped-value scan TM-SC-1),
    side-effect-free **dry run** (plan preview with per-site fan-out
    expansion) and content-hash-gated publication (`409 DryRunRequired`).
  - Shared pure library `packages/fulfillment-dsl`
    (`galaxy_fulfillment_dsl`: models, durations, canonical hash, validator,
    expander, evaluator) — the data contract service-ordering (5) and
    orchestration (6) import unchanged (design D3).
  - Three state-change events (`ServiceSpecificationStateChangeEvent`,
    `DecompositionRuleStateChangeEvent`,
    `FulfillmentPatternStateChangeEvent`) via the transactional outbox
    (`service_catalog_outbox`) and the hub boundary with the component's
    dedicated M2M client bound to `sourceComponent == "service-catalog"`
    (ADR-0003/0004).
  - Auth: handler-side Cognito JWT on every route; fail-closed Cedar per
    mutation and per dry run (`manageServiceCatalog`, new `serviceDesigner`
    role + group seeded additively — `catalogManager` alone is not
    sufficient); reads and evaluate auth-only. Idempotent creation
    (`Idempotency-Key` required on all three creates).
  - Cross-component read: rule save/activate reads the product catalog with
    the **caller's token** (ADR-0005); known-systems seam
    (`GALAXY_KNOWN_SYSTEMS`, config-backed until the integration-hub
    registry, change 7).
  - Infrastructure: `Galaxy-dev-ServiceCatalog` stack (Lambda + HTTP API,
    DSQL migrations + role/content seed custom resources, two additive Cedar
    policies); additive `ComponentIdentities` registry entry and
    `GALAXY_OUTBOX_TABLES` entry.
  - Docs: `services/service-catalog/README.md`,
    `packages/fulfillment-dsl/README.md` (DSL reference),
    `docs/demo/add-service-catalog.md` (Act 2),
    `docs/runbooks/deploy-dev.md` (§3g deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal).

## add-product-catalog (2026-12-05)

### Added

- **product-catalog** (§2.1 capability): the TMF620 product-catalog anchor —
  one HTTP API (`galaxy-dev-product-catalog`, TMF620 v5 base path
  `/tmf-api/productCatalogManagement/v5`), contract
  `contracts/openapi/product-catalog.yaml` + event contract
  `contracts/asyncapi/product-catalog.yaml`.
  - Versioned `productSpecification` resources (version-as-row,
    `UNIQUE(family_key, version_number)`, server-derived family slug):
    create/read/merge-patch/delete with TMF630 conventions (paging + totals
    headers, `fields=` selection, `lifecycleStatus`/`name` filters, TMF
    `Error` bodies); creating a version never mutates prior versions.
  - Enforced lifecycle `draft → test → active → retired` (the only allowed
    transitions; anything else → 409 `StateConflict`, state unchanged, no
    event); active versions immutable in place (content edit → 409 "create a
    new draft version"); closed merge-patch allowlist
    `{name, description, characteristics, serviceLinks, lifecycleStatus}` —
    any other key → 400 naming the key in every state (TM-01).
  - Typed characteristic definitions (`valueType`, `required`, cardinality,
    allowed values, numeric ranges) validated at authoring time (every 400
    names the offending characteristic); TMF633 service-spec links with a
    `CFS`/`RFS` role (shape validation; existence checking arrives with the
    service catalog, change 2).
  - Delete guard: 204 only for an unreferenced, non-active version
    (`product_spec_usage` — the change-4 seam — and `active` are the two 409
    guards, checked in the same transaction as the delete).
  - One `ProductSpecificationStateChangeEvent` per successful transition via
    the transactional outbox (`product_catalog_outbox`, written in the same
    DSQL transaction; published after commit through the hub boundary with a
    **dedicated M2M client** bound to `sourceComponent == "product-catalog"`,
    ADR-0003); at-least-once — the hub sweeper recovers via the additive
    `GALAXY_OUTBOX_TABLES` registry entry.
  - Auth from day one: handler-side Cognito JWT on every route; fail-closed
    Cedar per mutation (`manageProductSpecification`, new `catalogManager`
    system role + group seeded additively); reads auth-only (no scoping
    dimension). Idempotent creation (`Idempotency-Key` required on create and
    serviceLink; a duplicate returns the original result).
  - Infrastructure: `Galaxy-dev-ProductCatalog` stack (Lambda + HTTP API with
    stage throttle, DSQL migrations + seed custom resources, M2M provisioner,
    two additive Cedar policies); additive event-hub sweeper-registry entry.
  - Docs: `services/product-catalog/README.md`,
    `docs/architecture/product-catalog.md`,
    `docs/demo/add-product-catalog.md` (Act 1),
    `docs/runbooks/deploy-dev.md` (§3e deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal — the provisioner delete is a no-op by
    design, TM-06/T-21).

## add-event-hub (2026-12-05)

### Added

- **event-hub** (§2.1 capability): the platform's event backbone — one HTTP
  API (`galaxy-dev-event-hub`, TMF688 v4 base path), contract
  `contracts/openapi/event-hub.yaml` + the platform envelope contract
  `contracts/asyncapi/event-hub.yaml`.
  - TMF688 hub/listener registration (`POST /hub`, list/get, `DELETE
    /hub/{id}`): pinned query grammar (5 keys, exact match, value ≤256 /
    query ≤2048) and callback pin (`sqs:<consumerId>`; `https:` rejected —
    no SSRF surface); idempotent (`Idempotency-Key`), one-active-per-
    consumer (race-safe DB guard), `409 AlreadyRegistered` on duplicates.
  - Hub-boundary publish (ADR-0001, `POST /publish`): the only write path to
    the `galaxy-events` bus — CloudEvents 1.0 envelope validation (size
    bounds, naming, required `correlationid`, order-scoped `orderid`,
    consistency, boundary secrets guard) with the missing field named in
    every rejection; publishing M2M clients bound to their source component
    (D10 — unbound source → fail-closed 403).
  - Per-registration delivery provisioning (ADR-0002): SQS queue (4-day
    retention) + DLQ (14-day, `maxReceiveCount` 5) + bus rule with the
    deterministic per-consumer name; `owner=event-hub` ownership tags gate
    queue deletion on unregister (pre-provisioned queues left to their
    owning stack; dead-letter policy verified, `ConsumerQueueMissingDeadLetter`).
  - Dead-letter list/inspect/redrive (the operations-cockpit surface): live
    DLQ view, SQS `MessageId` redrive key, append-only audit
    (`event_redrive_audit` — operator, time, message id, outcome); unknown
    message → 404; operational rule: redrive within 7 days (TM-07 dedupe TTL).
  - Outbox sweeper: scheduled (`rate(1 minute)`) recovery of unpublished
    outbox rows across the `GALAXY_OUTBOX_TABLES` registry (D9), 60 s bounded
    delay, quarantine after 5 failed attempts (`event_sweep_state`) with the
    `galaxy-dev-eventhub-sweeper-publish-failures` alarm.
  - Auth from day one: handler-side Cognito JWT + fail-closed Cedar (seven
    operator actions under `GalaxyIdentity::Action`, `eventOperator` role);
    internal Lambdas (demo pair, sweeper) have no public surface (TM-02).
  - Infrastructure: `Galaxy-dev-EventHub` (custom bus, `galaxy-event-dedupe`
    + `galaxy-event-demo-faults` tables, hub API with explicit stage
    throttle, sweeper + schedule, demo publisher/consumer pair with the
    pre-provisioned queue + DLQ + ESM, DSQL migrations + seed custom
    resources, additive Cedar policies).
  - `galaxy_common.events.HubPublisher` (additive py-common surface)
    implementing the `Publisher` protocol — the outbox → publish → sweep
    contract; `assert_no_secrets` gains the `skip_bare_token_for` controlled-
    identifier exemption (board m-0030/m-0031).
  - Act-4 demo script `scripts/demo-event-hub.py` (register → publish →
    deliver → poison → dead-letter → fix → redrive → dedupe skip → sweeper
    recovery → 401/403 proofs); `scripts/smoke-test.mjs` gains the
    unauthenticated-hub 401 probe.
  - Docs: `services/event-hub/README.md`,
    `packages/py-common/README.md` (HubPublisher + outbox → publish → sweep),
    `docs/demo/add-event-hub.md`, `docs/runbooks/deploy-dev.md` (§3d deploy,
    §5 event-hub teardown).

## add-identity-access (2026-12-04)

### Added

- **identity-access** (§2.1 capability): the platform's single identity and
  authorization service — one HTTP API (`galaxy-dev-identity`), TMF630-
  conformant, contract `contracts/openapi/identity-access.yaml`.
  - User sign-in through the authorization-code + PKCE flow (Cognito hosted
    UI, S256); machine-to-machine tokens via the client-credentials grant,
    with the client secret living only in Secrets Manager.
  - Platform-wide authentication, enforced handler-side so rejections keep
    the TMF `Error` body (401 reasons `MissingToken`/`InvalidToken`/
    `ExpiredToken`/`InvalidTokenType`/`InvalidAudience`); the health probe
    stays an unauthenticated bounded liveness probe, now reporting an opaque
    build identifier instead of a git SHA.
  - Fail-closed authorization through Verified Permissions (Cedar): deny →
    TMF 403, policy-service unavailable → TMF 503, both audited; even an
    audit-write failure keeps the request denied.
  - TMF672-shaped admin management (admin-only): `role`, `userRole`,
    `user` (list/get/deactivate) and the Galaxy-extended
    `customerAssignment` (PM-to-customer scoping, effective for the very next
    policy decision — no redeploy); idempotent commands (`Idempotency-Key`).
  - Customer-scoped demonstration collection (`demoCustomer`,
    `demoCustomerRecord`) with PM row filtering by assignment before
    serialization.
  - Audit trail (`auditEntry`, admin-only, append-only by convention):
    same-transaction entries for role/assignment/user changes plus
    `denied`/`failed` entries from the decision helper.
  - Infrastructure: `Galaxy-dev-Foundation` (shared DSQL cluster,
    `galaxy-idempotency` table) and `Galaxy-dev-Identity` (user pool, PKCE +
    M2M clients, Cedar policy store, HTTP API, migration and seed custom
    resources — migrations apply before seed at deploy).
  - `galaxy_common.auth` and `galaxy_common.policy` (additive py-common
    surface); `tmf_handler` authentication is now required-by-default
    (`auth=AuthConfig(...)` or `exempt=True`, else construction fails).
  - Act-3 demo script `scripts/demo-identity-access.py` (PKCE sign-in,
    scoped collection, 403, live assignment flip, M2M call).
  - Docs: `services/identity-access/README.md`,
    `packages/py-common/README.md` (auth/policy surface + auth contract),
    `docs/demo/add-identity-access.md`, `docs/runbooks/deploy-dev.md`
    (identity migrations-before-seed, identity/Foundation teardown, demo
    state reset).

## add-py-common-library (2026-12-04)

### Added

- **py-common** (shared platform library, not a §2.1 capability):
  - `galaxy_common` (`packages/py-common`): correlation-aware structured
    logging (correlation inherited/generated/validated, propagated across
    asynchronous boundaries), TMF630 base resource and error models with the
    standard status mapping and a contained TMF-shaped 500, Aurora DSQL access
    with bounded jittered OCC retry and a migration runner, transactional
    outbox with the CloudEvents 1.0 / TMF688 envelope
    (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid`
    extensions), idempotent command handling (`Idempotency-Key` or natural
    key, principal-scoped, at-most-once side effects including concurrent
    duplicates), and secret hygiene (redaction filter + fail-closed payload
    guard).
  - `tmf_handler` factory: one decorator wires correlation, idempotency, TMF
    error mapping and contained 500 into every component handler.
  - `galaxy_common.testing`: test-only fakes (TM-05) — `FakeExecutor`,
    `InMemoryPublisher`, `make_api_event`, log-capture helpers and
    idempotency-table fixtures.
  - Sample handler (`services/sample-handler`): executable documentation of
    the conventions end to end (test-only scaffolding, not deployed).
  - Docs: `packages/py-common/README.md`,
    `services/sample-handler/README.md`,
    `docs/demo/add-py-common-library.md`.

## add-platform-baseline (2026-12-04)

### Added

- **Platform baseline** (shared platform infrastructure, no §2.1 capability):
  - CDK app (`infra/`) deploying to the dev environment in us-east-2:
    `Galaxy-dev-Baseline` stack with a health workload (API Gateway HTTP API
    → Python 3.13 arm64 Lambda), synth-time region-confinement and
    required-tags aspects, cdk-nag compliance gate, mandatory
    `project`/`env`/`component` tagging.
  - Health endpoint (`services/health`, `GET /health`, contract
    `contracts/openapi/health.yaml`): liveness probe returning
    `{"status":"ok","version":<git-sha>}`; the smoke-test target.
  - One-command repository tooling: uv workspace (Python) + npm workspaces
    (TypeScript) with glob auto-discovery; root `lint` / `typecheck` /
    `test` / `check` / `infra:check` / `smoke` scripts.
  - Post-deploy smoke test (`scripts/smoke-test.mjs`): polls the health
    endpoint until the contract is satisfied; the deploy gate.
  - Docs: `infra/README.md`, `services/health/README.md`, root `README.md`
    tooling section, `docs/runbooks/deploy-dev.md`,
    `docs/demo/add-platform-baseline.md`.