"""Unit tests for the list/get handlers (task 4.2) — the spec scenarios
"Collection retrieval carries paging headers", "Missing project returns 404",
"Unassigned customer is refused", "Assigned customer is allowed", plus the
401 TMF shape, the ``fields=`` allow-list both ways and the sub-resource
reads."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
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


def test_directory_failure_on_a_collection_read_fails_closed_503(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """TM-02: a failed directory read is an audited 503, never a bare 500."""
    as_caller(PM)
    dsql._fail_on = "FROM identity_customer_assignment"
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 503
    assert json.loads(response["body"])["reason"] == "PolicyServiceUnavailable"
    audits = [
        params
        for sql, params in dsql.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert "request.unavailable" in (audits[0] or ())


def test_collection_read_resolves_the_directory_scope_once(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    as_caller(PM)
    dsql.executed.clear()
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    lookups = [
        sql for sql, _ in dsql.executed if "FROM identity_customer_assignment" in sql
    ]
    assert len(lookups) == 1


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


def test_milestone_list_batches_order_reads(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """The milestone collection loads every page row's order and items in two
    batched queries, not two order reads + one item read per milestone."""
    as_caller(ADMIN)
    project_id = str(seeded["project"]["id"])

    def add_milestones(conn: Any) -> None:
        due = datetime(2027, 3, 31, tzinfo=UTC)
        for name in ("Second milestone", "Third milestone"):
            order, _ = repository.find_or_create_order(
                conn,
                project_id=project_id,
                order_id=str(uuid.uuid4()),
                order_state="inProgress",
                requested_completion_date=due,
            )
            repository.find_or_create_milestone(
                conn,
                project_id=project_id,
                order_project_id=str(order["id"]),
                name=name,
                due_date=due,
            )

    db.transaction(add_milestones, provider=deps.get_provider())
    dsql.executed.clear()
    response = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        f"customerProjectId={project_id}",
    )
    assert response["statusCode"] == 200
    assert len(json.loads(response["body"])) == 3
    sqls = [sql for sql, _params in dsql.executed]
    assert (
        sum(
            1
            for sql in sqls
            if sql.startswith("SELECT id, customer_project_id, order_id")
        )
        == 1
    )
    assert (
        sum(
            1
            for sql in sqls
            if sql.startswith("SELECT id, order_project_id, order_item_id")
        )
        == 1
    )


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


# --------------------------------------------------------------------------
# appointment reads (add-project-reporting-and-appointments — task 4.2)
# --------------------------------------------------------------------------


@pytest.fixture
def seeded_appointments(dsql: Any, seeded: Any) -> dict[str, Any]:
    """Two appointments on the seeded project — one at ``site-a``, one at a
    second site — plus a report instance."""
    project = seeded["project"]
    site = seeded["site"]

    def work(conn: Any) -> dict[str, Any]:
        site_b, _ = repository.find_or_create_site(
            conn,
            project_id=str(project["id"]),
            site_code="site-b",
            site_name="Site B",
            place_ref={"code": "site-b"},
        )
        repository.insert_appointment(
            conn,
            appointment_id=str(uuid.uuid4()),
            project_id=str(project["id"]),
            site_id=str(site["id"]),
            category="siteSurvey",
            description=None,
            valid_for_start=datetime(2027, 2, 10, 9, tzinfo=UTC),
            valid_for_end=datetime(2027, 2, 10, 11, tzinfo=UTC),
            related_party=[],
            related_place={"id": "site-a", "name": "Site A"},
            related_entity=[],
            transitions=[],
            created_by="user-pm",
        )
        repository.insert_appointment(
            conn,
            appointment_id=str(uuid.uuid4()),
            project_id=str(project["id"]),
            site_id=str(site_b["id"]),
            category="handover",
            description=None,
            valid_for_start=datetime(2027, 2, 12, 9, tzinfo=UTC),
            valid_for_end=datetime(2027, 2, 12, 11, tzinfo=UTC),
            related_party=[],
            related_place={},
            related_entity=[],
            transitions=[],
            created_by="user-pm",
        )
        report = repository.insert_status_report(
            conn,
            report_id=str(uuid.uuid4()),
            project_id=str(project["id"]),
            generated_at=datetime(2026, 12, 9, 12, tzinfo=UTC),
            snapshot={"project": {"id": str(project["id"])}},
            created_by="user-pm",
        )
        return {"site_b": site_b, "report": report}

    seeded.update(db.transaction(work, provider=deps.get_provider()))
    return seeded


def test_appointments_are_listed_per_project_and_site_with_paging(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any, publisher: Any
) -> None:
    """The spec scenario: headers match the result set; the ``siteId``
    filter returns only the ``site-a`` appointment."""
    import json

    as_caller(ADMIN)
    response = _get(
        reads.list_appointment_handler,
        f"{BASE_PATH}/appointment",
        "offset=0&limit=10",
    )
    assert response["statusCode"] == 200
    headers = {k.lower(): v for k, v in response["headers"].items()}
    body = json.loads(response["body"])
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == str(len(body))
    assert len(body) == 2
    assert all(item["@type"] == "Appointment" for item in body)

    site_a = str(seeded_appointments["site"]["id"])
    filtered = _get(
        reads.list_appointment_handler,
        f"{BASE_PATH}/appointment",
        f"customerProjectId={seeded_appointments['project']['id']}&siteId={site_a}",
    )
    filtered_body = json.loads(filtered["body"])
    assert len(filtered_body) == 1
    assert filtered_body[0]["siteId"] == site_a
    assert filtered_body[0]["category"] == "siteSurvey"


def test_appointment_list_invalid_status_filter_is_400(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any
) -> None:
    as_caller(ADMIN)
    response = _get(
        reads.list_appointment_handler,
        f"{BASE_PATH}/appointment",
        "status=bogus",
    )
    assert response["statusCode"] == 400


def test_appointment_list_unknown_fields_attribute_is_400(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any
) -> None:
    as_caller(ADMIN)
    response = _get(
        reads.list_appointment_handler, f"{BASE_PATH}/appointment", "fields=nope"
    )
    assert response["statusCode"] == 400
    assert "nope" in json.loads(response["body"])["message"]


def test_appointment_list_for_unassigned_customer_filter_is_403(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any
) -> None:
    """ICA-09: a PM filtering by an unassigned customer's project is a 403
    (no data)."""
    as_caller(PM)
    response = _get(
        reads.list_appointment_handler,
        f"{BASE_PATH}/appointment",
        f"customerProjectId={seeded_appointments['other']['id']}",
    )
    assert response["statusCode"] == 403


def test_appointment_get_by_id_and_404(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any
) -> None:
    import json

    as_caller(ADMIN)
    listed = json.loads(
        _get(reads.list_appointment_handler, f"{BASE_PATH}/appointment")["body"]
    )
    appointment_id = listed[0]["id"]
    response = _get(
        reads.get_appointment_handler, f"{BASE_PATH}/appointment/{appointment_id}"
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["id"] == appointment_id

    missing = _get(
        reads.get_appointment_handler, f"{BASE_PATH}/appointment/{uuid.uuid4()}"
    )
    assert missing["statusCode"] == 404
    malformed = _get(
        reads.get_appointment_handler, f"{BASE_PATH}/appointment/not-a-uuid"
    )
    assert malformed["statusCode"] == 404


def test_appointment_of_unassigned_customer_is_refused(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a PM not assigned to the appointment's customer
    gets a clean TMF 403 with no appointment data."""
    project_id = str(uuid.uuid4())
    appointment_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        repository.insert_manual_project(
            conn,
            project_id=project_id,
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        )
        repository.insert_appointment(
            conn,
            appointment_id=appointment_id,
            project_id=project_id,
            site_id=None,
            category=None,
            description=None,
            valid_for_start=datetime(2027, 2, 10, 9, tzinfo=UTC),
            valid_for_end=datetime(2027, 2, 10, 11, tzinfo=UTC),
            related_party=[],
            related_place={},
            related_entity=[],
            transitions=[],
            created_by="user-pm",
        )

    db.transaction(work, provider=deps.get_provider())
    as_caller(PM)
    response = _get(
        reads.get_appointment_handler, f"{BASE_PATH}/appointment/{appointment_id}"
    )
    assert response["statusCode"] == 403
    assert appointment_id not in response["body"]


