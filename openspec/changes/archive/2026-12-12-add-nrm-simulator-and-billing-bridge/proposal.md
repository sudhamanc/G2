# Proposal

## Why

Galaxy completes fulfillment but today nothing tells the revenue-management system that a product is now billable: charges are never started, cancellations never stop them, and operations cannot see what is billing, pending or failed. NRM (Netcracker Revenue Management) is not built here — it must be integrated and simulated — so the platform needs the `billing-bridge` component (TMF666/TMF678 shapes: billing account, product activation, charge start/stop) plus an NRM simulator that behaves like a real vendor billing system. This closes the order-to-bill edge of the showcase: activate → charge starts; cancel after PONR → charge stops; billing failure → fallout, not silent loss.

## What Changes

- Deliver the `billing-bridge` component: on confirmed activation of a billable order item, send a charge-start instruction to the registered billing system (resolved from the integration-hub registry, never hard-coded) referencing the order item, the billing account (from the delivered `party-account` references) and the agreed charge start date; on cancellation/termination after the point of no return, send a charge-stop referencing the original charge.
- Track a billing state per order item (`not-billable`, `pending`, `active`, `stopped`, `failed`) with last-transition timestamps, queryable per order item and per billing account as a TMF630-style projection collection; instructions are TMF630-style resources with state machine `accepted → sent → confirmed | failed` (or `cancelled` before dispatch).
- Accept billing instructions over sync REST (with `Idempotency-Key`) and an async channel sharing one idempotent handler; duplicate instructions never double-bill.
- Billing failures (rejection or timeout) retry within policy with the same idempotency key, then become `failed` with a fallout item naming order item, instruction and reason; an authorized operator can retry.
- Publish billing events in the platform envelope convention: `BillingInstructionStateChangeEvent` per instruction transition and `CustomerBillStateChangeEvent` (TMF678) per confirmed billing-state change, via the transactional outbox.
- Build the NRM simulator (`simulators/nrm`): a vendor-style billing API (billing accounts, charges, charge status) with a published OpenAPI description, seeded demo data, stateful charge records, configurable latency/failure/callback-delay, scripted scenarios (`happy`, `slow`, `reject-charge-start`, `late-confirmation`, `down`), admin-protected control API, and retrievable/resettable charge history — deployed like the other simulators so the registry can point at it by URL and swap to a live NRM with no deploy.

## Capabilities

### New Capabilities

(none — `billing-bridge` and `simulators` already exist as planned-baseline specs)

### Modified Capabilities

- `billing-bridge`: refine the planned baseline into delivered behavior — concrete TMF666/TMF678 shapes, sync+async entry with one idempotent handler, TMF630 instruction resources and state machine, registry-resolved billing system, cancellation before/after PONR, fallout with bounded retries and operator retry, and concrete TMF event names.
- `simulators`: add the NRM simulator requirements — vendor-like billing API with published description, configurable behavior and scripted scenarios, admin-protected control API, stateful and resettable charge history.

## Impact

- **Components:** new `services/billing-bridge` (Python Lambdas); new `simulators/nrm`.
- **Contracts:** new `contracts/openapi/billing-bridge.yaml` (TMF630-style billing-instruction and billing-state resources) and `contracts/openapi/simulators/nrm.yaml`; new AsyncAPI channels in `contracts/asyncapi/` for `BillingInstructionStateChangeEvent` and `CustomerBillStateChangeEvent`.
- **Events:** two new event types on the event hub (`galaxy.billing-bridge.*`), consumed by order/project views and the future ops cockpit; emitted through the event-hub outbox.
- **Data:** new billing-instruction and billing-state tables (Aurora DSQL); idempotency and callback-correlation entries in the existing DynamoDB tables.
- **Dependencies on delivered capabilities:** `party-account` (billing-account references, TMF666 shape), `integration-hub` (registry entry of kind `billing`, connector transports, callbacks, SSRF guard), `event-hub` (bus, outbox, DLQ), `identity-access` (roles for commands and reads).
- **UIs:** none in this change (the Studio ops cockpit, roadmap #19, surfaces billing state and fallout later).
- **Agents/MCP tools:** none in this change (the billing agent lands with roadmap #12).
- **Simulators:** NRM simulator registered in the integration-hub registry pointing at its own deployed URL.

## Out of scope

- Building NRM itself; real NRM connectivity (registry `mode: live` swap is the demo path, not this change's deliverable).
- Customer-bill generation, bill runs, payments and invoicing beyond the TMF678 shape reference.
- Billing amendments/revisions (mid-flight charge re-rating); only charge start and stop.
- Studio/Project Portal screens and ADK agents for billing (later roadmap changes).
- Wiring billing steps into new fulfillment patterns beyond consuming activation confirmations and order cancellations.

## Assumptions

- "Billable" is determined by catalog data referenced by the order item (a billable flag/characteristic on the product spec); non-billable items are skipped with billing state `not-billable`.
- The charge start date comes from the order (requested start / activation date carried on the order item).
- The billing system is the integration-hub registry entry of kind `billing`; the bridge resolves it from the registry, so switching simulator → live NRM is configuration only.
- The point of no return for a billing instruction is dispatch to the billing system: before dispatch it can be cancelled; after dispatch or confirmation it cannot be recalled — termination is instructed instead.
- The NRM simulator's API is deliberately vendor-style (not TMF), so JSONata mappings in the registry do the TMF666/TMF678 ↔ vendor translation, exactly as for Cosmos/OSO.
- Activation confirmations and cancellation requests reach the bridge through the platform's existing event backbone and a sync REST entry; both share one idempotent handler.

## Demo story

A multi-site order finishes fulfillment; within seconds the viewer sees the billing state of each activated item flip to `active` in the NRM simulator, with exactly one charge per item started against the customer's billing account. The operator switches the NRM simulator to `reject-charge-start` mid-demo: the next activation raises a fallout item naming the order item and the rejection reason, and a retry (after the simulator is switched back) starts the charge with the same idempotency key — no double-billing. Finally the order is cancelled after PONR and the viewer sees charge-stop instructions sent for the active charges, moving the items to `stopped`.
