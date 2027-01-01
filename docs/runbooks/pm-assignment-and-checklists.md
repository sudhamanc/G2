# Runbook: PM assignment, checklists, follow-ups and group assignment operations

Operates the Program Manager (PM) workspace delivered by
`add-pm-assignment-and-checklists` (roadmap #15) — the shared unassigned
queue and rule-based automatic assignment, checklist templates, the closure
gate and the customer-acceptance archive, task recall/bypass event
expectations, "my follow-ups", and the AppSync Events subscription authorizer
— and the project-assignment extension delivered by
`assign-projects-through-user-groups` (roadmap #33): group ownership and the
group queue, group-admin and platform-admin assignment, searchable
eligible-target lists, owners by display name, refusals that name the failing
condition, group-target assignment rules, the user-group deletion guard, the
hosted Portal's live-channel address and the hosted Studio's
`/tmf-api/event/*` forwarding (sections 9–15).

Design: [`openspec/changes/archive/2026-12-29-add-pm-assignment-and-checklists/design.md`](../../openspec/changes/archive/2026-12-29-add-pm-assignment-and-checklists/design.md)
(Workflows, Error model, Security and IAM, Configuration, Adjudication
obligations) and
[`openspec/changes/assign-projects-through-user-groups/design.md`](../../openspec/changes/assign-projects-through-user-groups/design.md)
(Decisions D1–D14, Migration Plan, Security and IAM, Error model, Test design
hooks). ADR-0055
([`docs/adr/0055-project-assignment-to-user-groups.md`](../adr/0055-project-assignment-to-user-groups.md))
records group ownership, the group queue, group-admin assignment authority,
display names, the rule target and the deletion guard. Component behavior:
[`services/project-management/README.md`](../../services/project-management/README.md)
› Program Manager workspace and
[`services/identity-access/README.md`](../../services/identity-access/README.md)
› `programAssignment`. Release gate (deploy order, seed, dev smoke):
[`docs/runbooks/deploy-dev.md`](deploy-dev.md) › §3u and §3v. Demo walkthroughs:
[`docs/demo/add-pm-assignment-and-checklists.md`](../../docs/demo/add-pm-assignment-and-checklists.md)
and
[`docs/demo/assign-projects-through-user-groups.md`](../../docs/demo/assign-projects-through-user-groups.md).
Threat model:
[`openspec/changes/assign-projects-through-user-groups/factory/threat-model.md`](../../openspec/changes/assign-projects-through-user-groups/factory/threat-model.md)
(§7 residuals RR-1–RR-11). Contracts:
[`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml)
(1.6.0),
[`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml)
(1.4.0) and
[`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml)
(1.4.0).

> **Deployment status.** `assign-projects-through-user-groups` is not yet
> deployed: its release gate (§3v of
> [`deploy-dev.md`](deploy-dev.md)), the `infra/bin/galaxy.ts` coordinator turn
> (task 10.1) and the live seed and smoke are pending the deploy stage. Do not
> claim a live check passed until the change's `factory/deploy-report.md`
> records it; the offline checks in section 14 were run on 2027-01-01.

## 0. Prerequisites and tokens

- Stacks deployed by the human-run operator gate
  ([`deploy-dev.md`](deploy-dev.md) › §3u and §3v): `Galaxy-dev-Identity`
  (groups + migrations 0013/0014 plus the additive display-name migration
  `0022` and the Cedar reference-schema additions for `GroupQueue`,
  `GroupTarget`, `AssignmentTarget` and `readAssignmentTarget`),
  `Galaxy-dev-IdentityAccess` (`programAssignment` routes; the exact-ARN
  `ssm:GetParameter` grant and `GALAXY_PM_API_ENDPOINT_PARAMETER` for the
  group-deletion guard), `Galaxy-dev-ProjectManagement` (migrations
  0029–0051 plus **0160–0169** and the **five additive Cedar policies**,
  project-management policy count **15 → 20**), `Galaxy-dev-PortalEvents`
  (AppSync Events API, bridge, Lambda authorizer), `Galaxy-dev-WebHosting`
  (Studio `/tmf-api/event/*` forwarding, `VITE_EVENT_HUB_API_BASE_URL: '/'`,
  Portal `VITE_APPSYNC_EVENTS_URL` and its CSP host — wired by the two
  additive lines in `infra/bin/galaxy.ts` from the coordinator's turn), then
  the idempotent seed
  (`scripts/seed_pm_assignment_and_checklists.py`, including the closure
  template with the mandatory `customerAcceptance` item and the
  group-assignment fixtures below).
- `infra/cdk-outputs.dev.json` present, valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- The demo users and their passwords come from the seed: `galaxy-admin`
  (`galaxy/dev/identity/admin-user-password`) and the fixture users `pm-1`,
  `pm-2`, `pm-3`, `pm-noemail`, `ops-1`, `pgm-1`, `internal-ro-1`
  (`galaxy/dev/identity/fixture-<username>-password`, read at sign-in time,
  never printed). Rules, templates, groups and assignments are created by the
  seed through the APIs — nothing is hard-coded.
- **Seeded group-assignment fixtures** (`assign-projects-through-user-groups`):
  user group **"Connectivity PMs"** (`g-1`, admin `pm-1`, members `pm-2` and
  `pm-noemail`, covering `customer-b`) and **"Field Services"** (`g-2`, admin
  `pm-3`, member `pm-2`, covering `customer-a`); projects **"Demo project 1 -
  unassigned"** (`customer-a`, unassigned), **"Demo project 2 - group queue"**
  (`customer-a`, waiting in "Connectivity PMs"'s queue), **"Demo project 3 -
  owned by pm-1"** (`customer-a`, owner `pm-1`), **"Demo project 4 - closed"**
  (closed after acceptance) and an overdue task on `pm-1`'s project.
  `pm-2` covers `customer-a` and `customer-b` directly; `pm-noemail` has no
  recorded name and no directory email (display name = its identifier) and
  no coverage; `pm-3` covers no customer directly (it administers "Field
  Services" but is not a member); `ops-1` holds only `orderOperations`;
  `u-9` is deactivated. The seed gets-or-creates everything and re-runs
  create nothing.
- **Dev operational rules:** dev Lambda concurrency 10 — run one live suite
  at a time and never during a release; never run
  `tests/integration/test_project_management_dev.py` against dev; live smoke
  and cloud-marked suites run one at a time; the assignment-through-groups
  smoke script submits **no order** (no CPQ simulator repoint is needed; if
  an order-submitting leg is ever added it must point the CPQ simulator
  `targetUrl` at product ordering and restore the prior value afterwards);
  dev teardown is human-only.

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
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PM_NOEMAIL_TOKEN=$(sign_in pm-noemail galaxy/dev/identity/fixture-pm-noemail-password)
OPS_TOKEN=$(sign_in ops-1 galaxy/dev/identity/fixture-ops-1-password)
PGM_TOKEN=$(sign_in pgm-1 galaxy/dev/identity/fixture-pgm-1-password)
RO_TOKEN=$(sign_in internal-ro-1 galaxy/dev/identity/fixture-internal-ro-1-password)
PM1_SUB=$(sub_of "$PM1_TOKEN")
PM2_SUB=$(sub_of "$PM2_TOKEN")
PM3_SUB=$(sub_of "$PM3_TOKEN")
```

The delivered fixture secrets exist only after the dev seed has provisioned
those users. If one is missing, run the seed (§14) rather than creating a
secret by hand.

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
supervised PMs (403 otherwise). A rule's target is **exactly one of** a person
(`targetUserId`) or a user group (`targetGroupId`) — both or neither is
`400 InvalidInput`, including on the merged PATCH result; a rule targeting a
user group is maintained by an **admin only**, so a program manager's
group-target create, patch or delete is `403` and the rule is unchanged. Rule
**reads** are unscoped for `programManager` (accepted residual — configuration
metadata). Every accepted mutation writes one `identity_audit_entry` row
(`rule.create` / `rule.update` / `rule.delete`) in the same transaction.

A rule change applies to **subsequent** project creations — no deployment, no
restart. The order-feed path and manual create evaluate the rules
**post-commit**:

```bash
# List rules (id, priority, customer, person target, group target, active):
curl -s "$PM_BASE/projectAssignmentRule?limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, priority, customerExternalId, targetUserId, targetGroupId, active}'
```

**Expected:** the three seeded rules — priority 10 `customer-b` → `pm-2`, and
two fail-safe rules (a deactivated target and a non-covering target). No
seeded rule targets a user group.

```bash
# Create a person-target rule (first match by lowest priority wins; priority must be unique):
curl -s -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 15, "customerExternalId": "customer-demo", "targetUserId": "'"$PM1_SUB"'", "active": true}' \
  | jq '{id, priority, customerExternalId, targetUserId, targetGroupId, active}'
# (RULE_ID = the returned id)

# Create a group-target rule (admin only; any existing user group is accepted —
# a group target is not filtered by customer coverage):
GROUP_ID=$(curl -s "$ID_BASE/userGroup?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.name == "Connectivity PMs") | .id')
curl -s -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 17, "customerExternalId": "customer-demo", "targetGroupId": "'"$GROUP_ID"'", "active": true}' \
  | jq '{id, priority, customerExternalId, targetUserId, targetGroupId, active}'
```

**Expected:** `201` with the rule and its id; `targetGroupId` is the group's
id and `targetUserId` is absent/null. The first matching active rule by lowest
priority wins, and a matching group-target rule places the new project in that
group's queue with mode `rule` and the rule id as actor in
`CustomerProjectAssignmentChangeEvent`.

```bash
# Update (merge-patch; closed against {priority, customerExternalId, targetUserId, targetGroupId, active}):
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
`204`. A PATCH that leaves both target columns set or both cleared is
`400 InvalidInput` and nothing changes.

```bash
# Out-of-scope maintenance by a program manager is 403 before any write:
curl -si -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $PGM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 16, "customerExternalId": "customer-out-of-scope", "targetUserId": "'"$PM1_SUB"'", "active": true}' \
  | head -1

# A program manager naming a user group as the target is 403 (admin only):
curl -si -X POST "$PM_BASE/projectAssignmentRule" \
  -H "Authorization: Bearer $PGM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"priority": 18, "customerExternalId": "customer-a", "targetGroupId": "'"$GROUP_ID"'", "active": true}' \
  | head -1
```

**Expected:** both `HTTP/2 403` and the rules unchanged. An in-scope PGM
create with a person target (covered customer + supervised PM) is `201`. The
delivered program-manager rule permit carries the `context has targetUserId`
guard, so a group-target call matches no program-manager permit; the admin
blanket still allows it.

**Fail-safe group target:** a group-target rule whose target group no longer
exists (or a directory failure) is skipped — the project stays unassigned and
creation still succeeds; the skip reason is `targetGroupMissing` (or
`targetLookupFailed` for a directory failure). A group target skips the
customer-coverage check; the group's members are still held to coverage when
they claim or are assigned.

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

**Expected:** projects with **no person owner and no owning user group**
only (`owner_user_id IS NULL AND owner_group_id IS NULL`), with **no** `sites`
or `tasks` keys (a queue entry grants no project access). A project assigned
to a user group is absent from this queue and waits in that group's queue
instead — see section 9.2.
`internalReadOnly` gets `403`:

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

**Expected:** `200` with `ownerUserId` set (and `ownerGroupId` null); the
project disappears from the queue. A target that is deactivated, not an active
`customerProjectManager` or does not cover the project's customer → `400
InvalidTarget` (owner unchanged, no event); a losing concurrent claim → `409
AlreadyClaimed`; an unreachable identity directory on a manual command → `503
ServiceUnavailable` (fail closed, owner unchanged). Assigning to a user group
(`targetGroupId`) and assigning to an eligible person from a searchable list
are covered in section 9.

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
| `targetGroupMissing` | The matched group-target rule's user group no longer exists (deleted after the rule was written) | Recreate the group, repoint the rule to an existing group or a person, or deactivate the rule; the project is in the shared unassigned queue and creation succeeded |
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
  a project owned by a user group has no person owner and is in **no** user's
  follow-ups while it waits in the group's queue (a member claims it or a group
  admin assigns it to see it here);
- **`tasks[]`** — open or in-progress tasks assigned to the caller (`owner =
  caller.subject`), **including ad hoc tasks**, with `dueDate` and `overdue`
  flag; a task created on a group-owned project has **no owner** until the
  project is owned by a person and the task is reassigned (task ownership is
  always a person; a group admin does not gain task reassignment);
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
| A group-owned project is not listed in any PM's follow-ups | Follow-ups key on `owner_user_id`; a group-owned project waits in that group's queue until a member claims it or a group admin assigns it (section 9) |
| A task on a group-owned project has no owner | Task ownership is always a person; the task gets no owner until the project is owned by a person and the task is reassigned |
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
| Group assignment returns `400 InvalidInput` `Exactly one of targetOwner or targetGroupId is required` | Both or neither target field was sent | Send exactly one: `targetOwner` (a person) or `targetGroupId` (a user group) |
| A non-member gets `400 InvalidTarget` from a claim with `does not cover customer '<id>'` | The group-queue claim passes the membership check but the caller's coverage does not include the project's customer | Expected refusal naming the missing coverage; the project stays in the group's queue. A platform admin can reassign, or the member's coverage changes through `POST /customerAssignment` / a group-covered customer |
| A non-member who covers the customer claims a group's project and gets `403` `Caller is not a member of the user group that owns project '<id>'` | The claim on a group-owned project requires membership of the owning group (ISS-1) | Expected; a member must claim or the group admin/admin must assign. The message does not disclose the group's name or id (ADV-1/ADV-7) |
| A group admin's assign returns `403` naming the target and group (`User '<id>' is not a member of user group '<name>'`) | The group admin named a user outside the group they administer | Pick a member from the group's eligible-target list; the API enforces membership even if a request is crafted by hand |
| A plain member's assign/transfer on a group-owned project is `403` | Only a group admin assigns; the claim permit carries `!(context has targetUserGroups)` so a member's assign/transfer cannot match it (m-5834) | Use the group admin or a platform admin |
| `DELETE /userGroup/{id}` returns `409 GroupOwnsProjects` | The group still owns at least one project; the message names the owned projects (≤ 10 listed, names truncated to 120 chars) | Reassign the owned project(s) to another group or an eligible person (`POST /customerProject/{id}/assign`), then delete the group |
| `DELETE /userGroup/{id}` returns `503` `The project-management service is unreachable; the user group was not deleted` | The deletion-launch read of project-management failed (timeout, non-200, redirect, malformed body) | Nothing was deleted and the idempotency key was not consumed; check the project-management API and retry with the same `Idempotency-Key` |
| `DELETE /userGroup/{id}` returns `503` `The policy configuration is unavailable` | The SSM parameter named by `GALAXY_PM_API_ENDPOINT_PARAMETER` is missing, unreadable, or not `https://<10-char api id>.execute-api.us-east-2.amazonaws.com` | Confirm the project-management stack wrote `/galaxy/dev/project-management/api-endpoint` and the identity-access Lambda has the exact-ARN `ssm:GetParameter` grant. No request was made and no token was sent |
| The hosted Portal still shows "Live updates are not configured" | `VITE_APPSYNC_EVENTS_URL` is absent from the Portal `/runtime-config.js` (the `portalLiveChannelUrl` prop is unset or `infra/bin/galaxy.ts` was not wired) | Confirm the two `infra/bin/galaxy.ts` lines are present and `Galaxy-dev-WebHosting` was redeployed; check the Portal CSP `connect-src` includes the `wss://<host>` host |
| A hosted Studio request to `/tmf-api/event/*` returns `404` or an HTML `403` | The Studio distribution was not redeployed (no `/tmf-api/event/*` behavior) or the web ACL blocked the request | Redeploy `Galaxy-dev-WebHosting`; check the `galaxy-dev-web` WAF sampled requests; unsigned requests are answered by the event hub with its own `401`, not by CloudFront |
| A group-owned project appears in the oversight view but in no one's follow-ups | Expected: the oversight collection is customer-scoped (ADV-5), follow-ups key on `owner_user_id` (RR-9) | No action; the group is shown as the owner in the oversight view |

## 9. Group ownership, group queues and group-admin assignment

Delivered by `assign-projects-through-user-groups` (roadmap row 33). ADR-0055
is the authoritative decision record; the design references are
`design.md` › Decisions D1–D14, Workflows, Handlers, Security and IAM and
Error model.

### 9.1 The one-owner model

- A project is owned by **exactly one** of: no one, a **user group**
  (`owner_group_id`) or a **person** (`owner_user_id`). The two columns are
  never both set; the database backstop is
  `ck_project_customer_project_one_owner CHECK (owner_user_id IS NULL OR
  owner_group_id IS NULL)` (migrations `0161`/`0162`), and the conditional
  `UPDATE` is the ownership invariant.
- Assigning to a user group clears any person owner and places the project in
  that group's queue, out of the shared unassigned queue. Assigning to (or
  claiming for) a person clears `owner_group_id`. Ownership does **not** change
  when group membership changes: a member removed from the group simply can no
  longer claim or work the project, and the group admin or a platform admin
  reassigns it.
- **Group targets are not filtered by customer coverage** (the owner's text is
  "any project to any user group"): any existing user group is accepted as a
  target. A **person** target and a claimant must be active, hold the
  `customerProjectManager` role and cover the project's customer (direct
  assignments ∪ group-covered customers); a member of a group that does not
  cover the project's customer is refused `400 InvalidTarget` naming the
  customer when they claim or are assigned.
- Group existence is checked before the transaction and re-checked inside it
  (`SELECT 1 FROM identity_user_group WHERE id = %s`); a missing group is
  `400 InvalidTarget` (`User group '<id>' does not exist`).
- A task created on a group-owned project has **no owner** (task ownership is
  always a person; task assignment to a user group is not offered). A group
  admin does not gain task reassignment: the delivered task authorities
  (owning PM / supervising PGM / admin) apply, so a task on a group-owned
  project is reassignable by a platform admin only.
- Every successful ownership change writes its
  `project_assignment_history` row and its one
  `CustomerProjectAssignmentChangeEvent` in the same DSQL transaction; the
  event carries `ownerGroupId`/`previousOwnerGroupId` and nullable person
  owner fields, and a rule assignment carries mode `rule` with the rule id as
  `actorUserId`. A rejected command writes no history row and publishes no
  event. No new event type, channel or consumer is added.
- `listCustomerProject` gains the optional `ownerGroupId` filter (used by the
  deletion guard and operators; the delivered row filter is unchanged).

### 9.2 The group queue — `GET /groupQueue`

`GET /tmf-api/projectManagement/v5/groupQueue` is a paged, **summary-only**
collection in creation-date order (FIFO; `ORDER BY created_at ASC, id ASC`).
Each `GroupQueueEntry` carries the project id, name, description, customer
reference, state, execution readiness, `ownerGroupId`, `ownerGroupName`,
`ownerDisplayName` (the group's name), `createdDate` and `lastUpdated` — **no
sites, tasks or other project detail**.

**Reader set:** a member of the group, a group administrator of the group, or
a platform admin. The collection row filter is the caller's memberships ∪
administered groups (every group for a platform admin). Any other caller —
including `internalReadOnly` and an M2M client — gets `403` with no entries;
without a valid token `401`. The optional `groupId` (UUID) filter narrows the
read to one group: a caller who neither belongs to nor administers that group
gets `403` (no existence oracle); a platform admin naming an unknown group
gets an empty page.

**The group queue grants no project access:** a direct
`GET /customerProject/{id}` remains `403` for a caller who does not cover the
project's customer, even after reading the queue entry (RR-5).

```bash
# All group queues the caller covers (pm-2 is a member of both groups):
curl -s "$PM_BASE/groupQueue?limit=100" -H "Authorization: Bearer $PM2_TOKEN" \
  | jq '.[] | {id, name, customerExternalId, ownerGroupId, ownerGroupName, createdDate}'

# One group's queue (pm-1 administers "Connectivity PMs"; admin sees every group):
curl -s "$PM_BASE/groupQueue?groupId=$GROUP_ID" -H "Authorization: Bearer $PM1_TOKEN" \
  | jq 'length'

# A caller outside the group (ops-1 is in no group): 403, no entries.
curl -si "$PM_BASE/groupQueue" -H "Authorization: Bearer $OPS_TOKEN" | head -1
```

**Expected:** `pm-2` sees one entry for "Demo project 2 - group queue" with
`ownerGroupName: "Connectivity PMs"`; `pm-1` sees the Connectivity PMs queue
(entry count as returned); `ops-1` gets `HTTP/2 403` with a TMF `Error` and no
data. Paging (`offset`/`limit`, default 50, max 1000) returns `X-Total-Count`
and `X-Result-Count`; `fields=` selects from the summary fields only. A member
who does not cover the project's customer still sees the entry and still gets
`403` on the direct project read:

```bash
curl -s -o /dev/null -w "%{http_code}\n" \
  "$PM_BASE/customerProject/<project-id>" -H "Authorization: Bearer $PM_NOEMAIL_TOKEN"
```

**Expected:** `403`.

### 9.3 Assignment commands and authorities

The delivered `POST /customerProject/{id}/claim`, `/assign` and `/transfer`
routes keep their paths and `Idempotency-Key` requirement. `/assign` and
`/transfer` take exactly one of `targetOwner` (a person identifier) or the new
`targetGroupId` (a user group identifier):

| Caller | May do | Refusal |
|---|---|---|
| Platform admin (`admin`) | Assign **any** project — unassigned, group-owned or person-owned — to **any existing user group** (`targetGroupId`) or **any eligible person** (`targetOwner`), including themselves when they hold `customerProjectManager` and cover the customer | Self-assignment when ineligible → `400 InvalidTarget` naming the failing condition; closed project → `409 ProjectClosed` |
| Program manager (`programManager`) | Delivered manual assign/transfer of a **person** target on an unassigned or person-owned project within its oversight scope | Naming a group target → `403` (only the admin blanket permits `GroupTarget`); out-of-scope person → `403`; person-owned transfer outside oversight → `403` |
| Group admin of the owning group (a user listed as an administrator of that user group) | Assign a project waiting in **that group's queue** to a **member of that same group** | Target not a member → `403` naming the target and the group; member who is inactive / lacks the project-manager role / does not cover the customer → `400 InvalidTarget` naming the failing condition; project in another group's queue or person-owned → `403`; plain member (not group admin) assign/transfer on a group-owned row → `403` (m-5834) |
| Owning project manager | Delivered transfer of a person-owned project | Non-owner transfer → `403` |
| Group administrator who is not a member | Cannot claim the group's project (claim requires membership) | `403` (`Caller is not a member of the user group that owns project '<id>'`) |

Body validation: both or neither target field → `400 InvalidInput`
`Exactly one of targetOwner or targetGroupId is required`; a non-UUID
`targetGroupId` → `400 InvalidInput` `targetGroupId must be a UUID`. An
`Idempotency-Key` is required; a re-submission with the same key returns the
original status and body and records exactly one history row; a refused
command leaves the key reusable. A closed project is `409 ProjectClosed` after
the Cedar decision. A losing OCC race is `409 AlreadyClaimed` (claim) or `409
StateConflict` (`Project '<id>' ownership changed concurrently; re-submit`).

```bash
# Platform admin assigns an unassigned project to the user group "Connectivity PMs":
curl -s -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"targetGroupId": "'"$GROUP_ID"'"}' \
  | jq '{id, ownerUserId, ownerGroupId, ownerGroupName, ownerDisplayName}'

# Platform admin reassigns a group-owned project to an eligible person (clears the group):
curl -s -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"targetOwner": "'"$PM2_SUB"'"}' \
  | jq '{id, ownerUserId, ownerGroupId, ownerDisplayName}'

# Group admin (pm-1 administers Connectivity PMs) assigns a queued project to a member:
curl -s -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"targetOwner": "'"$PM2_SUB"'"}' \
  | jq '{id, ownerUserId, ownerGroupId, ownerDisplayName}'
```

**Expected:** `200` with the refreshed `CustomerProject`: for a group target
`ownerUserId: null`, `ownerGroupId` the group id, `ownerGroupName` and
`ownerDisplayName` `"Connectivity PMs"`; for a person target `ownerUserId`
set, `ownerGroupId: null`, `ownerDisplayName` the person's display name
(`"pm-2@example.internal"`). Assigning to a group removes the project from the
shared unassigned queue; assigning to a person removes it from the group's
queue.

```bash
# Group admin names a non-member (pm-3): 403 naming the target and the group.
curl -s -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $PM1_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"targetOwner": "'"$PM3_SUB"'"}' \
  | jq '{code, reason, message}'
```

**Expected:** `403` with `reason: "Forbidden"`, `message: "User '<pm-3-sub>' is
not a member of user group 'Connectivity PMs'"`; the project still waits in
"Connectivity PMs"'s queue and no event is published.

```bash
# A non-admin naming a group target (field-services admin pm-3): 403.
curl -si -X POST "$PM_BASE/customerProject/<project-id>/assign" \
  -H "Authorization: Bearer $PM3_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"targetGroupId": "'"$GROUP_ID"'"}' | head -1
```

**Expected:** `HTTP/2 403`; ownership unchanged.

### 9.4 Claim rules (row-derived decision — ISS-1)

`POST /customerProject/{id}/claim` claims for the signed-in caller (no body;
`Idempotency-Key` required). The authorization decision is chosen from the
**loaded row**:

- **Unassigned** project → the delivered role-only `UnassignedQueue` decision
  (`customerProjectManager`, `programManager` or `admin`) plus the eligibility
  guard.
- **Person-owned** project → the same delivered role-only decision so a
  staggered race loser still reaches the conditional `UPDATE` and its `409
  AlreadyClaimed`.
- **Group-owned** project → the `GroupQueue` **claim** permit, which requires
  the caller to be a member of the owning group (`memberGroups.contains
  (owner_group_id)`) and requires the call to carry **no**
  `targetUserGroups` (`!(context has targetUserGroups)` — the separation that
  keeps a plain member's assign/transfer off the claim permit, m-5834). A
  non-member — even a `customerProjectManager` who covers the customer, or a
  group administrator who is not a member — is refused `403` before the
  transaction: owner unchanged, no history row, no outbox row, no event.

The claim `UPDATE` also binds the caller's membership: `WHERE id = %s AND
owner_user_id IS NULL AND (owner_group_id IS NULL OR owner_group_id = ANY(%s))`
(params: caller sub, project id, caller member group ids resolved once per
request). A row reassigned to a group the caller is not a member of, a
concurrent claim, or a person-owned row makes the rowcount 0 → re-read → `409
AlreadyClaimed` (`Project '<id>' is already owned`). After Cedar, the caller
must be an active `customerProjectManager` covering the project's customer,
else `400 InvalidTarget` naming the failing condition.

```bash
# A member claims a project waiting in the group's queue (pm-2 is in Connectivity PMs):
curl -s -X POST "$PM_BASE/customerProject/<project-id>/claim" \
  -H "Authorization: Bearer $PM2_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | jq '{id, ownerUserId, ownerGroupId, ownerDisplayName, ownerGroupName}'

# A non-member covering PM claims (pm-3): 403, the group is not named.
curl -s -X POST "$PM_BASE/customerProject/<project-id>/claim" \
  -H "Authorization: Bearer $PM3_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | jq '{code, reason, message}'

# A member who does not cover the project's customer (pm-noemail) claims: 400 InvalidTarget.
curl -s -X POST "$PM_BASE/customerProject/<project-id>/claim" \
  -H "Authorization: Bearer $PM_NOEMAIL_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | jq '{code, reason, message}'
```

**Expected:** `pm-2` gets `200` with `ownerUserId == $PM2_SUB`,
`ownerGroupId: null`, `ownerDisplayName: "pm-2@example.internal"`; `pm-3` gets
`403` with `reason: "Forbidden"` and `message: "Caller is not a member of the
user group that owns project '<id>'"`; `pm-noemail` gets `400` with `reason:
"InvalidTarget"` and a message naming `customer-a` as not covered. Two members
claiming concurrently yield one `200` and one `409 AlreadyClaimed`.

### 9.5 Searchable eligible-target lists — `GET /assignmentTarget`

`GET /tmf-api/projectManagement/v5/assignmentTarget` offers the **eligible**
targets for one assignment action, computed at request time from the identity
directory mirror (never filtered in the browser). Query parameters:

| Parameter | Rule |
|---|---|
| `customerProjectId` xor `projectTaskId` | Exactly one is required; both or neither → `400 InvalidInput` `Exactly one of customerProjectId or projectTaskId is required`. An unknown project/task is `404` |
| `kind` | `person` (default) or `group`. `kind=group` lists every user group by name and is offered only to a **platform admin** for a customer project; `kind=group` with `projectTaskId` → `400 InvalidInput` `kind=group is only offered for a customer project`; a group admin or other non-admin requesting `kind=group` is `403` |
| `search` | Optional; trimmed, 1–100 characters (present empty/whitespace-only or >100 → `400 InvalidInput` `search must be between 1 and 100 characters`). `LIKE` metacharacters `\`, `%`, `_` are escaped with the shared `galaxy_common.directory.escape_like` and the pattern is bound as `ILIKE %s ESCAPE '\'`. It matches the display label (recorded name, otherwise email address — **never** the user identifier when a label exists) and the names of the user groups the person belongs to; group entries match the group's name |

Each entry (`AssignmentTargetEntry`) carries `id`, `kind` and `displayName`;
a `person` entry also carries `userGroups` (id + name) when the person is in
groups, and its `id` is the user identifier to send as `targetOwner`. A
`group` entry's `id` is the group id to send as `targetGroupId`; no dialog
ever asks for a typed id. Only eligible entries are returned:

- **Person, for a project:** active users holding `customerProjectManager`
  whose effective coverage (direct assignments ∪ group-covered customers)
  covers the project's customer. For a group admin of the owning group, only
  eligible **members** of that group. The platform admin appears only when
  they themselves hold the role and cover the customer.
- **Person, for a task:** active users other than the task's current owner
  (`ProjectTask` transfer list; task ownership is always a person).
- **Group:** every user group by name, platform admin only.

Authorization reuses the decision the corresponding assignment or transfer
command would take for the loaded row, plus `readAssignmentTarget` on
`AssignmentTarget` for the owning group's administrator. A caller who may not
assign or transfer is `403` with **no** target data; an unreadable identity
directory is `503` with no data. The list discloses **no** role assignments
and **no** direct customer assignments. Paging is `offset`/`limit` with
`X-Total-Count`/`X-Result-Count` and `fields=` selection; one count, one page
and one batched group-name query per page (zero for an empty page).

```bash
# Platform admin: eligible people for a project (only active PMs covering its customer):
curl -s "$PM_BASE/assignmentTarget?customerProjectId=<project-id>&kind=person&limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, kind, displayName, userGroups}'

# Platform admin: user groups by name (kind=group is admin-only):
curl -s "$PM_BASE/assignmentTarget?customerProjectId=<project-id>&kind=group&limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | {id, kind, displayName}'

# Group admin of the owning group: only eligible members of that group:
curl -s "$PM_BASE/assignmentTarget?customerProjectId=<project-id>&kind=person" \
  -H "Authorization: Bearer $PM1_TOKEN" \
  | jq '.[] | {id, kind, displayName, userGroups}'

# Search matches display names and group names (case-insensitive substring):
curl -s --get "$PM_BASE/assignmentTarget" \
  --data-urlencode "customerProjectId=<project-id>" \
  --data-urlencode "kind=person" --data-urlencode "search=Connectivity" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | .displayName'

# LIKE metacharacters are literal, not wildcards (search "%" matches nothing):
curl -s --get "$PM_BASE/assignmentTarget" \
  --data-urlencode "customerProjectId=<project-id>" \
  --data-urlencode "kind=person" --data-urlencode "search=%" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'

# kind=group is refused to a group admin; a non-assigner is refused the list:
curl -si --get "$PM_BASE/assignmentTarget" \
  --data-urlencode "customerProjectId=<project-id>" --data-urlencode "kind=group" \
  -H "Authorization: Bearer $PM1_TOKEN" | head -1
```

**Expected:** the platform admin's person list offers only eligible people with
their display name and group names (`pm-1@example.internal` with no groups,
`pm-2@example.internal` with "Connectivity PMs" / "Field Services"; no entry
for an ineligible, inactive or non-PM user, and the admin only when eligible);
the group list lists "Connectivity PMs" and "Field Services" by name; the
group admin's list offers only eligible members of the owning group;
`search=Connectivity` returns only `pm-2`; `search=%` returns `0` entries; the
`kind=group` request by a group admin is `HTTP/2 403` with no data. An
unreadable directory is `503` (fail closed).

### 9.6 Group-target assignment rules

Covered in section 1 ("Rules are API-managed data — no redeploy"): a rule
target is exactly one of `targetUserId` or `targetGroupId`; a group-target
rule is maintained by an **admin only** (a program manager's attempt is
`403`); assigning by a matching group-target rule at creation places the
project in that group's queue with mode `rule`; a missing group is a
fail-safe skip with reason **`targetGroupMissing`** (project stays unassigned
and creation succeeds). No coverage check applies to a group target.

### 9.7 Group deletion guard — `DELETE /userGroup/{id}`

A user group that owns projects **cannot be deleted** until its projects are
reassigned. `DELETE /userGroup/{id}` in `identity-access` (admin only,
`Idempotency-Key` required) runs in the delivered order — authenticate,
`Idempotency-Key`, `manageUserGroup` on `UserGroup` before any load (non-admin
`403`), group load (unknown group `404`) — and then:

1. **Resolve the project-management base URL** from the SSM parameter named by
   `GALAXY_PM_API_ENDPOINT_PARAMETER` (`/galaxy/<env>/project-management/api-endpoint`),
   read with an exact-ARN `ssm:GetParameter` grant and cached per execution
   environment after validation. The value must match
   `^https://[0-9a-z]{10}\.execute-api\.us-east-2\.amazonaws\.com/?$` **before
   any token is sent** (ADV-3). `http://`, another host, a port, userinfo, a
   path, a query, a fragment or a non-URL → `503 ServiceUnavailable` `The
   policy configuration is unavailable`; **no request is made, no token is
   sent, nothing is deleted**; the malformed value is not cached and never
   logged. A missing env var or SSM error is the same `503`.
2. **Forwarded-token read** (ADR-0035 pattern): `GET
   {base}/tmf-api/projectManagement/v5/customerProject?ownerGroupId=<uuid>&fields=id,name&limit=10`
   with the caller's own bearer token, `X-Correlation-Id` and `traceparent`;
   connect timeout 1 s, total timeout 10 s, 256 KiB response cap,
   `allow_redirects=False`, no retries, closed parsing of `id`, `name` and
   `X-Total-Count` only. The token is never logged or placed in an error
   message (RR-3).
3. **Result:**
   - `200` with `X-Total-Count` `0` → the delivered delete transaction
     (children then the group row and one audit entry) → `204`.
   - `200` with a non-empty count → **`409 GroupOwnsProjects`** with the
     bounded message `User group '<name>' owns projects: <id> (<name>)[, and N
     more]` (at most 10 projects listed, names truncated to 120 characters,
     `N = total − listed`). The group, its admins, members, covered customers
     and the owned projects are unchanged; no audit row is written; one
     warning log carries the group id, count and correlation id and the
     `group_deletion_blocked` CloudWatch metric is emitted.
   - Any other status, timeout, connection error, redirect or malformed body
     → `503 ServiceUnavailable` `The project-management service is
     unreachable; the user group was not deleted`; nothing is deleted and the
     idempotency key is not consumed (a retry with the same key after
     recovery succeeds).
4. **Resolution:** the platform admin reassigns the group's projects to
   another user group or an eligible person, then deletes the group (`204`).
   The sub-second concurrent assignment-vs-delete write skew is accepted
   (RR-1; recovery is reassignment).

```bash
# Attempt to delete a group that owns a project -> 409 GroupOwnsProjects:
curl -s -X DELETE "$ID_BASE/userGroup/$GROUP_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | jq '{code, reason, message}'

# Reassign the owned project away (see section 9.3), then delete again -> 204:
curl -si -X DELETE "$ID_BASE/userGroup/$GROUP_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: $(uuidgen)" | head -1
```

**Expected:** the first call is `409` with `reason: "GroupOwnsProjects"` and a
message naming the group and its owned projects; the group, its members and
the project still wait in its queue. After reassignment the delete returns
`HTTP/2 204` and the group is gone (a re-read is `404`). Delete the **seeded**
"Connectivity PMs" / "Field Services" groups only if you intend to restore
them with the seed; use a disposable group or the smoke script's temporary
group for the guard check.

### 9.8 Owners by display name

The identity directory resolves a person's display name at read time:
**recorded name** (`identity_user.display_name`, trimmed and blank-safe) →
**email address** → **user identifier**. A user group is shown by its name.
`pm-noemail` has neither a recorded name nor a directory email, so its display
name is its identifier and **no email is fabricated**. `identity_user.display_name`
is nullable and has **no writer in this change** (RR-10; a future
account-lifecycle change adds the write path; tests write the column directly
to exercise the precedence).

- `identity-access`: `User` gains read-only `displayName` and `userGroups`
  (id + name); `GET /userGroup/{id}` and `GET /userGroup` show members with
  `displayName`; `GET /user?search=` includes display name and group names,
  matching the recorded name or the email (the user identifier never matches
  for a labeled user) and still disclosing **no** role assignments and **no**
  direct customer assignments.
- `project-management`: every owner-reporting response carries the label in
  its own field — `CustomerProject` `ownerDisplayName` (person display name or
  group name; null unassigned), `ownerGroupName` (group-owned only),
  `ownerUserId` null when group-owned; `ProjectTask` `ownerDisplayName`; the
  unassigned queue, group queue, oversight, my-follow-ups and overdue entries
  carry `ownerDisplayName` (a group entry's label is the group's name). A
  missing group row falls back to the identifier.
- **Resolution is batched per page** (≤ 1 `identity_user` display-name query
  and ≤ 1 `identity_user_group` group-name query in the same connection;
  zero queries for an empty page or a page with no owner of that kind); a
  directory failure in a read or command fails closed `503`.
- **The Portal shows owners by name everywhere** — project detail, unassigned
  and group queues, the oversight view, my follow-ups, overdue tasks and task
  lists render `ownerDisplayName` / `ownerGroupName`, never the identifier in
  place of a recorded label. The oversight view is **customer-scoped, not
  owner-scoped** (ADV-5): a group-owned project of a customer in a program
  manager's scope appears there with the group as its owner, while it is
  absent from every follow-ups view (those key on `owner_user_id`, RR-9).

```bash
# Owner label fields on a project collection page:
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {name, ownerUserId, ownerGroupId, ownerGroupName, ownerDisplayName}'

# Directory display name and group names (no roles or direct customer assignments):
curl -s "$ID_BASE/user?search=pm-2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {id, email, displayName, userGroups}'
```

**Expected:** the group-queue project reports `ownerUserId: null`,
`ownerGroupId: <group-uuid>`, `ownerGroupName: "Connectivity PMs"`,
`ownerDisplayName: "Connectivity PMs"`; `pm-2` reports `displayName:
"pm-2@example.internal"` and `userGroups` naming "Connectivity PMs" and "Field
Services". `pm-noemail` reports `displayName` equal to its identifier.

### 9.9 Refusal statuses, reasons and messages (error model)

Every refusal is a TMF `Error` (`code`, `reason`, `message`, `status`) that
echoes `X-Correlation-Id`; ownership is unchanged, no history row, no outbox
row and no event is written. The Portal renders `reason`, `message` and the
correlation id and never a bare status.

| Status | `reason` | Trigger | Message wording |
|---|---|---|---|
| `400` | `MissingIdempotencyKey` | Command without `Idempotency-Key` (delivered) | `Idempotency-Key header is required for this command` |
| `400` | `InvalidInput` | Malformed body/query, both/neither target, blank target, non-UUID `targetGroupId`/`groupId`, `search` empty or out of 1–100, `kind=group` with `projectTaskId`, unknown `fields=`, non-patchable field, PATCH leaving the rule target pair invalid | `Exactly one of targetOwner or targetGroupId is required`; `Exactly one of customerProjectId or projectTaskId is required`; `kind=group is only offered for a customer project`; `search must be between 1 and 100 characters`; `targetGroupId must be a UUID`; field-specific wording otherwise |
| `400` | `InvalidTarget` | Person target inactive / lacks `customerProjectManager` / does not cover the project's customer; unknown user group; task transfer target is a group or not an active user; a claimant outside coverage | `User '<id>' is not active`; `User '<id>' does not hold the project-manager role`; `User '<id>' does not cover customer '<customer>'`; `User group '<id>' does not exist`; `User group '<id>' is not a person; a task can only be assigned to a person`; `User '<id>' is not an active user` (task) |
| `401` | `MissingToken` / `InvalidToken` / `ExpiredToken` / `InvalidTokenType` / `InvalidAudience` | Missing or invalid JWT (delivered) | delivered wording |
| `403` | `Forbidden` | Cedar deny: non-member claiming a project in a group's queue (ISS-1; a group admin who is not a member too); a plain member's assign/transfer on a group-owned row (m-5834); group admin naming a non-member; an outsider or non-member reading a group queue; group admin acting outside their groups' queues or on a person-owned project; non-admin naming a group target; a program manager or group admin on a group-target rule; caller not allowed to transfer; caller not allowed to list eligible targets; `internalReadOnly` on any mutation or the group queue; M2M client on a user-only route | The `_denial_message` selection rule: a message that names a user group (its name or group-scoped wording identifying one) is emitted **only** when the caller's resolved `administeredGroups` contains the target group; every other caller gets the generic `Access denied by policy` (ADV-1). The non-member claim refusal names the condition in words **without** the group's identity: `Caller is not a member of the user group that owns project '<id>'` (ADV-7 wording note; record the wording checked at review-security; not a PASS condition). Group-admin non-member target: `User '<target>' is not a member of user group '<name>'`; outside their groups: `Project '<id>' is not in the queue of a user group '<caller>' administers`; person-owned: `Project '<id>' is owned by a person, not by a user group '<caller>' administers`; transfer: `<caller> may not transfer a project it does not own or oversee`; group queue named: `Caller is not a member or administrator of that user group`; collection: `Caller is not a member or administrator of any user group`; eligible-target list: `Caller may not assign or transfer project '<id>'` / `Caller may not assign or transfer task '<task-id>'`; group target naming to an administering caller: `Assigning a project to user group '<name>' requires the admin role` |
| `404` | `NotFound` | Unknown project, task or group id (delivered accepted existence oracle) | delivered wording |
| `409` | `ProjectClosed` | Closed project on any ownership command | `Project '<id>' is closed and cannot be modified` |
| `409` | `AlreadyClaimed` | Claim lost the OCC race (person owns it now or the owning group changed) | `Project '<id>' is already owned` |
| `409` | `StateConflict` | Assign/transfer lost the race (owner changed concurrently); delivered state-machine conflicts | `Project '<id>' ownership changed concurrently; re-submit`; delivered wording |
| `409` | `GroupOwnsProjects` (`identity-access`) | Delete of a group that owns a project | `User group '<name>' owns projects: <id> (<name>)[, ...][, and N more]` (≤ 10 listed, names truncated to 120 chars) |
| `503` | `PolicyServiceUnavailable` | Verified Permissions timeout/error (fail closed) | `The policy service is unavailable` |
| `503` | `ServiceUnavailable` | Identity directory unreachable (reads, eligible targets, commands); OCC retries exhausted; deletion guard's project-management read unreachable/denied/malformed/timed out; SSM parameter unreadable, malformed or missing env var | `The identity directory is unreachable`; `The identity directory is unreachable; the assignment target cannot be validated`; `The project-management service is unreachable; the user group was not deleted`; `The policy configuration is unavailable` (guard SSM failure); delivered wording |
| `500` | `InternalServerError` | Contained unexpected failure (delivered) | delivered wording |

**The generic 403 rule (ADV-1):** the handler closes over the group context it
already resolved (the caller's `administeredGroups` and the request's
`targetGroup`) and never emits a group name or group-scoped wording to a
caller who does not administer that group. A claim call resolves only
`member_group_ids`, so every claim denial takes the non-identifying wording
above. **ADV-7 note:** the threat model records a minor non-blocking wording
note for the non-member claim refusal (the spec requires a refused claim's
message to name the target and the condition in words); the delivered wording
names the condition without the group's identity, keeping ADV-1, and is
verified at review-security (not a PASS condition).

## 10. Hosted Portal live channel and hosted Studio event-hub forwarding

### 10.1 Hosted Portal connects to its live channel

`WebHostingStack` receives `portalLiveChannelUrl` — the AppSync Events
realtime endpoint `wss://<host>/event/realtime`
(`portalEvents.eventsRealtimeEndpoint`, a **public identifier** only) — wired
by the second of the two additive lines in `infra/bin/galaxy.ts`
(`portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,`). When present:

- the Portal's `/runtime-config.js` carries `VITE_APPSYNC_EVENTS_URL` with
  that address;
- the Portal's Content-Security-Policy `connect-src` adds **exactly** the one
  `wss://<host>` host (derived by splitting the URL; the prop shape is
  asserted at synth — ADV-4), beside the Portal origin, the sign-in host and
  the documents host;
- the Portal opens the live connection, the live indicator shows **Live** and
  the "Live updates are not configured — data refreshes at most every 30
  seconds." banner (`live-stale-banner`, reason `not-configured`) is absent.

**What updates live:** within the delivered bridge routing, the claimant's own
**My follow-ups** view and an open **project view of a viewer covering the
project's customer** update within seconds without a reload (a claim routes
`CustomerProjectAssignmentChangeEvent` to `/projects/{projectId}` and
`/users/{claimant}/followups`; a group assignment routes to the project
channel only and skips the `null` person owner). **A third-party viewer's open
queue** — a viewer who does not cover the project's customer — does not
receive the event and converges at the delivered fallback of **at most every
30 seconds** (`FALLBACK_POLL_MS`, `30000` ms). No queue fan-out is added (D12,
proposal scope).

**When no address is supplied:** `VITE_APPSYNC_EVENTS_URL` is omitted from
the runtime config, no `wss://` host is added to `connect-src`, the banner is
shown and the view keeps the ≤ 30 s fallback with no socket attempt. **No
publishing key, secret or token appears in either runtime config or the app
bundle**; the AppSync Events publish-side key stays in Secrets Manager and in
the bridge Lambda only (RR-7). A deployment with no address is a real,
delivered configuration.

```bash
PORTAL_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['PortalUrl'])")
# The Portal's runtime config carries the wss://…/event/realtime address and no key:
curl -s "$PORTAL_URL/runtime-config.js" | grep -o 'VITE_APPSYNC_EVENTS_URL[^,}]*'
```

**Expected (after the §3v release):** `VITE_APPSYNC_EVENTS_URL` with a
`wss://<api-id>.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime`
value; no `apiKey`, secret or token key appears. In the hosted Portal the
header shows `live-indicator` with `data-state="connected"` and no
`live-stale-banner`.

### 10.2 Hosted Studio serves the event hub on its own address

`WebHostingStack` receives `eventHubApiEndpoint` (required) — the event hub
HTTP API endpoint — wired by the first of the two `infra/bin/galaxy.ts` lines
(`eventHubApiEndpoint: eventHub.apiEndpoint,`). The **Studio** distribution
gains the `/tmf-api/event/*` behavior forwarding to the event hub with the
delivered uncached settings (`ALLOW_ALL`, `CACHING_DISABLED`,
`ALL_VIEWER_EXCEPT_HOST_HEADER`, `HTTPS_ONLY`), so `Authorization` and the
event hub's own authentication and `Error` responses are unchanged and no
response (dead-letter bodies included) is shared-cached. The **Portal**
distribution has **no** event-hub behavior. No CORS rule, WAF rule,
distribution, certificate or other AWS resource is added.

The Studio runtime config carries `VITE_EVENT_HUB_API_BASE_URL: '/'` — the
event hub base address is the Studio's own origin, so the browser requests
`/tmf-api/event/v4/deadLetter` and `/tmf-api/event/v4/deadLetter/{id}/redrive`
same-origin and makes no request to another origin. `apps/studio` is **not
changed** in this change; the key is the contract the dead-letter screen of
`wire-walking-skeleton-demo` reads.

```bash
STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
# Studio runtime config: event hub base address is its own origin:
curl -s "$STUDIO_URL/runtime-config.js" | grep -o 'VITE_EVENT_HUB_API_BASE_URL[^,}]*'
# Unsigned request through the Studio address -> the event hub's own 401 TMF Error:
curl -si "$STUDIO_URL/tmf-api/event/v4/deadLetter" | head -1
# Signed-in operator request through the Studio address -> the event hub's own 200:
curl -s "$STUDIO_URL/tmf-api/event/v4/deadLetter?limit=10" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq 'length'
```

**Expected (after the §3v release):** `VITE_EVENT_HUB_API_BASE_URL` with
value `/`; the unsigned request is `HTTP/2 401` with the event hub's own TMF
`Error` (not a CloudFront 403/404); the admin request returns a page (a JSON
array, `length` of entries) with `X-Total-Count`/`X-Result-Count`. A redrive
through the Studio address (`POST /tmf-api/event/v4/deadLetter/<message-id>/redrive`
with `Idempotency-Key`) is forwarded and a repeat with the same key returns the
original result (RR-6 records the Studio as a second front door to an already
internet-facing event hub; its own auth and Cedar decisions are unchanged).

## 11. Migrations and Cedar policies

### 11.1 New migrations

Additive only; one DDL statement per file; byte-identical copies live in
`infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/sql/`
and `infra/lambda/migrations/src/galaxy_migrations/sql/` (parity tested).

| Migration | Statement |
|---|---|
| `0160_project_customer_project_owner_group_id.sql` | `ALTER TABLE project_customer_project ADD COLUMN owner_group_id uuid;` |
| `0161_ck_project_customer_project_one_owner.sql` | `ADD CONSTRAINT ck_project_customer_project_one_owner CHECK (owner_user_id IS NULL OR owner_group_id IS NULL) NOT VALID` |
| `0162_validate_ck_project_customer_project_one_owner.sql` | `ALTER TABLE ASYNC project_customer_project VALIDATE CONSTRAINT ck_project_customer_project_one_owner` |
| `0163_idx_project_customer_project_group_queue.sql` | `CREATE INDEX ASYNC idx_project_customer_project_group_queue ON project_customer_project (owner_group_id, created_at) WHERE owner_group_id IS NOT NULL` |
| `0164_idx_project_customer_project_unassigned_v2.sql` | `CREATE INDEX ASYNC idx_project_customer_project_unassigned_v2 ON project_customer_project (created_at) WHERE owner_user_id IS NULL AND owner_group_id IS NULL` |
| `0165_drop_idx_project_customer_project_unassigned.sql` | `DROP INDEX idx_project_customer_project_unassigned;` |
| `0166_project_assignment_history_group_owner.sql` | adds `owner_group_id`, `previous_owner_group_id`, makes `owner_user_id` nullable |
| `0167_project_assignment_rule_target_group.sql` | adds `target_group_id uuid`, makes `target_user_id` nullable |
| `0168_ck_project_assignment_rule_one_target.sql` | `ADD CONSTRAINT ck_project_assignment_rule_one_target CHECK` exactly one of the two target columns `NOT VALID` |
| `0169_validate_ck_project_assignment_rule_one_target.sql` | `ALTER TABLE ASYNC project_assignment_rule VALIDATE CONSTRAINT ck_project_assignment_rule_one_target` |

`0022_identity_user_display_name.sql` adds the nullable
`identity_user.display_name text` column (identity-access, after `0021`).

- `ADD COLUMN` is nullable; `owner_group_id` is null for every existing row, so
  the two-column `CHECK` is satisfied by all existing rows and
  `VALIDATE CONSTRAINT` passes. No cross-component foreign key on
  `owner_group_id`/`target_group_id`; group existence is checked through
  `galaxy_common.directory`.
- **Recorded DSQL build-stage verifications and fallbacks:** the two-column
  `CHECK` forms (`0161`/`0162`, `0168`/`0169`) and the `DROP INDEX` (`0165`)
  are verified against DSQL at deploy; if a two-column `CHECK` is refused, the
  recorded fallback is enforcement inside the single conditional `UPDATE` plus
  a validation read in the same transaction (column pair kept); if the
  `DROP INDEX` is refused, the delivered index stays and is harmless (the new
  `_v2` index is the efficient one). The deploy report records which form
  applied on the dev cluster (task 13.2).
- `project_task` is unchanged: `owner` is already nullable, so a task on a
  group-owned project has no owner with no code change.
- The ledger is idempotent: the content-triggered migration custom resources
  re-run on deploy and record `0160`–`0169` / `0022`; a re-run applies `0`.

### 11.2 Cedar policies and schema

**Identity stack (reference schema only; validation stays `OFF`):** adds the
resource types `GroupQueue`, `GroupTarget`, `AssignmentTarget`; adds the
action `readAssignmentTarget` (`User` × `AssignmentTarget`); adds `GroupQueue`
to `readProjectData.appliesTo.resourceTypes` and `GroupQueue`/`GroupTarget` to
`manageProjectAssignment.appliesTo.resourceTypes`. No policy count change in
the identity stack.

**Project-management stack:** five additive policies in the existing policy
store — **count 15 → 20**:

| Policy | Grants |
|---|---|
| `ProjectManagementGroupQueueAssign` | group admin → queued project to a member: `resource is GroupQueue`, `administeredGroups.contains(targetGroup)` **and** `targetUserGroups.contains(targetGroup)` |
| `ProjectManagementGroupQueueClaim` | member claims from the owning group's queue: `resource is GroupQueue`, `memberGroups.contains(targetGroup)` **and `!(context has targetUserGroups)`** (m-5834 separation: a group-owned assign/transfer always supplies `targetUserGroups`, so a plain member cannot match the claim permit) |
| `ProjectManagementGroupQueueReadGroup` | member or admin of the named group reads its queue (`readProjectData`, `GroupQueue`, `targetGroup`) |
| `ProjectManagementGroupQueueReadCollection` | caller with at least one membership or administration reads the unnamed collection, using `!context.administeredGroups.isEmpty()` / `!context.memberGroups.isEmpty()` |
| `ProjectManagementReadAssignmentTarget` | a group admin of the owning group lists that group's `AssignmentTarget` entries (`readAssignmentTarget`) |

- `GroupTarget` appears in **no** permit: only the unchanged
  `adminFullAccess` blanket permits `manageProjectAssignment` on it, so a
  program manager or group admin naming a group target is implicit deny
  `403`; `internalReadOnly` remains absent from every mutation permit and from
  the `GroupQueue` read permits; every new permit is `principal is User`, so
  an M2M client token is denied on the new user-only routes.
- **Two delivered statements gain `has`-guards in place (no behaviour change
  for calls that supply the key):** `ProjectManagementManageAssignmentRecord`
  gains `&& context has targetOwner` (so a group-owned project — where the
  handler omits `targetOwner` — is implicit deny, not a Cedar evaluation
  error); `ProjectManagementAssignmentRuleScope` gains `&& context has
  targetUserId` (so a group-target rule matches no program-manager permit →
  PGM `403`, admin on the blanket).
- **`.isEmpty()` verification:** the collection read permit uses Cedar's
  `!set.isEmpty()` guarded by `context has …`. The delivered `add-user-groups`
  deploy report records `.isEmpty()` **accepted** on the deployed Verified
  Permissions engine (the recorded fallback not needed). This change's
  deploy-stage real-VP checks must confirm it again and record the result; if
  the deployed engine rejects `.isEmpty()`, the recorded semantically
  identical fallback is the policy-text-only
  `context.administeredGroups.containsAny(context.administeredGroups)` /
  `context.memberGroups.containsAny(context.memberGroups)` — route it to
  `backend-developer` (never work around it; a predicate failure denies, fail
  closed, never allows). Decisions: ADR-0055, design › Security and IAM.
- **Least privilege:** the project-management Lambda adds no IAM statement for
  the new routes; the identity-access Lambda adds exactly one statement —
  `ssm:GetParameter` on the exact ARN
  `arn:aws:ssm:<region>:<account>:parameter/galaxy/<env>/project-management/api-endpoint`
  (no wildcard, no `GetParameters`, no `DescribeParameters`) — and one
  environment variable `GALAXY_PM_API_ENDPOINT_PARAMETER` naming that
  parameter. No new secret, queue, function, table or hourly-charged resource;
  idle cost stays ≈ $0.

## 12. Accepted residuals RR-1–RR-11

Recorded by the threat model
([`factory/threat-model.md`](../../openspec/changes/assign-projects-through-user-groups/factory/threat-model.md)
§7) and accepted for the showcase; none is a blocking finding.

| ID | Residual | Mitigation / operator note |
|---|---|---|
| **RR-1** | Sub-second write skew between a concurrent assignment and a group deletion: the guard read is not in the same transaction as the delete, and the assignment's in-transaction group-existence check does not lock the group row; a project can briefly carry `owner_group_id` of a group that no longer exists (or a deleted group briefly owned a project) | Both components own different tables, so a cross-table lock is unavailable. Guard re-checks immediately before its delete transaction; assignment re-checks group existence inside its transaction; a missing group row falls back to the identifier for the label; recovery is the platform admin reassigning the project; the guarded read + warning log + `group_deletion_blocked` metric give detection |
| **RR-2** | Cedar `!isEmpty()` verification: the new collection read permit (and delivered user-group permits) use `!set.isEmpty()`; if the deployed engine rejected it the permit would deny (fail closed, never allow) | Confirmed at deploy against the real Verified Permissions engine (the delivered `add-user-groups` report records accepted); the recorded fallback is the semantically identical `containsAny(context.administeredGroups)` / `containsAny(context.memberGroups)` — policy text only |
| **RR-3** | Forwarded-token read for the group-deletion guard: `identity-access` sends the caller's admin bearer token to project-management; a project-management outage turns group delete into `503`; the SSM parameter value is the target host | ADR-0035 forwarded-token pattern for a human-initiated read; no new M2M identity or privilege gain (the caller is a platform admin who may already read the collection, and project-management re-decides the read with the caller's own token); ADV-3 base-URL validation before any token is sent; fixed host from SSM (sole writer: project-management stack), exact-ARN grant, UUID-only input, no redirects, timeouts, 256 KiB cap, closed parsing, token never logged; any error is `503` with nothing deleted; validated value cached per execution environment; malformed value never cached or logged |
| **RR-4** | Display-name exposure: a directory display name (recorded name → email → identifier) becomes visible to every caller who may read a project/task/queue/oversight/follow-up/overdue entry (a PM covering a customer now sees the owner's email where they saw only the Cognito sub before); `GET /user?search=` discloses group names to admins and group admins; the eligible-target list discloses active project managers covering a customer, their display names and group names (for an unassigned project readable by any PM/PGM because the delivered `UnassignedQueue` permit is role-only); the task-transfer list offers any active user's display name and group names; the idempotency record stores the same principal's own response for 24 h | Spec-required and accepted in ADR-0055; bounded to surfaces the caller is already authorized for; no role assignments and no direct customer assignments; `kind=group` admin-only; search never matches the identifier for a labeled user; logs/metrics/events carry no names or emails; `identity_user.display_name` has no writer in this change (seeded users show by email; `pm-noemail` by identifier) |
| **RR-5** | Group-queue read non-disclosure boundary: the queue is summary-only and grants no project access, but it does disclose the project id, name, description, customer reference and state of a group-owned project to that group's members/admins even when the reader does not cover the project's customer (a member reads the queue, then the direct project read is `403`) | One owner at a time means a group-owned project sits in that group's queue and nowhere else; members cannot work it without the summary; the queue grants no project access; entry shape is summary-only; row filter is the caller's member ∪ administered groups (admin all); unnamed collection requires at least one membership/administration; named `groupId` requires membership/administration (outsider `403`, no existence oracle); `internalReadOnly` and M2M denied; a group's name is not disclosed to a non-administrator (ADV-1) |
| **RR-6** | Hosted Studio `/tmf-api/event/*` forwarding makes the Studio's public address a second front door to the event hub interface (hub registration, publish, dead-letter list/retrieve/redrive); the event hub was already internet-facing, so this adds a path and an origin, not new authority | Scope addition (roadmap row 33, 2027-01-01); ADR-0048 same-origin routing, no CORS; the event hub's own authentication and `Error` responses are unchanged (`publishEvent` Client-only; dead-letter actions operator/admin); the web ACL on the Studio distribution covers the new behavior; `CACHING_DISABLED` with `ALL_VIEWER_EXCEPT_HOST_HEADER` means no response is shared-cached; the Studio runtime config carries no secret; residual: extra attack surface and a second rate-limit edge (Studio WAF + event hub stage throttle) |
| **RR-7** | Hosted Portal live-channel address as a public identifier: `/runtime-config.js` is a public, unauthenticated CDN file that carries `wss://<host>/event/realtime` and the Portal CSP `connect-src` permits that host | The address is a public identifier; the publishing key stays in Secrets Manager and never enters the runtime config or bundle; only `wss://<host>` is added to `connect-src` (host-limited, no `https://` source); the connection is authenticated per connect/subscribe by the delivered authorizer (`sub` match, coverage, `ttlOverride: 0`, fail closed); the key is omitted when the prop is absent (banner + ≤ 30 s fallback); the stack tests assert the `connect-src` entries and the absence of a key; ADV-4 synth-time shape assertion on the prop |
| **RR-8** | Delivered residuals unchanged: admin role authority rides the access-token claim (up to ~60 min after removal); audit trail append-only by convention; runtime Lambdas hold `dsql:DbConnectAdmin`; AppSync subscriptions keep receiving until the next connect/subscribe decision; an idempotency replay returns the stored response without a fresh Cedar decision (24 h); WAF sampled requests can show the URI (now including the `assignmentTarget` display-name search term, short retention) | Delivered identity, audit, datastore, AppSync and logging postures; not introduced or worsened except the query-string residual (mirrors the delivered user-search residual) |
| **RR-9** | The delivered oversight view is customer-scoped, not owner-scoped: a group-owned project of a customer in a program manager's scope appears in `listCustomerProject` (the oversight view) with the group as its owner; only the follow-ups views (keyed on `owner_user_id`) exclude a group-owned project | ADV-5 applied in design: `OversightView.tsx` renders `ownerDisplayName`; no owner filter is added to the read; not a security boundary (the program manager can read the project by customer scope regardless of owner). The stale proposal assumption is superseded for archive reconciliation |
| **RR-10** | `identity_user.display_name` has no writer in this change | Account lifecycle is out of scope (ADR-0055 decision 6); the resolution is total (email, then identifier); seeded users and all scenarios pass; tests write the column directly; a future account-lifecycle change adds the write path; no exposure beyond RR-4 |
| **RR-11** | A claim resolves the caller's memberships (`member_group_ids`) on every claim, even on an unassigned or person-owned row whose Cedar decision does not opt in, because the conditional `UPDATE` binds `owner_group_id = ANY(%s)` for defence in depth | Cost/availability note only, within the NFR's command round-trip budget; a directory failure fails closed `503` before Cedar, so no claim proceeds on a failed read; not a security boundary |

## 13. Configuration

No new secret. Configuration added or used by this change:

| Setting | Where | Notes |
|---|---|---|
| `GALAXY_PM_API_ENDPOINT_PARAMETER` | identity-access router Lambda | **New.** Value `/galaxy/<env>/project-management/api-endpoint` — the SSM parameter **name** the group-deletion guard reads at invocation (cached per execution environment after validation). Read with an exact-ARN `ssm:GetParameter` grant |
| `/galaxy/<env>/project-management/api-endpoint` | SSM parameter (written only by the project-management stack) | Delivered parameter; the guard validates the resolved value against the `https://<10-char api id>.execute-api.us-east-2.amazonaws.com` pattern (ADV-3) before sending any token |
| `VITE_EVENT_HUB_API_BASE_URL` | Studio runtime config (`infra/lib/web-hosting-stack.ts` sets `/`) | **New.** The event hub base address is the Studio's own origin; read by the dead-letter screen of `wire-walking-skeleton-demo` (no `apps/studio` change in this change) |
| `VITE_APPSYNC_EVENTS_URL` | Portal runtime config (only when `portalLiveChannelUrl` is passed) | **New.** `wss://<host>/event/realtime` public identifier; omitted → banner + ≤ 30 s fallback. No publishing key or secret in the config |
| `portalLiveChannelUrl`, `eventHubApiEndpoint` | `WebHostingStack` props (`infra/bin/galaxy.ts` two additive lines) | Wired by task 10.1 (coordinator turn): `eventHubApiEndpoint: eventHub.apiEndpoint,` and `portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,` |
| `GALAXY_POLICY_FORCE_FAIL` | test-only toggle | Never set by any stack and absent in dev (stack tests and the smoke assert its absence). Forces the fail-closed 503 path only for tests |
| `VITE_*_API_BASE_URL`, `GALAXY_DSQL_HOST`, `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_*`, `IDEMPOTENCY_TABLE_NAME`, `GALAXY_OCC_*` | existing | Unchanged. The project-management Lambda adds no IAM statement for the new routes; no new queue, secret, table, function or hourly-charged resource |

The Portal's CSP `connect-src` is the Portal origin, the sign-in host, the
documents host and (only when configured) exactly one `wss://<host>`; the
Studio's CSP is unchanged (`'self'` plus the sign-in host). No CORS rule is
added: the event hub is reachable only through the Studio's own origin
(ADR-0048).

## 14. Operator commands: offline evidence and deploy-stage gate

Local checks (from the repo root; measured 2027-01-01 at this docs stage):

```bash
# Migration bundle parity (byte-identical copies; 0160–0169 and 0022 pinned):
uv run --directory infra/lambda/project-management-migrations pytest tests -q
uv run --directory infra/lambda/migrations pytest tests -q
# Component suites (py-common directory/policy helpers; identity-access directory,
# group reads, deletion guard; project-management ownership, rules, reads, handlers):
uv run pytest packages/py-common/tests -q
uv run pytest services/identity-access/tests -q
uv run pytest services/project-management/tests -q
# Contract lint (both OpenAPI files) and AsyncAPI validation:
npx --yes @redocly/cli lint contracts/openapi/project-management.yaml contracts/openapi/identity-access.yaml
npx --yes @asyncapi/cli validate contracts/asyncapi/project-management.yaml
# Change validation:
npx openspec validate assign-projects-through-user-groups --strict
# Generated clients:
npm run test -w packages/api-clients
# Changed infra stacks (Cedar counts, SSM grant/env, hosting props/behavior):
npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts test/identity-access-stack.test.ts test/identity-stack.test.ts test/project-management-stack.test.ts test/portal-events-stack.test.ts test/pm-assignment-config.test.ts
# Offline self-checks (in-process fake API, no network, no AWS):
.venv/bin/python scripts/seed_pm_assignment_and_checklists.py --self-check
.venv/bin/python scripts/smoke_assign_through_groups.py --self-check
```

**Expected (measured 2027-01-01 at this docs stage):** PM migration bundle 17
passed; identity migration bundle 13 passed; `py-common` 738 passed (1
warning); `identity-access` 433 passed; `project-management` 1418 passed (322
warnings); Redocly valid (0 errors; 2 pre-existing `projectAcceptance`
warnings); AsyncAPI valid (0 errors, 0 warnings, 1 information); OpenSpec
`assign-projects-through-user-groups` valid; `api-clients` 22 pass / 0 fail;
infra 6 suites 237 passed; seed self-check 45 `PASS` / 0 `FAIL` ending `seed
self-check PASS` (exit 0); smoke self-check 23 `PASS` / 0 `FAIL` ending
`smoke self-check PASS` (exit 0).

**Deploy-stage operator gate (not yet run — pending the §3v release and the
task 10.1 `infra/bin/galaxy.ts` turn; run one live suite at a time, never
during a release, dev Lambda concurrency 10, never run
`tests/integration/test_project_management_dev.py`, no smoke leg submits an
order):**

```bash
# Preflight (synth is not deployment; requires task 10.1's two galaxy.ts lines):
npm --prefix infra run synth
# The one pre-approved dev release, run once by devops-engineer after the
# evidence check and code and security reviews PASS (see deploy-dev.md §3v):
node scripts/release.mjs apply --target=dev
# Post-release, from the repo root:
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py --self-check
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_assign_through_groups.py
```

**Expected (recorded in the change's `factory/deploy-report.md`):** synth
clean (cdk-nag zero new findings); release exit 0 (or exit 1/3 routed/BLOCKED
per section 3v); the seed prints `seed complete: creates=<N> …` with the two
groups, memberships, four group-scenario projects, overdue task and
display-name fixtures present (the second run `creates=0`); the smoke prints
every leg `PASS` ending `smoke checks PASS`, exit 0 — admin group assignment
`200` with `ownerGroupName` and the project in `GET /groupQueue`; group queue
reads and the non-member `403`; group-admin assignment `200` and the member's
`GET /myFollowUps`; the refusal bodies (non-member claim `403` with the
generic/ADV-7 message naming no group; non-covering member `400` naming the
customer; group admin naming a non-member `403`; non-admin naming a group
`403`) each echoing `X-Correlation-Id`; the escaped `search` (`%` and `_`
literal, identifier never matched for a labeled user); the admin-only group
list; the deletion guard `409 GroupOwnsProjects` and after reassignment `204`
then `404`; the hosted Portal runtime config carrying `VITE_APPSYNC_EVENTS_URL`
as `wss://<host>/event/realtime` with no publishing key and the live-updates
banner gone; no `GALAXY_POLICY_FORCE_FAIL` set. The script creates one
temporary group and always deletes it in a `finally` block (reassigning its
project first when a leg failed earlier), so no smoke group stays behind; the
smoke project has no delete API and remains assigned to `pm-2`.

The deploy stage also records the real Verified Permissions matrix for the
five new project-management policies, whether `.isEmpty()` is accepted (or the
`containsAny` fallback must be routed to `backend-developer`), and the dev
cluster results for the two-column `CHECK` constraints and the `DROP INDEX`
(RR-2, §11.1). The smoke script never deploys, destroys or submits an order.

## 15. Accepted limitations

- **One owner at a time; no hand-over workflow.** There is no retention,
  supersede or transfer-between-owners workflow beyond reassignment; a group
  target is not filtered by customer coverage, so a project can wait in a
  group whose members cannot claim it — the refusal names the missing coverage
  and a platform admin reassigns.
- **No task assignment to a user group.** Tasks are always owned by a person;
  a task on a group-owned project has no owner until the project is owned by a
  person and the task is reassigned. A group admin has no task authority.
- **No new event type, channel, queue, listener, DLQ, secret, agent, MCP tool,
  simulator or connector.** Assignment changes publish the delivered
  `CustomerProjectAssignmentChangeEvent` with additive group fields; no
  assignment fan-out to queue views is added (a third-party queue row rides
  the ≤ 30 s fallback).
- **No `apps/studio` screen change** — only the hosted Studio forwarding and
  its runtime config key; the dead-letter screen is built in
  `wire-walking-skeleton-demo`. The read-only `orderId` filter on `listMilestone`
  is not needed and is left out (D12).
- **`identity_user.display_name` has no writer** in this change (RR-10); the
  resolution (recorded name → email → identifier) is total and seeded users
  display by email, `pm-noemail` by identifier.
- **Cedar policy store validation is `OFF`**; the stack tests pin counts and
  statements and the deploy stage records the real-VP checks against the
  deployed store.

