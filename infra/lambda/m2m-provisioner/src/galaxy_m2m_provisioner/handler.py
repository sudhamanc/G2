"""CloudFormation custom-resource handler for M2M client provisioning.

Add-identity-access task 5.3. This is the ``onEvent`` handler of a CDK
``custom-resources.Provider``: it receives the CloudFormation lifecycle event and
returns ``{ PhysicalResourceId, Data }`` (the Provider framework sends the CFN
response). On **Create/Update** it get-or-creates the confidential
``galaxy-dev-m2m`` client and writes its secret to Secrets Manager, returning
**only the client id**. On **Delete** it is a no-op: the client and its secret
are intentionally NOT CFN-managed, so teardown removes them explicitly via the
runbook (threat model TM-06 / T-21).

Secret hygiene (TM-06): the log path runs :class:`RedactionFilter`; the ``Data``
returned to CloudFormation runs :func:`assert_no_secrets`; failures are re-raised
with a generic message (the Provider framework puts the exception text in the CFN
``Reason``, so no exception text — and therefore no secret — is ever echoed). The
``ClientSecret`` is never returned to CloudFormation, logged, or echoed.
"""

from __future__ import annotations

import logging
from typing import Any

from .provision import CognitoClient, SecretsManagerClient, provision_m2m_client
from .secrets_guard import RedactionFilter, assert_no_secrets, redact_text

logger = logging.getLogger()
# TM-06: the custom-resource log path runs redaction so a secret-shaped value
# can never be written to CloudWatch Logs even by accident.
logger.addFilter(RedactionFilter())

__all__ = ["lambda_handler"]


def _client() -> tuple[CognitoClient, SecretsManagerClient]:
    """Build the boto3 clients (imported lazily so tests never need boto3)."""
    import boto3  # runtime-only import (the Lambda runtime provides boto3)

    return boto3.client("cognito-idp"), boto3.client("secretsmanager")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the M2M client and its secret are not CFN-managed; the teardown
        # runbook deletes them explicitly (TM-06 / T-21).
        return {"PhysicalResourceId": physical_id or "m2m-client"}

    try:
        props = event.get("ResourceProperties", {})
        cognito, secretsmanager = _client()
        # Diagnostics: the bundled boto3 is known-good, so a service-model
        # ParamValidationError (e.g. a CreateUserPool param on a
        # CreateUserPoolClient call) means the runtime resolved a different
        # botocore. Log the resolved versions + paths to tell them apart.
        import boto3 as _b3
        import botocore as _bc

        logger.info(
            "m2m provisioner runtime: boto3=%s botocore=%s boto3_path=%s botocore_path=%s",
            getattr(_b3, "__version__", "?"),
            getattr(_bc, "__version__", "?"),
            getattr(_b3, "__file__", "?"),
            getattr(_bc, "__file__", "?"),
        )
        client_id = provision_m2m_client(
            cognito,
            secretsmanager,
            user_pool_id=str(props["UserPoolId"]),
            client_name=str(props["ClientName"]),
            secret_name=str(props["SecretName"]),
        )
    except Exception as exc:  # noqa: BLE001 - re-raise generically; never echo text
        # Log the exception type + message + full traceback, redacted
        # fail-closed (redact_text replaces any secret-shaped content), so the
        # failure is diagnosable from CloudWatch without ever writing a secret.
        # The Provider framework still only sees the generic message.
        import traceback as _tb

        logger.error(
            "m2m provisioning failed: %s\n%s",
            redact_text(f"{type(exc).__name__}: {exc}"),
            redact_text(
                "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))
            ),
        )
        raise RuntimeError("M2M provisioning failed (see CloudWatch Logs)") from None

    data = {"ClientId": client_id}
    # TM-06: fail-closed guard — the Data returned to CloudFormation must never
    # carry a secret-shaped string (it is only the client id, but the guard
    # proves it).
    assert_no_secrets(data, context="m2m provision response")
    return {"PhysicalResourceId": client_id, "Data": data}
