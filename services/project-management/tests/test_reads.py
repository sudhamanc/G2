"""Unit tests for the list/get handlers (task 4.2) — the spec scenarios
"Collection retrieval carries paging headers", "Missing project returns 404",
"Unassigned customer is refused", "Assigned customer is allowed", plus the
401 TMF shape, the ``fields=`` allow-list both ways and the sub-resource
reads."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, domain, reads, repository
from project_management.config import BASE_PATH


def _get(handler: Any, path: str, query: str = "") -> dict[str, Any]:
    return handler(make_api_event(method="GET", path=path, query_string=query), None)


@pytest.fixture
def seeded(dsql: Any, publisher: Any) -> dict[str, Any]:
    """A project for the assigned customer (c-1) with a site, an order, an
    item, a milestone, a RAID item and a task — plus a project for the
    UNASSIGNED customer (c-2)."""
    from conftest import make_order  # noqa: F401 — order shape helper

    def work(conn: Any) -> dict[str, Any]:
        project = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        site, _ = repository.find_or_create_site(
            conn,
            project_id=str(project["id"]),
            site_code="site-a",
            site_name="Site A",
            place_ref={"code": "site-a"},
        )
        due = datetime(2027, 3, 31, tzinfo=UTC)
        order, _ = repository.find_or_create_order(
            conn,
            project_id=str(project["id"]),
            order_id=str(uuid.uuid4()),
            order_state="inProgress",
            requested_completion_date=due,
        )
        repository.link_order_site(
            conn, order_project_id=str(order["id"]), site_id=str(site["id"])
        )
        repository.find_or_create_order_item(
            conn,
            order_project_id=str(order["id"]),
            order_item_id="oi-1",
            state="inProgress",
        )
        # The roll-up is current from the first trigger (as ensure_project
        # does) — recompute it for the seeded site.
        from project_management import domain

        repository.update_site_rollup(
            conn,
            site_id=str(site["id"]),
            rolled_up_status=domain.rollup_site_status(
                repository.item_states_for_site(conn, str(site["id"]))
            ),
        )
        repository.find_or_create_milestone(
            conn,
            project_id=str(project["id"]),
            order_project_id=str(order["id"]),
            name="Order completion",
            due_date=due,
        )
        repository.insert_ra_item(
            conn,
            item_id=str(uuid.uuid4()),
            project_id=str(project["id"]),
            site_id=str(site["id"]),
            ra_type="risk",
            title="Cabling risk",
            description=None,
            owner="pm-1",
            status="open",
            due_date=None,
            transitions="[]",
            created_by="pm-1",
        )
        repository.insert_task(
            conn,
            item_id=str(uuid.uuid4()),
            project_id=str(project["id"]),
            site_id=None,
            title="Survey site",
            description=None,
            owner="pm-1",
            status="open",
            due_date=None,
            transitions="[]",
            created_by="pm-1",
        )
        other = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other customer project",
            description=None,
        )
        return {"project": project, "site": site, "order": order, "other": other}

    return db.transaction(work, provider=deps.get_provider())


# --------------------------------------------------------------------------
# customerProject collection + item
# --------------------------------------------------------------------------


def test_collection_retrieval_carries_paging_headers(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        "offset=0&limit=10",
    )
    assert response["statusCode"] == 200
    headers = {k.lower(): v for k, v in response["headers"].items()}
    import json

    body = json.loads(response["body"])
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == str(len(body))
    assert len(body) == 2


def test_missing_project_returns_404(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    missing = str(uuid.uuid4())
    response = _get(
        reads.get_customer_project_handler, f"{BASE_PATH}/customerProject/{missing}"
    )
    assert response["statusCode"] == 404
    import json

    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert missing in body["message"]  # the message names the id


def test_unassigned_customer_is_refused_no_data(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """T1: an unassigned PM gets a 403 with NO item data — the direct id and
    the collection filter."""
    as_caller(PM)
    other_id = str(seeded["other"]["id"])
    response = _get(
        reads.get_customer_project_handler, f"{BASE_PATH}/customerProject/{other_id}"
    )
    assert response["statusCode"] == 403
    import json

    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # No item data is disclosed.
    assert "Other customer project" not in response["body"]
    assert other_id not in response["body"]

    # The collection filter on the unassigned customer is refused too.
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"customerExternalId={UNASSIGNED_CUSTOMER}",
    )
    assert response["statusCode"] == 403


def test_assigned_customer_is_allowed(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(PM)
    response = _get(
        reads.get_customer_project_handler,
        f"{BASE_PATH}/customerProject/{seeded['project']['id']}",
    )
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert body["customerExternalId"] == ASSIGNED_CUSTOMER
    assert body["name"] == "Acme rollout"


def test_pm_collection_is_row_filtered_to_assigned_customers(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(PM)
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["customerExternalId"] == ASSIGNED_CUSTOMER


def test_policy_unavailable_fails_closed_503(
    as_caller: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """T2: VP unavailable → 503 fail-closed, never access."""
    from conftest import FakePolicyClient

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("VP down")))
    as_caller(PM)
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 503
    import json

    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"


def test_unauthenticated_request_is_refused_tmf_shape(
    as_caller: Any, monkeypatch: pytest.MonkeyPatch, dsql: Any, seeded: Any
) -> None:
    """401 keeps the TMF Error body and discloses no data."""

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 401
    import json

    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"
    # No project data is disclosed.
    assert "Acme" not in response["body"]


# --------------------------------------------------------------------------
# fields= allow-list (T3)
# --------------------------------------------------------------------------


def test_fields_selection_and_unknown_attribute(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        "fields=name",
    )
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    # PM-DEFECT-1 (product-ordering convention): identity + the contract's
    # required attributes always survive the projection, so ``fields=name``
    # keeps the CustomerProject ``required`` set too.
    assert set(body[0].keys()) == {
        "id",
        "href",
        "@type",
        "name",
        "customerExternalId",
        "state",
        "source",
    }

    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        "fields=bogusField",
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert "bogusField" in body["message"]


def test_fields_id_selection_keeps_contract_required_attributes(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """PM-DEFECT-1 pin: ``fields=id`` on every list op returns a response
    that still carries the contract's ``required`` attributes (the
    product-ordering convention — identity + required fields always survive
    the projection; Schemathesis ST108 must stay green)."""
    import json

    cases = [
        (
            reads.list_customer_project_handler,
            "customerProject",
            domain.CUSTOMER_PROJECT_REQUIRED,
        ),
        (reads.list_project_site_handler, "projectSite", domain.PROJECT_SITE_REQUIRED),
        (reads.list_milestone_handler, "milestone", domain.MILESTONE_REQUIRED),
        (reads.list_ra_item_handler, "raItem", domain.RA_ITEM_REQUIRED),
        (reads.list_project_task_handler, "projectTask", domain.PROJECT_TASK_REQUIRED),
    ]
    as_caller(ADMIN)
    for handler, resource, required in cases:
        response = _get(handler, f"{BASE_PATH}/{resource}", "fields=id")
        assert response["statusCode"] == 200, resource
        body = json.loads(response["body"])
        assert body, f"{resource}: seeded collection is empty"
        missing = (required | {"id", "href", "@type"}) - set(body[0].keys())
        assert not missing, f"{resource}: fields=id stripped {sorted(missing)}"


# --------------------------------------------------------------------------
# Sub-resource reads
# --------------------------------------------------------------------------


def test_project_site_shows_services_and_rollup(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """The spec's "Project shows per-site status": the site lists its
    services with their rolled-up fulfillment status."""
    as_caller(ADMIN)
    response = _get(
        reads.list_project_site_handler,
        f"{BASE_PATH}/projectSite",
        f"customerProjectId={seeded['project']['id']}",
    )
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert len(body) == 1
    site = body[0]
    assert site["siteCode"] == "site-a"
    assert site["rolledUpStatus"] == "inProgress"
    services = site["services"]
    assert len(services) == 1
    assert services[0]["orderItemId"] == "oi-1"
    assert services[0]["fulfillmentStatus"] == "inProgress"


def test_milestone_read(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _get(reads.list_milestone_handler, f"{BASE_PATH}/milestone")
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert len(body) == 1
    milestone = body[0]
    assert milestone["state"] == "pending"
    assert milestone["jeopardy"] is False
    assert milestone["dueDate"].startswith("2027-03-31")
    assert "orderId" in milestone  # the TMF622 order id


def test_milestone_jeopardy_filter(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _get(
        reads.list_milestone_handler, f"{BASE_PATH}/milestone", "jeopardy=true"
    )
    assert response["statusCode"] == 200
    import json

    assert json.loads(response["body"]) == []
    response = _get(
        reads.list_milestone_handler, f"{BASE_PATH}/milestone", "jeopardy=x"
    )
    assert response["statusCode"] == 400


def test_ra_item_and_task_reads(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    response = _get(reads.list_ra_item_handler, f"{BASE_PATH}/raItem")
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["raType"] == "risk"
    assert body[0]["status"] == "open"

    response = _get(reads.list_project_task_handler, f"{BASE_PATH}/projectTask")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["title"] == "Survey site"


def test_subresource_unassigned_project_is_refused(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """T1: a PM filtering a sub-resource collection by an unassigned
    customer's project is refused with no data."""
    as_caller(PM)
    response = _get(
        reads.list_ra_item_handler,
        f"{BASE_PATH}/raItem",
        f"customerProjectId={seeded['other']['id']}",
    )
    assert response["statusCode"] == 403


