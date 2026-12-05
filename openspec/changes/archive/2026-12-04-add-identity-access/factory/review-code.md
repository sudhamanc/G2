# Code review: add-identity-access

Verdict: **CHANGES_REQUESTED**
Reviewer: code-reviewer · 2026-12-04 · branch `change/add-identity-access` @ `b9b632a`

## Summary

The change delivers the platform's identity and authorization service closely
following the revised design: handler-side JWT authentication with the full
TM-01 chain (RS256 pinning, `token_use == "access"`, deterministic
`sub == client_id` kind rule), required-by-default auth in `tmf_handler`
(TM-02), the fail-closed `galaxy_common.policy.authorize` decision path with
deny/503 audit (TM-05), principal-scoped idempotency bound to the verified
caller, the TM-04 merge-patch allowlist, the TM-08 JWKS refetch bound, seven
one-statement DSQL migrations with async indexes, the Cedar policy store, the
M2M-provisioning and seed custom resources (secrets never leaving Secrets
Manager), the opaque build version, and the Act-3 demo/smoke scripts. The
security-relevant code paths I traced (auth pinning, fail-closed mapping,
IDOR two-layer control, audit-write-failure-stays-denied) are implemented as
designed, and the unit suites are strong (behavior-asserting, error paths
covered, no skips/xfails in the unit surface).

However, the review found **two blockers** that make the deployed system
non-functional as designed, both in the deploy path:

1. **Nothing applies the `identity_*` migrations at deploy.** The seed custom
   resource runs during `cdk deploy` and inserts into tables that no deployed
   artifact creates — the identity stack deploy fails (or the API 500s).
2. **The seed never adds the seeded users to the `admin` /
   `customerProjectManager` groups and never activates them for direct
   sign-in.** Without `cognito:groups` claims, every Cedar policy that keys on
   roles denies — the Act-3 demo, the integration suite and the sign-in
   scenarios cannot work against the deployed pool.

Plus **four majors**: the idempotency gateway persists error responses
(a transient 503 poisons the key for 24 h), every response `href`/`Location`
is built from the PascalCase `@type` and therefore points at a route that does
not exist, the `DemoCustomer` resource identity deviates from its contract
(uuid vs customer key; the contract-documented `GET /demoCustomer/{key}`
404s), and the identity Lambda's IAM role lacks `cognito-idp:DeleteGroup`
which `PATCH /role/{id}` rename calls — the rename 500s at runtime.

Six minors and three nits follow. Known/accepted items from the handoff
(contract exclusions, cdk-nag suppressions, SR-01..03, TM-01, RC-10) were not
re-reported.

## Findings

### ICA-01 — blocker — seed never grants group membership or activates the seeded users

- **File:** `infra/lambda/seed/src/galaxy_seed/seed.py:70-121` (`run_seed`),
  `:141-189` (`_get_or_create_user`); `infra/lib/identity-stack.ts:232-255`
  (seed IAM policy)