# --------------------------------------------------------------------------
# jeopardy summary reads (D4 — task 4.2)
# --------------------------------------------------------------------------


def test_jeopardy_summary_lists_milestones_in_jeopardy_with_reasons(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any
) -> None:
    """The spec scenario: the seeded jeopardy milestone appears under its
    site with the reason; it clears on recovery; empty when nothing at risk."""
    import json

    as_caller(ADMIN)
    project_id = str(seeded["project"]["id"])

    def milestone_row(conn: Any) -> dict[str, Any]:
        rows = repository.list_milestones(conn, customer_project_id=project_id)[1]
        return rows[0]

    row = db.transaction(milestone_row, provider=deps.get_provider())
    milestone_id = str(row["id"])

    # Nothing at risk yet — the summary is empty.
    empty = _get(
        reads.get_jeopardy_summary_handler,
        f"{BASE_PATH}/customerProject/{project_id}/jeopardySummary",
    )
    assert empty["statusCode"] == 200
    assert json.loads(empty["body"])["bySite"] == []

    def put_jeopardy(conn: Any) -> None:
        repository.update_milestone_jeopardy(
            conn,
            milestone_id=milestone_id,
            jeopardy=True,
            reason="order item oi-1 in jeopardy",
        )

    db.transaction(put_jeopardy, provider=deps.get_provider())
    response = _get(
        reads.get_jeopardy_summary_handler,
        f"{BASE_PATH}/customerProject/{project_id}/jeopardySummary",
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["customerProjectId"] == project_id
    assert len(body["bySite"]) == 1
    group = body["bySite"][0]
    assert group["siteCode"] == "site-a"
    assert group["milestones"][0]["id"] == milestone_id
    assert group["milestones"][0]["jeopardyReason"] == "order item oi-1 in jeopardy"

    # Recovery clears the entry (read-time aggregation).
    def clear_jeopardy(conn: Any) -> None:
        repository.update_milestone_jeopardy(
            conn, milestone_id=milestone_id, jeopardy=False, reason=None
        )

    db.transaction(clear_jeopardy, provider=deps.get_provider())
    cleared = _get(
        reads.get_jeopardy_summary_handler,
        f"{BASE_PATH}/customerProject/{project_id}/jeopardySummary",
    )
    assert json.loads(cleared["body"])["bySite"] == []


def test_jeopardy_summary_for_unassigned_customer_is_403(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any
) -> None:
    as_caller(PM)
    response = _get(
        reads.get_jeopardy_summary_handler,
        f"{BASE_PATH}/customerProject/{seeded['other']['id']}/jeopardySummary",
    )
    assert response["statusCode"] == 403


# --------------------------------------------------------------------------
# status report reads (task 4.2)
# --------------------------------------------------------------------------


def test_status_report_list_is_newest_first_and_get_by_id(
    as_caller: Any, vp: Any, dsql: Any, seeded_appointments: Any
) -> None:
    import json

    as_caller(ADMIN)
    project_id = str(seeded_appointments["project"]["id"])
    response = _get(
        reads.list_status_report_handler,
        f"{BASE_PATH}/statusReport",
        f"customerProjectId={project_id}",
    )
    assert response["statusCode"] == 200
    headers = {k.lower(): v for k, v in response["headers"].items()}
    body = json.loads(response["body"])
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"
    assert body[0]["@type"] == "StatusReport"
    assert body[0]["customerProjectId"] == project_id

    report_id = str(seeded_appointments["report"]["id"])
    fetched = _get(
        reads.get_status_report_handler, f"{BASE_PATH}/statusReport/{report_id}"
    )
    assert fetched["statusCode"] == 200
    assert json.loads(fetched["body"])["id"] == report_id

    missing = _get(
        reads.get_status_report_handler, f"{BASE_PATH}/statusReport/{uuid.uuid4()}"
    )
    assert missing["statusCode"] == 404


def test_status_report_of_unassigned_customer_is_refused(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    project_id = str(uuid.uuid4())
    report_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        repository.insert_manual_project(
            conn,
            project_id=project_id,
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        )
        repository.insert_status_report(
            conn,
            report_id=report_id,
            project_id=project_id,
            generated_at=datetime(2026, 12, 9, 12, tzinfo=UTC),
            snapshot={"project": {"id": project_id}},
            created_by="user-pm",
        )

    db.transaction(work, provider=deps.get_provider())
    as_caller(PM)
    response = _get(
        reads.get_status_report_handler, f"{BASE_PATH}/statusReport/{report_id}"
    )
    assert response["statusCode"] == 403
    assert report_id not in response["body"]


# --------------------------------------------------------------------------
# add-four-date-model (task 4.8): four dates, SLA basis, derived status,
# live at-risk window and the derivedStatus filter on reads
# --------------------------------------------------------------------------


class _ReadSchedulingDefaults:
    """Mutable scheduling-defaults provider (the shared reader seam)."""

    def __init__(self, *, lead: int = 14, window: int = 0) -> None:
        self.lead = lead
        self.window = window

    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": self.lead,
                    "atRiskWindowDays": self.window,
                }
            )
        )


