"""galaxy_fulfillment_dsl — pure, I/O-free fulfillment-pattern DSL library.

Shared by the service-catalog component (validation, dry run, decomposition
evaluation) and, later, the orchestration plan builder (design D3). It MUST NOT
import ``boto3`` or ``galaxy_common``.

Modules: ``models``, ``durations``, ``canonical``, ``validate``, ``expand``,
``conditions``, ``evaluate``.
"""

from __future__ import annotations

__all__: list[str] = []
