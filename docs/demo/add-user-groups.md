# Demo: add-user-groups — user groups, group admins and group-based customer coverage

**Change `add-user-groups`** (roadmap row 32, the prerequisite for row 33).
An administrator creates the user group **"Connectivity PMs"** on the Studio
Users and groups screen covering Customer B, with `pm-1` and `pm-2` as
members and `pm-1` as the group admin. Both members see Customer B's
projects, read Customer B's customer records and subscribe to Customer B's
live project updates — `pm-1` covers `customer-a` directly and `pm-2` covers
`customer-a` and `customer-b` from the seeded PM demo data, so membership of
the group covers Customer B for both as well. `pm-3`, the seeded project
manager with no direct customer assignment, is refused Customer B before the
group exists and gets Customer B's coverage from the group membership on the
next request after `pm-1` adds them. `galaxy-pm` (whose seeded
`customerProjectManager` role record now exists) claims a Customer A project
it covers. `pm-1` opens the screen, sees only that group with no user roles
or direct customers, adds `pm-3` from the picker and is refused on changing
the group's admins or covered customers (403 `Forbidden` with the reason and
correlation id). The administrator's audit trail lists every change.

About **5 minutes** of beats against the deployed dev environment, plus the
setup below done once beforehand. Every beat names the exact screen step or
request and its expected observable result. Deep dive and operations:
[`docs/runbooks/user-groups.md`](../runbooks/user-groups.md). Design
[`openspec/changes/add-user-groups/design.md`](../../openspec/changes/add-user-groups/design.md),
ADRs [0051](../adr/0051-group-administration-and-program-manager-oversight.md)
(oversight model) and
[0052](../adr/0052-user-group-commands-sync-only.md) (sync-only commands).
Specs:
[`identity-access`](../../openspec/changes/add-user-groups/specs/identity-access/spec.md),
[`party-account`](../../openspec/changes/add-user-groups/specs/party-account/spec.md),
[`studio`](../../openspec/changes/add-user-groups/specs/studio/spec.md).
Threat model:
[`factory/threat-model.md`](../../openspec/changes/add-user-groups/factory/threat-model.md).

## Setup (before the demo)

- **Release and live smoke status.** The deploy report
  ([`factory/deploy-report.md`](../../openspec/changes/add-user-groups/factory/deploy-report.md))
  is the record: the one pre-approved dev release
  (`node scripts/release.mjs apply --target=dev`, order Identity →
  IdentityAccess → WebHosting) ran, and the first live smoke run of the
  original script exited 1 on six fresh-state legs that assumed `pm-1`/`pm-2`
  had no coverage — dev keeps the seeded PM demo assignments. The smoke
  script now uses `pm-3` for every coverage assertion and its **live rerun
  is pending**; do not claim the live smoke passed until the deploy report
  records it. The screen and API steps below need the release.
  `Galaxy-dev-Identity` carries the five additive Cedar
  actions/entities/policies, migrations 0015–0021 and the seed role record;
  `Galaxy-dev-IdentityAccess` carries the eight new routes;
  `Galaxy-dev-WebHosting` forwards `/tmf-api/identityAccessManagement/*` to
  the identity-access API for Studio and sets
  `VITE_IDENTITY_ACCESS_API_BASE_URL: '/'` in the Studio runtime config.
  No new stack, seed script or simulator is needed.
- `infra/cdk-outputs.dev.json` present; valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- **Seed state** (two idempotent seeds; this is the real seeded demo data,
  not drift — never edit or delete it): the identity seed provides
  `galaxy-admin` (`admin`), `galaxy-pm` (`customerProjectManager`, assigned
  directly to `customer-a`, now with the `customerProjectManager` role
  record), the active `customerProjectManager` fixtures `pm-1`, `pm-2`,
  `pm-3`, `pm-noemail` and `ops-1` (`orderOperations`). The PM demo seed
  (`scripts/seed_pm_assignment_and_checklists.py`) adds the demo assignments
  and supervision through the delivered APIs: **`pm-1` → `customer-a`**,
  **`pm-2` → `customer-a` and `customer-b`**, **`pm-3` no direct
  assignment**, **`pgm-1` (`programManager`) supervises `pm-1` and `pm-2`**
  (`/programAssignment`), plus the demo role rows and `/userRole`
  memberships (`pm-1`, `pm-2`, `pgm-1` `programManager`, `internal-ro-1`
  `internalReadOnly`). `pm-3` is the no-coverage user for every
  group-coverage assertion. Customers `customer-a` "Customer A" and
  `customer-b` "Customer B" in `identity_demo_customer`, each with a demo
  record. **No user group is seeded** — the demo creates "Connectivity PMs"
  and deletes it in the reset. Passwords are read from Secrets Manager at
  run time and never printed: `galaxy/dev/identity/admin-user-password`,
  `galaxy/dev/identity/pm-user-password`,
  `galaxy/dev/identity/fixture-<username>-password` (which covers `pm-1`,
  `pm-2`, `pm-3` and `pgm-1`).