- **Problem:** `run_seed` creates the `admin` and `customerProjectManager`
  groups and the `galaxy-admin` / `galaxy-pm` users, but never calls
  `admin_add_user_to_group` (the seed's `CognitoClient` protocol and the seed
  Lambda's IAM policy do not include it at all), and never activates the users
  for direct sign-in — `admin_create_user(TemporaryPassword=…,
  MessageAction="SUPPRESS")` leaves them in `FORCE_CHANGE_PASSWORD` status.
  The design (LLD › Cognito resources) explicitly requires users "activated
  for direct sign-in via the Cognito admin API (exact AdminCreateUser →
  password/status activation call sequence verified at build time)", and the
  design's sequence diagram shows the PM's token carrying
  `cognito:groups=[customerProjectManager]`.
- **Why it matters:** without group membership the access tokens carry no
  `cognito:groups` claim, so `adminFullAccess`, `pmReadDemoCollection` and
  `pmReadAssignedDemoRecord` (all keyed on `principal.roles`) deny everyone:
  the demo's PM collection query returns 403 instead of customer-a's records,
  the admin assignment flip returns 403, and Act 3 fails at step 2. Without
  activation, hosted-UI/SRP sign-in hits the forced-password-change challenge,
  so scenarios 1–4 and the e2e/integration sign-in tests cannot run as
  designed — and `tests/integration/conftest.py` *skips* when sign-in fails,
  so the suite would silently pass while the deployed environment is broken.
  This is the change's core demo deliverable.
- **Suggested fix:** extend the seed to (a) add `galaxy-admin` to `admin` and
  `galaxy-pm` to `customerProjectManager` (get-or-create: list group members
  or tolerate the already-member error), and (b) activate both users for
  direct sign-in (verify the exact `AdminCreateUser` → activation call
  sequence against current Cognito docs, as the design requires — e.g.
  `AdminSetUserPassword(Permanent=true)` or the documented status-activation
  step). Extend the seed's `CognitoClient` protocol and the seed Lambda's IAM
  policy (`cognito-idp:AdminAddUserToGroup`, plus the activation action) to
  match, and add unit tests proving re-runs create no duplicate memberships.
- **Owner:** devops-engineer

### ICA-02 — blocker — no mechanism applies the `identity_*` migrations at deploy; the seed runs against tables that do not exist

- **File:** `services/identity-access/migrations/*.sql` (12 files);
  `infra/lambda/seed/src/galaxy_seed/store.py:79-131` (inserts only);
  `infra/lib/identity-stack.ts:256-267` (seed custom resource);
  `docs/runbooks/deploy-dev.md` (no migration step)
- **Problem:** the design says migrations are "applied by
  `galaxy_common.db.migrate` at deploy (the first real use)" and the build
  notes warn "migrations must be applied before the seed runs (the seed writes
  `identity_*` rows but does not create tables)" — but **no artifact performs
  the migration**: the identity stack has no migration Lambda/custom resource,
  the seed Lambda does not depend on `galaxy-common` (its `pyproject.toml` has
  no such dependency) and never calls `migrate`, no script runs it, and the
  deploy runbook has no step. The seed custom resource is CFN-invoked *during*
  `cdk deploy`, so even a manual post-deploy migration step is too late.
- **Why it matters:** on `cdk deploy Galaxy-dev-Identity`, the seed's first
  DSQL insert hits a missing `identity_demo_customer` table → the custom
  resource fails → the stack rolls back. Even if the seed were skipped, every
  handler 500s (`relation … does not exist`). Task 9.2's verify criteria
  cannot be met as implemented.
- **Suggested fix:** add the mechanism — options, in order of preference:
  (a) a small migration custom-resource Lambda in the identity stack that runs
  `galaxy_common.db.migrate` over the bundled `services/identity-access/migrations`
  directory, with the seed custom resource given an explicit CFN dependency on
  it; or (b) have the seed apply migrations before seeding (requires adding
  the `galaxy-common` workspace dependency to the seed package and the
  migrations files to its asset). Whichever is chosen, record it in the deploy
  runbook and prove it in the 9.2 deploy (fresh cluster → deploy → tables
  exist → seed succeeds → re-deploy "no changes").
- **Owner:** devops-engineer (factory to confirm the mechanism choice; the
  design named the tool but not the deploy-time wiring)

### ICA-03 — major — the idempotency gateway persists error responses; a transient failure poisons the key for 24 h

- **File:** `packages/py-common/src/galaxy_common/handler.py:208-214`
  (`_execute` catches `TmfApiError` and returns an error proxy response),
  with `packages/py-common/src/galaxy_common/idempotency.py:229-236`
- **Problem:** `_execute` converts every `TmfApiError` (400/401/403/404/409/503)
  into a *normal return value*, so Powertools' `@idempotent` persists it as a
  COMPLETE record (24 h TTL) and replays it on duplicate submissions. Only
  *uncaught* exceptions clear the record (the `SecretLeakError` path relies on
  this). Consequences: a command that fails validation with key K consumes K —
  the client fixes the payload, resubmits with K, and gets the stale 400; a
  **transient fail-closed 503** (VP outage) with key K is replayed for 24 h
  even after the policy service recovers, so the command can never execute
  with that key.
