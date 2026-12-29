"""Local integration suite: the project-hierarchy flow of
add-project-hierarchy-model (task 8.3).

Runs the **real** ``project_management.router`` / ``product_ordering.router``
handler pipelines in-process over the contract WSGI harnesses
(``tests/contract/project_management_wsgi.py`` and
``tests/contract/product_ordering_wsgi.py``) with the services' in-memory DSQL
fakes, moto for the DynamoDB idempotency data plane and the harness fakes for
policy, publisher, dedupe, S3/SSM and the client seams — the
``tests/integration/test_project_documents_local.py`` pattern (there is no
local DSQL container in this repository, and deployment is disabled for this
change so no dev environment exists; the cloud-marked legs of the other
``*_dev.py`` suites are skipped without ``GALAXY_RUN_CLOUD_TESTS=1``).

Covers the task 8.3 matrix:

- the end-to-end hierarchy flow: accepted umbrella order -> project with sites
  ``unreleased`` -> rollout group (rename, own PM, member sites) -> release ->
  sites ``released`` (``inFlightChange``, not ``changeOrder``);
- release atomicity: a batch holding an already ``released`` site refuses the
  whole release (409 ``SiteAlreadyReleased``, release stays ``pending``, no
  site changes, no event);
- idempotency on both the sync REST and the async command entries for the new
  commands, and the cross-command key rule (a key is never shared);
- the cross-tenant parent reference (TM-01) on both the sync REST and the
  async SQS entry;
- ``releaseView`` denied for user tokens (Cedar ``sourceComponent`` binding,
  code-review carry-forward 6) and allowed for the product-ordering M2M client;
- pre-lifecycle sites report ``released`` and the re-runnable backfill writes
  no event and no audit entry (code-review carry-forward 5);
- the child-order intake, roll-up and umbrella-revision paths across the
  product-ordering routes (project-management simulated through the harness
  client fake).

Run (from the repository root)::

    uv run pytest tests/integration/test_project_hierarchy_dev.py -q
"""

from __future__ import annotations

import contextlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import product_ordering_wsgi as po
import project_management_wsgi as pm
from project_management import consumer as pm_consumer
from project_management import deps as pm_deps

PM_BASE = "/tmf-api/projectManagement/v5"
PO_BASE = "/tmf-api/productOrderingManagement/v5"
PO_COLLECTION = f"{PO_BASE}/productOrder"

CREATE_EVENT = "galaxy.product-ordering.ProductOrderCreateEvent"
STATE_CHANGE_EVENT = "galaxy.product-ordering.ProductOrderStateChangeEvent"

PO_M2M = Caller(kind="client", subject="client-product-ordering-m2m", roles=())
IDEMPOTENCY_TABLES = (pm.IDEMPOTENCY_TABLE, po.IDEMPOTENCY_TABLE)


def _clear_idempotency_tables() -> None:
    """Empty both moto-backed idempotency tables between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    for name in IDEMPOTENCY_TABLES:
        desc = client.describe_table(TableName=name)["Table"]
        key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
        start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {"TableName": name}
            if start_key:
                kwargs["ExclusiveStartKey"] = start_key
            resp = client.scan(**kwargs)
            for item in resp.get("Items", []):
                client.delete_item(TableName=name, Key={a: item[a] for a in key_attrs})
            start_key = resp.get("LastEvaluatedKey")
            if not start_key:
                break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Any:
    """Create both harnesses' moto-backed DynamoDB idempotency tables."""
    import boto3

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for name in IDEMPOTENCY_TABLES:
            client.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


@pytest.fixture(autouse=True)
def _fresh_harness() -> None:
    """Fresh seeded DSQL, fakes and an empty idempotency store per test."""
    pm.reset_harness()
    po.reset_harness()
    _clear_idempotency_tables()


@contextlib.contextmanager
def _pm_env() -> Any:
    with pm.caller_injection(), pm.idempotency_table_env():
        yield


@contextlib.contextmanager
def _po_env() -> Any:
    with po.caller_injection(), po.idempotency_table_env():
        yield


def _pm_call(
    method: str,
    path: str,
    *,
    key: str | None = None,
    body: Any = None,
    content_type: str = "application/json",
) -> Any:
    headers = {"Idempotency-Key": key} if key is not None else {}
    with _pm_env():
        return pm.call(
            method, path, headers=headers, json_body=body, content_type=content_type
        )


def _po_call(
    method: str,
    path: str,
    *,
    key: str | None = None,
    body: Any = None,
) -> Any:
    headers = {"Idempotency-Key": key} if key is not None else {}
    with _po_env():
        return po.call(method, path, headers=headers, json_body=body)


def _place(code: str) -> dict[str, Any]:
    return {"@type": "GeographicSite", "code": code, "name": f"Site {code.upper()}"}


def _order_resource(
    order_id: str,
    *,
    customer: str,
    places: list[dict[str, Any]],
    classification: str | None = None,
) -> dict[str, Any]:
    order: dict[str, Any] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {"@type": "PartyRef", "id": customer},
            }
        ],
        "place": places,
        "productOrderItem": [{"id": "1", "action": "add"}],
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
    }
    if classification is not None:
        order["orderClassification"] = classification
    return order


def _pm_consume(
    event_type: str,
    *,
    order_id: str,
    event: dict[str, Any],
    event_id: str | None = None,
) -> dict[str, Any]:
    """Deliver one CloudEvents envelope to the project-management consumer."""
    eid = event_id or str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": eid,
        "source": "urn:galaxy:product-ordering",
        "type": event_type,
        "subject": order_id,
        "datacontenttype": "application/json",
        "correlationid": "corr-int-1",
        "orderid": order_id,
        "data": {
            "eventId": eid,
            "eventTime": "2026-12-08T00:00:00+00:00",
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": "corr-int-1",
            "event": event,
        },
    }
    record = {
        "messageId": f"m-{eid}",
        "body": json.dumps({"detail": envelope}),
        "attributes": {"approximateReceiveCount": "1"},
    }
    with _pm_env():
        return pm_consumer.handler({"Records": [record]}, None)


def _envelopes_of_type(event_type: str) -> list[dict[str, Any]]:
    suffix = event_type.rsplit(".", 1)[-1]
    return [
        envelope
        for envelope in pm.published_envelopes()
        if envelope.get("type", "").rsplit(".", 1)[-1] == suffix
    ]


