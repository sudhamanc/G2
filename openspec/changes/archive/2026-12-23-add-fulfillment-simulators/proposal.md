# Proposal

## Why

The order cannot walk the whole chain yet: decomposition produces service orders and the orchestration plan builds plan items, but nothing fulfills them — the Cosmos and OSO fulfillment simulators do not exist, so Act 3 of the demo (plan items executing as durable executions against simulated fulfillment systems, with callbacks and one deliberate failure recovered by saga compensation) has no target to call. The integration hub (change 7, delivered) can register and invoke a fulfillment system, but there is no vendor-like system behind the registry entry. These two simulators are the last missing leg of the walking skeleton's fulfillment edge.

## What Changes

- Add the **Cosmos simulator** (`simulators/cosmos`): a deployable stand-in for the in-house OTT-security and third-party fulfillment platform, exposing a **vendor-style API in its own resource shapes (not Galaxy TMF shapes)** with a published OpenAPI description (`contracts/openapi/simulators/cosmos.yaml`). It accepts fulfillment work requests (activation, termination, amend) referencing an order item and a site, returns an external work reference, tracks each work item's status through plausible transitions only, and keeps completed work retrievable for later status checks.
- Add the **OSO simulator** (`simulators/oso`): the same shape of stand-in for the connectivity fulfillment system (DIA, SD-WAN, broadband circuits), with its own vendor-style API and published description (`contracts/openapi/simulators/oso.yaml`).
- **Signed callbacks back to the hub:** on completion (or failure) of accepted work, each simulator delivers a callback to the configured callback endpoint, signed with the registry entry's HMAC callback secret exactly as the integration hub's callback receiver verifies it (timestamped signature, 5-minute replay window), carrying the external work reference and the correlation identifiers so the hub resolves exactly one wait. Callback delay is configurable, including delays longer than the platform's callback timeout, so the polling fallback is exercisable.
- **Pollable status:** every accepted work item is retrievable by its external reference with its current status, so a plan item whose callback is late can complete from polled status.
- **Idempotent acceptance:** a re-sent work request carrying the same idempotency key returns the original work item; no duplicate work is created.
- **Scripted scenarios** per simulator, selectable per run through an admin-protected control API (`/_sim/cosmos/*`, `/_sim/oso/*`): `happy-path`, `partial-failure` (some sites succeed, others fail deterministically), `timeout`, `late-callback`, `rejection-after-accept` (work accepted, then fails while in flight — the deliberate failure the demo recovers from with saga compensation) and `fail-first-succeeds-on-retry`. Scenarios are **deterministic under a fixed seed**: the same seed and scenario produce the same outcome pattern on replay.
- **Configurable behavior without redeployment:** scenario, seed, latency, failure rate, callback delay and the callback endpoint are changed through the control API and take effect for subsequent calls; invalid configuration is rejected with a TMF-shaped 400 and the previous configuration remains in effect.
- **Work history:** every work request and every callback delivery is recorded (external work reference, order-item and site references, kind, scenario, status, idempotency key, attempt/timestamps, callback delivery result) and retrievable by id and as a paginated collection with `X-Total-Count`/`X-Result-Count`; reset returns the simulator to its seeded state.
- **No BREAKING changes.** No existing component is modified; both simulators are additive. The platform's specs never depend on a simulator — the hub's registry entry is repointable from simulator to a live URL with no deploy (already specified in `integration-hub`).

## Capabilities

### New Capabilities
<!-- none: `simulators` exists as a planned baseline in openspec/specs -->

### Modified Capabilities
- `simulators`: planned baseline refined with the delivered **fulfillment-simulator** behavior — vendor-style work APIs for Cosmos (OTT security + third-party) and OSO (connectivity), idempotent work acceptance, signed-callback completion reporting with pollable status fallback, the fulfillment scripted-scenario set (including `rejection-after-accept` and `partial-failure`), configurable latency/failure-rate/callback-delay without redeployment, admin-protected control APIs, and work history with reset/seed. The baseline's generic requirements (vendor-like APIs, callback-delay behavior, registry swap) stay untouched; this change refines them with the concrete fulfillment-system requirements, as `add-cpq-simulator` and `add-nrm-simulator-and-billing-bridge` did for their systems. No `integration-hub` refinement is needed: its callback-verification contract already fully describes the simulator-side signing obligation.

## Impact

