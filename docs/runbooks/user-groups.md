# Runbook: user groups, group-admin membership and group-based customer coverage

Operates the user-group capability delivered by `add-user-groups` (roadmap
row 32): user-group resources in `identity-access`, group-admin membership
administration, effective customer coverage (direct assignments ∪
group-covered customers, plus the program-manager supervised union), the
coverage switches in `party-account`, `identity-access` and
`portal-events-authorizer`, the `galaxy-pm` role-record seed, the Studio
Users and groups screen and the same-origin forwarding of
`/tmf-api/identityAccessManagement/*`. Covers the group model and inspection
queries, the deploy order and rollback, how changes take effect, Cedar
verification and the `.isEmpty()` fallback, refusal troubleshooting with the
exact statuses and reasons, the audit actions and correlation-id lookup, the
evidence commands and the accepted residual risks R-1–R-10.

Design and decisions:
[`openspec/changes/add-user-groups/design.md`](../../openspec/changes/add-user-groups/design.md)
(Contracts, Data model, Error model, Security and IAM, Migration Plan, Test
design hooks). ADR-0051
([`docs/adr/0051-group-administration-and-program-manager-oversight.md`](../adr/0051-group-administration-and-program-manager-oversight.md))
records the oversight model (group administration and program-manager
supervision are two orthogonal, decision-time authorities) and ADR-0052
([`docs/adr/0052-user-group-commands-sync-only.md`](../adr/0052-user-group-commands-sync-only.md))
the sync-only command entry. Spec deltas:
[`specs/identity-access`](../../openspec/changes/add-user-groups/specs/identity-access/spec.md),
[`specs/party-account`](../../openspec/changes/add-user-groups/specs/party-account/spec.md),
[`specs/studio`](../../openspec/changes/add-user-groups/specs/studio/spec.md).
Threat model:
[`factory/threat-model.md`](../../openspec/changes/add-user-groups/factory/threat-model.md).
Contracts: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml)
(1.3.0) and [`contracts/openapi/party-account.yaml`](../../contracts/openapi/party-account.yaml)
(1.0.1, documentation only). Smoke script:
[`scripts/smoke_user_groups.py`](../../scripts/smoke_user_groups.py). Stack
deploy procedure: [`docs/runbooks/deploy-dev.md`](deploy-dev.md). Demo
walkthrough: [`docs/demo/add-user-groups.md`](../demo/add-user-groups.md).

> **Deployment status.** The deploy report
> ([`factory/deploy-report.md`](../../openspec/changes/add-user-groups/factory/deploy-report.md))
> is the record of the dev release and the live checks: the release applied,
> and the first live smoke run of the original script exited 1 (20 PASS / 6
> FAIL) on fresh-state legs that assumed `pm-1` and `pm-2` had no coverage —
> dev keeps the PM demo seed's direct assignments (`pm-1` → `customer-a`;
> `pm-2` → `customer-a` and `customer-b`). The smoke script now uses `pm-3`
> (the seeded user without direct assignments) for every coverage assertion
> (`SMOKE-FIX-1`); **its live rerun is still pending**, so do not claim the
> live smoke passed until the deploy report records it. Local evidence is
> recorded in section 9; the live smoke legs are section 7.

## 0. Prerequisites, tokens and inspection helpers

- The dev stacks are deployed only by the operator release gate, in the
  delivered order **Identity → IdentityAccess → WebHosting** (section 4).
  `Galaxy-dev-Identity` carries the Cedar additions, migrations 0015–0021
  and the seed role record; `Galaxy-dev-IdentityAccess` carries the eight
  new routes on the existing router Lambda; `Galaxy-dev-WebHosting` carries
  the Studio forwarding path and the runtime config. No new stack.
- `infra/cdk-outputs.dev.json` present, valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`,
  profile `aws-toolkit`.
- **Seeded demo users and assignments** come from two idempotent seeds. The
  identity seed creates `galaxy-admin` (`admin`), `galaxy-pm`
  (`customerProjectManager`, assigned directly to `customer-a`, now holding
  the `customerProjectManager` role record), the active
  `customerProjectManager` fixtures `pm-1`, `pm-2`, `pm-3`, `pm-noemail` and
  `ops-1` (`orderOperations`). The PM demo seed
  (`scripts/seed_pm_assignment_and_checklists.py`) adds the real seeded demo
  data through the delivered APIs: `pm-1` → `customer-a`, `pm-2` →
  `customer-a` and `customer-b`, `pm-3` **no direct assignment**, `pgm-1`
  (`programManager`) supervising `pm-1` and `pm-2` through
  `/programAssignment`, plus the demo role rows and `/userRole` memberships.
  Dev keeps those assignments: never edit or delete them for a smoke run.
  Every coverage assertion in the smoke script therefore uses `pm-3`
  (section 7). Seeded customers are `customer-a` and `customer-b` in
  `identity_demo_customer`. No user group is seeded; each group is created
  through the API or the Studio screen. Passwords are read from Secrets
  Manager at run time and never printed:
  `galaxy/dev/identity/admin-user-password`,
  `galaxy/dev/identity/pm-user-password` and
  `galaxy/dev/identity/fixture-<username>-password`.
- **Dev operational rules:** dev Lambda concurrency 10 (dev Lambda
  concurrency is limited to 10) — run one live suite at a time and never
  during a release; never run `tests/integration/test_project_management_dev.py`
  against dev; live smoke and cloud-marked suites run one at a time; the
  smoke script submits **no order** (so no CPQ simulator repoint is needed;
  if an order-submitting leg is ever added it must point the CPQ simulator
  `targetUrl` at product ordering and restore the prior value afterwards, as
  `scripts/smoke_pm_assignment_and_checklists.py` does); dev teardown is
  human-only.

> The shell setup, the `dsql_q` queries and the API/smoke commands in
> sections 0, 2, 6 and 7 are **operator commands** run against the deployed
> dev environment; the release and live-check state is recorded in the
> deploy report (section 4).

Shell setup for every section below (from the repo root; secrets are read at
run time into variables and never echoed):

```bash
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
PA_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-PartyAccount']['ApiEndpoint'])")
PA_BASE="$PA_URL"
STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
PORTAL_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['PortalUrl'])")
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
DSQL_ENDPOINT=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Foundation']['DsqlClusterEndpoint'])")

sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}

