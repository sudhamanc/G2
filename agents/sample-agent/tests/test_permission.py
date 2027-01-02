"""Unit tests for ``runtime/permission.py`` (task 3.1).

Pins design › Permission descriptor per tool, design › Handlers › Tool gate
step 3(c) and threat-model T-9 / D-3 / E-1 / E-2:

* the ``IsAuthorized`` request mirrors ``galaxy_common.policy.authorize``
  field-for-field (principal User entity with ``roles``/``sub``, action
  ``GalaxyIdentity::Action::manageProductSpecification``, resource
  ``ProductSpecification:<id>``, ``contextMap.environment`` only for authoring
  actions);
* the principal is always a ``User`` with the acting subject — a Client
  caller never produces a policy call (service-account bypass E-1);
* one ``is_authorized`` call per decision, 3 s connect/read timeout and a
  single attempt (no retry), fail closed on deny, error, timeout, throttle,
  empty decision, missing ``GALAXY_ENVIRONMENT`` and missing policy store
  (D-3);
* an in-test policy client implements the delivered Cedar matrix: the
  ``catalogManager`` permit, the ``adminFullAccess`` blanket, the
  ``has``-guarded dev-only authoring forbid and default deny.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from galaxy_sample_agent.auth import Caller
from galaxy_sample_agent.testing import seams

STORE_ID = "store-eval"
ENVIRONMENT = "dev"
TOOL = "updateProductSpecification"
ACTION = "manageProductSpecification"
RESOURCE_TYPE = "ProductSpecification"
ARGS = {"id": "ps-1", "lifecycleStatus": "active"}
ALLOW = "ALLOW"
EXPLICIT_DENY = "EXPLICIT_DENY"
IMPLICIT_DENY = "IMPLICIT_DENY"
MODULE_SOURCE = "agents/sample-agent/src/galaxy_sample_agent/runtime/permission.py"


def _permission() -> Any:
    from galaxy_sample_agent.runtime import permission

    return permission


def _user(sub: str = "u-2", roles: tuple[str, ...] = ("catalogManager",)) -> Caller:
    return Caller(kind="user", subject=sub, roles=roles)


def _admin() -> Caller:
    return Caller(kind="user", subject="galaxy-admin", roles=("admin",))


def _client_caller() -> Caller:
    return Caller(kind="client", subject="galaxy-dev-agent-runtime-m2m", roles=())


class InMemoryPolicyClient:
    """The delivered Cedar matrix (in-test), recording every request.

    Policies (infra/lib/product-catalog-stack.ts and identity-stack.ts):

    * permit ``manageProductSpecification`` when ``principal is User &&
      principal.roles.contains("catalogManager")``;
    * permit everything when ``principal is User &&
      principal.roles.contains("admin")`` (``adminFullAccess``);
    * forbid ``manageProductSpecification`` unless ``context has environment &&
      context.environment == "dev"`` (``devOnlyAuthoringForbid``, ``has``-
      guarded so a missing key still matches the forbid);
    * default deny.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> Any:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": dict(principal),
                "action": dict(action),
                "resource": dict(resource),
                "context": dict(context),
                "entities": None if entities is None else [dict(e) for e in entities],
            }
        )
        is_user = principal.get("entityType") == "User"
        roles: set[str] = set()
        if is_user and entities:
            for entity in entities:
                if entity.get("identifier") == principal:
                    attributes = entity.get("attributes", {})
                    role_set = attributes.get("roles", {}).get("set", [])
                    for member in role_set:
                        if isinstance(member, Mapping) and "string" in member:
                            roles.add(str(member["string"]))
        action_id = action.get("actionId")
        environment_cedar = context.get("environment")
        environment_value: Any = None
        if isinstance(environment_cedar, Mapping):
            environment_value = environment_cedar.get("string")
        # forbid(principal, action == manageProductSpecification, resource)
        # unless { context has environment && context.environment == "dev" }
        if action_id == ACTION and environment_value != "dev":
            return SimpleNamespace(
                decision=EXPLICIT_DENY, reason="devOnlyAuthoringForbid"
            )
        if is_user and "catalogManager" in roles:
            return SimpleNamespace(decision=ALLOW, reason=None)
        if is_user and "admin" in roles:
            return SimpleNamespace(decision=ALLOW, reason=None)
        return SimpleNamespace(decision=IMPLICIT_DENY, reason=None)


