# ADR-0008: Simulators deploy as standalone external-system units with ephemeral DynamoDB run state

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-cpq-simulator, HLD stage)
- **Change:** add-cpq-simulator
- **Applies to:** `simulators/cpq` now; sets the pattern for the fulfillment
  simulators (change 8, `add-fulfillment-simulators`) and the integration-hub
  swap demo (change 7)

## Context

The order-walking-skeleton roadmap delivers the CPQ simulator as change 3 and
the Cosmos/OSO/NRM/inventory simulators as change 8. The integration-hub
pattern (`.opencode/skills/galaxy-integration-hub`) already decides two things:
simulators are **deployed like real systems, with their own API endpoint**, so
a registry entry can point at one by URL and the simulator→live swap is
configuration, not code; and their control API lives under `/_sim/*` with
admin-only protection.

What is not yet decided — and must be, before the first simulator is built —
is the simulator's **internal** shape:

1. **Where run state lives.** Simulators hold ephemeral state: config
   (scenario, seed, latency, failure rate, retry policy, target), seeded data
   (order templates; later: fulfillment work items), and run records
   (submission history; later: callback-delivery logs). This state is
   disposable ("for the duration of the run"), resettable, and read by nobody
   but the simulator itself. AGENTS.md §5 puts domain data in Aurora DSQL and
   TTL key-value state in DynamoDB, but does not say which side simulator run
   state falls on.
2. **How a simulator whose target component does not exist yet is tested.**
   Change 3 (CPQ simulator) has no roadmap dependency on change 4
   (product-ordering), yet its scenarios — idempotent duplicate, TMF 400
   rejection, retry with the same key — are only observable against *some*
   contract-conformant receiver.
3. **How a simulator authenticates outbound.** The CPQ simulator submits to
   product-ordering with a machine credential; ADR-0003/0004 provision M2M
   clients for *publishing components* via the ComponentIdentities registry
   stack, but not for external-system simulators acting as clients.

Getting these wrong is costly later: change 8 will build four more simulators,
and an ad-hoc per-simulator choice would multiply inconsistencies.

## Decision

1. **Standalone deployable unit.** Each simulator is its own CDK stack with
   its own API Gateway HTTP API and router Lambda(s), deployed like a real
   external system and reachable by URL. The control API lives under
   `/_sim/<system>` and is admin-protected (handler-side Cognito JWT + the
   delivered `admin` role; no new role, no new Cedar policy).
2. **Ephemeral run state in a simulator-owned DynamoDB single table**,
   on-demand with TTL: config, seeded data (templates / scenario scripts) and
   run records (submissions; later work items) as items, with a time-ordered
   GSI for paginated collections. Reset = delete-and-reseed. Rationale: the
   state is disposable, nobody else reads it, no migrations or OCC are needed,
   and idle cost stays at $0 (AGENTS.md §5's TTL key-value category).
3. **Contract-conformant stub receiver when the target component is not yet
   delivered.** The target of a simulator's outbound calls is runtime
   configuration, never deploy-time wiring. Until the real target exists, a
   minimal, deployable stub implementing the target's *published baseline
   contract* stands in (for CPQ: idempotent accept on `Idempotency-Key` +
   `externalId`, TMF-shaped 400 validation, 201 `acknowledged`, plus the async
   channel recorder). When the real component lands, the target config is
   repointed — no simulator change.
4. **Dedicated M2M identity for outbound calls, provisioned by the
   ComponentIdentities registry stack** (extending ADR-0003/0004, which
   provisioned publishing components, to external-system simulators acting as
   clients): one confidential client per simulator, secret written straight to
   Secrets Manager, token fetched at call time. The shared `galaxy-dev-m2m`
   client is not reused.

## Consequences

- **Positive:**
  - The simulator→live swap (and the change-7 registry swap) stays
    configuration-only, which is the showcase's core claim.
  - Change 8 can build four more simulators by repeating this shape; the
    run-state table, control-API convention and stub pattern are already
    proven.
  - Change 3 ships and demos without waiting for change 4, preserving the
    roadmap's dependency order.
  - No DSQL migrations, no OCC, no hourly-charged resource; idle cost ≈ $0.
- **Negative / accepted:**
  - Simulator state is not queryable by other components — deliberate: run
    state is not platform domain data, and projections fed by events remain
    the only cross-component read model (AGENTS.md §2.2 rule 7).
  - One more Secrets Manager secret per simulator (~$0.40/month each) — the
    accepted ADR-0003 category.
  - The stub receiver is throwaway infrastructure; it must be retired (or kept
    clearly test-scoped) when the real target lands, or it becomes drift.

## Alternatives

- **Aurora DSQL for simulator run state.** Rejected: DSQL is the platform's
  domain store; its migration + custom-resource machinery and OCC model are
  overkill for disposable, single-reader, resettable state, and it would put
  non-domain data in the cluster every domain component shares.
- **Hosting simulator control APIs inside existing stacks (e.g.
  integration-hub).** Rejected: it breaks the "simulator is an external
  system with its own URL" boundary that the live-onboarding demo depends on,
  and couples simulator deploys to platform-component deploys.
- **Waiting for product-ordering before building the CPQ simulator.**
  Rejected: breaks the roadmap's dependency order (change 3 has no dependency)
  and stalls the initiative's critical path.
- **Reusing the shared `galaxy-dev-m2m` client for simulator outbound calls.**
  Rejected: it blurs the external-system boundary, and change 7's registry
  wants a per-system credential shape; the ComponentIdentities registry makes
  per-simulator clients cheap and consistent with ADR-0003/0004.
- **Simulator run state in S3.** Rejected: not queryable, no per-record
  semantics, and pagination/reset would be hand-rolled.