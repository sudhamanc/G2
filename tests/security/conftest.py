"""Fixtures for the secret-inspection tests (tests/security/, task 7.4).

The deployed-inventory tests are marked ``@pytest.mark.cloud`` and run against
the deployed dev environment after task 9.2; they are skipped by default (set
``GALAXY_RUN_CLOUD_TESTS=1`` to run). The repository-scan tests run everywhere.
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

#: Galaxy secret paths (infra/lib/identity-stack.ts + infra/lambda/seed).
M2M_SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"
ADMIN_PASSWORD_SECRET_NAME = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET_NAME = "galaxy/dev/identity/pm-user-password"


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
def deployed_secret_values() -> dict[str, str]:
    """The actual secret values, read from Secrets Manager at run time (TM-06).

    Never hard-coded: the inspection proves these values appear nowhere else.
    """
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-Identity first")
    data = json.loads(OUTPUTS_FILE.read_text())
    if not data.get(STACK):
        pytest.skip(f"{STACK} is not deployed yet (task 9.2)")
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud inspection tests")
    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
    client = boto3.client("secretsmanager", region_name=region)
    values: dict[str, str] = {}
    for label, secret_id in (
        ("m2m_client_secret", M2M_SECRET_NAME),
        ("admin_password", ADMIN_PASSWORD_SECRET_NAME),
        ("pm_password", PM_PASSWORD_SECRET_NAME),
    ):
        response = client.get_secret_value(SecretId=secret_id)
        values[label] = str(response["SecretString"])
    return values