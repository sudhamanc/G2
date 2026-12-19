# ADR-0027: Catalog version expiry retirement via a per-component scheduled sweep that reuses the delivered lifecycle state-change events

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-catalog-effective-dates-and-promotion, HLD stage)
- **Change:** `add-catalog-effective-dates-and-promotion` (OM-CAT-13)

## Context

Effective dates (`validFrom`/`validTo`, roadmap row 21) require that an
`active` catalog version past its `validTo` is **retired by scheduled
maintenance without human action**, publishing the same state-change event a
manual retirement publishes. The delivered catalogs
(`add-product-catalog`, `add-service-catalog`) are purely request-driven: one
router Lambda per component, no scheduled jobs, no always-on compute.
AGENTS.md §7 forbids hourly-charged services without an ADR, and §2.2 warns
against long-lived executions for what is really a property of data — the
same reasoning ADR-0022 (deadline sweep, `add-notification-service`) applied
to task due dates.

## Decision

1. **One scheduled sweep per catalog component**, service-owned, following
   the ADR-0022 precedent: a dedicated sweep handler in the **same service
   bundle** (`product_catalog.sweep.handler`,
   `service_catalog.sweep.handler`), deployed as a small Lambda **inside the
   existing component stacks**, triggered by an **EventBridge Scheduler**
   schedule (flexible rate, default every 15 minutes, configurable via stack
   context). No new stack, no new HTTP API, no new bus or hub machinery.
2. **Each run is a bounded set-difference:** query versions that are
   `lifecycle_status = 'active'` with `valid_to IS NOT NULL AND valid_to <=
   now()` (typed `timestamptz` columns, async index — §8.4). For **each row,
   one small transaction**: a state-guarded conditional
   `UPDATE … SET lifecycle_status='retired' WHERE id=$1 AND
   lifecycle_status='active'` (a re-run or an overlapping run is a no-op —
   exactly one retirement and therefore **exactly one event** per version),
   the audit row (actor = the component, `actor_type='system'`, per the
   ADR-0021 audit-trail convention), and the outbox row reusing the
   **delivered** `ProductSpecificationStateChangeEvent` /
   `ServiceSpecificationStateChangeEvent` types. Publish after commit; the
   delivered hub sweeper recovers unpublished rows.
3. **service-catalog sweep guard:** a specification **referenced by an
   active decomposition rule version is not retired** (same-environment
   scope) — the run skips it, mirroring the delivered retire-while-referenced
   409 rule. product-catalog has no equivalent guard (orders may keep
   referencing retired versions; reference eligibility is #28's rule).
4. **Retirement never alters content.** Version rows keep characteristics,
   links, pattern references and effective dates, so in-flight orders and
   decompositions remain on the exact version content they started with.
5. **No on-demand trigger endpoint in this change.** Tests invoke the sweep
   function directly; the demo story does not require fast-forwarding an
   expiry. Adding an authorized ops trigger later is a small additive change
   (recorded as an open question, not a decision blocker).

## Consequences

- **Idle cost ≈ $0:** EventBridge Scheduler's free tier covers 14,000,000
  invocations/month (two 15-minute sweeps ≈ 5,760/month total — far inside
  it); the sweep Lambdas are usage-based and scale to zero; no hourly-charged
  service is introduced, so no §7 approval is needed.
- **Correctness rests on the state-guarded conditional update,** not on
  schedule timing: overlapping runs, restarts and a version retired manually
  in between all converge to one retirement and one event.
- **Expiry latency ≤ one schedule interval** (≤ 15 min by default). The spec
   scenarios say "the scheduled maintenance sweep runs", not "at the instant
   of expiry" — accepted.
- **Negative (accepted):** two more Lambdas + two schedules in the existing
  stacks (still the same component groups; CDK additions are additive); the
  sweep role needs DSQL-connect and hub-publish grants scoped like the API
  function's, minus auth-related grants (no inbound JWTs).

## Alternatives considered

- **A durable execution or timer per version** (wait until `validTo`).
  Rejected: §2.2's warning applies — executions for a data property; weeks of
  idle durable state per version to run one conditional UPDATE.
- **EventBridge Scheduler invoking the existing API endpoint over HTTP.**
  Rejected: drags the authoring auth path and the router into a scheduled
  path; a dedicated handler keeps auth surfaces clean (no JWT on a
  schedule-triggered invocation).
- **One shared cross-component sweeper Lambda.** Rejected: crosses §2.1
  component boundaries and couples both catalogs' release cycles; the
  service-owned pattern (ADR-0022) is the delivered precedent.
- **Retiring on read (lazy expiry when a version is fetched).** Rejected:
  the spec scenarios require the sweep to retire versions nobody reads, and
  a lazy path would make `lifecycleStatus` depend on read traffic.