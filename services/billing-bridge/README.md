# `services/billing-bridge` — the billing-bridge component (the Galaxy ↔ NRM edge)

Scaffold (change `add-nrm-simulator-and-billing-bridge`, tasks 1.2). The full
README lands with the docs task (group 11, deferred to post-build).

The component is the platform's billing edge: charge-start instructions on
confirmed activation of billable order items, charge-stop instructions after
the point of no return, a per-order-item billing-state projection, fallout with
bounded retries and a reconciliation sweeper — dispatched to the
registry-resolved billing system of kind `billing` through the integration hub.

Contracts: `contracts/openapi/billing-bridge.yaml` (the API) and
`contracts/asyncapi/billing-bridge.yaml` (the two event types).
