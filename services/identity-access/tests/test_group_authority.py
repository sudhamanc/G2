"""Unit tests for the group authorization helper and the authority probe
(task 3.1 of add-user-groups).

Covers the design's single decision helper (`identity_access.group_auth.
_authorize_group`) and the `GET /userGroupAuthority` singleton probe
(`identity_access.group_authority`):

- the probe returns 200 with only `platformAdmin`/`groupAdmin` booleans for an
  admin, a group admin and a user with neither authority (`{false, false}`) —
  never any group or user data;
- an admin caller passes through the delivered `adminFullAccess` blanket with
  one `IsAuthorized` call and **no** administered-groups read;
- a non-admin caller resolves its scope (`directory.resolve_scope` with
  `include_administered_groups=True`) and passes `administeredGroups` and
  `targetGroup` into the Cedar decision;
- a Cedar deny is 403 (`request.denied` audit) and a policy outage is 503
  `PolicyServiceUnavailable` (`request.unavailable` audit), before any group
  or user load;
- a directory read failure fails closed: 503 `PolicyServiceUnavailable` + one
  `request.unavailable` audit row (contained 500 when the audit write also
  fails);
- a Client (M2M) token is refused 403 on the probe and the helper.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL
from identity_access_principals import ADMIN, GROUP_ADMIN, M2M, USER, GroupPolicyClient

from identity_access import deps
from identity_access.group_auth import _authorize_group
from identity_access.group_authority import handler

BASE = "/tmf-api/identityAccessManagement/v1"
AUTHORITY_PATH = f"{BASE}/userGroupAuthority"


class FakeLambdaContext:
    function_name = "identity-access-authority-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _request(method: str, path: str, *, query: str = "") -> TmfRequest:
    return parse_request(make_api_event(method=method, path=path, query_string=query))


class _FailingConn:
    """Delegates to a FakeDSQL but raises on the named SQL fragments."""

    def __init__(self, conn: FakeDSQL, fail_fragments: tuple[str, ...]) -> None:
        self._conn = conn
        self._fail_fragments = fail_fragments

    def execute(self, sql: str, params: Any = None) -> Any:
        if any(fragment in sql for fragment in self._fail_fragments):
            raise RuntimeError("DSQL unavailable")
        return self._conn.execute(sql, params)

    def transaction(self) -> Any:
        return self._conn.transaction()


class _FailingProvider:
    """Provider whose connection fails on the given SQL fragments."""

    def __init__(self, conn: FakeDSQL, fail_fragments: tuple[str, ...]) -> None:
        self._conn = _FailingConn(conn, fail_fragments)

    def connect(self) -> _FailingConn:
        return self._conn

    def invalidate(self, conn: Any) -> None:
        pass


def _audit_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


def _probe_event(
    *, query: str = "", headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method="GET", path=AUTHORITY_PATH, query_string=query, headers=headers
    )


# ---------------------------------------------------------------------------
# GET /userGroupAuthority probe
# ---------------------------------------------------------------------------


def test_probe_user_with_neither_authority_returns_false_false_booleans_only(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """The probe returns 200 `{platformAdmin: false, groupAdmin: false}` for an
    authenticated user with neither authority — booleans only, no group or
    user data, and the decision is one Cedar call before any group read."""
    dsql.seed_user_group("Connectivity PMs", admins=["other-sub"])
    deps.set_vp_client(GroupPolicyClient())
    as_caller(USER)
    result = handler(
        _probe_event(headers={"X-Correlation-Id": "corr-probe-1"}), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-correlation-id"] == "corr-probe-1"
    body = json.loads(result["body"])
    assert body == {
        "id": "authority",
        "href": AUTHORITY_PATH,
        "@type": "UserGroupAuthority",
        "platformAdmin": False,
        "groupAdmin": False,
    }
    assert set(body) == {"id", "href", "@type", "platformAdmin", "groupAdmin"}

    # The probe's single Cedar decision: user-group authority on the singleton.
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert len(policy_calls) == 1
    assert policy_calls[0]["action"]["actionId"] == "readUserGroupAuthority"
    assert policy_calls[0]["resource"]["entityType"] == "UserGroupAuthority"
    # The probe reads its administered groups (a user with none got false).
    assert dsql.sql_for("identity_user_group_admin")


def test_probe_group_admin_returns_group_admin_true(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A user listed as a group admin gets `groupAdmin: true`, `platformAdmin:
    false`."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    deps.set_vp_client(GroupPolicyClient())
    as_caller(GROUP_ADMIN)
    result = handler(_probe_event(), FakeLambdaContext())
    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert body["platformAdmin"] is False
    assert body["groupAdmin"] is True
    assert set(body) == {"id", "href", "@type", "platformAdmin", "groupAdmin"}


def test_probe_admin_returns_platform_admin_true(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A platform admin gets `platformAdmin: true` (and `groupAdmin: false`
    when it administers no user group)."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(_probe_event(), FakeLambdaContext())
    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert body["platformAdmin"] is True
    assert body["groupAdmin"] is False


def test_probe_client_token_is_403_and_denied_audited(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A Client (M2M) token holds no permit for the authority probe → 403 with
    a `request.denied` audit row and no administered-groups read."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(M2M)
    result = handler(_probe_event(), FakeLambdaContext())
    assert result["statusCode"] == 403
    body = json.loads(result["body"])
    assert body["code"] and body["reason"] == "Forbidden"
    assert "platformAdmin" not in body and "groupAdmin" not in body
    assert dsql.sql_for("identity_user_group_admin") == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupAuthority"
    assert audits[0]["outcome"] == "denied"


def test_probe_policy_outage_is_503_unavailable_audited(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A policy-service outage fails closed: 503 `PolicyServiceUnavailable`,
    one `request.unavailable` audit row, no data and no directory read."""
    deps.set_vp_client(GroupPolicyClient(outage=True))
    as_caller(USER)
    result = handler(_probe_event(), FakeLambdaContext())
    assert result["statusCode"] == 503
    body = json.loads(result["body"])
    assert body["reason"] == "PolicyServiceUnavailable"
    assert "platformAdmin" not in body
    assert dsql.sql_for("identity_user_group_admin") == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroupAuthority"
    assert audits[0]["outcome"] == "failed"