def _project_with_unreleased_sites(
    codes: tuple[str, ...] = ("site-u1", "site-u2"),
) -> tuple[str, str, list[dict[str, Any]]]:
    """Drive the order-feed consumer with an accepted umbrella order: the
    project is created with its sites ``unreleased`` and no release."""
    customer = f"cust-int-{uuid.uuid4().hex[:8]}"
    order_id = str(uuid.uuid4())
    places = [_place(code) for code in codes]
    readback = _order_resource(order_id, customer=customer, places=places)
    event_order = _order_resource(
        order_id, customer=customer, places=places, classification="umbrella"
    )
    pm.order_client().orders[order_id] = readback
    response = _pm_consume(
        CREATE_EVENT, order_id=order_id, event={"productOrder": event_order}
    )
    assert response == {"batchItemFailures": []}
    projects = [
        row
        for row in pm.dsql().tables["project_customer_project"]
        if row["customer_external_id"] == customer
    ]
    assert len(projects) == 1
    project_id = str(projects[0]["id"])
    sites = [
        row
        for row in pm.dsql().tables["project_site"]
        if str(row["customer_project_id"]) == project_id
    ]
    assert {str(site["site_code"]) for site in sites} == set(codes)
    assert all(site.get("release_state") == "unreleased" for site in sites)
    assert _envelopes_of_type("CustomerProjectCreateEvent"), "project created event"
    return customer, project_id, sites


def _seed_group_manager(customer: str) -> None:
    """Seed the directory rows the own-PM rule validates (active user holding
    the customerProjectManager role, assigned to the project's customer)."""
    pm.dsql().seed(
        "identity_role", [{"id": "role-pm-int", "name": "customerProjectManager"}]
    )
    pm.dsql().seed(
        "identity_user_role",
        [{"user_id": pm.PM_CALLER.subject, "role_id": "role-pm-int"}],
    )
    pm.dsql().seed(
        "identity_user", [{"user_id": pm.PM_CALLER.subject, "status": "active"}]
    )
    pm.dsql().seed(
        "identity_customer_assignment",
        [{"user_id": pm.PM_CALLER.subject, "customer_key": customer}],
    )


def _create_group(project_id: str, name: str, *, key: str) -> dict[str, Any]:
    created = _pm_call(
        "POST",
        f"{PM_BASE}/rolloutGroup",
        key=key,
        body={"customerProjectId": project_id, "name": name},
    )
    assert created.status == 201, created.body
    return created.body


def test_project_hierarchy__end_to_end__umbrella_to_release_sites_released() -> None:
    """Task 8.3 end-to-end hierarchy flow: an accepted umbrella order registers
    its sites ``unreleased``; a rollout group is created, renamed and given
    its own PM; its sites join a release which is released — the sites move
    ``unreleased -> released`` and expose the ``inFlightChange`` path (not
    ``changeOrder``), with the one-event-per-change producer contract."""
    customer, project_id, sites = _project_with_unreleased_sites()
    site_by_code = {str(site["site_code"]): site for site in sites}
    _seed_group_manager(customer)
    pm.set_caller(pm.ADMIN_CALLER)

    # No release exists yet for the new umbrella project.
    assert [
        row
        for row in pm.dsql().tables.get("project_release", [])
        if str(row["customer_project_id"]) == project_id
    ] == []

    group = _create_group(project_id, "Wave 1", key="int-key-group-1")
    group_id = group["id"]
    assert group["@type"] == "RolloutGroup"
    assert group["ownProjectManagerUserId"] is None
    assert group["memberSites"] == []
    assert len(_envelopes_of_type("RolloutGroupCreateEvent")) == 1

    renamed = _pm_call(
        "PATCH",
        f"{PM_BASE}/rolloutGroup/{group_id}",
        key="int-key-group-rename",
        body={"name": "Wave 1 renamed"},
        content_type="application/merge-patch+json",
    )
    assert renamed.status == 200, renamed.body
    assert renamed.body["name"] == "Wave 1 renamed"
    assert len(_envelopes_of_type("RolloutGroupStateChangeEvent")) == 1

    assigned_pm = _pm_call(
        "POST",
        f"{PM_BASE}/rolloutGroup/{group_id}/assignManager",
        key="int-key-pm-1",
        body={"userId": pm.PM_CALLER.subject},
    )
    assert assigned_pm.status == 200, assigned_pm.body
    assert assigned_pm.body["ownProjectManagerUserId"] == pm.PM_CALLER.subject

    for code, site in site_by_code.items():
        assigned = _pm_call(
            "POST",
            f"{PM_BASE}/rolloutGroup/{group_id}/assignSite",
            key=f"int-key-assign-{code}",
            body={"siteId": str(site["id"])},
        )
        assert assigned.status == 200, assigned.body
        assert str(site["id"]) in {m["id"] for m in assigned.body["memberSites"]}

    member_sites = _pm_call("GET", f"{PM_BASE}/rolloutGroup/{group_id}").body
    assert {m["siteCode"] for m in member_sites["memberSites"]} == {
        "site-u1",
        "site-u2",
    }
    assert all(m["releaseState"] == "unreleased" for m in member_sites["memberSites"])

    release = _pm_call(
        "POST",
        f"{PM_BASE}/release",
        key="int-key-rel-1",
        body={
            "rolloutGroupId": group_id,
            "siteIds": [str(site["id"]) for site in sites],
        },
    )
    assert release.status == 201, release.body
    assert release.body["state"] == "pending"
    release_id = release.body["id"]
    assert len(_envelopes_of_type("ReleaseCreateEvent")) == 1

    released = _pm_call(
        "POST",
        f"{PM_BASE}/release/{release_id}/release",
        key="int-key-release-cmd-1",
    )
    assert released.status == 200, released.body
    assert released.body["state"] == "released"
    assert {s["releaseState"] for s in released.body["sites"]} == {"released"}
    assert len(_envelopes_of_type("ReleaseStateChangeEvent")) == 1
    assert len(_envelopes_of_type("ProjectSiteStateChangeEvent")) == len(sites)

    listed = _pm_call("GET", f"{PM_BASE}/projectSite?rolloutGroupId={group_id}")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == str(len(sites))
    for site in listed.body:
        assert site["releaseState"] == "released"
        assert site["changePath"] == "inFlightChange", (
            "a freshly released site with no active service is inFlightChange"
        )
        assert site["releaseId"] == release_id


