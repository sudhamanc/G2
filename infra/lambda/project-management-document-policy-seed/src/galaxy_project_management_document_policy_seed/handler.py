"""CloudFormation custom-resource handler for the project-management
document-policy SSM parameter — **seed-once** semantics (add-project-documents-
and-notes RC-PD-1; design › Configuration / D4 — ADR-0023).

The upload policy lives at ``/galaxy/dev/project-management/document-policy``
and operations edit it in place — no deployment (the spec's configuration-
change scenario). A CDK-managed ``AWS::SSM::Parameter`` with a fixed value
would be drift-corrected on EVERY ``cdk deploy``, silently reverting any
operator edit back to the declared defaults (RC-PD-1). This handler gives the
parameter create-only semantics instead:

- **Create:** ``get_parameter`` — on ``ParameterNotFound`` the parameter is
  seeded with the declared defaults (``put_parameter`` WITHOUT ``overwrite``);
  if it already exists the value is NEVER touched (the operator's in-place
  edit survives every future stack redeploy).
- **Update:** a no-op — the template never re-asserts the value, so CFN drift
  correction cannot reset it either.
- **Delete:** ``delete_parameter`` — the parameter belongs to this stack's
  lifecycle; stack destroy removes it (dev cleanup leaves nothing behind).
  ``ParameterNotFound`` is a success (already gone).

The parameter name and the default policy JSON ride as ResourceProperties
(deploy-time visibility in CFN events; the handler prefers them over the
``DOCUMENT_POLICY_PARAMETER`` / ``DOCUMENT_POLICY_DEFAULT`` env defaults, the
delivered hub-registration pattern). The router role's read-only
``ssm:GetParameter`` grant is scoped to the exact parameter ARN (no wildcard);
this function's role carries Get/Put/DeleteParameter on that same exact ARN.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger()

__all__ = ["lambda_handler"]

#: Fallback parameter name (the stack passes it as a ResourceProperty; this
#: matches the stack's ``DOCUMENT_POLICY_PARAMETER`` constant).
_DEFAULT_PARAMETER_NAME = "/galaxy/dev/project-management/document-policy"

#: Fallback default policy (the stack passes it as a ResourceProperty; this
#: matches the stack's ``DEFAULT_DOCUMENT_POLICY`` constant — design ›
#: Configuration: a 25 MB cap, the common office/image/PDF/text MIME set and
#: NO custom document types seeded).
_DEFAULT_POLICY = (
    '{"maxFileSizeBytes": 26214400, "allowedMimeTypes": ["application/pdf", '
    '"application/msword", "application/vnd.openxmlformats-officedocument.'
    'wordprocessingml.document", "application/vnd.ms-excel", "application/vnd.'
    'openxmlformats-officedocument.spreadsheetml.sheet", "image/png", '
    '"image/jpeg", "text/plain", "text/csv"], "customDocumentTypes": []}'
)

#: The parameter description (kept verbatim from the delivered CDK-managed
#: parameter — operations read it in the console).
_DESCRIPTION = (
    "Galaxy project-management upload policy (maxFileSizeBytes, allowedMimeTypes, "
    "customDocumentTypes) — edit in place, no deployment (design › Configuration)"
)


def _get_ssm() -> Any:
    """The SSM client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("ssm")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or "document-policy-seed"

    resource_properties = event.get("ResourceProperties") or {}
    name = str(
        resource_properties.get("ParameterName")
        or os.environ.get("DOCUMENT_POLICY_PARAMETER")
        or _DEFAULT_PARAMETER_NAME,
    )
    default_policy = str(
        resource_properties.get("DefaultPolicy")
        or os.environ.get("DOCUMENT_POLICY_DEFAULT")
        or _DEFAULT_POLICY,
    )

    client = _get_ssm()

    if request_type == "Delete":
        # The parameter belongs to this stack's lifecycle: destroy removes it
        # (dev cleanup leaves nothing behind). Already-gone is a success.
        try:
            client.delete_parameter(Name=name)
            logger.info("document-policy parameter deleted: %s", name)
        except client.exceptions.ParameterNotFound:
            logger.info("document-policy parameter already absent: %s", name)
        return {"PhysicalResourceId": physical_id}

    if request_type == "Update":
        # Seed-once: the template NEVER re-asserts the value, so an operator's
        # in-place edit survives every future redeploy (RC-PD-1). No SSM call.
        logger.info("document-policy seed: Update is a no-op (seed-once semantics)")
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
            Value=default_policy,
            Description=_DESCRIPTION,
            Tier="Standard",
        )
        logger.info("document-policy parameter seeded with defaults: %s", name)
        outcome = "seeded"
    else:
        # The parameter already exists (a prior deploy or an operator edit):
        # leave it untouched.
        logger.info("document-policy parameter already exists — seed skipped: %s", name)
        outcome = "skipped-exists"

    return {
        "PhysicalResourceId": physical_id,
        "Data": {"status": "seeded", "outcome": outcome},
    }