def test_probe_directory_read_failure_is_503_with_unavailable_audit(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A failing administered-groups read fails closed: 503
    `PolicyServiceUnavailable` with one `request.unavailable` audit row."""
    deps.set_vp_client(GroupPolicyClient())
    deps.set_provider(_FailingProvider(dsql, ("identity_user_group_admin",)))
    as_caller(USER)
    result = handler(_probe_event(), FakeLambdaContext())
    assert result["statusCode"] == 503
    body = json.loads(result["body"])
    assert body["reason"] == "PolicyServiceUnavailable"
    assert "platformAdmin" not in body and "groupAdmin" not in body
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroupAuthority"
    assert audits[0]["outcome"] == "failed"


def test_probe_fields_selection_keeps_required_booleans(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """`fields=` selection still returns the required booleans of the
    authority singleton."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(USER)
    result = handler(_probe_event(query="fields=id"), FakeLambdaContext())
    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert body == {
        "id": "authority",
        "href": AUTHORITY_PATH,
        "@type": "UserGroupAuthority",
        "platformAdmin": False,
        "groupAdmin": False,
    }


# ---------------------------------------------------------------------------
# _authorize_group — the single group decision helper
# ---------------------------------------------------------------------------


def test_authorize_group_admin_makes_one_vp_call_without_administered_groups_read(
    dsql: FakeDSQL,
) -> None:
    """An admin user passes through the delivered blanket with one Cedar call
    and **no** `identity_user_group_admin` read; no scope is resolved."""
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(ADMIN):
        scope = _authorize_group("manageUserGroup", "UserGroup", resource_id="g-1")

    assert scope is None
    assert dsql.sql_for("identity_user_group_admin") == []
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert len(policy_calls) == 1
    assert policy_calls[0]["action"]["actionId"] == "manageUserGroup"
    assert policy_calls[0]["resource"] == {
        "entityType": "UserGroup",
        "entityId": "g-1",
    }
    assert "administeredGroups" not in policy_calls[0]["context"]


def test_authorize_group_group_admin_resolves_scope_and_passes_target(
    dsql: FakeDSQL,
) -> None:
    """A group admin gets its administered scope from one resolution and the
    decision carries `administeredGroups` and `targetGroup`."""
    group_id = dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(GROUP_ADMIN):
        scope = _authorize_group(
            "readUserGroup",
            "UserGroup",
            resource_id=str(group_id),
            target_group=str(group_id),
        )

    assert scope is not None
    assert scope.administered_groups == [str(group_id)]
    assert len(dsql.sql_for("identity_user_group_admin")) == 1
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert len(policy_calls) == 1
    assert policy_calls[0]["action"]["actionId"] == "readUserGroup"
    assert policy_calls[0]["resource"] == {
        "entityType": "UserGroup",
        "entityId": str(group_id),
    }
    assert policy_calls[0]["context"]["administeredGroups"] == {
        "set": [{"string": str(group_id)}]
    }
    assert policy_calls[0]["context"]["targetGroup"] == {"string": str(group_id)}


def test_authorize_group_group_admin_allowed_on_own_membership(
    dsql: FakeDSQL,
) -> None:
    """A group admin is allowed to manage membership of the group it
    administers (collection resource, `targetGroup` in context)."""
    group_id = dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(GROUP_ADMIN):
        scope = _authorize_group(
            "manageGroupMembership",
            "UserGroupMember",
            target_group=str(group_id),
        )

    assert scope is not None
    assert scope.administered_groups == [str(group_id)]
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls[0]["resource"] == {
        "entityType": "UserGroupMember",
        "entityId": "collection",
    }
    assert policy_calls[0]["context"]["targetGroup"] == {"string": str(group_id)}


def test_authorize_group_group_admin_denied_on_other_group(dsql: FakeDSQL) -> None:
    """A group admin is refused 403 for a group it does not administer, with a
    `request.denied` audit row written by the decision helper."""
    own_group = dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    other_group = dsql.seed_user_group("Other group", admins=["other-sub"])
    assert own_group != other_group
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        _authorize_group(
            "manageGroupMembership",
            "UserGroupMember",
            target_group=str(other_group),
        )

    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls[0]["context"]["administeredGroups"] == {
        "set": [{"string": str(own_group)}]
    }
    assert policy_calls[0]["context"]["targetGroup"] == {"string": str(other_group)}
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "denied"


def test_authorize_group_user_without_authority_is_denied(dsql: FakeDSQL) -> None:
    """A user with neither admin role nor group-admin designation is refused
    403 by Cedar (empty `administeredGroups` set)."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(USER), pytest.raises(TmfApiError) as exc_info:
        _authorize_group("readUserGroup", "UserGroupCollection")

    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls[0]["context"]["administeredGroups"] == {"set": []}
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupCollection"
    assert audits[0]["outcome"] == "denied"


def test_authorize_group_client_is_403_without_group_read(dsql: FakeDSQL) -> None:
    """A Client (M2M) principal gets no group context and no permit → 403;
    no administered-groups read runs."""
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(M2M), pytest.raises(TmfApiError) as exc_info:
        _authorize_group("manageGroupMembership", "UserGroupMember", target_group="g-1")

    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert dsql.sql_for("identity_user_group_admin") == []
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert len(policy_calls) == 1
    assert "administeredGroups" not in policy_calls[0]["context"]
    assert "targetGroup" not in policy_calls[0]["context"]


def test_authorize_group_non_admin_scope_read_failure_is_503_with_audit(
    dsql: FakeDSQL,
) -> None:
    """A scope read failure for a non-admin fails closed: 503
    `PolicyServiceUnavailable`, one `request.unavailable` audit row, no VP
    call."""
    deps.set_vp_client(GroupPolicyClient())
    deps.set_provider(_FailingProvider(dsql, ("identity_user_group_member",)))

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        _authorize_group("readUserGroup", "UserGroupCollection")

    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroupCollection"
    assert audits[0]["outcome"] == "failed"


def test_authorize_group_scope_read_and_audit_failure_is_contained_500(
    dsql: FakeDSQL,
) -> None:
    """When the directory outage also breaks the audit write, the request
    stays denied as the contained 500 (RuntimeError) with no VP call."""
    deps.set_vp_client(GroupPolicyClient())
    deps.set_provider(
        _FailingProvider(dsql, ("identity_user_group_member", "identity_audit_entry"))
    )

    with use_caller(GROUP_ADMIN), pytest.raises(RuntimeError, match="stays denied"):
        _authorize_group("readUserGroup", "UserGroupCollection")

    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls == []


def test_authorize_group_requires_a_verified_caller(dsql: FakeDSQL) -> None:
    """Defensive: the helper raises when called without an authenticated
    caller (no Cedar call, no data)."""
    deps.set_vp_client(GroupPolicyClient())

    with pytest.raises(RuntimeError):
        _authorize_group("readUserGroup", "UserGroupCollection")


# ---------------------------------------------------------------------------
# Ensure the helper signature matches the design (keyword/positional names)
# ---------------------------------------------------------------------------


def test_authorize_group_accepts_optional_resource_id_and_target_group(
    dsql: FakeDSQL,
) -> None:
    """The helper's signature is `(action, resource, resource_id=None,
    target_group=None)`; omitting the optional arguments targets the
    collection."""
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(ADMIN):
        assert _authorize_group("manageUserGroup", "UserGroup") is None

    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls[0]["resource"]["entityId"] == "collection"
    assert "targetGroup" not in policy_calls[0]["context"]


def test_probe_get_with_idempotency_key_is_not_wrapped(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A GET carrying `Idempotency-Key` is never idempotency-wrapped (no
    DynamoDB write) and still returns the probe body."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(USER)
    result = handler(
        _probe_event(headers={"Idempotency-Key": "key-probe-1"}), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    assert json.loads(result["body"])["@type"] == "UserGroupAuthority"


def test_authorize_group_scope_includes_group_covered_customers(
    dsql: FakeDSQL,
) -> None:
    """The scope returned for a non-admin is the resolved effective coverage:
    group-covered customers of a group the caller is a member of appear in
    `assigned_customers` and are passed as `assignedCustomers` to Cedar."""
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=[GROUP_ADMIN.subject],
        members=[GROUP_ADMIN.subject],
        covered_customers=["customer-b"],
    )
    deps.set_vp_client(GroupPolicyClient())

    with use_caller(GROUP_ADMIN):
        scope = _authorize_group(
            "readUserGroup",
            "UserGroup",
            resource_id=str(group_id),
            target_group=str(group_id),
        )

    assert scope is not None
    assert scope.assigned_customers == ["customer-b"]
    policy_calls = deps.get_vp_client().calls  # type: ignore[union-attr]
    assert policy_calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": "customer-b"}]
    }


def test_unknown_method_on_probe_is_404(dsql: FakeDSQL, as_caller: Any) -> None:
    """Only GET is a probe operation; another method is a TMF 404."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(USER)
    result = handler(
        make_api_event(method="POST", path=AUTHORITY_PATH), FakeLambdaContext()
    )
    assert result["statusCode"] == 404
