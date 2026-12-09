# Demo: add-party-account — the customer reference layer

**Change 2 of the full-platform roadmap** (`docs/roadmap/full-platform.md`).
The party simulator — the customer **source of truth** — holds an enterprise
customer, a site-contact party role and billing account `ba-77`. Galaxy's
`party-account` component syncs them into a read-only TMF629/632/666
registry, resolves an order's party context (with an explicit unresolvable
list), announces party-role changes as TMF632 events through the transactional
outbox, scopes every read to a PM's assigned customers, and survives a
source-of-truth outage without corrupting a single reference.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3j):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-PartySimulator`, `Galaxy-dev-PartyAccount`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint` (PartySimulator,
  PartyAccount), `EventHubApiUrl` (EventHub) and `CommandsQueueUrl`
  (PartyAccount).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the listener-queue polling and the async-channel leg.
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (sign in as `galaxy-admin` at the
    hosted UI and copy the access token);
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a** by the
    delivered identity-access machinery. Confirm the assignment is still
    PM→customer-a (the Act-3 identity demo flips it; restore it per
    `docs/runbooks/deploy-dev.md` §5 "Demo state after Act 3" if needed).
- The simulator is **seeded at deploy time** (idempotent get-or-create):
  customers `customer-a` "Acme Enterprises" and `customer-b` "Globex
  Corporation", party role `ext-party-3` "Site Contact — Acme HQ"
  (customer-a), billing account `ba-77` (customer-a). The external ids are
  aligned with the identity-access demo customer keys, so the delivered
  PM→customer-A assignment scopes this component's data with no change.
- **Register a hub listener** for the component's events (TMF688 `POST /hub`;
  register with `component=` — the `eventType=` query can silently miss events
  on the free plan, board m-0082; the hub provisions queue
  `galaxy-eventhub-party-demo` + DLQ + bus rule):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:party-demo",
         "query": "component=party-account"}'
  ```

  **Expected:** `201` with the subscription resource.

Shell shorthand for the steps below:

```bash
PA_URL=<PartyAccount ApiEndpoint output>
SIM_URL=<PartySimulator ApiEndpoint output>
EXT="$PA_URL/galaxy/party-account/v1"
CUST="$PA_URL/tmf-api/customerManagement/v5/customer"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-party-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
COMMANDS_QUEUE_URL=<CommandsQueueUrl output>
```

## Steps and expected results

### 1. No token → 401 (0:15)

```bash
curl -si "$CUST" | head -1          # no token
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body — there are no
anonymous endpoints; authentication is required-by-default on every route.

### 2. Sync + resolve — the registry appears, `ba-77` resolves (1:15)

Trigger the projection sync (admin only; runs **synchronously** and returns
the sync-run record):

```bash
curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync-$(uuidgen)" \
  -d '{"scope": "all"}' | python3 -m json.tool
```

**Expected:** `200` with the sync-run record: `trigger: "onDemand"`,
`status: "completed"`, and counts for the three entity kinds — on a fresh
environment `customersUpserted: 2`, `partyRolesUpserted: 1`,
`accountsUpserted: 1` (higher on a re-run without a simulator reset — the
upserts are idempotent, so the references stay correct either way). The
scheduled sweep (default every 5 minutes) runs the same routine — this is the
same code path.

Now the references:

```bash
curl -s "$CUST" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -m json.tool | head -16
curl -s "$EXT/reference/account/ba-77" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool
```

**Expected:** the customer collection lists both seeded customers; the
reference resolves billing account **`ba-77`** — `@type: "Account"`,
`externalId[].owner: "party-simulator"` (the **system of record**),
`customerExternalId: "customer-a"`, and a `lastSyncedAt` timestamp (staleness
is detectable on every reference). An unknown id is a TMF `404` **naming the
id** — no reference is ever invented:

```bash
curl -s "$EXT/reference/account/ba-999" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool
```

**Expected:** `404` `NotFound`, message names `ba-999`.

An order's party context resolves with **explicit reporting** — one resolvable
billing account, one unknown party:

```bash
curl -s -X POST "$EXT/resolvePartyContext" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-resolve-$(uuidgen)" \
  -d '{
        "relatedParty": [
          {"role": "siteContact", "externalId": "ext-party-3",
           "name": "Site Contact — Acme HQ"},
          {"role": "siteContact", "externalId": "ext-party-missing"}
        ],
        "billingAccount": {"externalId": "ba-77",
                           "name": "Acme Enterprises — Billing"}
      }' | python3 -m json.tool
```

**Expected:** `200` with `resolved` (the site contact and the billing account,
each with its system of record and `lastSyncedAt`) **and** `unresolvable`
(`ext-party-missing`, `reason: "notFound"`) — a pure read; nothing is written,
and nothing is guessed. Re-submitting with the **same** `Idempotency-Key`
returns the original result — no second resolution.

### 3. Create + lookup — the source of truth is mutable (0:45)

Create a new customer **and** a billing account in the simulator (the source
of truth — Galaxy never authors party data):