- **Component / folders:** new `simulators/cosmos` and `simulators/oso` (AGENTS.md §2.1 `simulators/*`), each an independent deployable unit with its own API endpoint, deployed like a real system so registry entries point at them by URL. No `services/` component is touched.
- **TMF APIs:** none owned or sent — the simulators are external fulfillment systems with vendor-style APIs, deliberately **not** TMF-shaped. The platform integrates with them through the delivered `integration-hub` (TMF640/TMF652 southbound shapes are mapped by the hub, not spoken by the simulators). TMF630 conventions apply to each simulator's **own control API** (paging headers, TMF `Error` schema, `Idempotency-Key`, `X-Correlation-Id`), matching the CPQ and NRM simulator control surfaces.
- **Contracts:** new `contracts/openapi/simulators/cosmos.yaml` and `contracts/openapi/simulators/oso.yaml` — each covering the vendor-style work API **and** the simulator's control API, Redocly-lint clean. No AsyncAPI contract: the simulators emit no platform events.
- **Events:** none emitted by either simulator — they are external systems; all platform events (`ServiceOrderStateChangeEvent`, plan-item events, …) are emitted by the platform components. Callbacks are HTTP deliveries to the hub's callback receiver, not hub events.
- **Data:** each simulator keeps its own work-item state and work/callback history (design decides the store; behavior is specified as retrievable records). No platform domain tables change.
- **Roles / authz:** control APIs require the existing `admin` role from `identity-access`; no new role. Vendor-style work APIs authenticate with the registry entry's configured credential (API key / OAuth2 client credentials), and callbacks are signed with the entry's HMAC callback secret — the same secrets the hub registry already references.
- **UIs / agents / MCP / simulators:** no Studio UI, no ADK agent, no MCP tools in this change. This change delivers two simulators; the CPQ, NRM and inventory simulators are already delivered.
- **Downstream:** unblocks `add-vertical-slice-ui` (roadmap 8b) and `wire-walking-skeleton-demo` (roadmap 9), where Act 3 runs plan items against these simulators through the hub. Registration of the two systems in the hub registry, their mappings, and the fulfillment patterns' step bindings are configuration done by those changes, not here.

## Out of scope

- Registering the simulators in the integration hub, writing their JSONata mappings, and binding them to fulfillment-pattern steps (demo-wiring change 9 does the configuration; the hub's onboarding path is already delivered and tested against stubs).
- Fulfillment-pattern authoring and the walking-skeleton catalog data (delivered in changes 1–2 / owned by the demo wiring).
- Saga compensation logic itself — that is orchestration (delivered); this change only supplies the failing target that drives it.
- Studio UI screens for simulator control; control APIs are driven by scripts/tests in this change.
- ADK agents and MCP tools for the simulators.
- PONR-aware cancellation semantics inside the simulators: they accept and track vendor-style cancel/terminate requests; whether cancellation succeeds before or after PONR is orchestration behavior.
- A live Cosmos/OSO endpoint: the registry-swap-to-live behavior is hub behavior, already specified; these simulators only need to be repointable, which the registry mode switch already proves.
- Multi-tenant or multi-customer seeding beyond the walking-skeleton demo data.

## Assumptions

- The hub's callback receiver contract (HMAC-SHA256 over `"<timestamp>.<raw body>"`, `X-Galaxy-Signature` / `X-Galaxy-Timestamp` headers, 5-minute replay window, correlation by system id + external reference) is the signing contract both simulators implement; the simulators read the callback secret the same way the hub registry references it (secret reference, value never in code or logs).
- The fulfillment work shapes are **data-defined seed data** stored with each simulator (service types like "OTT security activation" and "DIA circuit provisioning", with per-site placeholders), so new work shapes need configuration, not code — consistent with the catalog-driven principle.
- Scenario determinism means: the same seed plus the same scenario selection produces the same outcome pattern (which sites succeed, which calls fail, latencies, callback deliveries) on replay.
- "Callback delay longer than the platform's callback timeout" is a configuration relationship, not a simulator behavior: the simulator simply delays by the configured amount; the polling fallback is platform (orchestration/hub) behavior already specified.
- Control-API protection reuses the existing `admin` role, as in the CPQ and NRM simulators; control base paths `/_sim/cosmos` and `/_sim/oso` follow the `/_sim/cpq` and `/_sim/nrm` convention.
- Each simulator deploys as its own scale-to-zero unit; cost stays near zero when idle.
- The walking-skeleton demo needs at most one product type ("OTT Security + DIA bundle") whose decomposition targets one Cosmos work type and one OSO work type; seeding covers that and nothing more.

## Demo story

A viewer watches Act 3 of the walking skeleton: an order's plan items call the **Cosmos simulator** through the integration hub to activate OTT security at each site and the **OSO simulator** to provision the DIA circuit — the simulators accept the work in their own vendor shapes, return work references, and deliver signed callbacks that light up the live plan graph as each item completes. Mid-demo the operator switches OSO live to scenario `late-callback` with a delay past the callback timeout: the plan item falls back to polling, still completes exactly once, and the viewer sees the resilience. Then Cosmos is switched to `rejection-after-accept`: an in-flight item fails, the platform runs saga compensation before PONR, the item lands in the fallout queue in Studio, and an operator retries it — all without a redeployment, proving the fulfillment edge is scriptable, failure-tolerant and compensating before any real Cosmos or OSO exists.