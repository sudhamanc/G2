"""Router tests (task 4.1): dispatch of every contracted route, the TMF-
shaped 404 for unknown routes, the 401 TMF shape with no data disclosed,
403 for a non-admin rule write with no rule stored, and 503 on policy
outage (fail closed — never 403, never open)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.testing import make_api_event
from testkit import ADMIN, OPS, FakePolicyClient

from notifications import router
from notifications.config import BASE_PATH

#: The twelve contracted operations (method, path, handler module.attr).
ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/notificationRule", "rules.list_notification_rule_handler"),
    ("POST", f"{BASE_PATH}/notificationRule", "rules.create_notification_rule_handler"),
    (
        "GET",
        f"{BASE_PATH}/notificationRule/{{id}}",
        "rules.retrieve_notification_rule_handler",
    ),
    (
        "PATCH",
        f"{BASE_PATH}/notificationRule/{{id}}",
        "rules.patch_notification_rule_handler",
    ),
    ("GET", f"{BASE_PATH}/notification", "notifications.list_notification_handler"),
    (
        "GET",
        f"{BASE_PATH}/notification/unreadCount",
        "notifications.unread_count_handler",
    ),
    (
        "GET",
        f"{BASE_PATH}/notification/{{id}}",
        "notifications.get_notification_handler",
    ),
    (
        "POST",
        f"{BASE_PATH}/notification/{{id}}/read",
        "notifications.mark_notification_read_handler",
    ),
    (
        "GET",
        f"{BASE_PATH}/notificationDelivery",
        "ops.list_notification_delivery_handler",
    ),
    (
        "POST",
        f"{BASE_PATH}/notificationDelivery/{{id}}/resend",
        "ops.resend_notification_delivery_handler",
    ),
    (
        "GET",
        f"{BASE_PATH}/notificationUnresolvedResolution",
        "ops.list_notification_unresolved_resolution_handler",
    ),
    ("POST", f"{BASE_PATH}/deadlineSweep", "ops.trigger_deadline_sweep_handler"),
]


def test_exactly_twelve_contracted_operations() -> None:
    assert len(ROUTES) == 12
    resources = {
        path.split("/v1/")[-1].split("/")[0].split("{")[0] for _, path, _ in ROUTES
    }
    assert resources == {
        "notificationRule",
        "notification",
        "notificationDelivery",
        "notificationUnresolvedResolution",
        "deadlineSweep",
    }


@pytest.mark.parametrize(("method", "path_template", "handler_path"), ROUTES)
def test_every_route_dispatches(
    method: str, path_template: str, handler_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each contracted route dispatches to its per-route handler (the
    dispatch table is total over the contract)."""
    import importlib

    sentinel = object()

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        return {"statusCode": 200, "body": "{}", "headers": {}, "_sentinel": sentinel}

    # The router reads the handler attribute at dispatch time — patch the
    # module attribute it references (the object form; the string form
    # misresolves against the ``notifications.notifications`` submodule).
    module_name, attr = handler_path.rsplit(".", 1)
    module = importlib.import_module(f"notifications.{module_name}")
    monkeypatch.setattr(module, attr, fake_handler)
    path = path_template.replace("{id}", str(uuid.uuid4()))
    response = router.handler(make_api_event(method=method, path=path), None)
    assert response.get("_sentinel") is sentinel


def test_unknown_route_is_a_tmf_404() -> None:
    """An unmatched route is answered directly — a TMF-shaped 404 (it
    addresses no protected data)."""
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/nonexistent"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    # The correlation header is carried even on the 404.
    assert "x-correlation-id" in response["headers"]


def test_wrong_method_on_a_known_resource_is_a_404() -> None:
    response = router.handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/notificationRule"), None
    )
    assert response["statusCode"] == 404


def test_unauthenticated_request_is_refused_tmf_shape_no_data(
    fake_db: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """401 keeps the TMF Error body (non-empty code/reason); no data is
    disclosed."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="Unauthorized")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/notification"), None
    )
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"]  # non-empty
    # No notification data disclosed.
    assert "title" not in body


def test_non_admin_rule_write_is_403_with_no_rule_stored(
    fake_db: FakeDSQL, as_caller: Any, idempotency: str
) -> None:
    """The spec scenario: an unauthorized caller is a TMF-shaped 403 and no
    rule is stored."""
    as_caller(OPS)  # order-operations, not admin
    import os

    os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
    from notifications import deps

    deps.set_vp_client(FakePolicyClient(decision="DENY"))
    fake_db.tables.setdefault("notification_rule", [])
    response = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/notificationRule",
            headers={"Idempotency-Key": "k-1"},
            body={
                "name": "x",
                "category": "jeopardy",
                "triggerKind": "event",
                "eventTypes": ["PlanJeopardyRaisedEvent"],
                "channels": ["in-app"],
                "recipientSpecifiers": [{"kind": "projectPm"}],
                "severity": "info",
                "inAppTitleTemplate": "t",
                "inAppBodyTemplate": "b",
                "emailSubjectTemplate": "s",
                "emailBodyTemplate": "e",
            },
        ),
        None,
    )
    assert response["statusCode"] == 403
    assert json.loads(response["body"])["reason"] == "Forbidden"
    assert fake_db.tables["notification_rule"] == []  # no rule stored


def test_policy_outage_is_503_fail_closed(fake_db: FakeDSQL, as_caller: Any) -> None:
    """VP unavailable → 503 ``PolicyServiceUnavailable`` on every authorized
    surface — fail closed, never open, never 403."""
    import os

    os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
    as_caller(ADMIN)
    from notifications import deps

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/notificationRule"), None
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"


def test_user_endpoints_carry_no_policy(fake_db: FakeDSQL, as_caller: Any) -> None:
    """The user endpoints (list/get/unreadCount/mark-read) require no
    policy — the recipient is the token subject (structural scoping). A
    DENYING policy client must not block them."""
    as_caller(ADMIN)
    from notifications import deps

    deps.set_vp_client(FakePolicyClient(decision="DENY"))
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/notification"), None
    )
    assert response["statusCode"] == 200  # not 403 — no policy on this surface


def test_literal_unreadcount_path_wins_over_id_template(
    fake_db: FakeDSQL, as_caller: Any
) -> None:
    """The router matches literal segments before the ``{id}`` template."""
    as_caller(ADMIN)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/notification/unreadCount"), None
    )
    assert response["statusCode"] == 200
    assert "@type" in json.loads(response["body"]) or "unreadCount" in json.loads(
        response["body"]
    )
