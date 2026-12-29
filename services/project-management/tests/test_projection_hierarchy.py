"""Unit tests for the order-feed projection's hierarchy intake path (task 2.4,
add-project-hierarchy-model; design › Handlers and modules › order-feed
consumer; specs/project-management/spec.md).

Covers the project-management spec scenarios:

- transactional order auto-releases: project created with sites ``released``
  in one release under a default rollout group and one milestone;
- umbrella order registers its sites ``unreleased``, held in no release;
- a second order joins the existing project and site without duplication;
- a child order joins the project named by its ``projectReference`` and links
  to its existing released site — release state stays ``released`` and no new
  site or release is created;
- umbrella-order items do not appear as site services (the umbrella order is
  never linked to its sites and its own items are not projected);
- a redelivered event duplicates nothing (project, sites, groups, releases,
  orders, items and milestones unchanged);
- downstream unavailability does not affect acceptance: the event is reported
  as a batch item failure (retried through the queue to the DLQ after the
  configured attempts) and a post-recovery redelivery processes it once;
- an umbrella order's milestone tracks its **child orders'** items — not its
  own — with none yet it is neither in jeopardy nor achieved, jeopardy names
  the child item, and it is achieved when every child item completes.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from conftest import make_order
from galaxy_common import db
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import consumer, deps, domain, projection, repository

ORDER_ID = str(uuid.uuid4())
SECOND_ORDER_ID = str(uuid.uuid4())
CHILD_ORDER_ID = str(uuid.uuid4())

CREATE_EVENT = "galaxy.product-ordering.ProductOrderCreateEvent"
STATE_CHANGE_EVENT = "galaxy.product-ordering.ProductOrderStateChangeEvent"
#: The legacy non-prefixed jeopardy signal the product-ordering queue accepts.
JEOPARDY_EVENT = "PlanItemJeopardyRaisedEvent"
PRODUCT_ORDERING_QUEUE_ARN = (
    "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management"
)
SITE_STATE_CHANGE_TYPE = "galaxy.project-management.ProjectSiteStateChangeEvent"
ROLLOUT_GROUP_CREATE_TYPE = "galaxy.project-management.RolloutGroupCreateEvent"
RELEASE_CREATE_TYPE = "galaxy.project-management.ReleaseCreateEvent"
RELEASE_STATE_CHANGE_TYPE = "galaxy.project-management.ReleaseStateChangeEvent"
PROJECT_CREATE_TYPE = "galaxy.project-management.CustomerProjectCreateEvent"
MILESTONE_STATE_CHANGE_TYPE = "galaxy.project-management.MilestoneStateChangeEvent"


def _place(code: str) -> dict[str, Any]:
    return {"@type": "GeographicSite", "code": code, "name": f"Site {code.upper()}"}


def _order(
    order_id: str,
    *,
    classification: str | None = None,
    places: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
    parent: str | None = None,
    project: str | None = None,
    state: str = "acknowledged",
    requested_completion_date: str | None = "2027-03-31T00:00:00+00:00",
) -> dict[str, Any]:
    """A product-order resource carrying optional hierarchy extensions."""
    order = make_order(
        order_id,
        state=state,
        places=places,
        items=items,
        requested_completion_date=requested_completion_date,
    )
    if classification is not None:
        order["orderClassification"] = classification
    if parent is not None:
        order["parentOrderReference"] = {
            "@type": "ProductOrderRef",
            "id": parent,
        }
    if project is not None:
        order["projectReference"] = {
            "@type": "CustomerProjectRef",
            "id": project,
        }
    return order


def _envelope(
    event_type: str,
    *,
    order_id: str | None,
    event: dict[str, Any],
    event_id: str | None = None,
    correlationid: str = "corr-hierarchy-1",
) -> dict[str, Any]:
    eid = event_id or str(uuid.uuid4())
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": eid,
        "source": "urn:galaxy:product-ordering",
        "type": event_type,
        "subject": order_id or "x",
        "datacontenttype": "application/json",
        "correlationid": correlationid,
        "data": {
            "eventId": eid,
            "eventTime": "2026-12-08T00:00:00+00:00",
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": correlationid,
            "event": event,
        },
    }
    if order_id:
        envelope["orderid"] = order_id
    return {"detail": envelope}


def _record(
    body: dict[str, Any], message_id: str = "m-1", attempt: int = 1
) -> dict[str, Any]:
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "attributes": {"approximateReceiveCount": str(attempt)},
        "eventSourceARN": PRODUCT_ORDERING_QUEUE_ARN,
    }


def _consume(
    event_type: str,
    *,
    order_id: str | None,
    event: dict[str, Any],
    event_id: str | None = None,
    message_id: str = "m-1",
    attempt: int = 1,
) -> dict[str, Any]:
    envelope = _envelope(event_type, order_id=order_id, event=event, event_id=event_id)
    return consumer.handler({"Records": [_record(envelope, message_id, attempt)]}, None)


def _project(dsql: Any) -> dict[str, Any]:
    projects = dsql.tables["project_customer_project"]
    assert len(projects) == 1
    return dict(projects[0])


def _seed_project_with_released_site(
    dsql: Any, *, project_id: str, site_code: str = "site-a"
) -> str:
    """Seed a customer project with one site already ``released`` (the state a
    release command produces)."""

    def work(conn: Any) -> str:
        repository.insert_manual_project(
            conn,
            project_id=project_id,
            customer_external_id="c-1",
            name="Customer project",
            description=None,
        )
        site, _ = repository.find_or_create_site(
            conn,
            project_id=project_id,
            site_code=site_code,
            site_name=f"Site {site_code.upper()}",
            place_ref={"code": site_code},
        )
        conn.execute(
            "UPDATE project_site SET release_state = %s WHERE id = %s",
            ("released", str(site["id"])),
        )
        return str(site["id"])

    return db.transaction(work, provider=deps.get_provider())


# --------------------------------------------------------------------------
# Intake paths — transactional, umbrella, second order, child
# --------------------------------------------------------------------------


def test_transactional_order_auto_releases_sites_in_one_release_under_default_group(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "Accepted order creates project with sites and
    milestone": a transactional-path order creates the project with both sites
    ``released`` in one release under a default rollout group and one
    milestone. The classification is carried on the create event (the
    read-back does not carry it here, proving the consumer reads it)."""
    places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    event_order = _order(
        ORDER_ID,
        classification="transactional",
        places=places,
        items=[{"id": "oi-1"}],
    )
    response = _consume(
        CREATE_EVENT, order_id=ORDER_ID, event={"productOrder": event_order}
    )
    assert response == {"batchItemFailures": []}

    project = _project(dsql)
    project_id = str(project["id"])

    sites = dsql.tables["project_site"]
    assert {site["site_code"] for site in sites} == {"site-a", "site-b"}
    assert all(site.get("release_state") == "released" for site in sites)

    groups = dsql.tables.get("project_rollout_group", [])
    assert len(groups) == 1
    group_id = str(groups[0]["id"])
    assert str(groups[0]["customer_project_id"]) == project_id
    assert all(str(site.get("rollout_group_id")) == group_id for site in sites)

    releases = dsql.tables.get("project_release", [])
    assert len(releases) == 1
    assert releases[0]["state"] == "released"
    assert releases[0]["released_at"] is not None
    assert str(releases[0]["rollout_group_id"]) == group_id
    assert str(releases[0]["customer_project_id"]) == project_id

    memberships = dsql.tables.get("project_release_site", [])
    assert {str(entry["site_id"]) for entry in memberships} == {
        str(site["id"]) for site in sites
    }
    assert all(
        str(entry["release_id"]) == str(releases[0]["id"]) for entry in memberships
    )

    order_rows = dsql.tables["project_order"]
    assert len(order_rows) == 1
    assert order_rows[0]["order_id"] == ORDER_ID
    links = dsql.tables["project_order_site"]
    assert {str(link["site_id"]) for link in links} == {
        str(site["id"]) for site in sites
    }

    milestones = dsql.tables["project_milestone"]
    assert len(milestones) == 1
    assert str(milestones[0]["due_date"]).startswith("2027-03-31")

    # The spec requirement "Rollout group, release and site release changes are
    # announced as events": the auto-created default group, the auto-release and
    # every auto-released site each publish their event in the same commit.
    types = {envelope["type"] for envelope in publisher.published}
    assert types == {
        PROJECT_CREATE_TYPE,
        MILESTONE_STATE_CHANGE_TYPE,
        ROLLOUT_GROUP_CREATE_TYPE,
        RELEASE_CREATE_TYPE,
        RELEASE_STATE_CHANGE_TYPE,
        SITE_STATE_CHANGE_TYPE,
    }
    group_id = str(groups[0]["id"])
    release_id = str(releases[0]["id"])
    site_ids = sorted(str(site["id"]) for site in sites)

    group_events = [
        e for e in publisher.published if e["type"] == ROLLOUT_GROUP_CREATE_TYPE
    ]
    assert len(group_events) == 1
    assert group_events[0]["subject"] == group_id
    assert group_events[0]["correlationid"] == "corr-hierarchy-1"
    assert group_events[0]["data"]["event"]["rolloutGroup"]["id"] == group_id
    assert group_events[0]["data"]["event"]["rolloutGroup"]["name"] == (
        "Default rollout group"
    )

    release_create_events = [
        e for e in publisher.published if e["type"] == RELEASE_CREATE_TYPE
    ]
    assert len(release_create_events) == 1
    assert release_create_events[0]["subject"] == release_id
    assert release_create_events[0]["correlationid"] == "corr-hierarchy-1"
    created_release = release_create_events[0]["data"]["event"]["release"]
    assert created_release["id"] == release_id
    assert created_release["state"] == "released"
    assert created_release["rolloutGroupId"] == group_id
    assert {str(site["id"]) for site in created_release["sites"]} == set(site_ids)

    release_state_events = [
        e for e in publisher.published if e["type"] == RELEASE_STATE_CHANGE_TYPE
    ]
    assert len(release_state_events) == 1
    assert release_state_events[0]["subject"] == release_id
    assert release_state_events[0]["correlationid"] == "corr-hierarchy-1"
    state_body = release_state_events[0]["data"]["event"]["release"]
    assert state_body["id"] == release_id
    assert state_body["state"] == "released"
    assert {str(site["id"]) for site in state_body["sites"]} == set(site_ids)

    site_events = [
        e for e in publisher.published if e["type"] == SITE_STATE_CHANGE_TYPE
    ]
    assert len(site_events) == 2
    assert {e["subject"] for e in site_events} == set(site_ids)
    for event in site_events:
        assert event["correlationid"] == "corr-hierarchy-1"
        site_body = event["data"]["event"]["projectSite"]
        assert site_body["id"] == event["subject"]
        assert site_body["releaseState"] == "released"
        assert site_body["previousReleaseState"] == "unreleased"