- **Why it matters:** this is the platform idempotency convention every later
  component copies (AGENTS.md §8.2: "duplicate submissions return the original
  result" — for results; standard idempotency semantics persist successes only
  so clients can safely retry with the same key). The py-common spec's
  scenarios only cover successful processing, so this is not a spec violation
  per se, but it is a reliability defect that will bite the first transient
  downstream failure in dev.
- **Suggested fix:** let `TmfApiError` propagate through the decorator instead
  of converting it inside `_execute` — the outer handler already catches
  `TmfApiError` from `gateway.execute` and maps it (handler.py:272-274), and
  Powertools deletes the IN_PROGRESS record on any exception, so the key is
  not consumed and the client can retry with the same key. Add a gateway-level
  test: a command whose core raises `TmfApiError` → the error response is
  returned **and no COMPLETE record is persisted** (a retry with the same key
  re-executes).
- **Owner:** backend-developer

### ICA-04 — major — every response `href`/`Location` is built from the PascalCase `@type` and points at a route that does not exist

- **File:** `services/identity-access/src/identity_access/tmf_helpers.py:67-78`
  (`resource()` builds `href = f"{API_BASE_PATH}/{type_name}/{resource_id}"`)
- **Problem:** the deployed routes and the contract's examples use the
  lowercase resource segment (`/tmf-api/identityAccessManagement/v1/role/{id}`,
  `/userRole/{id}`, `/user/{id}`, `/customerAssignment/{id}`,
  `/auditEntry/{id}`, `/demoCustomer/{id}`, `/demoCustomerRecord/{id}` —
  contract examples at identity-access.yaml:98, 301-309, 591-598, 792,
  870-875, 962), but `resource()` receives the `@type` (`Role`, `UserRole`,
  `User`, `CustomerAssignment`, `AuditEntry`, `DemoCustomer`,
  `DemoCustomerRecord`) and builds the href from it. Every `href` in every
  response body — and every `Location` header on the 201s (roles.py:173,
  user_roles.py:186, assignments.py:185) — is therefore a dead link
  (`GET /v1/Role/{id}` matches no route; API Gateway answers its own 404).
  The unit tests only assert `Location == body["href"]` (self-consistency), so
  the defect is invisible to them.
- **Why it matters:** TMF630 requires `href` to be the unique URI used to
  access the resource; a client (or the demo) following any href gets a 404.
  This is systematic across all seven resources and is exactly the kind of
  contract drift §8.1 exists to prevent.
- **Suggested fix:** give `resource()` the route segment explicitly (e.g. a
  `path_segment` argument, or a module-level `@type → segment` map in
  `tmf_helpers`) and use it for the href; keep `@type` as the PascalCase type
  name. Update the unit tests to assert the href against the actual route
  shape (e.g. `href.startswith(f"{API_BASE_PATH}/role/")` for a Role).
- **Owner:** backend-developer

### ICA-05 — major — `DemoCustomer` identity deviates from its contract: uuid instead of customer key; the contract-documented GET 404s

- **File:** `services/identity-access/src/identity_access/demo.py:57-63,
  77-79, 136-151`; contract `contracts/openapi/identity-access.yaml:1620-1650`
  (`DemoCustomer.id`: "The customer key (for example `customer-a`)"),
  `:1119-1125` (`DemoCustomerId`: "The demo-customer key (for example
  `customer-a`)"), examples `:868-876`
- **Problem:** the contract defines `DemoCustomer.id` as the customer key and
  `GET /demoCustomer/{id}` as "the demo customer with the given key"
  (example: `id: "customer-a"`, `href: …/demoCustomer/customer-a`). The
  handler instead uses the internal uuid PK as `id` (`_row_to_customer` passes
  `str(row[0])`), builds the href from it, and `get_demo_customer` runs
  `uuid_or_404(path_id(...))` — so the contract-documented
  `GET /demoCustomer/customer-a` returns **404**, and the list response's
  `id` (a uuid) contradicts the contract's examples. The contract suite does
  not catch this because 404 is a documented response for the operation.