@pytest.fixture(autouse=True)
def _read_defaults() -> Iterator[_ReadSchedulingDefaults]:
    provider = _ReadSchedulingDefaults()
    set_scheduling_defaults_reader(provider)
    yield provider
    reset_scheduling_defaults_reader()


def _freeze_now(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(reads, "_now", lambda: instant, raising=False)


def _milestone_row(conn: Any, project_id: str) -> dict[str, Any]:
    _, rows = repository.list_milestones(conn, customer_project_id=project_id)
    return rows[0]


def _milestone_id(seeded: dict[str, Any]) -> str:
    def work(conn: Any) -> str:
        return str(_milestone_row(conn, str(seeded["project"]["id"]))["id"])

    return db.transaction(work, provider=deps.get_provider())


def _configure_order_snapshot(
    conn: Any,
    order_row_id: str,
    *,
    acceptance: datetime | None,
    committed: datetime | None,
    lead_time_days: int | None = 14,
    product_dependencies: list[dict[str, Any]] | None = None,
) -> None:
    repository.update_order_snapshot(
        conn,
        order_project_id=order_row_id,
        acceptance_date=acceptance,
        lead_time_days=lead_time_days,
        expected_completion_date=committed,
        product_dependencies=(
            product_dependencies if product_dependencies is not None else []
        ),
    )


def _set_milestone_dates(
    conn: Any,
    *,
    milestone_id: str,
    requested: datetime | None,
    committed: datetime | None,
    computed: datetime | None,
    actual: datetime | None,
    basis: datetime | None,
    source: str | None,
    derived: str | None,
) -> None:
    repository.update_milestone_four_dates(
        conn,
        milestone_id=milestone_id,
        requested_date=requested,
        committed_date=committed,
        computed_forecast_date=computed,
        actual_date=actual,
        sla_basis_date=basis,
        sla_basis_source=source,
        derived_status=derived,
    )


def _seed_dated_milestone(
    seeded: dict[str, Any],
    *,
    computed: datetime,
    derived: str,
) -> str:
    """Configure the seeded milestone with a committed basis and dates."""
    project_id = str(seeded["project"]["id"])
    order_row_id = str(seeded["order"]["id"])
    requested = datetime(2027, 3, 31, tzinfo=UTC)
    committed = datetime(2027, 2, 20, tzinfo=UTC)

    def work(conn: Any) -> str:
        milestone_id = str(_milestone_row(conn, project_id)["id"])
        _configure_order_snapshot(
            conn,
            order_row_id,
            acceptance=datetime(2027, 1, 15, tzinfo=UTC),
            committed=committed,
            lead_time_days=14,
        )
        _set_milestone_dates(
            conn,
            milestone_id=milestone_id,
            requested=requested,
            committed=committed,
            computed=computed,
            actual=None,
            basis=committed,
            source="committed",
            derived=derived,
        )
        return milestone_id

    return db.transaction(work, provider=deps.get_provider())


def test_milestone_read_exposes_four_dates_sla_basis_and_derived_status(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read model reports the four dates, SLA basis + source and the
    derived status recomputed at read time (the persisted ``onTrack`` is
    stale; forecast 2027-02-25 against basis 2027-02-20 is ``atRisk``)."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    milestone_id = _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 25, tzinfo=UTC), derived="onTrack"
    )

    response = _get(
        reads.get_milestone_handler, f"{BASE_PATH}/milestone/{milestone_id}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body.get("requestedDate") == "2027-03-31T00:00:00+00:00"
    assert body.get("dueDate") == body.get("requestedDate")
    assert body.get("committedDate") == "2027-02-20T00:00:00+00:00"
    assert body.get("forecastDate") == "2027-02-25T00:00:00+00:00"
    assert body.get("computedForecastDate") == "2027-02-25T00:00:00+00:00"
    assert "actualDate" in body and body["actualDate"] is None
    assert body.get("slaBasisDate") == "2027-02-20T00:00:00+00:00"
    assert body.get("slaBasisSource") == "committed"
    assert body.get("derivedStatus") == "atRisk"
    assert body.get("forecastOverridden") is False
    assert "forecastOverride" not in body
    assert "achievedDate" not in body


def test_milestone_read_applies_live_at_risk_window(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
    _read_defaults: _ReadSchedulingDefaults,
) -> None:
    """The at-risk window is read live on every read: forecast 2027-02-18
    against basis 2027-02-20 is onTrack at window 0 and atRisk at a 10-day
    window; resetting to 0 restores the strict rule."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    milestone_id = _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 18, tzinfo=UTC), derived="onTrack"
    )
    path = f"{BASE_PATH}/milestone/{milestone_id}"

    _read_defaults.window = 0
    strict = _get(reads.get_milestone_handler, path)
    assert strict["statusCode"] == 200
    strict_body = json.loads(strict["body"])
    assert strict_body.get("derivedStatus") == "onTrack"
    assert strict_body.get("forecastDate") == "2027-02-18T00:00:00+00:00"

    _read_defaults.window = 10
    relaxed = _get(reads.get_milestone_handler, path)
    assert relaxed["statusCode"] == 200
    relaxed_body = json.loads(relaxed["body"])
    assert relaxed_body.get("derivedStatus") == "atRisk"

    _read_defaults.window = 0
    restored = _get(reads.get_milestone_handler, path)
    assert restored["statusCode"] == 200
    assert json.loads(restored["body"]).get("derivedStatus") == "onTrack"


def test_milestone_read_at_boundary_reports_overdue_without_writing(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading at 2027-02-21 00:00:00Z reports overdue (never atRisk) and
    writes nothing: the persisted row keeps its pre-sweep atRisk and the read
    issues only SELECT statements."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 21, tzinfo=UTC))
    milestone_id = _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 25, tzinfo=UTC), derived="atRisk"
    )

    def load(conn: Any) -> dict[str, Any] | None:
        return repository.get_milestone_by_id(conn, milestone_id)

    before = db.transaction(load, provider=deps.get_provider())
    assert before is not None
    dsql.executed.clear()
    response = _get(
        reads.get_milestone_handler, f"{BASE_PATH}/milestone/{milestone_id}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body.get("derivedStatus") == "overdue"
    assert body.get("derivedStatus") != "atRisk"
    after = db.transaction(load, provider=deps.get_provider())
    assert after is not None
    assert after == before
    assert after["derived_status"] == "atRisk"
    assert all(
        sql.lstrip().upper().startswith("SELECT") for sql, _params in dsql.executed
    )


def test_milestone_read_applies_forecast_override_precedence(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active override replaces the effective forecast and drives the
    derived status; the computed forecast is preserved and surfaced as
    ``computedForecastDate``."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    milestone_id = _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 25, tzinfo=UTC), derived="atRisk"
    )
    override_date = datetime(2027, 2, 5, tzinfo=UTC)
    override_at = datetime(2027, 2, 5, 12, tzinfo=UTC)

    def work(conn: Any) -> None:
        repository.update_milestone_forecast_override(
            conn,
            milestone_id=milestone_id,
            forecast_override_date=override_date,
            forecast_override_reason="vendor confirmed earlier delivery",
            forecast_override_actor="pm-1",
            forecast_override_at=override_at,
        )

    db.transaction(work, provider=deps.get_provider())
    response = _get(
        reads.get_milestone_handler, f"{BASE_PATH}/milestone/{milestone_id}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body.get("forecastDate") == "2027-02-05T00:00:00+00:00"
    assert body.get("computedForecastDate") == "2027-02-25T00:00:00+00:00"
    assert body.get("derivedStatus") == "onTrack"
    assert body.get("forecastOverridden") is True
    override = body.get("forecastOverride")
    assert isinstance(override, dict)
    assert override.get("forecastDate") == "2027-02-05T00:00:00+00:00"
    assert override.get("reason") == "vendor confirmed earlier delivery"
    assert override.get("actor") == "pm-1"
    assert override.get("overriddenAt") == "2027-02-05T12:00:00+00:00"


def test_milestone_list_filters_by_derived_status_with_paging_headers(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``derivedStatus=atRisk`` returns only ms-1 with X-Total-Count 1 and
    X-Result-Count 1; an unknown or empty filter value is a 400."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    project_id = str(seeded["project"]["id"])
    ms1 = _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 25, tzinfo=UTC), derived="atRisk"
    )
    requested = datetime(2027, 3, 31, tzinfo=UTC)
    committed = datetime(2027, 2, 20, tzinfo=UTC)

    def add_second(conn: Any) -> str:
        order, _ = repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=str(uuid.uuid4()),
            order_state="inProgress",
            requested_completion_date=requested,
        )
        milestone, _ = repository.find_or_create_milestone(
            conn,
            project_id=project_id,
            order_project_id=str(order["id"]),
            name="Second milestone",
            due_date=requested,
        )
        _configure_order_snapshot(
            conn,
            str(order["id"]),
            acceptance=datetime(2027, 1, 15, tzinfo=UTC),
            committed=committed,
            lead_time_days=14,
        )
        _set_milestone_dates(
            conn,
            milestone_id=str(milestone["id"]),
            requested=requested,
            committed=committed,
            computed=datetime(2027, 2, 18, tzinfo=UTC),
            actual=None,
            basis=committed,
            source="committed",
            derived="onTrack",
        )
        return str(milestone["id"])

    ms3 = db.transaction(add_second, provider=deps.get_provider())

    filtered = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        f"customerProjectId={project_id}&derivedStatus=atRisk",
    )
    assert filtered["statusCode"] == 200
    headers = {k.lower(): v for k, v in filtered["headers"].items()}
    body = json.loads(filtered["body"])
    assert len(body) == 1
    assert body[0]["id"] == ms1
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"

    tracked = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        f"customerProjectId={project_id}&derivedStatus=onTrack",
    )
    assert tracked["statusCode"] == 200
    tracked_body = json.loads(tracked["body"])
    assert len(tracked_body) == 1
    assert tracked_body[0]["id"] == ms3

    unknown = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        "derivedStatus=bogus",
    )
    assert unknown["statusCode"] == 400
    assert "derivedStatus" in json.loads(unknown["body"])["message"]

    empty = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        "derivedStatus=",
    )
    assert empty["statusCode"] == 400


def test_milestone_and_site_fields_allowlists_extended_and_unknown_is_400(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new four-date/derived-status attributes are selectable via
    ``fields=`` on both read models; an unknown attribute is a 400 naming it."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    _seed_dated_milestone(
        seeded, computed=datetime(2027, 2, 25, tzinfo=UTC), derived="onTrack"
    )

    milestone_response = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        "fields=derivedStatus,forecastOverridden,computedForecastDate",
    )
    assert milestone_response["statusCode"] == 200
    milestone = json.loads(milestone_response["body"])[0]
    assert milestone.get("derivedStatus") == "atRisk"
    assert milestone.get("forecastOverridden") is False
    assert milestone.get("computedForecastDate") == "2027-02-25T00:00:00+00:00"
    assert {
        "id",
        "href",
        "@type",
        "customerProjectId",
        "orderId",
        "dueDate",
        "state",
        "jeopardy",
    } <= set(milestone.keys())

    milestone_unknown = _get(
        reads.list_milestone_handler,
        f"{BASE_PATH}/milestone",
        "fields=bogusField",
    )
    assert milestone_unknown["statusCode"] == 400
    assert "bogusField" in json.loads(milestone_unknown["body"])["message"]

    site_response = _get(
        reads.list_project_site_handler,
        f"{BASE_PATH}/projectSite",
        "fields=derivedStatus,siteLeadTimeDays,slaBasisSource",
    )
    assert site_response["statusCode"] == 200
    site = json.loads(site_response["body"])[0]
    assert "derivedStatus" in site
    assert "siteLeadTimeDays" in site
    assert "slaBasisSource" in site

    site_unknown = _get(
        reads.list_project_site_handler,
        f"{BASE_PATH}/projectSite",
        "fields=nope",
    )
    assert site_unknown["statusCode"] == 400
    assert "nope" in json.loads(site_unknown["body"])["message"]


def test_project_site_and_site_service_reads_expose_four_dates_and_derived_status(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    seeded: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The site and its site service carry the four dates, SLA basis + source,
    site lead time, computed/effective forecast, override flags and the
    recomputed derived status."""
    as_caller(ADMIN)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, tzinfo=UTC))
    site_id = str(seeded["site"]["id"])
    order_row_id = str(seeded["order"]["id"])
    requested = datetime(2027, 3, 31, tzinfo=UTC)
    committed = datetime(2027, 2, 20, tzinfo=UTC)
    forecast = datetime(2027, 2, 25, tzinfo=UTC)

    def work(conn: Any) -> str:
        item = repository.get_order_item(
            conn, order_project_id=order_row_id, order_item_id="oi-1"
        )
        assert item is not None
        item_id = str(item["id"])
        _configure_order_snapshot(
            conn,
            order_row_id,
            acceptance=datetime(2027, 1, 15, tzinfo=UTC),
            committed=committed,
            lead_time_days=14,
        )
        repository.update_order_item_four_dates(
            conn,
            item_id=item_id,
            requested_date=requested,
            committed_date=committed,
            computed_forecast_date=forecast,
            actual_date=None,
            sla_basis_date=committed,
            sla_basis_source="committed",
            derived_status="onTrack",
        )
        repository.update_site_four_dates(
            conn,
            site_id=site_id,
            requested_date=requested,
            committed_date=committed,
            computed_forecast_date=forecast,
            actual_date=None,
            sla_basis_date=committed,
            sla_basis_source="committed",
            site_lead_time_days=14,
            derived_status="onTrack",
        )
        return item_id

    item_id = db.transaction(work, provider=deps.get_provider())
    response = _get(
        reads.get_project_site_handler, f"{BASE_PATH}/projectSite/{site_id}"
    )
    assert response["statusCode"] == 200
    site = json.loads(response["body"])
    assert site.get("requestedDate") == "2027-03-31T00:00:00+00:00"
    assert site.get("committedDate") == "2027-02-20T00:00:00+00:00"
    assert site.get("forecastDate") == "2027-02-25T00:00:00+00:00"
    assert "actualDate" in site and site["actualDate"] is None
    assert site.get("slaBasisDate") == "2027-02-20T00:00:00+00:00"
    assert site.get("slaBasisSource") == "committed"
    assert site.get("siteLeadTimeDays") == 14
    assert site.get("derivedStatus") == "atRisk"

    services = site.get("services")
    assert isinstance(services, list) and len(services) == 1
    service = services[0]
    assert service.get("id") == item_id
    assert service.get("href") == f"{BASE_PATH}/siteService/{item_id}"
    assert service.get("siteId") == site_id
    assert service.get("orderItemId") == "oi-1"
    assert service.get("orderId") == str(seeded["order"]["order_id"])
    assert service.get("fulfillmentStatus") == "inProgress"
    assert service.get("requestedDate") == "2027-03-31T00:00:00+00:00"
    assert service.get("committedDate") == "2027-02-20T00:00:00+00:00"
    assert service.get("forecastDate") == "2027-02-25T00:00:00+00:00"
    assert service.get("computedForecastDate") == "2027-02-25T00:00:00+00:00"
    assert "actualDate" in service and service["actualDate"] is None
    assert service.get("slaBasisDate") == "2027-02-20T00:00:00+00:00"
    assert service.get("slaBasisSource") == "committed"
    assert service.get("derivedStatus") == "atRisk"
    assert service.get("forecastOverridden") is False
    assert "forecastOverride" not in service


