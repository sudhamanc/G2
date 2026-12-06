# Proposal

## Why

The walking skeleton (roadmap change 4, `add-product-ordering`) needs a CPQ that actually sends orders, and the showcase needs to prove the platform's order-intake edge works against a configurable, scriptable stand-in before any live system exists. Today nothing can submit a TMF622 order to Galaxy, so no ordering behavior can be demonstrated or tested. The CPQ simulator is the thinnest possible client: it submits multi-site enterprise orders with idempotency keys and scripted latency/failure scenarios, and it is the first delivered instance of the `simulators` capability.

## What Changes

- Add the **CPQ simulator** (`simulators/cpq`): a deployable stand-in for the sales CPQ system that submits **TMF622** `ProductOrder` resources to a configurable order-intake endpoint, over both **sync** (REST) and **async** (queue/event channel) delivery.
- Orders are **multi-site enterprise orders** (one `place` per site, `productOrderItem[]` with `action`, product references with characteristics, `relatedParty[]`, `billingAccount`, requested dates), built from **data-defined order templates** — the walking-skeleton product type "OTT Security + DIA bundle" — not hard-coded payloads.
- **Idempotent submission:** every submission carries a unique `externalId` and an `Idempotency-Key`; retries of a failed submission reuse the same key, and re-submission of the same order returns the original result from the target.
- **Scripted scenarios** selectable per run through a control API: `happy`, `invalid-payload` (target rejects with a TMF 400), `duplicate-submission`, `revision` (amend an in-flight order), `cancellation` (TMF622 cancel flow), `slow` (latency), `downstream-error` (target 5xx/timeout, simulator retries per policy). Scenarios are **deterministic under a fixed seed**.
- **Configurable behavior without redeployment:** scenario, latency, failure rate, retry policy and target endpoint are changed through the control API and take effect for subsequent submissions.
- **Admin-protected control API** (`/_sim/cpq/*`): scenario selection, config, submission triggering, submission history, reset and seed. Unauthenticated calls get 401, non-admins 403, both TMF-shaped errors.
- **Submission history:** every submission is recorded (externalId, scenario, channel, request, response status, returned order id, attempt count, timestamps) and retrievable by id and as a paginated collection; reset returns the simulator to its seeded state.
- **No BREAKING changes.** No existing component is modified; the simulator is additive.

## Capabilities

### New Capabilities
<!-- none: `simulators` exists as a planned baseline in openspec/specs -->

### Modified Capabilities
- `simulators`: planned baseline refined with delivered CPQ behavior — TMF622 order submission (sync + async), idempotent submission and duplicate handling, the CPQ scripted-scenario set, configurable latency/failure/retry without redeployment, admin-protected control API, submission history with reset/seed. The baseline's generic requirements (vendor-like APIs, callback-delay behavior, registry swap) stay untouched; they are refined by the fulfillment-simulator changes (roadmap change 8) and the integration-hub change (change 7).

## Impact

- **Component / folder:** new `simulators/cpq` (AGENTS.md §2.1 `simulators/*`). No service under `services/` is touched; product-ordering itself is change 4.
- **TMF APIs:** TMF622 v5 as a **client** — `ProductOrder` create (sync and async), `cancelProductOrder` for the cancellation scenario, revision (supplement) orders referencing an in-flight order. TMF630 conventions apply to the simulator's own control API (paging headers, TMF `Error` schema, `Idempotency-Key`).
- **Contracts:** new `contracts/openapi/simulators/cpq.yaml` (control API + submission-history resources, TMF630-style). No AsyncAPI contract: the simulator emits no events.
- **Events:** none emitted by the simulator — it is an external client. The downstream `ProductOrderCreateEvent` / `ProductOrderStateChangeEvent` are emitted by product-ordering (change 4), not here.
- **Data:** a submission-history store for the simulator (design decides the store; behavior is specified as retrievable records). No changes to platform domain tables.
- **Roles / authz:** the control API requires the existing `admin` role from `identity-access`; no new role is introduced. Submissions to the target endpoint use a configured machine credential.
- **UIs / agents / MCP / simulators:** no Studio UI, no agent, no MCP tools in this change. Delivers the first simulator; Cosmos, OSO, NRM and inventory simulators remain for change 8 and later initiatives.
- **Deployment:** the simulator deploys as its own unit with its own API endpoint (like a real system), so a future registry entry can point at it by URL; registering it in the integration hub is change 7.
- **Downstream:** unblocks `add-product-ordering` (change 4), which is built to receive what this simulator sends.

## Out of scope

- Cosmos, OSO, NRM and inventory simulators (change 8 and later).
- The order-intake endpoint itself (product-ordering, change 4); this change only sends to it.
- Integration-hub registration of the CPQ system, mappings and live-CPQ onboarding (change 7).
- Studio UI screens for simulator control; the control API is driven by scripts/tests in this change.
- ADK agents and MCP tools for the simulator.
- PONR-aware cancellation semantics inside the simulator: the simulator only *sends* the TMF622 cancellation; whether cancellation succeeds before or after PONR is product-ordering/orchestration behavior.
- Order templates beyond the walking-skeleton product type, and catalog-aware template generation.

## Assumptions

- The order-intake endpoint is **configurable**. Until `add-product-ordering` (change 4) is delivered, integration tests target a contract-conformant stub receiver; change 9 (demo wiring) points the simulator at the real product-ordering endpoint. The simulator's own behavior is fully testable without product-ordering existing.
- The simulator authenticates to the target with a configured machine credential (client-credentials style); in dev a test credential is provisioned. Token handling is configuration, not spec behavior.
- Control-API protection reuses the existing `admin` role; no new role or policy shape is introduced.
- Scenario determinism means: the same seed plus the same scenario selection produces the same outcome pattern (which sites succeed, which calls fail, latencies) on replay.
- Failure-rate retries reuse the same `externalId` and `Idempotency-Key` as the failed attempt, so a target that deduplicates sees exactly one order.
- Latency and failure-rate values are per-simulator configuration; the retry policy (max attempts, backoff) is part of the same configuration.
- Order templates are data (stored with the simulator), so new order shapes need configuration, not code — consistent with the platform's catalog-driven principle.
- The simulator is deployed like a real system with its own API endpoint; cost stays near zero when idle (scale-to-zero).

## Demo story

A viewer triggers the CPQ simulator's control API: scenario `happy`, submit a three-site "OTT Security + DIA" order — the submission history shows the request, the target's 201 and the returned order id. Switching the scenario live to `duplicate-submission` and submitting again shows the original result returned with no second order; switching to `invalid-payload` shows a TMF-shaped 400 naming the offending item. Setting failure rate to 100% with retries shows the simulator retrying with the same idempotency key and recording every attempt — all without a redeployment, proving the order-intake edge is scriptable and idempotent before any real CPQ exists.