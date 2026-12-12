"""The shared idempotent plan-building module (D1) — one module, one result.

Keyed on the service order id: reads the current service order (event is a
trigger, not a data source — ADR-0015), resolves each item's published
pattern version (immutable; stamped on every item at build time), runs
``galaxy_fulfillment_dsl.expand()`` and persists plan + items + outbox
``OrchestrationPlanCreateEvent`` in one transaction. A duplicate trigger
finds the plan, returns the original and publishes nothing further. Called
by both the sync REST trigger and the coordinator's async branch.
Implemented in task 4.3.
"""