- **Why it matters:** the contract is the deliverable every later component
  references; a resource whose documented identifier does not resolve breaks
  TMF630 `id`/`href` identity and will confuse the demo and any client built
  from the contract.
- **Suggested fix:** align the code with the contract (the contract is the
  more sensible shape here — the key is the natural identifier used in
  assignments and Cedar context): use `customer_key` as the resource `id`
  (and href) for `DemoCustomer`, and look up by key in `get_demo_customer`
  (drop `uuid_or_404` for this resource). If the uuid shape is preferred
  instead, the contract must change — but that is a contract revision, not a
  code tweak; pick one and make them agree.
- **Owner:** backend-developer

### ICA-06 — major — the identity Lambda's IAM role lacks `cognito-idp:DeleteGroup`, which the role-rename path calls; `PATCH /role/{id}` with a name change 500s

- **File:** `infra/lib/identity-stack.ts:317-329` (identity function Cognito
  policy: `AdminDisableUser`, `ListGroups`, `CreateGroup`,
  `AdminAddUserToGroup`, `AdminRemoveUserFromGroup`, `ListUsers`,
  `AdminGetUser`, `AdminCreateUser` — no `DeleteGroup`);
  `services/identity-access/src/identity_access/roles.py:219-226`
  (`patch_role` rename calls `cognito.delete_group(old_name)`)
- **Problem:** renaming a non-system role via `PATCH /role/{id}` creates the
  new group, re-adds members, then deletes the old group — but the execution
  role has no `cognito-idp:DeleteGroup` grant. At runtime the call raises
  `AccessDenied`; `map_exception` does not map it (not a throttle/timeout
  code), so the handler returns a contained **500** — after the DSQL row was
  already renamed (see ICA-10). The operation documented in the contract
  cannot succeed in the deployed environment.
- **Why it matters:** a contract operation fails deterministically at runtime;
  the failure mode (500 after a committed DSQL change) leaves DSQL and Cognito
  divergent.
- **Suggested fix:** add `cognito-idp:DeleteGroup` to the identity function's
  Cognito policy statement (scoped to the pool ARN, as the others are). While
  there, consider dropping the unused grants (ICA-11).
- **Owner:** devops-engineer

### ICA-07 — minor — a PM's `customer=` filter is silently ignored when the PM is assigned to more than one customer

- **File:** `services/identity-access/src/identity_access/demo.py:175-183`
- **Problem:** in `list_demo_customer_record`, when row filtering applies (a
  PM), the `customer` query parameter is only checked for *unassigned* (→403);
  the item list is then filtered to **all** assigned customers. The second
  filter branch (`items == customer_filter`) runs only when row filtering does
  **not** apply (admin/M2M). So a PM assigned to both customer-a and
  customer-b who queries `?customer=customer-a` gets both customers' records —
  the documented filter ("Filter by customer key", contract :937-944) is
  ignored. No data beyond the caller's entitlement leaks, but the behavior
  contradicts the contract. The unit suite only tests the filter with a
  single-customer PM (`test_pm_customer_filter_on_assigned_customer_ok`), so
  the gap is invisible.
- **Why it matters:** contract conformance; a client filtering by customer
  gets unexpected extra rows.
- **Suggested fix:** in the PM branch, after the assigned-customer filter,
  also narrow by `customer_filter` when present (it is guaranteed assigned at
  that point). Add a unit test with a PM assigned to both customers.
- **Owner:** backend-developer

### ICA-08 — minor — `adminFullAccess` references `principal.roles`, which `Client` principals do not have; M2M decisions risk a VP evaluation error (fail-closed 503 instead of the demo's allow)

- **File:** `infra/lib/identity-stack.ts:149-150` (policy text; same text in
  design.md › Cedar policies)
- **Problem:** `adminFullAccess` is `permit(principal, action, resource) when
  { principal.roles.contains("admin") }` and applies to **all** principal
  types. For an M2M request the principal is a `Client` entity with no
  `roles` attribute (the helper passes no inline entity for clients,
  policy.py:244-255), and Cedar attribute access on an entity lacking the
  attribute is an evaluation error — with validation mode OFF this surfaces as
  a VP error at decision time, which the helper maps to a fail-closed 503.
  The design's recorded fallback ("carry `roles` in the request context") does
  not by itself fix this policy, because the problem is the policy referencing
  an attribute the principal type lacks, not attribute resolution.
