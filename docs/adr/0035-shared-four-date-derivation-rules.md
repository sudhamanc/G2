# ADR-0035: One shared pure derivation module for four-date and derived-status rules

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-four-date-model, HLD stage)
- **Change:** add-four-date-model
- **Applies to:** `packages/py-common` (`galaxy_common`), used by `orchestration` and `project-management`

## Context

This change assigns the **same** date arithmetic and status precedence to two components:

- SLA basis (committed date when set, else acceptance date + resolved lead time) with its source;
- product forecast = max(acceptance date, effective completion of dependent products) + lead time;
- plan-item forecast = max(product forecast, effective completion of `depends_on` items), actual date on completion;
- site lead time = longest-path sum of product lead times over `reliesOn`/`dependsOn`;
- At-Risk = incomplete, not final, not Overdue, `forecast > basis` (or within the configured window);
- Overdue = basis date passed and work incomplete, never entered;
- derived-status precedence for plan items (`complete`, `notApplicable`, `overdue`, `atRisk`, `onTrack`) and for site services/milestones (`complete`, `cancelled`, `rejected`, `jeopardyHeld`, `overdue`, `atRisk`, `onTrack`).

`orchestration` evaluates these rules for plan items; `project-management` evaluates them for site services, sites and milestones so the portal shows consistent statuses even when it computes independently (its effective forecast may be overridden by a PM). If each service implemented the rules separately, a small divergence (the window boundary, the precedence of Overdue over At-Risk, an early completion clamping the forecast) would surface as one component saying `atRisk` and the other `onTrack` for the same order — a defect the specs forbid.

## Decision

A **pure module in `packages/py-common`** (`galaxy_common`, working name `scheduling`) holds the derivation rules as side-effect-free functions over plain dataclasses, with:

1. **No I/O and no ambient clock** — acceptance date, lead time, iteration timestamps, "now" and the at-risk window are passed in, so the same inputs always produce the same outputs and tests run on a fixed clock.
2. **Both components import it** rather than reimplementing. Orchestration evaluates the plan-scoped dependency graph in Python inside its transaction; project-management evaluates per order/flight on the events and sweep it consumes. Neither writes the other's tables.
3. **A shared fixture set** (validated in both services' test suites) covering SLA basis and fallback, strict default At-Risk, configured window, Overdue-not-At-Risk, final-state and cancellation exclusion, precedence, and site lead time over dependency edges.
4. **No new dependency and no deployment** — it is a Python package already shared by every service.

## Consequences

- **Positive:** the two components cannot disagree by construction; a rule change lands in one place with one fixture set; status derivation is deterministic and cheap; the spec's scenarios read directly as unit cases.
- **Negative / risk:** `galaxy_common` grows a domain-flavoured module (mitigated by keeping it pure and dependency-free); a rule change affects both components at once (intended — they must agree; covered by both test suites); the package version moves in lockstep with both services.
- **Neutral:** no DSQL, contract, event or IAM change; the existing `galaxy_common.db`/`events` conventions are untouched.

## Alternatives considered

- **Duplicate the rules in each service** — rejected: guarantees eventual drift and doubles the test burden for identical semantics.
- **One component computes and the other fetches or mirrors the values** — rejected: a synchronous cross-component dependency on the read path (latency, availability coupling) or a projection that can lag the source; the specs require each owner to expose derived values.
- **SQL-only derivation in each repository** — rejected: DSQL forbids indexing `jsonb` and makes the precedence/graph walk hard to express and to unit test on a fixed clock; the graph is small enough for Python.
