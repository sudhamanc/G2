"""Test configuration for the model-registry suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client evaluating the model-registry Cedar semantics at unit
level, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub publisher and the
probe's resolver/transport seams. No AWS anywhere (the idempotency gateway is
not used — D4: the natural-key unique constraint is the no-duplicate
guarantee, so there is no DynamoDB table to fake).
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

from model_registry import deps, m2m

#: The standard principals the handler tests inject.
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
NONADMIN = Caller(kind="user", subject="user-plain", roles=("viewer",))
CLIENT = Caller(kind="client", subject="client-agent-runtime", roles=())


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises.

    With the default ``decision="ALLOW"`` the fake evaluates the **policy
    semantics** of the delivered Cedar policy set (design §10, D11) at unit
    level — the real-Cedar verification is the test stage (the m-0015
    lesson):

    - ``readModelRegistry`` — any authenticated ``User`` or ``Client``
      (the D11/R3 grant);
    - ``manageModelProfile`` / ``manageAgentModelBinding`` /
      ``testModelProfile`` / ``readModelRegistryAudit`` — admin-only (the
      delivered ``adminFullAccess`` blanket); a non-admin user and any
      Client get an implicit deny.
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
        """The unit-level stand-in for the Cedar policy set (design §10)."""
        action_id = action.get("actionId")
        if action_id == "readModelRegistry":
            # Any authenticated User or Client (D11/R3).
            return "ALLOW"
        if action_id in (
            "manageModelProfile",
            "manageAgentModelBinding",
            "testModelProfile",
            "readModelRegistryAudit",
        ):
            # Admin-only (the adminFullAccess blanket); a Client never has a
            # permit (design §10).
            roles = self._roles(entities)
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


class FakeSecretsClient:
    """In-memory Secrets Manager stand-in for the probe tests."""

    def __init__(self, secrets: dict[str, str] | None = None) -> None:
        self.secrets = secrets or {}
        self.describe_calls: list[str] = []
        self.value_calls: list[str] = []

    def describe_secret(self, *, SecretId: str) -> dict[str, Any]:
        self.describe_calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
                "DescribeSecret",
            )
        return {"Name": SecretId}

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        self.value_calls.append(SecretId)
        if SecretId not in self.secrets:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
                "GetSecretValue",
            )
        return {"SecretString": self.secrets[SecretId]}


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


@pytest.fixture
def secrets_client() -> FakeSecretsClient:
    client = FakeSecretsClient()
    deps.set_secrets(client)
    return client


@pytest.fixture
def probe_transport() -> Any:
    """The probe's transport seam: records calls, returns 200 by default."""
    calls: list[tuple[str, str, dict[str, str], float]] = []

    def transport(
        method: str, url: str, headers: dict[str, str], timeout: float
    ) -> int:
        calls.append((method, url, headers, timeout))
        return 200

    transport.calls = calls  # type: ignore[attr-defined]
    deps.set_transport(transport)
    return transport


@pytest.fixture
def public_resolver() -> Any:
    """The probe's resolver seam: a public IP (tests bypass real DNS)."""

    def resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    deps.set_resolver(resolver)
    return resolver
