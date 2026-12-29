# Demo: add-pm-assignment-and-checklists — the Program Manager workspace

**Change `add-pm-assignment-and-checklists`** (roadmap #15). A new enterprise
order is accepted and its project lands in the shared **unassigned queue**; a
Program Manager assigns it (manually, and a second project is assigned
**by rule** with no redeploy) and the project leaves the queue live. The PM
works **my follow-ups** (owned projects + open tasks, never checklist items),
transfers one task, bypasses another with a reason and recalls a third. The
**handoff checklist** refuses the ready-for-execution gate naming its open
mandatory items until they are completed. The **closure checklist** refuses
closure until the mandatory items are done, the reserved `customerAcceptance`
item captures the acceptance with an evidence reference (immutable — a second
capture is `409 ImmutableRecord`), the closure succeeds, and the acceptance
record stays archived and retrievable. An admin sees the **overdue-task
report** across PMs and an `internalReadOnly` user sees all overdue tasks with
no mutating controls.

~5 minutes of beats against the deployed dev environment, plus the setup below
done once beforehand. Every step names the API/UI action and its expected
observable result and error reason. Viable deep-dive and operations:
[`docs/runbooks/pm-assignment-and-checklists.md`](../runbooks/pm-assignment-and-checklists.md)
and [`services/project-management/README.md`](../../services/project-management/README.md)
› Program Manager workspace.

## Setup (before the demo)

- The **operator release gate** has been run
  ([`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) › §3u): the
  Identity + IdentityAccess + ProjectManagement + PortalEvents stacks are
  deployed and the API-created, idempotent seed has run
  (`scripts/seed_pm_assignment_and_checklists.py`) — the handoff and closure
  templates, the three rules (customer-b → pm-2, plus two fail-safe rules),
  the supervision `pgm-1` → `pm-1`, `pm-2`, the customer assignments
  (`pm-1`→`customer-a`, `pm-2`→`customer-a`/`customer-b`) and the demo users
  (`pm-1`, `pm-2`, `pgm-1`, `internal-ro-1`, `admin`).
- `infra/cdk-outputs.dev.json` present; valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`).
- The CPQ simulator points at the product-ordering endpoint (the delivered
  repoint seam — usually already set):

  ```bash
  CPQ_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-CpqSimulator']['ApiEndpoint'])")
  CPQ_BASE="$CPQ_URL/_sim/cpq"
  PO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductOrdering']['ApiEndpoint'])")
  curl -s -X PUT "$CPQ_BASE/config" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}" > /dev/null
  ```

Shell shorthand (from the repo root; tokens obtained from the seeded demo
users' fixture secrets, never printed):

```bash
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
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
PGM_TOKEN=$(sign_in pgm-1 galaxy/dev/identity/fixture-pgm-1-password)
RO_TOKEN=$(sign_in internal-ro-1 galaxy/dev/identity/fixture-internal-ro-1-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
PM2_SUB=$(sub_of "$PM2_TOKEN")

# Short helpers (GW = get with a token; PV = PM verb POST with Idempotency-Key).
gw() { curl -s "$PM_BASE$2" -H "Authorization: Bearer $1"; }
pv() { # pv <token> <POST-path> [json-body]
  curl -s -X POST "$PM_BASE$2" -H "Authorization: Bearer $1" \
    -H "Content-Type: application/json" -H "Idempotency-Key: demo-$(uuidgen)" \
    ${3:+-d "$3"}
}
```

> In the Project Portal, the live views (`/queue`, `/follow-ups`, `/overdue`,
> `/projects/:projectId`) update on events; in the CLI the read-backs below
> show the same state. Test hooks named in brackets are for the Playwright
> checks.

## Beat 1 — Order accepted → the project lands in the queue (0:45)

Select the CPQ simulator's `happy` scenario, submit one order for the demo
customer `customer-a` (which has **no** matching assignment rule) and read the
unassigned queue as the program manager.

```bash
curl -s -X PUT "$CPQ_BASE/scenario" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"scenario": "happy"}' > /dev/null
curl -s -X POST "$CPQ_BASE/submissions" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: demo-cpq-$(uuidgen)" \
  -d '{"channel": "sync"}' | jq '{status, responseStatus, orderId}'

# The order is event-fed — allow a moment — then read the queue:
gw "$PGM_TOKEN" "/unassignedQueue?limit=100" \
  | jq '.[] | select(.customerExternalId == "customer-a") | {id, name, customerExternalId, state, executionReadiness, createdDate}'
# (PROJ = the new project's id)
```

**Expected:** the CPQ submission is accepted (`responseStatus: 201`); the
queue lists the new project for `customer-a` — `state: active`,
`executionReadiness: pending`, a `createdDate` — and **no `sites` or `tasks`
keys** (summary-only). In the portal as `pgm-1`, `/queue` shows the row
(`queue-row-{PROJ}`); `pm-1` and `pm-2` see it too, `internal-ro-1` cannot open
`/queue` (API `403`).

```bash
# Proof the queue is the sole cross-customer read exception (one line):
gw "$PM1_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$PROJ"'")'
```

**Expected:** a non-null array index (the entry's position in the queue) —
`pm-1` (assigned to `customer-a` only) sees the queue entry; a direct
`GET /customerProject/{id}` of another customer's project stays `403` (not
shown here).

## Beat 2 — PGM assigns the project; it leaves the queue live (0:45)

Assign the queued project to `pm-1` (supervised by `pgm-1`, covering
`customer-a`) with the manual assign command, then read the queue back.

```bash
pv "$PGM_TOKEN" "/customerProject/$PROJ/assign" '{"targetOwner":"'"$PM1_SUB"'"}' \
  | jq '{id, ownerUserId, executionReadiness}'

gw "$PGM_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$PROJ"'")'
```

**Expected:** `200` with `ownerUserId == $PM1_SUB`; the read-back index is
`null` — the project has left the queue. In the portal, `queue-row-{PROJ}`
disappears **without a reload** (the `CustomerProjectAssignmentChangeEvent`
patches the queue cache) and `pm-1`'s `/follow-ups` gains the project.

**Rule-based assignment (no redeploy):** the seed's active rule maps
`customer-b` → `pm-2` (who covers `customer-b`). Create a second project for
`customer-b` — creation commits first, then the rule assigns post-commit:

```bash
RULE_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-b","name":"Demo rule-assigned project"}' | jq -r '.id')
# The rule runs after the creation commit — read the project back:
gw "$ADMIN_TOKEN" "/customerProject/$RULE_PROJ" | jq '{id, customerExternalId, ownerUserId}'
gw "$ADMIN_TOKEN" "/unassignedQueue?limit=100" | jq '[.[] | .id] | index("'"$RULE_PROJ"'")'
```

**Expected:** `ownerUserId == $PM2_SUB` (assigned by rule, mode `rule`) and
the project never appears in the queue. Rule changes are DSQL data — a rule
edit applies to the next project with no redeployment.

## Beat 3 — PM works my follow-ups; transfer, bypass, recall (0:55)

As `pm-1`, create four tasks on the project (owner defaults to the project's
PM). Then read "my follow-ups".

```bash
T_NEXT=$(pv "$PM1_TOKEN" "/projectTask" \
  '{"customerProjectId":"'"$PROJ"'","title":"Follow up on site survey","dueDate":"2020-01-01T00:00:00Z"}' | jq -r '.id')
T_XFER=$(pv "$PM1_TOKEN" "/projectTask" \
  '{"customerProjectId":"'"$PROJ"'","title":"Transfer me to pm-2"}' | jq -r '.id')
T_BYP=$(pv "$PM1_TOKEN" "/projectTask" \
  '{"customerProjectId":"'"$PROJ"'","title":"Superseded task"}' | jq -r '.id')
T_REC=$(pv "$PM1_TOKEN" "/projectTask" \
  '{"customerProjectId":"'"$PROJ"'","title":"Task to recall"}' | jq -r '.id')

gw "$PM1_TOKEN" "/myFollowUps" \
  | jq '{keys: keys, projects: [.projects[] | {id, name, state}], tasks: [.tasks[] | {id, title, status, dueDate, overdue}]}'
```

**Expected:** every task defaults `owner` to `$PM1_SUB`; the aggregate has
**exactly the keys `projects` and `tasks`** — the owned project and the four
open tasks, with `overdue: true` on the past-due task, **no `checklistItems`
key anywhere** (checklist items are never follow-ups). Now transfer, bypass
and recall:

```bash
# Transfer T_XFER to pm-2 (the two users' follow-ups move live):
pv "$PM1_TOKEN" "/projectTask/$T_XFER/transfer" '{"targetOwner":"'"$PM2_SUB"'"}' \
  | jq '{id, owner, status}'

# Bypass T_BYP with a mandatory reason (mandatory: 400 BypassReasonRequired without it):
pv "$PM1_TOKEN" "/projectTask/$T_BYP/bypass" '{"reason":"superseded by the follow-up task"}' \
  | jq '{id, status}'

# Move T_REC to inProgress, then recall it to the open pool:
curl -s -X PATCH "$PM_BASE/projectTask/$T_REC" -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"status":"inProgress"}' | jq '{id, status}' > /dev/null
pv "$PM1_TOKEN" "/projectTask/$T_REC/recall" | jq '{id, status, owner}'
```

**Expected:** transfer `200` owner `$PM2_SUB` (one
`ProjectTaskAssignmentChangeEvent`; the task leaves `pm-1`'s follow-ups and
appears in `pm-2`'s without either user reloading); bypass `200` status
`bypassed` (one `ProjectTaskStateChangeEvent` with status `bypassed`, **no**
assignment event; the task leaves open/overdue counts and follow-ups); recall
`200` status `open` owner `null` (returns to the open pool; leaves `pm-1`'s
follow-ups) and publishes **both** exactly one
`ProjectTaskAssignmentChangeEvent` (owner `null`, status `open`, action
`recalled`) and exactly one `ProjectTaskStateChangeEvent` (status `open`) in
the same transaction. A bypass without a reason is `400 BypassReasonRequired`;

`pm-2`'s overdue task for Beat 6 is created now on their rule-assigned
project:

```bash
T_PM2=$(pv "$PM2_TOKEN" "/projectTask" \
  '{"customerProjectId":"'"$RULE_PROJ"'","title":"pm-2 overdue demo task","dueDate":"2020-01-01T00:00:00Z"}' | jq -r '.id')
```

**Expected:** `201` with owner `$PM2_SUB` (the rule-assigned project's PM).

## Beat 4 — Handoff checklist refuses readiness naming the open items, then ready succeeds (0:50)

```bash
HO_CL=$(gw "$PM1_TOKEN" "/projectChecklist?customerProjectId=$PROJ&kind=handoff" | jq -r '.[0].id')
gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$HO_CL" \
  | jq '.[] | {id, label, mandatory, state}'

# Try the ready gate while the mandatory items are open:
pv "$PM1_TOKEN" "/customerProject/$PROJ/readyForExecution" \
  | jq '{code, reason, openItems: [.openItems[]? | {id, label, mandatory}]}'
gw "$PM1_TOKEN" "/customerProject/$PROJ" | jq '{executionReadiness}'
```

**Expected:** the handoff checklist copies the seeded template: **two
mandatory** items (`Confirm access windows`, `Sign off site survey`) and one
optional (`Collect final drawings`), all `open`; `readyForExecution` returns
`409` with **`reason: OpenMandatoryChecklistItems`** and `openItems[]` naming
both mandatory items; `executionReadiness` stays `pending`. In the portal the
project detail renders `gate-open-items` naming them.

```bash
# Complete the two mandatory items (the optional one is left open on purpose):
for ITEM in $(gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$HO_CL&state=open" \
  | jq -r '.[] | select(.mandatory) | .id'); do
  pv "$PM1_TOKEN" "/projectChecklistItem/$ITEM/complete" > /dev/null
done

# The gate now passes (an open optional item does not block):
pv "$PM1_TOKEN" "/customerProject/$PROJ/readyForExecution" | jq '{id, executionReadiness}'
gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$HO_CL&state=open" \
  | jq '[.[] | {label, mandatory}]'
```

**Expected:** each mandatory completion is `200` with `state: complete`,
`completedByUserId == $PM1_SUB`, `completedAt` set, and one
`ProjectChecklistStateChangeEvent`; the ready call returns `200` with
`executionReadiness: "ready"`; the only open item left is the optional
`Collect final drawings`. In the portal the gate banner flips to
`gate-banner-ready` (from the checklist event + refetch — readiness has no
event of its own).

## Beat 5 — Closure checklist and customer acceptance (1:00)

The seeded closure template carries the mandatory `customerAcceptance` item.

```bash
CL_CL=$(gw "$PM1_TOKEN" "/projectChecklist?customerProjectId=$PROJ&kind=closure" | jq -r '.[0].id')
gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$CL_CL" \
  | jq '.[] | {id, label, mandatory, itemKey, state}'

# Close while the mandatory closure items are open -> refused, naming them:
curl -s -X PATCH "$PM_BASE/customerProject/$PROJ" -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"state":"closed"}' | jq '{code, reason, openItems: [.openItems[]? | {id, label}]}'
```

**Expected:** the closure checklist items: `Customer acceptance` (mandatory,
`itemKey: customerAcceptance`), `Supplier invoice clearance` (mandatory),
`Final drawings` and `Delivery report` (optional). The close is **`409
OpenMandatoryClosureItems`** with `openItems[]` naming the two mandatory
items; the project stays `active`. In the portal, `gate-open-items` names
them.

```bash
# Complete the mandatory non-acceptance item first:
INV_ITEM=$(gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$CL_CL&state=open" \
  | jq -r '.[] | select(.mandatory and (.itemKey == null)) | .id')
pv "$PM1_TOKEN" "/projectChecklistItem/$INV_ITEM/complete" > /dev/null

# Still refused — the open mandatory item is now the acceptance item:
curl -s -X PATCH "$PM_BASE/customerProject/$PROJ" -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"state":"closed"}' | jq '{code, reason, openItems: [.openItems[]? | {id, label}]}'

# Complete the reserved customerAcceptance item WITH the evidence reference:
ACC_ITEM=$(gw "$PM1_TOKEN" "/projectChecklistItem?projectChecklistId=$CL_CL" \
  | jq -r '.[] | select(.itemKey == "customerAcceptance") | .id')
pv "$PM1_TOKEN" "/projectChecklistItem/$ACC_ITEM/complete" \
  '{"evidenceReference":"ev-demo-1"}' | jq '{id, itemKey, state, completedByUserId, completedAt}'

# The acceptance record was written in the same transaction:
ACC=$(gw "$PM1_TOKEN" "/projectAcceptance?customerProjectId=$PROJ")
echo "$ACC" | jq '.[0] | {id, acceptedByUserId, acceptedAt, evidenceReference}'
ACC_ID=$(echo "$ACC" | jq -r '.[0].id')
```

**Expected:** after the invoice item the close is still `409
OpenMandatoryClosureItems`, now naming only `Customer acceptance`; completing
it returns `200` with `state: complete`, `completedByUserId == $PM1_SUB`,
`completedAt`, and the acceptance record shows `acceptedByUserId == $PM1_SUB`,
`acceptedAt`, `evidenceReference: "ev-demo-1"`.

**Acceptance is immutable** — a second capture and an edit are refused:

```bash
# Second capture with a DIFFERENT Idempotency-Key:
curl -s -X POST "$PM_BASE/projectChecklistItem/$ACC_ITEM/complete" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" -d '{"evidenceReference":"ev-demo-2"}' \
  | jq '{code, reason}'

# PATCH of the acceptance record:
curl -s -X PATCH "$PM_BASE/projectAcceptance/$ACC_ID" \
  -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo-$(uuidgen)" -d '{"evidenceReference":"tampered"}' \
  | jq '{code, reason}'
```

**Expected:** both `409` with `reason: ImmutableRecord` (one acceptance record
exists; its evidence reference is still `ev-demo-1`).

**Close the project and retrieve the archived acceptance:**

```bash
curl -s -X PATCH "$PM_BASE/customerProject/$PROJ" -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"state":"closed"}' | jq '{id, state}'

gw "$PM1_TOKEN" "/projectAcceptance/$ACC_ID" \
  | jq '{id, acceptedByUserId, acceptedAt, evidenceReference}'
curl -s -X POST "$PM_BASE/customerProject/$PROJ/readyForExecution" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" \
  | jq '{code, reason}'
```

**Expected:** close `200` with `state: "closed"` (one
`CustomerProjectStateChangeEvent`); `GET /projectAcceptance/{ACC_ID}` still
returns the record unchanged **after closure** (archived, retrievable); a
mutation of the closed project returns `409 ProjectClosed`. In the portal,
the project shows `gate-banner-closed` and the checklist panels without a
ready/close action.

### Optional branch — `NoClosureChecklist` (0:20)

```bash
CT_ID=$(gw "$ADMIN_TOKEN" "/projectChecklistTemplate?kind=closure&active=true" | jq -r '.[0].id')
curl -s -X PATCH "$PM_BASE/projectChecklistTemplate/$CT_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"active": false}' | jq '{id, active}'
NC_PROJ=$(pv "$ADMIN_TOKEN" "/customerProject" \
  '{"customerExternalId":"customer-a","name":"Demo no closure checklist"}' | jq -r '.id')
curl -s -X PATCH "$PM_BASE/customerProject/$NC_PROJ" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"state":"closed"}' | jq '{code, reason}'
# Restore the default closure template:
curl -s -X PATCH "$PM_BASE/projectChecklistTemplate/$CT_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"active": true}' | jq '{id, active}'
```

**Expected:** with no active closure template the new project gets no closure
checklist; closing it returns `409 NoClosureChecklist` (the first gate check)
and the project stays `active`; the template is reactivated to restore the
default.

> **`MissingCustomerAcceptance`** is the closure gate's **third** check (after
> `NoClosureChecklist` and `OpenMandatoryClosureItems`): mandatory closure
> items complete, but no captured acceptance record. Through the public API a
> complete mandatory closure checklist implies the acceptance item was
> completed (which captures the record) — the closure-template invariant
> requires that item — so this refusal is proven by the dev smoke leg instead
> (`scripts/smoke_pm_assignment_and_checklists.py`, which builds the
> precondition with a legacy checklist fixture and asserts `409
> MissingCustomerAcceptance` naming the missing acceptance). The operator
> runbook covers it in §3.

## Beat 6 — Overdue report across PMs; read-only sees all without controls (0:45)

```bash
# PM sees only their own projects' overdue tasks:
gw "$PM1_TOKEN" "/overdueTask?limit=200" | jq '[.[] | {title, owner, customerProjectId, dueDate, daysPastDue}]'
gw "$PM2_TOKEN" "/overdueTask?limit=200" | jq '[.[] | {title, owner, customerProjectId, dueDate, daysPastDue}]'

# Program manager sees the supervised union; admin and internalReadOnly see all:
gw "$PGM_TOKEN" "/overdueTask?limit=200" | jq '[.[] | {title, customerProjectId}]'
gw "$ADMIN_TOKEN" "/overdueTask?limit=200" | jq '[.[] | {title, customerProjectId}]'
gw "$RO_TOKEN" "/overdueTask?limit=200" | jq '[.[] | {title, customerProjectId}]'
```

**Expected:** `pm-1` sees only the `pm-1`-owned project's overdue task (the
past-due follow-up from Beat 3 — overdue is derived purely from the task's
open status and due date, so it remains until completed or bypassed); `pm-2`
sees only `pm-2`'s overdue task (`T_PM2` on the rule-assigned project);
`pgm-1` sees both (supervised union); `admin` and `internal-ro-1` see both.
Each entry carries the task, project, owner, `dueDate` and `daysPastDue`. In
the portal, `/overdue` lists the same rows (`overdue-row-{taskId}`).

**Read-only: read anything, mutate nothing.**

```bash
# Reads succeed across customers (no customer assignment needed):
curl -s -o /dev/null -w "%{http_code}\n" "$PM_BASE/customerProject/$RULE_PROJ" \
  -H "Authorization: Bearer $RO_TOKEN"

# Every mutation and the unassigned queue are refused 403:
curl -s -X POST "$PM_BASE/customerProject/$RULE_PROJ/readyForExecution" \
  -H "Authorization: Bearer $RO_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" \
  | jq '{code, reason}'
gw "$RO_TOKEN" "/unassignedQueue" | jq '{code, reason}'
```

**Expected:** the project read is `200`; `readyForExecution` returns `403
Forbidden`; the unassigned queue returns `403 Forbidden` with no entries. In
the portal, `internal-ro-1`'s shell carries `data-testid="readonly-mode"` and
no mutating control (claim, assign, transfer, task actions, checklist
complete, ready, close) is rendered; a direct attempt surfaces the API's TMF
403 as an access-refused message.

## Gate and error reasons in this demo

| Reason | Status | Where it appears in the beats |
|---|---|---|
| `OpenMandatoryChecklistItems` | 409 (+ `openItems[]`) | Beat 4 — ready gate refused naming the open mandatory handoff items |
| `OpenMandatoryClosureItems` | 409 (+ `openItems[]`) | Beat 5 — close refused naming the open mandatory closure items |
| `ImmutableRecord` | 409 | Beat 5 — second acceptance capture (different key) and PATCH of the acceptance record |
| `NoClosureChecklist` | 409 | Beat 5 optional branch — a project created with no active closure template |
| `MissingCustomerAcceptance` | 409 | Not reachable through the API (template invariant); proven by the dev smoke leg — see the Beat 5 note |
| `ProjectClosed` | 409 | Beat 5 — any mutation of the closed project |
| `BypassReasonRequired` | 400 | Beat 3 — bypass without a `reason` |
| `TaskFinalState` | 409 | Beat 3 — recall/bypass of a completed or bypassed task (not shown; `T_BYP` is terminal) |
| `InvalidTarget` | 400 | Beat 2 — assign/transfer to a deactivated, non-PM or non-covering target |
| `AlreadyClaimed` | 409 | Beat 2 — concurrent claims resolve to one winner (smoke leg) |
| `Forbidden` | 403 | Beat 6 — `internalReadOnly` mutation and queue read; out-of-scope PGM rule changes |

## Talking points

- **TMF standards:** the 29 new operations follow TMF630 (`id`/`href`/`@type`,
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`,
  `application/merge-patch+json`, the TMF `Error` schema with `code`/`reason`);
  roles are TMF672-shaped (`programManager`, `internalReadOnly`,
  `customerProjectManager`, `admin`); the events ride the TMF688 hub
  (CloudEvents 1.0 `galaxy.project-management.<EventType>`).
- **Catalog-driven orchestration is untouched here:** the readiness gate is
  **project-level only** (D-OM-PM-10) — no orchestration/fulfillment consumer
  is wired. Checklist templates and assignment rules are **data**, not code: a
  rule or template change applies to the next project with no redeploy.
- **Sync and async on every edge:** every command is sync REST with
  `Idempotency-Key` (replays return the original result, replaying a key never
  writes a second history row or event); the async variant is the event
  stream — `CustomerProjectAssignmentChangeEvent`,
  `ProjectTaskAssignmentChangeEvent`, `ProjectTaskStateChangeEvent`,
  `ProjectChecklistStateChangeEvent` — all committed in the same DSQL
  transaction (outbox) and published post-commit; recall publishes **both**
  task events in one transaction.
- **Security by construction:** ownership never outruns customer coverage
  (claim caller, assign/transfer target, rule target must be an active
  `customerProjectManager` covering the project's customer); the unassigned
  queue is the explicit summary-only cross-customer read exception;
  `internalReadOnly` is read-any and deny-by-absence on every mutation; the
  closure template invariant guarantees a mandatory `customerAcceptance` item;
  acceptance is immutable (no UPDATE/DELETE SQL, single INSERT, always-409
  routes).
- **Live updates are authorized per subscriber:** AppSync Events browser
  subscriptions go through a Lambda authorizer (valid Cognito user JWT, token
  `sub` == path user on `/users/{userId}/followups`, customer coverage on
  `/projects/{projectId}`); the shared events API key is publish-side only.
  A standalone bypass state event is acknowledged without publishing and its
  liveness rides the ≤30 s fallback poll (m-3409 accepted residual).
- **AI agents:** the same contract operations back the 12 project-management
  MCP tools (`getUnassignedQueue`, `claimProject`, `assignProject`,
  `transferProject`, `recallTask`, `bypassTask`, `transferTask`,
  `completeChecklistItem`, `markProjectReadyForExecution`, `closeProject`,
  `getOverdueTasks`, `getMyFollowUps`) — every call carries the calling user's
  token and the same Cedar decisions, so the project-status agent sees only
  the caller's follow-ups and overdue scope; side-effecting tools require an
  explicit user confirmation turn.
- **Live onboarding:** this change makes **no outbound calls** and adds no
  connector or simulator; the integration hub stays as delivered.