def test_transactional_auto_release_audits_each_site_release_state_change(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """Spec scenario "A site's release state change is audited" (SEC-7): the
    order-feed auto-release of a transactional order writes one ``projectSite``
    ``stateChange`` audit entry per auto-released site in the same transaction,
    with the component/``system`` actor, the correlation id and the old/new
    release states."""
    places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    event_order = _order(
        ORDER_ID,
        classification="transactional",
        places=places,
        items=[{"id": "oi-1"}],
    )
    response = _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={"productOrder": event_order},
    )
    assert response == {"batchItemFailures": []}

    sites = dsql.tables["project_site"]
    site_ids = sorted(str(site["id"]) for site in sites)
    assert len(site_ids) == 2
    audit_rows = [
        row
        for row in dsql.tables.get("project_audit_record", [])
        if row.get("action") == "stateChange"
    ]
    assert len(audit_rows) == 2
    assert sorted(row["entity_id"] for row in audit_rows) == site_ids
    for row in audit_rows:
        assert row["entity_type"] == "projectSite"
        assert row["actor_id"] == "project-management"
        assert row["actor_type"] == "system"
        assert row["correlation_id"] == "corr-hierarchy-1"
        assert row["old_values"] == {"releaseState": "unreleased"}
        assert row["new_values"] == {"releaseState": "released"}
        assert row["context"]["field"] == "releaseState"
        assert row["context"]["oldValue"] == "unreleased"
        assert row["context"]["newValue"] == "released"

    # A redelivered event finds the sites released and writes no new audit
    # entry.
    second = _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={"productOrder": event_order},
        message_id="m-2",
    )
    assert second == {"batchItemFailures": []}
    assert (
        len(
            [
                row
                for row in dsql.tables.get("project_audit_record", [])
                if row.get("action") == "stateChange"
            ]
        )
        == 2
    )


