# `services/event-hub` — the event hub component

The Galaxy event backbone (change `add-event-hub`): TMF688 hub/listener
registration, the hub-boundary publish endpoint (ADR-0001 — the only write
path to the `galaxy-events` bus), per-registration delivery provisioning
(SQS queue + DLQ + bus rule, ADR-0002), dead-letter list/inspect/redrive and
the outbox sweeper.

Contract: [`contracts/openapi/event-hub.yaml`](../../contracts/openapi/event-hub.yaml)
and the platform envelope contract
[`contracts/asyncapi/event-hub.yaml`](../../contracts/asyncapi/event-hub.yaml).
Design: [`openspec/changes/add-event-hub/design.md`](../../openspec/changes/add-event-hub/design.md).

## Layout

```text
services/event-hub/
  pyproject.toml
  migrations/            # 0001..0007 — hub tables + async indexes (one DDL per file)
  outbox/                # demo_outbox DDL derived from py-common OUTBOX_DDL
                         # (applied by the demo_outbox migration custom resource)
  src/event_hub/
    config.py            # env parsing (GALAXY_EVENT_BUS_NAME, GALAXY_QUEUE_PREFIX, auth)
    deps.py              # seams: DSQL provider, VP client, EventBridge, SQS, account id
    router.py            # path dispatch (identity-access pattern)
    subscriptions.py     # register / list / retrieve / unregister domain
    publish.py           # envelope validation rules 0–6 + publish_envelope() (shared)
    provisioning.py      # queue/DLQ/rule lifecycle + ownership tags + query grammar
    dead_letters.py      # list / inspect / redrive domain (second build dispatch)
    sweeper.py           # scheduled handler + sweep-state quarantine (second dispatch)
    demo/                # demo publisher/consumer pair (second build dispatch)
  tests/
```

## Migrations

`services/event-hub/migrations/` holds the hub tables
(`event_subscription`, `event_redrive_audit`, `event_sweep_state`) and their
`CREATE INDEX ASYNC` statements — one DDL statement per file, applied by
`galaxy_common.db.migrate` (the `schema_migrations` ledger; re-deploy is a
no-op). The task plan numbers the set `0001..0006`; the one-DDL-per-file rule
(DSQL rule 9, enforced by the migration runner and its tests) requires the
`event_sweep_state` async index to live in its own file, so the set is
`0001..0007`.

`services/event-hub/outbox/` holds the `demo_outbox` DDL derived from
`py-common`'s `OUTBOX_DDL` (table renamed per D9; a unit test proves the
statement-for-statement parity). The event-hub stack bundles these files into
the `demo_outbox` migration custom resource (the identity-stack pattern).

## Query grammar (pinned)

`&`-separated `key=value` pairs (values URL-encoded), keys restricted to
`component`, `eventType`, `subject`, `orderid`, `source`, each with a single
exact-match value. Empty/absent query matches every event. Unknown key, empty
value, malformed syntax, a value over 256 characters or a whole query over
2048 → `400 InvalidQuery`. The query maps onto an EventBridge rule event
pattern built as a JSON structure from validated values (never
string-concatenated).

## Callback grammar (pinned)

`sqs:<consumerId>` with `consumerId` matching `^[a-z][a-z0-9-]{1,39}$`; the
hub provisions the physical queue `galaxy-eventhub-<consumerId>`. `https:`
callbacks are rejected with `400 InvalidCallback` (HTTP callback delivery is
a later change behind the integration hub's SSRF guard — this change has no
SSRF surface).

## Provisioning and retirement

Registration provisions (idempotently): delivery queue (4-day retention) +
DLQ (14-day retention, `maxReceiveCount` 5) + bus rule derived from the
query; every hub-created resource is tagged `owner=event-hub`. A
pre-provisioned queue (consumer stack) is verified to carry the dead-letter
policy (`400 InvalidCallback` reason `ConsumerQueueMissingDeadLetter` if
not) and is never mutated. Unregistration disables the rule **before**
retiring the row (retry-convergent ordering), then deletes hub-owned queues
best-effort (`OrphanQueue` metric on failure); pre-provisioned queues are
left to their owning stack. Provisioning failure compensates (row →
`retired`); the idempotency key is not consumed.

## Environment variables

| Variable | Set on | Purpose |
|---|---|---|
| `GALAXY_EVENT_BUS_NAME` | api, sweeper | the bus (`galaxy-events`) |
| `GALAXY_QUEUE_PREFIX` | api | queue/DLQ/rule naming (`galaxy-eventhub`) |
| `GALAXY_EVENT_RULE_ROLE_ARN` | api | optional IAM role for the bus rule's SQS target |
| `GALAXY_OUTBOX_TABLES` | sweeper | comma-separated outbox registry (D9) |
| `GALAXY_OUTBOX_SWEEP_DELAY_SECONDS` | sweeper | bounded republish delay (default 60) |
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | api, sweeper | delivered DSQL pattern |
| `GALAXY_VP_POLICY_STORE_ID` | api | the existing policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | api | delivered JWT pattern |
| `IDEMPOTENCY_TABLE_NAME` | api | the platform idempotency table |

## Local commands

```bash
uv sync
uv run ruff check services/event-hub
uv run ruff format --check services/event-hub
uv run mypy --strict services/event-hub/src
uv run pytest services/event-hub/tests -q
```