# Demo: add-event-hub — Act 4, the event hub

**Act 4 of the platform-foundations roadmap** (`docs/roadmap/platform-foundations.md`).
A listener is registered against the hub (TMF688), an event is published on the
bus and delivered, a deliberately failing message exhausts its 5 receives onto
the dead-letter, an operator **fixes the consumer by deleting a data item** and
redrives — the message is reprocessed and the redelivery is dedupe-skipped —
then the outbox sweeper recovers an event whose immediate publish was skipped,
and two security proofs close the act: an unauthenticated call gets a TMF 401
and a machine client publishing under a `source` it is not bound to gets a TMF
403.

The whole act is one script: `scripts/demo-event-hub.py`. It plays the
proposal's demo story end to end and asserts every expected result — exit 0
means the act passed. The guided walkthrough is ~5 minutes; the dead-letter
step carries a ~5–6 minute unattended wait (5 failed receives × the 60 s
visibility timeout) that the presenter narrates over.

## Setup (before the demo)

- `Galaxy-dev-Foundation`, `Galaxy-dev-Identity` and `Galaxy-dev-EventHub`
  deployed (`docs/runbooks/deploy-dev.md`), so `infra/cdk-outputs.dev.json`
  contains the `EventHubApiUrl`, `DemoPublisherFunctionName`,
  `DemoConsumerFunctionName`, `DemoFaultsTableName` (EventHub stack) and
  `M2MClientId`, `UserPoolDomain` (Identity stack) outputs. The script reads
  them automatically (or take `--api-url` / `--publisher-function` /
  `--consumer-function` / `--faults-table` / `--m2m-client-id` / `--domain`
  flags).
- Valid AWS credentials for the AWS-side steps (lambda invoke, the fault flag,
  consumer logs, the dedupe-skip resend, the M2M secret read —
  `aws sts get-caller-identity --profile aws-toolkit`; export
  `AWS_PROFILE=aws-toolkit` if needed).
- An operator access token: `GALAXY_DEMO_ADMIN_TOKEN` env var or
  `--admin-token` (the delivered admin user — `adminFullAccess` covers every
  hub operation; the `eventOperator` group is the binding the design asks for,
  ready for assignment without admin).
- The demo is **idempotent across runs**: a previous run's active
  `demo-consumer` registration makes step 1 return `409`, and the script
  reuses the existing registration. No cleanup needed between runs.

Run it:

```bash
uv run --with boto3 python scripts/demo-event-hub.py
```

(Standard library only, except boto3 for the AWS-side steps. The API URL is
guarded like the smoke test: only `https://*.execute-api.us-east-2.amazonaws.com`
is accepted; `--allow-url` overrides for local testing only.)

## Steps and expected results

### 1. Register a listener — TMF688 (0:45)

The script calls `POST /tmf-api/event/v4/hub` with the operator token,
`callback=sqs:demo-consumer`, `query=component=demo` and a fresh
`Idempotency-Key`.

**Expected:** `✓ registered listener <id> (consumerId=demo-consumer)` — a 201
with the subscription resource (`id`, `href`, `@type`). Registration is
idempotent (a duplicate key returns the original result) and one-active-per-
consumer is enforced (`409` → the script reuses the existing registration).
Talking point: the query is **pinned grammar** (5 keys, exact match) that the
hub turns into an EventBridge rule pattern — filtering happens on the bus, not
in a router Lambda.

### 2. Publish a matching event and show delivery (0:45)

The script invokes the demo publisher via IAM-authenticated `aws lambda invoke`
(**no function URL exists** — the internal Lambdas are not public endpoints)
with `mode=normal`: the publisher writes a `demo_outbox` row and publishes via
the hub boundary as `urn:galaxy:demo`.

**Expected:** `✓ published event <eventId> via the hub boundary as
urn:galaxy:demo`, then `✓ consumer processed event <eventId> (delivery
confirmed via consumer logs)` — the script polls the consumer's CloudWatch
Logs for the `demo event processed` line (the ESM races the script for the
queue, so the script never receives from it). Talking point: the processing
log carries the envelope's `correlationid`/`orderid` — one order's trace
follows its events across components.

### 3. Poison the consumer → dead-letter (1:00 + ~5–6 min wait)

The script puts the fault-flag item (`demo-consumer-poison`) into
`galaxy-event-demo-faults` and publishes another event. The consumer finds the
flag, **releases its dedupe claim** and raises — the event source mapping
retries; after `maxReceiveCount` 5 receives the message moves to the DLQ.

**Expected:** `✓ fault flag set`, then the script polls `GET
/deadLetter?consumerId=demo-consumer` until the event appears: `✓ message
dead-lettered (id=<MessageId>, receiveCount=5)`. Narrate during the wait:
at-least-once delivery, bounded retries, then a dead-letter — one consumer's
poison never blocks another's queue.

