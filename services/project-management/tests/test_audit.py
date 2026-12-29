"""Unit tests for the project-management entity audit trail (add-entity-audit-
trail, group 5 — tasks 5.2 consumer projection hooks + 5.3 command hooks).

Covers the task 5.3 verify scenarios:

* "A task assignment is auditable" — the owner patch records the changed-field
  old/new map (owner old empty, new = assignee), actor = the verified caller.
* "A task completion is auditable" — the status transition records a
  ``stateChange`` entry (old/new status).
* "An idempotent replay does not duplicate the entry" — a replayed creation
  under the same ``Idempotency-Key`` returns the original result with exactly
  one ``create`` entry.
* RAID-item creation records a ``create`` entry.

And the task 5.2 verify scenarios (the consumer projection path):

* a newly registered site carries one ``create`` entry (system actor);
* a single-site order's milestone due-date change produces exactly one site
  ``update`` entry; a multi-site order produces one per linked site;
* a system-actor site write staging the readiness transition produces a
  ``stateChange`` entry with the old/new readiness states (the scenario is
  staged through the site-writer seam until change #9's enrichment writes
  land).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ASSIGNED_CUSTOMER, PM, make_order
from galaxy_common import db
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import (
    audit,
    deps,
    projection,
    reads,
    repository,
    router,
    writes,
)
from project_management.config import BASE_PATH

AUDIT_TABLE = "project_audit_record"


def _post(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="POST", path=path, headers=headers, body=body), None
    )


def _patch(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="PATCH", path=path, headers=headers, body=body), None
    )


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


@pytest.fixture
def project_id(dsql: Any) -> str:
    """A project of the assigned customer (c-1)."""

    def work(conn: Any) -> str:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        return str(row["id"])

    return db.transaction(work, provider=deps.get_provider())


def test_task_creation_is_auditable(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """The task creation records one ``create`` entry (actor = the verified
    caller, in the same transaction as the insert)."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Survey site", "owner": "pm-1"},
    )
    assert created["statusCode"] == 201
    task_id = json.loads(created["body"])["id"]
    rows = [r for r in _audit_rows(dsql) if r["action"] == "create"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectTask"
    assert rows[0]["entity_id"] == task_id
    assert rows[0]["actor_id"] == PM.subject
    assert rows[0]["actor_type"] == "human"
    assert rows[0]["new_values"]["owner"] == "pm-1"
    assert rows[0]["new_values"]["status"] == "open"


def test_task_assignment_is_auditable(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Spec scenario "A task assignment is auditable": the owner patch records
    the changed-field old/new map (owner old, new = assignee), actor = the
    verified caller."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Survey", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    patched = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"owner": "pm-3"},
        key="k-assign",
    )
    assert patched["statusCode"] == 200
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectTask"
    assert rows[0]["entity_id"] == task_id
    assert rows[0]["old_values"]["owner"] == "pm-1"
    assert rows[0]["new_values"]["owner"] == "pm-3"
    assert rows[0]["actor_id"] == PM.subject
    assert rows[0]["actor_type"] == "human"


