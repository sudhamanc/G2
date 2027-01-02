# Demo: assign-projects-through-user-groups — assign through groups, live hosted Portal, Studio dead-letter path

**Change `assign-projects-through-user-groups`** (roadmap row 33). A platform
admin assigns a new project to the user group **"Connectivity PMs"** chosen
from a searchable list of groups (nobody types an identifier); the project
leaves the unassigned queue and waits in that group's queue. `pm-1`, the
group's admin, opens the group queue in the hosted Project Portal, picks
`pm-2` from a list showing `pm-2`'s name and groups, and assigns; `pm-2` sees
the project in My follow-ups. A second browser shows the move within seconds
because the hosted Portal now connects to its live channel (the "Live updates
are not configured" banner is gone), while a third-party viewer's open queue
converges within the ≤ 30 s fallback. Owners appear by name on every screen;
refusals say exactly what is wrong with reason and correlation id; the
group-deletion guard refuses with `409 GroupOwnsProjects` and resolves by
reassignment; a rule targeting a group assigns at creation (and skips safely
when its group is gone); the hosted Studio reaches the event hub's
dead-letter interface through its own address.

~5 minutes of beats against the deployed dev environment, plus the setup
below done once beforehand. Every step names the API/UI action and its
expected observable result and error reason. Full operations:
[`docs/runbooks/pm-assignment-and-checklists.md`](../runbooks/pm-assignment-and-checklists.md)
(§9–§15). Release gate:
[`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) › §3v. ADR-0055:
[`docs/adr/0055-project-assignment-to-user-groups.md`](../adr/0055-project-assignment-to-user-groups.md).
Demo of the delivered PM workspace that this builds on:
[`docs/demo/add-pm-assignment-and-checklists.md`](add-pm-assignment-and-checklists.md).

## Setup (before the demo)

- The **operator release gate** has run
  ([`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) › §3v): the
  four stacks are deployed (Identity, ProjectManagement, IdentityAccess,
  WebHosting, wired by the two `infra/bin/galaxy.ts` lines from the
  coordinator's turn), and the API-created, idempotent seed has run
  (`scripts/seed_pm_assignment_and_checklists.py`) — the two groups
  **"Connectivity PMs"** (`g-1`: admin `pm-1`, members `pm-2` and
  `pm-noemail`, covering `customer-b`) and **"Field Services"** (`g-2`: admin
  `pm-3`, member `pm-2`, covering `customer-a`), the demo projects "Demo
  project 1 - unassigned", "Demo project 2 - group queue" (waiting in
  "Connectivity PMs"'s queue), "Demo project 3 - owned by pm-1", "Demo project
  4 - closed", the overdue task, and the fixtures `pm-noemail` (display name =
  its identifier), `ops-1` (only `orderOperations`) and `u-9` (deactivated).
