# `services/event-hub` — the event hub component

The Galaxy event backbone (change `add-event-hub`): TMF688 hub/listener
registration, the hub-boundary publish endpoint (ADR-0001 — the only write
path to the `galaxy-events` bus), per-registration delivery provisioning
(SQS queue + DLQ + bus rule, ADR-0002), dead-letter list/inspect/redrive and
the scheduled outbox sweeper. The hub carries every component's TMF events
unchanged and emits no events of its own (design › D3).

Since change `fix-event-hub-followups` the registration guarantees are:
**acknowledged (201) only when delivery is verified active** on the bus —
an `eventType`-filtered listener never silently misses a matching event
published after acknowledgment (board m-0082); **unregistration removes the
hub-owned delivery rule** (not disables it), so no orphaned rules accumulate
and re-registration with a different query converges (ADR-0014); and the
sweeper **reconciles orphaned hub-owned rules** on every run (ADR-0014).

Contracts: [`contracts/openapi/event-hub.yaml`](../../contracts/openapi/event-hub.yaml)
(the API) and [`contracts/asyncapi/event-hub.yaml`](../../contracts/asyncapi/event-hub.yaml)
(the platform envelope — the single reference every component uses).
Spec: [`openspec/specs/event-hub/spec.md`](../../openspec/specs/event-hub/spec.md)
(main spec; the `fix-event-hub-followups` delta —
[`openspec/changes/archive/2026-12-07-fix-event-hub-followups/specs/event-hub/spec.md`](../../openspec/changes/archive/2026-12-07-fix-event-hub-followups/specs/event-hub/spec.md) —
adds the activation-acknowledgment and failed-registration requirements).
Delivered baseline: change `add-event-hub`, archived at
[`openspec/changes/archive/2026-12-05-add-event-hub/`](../../openspec/changes/archive/2026-12-05-add-event-hub/)
(proposal, design, tasks, threat model, test report).

## Resources