def test_milestone_of_unassigned_customer_is_refused_with_no_item_data(
    as_caller: Any, vp: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """The per-item ``readProjectData`` decision keeps an unassigned PM out:
    403 with no milestone data in the body."""
    other_project_id = str(seeded["other"]["id"])
    requested = datetime(2027, 3, 31, tzinfo=UTC)

    def work(conn: Any) -> str:
        order, _ = repository.find_or_create_order(
            conn,
            project_id=other_project_id,
            order_id=str(uuid.uuid4()),
            order_state="inProgress",
            requested_completion_date=requested,
        )
        milestone, _ = repository.find_or_create_milestone(
            conn,
            project_id=other_project_id,
            order_project_id=str(order["id"]),
            name="Secret milestone",
            due_date=requested,
        )
        return str(milestone["id"])

    milestone_id = db.transaction(work, provider=deps.get_provider())
    as_caller(PM)
    response = _get(
        reads.get_milestone_handler, f"{BASE_PATH}/milestone/{milestone_id}"
    )
    assert response["statusCode"] == 403
    assert milestone_id not in response["body"]
    assert "Secret milestone" not in response["body"]


# --------------------------------------------------------------------------
# SEC-03 / CR-3 — PGM supervised union and internalReadOnly read-all in the
# collection row-filter
# --------------------------------------------------------------------------

PGM = Caller(kind="user", subject="user-pgm", roles=("programManager",))
READ_ONLY = Caller(kind="user", subject="user-ro", roles=("internalReadOnly",))


class _AllowReadPolicy:
    """Unit policy stand-in allowing every read decision — these tests prove
    the handler's customer row-filter (PGM supervised union, read-only
    pass-through); the real-Cedar permits are verified by the security suite."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(self, **kwargs: Any) -> IsAuthorizedResult:
        self.calls.append(kwargs)
        return IsAuthorizedResult(decision="ALLOW")


def test_pgm_collection_reads_the_supervised_union(
    as_caller: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """SEC-03 / CR-3: a PGM's collection read resolves the supervised PMs'
    customer union (the same decision-time scope Cedar uses): in-scope projects
    are listed, out-of-scope hidden, an out-of-scope filter refused 403, and
    unassignment revokes on the next read."""
    deps.set_vp_client(_AllowReadPolicy())
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "user-pm2", "customer_key": UNASSIGNED_CUSTOMER}],
    )
    dsql.seed(
        "identity_program_assignment",
        [
            {
                "id": "pa-1",
                "program_manager_user_id": PGM.subject,
                "project_manager_user_id": "user-pm2",
                "assigned_at": datetime.now(UTC),
            }
        ],
    )
    as_caller(PGM)
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert [p["customerExternalId"] for p in body] == [UNASSIGNED_CUSTOMER]
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"customerExternalId={UNASSIGNED_CUSTOMER}",
    )
    assert response["statusCode"] == 200
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"customerExternalId={ASSIGNED_CUSTOMER}",
    )
    assert response["statusCode"] == 403
    # Unassignment revokes oversight on the next decision.
    dsql.tables["identity_program_assignment"].clear()
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == []


def test_internal_read_only_collection_sees_all_customers(
    as_caller: Any, dsql: Any, seeded: Any, publisher: Any
) -> None:
    """CR-3: the read-only role's read-any permit covers collections — it sees
    all customers' projects (no row-filter), and its customer filter is not
    refused."""
    deps.set_vp_client(_AllowReadPolicy())
    as_caller(READ_ONLY)
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert {p["customerExternalId"] for p in body} == {
        ASSIGNED_CUSTOMER,
        UNASSIGNED_CUSTOMER,
    }
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"customerExternalId={UNASSIGNED_CUSTOMER}",
    )
    assert response["statusCode"] == 200


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.5): owner display names, the
# ownerGroupId filter and the directory-failure 503 on the reads.
# --------------------------------------------------------------------------

_OWNER_AT = datetime(2027, 1, 1, 8, 0, 0, tzinfo=UTC)
_GROUP_ID = "5f5b1f42-0000-4000-8000-000000000101"
_OTHER_GROUP_ID = "5f5b1f42-0000-4000-8000-000000000202"


def _project_row(
    project_id: str,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    owner_user_id: str | None = None,
    owner_group_id: str | None = None,
    name: str = "Owned project",
) -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": name,
        "description": None,
        "state": "active",
        "source": "manual",
        "created_at": _OWNER_AT,
        "updated_at": _OWNER_AT,
        "owner_user_id": owner_user_id,
        "owner_group_id": owner_group_id,
        "execution_readiness": "pending",
    }


def _task_row(
    task_id: str,
    *,
    project_id: str,
    owner: str | None,
    status: str = "open",
) -> dict[str, Any]:
    return {
        "id": task_id,
        "customer_project_id": project_id,
        "site_id": None,
        "title": "Owned task",
        "description": None,
        "owner": owner,
        "status": status,
        "due_date": None,
        "transitions": [],
        "created_by": "pm-1",
        "created_at": _OWNER_AT,
        "updated_at": _OWNER_AT,
    }


def test_project_reads_report_owner_display_name_by_email_name_and_identifier(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec: Owners are reported by display name — a project read reports the
    person's directory display name (email when no name is recorded, the
    recorded name trimmed, the identifier when neither is recorded) alongside
    the owner identifier in its own field."""
    dsql.seed_identity_user("pm-1", email="pm-1@example.internal")
    dsql.seed_identity_user(
        "pm-2", email="pm-2@example.internal", display_name="  Ann  "
    )
    dsql.seed_identity_user("pm-noemail")
    p1, p2, p3 = (str(uuid.uuid4()) for _ in range(3))
    dsql.seed(
        "project_customer_project",
        [
            _project_row(p1, owner_user_id="pm-1", name="Email project"),
            _project_row(p2, owner_user_id="pm-2", name="Named project"),
            _project_row(p3, owner_user_id="pm-noemail", name="No-email project"),
        ],
    )
    as_caller(ADMIN)
    dsql.executed.clear()
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    by_id = {project["id"]: project for project in body}
    assert by_id[p1]["ownerUserId"] == "pm-1"
    assert by_id[p1]["ownerDisplayName"] == "pm-1@example.internal"
    assert by_id[p2]["ownerDisplayName"] == "Ann"
    assert by_id[p3]["ownerDisplayName"] == "pm-noemail"
    for project in body:
        assert project.get("ownerGroupName") is None
    # One batched display-name read for the whole page.
    assert len(dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)")) == 1

    response = _get(
        reads.get_customer_project_handler,
        f"{BASE_PATH}/customerProject/{p1}",
    )
    assert response["statusCode"] == 200
    item = json.loads(response["body"])
    assert item["ownerUserId"] == "pm-1"
    assert item["ownerDisplayName"] == "pm-1@example.internal"


def test_group_owned_project_reports_group_name_and_missing_group_falls_back(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec: A group-owned project reports the group's name; a missing group
    row falls back to the identifier (RR-1)."""
    dsql.seed_user_group(_GROUP_ID, "Connectivity PMs")
    p_group, p_orphan = str(uuid.uuid4()), str(uuid.uuid4())
    dsql.seed(
        "project_customer_project",
        [
            _project_row(p_group, owner_group_id=_GROUP_ID, name="Group project"),
            _project_row(
                p_orphan, owner_group_id=_OTHER_GROUP_ID, name="Orphan project"
            ),
        ],
    )
    as_caller(ADMIN)
    response = _get(
        reads.get_customer_project_handler, f"{BASE_PATH}/customerProject/{p_group}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["ownerUserId"] is None
    assert body["ownerGroupId"] == _GROUP_ID
    assert body["ownerGroupName"] == "Connectivity PMs"
    assert body["ownerDisplayName"] == "Connectivity PMs"

    response = _get(
        reads.get_customer_project_handler, f"{BASE_PATH}/customerProject/{p_orphan}"
    )
    assert response["statusCode"] == 200
    orphan = json.loads(response["body"])
    assert orphan["ownerUserId"] is None
    assert orphan["ownerGroupId"] == _OTHER_GROUP_ID
    assert orphan["ownerGroupName"] == _OTHER_GROUP_ID
    assert orphan["ownerDisplayName"] == _OTHER_GROUP_ID

    # The collection batches the group names: one query for the whole page.
    dsql.executed.clear()
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    listed = {project["id"]: project for project in json.loads(response["body"])}
    assert listed[p_group]["ownerDisplayName"] == "Connectivity PMs"
    assert listed[p_orphan]["ownerDisplayName"] == _OTHER_GROUP_ID
    assert len(dsql.sql_for("FROM identity_user_group WHERE id = ANY(%s)")) == 1


def test_owner_group_id_filter_narrows_collection_and_counts(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """The ownerGroupId filter narrows the collection (and its count) within
    the caller's readable set — the delivered PM row filter is unchanged."""
    dsql.seed_user_group(_GROUP_ID, "Connectivity PMs")
    dsql.seed_user_group(_OTHER_GROUP_ID, "Field Services")
    p_g1, p_g2, p_g1_other = (str(uuid.uuid4()) for _ in range(3))
    dsql.seed(
        "project_customer_project",
        [
            _project_row(p_g1, customer=ASSIGNED_CUSTOMER, owner_group_id=_GROUP_ID),
            _project_row(
                p_g2, customer=ASSIGNED_CUSTOMER, owner_group_id=_OTHER_GROUP_ID
            ),
            _project_row(
                p_g1_other,
                customer=UNASSIGNED_CUSTOMER,
                owner_group_id=_GROUP_ID,
            ),
        ],
    )
    as_caller(ADMIN)
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"ownerGroupId={_GROUP_ID}",
    )
    assert response["statusCode"] == 200
    headers = {key.lower(): value for key, value in response["headers"].items()}
    body = json.loads(response["body"])
    assert {project["id"] for project in body} == {p_g1, p_g1_other}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"

    # The PM's readable set is still the delivered customer row-filter.
    as_caller(PM)
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"ownerGroupId={_GROUP_ID}",
    )
    assert response["statusCode"] == 200
    headers = {key.lower(): value for key, value in response["headers"].items()}
    body = json.loads(response["body"])
    assert [project["id"] for project in body] == [p_g1]
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"

    as_caller(ADMIN)
    for query in ("ownerGroupId=not-a-uuid", "ownerGroupId="):
        response = _get(
            reads.list_customer_project_handler,
            f"{BASE_PATH}/customerProject",
            query,
        )
        assert response["statusCode"] == 400
        assert json.loads(response["body"])["reason"] == "InvalidInput"


