"""The integration-hub client seam (design › Integration).

All plan-item system calls go through the hub — orchestration never calls an
external system directly. ``/invoke`` (sync, callback and durable modes),
``/poll`` and the publish endpoint, authenticated with orchestration's M2M
client (``hub_caller`` row, ``mode='durable'``). Implemented with the
router/coordinator wiring.
"""