def test_project_hierarchy__release__already_released_site_refuses_whole_batch() -> (
    None
):
    """Scenario: A release holding an already-released site is refused
    atomically — 409 SiteAlreadyReleased naming the site, the release stays
    ``pending``, no site changes and no event is published."""
    _customer, project_id, sites = _project_with_unreleased_sites(
        ("site-r1", "site-r2")
    )
    by_code = {str(site["site_code"]): site for site in sites}
    pm.set_caller(pm.ADMIN_CALLER)
    group = _create_group(project_id, "Atomicity group", key="int-key-atomic-g")
    group_id = group["id"]
    for code, site in by_code.items():
        assigned = _pm_call(
            "POST",
            f"{PM_BASE}/rolloutGroup/{group_id}/assignSite",
            key=f"int-key-atomic-a-{code}",
            body={"siteId": str(site["id"])},
        )
        assert assigned.status == 200, assigned.body

    release = _pm_call(
        "POST",
        f"{PM_BASE}/release",
        key="int-key-atomic-rel",
        body={
            "rolloutGroupId": group_id,
            "siteIds": [str(by_code["site-r1"]["id"]), str(by_code["site-r2"]["id"])],
        },
    )
    assert release.status == 201, release.body
    release_id = release.body["id"]

    # One member site is already released before the release command runs —
    # the whole batch must be refused atomically.
    for row in pm.dsql().tables["project_site"]:
        if str(row["id"]) == str(by_code["site-r2"]["id"]):
            row["release_state"] = "released"
    pm.published_envelopes().clear()

    refused = _pm_call(
        "POST",
        f"{PM_BASE}/release/{release_id}/release",
        key="int-key-atomic-cmd",
    )
    assert refused.status == 409, refused.body
    assert refused.body["reason"] == "SiteAlreadyReleased"
    assert "site-r2" in refused.body["message"]
    assert "released" in refused.body["message"]

    after = _pm_call("GET", f"{PM_BASE}/release/{release_id}").body
    assert after["state"] == "pending"
    assert after["releasedDate"] is None
    site_r1 = next(
        row
        for row in pm.dsql().tables["project_site"]
        if str(row["id"]) == str(by_code["site-r1"]["id"])
    )
    assert site_r1.get("release_state") == "unreleased", "no partial release"
    assert _envelopes_of_type("ReleaseStateChangeEvent") == []
    assert _envelopes_of_type("ProjectSiteStateChangeEvent") == []


def test_project_hierarchy__idempotency__dual_command_entry_and_key_not_shared() -> (
    None
):
    """Scenarios: duplicate group creation / duplicate release command are
    idempotent over either entry (sync REST + async command envelope) and an
    idempotency key is never shared across different commands."""
    from project_management import command_consumer

    _customer, project_id, sites = _project_with_unreleased_sites(("site-d1",))
    site_id = str(sites[0]["id"])
    pm.set_caller(pm.PM_CALLER)
    key = "int-key-dual-1"

    created = _pm_call(
        "POST",
        f"{PM_BASE}/rolloutGroup",
        key=key,
        body={"customerProjectId": project_id, "name": "Dual entry group"},
    )
    assert created.status == 201, created.body
    group = created.body
    assert len(_envelopes_of_type("RolloutGroupCreateEvent")) == 1

    # The same command/key through the async envelope is a duplicate: the
    # consumer acks (permanent outcome) and no second group or event exists.
    envelope = {
        "command": "createRolloutGroup",
        "payload": {"customerProjectId": project_id, "name": "Dual entry group"},
        "idempotencyKey": key,
        "correlationId": "corr-int-dual",
        "principal": {"sub": pm.PM_CALLER.subject, "roles": ["customerProjectManager"]},
    }
    record = {
        "messageId": "m-dual-1",
        "body": json.dumps(envelope),
        "attributes": {"approximateReceiveCount": "1"},
    }
    with _pm_env():
        ack = command_consumer.handler({"Records": [record]}, None)
    assert ack == {"batchItemFailures": []}
    assert (
        len(
            [
                row
                for row in pm.dsql().tables["project_rollout_group"]
                if str(row["customer_project_id"]) == project_id
            ]
        )
        == 1
    )
    assert len(_envelopes_of_type("RolloutGroupCreateEvent")) == 1

    assigned = _pm_call(
        "POST",
        f"{PM_BASE}/rolloutGroup/{group['id']}/assignSite",
        key="int-key-dual-assign",
        body={"siteId": site_id},
    )
    assert assigned.status == 200, assigned.body

    # Same key applied to a different command (POST /release) does not return
    # the group result and does not skip the release: the release executes.
    release = _pm_call(
        "POST",
        f"{PM_BASE}/release",
        key=key,
        body={"rolloutGroupId": group["id"], "siteIds": [site_id]},
    )
    assert release.status == 201, release.body
    assert release.body["id"] != group["id"]
    assert "name" not in release.body
    assert release.body["state"] == "pending"
    assert release.body["rolloutGroupId"] == group["id"]
    assert len(_envelopes_of_type("ReleaseCreateEvent")) == 1

    # Same key against the same release command is a duplicate: one transition.
    first_release = _pm_call(
        "POST",
        f"{PM_BASE}/release/{release.body['id']}/release",
        key="int-key-dual-release",
    )
    assert first_release.status == 200, first_release.body
    assert first_release.body["state"] == "released"
    replay = _pm_call(
        "POST",
        f"{PM_BASE}/release/{release.body['id']}/release",
        key="int-key-dual-release",
    )
    assert replay.status == 200, replay.body
    assert replay.body["id"] == first_release.body["id"]
    assert replay.body["state"] == "released"
    assert len(_envelopes_of_type("ReleaseStateChangeEvent")) == 1


