"""galaxy_sample_handler — executable documentation of the galaxy_common conventions.

Test-only scaffolding (not deployed): one idempotent command handler that
demonstrates correlation-aware logging, TMF-shaped errors, the transactional
outbox and duplicate handling. See :mod:`galaxy_sample_handler.handler`.
"""

from galaxy_sample_handler.app import (
    SampleOrderRequest,
    build_handler,
    create_sample_order,
    handler,
)

__all__ = ["SampleOrderRequest", "build_handler", "create_sample_order", "handler"]
