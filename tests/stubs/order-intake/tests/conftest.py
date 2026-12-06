"""Test configuration for the order-intake stub suite.

Sets the environment the handlers read at import and provides the ``api``
fixture: the real router over a moto-backed ``stub-orders`` store, with the
simulator's verified caller staged by monkeypatching
``galaxy_common.handler.authenticate`` (the delivered service-catalog
precedent). The unauthenticated test exercises the real auth path directly. No
AWS, no network, no JWKS — so this suite is independent of the CPQ suite's
environment and the two can be collected in one pytest run.

The shared helpers (the valid ProductOrder builder, the ``Api`` driver) live in
:mod:`stub_testkit` — a uniquely-named module.
"""

from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-stub-order-intake-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-stub-order-intake-test")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
# The stub's audience is the CPQ simulator's dedicated M2M client id (design §6c).
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-cpq-simulator-m2m")
os.environ.setdefault("STUB_ORDERS_TABLE_NAME", "stub-orders-test")

import pytest
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from stub_testkit import STUB_TABLE, Api

from stub_order_intake import deps
from stub_order_intake.store import StubOrdersStore

#: The simulator's verified M2M caller (staged by the ``api`` fixture).
SIMULATOR_CALLER = Caller(kind="client", subject="client-cpq-simulator-m2m", roles=())


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    yield
    deps.reset()


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The stub router over a moto ``stub-orders`` table with the simulator caller."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=STUB_TABLE,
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
        deps.set_store(StubOrdersStore(STUB_TABLE))

        # Stage the simulator's verified caller (delivered service-catalog
        # precedent): authenticate() sets the verified-caller contextvar.
        def fake_authenticate(event: Any, config: Any) -> Caller:
            auth_module._current_caller.set(SIMULATOR_CALLER)
            return SIMULATOR_CALLER

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
        yield Api()