def test_project_hierarchy__release_view__user_token_denied_m2m_allowed() -> None:
    """Threat-model I3 / code-review carry-forward 6: ``releaseView`` is the
    internal M2M read — a user token is denied 403 with no site data (the
    Cedar decision carries ``readProjectReleaseView`` with the
    ``product-ordering`` source component), and the product-ordering M2M
    client reads the release view; a policy outage fails closed 503."""

    class _ReleaseViewPolicy:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.raises: Exception | None = None

        def is_authorized(
            self,
            *,
            policy_store_id: str,
            principal: dict[str, Any],
            action: dict[str, Any],
            resource: dict[str, Any],
            context: dict[str, Any],
            entities: list[dict[str, Any]] | None = None,
        ) -> IsAuthorizedResult:
            self.calls.append(
                {
                    "principal": principal,
                    "action": action,
                    "resource": resource,
                    "context": context,
                }
            )
            if self.raises is not None:
                raise self.raises
            if action.get("actionId") == "readProjectReleaseView":
                source = (context.get("sourceComponent") or {}).get("string")
                if (
                    principal.get("entityType") == "Client"
                    and source == "product-ordering"
                    and principal.get("entityId") == PO_M2M.subject
                ):
                    return IsAuthorizedResult(decision="ALLOW")
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            return IsAuthorizedResult(decision="ALLOW")

    policy = _ReleaseViewPolicy()
    pm_deps.set_vp_client(policy)
    pm.set_caller(pm.PM_CALLER)

    denied = _pm_call("GET", f"{PM_BASE}/customerProject/{pm.PROJ_A_ID}/releaseView")
    assert denied.status == 403, denied.body
    assert denied.body["reason"] == "Forbidden"
    assert "site-a" not in json.dumps(denied.body)
    assert len(policy.calls) == 1
    assert policy.calls[0]["action"]["actionId"] == "readProjectReleaseView"
    assert policy.calls[0]["context"]["sourceComponent"]["string"] == (
        "product-ordering"
    )

    pm.set_caller(PO_M2M)
    allowed = _pm_call("GET", f"{PM_BASE}/customerProject/{pm.PROJ_A_ID}/releaseView")
    assert allowed.status == 200, allowed.body
    assert allowed.body["customerProjectId"] == str(pm.PROJ_A_ID)
    assert allowed.body["customerExternalId"] == pm.CUSTOMER_A
    assert {site["siteCode"] for site in allowed.body["sites"]} >= {"site-a"}
    for site in allowed.body["sites"]:
        # The seeded pre-lifecycle sites report released (migration 0154).
        assert site["releaseState"] == "released"
        assert site["changePath"] in {"inFlightChange", "changeOrder"}

    policy.raises = RuntimeError("verified permissions down")
    pm.set_caller(PO_M2M)
    failed = _pm_call("GET", f"{PM_BASE}/customerProject/{pm.PROJ_A_ID}/releaseView")
    assert failed.status == 503, failed.body
    assert failed.body["reason"] == "PolicyServiceUnavailable"

    # F-01 order-scoped sibling: resolves the project linked to the order via
    # project_order.order_id; the same authorization (before any existence
    # lookup) applies.
    policy.raises = None
    linked_order_id = "a1000000-0000-4000-8000-000000000111"
    pm.dsql().seed(
        "project_order",
        [
            {
                "id": uuid.UUID("a1000000-0000-4000-8000-000000000121"),
                "customer_project_id": pm.PROJ_A_ID,
                "order_id": linked_order_id,
                "order_state": "acknowledged",
                "requested_completion_date": pm.DUE_TS,
                "created_at": pm.SEED_TS,
                "updated_at": pm.SEED_TS,
            }
        ],
    )
    unknown_order_id = "99999999-0000-4000-8000-000000000999"

    pm.set_caller(pm.PM_CALLER)
    denied_order = _pm_call("GET", f"{PM_BASE}/order/{linked_order_id}/releaseView")
    assert denied_order.status == 403, denied_order.body
    assert denied_order.body["reason"] == "Forbidden"
    assert "site-a" not in json.dumps(denied_order.body)
    denied_unknown = _pm_call("GET", f"{PM_BASE}/order/{unknown_order_id}/releaseView")
    assert denied_unknown.status == 403, denied_unknown.body

    pm.set_caller(PO_M2M)
    order_view = _pm_call("GET", f"{PM_BASE}/order/{linked_order_id}/releaseView")
    assert order_view.status == 200, order_view.body
    assert order_view.body["customerProjectId"] == str(pm.PROJ_A_ID)
    assert order_view.body["customerExternalId"] == pm.CUSTOMER_A
    assert {site["siteCode"] for site in order_view.body["sites"]} >= {"site-a"}

    unknown = _pm_call("GET", f"{PM_BASE}/order/{unknown_order_id}/releaseView")
    assert unknown.status == 404, unknown.body
    assert unknown_order_id in unknown.body["message"]
    assert "site-a" not in json.dumps(unknown.body)

    malformed = _pm_call("GET", f"{PM_BASE}/order/not-a-uuid/releaseView")
    assert malformed.status == 404, malformed.body

    policy.raises = RuntimeError("verified permissions down")
    failed_order = _pm_call("GET", f"{PM_BASE}/order/{linked_order_id}/releaseView")
    assert failed_order.status == 503, failed_order.body
    assert failed_order.body["reason"] == "PolicyServiceUnavailable"


def test_project_hierarchy__backfill__pre_existing_sites_report_released_no_events() -> (
    None
):
    """Scenario: a site registered before the release lifecycle reports
    ``released``; code-review carry-forward 5 — the re-runnable backfill
    writes only ``project_site`` (no outbox row, no audit entry)."""
    # The seeded pre-lifecycle site (release_state NULL in the table) reports
    # released through the read handler, and the read publishes nothing.
    pm.set_caller(pm.ADMIN_CALLER)
    before_events = len(pm.published_envelopes())
    before_audit = len(pm.dsql().tables.get("project_audit_record", []))
    site = _pm_call("GET", f"{PM_BASE}/projectSite/{pm.SITE_A1_ID}")
    assert site.status == 200, site.body
    assert site.body["releaseState"] == "released"
    assert site.body["changePath"] == "inFlightChange"
    assert len(pm.published_envelopes()) == before_events
    assert len(pm.dsql().tables.get("project_audit_record", [])) == before_audit

    # Run the delivered backfill migration statement twice against a fake DSQL
    # seeded with NULL (pre-lifecycle) sites: it sets them released, writes no
    # event/audit row, and the second run is a no-op.
    FakeDSQL = pm._fakedb.FakeDSQL  # the harness-loaded in-memory DSQL fake
    migrations = ROOT / "services" / "project-management" / "migrations"
    raw = (migrations / "0154_backfill_project_site_release_state.sql").read_text(
        encoding="utf-8"
    )
    sql = "\n".join(
        line for line in raw.splitlines() if not line.strip().startswith("--")
    )
    conn = FakeDSQL()
    conn.seed(
        "project_site",
        [
            {"id": "s-pre-1", "site_code": "PRE1", "release_state": None},
            {"id": "s-pre-2", "site_code": "PRE2", "release_state": None},
        ],
    )
    with conn.transaction():
        first = conn.execute(sql)
    assert first.rowcount == 2
    assert {row["release_state"] for row in conn.tables["project_site"]} == {"released"}
    assert conn.tables.get("project_outbox", []) == []
    assert conn.tables.get("project_audit_record", []) == []
    with conn.transaction():
        second = conn.execute(sql)
    assert second.rowcount == 0


