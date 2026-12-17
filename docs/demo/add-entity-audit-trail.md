# Demo: add-entity-audit-trail — one question, four levels

**The auditor's question:** *"Who changed the completion date on item 2 of
order PO-1001, and when?"* The presenter opens the order's audit history and
gets a full answer — creation by the CPQ system, the revision that changed the
item date (old and new values, timestamp, correlation id), the PONR-blocked
amendment that was rejected, the cancellation request — each row naming actor,
action and time. Drilling to the **site** level shows the address change the PM
made; the **task** level shows who assigned and closed the site-survey task;
the **orchestration** trail shows the operator who retried the failed plan
item, the amendment diff per plan generation, and the jeopardy raise/clear.
One question, four levels, **one consistent entry shape** — the trail is
append-only (no write operation exists anywhere), PII-redacted, secret-guarded,
and written in the same transaction as the state change it describes.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Status note (docs stage):** this script is written against the design's
> intended behavior and is exercised at the **deploy stage** (task 10.2's
> smoke produces the seed data). One infra piece is **pending**: the
> `viewProductOrderData` Cedar action + permit (group 7, held behind the
> migration-CR fix). Until the permit lands, the product-ordering audit read
> **fails closed** — every caller gets 403, including the admin. The
> orchestration and project-management reads use the delivered gates
> (`viewOrchestrationData` / `readProjectData` + ICA-09) and work today.

## Setup (before the demo)

- Stacks deployed (`docs/runbooks/deploy-dev.md`): the product-ordering,
  project-management and orchestration stacks carry the new migrations
  (`audit_record` 0024/0025, `project_audit_record` 0090/0091,
  `orchestration_audit_record` 0021–0023 + the `input_values` column 0024) —
  applied idempotently by the existing migration custom resources; **no new
  resource is created anywhere** (rows in existing DBs, routes on existing
  APIs, one env var).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Three access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user. Rides the `adminFullAccess`
    blanket permit, which covers the new `viewProductOrderData` action once
    the pending infra lands, plus `viewOrchestrationData` and `readProjectData`.
  - `OPS_TOKEN` — an order-operations caller for the orchestration legs (the
    `galaxy-admin` user also works — `adminFullAccess` covers
    `viewOrchestrationData`; reuse `ADMIN_TOKEN` if no separate operator user
    is provisioned).
  - `PM_TOKEN` — the `galaxy-pm` user (customer-project-manager role) for the
    403 legs: no `viewProductOrderData`, no `viewOrchestrationData`, and
    assigned to only **one** of the two demo customers.
- **Seed data** (the design › Test design hooks list; the deploy smoke, task
  10.2, produces it):
  - product orders in `acknowledged` / `inProgress` / `cancelled` states with
    items — the hero order **PO-1001** with items `po-1001-item-1..3`, item 2
    carrying a `requestedCompletionDate` `productCharacteristic`;
  - a catalog-rejected submission payload (unpublished version) for the
    `reject` path;
  - a revision payload changing item 2's date (staged as a
    `requestedCompletionDate` `productCharacteristic` — the m-2088 ruling) +
    adding an item;
  - projects with sites / tasks / RAID across **two customers** (one assigned
    to `galaxy-pm`, one not);
  - plans with items in `pending` / `running` / `waiting` / `completed` /
    `fallout` / `skipped` / `compensated` states, an open fallout task,
    jeopardy flags, and two plan generations with a stored revision.

Shell shorthand:

```bash
PO_URL=<ProductOrdering ApiEndpoint output>
PM_URL=<ProjectManagement ApiEndpoint output>
ORCH_URL=<Orchestration ApiEndpoint output>
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
ORCH_BASE="$ORCH_URL/tmf-api/processFlowManagement/v4"
```

## Steps and expected results

### 1. Level 1 — the order and its item history (1:30)

The auditor's question, answered from the order's own trail:

```bash
# Everything that ever happened to the hero order (newest first):
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PO_BASE/auditRecord?entityId=po-1001" | jq '.[0] | {action, actorId, actorType, recordedAt}'

# The item date change — the per-item update entry (m-2088 diff):
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PO_BASE/auditRecord?entityId=po-1001-item-2&action=update" \
  | jq '.[0] | {actorId, actorType, oldValues, newValues, context}'
```

