# ADR-0013: Registration is acknowledged only when delivery is verified active (canary probe)

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: fix-event-hub-followups)
- **Change:** fix-event-hub-followups

## Context

A dev integration run (board m-0082) registered a listener with an
`eventType` query filter; its bus rule was `ENABLED` with the correct derived
pattern, matched a rule-activation probe, and then **silently missed** a
matching event published 0.44 s later (no error anywhere; a `component=`-filtered
rule on the same bus delivered the same event immediately). The delivered
registration flow (ADR-0002) acknowledges with `201` as soon as the queue, DLQ
and rule are created — it never verifies that delivery actually works, so a
rule that exists but does not match produces a silent-miss failure mode on the
event backbone. The `fix-event-hub-followups` spec delta fixes the observable
outcome: a registration is acknowledged (`201`) **only after** its delivery rule
has been verified active on the bus, and a registration that cannot be verified
within a bounded activation window fails with a TMF-shaped `503` leaving no
active registration and no rule behind. The mechanism is a design decision
(proposal assumption); the single dev observation cannot be root-caused further
(bus eventual consistency is the leading hypothesis) and root-causing it is out
of scope.

## Decision

Registration verification is a **bounded, two-stage activation check** performed
synchronously inside the registration handler, before the `201`:

1. **Provision as today** (queue + DLQ + rule), except the rule is created
   targeting **only a shared probe queue** (hub-owned, CDK-provisioned, short
   retention) instead of the consumer queue.
2. **Rule-state check:** poll `DescribeRule` until `State = ENABLED`
   (bounded; short backoff).
3. **End-to-end canary:** publish a synthetic canary event whose
   `detail-type`/`source`/`resources`/`detail.orderid` match the derived rule
   pattern (marker = the subscription id; no PII, no secrets), then poll the
   probe queue until the canary arrives (bounded).
4. **Target swap:** add the consumer queue as the rule's target, then remove
   the probe target. Verify the consumer queue's EventBridge delivery policy is
   present (read-back of the policy set during provisioning).
5. Persist the provisioning record and acknowledge with `201`.

On any timeout or failure inside the bounded window the registration
**compensates**: `DeleteRule`, delete hub-owned queues (best effort), retire the
row (frees the one-active-per-consumer guard), and return a TMF-shaped `503`
(`DOWNSTREAM_UNAVAILABLE`, non-empty `code`/`reason`, e.g.
`DeliveryActivationTimeout`). The idempotency key is not consumed, so a client
retry with the same key converges (deterministic rule/queue names).

The canary targets the probe queue **first** so it can never pollute a real
consumer's stream; events published during the verification window are
pre-acknowledgment and outside the no-silent-miss guarantee (which covers events
published **after** acknowledgment).

## Consequences

### Positive

- The `201` now means something: rule exists, is `ENABLED`, its pattern matches
  a real event end to end, and its target is reachable — the exact failure class
  of m-0082 (ENABLED rule, silent miss) cannot be acknowledged as healthy.
- Failed registrations leave nothing behind (no active row, no rule), and the
  failure is loud (`503`) instead of silent.
- The demo story ("register with an `eventType` filter, immediately publish a
  matching event, see it delivered") becomes reliable by construction.

### Negative / trade-offs

- Registration latency rises from p95 < 500 ms to seconds (canary round trip is
  typically ~1–2 s; bounded window sized by the technical designer, constrained
  by the API Gateway HTTP API 30 s integration timeout).
- One new (small) CDK-provisioned resource: the shared probe queue. The
  proposal's Impact section estimated "no new resources"; this is a mechanism
  detail inside the decided topology, not a new service or stack (raised on the
  board for product-analyst's record).
- The canary proves point-in-time matching at acknowledgment. A later bus-side
  flake (the unexplained m-0082 anomaly) is a bus availability issue, not a
  registration defect; no registration-time mechanism can prevent it, and
  root-causing it is out of scope per the proposal.

## Alternatives considered

- **`DescribeRule` state polling only.** Rejected: the dev miss happened on a
  rule that was already `ENABLED` with the correct pattern — rule state cannot
  prove matching, so this mechanism would have acknowledged the very
  registration that silently missed.
- **Canary delivered to the consumer queue (rule keeps its consumer target
  throughout).** Rejected: the canary would land in real consumers' queues and
  be processed as a real event (consumers do not know about canaries).
- **Asynchronous acknowledgment (`201` with `state: acknowledged`, activation
  verified by a background job).** Rejected: the spec fixes a synchronous
  outcome (`201` when active, `503` otherwise); an async ack would deliver the
  failure after the consumer already believed it was registered.
- **EventBridge rule metrics (`MatchedEvents`) as the verification signal.**
  Rejected: metrics are delayed (minutes) and require enabling rule metrics;
  incompatible with a bounded, synchronous window.