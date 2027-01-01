"""Router dispatch tests for the user-group routes (add-user-groups task 3.5).

The delivered route families are covered in ``test_identity_access_router.py``.
This module pins the three additive dispatch keys in ``router._DISPATCH``
(``userGroup``, ``userGroupMember``, ``userGroupAuthority``) and the extended
``GET /user?search=`` route:

- every new method + path reaches its intended per-resource handler by exact
  first-segment equality (``userGroup`` never collides with ``userGroupMember``,
  ``userGroupAuthority`` or ``user``);
- an unknown route under a user-group prefix stays a TMF-shaped 404;
- through the real handlers: an admin creates a group (201 + ``Location``) and
  lists groups (200 with paging headers), the authority probe answers booleans
  only (``platformAdmin``/``groupAdmin``), a machine Client token is refused
  403 on every new route, and a policy outage fails closed 503
  ``PolicyServiceUnavailable``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from identity_access_fakedb import FakeDSQL
from identity_access_principals import (
    ADMIN,
    M2M,
    USER,
    GroupPolicyClient,
)

from identity_access import (
    deps,
    group_authority,
    group_members,
    groups,
    router,
)

BASE = "/tmf-api/identityAccessManagement/v1"

#: A well-formed group/membership uuid for paths and bodies (no row exists).
SOME_ID = "11111111-1111-1111-1111-111111111111"

#: Every new route: (method, path, query string, resource family).
NEW_ROUTES: list[tuple[str, str, str, str]] = [
    ("GET", f"{BASE}/userGroup", "", "userGroup"),
    ("POST", f"{BASE}/userGroup", "", "userGroup"),
    ("GET", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
    ("PATCH", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
    ("DELETE", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
    ("POST", f"{BASE}/userGroupMember", "", "userGroupMember"),
    ("DELETE", f"{BASE}/userGroupMember/{SOME_ID}", "", "userGroupMember"),
    ("GET", f"{BASE}/userGroupAuthority", "", "userGroupAuthority"),
    ("GET", f"{BASE}/user", "search=pm-", "user"),
]

#: New routes exercised with a Client (M2M) token:
#: (method, path, query string, body, needs an Idempotency-Key).
CLIENT_ROUTES: list[tuple[str, str, str, Any, bool]] = [
    ("GET", f"{BASE}/userGroup", "", None, False),
    ("POST", f"{BASE}/userGroup", "", {}, True),
    ("GET", f"{BASE}/userGroup/{SOME_ID}", "", None, False),
    ("PATCH", f"{BASE}/userGroup/{SOME_ID}", "", {}, True),
    ("DELETE", f"{BASE}/userGroup/{SOME_ID}", "", None, True),
    (
        "POST",
        f"{BASE}/userGroupMember",
        "",
        {"group": {"id": SOME_ID}, "user": {"id": "pm-2"}},
        True,
    ),
    ("DELETE", f"{BASE}/userGroupMember/{SOME_ID}", "", None, True),
    ("GET", f"{BASE}/userGroupAuthority", "", None, False),
    ("GET", f"{BASE}/user", "search=pm-", None, False),
]

#: New routes exercised under a policy-service outage: same tuple shape.
OUTAGE_ROUTES: list[tuple[str, str, str, Any, bool]] = [
    ("GET", f"{BASE}/userGroup", "", None, False),
    ("POST", f"{BASE}/userGroup", "", {}, True),
    ("GET", f"{BASE}/userGroup/{SOME_ID}", "", None, False),
    ("PATCH", f"{BASE}/userGroup/{SOME_ID}", "", {}, True),
    ("DELETE", f"{BASE}/userGroup/{SOME_ID}", "", None, True),
    ("POST", f"{BASE}/userGroupMember", "", {}, True),
    ("DELETE", f"{BASE}/userGroupMember/{SOME_ID}", "", None, True),
    ("GET", f"{BASE}/userGroupAuthority", "", None, False),
    ("GET", f"{BASE}/user", "search=pm-", None, False),
]


class FakeLambdaContext:
    function_name = "identity-access-router-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _event(
    method: str,
    path: str,
    *,
    query_string: str = "",
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return make_api_event(
        method=method,
        path=path,
        query_string=query_string,
        body=body,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Dispatch table and routing
# ---------------------------------------------------------------------------


def test_dispatch_table_maps_new_families_to_their_handlers() -> None:
    """The three additive families map to their delivered handler callables."""
    assert router._DISPATCH["userGroup"] is groups.handler
    assert router._DISPATCH["userGroupMember"] is group_members.handler
    assert router._DISPATCH["userGroupAuthority"] is group_authority.handler


@pytest.mark.parametrize(("method", "path", "query_string", "family"), NEW_ROUTES)
def test_new_route_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    query_string: str,
    family: str,
) -> None:
    """Each new method + path reaches its intended resource handler; the
    extended ``GET /user?search=`` stays on the ``user`` handler."""
    assert family in router._DISPATCH, f"router._DISPATCH is missing {family!r}"
    called: list[str] = []

    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append(family)
        return {"statusCode": 200, "body": "{}", "headers": {}}

    monkeypatch.setitem(router._DISPATCH, family, spy)
    result = router.handler(_event(method, path, query_string=query_string), None)
    assert called == [family]
    assert result["statusCode"] == 200


def test_user_and_user_group_families_do_not_misroute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``user`` and the three ``userGroup*`` families stay distinct: exact
    segment equality never lets a longer family name capture another path."""
    families = ("user", "userGroup", "userGroupMember", "userGroupAuthority")
    seen: list[str] = []
    for family in families:
        assert family in router._DISPATCH, f"router._DISPATCH is missing {family!r}"

        def spy(
            event: dict[str, Any], context: Any, _family: str = family
        ) -> dict[str, Any]:
            seen.append(_family)
            return {"statusCode": 200, "body": "{}", "headers": {}}

        monkeypatch.setitem(router._DISPATCH, family, spy)

    requests: list[tuple[str, str, str, str]] = [
        ("GET", f"{BASE}/user", "", "user"),
        ("GET", f"{BASE}/user", "search=pm-", "user"),
        ("GET", f"{BASE}/user/pm-1", "", "user"),
        ("GET", f"{BASE}/userGroup", "", "userGroup"),
        ("POST", f"{BASE}/userGroup", "", "userGroup"),
        ("GET", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
        ("PATCH", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
        ("DELETE", f"{BASE}/userGroup/{SOME_ID}", "", "userGroup"),
        ("POST", f"{BASE}/userGroupMember", "", "userGroupMember"),
        ("DELETE", f"{BASE}/userGroupMember/{SOME_ID}", "", "userGroupMember"),
        ("GET", f"{BASE}/userGroupAuthority", "", "userGroupAuthority"),
    ]
    for method, path, query_string, _expected in requests:
        router.handler(_event(method, path, query_string=query_string), None)
    assert seen == [expected for _, _, _, expected in requests]


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/userGroups",
        f"{BASE}/userGroupRole",
        f"{BASE}/userGroupMemberRole",
        f"{BASE}/userGroupAuthorityStatus",
    ],
)
def test_unknown_route_under_a_user_group_prefix_is_404(path: str) -> None:
    """A segment that merely starts with a family name is not a family (no
    prefix matching): it stays a TMF-shaped 404."""
    result = router.handler(_event("GET", path), None)
    assert result["statusCode"] == 404
    body = json.loads(result["body"])
    assert body["code"]
    assert body["reason"] == "NotFound"


