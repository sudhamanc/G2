"""Test configuration for the NRM-simulator suite.

Sets the environment the handlers read at import and provides the fixtures
every test needs: a moto-backed run-state store (the real ``NrmSimulatorStore``
over a fake table, seeded with the default config + demo accounts), a fake
Secrets Manager client (the API key and the registry entry's callback secret —
never the receiver secret, TM-IS-01) and a verified-caller injector for the
control API's admin gate (the JWT wiring itself is proven in py-common). No
AWS, no network.
"""

from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-nrm-simulator-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-nrm-simulator-test")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-test/.well-known/jwks.json",
)

import pytest
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller

from nrm_simulator import deps, router
from nrm_simulator.seed import seeded_accounts
from nrm_simulator.store import NrmSimulatorStore

STATE_TABLE = "nrm-simulator-state"

#: The test API key (the registry entry's auth).
API_KEY = "the-api-key"


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    router.reset_api_key_cache()
    yield
    deps.reset()
    router.reset_api_key_cache()


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated store-fixture runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def store(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> NrmSimulatorStore:
    """The real store over a moto-backed table, seeded with the default config
    + the demo billing accounts. The moto backend is session-scoped; the table
    is recreated per test."""
    import boto3

    monkeypatch.setenv("SIM_STATE_TABLE_NAME", STATE_TABLE)
    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    client = dynamodb.meta.client
    try:
        client.delete_table(TableName=STATE_TABLE)
    except client.exceptions.ResourceNotFoundException:
        pass
    dynamodb.create_table(
        TableName=STATE_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    fake = NrmSimulatorStore(STATE_TABLE)
    fake.put_config_if_absent(dict(router.DEFAULT_CONFIG))
    for account in seeded_accounts():
        fake.put_account(account)
    deps.set_store(fake)
    yield fake


@pytest.fixture(autouse=True)
def secrets() -> Any:
    """The fake Secrets Manager client: the API key and the registry entry's
    callback secret (never the receiver secret — TM-IS-01). Autouse: the data
    API reads the API key from it on every call."""

    class FakeSecrets:
        def __init__(self) -> None:
            self.values = {
                "galaxy/dev/nrm-simulator/api-key": API_KEY,
                "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac": "registry-secret",
            }
            self.calls: list[str] = []

        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            self.calls.append(SecretId)
            value = self.values.get(SecretId)
            if value is None:
                raise KeyError(SecretId)
            return {"SecretString": value}

    fake = FakeSecrets()
    deps.set_secrets(fake)
    return fake


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common's test_auth/test_handler; here we test handler logic)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


#: Test principals.
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
NON_ADMIN = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))