- **Dev operational rules:** dev Lambda concurrency is limited to 10 — run
  live suites one at a time and never during a release; never run
  `tests/integration/test_project_management_dev.py`; dev teardown is
  human-only. This change submits no order.
- **Live data is live.** Dev data drifts; discover ids at demo time with the
  commands below, never hard-code them. The screen does not create projects,
  customers or users.
- **Operator commands.** The shell, `curl` and `jq` commands below are
  operator commands against the deployed dev environment; the release and
  live-check state is recorded in the deploy report.

Shell setup (from the repo root; secrets read at run time, never echoed):

```bash
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
PA_BASE=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-PartyAccount']['ApiEndpoint'])")
STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
PORTAL_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['PortalUrl'])")
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")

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
GALAXY_PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)
PM1_TOKEN=$(sign_in pm-1 galaxy/dev/identity/fixture-pm-1-password)
PM2_TOKEN=$(sign_in pm-2 galaxy/dev/identity/fixture-pm-2-password)
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PGM1_TOKEN=$(sign_in pgm-1 galaxy/dev/identity/fixture-pgm-1-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
PM2_SUB=$(sub_of "$PM2_TOKEN")
PM3_SUB=$(sub_of "$PM3_TOKEN")
GALAXY_PM_SUB=$(sub_of "$GALAXY_PM_TOKEN")
```

**Discovery (as admin, read-only):** the two demo records, the two seeded
party-account customer references (run the delivered party-account sync once
if the projection is empty: `POST $PA_BASE/galaxy/party-account/v1/syncRun`
with an `Idempotency-Key` as admin, scope `all`), and the projects of the
seeded customers.

```bash
# Demo records: one record per seeded customer (RECORD_A = customer-a, RECORD_B = customer-b):
curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.id) \(.customer.id)"'
RECORD_B=$(curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.customer.id == "customer-b") | .id' | head -1)
RECORD_A=$(curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.customer.id == "customer-a") | .id' | head -1)

# Party-account customer references (platform id + external id):
curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.id) \([.externalId[]?.id])"'
CUST_A_ID=$(curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select([.externalId[]?.id] | index("customer-a")) | .id' | head -1)
CUST_B_ID=$(curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select([.externalId[]?.id] | index("customer-b")) | .id' | head -1)

# Projects: find a customer-b project (PROJ_B) and an unassigned active customer-a project (PROJ_A):
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.id) \(.customerExternalId) owner=\(.ownerUserId // "-") state=\(.state)"'
PROJ_B=$(curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.customerExternalId == "customer-b") | .id' | head -1)
PROJ_A=$(curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.customerExternalId == "customer-a" and .state == "active" and (.ownerUserId == null)) | .id' | head -1)
```

**Expected:** two non-empty `RECORD_*` ids (one `customer-b`, one
`customer-a`); one platform id per seeded party-account customer reference
(`CUST_A_ID`, `CUST_B_ID`; empty only if the party-account projection has not
synced yet); a `customer-b` project `PROJ_B` and an unassigned active
`customer-a` project `PROJ_A` **when they exist in dev**. If no `customer-b`
project exists, skip the project and live-channel lines of Beat 2 (no project
is created by this change) and keep the seeded demo-record and party-account
reads; if no unassigned `customer-a` project is discoverable, skip the claim
in Beat 3 — the smoke script only claims with the opt-in `--claim-project`
flag (off by default), as described there.

> Every refusal below is a real policy decision in dev (Amazon Verified
> Permissions, fail closed) with a TMF `Error` body (`code`, `reason`),
> no data and no count headers, and an echoed `X-Correlation-Id` with a
> matching `identity_audit_entry` row.

## Beat 0 — Before the group: the seeded assignments and the no-coverage user (0:30)

The seeded PM demo data is `pm-1` → `customer-a` and `pm-2` → `customer-a`
and `customer-b`, with `pgm-1` supervising `pm-1` and `pm-2`. `pm-3` has no
direct customer assignment and is in no group yet — it is the user whose
group-only coverage the demo proves.

```bash
# Admin lists the seeded direct customer assignments (pm-1, pm-2, pm-3):
curl -s "$ID_BASE/customerAssignment?user=$PM1_SUB&limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'
curl -s "$ID_BASE/customerAssignment?user=$PM2_SUB&limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'
curl -s "$ID_BASE/customerAssignment?user=$PM3_SUB&limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'

# pm-3 (no direct assignment, no group) reads the seeded customer-b demo record and collection:
curl -si "$ID_BASE/demoCustomerRecord/$RECORD_B" \
  -H "Authorization: Bearer $PM3_TOKEN" \
  -H "X-Correlation-Id: $(uuidgen)" | sed -n '1p;/^x-correlation-id:/Ip'
curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $PM3_TOKEN" \
  | jq 'length'

# pm-3's party-account view is empty and a Customer B reference read is refused (once synced):
curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $PM3_TOKEN" | jq 'length'
curl -si "$PA_BASE/tmf-api/customerManagement/v5/customer/$CUST_B_ID" -H "Authorization: Bearer $PM3_TOKEN" | sed -n '1p'
```

