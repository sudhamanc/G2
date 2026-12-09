# Proposal

## Why

The walking skeleton ends at fulfillment: Cosmos and OSO complete the work, but nothing records what was actually sold and activated in the customer's systems of record. In a real telco, order-to-activate is incomplete until the product, service and resource inventories reflect reality — otherwise billing, assurance and every customer-facing view drift from the truth. Galaxy does not own those inventories (they are simulated sources of truth here), but it must update them reliably, keep a local projection so order and project views can answer inventory questions without querying external systems, and never lose an update to a retry or a failure. This is change 3 of the full-platform initiative: it closes the order-to-activate loop (order → fulfillment → inventory) and gives change 4 (billing bridge) and the Project Portal acts a trustworthy inventory state to build on.

## What Changes

- New `inventory-sync` component owning the inventory-update lifecycle end to end: an update instruction (`inventoryUpdate`, a Galaxy extension resource in TMF630 style) is accepted over sync REST and the platform's asynchronous channel through one idempotent handler, dispatched to the source of truth assigned for that inventory type, tracked through `accepted → sent → confirmed | failed | cancelled`, and confirmed before the local projection changes.
- Source-of-truth assignment per inventory type (product, service, resource): a TMF630-style assignment resource names which registered integration-hub system is the source of truth for each type; switching an assignment redirects subsequent updates with no code change. Updates are sent in TMF637/638/639-conformant resource shapes through the integration hub's connectors and reference the originating order item.
- Local projection: updated only after the source of truth confirms; queryable by order, order item, site and inventory type; each entry carries the last confirmed state (`pending` before the first confirmation, then `active` or `terminated`), the timestamp of the last confirmed change, and the in-flight update while one is pending.
- Idempotency everywhere: resending an instruction (same idempotency key, either entry) or redelivering a confirmation applies the change exactly once and returns the original result.
- Failure handling: a rejected or timed-out update is retried within the configured policy with the same idempotency key; when the policy is exhausted the instruction becomes `failed`, a fallout item naming the order item, target system and reason is recorded, and the projection stays at the previous state. Order operations can retry a failed update.
- Cancellation: an order cancellation before dispatch cancels the instruction (nothing is sent); after the point of no return (dispatched or confirmed) the update is not recalled — a termination instruction is sent and, on confirmation, the projection moves to `terminated`.
- Events: every instruction transition publishes `InventoryUpdateStateChangeEvent`; every confirmed projection state change publishes the corresponding TMF637/638/639 event (`ProductStateChangeEvent`, `ServiceStateChangeEvent`, `ResourceStateChangeEvent`) — all in the platform envelope convention through the transactional outbox.
- Auth: update commands require a machine credential or the order-operations role (401/403 TMF-shaped otherwise); projection reads require a valid token; assignment changes are restricted to admin/order-operations.
- New inventory simulator standing in for the product, service and resource inventory sources of truth: TMF637/638/639-conformant endpoints, idempotent application, scripted scenarios (`happy-path`, `reject`, `timeout`, `late-confirm`), configurable latency/failure/callback delay without redeployment, retrievable inventory state and update history, and an admin-protected control API.
- Refines the planned-baseline `inventory-sync` spec into delivered behavior.

## Capabilities

### New Capabilities

(none — both capabilities exist as planned baselines)

### Modified Capabilities

- `inventory-sync`: refine the planned baseline into delivered behavior — the instruction lifecycle and its sync/async entries with one idempotent handler, per-type source-of-truth assignment and switching, the projection's exact fields and query surface, idempotent application, fallout with bounded retries and operator retry, cancellation before dispatch vs termination after the point of no return, and the exact event names and envelope.
- `simulators`: add the inventory simulator requirements — TMF637/638/639-conformant update acceptance and confirmation, idempotent application, inventory-specific scripted scenarios, state and update-history retrieval, admin-protected control API, and a published API description with schema-conformant payloads.

## Impact

- **Code:** new service workspace `services/inventory-sync` (Python, on `galaxy_common`); new `simulators/inventory`. No changes to existing services.
- **Contracts:** new `contracts/openapi/` file for the inventory-sync API (TMF630-style instruction, projection and assignment resources); new `contracts/asyncapi/` channels for `InventoryUpdateStateChangeEvent`, `ProductStateChangeEvent`, `ServiceStateChangeEvent`, `ResourceStateChangeEvent`; new `contracts/openapi/` file for the inventory simulator's inventory and control APIs.
- **Events:** publishes the four event types above on the platform event bus (subject = instruction or projection entry id; `orderid` and `correlationid` extensions — order-scoped); consumes fulfillment-completion signals over the asynchronous channel and source-of-truth confirmations via the integration hub.
- **Data:** new Aurora DSQL tables for update instructions, the projection, source-of-truth assignments, and a component-prefixed outbox table (per the board resolution on m-0027); simulator state storage; no existing table changes.
- **Auth:** new Cedar policies: update commands for the order-operations role and system client credentials; projection reads for authenticated callers; assignment changes for admin/order-operations.
- **UIs:** none in this change — the ops cockpit (change 19) and Project Portal views (changes 20–23) consume the projection API later.
- **Agents/MCP tools:** none in this change — the inventory agent is change 12.
- **Simulators:** new inventory simulator (product, service and resource families).

## Out of scope

- Billing activation and charge start/stop (billing-bridge, change 4).
- Studio and Project Portal screens for inventory (changes 19–23); this change exposes the APIs they will consume.
- The inventory agent and its MCP tools (change 12).
- Pull-based reconciliation or bulk backfill of inventory from the sources of truth (update-driven only; a future change).
- Southbound TMF640/TMF652 usage for inventory.
- Non-TMF inventory-system mappings (the integration hub supports them; this change assumes TMF-conformant sources of truth).

## Assumptions

- The walking skeleton (order-walking-skeleton changes 2–9) is delivered before this change is built: orchestration emits plan-item completion and order-completion signals, the integration hub registry and connectors exist, and the event hub delivers per its delivered specs.
- The inventory sources of truth are TMF-conformant (TMF637/638/639): the simulator exposes those shapes directly, so the hub mapping for these systems is identity. A live non-TMF inventory system would need a mapping — supported by the integration hub, out of scope here.
- One inventory simulator stands in for all three inventory families; the platform registers it as the source of truth for one or more types, and the per-type assignment makes a mixed setup (for example a different product-inventory vendor) a configuration change.
- The fulfillment step (a plan item's inventory step, defined by the catalog and pattern) decides when an inventory update is needed and submits the instruction; inventory-sync never decides fulfillment semantics.
- Confirmation arrives synchronously (response) or via the integration hub's callback receiver; if neither arrives within the configured timeout, the retry policy applies.
- Customer-scoped visibility of the projection (a PM sees only assigned customers) is enforced by the delivered policy service when the UIs are wired (changes 19–23); this change exposes authenticated reads.
- The event-hub eventType-filter caveat (board m-0082) is tracked by event-hub; this change consumes the delivered hub as-is.

## Demo story

An enterprise order completes in the skeleton demo: the fulfillment step's inventory updates arrive at the new inventory-sync component, which sends TMF637/638/639 updates to the inventory simulator registered as the source of truth for product and service inventory. The simulator confirms, the local projection flips the affected order items to `active` with a confirmation timestamp, and a hub listener receives `ProductStateChangeEvent` and `ServiceStateChangeEvent` — the same events the Project Portal will later consume. A redelivered duplicate event is applied exactly once; switching the simulator to its `reject` scenario makes the next update fail into a visible fallout item, which order operations retries to confirmed; and repointing the service-inventory assignment to a second registered system redirects subsequent updates with no deploy.