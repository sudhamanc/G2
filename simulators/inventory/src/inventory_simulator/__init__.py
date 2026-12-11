"""Inventory simulator (add-inventory-sync, ADR-0008 shape).

Stands in for the product, service and resource inventory sources of truth
with TMF637/638/639 v4 conformant endpoints (the hub's call target),
idempotent update application, scripted deterministic scenarios and an
admin-protected control API. Publishes **no** hub events (CPQ precedent).
"""

__version__ = "0.1.0"
