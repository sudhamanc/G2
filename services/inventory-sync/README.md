# inventory-sync

The `inventory-sync` component (change `add-inventory-sync`): TMF637/638/639
inventory-update lifecycle in Galaxy.

- **Instructions** (`inventoryUpdate`) accepted over **sync REST and the async
  SQS channel with one idempotent handler** — the principal-scoped
  `IdempotencyGateway` (sync) plus the global `UNIQUE(idempotency_key)`
  constraint (cross-entry, cross-principal) guarantee a duplicate on either
  entry returns the original result.
- **Dispatch** goes through the **integration-hub seam** (`hub_adapter.py` —
  the only code that touches the hub): invoke, signed callback receiver,
  status poll. Until skeleton change 7 lands, the test-scoped hub stub
  (retirement plan: design §4) plays the hub role.
- **Lifecycle** `accepted → sent → confirmed | failed`, `cancelled` before
  dispatch (PONR = dispatch), operator retry from `failed` — driven by plain
  Lambdas plus a **reconciliation sweeper** (ADR-0010; no durable executions).
- **Projection** (`inventoryProjection`) updated only after confirmation;
  **assignment** (`inventoryAssignment`) per inventory type; **fallout**
  (`inventoryFallout`) on exhausted retry policy.
- **Events:** `InventoryUpdateStateChangeEvent` (every committed transition)
  plus `ProductStateChangeEvent` / `ServiceStateChangeEvent` /
  `ResourceStateChangeEvent` (confirmation transactions) via the transactional
  outbox (`inventory_sync_outbox`) and the hub publish boundary.

Full documentation (the 13-operation API surface, env vars, the split
callback-secret topology, forward obligations) lands with the docs stage
(task 10.1).