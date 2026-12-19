# ADR-0021: Fulfillment-simulator callbacks are delivered by a delayed-due-time two-lane mechanism, not inline

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-fulfillment-simulators, HLD stage)
- **Change:** add-fulfillment-simulators
- **Applies to:** `simulators/cosmos` and `simulators/oso` now; any future
  simulator whose target system reports completion asynchronously after an
  operator-configurable delay.

## Context

The NRM simulator (delivered, `add-nrm-simulator-and-billing-bridge` §9)
delivers its confirmation **inline**: the accept invocation sleeps
`callbackDelayMs`, signs and POSTs the callback, then returns `201`. That
works while the delay stays below the function timeout (CR-SIM-02 bounded it
at < 300 s) and the hub closes the early-callback race (the correlation row
is registered **before** the invoke response is returned, and a callback that
beats registration is stored and later adopted — `ADOPT_AUDIT`, integration-
hub design §4.3).

The fulfillment simulators get a harder requirement (`add-fulfillment-simulators`
specs, "Completion is reported by signed callbacks"): **the callback delay must
be configurable without bound, including delays longer than the platform's
callback timeout**, so the polling fallback is exercisable — and the simulator
must "eventually deliver the callback late" while the work counts as completed
exactly once. Plan-item callback waits are keyed to pattern-step
`jeopardyAfter`/`timeout` values that can be hours; an inline sleep cannot
express that (Lambda timeout, API Gateway 29 s integration limit), and holding
the accept request open would also break the hub's read-timeout classification
for every other scenario.

The delivery mechanism therefore has to be decoupled from the accept request,
support arbitrary delays, survive simulator restarts, stay idempotent (the hub
resolves the wait exactly once; a redelivered callback must be a no-op), and
honor a mid-run `callbackUrl` repoint for callbacks not yet delivered.

## Decision

Deliver callbacks with a **delayed-due-time two-lane mechanism**, per
simulator:

1. **At accept**, the simulator computes the work's deterministic outcome plan
   (planned status transitions, final outcome, `callbackDueAt` = planned
   completion + configured `callbackDelayMs`) and persists it — the accept
   response returns immediately with the external reference; nothing is
   delivered inline.
2. **Fast lane (sub-minute precision):** if `callbackDueAt` is ≤ 15 minutes
   out (the SQS `DelaySeconds` ceiling), the accept invocation enqueues a
   delayed message `{workId}` on the simulator's callback-lane SQS queue. A
   dispatcher consumer (Lambda, SQS event source) delivers the due callback
   when the message surfaces. SQS gives ~second-level precision at demo cost.
3. **Backstop lane (arbitrary delays, guaranteed eventual delivery):** an
   EventBridge Scheduler rule (`rate(1 minute)`, target = the dispatcher by
   function ARN directly — the m-0330 pattern) scans for work items whose
   callback is due and undelivered and delivers them: delays beyond 15
   minutes, enqueue losses, and redelivery exhaustion are all covered. The
   backstop is the authoritative guarantee behind the spec's "eventually".
4. **Delivery is idempotent and config-live:** the dispatcher loads the
   **current** config at delivery time (a mid-run `callbackUrl` repoint
   applies to every undelivered callback), signs the **vendor work resource
   body** (the same shape the status endpoint returns — the hub's
   `externalRefPath`/`responseMapping` rule, NRM design D5a item 3) with
   `X-Galaxy-Signature` = HMAC-SHA256 over `"<timestamp>.<raw body>"` using
   the registry entry's callback secret from the hub-managed namespace, and
   marks delivery with a conditional state guard so redelivery and
   fast-lane/backstop overlap are no-ops. Attempts are bounded and the
   delivery result (attempts, last outcome, timestamps) is recorded on the
   work record. A hub outage at delivery degrades to recorded failure — the
   poll path is unaffected because **status is materialized on read** from the
   persisted outcome plan, independent of any delivery lane.

Both lanes target the **same** dispatcher function (two triggers, one delivery
path), so there is one implementation of signing, guards and recording.

## Consequences

- **Positive:**
  - Callback delays are expressible without bound — the spec's
    "longer than the platform's callback timeout" requirement holds for any
    configured value, not just sub-300 s ones.
  - The happy path stays demo-snappy (~1 s after due via the fast lane) while
    correctness never depends on either lane: status/poll reads are pure
    functions of the persisted outcome plan, and the hub's `ADOPT_AUDIT`
    closes the early-callback race in both directions.
  - Restart-safe and repoint-safe by construction (state in DynamoDB, config
    read at delivery time); no per-work one-shot schedule lifecycle to manage.
  - Cost ≈ $0 idle: usage-based Lambda/SQS/DynamoDB; the Scheduler rate rule
    is ~43,000 invocations/month per simulator, inside EventBridge Scheduler's
    14M-free invocations/month; no hourly-charged service.
- **Negative / accepted:**
  - One queue + DLQ + dual-trigger function per simulator instead of the NRM
    simulator's single inline path — more moving parts, bought with unbounded
    delays and a guaranteed backstop. The shared fulfillment-core package
    (change design D1) keeps the two simulators from duplicating it.
  - Backstop granularity is 1 minute; a callback due between ticks waits for
    the next. The spec promises eventual delivery, not sub-minute delivery,
    and the fast lane covers the demo's short delays.
  - Two more SQS queues + DLQs and two more Scheduler rules in the account —
    all free-plan, usage-based, tagged, `cdk destroy`-able.

## Alternatives

- **Inline delivery after sleep (the NRM pattern, extended).** Rejected:
  bounded by the Lambda timeout and the API Gateway 29 s integration limit, so
  it cannot express delays longer than the platform's callback timeout — the
  exact requirement of this change. Keeping it would have needed the backstop
  anyway, i.e. both mechanisms with the worse one first.
- **One-shot EventBridge Scheduler schedule per work item (FireTime =
  `callbackDueAt`, auto-delete).** Rejected: second-level precision like the
  fast lane but with per-work schedule lifecycle management (creation,
  auto-disable, cleanup on reset), more API-call churn, and it still needs a
  scan for schedules whose target failed — the backstop scan exists either
  way, so the one-shot lane adds machinery without removing any.
- **Backstop-only (`rate(1 minute)` dispatcher, no SQS lane).** Viable and the
  fallback if the LLD finds the lane's bundling/complexity unacceptable: the
  spec is satisfied (eventual delivery, arbitrary delays), at the cost of
  up-to-60 s callback latency on the happy path — visible in Act 3's "light up
  the live plan graph as each item completes" pacing.
- **Lambda Durable Functions per work item with `wait_for_callback`-style
  timers.** Rejected: work items are seconds-to-minutes in the demo and the
  durability guarantee belongs to the platform (orchestration owns plan-item
  durability); a durable execution per simulated work item would mirror the
  platform's own machinery inside its fake and add per-execution cost.
- **Delivering from the accept invocation via a detached async invoke
  (fire-and-forget `Lambda Invoke` with its own timer).** Rejected: no delay
  primitive (the invoked function would still have to sleep within its own
  timeout), no retry/backstop semantics, and the delivery state would be
  harder to guard idempotently than the queue + conditional-mark design.