- **Why it matters:** the M2M scenario (spec scenario 5, the demo's final
  step) depends on an M2M request being ALLOWed; if the policy errors, M2M
  calls 503. The deploy smoke (9.3) is flagged to prove each decision, but the
  fix is cheap and should land before deploy rather than be discovered there.
- **Suggested fix:** guard the policy on the principal type so the attribute
  is only accessed for users — Cedar short-circuits `&&`:
  `permit(principal, action, resource) when { principal is User &&
  principal.roles.contains("admin") };` — in both the stack and the design's
  policy text. (Alternatively verify against current VP docs at deploy smoke
  and keep as-is if evaluation is proven tolerant — but the guard is strictly
  safer.)
- **Owner:** devops-engineer (stack text; technical-designer to sync design.md)

### ICA-09 — minor — list operations do unbounded full-table scans with in-memory filtering/paging; the audit trail (keep-all) is the worst case

- **File:** `services/identity-access/src/identity_access/audit_entries.py:118-146`;
  `demo.py:169-173`; `user_roles.py:112-122`; `assignments.py:115-125`;
  `users.py:111-117`
- **Problem:** every list operation selects the whole table and filters,
  sorts and pages in Python. The design's data model created typed filter
  columns and async indexes (0008–0012) precisely so these push down to SQL;
  `roles.list_role` does it right (SQL `ORDER BY name LIMIT/OFFSET` + COUNT).
  The audit table is keep-all (no TTL) and grows with every denied request, so
  `GET /auditEntry` degrades first; the demo-record scan also re-reads rows the
  caller may not see.
- **Why it matters:** AGENTS.md review criterion "no unbounded scans". At
  showcase volumes it works, but the audit trail is the one table that grows
  without bound by design.
- **Suggested fix:** push filters/paging into parameterized SQL for at least
  `auditEntry` (typed `actor`/`action`/`outcome` columns + `created_at` window
  + `ORDER BY created_at DESC LIMIT/OFFSET`, using indexes 0010/0011) and
  `demoCustomerRecord` (`WHERE customer_key = ANY(%s)` per the design's
  filtering approach, index 0012). The others can follow the same pattern when
  their data grows; record the deferral.
- **Owner:** backend-developer

### ICA-10 — minor — role create/rename commit DSQL before the Cognito group operations; a Cognito failure leaves DSQL and the directory divergent

- **File:** `services/identity-access/src/identity_access/roles.py:159-173`
  (create: insert + audit committed, then `create_group`), `:211-226` (rename:
  DSQL rename committed, then create-new/re-add-members/delete-old)
- **Problem:** the DSQL transaction commits before the Cognito group work. If
  the Cognito call fails (e.g. the missing `DeleteGroup` grant, ICA-06, or a
  transient error), the API returns 500 but the role row is already renamed —
  and for a rename, members may be split across the old and new groups. The
  code comment acknowledges the create case ("DSQL row is the source of truth
  and is already committed"); the rename case is worse because it is
  multi-step.
- **Why it matters:** state divergence between the TMF record and the
  directory (the enforcement source) with no reconciliation path; the next
  create with the same name hits the unique constraint (409) while the group
  state is inconsistent.
- **Suggested fix:** order the operations directory-first where possible
  (create the group, then commit the DSQL row; on DSQL failure, leave the
  get-or-create group — harmless), and for rename do the Cognito steps in an
  order whose failure is recoverable (create new group → re-add members →
  delete old group, with the DSQL rename committed only after the members are
  re-added, or add a compensating step). At minimum, document the divergence
  window and the manual reconciliation in the runbook.
- **Owner:** backend-developer

### ICA-11 — minor — the identity Lambda's Cognito grants exceed what the handlers use

- **File:** `infra/lib/identity-stack.ts:317-329`
- **Problem:** the identity function is granted `AdminCreateUser`, `ListUsers`
  and `AdminGetUser`, but the handlers only call `AdminDisableUser` and the
  group operations (`cognito.py`). The design's IAM section lists "Cognito
  admin ops (`AdminDisableUser`, group/user management) scoped to the pool" —
  user *creation* is the seed's job, not the API's.
- **Why it matters:** least privilege (§8.6); an unused `AdminCreateUser`
  grant on a public-facing API's execution role is exactly the kind of
  over-grant the security review flags.
- **Suggested fix:** drop `AdminCreateUser`, `ListUsers`, `AdminGetUser` from
  the identity function's policy (keep them on the seed function, which uses
  them); add `DeleteGroup` per ICA-06.