# --------------------------------------------------------------------------
# Product-ordering side: child intake, roll-up and the umbrella-revision path
# (project-management simulated through the harness release-view client fake).
# --------------------------------------------------------------------------

CHILD_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
CHILD_PROJECT_B = "b1c2d3e4-0000-4000-8000-000000000002"
AGREEMENT_ID = "agr-child-int-1"
CUSTOMER_A = "cust-int-a"
CUSTOMER_B = "cust-int-b"


def _agreement_payload(*, customer: str = CUSTOMER_A) -> dict[str, Any]:
    return {
        "id": AGREEMENT_ID,
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": customer}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": po.ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }


def _item(
    *, bandwidth: int = 100, action: str = "add", quantity: int = 1
) -> dict[str, Any]:
    return {
        "id": "1",
        "action": action,
        "quantity": quantity,
        "product": {
            "@type": "Product",
            "productSpecification": {
                "id": po.ACTIVE_VERSION_ID,
                "version": "1",
                "@type": "ProductSpecificationRef",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": bandwidth}
            ],
        },
    }


def _references(customer: str) -> dict[str, Any]:
    return {
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "agreementReference": {
            "id": AGREEMENT_ID,
            "href": f"/tmf-api/agreementManagement/v5/agreement/{AGREEMENT_ID}",
            "@type": "AgreementRef",
        },
    }


def _external_id(external_id: str) -> list[dict[str, Any]]:
    return [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": external_id,
        }
    ]


def _umbrella_body(
    external_id: str, *, customer: str = CUSTOMER_A, bandwidth: int = 100
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": _external_id(external_id),
        **_references(customer),
        "place": [{"code": "site-a"}],
        "productOrderItem": [_item(bandwidth=bandwidth)],
    }


def _child_body(
    parent_id: str,
    *,
    external_id: str,
    customer: str = CUSTOMER_A,
    project_id: str = CHILD_PROJECT_ID,
    bandwidth: int = 100,
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": _external_id(external_id),
        **_references(customer),
        "place": [{"code": "site-a"}],
        "parentOrderReference": {
            "id": parent_id,
            "href": f"{PO_COLLECTION}/{parent_id}",
            "@type": "ProductOrderRef",
        },
        "projectReference": {
            "id": project_id,
            "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
            "@type": "CustomerProjectRef",
        },
        "productOrderItem": [_item(bandwidth=bandwidth)],
    }


def _umbrella_revision_body(
    umbrella_id: str,
    *,
    external_id: str,
    customer: str | None = CUSTOMER_A,
    project_id: str | None = None,
    bandwidth: int = 500,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "externalId": _external_id(external_id),
        **(_references(customer) if customer is not None else {}),
        "place": [{"code": "site-a"}],
        "orderRelationship": [
            {
                "id": umbrella_id,
                "relationshipType": "supplements",
                "@type": "OrderRelationship",
            }
        ],
        "productOrderItem": [_item(bandwidth=bandwidth)],
    }
    if project_id is not None:
        body["projectReference"] = {
            "id": project_id,
            "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
            "@type": "CustomerProjectRef",
        }
    return body


def _revision_body(
    original_id: str,
    *,
    external_id: str,
    customer: str | None = CUSTOMER_A,
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": _external_id(external_id),
        **(_references(customer) if customer is not None else {}),
        "orderRelationship": [
            {
                "id": original_id,
                "relationshipType": "supplements",
                "@type": "OrderRelationship",
            }
        ],
        "productOrderItem": [_item(bandwidth=120)],
    }


def _release_view(
    *,
    project_id: str = CHILD_PROJECT_ID,
    customer: str = CUSTOMER_A,
    sites: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "customerProjectId": project_id,
        "customerExternalId": customer,
        "state": "active",
        "sites": sites
        if sites is not None
        else [
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ],
    }


def _po_report(order_id: str, signal: str, *, key: str) -> Any:
    return _po_call(
        "POST",
        f"{PO_COLLECTION}/{order_id}/fulfillmentStatusReport",
        key=key,
        body={"signal": signal},
    )


def _po_state(order_id: str) -> str:
    result = _po_call("GET", f"{PO_COLLECTION}/{order_id}")
    assert result.status == 200, result.body
    return str(result.body["state"])


def _po_state_events(order_id: str) -> list[str]:
    return [
        envelope["data"]["event"]["productOrder"]["state"]
        for envelope in po.published_envelopes()
        if envelope.get("type", "").endswith("ProductOrderStateChangeEvent")
        and envelope.get("subject") == order_id
    ]