def test_task_reads_carry_owner_display_name_and_ownerless_task_has_none(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec: A task read reports its owner's display name; an owner-less task
    keeps a null owner and no label."""
    dsql.seed_identity_user("pm-1", email="pm-1@example.internal")
    project_id, t1, t2 = (str(uuid.uuid4()) for _ in range(3))
    dsql.seed(
        "project_customer_project",
        [_project_row(project_id, owner_user_id="pm-1")],
    )
    dsql.seed(
        "project_task",
        [
            _task_row(t1, project_id=project_id, owner="pm-1"),
            _task_row(t2, project_id=project_id, owner=None),
        ],
    )
    as_caller(ADMIN)
    dsql.executed.clear()
    response = _get(reads.list_project_task_handler, f"{BASE_PATH}/projectTask")
    assert response["statusCode"] == 200
    listed = {task["id"]: task for task in json.loads(response["body"])}
    assert listed[t1]["owner"] == "pm-1"
    assert listed[t1]["ownerDisplayName"] == "pm-1@example.internal"
    assert listed[t2]["owner"] is None
    assert listed[t2].get("ownerDisplayName") is None
    assert len(dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)")) == 1

    response = _get(reads.get_project_task_handler, f"{BASE_PATH}/projectTask/{t1}")
    assert response["statusCode"] == 200
    item = json.loads(response["body"])
    assert item["owner"] == "pm-1"
    assert item["ownerDisplayName"] == "pm-1@example.internal"

    dsql.executed.clear()
    response = _get(reads.get_project_task_handler, f"{BASE_PATH}/projectTask/{t2}")
    assert response["statusCode"] == 200
    assert json.loads(response["body"]).get("ownerDisplayName") is None
    assert dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)") == []


def test_empty_page_and_unowned_page_perform_no_name_queries(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """An empty page and a page with no owner of either kind issue zero
    directory label queries."""
    project_id = str(uuid.uuid4())
    dsql.seed(
        "project_customer_project",
        [_project_row(project_id, owner_user_id=None)],
    )
    as_caller(ADMIN)
    dsql.executed.clear()
    response = _get(reads.list_customer_project_handler, f"{BASE_PATH}/customerProject")
    assert response["statusCode"] == 200
    assert json.loads(response["body"])[0]["id"] == project_id
    assert dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)") == []
    assert dsql.sql_for("FROM identity_user_group WHERE id = ANY(%s)") == []

    dsql.executed.clear()
    missing_group = str(uuid.uuid4())
    response = _get(
        reads.list_customer_project_handler,
        f"{BASE_PATH}/customerProject",
        f"ownerGroupId={missing_group}",
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == []
    assert dsql.sql_for("FROM identity_user u WHERE u.user_id = ANY(%s)") == []
    assert dsql.sql_for("FROM identity_user_group WHERE id = ANY(%s)") == []


def test_directory_failure_on_owner_label_read_is_503(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """A directory failure while resolving an owner label is a fail-closed
    503 ServiceUnavailable."""
    dsql.seed_identity_user("pm-1", email="pm-1@example.internal")
    project_id = str(uuid.uuid4())
    dsql.seed(
        "project_customer_project",
        [_project_row(project_id, owner_user_id="pm-1")],
    )
    as_caller(ADMIN)
    dsql._fail_on = "FROM identity_user u"
    response = _get(
        reads.get_customer_project_handler,
        f"{BASE_PATH}/customerProject/{project_id}",
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"
    assert body["message"] == "The identity directory is unreachable"