def test_subresource_pm_row_filter(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """The PM sees only the assigned customers' sub-resources (the scoping
    inherits through the project join)."""
    as_caller(PM)
    response = _get(reads.list_project_site_handler, f"{BASE_PATH}/projectSite")
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["customerProjectId"] == str(seeded["project"]["id"])


def test_get_subresource_by_id_per_item_decision(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(ADMIN)
    site_id = str(seeded["site"]["id"])
    response = _get(
        reads.get_project_site_handler, f"{BASE_PATH}/projectSite/{site_id}"
    )
    assert response["statusCode"] == 200
    import json

    body = json.loads(response["body"])
    assert body["siteCode"] == "site-a"

    # A site of the UNASSIGNED customer's project: the PM's direct get is
    # refused with no data (the per-item decision).
    other_site = db.transaction(
        lambda conn: repository.find_or_create_site(
            conn,
            project_id=str(seeded["other"]["id"]),
            site_code="site-x",
            site_name="Site X",
            place_ref={},
        )[0],
        provider=deps.get_provider(),
    )
    as_caller(PM)
    response = _get(
        reads.get_project_site_handler,
        f"{BASE_PATH}/projectSite/{other_site['id']}",
    )
    assert response["statusCode"] == 403
    assert "Site X" not in response["body"]


# --------------------------------------------------------------------------
# Test-stage hardening (task 8.x): the get-by-id handlers for milestone /
# raItem / projectTask and the filter/paging validation error paths — the
# error paths and per-item decisions the build left uncovered.
# --------------------------------------------------------------------------


def _first_id(handler: Any, path: str) -> str:
    """The id of the single seeded resource of one collection (via its list
    handler — the public read path)."""
    import json

    listed = _get(handler, path)
    assert listed["statusCode"] == 200
    body = json.loads(listed["body"])
    assert len(body) == 1
    return str(body[0]["id"])


def test_get_milestone_by_id_and_unknown_is_404(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """GET /milestone/{id}: the assigned caller reads it; an unknown id is a
    404 naming it."""
    import json

    as_caller(ADMIN)
    milestone_id = _first_id(reads.list_milestone_handler, f"{BASE_PATH}/milestone")

    response = _get(
        reads.get_milestone_handler, f"{BASE_PATH}/milestone/{milestone_id}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == milestone_id
    assert body["state"] == "pending"

    # An unknown id is a 404 naming it.
    missing = str(uuid.uuid4())
    response = _get(reads.get_milestone_handler, f"{BASE_PATH}/milestone/{missing}")
    assert response["statusCode"] == 404
    assert missing in response["body"]


def test_get_ra_item_by_id_and_unknown_is_404(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """GET /raItem/{id}: the assigned caller reads it; an unknown id is a 404
    naming it."""
    import json

    as_caller(ADMIN)
    ra_id = _first_id(reads.list_ra_item_handler, f"{BASE_PATH}/raItem")

    response = _get(reads.get_ra_item_handler, f"{BASE_PATH}/raItem/{ra_id}")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == ra_id
    assert body["raType"] == "risk"

    missing = str(uuid.uuid4())
    response = _get(reads.get_ra_item_handler, f"{BASE_PATH}/raItem/{missing}")
    assert response["statusCode"] == 404
    assert missing in response["body"]


def test_get_project_task_by_id_and_unknown_is_404(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """GET /projectTask/{id}: the assigned caller reads it; an unknown id is a
    404 naming it."""
    import json

    as_caller(ADMIN)
    task_id = _first_id(reads.list_project_task_handler, f"{BASE_PATH}/projectTask")

    response = _get(
        reads.get_project_task_handler, f"{BASE_PATH}/projectTask/{task_id}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == task_id
    assert body["title"] == "Survey site"

    missing = str(uuid.uuid4())
    response = _get(
        reads.get_project_task_handler, f"{BASE_PATH}/projectTask/{missing}"
    )
    assert response["statusCode"] == 404
    assert missing in response["body"]


@pytest.mark.parametrize(
    "handler,path,query",
    [
        # An out-of-enum state filter is a 400 (no silent ignore).
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "state=bogus",
        ),
        (reads.list_milestone_handler, f"{BASE_PATH}/milestone", "state=bogus"),
        # An out-of-enum raType / status filter is a 400.
        (reads.list_ra_item_handler, f"{BASE_PATH}/raItem", "raType=bogus"),
        (reads.list_ra_item_handler, f"{BASE_PATH}/raItem", "status=bogus"),
        (reads.list_project_task_handler, f"{BASE_PATH}/projectTask", "status=bogus"),
        # Out-of-range / malformed paging is a 400 (bounded, no clamping).
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "offset=-1",
        ),
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "limit=0",
        ),
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "limit=1001",
        ),
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "offset=abc",
        ),
        # A present-but-empty filter value violates minLength: 1 → 400.
        (
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            "customerExternalId=",
        ),
    ],
)
def test_invalid_filter_and_paging_are_400(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    handler: Any,
    path: str,
    query: str,
) -> None:
    """The filter/paging validation rejects an out-of-enum value, an
    out-of-range page or an empty filter with a TMF 400 (no silent clamping or
    ignoring)."""
    as_caller(ADMIN)
    response = _get(handler, path, query)
    assert response["statusCode"] == 400, f"{query} should be a 400"
