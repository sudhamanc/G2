"""CloudFormation custom-resource handler for the platform scheduling-defaults
SSM parameter — **seed-once** semantics (add-four-date-model task 5.2; ADR-0039,
design › Configuration).

The platform scheduling defaults live at
``/galaxy/<env>/platform/scheduling-defaults`` as a JSON document
``{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}``. Operations change the
lead time and at-risk window in place — no deployment (ADR-0039). A CDK-managed
``AWS::SSM::Parameter`` with a fixed value would be drift-corrected on EVERY
``cdk deploy``, silently reverting any operator edit back to the declared
defaults (the ADR-0023 / RC-PD-1 precedent). This handler gives the parameter
create-only semantics instead:

- **Create:** ``get_parameter`` — on ``ParameterNotFound`` the parameter is
  seeded with the shipped defaults (``put_parameter`` WITHOUT ``overwrite``);
  if it already exists the value is NEVER touched (the operator's in-place edit
  survives every future stack redeploy).
- **Update:** a no-op — the template never re-asserts the value, so CFN drift
  correction cannot reset it either.
- **Delete:** ``delete_parameter`` — the parameter belongs to this stack's
  lifecycle; stack destroy removes it (dev cleanup leaves nothing behind).
  ``ParameterNotFound`` is a success (already gone).

The parameter name and the default JSON ride as ResourceProperties (deploy-time
visibility in CFN events; the handler prefers them over the
``SCHEDULING_DEFAULTS_PARAMETER`` / ``SCHEDULING_DEFAULTS_DEFAULT`` env
defaults, the delivered seed pattern). The orchestration coordinator and
sweeper roles' read-only ``ssm:GetParameter`` grants (and the project-management
roles' later grants) are scoped to the exact parameter ARN (no wildcard); this
function's role carries Get/Put/DeleteParameter on that same exact ARN — it is
the ONLY role holding ``ssm:PutParameter`` (threat-model advisory A-2).
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger()

__all__ = ["lambda_handler"]

#: Fallback parameter name (the stack passes it as a ResourceProperty; this
#: matches the stack's ``SCHEDULING_DEFAULTS_PARAMETER`` constant, ADR-0039).
_DEFAULT_PARAMETER_NAME = "/galaxy/dev/platform/scheduling-defaults"

#: Fallback default document (the stack passes it as a ResourceProperty; this
#: matches the stack's ``DEFAULT_SCHEDULING_DEFAULTS`` constant — design ›
#: Configuration: lead time shipped at 14 days, at-risk window shipped at 0 =
#: disabled).
_DEFAULT_DEFAULTS = '{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}'

#: The parameter description (operations read it in the console; the bounds are
#: the closed Pydantic model's validation rules — ADR-0039).
_DESCRIPTION = (
    "Galaxy platform scheduling-defaults parameter (defaultLeadTimeDays 1..365, "
    "atRiskWindowDays 0..365) — edit in place, no deployment (ADR-0039)"
)


def _get_ssm() -> Any:
    """The SSM client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("ssm")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or "scheduling-defaults-seed"

    resource_properties = event.get("ResourceProperties") or {}
    name = str(
        resource_properties.get("ParameterName")
        or os.environ.get("SCHEDULING_DEFAULTS_PARAMETER")
        or _DEFAULT_PARAMETER_NAME,
    )
    default_value = str(
        resource_properties.get("DefaultValue")
        or os.environ.get("SCHEDULING_DEFAULTS_DEFAULT")
        or _DEFAULT_DEFAULTS,
    )

    client = _get_ssm()

    if request_type == "Delete":
        # The parameter belongs to this stack's lifecycle: destroy removes it
        # (dev cleanup leaves nothing behind). Already-gone is a success.
        try:
            client.delete_parameter(Name=name)
            logger.info("scheduling-defaults parameter deleted: %s", name)
        except client.exceptions.ParameterNotFound:
            logger.info("scheduling-defaults parameter already absent: %s", name)
        return {"PhysicalResourceId": physical_id}

    if request_type == "Update":
        # Seed-once: the template NEVER re-asserts the value, so an operator's
        # in-place edit survives every future redeploy (ADR-0039). No SSM call.
        logger.info("scheduling-defaults seed: Update is a no-op (seed-once semantics)")
        return {"PhysicalResourceId": physical_id}

    # Create: seed ONLY when absent — an existing value (possibly an operator
    # edit) is never overwritten.
    try:
        client.get_parameter(Name=name)
    except client.exceptions.ParameterNotFound:
        # put_parameter WITHOUT overwrite: the parameter is absent (just
        # verified), so this creates it. No Overwrite flag anywhere in this
        # handler — that is the seed-once guarantee.
        client.put_parameter(
            Name=name,
            Type="String",
            Value=default_value,
            Description=_DESCRIPTION,
            Tier="Standard",
        )
        logger.info("scheduling-defaults parameter seeded with defaults: %s", name)
        outcome = "seeded"
    else:
        # The parameter already exists (a prior deploy or an operator edit):
        # leave it untouched.
        logger.info(
            "scheduling-defaults parameter already exists — seed skipped: %s", name
        )
        outcome = "skipped-exists"

    return {
        "PhysicalResourceId": physical_id,
        "Data": {"status": "seeded", "outcome": outcome},
    }
