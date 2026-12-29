# Runbook: PM assignment, checklists and follow-ups operations

Operates the Program Manager (PM) workspace delivered by
`add-pm-assignment-and-checklists` (roadmap #15): the shared unassigned queue
and rule-based automatic assignment, checklist templates, the closure gate and
the customer-acceptance archive, task recall/bypass event expectations, "my
follow-ups", and the AppSync Events subscription authorizer.

Design: [`openspec/changes/add-pm-assignment-and-checklists/design.md`](../../openspec/changes/add-pm-assignment-and-checklists/design.md)
(Workflows, Error model, Security and IAM, Configuration, Adjudication
obligations). Component behavior:
[`services/project-management/README.md`](../../services/project-management/README.md)
› Program Manager workspace and
[`services/identity-access/README.md`](../../services/identity-access/README.md)
› `programAssignment`. Release gate (deploy order, seed, dev smoke):
[`docs/runbooks/deploy-dev.md`](deploy-dev.md) › §3u. Demo walkthrough:
[`docs/demo/add-pm-assignment-and-checklists.md`](../../docs/demo/add-pm-assignment-and-checklists.md).

## 0. Prerequisites and tokens

- Stacks deployed by the human-run operator gate
  ([`deploy-dev.md`](deploy-dev.md) › §3u): `Galaxy-dev-Identity` (groups +
  migrations 0013/0014), `Galaxy-dev-IdentityAccess` (`programAssignment`
  routes), `Galaxy-dev-ProjectManagement` (migrations 0029–0051 + Cedar),
  `Galaxy-dev-PortalEvents` (AppSync Events API, bridge, Lambda authorizer),
  then the idempotent seed
  (`scripts/seed_pm_assignment_and_checklists.py`, including the closure
  template with the mandatory `customerAcceptance` item).
- `infra/cdk-outputs.dev.json` present, valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- The demo users and their passwords come from the seed: `galaxy-admin`
  (`galaxy/dev/identity/admin-user-password`) and the fixture users `pm-1`,
  `pm-2`, `pgm-1`, `internal-ro-1`
  (`galaxy/dev/identity/fixture-<username>-password`, read at sign-in time,
  never printed). Rules, templates and assignments are created by the seed
  through the APIs — nothing is hard-coded.

Shell setup for every section below (from the repo root):

```bash
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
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
PM1_TOKEN=$(sign_in pm-1 galaxy/dev/identity/fixture-pm-1-password)
PM2_TOKEN=$(sign_in pm-2 galaxy/dev/identity/fixture-pm-2-password)
PGM_TOKEN=$(sign_in pgm-1 galaxy/dev/identity/fixture-pgm-1-password)
RO_TOKEN=$(sign_in internal-ro-1 galaxy/dev/identity/fixture-internal-ro-1-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
PM2_SUB=$(sub_of "$PM2_TOKEN")
```

Sanity-check the seeded supervision (`pgm-1` oversees `pm-1` and `pm-2`; admin
only) — it drives all `programManager` scope decisions:

```bash
curl -s "$ID_BASE/programAssignment?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, programManager: .programManager.id, projectManager: .projectManager.id}'
```

**Expected:** two rows — `pgm-1`→`pm-1` and `pgm-1`→`pm-2`. An unassignment
revokes oversight on the very next policy decision (no redeploy).

The full automated gate is the smoke script (section 7); this runbook covers
the individual operational levers.

## 1. Unassigned queue and rule-based assignment

### Rules are API-managed data — no redeploy

`projectAssignmentRule` is DSQL configuration. `admin` maintains rules
unscoped; a `programManager` may create/update/delete only rules whose
customer is covered by its supervised PMs **and** whose target is one of its
supervised PMs (403 otherwise). Rule **reads** are unscoped for
`programManager` (accepted residual — configuration metadata). Every accepted
mutation writes one `identity_audit_entry` row (`rule.create` / `rule.update` /
`rule.delete`) in the same transaction.

A rule change applies to **subsequent** project creations — no deployment, no
restart. The order-feed path and manual create evaluate the rules
**post-commit**:

```bash
# List rules (id, priority, customer, target, active):
curl -s "$PM_BASE/projectAssignmentRule?limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, priority, customerExternalId, targetUserId, active}'
```

**Expected:** the three seeded rules — priority 10 `customer-b` → `pm-2`, and
two fail-safe rules (a deactivated target and a non-covering target).

```bash
# Create a rule (first match by lowest priority wins; priority must be unique):
curl -s -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 15, "customerExternalId": "customer-demo", "targetUserId": "'"$PM1_SUB"'", "active": true}' \
  | jq '{id, priority, customerExternalId, targetUserId, active}'
# (RULE_ID = the returned id)
```

**Expected:** `201` with the rule and its id. To change its priority, target,
customer or flag, or to retire it:

```bash
# Update (merge-patch; closed against {priority, customerExternalId, targetUserId, active}):
curl -s -X PATCH "$PM_BASE/projectAssignmentRule/$RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"active": false}' | jq '{id, active}'

# Delete (204; an idempotency replay returns the original result):
curl -si -X DELETE "$PM_BASE/projectAssignmentRule/$RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" | head -1
```

**Expected:** the patch returns `200` with `active: false`; the delete returns
`204`.

```bash
# Out-of-scope maintenance by a program manager is 403 before any write:
curl -si -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $PGM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 16, "customerExternalId": "customer-out-of-scope", "targetUserId": "'"$PM1_SUB"'", "active": true}' \
  | head -1
```

**Expected:** `HTTP/2 403` (the customer is not covered by the PGM's
supervised PMs). An in-scope PGM create (covered customer + supervised PM) is
`201`.

### The unassigned queue is the recovery path

When a project is created without an owner — no rule matches, or the matched
rule failed safe — it lands in the **unassigned queue**. There is no retry
loop and no alarm: the queue is the visible recovery path, and any queue
holder can claim the project or assign it.

```bash
# The summary-only queue, FIFO by createdDate (PM/PGM/admin only):
curl -s "$PM_BASE/unassignedQueue?limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, name, customerExternalId, state, executionReadiness, createdDate}'
```

**Expected:** owner-less projects only, with **no** `sites` or `tasks` keys
(a queue entry grants no project access). `internalReadOnly` gets `403`:

```bash
curl -si "$PM_BASE/unassignedQueue" -H "Authorization: Bearer $RO_TOKEN" | head -1
```

**Expected:** `HTTP/2 403`.

Recovery from the queue (see the demo for the concurrent-claim race):

```bash
# A covering PM claims the project (no body; Idempotency-Key required):
curl -s -X POST "$PM_BASE/customerProject/<project-id>/claim" \
  -H "Authorization: Bearer $PM1_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" | jq '{id, ownerUserId, executionReadiness}'

# An admin or in-scope PGM assigns to a named target:
curl -s -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"targetOwner": "'"$PM2_SUB"'"}' \
  | jq '{id, ownerUserId}'
```

**Expected:** `200` with `ownerUserId` set; the project disappears from the
queue. A target that is deactivated, not an active `customerProjectManager`
or does not cover the project's customer → `400 InvalidTarget` (owner
unchanged, no event); a losing concurrent claim → `409 AlreadyClaimed`; an
unreachable identity directory on a manual command → `503 ServiceUnavailable`
(fail closed, owner unchanged).