Eight operations under the base path `/tmf-api/event/v4` (TMF688 v4), all
dispatched by the single Lambda entry point `event_hub.router.handler` on the
first path segment (`hub`, `deadLetter`, `publish`; an unknown route gets a
TMF-shaped 404 carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `hub` | list / register / get / unregister | TMF688 v4 (`POST /hub`, `DELETE /hub/{id}`) + Galaxy list/get | operator (Cedar `eventOperator` role, or admin) |
| `publish` | `POST /publish` | Galaxy extension (ADR-0001 hub boundary) | machine (M2M client, bound to its source component — D10) |
| `deadLetter` | list / get / redrive | Galaxy extension (the operations-cockpit surface) | operator |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection, the TMF `Error` schema on every failure, `Idempotency-Key`
required on `POST /hub` and `POST /deadLetter/{id}/redrive` (optional on
`POST /publish` — the envelope `id` is the natural key), `X-Correlation-Id`
on every request and response. No `PATCH` — a registration's callback/query
are immutable (replace = unregister + register).

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every API handler is built
with `tmf_handler(fn, auth=AuthConfig(...))` — required-by-default, RS256/JWKS
against the Cognito pool, audience = the PKCE + M2M client ids (the delivered
identity-access pattern; auth is at the handler, not the gateway, so 401s keep
the TMF `Error` body and the request's correlation id).

**Authorization — Cedar via Verified Permissions, fail closed.** One
`galaxy_common.policy.authorize` decision per operation: deny → TMF 403;
policy service unavailable → TMF 503 (never allow). The hub's seven operator
actions (`registerHub`, `listHub`, `retrieveHub`, `unregisterHub`,
`listDeadLetter`, `retrieveDeadLetter`, `redriveDeadLetter`) live under the
`GalaxyIdentity::Action` namespace (D8) in the **existing** policy store,
granted to users whose roles contain `eventOperator` (the seeded system role +
Cognito group; the delivered admin user works via `adminFullAccess`).

**Publishing is bound per client (D10 / threat-model TM-01).** The publish
handler extracts the claimed component from the envelope's `source` and passes
it into the decision context
(`extra_context={"sourceComponent": <component>}`) **before** validation. Each
publishing M2M client has a policy binding it to the component(s) it may
publish as (`context.sourceComponent == "demo"` for the demo client); a client
publishing under a `source` it is not bound to — or a malformed/absent source —
fails closed → TMF 403, no `PutEvents` call. The blanket
`permit(principal is Client, …)` grant is deliberately not used.

**Internal Lambdas have no public surface (TM-02).** `demo-publisher`,
`demo-consumer` and `event-hub-sweeper` are invoked only over
IAM-authenticated AWS paths (`aws lambda invoke`, the SQS event source
mapping, EventBridge Scheduler) — no function URL and no HTTP route is created
for any of them (a stack test asserts it).

## Publish boundary (ADR-0001)

`POST /publish` is the only write path to the bus. Order: parse the body →
extract the claimed component and authorize (D10) → validate → `PutEvents`.
Validation rules (each violation names its field, `400 InvalidEnvelope`):

0. Size bounds: body ≤ 250 KB, `subject` ≤ 512 chars.
1. CloudEvents 1.0 shape: `specversion == "1.0"`, UUID `id`,
   `source` matching `^urn:galaxy:[a-z0-9-]+$`, `type` matching
   `^galaxy\.[a-z0-9-]+\.[A-Za-z][A-Za-z0-9]*Event$`, non-empty `subject`,
   `datacontenttype == "application/json"`, `data` present.
2. `data` carries `eventId`/`eventTime`/`eventType`/`correlationId`/`event`.
3. Extension `correlationid` — required on **every** envelope.
4. Extension `orderid` — required only on **order-scoped** events, detected
   deterministically: the TMF event name (last segment of `type`) contains
   `Order`. Non-order events omit it and are accepted.
5. Consistency: component in `type` == component in `source`;
   `data.eventId == id`; `data.correlationId == correlationid`.
6. Secrets guard: `galaxy_common.secrets.assert_no_secrets(envelope)` before
   `PutEvents` — the rejection message never echoes the offending value.

`PutEvents` mapping: bus `galaxy-events`, `Source` = envelope `source`,
`DetailType` = envelope `type`, `Detail` = the **whole envelope** (so rules
can match on `detail.orderid` and consumers receive it unchanged),
`Resources` = `[subject]`. PutEvents parameter-validation rejections map to
`400 InvalidEnvelope`; throttle/timeout to `503`.

## Query grammar (pinned)

`&`-separated `key=value` pairs (values URL-encoded), keys restricted to
`component`, `eventType`, `subject`, `orderid`, `source`, each with a single
exact-match value. Empty/absent query matches every event. Unknown key, empty
value, malformed syntax, a value over **256 characters** or a whole query over
**2048** → `400 InvalidQuery`. The query maps onto an EventBridge rule event
pattern (e.g. `component=X` → `source` prefix; `eventType=X` → `detail-type`
suffix; `orderid=O` → `detail.orderid`), built as a **JSON structure from
validated values — never string-concatenated** (a value cannot inject into
the pattern). The pattern is stored nowhere; it is re-derivable from `query`.

## Callback grammar (pinned)

`callback` is `sqs:<consumerId>` with `consumerId` matching
`^[a-z][a-z0-9-]{1,39}$`; the hub provisions the physical queue
`galaxy-eventhub-<consumerId>`. `https:` callbacks are rejected with
`400 InvalidCallback` — HTTP callback delivery is a later change behind the
integration hub's SSRF guard, so this change has **no SSRF surface** (there is
no outbound fetch to a caller-supplied URL).

## Provisioning and retirement (ADR-0002, ADR-0013/0011)

**Register** (`POST /hub`, idempotent): validate callback + query → DSQL
transaction (one-active-per-consumer, enforced by a unique guard column —
migration 0008 — so it is race-safe; duplicate → `409 AlreadyRegistered`) →
provision idempotently, in order:

- `CreateQueue` `galaxy-eventhub-<consumerId>` (retention 4 days);
- `CreateQueue` `galaxy-eventhub-<consumerId>-dlq` (retention 14 days) with
  redrive policy `maxReceiveCount=5` on the source queue;
- `CreateRule` **`galaxy-eventhub-<consumerId>`** on the bus — the
  deterministic per-consumer rule name (one active registration per consumer
  makes it unique; a retry converges via describe-and-verify, and unregister
  re-derives the same name even if the row's `rule_name` column is NULL) —
  targeting **only the shared probe queue** (target `Id="probe"`; the
  consumer target `Id="delivery"` is attached only by the swap below);
- tag every hub-created resource `owner=event-hub` (plus the §7 tags).

**Activation verification** (change `fix-event-hub-followups` — the 201 is
only sent once delivery is proven): within a bounded activation window
(`GALAXY_EVENTHUB_ACTIVATION_BUDGET_S`, default 20 s, one monotonic deadline
for the whole check):

1. **Stage A** — poll `DescribeRule` (≤ 5 s, 0.5 s interval) until the rule's
   `State == ENABLED`;
2. **Stage B** — publish a synthetic **canary** event matching the derived
   rule pattern and long-poll the probe queue for it (a message is this
   registration's iff its body carries `canary == true` and
   `subscriptionId == <this registration's id>`; on match it is deleted and
   the check passes);
3. **Delivery-policy read-back** — for hub-owned queues only: the queue's
   EventBridge delivery policy must grant `events.amazonaws.com` →
   `sqs:SendMessage` (missing → 503; pre-provisioned queues are not
   enforced — the ownership boundary);
4. **Target swap** — `PutTargets` (consumer, `Id="delivery"`) then
   `RemoveTargets` (`Ids=["probe"]`): add-first, so there is never a
   zero-target window.

Only then is the provisioning record persisted and `201` returned — every
event published **after** acknowledgment is delivered to listeners whose
filter matches it, `eventType`-filtered ones included (the m-0082 silent
miss is structurally closed).

**Failure leaves nothing behind:** any timeout or error inside the window
compensates — `DeleteRule`, hub-owned queues deleted best-effort, row retired
— and re-raises a TMF-shaped `503` with non-empty `code`/`reason`:

| Reason | Trigger |
|---|---|
| `DeliveryActivationTimeout` | rule not `ENABLED`, or canary not seen, within the window |
| `DeliveryPolicyNotApplied` | hub-owned queue's delivery policy missing on read-back |

The `503` propagates through the idempotency gateway as an exception, so the
`Idempotency-Key` is **not consumed** — the client retries with the same key
and the deterministic rule/queue names make the retry converge.

**The canary** is a hub-internal probe, not a platform event: synthesized as
a JSON structure from validated query values only (never string-concatenated,
mirroring the rule pattern's derivation field-for-field), in the
`galaxy.eventhub.canary.*` detail-type namespace, carrying the marker
(`subscriptionId`) and **no PII or secrets**. During verification the rule
targets only the probe queue, so the canary never reaches a consumer queue;
the demo consumer additionally skips any message with `detail.canary == true`
(TM-F1 — before the dedupe claim and the fault check).

**Probe queue:** `galaxy-eventhub-_probe` — one shared, CDK-provisioned
queue (300 s retention, 5 s visibility, **no DLQ**, `owner=event-hub`). The
underscore is invalid in the consumer-id grammar, so no consumer registration
can ever produce this name, while the name still matches the hub's
`galaxy-eventhub-*` IAM namespace.

**Queue ownership (the chicken-and-egg resolution).** A consumer's event
source mapping must exist at deploy time, but the hub provisions queues at
registration time. A consumer stack may **pre-provision** its own queue + DLQ
+ ESM (the demo consumer does). The hub's `CreateQueue` is ensure-idempotent
and then **verifies** the pre-provisioned queue carries the dead-letter policy
(`400 InvalidCallback`, reason `ConsumerQueueMissingDeadLetter`, if not).
Ownership is decided by the `owner=event-hub` tag: the hub deletes queues on
unregister **only if it created them**; pre-provisioned queues are left to
their owning stack.

**Unregister** (`DELETE /hub/{id}`): `DeleteRule` **before** retiring the row
(delivery stops immediately; the rule is **removed, not disabled** — ADR-0014,
so no orphaned rules accumulate and the deterministic rule name is free for a
re-registration with a different query; `ResourceNotFoundException` = success,
every failure mode converges on retry) → set `state='retired'` → if hub-owned,
delete the queues best-effort (`OrphanQueue` metric on failure, never blocks
the `204`; in-flight messages are discarded — unregister is an explicit
operator action). The registration compensation path deletes the rule the same
way (never disables it).

## Dead letters (list / inspect / redrive)

The dead-letter view is **live, not an index**: `GET /deadLetter` (and
`GET /deadLetter/{id}`) receive-without-delete across active registrations'
DLQs (`consumerId` filter, in-hub paging). The resource id is the **SQS
`MessageId`** (preserved when SQS moves a message to a standard-queue DLQ;
the envelope `eventId` travels in the body and is recorded in the audit, but
is not the lookup key).

`POST /deadLetter/{id}/redrive` (idempotent): match the `MessageId` in the
active registrations' DLQs (unknown → `404 NotFound`, nothing touched) →
`SendMessage` body + attributes back to the **source** queue (the receive
counter restarts) → `DeleteMessage` from the DLQ → append
`event_redrive_audit` (`outcome` `redriven`/`failed`, operator subject). A
failure after the receive audits `failed` → `503` and the message stays in
the DLQ.

**Operational rule (TM-07): redrive within 7 days** of the message
dead-lettering. The dedupe claim TTL is 7 days but DLQ retention is 14 — a
redrive after day 7 finds no claim and the consumer would re-apply the effect
(accepted for the showcase; see design › Data model › Dedupe limitations).

## Outbox sweeper

`event_hub.sweeper.handler` — a plain scheduled Lambda (EventBridge Scheduler
`rate(1 minute)`, own IAM role, no `tmf_handler`), iterating the
`GALAXY_OUTBOX_TABLES` registry (comma-separated, each name validated against
`^[a-z_][a-z0-9_]*$` before interpolation — D9; this change: `demo_outbox`).
A row is eligible when `published_at IS NULL AND created_at < now() - 60s`
(`GALAXY_OUTBOX_SWEEP_DELAY_SECONDS`), excluding quarantined rows, `LIMIT
100` per run. Each row goes through the same `publish_envelope()` as the HTTP
handler; success marks it published with a **conditional** update
(`WHERE id = %s AND published_at IS NULL` — OCC-safe by construction).
Failures upsert `event_sweep_state` (attempt tracking, truncated `last_error`
— never the payload or a secret); after **5 consecutive failures** the row is
quarantined and excluded from further sweeps (starvation closed), with a
CloudWatch alarm (`galaxy-dev-eventhub-sweeper-publish-failures`) on the
`PublishFailures` metric. A rare double-publish is effect-free: consumers
dedupe on `eventId`.

**Orphan-rule reconciliation** (change `fix-event-hub-followups`, ADR-0014):
after the outbox tables loop — in its own try/except, so a reconciliation
failure logs + metrics `ReconcileErrors` and never affects the republish
totals — the same invocation reconciles the bus: paginated
`ListRules(NamePrefix="galaxy-eventhub-")` → per rule (per-rule containment):
the `owner=event-hub` tag is required (foreign rules are kept), the consumer
id is derived from the rule name minus the prefix (grammar-checked; invalid
skipped), and a consumer-scoped DSQL lookup for an **active**
`event_subscription` row decides: active row → keep; no active row →
`DeleteRule` (`ResourceNotFoundException` = already gone) + metric
`OrphanRulesDeleted`, correlation-logged. This closes the residual orphan
path (a compensation whose `DeleteRule` itself failed) on the existing
1-minute schedule — no new service. The handler's run record gains
`rules_seen`/`orphans_deleted`.

Metrics: `SweptRows`, `RepublishedRows`, `PublishFailures`,
`QuarantinedRows`, `OrphanQueue`, `OrphanRulesDeleted`, `ReconcileErrors`.

## Demo publisher / consumer pair

Sample data owned by this capability (not a simulator):

- **`demo-publisher`** (`event_hub.demo.publisher.handler`): input
  `{eventType, subject, orderid?, mode: "normal"|"sweeper-demo"}`, invoked
  only via IAM-authenticated `aws lambda invoke`. Writes a `demo_outbox` row
  (`py-common` `OutboxWriter`) and publishes via the hub boundary as
  `urn:galaxy:demo` with an M2M token from Secrets Manager
  (`galaxy/dev/identity/m2m-client-secret`). `sweeper-demo` mode **skips the
  immediate publish** so the sweeper recovers the row. Returns
  `{eventId, published}`.
- **`demo-consumer`** (`event_hub.demo.consumer.handler`): SQS event source
  mapping (`batchSize: 1`). **Canary skip first** (TM-F1): a message whose
  `detail.canary == true` is a registration activation probe — skipped with a
  correlation-logged line, before the dedupe claim and the fault check, never
  processed, dead-lettered or counted as a delivery. Then the dedupe claim via
  conditional `PutItem` on
  `galaxy-event-dedupe` (`demo-consumer#<eventId>`, TTL 7 days; claim exists →
  skip, "no double effect"); fault check on `galaxy-event-demo-faults`
  (`demo-consumer-poison` present → release the claim and raise, so the ESM
  retries toward dead-letter); processing logs carry `correlation_id`/`orderid`.
  The fault flag is **data, not a feature flag** — deleting the item "fixes"
  the consumer before a redrive, with no code change and no deploy.

## Migrations

`services/event-hub/migrations/` holds the hub tables (`event_subscription`,
`event_redrive_audit`, `event_sweep_state`) and their `CREATE INDEX ASYNC`
statements, plus the unique active-consumer guard index — `0001..0008`, one
DDL statement per file, applied by `galaxy_common.db.migrate` semantics (the
`schema_migrations` ledger; re-deploy is a no-op). The `Galaxy-dev-EventHub`
stack applies them itself at deploy (the `Custom::GalaxyEventHubMigrations`
custom resource, byte-identical copies with parity enforced by a unit test).

`services/event-hub/outbox/` holds the `demo_outbox` DDL derived from
`py-common`'s `OUTBOX_DDL` (table renamed per D9; a unit test proves the
statement-for-statement parity), bundled into the same migration resource.

## Configuration

Environment variables (set by the `Galaxy-dev-EventHub` stack; no SSM
parameters, no secret values in config):

| Variable | Set on | Purpose |
|---|---|---|
| `GALAXY_EVENT_BUS_NAME` | api, sweeper | the bus (`galaxy-events`) |
| `GALAXY_QUEUE_PREFIX` | api | queue/DLQ/rule naming (`galaxy-eventhub`) |
| `GALAXY_EVENTHUB_ACTIVATION_BUDGET_S` | api | total registration activation window (default 20; int-guard style — invalid → default) |
| `GALAXY_EVENTHUB_PROBE_QUEUE` | api | the shared activation probe queue name (default `galaxy-eventhub-_probe`) |
| `GALAXY_EVENT_RULE_ROLE_ARN` | api | optional IAM role for the bus rule's SQS target |
| `GALAXY_OUTBOX_TABLES` | sweeper | comma-separated outbox registry (D9; `demo_outbox`) |
| `GALAXY_OUTBOX_SWEEP_DELAY_SECONDS` | sweeper | bounded republish delay (default 60) |
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | api, sweeper, demo publisher | delivered DSQL pattern (`admin` role, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | api | the existing policy store (identity stack) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | api | delivered JWT pattern; audience = PKCE + M2M client ids |
| `IDEMPOTENCY_TABLE_NAME` | api | the platform idempotency table |
| `GALAXY_HUB_PUBLISH_URL` | demo publisher | the hub API's `POST /publish` URL (stack output) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` / `GALAXY_M2M_CLIENT_ID` | demo publisher | the M2M token exchange (secret read from Secrets Manager at run time) |
| `GALAXY_DEDUPE_TABLE` / `GALAXY_DEMO_FAULTS_TABLE` | demo consumer | `galaxy-event-dedupe` / `galaxy-event-demo-faults` |
| `GALAXY_AWS_REGION` / `GALAXY_DEPLOYMENT_ENV` | api | optional overrides (region for queue ARNs, `env` tag value) |
| `GALAXY_POLICY_FORCE_FAIL` | — | **test-only** fail-closed toggle — never set by the stack |

Secrets exist **only** in Secrets Manager, by name:
`galaxy/dev/identity/m2m-client-secret` (the delivered M2M client secret —
the demo publisher's `GetSecretValue` grant is scoped to that path).

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv run pytest -q                          # unit tests (196 passing)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces).

The demo script that plays Act 4 against a deployed environment:
`scripts/demo-event-hub.py` — see `docs/demo/add-event-hub.md`. Its
fix-story legs (registration activation, rule removal, re-registration with a
different query) are documented in
`docs/demo/fix-event-hub-followups.md`.

## Links

- Contracts: `contracts/openapi/event-hub.yaml`, `contracts/asyncapi/event-hub.yaml`
- Spec: `openspec/specs/event-hub/spec.md` (main) +
  `openspec/changes/archive/2026-12-07-fix-event-hub-followups/specs/event-hub/spec.md` (delta)
- Changes: `add-event-hub` (archived:
  `openspec/changes/archive/2026-12-05-add-event-hub/` — proposal, design,
  tasks, `factory/threat-model.md`, `factory/test-report.md`) and
  `fix-event-hub-followups` (`openspec/changes/archive/2026-12-07-fix-event-hub-followups/`)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`
- Demo scripts: `docs/demo/add-event-hub.md`,
  `docs/demo/fix-event-hub-followups.md`
- Publisher surface in the shared library: `packages/py-common/README.md`
  (`HubPublisher`, the outbox → publish → sweep contract)