**Expected:** `pm-1` has `1` assignment (`customer-a`), `pm-2` has `2`
(`customer-a` and `customer-b`), `pm-3` has `0`;
`HTTP/2 403` for `pm-3` on the `customer-b` record with a TMF `Error`
(`reason` `Forbidden`), **no record data**, the correlation id echoed, and a
`200` empty collection. Party-account (once the sync projection exists):
`pm-3`'s customer collection is `200` empty and the direct read of the
Customer B reference is `403` with no item data. The same refusal applies to
a `customer-b` project for `pm-3`. Being a group admin grants no coverage on
its own (the fixed smoke proves that with a temporary group administered by
`pm-3` covering `customer-b`; see the runbook section 7).

## Beat 1 — Admin opens the screen and creates "Connectivity PMs" (1:00)

**Demo-story beat:** *an administrator opens the Studio Users and groups
screen, creates the group "Connectivity PMs" covering Customer B, adds `pm-1`
and `pm-2` from the user picker and names `pm-1` its group admin.*

1. Sign in at `$STUDIO_URL` as `galaxy-admin` and open **Users and groups**
   (`/admin/users-and-groups`). The screen's first and only request is
   `GET /userGroupAuthority`: **200** with
   `{"id": "authority", "href": "/tmf-api/identityAccessManagement/v1/userGroupAuthority", "@type": "UserGroupAuthority", "platformAdmin": true, "groupAdmin": false}`
   (booleans only, no group or user data). The **User groups** and **Users**
   sections load (`GET /userGroup`, `GET /user`, `GET /role`, `GET /userRole`,
   `GET /customerAssignment`, `GET /demoCustomer`).
2. Click **New group** (the dialog is titled "New group"). In **Group name**
   type `Connectivity PMs` — the only free-text field, never an identifier.
3. In **Administrators**, type `pm-1` and click the `pm-1` entry. In
   **Members**, select the `pm-1` and `pm-2` entries. In **Covered
   customers**, type `B` — the list shows only Customer B — and select
   **Customer B**.
4. Click **Create group**.

```bash
# Same operation through the API (201 + Location):
curl -si -X POST "$ID_BASE/userGroup" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" \
  -d '{"name":"Connectivity PMs","administrators":[{"id":"'"$PM1_SUB"'"}],"members":[{"id":"'"$PM1_SUB"'"},{"id":"'"$PM2_SUB"'"}],"coveredCustomers":[{"id":"customer-b"}]}'

# Capture the new group id and read it back as admin:
GROUP_ID=$(curl -s "$ID_BASE/userGroup?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.name == "Connectivity PMs") | .id')
curl -s "$ID_BASE/userGroup/$GROUP_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{id, name, administrators: [.administrators[].id], members: [.members[].user.id], coveredCustomers: [.coveredCustomers[].id]}'
```

**Expected:** the screen shows "Connectivity PMs" with administrator `pm-1`,
members `pm-1`, `pm-2`, covered customer Customer B, and re-opening the
screen still shows the saved group. API: `HTTP/2 201` with
`Location: /tmf-api/identityAccessManagement/v1/userGroup/<group-id>`,
`@type: "UserGroup"`, the two `UserGroupMemberRef` members (each carrying its
own `id`/`href` — the id used later by `DELETE /userGroupMember/{id}`), and
`coveredCustomers` `["customer-b"]`. Audit: one `userGroup.create` row with
target `<group-id>`, outcome `success`, actor `galaxy-admin`'s `sub`.

> Note: `pm-1` is both the group admin and a member; adding an admin (or
> themselves) as a member is allowed and audited — accepted residual R-1.
> With the seeded data, membership of the group covers Customer B for
> `pm-1` (whose direct coverage is `customer-a`) and for `pm-2` (who already
> covers `customer-a` and `customer-b` directly); the group-only effect is
> proved with `pm-3` in Beat 4.

## Beat 2 — Members' reads: Customer B's records, project and live channel (1:15)

**Demo-story beat:** *on their next request both `pm-1` and `pm-2` see Customer
B's projects, read Customer B's customer records and subscribe to Customer
B's live project updates.*

`pm-1` covers `customer-a` directly and `customer-b` through the group
membership; `pm-2` covers both directly from the PM demo seed plus the group
membership. Both are members of "Connectivity PMs".