class ScriptedPolicyClient:
    """Returns a scripted decision or raises; records every call."""

    def __init__(
        self,
        *,
        decision: str = ALLOW,
        reason: str | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self.decision = decision
        self.reason = reason
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> Any:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": dict(principal),
                "action": dict(action),
                "resource": dict(resource),
                "context": dict(context),
                "entities": None if entities is None else [dict(e) for e in entities],
            }
        )
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(decision=self.decision, reason=self.reason)


class GatewaySpy:
    """Gateway transport double that fails loudly if the gate ever calls it."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(args)
        raise AssertionError("the permission gate must never call the gateway")


class _FakeProvider:
    """Minimal ConnectionProvider for the delivered ``authorize`` comparison."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def connect(self) -> Any:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        return None


class _DeliveredCaptureClient:
    """Fake policy client mirroring ``galaxy_common.policy.PolicyClient``."""

    def __init__(self) -> None:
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
    ) -> Any:
        from galaxy_common.policy import IsAuthorizedResult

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
        return IsAuthorizedResult(decision=ALLOW)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", STORE_ID)
    monkeypatch.setenv("GALAXY_ENVIRONMENT", ENVIRONMENT)
    monkeypatch.delenv("GALAXY_POLICY_FORCE_FAIL", raising=False)
    seams.reset_seams()


@pytest.fixture(autouse=True)
def _reset_seams() -> Iterator[None]:
    yield
    seams.reset_seams()


def _gate(client: Any) -> Any:
    permission = _permission()
    return permission.PermissionGate(policy_client=client)


# --------------------------------------------------------------------------
# Cedar matrix through the gate (u-1 denied, u-2 allowed, admin allowed)
# --------------------------------------------------------------------------


def test_permission_gate__catalog_manager_u2_is_allowed() -> None:
    client = InMemoryPolicyClient()
    result = _gate(client).check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is True
    assert result.refusal_reason is None
    assert result.policy_decision == ALLOW
    assert len(client.calls) == 1

    call = client.calls[0]
    assert call["policy_store_id"] == STORE_ID
    assert call["principal"] == {"entityType": "User", "entityId": "u-2"}
    assert call["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": ACTION,
    }
    assert call["resource"] == {
        "entityType": RESOURCE_TYPE,
        "entityId": "ps-1",
    }
    assert call["context"] == {"environment": {"string": "dev"}}
    assert call["entities"] == [
        {
            "identifier": {"entityType": "User", "entityId": "u-2"},
            "attributes": {
                "roles": {"set": [{"string": "catalogManager"}]},
                "sub": {"string": "u-2"},
            },
        }
    ]


