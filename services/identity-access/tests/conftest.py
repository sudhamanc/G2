"""Test configuration for the identity-access suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, a fake Cognito client and the in-memory DSQL.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider
from identity_access_principals import ADMIN, M2M, PM  # noqa: F401  (re-exported for tests)

from identity_access import deps


class FakePolicyClient:
    """Records decisions; returns a scripted decision, evaluates the new
    assignment permits, or raises.

    Every call is recorded with its full context — including the opt-in group
    context keys ``memberGroups``, ``targetUserGroups``, ``targetGroup`` and
    ``administeredGroups`` (assign-projects-through-user-groups task 1.4).

    - ``decision`` scripts the raw result (default ``"ALLOW"`` for the
      delivered handler tests); ``raises`` raises a specific exception.
    - With ``evaluate=True`` the fake instead evaluates the Cedar permits of
      the new ``GroupQueue``, ``GroupTarget`` and ``AssignmentTarget``
      resource types from the recorded context (design › Security › Cedar
      permits): ``manageProjectAssignment`` on ``GroupQueue`` (the claim
      permit ``memberGroups.contains(targetGroup)`` and the group-admin assign
      permit ``administeredGroups.contains(targetGroup) &&
      targetUserGroups.contains(targetGroup)``, each key guarded by a
      presence check), ``manageProjectAssignment`` on ``GroupTarget`` (admin
      only), ``readAssignmentTarget`` on ``AssignmentTarget`` (admin of the
      named group) and ``readProjectData`` on ``GroupQueue`` (named group
      member/admin, or the collection form with a non-empty membership or
      administration set). The ``admin`` role passes every action (the
      delivered ``adminFullAccess`` blanket) and a ``Client`` principal holds
      no permit (``principal is User``); every other case is
      ``IMPLICIT_DENY``.
    """

    def __init__(
        self,
        decision: str = "ALLOW",
        raises: Exception | None = None,
        *,
        evaluate: bool = False,
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.evaluate = evaluate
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
        if self.evaluate:
            return IsAuthorizedResult(
                decision=self._decide(principal, action, resource, context, entities)
            )
        return IsAuthorizedResult(decision=self.decision)

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes", {})
        raw_roles = attributes.get("roles", {}).get("set", [])
        return {
            str(item["string"])
            for item in raw_roles
            if isinstance(item, dict) and item.get("string") is not None
        }

    @staticmethod
    def _cedar_string_set(value: Any) -> set[str]:
        """Read a Cedar set (``{"set": [{"string": …}]}``) or a plain list."""
        if isinstance(value, dict):
            raw = value.get("set", [])
            return {
                str(item["string"])
                for item in raw
                if isinstance(item, dict) and item.get("string") is not None
            }
        if isinstance(value, (list, tuple, set)):
            return {str(item) for item in value}
        return set()

    @staticmethod
    def _cedar_string(value: Any) -> str | None:
        """Read a Cedar string (``{"string": …}``) or a plain string."""
        if isinstance(value, dict):
            raw = value.get("string")
            return str(raw) if raw is not None else None
        if isinstance(value, str):
            return value
        return None

    @classmethod
    def _has_contains(cls, context: dict[str, Any], key: str, item: str | None) -> bool:
        """``context has <key> && context.<key>.contains(item)``."""
        return (
            key in context
            and item is not None
            and item in cls._cedar_string_set(context.get(key))
        )

    @classmethod
    def _has_non_empty(cls, context: dict[str, Any], key: str) -> bool:
        """``context has <key> && !context.<key>.isEmpty()``."""
        return key in context and bool(cls._cedar_string_set(context.get(key)))

    def _decide(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if principal.get("entityType") == "Client":
            return "IMPLICIT_DENY"
        if "admin" in self._roles(entities):
            return "ALLOW"
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")
        target = self._cedar_string(context.get("targetGroup"))
        if action_id == "manageProjectAssignment":
            if resource_type == "GroupQueue":
                # Group-admin assign to a member of the same group.
                if self._has_contains(
                    context, "administeredGroups", target
                ) and self._has_contains(context, "targetUserGroups", target):
                    return "ALLOW"
                # A member claims a project waiting in that group's queue.
                if self._has_contains(context, "memberGroups", target):
                    return "ALLOW"
                return "IMPLICIT_DENY"
            # GroupTarget has no permit except the admin blanket above.
            return "IMPLICIT_DENY"
        if action_id == "readAssignmentTarget":
            if resource_type == "AssignmentTarget" and self._has_contains(
                context, "administeredGroups", target
            ):
                return "ALLOW"
            return "IMPLICIT_DENY"
        if action_id == "readProjectData":
            if resource_type == "GroupQueue":
                if "targetGroup" in context:
                    if self._has_contains(
                        context, "administeredGroups", target
                    ) or self._has_contains(context, "memberGroups", target):
                        return "ALLOW"
                    return "IMPLICIT_DENY"
                if self._has_non_empty(
                    context, "administeredGroups"
                ) or self._has_non_empty(context, "memberGroups"):
                    return "ALLOW"
                return "IMPLICIT_DENY"
            return "IMPLICIT_DENY"
        return "IMPLICIT_DENY"


class FakeCognito:
    """In-memory Cognito admin client (groups, memberships, disabled users).

    Mirrors the directory's sub-vs-username distinction (test-cld-1): the
    admin APIs take the **username**, and a username that is not a registered
    directory user raises ``UserNotFoundException`` exactly like the real
    service — so a handler that passes a sub where a username belongs fails
    here instead of in the deployed environment (the blind spot that let the
    defect through the moto-based suites).
    """

    def __init__(self) -> None:
        self.groups: set[str] = set()
        self.memberships: dict[str, set[str]] = {}
        self.disabled: set[str] = set()
        #: sub → username (the directory's identity mapping).
        self.users: dict[str, str] = {}

    def register_user(self, sub: str, username: str) -> None:
        """Register a directory user (sub → username)."""
        self.users[sub] = username

    def username_for_sub(self, sub: str) -> str | None:
        return self.users.get(sub)

    def _require_username(self, username: str, operation: str) -> None:
        if username not in self.users.values():
            from botocore.exceptions import ClientError

            raise ClientError(
                {
                    "Error": {
                        "Code": "UserNotFoundException",
                        "Message": f"{operation}: user not found: {username}",
                    }
                },
                operation,
            )

    def create_group(self, name: str) -> None:
        self.groups.add(name)

    def delete_group(self, name: str) -> None:
        self.groups.discard(name)

    def add_user_to_group(self, group_name: str, username: str) -> None:
        self._require_username(username, "AdminAddUserToGroup")
        self.memberships.setdefault(group_name, set()).add(username)

    def remove_user_from_group(self, group_name: str, username: str) -> None:
        self._require_username(username, "AdminRemoveUserFromGroup")
        self.memberships.get(group_name, set()).discard(username)

    def admin_disable_user(self, username: str) -> dict[str, Any]:
        self._require_username(username, "AdminDisableUser")
        self.disabled.add(username)
        return {"Attributes": [{"Name": "sub", "Value": username}]}


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    yield
    deps.reset()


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
def cognito() -> FakeCognito:
    client = FakeCognito()
    deps.set_cognito(client)
    return client


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def moto_table(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for full-handler command tests. The
    moto backend is session-scoped; the table is recreated per test (~1ms) so
    each test starts empty."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-identity-test")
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