```bash
# Customer B's demo record for both members (identity-access, shared coverage):
curl -s -o /dev/null -w '%{http_code}\n' "$ID_BASE/demoCustomerRecord/$RECORD_B" -H "Authorization: Bearer $PM1_TOKEN"
curl -s -o /dev/null -w '%{http_code}\n' "$ID_BASE/demoCustomerRecord/$RECORD_B" -H "Authorization: Bearer $PM2_TOKEN"
curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $PM1_TOKEN" \
  | jq -r '[.[].customer.id] | unique'

# Customer B through party-account (TMF629): pm-2 covers both seeded customers
curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $PM2_TOKEN" \
  | jq -r '[.[].externalId[]?.id] | unique'
curl -s -o /dev/null -w '%{http_code}\n' "$PA_BASE/tmf-api/customerManagement/v5/customer/$CUST_B_ID" -H "Authorization: Bearer $PM2_TOKEN"
curl -s -o /dev/null -w '%{http_code}\n' "$PA_BASE/tmf-api/customerManagement/v5/customer?externalId=customer-b" -H "Authorization: Bearer $PM2_TOKEN"

# Seeded supervision: pgm-1 oversees pm-1 and pm-2 (optional check of the supervised union)
curl -s "$PA_BASE/tmf-api/customerManagement/v5/customer?limit=50" -H "Authorization: Bearer $PGM1_TOKEN" \
  | jq -r '[.[].externalId[]?.id] | unique'
```

**Expected:** `pm-1` and `pm-2` both read the `customer-b` demo record `200`;
`pm-1`'s collection lists the records of both seeded customers it covers,
`["customer-a","customer-b"]`; party-account: `pm-2`'s customer collection
lists both seeded references, `["customer-a","customer-b"]` (once synced),
the direct Customer B reference read is `200` and the `externalId=customer-b`
filter is `200`; `pgm-1`'s collection also lists `["customer-a","customer-b"]`
(the supervised union of `pm-1` and `pm-2`). **The group-only proof is
`pm-3`:** in Beat 0 `pm-3` (no direct assignment) was refused the
`customer-b` record and saw an empty collection; after `pm-1` adds `pm-3` in
Beat 4, `pm-3` reads the record `200`, sees only `["customer-b"]` in its
collection, and is refused `customer-a`. No assignment is made to `pm-3` —
the coverage comes from the group membership crossed with the group's
covered customers, applied on the very next request with no cache and no
redeploy.

- **Customer B's projects (project-management, unchanged code inherits the
  shared coverage):** `pm-1`/`pm-2` list `GET $PM_BASE/customerProject?limit=100`
  → `200` showing the projects of the customers they cover, including Customer
  B; `GET $PM_BASE/customerProject/$PROJ_B` → `200` (`customerExternalId:
  "customer-b"`). `pm-3` (before Beat 4's membership: no coverage) does not
  see `PROJ_B` in its list and its direct read is `403`. (If dev has no
  `customer-b` project, skip these lines; nothing is created by this change.)
- **Customer B's live project channel (Project Portal + AppSync Events
  authorizer):** sign in at `$PORTAL_URL` as `pm-2` and open
  `/projects/<PROJ_B>`: the project loads and the `/projects/<PROJ_B>`
  subscription is authorized (the authorizer resolves the shared coverage
  and re-decides on connect/subscribe with `ttlOverride: 0`). Signing in as
  `pm-3` (no direct assignment, no group before Beat 4) and opening the same
  address shows the project read refused `403` and the subscription refused.
  (Skip when dev has no `customer-b` project.)

## Beat 3 — `galaxy-pm` holds the seeded role record and claims a Customer A project (0:45)

**Demo-story beat:** *`galaxy-pm` (whose seeded role record now exists) claims
a project it covers.*

```bash
# Admin confirms the seeded role record and galaxy-pm's role assignment:
curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.name == "customerProjectManager") | "\(.id) \(.name)"'
curl -s "$ID_BASE/userRole?user=$GALAXY_PM_SUB&limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.role.name)"'

# galaxy-pm discovers an unassigned active customer-a project and claims it:
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $GALAXY_PM_TOKEN" \
  | jq -r '.[] | "\(.id) \(.customerExternalId) owner=\(.ownerUserId // "-") state=\(.state)"'
curl -si -X POST "$PM_BASE/customerProject/$PROJ_A/claim" \
  -H "Authorization: Bearer $GALAXY_PM_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "X-Correlation-Id: $(uuidgen)" | sed -n '1p;/^x-correlation-id:/Ip'
```

**Expected:** the `customerProjectManager` role row exists and `galaxy-pm`
holds it (the Users table on the admin screen shows the role and direct
customer Customer A); `galaxy-pm`'s project list returns only `customer-a`
projects; the claim is `HTTP/2 200` with the project body showing
`ownerUserId` = `galaxy-pm`'s `sub`. Without the role record the claim would
be refused `400 InvalidTarget` (ownership must not outrun the customer
scope); the idempotent seed get-or-creates the role row and the
`identity_user_role` row, so a re-run adds nothing and `galaxy-admin` does not
get the role. If no unassigned `customer-a` project is discoverable, skip the
claim (no project is created). The fixed smoke script claims a project only
when the opt-in `--claim-project` flag is passed (off by default); the deploy
report records that the first smoke run claimed one unassigned `customer-a`
project before that flag existed.

## Beat 4 — Group admin `pm-1`: only that group, adds `pm-3`, refused on covered customers/admins (1:00)

