"""CloudFormation custom-resource handler for the seed (add-identity-access task 5.6).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``: it
receives the CloudFormation lifecycle event and returns ``{ PhysicalResourceId,
Data? }`` (the Provider framework sends the CFN response). On **Create/Update** it
runs the idempotent seed (groups, users, customers, demo records, assignment) and
returns a small non-secret status. On **Delete** it is a no-op (the seeded data is
removed with the DSQL cluster / user pool on teardown; the runbook deletes the
galaxy secret paths explicitly — TM-06 / T-21).

Secret hygiene (TM-06): the log path runs :class:`RedactionFilter`; the ``Data``
returned to CloudFormation runs :func:`assert_no_secrets`; failures are re-raised
with a generic message (the Provider framework puts the exception text in the CFN
``Reason``, so no exception text — and therefore no secret — is ever echoed).
Generated passwords are never returned to CloudFormation, logged, or echoed.
"""

from __future__ import annotations

import logging
from typing import Any

from .secrets_guard import RedactionFilter, assert_no_secrets
from .seed import CognitoClient, SecretsManagerClient, run_seed
from .store import DsqlSeedStore, SeedStore

logger = logging.getLogger()
# TM-06: the custom-resource log path runs redaction so a secret-shaped value
# can never be written to CloudWatch Logs even by accident.
logger.addFilter(RedactionFilter())

__all__ = ["lambda_handler"]


def _clients() -> tuple[CognitoClient, SecretsManagerClient, SeedStore]:
    """Build the boto3 + DSQL clients (imported lazily so tests never need them)."""
    import boto3  # runtime-only import (the Lambda runtime provides boto3)

    return boto3.client("cognito-idp"), boto3.client("secretsmanager"), DsqlSeedStore()


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: seeded rows live in the DSQL cluster / user pool (removed on
        # teardown); the runbook deletes the galaxy secret paths explicitly.
        return {"PhysicalResourceId": physical_id or "seed"}

    try:
        props = event.get("ResourceProperties", {})
        cognito, secretsmanager, store = _clients()
        summary = run_seed(
            cognito,
            secretsmanager,
            store,
            user_pool_id=str(props["UserPoolId"]),
            admin_email=str(props["AdminEmail"]),
            pm_email=str(props["PmEmail"]),
        )
    except Exception:  # noqa: BLE001 - re-raise generically; never echo text
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; CloudFormation only ever sees the generic
        # message below, so no internal detail is echoed to CFN events.
        logger.exception("seed failed")
        raise RuntimeError("Seed failed (see CloudWatch Logs)") from None

    # TM-06: fail-closed guard — the Data returned to CloudFormation must never
    # carry a secret-shaped string (it is only a status summary).
    assert_no_secrets(summary, context="seed response")
    return {"PhysicalResourceId": physical_id or "seed", "Data": summary}
