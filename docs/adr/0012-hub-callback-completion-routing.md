# ADR-0012: Hub callback completion routing — one correlation store, two completion mechanisms, exactly once

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: add-integration-hub, HLD stage)
- **Change:** add-integration-hub
- **Applies to:** `services/integration-hub` now; change 6 (orchestration)
  reuses the durable completion primitive

## Context

External systems complete work asynchronously: after the hub's invoke returns
`accepted` with an external ref, the system later POSTs a signed callback to
the hub's receiver (`POST /callbacks/{systemId}`). The hub must then complete
the waiting work — and waiting work comes in two flavors:

1. **http-mode callers** (delivered: inventory-sync; plain Lambdas with their
   own reconciliation sweeper) wait by nothing at all — they expect the hub
   to POST the completion to their registered callback URL
   (`POST /callbacks/inventory-sync`, HMAC-verified, ADR-0011).
2. **durable callers** (change 6: orchestration plan items running as Lambda
   Durable Functions executions) wait via `wait_for_callback`; the wait is
   identified by a `callbackId` the caller passes on invoke, and the hub must
   complete it with `{kind: "result", ...}` (the same primitive the
   coordinator/Studio reuse for control commands).

The integration-hub skill fixes the correlation mechanism: a DynamoDB
`callback_correlation` table keyed `systemId#externalRef` (TTL) maps the
inbound callback to the waiting work. The spec requires: a valid callback
resolves **exactly one** wait; duplicates are acknowledged without side
effects; unknown or late refs are stored for audit with `202`; unauthenticated
callbacks are rejected. The hub emits no bus events (proposal), so completion
cannot ride the event backbone.

## Decision

**The hub owns one completion/correlation store and routes completions to two
mechanisms, with an exactly-once invariant per (systemId, externalRef).**

1. **The store.** A hub-owned DynamoDB table
   (`galaxy-hub-callback-correlation`, pk `systemId#externalRef`, TTL) holds,
   per external ref: the caller component, its completion mode
   (`durable` | `http`), the durable `callbackId` (if any), the mapped result,
   `confirmedAt`, and a `delivered` flag. Callers never touch the table
   directly — durable callers pass `callbackId` through invoke (ADR-0011),
   and the hub writes the row **before returning the invoke response** (the
   target only learns the external ref from that response, so the correlation
   exists before any callback can arrive).
2. **The inbound leg.** The callback receiver verifies the signature (registry
   callback secret, 5-minute replay window, constant-time comparison) or the
   OAuth bearer, validates the payload against the operation's response
   mapping, extracts the external ref (the operation's `externalRefPath`), and
   looks up the store:
   - **unknown/late ref** → store the completion for audit, answer `202`,
     resolve nothing;
   - **already completed** → `200` no-op (duplicate);
   - **matched** → mark completed `{result, confirmedAt}` and route (3).
3. **The completion mechanisms.**
   - `http` mode: a fast-path signed POST `{externalRef, confirmationId,
     result}` to the caller's registered URL (receiver secret), plus a
     scheduled **delivery sweeper** that retries undelivered completions with
     bounded backoff and then logs + emits a metric, leaving them for audit.
     This is AGENTS.md §2.4's outbox + immediate-publish + sweeper pattern
     applied inside the hub, without a bus.
   - `durable` mode: complete the Durable Functions wait identified by
     `callbackId` with `{kind: "result", ...}` (the SDK mechanics are change
     6's LLD; the hub's requirement is the primitive).
4. **Race close.** A late correlation registration (an invoke storing a
   correlation for a ref whose completion already arrived and was stored via
   the audit path) checks for a stored completion and completes immediately —
   so exactly-once holds regardless of arrival order. The LLD pins the exact
   check ordering.
5. **Caller registry.** A CDK-seeded DSQL table (`hub_caller`) maps each
   caller component → completion mode, callback URL and receiver-secret ARN;
   the hub resolves the delivery target from the authenticated caller's
   identity, never from a request-supplied URL.

## Consequences

### Positive

- **Exactly-once is structural:** the store's conditional write is the single
  completion point; duplicates, late callbacks and sweeper retries are all
  no-ops after the first.
- **Self-healing:** a missed http delivery is retried by the sweeper, and a
  caller that never receives it reconciles through its own poll path (poll
  returns `confirmed` from the store) — no completion is ever lost silently.
- **One primitive for two caller flavors:** change 6 reuses the durable
  completion (and the control-command path) without a second mechanism.
- **No new infrastructure:** one DynamoDB table + one Scheduler schedule; no
  queues, no bus events, idle cost ≈ $0.

### Negative / trade-offs

- Delivery latency for http-mode callers is fast-path-first but the sweeper
  adds up to one cadence (1 minute) of retry delay for failures. Accepted —
  callers reconcile via poll, and the showcase volumes are trivial.
- The correlation store holds mapped result payloads (with TTL). Accepted —
  business-confidential data, never logged in full, TTL-bounded; the
  alternative (store only refs and re-fetch) would double target calls.
- The `hub_caller` registry is deploy-time configuration: adding a caller
  means a seed entry + redeploy. Accepted — callers are platform components,
  not runtime data; a runtime caller registry would be an unauthenticated
  redirect surface.

## Alternatives considered

- **SQS delivery queue per caller** (hub → queue → caller consumer). Rejected:
  runtime queue provisioning per caller, more moving parts, and the same
  at-least-once semantics the sweeper already gives with one schedule.
- **Poll-only completion** (no callback delivery; callers poll until done).
  Rejected: breaks the callback promise of the spec and the demo, and adds
  latency equal to the poll cadence.
- **Bus-based completion** (publish a completion event; callers subscribe).
  Rejected: the proposal emits no events; it would also couple completion
  latency to bus delivery and add a consumer per caller.
- **Callers write the correlation row directly** (durable executions writing
  DynamoDB). Rejected: cross-component table ownership; the invoke-time
  `callbackId` keeps the write inside the hub and the table hub-owned.