- `infra/cdk-outputs.dev.json` present; valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`).
- **No CPQ simulator repoint is needed:** these beats submit no order. The
  only smoke/seed side effects are API-created projects and groups.

Shell shorthand (from the repo root; tokens obtained from the seeded demo
users' fixture secrets, never printed):

```bash
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
PORTAL_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['PortalUrl'])")
STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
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
sub_of() {
  python3 -c 'import base64,json,sys; p=sys.argv[1].split(".")[1]; p+="="*(-len(p)%4); print(json.loads(base64.urlsafe_b64decode(p))["sub"])' "$1"
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM1_TOKEN=$(sign_in pm-1 galaxy/dev/identity/fixture-pm-1-password)
PM2_TOKEN=$(sign_in pm-2 galaxy/dev/identity/fixture-pm-2-password)
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PM_NOEMAIL_TOKEN=$(sign_in pm-noemail galaxy/dev/identity/fixture-pm-noemail-password)
OPS_TOKEN=$(sign_in ops-1 galaxy/dev/identity/fixture-ops-1-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
PM2_SUB=$(sub_of "$PM2_TOKEN")
PM3_SUB=$(sub_of "$PM3_TOKEN")

# PM get with a token; PM verb POST with Idempotency-Key; identity-access verb.
gw() { curl -s "$PM_BASE$2" -H "Authorization: Bearer $1"; }
pv() { # pv <token> <POST-path> [json-body]
  curl -s -X POST "$PM_BASE$2" -H "Authorization: Bearer $1" \
    -H "Content-Type: application/json" -H "Idempotency-Key: demo-$(uuidgen)" \
    ${3:+-d "$3"}
}
idcmd() { # idcmd <token> <method> <path> [json-body]
  curl -s -X "$2" "$ID_BASE$3" -H "Authorization: Bearer $1" \
    -H "Content-Type: application/json" -H "Idempotency-Key: demo-$(uuidgen)" \
    ${4:+-d "$4"}
}

GROUP_ID=$(curl -s "$ID_BASE/userGroup?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.name == "Connectivity PMs") | .id')
```

**Browsers:** open signed-in browser windows on `$PORTAL_URL` — **A**
`galaxy-admin`, **B** `pm-1`, **C** `pm-2` (keep **C** on My follow-ups open
before Beat 2), a tab of **B** as `pm-3` (administers "Field Services", not a
member of "Connectivity PMs", covers no customer), a tab as `ops-1` for the
access-refused view, and sign in as `pm-noemail` in a spare window for Beat
5a. Sign-in is the delivered Cognito PKCE flow. Live views use AppSync Events;
in the CLI the read-backs below show the same state. Test hooks named in
brackets are the Portal `data-testid`s.

> **Live-channel check before Beat 1:** the hosted Portal's configuration
> carries the live channel's public address and no publishing key:
>
> ```bash
> curl -s "$PORTAL_URL/runtime-config.js" | grep -o 'VITE_APPSYNC_EVENTS_URL[^,}]*'
> ```
>
> **Expected:** `VITE_APPSYNC_EVENTS_URL` with a
> `wss://<api-id>.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime`
> value; no `apiKey` or secret key. On every signed-in Portal page the header
> shows `live-indicator` with `data-state="connected"` and the
> `live-stale-banner` is absent (the text **"Live updates are not configured
> — data refreshes at most every 30 seconds."** is gone). A deployment with
> no `portalLiveChannelUrl` keeps that banner (`data-reason="not-configured"`)
> and the ≤ 30 s refresh — the delivered configuration path is real, not a
> fallback removed here.

## Beat 1 — Admin creates a project and assigns it to "Connectivity PMs" from a searchable group list (1:00)

The admin creates a manual project for `customer-a` (no assignment rule
matches it) and assigns it to the user group from the group list — no group
identifier is typed.

```bash
PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo group assignment - Acme SD-WAN"}' | jq -r '.id')

# It starts in the shared unassigned queue (summary-only):
gw "$ADMIN_TOKEN" "/unassignedQueue?limit=100" \
  | jq '.[] | select(.id == "'"$PROJ"'") | {id, name, customerExternalId, state}'
```

**Expected:** `201` with the new project id (`PROJ`); the project is in the
unassigned queue with `state: "active"`, `customerExternalId: "customer-a"` and
**no `sites` or `tasks` keys**.

**In the Portal (browser A, `galaxy-admin`):** open **Unassigned queue**
(`/queue`). The row `queue-row-{PROJ}` shows the project name, customer and
creation time. Click **Assign** (`queue-assign-{PROJ}`); the dialog
`queue-assign-dialog` opens with the **Person** tab (`queue-assign-tab-person`)
selected. Click **User group** (`queue-assign-tab-group`); type `Conn` in the
search box (`queue-assign-picker-search`). The list shows only
`queue-assign-picker-option-{GROUP_ID}` labelled **Connectivity PMs** (not
"Field Services"); select it — the **Assign** button (`queue-assign-confirm`)
enables — and confirm. Typing `Zzz` instead shows
`queue-assign-picker-empty` ("No eligible targets match.") with nothing
selectable; the search box is **search-only** and never becomes a selection —
there is no field anywhere in the dialog that accepts a typed group
identifier.

**Expected:** the dialog closes; `queue-row-{PROJ}` disappears from the
unassigned queue in the admin's own view **without a reload** (the ownership
command invalidates the queue and group-queue caches). The API agrees:

```bash
gw "$ADMIN_TOKEN" "/groupQueue?limit=100" \
  | jq '.[] | select(.id == "'"$PROJ"'") | {id, name, customerExternalId, ownerGroupId, ownerGroupName, ownerDisplayName, createdDate}'
gw "$ADMIN_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$PROJ"'")'
gw "$ADMIN_TOKEN" "/customerProject/$PROJ" \
  | jq '{ownerUserId, ownerGroupId, ownerGroupName, ownerDisplayName}'
```

**Expected:** the project **leaves the shared unassigned queue** (the index
is `null`) and appears in `GET /groupQueue` as a summary entry carrying
`ownerGroupId: <GROUP_ID>`, `ownerGroupName: "Connectivity PMs"` and
`ownerDisplayName: "Connectivity PMs"`; the project read reports
`ownerUserId: null`, `ownerGroupId: <GROUP_ID>`, `ownerGroupName:
"Connectivity PMs"`, `ownerDisplayName: "Connectivity PMs"`. A group target
is not filtered by customer coverage, so the project (customer `customer-a`)
may wait in "Connectivity PMs" (which covers `customer-b`) — this is what
makes the Beat 4 refusal meaningful.

## Beat 2 — `pm-1`, the group's admin, picks `pm-2` from a list showing name and groups and assigns (1:00)

**In the Portal (browser B, `pm-1`):** open **Group queues** (`/group-queue`).
The segmented selector `group-queue-group-selector` shows the queue(s) `pm-1`
covers; choose `group-queue-group-Connectivity PMs` (the default `All` also
shows it). The row `group-queue-row-{PROJ}` lists the project name, customer
`customer-a`, owning group **Connectivity PMs** and creation time; its actions
are **Claim** (`group-queue-claim-{PROJ}`) and **Assign**
(`group-queue-assign-{PROJ}`). Click **Assign**; the dialog
`group-queue-assign-dialog` opens with the picker
`group-queue-assign-picker` (a group admin is not offered the group tab; only
a platform admin gets it). Type `pm-2`; the list offers
`group-queue-assign-picker-option-{PM2_SUB}` labelled
**`pm-2@example.internal`** with the group names **Connectivity PMs, Field
Services** beneath it. Select it and confirm **Assign**.

The eligible list is computed by the API at decision time — only eligible
members of the owning group appear, and no user identifier is typed:

```bash
# The group admin's server-mode search list for this project:
gw "$PM1_TOKEN" "/assignmentTarget?customerProjectId=$PROJ&kind=person&limit=100" \
  | jq '.[] | {id, kind, displayName, userGroups}'
```

**Expected:** only `pm-2` is returned (`kind: "person"`, `displayName:
"pm-2@example.internal"`, `userGroups` naming "Connectivity PMs" and "Field
Services"); `pm-noemail` (a member with no coverage) and `pm-3` (not a member)
are absent. The search is case-insensitive over display names and group names
(`search=Connectivity` returns only `pm-2`). (A platform admin's
`kind=group` list returns every group by name — `Connectivity PMs`, `Field
Services` — and is refused `403` to a group admin; see Beat 4.)

```bash
# API equivalent of the assignment the dialog performed:
gw "$PM2_TOKEN" "/myFollowUps" \
  | jq '{projects: [.projects[] | {id, name, ownerDisplayName}], tasks: [.tasks[] | {id, title}]}'
gw "$PM1_TOKEN" "/groupQueue?limit=100" | jq '[.[] | .id] | index("'"$PROJ"'")'
```

**Expected:** the group admin's assign command returns `200` with
`ownerUserId == $PM2_SUB`, `ownerGroupId: null`, `ownerGroupName` absent/null,
`ownerDisplayName: "pm-2@example.internal"`; the row leaves "Connectivity
PMs"'s queue in `pm-1`'s own view **without a reload**; `GET /groupQueue` no
longer lists `PROJ`; `pm-2`'s `GET /myFollowUps` lists the project owned by
`pm-2@example.internal`. (To perform the same assignment from the CLI as
`pm-1`: `pv "$PM1_TOKEN" "/customerProject/$PROJ/assign" '{"targetOwner":"'"$PM2_SUB"'"}'`.)

## Beat 3 — `pm-2` sees it in My follow-ups; the hosted Portal is live; a third-party queue converges at ≤ 30 s (1:00)

**Browser C (`pm-2`)** was opened on **My follow-ups** (`/follow-ups`) before
Beat 2 and left open. After `pm-1`'s assignment in Beat 2, `pm-2`'s open My
follow-ups gains the project **within seconds without a reload** —
`followups-panel-projects` shows it and `followup-project-owner-{PROJ}` shows
**`pm-2@example.internal`**. This is the new-owner channel
`/users/{pm-2}/followups` and the project channel `/projects/{PROJ}` delivered
by the assignment event; `live-indicator` stays `data-state="connected"` and
the not-configured banner stays absent. A viewer covering `customer-a` with
the project detail open (`/projects/$PROJ`) also sees the new owner by name
within seconds without a reload.

**Live claimant vs. third-party fallback on a fresh project:** create another
unassigned project and open the **Unassigned queue** (`/queue`) as `pm-3` in
the `pm-3` tab. `pm-3` holds `customerProjectManager` (so the delivered
role-only queue is readable) but covers no customer and is not a member of
"Connectivity PMs" — a third-party viewer to a `customer-a` project:

```bash
FALLBACK_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo live fallback - Acme SD-WAN"}' | jq -r '.id')
```

**In the Portal:** the `pm-3` tab's `/queue` shows
`queue-row-{FALLBACK_PROJ}`. In browser A (`galaxy-admin`) assign it to `pm-2`
through the queue's **Assign** dialog and the person picker
(`pm-2@example.internal`).

**Expected:** `pm-2`'s open My follow-ups (browser C) shows `FALLBACK_PROJ`
within seconds (the new owner receives the follow-ups event); `pm-3`'s open
queue **does not receive the event** (the authorizer denies
`/projects/{id}` to a viewer who does not cover the project's customer), so
the row stays until the delivered fallback poll removes it — **within at most
30 seconds**, with no reload (`queue-poll-interval` shows the 30 s poll; it is
never faster than 30 s). No queue fan-out is added by this change.

## Beat 4 — Owners appear by name on every screen (0:30)

```bash
# Group-owned project label fields:
gw "$ADMIN_TOKEN" "/groupQueue?limit=100" \
  | jq '.[] | select(.id == "'"$PROJ"'") | {ownerGroupId, ownerGroupName, ownerDisplayName}'
# Directory user read/search shows the display name and groups, no roles or direct assignments:
curl -s "$ID_BASE/user?search=pm-2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, email, displayName, userGroups}'
curl -s "$ID_BASE/user?search=pm-noemail" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, email, displayName}'
```

**Expected:** the group-owned entry reports `ownerDisplayName: "Connectivity
PMs"` (the owning group's name); `pm-2` reports `displayName:
"pm-2@example.internal"` and both group names; `pm-noemail` reports its
identifier as `displayName` and `email: null` (no email is fabricated).
Across the Portal, every owner surface renders the response's
`ownerDisplayName` / `ownerGroupName` rather than a raw identifier: the
project detail (`project-owner`, `task-owner-{id}`), the unassigned and group
queues, the **Oversight** view (`oversight-row`), **My follow-ups**
(`followup-project-owner-{id}`, `followup-task-owner-{id}`) and **Overdue
tasks** (`overdue-owner-{id}`). Note the delivered oversight view is
**customer-scoped** (ADV-5): the group-owned project of a covered customer is
listed there with the group as owner, while it is in **no** person's
follow-ups (follow-ups key on `owner_user_id`; RR-9). A person with neither a
recorded name nor an email (`pm-noemail`) shows its identifier, never a
fabricated label.

## Beat 5 — Refusals name what is wrong: member not covering the customer, non-member claim, group admin naming a non-member (1:00)

Create one fresh project in "Connectivity PMs"'s queue for these three
refusals (so the beat is order-independent):

```bash
REFUSE_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo refusal - Acme SD-WAN"}' | jq -r '.id')
pv "$ADMIN_TOKEN" "/customerProject/$REFUSE_PROJ/assign" \
  '{"targetGroupId":"'"$GROUP_ID"'"}' | jq '{id, ownerGroupId, ownerGroupName}'
```

**Expected:** assignment `200` with `ownerGroupId: <GROUP_ID>`,
`ownerGroupName: "Connectivity PMs"`. Each refusal below changes no owner
and publishes no event, and the TMF `Error` echoes `X-Correlation-Id`.

**5a — a member who does not cover the project's customer claims.**
`pm-noemail` is a member of "Connectivity PMs" but covers no customer.

**In the Portal (in a window signed in as `pm-noemail`):** open **Group
queues** (`/group-queue`), pick "Connectivity PMs", find
`group-queue-row-{REFUSE_PROJ}` and click **Claim**
(`group-queue-claim-{REFUSE_PROJ}`), then confirm
(`group-queue-claim-confirm-{REFUSE_PROJ}`). The refusal notice
(`refusal-notice`) shows `refusal-message`, `Reason: InvalidTarget`
(`refusal-reason`) and `Correlation id: …` (`refusal-correlation-id`); the
project still waits in the queue. API equivalent with an explicit correlation
id:

```bash
curl -si -X POST "$PM_BASE/customerProject/$REFUSE_PROJ/claim" \
  -H "Authorization: Bearer $PM_NOEMAIL_TOKEN" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -H "X-Correlation-Id: demo-corr-coverage"
```

**Expected:** `HTTP/2 400`; TMF `Error` with `reason: "InvalidTarget"`,
`message: "User '<pm-noemail-sub>' does not cover customer 'customer-a'"`;
response header `X-Correlation-Id: demo-corr-coverage`; `REFUSE_PROJ` still
waits in "Connectivity PMs"'s queue and has no history row or event.

**5b — a non-member claims the group's project.** `pm-3` is a
`customerProjectManager` who is not a member of "Connectivity PMs" (it
administers "Field Services" only).

**In the Portal:** the `pm-3` tab on `/group-queue` shows only **Field
Services**'s queue — a group admin sees only their administered groups' queues,
so "Connectivity PMs"'s row is not shown and cannot be acted on; and the
`ops-1` tab on `/group-queue` shows the `access-refused` state with the
server's reason and correlation id and no queue entries (`ops-1` is neither a
member nor an admin of any group). API equivalent:

```bash
curl -si -X POST "$PM_BASE/customerProject/$REFUSE_PROJ/claim" \
  -H "Authorization: Bearer $PM3_TOKEN" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -H "X-Correlation-Id: demo-corr-nonmember"
```

**Expected:** `HTTP/2 403`; `reason: "Forbidden"`, `message: "Caller is not a
member of the user group that owns project '<REFUSE_PROJ>'"` — it names the
failing condition **without** the group's name or id (ADV-1 / ADV-7); header
`X-Correlation-Id: demo-corr-nonmember`; owner unchanged, no event. The
eligible-target list refuses a non-assigner with `403` and the group queue
`403` for `ops-1` discloses no entries and no existence oracle.

**5c — a group admin names a non-member.** `pm-1` administers "Connectivity
PMs"; `pm-3` is not a member.

**In the Portal (browser B as `pm-1`):** open the group's queue, click
**Assign** for `REFUSE_PROJ`, and type `pm-3` in the picker
(`group-queue-assign-picker-search`). **Expected:** no option appears
(`group-queue-assign-picker-empty`, "No eligible targets match.") and the
**Assign** button stays disabled — only eligible members are offered. A
crafted request is refused:

```bash
curl -si -X POST "$PM_BASE/customerProject/$REFUSE_PROJ/assign" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -H "X-Correlation-Id: demo-corr-nonmember-target" \
  -d '{"targetOwner": "'"$PM3_SUB"'"}'
```

**Expected:** `HTTP/2 403`; `reason: "Forbidden"`, `message: "User
'<pm-3-sub>' is not a member of user group 'Connectivity PMs'"`; correlation
id echoed; `REFUSE_PROJ` still waits in the queue. Also show the request-shape
refusals (table below): `assign` with both/neither target → `400 InvalidInput`
`Exactly one of targetOwner or targetGroupId is required`; a non-UUID
`targetGroupId` → `400 InvalidInput` `targetGroupId must be a UUID`; a group
target by a non-admin (`pm-1`) → `403`; a closed project → `409
ProjectClosed`.

## Beat 6 — Group-deletion guard: `409 GroupOwnsProjects`, resolved by reassignment (0:45)

Use a disposable group so the seeded groups stay intact.

```bash
CLEANUP_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo cleanup group project"}' | jq -r '.id')
CLEANUP_GROUP=$(idcmd "$ADMIN_TOKEN" POST "/userGroup" \
  '{"name":"Demo cleanup group","administrators":[{"id":"'"$PM1_SUB"'"}],"members":[{"id":"'"$PM2_SUB"'"}],"coveredCustomers":[]}' \
  | jq -r '.id')
pv "$ADMIN_TOKEN" "/customerProject/$CLEANUP_PROJ/assign" \
  '{"targetGroupId":"'"$CLEANUP_GROUP"'"}' | jq '{id, ownerGroupId, ownerGroupName}'

# 1. Delete the group while it still owns a project -> 409 naming it:
curl -si -X DELETE "$ID_BASE/userGroup/$CLEANUP_GROUP" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" \
  -H "X-Correlation-Id: demo-corr-guard"
```

**Expected:** `201` for the group and `200` for the assignment (project now
owned by "Demo cleanup group"); the delete returns `HTTP/2 409` with
`reason: "GroupOwnsProjects"` and `message: "User group 'Demo cleanup group'
owns projects: <CLEANUP_PROJ> (Demo cleanup group project)"`, echoing
`X-Correlation-Id: demo-corr-guard`; the group, its admins/members and the
project are unchanged, no audit row is written, and the
`group_deletion_blocked` metric increments (runbook §9.7).

```bash
# 2. Reassign the project to an eligible person (pm-2 covers customer-a):
pv "$ADMIN_TOKEN" "/customerProject/$CLEANUP_PROJ/assign" \
  '{"targetOwner": "'"$PM2_SUB"'"}' | jq '{id, ownerUserId, ownerDisplayName}'

# 3. Delete again -> 204; group is gone:
curl -si -X DELETE "$ID_BASE/userGroup/$CLEANUP_GROUP" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1
curl -s -o /dev/null -w "%{http_code}\n" "$ID_BASE/userGroup/$CLEANUP_GROUP" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Expected:** the reassignment is `200` with `ownerUserId: $PM2_SUB`,
`ownerDisplayName: "pm-2@example.internal"`; the delete is `HTTP/2 204`; the
re-read is `404`. (The guard's fail-closed paths — unreachable
project-management or a malformed/non-`https://` SSM parameter value → `503`
`ServiceUnavailable` with nothing deleted, no request made and no token sent —
are proven by the offline/unit suites and the deploy-stage checks; runbook
§9.7.)

## Beat 7 — A group-target assignment rule assigns at creation; a deleted group skips safely (0:45)

```bash
# Admin-only group-target rule for customer-a (priority 5 is free),
# first match wins (the seeded rules are priorities 10, 20, 30):
RULE_ID=$(pv "$ADMIN_TOKEN" "/projectAssignmentRule" \
  '{"priority": 5, "customerExternalId": "customer-a", "targetGroupId": "'"$GROUP_ID"'", "active": true}' \
  | jq -r '.id')
RULE_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo rule-assigned group project"}' | jq -r '.id')
gw "$ADMIN_TOKEN" "/customerProject/$RULE_PROJ" \
  | jq '{id, ownerUserId, ownerGroupId, ownerGroupName, ownerDisplayName}'
gw "$ADMIN_TOKEN" "/groupQueue?limit=100" | jq '[.[] | .id] | index("'"$RULE_PROJ"'")'
gw "$ADMIN_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$RULE_PROJ"'")'
```

**Expected:** the rule create is `201` with `targetGroupId: <GROUP_ID>` and
no `targetUserId`; the project create succeeds (`201`) and the post-commit
rule evaluation gives it the group as owner — `ownerUserId: null`,
`ownerGroupId: <GROUP_ID>`, `ownerGroupName` / `ownerDisplayName`:
"Connectivity PMs"; it appears in `GET /groupQueue` (index non-null) and is
absent from the shared unassigned queue (index `null`); it is in no user's My
follow-ups. It publishes one `CustomerProjectAssignmentChangeEvent` carrying
`ownerGroupId: <GROUP_ID>`, `previousOwnerGroupId: null` and `mode: "rule"`
with the rule id as actor. A program manager (`pgm-1`) creating a rule whose
target is a group gets `403` and the rules are unchanged.

**Fail-safe skip when the target group is gone:** create a disposable group,
a rule targeting it for `customer-b` (priority 6, before the seeded priority
10 rule), delete the group (it owns no project → `204`), then create a
`customer-b` project:

```bash
RULE_GROUP=$(idcmd "$ADMIN_TOKEN" POST "/userGroup" \
  '{"name":"Demo rule missing group","administrators":[{"id":"'"$PM1_SUB"'"}],"members":[],"coveredCustomers":[]}' \
  | jq -r '.id')
MISSING_RULE_ID=$(pv "$ADMIN_TOKEN" "/projectAssignmentRule" \
  '{"priority": 6, "customerExternalId": "customer-b", "targetGroupId": "'"$RULE_GROUP"'", "active": true}' \
  | jq -r '.id')
curl -si -X DELETE "$ID_BASE/userGroup/$RULE_GROUP" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1
SKIP_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-b","name":"Demo rule missing group project"}' | jq -r '.id')
gw "$ADMIN_TOKEN" "/customerProject/$SKIP_PROJ" \
  | jq '{id, ownerUserId, ownerGroupId, ownerGroupName, ownerDisplayName}'
gw "$ADMIN_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$SKIP_PROJ"'")'
```

**Expected:** the group delete is `HTTP/2 204`; the `customer-b` project
creation **succeeds** (`201`) and stays **unassigned** — `ownerUserId: null`,
`ownerGroupId: null`, `ownerDisplayName: null` — and appears in the shared
unassigned queue (index non-null). The rule evaluation records the skip with
reason **`targetGroupMissing`** in the `assignment_rule_skipped` metric and a
warning log; creation is not blocked (runbook §1). Deactivate/delete both demo
rules afterwards.

## Beat 8 — Hosted Studio dead-letter path through its own address (0:45)

The hosted Studio's public address forwards `/tmf-api/event/*` to the event
hub, and the Studio runtime config makes the event hub's base address its own
origin (`/`).

```bash
# The Studio's event hub base address is its own origin, and the config carries no secret:
curl -s "$STUDIO_URL/runtime-config.js" | grep -o 'VITE_EVENT_HUB_API_BASE_URL[^,}]*'

# Through the Studio's own address: unsigned -> the event hub's own 401 TMF Error,
# signed-in operator -> the event hub's own collection (200):
curl -si "$STUDIO_URL/tmf-api/event/v4/deadLetter" | head -1
curl -s "$STUDIO_URL/tmf-api/event/v4/deadLetter?limit=10" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'
```

**Expected:** `VITE_EVENT_HUB_API_BASE_URL` with value `/`; the unsigned
request is `HTTP/2 401` with the event hub's own TMF `Error` (not a CloudFront
403/404 — the path is forwarded); the signed-in admin request returns `200`
with the dead-letter collection and `X-Total-Count` / `X-Result-Count`; in the
browser's Network panel the call is same-origin to the Studio address (no
request to another origin, no CORS change). The behavior is uncached
(`CACHING_DISABLED`, `ALL_VIEWER_EXCEPT_HOST_HEADER`) so no response
(dead-letter bodies included) is shared-cached; `Authorization` is forwarded
and the event hub's own authentication and `Error` responses are unchanged.
The **Portal** distribution does not forward `/tmf-api/event/*`. If a
dead-lettered message exists, a redrive through the Studio address
(`POST $STUDIO_URL/tmf-api/event/v4/deadLetter/<message-id>/redrive` with
`Idempotency-Key`) returns the event hub's response and a replay with the same
key returns the original result — the dead-letter screen itself is not built
in this change (`wire-walking-skeleton-demo` reads the runtime key).

## Error reasons in this demo

| `reason` | Status | Where it appears in the beats |
|---|---|---|
| `InvalidInput` | 400 | Beat 5 — both/neither assignment target, non-UUID `targetGroupId`, `search` out of 1–100, `kind=group` with a task |
| `InvalidTarget` | 400 | Beat 5a — member who does not cover the project's customer; inactive/non-PM target; unknown user group; task target a group (`is not a person; a task can only be assigned to a person`) |
| `Forbidden` | 403 | Beat 5b/5c — non-member claim (message names the condition without the group's identity); group admin naming a non-member (names target and group); non-admin naming a group target; PGM on a group-target rule; outsider group queue; non-assigner eligible-target list; plain member assign/transfer on a group-owned row |
| `ProjectClosed` | 409 | Closed project on any ownership command |
| `AlreadyClaimed` | 409 | Concurrent claims of the same project (one `200`, one `409`) |
| `StateConflict` | 409 | Assign/transfer lost a concurrent-owner race (`ownership changed concurrently; re-submit`) |
| `GroupOwnsProjects` | 409 | Beat 6 — delete of a group that still owns a project, naming the project |
| `PolicyServiceUnavailable` | 503 | Verified Permissions timeout/error — fail closed |
| `ServiceUnavailable` | 503 | Identity directory unreachable (read/eligible list/command); OCC retries exhausted; deletion guard project-management read failure (`The project-management service is unreachable; the user group was not deleted`); guard SSM failure (`The policy configuration is unavailable`) |
| `MissingToken` / `InvalidToken` / `ExpiredToken` | 401 | Unauthenticated request to any read or command |

Every refusal changes no owner, records no history row, writes no outbox row
and publishes no event; the Portal renders the message, `reason` and the
correlation id — never a bare status.

## Reset (restore the seeded state)

- **Demo projects created in this demo:** projects have no delete API. Reassign
  each one to a person (for example `pm-1`, or leave the smoke/demo owner
  `pm-2`) so that the **"Connectivity PMs"** queue returns to containing only
  the seeded **"Demo project 2 - group queue"**:

  ```bash
  # Reassign every demo project created in this demo to pm-1, so that
  # "Connectivity PMs"'s queue returns to the seeded "Demo project 2 - group queue"
  # and the shared unassigned queue returns to the seeded "Demo project 1":
  for P in "$PROJ" "$FALLBACK_PROJ" "$REFUSE_PROJ" "$RULE_PROJ" "$CLEANUP_PROJ" "$SKIP_PROJ"; do
    [ -n "$P" ] || continue
    pv "$ADMIN_TOKEN" "/customerProject/$P/assign" '{"targetOwner":"'"$PM1_SUB"'"}' \
      | jq '{id, ownerUserId, ownerDisplayName}'
  done
  ```

  (`pm-1` is an eligible project manager covering `customer-a`.) The created
  projects remain in dev because there is no delete API — that is expected
  dev residue.

- **Disposable groups:** "Demo cleanup group" and "Demo rule missing group"
  were deleted in the beats (`204`); confirm neither appears in
  `GET /userGroup`. Do **not** delete the seeded "Connectivity PMs" or "Field
  Services" groups — if you do, re-run the idempotent seed to restore them.
- **Demo rules:** retire and delete the two created rules (ids `RULE_ID`,
  `MISSING_RULE_ID`):

  ```bash
  for R in "$RULE_ID" "$MISSING_RULE_ID"; do
    [ -n "$R" ] || continue
    curl -si -X DELETE "$PM_BASE/projectAssignmentRule/$R" \
      -H "Authorization: Bearer $ADMIN_TOKEN" \
      -H "Idempotency-Key: demo-$(uuidgen)" | head -1
  done
  ```

  **Expected:** each delete `HTTP/2 204`. (Deactivate with
  `PATCH ... {"active": false}` instead if you prefer a soft reset.) The
  seeded rules (priorities 10, 20, 30) are untouched.
- **Seed state check:** re-running the seed is idempotent and reports
  `creates=0` when the seeded fixtures are intact:

  ```bash
  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py
  ```

  **Expected:** exit 0, `creates=0` (the seed creates only what is missing; the
  extra demo projects remain because there is no delete API — that is expected
  dev residue, not a seed failure).

## Accepted limitations and residuals

Recorded by the threat model §7 (all eleven residuals RR-1–RR-11 are in
[`docs/runbooks/pm-assignment-and-checklists.md`](../runbooks/pm-assignment-and-checklists.md)
section 12):

| ID | Residual / limitation shown or implied in this demo |
|---|---|
| **RR-1** | Sub-second write skew between a concurrent assignment and a group deletion: the guard's read is not in the same transaction as the delete, so a project can briefly carry `owner_group_id` of a group that no longer exists (or a deleted group briefly owned a project). Recovery is reassignment; the label falls back to the identifier when the group row is absent; the guard re-checks immediately before its delete and the assignment re-checks group existence inside its transaction. Accepted at showcase volume |
| **RR-4** | Display-name exposure: everyone who may read a project/task/queue/oversight/follow-up/overdue entry sees the owner's display name (recorded name, else email — a PM covering a customer now sees the owner's email where the identifier used to be); `GET /user?search=` discloses group names to admins and group admins; the eligible-target list discloses active project managers covering a specific customer, their display names and group names (for an unassigned project any PM/PGM may read it, because the delivered `UnassignedQueue` permit is role-only); the task-transfer list offers any active user's display name and group names; the idempotency record stores that principal's own response for 24 h. Spec-required and bounded to already-authorized surfaces; no role assignments and no direct customer assignments; `kind=group` admin-only; search never matches the identifier for a labeled user; logs/metrics/events carry no names or emails |
| **RR-5** | Group-queue read non-disclosure boundary: the queue is summary-only (project id, name, description, customer reference, state, group name) and grants no project access, but it discloses that summary of a group-owned project to that group's members/admins even when the reader does not cover the project's customer — a member reads the queue and then the direct `GET /customerProject/{id}` is still `403`. Outsider `403` with no existence oracle; `internalReadOnly` and M2M denied; the group's name is not disclosed to a non-administrator (ADV-1) |
| **RR-6** | Hosted Studio `/tmf-api/event/*` forwarding makes the Studio's public address a second front door to the event hub interface (hub registration, publish, dead-letter list/retrieve/redrive). The event hub was already internet-facing, so this adds a path and an origin, not new authority; its own authentication and `Error` responses are unchanged; the Studio web ACL covers the behavior; responses are uncached; the runtime config carries no secret. Residual: extra attack surface and a second rate-limit edge (Studio WAF + event hub stage throttle) |
| **RR-7** | Hosted Portal live-channel address as a public identifier: `/runtime-config.js` is a public, unauthenticated CDN file carrying `wss://<host>/event/realtime`, and the Portal CSP `connect-src` permits that host. The address is a public identifier; the publishing key stays in Secrets Manager and never enters the config or bundle; only `wss://<host>` (host-limited, no `https://`) is added; the connection is authenticated per connect/subscribe by the delivered authorizer (`sub` match, coverage, TTL 0, fail closed); without the prop the key is omitted (banner + ≤ 30 s fallback) |
| **RR-9** | The oversight view is customer-scoped, not owner-scoped: a group-owned project of a customer in a program manager's scope appears in `listCustomerProject` (via `OversightView.tsx` rendering `ownerDisplayName`) with the group as its owner, while only the follow-ups views (keyed on `owner_user_id`) exclude it. Not a security boundary; no owner filter is added |
| **RR-10** | `identity_user.display_name` has no writer in this change: account lifecycle is out of scope, the resolution is total (recorded name → email → identifier), seeded users display by email and `pm-noemail` by its identifier; a future account-lifecycle change adds the write path |
| **RR-11** | A claim resolves the caller's memberships (`member_group_ids`) on every claim — even for an unassigned or person-owned row — because the conditional `UPDATE` binds `owner_group_id = ANY(%s)` for defence in depth. Cost/availability note only (within the command round-trip budget); a directory failure fails closed `503` before Cedar; not a security boundary |

**Also out of scope for this demo:** no retention/supersede/hand-over workflow
between owners; no task assignment to a user group (tasks are always a
person); no re-queuing of an already-assigned rule; no bulk assignment; no
new event type, channel, queue, secret, agent, MCP tool or simulator; no
Galaxy Studio screen change (only the hosted Studio forwarding and its runtime
key, used by the dead-letter screen of `wire-walking-skeleton-demo`); the
read-only `orderId` filter on `listMilestone` is not needed and left out
(D12).

## Talking points

- **TMF standards:** the new reads/commands follow TMF630 (`id`/`href`/`@type`,
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`,
  `application/merge-patch+json` for rule patches, the TMF `Error` schema with
  `code`/`reason`/`message`/`status` and `X-Correlation-Id` echoed on every
  refusal and success). `customerProject` gains additive `ownerGroupId`,
  `ownerGroupName` and `ownerDisplayName`; `projectAssignmentRule` accepts
  `targetGroupId`; `userGroup`/`user` reads gain display names and group
  names; `DELETE /userGroup/{id}` documents `409 GroupOwnsProjects`; the
  assignment event is the same TMF688/CloudEvents type with additive group
  fields. Contracts: `project-management` **1.6.0**, `identity-access`
  **1.4.0**, `asyncapi/project-management` **1.4.0**.
- **Catalog-driven orchestration is untouched:** project ownership is
  project-level (TMF701 + Galaxy `customerProject`); no decomposition rule,
  fulfillment pattern, plan item or orchestration behavior changes. Ownership
  changes are catalog-independent data — a rule edit applies to the next
  project with no redeploy.
- **Sync and async on every edge:** every command is synchronous REST with
  `Idempotency-Key` (replays return the original status and body and record
  one history row; a refused key is reusable); the async seam is the event
  stream — one `CustomerProjectAssignmentChangeEvent` per successful ownership
  change, committed in the same DSQL transaction as the ownership `UPDATE`,
  the history row and the outbox row, published post-commit. A rejected
  command publishes nothing. No new event type, queue, DLQ or consumer; the
  bridge is unchanged and skips `null` owners.
- **Security by construction:** one owner at a time enforced by a database
  `CHECK` and the conditional `UPDATE`; a claim on a group-owned project
  requires membership of the owning group (ISS-1) and the claim `UPDATE`
  binds the caller's memberships; group-admin assignment requires the caller
  to administer the target group and the target to be a member (Cedar
  `GroupQueue` permits; a plain member cannot assign/transfer — m-5834);
  group targets are admin-only (`GroupTarget` has no permit beyond the admin
  blanket); every refusal names the failing condition without disclosing a
  group to a non-administrator (ADV-1/ADV-7); display names are resolved at
  read time in batched queries with a fail-closed `503`; the deletion guard
  validates the SSM base URL before forwarding the caller's own token
  (ADR-0035, ADV-3) and fails closed with nothing deleted; no display name,
  email, token or payload enters logs, metrics, events or audit rows.
- **Live updates are authorized per subscriber:** the hosted Portal now learns
  its live-channel address from the deployment (`VITE_APPSYNC_EVENTS_URL`, a
  public identifier; the publish key stays in Secrets Manager and in the
  bridge). The delivered authorizer gates `/users/{userId}/followups` on the
  token `sub` and `/projects/{projectId}` on effective customer coverage (TTL
  0, fail closed); a claimant's follow-ups and a covered viewer's open project
  update within seconds, while a third-party viewer's open queue rides the
  delivered ≤ 30 s fallback. The hosted Studio reaches the event hub only
  through its own origin (`VITE_EVENT_HUB_API_BASE_URL: '/'`), same-origin,
  no CORS, uncached, with the event hub's own auth unchanged.
- **AI agents / live onboarding:** no MCP tool, agent, eval set, connector,
  mapping or simulator changes; the integration hub stays as delivered. The
  new hosted Studio path is the contract the dead-letter screen of
  `wire-walking-skeleton-demo` will call; the live-channel address is
  configuration (`portalLiveChannelUrl`/`VITE_APPSYNC_EVENTS_URL`), so a
  deployment with or without it changes behavior with no code change.
