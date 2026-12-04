"""Seed orchestration (add-identity-access task 5.6).

Idempotent (get-or-create everywhere — re-runs never duplicate): provisions the
``admin`` and ``customerProjectManager`` groups, an admin user and a PM user
(generated passwords → Secrets Manager, status mirrored in DSQL), customers A and
B, demo records for both, and the PM→customer-A assignment.

Secret hygiene (TM-06): generated passwords are written straight to Secrets
Manager and **never** logged, returned to CloudFormation, or echoed; the log path
runs redaction and the CFN response path runs ``assert_no_secrets``.

The Cognito, Secrets Manager and DSQL-store clients are injected (protocols) so
the logic is unit-testable with fakes — no AWS, no cluster required.
"""

from __future__ import annotations

import logging
import secrets as pysecrets
import string
from typing import Any, Protocol

from .secrets_guard import assert_no_secrets
from .store import SeedStore

logger = logging.getLogger(__name__)

__all__ = ["SeedError", "run_seed"]

#: The seeded role set (the TMF672 ``role`` resources map 1:1 to these groups).
GROUPS = ("admin", "customerProjectManager")

#: Seeded user usernames and the galaxy secret paths their passwords live at.
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"
ADMIN_SECRET_NAME = "galaxy/dev/identity/admin-user-password"
PM_SECRET_NAME = "galaxy/dev/identity/pm-user-password"

#: The two seeded demo customers (customer_key, name).
CUSTOMERS = (("customer-a", "Customer A"), ("customer-b", "Customer B"))

#: The customer the PM is assigned to at seed time (the demo flips it to B).
ASSIGNED_CUSTOMER_KEY = "customer-a"


class SeedError(Exception):
    """Raised when seeding fails. The message never carries a secret."""


class CognitoClient(Protocol):
    """The ``cognito-idp`` surface the seed uses (boto3-compatible)."""

    def list_groups(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_group(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_get_user(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_create_user(self, **kwargs: Any) -> dict[str, Any]: ...


class SecretsManagerClient(Protocol):
    """The ``secretsmanager`` surface the seed uses (boto3-compatible)."""

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_secret(self, **kwargs: Any) -> dict[str, Any]: ...


def run_seed(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    store: SeedStore,
    *,
    user_pool_id: str,
    admin_email: str,
    pm_email: str,
) -> dict[str, str]:
    """Run the idempotent seed; return a small non-secret status summary."""
    for group in GROUPS:
        _get_or_create_group(cognito, user_pool_id=user_pool_id, group_name=group)

    admin_sub = _get_or_create_user(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=ADMIN_USERNAME,
        email=admin_email,
        secret_name=ADMIN_SECRET_NAME,
    )
    pm_sub = _get_or_create_user(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=PM_USERNAME,
        email=pm_email,
        secret_name=PM_SECRET_NAME,
    )

    # Directory status mirrors in DSQL (the TMF672-shaped `user` resource reads
    # these; Cognito remains the directory of record).
    store.mirror_user_status(admin_sub, admin_email, "active")
    store.mirror_user_status(pm_sub, pm_email, "active")

    for customer_key, name in CUSTOMERS:
        store.get_or_create_customer(customer_key, name)
        store.get_or_create_demo_record(
            customer_key,
            f"{name} demo record",
            {"customer": customer_key, "sample": True},
        )

    store.get_or_create_assignment(pm_sub, ASSIGNED_CUSTOMER_KEY)

    logger.info(
        "seed complete: groups=%s users=%s customers=%s", GROUPS, 2, len(CUSTOMERS)
    )
    # Fail-closed guard: the summary returned to CloudFormation carries no secret.
    summary = {"status": "seeded"}
    assert_no_secrets(summary, context="seed response")
    return summary


# ---------------------------------------------------------------- groups


def _get_or_create_group(
    cognito: CognitoClient, *, user_pool_id: str, group_name: str
) -> None:
    listing = cognito.list_groups(UserPoolId=user_pool_id)
    for group in listing.get("Groups", []):
        if group.get("GroupName") == group_name:
            return
    cognito.create_group(UserPoolId=user_pool_id, GroupName=group_name)
    logger.info("created group: %s", group_name)


# ---------------------------------------------------------------- users


def _get_or_create_user(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    *,
    user_pool_id: str,
    username: str,
    email: str,
    secret_name: str,
) -> str:
    """Get-or-create a seeded user; return the Cognito ``sub``.

    On create, a strong password is generated and written straight to Secrets
    Manager (never logged, never returned). On a re-run the user is found and
    nothing is created; if the secret were missing the password is unrecoverable
    (Cognito does not return it) and a warning is logged.
    """
    try:
        response = cognito.admin_get_user(UserPoolId=user_pool_id, Username=username)
    except Exception:  # noqa: BLE001 - AdminGetUser raises when the user is absent
        response = None

    if response is not None:
        # User exists (re-run): nothing is created. The password is unrecoverable
        # from Cognito, so if the secret were missing we can only warn.
        sub = _extract_sub(response)
        if not _secret_exists(secretsmanager, secret_name):
            logger.warning(
                "user %s exists but secret %s is missing; password is unrecoverable "
                "(reset it via the console for the demo)",
                username,
                secret_name,
            )
        return sub

    password = _generate_password()
    created = cognito.admin_create_user(
        UserPoolId=user_pool_id,
        Username=username,
        TemporaryPassword=password,
        MessageAction="SUPPRESS",
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "emailVerified", "Value": "true"},
        ],
    )
    sub = _extract_sub(created)
    _create_secret(secretsmanager, secret_name=secret_name, password=password)
    logger.info("created user: %s (password stored in Secrets Manager)", username)
    return sub


def _extract_sub(response: dict[str, Any]) -> str:
    """Pull the ``sub`` out of an AdminGetUser / AdminCreateUser response."""
    attributes = response.get("UserAttributes") or response.get("User", {}).get(
        "Attributes", []
    )
    for attribute in attributes:
        if attribute.get("Name") == "sub":
            return str(attribute.get("Value"))
    raise SeedError("Cognito response carried no sub")


def _generate_password() -> str:
    """A strong password satisfying the pool policy (upper + lower + digit + symbol)."""
    upper, lower = string.ascii_uppercase, string.ascii_lowercase
    digits, symbols = string.digits, "!@#$%^&*()-_=+"
    alphabet = upper + lower + digits + symbols
    rng = pysecrets.SystemRandom()
    chars = [
        pysecrets.choice(upper),
        pysecrets.choice(lower),
        pysecrets.choice(digits),
        pysecrets.choice(symbols),
    ]
    chars += [pysecrets.choice(alphabet) for _ in range(20)]
    rng.shuffle(chars)
    return "".join(chars)


# ---------------------------------------------------------------- secrets


def _secret_exists(secretsmanager: SecretsManagerClient, secret_name: str) -> bool:
    try:
        secretsmanager.describe_secret(SecretId=secret_name)
        return True
    except Exception:  # noqa: BLE001 - any describe failure ⇒ treat as absent
        return False


def _create_secret(
    secretsmanager: SecretsManagerClient, *, secret_name: str, password: str
) -> None:
    secretsmanager.create_secret(
        Name=secret_name,
        SecretString=password,
        Description=f"Galaxy seeded user password ({secret_name})",
    )
    # The password is now in Secrets Manager; never log or return it.
