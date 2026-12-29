"""Unit tests for the release-aware site reads and the internal M2M release
view (task 2.3, add-project-hierarchy-model; design › Handlers and modules;
threat-model I3/D3).

Covers the project-management spec scenarios:

- an unreleased site exposes ``inPlace``;
- a released site with an in-flight child order exposes ``inFlightChange``;
- a released site with no active service exposes ``inFlightChange`` (not
  ``changeOrder``);
- a live site (released, at least one active service, every active service
  ``completed``) exposes ``changeOrder`` and rolled-up status ``completed``;
- items of cancelled orders are shown as cancelled and stop contributing to
  the active roll-up;
- the site-list filters ``releaseState``, ``rolloutGroupId`` and ``releaseId``
  return only matching sites with ``X-Total-Count`` / ``X-Result-Count``;
- umbrella-order items never appear as site services or contribute to the
  roll-up;
- ``releaseView`` for a project with no groups, releases or sites returns 200
  with an empty ``sites`` collection, never 404 (review-focus item 3);
- ``releaseView`` is the internal M2M read: a user token is denied by the
  Cedar ``readProjectReleaseView`` action (bound to
  ``sourceComponent == "product-ordering"``), a policy outage fails closed
  with 503, and an unknown project is 404.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, FakePolicyClient
from galaxy_common import db
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

from project_management import deps, repository, router
from project_management.config import BASE_PATH

_NOW = datetime(2027, 1, 7, 9, 0, tzinfo=UTC)

#: The product-ordering M2M client (the only caller permitted by the
#: ``readProjectReleaseView`` Cedar permit: Client principal +
#: ``sourceComponent == "product-ordering"``).
PRODUCT_ORDERING_CLIENT_ID = "client-product-ordering-m2m"
PO_M2M = Caller(kind="client", subject=PRODUCT_ORDERING_CLIENT_ID, roles=())


class HierarchyReadPolicyClient(FakePolicyClient):
    """The conftest ``FakePolicyClient`` plus the ``readProjectReleaseView``
    semantics: a Client principal bound to ``sourceComponent ==
    "product-ordering"`` (and the named product-ordering client id) only — a
    User token (PM or admin) is an implicit deny (threat-model I3)."""

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if action.get("actionId") == "readProjectReleaseView":
            if principal.get("entityType") != "Client":
                return "IMPLICIT_DENY"
            source = (context.get("sourceComponent") or {}).get("string")
            if source != "product-ordering":
                return "IMPLICIT_DENY"
            if principal.get("entityId") != PRODUCT_ORDERING_CLIENT_ID:
                return "IMPLICIT_DENY"
            return "ALLOW"
        return super()._evaluate(principal, action, resource, context, entities)


@pytest.fixture
def vp() -> HierarchyReadPolicyClient:
    """Override the conftest policy fake with the hierarchy-read aware one."""
    client = HierarchyReadPolicyClient()
    deps.set_vp_client(client)
    return client


# --------------------------------------------------------------------------
# Helpers (seed data + HTTP calls through the delivered router)
# --------------------------------------------------------------------------


def _get(path: str, *, query: str = "") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}{path}",
            query_string=query,
        ),
        None,
    )


def _body(response: dict[str, Any]) -> Any:
    return json.loads(response["body"])


def _headers(response: dict[str, Any]) -> dict[str, str]:
    return {key.lower(): value for key, value in response["headers"].items()}


def _seed_project(
    dsql: Any,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    name: str = "Acme rollout",
) -> str:
    def work(conn: Any) -> str:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=customer,
            name=name,
            description=None,
        )
        return str(row["id"])

    return db.transaction(work, provider=deps.get_provider())


def _seed_site(
    dsql: Any,
    project_id: str,
    site_code: str,
    *,
    site_name: str | None = None,
    release_state: str | None = "unreleased",
    rollout_group_id: str | None = None,
) -> str:
    site_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_site (id, customer_project_id, site_code, "
            "site_name, place_ref, rolled_up_status, release_state, "
            "rollout_group_id, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                site_id,
                project_id,
                site_code,
                site_name or site_code.upper(),
                json.dumps({"code": site_code}),
                "pending",
                release_state,
                rollout_group_id,
                _NOW,
                _NOW,
            ),
        )

    db.transaction(work, provider=deps.get_provider())
    return site_id


def _seed_group(
    dsql: Any,
    project_id: str,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    name: str = "North sites",
) -> str:
    group_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_rollout_group (id, customer_project_id, "
            "customer_external_id, name, own_pm_user_id, created_at, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (group_id, project_id, customer, name, None, _NOW, _NOW),
        )

    db.transaction(work, provider=deps.get_provider())
    return group_id


def _seed_release(
    dsql: Any,
    *,
    group_id: str,
    project_id: str,
    site_ids: list[str],
    state: str = "pending",
) -> str:
    release_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_release (id, rollout_group_id, "
            "customer_project_id, state, released_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                release_id,
                group_id,
                project_id,
                state,
                _NOW if state == "released" else None,
                _NOW,
                _NOW,
            ),
        )
        for site_id in site_ids:
            conn.execute(
                "INSERT INTO project_release_site (release_id, site_id, "
                "created_at) VALUES (%s, %s, %s)",
                (release_id, site_id, _NOW),
            )

    db.transaction(work, provider=deps.get_provider())
    return release_id


def _seed_order(
    dsql: Any,
    project_id: str,
    *,
    order_id: str = "po-1",
    order_state: str = "inProgress",
    site_ids: list[str] | None = None,
    items: list[tuple[str, str]] | None = None,
) -> str:
    """A project order link with its site links and item rows (the delivered
    projection rows)."""

    def work(conn: Any) -> str:
        order, _ = repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=order_id,
            order_state=order_state,
            requested_completion_date=datetime(2027, 3, 31, tzinfo=UTC),
        )
        order_row_id = str(order["id"])
        for site_id in site_ids or []:
            repository.link_order_site(
                conn, order_project_id=order_row_id, site_id=site_id
            )
        for item_id, state in items or []:
            repository.find_or_create_order_item(
                conn,
                order_project_id=order_row_id,
                order_item_id=item_id,
                state=state,
            )
        return order_row_id

    return db.transaction(work, provider=deps.get_provider())


# --------------------------------------------------------------------------
# Site release lifecycle: releaseState + derived changePath
# --------------------------------------------------------------------------


def test_project_management__site_release_lifecycle__unreleased_site_exposes_in_place_path(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "An unreleased site exposes the in-place path": ``unreleased`` →
    change path ``inPlace``."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="unreleased")
    as_caller(ADMIN)

    response = _get(f"/projectSite/{site_id}")
    assert response["statusCode"] == 200
    site = _body(response)
    assert site["releaseState"] == "unreleased"
    assert site["changePath"] == "inPlace"
    assert site.get("services", []) == []
    assert site["rolledUpStatus"] == "pending"
    assert site["rolloutGroupId"] is None
    assert site["releaseId"] is None


def test_project_management__site_release_lifecycle__released_site_with_in_flight_child_exposes_in_flight_change(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "A released site exposes the in-flight path": released site with
    an in-progress child order → ``inFlightChange``; the child's item appears
    as a site service."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_id = _seed_site(
        dsql,
        project_id,
        "site-a",
        release_state="released",
        rollout_group_id=group_id,
    )
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=[site_id],
        state="released",
    )
    _seed_order(
        dsql,
        project_id,
        order_id="po-c",
        order_state="inProgress",
        site_ids=[site_id],
        items=[("oi-1", "inProgress")],
    )
    as_caller(ADMIN)

    response = _get(f"/projectSite/{site_id}")
    assert response["statusCode"] == 200
    site = _body(response)
    assert site["releaseState"] == "released"
    assert site["changePath"] == "inFlightChange"
    assert site["rolledUpStatus"] == "inProgress"
    assert site["rolloutGroupId"] == group_id
    assert site["releaseId"] == release_id
    services = site["services"]
    assert len(services) == 1
    assert services[0]["orderId"] == "po-c"
    assert services[0]["orderItemId"] == "oi-1"
    assert services[0]["fulfillmentStatus"] == "inProgress"


def test_project_management__site_release_lifecycle__released_site_with_no_active_service_exposes_in_flight_change(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "A released site with no active service exposes the in-flight
    path": released with no child order yet → ``inFlightChange``, never
    ``changeOrder``."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="released")
    as_caller(ADMIN)

    response = _get(f"/projectSite/{site_id}")
    assert response["statusCode"] == 200
    site = _body(response)
    assert site["releaseState"] == "released"
    assert site["changePath"] == "inFlightChange"
    assert site.get("services", []) == []
    assert site["rolledUpStatus"] == "pending"


def test_project_management__site_release_lifecycle__live_site_exposes_change_order_path(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "A live site exposes the change-order path": released with at
    least one active service, every active service ``completed`` →
    ``changeOrder`` and rolled-up status ``completed``."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="released")
    _seed_order(
        dsql,
        project_id,
        order_id="po-c",
        order_state="completed",
        site_ids=[site_id],
        items=[("oi-1", "completed"), ("oi-2", "completed")],
    )
    as_caller(ADMIN)

    response = _get(f"/projectSite/{site_id}")
    assert response["statusCode"] == 200
    site = _body(response)
    assert site["releaseState"] == "released"
    assert site["changePath"] == "changeOrder"
    assert site["rolledUpStatus"] == "completed"
    assert {service["fulfillmentStatus"] for service in site["services"]} == {
        "completed"
    }


def test_project_management__site_release_lifecycle__partly_completed_site_stays_in_flight(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """A released site with one completed and one in-progress active service
    is not live → ``inFlightChange`` (the every-active-service rule)."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="released")
    _seed_order(
        dsql,
        project_id,
        order_id="po-c",
        order_state="inProgress",
        site_ids=[site_id],
        items=[("oi-1", "completed"), ("oi-2", "inProgress")],
    )
    as_caller(ADMIN)

    site = _body(_get(f"/projectSite/{site_id}"))
    assert site["changePath"] == "inFlightChange"
    assert site["rolledUpStatus"] == "inProgress"