def test_project_hierarchy__child_order__rollup_and_umbrella_revision_path() -> None:
    """Task 8.3: the child-order intake, the umbrella roll-up and the
    umbrella-revision path check — a child with the three valid references is
    accepted against a released site, its first activity and completion roll
    the umbrella up (parent + child events), and a revision changing a
    released site's scope is refused with the in-flight path."""
    po.agreement_client().agreements[AGREEMENT_ID] = _agreement_payload()
    po.project_management_client().views[CHILD_PROJECT_ID] = _release_view()

    umbrella_resp = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-1",
        body=_umbrella_body("ext-int-u1"),
    )
    assert umbrella_resp.status == 201, umbrella_resp.body
    umbrella_id = umbrella_resp.body["id"]
    # F-01/F-02: the umbrella's project is resolved from its own order-feed
    # link through the order-scoped project-management release view.
    po.project_management_client().order_views[umbrella_id] = _release_view()
    fetched = _po_call("GET", f"{PO_COLLECTION}/{umbrella_id}").body
    assert fetched["orderClassification"] == "umbrella"
    assert _po_state(umbrella_id) == "acknowledged"

    child_resp = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-child-1",
        body=_child_body(umbrella_id, external_id="ext-int-c1"),
    )
    assert child_resp.status == 201, child_resp.body
    child_id = child_resp.body["id"]
    assert child_resp.body["orderClassification"] == "child"
    assert child_resp.body["parentOrderReference"]["id"] == umbrella_id
    assert child_resp.body["projectReference"]["id"] == CHILD_PROJECT_ID
    assert _po_state(child_id) == "acknowledged"
    assert _po_state(umbrella_id) == "acknowledged", (
        "an accepted child does not start the umbrella"
    )
    assert po.project_management_client().calls[-1]["project_id"] == CHILD_PROJECT_ID

    # First fulfillment activity rolls the umbrella acknowledged -> inProgress.
    started = _po_report(child_id, "firstActivity", key="int-po-child-start")
    assert started.status == 200, started.body
    assert _po_state(child_id) == "inProgress"
    assert _po_state(umbrella_id) == "inProgress"
    assert "inProgress" in _po_state_events(umbrella_id)
    assert "inProgress" in _po_state_events(child_id)

    # F-04: each umbrella roll-up transition writes a stateChange audit entry
    # for the umbrella (entity id is the umbrella's externalId when present).
    umbrella_audit = [
        row
        for row in po.dsql().tables.get("audit_record", [])
        if row.get("entity_type") == "productOrder"
        and row.get("action") == "stateChange"
        and row.get("order_id") == umbrella_id
    ]
    assert len(umbrella_audit) == 1
    assert umbrella_audit[0]["old_values"] == {"state": "acknowledged"}
    assert umbrella_audit[0]["new_values"] == {"state": "inProgress"}

    # A revision of the umbrella changing the released site's scope is refused
    # with the in-flight path named (F-01/F-02: the project resolves from the
    # umbrella's order-scoped release view, not a child's project).
    calls_before = len(po.project_management_client().calls)
    revision = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-rev-1",
        body=_umbrella_revision_body(umbrella_id, external_id="ext-int-u1-rev"),
    )
    assert revision.status == 409, revision.body
    assert revision.body["reason"] == "SiteChangePathRequired"
    assert "site-a" in revision.body["message"]
    assert "released" in revision.body["message"]
    assert "inFlightChange" in revision.body["message"]
    assert "changeOrder" not in revision.body["message"]
    assert _po_state(umbrella_id) == "inProgress"
    new_calls = po.project_management_client().calls[calls_before:]
    assert [call["kind"] for call in new_calls] == ["order"]
    assert new_calls[0]["order_id"] == umbrella_id

    # Child completion rolls the umbrella up to completed.
    finished = _po_report(child_id, "workComplete", key="int-po-child-done")
    assert finished.status == 200, finished.body
    assert _po_state(child_id) == "completed"
    assert _po_state(umbrella_id) == "completed"
    assert _po_state_events(umbrella_id)[-1] == "completed"
    assert _po_state_events(child_id)[-1] == "completed"
    umbrella_audit = [
        row
        for row in po.dsql().tables.get("audit_record", [])
        if row.get("entity_type") == "productOrder"
        and row.get("action") == "stateChange"
        and row.get("order_id") == umbrella_id
    ]
    assert [row["new_values"]["state"] for row in umbrella_audit] == [
        "inProgress",
        "completed",
    ]


def test_project_hierarchy__child_order__cross_tenant_parent_rejected_both_entries() -> (
    None
):
    """Threat-model TM-01: a child order of customer B naming customer A's
    umbrella (the parent's agreement and B's own released project) is rejected
    400 InvalidReference naming the parent on both the sync REST and the async
    SQS entry; nothing is stored and no event is published."""
    from product_ordering import consumer as po_consumer

    po.agreement_client().agreements[AGREEMENT_ID] = _agreement_payload(
        customer=CUSTOMER_A
    )
    po.project_management_client().views[CHILD_PROJECT_ID] = _release_view(
        customer=CUSTOMER_A
    )
    po.project_management_client().views[CHILD_PROJECT_B] = _release_view(
        project_id=CHILD_PROJECT_B, customer=CUSTOMER_B
    )
    umbrella = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-a",
        body=_umbrella_body("ext-int-umbrella-a", customer=CUSTOMER_A),
    )
    assert umbrella.status == 201, umbrella.body
    umbrella_id = umbrella.body["id"]
    orders_before = len(po.dsql().tables.get("product_order", []))
    published_before = len(po.published_envelopes())
    calls_before = len(po.project_management_client().calls)

    body_b = _child_body(
        umbrella_id,
        external_id="ext-int-cross-b",
        customer=CUSTOMER_B,
        project_id=CHILD_PROJECT_B,
    )
    first = _po_call("POST", PO_COLLECTION, key="int-po-cross-b", body=body_b)
    assert first.status == 400, first.body
    assert first.body["reason"] == "InvalidReference"
    assert umbrella_id in first.body["message"]
    assert CUSTOMER_A in first.body["message"]
    assert CUSTOMER_B in first.body["message"]
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert _po_state(umbrella_id) == "acknowledged"
    assert len(po.published_envelopes()) == published_before
    assert len(po.project_management_client().calls) == calls_before

    # Same-key resubmission returns the original rejection.
    second = _po_call("POST", PO_COLLECTION, key="int-po-cross-b", body=body_b)
    assert second.status == 400
    assert second.body == first.body
    assert len(po.dsql().tables.get("product_order", [])) == orders_before

    # Async SQS entry: the same rejection is permanent (acked, nothing stored,
    # no event) and deterministic on redelivery.
    record = {
        "messageId": "m-int-cross-b",
        "body": json.dumps(body_b),
        "messageAttributes": {
            "externalId": {"stringValue": "ext-int-cross-b", "dataType": "String"},
            "X-Correlation-Id": {"stringValue": "corr-int-cross", "dataType": "String"},
        },
        "attributes": {"approximateReceiveCount": "1"},
    }
    with _po_env():
        ack_first = po_consumer.handler({"Records": [record]}, None)
        ack_second = po_consumer.handler({"Records": [record]}, None)
    assert ack_first == {"batchItemFailures": []}
    assert ack_second == {"batchItemFailures": []}
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert len(po.published_envelopes()) == published_before
    assert _po_state(umbrella_id) == "acknowledged"


