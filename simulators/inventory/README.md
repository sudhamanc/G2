# inventory simulator

The inventory simulator (change `add-inventory-sync`, ADR-0008 shape): stands
in for the product, service and resource inventory **sources of truth** with
TMF637/638/639 v4 conformant endpoints — the integration hub's call target.

- **Inventory endpoints** (`/tmf-api/productInventory/v4/product`,
  `/tmf-api/serviceInventory/v4/service`,
  `/tmf-api/resourceInventoryManagement/v4/resource`): `POST` applies an
  update (create-or-update keyed on the order item reference, **idempotent on
  `Idempotency-Key`**), `GET /{id}` is the polling target, `PATCH /{id}` is
  published for TMF conformance. Auth: `X-Api-Key` (registry entry auth;
  constant-time comparison).
- **Scripted scenarios:** `happy-path`, `reject`, `timeout`, `late-confirm` —
  deterministic per seed (seeded-RNG derivation + deterministic item ids).
- **Control API** (`/_sim/inventory`): config, scenario selection, update
  history, items, reset — admin-JWT protected.
- **Publishes no hub events** (CPQ precedent): confirmations go through the
  response or the signed callback (registry entry's callback secret,
  hub-managed namespace — never the receiver secret; TM-IS-01 split).
- **`callbackUrl` guard** (TM-IS-03): the CPQ `url_guard` pattern at
  config-write and every callback-send.

Full documentation lands with the docs stage (task 10.1).