- **Owner:** devops-engineer

### ICA-12 — minor — deploy-stage verification: confirm DSQL accepts the `galaxy` IAM database user

- **File:** `infra/lib/identity-stack.ts:294` (`GALAXY_DSQL_USER: 'galaxy'`);
  `packages/py-common/src/galaxy_common/db.py:79-80` (default user `galaxy`)
- **Problem:** every data-accessing Lambda connects as database user `galaxy`.
  Aurora DSQL has historically supported only the `admin` database user with
  IAM auth; if the cluster rejects `galaxy`, every DSQL call fails at deploy
  smoke (and the seed fails during deploy, compounding ICA-02). This is a
  design-level configuration (design › Configuration table), so it is not a
  code defect — but nothing in the build has exercised it yet.
- **Why it matters:** a wrong username fails the entire data path at deploy;
  better to verify at 9.1/9.2 preflight than discover it mid-deploy.
- **Suggested fix:** at deploy preflight (9.1), verify the connection as
  `galaxy` against the fresh cluster (or switch `GALAXY_DSQL_USER` to the
  supported user and record the change); add the check to the deploy runbook.
- **Owner:** devops-engineer

### ICA-13 — nit — a GET carrying an `Idempotency-Key` header is persisted and replayed for 24 h (stale reads)

- **File:** `services/identity-access/src/identity_access/demo.py:238-249`
  (and every read handler: `IdempotencySpec(required=False)` on GET-only
  resources); `packages/py-common/src/galaxy_common/idempotency.py:102-124`
- **Problem:** read handlers pass `IdempotencySpec(required=False)`, but the
  gateway resolves the key from the header regardless of method — a GET that
  carries an `Idempotency-Key` header is executed under `@idempotent` and its
  response replayed for 24 h, serving stale data. The contract documents the
  header on commands only.
- **Suggested fix:** in `IdempotencyGateway.execute`, skip idempotency for
  non-command methods (GET/HEAD/OPTIONS) — run the undecorated core — or drop
  `IdempotencySpec` from read-only handlers.
- **Owner:** backend-developer

### ICA-14 — nit — `_shape` mixes lower-cased header keys with a mixed-case `X-Correlation-Id`

- **File:** `packages/py-common/src/galaxy_common/handler.py:303-317`
- **Problem:** `_shape` lower-cases every business header key but then sets
  `"X-Correlation-Id"` in mixed case, so the response headers dict carries two
  casing conventions. Harmless (API Gateway v2 is case-insensitive) but
  inconsistent.
- **Suggested fix:** set the canonical header lower-cased (`x-correlation-id`)
  like the others, or keep all keys mixed-case; one convention.
- **Owner:** backend-developer

### ICA-15 — nit — the seed's read helper runs outside an explicit transaction

- **File:** `infra/lambda/seed/src/galaxy_seed/store.py:66-70` (`_fetchone`)
- **Problem:** `_fetchone` executes a SELECT without `conn.transaction()`;
  with the connector's default `autocommit=False` (psycopg3 autobegin) this
  leaves an open read transaction on the cached connection until the next
  `_execute` commits. Harmless for correctness but inconsistent with the
  write path and with `galaxy_common.db`'s explicit-transaction convention
  (review-code-2 in the py-common review).
- **Suggested fix:** wrap the read in `with conn.transaction():` as
  `_execute` does.
- **Owner:** devops-engineer

## What was done well