def test_task_completion_is_auditable(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Spec scenario "A task completion is auditable": the status transition
    records a ``stateChange`` entry (old/new status) with the actor."""
    as_caller(PM)
    created = _post(
        writes.create_project_task_handler,
        f"{BASE_PATH}/projectTask",
        {"customerProjectId": project_id, "title": "Survey", "owner": "pm-1"},
    )
    task_id = json.loads(created["body"])["id"]
    completed = _patch(
        writes.patch_project_task_handler,
        f"{BASE_PATH}/projectTask/{task_id}",
        {"status": "completed"},
        key="k-complete",
    )
    assert completed["statusCode"] == 200
    rows = [r for r in _audit_rows(dsql) if r["action"] == "stateChange"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectTask"
    assert rows[0]["entity_id"] == task_id
    assert rows[0]["old_values"] == {"status": "open"}
    assert rows[0]["new_values"] == {"status": "completed"}
    assert rows[0]["actor_id"] == PM.subject


def test_idempotent_replay_does_not_duplicate_the_entry(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """Spec scenario "An idempotent replay does not duplicate the entry": the
    same ``Idempotency-Key`` returns the original result with exactly one
    ``create`` entry."""
    as_caller(PM)
    body = {"customerProjectId": project_id, "title": "Survey", "owner": "pm-1"}
    first = _post(
        writes.create_project_task_handler, f"{BASE_PATH}/projectTask", body, key="k-9"
    )
    second = _post(
        writes.create_project_task_handler, f"{BASE_PATH}/projectTask", body, key="k-9"
    )
    assert first["statusCode"] == 201
    assert second["body"] == first["body"]
    assert len([r for r in _audit_rows(dsql) if r["action"] == "create"]) == 1


def test_ra_item_creation_is_auditable(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """The RAID-item creation records one ``create`` entry."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Risk",
            "owner": "pm-1",
        },
    )
    assert created["statusCode"] == 201
    item_id = json.loads(created["body"])["id"]
    rows = [r for r in _audit_rows(dsql) if r["action"] == "create"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "raItem"
    assert rows[0]["entity_id"] == item_id
    assert rows[0]["actor_id"] == PM.subject
    assert rows[0]["new_values"]["raType"] == "risk"


def test_ra_item_status_transition_is_auditable(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project_id: str
) -> None:
    """The RAID-item status transition records a ``stateChange`` entry."""
    as_caller(PM)
    created = _post(
        writes.create_ra_item_handler,
        f"{BASE_PATH}/raItem",
        {
            "customerProjectId": project_id,
            "raType": "risk",
            "title": "Risk",
            "owner": "pm-1",
        },
    )
    item_id = json.loads(created["body"])["id"]
    closed = _patch(
        writes.patch_ra_item_handler,
        f"{BASE_PATH}/raItem/{item_id}",
        {"status": "closed"},
        key="k-close",
    )
    assert closed["statusCode"] == 200
    rows = [r for r in _audit_rows(dsql) if r["action"] == "stateChange"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "raItem"
    assert rows[0]["old_values"] == {"status": "open"}
    assert rows[0]["new_values"] == {"status": "closed"}


# --------------------------------------------------------------------------
# Task 5.2 — the consumer projection hooks (site create/update + milestone date)
# --------------------------------------------------------------------------


def _order_with_sites(
    order_id: str, sites: list[tuple[str, str]], requested_completion: str
) -> dict[str, Any]:
    """A product order naming ``sites`` (``(code, name)`` pairs) with one item
    and the given requested completion date."""
    return make_order(
        order_id,
        places=[{"code": code, "name": name} for code, name in sites],
        items=[{"id": "item-1"}],
        requested_completion_date=requested_completion,
    )


def test_site_registration_is_audited(
    dsql: Any, order_client: Any, publisher: Any
) -> None:
    """The projection registers a newly named site with one ``create`` entry
    (the event-fed path has no JWT — the actor is the component/``system``)."""
    order_client.orders["order-1"] = _order_with_sites(
        "order-1", [("site-1", "Site 1")], "2027-03-31T00:00:00+00:00"
    )
    projection.ensure_project("order-1")
    rows = [r for r in _audit_rows(dsql) if r["action"] == "create"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectSite"
    assert rows[0]["actor_type"] == "system"
    assert rows[0]["new_values"]["siteCode"] == "site-1"
    assert rows[0]["new_values"]["siteName"] == "Site 1"


def test_single_site_milestone_due_date_change_is_audited(
    dsql: Any, order_client: Any, publisher: Any
) -> None:
    """A single-site order's milestone due-date change produces **exactly one**
    site ``update`` entry; the context carries the milestone/order refs and the
    old/new due date (m-1555 item 4 — the D7 entity enum stays unchanged)."""
    order_client.orders["order-1"] = _order_with_sites(
        "order-1", [("site-1", "Site 1")], "2027-03-31T00:00:00+00:00"
    )
    projection.ensure_project("order-1")
    # A revision moves the requested completion date; the re-triggered
    # projection observes the committed milestone and syncs its due date.
    order_client.orders["order-1"] = _order_with_sites(
        "order-1", [("site-1", "Site 1")], "2027-04-30T00:00:00+00:00"
    )
    projection.ensure_project("order-1")
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectSite"
    assert rows[0]["actor_type"] == "system"
    assert rows[0]["old_values"]["dueDate"].startswith("2027-03-31")
    assert rows[0]["new_values"]["dueDate"].startswith("2027-04-30")
    assert rows[0]["context"]["field"] == "dueDate"
    assert rows[0]["context"]["orderId"] == "order-1"
    assert rows[0]["context"]["oldValue"].startswith("2027-03-31")
    assert rows[0]["context"]["newValue"].startswith("2027-04-30")
    assert rows[0]["context"]["milestoneId"]


def test_multi_site_milestone_due_date_change_is_audited_per_site(
    dsql: Any, order_client: Any, publisher: Any
) -> None:
    """A multi-site order produces one ``update`` entry **per linked site**
    (the milestone's order is delivered to each)."""
    order_client.orders["order-1"] = _order_with_sites(
        "order-1",
        [("site-1", "Site 1"), ("site-2", "Site 2")],
        "2027-03-31T00:00:00+00:00",
    )
    projection.ensure_project("order-1")
    order_client.orders["order-1"] = _order_with_sites(
        "order-1",
        [("site-1", "Site 1"), ("site-2", "Site 2")],
        "2027-04-30T00:00:00+00:00",
    )
    projection.ensure_project("order-1")
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 2
    # One entry per distinct site (the entity_id is the site uuid).
    assert len({r["entity_id"] for r in rows}) == 2
    for row in rows:
        assert row["entity_type"] == "projectSite"
        assert row["context"]["field"] == "dueDate"


def test_readiness_change_is_auditable(dsql: Any, publisher: Any) -> None:
    """A system-actor site write staging the readiness transition produces a
    ``stateChange`` entry with the old/new readiness states (the scenario is
    staged through the site-writer seam until change #9's enrichment writes
    land — the audit behavior is what the scenario pins)."""
    site_id = str(uuid.uuid4())
    dsql.seed(
        "project_site",
        [
            {
                "id": site_id,
                "customer_project_id": "proj-1",
                "site_code": "site-1",
                "site_name": "Site 1",
                "place_ref": {},
                "rolled_up_status": "pending",
                "created_at": datetime.now(UTC),
                "updated_at": datetime.now(UTC),
            }
        ],
    )

    def work(conn: Any) -> None:
        projection.write_site(
            conn,
            site_id=site_id,
            changes={"rolled_up_status": "inProgress"},
            actor=audit.system_actor(),
            correlation_id="corr-readiness",
        )

    db.transaction(work, provider=deps.get_provider())
    rows = [r for r in _audit_rows(dsql) if r["action"] == "stateChange"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "projectSite"
    assert rows[0]["entity_id"] == site_id
    assert rows[0]["old_values"] == {"rolledUpStatus": "pending"}
    assert rows[0]["new_values"] == {"rolledUpStatus": "inProgress"}
    assert rows[0]["actor_type"] == "system"
    assert rows[0]["correlation_id"] == "corr-readiness"


def test_address_change_is_auditable(dsql: Any, publisher: Any) -> None:
    """Spec scenario "An address change is auditable" (PM req 1): a site
    address change produces exactly one ``update`` entry with the changed
    address field's old/new values — and the address values are **visible**
    (the no-address-redaction demo requirement; addresses are deliberately
    NOT redacted, design › Shared library). Staged through the site-writer
    seam (sites are read-only over REST; the seam is the delivered write
    path until change #9's enrichment writes land) with the spec's human
    actor."""
    site_id = str(uuid.uuid4())
    dsql.seed(
        "project_site",
        [
            {
                "id": site_id,
                "customer_project_id": "proj-1",
                "site_code": "site-a",
                "site_name": "Site A",
                "place_ref": {
                    "addressLine1": "1 Old Main St",
                    "city": "Springfield",
                },
                "rolled_up_status": "pending",
                "created_at": datetime.now(UTC),
                "updated_at": datetime.now(UTC),
            }
        ],
    )

    def work(conn: Any) -> None:
        projection.write_site(
            conn,
            site_id=site_id,
            changes={
                "place_ref": {
                    "addressLine1": "2 New Main St",
                    "city": "Springfield",
                }
            },
            actor=audit.actor_for(PM),  # the spec's human actor (pm-1)
            correlation_id="corr-address",
        )

    db.transaction(work, provider=deps.get_provider())
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "projectSite"
    assert row["entity_id"] == site_id
    assert row["actor_id"] == PM.subject
    assert row["actor_type"] == "human"
    assert row["correlation_id"] == "corr-address"
    # The changed address field old/new — and the values are VISIBLE (the
    # demo requirement: addresses are not redacted).
    assert row["old_values"]["placeRef"]["addressLine1"] == "1 Old Main St"
    assert row["new_values"]["placeRef"]["addressLine1"] == "2 New Main St"
    assert "1 Old Main St" in json.dumps(row)
    assert "2 New Main St" in json.dumps(row)
    # The timestamp is the DDL's ``recorded_at … DEFAULT now()`` (proven by
    # the migration schema test); the in-memory fake does not materialise
    # column defaults, so the write path does not assert it here.


# --------------------------------------------------------------------------
# Task 5.4 — the read surface (ICA-09 scoping, 405 refusal, row-filter)
# --------------------------------------------------------------------------


def _audit_row(*, entity_id: str, recorded_at: str, actor_id: str) -> dict[str, Any]:
    """One ``project_audit_record`` row (seeded directly — the read surface
    reads what the write hooks wrote; the shape mirrors the DDL)."""
    return {
        "id": str(uuid.uuid4()),
        "entity_type": "projectSite",
        "entity_id": entity_id,
        "order_id": None,
        "action": "update",
        "actor_id": actor_id,
        "actor_type": "human",
        "correlation_id": f"corr-{actor_id}",
        "old_values": {},
        "new_values": {},
        "context": {},
        "recorded_at": recorded_at,
    }


@pytest.fixture
def audit_seeded(dsql: Any, publisher: Any) -> dict[str, str]:
    """A project of the ASSIGNED customer (c-1) with a site, and a project of
    the UNASSIGNED customer (c-2) with a site — plus audit rows for both sites
    (the assigned site gets two rows at distinct ``recorded_at`` for the
    newest-first ordering)."""
    from conftest import UNASSIGNED_CUSTOMER

    def work(conn: Any) -> dict[str, str]:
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
        other = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other customer",
            description=None,
        )
        other_site, _ = repository.find_or_create_site(
            conn,
            project_id=str(other["id"]),
            site_code="site-b",
            site_name="Site B",
            place_ref={"code": "site-b"},
        )
        return {"site_id": str(site["id"]), "other_site_id": str(other_site["id"])}

    seeded = db.transaction(work, provider=deps.get_provider())
    dsql.seed(
        AUDIT_TABLE,
        [
            _audit_row(
                entity_id=seeded["site_id"],
                recorded_at="2027-01-01T00:00:00+00:00",
                actor_id="pm-1",
            ),
            _audit_row(
                entity_id=seeded["site_id"],
                recorded_at="2027-01-02T00:00:00+00:00",
                actor_id="pm-2",
            ),
            _audit_row(
                entity_id=seeded["other_site_id"],
                recorded_at="2027-01-03T00:00:00+00:00",
                actor_id="pm-9",
            ),
        ],
    )
    return seeded


def _get_audit(handler: Any, query: str = "") -> dict[str, Any]:
    return handler(
        make_api_event(
            method="GET", path=f"{BASE_PATH}/auditRecord", query_string=query
        ),
        None,
    )


def test_pm_reads_their_site_history(
    as_caller: Any, vp: Any, dsql: Any, audit_seeded: Any, publisher: Any
) -> None:
    """Spec scenario "A PM reads their site's history": 200, newest first,
    paging headers (the assigned customer's own site)."""
    as_caller(PM)
    response = _get_audit(
        reads.list_audit_record_handler, f"entityId={audit_seeded['site_id']}"
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 2  # the two rows for the assigned site
    # Newest first (recorded_at descending).
    assert body[0]["recordedAt"] == "2027-01-02T00:00:00+00:00"
    assert body[1]["recordedAt"] == "2027-01-01T00:00:00+00:00"
    assert body[0]["entityId"] == audit_seeded["site_id"]
    headers = {k.lower(): v for k, v in response["headers"].items()}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"


def test_audit_resource_with_a_database_uuid_is_json_serializable() -> None:
    """DSQL returns ``id`` as a ``uuid.UUID``; the in-memory fake returns text,
    so the deployed read answered 500 while the suite passed."""
    row = _audit_row(
        entity_id="s-1", recorded_at="2027-01-03T00:00:00+00:00", actor_id="pm-9"
    )
    entry_id = uuid.UUID("5adec38f-2ee4-42ee-9092-97c7a3a991fe")
    body = json.loads(json.dumps(reads.audit_to_resource({**row, "id": entry_id})))
    assert body["id"] == str(entry_id)


def test_another_customer_history_is_not_disclosed(
    as_caller: Any, vp: Any, dsql: Any, audit_seeded: Any, publisher: Any
) -> None:
    """Spec scenario "Another customer's history is not disclosed": 403 with
    **zero entry content** (the deny path discloses no entries — V-2)."""
    as_caller(PM)
    response = _get_audit(
        reads.list_audit_record_handler, f"entityId={audit_seeded['other_site_id']}"
    )
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # No entry content is disclosed (the other customer's actor never appears).
    assert "pm-9" not in response["body"]
    assert "oldValues" not in response["body"]
    assert "newValues" not in response["body"]


def test_unauthenticated_request_is_refused(
    as_caller: Any, monkeypatch: pytest.MonkeyPatch, dsql: Any, audit_seeded: Any
) -> None:
    """Spec scenario "An unauthenticated request is refused": 401 TMF Error,
    no entry data disclosed."""

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = _get_audit(reads.list_audit_record_handler)
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"
    assert "pm-1" not in response["body"]


def test_history_of_unknown_entity_is_not_found(
    as_caller: Any, vp: Any, dsql: Any, audit_seeded: Any, publisher: Any
) -> None:
    """Spec scenario "History of an unknown entity is not found": 404 for an
    entity that resolves to no site/task/RAID row."""
    as_caller(PM)
    response = _get_audit(reads.list_audit_record_handler, "entityId=task-999")
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"


def test_denied_caller_probing_unknown_entity_gets_403_not_404(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """TEST-AUD-2 (m-2107): the collection-level ``readProjectData`` decision
    runs BEFORE entity resolution, so a caller the policy denies probing an
    unknown ``entityId`` is refused 403 (not 404) — the read is not an
    existence oracle. No entry content is disclosed (V-2)."""
    as_caller(Caller(kind="user", subject="user-outsider", roles=()))
    response = _get_audit(reads.list_audit_record_handler, "entityId=task-999")
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # The FIRST policy decision is the collection-level one (the sentinel
    # collection resource id, no target customer) — the entity was never
    # resolved, so its existence is not disclosed.
    assert vp.calls, "no policy decision recorded"
    assert vp.calls[0]["resource"]["entityType"] == "ProjectCollection"
    assert vp.calls[0]["resource"]["entityId"] == "collection"
    assert "targetCustomer" not in vp.calls[0]["context"]


def test_entries_cannot_be_modified_or_deleted(dsql: Any, audit_seeded: Any) -> None:
    """Spec scenario "Entries cannot be modified or deleted": every write
    method against the read-only ``auditRecord`` collection is refused with a
    TMF-shaped 405 (the router refuses it; nothing is written)."""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = router.handler(
            make_api_event(method=method, path=f"{BASE_PATH}/auditRecord"), None
        )
        assert response["statusCode"] == 405, method
        body = json.loads(response["body"])
        assert body["code"] == "405"
        assert body["reason"] == "MethodNotAllowed"
    # The entry set is unchanged (the refusals wrote nothing).
    assert len(_audit_rows(dsql)) == 3


def test_collection_read_is_row_filtered_to_assigned_projects(
    as_caller: Any, vp: Any, dsql: Any, audit_seeded: Any, publisher: Any
) -> None:
    """A collection read without ``entityId`` is row-filtered to the assigned
    projects — an unassigned customer's entities never appear."""
    as_caller(PM)
    response = _get_audit(reads.list_audit_record_handler)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    entity_ids = {entry["entityId"] for entry in body}
    # Only the assigned customer's site appears; the unassigned site never does.
    assert audit_seeded["site_id"] in entity_ids
    assert audit_seeded["other_site_id"] not in entity_ids