**Expected:** the order's history reads as a story — `create` (actor
`cpq-sim`, type `system`, for the async submission; the sync submission names
the submitting principal, type `human`), `revise` (the CPM who submitted the
revision; `context.changes` lists only the changed/added items), and the
cancellation `stateChange` chain (`assessingCancellation → pendingCancellation
→ cancelled`, one entry per accepted transition, the final one carrying the
cancellation reason in `context`). The item entry carries
`oldValues.requestedCompletionDate` / `newValues.requestedCompletionDate` —
the diff is computed per characteristic **by name** (typed `action` /
`quantity` / `product_specification_id` plus each `productCharacteristic`);
an unchanged revision item produces **no** entry (no fabricated changes), and
added items ride the generic per-item `create`. The entry is keyed on the
`item_key` with the **original** order's uuid and `context.revisionOrderId`
pointing at the revision order.

Two more product-ordering rows worth showing:

```bash
# The reject-only order — never stored, but its trail is reachable:
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PO_BASE/auditRecord?entityId=<rejected externalId>&action=reject" \
  | jq '.[0] | {actorId, context}'

# A replayed rejection does NOT duplicate the entry (RC-AUD-1 fold):
# re-submit the same rejected payload under the same Idempotency-Key, then
# re-run the query above — X-Total-Count is still 1.
```

**Expected:** the `reject` entry names the validating actor and
`context.reasonCode`; the rejected order is found **by its `externalId`**
(the existence check resolves an order row, an item row, or ≥ 1 audit row —
the reject-only case). The replay folds into the first entry: the once-only
guarantee on the reject path is a conditional INSERT on
`(entity_id, action='reject', reasonCode)` — a genuinely different rejection
(different reason) is still recorded.

### 2. Redaction — PII never lands in the trail (0:30)

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PO_BASE/auditRecord?entityId=<order carrying a contactEmail/phone field>" \
  | jq '[.[].newValues | to_entries[] | select(.value == "[redacted]")]'
```

**Expected:** contact/identity field values render as `[redacted]` on **both**
the old and new sides — the v1 pattern list matches field **names** by
case-insensitive **substring** at any depth (`contactEmail` matches `email`,
`phoneExtension` matches `phone`), so the real value appears nowhere in the
entry. **Addresses are deliberately not redacted** — the next step needs them.
Talking point: the classifier is an injectable protocol; when the
party-enrichment change (#9) delivers field classifications, the list becomes
data-driven with no spec change. And a secret-shaped value in an audited field
would not be redacted — it would **abort the whole state-change
transaction** (`SecretLeakError`): no silent audit gap, nothing at rest.

### 3. Levels 2 + 3 — the site address change and the task story (1:00)

```bash
# Site level — the address change, values visible:
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PM_BASE/auditRecord?entityId=<site uuid>&entityType=projectSite" \
  | jq '.[0] | {action, actorId, actorType, oldValues, newValues, context}'

# Task level — who assigned it and who closed it:
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PM_BASE/auditRecord?entityId=<task uuid>&entityType=projectTask" \
  | jq '[.[] | {action, actorId, actorType, recordedAt}]'
```

**Expected:** the site entry shows the address old/new values (not redacted)
and, for a milestone due-date change, `context {milestoneId, orderId, field:
"dueDate", oldValue, newValue}` — one entry per site the milestone's order is
delivered to (a single-site showcase order → exactly one). The task history
reads `create` → `update` (owner assignment: old value empty, new = assignee
id) → `stateChange` (status transitions, completion, closure — each with the
previous state). Actor on the event-driven projection path is the component
(`system`); on the command path it is the verified caller (`human`) — never
anonymous, never a caller-writable header.

### 4. Level 4 — the plan trail: retry, jeopardy, amendment, PONR (1:30)

```bash
# The operator retry on the failed plan item:
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$ORCH_BASE/auditRecord?entityId=<job uuid>&action=retry" \
  | jq '.[0] | {actorId, actorType, oldValues, newValues, context}'

# Everything for one order (the orderId filter — orchestration only):
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$ORCH_BASE/auditRecord?orderId=po-1001&limit=100" \
  | jq '[.[] | .action] | group_by(.) | map({(.[0]): length}) | add'