**Demo-story beat:** *`pm-1` opens the screen, sees only that group and no
user roles or direct customers, adds `pm-3` from the picker, and cannot
change the group's admins or covered customers.*

1. Sign in at `$STUDIO_URL` as `pm-1` and open **Users and groups**.
   `GET /userGroupAuthority` returns **200**
   `{"platformAdmin": false, "groupAdmin": true, ...}` (booleans only). The
   screen loads **only** `GET /userGroup` (no `/user`, `/role`, `/userRole`,
   `/customerAssignment` or `/demoCustomer`).
2. The **User groups** table lists only **Connectivity PMs**; its
   administrators and covered customers are read-only text (no picker, no
   rename control); there is **no Users section**, no role or direct-customer
   value, field or control, and only **Manage members** is offered.
3. Click **Manage members** (dialog "Manage members — Connectivity PMs"),
   type `pm-3` in **Add members** — the picker calls `GET /user?search=pm-3`
   and lists active matching users (email label; `User` fields only, no roles
   or direct customers) — select `pm-3` and click **Save members**.

```bash
# Group admin probe and group list from the CLI (the same requests the screen makes):
curl -s "$ID_BASE/userGroupAuthority" -H "Authorization: Bearer $PM1_TOKEN" \
  | jq '{platformAdmin, groupAdmin}'
curl -si "$ID_BASE/userGroup?limit=50" -H "Authorization: Bearer $PM1_TOKEN" \
  | sed -n '1p;/^x-total-count:/Ip'
curl -s "$ID_BASE/userGroup?limit=50" -H "Authorization: Bearer $PM1_TOKEN" \
  | jq -r '.[] | "\(.id) \(.name)"'

# pm-1 adds pm-3 as a member (201 + Location):
curl -si -X POST "$ID_BASE/userGroupMember" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" \
  -d '{"group":{"id":"'"$GROUP_ID"'"},"user":{"id":"'"$PM3_SUB"'"}}'

# pm-3, whose only coverage now comes from the group, reads on the next request:
curl -s -o /dev/null -w '%{http_code}\n' "$ID_BASE/demoCustomerRecord/$RECORD_B" \
  -H "Authorization: Bearer $PM3_TOKEN"
curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $PM3_TOKEN" \
  | jq -r '[.[].customer.id] | unique'
# An uncovered customer-a record and filter are refused with no data:
curl -si "$ID_BASE/demoCustomerRecord/$RECORD_A" -H "Authorization: Bearer $PM3_TOKEN" \
  -H "X-Correlation-Id: $(uuidgen)" | sed -n '1p;/^x-correlation-id:/Ip'
curl -si "$ID_BASE/demoCustomerRecord?customer=customer-a&limit=50" -H "Authorization: Bearer $PM3_TOKEN" | sed -n '1p'

# pm-1 attempts to widen the group's covered customers (the forbidden change):
curl -si -X PATCH "$ID_BASE/userGroup/$GROUP_ID" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" \
  -d '{"coveredCustomers":[{"id":"customer-a"}]}' | sed -n '1p;/^x-correlation-id:/Ip'

# Admin confirms the group still covers customer-b only, with pm-3 a member:
curl -s "$ID_BASE/userGroup/$GROUP_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{coveredCustomers: [.coveredCustomers[].id], members: [.members[].user.id]}'
```

**Expected:** probe `200` `{"platformAdmin": false, "groupAdmin": true}`;
group list `HTTP/2 200` with `X-Total-Count: 1` and only "Connectivity PMs";
member add `HTTP/2 201` with
`Location: /tmf-api/identityAccessManagement/v1/userGroupMember/<membership-id>`
and a `UserGroupMember` body. On the next request `pm-3` — with no direct
assignment, so the coverage is the group's alone — reads the `customer-b`
record `200`, sees only `["customer-b"]` in its collection, and is refused
`403 Forbidden` on the `customer-a` record and on the `customer-a` filter
(TMF `Error`, no data, no count headers); the smoke script asserts the same
next-request set for `pm-3`. The PATCH is `HTTP/2 403` with a TMF `Error`
(`reason` `Forbidden`, `X-Correlation-Id` echoed, **no group data**),
`coveredCustomers` stays `["customer-b"]` and `members` is `[pm-1, pm-2,
pm-3]`. The same `403` applies to a rename (`{"name": ...}`) and to changing
`administrators`, and to `GET /userGroup/{id}` of a group `pm-1` does not
administer (unknown and other-group ids look identical: no existence oracle).
The refused PATCH wrote one `request.denied` audit row (target
`UserGroup:<group-id>`, outcome `denied`, actor `pm-1`'s `sub`, correlation
id from the response).

> `pm-1` adding `pm-3` (or any active user, including themselves) to a group
> they administer is accepted residual R-1; every change is audited and the
> platform admin can remove the member or the covered customer at any time.

## Beat 5 — The administrator's audit trail lists every change (0:30)

