# ADR-0034: Scheduling defaults (default lead time, at-risk window) are one shared runtime SSM parameter

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-four-date-model, HLD stage)
- **Change:** add-four-date-model
- **Applies to:** `orchestration`, `project-management` (both read the same parameter)

## Context

The change makes two platform values configurable **without a deployment**:

- the **platform default lead time** — the SLA fallback base until a committed date is set, shipped at **14 days** and changeable by operations (a positive number of days);
- the **at-risk window** — 0 by default (disabled, strict `forecast > SLA basis` per the human decision of 2026-12-26), or N > 0 days to also mark items whose forecast lies within N days before the SLA basis as At-Risk.

Both `orchestration` (plan items, derived status, at-risk events) and `project-management` (site services, milestones, derived status) evaluate these rules and therefore must see the **same** values; two independently configured copies would let the same order read At-Risk in one component and On Track in the other.

AGENTS.md §8.5 puts configuration in environment variables and SSM; the platform has no always-on config service and no hourly-charged resource is allowed (§7). The delivered precedent (ADR-0023) is one SSM JSON parameter seeded create-once by a custom resource, read with a short in-memory TTL so a change takes effect with no deploy.

## Decision

1. **One platform-level SSM parameter per environment** — `/galaxy/<env>/platform/scheduling-defaults`, a JSON document `{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`, seeded **once** (create-only) by a custom resource; a CDK-managed value is not used so the parameter is not drifted back on redeploy.
2. **Read by both owning components** with a short in-memory TTL cache (≤ 30 s) and a scoped `ssm:GetParameter` grant on the deterministic ARN. Values are validated (lead time: integer 1..365; window: integer 0..365); a missing, unreadable or invalid value falls back to the shipped defaults (14, 0) and logs a warning metric.
3. **Snapshot the lead time, evaluate the window live.** The resolved lead time is snapshotted per plan (`orchestration_plan.lead_time_days`) and per project order (`project_order.lead_time_days`) so a configuration change never alters an in-flight order's fallback date; the at-risk window is read at each evaluation so changing it takes effect on the next evaluation (≤ one sweep interval).
4. **No new secret and no new credential** — SSM standard parameters are free tier; the roles already exist.

## Consequences

- **Positive:** both components share one value with no deploy; in-flight orders are immune to a lead-time change (required by the spec scenario); the at-risk window can be widened, reset to 0, or exercised for a demo without a deploy; idle cost stays at zero; validation and the shipped-default fallback keep a bad or missing value harmless.
- **Negative / risk:** an SSM outage can delay a restriction (window widened on purpose) beyond the TTL while warm environments serve last-known-good — the ADR-0023 one-directional caveat; the parameter is twice-consumed and two execution roles must keep their grants (tested by IAM assertions); changing the value is an operator action through SSM, not a Studio screen in this change.
- **Neutral:** no contract, schema or domain-data change; per-product lead time authoring is roadmap #2 and will layer on the same resolution point.

## Alternatives considered

- **Environment variables set at CDK deploy** — rejected: changing a value requires a redeploy, contradicting "changeable without deployment".
- **A DSQL configuration table** — rejected: it is operational configuration, not domain data (§8.5); it would add a read path, a cache-invalidation question and per-component ownership ambiguity for no benefit.
- **A separate parameter per component** — rejected: two values can drift and make orchestration and project-management disagree about the same order's status.
- **AWS AppConfig / DynamoDB config table** — rejected: another service or table for one small JSON document; SSM is already used by the platform and is free.
- **Compile-time defaults only** — rejected: the human decision and the spec scenarios require a runtime change with no deployment.