def test_umbrella_order_registers_sites_unreleased_with_no_release(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "Accepted agreement-path order registers its sites
    unreleased": an umbrella order registers its sites ``unreleased``, held in
    no release, linked to the project as its umbrella order."""
    places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-u"}]
    )
    event_order = _order(
        ORDER_ID,
        classification="umbrella",
        places=places,
        items=[{"id": "oi-u"}],
    )
    response = _consume(
        CREATE_EVENT, order_id=ORDER_ID, event={"productOrder": event_order}
    )
    assert response == {"batchItemFailures": []}

    project = _project(dsql)
    project_id = str(project["id"])
    sites = dsql.tables["project_site"]
    assert {site["site_code"] for site in sites} == {"site-a", "site-b"}
    assert all(site.get("release_state") == "unreleased" for site in sites)
    assert all(site.get("rollout_group_id") is None for site in sites)

    assert dsql.tables.get("project_rollout_group", []) == []
    assert dsql.tables.get("project_release", []) == []
    assert dsql.tables.get("project_release_site", []) == []

    order_rows = dsql.tables["project_order"]
    assert len(order_rows) == 1
    assert order_rows[0]["order_id"] == ORDER_ID
    assert str(order_rows[0]["customer_project_id"]) == project_id
    # Umbrella items are planning scope — never linked to the sites.
    assert dsql.tables.get("project_order_site", []) == []

    types = {envelope["type"] for envelope in publisher.published}
    assert types == {PROJECT_CREATE_TYPE, MILESTONE_STATE_CHANGE_TYPE}


def test_second_order_joins_existing_project_and_site_without_duplication(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "Second order joins the existing project and site":
    no duplicate project or site is created and the order links to the
    existing site; the already-released site is not released twice."""
    first_places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=first_places, items=[{"id": "oi-1"}]
    )
    _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={
            "productOrder": _order(
                ORDER_ID,
                classification="transactional",
                places=first_places,
                items=[{"id": "oi-1"}],
            )
        },
    )

    second_places = [_place("site-a")]
    order_client.orders[SECOND_ORDER_ID] = _order(
        SECOND_ORDER_ID, places=second_places, items=[{"id": "oi-2"}]
    )
    response = _consume(
        CREATE_EVENT,
        order_id=SECOND_ORDER_ID,
        event={
            "productOrder": _order(
                SECOND_ORDER_ID,
                classification="transactional",
                places=second_places,
                items=[{"id": "oi-2"}],
            )
        },
    )
    assert response == {"batchItemFailures": []}

    assert len(dsql.tables["project_customer_project"]) == 1
    sites = dsql.tables["project_site"]
    assert len(sites) == 2
    assert {site["site_code"] for site in sites} == {"site-a", "site-b"}
    assert all(site.get("release_state") == "released" for site in sites)

    # The default group and its release are reused — no duplicates.
    assert len(dsql.tables.get("project_rollout_group", [])) == 1
    assert len(dsql.tables.get("project_release", [])) == 1
    assert len(dsql.tables.get("project_release_site", [])) == 2

    order_rows = dsql.tables["project_order"]
    assert {row["order_id"] for row in order_rows} == {ORDER_ID, SECOND_ORDER_ID}
    second_row = next(row for row in order_rows if row["order_id"] == SECOND_ORDER_ID)
    site_a = next(site for site in sites if site["site_code"] == "site-a")
    links = dsql.tables["project_order_site"]
    assert any(
        str(link["order_project_id"]) == str(second_row["id"])
        and str(link["site_id"]) == str(site_a["id"])
        for link in links
    )