sub_of() { # sub_of <access-token>
  python3 -c 'import base64,json,sys; p=sys.argv[1].split(".")[1]; p+="="*(-len(p)%4); print(json.loads(base64.urlsafe_b64decode(p))["sub"])' "$1"
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)
PM1_TOKEN=$(sign_in pm-1 galaxy/dev/identity/fixture-pm-1-password)
PM2_TOKEN=$(sign_in pm-2 galaxy/dev/identity/fixture-pm-2-password)
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
```

A read-only one-off SQL helper on the shared Foundation DSQL cluster (admin
role, IAM auth through the existing connector; reads only; the tables live on
the shared cluster alongside the delivered `identity_*` tables):

```bash
dsql_q() { # dsql_q "<read-only SQL>"
  .venv/bin/python - "$DSQL_ENDPOINT" "$1" <<'PY'
import sys
from aurora_dsql_psycopg import connect
conn = connect(host=sys.argv[1], region="us-east-2", user="admin")
conn.autocommit = True
try:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(sys.argv[2])
        for row in cur.fetchall():
            print(row)
finally:
    conn.close()
PY
}
```

## 1. What changed

- **User-group resources in `identity-access`** under the existing base path
  `/tmf-api/identityAccessManagement/v1` (TMF672-shaped Galaxy extension
  resources in TMF630 style; `id`/`href`/`@type`, `offset`/`limit` with
  `X-Total-Count`/`X-Result-Count`, `fields=`, `application/merge-patch+json`
  PATCH, TMF `Error`, `X-Correlation-Id`): `userGroup`, `userGroupMember` and
  the read-only `userGroupAuthority` probe, plus the `search` query parameter
  on `GET /user`. Contract `identity-access.yaml` **1.2.0 → 1.3.0**
  (additive minor); `packages/api-clients` regenerated.
- **Group admins manage membership of the groups they administer** without
  any extra role assignment: add/remove members of their own groups only,
  read only their administered groups, search the active user directory.
  They cannot change a group's name, admins or covered customers, cannot
  read or change another group, and cannot read roles, direct customer
  assignments or audit entries (those stay `manageIdentity` / `readAudit`,
  admin-only). A caller with neither authority is refused 403.
- **Effective customer coverage = direct ∪ group**, resolved at decision
  time by one implementation in `packages/py-common/src/galaxy_common/directory.py`:
  `_effective_coverage_query` is
  `SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s
  UNION ALL SELECT c.customer_key FROM identity_user_group_member m JOIN
  identity_user_group_customer c ON c.group_id = m.group_id WHERE m.user_id = %s`
  deduplicated in Python (`dict.fromkeys`, order preserved). A member of
  several groups covers the union; a `programManager` adds the **effective**
  coverage of its supervised project managers (`customers_for_users`);
  `covers_customer` checks direct ∪ group (no supervision union — a
  claim/assign target is an active project manager); being a group admin
  grants no coverage. No cache, no projection: a membership or covered-customer
  change is visible or revoked on the very next request/decision. Callers
  holding neither group membership nor the program-manager role keep
  identical results and the same one query.
- **The three local direct-assignment filters were replaced** by the shared
  resolution: `services/party-account/src/party_account/reads.py` and
  `resolution.py`, `services/identity-access/src/identity_access/demo.py`
  and `infra/lambda/portal-events-authorizer/src/galaxy_portal_events_authorizer/handler.py`
  (live `/projects/{projectId}` subscriptions, `ttlOverride: 0`). Product
  code in `project-management`, `product-ordering`, `service-ordering`,
  `notifications`, `integration-hub`, `service-catalog` and
  `apps/project-portal` is unchanged and inherits the coverage through
  `directory.customer_scope` / `covers_customer`.
  `contracts/openapi/party-account.yaml` **1.0.0 → 1.0.1** documents the
  coverage basis only (no path, parameter, schema or error change).
- **Seed:** the deployed seed get-or-creates the `customerProjectManager`
  role row (`identity_role`, `is_system = true`, description
  "Customer project manager — sees only assigned customers' data.") and
  `galaxy-pm`'s `identity_user_role` row. Re-running adds nothing; no new
  users, no Cognito group change; `galaxy-admin` does not get the role.
- **Studio Users and groups screen** at `/admin/users-and-groups` with a
  "Users and groups" nav entry visible to every signed-in user (the screen
  is gated by the server-side authority probe, not by `RoleGate`), admin and
  group-admin views, four dialogs (`GroupEditorDialog`, `UserEditorDialog`,
  `GroupMembersDialog`, delete via `ConfirmAction`) and the reusable
  `SearchablePicker` in `packages/ui-kit` (the search input is search-only;
  a selection is always an option id, so no field accepts a typed
  identifier). The admin picker lists customers by `name` from the delivered
  `GET /demoCustomer`. `infra/lib/web-hosting-stack.ts` adds `identityAccess`
  to the Studio app's API pick (forwarding
  `/tmf-api/identityAccessManagement/*` to the identity-access API origin)
  and `VITE_IDENTITY_ACCESS_API_BASE_URL: '/'` to the Studio runtime config;
  the Portal path list, CSP `connect-src 'self'`, certificates, WAF and
  distributions are unchanged.
- **Cedar (additive only):** five new actions, five entity types and five
  policies in `infra/lib/identity-stack.ts` (section 5); the two additive
  `programManager` `readPartyData` permits in
  `infra/lib/party-account-stack.ts`. No delivered permit changed.
- **Unchanged:** delivered `role`, `userRole`, `user` (without `search`),
  `customerAssignment`, `programAssignment`, `auditEntry` and
  `demoCustomer`/`demoCustomerRecord` paths and shapes; AppSync channel
  names; delivered `party-account` events; the audit schema; `adminFullAccess`;
  `manageIdentity` and `readAudit`. No events, queues, DLQ, workflows,
  simulators, connectors, MCP tools, agents, eval sets, secrets, SSM
  parameters, feature flags or new AWS resources (idle cost ≈ $0). Commands
  are sync-only per ADR-0052; group administration and program-manager
  supervision are separate authorities per ADR-0051.

Group authorization and coverage flow at the next request:

```mermaid
flowchart TD
    A["Request with Cognito user JWT (M2M client refused 403 on new routes)"] --> B["identity_access.router.handler: verify JWT (401)"]
    B --> C{"Route under /tmf-api/identityAccessManagement/v1"}
    C -->|"userGroup / userGroupMember / userGroupAuthority / user?search="| D["_authorize_group: one Verified Permissions IsAuthorized (3 s, no retry)"]
    D -->|"non-admin: directory.resolve_scope(include_administered_groups=True)"| E["Cedar context: administeredGroups set, targetGroup (item/member), assignedCustomers, supervisedPMs"]
    D -->|Cedar deny| F["403 Forbidden, audit request.denied, no data, before any group/user load"]
    D -->|"VP or directory unavailable"| G["503 PolicyServiceUnavailable, audit request.unavailable, no change"]
    E -->|allow| H["Handler reads/writes group tables in one OCC transaction + audit row (success only)"]
    C -->|"other components (party-account, project-management, ordering, authorizer)"| I["galaxy_common.directory.customer_scope / covers_customer"]
    I --> J["DSQL: direct assignments UNION ALL group-covered customers (+ PGM supervised union)"]
    J --> K["Cedar assignedCustomers - row filter and decision use the same set, no cache"]
```

## 2. The group model, tables, migrations and inspection

**Resources and operations** (base `/tmf-api/identityAccessManagement/v1`;
every command requires `Idempotency-Key`, every response echoes
`X-Correlation-Id`):

| Method and path | Operation | Command | Cedar action (resource) | Success |
|---|---|---|---|---|
| `GET /userGroup` | `listUserGroup` | read | `readUserGroup` (`UserGroupCollection`) | `200` + `X-Total-Count` / `X-Result-Count` |
| `POST /userGroup` | `createUserGroup` | command | `manageUserGroup` (`UserGroup`) | `201` + `Location` |
| `GET /userGroup/{id}` | `getUserGroup` | read | `readUserGroup` (`UserGroup`, `targetGroup`) | `200` |
| `PATCH /userGroup/{id}` | `patchUserGroup` | command | `manageUserGroup` (`UserGroup`) | `200` |
| `DELETE /userGroup/{id}` | `deleteUserGroup` | command | `manageUserGroup` (`UserGroup`) | `204` |
| `POST /userGroupMember` | `createUserGroupMember` | command | `manageGroupMembership` (`UserGroupMember`, `targetGroup` from body `group.id`) | `201` + `Location` |
| `DELETE /userGroupMember/{id}` | `deleteUserGroupMember` | command | `manageGroupMembership` (`targetGroup` from the membership row) | `204` |
| `GET /userGroupAuthority` | `getUserGroupAuthority` | read | `readUserGroupAuthority` (`UserGroupAuthority`) | `200` singleton `{id: "authority", href, "@type": "UserGroupAuthority", platformAdmin, groupAdmin}` |
| `GET /user?search=…` | `listUser` (extended) | read | `searchDirectoryUsers` (`UserDirectory`) when `search` present; delivered `manageIdentity` when absent | `200` + paging headers |

Group shape: `name` (trimmed, 1–200 characters, unique case-insensitively
through `name_normalized = NFKC(casefold(name))`), `administrators` (`minItems:
1` on create, `Reference` to `User`), `members` (`UserGroupMemberRef`
`{id, href, @type: "UserGroupMember", user: Reference, addedAt?}`; the entry
`id` is the membership resource id used by `DELETE /userGroupMember/{id}`),
`coveredCustomers` (`Reference` to `DemoCustomer`, keys from
`identity_demo_customer`), `createdAt`, `updatedAt`. `UserGroupMember` is
`{id, href, @type, group: Reference, user: Reference, addedAt}`;
`UserGroupMemberCreate` is `{group, user}`. `PATCH` is merge-patch: absent
field = unchanged, a present array replaces the whole set (`members: []` /
`coveredCustomers: []` clears), `null` → `400`, `administrators: []` reaches
the handler and is refused `409`. Payload arrays are bounded to **200
references per write**; duplicate ids inside one array collapse preserving
order; every mutation first updates the group row (`updated_at`, plus
`name`/`name_normalized` on rename) inside the OCC-retried transaction
(per-group serialization, ≤ 5 retries with jittered backoff), so concurrent
writes re-validate on the re-read state. Reads sort deterministically:
administrators/members by `user_id`, covered customers by `customer_key`,
groups by `name_normalized`.

| Table | Columns (beyond `id uuid PRIMARY KEY DEFAULT gen_random_uuid()`) | Constraints |
|---|---|---|
| `identity_user_group` | `name text NOT NULL`, `name_normalized text NOT NULL`, `created_at`, `updated_at` (both `timestamptz NOT NULL DEFAULT now()`) | `ck_identity_user_group_name CHECK (length(name) BETWEEN 1 AND 200)`, `ck_identity_user_group_name_norm CHECK (length(name_normalized) BETWEEN 1 AND 200)`, `uq_identity_user_group_name_normalized UNIQUE (name_normalized)` |
| `identity_user_group_admin` | `group_id uuid NOT NULL REFERENCES identity_user_group(id)`, `user_id text NOT NULL`, `created_at` | `uq_identity_user_group_admin UNIQUE (group_id, user_id)` |
| `identity_user_group_member` | `group_id uuid NOT NULL REFERENCES identity_user_group(id)`, `user_id text NOT NULL`, `added_at` | `uq_identity_user_group_member UNIQUE (group_id, user_id)` |
| `identity_user_group_customer` | `group_id uuid NOT NULL REFERENCES identity_user_group(id)`, `customer_key text NOT NULL REFERENCES identity_demo_customer(customer_key)`, `added_at` | `uq_identity_user_group_customer UNIQUE (group_id, customer_key)` |

Migrations (one DDL statement per file; byte-identical copies under
`infra/lambda/migrations/src/galaxy_migrations/sql/`, enforced by the parity
test):

| Migration | Statement |
|---|---|
| `0015_identity_user_group.sql` | `CREATE TABLE identity_user_group` |
| `0016_identity_user_group_admin.sql` | `CREATE TABLE identity_user_group_admin` |
| `0017_identity_user_group_member.sql` | `CREATE TABLE identity_user_group_member` |
| `0018_identity_user_group_customer.sql` | `CREATE TABLE identity_user_group_customer` |
| `0019_idx_identity_user_group_admin_user.sql` | `CREATE INDEX ASYNC idx_identity_user_group_admin_user ON identity_user_group_admin (user_id)` |
| `0020_idx_identity_user_group_member_user.sql` | `CREATE INDEX ASYNC idx_identity_user_group_member_user ON identity_user_group_member (user_id, group_id)` |
| `0021_idx_identity_user_group_customer_customer.sql` | `CREATE INDEX ASYNC idx_identity_user_group_customer_customer ON identity_user_group_customer (customer_key)` |

No `ON DELETE CASCADE` (deletion deletes the child rows, then the group row,
then writes its audit row in one transaction); no `CREATE TYPE` (`text` +
`CHECK`); no `jsonb` indexed, filtered or sorted; no `TRUNCATE`, temp table or
sequence. All SQL is parameterized (`%s`), never built with f-strings.
Invariants validated inside the transaction: at least one administrator;
administrators and members are existing **active** users
(`identity_user.status = 'active'`); covered customers are existing
`identity_demo_customer.customer_key` rows; a missing reference is `400`, a
duplicate name/membership or removed last admin is `409`.

Inspect it (read-only queries through `dsql_q` from section 0):

```bash
# Row counts across the four tables (expect 0 for the first three before any
# group is created; at showcase volume <= 2,000 rows total):
dsql_q "SELECT count(*) FROM identity_user_group"
dsql_q "SELECT count(*) FROM identity_user_group_admin"
dsql_q "SELECT count(*) FROM identity_user_group_member"
dsql_q "SELECT count(*) FROM identity_user_group_customer"

# All groups with name, timestamps:
dsql_q "SELECT id, name, name_normalized, created_at, updated_at FROM identity_user_group ORDER BY name_normalized"

# A group's administrators, members and covered customers:
dsql_q "SELECT user_id, created_at FROM identity_user_group_admin WHERE group_id = '<group-id>' ORDER BY user_id"
dsql_q "SELECT id, user_id, added_at FROM identity_user_group_member WHERE group_id = '<group-id>' ORDER BY user_id"
dsql_q "SELECT customer_key, added_at FROM identity_user_group_customer WHERE group_id = '<group-id>' ORDER BY customer_key"

# A user's effective coverage: direct assignments UNION ALL group-covered
# customers (the same union the shared resolution runs; PGM adds the
# supervised PMs' effective coverage):
dsql_q "SELECT customer_key FROM identity_customer_assignment WHERE user_id = '<user-sub>' UNION ALL SELECT c.customer_key FROM identity_user_group_member m JOIN identity_user_group_customer c ON c.group_id = m.group_id WHERE m.user_id = '<user-sub>'"

# Which groups cover a customer (reverse lookup, idx_identity_user_group_customer_customer):
dsql_q "SELECT g.id, g.name FROM identity_user_group_customer c JOIN identity_user_group g ON g.id = c.group_id WHERE c.customer_key = '<customer-key>' ORDER BY g.name_normalized"

# The groups a user administers (admin authority is not membership and gives no coverage):
dsql_q "SELECT g.id, g.name FROM identity_user_group_admin a JOIN identity_user_group g ON g.id = a.group_id WHERE a.user_id = '<user-sub>' ORDER BY g.name_normalized"

# The seed role record for galaxy-pm (expect exactly one row; a re-run adds none):
dsql_q "SELECT r.name, r.is_system, r.description, ur.user_id FROM identity_user_role ur JOIN identity_role r ON r.id = ur.role_id JOIN identity_user u ON u.user_id = ur.user_id WHERE u.user_id = '<galaxy-pm-sub>' ORDER BY r.name"
```

**Documented DSQL fallbacks** (verification tasks 3.2/3.4/8.4/10.2): if a
cluster rejects `lower(email) LIKE %s ESCAPE '\'`, the documented fallback
is a Python filter over the ≤ 50-row user mirror (same observable result,
same 400/status rules); if it rejects `CHECK (length(name) BETWEEN 1 AND
200)`, the documented fallback is `CHECK (name <> '')` with the 200-character
bound enforced in the handler (already enforced there:
`_MAX_NAME_LENGTH = 200`). The deploy report records the dev-cluster checks:
`LIKE … ESCAPE '\'` and `CHECK (length(name) BETWEEN 1 AND 200)` work, so
neither fallback is needed; the local DSQL-subset Postgres exercise is in
the test report (task 8.4). If a future cluster rejects either, route a
fallback to `backend-developer`; never loosen a constraint or a permit by
hand.

## 3. How changes take effect

- **Next request, no cache, no redeploy.** Group membership, group
  administrators and covered customers are DSQL data read at decision time by
  `galaxy_common.directory` (`customer_scope`, `covers_customer`,
  `customers_for_users`, `resolve_scope`) and `galaxy_common.policy.authorize`.
  Adding a member or a covered customer, replacing the customer set, or
  removing a member/group changes what every consumer allows on the caller's
  **very next request** — `party-account` customer/party-role/account reads
  and `resolvePartyContext`, `identity-access` `demoCustomerRecord`, project
  reads and the claim/assign target check in `project-management`, order
  reads in `product-ordering`/`service-ordering`, and AppSync `/projects/{projectId}`
  subscription decisions.
- **Group-admin authority is data.** A caller listed in
  `identity_user_group_admin` is a group admin until the row is removed; the
  next request is denied. The Studio probe (`GET /userGroupAuthority`) is
  uncached (`staleTime: 0`, `refetchOnMount: 'always'`, `gcTime: 0`), so a
  browser reload re-probes: a newly appointed group admin sees their group, a
  removed one sees access refused. A 403 on any later read or save renders
  access refused with the reason and correlation id, clears group/user data
  and refreshes the probe.
- **Platform admin still rides the Cognito token.** The `admin` role comes
  from the `cognito:groups` claim (~60-minute access token), as delivered: a
  removed admin keeps admin until the token expires (residual R-3). A role
  change needs a fresh sign-in; group-admin authority and coverage do not.
- **Live channels re-decide on connect/subscribe.** The authorizer evaluates
  coverage with `ttlOverride: 0`; an already-open connection keeps receiving
  events until its next subscribe decision (residual R-8).
- **Idempotent replay returns the stored response for 24 h** without a fresh
  Cedar decision (residual R-9): the value is principal-scoped, no new write
  happens and no new data is read.

## 4. Deploy order and rollback

**Order (delivered stack dependencies; the operator release gate):**

1. **`Galaxy-dev-Identity`** — additive Cedar schema actions/types and the
   five new policies in `infra/lib/identity-stack.ts`; migrations 0015–0021
   applied in version order by the existing migrations custom resource before
   the seed runs (the bundled SQL change re-triggers its `contentHash`); the
   seed custom resource re-runs (its `contentHash` changes) and get-or-creates
   the `customerProjectManager` role row and `galaxy-pm`'s role membership.
   With handlers still auth-only for the new routes this deployment changes
   no existing endpoint.
2. **`Galaxy-dev-IdentityAccess`** — eight new routes on the existing router
   Lambda (`GET|POST /userGroup`, `GET|PATCH|DELETE /userGroup/{id}`,
   `POST /userGroupMember`, `DELETE /userGroupMember/{id}`,
   `GET /userGroupAuthority`; `GET /user` is already wired). Route count 25
   → **33** and Lambda permissions 25 → **33**. **No IAM, environment or
   resource change:** the router's existing `verifiedpermissions:IsAuthorized`
   on the policy store, DSQL `DbConnect`/`DbConnectAdmin` on the shared
   Foundation cluster, `galaxy-idempotency` DynamoDB actions and Cognito admin
   actions already cover the new routes and tables; the pinned environment
   list is unchanged and `GALAXY_POLICY_FORCE_FAIL` stays absent; the stack
   inventory stays 1 API, 1 integration, 1 stage, 1 Lambda, 1 role, 1 policy,
   2 log groups.
3. **`Galaxy-dev-WebHosting`** — `identityAccess` added to the Studio app's
   API pick so `/tmf-api/identityAccessManagement/*` is forwarded to the
   identity-access API origin, and `VITE_IDENTITY_ACCESS_API_BASE_URL: '/'` in
   the Studio runtime config (public identifier only, no secret). The Portal
   forwarding list is unchanged; no new distribution, WAF rule, certificate,
   origin or CSP entry.

`infra/lib/party-account-stack.ts` and `infra/lib/portal-events-stack.ts`
carry no grant, environment, audience or resource change (their existing
shared-cluster connects cover the reads); the only `party-account-stack.ts`
change is the two additive Cedar policies (section 5).

**Release command (deploy-stage operator gate):** exactly
`node scripts/release.mjs apply --target=dev` once, run by `devops-engineer`
after the deploy stage is assigned (evidence check) and the code and security
reviews PASS. Exit 0 = released and smoke-tested; exit 1 = deploy or smoke
failure routed to its owner; exit 3 = safety stop, report BLOCKED with the
printed reason and leave dev untouched. Never a direct `cdk deploy` and no
other deployment command form. Preflight (not deployment):
`npm run synth --workspace @galaxy/infra` is cdk-nag clean. The deploy report
records the release run (exit 0) and its stack order; the post-release live
smoke rerun of the fixed script is still pending (task 10.2).

**Rollback guidance:** every change is additive (tables, indexes, routes,
Cedar actions/entities/permits, helper functions with unchanged signatures,
one seed row pair). Redeploying the previous stack versions restores the
prior behaviour; the new tables and their rows remain harmlessly (only
`identity-access` writes them); the seed re-run is idempotent; the custom
resources re-apply in the delivered order. **Removing the additive permits
fails closed** (group-admin operations and the authority probe return
403/503) — it never opens anything, and it must never be "fixed" by widening
a permit (`adminFullAccess`, `manageIdentity` and `readAudit` stay
unchanged). No data migration down is required; dev teardown removes
everything as delivered.

## 5. Cedar policies, authority and the oversight model

Additive only in `infra/lib/identity-stack.ts` (`validationSettings.mode`
stays `OFF`; no delivered permit changed):

| Action (`appliesTo` principal × resource) | Permit |
|---|---|
| `manageUserGroup` (`User` × `UserGroup`) | **None explicit** — platform admin passes the unchanged `adminFullAccess`; group admin / non-admin / client → implicit deny 403 before any load |
| `manageGroupMembership` (`User` × `UserGroupMember`) | `groupAdminManageMembership` |
| `readUserGroup` (`User` × `UserGroup`, `UserGroupCollection`) | `groupAdminReadUserGroup` (item) + `groupAdminReadUserGroupCollection` (list) |
| `searchDirectoryUsers` (`User` × `UserDirectory`) | `groupAdminSearchDirectoryUsers` |
| `readUserGroupAuthority` (`User` × `UserGroupAuthority`) | `userGroupAuthorityRead` (no condition) |

New entity types: `UserGroup`, `UserGroupCollection`, `UserGroupMember`,
`UserDirectory`, `UserGroupAuthority` (empty attribute records,
reference-only). New policies (exact statements):

```cedar
// groupAdminManageMembership
permit(principal is User, action == GalaxyIdentity::Action::"manageGroupMembership", resource)
  when { context has targetGroup && context has administeredGroups &&
         context.administeredGroups.contains(context.targetGroup) };

// groupAdminReadUserGroupCollection
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)
  when { resource is UserGroupCollection && context has administeredGroups &&
         !context.administeredGroups.isEmpty() };

// groupAdminReadUserGroup
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroup", resource)
  when { resource is UserGroup && context has targetGroup && context has administeredGroups &&
         context.administeredGroups.contains(context.targetGroup) };

// groupAdminSearchDirectoryUsers
permit(principal is User, action == GalaxyIdentity::Action::"searchDirectoryUsers", resource)
  when { resource is UserDirectory && context has administeredGroups &&
         !context.administeredGroups.isEmpty() };

// userGroupAuthorityRead
permit(principal is User, action == GalaxyIdentity::Action::"readUserGroupAuthority", resource);
```

- **Every new permit carries `principal is User`** and none mentions
  `principal.roles`; a machine `Client` token holds no permit for any new
  route or the probe → `403`. Group-admin authority is the DSQL-set
  `context.administeredGroups` (from `identity_user_group_admin`, resolved
  only by the identity-access group call sites) and `context.targetGroup`
  (path id, body `group.id`, or the loaded membership row for delete); both
  join `_RESERVED_CONTEXT_KEYS` in `galaxy_common.policy` so a caller cannot
  inject them through `extra_context` (raises `ValueError` before any
  decision or audit). `administeredGroups` is present even when empty for
  opted-in callers; other callers keep a byte-identical context and zero
  extra queries.
- **Counts:** Identity policy store 18 → **23** policies, `action ==`
  statements 12 → **17**, role-keyed statements 15 unchanged, schema actions
  54 → **59** (`infra/test/identity-stack.test.ts`,
  `infra/test/capability-routing-stack.test.ts`,
  `infra/test/pm-assignment-config.test.ts`).
- **party-account Cedar (final state, 7 → 9 policies):** the delivered seven
  statements stay byte-identical; two additive `programManager` `readPartyData`
  permits are added in `infra/lib/party-account-stack.ts` so a program
  manager's collection and per-item party reads allow over the supervised
  union (m-5097):

```cedar
// name/partyReadCollectionProgramManager
permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource)
  when { principal is User && resource is PartyCollection &&
         principal.roles.contains("programManager") };

// name/partyReadAssignedRecordProgramManager
permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource)
  when { principal is User && resource is PartyRecord &&
         principal.roles.contains("programManager") &&
         context.assignedCustomers.contains(context.targetCustomer) };
```

  No new action, resource type, schema entry, IAM grant, environment
  variable or AWS resource; no group-administration or group-coverage
  keyword (`manageUserGroup`, `manageGroupMembership`, `readUserGroup`,
  `searchDirectoryUsers`, `readUserGroupAuthority`, `UserGroup`,
  `UserDirectory`, `administeredGroups`, `targetGroup`) appears in any
  party-account statement; no `principal is Client` in either new permit;
  no handler-side role check.
- **One oversight model (ADR-0051):** group administration (membership of
  one administered group, own-group read, directory search) and
  program-manager supervision are two independent, admin-configured,
  decision-time authorities resolved from their own tables
  (`identity_user_group_admin` vs `identity_program_assignment`). Neither
  implies the other; being a group admin grants no project read, assignment
  or customer coverage; project assignment through groups is roadmap row 33.
- **Sync-only commands (ADR-0052):** a deliberate §8.2 exception following
  ADR-0021/0029/0034: no queue, DLQ, consumer, EventBridge rule, outbox or
  AsyncAPI change; the handlers stay thin and the async seam is preserved for
  a future change.
- **Fail-closed decision order:** one `IsAuthorized` per request (3 s
  timeout, no retry). Cedar decides **before any group/user load** for
  `GET /userGroup`, `GET /userGroup/{id}`, `PATCH`/`DELETE /userGroup/{id}`,
  `POST /userGroupMember` (`targetGroup` from the raw body `group.id`) and
  `GET /user?search=`. `DELETE /userGroupMember/{id}` reads the membership
  row to resolve `targetGroup`; an absent row leaves the key absent, so a
  non-admin gets 403 in both the unknown and the other-group case (no
  existence oracle) while only an admin reaches the 404. A policy or
  directory outage is `503 PolicyServiceUnavailable` (never allow); a Cedar
  deny is `403 Forbidden`. Directory failures inside `authorize` /
  `resolve_scope` propagate and fail closed. No cache or projection exists.

**Cedar verification note (`.isEmpty()`):** the policy store validation is
`OFF`; the stack tests pin the five statements, counts and
`principal is User` guards. The deploy report records the real Verified
Permissions checks against the deployed store: admin allow, group-admin
allow/deny on the item, collection, membership and search paths,
empty-administered-set deny, missing-context deny, non-admin/other-group
deny, the M2M client denials and the two additive `programManager`
party-account permits, all matching — `.isEmpty()` is accepted and evaluated
correctly, so the documented semantically identical fallback
`context.administeredGroups.containsAny(context.administeredGroups)` in
`groupAdminReadUserGroupCollection` and
`groupAdminSearchDirectoryUsers` (true iff the set is non-empty; no
policy-shape or spec change) is **not needed**. The policy outage 503 is
covered by the smoke `--self-check` and the unit/contract/security suites
(not induced live). If a future engine rejects `.isEmpty()`, route the
switch to `backend-developer`; a predicate failure denies (fail closed),
never allows — never widen a permit.

## 6. Troubleshooting: 403 vs 404 vs 409 vs 503 vs 500

| Status / `reason` | When | Change written / audit |
|---|---|---|
| `400 InvalidInput` | Malformed body, wrong types, `null` in a merge patch, blank or >200-character name, empty `administrators` on create, empty/whitespace/>100-character `search`, invalid `status`/paging/`fields`, unknown or disabled user as admin/member, unknown customer, duplicate ids invalid shape | none — **no audit row** (delivered 400 pattern) |
| `400 MissingIdempotencyKey` | A `POST`/`PATCH`/`DELETE` on the new routes without `Idempotency-Key` | none |
| `401 Unauthorized` | Missing, expired, malformed or tampered access token (delivered `auth_config`) | none |
| `403 Forbidden` | Cedar deny: non-admin on `manageUserGroup` (create/patch/delete); group admin on a non-administered or unknown group read or membership write; caller with neither authority on `GET /userGroup` or `GET /user?search=`; client token on user-only permits; delivered `manageIdentity` denials; direct customer-scoped read outside effective coverage | none — no data, no count headers; `authorize()` writes `request.denied` (target `UserGroup:<id>`, `UserGroupMember:<id>`, `UserGroupCollection`, `UserDirectory` or `UserGroupAuthority`) |
| `404 NotFound` | Admin: unknown or malformed group id on `GET`/`PATCH`/`DELETE /userGroup/{id}`; unknown group or unknown/removed membership on `POST /userGroupMember` / `DELETE /userGroupMember/{id}`; removing a non-member (the membership row is the resource); unknown route (router) | none (rollback); **no audit row** |
| `409 Conflict` | Duplicate group name (case-insensitive, after trimming and NFKC casefold); duplicate membership added with a new key; `PATCH administrators: []` leaving zero admins; unique-violation backstop `23505` maps through `map_exception` to 409 `AlreadyProcessed` if the in-transaction pre-check was not reached | none (rollback); **no audit row** |
| `503 PolicyServiceUnavailable` | Verified Permissions timeout/error (one call, 3 s, no retry); directory read failure inside `authorize`/`resolve_scope`; DSQL unavailable; OCC retries exhausted | none (rollback); `request.unavailable` audit when the audit write succeeds (an audit-write failure is a contained 500 while the request stays denied) |
| `503 CommandInProgress` | Concurrent duplicate on the same `Idempotency-Key` beyond the wait budget (`GALAXY_IDEMPOTENCY_WAIT_SECONDS`, default 30 s; delivered gateway) | none; the key is not consumed — retry with the same key |
| `500 InternalServerError` (contained) | Unexpected failure, or the permit/outage audit write on the deny path itself failed | none; logged with correlation id; no internal detail; the request stays denied |

**Refusals never leak data or existence:** `403` bodies carry only TMF
`Error` keys (`code`, `reason`, optional `message`/`status`/`referenceError`/
`@type`), no group/user data and no `X-Total-Count`/`X-Result-Count`; a
group admin gets 403 for another group and for an unknown group (no
existence oracle) while only an admin gets 404; validation and conflict
refusals write no audit row; every Cedar denial writes `request.denied` and
every outage `request.unavailable`; a PATCH with no effective change writes
no audit row and returns 200. Structured logs carry correlation id,
method/path, action/target and resource ids only — never tokens, claims,
directory emails, search terms, query strings or payloads.

**Audit actions, targets and outcomes** (`identity_audit_entry`; actor is
always the verified caller `sub`, never a header; change + audit row commit
in one DSQL transaction, so an audit-write failure aborts the change; a
Cedar denial is written by the decision helper; the new handlers never call
`record_denial`; audit reads stay admin-only via `readAudit`):

| Action | Target | Outcome |
|---|---|---|
| `userGroup.create` | new group id | `success` |
| `userGroup.rename` | group id | `success` |
| `userGroup.admins.update` | group id | `success` |
| `userGroup.members.update` | group id | `success` |
| `userGroup.customers.update` | group id | `success` |
| `userGroup.delete` | group id | `success` |
| `userGroup.member.add` | group id | `success` |
| `userGroup.member.remove` | group id | `success` |
| `request.denied` | `UserGroup:<id>`, `UserGroupMember:<id>`, `UserGroupCollection`, `UserDirectory`, `UserGroupAuthority` | `denied` |
| `request.unavailable` | same target shapes | `failed` |

The audit target is the group id only: every membership change targets the
**group id** (the audit schema has a single `target` column; the member id is
the resource id returned on add and is not a separate audit field — residual
R-5). Audit rows carry no email or roles. A PATCH writes one row per changed aspect (`rename`, `admins`,
`members`, `customers`).

Find the audit trail for a failed or successful request by its correlation id
(use the `X-Correlation-Id` echoed on the response; it is also returned by
`GET /auditEntry` with the delivered filter parameters `actor`, `action`,
`outcome`, `createdFrom`, `createdTo`):

```bash
# Every audit row for one request (success, request.denied or request.unavailable):
dsql_q "SELECT created_at, actor, actor_kind, action, target, outcome, correlation_id FROM identity_audit_entry WHERE correlation_id = '<x-correlation-id>' ORDER BY created_at DESC LIMIT 20"

# Recent group administration successes (create, rename, admin/member/customer changes, delete):
dsql_q "SELECT created_at, actor, action, target, outcome, correlation_id FROM identity_audit_entry WHERE action LIKE 'userGroup.%' ORDER BY created_at DESC LIMIT 50"

# Recent group refusals and policy/directory outages:
dsql_q "SELECT created_at, actor, action, target, outcome, correlation_id FROM identity_audit_entry WHERE action IN ('request.denied', 'request.unavailable') AND (target LIKE 'UserGroup%' OR target LIKE 'UserDirectory%') ORDER BY created_at DESC LIMIT 50"
```

**Diagnosis checklist:**

- **403 on a group write or read** — confirm the caller's token `sub` vs the
  rows in `identity_user_group_admin` (for admin-only operations, confirm the
  `admin` claim in a fresh token: group admin cannot rename, change admins, or
  change covered customers; an M2M client gets 403 on every new route and the
  probe by `principal is User`). Check the matching `request.denied` row with
  the response's correlation id.
- **A member cannot see a covered customer's data** — run the effective
  coverage query (section 2) for the caller's `sub`; confirm the `identity_user_group_member`
  row and the group's `identity_user_group_customer` row; confirm the caller
  made a **new** request (no cache). A group admin who is not a member covers
  nothing.
- **A program manager does not see a supervised PM's group-covered customer**
  — confirm the `identity_program_assignment` row and the PM's effective
  coverage; the supervised union uses each supervised PM's effective
  coverage. For `party-account` also confirm the two additive
  `programManager` permits are deployed (section 5).
- **A live subscription is refused** — the authorizer re-decides on the next
  connect/subscribe with `ttlOverride: 0`; a removed member is refused from
  the next subscribe decision (an already-open connection is not re-checked
  per event, R-8).
- **409 on a rename** — another group already has the same normalized name
  (case and surrounding whitespace are ignored); compare `name_normalized`.
- **409 on a member add** — the pair already exists; a replay with the
  **same** `Idempotency-Key` returns the original 201 instead.
- **503 PolicyServiceUnavailable** — check Verified Permissions and the
  shared DSQL cluster; confirm `GALAXY_POLICY_FORCE_FAIL` is **absent** on
  the identity-access Lambda (it is a test-only toggle, never set by any
  stack or in dev). Never retry blindly more than the client's retry: one VP
  call and one transaction per request.
- **503 CommandInProgress** — a concurrent request with the same
  `Idempotency-Key` is still in progress; retry the same key after its
  window.
- **500 on a new route** — check the correlation id in the Lambda logs; a
  contained 500 on a refusal means the deny-path audit write failed while the
  request stayed denied.

## 7. Smoke script and dev verification

`scripts/smoke_user_groups.py` (fixed `SMOKE-FIX-1`) has two modes:

- **Offline self-check (no network, no AWS):**
  `.venv/bin/python scripts/smoke_user_groups.py --self-check`. Runs every
  live leg against an in-process fake API shaped like dev (`pm-1` and `pm-2`
  already hold direct coverage of `customer-a` and `customer-b`; `pm-3` has
  none), prints the dev rules and the CPQ restore rule, and exercises the
  negative controls: a 403 without a TMF `Error` body or without the
  `X-Correlation-Id` header fails the leg; a group-admin PATCH that changed
  the covered customers fails; a delete that does not revoke coverage fails;
  a covered `pm-3` precondition fails with a clear message; an
  admin-designation-grants-coverage fake fails the not-a-member leg; failed
  delete legs still leave the temporary groups deleted by cleanup. It also
  checks the 503 fail-closed mapping locally (never forced in dev), the 503
  `PolicyServiceUnavailable` reason, the absence of `GALAXY_POLICY_FORCE_FAIL`,
  the authority verdict (booleans only, no group data), the group-admin list
  verdict (one group, no leak), idempotency replay, and the static guard (no
  deploy/destroy call, no shell command, no order submission). **Expected
  today:** 56 `PASS` lines, 0 `FAIL`, `smoke self-check PASS`, exit 0
  (recorded in section 9).
- **Live run (deploy-stage operator gate; the fixed script's rerun is still
  pending — see the deploy report):**

  ```bash
  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_user_groups.py
  # opt-in only (off by default; claims a real dev project): add --claim-project
  ```

  Tokens are obtained by programmatic sign-in of the seeded users with
  passwords read from Secrets Manager at run time and never printed (or
  passed with `--admin-token`, `--pm1-token`, `--pm2-token`, `--pm3-token`,
  `--pm-token`); the API URLs default from `infra/cdk-outputs.dev.json`
  (`IdentityAccessApiUrl` and `ProjectManagement.ApiEndpoint`). Legs (one
  live suite at a time, sequential, few calls, never during a release):

  1. Admin probe `GET /userGroupAuthority` → 200 `platformAdmin: true`
     (booleans only).
  2. Admin discovers the seeded `customer-a` and `customer-b` demo records
     (no order submission, no project created).
  3. `pm-3` precondition: `pm-3`, the seeded user without direct assignments,
     has no customer coverage — its collection is 200 empty and the
     `customer-b` record is 403 TMF `Error`. Dev keeps the PM demo seed's
     direct assignments for `pm-1` (`customer-a`) and `pm-2` (`customer-a`
     and `customer-b`), so **every coverage assertion uses `pm-3`**; if the
     `pm-3` precondition is false the run stops with a clear message and
     never deletes or edits assignments.
  4. `pm-3` (neither admin nor group admin): probe 200 `{platformAdmin:
     false, groupAdmin: false}` and group list 403.
  5. Group-admin designation gives no coverage: admin creates a second
     temporary group "Smoke PM-3 admin group" administered by `pm-3`
     covering `customer-b` with no members; `pm-3`'s probe is
     `groupAdmin: true`, its list names only that group, and it still gets
     403 on the `customer-b` record (and 200 empty collection); admin
     deletes that group (204) and `pm-3` is back to `{false, false}` with a
     403 list.
  6. Admin creates "Smoke Connectivity PMs" with admin `pm-1`, no members and
     covered customer `customer-b` → 201 + `Location`.
  7. Admin adds `pm-2` as a member (`POST /userGroupMember`) → 201 +
     `Location` (no coverage assertions on `pm-2`: its direct assignments
     stay as seeded).
  8. `pm-1` `GET /userGroupAuthority` → `groupAdmin: true`, and
     `GET /userGroup` names only its administered group.
  9. `pm-1` adds `pm-3` → 201 + `Location`; on the next request `pm-3` reads
     the covered `customer-b` record (200) and sees only `customer-b` in its
     collection, while the `customer-a` record and the `customer-a` filter
     are refused 403 TMF `Error` with the correlation id echoed and no data
     or count headers.
  10. `pm-1` PATCH adding `customer-a` → 403 TMF `Error` with a correlation
      id; the group still covers `customer-b` only, with admins `pm-1` and
      members `pm-2` and `pm-3`.
  11. Admin `/role` and `/userRole` confirm `galaxy-pm` holds the
      `customerProjectManager` role record.
  12. Opt-in only: `--claim-project` (off by default) discovers an unassigned
      `customer-a` project read-only through `GET /customerProject` and lets
      `galaxy-pm` claim it; no project is created, and without the flag no
      project is claimed (the leg reports a skipped `PASS`).
  13. Admin deletes the group → 204; the group is gone (admin GET 404 TMF
      `Error` and absent from the list) and `pm-3` no longer covers
      `customer-b` on the next request (403 TMF `Error` on the record and an
      empty 200 collection).

  The script always deletes the temporary groups it created in a `finally`
  block, also when a leg fails (a `404 NotFound` for a group a leg already
  deleted is accepted; any other non-204 response is reported as a cleanup
  failure), and never touches other dev data (assignments or groups it did
  not create). It never submits an order, so the CPQ simulator `targetUrl`
  is untouched; it never deploys or destroys anything; exit codes 0 pass,
  1 fail, 2 usage/config.

The deploy report records the real Verified Permissions checks (`.isEmpty()`
accepted; the `containsAny` fallback not needed) and the dev-cluster DSQL
checks (`LIKE … ESCAPE '\'` and `CHECK (length(name) BETWEEN 1 AND 200)`
work; no fallback needed). The first live run of the original smoke script
exited 1 on six fresh-state legs because dev's seeded PM demo assignments
give `pm-1` and `pm-2` direct coverage; the fixed script above replaces
those assertions with `pm-3` assertions of the same strictness, and its live
rerun is pending. The deploy-stage gate also checks that
`GALAXY_POLICY_FORCE_FAIL` is absent on the identity-access Lambda and that
no order was submitted by the smoke.

## 8. Accepted residual risks (R-1–R-10) and limitations

Recorded by the threat model (§7) and accepted for the showcase; none is a
blocking finding and none requires a design change now.

| ID | Residual risk | Mitigation / owner note |
|---|---|---|
| **R-1** | A group admin can add any active user, **including themselves**, to a group they administer, giving that user the group's admin-set covered customers (and possibly extending a supervised program manager's union) on the next request. Inherent in the owner's model (group admin manages membership; platform admin controls covered customers). ADR-0051 records it as accepted. | Every membership change is audited (actor, action, target group, outcome, correlation id); platform admins review `userGroup.member.add`/`userGroup.member.remove` and the group roster and can remove the member or the covered customer at any time; no group-admin path changes covered customers or admins; removal revokes on the next request. Security verdict: accepted, not blocking. |
| **R-2** | Policy store validation is `OFF`; a mistake in the additive Cedar policies or engine support for `.isEmpty()` could open an action or deny all group operations. | Additive policies only; stack tests pin counts/statements; the deploy report records the real-VP allow/deny checks (`.isEmpty()` accepted; the `containsAny(context.administeredGroups)` fallback not needed); the fixed smoke's live rerun is pending (task 10.2). Predicate errors fail closed (deny/503). Owner noted in the threat model: `technical-designer`/implementation. |
| **R-3** | Platform admin authority rides the Cognito access token; a removed admin keeps admin until token expiry (up to ~60 min). | Delivered identity model, unchanged. Group-admin authority is data and revokes on the next request. |
| **R-4** | The audit trail is append-only by convention; the shared DSQL role can update/delete audit rows (delivered limitation). | Not introduced or worsened: no update/delete endpoint, same-transaction appends. |
| **R-5** | The audit row for a membership change records the **target group id only** (single `target` column; the member user id/membership id is not a separate field) and carries no email/roles; historical attribution of which member changed is limited. | Accepted; actor + action + time + current roster (with `addedAt`) reveal self-add; admin can revoke. Non-blocking recommendation for a later audit enhancement (a private detail without PII and without changing the spec target). |
| **R-6** | Email substrings in the user-search query string can appear in WAF sampled requests (console, short retention); API Gateway access logs use fixed standard fields without the query string and CloudFront standard logs are disabled. | Accepted low residual; no durable WAF log destination; do not add logging of query strings or emails. A future change could move search to a POST body or add WAF query redaction. |
| **R-7** | The runtime `identity-access` Lambda holds `dsql:DbConnectAdmin` (delivered grant) beyond minimal DML; no route executes DDL. | Accepted delivered posture; no handler builds SQL/DDL dynamically; tables are created by the deploy-time migration custom resource. |
| **R-8** | Existing AppSync live subscriptions keep receiving events until the next connect/subscribe decision after a member is removed (`ttlOverride: 0` prevents cached allows on new decisions; no per-event re-authorization). | Accepted; removal revokes on the next decision/subscription; continuous revocation would be a separate authorization design change. |
| **R-9** | Idempotency replay returns the same principal's stored prior response without a fresh Cedar decision for 24 h; a removed admin/group admin can read back the response of their own earlier successful command (no new write, no new data). | Accepted delivered Powertools semantics; principal- and handler-scoped keys; `assert_no_secrets` on stored responses; 24 h TTL; no cross-principal replay. |
| **R-10** | No per-group hard cap on member or group count beyond the NFR budgets and the 200-reference payload bound; an admin can add up to the active user population (≤ 50 in the showcase). | Accepted low residual at showcase volume (≤ 50 users, ≤ 20 groups, ≤ 10 covered customers per group, ≤ 5 groups per user, ≤ 2,000 rows total across the four tables); admin/group-admin actions only; API throttle (100 rps / 50 burst); all audited. |

Additional accepted limitations:

- **No user provisioning on the screen.** Creating, deactivating or deleting
  user accounts and managing passwords stays the directory/seed path; user
  deactivation stays the delivered command. No new Cognito group, no role
  definition change; `adminFullAccess` and `manageIdentity` unchanged.
- **No project assignment through groups** — group queues, assignment rules
  and replacing the user-id box are roadmap row 33
  (`assign-projects-through-user-groups`). Group administration grants no
  project read or assignment right on its own (ADR-0051).
- **No event for a group change** (ADR-0052). Coverage is resolved at
  decision time by every consumer; group changes are `identity_audit_entry`
  rows only. No simulator, connector, mapping, outbound call or SSRF surface;
  no MCP tool, agent, model profile, prompt, guardrail or eval change.
- **No UI code change in the Project Portal.** Group-admin authority and
  coverage are data, not token claims; the Studio screen gates on the
  booleans-only probe (`GET /userGroupAuthority`), not on `cognito:groups`.
- **Search returns directory fields only** — `User` resources (id, email,
  status, timestamps), case-insensitive substring of the email only, never id,
  roles or direct assignments; `email IS NULL` never matches; `search` combines
  with `status` by AND; for a non-admin the effective status is `active`, so
  `search=…&status=disabled` is `200` with zero items. Wildcards (`%`, `_`,
  `\`) in the term are escaped (`escape_like`) and never act as patterns.
- **No silent allow on any error.** A policy, directory or DSQL outage is
  503; a Cedar deny is 403; the change and its audit row commit or roll back
  together; a PATCH with no effective change writes no audit row.

## 9. Evidence commands

Local checks (run from the repo root; results recorded 2026-12-31 at the docs
stage, smoke self-check re-run 2027-01-01 after the `SMOKE-FIX-1` change):

```bash
# Migration bundle parity (byte-identical copies under infra/lambda/migrations), counts and apply-in-order tests:
uv run --directory infra/lambda/migrations pytest tests -q
# Migrations 0015–0021 shape and idempotence (table/PK/FK/CHECK/UNIQUE, three async indexes, no DDL violations):
uv run pytest services/identity-access/tests/test_identity_access_migrations.py -q
# Shared effective-coverage resolution, policy helper opt-in, reserved context keys:
uv run pytest packages/py-common/tests -q
# identity-access component suite (groups, members, authority probe, user search, demo coverage, router, seed-facing helpers):
uv run pytest services/identity-access/tests -q
# party-account coverage switch and resolution:
uv run pytest services/party-account/tests -q
# Live-channel authorizer shared-coverage switch:
uv run --directory infra/lambda/portal-events-authorizer pytest tests -q
# Seed role record (create once, idempotent re-run, galaxy-pm holds customerProjectManager, galaxy-admin does not):
uv run --directory infra/lambda/seed pytest tests -q
# Contract lint (0 errors, 0 warnings):
npx --yes @redocly/cli lint contracts/openapi/identity-access.yaml contracts/openapi/party-account.yaml
# Change validation:
npx openspec validate add-user-groups --strict
# Generated api-clients from contracts 1.3.0 / 1.0.1:
npm run test -w packages/api-clients
# Shared picker and Studio screen unit tests:
npm run test -w packages/ui-kit
npm run test -w apps/studio
# Changed infra stacks: 23 Identity policies, 33 IdentityAccess routes/permissions, 9 party-account policies, Studio path list:
npm test --workspace @galaxy/infra -- --runInBand test/identity-stack.test.ts test/identity-access-stack.test.ts test/party-account-stack.test.ts test/web-hosting-stack.test.ts test/capability-routing-stack.test.ts test/pm-assignment-config.test.ts
# Smoke script offline self-check (in-process fake API, no network, no AWS):
.venv/bin/python scripts/smoke_user_groups.py --self-check
# Smoke script lint/format:
uv run ruff check scripts/smoke_user_groups.py
uv run ruff format --check scripts/smoke_user_groups.py
```

**Expected (measured 2026-12-31 at this docs stage; smoke self-check
re-measured 2027-01-01):** bundle tests 13 passed; identity-access 294
passed; py-common 714 passed (1 warning); party-account 187 passed (40
warnings); portal-events-authorizer 39 passed; seed 15 passed; Redocly
valid; `add-user-groups` valid; api-clients 15 passed; ui-kit 147 passed
(14 files); Studio 338 passed (17 files); infra 168 passed (6 suites); smoke
self-check 56 `PASS` / 0 `FAIL`, exit 0; ruff check and format on the smoke
script clean. The `test_identity_access_migrations.py` file is part of the
294 identity-access tests.

> **Test stage (tasks 8.1–8.7) is complete.** The contract, security,
> integration and Playwright e2e suites live at
> `tests/contract/test_user_groups.py`, `tests/security/test_user_groups.py`,
> `tests/integration/test_user_groups.py` and
> `tests/e2e/users-and-groups.spec.ts`. `factory/test-report.md` records
> Verdict PASS, 80/80 spec scenarios mapped (0 unmapped, 0 failing) and
> coverage ≥ 80% on every changed package; run them per the design's Test
> design hooks.

**Deploy-stage operator gate (release recorded in the deploy report; the
fixed smoke's live rerun is pending):**

```bash
# Preflight (synth is not deployment; cdk-nag clean):
npm run synth --workspace @galaxy/infra
# The one pre-approved dev release, run once by devops-engineer after the deploy stage is assigned:
node scripts/release.mjs apply --target=dev
# Live smoke, after the release, one live suite at a time, never during a release:
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_user_groups.py
# opt-in only (off by default; claims a real dev project): add --claim-project
```

**Expected (fixed-script live rerun pending):** synth clean; release exit 0
with stacks Identity → IdentityAccess → WebHosting (exit 1/3 routed or
BLOCKED per section 4); the fixed live smoke every line `PASS` and exit 0,
recorded in the change's `factory/deploy-report.md`. The deploy report
records the release, the first live smoke run of the original script (20
PASS / 6 FAIL on seeded data), the real Verified Permissions checks
(`.isEmpty()` accepted; the `containsAny` fallback not needed) and the
dev-cluster `LIKE ESCAPE` / `CHECK length` results; the live smoke rerun of
the fixed script is pending.

## 10. Configuration

No new environment variable, SSM parameter, feature flag or secret is added
in any backend stack. Configuration used and unchanged:

| Setting | Where | Notes |
|---|---|---|
| `GALAXY_DSQL_HOST`, `GALAXY_DSQL_REGION`, `GALAXY_DSQL_USER` | identity-access router Lambda; seed and migration custom resources; party-account Lambdas; portal-events authorizer | Existing: shared Foundation cluster hosting the four new `identity_user_group*` tables and the delivered `identity_*` tables (ADRs 0024/0049 shared-cluster read pattern). |
| `GALAXY_VP_POLICY_STORE_ID`, `verifiedpermissions:IsAuthorized` on the policy store | identity-access router Lambda | Existing: the one `GalaxyIdentity` policy store now carries the five additive actions/entities/policies; party-account adds the two additive permits on the same store. |
| `IDEMPOTENCY_TABLE_NAME`, `GALAXY_IDEMPOTENCY_WAIT_SECONDS` (default 30), `GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES` (default 262144) | identity-access router Lambda | Existing: the shared `galaxy-idempotency` table; commands `userGroup` and `userGroupMember`; 24 h retention; wait budget overrun → `503 CommandInProgress`. |
| `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` | identity-access, party-account, portal-events, project-management, ordering Lambdas | Existing, audiences unchanged (web client and the registered M2M clients). M2M clients hold no permit for the new group actions (`principal is User`). |
| `GALAXY_OCC_*` retry defaults | shared `galaxy_common.db.transaction` | Existing: whole-transaction OCC retry ≤ 5 with jittered backoff; exhaustion → 503. |
| `VITE_IDENTITY_ACCESS_API_BASE_URL` | Studio runtime config (`infra/lib/web-hosting-stack.ts` sets `/`) | New optional public identifier (default `''` = same-origin). Not a secret. The Studio client base path is `/tmf-api/identityAccessManagement/v1`. |
| CloudFront Studio distribution | `infra/lib/web-hosting-stack.ts` | Existing distribution gains the `/tmf-api/identityAccessManagement/*` behavior pointing at the identity-access API origin; CSP `connect-src 'self'` unchanged; Portal forwarding unchanged; no new distribution, WAF rule, certificate or origin. |
| `GALAXY_POLICY_FORCE_FAIL` | test-only toggle | **Never** set by any stack and absent in dev (stack tests and the smoke assert its absence on the identity-access Lambda). Forces the fail-closed 503 path only for tests. |

Secrets are unchanged and referenced by name only: the seeded demo users'
passwords (`galaxy/dev/identity/admin-user-password`,
`galaxy/dev/identity/pm-user-password`,
`galaxy/dev/identity/fixture-<username>-password`), read at run time by the
smoke script and never printed. No model API key, credential or new secret
is involved; this runbook contains no secret, token, email or real customer
data — only the demo customer keys (`customer-a`, `customer-b`).
