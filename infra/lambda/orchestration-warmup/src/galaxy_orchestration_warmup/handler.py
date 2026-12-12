"""CloudFormation custom-resource handler for the deploy-time coordinator
warm-up (add-orchestration task 10.2; the m-1281 decision).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``. On
**Create/Update** it invokes the orchestration **coordinator** Lambda ONCE with
an empty SQS batch (``{"Records": []}`` — the coordinator's handler processes
zero records and returns, a no-op) so a warm execution environment exists
before the first real event arrives. The first ``ServiceOrderCreateEvent``
consume would otherwise pay the coordinator's cold start (bundle download +
runtime init + Powertools import) — the m-1270/m-1281 investigation traced the
LEG2 plan-build latency to event-delivery/processing latency on a cold path,
and this warm-up removes the cold-start component of it.

**Best effort by design:** a warm-up that fails (the coordinator is briefly
unreachable, a throttling blip) must NOT fail the deploy — the stack is
correct without it; the first order simply pays the cold start it would have
paid anyway. The outcome is logged and returned in ``Data`` (and surfaced by
the CloudWatch check in the deploy runbook), never raised.

On **Delete** this is a no-op (nothing to tear down — the invoke left no state;
the coordinator processed an empty batch).

**Secret hygiene:** none — the warm-up carries no secrets (an empty batch, no
credentials, no payload data).
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger()
# The Lambda Python runtime pre-configures the root logger (it already has a
# handler), which makes ``basicConfig`` a no-op — it does NOT set the level then,
# so INFO outcomes would be swallowed at the default WARNING. Set the level
# explicitly (works whether or not the runtime added a handler), then let
# basicConfig add a handler only if none exists.
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

__all__ = ["lambda_handler"]

#: The empty SQS batch the coordinator processes as a no-op.
_WARMUP_PAYLOAD = b'{"Records": []}'


def _get_lambda() -> Any:
    """The Lambda client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("lambda")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``.

    Best effort: any invoke failure is logged and reported in ``Data`` — it
    never fails the deploy (the warm-up is an optimisation, not a requirement).
    """
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the invoke left no state (the coordinator processed an empty
        # batch); there is nothing to tear down.
        return {"PhysicalResourceId": physical_id or "coordinator-warmup"}

    function_arn = os.environ.get("GALAXY_COORDINATOR_FUNCTION_ARN", "")
    if not function_arn:
        logger.warning("GALAXY_COORDINATOR_FUNCTION_ARN unset — warm-up skipped")
        return {
            "PhysicalResourceId": physical_id or "coordinator-warmup",
            "Data": {"status": "skipped", "reason": "no coordinator ARN"},
        }

    status = "warmed"
    detail = ""
    try:
        response = _get_lambda().invoke(
            FunctionName=function_arn,
            InvocationType="RequestResponse",
            Payload=_WARMUP_PAYLOAD,
        )
        # A 200 means the coordinator ran (and returned its empty-batch result);
        # the execution environment is now warm.
        status = "warmed" if response.get("StatusCode") == 200 else "unexpected"
        detail = f"StatusCode={response.get('StatusCode')}"
    except Exception as exc:  # noqa: BLE001 — best effort; never fail the deploy
        # Log the failure type + message (no secrets are involved); the deploy
        # proceeds — the first order pays the cold start it would have anyway.
        status = "failed"
        detail = f"{type(exc).__name__}: {exc}"
        logger.warning("coordinator warm-up invoke failed (best effort): %s", detail)

    logger.info("coordinator warm-up: %s (%s)", status, detail)
    return {
        "PhysicalResourceId": physical_id or "coordinator-warmup",
        "Data": {"status": status, "detail": detail, "function": function_arn},
    }