**Demo-story beat:** *the administrator's audit trail lists every change.*

```bash
# The group creation, the membership added by the group admin, and refusals:
curl -s "$ID_BASE/auditEntry?action=userGroup.create&limit=10" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.createdAt) \(.actorKind) \(.action) target=\(.target) \(.outcome) \(.correlationId)"'
curl -s "$ID_BASE/auditEntry?action=userGroup.member.add&limit=10" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.createdAt) \(.actorKind) \(.action) target=\(.target) \(.outcome) \(.correlationId)"'
curl -s "$ID_BASE/auditEntry?action=request.denied&outcome=denied&limit=10" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.createdAt) \(.action) target=\(.target) \(.outcome) \(.correlationId)"'
```

**Expected:** `userGroup.create` with actor `galaxy-admin`'s `sub`, target
`<group-id>`, outcome `success`, the creation correlation id; `userGroup.member.add`
with actor `pm-1`'s `sub`, target `<group-id>`, outcome `success`, the member-add
correlation id; `request.denied` rows with outcome `denied` for the demo's
refused reads, including actor `pm-1`'s `sub`, target `UserGroup:<group-id>`,
the refused-PATCH correlation id (and actor `pm-3`'s `sub` for the Beat 0
refusal; filter by the correlation id echoed on the response to pick one).
Audit reads stay admin-only: `pm-1` calling `GET $ID_BASE/auditEntry` gets
`403`. The audit row targets the **group id only** (R-5; the membership id is
not a separate audit field). An admin PATCH edit would write one row per
changed aspect (`userGroup.rename`, `userGroup.admins.update`,
`userGroup.members.update`, `userGroup.customers.update`); validation and
conflict refusals (400/404/409) write no audit row. Optional exact lookup by
correlation id on the shared DSQL cluster (see the runbook's `dsql_q`):
`SELECT action, target, outcome FROM identity_audit_entry WHERE correlation_id = '<x-correlation-id>'`.

## Reset (after the demo)

1. **Delete the group** (admin). UI: Users and groups → delete **Connectivity
   PMs** → confirm **Delete group**. API:

   ```bash
   curl -si -X DELETE "$ID_BASE/userGroup/$GROUP_ID" \
     -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: $(uuidgen)" | sed -n '1p'
   curl -si "$ID_BASE/userGroup/$GROUP_ID" -H "Authorization: Bearer $ADMIN_TOKEN" | sed -n '1p'
   curl -si "$ID_BASE/demoCustomerRecord/$RECORD_B" -H "Authorization: Bearer $PM3_TOKEN" | sed -n '1p'
   curl -s "$ID_BASE/demoCustomerRecord?limit=200" -H "Authorization: Bearer $PM3_TOKEN" | jq 'length'
   curl -s -o /dev/null -w '%{http_code}\n' "$ID_BASE/demoCustomerRecord/$RECORD_B" -H "Authorization: Bearer $PM2_TOKEN"
   ```

   **Expected:** `HTTP/2 204` with no body; admin `GET` `404 NotFound`; `pm-3`
   (the group-only member) is `403 Forbidden` on the `customer-b` record on
   the next request with an empty collection (coverage revoked on the next
   request, no redeploy). `pm-2` still gets `200` — its seeded direct
   assignments to `customer-a` and `customer-b` were never touched. The
   delete writes `userGroup.delete` (target `<group-id>`, outcome `success`).
   To restore the seeded state without deleting the group, PATCH
   `{"members": [], "coveredCustomers": []}` as admin (an empty `members` /
   `coveredCustomers` clears the set; `administrators` must keep at least one
   member) and remove `pm-3`.
2. **Claimed project (Beat 3).** No unclaim endpoint exists; the claim is a
   delivered project-management command. Either leave the project owned by
   `galaxy-pm` (record the project id), or — if another active
   `customerProjectManager` covering `customer-a` exists — hand it back with
   the delivered transfer: `POST $PM_BASE/customerProject/$PROJ_A/transfer`
   as `galaxy-pm` (or an admin) with `Idempotency-Key` and body
   `{"targetOwner": "<pm-sub>"}`. No project was created and no order was
   submitted by this demo. The fixed smoke script claims nothing unless the
   opt-in `--claim-project` flag is passed.
3. **Seed state otherwise unchanged.** No user, role, customer or party
   reference was created or removed; the seeded PM demo assignments and
   supervision (`pm-1` → `customer-a`; `pm-2` → `customer-a` and
   `customer-b`; `pgm-1` supervising `pm-1` and `pm-2`; `pm-3` none) stay
   exactly as seeded; the party-account sync is an idempotent upsert and
   needs no reset. The smoke script always deletes the temporary groups it
   created in a `finally` block, also after a failed leg (it created the
   pm-3-admin group and "Smoke Connectivity PMs"), and checks the
   revocation.

## Gate and error reasons in this demo

| Reason | Status | Where it appears in the beats |
|---|---|---|
| `Forbidden` | 403 | Beat 0 (`pm-3` `customer-b` record and collection before membership), Beat 2 (`pm-3` project/live read before membership), Beat 4 (`pm-3` customer-a record and filter next request; group-admin PATCH of covered customers, rename/admins, other group), Beat 5 (`pm-1` on `/auditEntry`), Reset (`pm-3` record after delete) |
| `NotFound` | 404 | Reset (admin GET of the deleted group); admin unknown/malformed group id (not shown) |
| `Conflict` | 409 | Not shown: duplicate group name (case/whitespace-insensitive), duplicate member with a new key, `PATCH administrators: []`; an idempotent replay with the same key returns the original 201 instead |
| `InvalidInput` | 400 | Not shown: blank/over-200-character name, unknown user or customer, `null` in a merge patch, blank or >100-character `search`; on the claim: no coverage or no active PM role record (`InvalidTarget`) |
| `MissingIdempotencyKey` | 400 | Not shown: a `POST`/`PATCH`/`DELETE` on the new routes without `Idempotency-Key` |
| `AlreadyClaimed` | 409 | Beat 3 only if the project was claimed concurrently by another caller |
| `PolicyServiceUnavailable` | 503 | Not forced in dev (`GALAXY_POLICY_FORCE_FAIL` is a test-only toggle, absent on the dev Lambda); proven in tests and the runbook |
| `CommandInProgress` | 503 | Not shown: a concurrent duplicate on the same `Idempotency-Key` beyond the wait budget (`GALAXY_IDEMPOTENCY_WAIT_SECONDS`, default 30 s); retry the same key |
| `Unauthorized` | 401 | Not shown: missing or invalid access token |

## Accepted limitations and out of scope

- **Group-admin self-add accepted and audited (R-1).** A group admin can add
  any active user, including themselves, to a group they administer; the
  platform admin controls the group's covered customers and can remove the
  member or the customer at any time. Every membership change is audited.
- **Audit target is the group id only (R-5).** `identity_audit_entry` has a
  single `target` column; a membership change records actor, action, target
  group, outcome, timestamp and correlation id — not the member id — and no
  email or roles. The current roster (with `addedAt`) shows who is a member.
- **No project assignment through user groups — roadmap row 33
  (`assign-projects-through-user-groups`) is not included.** Group
  administration grants no project read or assignment right on its own; a
  group admin who is not a member covers nothing. Beat 4 shows only
  membership management.
- **No user provisioning on the screen.** Creating, deactivating or deleting
  user accounts and managing passwords stay the directory/seed path; user
  deactivation stays the delivered command. No new Cognito group and no role
  definition change. Roles and direct customer assignments remain editable
  by platform admins only (`manageIdentity`); the group-admin view shows no
  role or direct-customer values or controls.
- **No event for a group change** (sync-only commands per ADR-0052). Coverage
  is resolved at decision time by every consumer on its next request; the
  live authorizer re-decides on the next connect/subscribe (`ttlOverride:
  0`). An already-open live connection keeps receiving events until its next
  subscribe decision (R-8).
- **Policy store validation is `OFF`.** The additive Cedar statements are
  pinned by stack tests; the deploy report records the real Verified
  Permissions checks (`.isEmpty()` accepted; the documented
  `containsAny(context.administeredGroups)` fallback, semantically
  identical, not needed). A predicate failure denies (fail closed), never
  allows. The fixed smoke's live rerun is pending — see the deploy report
  for the live state.
- **The seeded PM demo assignments are deliberate demo data, not drift.**
  `pm-1` → `customer-a`, `pm-2` → `customer-a` and `customer-b`, `pm-3` none,
  `pgm-1` supervising `pm-1` and `pm-2` (PM demo seed). The demo and the
  smoke script never edit or delete them; group coverage is asserted
  through `pm-3`.
- **Other accepted residuals from the threat model** — the admin role rides
  the Cognito token (~60-minute staleness, R-3); the audit trail is
  append-only by convention (R-4); WAF sampled requests can carry the search
  URI for a short retention (R-6); the runtime Lambda holds `DbConnectAdmin`
  (R-7); a replay returns the stored response for 24 h (R-9); no per-group
  hard cap beyond NFR budgets and the 200-reference payload bound (R-10). See
  the runbook section 8.
- **No change to** `project-management`, `product-ordering`,
  `service-ordering`, `notifications`, `integration-hub`, `service-catalog`
  product code, the Project Portal UI, events, queues, simulators, MCP tools,
  agents, secrets or the architecture brief.

## Talking points

- **TMF standards:** the group resources are TMF672-shaped Galaxy extension
  resources (`userGroup`, `userGroupMember`, `userGroupAuthority`) under
  `/tmf-api/identityAccessManagement/v1` in TMF630 style — `id`/`href`/`@type`,
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`,
  `application/merge-patch+json` for PATCH, the TMF `Error` schema with
  `code`/`reason`, `Idempotency-Key` on every command (24 h principal-scoped
  records, replay returns the original status/body/`Location` with the current
  correlation id and performs no second write). Contracts:
  `identity-access.yaml` **1.3.0** (additive minor) and `party-account.yaml`
  **1.0.1** (documentation only — paths and shapes unchanged);
  `packages/api-clients` regenerated. Existing reads remain TMF629 (customer),
  TMF632 (partyRole), TMF666 (account) and TMF701 (customerProject).
- **One coverage rule, one implementation:** direct assignments ∪
  group-covered customers, resolved at decision time by
  `galaxy_common.directory` (`UNION ALL` plus Python dedupe — DSQL has no
  distinct `UNION`), and for a `programManager` the union with the
  **effective** coverage of its supervised PMs. The same resolution feeds the
  Cedar `assignedCustomers` context, the SQL row filters, the claim/assign
  target check, `party-account` reads and `resolvePartyContext`, the
  `demoCustomerRecord` collection and the AppSync authorizer — no second
  implementation, no cache, no projection, so membership changes take effect
  on the next request and removals revoke on the next request. Callers with
  neither group membership nor the program-manager role keep identical
  results.
- **Two authorities, one oversight model (ADR-0051):** group administration
  is per-group DSQL data (`identity_user_group_admin`) resolved into the
  reserved Cedar context keys `administeredGroups` and `targetGroup` only by
  the identity-access group call sites; it can read its own groups, search
  the active directory and add/remove their members — nothing else.
  Program-manager supervision stays as delivered (ADR-0024). Neither implies
  the other; group administration grants no project read, assignment or
  coverage. Admins ride the unchanged `adminFullAccess`; `manageIdentity`,
  `readAudit` and the delivered permits are untouched. The five new policies
  all carry `principal is User` so M2M client tokens get 403 on every new
  route and the probe.
- **Policy as code, additive and fail closed:** five new Cedar actions,
  five entity types and five policies in `infra/lib/identity-stack.ts` (18 →
  23 policies, `action ==` 12 → 17, role-keyed 15 unchanged, schema actions
  54 → 59; validation `OFF`); the only Cedar change outside that stack is
  the pair of additive `programManager` `readPartyData` permits in
  `infra/lib/party-account-stack.ts` (7 → 9 policies) so a program manager's
  supervised union is admitted. One `IsAuthorized` per request (3 s timeout,
  no retry) before any load; deny → 403 with `request.denied`; policy or
  directory outage → 503 `PolicyServiceUnavailable` with
  `request.unavailable`; change + audit row commit in one DSQL transaction,
  so a change never exists without its audit row. The probe returns two
  booleans and no group or user data, so the screen gates access without a
  data request.
- **Sync and async:** all group commands are synchronous REST only — a
  deliberate, documented §8.2 exception per ADR-0052 (precedent ADR-0021
  decision 6, ADR-0029, ADR-0034) — with no queue, DLQ, consumer, outbox or
  AsyncAPI change; the idempotent handler and the async seam stay in place
  for a future entry. No event is emitted because every consumer already
  resolves coverage at its next decision; the live edge (`portal-events-authorizer`)
  re-decides on connect/subscribe with `ttlOverride: 0`.
- **Seed and the Studio screen:** the seed get-or-creates the
  `customerProjectManager` role row and `galaxy-pm`'s role membership
  idempotently — no new users, no Cognito group change — so the platform now
  treats `galaxy-pm` as an active project manager and a valid claim/assign
  target. The screen (`/admin/users-and-groups`) is a separate route, not
  wrapped in `RoleGate` (authority is data, not a token claim): every user,
  customer, role, admin and member choice is a `SearchablePicker` in
  `packages/ui-kit` whose text input is search-only (a selection is always
  an option id — no field accepts a typed identifier); 409/400 refusals
  render the reason and correlation id inline and reload the list, 503
  keeps the entered values and retries with the same `Idempotency-Key`, 403
  renders access refused with reason and correlation id and clears the
  data. The admin's customer picker lists the delivered `demoCustomer`
  registry by name; the Studio distribution now forwards
  `/tmf-api/identityAccessManagement/*` same-origin.
- **Security by construction:** fail closed at authentication, authorization
  and data; group-admin decisions run before any group/user load (no
  existence oracle: unknown and other-group ids give the same 403; only an
  admin gets 404); `administeredGroups`/`targetGroup` are reserved context
  keys a call site cannot inject; parameterized SQL only with LIKE wildcards
  escaped; closed Pydantic boundary models and 200-reference payload bounds;
  per-group OCC serialization via the group row update plus unique
  constraints; concurrent claims resolve to one winner. Audit rows carry
  actor `sub`, action, target group id, outcome, timestamp and correlation id
  — never tokens, emails or payloads. No secret, SSM parameter, feature flag,
  queue, simulator, connector, outbound call or new AWS resource (idle cost
  ≈ $0); no MCP tool, agent, model profile, prompt, guardrail or eval change.
- **Live onboarding is untouched:** no connector, mapping, simulator or SSRF
  surface changes; the user-group capability is internal identity data only.