> **Operational rule (TM-07): redrive within 7 days** of dead-lettering. The
> dedupe claim TTL is 7 days but the DLQ retains messages for 14 — a redrive
> after day 7 finds no claim and the consumer would re-apply the effect.
> Accepted for the showcase; a production system would align the TTL with the
> DLQ retention or make the effect itself idempotent.

### 4. List / inspect the dead-letter (0:30)

**Expected:** `✓ inspected dead-letter <MessageId> (consumerId=demo-consumer)`
— `GET /deadLetter/{id}` returns the live DLQ view (receive-without-delete;
the id is the SQS `MessageId`). Talking point: this is the API the Studio
operations cockpit will render — the redrive audit records operator, time and
message id.

### 5. Fix the consumer and redrive (0:45 + short wait)

The script deletes the fault flag — **data, not a feature flag**: the consumer
is "fixed" with no code change and no deploy — then calls `POST
/deadLetter/{id}/redrive` with an `Idempotency-Key`.

**Expected:** `✓ redriven (eventId=…)`, then `✓ redriven event <eventId>
reprocessed (no double effect)` — the claim was released on fault, so the
redriven message is processed again. The script then **resends the same message
body** to the delivery queue: `✓ redelivery skipped — the dedupe claim exists
(no double effect)` — the consumer's conditional `PutItem` on
`galaxy-event-dedupe` finds the claim and skips. At-least-once delivery +
consumer dedupe = exactly-once effect.

### 6. Sweeper-demo recovery (0:30 + up to ~6 min wait)

The script invokes the publisher with `mode=sweeper-demo`: the outbox row is
written but the **immediate publish is skipped**, so the scheduled sweeper
(EventBridge Scheduler `rate(1 minute)` + 60 s bounded delay) must recover it.

**Expected:** `✓ published event <eventId> in sweeper-demo mode (row left
unpublished)`, then `✓ sweeper recovered and published event <eventId>
(consumer processed it)`. Talking point: the outbox row commits with the state
change; a failed immediate publish is never lost — the sweeper republishes and
consumer dedupe makes a rare double-publish effect-free.

### 7. Security proofs — 401 and 403 (0:45)

**Unauthenticated:** `GET /hub` with no token.

**Expected:** `✓ GET /hub without a token → 401: 401 Unauthorized …` — a
TMF-shaped `Error` body with non-empty `code`/`reason`; no registration data.
There are no anonymous endpoints.

**Unbound source (D10):** the script obtains the demo M2M client's token
(secret read from Secrets Manager at run time, never printed) and publishes an
envelope claiming `source: urn:galaxy:product-ordering` — a component the demo
client is **not** bound to.

**Expected:** `✓ publish as product-ordering → 403: 403 Forbidden …`. Talking
point: the publish handler binds the caller to its source component in the
Cedar decision context (`sourceComponent`), so a compromised or buggy client
can never forge another component's events — fail closed, no `PutEvents` call.

**Expected ending:** `══ Act 4 complete: register → publish → deliver →
poison → dead-letter → fix → redrive → dedupe skip → sweeper recovery →
401/403 ✓`, exit 0.

## Talking points

- **TMF standards:** TMF688 hub/listener registration (`POST /hub`,
  `DELETE /hub/{id}`), TMF630 conventions throughout (`Idempotency-Key`,
  paging, TMF `Error` bodies on every rejection — 401/403/404/409/503), one
  contract (`contracts/openapi/event-hub.yaml`, Schemathesis-verified) and one
  platform envelope contract (`contracts/asyncapi/event-hub.yaml`) every
  component references.
- **One validation boundary:** every event is a CloudEvents 1.0 envelope
  validated at the hub (naming, required `correlationid`, order-scoped
  `orderid`, a secrets guard that never echoes the value) — a malformed
  envelope is rejected with the missing field named and never delivered.
- **Isolated delivery:** each registration provisions its own queue + DLQ +
  bus rule; filtering happens on the bus; one consumer's poison never blocks
  another's delivery.
- **Reliability by construction:** transactional outbox + scheduled sweeper +
  consumer dedupe = at-least-once delivery with exactly-once effect; the
  redrive is audited (operator, time, message id).
- **Fail-closed security:** no anonymous endpoints (401), Cedar per call
  (403/503), and publishing bound per M2M client to its source component —
  the internal Lambdas (publisher, consumer, sweeper) have no public surface.

## Cleanup (after the demo)

None required — the demo is idempotent and leaves no state that breaks a
re-run (the fault flag is deleted by the script itself; the dedupe claims TTL
out in 7 days). Full environment teardown, including the hub's runtime-created
queues/rules and the dedupe/faults tables: `docs/runbooks/deploy-dev.md`
§5 (event-hub teardown).

---

*Status note: the script is verified (`python -m py_compile`, `--help` dry
run) and this doc was cross-checked against it statically; the full dry-run
against dev happens in deploy task 9.3, which also records the demo
transcript in `factory/deploy-report.md`.*