def test_permission_gate__non_catalog_manager_u1_is_denied() -> None:
    client = InMemoryPolicyClient()
    result = _gate(client).check(
        caller=_user("u-1", ()), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "permission_denied"
    assert result.policy_decision == IMPLICIT_DENY
    assert len(client.calls) == 1
    assert client.calls[0]["principal"] == {"entityType": "User", "entityId": "u-1"}


def test_permission_gate__admin_is_allowed_by_admin_full_access() -> None:
    client = InMemoryPolicyClient()
    result = _gate(client).check(caller=_admin(), tool_name=TOOL, arguments=ARGS)

    assert result.allowed is True
    assert result.policy_decision == ALLOW
    assert len(client.calls) == 1
    assert client.calls[0]["principal"] == {
        "entityType": "User",
        "entityId": "galaxy-admin",
    }


def test_permission_gate__dev_only_authoring_forbid_denies_outside_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = InMemoryPolicyClient()
    allowed = _gate(client).check(
        caller=_user("u-2", ("catalogManager",)),
        tool_name=TOOL,
        arguments=ARGS,
    )

    assert allowed.allowed is True
    assert client.calls[0]["context"] == {"environment": {"string": "dev"}}

    # Same permitted user, environment "prod": the has-guarded forbid matches.
    monkeypatch.setenv("GALAXY_ENVIRONMENT", "prod")
    denied_client = InMemoryPolicyClient()
    denied = _gate(denied_client).check(
        caller=_user("u-2", ("catalogManager",)),
        tool_name=TOOL,
        arguments=ARGS,
    )

    assert denied.allowed is False
    assert denied.refusal_reason == "permission_denied"
    assert denied.policy_decision == EXPLICIT_DENY
    assert denied.policy_reason == "devOnlyAuthoringForbid"


# --------------------------------------------------------------------------
# Principal is always a User with the acting subject (E-1)
# --------------------------------------------------------------------------


def test_permission_gate__recorded_principal_of_every_call_is_user_with_sub() -> None:
    callers = (
        _user("u-1", ()),
        _user("u-2", ("catalogManager",)),
        _admin(),
    )
    client = InMemoryPolicyClient()

    for caller in callers:
        _gate(client).check(caller=caller, tool_name=TOOL, arguments=ARGS)

    assert len(client.calls) == len(callers)
    for caller, call in zip(callers, client.calls, strict=True):
        assert call["principal"]["entityType"] == "User"
        assert call["principal"]["entityId"] == caller.subject
        entity = call["entities"][0]
        assert entity["identifier"] == call["principal"]
        assert entity["attributes"]["sub"] == {"string": caller.subject}
        assert entity["attributes"]["roles"] == {
            "set": [{"string": role} for role in caller.roles]
        }

    # The Cedar matrix itself denies a Client principal: no `principal is User`
    # permit applies and the Client carries no inline roles entity.
    client_decision = client.is_authorized(
        policy_store_id=STORE_ID,
        principal={
            "entityType": "Client",
            "entityId": "galaxy-dev-agent-runtime-m2m",
        },
        action={"actionType": "GalaxyIdentity::Action", "actionId": ACTION},
        resource={"entityType": RESOURCE_TYPE, "entityId": "ps-1"},
        context={"environment": {"string": "dev"}},
        entities=None,
    )
    assert client_decision.decision == IMPLICIT_DENY


def test_permission_gate__client_caller_is_refused_without_a_policy_call() -> None:
    client = InMemoryPolicyClient()
    result = _gate(client).check(
        caller=_client_caller(), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "no_acting_user"
    assert client.calls == []


def test_permission_gate__empty_user_subject_is_no_acting_user() -> None:
    client = InMemoryPolicyClient()
    result = _gate(client).check(
        caller=Caller(kind="user", subject=""), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "no_acting_user"
    assert client.calls == []


# --------------------------------------------------------------------------
# Request shape compared field-by-field with galaxy_common.policy.authorize
# --------------------------------------------------------------------------


def test_permission_gate__request_shape_matches_delivered_authorize_field_by_field() -> (
    None
):
    from galaxy_common import policy as delivered_policy
    from galaxy_common.auth import Caller as DeliveredCaller
    from galaxy_common.auth import use_caller
    from galaxy_common.testing import FakeExecutor

    delivered_client = _DeliveredCaptureClient()
    with use_caller(
        DeliveredCaller(kind="user", subject="u-2", roles=("catalogManager",))
    ):
        delivered_policy.authorize(
            action=ACTION,
            resource=RESOURCE_TYPE,
            resource_id="ps-1",
            extra_context={"environment": ENVIRONMENT},
            require_environment=True,
            policy_store_id=STORE_ID,
            vp_client=delivered_client,
            provider=_FakeProvider(FakeExecutor()),
        )
    assert len(delivered_client.calls) == 1
    delivered = delivered_client.calls[0]

    runtime_client = InMemoryPolicyClient()
    _gate(runtime_client).check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )
    assert len(runtime_client.calls) == 1
    runtime = runtime_client.calls[0]

    # Same wire keys on both sides.
    expected_keys = {
        "policy_store_id",
        "principal",
        "action",
        "resource",
        "context",
        "entities",
    }
    assert set(delivered) == expected_keys
    assert set(runtime) == expected_keys

    assert runtime["policy_store_id"] == delivered["policy_store_id"] == STORE_ID
    assert runtime["principal"] == delivered["principal"]
    assert runtime["action"] == delivered["action"]
    assert runtime["resource"] == delivered["resource"]
    assert runtime["entities"] == delivered["entities"]

    # environment matches; the runtime sends only environment (design ›
    # Permission descriptor per tool: no assignedCustomers/order context).
    assert runtime["context"] == {"environment": {"string": ENVIRONMENT}}
    assert delivered["context"]["environment"] == runtime["context"]["environment"]
    assert set(delivered["context"]) == {"environment", "assignedCustomers"}
    assert delivered["context"]["assignedCustomers"] == {"set": []}


def test_permission_gate__environment_context_only_when_descriptor_uses_it() -> None:
    permission = _permission()
    from galaxy_sample_agent.runtime import tool_descriptors as td

    caller = _user("u-2", ("catalogManager",))
    descriptor_without_env = td.ToolDescriptor(
        "updateProductSpecification",
        "product-catalog",
        True,
        td.PermissionDescriptor(ACTION, RESOURCE_TYPE, "id", False, "update {id}"),
    )
    request = permission.build_is_authorized_request(
        caller=caller,
        descriptor=descriptor_without_env,
        arguments=ARGS,
        policy_store_id=STORE_ID,
        environment=None,
    )
    assert request["context"] == {}

    descriptor_with_env = td.ToolDescriptor(
        "updateProductSpecification",
        "product-catalog",
        True,
        td.PermissionDescriptor(ACTION, RESOURCE_TYPE, "id", True, "update {id}"),
    )
    request_with_env = permission.build_is_authorized_request(
        caller=caller,
        descriptor=descriptor_with_env,
        arguments=ARGS,
        policy_store_id=STORE_ID,
        environment=ENVIRONMENT,
    )
    assert request_with_env["context"] == {"environment": {"string": ENVIRONMENT}}


def test_build_is_authorized_request__rejects_invalid_preconditions() -> None:
    permission = _permission()
    from galaxy_sample_agent.runtime import tool_descriptors as td

    descriptor = td.TOOL_DESCRIPTORS[TOOL]
    with pytest.raises(ValueError):
        permission.build_is_authorized_request(
            caller=_user(),
            descriptor=td.ToolDescriptor("readTool", "product-catalog", False, None),
            arguments=ARGS,
            policy_store_id=STORE_ID,
            environment=ENVIRONMENT,
        )
    with pytest.raises(ValueError):
        permission.build_is_authorized_request(
            caller=_client_caller(),
            descriptor=descriptor,
            arguments=ARGS,
            policy_store_id=STORE_ID,
            environment=ENVIRONMENT,
        )
    with pytest.raises(ValueError):
        permission.build_is_authorized_request(
            caller=_user(),
            descriptor=descriptor,
            arguments=ARGS,
            policy_store_id=STORE_ID,
            environment=None,
        )


def test_permission_gate__resource_id_uses_argument_else_collection() -> None:
    client = InMemoryPolicyClient()
    gate = _gate(client)

    gate.check(caller=_user(), tool_name=TOOL, arguments={"lifecycleStatus": "active"})
    gate.check(caller=_user(), tool_name=TOOL, arguments={"id": None})
    gate.check(caller=_user(), tool_name=TOOL, arguments={"id": "ps-2"})

    assert [call["resource"]["entityId"] for call in client.calls] == [
        "collection",
        "collection",
        "ps-2",
    ]
    assert client.calls[0]["resource"]["entityType"] == RESOURCE_TYPE


# --------------------------------------------------------------------------
# Fail-closed matrix (D-3): zero gateway calls, refusal reason, one call
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label,decision,raises,expected_reason,expected_policy_decision",
    [
        pytest.param(
            "explicit_deny",
            EXPLICIT_DENY,
            None,
            "permission_denied",
            EXPLICIT_DENY,
            id="explicit-deny",
        ),
        pytest.param(
            "implicit_deny",
            IMPLICIT_DENY,
            None,
            "permission_denied",
            IMPLICIT_DENY,
            id="implicit-deny",
        ),
        pytest.param(
            "raised_error",
            ALLOW,
            RuntimeError("policy service error"),
            "permission_unavailable",
            None,
            id="raised-error",
        ),
        pytest.param(
            "timeout",
            ALLOW,
            TimeoutError("policy service timed out"),
            "permission_unavailable",
            None,
            id="timeout",
        ),
        pytest.param(
            "throttle",
            ALLOW,
            ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "throttled"}},
                "IsAuthorized",
            ),
            "permission_unavailable",
            None,
            id="throttle",
        ),
        pytest.param(
            "empty_decision",
            "",
            None,
            "permission_unavailable",
            None,
            id="empty-decision",
        ),
        pytest.param(
            "unknown_decision",
            "ALLOWED",
            None,
            "permission_unavailable",
            "ALLOWED",
            id="unknown-decision",
        ),
    ],
)
def test_permission_gate__fail_closed_matrix(
    label: str,
    decision: str,
    raises: BaseException | None,
    expected_reason: str,
    expected_policy_decision: str | None,
) -> None:
    gateway = GatewaySpy()
    seams.set_gateway_transport(gateway)
    client = ScriptedPolicyClient(decision=decision, raises=raises)

    result = _gate(client).check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert label  # keeps the parametrized id visible in failures
    assert result.allowed is False
    assert result.refusal_reason == expected_reason
    assert result.policy_decision == expected_policy_decision
    assert len(client.calls) == 1  # one decision, one call
    assert gateway.calls == []  # refusal before any gateway call