def test_project_hierarchy__umbrella_revision__order_linked_view_retry_and_mismatch() -> (
    None
):
    """F-01/F-02 integration: an umbrella revision resolves its project from
    the order-scoped project-management release view. An unlinked umbrella
    order fails closed 503 with nothing stored and the same-key retry applies
    the revision in place once the link exists (exactly one revision); a
    supplied projectReference naming another project is 400 InvalidReference
    naming projectReference; a fresh umbrella revision over a released site
    names the in-flight path with no projectReference supplied."""
    po.agreement_client().agreements[AGREEMENT_ID] = _agreement_payload()
    orders_table = "product_order"

    umbrella = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-1",
        body=_umbrella_body("ext-int-u-link-1"),
    )
    assert umbrella.status == 201, umbrella.body
    umbrella_id = umbrella.body["id"]
    orders_before = len(po.dsql().tables.get(orders_table, []))

    # Unlinked umbrella: the order-scoped 404 maps to the retryable 503.
    unlinked = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-rev-1",
        body=_umbrella_revision_body(umbrella_id, external_id="ext-int-u-link-rev-1"),
    )
    assert unlinked.status == 503, unlinked.body
    assert unlinked.body["reason"] == "ProjectManagementUnavailable"
    assert len(po.dsql().tables.get(orders_table, [])) == orders_before
    calls = po.project_management_client().calls
    assert calls[-1]["kind"] == "order"
    assert calls[-1]["order_id"] == umbrella_id
    assert _po_state(umbrella_id) == "acknowledged"

    # The order-feed link now exists (site unreleased): same-key retry applies
    # the revision in place and creates exactly one revision.
    po.project_management_client().order_views[umbrella_id] = _release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    retried = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-rev-1",
        body=_umbrella_revision_body(umbrella_id, external_id="ext-int-u-link-rev-1"),
    )
    assert retried.status == 201, retried.body
    assert retried.body["orderClassification"] == "umbrellaRevision"
    assert "projectReference" not in retried.body
    assert len(po.dsql().tables.get(orders_table, [])) == orders_before + 1
    assert _po_state(umbrella_id) == "acknowledged"

    # A foreign projectReference is a consistency failure, not a selector.
    second = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-2",
        body=_umbrella_body("ext-int-u-link-2"),
    )
    assert second.status == 201, second.body
    second_id = second.body["id"]
    po.project_management_client().order_views[second_id] = _release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    before_second = len(po.dsql().tables.get(orders_table, []))
    foreign = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-rev-2",
        body=_umbrella_revision_body(
            second_id,
            external_id="ext-int-u-link-rev-2",
            project_id=CHILD_PROJECT_B,
        ),
    )
    assert foreign.status == 400, foreign.body
    assert foreign.body["reason"] == "InvalidReference"
    assert "projectReference" in foreign.body["message"]
    assert CHILD_PROJECT_B in foreign.body["message"]
    assert second_id in foreign.body["message"]
    assert len(po.dsql().tables.get(orders_table, [])) == before_second

    # A fresh umbrella (no child order) over a released site, with no
    # projectReference on the revision, names the in-flight path.
    third = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-3",
        body=_umbrella_body("ext-int-u-link-3"),
    )
    assert third.status == 201, third.body
    third_id = third.body["id"]
    po.project_management_client().order_views[third_id] = _release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    before_third = len(po.dsql().tables.get(orders_table, []))
    in_flight = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-umbrella-link-rev-3",
        body=_umbrella_revision_body(third_id, external_id="ext-int-u-link-rev-3"),
    )
    assert in_flight.status == 409, in_flight.body
    assert in_flight.body["reason"] == "SiteChangePathRequired"
    assert "site-a" in in_flight.body["message"]
    assert "released" in in_flight.body["message"]
    assert "inFlightChange" in in_flight.body["message"]
    assert "changeOrder" not in in_flight.body["message"]
    assert len(po.dsql().tables.get(orders_table, [])) == before_third