```bash
curl -s -X POST "$SIM_URL/customers" -H "Content-Type: application/json" \
  -d '{"externalId": "customer-c", "name": "Initech Ltd", "status": "active"}'
curl -s -X POST "$SIM_URL/billingAccounts" -H "Content-Type: application/json" \
  -d '{"externalId": "ba-88", "name": "Initech — Billing",
       "customerExternalId": "customer-c", "accountType": "billing"}'
```

**Expected:** `201` with the created records (server-generated ids). They are
**not** in Galaxy yet — refresh, then look them up:

```bash
curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync2-$(uuidgen)" \
  -d '{"scope": "all"}' > /dev/null
curl -s "$EXT/reference/customer/customer-c" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -8
curl -s "$EXT/reference/account/ba-88" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -8
```

**Expected:** both resolve — the sync pulled the new records from the source
of truth (the scheduled sweep would pick them up on its own within one
interval).

### 4. Rename + events — staleness and the outbox (1:15)

Rename the customer in the simulator and refresh:

```bash
curl -s -X PUT "$SIM_URL/customers/sim-cust-1" -H "Content-Type: application/json" \
  -d '{"name": "Acme Enterprises International"}' > /dev/null
curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync3-$(uuidgen)" \
  -d '{"scope": "all"}' > /dev/null
curl -s "$EXT/reference/customer/customer-a" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; c=json.load(sys.stdin); print(c["name"], c["lastSyncedAt"])'
```

**Expected:** the new name and a **refreshed `lastSyncedAt`** — and **no hub
event**: customer and account reference changes publish none (TMF629/TMF666
publish no standard event names in the versions used); they are observable
through the timestamp and the sync-run record.

Now change the **site contact's email characteristic** — a party-role
attribute change — and refresh:

```bash
curl -s -X PUT "$SIM_URL/partyRoles/sim-role-1" -H "Content-Type: application/json" \
  -d '{"characteristics": {"email": "site-contact-new@acme.example"}}' > /dev/null
curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync4-$(uuidgen)" \
  -d '{"scope": "all"}' > /dev/null

aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** exactly one envelope whose `detail` (the SQS body is the
EventBridge event JSON; `detail` is the CloudEvents envelope) shows:
`type = galaxy.party-account.PartyRoleAttributeValueChangeEvent`,
`source = urn:galaxy:party-account`, `subject` = the party role id,
`correlationid` = the sync run's correlation id, **no `orderid`** (not
order-scoped), and the changed characteristic in
`data.event.partyRole.characteristic`. Talking point: the
outbox row was written in the **same DSQL transaction** as the projection
upsert, then published through the hub boundary with the component's dedicated
M2M client — a hub outage delays an event, never loses it (the sweeper
republishes; consumers dedupe on `eventId`). A sync that changes nothing
publishes **no** event (the diff is on the characteristics).

### 5. PM scoping — a PM sees only assigned customers (0:45)

```bash
curl -s "$CUST" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print([c["externalId"][0]["id"] for c in json.load(sys.stdin)])'
```

**Expected:** only **customer-a** — the row-filter narrows every collection
read (customer-c, created in step 3, is unassigned and stays invisible to the
PM). The PM's
direct request for an **unassigned** customer is refused with **no item data**
(get customer-b's platform id from the admin's collection listing first):

```bash
CUST_B_ID=<customer-b platform id from the admin listing>
curl -si "$CUST/$CUST_B_ID" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** `HTTP/2 403` with a TMF `Error` body (`Forbidden`) and **no
customer data** — the denial discloses nothing. The same per-item gate covers
`resolveReferenceByExternalId`; and on `resolvePartyContext` a PM resolving a
reference of an unassigned customer gets `unresolvable` `notFound` —
indistinguishable from an unknown id, so no cross-customer name or existence
leaks. Assignment management itself is the delivered `identity-access`
capability — flipping the assignment takes effect for the very next policy
decision, no redeploy.

### 6. Async channel — the same idempotent handler over the queue (0:45)

