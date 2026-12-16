"""Integration-test fixtures for the deployed dev environment (task 7.2).

These tests run **against the deployed dev environment** (Cognito, the
identity HTTP API, Verified Permissions and Secrets Manager) and therefore
execute only after the deploy stage (task 9.2). They are marked
``@pytest.mark.cloud`` and are **skipped by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` to run them.

Configuration is resolved from ``infra/cdk-outputs.dev.json`` — the
``Galaxy-dev-IdentityAccess`` stack's ``IdentityAccessApiUrl`` (the identity
HTTP API, moved out of ``Galaxy-dev-Identity`` by the task 8.4 split; board
m-2065) plus the ``Galaxy-dev-Identity`` stack's pool outputs
(``UserPoolDomain`` / ``UserPoolClientId`` / ``M2MClientId``, which stay on
the Identity stack) — exactly like ``scripts/demo-identity-access.py``. Demo
secrets (the M2M client secret and the seeded users' passwords) are read from
**Secrets Manager at run time** and never hard-coded (task 7.2 verify
criterion; threat model TM-06).

User access tokens come from ``GALAXY_DEMO_PM_TOKEN`` /
``GALAXY_DEMO_ADMIN_TOKEN`` (as the demo script does) or from a programmatic
sign-in (``cognito_auth.sign_in``, the pool's ``USER_PASSWORD_AUTH`` flow)
using the seeded users' passwords read from Secrets Manager.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
STACK = "Galaxy-dev-Identity"
#: The identity HTTP API moved here in the task 8.4 split (board m-2065);
#: the pool outputs stay on STACK.
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"

#: Secrets Manager secret names (infra/lib/identity-stack.ts).
M2M_SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"
PM_PASSWORD_SECRET_NAME = "galaxy/dev/identity/pm-user-password"
ADMIN_PASSWORD_SECRET_NAME = "galaxy/dev/identity/admin-user-password"

#: Seeded demo usernames (infra/lib/identity-stack.ts). USER_PASSWORD_AUTH
#: resolves the username, not the email alias.
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "cloud: runs against the deployed dev environment after task 9.2 "
        "(skipped unless GALAXY_RUN_CLOUD_TESTS=1)",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip ``cloud``-marked tests unless GALAXY_RUN_CLOUD_TESTS is set."""
    if os.environ.get("GALAXY_RUN_CLOUD_TESTS", "").lower() in ("1", "true", "yes"):
        return
    skip = pytest.mark.skip(
        reason="cloud test: runs against the deployed dev environment after "
        "task 9.2; set GALAXY_RUN_CLOUD_TESTS=1 to run"
    )
    for item in items:
        if "cloud" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def identity_config() -> dict[str, str]:
    """The deployed identity stack's endpoints and ids (skip if not deployed)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-Identity first")
    data = json.loads(OUTPUTS_FILE.read_text())
    stack = data.get(STACK)
    if not stack:
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{STACK}' stack — the identity stack is not "
            "deployed yet (task 9.2)"
        )
    access_stack = data.get(IDENTITY_ACCESS_STACK)
    if not access_stack:
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{IDENTITY_ACCESS_STACK}' stack — the "
            "identity-access API split (task 8.4) is not deployed yet"
        )
    required = ("UserPoolDomain", "UserPoolClientId", "M2MClientId")
    missing = [key for key in required if not stack.get(key)]
    if missing:
        pytest.skip(f"{STACK} outputs missing {missing} — not fully deployed")
    if not access_stack.get("IdentityAccessApiUrl"):
        pytest.skip(
            f"{IDENTITY_ACCESS_STACK} outputs missing ['IdentityAccessApiUrl'] — "
            "not fully deployed"
        )
    api_url = str(access_stack["IdentityAccessApiUrl"]).rstrip("/")
    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
    # The UserPoolDomain output is the domain *prefix*; the hosted UI and the
    # /oauth2/token endpoint live at the full domain
    # "<prefix>.auth.<region>.amazoncognito.com" (as scripts/demo-identity-access.py).
    domain = str(stack["UserPoolDomain"])
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{region}.amazoncognito.com"
    return {
        "api_url": api_url,
        "domain": domain,
        "client_id": str(stack["UserPoolClientId"]),
        "m2m_client_id": str(stack["M2MClientId"]),
        "region": region,
    }


@pytest.fixture(scope="session")
def secrets_manager(identity_config: dict[str, str]) -> Any:
    """A boto3 Secrets Manager client (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    return boto3.client("secretsmanager", region_name=identity_config["region"])


@pytest.fixture(scope="session")
def m2m_secret(identity_config: dict[str, str], secrets_manager: Any) -> str:
    """The M2M client secret, read from Secrets Manager at run time (TM-06)."""
    response = secrets_manager.get_secret_value(SecretId=M2M_SECRET_NAME)
    return str(response["SecretString"])


def _user_password(secrets_manager: Any, secret_name: str) -> str:
    response = secrets_manager.get_secret_value(SecretId=secret_name)
    return str(response["SecretString"])


@pytest.fixture(scope="session")
def pm_token(identity_config: dict[str, str], secrets_manager: Any) -> str:
    """A PM access token: env var first, else a programmatic SRP sign-in."""
    token = os.environ.get("GALAXY_DEMO_PM_TOKEN")
    if token:
        return token
    from cognito_auth import SignInError, sign_in

    password = _user_password(secrets_manager, PM_PASSWORD_SECRET_NAME)
    try:
        result = sign_in(
            PM_USERNAME,
            password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"could not sign in as the PM programmatically: {exc}")
    return str(result["AccessToken"])


@pytest.fixture(scope="session")
def admin_token(identity_config: dict[str, str], secrets_manager: Any) -> str:
    """An admin access token: env var first, else a programmatic SRP sign-in."""
    token = os.environ.get("GALAXY_DEMO_ADMIN_TOKEN")
    if token:
        return token
    from cognito_auth import SignInError, sign_in

    password = _user_password(secrets_manager, ADMIN_PASSWORD_SECRET_NAME)
    try:
        result = sign_in(
            ADMIN_USERNAME,
            password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"could not sign in as the admin programmatically: {exc}")
    return str(result["AccessToken"])