# Demo: fix-event-hub-followups — registration that cannot silently miss

**A fix-story demo for the event backbone** (change `fix-event-hub-followups`,
extending Act 4 of the platform-foundations roadmap). It shows the two
guarantees the delivered event hub now has:

1. **Registration is acknowledged only when delivery is verified active** —
   the exact case that silently missed an event in dev (board m-0082: an
   `eventType`-filtered listener, rule `ENABLED`, event published 0.44 s later,
   never delivered) now works, because the `201` is only sent after the rule
   has been proven matching end to end (rule `ENABLED` + a canary observed on
   the probe queue) before the consumer target is attached.
2. **Unregistration removes the hub-owned delivery rule** (board m-0093: four
   disabled orphan rules had to be cleaned by hand) — the bus carries no
   leftover rule, and re-registration with a **different query** converges
   because the deterministic rule name is free.

The fix-story legs extend the Act 4 demo script: `scripts/demo-event-hub.py`
plays them end to end and asserts every expected result — exit 0 means the
story passed. Total runtime ~3 minutes (no dead-letter or sweeper waits).

## Setup (before the demo)

- `Galaxy-dev-Foundation`, `Galaxy-dev-Identity` and `Galaxy-dev-EventHub`
  deployed with this change's code (`docs/runbooks/deploy-dev.md` §3e), so
  `infra/cdk-outputs.dev.json` contains the `EventHubApiUrl`,
  `DemoPublisherFunctionName`, `DemoConsumerFunctionName`,
  `DemoFaultsTableName` (EventHub stack) and `M2MClientId`, `UserPoolDomain`
  (Identity stack) outputs. The script reads them automatically (or take the
  `--api-url` / `--publisher-function` / `--consumer-function` /
  `--faults-table` / `--m2m-client-id` / `--domain` flags).
- Valid AWS credentials for the AWS-side steps (the rule-gone check uses
  `aws events describe-rule`; `aws sts get-caller-identity --profile
  aws-toolkit`; export `AWS_PROFILE=aws-toolkit` if needed).
- An operator access token: `GALAXY_DEMO_ADMIN_TOKEN` env var or
  `--admin-token` (the delivered admin user — `adminFullAccess` covers every
  hub operation).
- The demo is **idempotent across runs**: the legs unregister the consumer's
  existing registration before registering their own, so a previous run's
  state never breaks a re-run. No cleanup needed between runs.

Run it:

```bash
uv run --with boto3 python scripts/demo-event-hub.py
```

## Steps and expected results

### 1. Register with an `eventType` filter — the m-0082 case (0:45)

The script calls `POST /tmf-api/event/v4/hub` with the operator token,
`callback=sqs:demo-consumer` and a query filtered on the **event type**
(`eventType=ProductOrderStateChangeEvent` — the shape that silently missed in
dev), with a fresh `Idempotency-Key`.

**Expected:** `✓ registered listener <id> (delivery verified active)` — a 201.
The 201 now *means* something: before it was sent, the hub verified the rule
`ENABLED` on the bus (stage A) and observed a synthetic canary of this
registration's own on the shared probe queue (stage B), then swapped the rule
target to the consumer queue. Talking point: registration takes a couple of
seconds now — that latency is the delivery proof. If the rule cannot be
verified within the bounded window (default 20 s), the registration fails with
a TMF-shaped `503` (`DeliveryActivationTimeout` / `DeliveryPolicyNotApplied`),
leaves no active registration and no rule behind, and does **not** consume the
`Idempotency-Key` — the client retry converges.

### 2. Publish immediately → delivered (0:45)

The script invokes the demo publisher via IAM-authenticated `aws lambda
invoke` (**no function URL exists** — the internal Lambdas are not public
endpoints) with a matching event type, **immediately after** the 201.

**Expected:** `✓ published event <eventId> via the hub boundary as
urn:galaxy:demo`, then `✓ consumer processed event <eventId> (delivery
confirmed via consumer logs)` — the script polls the consumer's CloudWatch
Logs for the `demo event processed` line. This is the exact sequence that
silently missed in dev: an `eventType`-filtered listener receiving a matching
event published right after acknowledgment. The guarantee is structural — the
canary proved the rule matches field-for-field before the 201.

### 3. Unregister → the bus carries no leftover rule (0:45)