def test_second_transactional_order_reuses_group_and_publishes_release_and_site_events(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """A later transactional order that introduces a new site reuses the
    existing default rollout group (no second group-create event) and publishes
    the release-create, release-state-change and site-state-change events for
    the new release and site."""
    places = [_place("site-a")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={
            "productOrder": _order(
                ORDER_ID,
                classification="transactional",
                places=places,
                items=[{"id": "oi-1"}],
            )
        },
    )
    group_id = str(dsql.tables["project_rollout_group"][0]["id"])
    publisher.published.clear()

    new_places = [_place("site-c")]
    order_client.orders[SECOND_ORDER_ID] = _order(
        SECOND_ORDER_ID, places=new_places, items=[{"id": "oi-2"}]
    )
    response = _consume(
        CREATE_EVENT,
        order_id=SECOND_ORDER_ID,
        event={
            "productOrder": _order(
                SECOND_ORDER_ID,
                classification="transactional",
                places=new_places,
                items=[{"id": "oi-2"}],
            )
        },
    )
    assert response == {"batchItemFailures": []}
    # The default group is reused — no duplicate group, no second create event.
    assert len(dsql.tables["project_rollout_group"]) == 1
    assert str(dsql.tables["project_rollout_group"][0]["id"]) == group_id
    # A new release holds the new site under the existing group.
    releases = dsql.tables["project_release"]
    assert len(releases) == 2
    site_c = next(
        site for site in dsql.tables["project_site"] if site["site_code"] == "site-c"
    )
    assert site_c["release_state"] == "released"
    assert str(site_c["rollout_group_id"]) == group_id
    site_c_membership = next(
        row
        for row in dsql.tables["project_release_site"]
        if str(row["site_id"]) == str(site_c["id"])
    )
    new_release_id = str(site_c_membership["release_id"])
    new_release = next(r for r in releases if str(r["id"]) == new_release_id)
    assert new_release["state"] == "released"
    assert str(new_release["rollout_group_id"]) == group_id

    types = {envelope["type"] for envelope in publisher.published}
    assert ROLLOUT_GROUP_CREATE_TYPE not in types
    assert {
        MILESTONE_STATE_CHANGE_TYPE,
        RELEASE_CREATE_TYPE,
        RELEASE_STATE_CHANGE_TYPE,
        SITE_STATE_CHANGE_TYPE,
    } <= types
    release_events = [
        e
        for e in publisher.published
        if e["type"] in (RELEASE_CREATE_TYPE, RELEASE_STATE_CHANGE_TYPE)
    ]
    assert {e["subject"] for e in release_events} == {new_release_id}
    site_events = [
        e for e in publisher.published if e["type"] == SITE_STATE_CHANGE_TYPE
    ]
    assert [e["subject"] for e in site_events] == [str(site_c["id"])]
    assert site_events[0]["correlationid"] == "corr-hierarchy-1"
    assert site_events[0]["data"]["event"]["projectSite"]["releaseState"] == "released"


def test_child_order_joins_referenced_projects_released_site(
    dsql: Any, order_client: Any, dedupe: Any
) -> None:
    """The spec scenario "Child order joins the project and its parent's
    released site": the child joins the project named by its
    ``projectReference`` and links to the existing released site — no new
    project, site or release is created and the release state stays
    ``released``."""
    project_id = str(uuid.uuid4())
    site_id = _seed_project_with_released_site(dsql, project_id=project_id)
    parent_id = str(uuid.uuid4())

    def seed_parent(conn: Any) -> None:
        repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=parent_id,
            order_state="acknowledged",
            requested_completion_date=None,
        )

    db.transaction(seed_parent, provider=deps.get_provider())

    places = [_place("site-a")]
    order_client.orders[CHILD_ORDER_ID] = _order(
        CHILD_ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    event_order = _order(
        CHILD_ORDER_ID,
        classification="child",
        places=places,
        items=[{"id": "oi-1"}],
        parent=parent_id,
        project=project_id,
    )
    response = _consume(
        CREATE_EVENT, order_id=CHILD_ORDER_ID, event={"productOrder": event_order}
    )
    assert response == {"batchItemFailures": []}

    # The child joined the referenced project (no new order-feed project).
    assert len(dsql.tables["project_customer_project"]) == 1
    assert str(dsql.tables["project_customer_project"][0]["id"]) == project_id

    # No new site, no new release, release state unchanged.
    sites = dsql.tables["project_site"]
    assert len(sites) == 1
    assert str(sites[0]["id"]) == site_id
    assert sites[0]["release_state"] == "released"
    assert dsql.tables.get("project_release", []) == []
    assert dsql.tables.get("project_release_site", []) == []

    order_row = next(
        row for row in dsql.tables["project_order"] if row["order_id"] == CHILD_ORDER_ID
    )
    assert str(order_row["customer_project_id"]) == project_id
    links = dsql.tables["project_order_site"]
    assert any(
        str(link["order_project_id"]) == str(order_row["id"])
        and str(link["site_id"]) == site_id
        for link in links
    )
    items = dsql.tables["project_order_item"]
    assert any(
        str(item["order_project_id"]) == str(order_row["id"])
        and item["order_item_id"] == "oi-1"
        for item in items
    )


def test_umbrella_items_do_not_appear_as_site_services(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "Umbrella order items do not appear as site
    services": the umbrella's own items are not projected against its sites,
    so the site's services and roll-up never derive from them."""
    places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-u1"}, {"id": "oi-u2"}]
    )
    _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={
            "productOrder": _order(
                ORDER_ID,
                classification="umbrella",
                places=places,
                items=[{"id": "oi-u1"}, {"id": "oi-u2"}],
            )
        },
    )

    project_id = str(_project(dsql)["id"])
    order_row = next(
        row for row in dsql.tables["project_order"] if row["order_id"] == ORDER_ID
    )
    # No site link and no projected own items for the umbrella order.
    assert not [
        link
        for link in dsql.tables.get("project_order_site", [])
        if str(link["order_project_id"]) == str(order_row["id"])
    ]
    assert not [
        item
        for item in dsql.tables.get("project_order_item", [])
        if str(item["order_project_id"]) == str(order_row["id"])
    ]

    def work(conn: Any) -> list[dict[str, Any]]:
        site_a = repository.get_site_by_code(
            conn, customer_project_id=project_id, site_code="site-a"
        )
        assert site_a is not None
        services: list[dict[str, Any]] = []
        for order in repository.order_rows_for_site(conn, str(site_a["id"])):
            services.extend(repository.get_order_items(conn, str(order["id"])))
        return services

    assert db.transaction(work, provider=deps.get_provider()) == []
    site_a = next(
        site for site in dsql.tables["project_site"] if site["site_code"] == "site-a"
    )
    assert site_a["rolled_up_status"] == "pending"
    assert site_a["release_state"] == "unreleased"


