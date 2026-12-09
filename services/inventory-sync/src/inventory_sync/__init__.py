"""Inventory-sync component (add-inventory-sync).

TMF637/638/639 inventory-update lifecycle: instructions accepted over sync
REST and the async SQS channel with one idempotent handler, dispatched to the
per-type assigned source of truth through the integration hub, with a
confirmed-state projection, fallout, the four outbox events and the
reconciliation sweeper (ADR-0012 — plain Lambdas, no durable executions).
"""

__version__ = "0.1.0"