Record a party interaction over the **async** SQS channel (the queue is the
authorization boundary — IAM-only; the deployer's credentials send):

```bash
aws sqs send-message --queue-url "$COMMANDS_QUEUE_URL" \
  --profile aws-toolkit --region us-east-2 \
  --message-body '{"partyExternalId": "ext-party-3", "type": "appointmentRequest",
                   "content": "Site-access appointment requested for Friday 09:00.",
                   "orderId": "po-demo-1"}' \
  --message-attributes '{"command": {"DataType": "String", "StringValue": "recordInteraction"},
                         "Idempotency-Key": {"DataType": "String", "StringValue": "demo-interaction-1"}}'
sleep 5
curl -s "$EXT/partyInteraction?orderId=po-demo-1" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -14
```

**Expected:** the interaction is retrievable **per order** (and per party,
`?partyExternalId=ext-party-3`) — the queue message ran the **same idempotent
handler** as the sync REST entry. Re-send the **same message with the same
`Idempotency-Key`** and wait: the list still shows **exactly one**
interaction — a replayed or DLQ-redriven message cannot duplicate a side
effect. (Keys are scoped per entry path: a sync-REST key and a queue key never
collide.) A message missing the `command` attribute or the `Idempotency-Key`
is a **permanent** rejection — logged and acked, never retried.

### 7. Failure isolation — the source goes down, the registry survives (0:45)

Flip the simulator to its `down` scenario (live, no redeployment):

```bash
curl -s -X PUT "$SIM_URL/_sim/party/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "down"}' > /dev/null

curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync-down-$(uuidgen)" \
  -d '{"scope": "all"}' | python3 -m json.tool | head -10

curl -s "$EXT/reference/account/ba-77" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -6
```

**Expected:** the trigger returns `200` with the sync-run record
`status: "failed"`, `reason: "SourceOfTruthUnavailable"` — and the reference
lookup **still resolves `ba-77`**: the failed run touched **no projection
row**; last-known-good references are intact. The next scheduled sweep
retries. Flip back to `happy` and trigger once more:

```bash
curl -s -X PUT "$SIM_URL/_sim/party/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "happy"}' > /dev/null
curl -s -X POST "$EXT/syncRun" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-sync-recover-$(uuidgen)" \
  -d '{"scope": "all"}' | python3 -m json.tool | head -6
```

**Expected:** `status: "completed"` — recovery on the next run. The reference
layer never corrupts party data on a downstream failure.

## Talking points

- **TMF standards:** TMF629 `customer`, TMF632 `partyRole` and TMF666
  `account` reference resources under TMF630 conventions — `id`/`href`/`@type`,
  paging with `X-Total-Count`/`X-Result-Count`, `fields=`, the TMF `Error`
  schema on every failure (401/403/404/400/503), closed command payloads,
  required `Idempotency-Key` on the commands. One contract
  (`contracts/openapi/party-account.yaml`), Schemathesis-verified, kept
  strictly conformant (Galaxy extensions marked) so it doubles as the future
  party/account agent's MCP tool surface (roadmap change 12) — until then its
  outputs are untrusted tool input for any agent (threat-model T-13).
- **Projections, never ownership:** Galaxy never creates, updates or deletes
  customers, parties or accounts — every reference enters through sync and
  identifies its **system of record** (`externalId[].owner`) with a
  `lastSyncedAt`, so staleness is detectable and nothing is ever invented
  (unknown ids are reported, never guessed).
- **Sync + async on every edge:** the three commands (resolution, recording,
  refresh) are available over sync REST and the async SQS channel sharing one
  idempotent handler; duplicate keys return the original result, and a failed
  command does not consume its key.
- **Events through the transactional outbox:** party-role create and
  attribute-change events are committed in the same DSQL transaction as the
  projection write, published through the hub boundary with a dedicated M2M
  client bound to `sourceComponent == "party-account"` — it can never forge
  another component's events. Customer/account changes publish no events by
  design (no standard TMF event names); the sync-run record and timestamps are
  the observable.
- **Fail-closed, scoped security:** no anonymous endpoints; PM reads are
  row-filtered to assigned customers (collections and per-item, and resolution
  reports out-of-scope references as `notFound` — no existence leak);
  interaction recording is admin + order-operations only; refresh triggers are
  admin only; the source-of-truth URL is fixed stack configuration — no
  caller-supplied URL is ever fetched (no SSRF surface).
- **Failure isolation:** a source outage fails the sync run cleanly —
  last-known-good references intact, the failed run recorded, the next
  schedule retries. The reference layer never corrupts party data.
- **Configuration, not code (live onboarding):** swapping the party simulator
  for a live party system is a `PARTY_SYSTEM_BASE_URL` configuration change —
  the same pull/mapping path runs against it, matching the platform's
  live-onboarding goal (the integration hub's system registry takes this over
  when it lands).

## Cleanup (after the demo)

Optional: unregister the listener (`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>`
with an admin token — the hub deletes its own queue) and reset the simulator
(`POST $SIM_URL/_sim/party/reset` with an admin token — restores the seeded
records and the default config). **Reset before a re-run**: step 3 creates
`customer-c` / `ba-88`, whose external ids are unique in the simulator — a
second run without a reset (or without new external ids) is rejected there.
The rest of the demo is re-runnable as-is (the seed is get-or-create, the sync
is idempotent, and the interaction leg dedupes on its key). Full environment
teardown, including the dedicated M2M client and its secret (the provisioner
delete is a no-op by design): `docs/runbooks/deploy-dev.md` §5 (party-account
teardown).

---

*Status note: the steps above match the delivered contracts
(`contracts/openapi/party-account.yaml`,
`contracts/asyncapi/party-account.yaml`,
`contracts/openapi/simulators/party.yaml`) and the tested behavior (test
report: 41/41 scenarios traced, all suites green). **The dry-run against dev
happens in the deploy stage** (task 11.2, which records the demo transcript in
`factory/deploy-report.md`). One deliberate deviation from the proposal's demo
story (board **m-0354**): the story has the customer rename produce a
`PartyRoleAttributeValueChangeEvent`, but the delivered behavior is that
customer changes publish **no** events — the event requires a party-role
attribute change, so step 4 shows both legs (rename → no event; email
characteristic change → event).*