def test_project_management__site_release_lifecycle__cancelled_items_shown_and_excluded_from_active_rollup(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "Cancellation is reflected in the roll-up": a cancelled order's
    item is shown as cancelled and stops contributing to the active roll-up;
    with no active service left the site is not live (``inFlightChange``)."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="released")
    _seed_order(
        dsql,
        project_id,
        order_id="po-2",
        order_state="cancelled",
        site_ids=[site_id],
        items=[("oi-1", "cancelled")],
    )
    as_caller(ADMIN)

    site = _body(_get(f"/projectSite/{site_id}"))
    services = site["services"]
    assert len(services) == 1
    assert services[0]["orderId"] == "po-2"
    assert services[0]["fulfillmentStatus"] == "cancelled"
    assert site["rolledUpStatus"] == "cancelled"
    assert site["changePath"] == "inFlightChange"


# --------------------------------------------------------------------------
# Filters + headers + fields allow-list
# --------------------------------------------------------------------------


def _seed_filter_world(dsql: Any) -> dict[str, str]:
    """Spec "Sites are filtered by release state, group and release":
    project ``proj-1`` with unreleased ``site-a`` in group ``rg-1`` and release
    ``rel-1``, and released ``site-b`` in ``rg-1``."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_a = _seed_site(
        dsql,
        project_id,
        "site-a",
        release_state="unreleased",
        rollout_group_id=group_id,
    )
    site_b = _seed_site(
        dsql,
        project_id,
        "site-b",
        release_state="released",
        rollout_group_id=group_id,
    )
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=[site_a],
        state="pending",
    )
    return {
        "project": project_id,
        "group": group_id,
        "site_a": site_a,
        "site_b": site_b,
        "release": release_id,
    }


def test_project_management__site_release_lifecycle__sites_are_filtered_by_release_state_group_and_release(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "Sites are filtered by release state, group and release": each
    listing returns only the matching sites with matching paging headers."""
    world = _seed_filter_world(dsql)
    as_caller(ADMIN)

    by_state = _get("/projectSite", query="releaseState=released")
    assert by_state["statusCode"] == 200
    state_items = _body(by_state)
    assert [site["siteCode"] for site in state_items] == ["site-b"]
    assert _headers(by_state)["x-total-count"] == "1"
    assert _headers(by_state)["x-result-count"] == "1"

    by_group = _get("/projectSite", query=f"rolloutGroupId={world['group']}")
    assert by_group["statusCode"] == 200
    group_items = _body(by_group)
    assert {site["siteCode"] for site in group_items} == {"site-a", "site-b"}
    assert _headers(by_group)["x-total-count"] == "2"
    assert _headers(by_group)["x-result-count"] == "2"

    by_release = _get("/projectSite", query=f"releaseId={world['release']}")
    assert by_release["statusCode"] == 200
    release_items = _body(by_release)
    assert [site["siteCode"] for site in release_items] == ["site-a"]
    assert release_items[0]["releaseId"] == world["release"]
    assert _headers(by_release)["x-total-count"] == "1"
    assert _headers(by_release)["x-result-count"] == "1"

    # The filters compose with the project filter.
    combined = _get(
        "/projectSite",
        query=f"customerProjectId={world['project']}&releaseState=unreleased",
    )
    assert combined["statusCode"] == 200
    assert [site["siteCode"] for site in _body(combined)] == ["site-a"]


def test_project_management__site_release_lifecycle__unknown_release_filter_returns_empty_page(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """An unknown ``releaseId`` filter matches nothing (200, empty page,
    zero headers) — never an error."""
    _seed_filter_world(dsql)
    as_caller(ADMIN)

    response = _get("/projectSite", query=f"releaseId={uuid.uuid4()}")
    assert response["statusCode"] == 200
    assert _body(response) == []
    assert _headers(response)["x-total-count"] == "0"
    assert _headers(response)["x-result-count"] == "0"


def test_project_management__site_release_lifecycle__invalid_release_state_filter_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """The contract's ``releaseState`` filter enum is enforced (invalid →
    TMF 400 ``InvalidInput``); an empty filter value is also a 400."""
    _seed_filter_world(dsql)
    as_caller(ADMIN)

    invalid = _get("/projectSite", query="releaseState=bogus")
    assert invalid["statusCode"] == 400
    assert _body(invalid)["reason"] == "InvalidInput"

    empty = _get("/projectSite", query="releaseState=")
    assert empty["statusCode"] == 400
    assert _body(empty)["reason"] == "InvalidInput"


def test_project_management__site_release_lifecycle__fields_allow_list_includes_derived_fields(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """``fields=`` accepts the new contract attributes and still keeps the
    contract required attributes; an unknown attribute is a 400."""
    world = _seed_filter_world(dsql)
    as_caller(ADMIN)

    selected = _get(
        "/projectSite",
        query=f"releaseId={world['release']}&fields=releaseState,changePath",
    )
    assert selected["statusCode"] == 200
    site = _body(selected)[0]
    assert site["releaseState"] == "unreleased"
    assert site["changePath"] == "inPlace"
    # Required attributes always survive the projection.
    assert {
        "id",
        "href",
        "@type",
        "customerProjectId",
        "siteCode",
        "siteName",
        "rolledUpStatus",
    } <= set(site)

    unknown = _get("/projectSite", query="fields=bogusField")
    assert unknown["statusCode"] == 400
    assert "bogusField" in _body(unknown)["message"]


# --------------------------------------------------------------------------
# Umbrella-order items never appear as site services or in the roll-up
# --------------------------------------------------------------------------


def test_project_management__site_release_lifecycle__umbrella_items_are_absent_from_services_and_rollup(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "An umbrella order adds no site services": the released site
    lists only its released child order's services; the umbrella order linked
    to the project/site contributes nothing to the services or the roll-up.

    In the project-management projection the umbrella order's planning scope
    is not stored as delivered site-service rows (task 2.4); the read derives
    services and the roll-up from the release-aware site projections only.
    """
    project_id = _seed_project(dsql)
    site_a = _seed_site(dsql, project_id, "site-a", release_state="released")
    site_b = _seed_site(dsql, project_id, "site-b", release_state="unreleased")
    # The umbrella order is registered on the project and names both sites as
    # its planning scope (unreleased, held in no release) — it delivers no
    # execution-order items to the sites.
    _seed_order(
        dsql,
        project_id,
        order_id="po-u",
        order_state="acknowledged",
        site_ids=[site_a, site_b],
    )
    _seed_order(
        dsql,
        project_id,
        order_id="po-c",
        order_state="inProgress",
        site_ids=[site_a],
        items=[("oi-c", "inProgress")],
    )
    as_caller(ADMIN)

    released = _body(_get(f"/projectSite/{site_a}"))
    assert [service["orderId"] for service in released["services"]] == ["po-c"]
    assert released["rolledUpStatus"] == "inProgress"
    assert released["changePath"] == "inFlightChange"

    unreleased = _body(_get(f"/projectSite/{site_b}"))
    assert unreleased["releaseState"] == "unreleased"
    assert unreleased["changePath"] == "inPlace"
    assert unreleased.get("services", []) == []
    assert unreleased["rolledUpStatus"] == "pending"


# --------------------------------------------------------------------------
# Internal M2M releaseView read
# --------------------------------------------------------------------------


def test_project_management__release_view__empty_project_returns_200_with_empty_sites(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Review-focus item 3: a project with no groups, releases or sites
    returns 200 with an empty ``sites`` collection, never 404."""
    project_id = _seed_project(dsql)
    as_caller(PO_M2M)

    response = _get(f"/customerProject/{project_id}/releaseView")
    assert response["statusCode"] == 200
    body = _body(response)
    assert body == {
        "customerProjectId": project_id,
        "customerExternalId": ASSIGNED_CUSTOMER,
        "state": "active",
        "sites": [],
    }


def test_project_management__release_view__returns_sites_with_release_state_and_change_path(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """The bounded read model carries the project identity plus every site's
    release state, derived change path, rollout group and release id."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_a = _seed_site(
        dsql,
        project_id,
        "site-a",
        release_state="unreleased",
        rollout_group_id=group_id,
    )
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=[site_a],
        state="pending",
    )
    site_b = _seed_site(dsql, project_id, "site-b", release_state="released")
    _seed_order(
        dsql,
        project_id,
        order_id="po-c",
        order_state="inProgress",
        site_ids=[site_b],
        items=[("oi-1", "inProgress")],
    )
    site_c = _seed_site(dsql, project_id, "site-c", release_state="released")
    _seed_order(
        dsql,
        project_id,
        order_id="po-live",
        order_state="completed",
        site_ids=[site_c],
        items=[("oi-2", "completed")],
    )
    as_caller(PO_M2M)

    response = _get(f"/customerProject/{project_id}/releaseView")
    assert response["statusCode"] == 200
    body = _body(response)
    assert body["customerProjectId"] == project_id
    assert body["customerExternalId"] == ASSIGNED_CUSTOMER
    assert body["state"] == "active"
    sites = {site["siteCode"]: site for site in body["sites"]}
    assert set(sites) == {"site-a", "site-b", "site-c"}

    assert sites["site-a"] == {
        "siteId": site_a,
        "siteCode": "site-a",
        "siteName": "SITE-A",
        "releaseState": "unreleased",
        "changePath": "inPlace",
        "rolloutGroupId": group_id,
        "releaseId": release_id,
    }
    assert sites["site-b"]["releaseState"] == "released"
    assert sites["site-b"]["changePath"] == "inFlightChange"
    assert sites["site-b"]["rolloutGroupId"] is None
    assert sites["site-b"]["releaseId"] is None
    assert sites["site-c"]["releaseState"] == "released"
    assert sites["site-c"]["changePath"] == "changeOrder"


def test_project_management__release_view__denied_for_user_token(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Threat-model I3: ``releaseView`` is the internal M2M read — a PM user
    token is denied by Cedar (``sourceComponent`` binding) with no item data,
    and the decision carries the ``readProjectReleaseView`` action and the
    ``product-ordering`` source component."""
    project_id = _seed_project(dsql)
    site_id = _seed_site(dsql, project_id, "site-a", release_state="released")
    as_caller(PM)

    response = _get(f"/customerProject/{project_id}/releaseView")
    assert response["statusCode"] == 403
    assert _body(response)["reason"] == "Forbidden"
    assert site_id not in response["body"]
    assert "site-a" not in response["body"]

    assert len(vp.calls) == 1
    call = vp.calls[0]
    assert call["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readProjectReleaseView",
    }
    assert call["resource"]["entityType"] == "ProjectReleaseView"
    assert call["context"]["sourceComponent"] == {"string": "product-ordering"}


def test_project_management__release_view__unknown_project_is_404_for_m2m(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """An unknown project id is a TMF 404 for the authorized M2M caller."""
    as_caller(PO_M2M)
    missing = str(uuid.uuid4())

    response = _get(f"/customerProject/{missing}/releaseView")
    assert response["statusCode"] == 404
    assert _body(response)["reason"] == "NotFound"


def test_project_management__release_view__policy_outage_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """Fail closed: an unavailable policy service is a 503, never access."""
    project_id = _seed_project(dsql)
    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("VP down")))
    as_caller(PO_M2M)

    response = _get(f"/customerProject/{project_id}/releaseView")
    assert response["statusCode"] == 503
    assert _body(response)["reason"] == "PolicyServiceUnavailable"
    assert "sites" not in response["body"]  # no item data


# --------------------------------------------------------------------------
# Order-scoped internal M2M releaseView read (F-01: the authoritative
# umbrella→project linkage; contract › getOrderProjectReleaseView)
# --------------------------------------------------------------------------


def test_project_management__release_view__order_scoped_returns_the_linked_projects_view(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """``GET /order/{orderId}/releaseView`` resolves the linked customer
    project through ``project_order.order_id`` (the order-feed link) and
    returns the same ``ProjectReleaseView`` as the project-scoped read."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_a = _seed_site(
        dsql,
        project_id,
        "site-a",
        release_state="unreleased",
        rollout_group_id=group_id,
    )
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=[site_a],
        state="pending",
    )
    site_b = _seed_site(dsql, project_id, "site-b", release_state="released")
    order_id = str(uuid.uuid4())
    _seed_order(
        dsql,
        project_id,
        order_id=order_id,
        order_state="acknowledged",
        site_ids=[site_b],
        items=[("oi-1", "inProgress")],
    )
    as_caller(PO_M2M)

    response = _get(f"/order/{order_id}/releaseView")
    assert response["statusCode"] == 200
    body = _body(response)
    assert body["customerProjectId"] == project_id
    assert body["customerExternalId"] == ASSIGNED_CUSTOMER
    assert body["state"] == "active"
    sites = {site["siteCode"]: site for site in body["sites"]}
    assert set(sites) == {"site-a", "site-b"}
    assert sites["site-a"]["releaseState"] == "unreleased"
    assert sites["site-a"]["changePath"] == "inPlace"
    assert sites["site-a"]["rolloutGroupId"] == group_id
    assert sites["site-a"]["releaseId"] == release_id
    assert sites["site-b"]["releaseState"] == "released"
    assert sites["site-b"]["changePath"] == "inFlightChange"


def test_project_management__release_view__order_scoped_unknown_order_is_404_for_m2m(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """An order id that is not linked to a project is a TMF 404 for the
    authorized M2M caller (only after the allow decision — no oracle)."""
    _seed_project(dsql)
    as_caller(PO_M2M)

    response = _get(f"/order/{uuid.uuid4()}/releaseView")
    assert response["statusCode"] == 404
    assert _body(response)["reason"] == "NotFound"
    assert len(vp.calls) == 1  # authorized before the existence lookup


def test_project_management__release_view__order_scoped_denied_for_user_token(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """The order-scoped read is M2M-only: a PM user token is denied with no
    item data (same Cedar action and ProjectReleaseView resource)."""
    project_id = _seed_project(dsql)
    order_id = str(uuid.uuid4())
    _seed_order(dsql, project_id, order_id=order_id, order_state="acknowledged")
    as_caller(PM)

    response = _get(f"/order/{order_id}/releaseView")
    assert response["statusCode"] == 403
    assert _body(response)["reason"] == "Forbidden"
    assert "sites" not in response["body"]
    assert len(vp.calls) == 1
    call = vp.calls[0]
    assert call["action"]["actionId"] == "readProjectReleaseView"
    assert call["resource"]["entityType"] == "ProjectReleaseView"
    assert call["context"]["sourceComponent"] == {"string": "product-ordering"}


def test_project_management__release_view__order_scoped_policy_outage_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """Fail closed: an unavailable policy service is a 503, never access."""
    project_id = _seed_project(dsql)
    order_id = str(uuid.uuid4())
    _seed_order(dsql, project_id, order_id=order_id, order_state="acknowledged")
    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("VP down")))
    as_caller(PO_M2M)

    response = _get(f"/order/{order_id}/releaseView")
    assert response["statusCode"] == 503
    assert _body(response)["reason"] == "PolicyServiceUnavailable"
    assert "sites" not in response["body"]


def test_project_management__release_view__router_dispatches_order_scoped_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from project_management import reads

    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    monkeypatch.setattr(
        reads, "get_order_project_release_view_handler", lambda e, c: sentinel
    )
    path = f"{BASE_PATH}/order/{uuid.uuid4()}/releaseView"
    assert router.handler(make_api_event(method="GET", path=path), None) is sentinel


# --------------------------------------------------------------------------
# Bounded DSQL reads — no N+1 per site or per order (F-06)
# --------------------------------------------------------------------------


def test_project_management__site_release_lifecycle__list_sites_reads_are_batched(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """The release-aware site list batches its reads: a constant number of
    DSQL queries for ten sites with per-site orders and items (no per-site or
    per-order reads)."""
    project_id = _seed_project(dsql)
    for index in range(10):
        code = f"site-{index:02d}"
        state = "released" if index % 2 == 0 else "unreleased"
        site_id = _seed_site(dsql, project_id, code, release_state=state)
        if index % 2 == 0:
            in_flight = index % 4 == 0
            _seed_order(
                dsql,
                project_id,
                order_id=f"po-list-{index:02d}",
                order_state="inProgress" if in_flight else "completed",
                site_ids=[site_id],
                items=[
                    (f"oi-{index}-1", "inProgress" if in_flight else "completed"),
                    (f"oi-{index}-2", "completed"),
                ],
            )
    as_caller(ADMIN)

    before = len(dsql.executed)
    response = _get("/projectSite", query="limit=100")
    queries = dsql.executed[before:]

    assert response["statusCode"] == 200
    items = _body(response)
    assert len(items) == 10
    assert len(queries) <= 8, f"site list reads are not batched: {len(queries)}"
    by_code = {site["siteCode"]: site for site in items}
    assert by_code["site-00"]["changePath"] == "inFlightChange"
    assert by_code["site-01"]["changePath"] == "inPlace"
    assert by_code["site-02"]["changePath"] == "changeOrder"


def test_project_management__release_view__reads_are_batched_for_many_sites(
    as_caller: Any, vp: HierarchyReadPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Both release-view reads batch the site/order/item reads: a constant
    number of DSQL queries for twelve sites (the intake-path budget —
    design › NFRs)."""
    project_id = _seed_project(dsql)
    for index in range(12):
        site_id = _seed_site(
            dsql, project_id, f"site-{index:02d}", release_state="released"
        )
        _seed_order(
            dsql,
            project_id,
            order_id=f"po-rv-{index:02d}",
            order_state="completed",
            site_ids=[site_id],
            items=[(f"oi-{index}", "completed")],
        )
    order_id = str(uuid.uuid4())
    _seed_order(dsql, project_id, order_id=order_id, order_state="acknowledged")
    as_caller(PO_M2M)

    before = len(dsql.executed)
    response = _get(f"/customerProject/{project_id}/releaseView")
    queries = dsql.executed[before:]
    assert response["statusCode"] == 200
    body = _body(response)
    assert len(body["sites"]) == 12
    assert all(site["changePath"] == "changeOrder" for site in body["sites"])
    assert len(queries) <= 8, f"release view reads are not batched: {len(queries)}"

    before_order = len(dsql.executed)
    order_response = _get(f"/order/{order_id}/releaseView")
    order_queries = dsql.executed[before_order:]
    assert order_response["statusCode"] == 200
    assert len(_body(order_response)["sites"]) == 12
    assert len(order_queries) <= 10, (
        f"order-scoped release view reads are not batched: {len(order_queries)}"
    )