def test_permission_gate__missing_environment_fails_closed_before_policy_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("GALAXY_ENVIRONMENT", raising=False)
    client = InMemoryPolicyClient()
    gateway = GatewaySpy()
    seams.set_gateway_transport(gateway)

    with caplog.at_level(logging.WARNING):
        result = _gate(client).check(
            caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
        )

    assert result.allowed is False
    assert result.refusal_reason == "permission_unavailable"
    assert client.calls == []
    assert gateway.calls == []
    assert any(
        record.levelno >= logging.WARNING
        and "GALAXY_ENVIRONMENT" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("blank_value", ["", "   "])
def test_permission_gate__blank_environment_fails_closed_before_policy_call(
    monkeypatch: pytest.MonkeyPatch, blank_value: str
) -> None:
    monkeypatch.setenv("GALAXY_ENVIRONMENT", blank_value)
    client = InMemoryPolicyClient()

    result = _gate(client).check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "permission_unavailable"
    assert client.calls == []


def test_permission_gate__missing_policy_store_fails_closed_before_policy_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("GALAXY_VP_POLICY_STORE_ID", raising=False)
    client = InMemoryPolicyClient()

    with caplog.at_level(logging.WARNING):
        result = _gate(client).check(
            caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
        )

    assert result.allowed is False
    assert result.refusal_reason == "permission_unavailable"
    assert client.calls == []
    assert any(
        record.levelno >= logging.WARNING
        and "GALAXY_VP_POLICY_STORE_ID" in record.getMessage()
        for record in caplog.records
    )


def test_permission_gate__blank_policy_store_fails_closed_before_policy_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "   ")
    client = InMemoryPolicyClient()

    result = _gate(client).check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "permission_unavailable"
    assert client.calls == []


