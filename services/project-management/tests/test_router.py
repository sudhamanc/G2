"""Unit tests for the router dispatch (task 4.1): every one of the 16 routes
dispatches to its per-route handler, unknown routes answer a TMF-shaped 404,
and the 401 keeps the TMF Error body with no data disclosed."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ADMIN
from galaxy_common.testing import make_api_event

from project_management import reads, router, writes
from project_management.config import BASE_PATH

#: The 16 contracted operations: (method, path, handler attribute).
ROUTES: list[tuple[str, str, Any]] = [
    ("GET", f"{BASE_PATH}/customerProject", reads.list_customer_project_handler),
    ("POST", f"{BASE_PATH}/customerProject", writes.create_customer_project_handler),
    ("GET", f"{BASE_PATH}/customerProject/{{id}}", reads.get_customer_project_handler),
    (
        "PATCH",
        f"{BASE_PATH}/customerProject/{{id}}",
        writes.patch_customer_project_handler,
    ),
    ("GET", f"{BASE_PATH}/projectSite", reads.list_project_site_handler),
    ("GET", f"{BASE_PATH}/projectSite/{{id}}", reads.get_project_site_handler),
    ("GET", f"{BASE_PATH}/milestone", reads.list_milestone_handler),
    ("GET", f"{BASE_PATH}/milestone/{{id}}", reads.get_milestone_handler),
    ("GET", f"{BASE_PATH}/raItem", reads.list_ra_item_handler),
    ("POST", f"{BASE_PATH}/raItem", writes.create_ra_item_handler),
    ("GET", f"{BASE_PATH}/raItem/{{id}}", reads.get_ra_item_handler),
    ("PATCH", f"{BASE_PATH}/raItem/{{id}}", writes.patch_ra_item_handler),
    ("GET", f"{BASE_PATH}/projectTask", reads.list_project_task_handler),
    ("POST", f"{BASE_PATH}/projectTask", writes.create_project_task_handler),
    ("GET", f"{BASE_PATH}/projectTask/{{id}}", reads.get_project_task_handler),
    ("PATCH", f"{BASE_PATH}/projectTask/{{id}}", writes.patch_project_task_handler),
]


def test_exactly_sixteen_contracted_operations() -> None:
    """T12: the #7 boundary — exactly the 16 contracted operations; no
    appointment (TMF646) and no report resource."""
    assert len(ROUTES) == 16
    resources = {
        path.split("/v5/")[-1].split("/")[0].split("{")[0] for _, path, _ in ROUTES
    }
    assert resources == {
        "customerProject",
        "projectSite",
        "milestone",
        "raItem",
        "projectTask",
    }
    methods = {method for method, _, _ in ROUTES}
    assert methods == {"GET", "POST", "PATCH"}  # no PUT/DELETE


@pytest.mark.parametrize(("method", "path_template", "handler"), ROUTES)
def test_every_route_dispatches(
    method: str, path_template: str, handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each route dispatches to its per-route handler (the dispatch is
    proven by replacing the handler with a sentinel — the router reads the
    handler off the owning module at dispatch time)."""
    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[Any] = []

    def fake_handler(event: Any, context: Any) -> dict[str, Any]:
        called.append((event, context))
        return sentinel

    module = reads if handler in vars(reads).values() else writes
    attr = next(name for name, value in vars(module).items() if value is handler)
    monkeypatch.setattr(module, attr, fake_handler)

    path = path_template.replace("{id}", str(uuid.uuid4()))
    event = make_api_event(method=method, path=path)
    response = router.handler(event, None)
    assert response is sentinel
    assert called


def test_unknown_route_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/appointment"), None
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert response["headers"]["content-type"] == "application/json"
    assert "x-correlation-id" in response["headers"]


def test_unknown_method_on_a_known_route_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 404


def test_wrong_base_path_is_tmf_404() -> None:
    response = router.handler(
        make_api_event(method="GET", path="/tmf-api/somethingElse/v5/customerProject"),
        None,
    )
    assert response["statusCode"] == 404


def test_unauthenticated_request_is_refused_tmf_shape_no_data(
    as_caller: Any, monkeypatch: pytest.MonkeyPatch, dsql: Any
) -> None:
    """401 keeps the TMF Error body; no project data is disclosed."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"


def test_authorized_request_reaches_the_handler(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """A known route authenticates (the verified caller) and reaches its
    handler."""
    as_caller(ADMIN)
    response = router.handler(
        make_api_event(method="GET", path=f"{BASE_PATH}/customerProject"), None
    )
    assert response["statusCode"] == 200