# The amendment classifications for the second plan generation:
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$ORCH_BASE/auditRecord?entityId=<plan uuid>&action=revisionAmended" \
  | jq '.[0] | {actorId, oldValues, newValues, context}'
```

**Expected:** the `retry` entry names the **verified operator** (`human`),
with `context {failureReason, falloutTaskId, comment}` and the actual old/new
item states (`fallout → running`). The order-scoped history mixes system
`stateChange` transitions (coordinator, item execution), `jeopardyRaised` /
`jeopardyCleared` entries (system actor, timer context — **no human named**;
the wait-timeout raise-jeopardy step writes its entry inside the step's
existing transaction), and the five `revision*` classifications — one per plan
item: `revisionUntouched` (empty old/new — visibly untouched, no fabricated
changes), `revisionAdded`, `revisionAmended` (per-field old/new from the
stored `input_values`), `revisionCancelled`, and `revisionRejected` (the
post-PONR change, carrying the stable reason code the 409 report carries).
The HTTP amendment path names the verified caller; the event-driven
`OrderRevisionReceived` path records the component as `system` with
`context.amendmentTrigger: "event"` — the human submitter is named on the
originating product-ordering `revise` entry, and the correlation id links the
two trails.

### 5. The refusals — append-only and scoped (0:45)

```bash
# No token → TMF 401:
curl -si "$PO_BASE/auditRecord" | head -1

# A caller without viewProductOrderData → 403, ZERO entries disclosed:
curl -si -H "Authorization: Bearer $PM_TOKEN" "$PO_BASE/auditRecord" | head -1

# Another customer's history → 403 (PM scoping); an unknown entity → 404:
curl -si -H "Authorization: Bearer $PM_TOKEN" \
  "$PM_BASE/auditRecord?entityId=<unassigned customer's site>" | head -1

# Any write method → TMF-shaped 405, entry set unchanged:
curl -si -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{}' "$PO_BASE/auditRecord" | head -1
```

**Expected:** `401` `Unauthorized` (TMF `Error` body) with no token. `403`
`Forbidden` for the PM on product-ordering — and **no entry content in any
deny body** (the existence check runs *after* authorization, so a denied
caller learns nothing, not even whether the entity exists; on project-
management a policy-denied caller probing an unknown `entityId` gets 403, not
404 — no existence oracle). The unassigned-customer site read is 403 with no
entries; an unknown entity for an assigned caller is 404. `POST /auditRecord`
is refused **router-side with a TMF-shaped 405** (`MethodNotAllowed`) — the
contracts declare GET only, so "no write operation exists anywhere" stays
literally true; there is no admin override and no UPDATE/DELETE code path.

## Talking points

- **TMF standards:** the history collections follow TMF630 conventions —
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`
  selection, the TMF `Error` schema on every failure, newest-first
  (`recorded_at`). Entries reference TMF622/TMF701/TMF646 resources by their
  business handles.
- **Transactional, not bolted on:** every entry is written in the **same DSQL
  transaction** as the state change (outbox-consistent) — a failing audit
  INSERT fails the state change closed; there is no partial trail. Dedup
  reuses the delivered layers (idempotency store, event-dedupe claim, OCC
  guard) plus one conditional INSERT for the reject path.
- **Four levels, one shape:** order/item (product-ordering), site/task/RAID
  (project-management), plan/plan-item (orchestration) — the same
  `AuditRecord` schema, the same actor model (human / system / agent, never
  anonymous), the same redaction and secret guard, from one shared library
  (`galaxy_common.audit`).
- **Agents:** the contracts already expose `listAuditRecord`, so the
  project-status and orchestration/fallout agents inherit a read-only
  `get_audit_history` MCP tool through AgentCore Gateway when they land
  (roadmap #10 / #13) — same authorization as the UI, entries rendered as
  untrusted data.
- **Catalog-driven, no new infrastructure:** no new service, queue, endpoint
  or secret — rows in existing databases, routes on existing APIs, one env
  var (`GALAXY_ASYNC_INTAKE_SYSTEM_ID`, the async consumer's actor identity).