### Interpreting the five `assignment_rule_skipped` dimensions

The rule evaluation emits the CloudWatch metric **`assignment_rule_skipped`**
(namespace `Galaxy`, `Count`, dimension `reason`) and a structured warning log
whenever a freshly created project is left unassigned. There is **no alarm by
design** — paging belongs to the notifications change (#17).

```bash
aws cloudwatch get-metric-statistics \
  --namespace Galaxy --metric-name assignment_rule_skipped \
  --dimensions Name=reason,Value=<reason> \
  --start-time <ISO-8601 UTC> --end-time <ISO-8601 UTC> \
  --period 300 --statistics Sum \
  --profile aws-toolkit --region us-east-2
```

| `reason` | Meaning | Operator action |
|---|---|---|
| `noRuleMatch` | No active rule matched the project's `customerExternalId` | Expected for customers without a rule (they land in the queue). Add a rule if the customer should auto-assign |
| `targetNotActivePm` | The matched rule's target is deactivated (or no longer an active `customerProjectManager`) | Fix or replace the target, or deactivate the rule; the project is in the queue |
| `targetNotCovering` | The target is an active PM but does not hold a customer assignment covering the rule's customer | Give the target a covering customer assignment or repoint the rule's target; the project is in the queue |
| `targetLookupFailed` | The identity directory (or the rule read) could not be read at evaluation time — fail-safe skip | Check the DSQL/identity tables and retry; creation was **not** blocked. Check for a transient outage pattern |
| `assignmentConflict` | The post-commit conditional assign lost an OCC race / found the project already owned | Usually benign (the project already has an owner or is in the queue); a persistent stream points at concurrent writes |

Any skip leaves the project **unassigned** — never a partial or unvalidated
assignment, and never a failed creation. An alertable window belongs to #17;
operate the queue in the meantime.

## 2. Checklist-template management

Templates are DSQL configuration maintained by `admin` and `programManager`
only (any other role `403`; template maintenance is **not** oversight-scoped
— accepted residual). Templates are `handoff` or `closure`; instances copy the
template's items at project creation, so **template changes affect subsequent
projects only**.

```bash
# List templates (filter kind / active):
curl -s "$PM_BASE/projectChecklistTemplate?limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, kind, name, priority, active, items: [.items[] | {label, mandatory, itemKey}]}'
```

**Expected:** the seeded handoff template (priority 1, active; items
"Confirm access windows" mandatory, "Collect final drawings" optional, "Sign
off site survey" mandatory) and the seeded closure template (priority 1,
active; "Customer acceptance" **mandatory with `itemKey: customerAcceptance`**,
"Supplier invoice clearance" mandatory, "Final drawings" and "Delivery report"
optional).

### The closure-template invariant

Every `kind: closure` template **MUST** contain a mandatory item with
`itemKey: "customerAcceptance"`. Creating or updating a closure template
without it is **400 `ClosureAcceptanceItemRequired`** — nothing is created or
changed, no audit row, no event. `PATCH` is closed against `{name, active}`
and re-validates the stored items; **items are immutable after create**.

```bash
# A closure template without the mandatory customerAcceptance item is refused:
curl -si -X POST "$PM_BASE/projectChecklistTemplate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"kind": "closure", "name": "Demo closure without acceptance", "priority": 2, "active": true, "items": [{"label": "Supplier invoice clearance", "mandatory": true}]}' \
  | head -1
```

**Expected:** `HTTP/2 400` with reason `ClosureAcceptanceItemRequired`; no
template appears in the list.

```bash
# A valid closure template (mandatory customerAcceptance item, closed body):
curl -s -X POST "$PM_BASE/projectChecklistTemplate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"kind": "closure", "name": "Demo closure v2", "priority": 2, "active": false, "items": [{"label": "Customer acceptance", "mandatory": true, "itemKey": "customerAcceptance"}, {"label": "Invoice clearance", "mandatory": true}]}' \
  | jq '{id, kind, name, priority, active}'
# (TEMPLATE_ID = the returned id)
```

**Expected:** `201`. Note `active: false` — the default template is the
**lowest-priority active** template of the kind, so an inactive one is not
selected until activated. An explicit `handoffTemplateId`/`closureTemplateId`
on manual project creation must exist and match the kind, else `404` with no
project created; no active template of a kind → no checklist of that kind.

```bash
# Rename / retire (merge-patch; items are immutable):
curl -s -X PATCH "$PM_BASE/projectChecklistTemplate/$TEMPLATE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"active": true}' | jq '{id, active}'

# Read the seeded closure template's id, then try to delete it (instantiated):
CLOSURE_TEMPLATE_ID=$(curl -s "$PM_BASE/projectChecklistTemplate?kind=closure&active=true" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
curl -si -X DELETE "$PM_BASE/projectChecklistTemplate/$CLOSURE_TEMPLATE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" | head -1
```

**Expected:** the patch returns `200` with `active: true`; deleting a template
that has been instantiated on any project returns `HTTP/2 409`
(reason `TemplateInUse`) and the template still exists. A template never
instantiated deletes `204` (requires `Idempotency-Key`).

Each accepted template mutation writes one `identity_audit_entry` row
(`template.create` / `template.update` / `template.delete`, target = the
template id) in the same transaction; a rejected mutation writes none. Every
`projectChecklist` instance carries its `templateId` and keeps its copied
items unchanged even if the template changes later.

## 3. Closure gate troubleshooting

Closing a project is `PATCH /customerProject/{id}` with
`{"state": "closed"}`. The gate runs **inside** the close transaction in a
pinned order; read the `reason` on the 409 instead of guessing:

| Order | `reason` | Meaning | Fix |
|---|---|---|---|
| 1 | `NoClosureChecklist` | The project has **no** closure checklist (e.g. it was created while no closure template was active) | The API has no retro-instantiation (out of scope by design) — the project stays `active` and cannot close. Ensure an active closure template exists before creating the project; escalate to the project owner if an existing project must be closed without one |
| 2 | `OpenMandatoryClosureItems` | At least one **mandatory** closure item is open — the body's `openItems[]` names each one (`id`, `label`, `mandatory`) | Complete the named items as the owning PM / supervising PGM / admin, then retry the close |
| 3 | `MissingCustomerAcceptance` | Every mandatory closure item is complete but **no customer-acceptance record exists** — the message names the missing acceptance | The acceptance can only be captured by completing the closure checklist's reserved `customerAcceptance` item with optional `evidenceReference`. This state is reachable only with a checklist that lacks a mandatory `customerAcceptance` item (a legacy/pre-invariant checklist; the smoke script builds that fixture via DSQL because the template invariant blocks it through the APIs) |

Every refusal leaves the project `active` and publishes nothing. Once the
mandatory closure items are complete **and** acceptance is captured, the close
returns `200` (state `closed`) and publishes one
`CustomerProjectStateChangeEvent`. A closed project refuses every further
mutation with `409 ProjectClosed`.

Inspect the blockers:

```bash
# The project's closure items (state open|complete, mandatory, itemKey):
CL_ID=$(curl -s "$PM_BASE/projectChecklist?customerProjectId=<project-id>&kind=closure" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
curl -s "$PM_BASE/projectChecklistItem?projectChecklistId=$CL_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, label, mandatory, itemKey, state, completedByUserId, completedAt}'

# Complete the reserved acceptance item with an evidence reference:
curl -s -X POST "$PM_BASE/projectChecklistItem/<acceptance-item-id>/complete" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"evidenceReference": "ev-demo-1"}' \
  | jq '{id, itemKey, state, completedByUserId, completedAt}'

# The archived acceptance record (retrievable before and after closure):
curl -s "$PM_BASE/projectAcceptance?customerProjectId=<project-id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, acceptedByUserId, acceptedAt, evidenceReference}'
```

**Expected:** `open` mandatory items are named by the 409's `openItems[]`
until completed; completing the `customerAcceptance` item returns `200` with
`state: complete`, `completedByUserId` and `completedAt`, and creates the
acceptance record in the same transaction. Re-completing an already-complete
**non-acceptance** item is an idempotent `200` no-op with no second event.

### Acceptance is immutable

```bash
# A second capture under a DIFFERENT Idempotency-Key is 409 ImmutableRecord:
curl -si -X POST "$PM_BASE/projectChecklistItem/<acceptance-item-id>/complete" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"evidenceReference": "ev-demo-2"}' | head -1

# PATCH and DELETE of the acceptance record are ALWAYS 409 ImmutableRecord:
curl -si -X PATCH "$PM_BASE/projectAcceptance/<acceptance-id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"evidenceReference": "tampered"}' | head -1
curl -si -X DELETE "$PM_BASE/projectAcceptance/<acceptance-id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" | head -1
```

**Expected:** all three return `HTTP/2 409` with reason `ImmutableRecord`; the
original record (same actor, timestamp and `evidenceReference`) is unchanged
and still returned by `GET /projectAcceptance/{id}` — also **after** the
project is closed. A caller not covering the project's customer gets `403`
with no record disclosed. The evidence reference is an inert string — nothing
fetches it.

## 4. Recall and bypass event expectations

All events ride the delivered outbox (written in the **same DSQL transaction**
as the change, published post-commit; rejected commands publish nothing).

| Action | Events written (same transaction) | Notes |
|---|---|---|
| `POST /projectTask/{id}/recall` | **exactly one** `ProjectTaskAssignmentChangeEvent` (subject = task id; `ownerUserId: null`, `status: "open"`, `action: "recalled"`, `actorUserId`) **and exactly one** `ProjectTaskStateChangeEvent` (subject = task id; status `open`) | Task returns to the project's open pool (`owner: null`); a final-state task (`completed`/`bypassed`) is `409 TaskFinalState` |
| `POST /projectTask/{id}/bypass` (body `{reason}`) | **exactly one** `ProjectTaskStateChangeEvent` (status `bypassed`) — **no** assignment event | `reason` is mandatory (`400 BypassReasonRequired`); `bypassed` is terminal and leaves open/overdue counts and follow-ups |
| `POST /projectTask/{id}/transfer` (body `{targetOwner}`) | **exactly one** `ProjectTaskAssignmentChangeEvent` (`action: "transferred"`) | Target must be an active user (`400 InvalidTarget`) |
| `PATCH /projectTask/{id}` owner change | **exactly one** `ProjectTaskAssignmentChangeEvent` | Same owner-change service as transfer |

**Portal routing (AppSync Events bridge):**

- **Recall** is routed reliably by its `ProjectTaskAssignmentChangeEvent`
  (which carries `customerProjectId`, the previous owner and the new owner =
  null) to `/projects/{projectId}` and to both users'
  `/users/{userId}/followups` channels. The paired
  `ProjectTaskStateChangeEvent` is routed to `/projects/{projectId}` only as a
  **best-effort same-batch hint** (when it lands in the same SQS batch as the
  assignment event); if it lands in a different batch it is acknowledged
  without publishing — recall's routing guarantee does not depend on it.
- **A standalone bypass** `ProjectTaskStateChangeEvent` cannot be routed: the
  delivered state-event body is `{projectTask: {id, status}}` with subject =
  task id and carries no project id or owner (m-3409 **accepted residual**).
  The bridge **acknowledges it without publishing**. Bypass liveness — the
  task leaving open/overdue counts and follow-ups — rides the **≤30 s
  fallback poll** (portal poll `30000` ms) or any user-initiated refetch.
  The same O-1 family applies to a queue viewer who does not cover a project's
  customer, who cannot receive that project's channel events.
- An additive `customerProjectId`/`ownerUserId` enrichment of the
  `ProjectTaskStateChangeEvent` body (asyncapi 1.4.0, `events.py`, the bridge,
  tests) is the recorded future path if live bypass propagation is later
  required — not part of this change.

To confirm expected events live: open the project in the Project Portal (or a
hub listener with `query: component=project-management`), recall a task and
observe the assignment event on `/projects/{projectId}` and the follow-ups
list of the previous owner; bypass a task and confirm the task leaves
follow-ups/overdue on the next fetch (≤30 s) rather than immediately.

## 5. Follow-up scope

`GET /myFollowUps` returns the **signed-in caller's** aggregate:

- **`projects[]`** — projects the caller owns (`owner_user_id = caller.subject`);
- **`tasks[]`** — open or in-progress tasks assigned to the caller (`owner =
  caller.subject`), **including ad hoc tasks**, with `dueDate` and `overdue`
  flag;
- **no `checklistItems` member** — checklist items are **never** listed (OM-PM-42
  / D-FOLLOWUPS-CHECKLISTS; `ProjectChecklistItem.assignedToUserId` and
  `ProjectChecklistTemplateItem.defaultOwnerUserId` are deprecated-unused);
- **unpaged** — documented deviation (per-user cardinality is small);
  computed at query time, no stored projection.

**Access — every signed-in user.** `listMyFollowUps` authorizes
`readProjectData` on the role-free **`MyFollowUps`** resource through the
additive permit `ProjectManagementOwnFollowUpsRead`
(`principal is User && resource is MyFollowUps`) — no role condition and no
customer condition; the handler query is pinned to `caller.subject`. Callers
holding only `orderOperations` or `integrationEngineer`, `internalReadOnly`,
and users with no listed role all get `200` with their own aggregate, and
**M2M `Client` principals are refused** (`principal is User`; the same Client
is also refused on the created/owned project collections and the queue).

```bash
curl -s "$PM_BASE/myFollowUps" -H "Authorization: Bearer $PM1_TOKEN" \
  | jq '{projects: [.projects[] | {id, name, state}], tasks: [.tasks[] | {id, title, status, dueDate, overdue}]}'
```

**Expected:** only `pm-1`'s owned projects and their open/in-progress tasks;
the response object has exactly the keys `projects` and `tasks`. Nothing of
another user appears.

Common "missing from my follow-ups" causes:

| Symptom | Cause |
|---|---|
| A checklist item the user is assigned to is not listed | By design — checklist items are never follow-ups |
| A completed or bypassed task is not listed | Only `open`/`inProgress` tasks are listed |
| A task on an unassigned project is not listed for anyone | Tasks on unassigned projects have no owner (the open-pool exception) |
| A task transferred to a colleague is still shown | The view updates live via `ProjectTaskAssignmentChangeEvent`; on a disconnect the ≤30 s fallback poll or a refetch refreshes it |
| A bypassed task is still shown for ≤30 s | Standalone bypass liveness rides the ≤30 s fallback poll (m-3409 = section 4) |

## 6. AppSync Events authorizer troubleshooting

Every browser subscription goes through the **AppSync Events Lambda authorizer**
(`infra/lambda/portal-events-authorizer/`, attached to the `Galaxy-dev-PortalEvents`
Events API with authorizer cache TTL 0). The shared events API key is
publish-side only (held by the bridge Lambda) and is never embedded in a
frontend. The authorizer verifies a Cognito **user** access token, then:

- `/users/{userId}/*` (per-user follow-ups channel) — the token `sub` must
  equal the path `{userId}`; this applies to **every** role (even admin — a
  user never subscribes to another user's channel);
- `/projects/{projectId}` (per-project channel) — the subscriber's
  assigned-customer coverage of the project's customer is read at decision
  time (a `programManager`'s coverage is its supervised PMs' customer union;
  `admin` passes; an unknown project, a project without a customer, or an
  uncovered customer is refused for everyone else — including
  `internalReadOnly` without coverage);
- any other channel (wildcards, extra path segments), `EVENT_PUBLISH` or an
  unknown operation is refused by default; unknown subscribe operations are
  denied.

Refusal causes (the authorizer **fails closed**: a verification or
directory-read error refuses the request; the response never carries a reason
or principal data, and no token or channel value is logged):

| Cause | Authorizer log line (`authorization decision: outcome=deny reason=…`) |
|---|---|
| Missing/expired/tampered token, ID token, M2M client token, or the shared events API key used as the token | `unauthorized_principal` |
| Valid token but `sub` ≠ path `{userId}` on `/users/{userId}/*` (e.g. `pm-2` subscribing to `pm-1`'s channel) | `user_channel_mismatch` |
| Uncovered customer / unknown project / project without a customer on `/projects/{projectId}` | `project_not_covered` |
| Channel missing or not one of the two families, or an unsupported operation | `missing_channel`, `unsupported_channel`, `unsupported_operation` |
| Malformed authorizer event | `invalid_event` |

Inspect the authorizer's CloudWatch log group (auto-named by CloudFormation —
resolve its physical id from the stack; the module logs only the decision
outcome and reason, no tokens):

```bash
AUTHORIZER_LG=$(aws cloudformation describe-stack-resources \
  --stack-name Galaxy-dev-PortalEvents \
  --query "StackResources[?ResourceType=='AWS::Logs::LogGroup' && contains(LogicalResourceId, 'Authorizer')].PhysicalResourceId" \
  --output text --profile aws-toolkit --region us-east-2)
aws logs tail "$AUTHORIZER_LG" \
  --filter-pattern "authorization decision" \
  --profile aws-toolkit --region us-east-2 --since 1h
```

**Expected:** `outcome=allow reason=own_user_channel` for a user's own
follow-ups channel and `outcome=allow reason=project_customer_covered` (or
`admin_project_channel`) for a covered project; `user_channel_mismatch` for a
cross-user subscription attempt. Coverage is re-evaluated on every connect and
subscribe (TTL 0), so a customer unassignment revokes live-channel access on
the next decision — no redeploy.

**O-1 fallback-poll note (with m-3409):** because the authorizer gates
`/projects/{projectId}` on customer coverage, a queue viewer who does not cover
a project's customer cannot receive that project's channel events — that
viewer's queue removals ride the **≤30 s fallback poll** and the per-user
follow-ups channel; and a standalone bypass state event is acknowledged
without publishing (section 4), so the bypassed task leaves the views on the
same **≤30 s fallback poll**. The portal poll is `30000` ms and is never
faster than 30 s — do not reduce it to "fix" perceived staleness, and do not
claim event-only liveness for the whole queue or for a standalone bypass.

## 7. Full automated gate (dev smoke)

After the §3u operator release gate (deploy + seed), run the smoke script; it
covers all ten legs against the deployed dev environment and obtains the demo
tokens itself (passwords read from Secrets Manager at run time):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

**Expected:** every line `PASS`, ending `smoke checks PASS`, exit 0. Legs:
order → queue; two-claim race (one `200`, one `409 AlreadyClaimed`);
recall delivers the `ProjectTaskAssignmentChangeEvent` (the paired state
event when present); follow-ups show projects + tasks only (no
`checklistItems`); readiness gate `409 OpenMandatoryChecklistItems` naming the
open items then `200` ready; closure refusal order (`NoClosureChecklist`,
`MissingCustomerAcceptance`, `OpenMandatoryClosureItems`); acceptance
immutable (PATCH/DELETE/second capture `409 ImmutableRecord`, retrievable
unchanged after closure); overdue scoping per role; read-only refusal (`403`,
read-all overdue retained); AppSync own-channel works and cross-user
subscription refused. The script never deploys or destroys anything.

**CPQ simulator target dependency:** leg 1 (order → queue) requires the CPQ
simulator's `targetUrl` to point at ProductOrdering so the accepted order
reaches ProductOrdering and its `ProductOrder` event reaches
ProjectManagement. The shared release smoke (`scripts/smoke-test.mjs`) leaves
`targetUrl` on `OrderIntakeStub` after `node scripts/release.mjs apply
--target=dev`, where the accepted order is recorded and never forwarded. The
smoke script resolves `Galaxy-dev-ProductOrdering.ApiEndpoint` from
`infra/cdk-outputs.dev.json`, sets
`PUT /_sim/cpq/config {"targetUrl": <ProductOrdering endpoint>}` before the
order leg and restores the previous `targetUrl` afterwards, even on failure —
so the gate is runnable as written after a release apply with no manual
repointing.

**Recall live-event guarantee (m-3409):** `/projects/{projectId}` receives
recall's `ProjectTaskAssignmentChangeEvent` — it carries the customer project
id, so routing is guaranteed. The paired `ProjectTaskStateChangeEvent` is a
**best-effort same-batch hint**: the bridge publishes it to the project
channel only when it lands in the same SQS batch as the assignment event and
acknowledges it without publishing otherwise; the smoke check requires the
assignment event and accepts the state event when present. A standalone
bypass state event is not published; bypass liveness rides the ≤30 s fallback
poll (section 4).

## 8. Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| `readyForExecution` / close returns `409` naming the **wrong** blocker | Stale read or a precondition you assumed was cleared | Read the 409 `reason` and `openItems[]`; the gate order is pinned (readiness: `OpenMandatoryChecklistItems`; closure: `NoClosureChecklist` → `OpenMandatoryClosureItems` → `MissingCustomerAcceptance`) |
| Closure template create/update returns `400 ClosureAcceptanceItemRequired` | The `kind: closure` payload lacks a `mandatory: true` item with `itemKey: customerAcceptance` | Add the item; nothing was stored and no audit row was written |
| Template delete returns `409 TemplateInUse` | The template has been instantiated on at least one project | Retire it with `PATCH {"active": false}` instead; existing instances keep their items |
| Rule create by a PGM returns `403` | Rule outside the PGM's oversight scope (customer not covered by its supervised PMs, or target not a supervised PM) | Use an admin, or a covered customer + supervised PM target; rule **reads** are unscoped for PGMs |
| Projects pile up in the unassigned queue | No matching rule, or a rule target failed safe (`assignment_rule_skipped`) | Check the metric dimensions (section 1) and the rules; claim/assign from the queue |
| A subscription closes right away / receives nothing | Authorizer refusal (section 6): bad/expired token, `sub` ≠ path on `/users/*`, uncovered customer on `/projects/*`, or an API key used as the token | Check the authorizer logs for the `deny reason`; re-sign in with a user token; confirm the caller's customer assignment / supervision |
| Bypassed task lingers in the portal up to ~30 s | m-3409 accepted residual — the standalone bypass state event is acknowledged without publishing | Expected; wait for the ≤30 s fallback poll (or refresh) |
| An `internalReadOnly` user gets `403` on the queue or any mutation | Deny-by-absence: the role is deliberately excluded from the `UnassignedQueue` permit and from every mutation permit | Expected; the role can read projects, checklists, acceptance and the overdue-task list across customers, but never mutate |
| M2M client calling `/myFollowUps` gets `403` | `MyFollowUps` is a user-only decision (`principal is User`) | Expected — M2M principals are refused; use a signed-in user token |