- **The security-critical paths are implemented exactly as the revised design
  specifies:** RS256 algorithm pinning with an explicit `algorithms` list,
  `token_use == "access"`, the deterministic `sub == client_id` kind rule
  (never keyed on absent `cognito:groups`), the TM-08 JWKS refetch bound,
  required-by-default auth failing at handler *construction*, the fail-closed
  VP mapping with no retry, and TM-05 (audit-write failure propagates as a
  contained 500 and the request stays denied — verified in policy.py:316-332).
- **The two-layer IDOR control is real:** collection decisions + handler row
  filtering on the typed `customer_key` column, per-item decisions with
  `targetCustomer` from DSQL at decision time, and a 403 (not an empty 200)
  for a PM filtering by an unassigned customer — with the filtering applied
  before serialization, as the threat model required.
- **Secret hygiene holds end to end:** the M2M provisioner and seed never
  return secret values to CFN, run redaction on their log path and
  `assert_no_secrets` on their CFN responses; the idempotency store guards
  both body and headers; the test-1 URL-pattern narrowing is documented and
  fail-closed in the safe direction.
- **DSQL discipline:** one statement per migration file, `CREATE INDEX ASYNC`
  split into its own files with `sys.wait_for_job` waiting, parameterized SQL
  everywhere, attribute-based OCC retryability, no `jsonb` filtering.
- **Test quality:** unit tests assert behavior (side-effect counts, stored
  bodies, decision contexts, audit entries), cover error paths, and show no
  signs of being written to pass; the contract harness found four real defect
  categories (D-1..D-4) and all were fixed with regression tests.

## Re-review note

On the next dispatch, verify ICA-01..ICA-06 are fixed (the two blockers and
four majors), re-check the seed's re-run idempotency after the group-membership
change, and review only the new diff plus what it touches. ICA-07..ICA-15 are
follow-ups and do not block PASS on their own.