# --------------------------------------------------------------------------
# Idempotency + downstream unavailability
# --------------------------------------------------------------------------


def test_redelivered_event_duplicates_nothing(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "Redelivered event does not duplicate project data":
    the same event delivered again leaves the project, sites, group, release,
    order links and milestones unchanged and publishes nothing."""
    places = [_place("site-a"), _place("site-b")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    event = {
        "productOrder": _order(
            ORDER_ID,
            classification="transactional",
            places=places,
            items=[{"id": "oi-1"}],
        )
    }
    first = _consume(
        CREATE_EVENT, order_id=ORDER_ID, event=event, event_id="evt-hierarchy-1"
    )
    assert first == {"batchItemFailures": []}
    # The transactional auto-release state is present (this is what the
    # redelivery must not duplicate).
    assert len(dsql.tables.get("project_rollout_group", [])) == 1
    assert len(dsql.tables.get("project_release", [])) == 1
    assert len(dsql.tables.get("project_release_site", [])) == 2

    before = {table: len(rows) for table, rows in dsql.tables.items()}
    publisher.published.clear()
    second = _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event=event,
        event_id="evt-hierarchy-1",
        message_id="m-2",
    )
    after = {table: len(rows) for table, rows in dsql.tables.items()}

    assert second == {"batchItemFailures": []}
    assert after == before
    assert publisher.published == []


def test_downstream_unavailability_does_not_affect_acceptance(
    dsql: Any, order_client: Any, dedupe: Any
) -> None:
    """The spec scenario "Downstream unavailability does not affect order
    acceptance": the event is reported as a batch item failure (retried
    through the queue, dead-lettered after the configured attempts) with no
    claim and no projection write; a post-recovery redelivery processes it
    once into the transactional auto-release state."""
    places = [_place("site-a")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-1"}]
    )
    event = {
        "productOrder": _order(
            ORDER_ID,
            classification="transactional",
            places=places,
            items=[{"id": "oi-1"}],
        )
    }
    order_client.fail_with = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    for attempt in range(1, 6):
        response = _consume(
            CREATE_EVENT,
            order_id=ORDER_ID,
            event=event,
            event_id="evt-hierarchy-2",
            attempt=attempt,
        )
        assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    # Nothing stored, no dedupe claim (the redelivery is not suppressed).
    assert "project_customer_project" not in dsql.tables
    dedupe_table = dedupe.tables.get("galaxy-event-dedupe")
    assert dedupe_table is None or dedupe_table.claims == set()

    # Recovery: the redelivered event processes once (transactional path).
    order_client.fail_with = None
    recovered = _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event=event,
        event_id="evt-hierarchy-2",
        message_id="m-2",
        attempt=6,
    )
    assert recovered == {"batchItemFailures": []}
    assert len(dsql.tables["project_customer_project"]) == 1
    sites = dsql.tables["project_site"]
    assert len(sites) == 1 and sites[0].get("release_state") == "released"
    assert len(dsql.tables.get("project_rollout_group", [])) == 1
    assert len(dsql.tables.get("project_release", [])) == 1
    assert len(dsql.tables.get("project_release_site", [])) == 1


# --------------------------------------------------------------------------
# Umbrella milestone — derived from the child orders' items
# --------------------------------------------------------------------------


def _umbrella_milestone_row(dsql: Any) -> dict[str, Any]:
    order_row = next(
        row for row in dsql.tables["project_order"] if row["order_id"] == ORDER_ID
    )
    milestones = [
        row
        for row in dsql.tables["project_milestone"]
        if str(row["order_project_id"]) == str(order_row["id"])
    ]
    assert len(milestones) == 1
    return milestones[0]


def test_umbrella_milestone_tracks_child_orders_items(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """The spec scenario "An umbrella order's milestone tracks its child
    orders' items": with no child yet the umbrella milestone is neither in
    jeopardy nor achieved; a child item flagged in jeopardy marks the umbrella
    milestone in jeopardy naming the child item; when every child item
    completes the umbrella milestone is achieved — the umbrella's own item
    never counts."""
    places = [_place("site-a")]
    # The umbrella carries its own planning item — it must never be counted.
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-umbrella"}]
    )
    _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={
            "productOrder": _order(
                ORDER_ID,
                classification="umbrella",
                places=places,
                items=[{"id": "oi-umbrella"}],
            )
        },
    )
    project_id = str(_project(dsql)["id"])
    site = dsql.tables["project_site"][0]
    site["release_state"] = "released"

    milestone = _umbrella_milestone_row(dsql)
    assert milestone["state"] == "pending"
    assert milestone["jeopardy"] is False
    assert milestone.get("jeopardy_reason") is None
    assert milestone.get("achieved_at") is None

    # Child order joins the umbrella and the released site.
    child_order = _order(
        CHILD_ORDER_ID,
        classification="child",
        places=places,
        items=[{"id": "oi-1"}],
        parent=ORDER_ID,
        project=project_id,
        requested_completion_date=None,
    )
    order_client.orders[CHILD_ORDER_ID] = child_order
    child_response = _consume(
        CREATE_EVENT, order_id=CHILD_ORDER_ID, event={"productOrder": child_order}
    )
    assert child_response == {"batchItemFailures": []}
    assert _umbrella_milestone_row(dsql)["state"] == "pending"
    assert _umbrella_milestone_row(dsql)["jeopardy"] is False

    # Jeopardy on the child item propagates to the umbrella milestone, naming
    # the child item id (never the raw signal reason).
    jeopardy_response = _consume(
        JEOPARDY_EVENT,
        order_id=None,
        event={
            "orderId": CHILD_ORDER_ID,
            "orderItemId": "oi-1",
            "jeopardy": True,
            "reason": "plan item pi-4 timer fired",
            "at": "2026-12-08T00:00:00+00:00",
        },
    )
    assert jeopardy_response == {"batchItemFailures": []}
    milestone = _umbrella_milestone_row(dsql)
    assert milestone["jeopardy"] is True
    assert milestone["jeopardy_reason"] == "order item oi-1 in jeopardy"
    assert "pi-4" not in (milestone["jeopardy_reason"] or "")

    # Recovery clears the umbrella milestone jeopardy.
    clear_response = _consume(
        JEOPARDY_EVENT,
        order_id=None,
        event={
            "orderId": CHILD_ORDER_ID,
            "orderItemId": "oi-1",
            "jeopardy": False,
            "reason": None,
            "at": None,
        },
    )
    assert clear_response == {"batchItemFailures": []}
    milestone = _umbrella_milestone_row(dsql)
    assert milestone["jeopardy"] is False
    assert milestone["jeopardy_reason"] is None

    # The child completes: every child item is completed → umbrella achieved.
    completed_child = dict(child_order)
    completed_child["state"] = "completed"
    order_client.orders[CHILD_ORDER_ID] = completed_child
    publisher.published.clear()
    state_response = _consume(
        STATE_CHANGE_EVENT,
        order_id=CHILD_ORDER_ID,
        event={"productOrder": {"id": CHILD_ORDER_ID, "state": "completed"}},
    )
    assert state_response == {"batchItemFailures": []}
    milestone = _umbrella_milestone_row(dsql)
    assert milestone["state"] == "achieved"
    assert milestone["achieved_at"] is not None
    achieved_events = [
        envelope
        for envelope in publisher.published
        if envelope["type"] == MILESTONE_STATE_CHANGE_TYPE
        and envelope["data"]["event"]["milestone"]["id"] == str(milestone["id"])
        and envelope["data"]["event"]["milestone"]["state"] == "achieved"
    ]
    assert len(achieved_events) == 1


# --------------------------------------------------------------------------
# Bounded umbrella resolution — no project scan and no item N+1 (F-07)
# --------------------------------------------------------------------------


def _seed_project_with_unrelated_orders(dsql: Any, *, count: int = 30) -> str:
    """An order-feed project of ``c-1`` that has accumulated ``count`` unrelated
    order rows (a long-lived project), before the umbrella is linked."""

    def work(conn: Any) -> str:
        project, _ = repository.find_or_create_orderfeed_project(
            conn, customer_external_id="c-1", name="Acme project"
        )
        project_id = str(project["id"])
        for index in range(count):
            row, _ = repository.find_or_create_order(
                conn,
                project_id=project_id,
                order_id=str(uuid.uuid4()),
                order_state="inProgress",
                requested_completion_date=None,
            )
            repository.find_or_create_order_item(
                conn,
                order_project_id=str(row["id"]),
                order_item_id=f"unrelated-{index}",
                state="inProgress",
            )
        return project_id

    return db.transaction(work, provider=deps.get_provider())


def _seed_umbrella_and_child_after_unrelated_orders(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any, *, count: int = 30
) -> tuple[str, str, str]:
    """A project with many unrelated order rows, then an umbrella and a child
    linked after them — the umbrella's ``project_order`` row is **not** the
    first in the project, so a mirror-key scan visits every unrelated row."""
    project_id = _seed_project_with_unrelated_orders(dsql, count=count)
    places = [_place("site-a")]
    order_client.orders[ORDER_ID] = _order(
        ORDER_ID, places=places, items=[{"id": "oi-umbrella"}]
    )
    _consume(
        CREATE_EVENT,
        order_id=ORDER_ID,
        event={
            "productOrder": _order(
                ORDER_ID,
                classification="umbrella",
                places=places,
                items=[{"id": "oi-umbrella"}],
            )
        },
    )
    child_order = _order(
        CHILD_ORDER_ID,
        classification="child",
        places=places,
        items=[{"id": "oi-1"}],
        parent=ORDER_ID,
        project=project_id,
        requested_completion_date=None,
    )
    order_client.orders[CHILD_ORDER_ID] = child_order
    _consume(
        CREATE_EVENT,
        order_id=CHILD_ORDER_ID,
        event={"productOrder": child_order},
    )
    return project_id, ORDER_ID, CHILD_ORDER_ID


def _project_order_row(dsql: Any, order_id: str) -> dict[str, Any]:
    return next(
        row for row in dsql.tables["project_order"] if row["order_id"] == order_id
    )


def test_refresh_rollup_resolves_the_umbrella_from_parent_reference_without_scan(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """A child state change resolves its umbrella from the order read-back's
    ``parentOrderReference.id`` via one indexed read — never by scanning every
    ``project_order`` row of the project nor by reading items per candidate."""
    _project_id, umbrella_order_id, child_order_id = (
        _seed_umbrella_and_child_after_unrelated_orders(
            dsql, order_client, publisher, dedupe
        )
    )
    completed = dict(order_client.orders[child_order_id])
    completed["state"] = "completed"
    order_client.orders[child_order_id] = completed
    umbrella_row = _project_order_row(dsql, umbrella_order_id)
    umbrella_row_id = str(umbrella_row["id"])

    before = len(dsql.executed)
    projection.refresh_rollup(child_order_id)
    queries = dsql.executed[before:]

    assert not [
        sql
        for sql, _ in queries
        if "FROM project_order WHERE customer_project_id" in sql
    ], "the project_order scan must be gone"
    item_reads = [
        sql
        for sql, _ in queries
        if "FROM project_order_item WHERE order_project_id" in sql
    ]
    assert len(item_reads) <= 8, (
        f"umbrella items must not be read per candidate: {len(item_reads)}"
    )
    milestones = [
        row
        for row in dsql.tables["project_milestone"]
        if str(row["order_project_id"]) == umbrella_row_id
    ]
    assert len(milestones) == 1
    assert milestones[0]["state"] == "achieved"
    mirror_items = [
        row
        for row in dsql.tables["project_order_item"]
        if str(row["order_project_id"]) == umbrella_row_id
    ]
    assert any(
        row["order_item_id"] == f"{child_order_id}::oi-1"
        and row["state"] == "completed"
        for row in mirror_items
    )


def test_apply_jeopardy_resolves_the_umbrella_from_parent_reference_without_scan(
    dsql: Any, order_client: Any, publisher: Any, dedupe: Any
) -> None:
    """A jeopardy signal propagates to the umbrella milestone by resolving the
    umbrella from the order read-back's ``parentOrderReference.id`` — no
    project scan and no item reads per candidate order."""
    _project_id, umbrella_order_id, child_order_id = (
        _seed_umbrella_and_child_after_unrelated_orders(
            dsql, order_client, publisher, dedupe
        )
    )
    umbrella_row_id = str(_project_order_row(dsql, umbrella_order_id)["id"])

    before = len(dsql.executed)
    rows = projection.apply_jeopardy(
        domain.JeopardySignal(
            order_id=child_order_id,
            order_item_id="oi-1",
            jeopardy=True,
            reason="plan item pi-4 timer fired",
            at="2026-12-08T00:00:00+00:00",
        )
    )
    queries = dsql.executed[before:]

    assert not [
        sql
        for sql, _ in queries
        if "FROM project_order WHERE customer_project_id" in sql
    ], "the project_order scan must be gone"
    item_reads = [
        sql
        for sql, _ in queries
        if "FROM project_order_item WHERE order_project_id" in sql
    ]
    assert len(item_reads) <= 8, (
        f"umbrella items must not be read per candidate: {len(item_reads)}"
    )
    assert any(
        envelope["type"] == MILESTONE_STATE_CHANGE_TYPE
        for envelope in (row.envelope for row in rows)
    )
    milestone = next(
        row
        for row in dsql.tables["project_milestone"]
        if str(row["order_project_id"]) == umbrella_row_id
    )
    assert milestone["jeopardy"] is True
    assert milestone["jeopardy_reason"] == "order item oi-1 in jeopardy"


def test_umbrella_milestone_forecast_follows_its_child_orders(
    dsql: Any, order_client: Any
) -> None:
    """The umbrella milestone's forecast is the latest forecast of its child
    orders' items (the child's own acceptance date and lead time), never the
    umbrella order's own acceptance date plus lead time."""
    places = [_place("site-a")]
    umbrella = _order(ORDER_ID, classification="umbrella", places=places)
    umbrella["creationDate"] = "2027-01-15T00:00:00Z"
    order_client.orders[ORDER_ID] = umbrella
    projection.ensure_project(ORDER_ID)
    project_id = str(_project(dsql)["id"])

    child = _order(
        CHILD_ORDER_ID,
        classification="child",
        places=places,
        items=[{"id": "oi-1"}],
        parent=ORDER_ID,
        project=project_id,
    )
    child["creationDate"] = "2027-02-15T00:00:00Z"
    order_client.orders[CHILD_ORDER_ID] = child
    projection.ensure_project(CHILD_ORDER_ID)

    def forecasts(conn: Any) -> tuple[Any, Any]:
        found = []
        for order_id in (ORDER_ID, CHILD_ORDER_ID):
            row = repository.get_order_by_order_id(conn, order_id)
            assert row is not None
            milestone = repository.get_milestone_by_order(conn, str(row["id"]))
            assert milestone is not None
            found.append(milestone["computed_forecast_date"])
        return found[0], found[1]

    umbrella_forecast, child_forecast = db.transaction(
        forecasts, provider=deps.get_provider()
    )
    assert child_forecast.isoformat() == "2027-03-01T00:00:00+00:00"
    assert umbrella_forecast == child_forecast

    # The child item's recorded actual date reaches the umbrella too.
    projection.record_actual_date(
        CHILD_ORDER_ID, "oi-1", datetime(2027, 3, 10, tzinfo=UTC)
    )
    umbrella_forecast, _ = db.transaction(forecasts, provider=deps.get_provider())
    assert umbrella_forecast.isoformat() == "2027-03-10T00:00:00+00:00"
