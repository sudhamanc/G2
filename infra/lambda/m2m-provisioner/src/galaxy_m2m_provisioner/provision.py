"""M2M client provisioning logic (add-identity-access task 5.3).

Get-or-create the confidential ``galaxy-dev-m2m`` client via ``cognito-idp`` and
write its ``ClientSecret`` **straight to Secrets Manager**. The secret value is
read into local scope only, written to Secrets Manager, and **never** returned
to CloudFormation, logged, or echoed (threat model TM-06 / T-17). The function
returns **only the client id**.

The Cognito and Secrets Manager clients are injected (protocols) so the logic is
unit-testable with fakes — no AWS, no boto3 types required.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from .secrets_guard import assert_no_secrets

logger = logging.getLogger(__name__)

__all__ = [
    "CognitoClient",
    "ProvisionError",
    "SecretsManagerClient",
    "provision_m2m_client",
]


class CognitoClient(Protocol):
    """The ``cognito-idp`` surface this module uses (boto3-compatible)."""

    def list_user_pool_clients(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_user_pool_client(self, **kwargs: Any) -> dict[str, Any]: ...

    def describe_user_pool_client(self, **kwargs: Any) -> dict[str, Any]: ...


class SecretsManagerClient(Protocol):
    """The ``secretsmanager`` surface this module uses (boto3-compatible)."""

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_secret(self, **kwargs: Any) -> dict[str, Any]: ...


class ProvisionError(Exception):
    """Raised when provisioning fails. The message never carries a secret."""


def provision_m2m_client(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    *,
    user_pool_id: str,
    client_name: str,
    secret_name: str,
) -> str:
    """Get-or-create the confidential M2M client; return **only** its client id.

    Idempotent (get-or-create everywhere): re-running never duplicates the
    client and never rewrites an existing secret. The ``ClientSecret`` is read
    from the Cognito API only when the Secrets Manager entry is missing, written
    there, and never leaves this call's scope.
    """
    client_id = _get_or_create_client_id(
        cognito, user_pool_id=user_pool_id, client_name=client_name
    )
    _ensure_secret(
        secretsmanager,
        cognito,
        user_pool_id=user_pool_id,
        client_id=client_id,
        secret_name=secret_name,
    )
    # Fail-closed guard: the value returned to CloudFormation must never carry a
    # secret-shaped string (it is only the client id, but the guard proves it).
    assert_no_secrets({"clientId": client_id}, context="m2m provision response")
    logger.info("m2m client provisioned: client_id=%s", client_id)
    return client_id


def _get_or_create_client_id(
    cognito: CognitoClient, *, user_pool_id: str, client_name: str
) -> str:
    """Return the client id for ``client_name``, creating it if absent."""
    listing = cognito.list_user_pool_clients(UserPoolId=user_pool_id)
    for client in listing.get("UserPoolClients", []):
        if client.get("ClientName") == client_name:
            client_id = client.get("ClientId")
            if client_id:
                return str(client_id)

    # Absent → create the confidential client-credentials client. The response
    # carries the ClientSecret, but we deliberately do NOT read or log it here;
    # the secret is fetched (only if needed) and stored by _ensure_secret.
    response = cognito.create_user_pool_client(
        UserPoolId=user_pool_id,
        ClientName=client_name,
        GenerateSecret=True,
        AllowedOAuthFlows=["client_credentials"],
        AllowedOAuthFlowsUserPoolClient=True,
        # The client_credentials flow rejects the standard OIDC scopes (openid
        # is an ID-token scope; email/phone/profile require openid), so the M2M
        # client is granted the custom scope from the `galaxy` resource server
        # defined on the user pool — the documented pattern for machine-to-
        # machine API access.
        AllowedOAuthScopes=["galaxy/read"],
    )
    client_id = response.get("UserPoolClient", {}).get("ClientId")
    if not client_id:
        raise ProvisionError("create_user_pool_client returned no ClientId")
    return str(client_id)


def _ensure_secret(
    secretsmanager: SecretsManagerClient,
    cognito: CognitoClient,
    *,
    user_pool_id: str,
    client_id: str,
    secret_name: str,
) -> None:
    """Ensure the Secrets Manager entry exists; create it from Cognito if not.

    If the secret already exists, nothing is read or written (idempotent). If it
    is missing (first run, or orphan cleanup), the ``ClientSecret`` is read from
    ``DescribeUserPoolClient`` and written straight to Secrets Manager.
    """
    try:
        secretsmanager.describe_secret(SecretId=secret_name)
        logger.info("m2m secret already present: %s", secret_name)
        return
    except Exception as exc:  # noqa: BLE001 - any describe failure ⇒ treat as absent
        # boto3 raises ResourceNotFoundException; fakes raise a plain error.
        # Either way the secret is absent (or unreadable) ⇒ (re)create it. The
        # exception *type* is logged (never a value), so no secret can leak.
        logger.debug("secret describe failed (%s); will (re)create", type(exc).__name__)

    described = cognito.describe_user_pool_client(
        UserPoolId=user_pool_id, ClientId=client_id
    )
    client_secret = described.get("UserPoolClient", {}).get("ClientSecret")
    if not client_secret:
        raise ProvisionError("describe_user_pool_client returned no ClientSecret")

    secretsmanager.create_secret(
        Name=secret_name,
        SecretString=str(client_secret),
        AddReplicaRegions=[],
        Description="Galaxy galaxy-dev-m2m client secret (written by the M2M provisioning custom resource)",
    )
    # The secret value is now in Secrets Manager; never log or return it.
    logger.info("m2m secret written to Secrets Manager: %s", secret_name)