# ---------------------------------------------------------------------------
# Router → real handler end to end (fakes wired, no mocks of the handlers)
# ---------------------------------------------------------------------------


def test_router_post_user_group_reaches_the_groups_handler_end_to_end(
    dsql: FakeDSQL, as_caller: Any, moto_table: str
) -> None:
    """The router delegates ``POST /userGroup`` to the real handler: an admin
    creates a group and receives 201 + ``Location`` + the ``UserGroup`` body
    with the request's correlation id echoed."""
    dsql.seed(
        "identity_user",
        [{"id": uuid.uuid4(), "user_id": "pm-1", "status": "active"}],
    )
    dsql.seed(
        "identity_demo_customer",
        [
            {
                "id": uuid.uuid4(),
                "customer_key": "customer-b",
                "name": "Customer B",
            }
        ],
    )
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = router.handler(
        _event(
            "POST",
            f"{BASE}/userGroup",
            body={
                "name": "Connectivity PMs",
                "administrators": [{"id": "pm-1"}],
                "coveredCustomers": [{"id": "customer-b"}],
            },
            headers={
                "Idempotency-Key": "key-router-group-1",
                "X-Correlation-Id": "corr-router-1",
            },
        ),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 201
    body = json.loads(result["body"])
    assert body["@type"] == "UserGroup"
    assert body["name"] == "Connectivity PMs"
    assert result["headers"]["location"] == body["href"]
    assert result["headers"]["x-correlation-id"] == "corr-router-1"


def test_router_get_user_group_reaches_the_groups_handler_end_to_end(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """The router delegates ``GET /userGroup`` to the real handler: an admin
    sees the empty collection with TMF630 paging headers."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = router.handler(_event("GET", f"{BASE}/userGroup"), FakeLambdaContext())
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"


@pytest.mark.parametrize(("caller", "platform_admin"), [(ADMIN, True), (USER, False)])
def test_router_get_user_group_authority_reaches_the_probe_handler(
    dsql: FakeDSQL, as_caller: Any, caller: Any, platform_admin: bool
) -> None:
    """The router delegates ``GET /userGroupAuthority`` to the probe handler:
    booleans only, no group or user data."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(caller)
    result = router.handler(
        _event("GET", f"{BASE}/userGroupAuthority"), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert set(body) == {"id", "href", "@type", "platformAdmin", "groupAdmin"}
    assert body["@type"] == "UserGroupAuthority"
    assert body["platformAdmin"] is platform_admin
    assert body["groupAdmin"] is False


# ---------------------------------------------------------------------------
# Fail-closed boundaries through the router
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "query_string", "body", "needs_key"), CLIENT_ROUTES
)
def test_client_token_is_403_on_every_new_route(
    dsql: FakeDSQL,
    as_caller: Any,
    moto_table: str,
    method: str,
    path: str,
    query_string: str,
    body: Any,
    needs_key: bool,
) -> None:
    """A machine Client token holds no permit for any new group action: the
    router reaches the real handler and it fails closed 403."""
    deps.set_vp_client(GroupPolicyClient())
    as_caller(M2M)
    headers = {"Idempotency-Key": "key-router-client"} if needs_key else {}
    result = router.handler(
        _event(
            method,
            path,
            query_string=query_string,
            body=body,
            headers=headers,
        ),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 403
    response_body = json.loads(result["body"])
    assert response_body["code"]
    assert response_body["reason"] == "Forbidden"


@pytest.mark.parametrize(
    ("method", "path", "query_string", "body", "needs_key"), OUTAGE_ROUTES
)
def test_policy_outage_is_503_on_every_new_route(
    dsql: FakeDSQL,
    as_caller: Any,
    moto_table: str,
    method: str,
    path: str,
    query_string: str,
    body: Any,
    needs_key: bool,
) -> None:
    """A policy-service outage fails closed 503 ``PolicyServiceUnavailable``
    on every new route before any write."""
    deps.set_vp_client(GroupPolicyClient(outage=True))
    as_caller(ADMIN)
    headers = {"Idempotency-Key": "key-router-outage"} if needs_key else {}
    result = router.handler(
        _event(
            method,
            path,
            query_string=query_string,
            body=body,
            headers=headers,
        ),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 503
    response_body = json.loads(result["body"])
    assert response_body["reason"] == "PolicyServiceUnavailable"
    assert "items" not in response_body