```handoff
status: CHANGES_REQUESTED
change: add-identity-access
stage: review-code
agent: code-reviewer
summary: Full code review of add-identity-access against specs, design, contracts and AGENTS.md §8. The security-critical paths (TM-01 auth chain, TM-02 required-by-default auth, fail-closed policy decisions, TM-04 PATCH allowlist, TM-05 audit-failure-stays-denied, principal-scoped idempotency, two-layer IDOR control, secret hygiene) are implemented as designed and the unit tests are strong. Two blockers make the deployed system non-functional: nothing applies the identity_* migrations at deploy (the seed custom resource inserts into tables that do not exist, failing the stack deploy), and the seed never adds the seeded users to the admin/customerProjectManager groups nor activates them for sign-in (no cognito:groups claim, so every role-keyed Cedar policy denies — the Act-3 demo and integration scenarios cannot work). Four majors: the idempotency gateway persists error responses (a transient 503 poisons the key for 24 h), every href/Location is built from the PascalCase @type and points at a nonexistent route, DemoCustomer identity deviates from its contract (uuid vs customer key; the documented GET 404s), and the identity Lambda lacks cognito-idp:DeleteGroup which the role-rename path calls (PATCH rename 500s). Six minors and three nits follow.
artifacts:
  - openspec/changes/add-identity-access/factory/review-code.md
issues:
  - id: ICA-01
    severity: blocker
    owner: devops-engineer
    detail: Seed never grants group membership (no admin_add_user_to_group; protocol + IAM lack it) and never activates the seeded users for direct sign-in (TemporaryPassword+SUPPRESS leaves FORCE_CHANGE_PASSWORD). Without cognito:groups every role-keyed Cedar policy denies — Act-3 demo and integration scenarios fail; integration conftest skips on sign-in failure, hiding it. Extend seed + protocol + IAM; add re-run tests.
  - id: ICA-02
    severity: blocker
    owner: devops-engineer
    detail: No mechanism applies services/identity-access/migrations at deploy — the seed custom resource runs during cdk deploy and inserts into tables nothing creates, so the identity stack deploy fails. Add a migration custom resource ordered before the seed (or have the seed migrate first, adding the galaxy-common dependency), record it in the deploy runbook, prove it at 9.2.
  - id: ICA-03
    severity: major
    owner: backend-developer
    detail: handler.py _execute converts TmfApiError into a normal return, so @idempotent persists 4xx/5xx responses for 24 h — a transient fail-closed 503 or a 400 poisons the Idempotency-Key (retries replay the stale error; the command never executes). Let TmfApiError propagate through the decorator (the outer handler already maps it; the record is cleared on exception) and add a gateway-level test.
  - id: ICA-04
    severity: major
    owner: backend-developer
    detail: tmf_helpers.resource() builds href/Location from the PascalCase @type (/v1/Role/{id}, /v1/DemoCustomer/{id}...) but the deployed routes and contract examples use the lowercase segment (/role/{id}, /demoCustomer/{id}) — every href and Location in every response is a dead link. Pass the route segment explicitly and assert hrefs against the real route shape in tests.
  - id: ICA-05
    severity: major
    owner: backend-developer
    detail: DemoCustomer.id is the internal uuid in code but the contract defines it as the customer key and GET /demoCustomer/{key} as the documented lookup — the contract-documented request 404s (uuid_or_404) and list ids contradict the contract examples. Align code with the contract (id = customer_key, lookup by key) or revise the contract deliberately.
  - id: ICA-06
    severity: major
    owner: devops-engineer
    detail: The identity Lambda's Cognito policy lacks cognito-idp:DeleteGroup, but roles.patch_role rename calls delete_group — the rename raises AccessDenied and 500s at runtime after the DSQL rename committed. Add DeleteGroup to the pool-scoped statement.
  - id: ICA-07
    severity: minor
    owner: backend-developer
    detail: demo.py list_demo_customer_record ignores the customer= filter for a PM assigned to multiple customers (filter branch only applies when row filtering does not) — contract says "Filter by customer key". Narrow by the filter in the PM branch; add a two-customer PM test.
  - id: ICA-08
    severity: minor
    owner: devops-engineer
    detail: adminFullAccess references principal.roles, which Client principals lack — M2M decisions risk a Cedar evaluation error mapped to a fail-closed 503 instead of the demo's allow. Guard with `principal is User && principal.roles.contains("admin")` in the stack (and sync design.md); the recorded context-roles fallback does not cover this policy.
  - id: ICA-09
    severity: minor
    owner: backend-developer
    detail: List operations do unbounded full-table scans with in-memory filtering/paging; the keep-all audit trail degrades first. Push filters/paging into parameterized SQL (auditEntry via indexes 0010/0011; demoCustomerRecord via WHERE customer_key = ANY(%s), index 0012) at least for those two; record deferral for the rest.
  - id: ICA-10
    severity: minor
    owner: backend-developer
    detail: Role create/rename commit DSQL before the Cognito group operations; a Cognito failure leaves DSQL and the directory divergent (rename can split members across groups). Order directory-first where possible or add compensation; document the divergence window.
  - id: ICA-11
    severity: minor
    owner: devops-engineer
    detail: The identity Lambda is granted AdminCreateUser/ListUsers/AdminGetUser which no handler uses (user creation is the seed's job) — drop them from the API's pool-scoped statement (least privilege, §8.6).
  - id: ICA-12
    severity: minor
    owner: devops-engineer
    detail: Deploy-stage verification: confirm DSQL accepts the `galaxy` IAM database user (historically admin-only) at 9.1 preflight, or switch GALAXY_DSQL_USER and record it; a wrong username fails the whole data path at deploy.
  - id: ICA-13
    severity: nit
    owner: backend-developer
    detail: A GET carrying an Idempotency-Key header is persisted and replayed for 24 h (stale reads) because the gateway resolves the header regardless of method. Skip idempotency for non-command methods or drop IdempotencySpec from read-only handlers.
  - id: ICA-14
    severity: nit
    owner: backend-developer
    detail: handler.py _shape lower-cases business header keys but sets X-Correlation-Id mixed-case — pick one casing convention.
  - id: ICA-15
    severity: nit
    owner: devops-engineer
    detail: seed store.py _fetchone runs a SELECT outside an explicit transaction (psycopg3 autobegin leaves it open) — wrap in conn.transaction() like the write path.
questions:
next: factory
```