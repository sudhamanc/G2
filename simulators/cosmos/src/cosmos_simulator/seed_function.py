"""The CFN Provider ``onEvent`` seed handler (design §7 — task 6.2; the
m-0120/CPQ precedent).

Create/Update run the idempotent get-or-create seed (never overwriting an
operator's configuration); Delete is a no-op (the seeded items go with the
state table on teardown). Returns ``{PhysicalResourceId, Data}``; failures
are logged in full and re-raised generically so no internal detail reaches
the CloudFormation ``Reason``. The handler touches no secret and holds IAM
``GetItem`` + ``PutItem`` only (m-0227/RC-4).
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fulfillment_core.store import FulfillmentStore

from cosmos_simulator.seed import seed_all

__all__ = ["SEED_PHYSICAL_RESOURCE_ID", "lambda_handler"]

_logger = logging.getLogger(__name__)

SEED_PHYSICAL_RESOURCE_ID = "cosmos-simulator-seed"


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CloudFormation Provider ``onEvent`` handler for the seed resource."""
    physical_id = event.get("PhysicalResourceId") or SEED_PHYSICAL_RESOURCE_ID
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": physical_id}
    try:
        store = FulfillmentStore(os.environ["SIM_STATE_TABLE_NAME"])
        summary = seed_all(store)
    except Exception:
        _logger.exception("cosmos-simulator seed failed")
        raise RuntimeError(
            "Cosmos simulator seed failed (see CloudWatch Logs)"
        ) from None
    _logger.info(
        "cosmos-simulator seed completed",
        extra={
            "configCreated": summary.config_created,
            "workTypesSeeded": summary.work_types,
            "scenariosSeeded": summary.scenarios,
        },
    )
    return {
        "PhysicalResourceId": physical_id,
        "Data": {
            "configCreated": summary.config_created,
            "workTypesSeeded": summary.work_types,
            "scenariosSeeded": summary.scenarios,
        },
    }