The script calls `DELETE /hub/{id}` for the registration, then checks the bus
directly with `aws events describe-rule --name galaxy-eventhub-demo-consumer`.

**Expected:** `✓ unregistered listener <id>` (204), then `✓ no delivery rule
left on the bus (ResourceNotFoundException)` — the rule is **gone, not
disabled**. Talking point: unregistration used to leave a disabled rule behind
(four had to be cleaned by hand in an earlier change); now the rule is removed,
the hub-owned queues go with it, and the sweeper's per-minute reconciliation
deletes any orphaned `galaxy-eventhub-*` rule that somehow outlives its
registration (tagged `owner=event-hub`, no active row — foreign rules are
never touched).

### 4. Re-register with a different query → delivered (0:45)

The script registers the **same consumer** again with a **different** query
(`eventType=ProductSpecificationStateChangeEvent` — the deterministic rule
name is free because step 3 removed the old rule) and publishes a matching
event of the new type.

**Expected:** `✓ re-registered listener <id> (different query)` (201), then
`✓ consumer processed event <eventId> (new query delivers)` — the new query
delivers; the old one no longer matches anything on the bus. Talking point:
replace = unregister + register is the only way to change a listener's query
(there is no `PATCH`), and it now converges cleanly instead of colliding with
a leftover disabled rule.

### 5. Root test suite collects clean (0:30)

The proposal's demo story closes with the repo-hygiene fix (board m-0066
remainder): a bare `uv run pytest` from the repository root, where it
previously failed at collection with 31 errors.

**Expected (run from the repo root):**

```bash
uv run pytest --collect-only -q
```

`✓ all tests collected, 0 collection errors` (1845+ at the time of writing;
the count grows with the platform) — the root dev group now
provides the workspace members' dependencies and every test module has a
globally unique basename. Per-workspace runs
(`uv run pytest services/<c>/tests`) are unchanged. *(Acceptance is zero
collection errors per the factory arbitration on board m-0309; the
combined-run failures from the pre-existing auth-fake interference are board
m-0200, tracked separately.)*

**Expected ending:** the script's completion line, exit 0.

## Talking points

- **No silent misses on the event backbone:** every later component, the plan
  coordinator and every consumer rides on these guarantees — a registration is
  only acknowledged when the bus has been proven to deliver to it, and a
  failed registration fails loud (TMF-shaped 503) and leaves nothing behind.
- **TMF standards:** same operations, same shapes, same TMF630 conventions
  (`Idempotency-Key`, TMF `Error` bodies) — the fix is behavioral, not a new
  surface; the contract's `503` examples document the two new reasons
  (`DeliveryActivationTimeout`, `DeliveryPolicyNotApplied`), Schemathesis-
  verified.
- **Clean lifecycle, no orphans:** unregister removes the hub-owned rule; the
  sweeper reconciles residual orphans on its existing 1-minute schedule
  (`OrphanRulesDeleted` metric) — no new service, no cleanup scripts.
- **The canary is safe by construction:** synthesized from validated query
  values only (never string-concatenated), in the `galaxy.eventhub.canary.*`
  namespace, carrying a subscription-id marker and no PII or secrets; it is
  observed only on the hub-owned probe queue and never reaches a consumer
  queue (the demo consumer skips `detail.canary` messages before the dedupe
  claim).
- **Fail-closed throughout:** the 503 propagates through the idempotency
  gateway as an exception, so the key is not consumed and the retry converges —
  the same compensation pattern the delivered hub uses.

## Cleanup (after the demo)

None required — the legs leave the consumer unregistered with no rule on the
bus (the re-registered listener from step 4 can be unregistered with the same
`DELETE` call if a pristine environment is wanted; the probe queue drains
itself within its 300 s retention). Full environment teardown, including the
hub's runtime-created queues/rules and the shared probe queue:
`docs/runbooks/deploy-dev.md` §5 (event-hub teardown).

---

*Status note: the fix-story legs extend `scripts/demo-event-hub.py` in deploy
task 8.2 (`python -m py_compile` + `--help` dry run verified there); the full
run against dev happens in task 8.3, which records the demo transcript in
`factory/deploy-report.md`. This doc was written against the design's demo
story (proposal › Demo story; design › Migration Plan) and the extended
script must match it.*