def test_project_hierarchy__revision_customer_guard__child_and_umbrella_rejected() -> (
    None
):
    """SEC-5/SEC-6 integration: the unconditional revision customer rule for
    both revision kinds. Under a multi-customer agreement a customer-B child
    revision of customer-A's child is 400 InvalidReference naming the child on
    both the sync REST and async SQS entries; a child revision naming no
    customer and a date-only umbrella revision naming no customer are 400
    naming their supplemented order; an umbrella revision naming no customer
    over a released site is 400 (not 409) with no site code or release state
    disclosed. Nothing is stored and no event is published."""
    from product_ordering import consumer as po_consumer

    po.agreement_client().agreements[AGREEMENT_ID] = _agreement_payload(
        customer=CUSTOMER_A
    )
    po.agreement_client().agreements[AGREEMENT_ID]["engagedParty"].append(
        {"id": CUSTOMER_B}
    )
    po.project_management_client().views[CHILD_PROJECT_ID] = _release_view(
        customer=CUSTOMER_A
    )
    umbrella = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-rev-guard-umbrella",
        body=_umbrella_body("ext-int-rev-guard-umbrella"),
    )
    assert umbrella.status == 201, umbrella.body
    umbrella_id = umbrella.body["id"]
    child = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-rev-guard-child",
        body=_child_body(umbrella_id, external_id="ext-int-rev-guard-child"),
    )
    assert child.status == 201, child.body
    child_id = child.body["id"]
    orders_before = len(po.dsql().tables.get("product_order", []))
    published_before = len(po.published_envelopes())
    pm_calls_before = len(po.project_management_client().calls)

    # Cross-customer child-order revision (multi-customer agreement premise).
    body_cross = _revision_body(
        child_id, external_id="ext-int-rev-guard-cross", customer=CUSTOMER_B
    )
    cross = _po_call(
        "POST", PO_COLLECTION, key="int-po-rev-guard-cross", body=body_cross
    )
    assert cross.status == 400, cross.body
    assert cross.body["reason"] == "InvalidReference"
    assert child_id in cross.body["message"]
    assert "customer" in cross.body["message"]
    assert CUSTOMER_B in cross.body["message"]
    assert CUSTOMER_A in cross.body["message"]
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert len(po.published_envelopes()) == published_before
    assert _po_state(umbrella_id) == "acknowledged"
    assert _po_state(child_id) == "acknowledged"
    assert len(po.project_management_client().calls) == pm_calls_before

    # Same-key resubmission returns the original rejection.
    replay = _po_call(
        "POST", PO_COLLECTION, key="int-po-rev-guard-cross", body=body_cross
    )
    assert replay.status == 400
    assert replay.body == cross.body

    # Absent-customer child-order revision.
    body_nocust = _revision_body(
        child_id, external_id="ext-int-rev-guard-nocust", customer=None
    )
    nocust = _po_call(
        "POST", PO_COLLECTION, key="int-po-rev-guard-nocust", body=body_nocust
    )
    assert nocust.status == 400, nocust.body
    assert nocust.body["reason"] == "InvalidReference"
    assert child_id in nocust.body["message"]
    assert "customer" in nocust.body["message"]
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert len(po.published_envelopes()) == published_before
    assert len(po.project_management_client().calls) == pm_calls_before

    # Async SQS entry: the same rejection is permanent (acked, nothing stored,
    # no event) and deterministic on redelivery.
    record = {
        "messageId": "m-int-rev-guard-cross",
        "body": json.dumps(body_cross),
        "messageAttributes": {
            "externalId": {
                "stringValue": "ext-int-rev-guard-cross",
                "dataType": "String",
            },
            "X-Correlation-Id": {
                "stringValue": "corr-int-rev-guard",
                "dataType": "String",
            },
        },
        "attributes": {"approximateReceiveCount": "1"},
    }
    with _po_env():
        ack_first = po_consumer.handler({"Records": [record]}, None)
        ack_second = po_consumer.handler({"Records": [record]}, None)
    assert ack_first == {"batchItemFailures": []}
    assert ack_second == {"batchItemFailures": []}
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert len(po.published_envelopes()) == published_before
    assert _po_state(umbrella_id) == "acknowledged"
    assert _po_state(child_id) == "acknowledged"

    # Umbrella revision naming no customer over a released site: 400 naming
    # the umbrella, never 409 disclosing the site's release state.
    po.project_management_client().order_views[umbrella_id] = _release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    umbrella_nocust = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-rev-guard-umbrella-nocust",
        body=_umbrella_revision_body(
            umbrella_id,
            external_id="ext-int-rev-guard-umbrella-nocust",
            customer=None,
        ),
    )
    assert umbrella_nocust.status == 400, umbrella_nocust.body
    assert umbrella_nocust.body["reason"] == "InvalidReference"
    assert umbrella_id in umbrella_nocust.body["message"]
    assert "customer" in umbrella_nocust.body["message"]
    assert "site-a" not in umbrella_nocust.body["message"]
    assert "released" not in umbrella_nocust.body["message"]
    assert len(po.dsql().tables.get("product_order", [])) == orders_before
    assert _po_state(umbrella_id) == "acknowledged"

    # Date-only umbrella revision naming no customer: 400 and no PM read.
    second = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-rev-guard-umbrella-date",
        body=_umbrella_body("ext-int-rev-guard-umbrella-date"),
    )
    assert second.status == 201, second.body
    second_id = second.body["id"]
    date_only = _umbrella_revision_body(
        second_id,
        external_id="ext-int-rev-guard-umbrella-date-rev",
        customer=None,
        bandwidth=100,
    )
    date_only.pop("place")
    date_only["requestedCompletionDate"] = "2027-04-01T00:00:00Z"
    before_date = len(po.dsql().tables.get("product_order", []))
    calls_before = len(po.project_management_client().calls)
    refused = _po_call(
        "POST",
        PO_COLLECTION,
        key="int-po-rev-guard-umbrella-date-rev",
        body=date_only,
    )
    assert refused.status == 400, refused.body
    assert refused.body["reason"] == "InvalidReference"
    assert second_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert len(po.dsql().tables.get("product_order", [])) == before_date
    assert len(po.project_management_client().calls) == calls_before
    assert _po_state(second_id) == "acknowledged"


def test_project_hierarchy__projection__transactional_auto_release_audits_each_site() -> (
    None
):
    """SEC-7 integration: the order-feed auto-release of a transactional order
    writes one ``projectSite`` ``stateChange`` audit entry per auto-released
    site in the same transaction (system actor, correlation id, old/new release
    state), and a redelivered event writes none."""
    customer = f"cust-int-{uuid.uuid4().hex[:8]}"
    order_id = str(uuid.uuid4())
    places = [_place("site-oa"), _place("site-ob")]
    readback = _order_resource(order_id, customer=customer, places=places)
    event_order = _order_resource(
        order_id, customer=customer, places=places, classification="transactional"
    )
    pm.order_client().orders[order_id] = readback
    response = _pm_consume(
        CREATE_EVENT, order_id=order_id, event={"productOrder": event_order}
    )
    assert response == {"batchItemFailures": []}
    sites = [
        row
        for row in pm.dsql().tables["project_site"]
        if row["site_code"] in {"site-oa", "site-ob"}
    ]
    site_ids = sorted(str(site["id"]) for site in sites)
    assert len(site_ids) == 2
    assert all(site["release_state"] == "released" for site in sites)
    audit_rows = [
        row
        for row in pm.dsql().tables.get("project_audit_record", [])
        if row.get("action") == "stateChange"
    ]
    assert len(audit_rows) == 2
    assert sorted(row["entity_id"] for row in audit_rows) == site_ids
    for row in audit_rows:
        assert row["entity_type"] == "projectSite"
        assert row["actor_type"] == "system"
        assert row["actor_id"] == "project-management"
        assert row["correlation_id"] == "corr-int-1"
        assert row["old_values"] == {"releaseState": "unreleased"}
        assert row["new_values"] == {"releaseState": "released"}
        assert row["context"]["field"] == "releaseState"
        assert row["context"]["oldValue"] == "unreleased"
        assert row["context"]["newValue"] == "released"

    # A redelivered event (fresh event id, same order) finds the sites already
    # released and writes no new audit entry.
    redelivered = _pm_consume(
        CREATE_EVENT, order_id=order_id, event={"productOrder": event_order}
    )
    assert redelivered == {"batchItemFailures": []}
    audit_after = [
        row
        for row in pm.dsql().tables.get("project_audit_record", [])
        if row.get("action") == "stateChange"
    ]
    assert len(audit_after) == 2
