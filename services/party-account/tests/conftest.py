"""Test configuration for the party-account suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub
publisher and the moto-backed idempotency table. No AWS anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

from party_account import deps, m2m

#: The standard principals the handler tests inject.
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
ORDER_OPERATIONS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
M2M = Caller(kind="client", subject="client-party-account-m2m", roles=())
PRODUCT_ORDERING_M2M = Caller(
    kind="client", subject="client-product-ordering-m2m", roles=()
)


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises.

    With the default ``decision="ALLOW"`` the fake evaluates the **policy
    semantics** of the delivered Cedar policy set (design §6) at unit level —
    the real-Cedar verification is task 9.2 (the m-0015 lesson). A scripted
    ``decision`` (or ``raises``) overrides the evaluation.
    """

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        if self.decision != "ALLOW":
            return IsAuthorizedResult(decision=self.decision)
        return IsAuthorizedResult(
            decision=self._evaluate(principal, action, resource, context, entities)
        )

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        """The unit-level stand-in for the Cedar policy set (design §6)."""
        kind = principal.get("entityType")
        roles = self._roles(entities)
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")

        if action_id == "readPartyData":
            # The named-Client permit (TM-PA-01): Client principals pass —
            # the exact client-id pin is verified with real Cedar in 9.2.
            if kind == "Client":
                return "ALLOW"
            if "admin" in roles:
                return "ALLOW"
            if "customerProjectManager" not in roles:
                return "IMPLICIT_DENY"
            if resource_type == "PartyCollection":
                # PM may read the collections — the handler row-filters.
                return "ALLOW"
            if resource_type == "PartyRecord":
                assigned = {
                    str(entry.get("string"))
                    for entry in (context.get("assignedCustomers") or {}).get("set", [])
                    if isinstance(entry, dict)
                }
                target = (context.get("targetCustomer") or {}).get("string")
                return "ALLOW" if target in assigned else "IMPLICIT_DENY"
            return "IMPLICIT_DENY"

        if action_id == "recordPartyInteraction":
            return "ALLOW" if roles & {"admin", "orderOperations"} else "IMPLICIT_DENY"

        if action_id == "triggerReferenceSync":
            return "ALLOW" if "admin" in roles else "IMPLICIT_DENY"

        return "IMPLICIT_DENY"


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    m2m.reset_token_cache()
    yield
    deps.reset()
    m2m.reset_token_cache()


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


@pytest.fixture
def vp() -> FakePolicyClient:
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def publisher() -> FakePublisher:
    client = FakePublisher()
    deps.set_publisher(client)
    return client


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture(autouse=True)
def moto_table(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for every test (the command handlers
    wrap their core in the delivered ``IdempotencyGateway``, which requires
    ``IDEMPOTENCY_TABLE_NAME`` and a real table). The moto backend is
    session-scoped; the table is recreated per test (~1ms) so each test starts
    empty."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-party-account-test")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName="galaxy-idempotency-test")
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName="galaxy-idempotency-test",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    yield "galaxy-idempotency-test"
