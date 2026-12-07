"""Unit tests for the identity-access router (the Lambda entry point).

Covers the dispatch contract: each route family reaches its per-resource
handler, an unknown route is answered with a TMF-shaped 404 (carrying the
request's correlation id), and the router delegates to a real handler end to
end.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from identity_access_principals import ADMIN

from identity_access import router

BASE = "/tmf-api/identityAccessManagement/v1"

#: Every contract route family → a representative path.
FAMILIES: dict[str, str] = {
    "role": f"{BASE}/role",
    "userRole": f"{BASE}/userRole",
    "user": f"{BASE}/user",
    "customerAssignment": f"{BASE}/customerAssignment",
    "auditEntry": f"{BASE}/auditEntry",
    "demoCustomer": f"{BASE}/demoCustomer",
    "demoCustomerRecord": f"{BASE}/demoCustomerRecord",
}


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_route_family_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch, family: str
) -> None:
    """Each route family dispatches to its own per-resource handler."""
    called: list[str] = []

    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append(family)
        return {"statusCode": 200, "body": "[]", "headers": {}}

    monkeypatch.setitem(router._DISPATCH, family, spy)
    result = router.handler(make_api_event(method="GET", path=FAMILIES[family]), None)
    assert called == [family]
    assert result["statusCode"] == 200


def test_item_path_dispatches_to_its_family(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``/{resource}/{id}`` path dispatches to the resource family."""
    called: list[str] = []

    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append("role")
        return {"statusCode": 200, "body": "{}", "headers": {}}

    monkeypatch.setitem(router._DISPATCH, "role", spy)
    router.handler(make_api_event(method="GET", path=f"{BASE}/role/abc-123"), None)
    assert called == ["role"]


def test_demo_customer_and_record_are_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """demoCustomer and demoCustomerRecord dispatch to different handlers."""
    seen: list[str] = []
    monkeypatch.setitem(
        router._DISPATCH,
        "demoCustomer",
        lambda e, c: (
            seen.append("demoCustomer")
            or {"statusCode": 200, "body": "[]", "headers": {}}
        ),
    )
    monkeypatch.setitem(
        router._DISPATCH,
        "demoCustomerRecord",
        lambda e, c: (
            seen.append("demoCustomerRecord")
            or {"statusCode": 200, "body": "[]", "headers": {}}
        ),
    )
    router.handler(make_api_event(method="GET", path=f"{BASE}/demoCustomer"), None)
    router.handler(
        make_api_event(method="GET", path=f"{BASE}/demoCustomerRecord"), None
    )
    assert seen == ["demoCustomer", "demoCustomerRecord"]


def test_unknown_route_returns_tmf_404() -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/nonexistent"), None
    )
    assert result["statusCode"] == 404
    body = json.loads(result["body"])
    assert body["code"] != "" and body["reason"] != ""
    assert body["reason"] == "NotFound"
    assert result["headers"]["content-type"] == "application/json"


def test_unknown_route_carries_the_request_correlation_id() -> None:
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/nope",
            headers={"X-Correlation-Id": "corr-xyz"},
        ),
        None,
    )
    assert result["statusCode"] == 404
    # ICA-14: one casing convention — response header keys are lower-cased.
    assert result["headers"]["x-correlation-id"] == "corr-xyz"


def test_malformed_event_is_a_404() -> None:
    result = router.handler({"noRequestContext": True}, None)  # type: ignore[arg-type]
    assert result["statusCode"] == 404


def test_router_reaches_a_real_handler_end_to_end(
    dsql: Any, cognito: Any, vp: Any, as_caller: Any
) -> None:
    """With the fakes wired, the router delegates to the real role handler and
    returns its response (an empty role list → 200 [])."""
    as_caller(ADMIN)
    result = router.handler(make_api_event(method="GET", path=f"{BASE}/role"), None)
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == []
