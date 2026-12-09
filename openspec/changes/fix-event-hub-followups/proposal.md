# Proposal

## Why

Two delivered-behavior defects on the event backbone need fixing before the rest of the full-platform roadmap builds on it. First (board m-0082): a listener registered with an `eventType` query filter silently missed a matching event in dev — the delivery rule was created and enabled but did not match an event published 0.44 s later, while a `component=`-filtered rule on the same bus delivered it immediately; and unregistration only *disables* the hub's bus rule, leaving orphaned disabled rules accumulating on the bus (four had to be cleaned up by hand during add-product-catalog, board m-0093). A silent-miss failure mode on the event backbone is unacceptable for the showcase: every later component, coordinator and consumer rides on these guarantees. Second (board m-0066): a bare `uv run pytest` from the repository root still fails collection — the original `infra/cdk.out` recursion cause was fixed (root `testpaths`/`norecursedirs`, commit 4adda49), but the root environment lacks the workspace members' dependencies and test-module name collisions remain (31 collection errors verified), so the documented "run the full test suite" instruction is still broken for every agent and developer.

## What Changes

- **Event-hub: registration is acknowledged only when delivery is active (m-0082).** A listener registration returns 201 only after its delivery rule has been verified active on the bus, so every event published after acknowledgment is delivered to listeners whose filter matches it — including `eventType`-filtered listeners, the case that silently missed an event in dev. If the rule cannot be verified active within a bounded activation window, the registration fails with a TMF-shaped 503 error and leaves no active registration and no rule behind (compensated). This is a fix to the delivered `event-hub` capability's registration requirement; no new capability.
- **Event-hub: unregistration removes the hub-owned delivery rule (m-0082).** Unregistration (`DELETE /hub/{id}`) stops delivery immediately (unchanged) and then *removes* the hub-owned delivery rule from the bus instead of leaving it disabled, so no orphaned rules accumulate. Re-registration by the same consumer afterwards succeeds, including with a different query (the removed rule no longer blocks the deterministic rule name). Pre-provisioned resources remain owned by their owning stack, per the existing ownership rule.
- **Repo test hygiene: bare root `uv run pytest` works (m-0066 remainder).** Make a bare `uv run pytest` from the repository root collect and run the full test suite with zero collection errors: the root test environment must provide the workspace members' dependencies (e.g. `galaxy_common`, `psycopg`, `pydantic`), cross-service test helper shadowing (e.g. `fakedb` resolved from the wrong service's tests) and duplicate test-module basenames must be resolved. Per-workspace runs (`uv run pytest services/<c>/tests`) keep working unchanged. This is tooling/hygiene only — no observable platform behavior changes, so no capability spec (roadmap assumption: hygiene changes carry specs only where behavior changes).

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `event-hub`: the delivered registration requirement ("TMF688 hub and listener registration") gains two observable guarantees — acknowledgment only after the delivery rule is verified active (no silent misses for `eventType`-filtered listeners), and unregistration removes the hub-owned delivery rule (no orphaned rules; clean re-registration with a different query). A new requirement states the activation-acknowledgment contract including its bounded-window failure outcome.

## Impact

- **TMF APIs:** TMF688 (Event Management) — hub registration and unregistration semantics only; the resource shapes, endpoints and error model are unchanged. Component: `event-hub`.
- **Contracts:** no expected change to `contracts/openapi/event-hub.yaml` (same operations, same request/response shapes; the guarantees are behavioral) and no AsyncAPI change (no new events). If the design finds a contract-visible consequence, it must say so here.
- **Events:** none new; existing event flow gains the no-silent-miss guarantee.
- **Data:** no schema change; the subscription lifecycle rows are unchanged (retirement already recorded).
- **UIs:** none. **Agents/MCP tools:** none. **Simulators:** none.
- **Infrastructure:** no new resources; behavior of the existing per-registration bus rule changes (removed on unregistration instead of left disabled).
- **Repo tooling:** root test configuration/workspace dependency wiring for the Python workspace (dev-only; no runtime impact).

## Out of scope

- Root-causing the single observed dev miss beyond the activation guarantee (it may be bus eventual consistency; the spec fixes the observable outcome, not the mechanism — design may harden the rule pattern as well).
- HTTP (`https:`) callback delivery — still rejected, as in the delivered change.
- Hub lifecycle events (`EventSubscriptionCreateEvent` and siblings) — still out, as in the delivered change.
- Queue retention windows, DLQ policy, redrive behavior — unchanged.
- Any change to how consumers consume (idempotency, correlation) — unchanged.

## Assumptions

- The dev miss is treated as a delivery-rule activation race; the fix is the observable guarantee (acknowledge only when active), and the design is free to choose the mechanism (activation verification, pattern hardening, or both).
- Unregistration removes only hub-owned rules; a rule belonging to another owner is never touched (existing ownership rule, unchanged).
- The bounded activation window and the retry/compensation mechanics are design-stage decisions, not spec constraints; the spec only fixes the outcomes (201-when-active, 503-with-nothing-left-behind).
- The pytest remainder is dev tooling owned by the build agents; the per-workspace test convention stays the primary way tests are run in CI.
- Board m-0100 had scheduled m-0082 into change 7 (integration-hub); the roadmap (change 1) supersedes that — recorded as a board decision (m-0303).

## Demo story

A viewer registers a listener with an `eventType` filter (e.g. `eventType=ProductSpecificationStateChangeEvent`), immediately publishes a matching event, and sees it delivered — the exact case that silently missed in dev now works, because the registration is only acknowledged once delivery is active. The viewer then unregisters and shows the bus carries no leftover rule for that registration, and re-registers with a different query to show clean reuse. Finally, a bare `uv run pytest` from the repository root collects and runs the whole platform's test suite green, where it previously failed at collection.