def test_permission_gate__unknown_tool_raises_without_policy_call() -> None:
    client = InMemoryPolicyClient()
    with pytest.raises(ValueError):
        _gate(client).check(
            caller=_user(), tool_name="deleteProductSpecification", arguments=ARGS
        )
    assert client.calls == []


def test_permission_gate__read_only_tool_raises_without_policy_call() -> None:
    client = InMemoryPolicyClient()
    with pytest.raises(ValueError):
        _gate(client).check(
            caller=_user(), tool_name="listProductSpecification", arguments={}
        )
    assert client.calls == []


# --------------------------------------------------------------------------
# Boto3PolicyClient adapter: camelCase wire shape, 3 s timeout, one attempt
# --------------------------------------------------------------------------


def test_boto3_policy_client__default_client_has_3s_timeout_and_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permission = _permission()
    captured: dict[str, Any] = {}

    class FakeBotoVp:
        def is_authorized(self, **kwargs: Any) -> dict[str, Any]:
            captured["kwargs"] = kwargs
            return {"decision": ALLOW}

    def fake_boto_client(service: str, **kwargs: Any) -> FakeBotoVp:
        captured["service"] = service
        captured["config"] = kwargs.get("config")
        return FakeBotoVp()

    monkeypatch.setattr("boto3.client", fake_boto_client)
    gate = permission.PermissionGate(policy_client=permission.Boto3PolicyClient())

    result = gate.check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is True
    assert captured["service"] == "verifiedpermissions"
    config = captured["config"]
    assert config.connect_timeout == 3
    assert config.read_timeout == 3
    assert config.retries == {"max_attempts": 1, "mode": "standard"}
    assert captured["kwargs"] == {
        "policyStoreId": STORE_ID,
        "principal": {"entityType": "User", "entityId": "u-2"},
        "action": {
            "actionType": "GalaxyIdentity::Action",
            "actionId": ACTION,
        },
        "resource": {"entityType": RESOURCE_TYPE, "entityId": "ps-1"},
        "context": {"contextMap": {"environment": {"string": "dev"}}},
        "entities": {
            "entityList": [
                {
                    "identifier": {"entityType": "User", "entityId": "u-2"},
                    "attributes": {
                        "roles": {"set": [{"string": "catalogManager"}]},
                        "sub": {"string": "u-2"},
                    },
                }
            ]
        },
    }


def test_boto3_policy_client__maps_response_and_omits_entities_when_none() -> None:
    permission = _permission()
    captured: list[dict[str, Any]] = []

    class FakeBotoVp:
        def __init__(self, response: dict[str, Any]) -> None:
            self.response = response

        def is_authorized(self, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return self.response

    adapter = permission.Boto3PolicyClient(
        boto_client=FakeBotoVp({"decision": IMPLICIT_DENY, "errorReason": "Forbidden"})
    )
    result = adapter.is_authorized(
        policy_store_id=STORE_ID,
        principal={"entityType": "Client", "entityId": "c"},
        action={"actionType": "GalaxyIdentity::Action", "actionId": ACTION},
        resource={"entityType": RESOURCE_TYPE, "entityId": "ps-1"},
        context={},
        entities=None,
    )
    assert result.decision == IMPLICIT_DENY
    assert result.reason == "Forbidden"
    assert "entities" not in captured[0]
    assert captured[0]["policyStoreId"] == STORE_ID
    assert captured[0]["context"] == {"contextMap": {}}

    empty_adapter = permission.Boto3PolicyClient(boto_client=FakeBotoVp({}))
    empty_result = empty_adapter.is_authorized(
        policy_store_id=STORE_ID,
        principal={"entityType": "User", "entityId": "u-1"},
        action={"actionType": "GalaxyIdentity::Action", "actionId": ACTION},
        resource={"entityType": RESOURCE_TYPE, "entityId": "ps-1"},
        context={},
        entities=None,
    )
    assert empty_result.decision == ""
    assert empty_result.reason is None


def test_boto3_policy_client__maps_throttle_to_permission_unavailable_single_attempt() -> (
    None
):
    permission = _permission()
    calls = 0

    class ThrottlingBotoVp:
        def is_authorized(self, **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "throttled"}},
                "IsAuthorized",
            )

    gate = permission.PermissionGate(
        policy_client=permission.Boto3PolicyClient(boto_client=ThrottlingBotoVp())
    )
    result = gate.check(
        caller=_user("u-2", ("catalogManager",)), tool_name=TOOL, arguments=ARGS
    )

    assert result.allowed is False
    assert result.refusal_reason == "permission_unavailable"
    assert calls == 1


# --------------------------------------------------------------------------
# Source hygiene: the runtime gate never imports testing or the gateway
# --------------------------------------------------------------------------


def test_permission_module__imports_no_testing_package_and_no_gateway_client() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    source = (root / MODULE_SOURCE).read_text(encoding="utf-8")
    assert "galaxy_sample_agent.testing" not in source
    assert "import testing" not in source
    assert "gateway_client" not in source
    assert "urllib" not in source


def test_permission_gate__public_names_exported() -> None:
    permission = _permission()
    for name in (
        "PermissionGate",
        "PermissionDecision",
        "IsAuthorizedResult",
        "PolicyClient",
        "Boto3PolicyClient",
        "build_is_authorized_request",
    ):
        assert hasattr(permission, name)
