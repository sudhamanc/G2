"""The D8 native-mutation guard + tm-3 mass-assignment + the additive read
path (add-appointment-flowback, tasks 5.2/5.3; design D8 / Handlers › 4).

- **5.2**: a native PATCH on an externally sourced record answers 409
  ``StateConflict`` (message names system + external reference), commits
  nothing, publishes no event; the native path is bit-for-bit unchanged (the
  delivered appointment suite stays green unmodified — proven by that suite);
- **tm-3**: a merge-patch body carrying ``source`` / ``sourceSystemId`` /
  ``sourceExternalRef`` on a **native** record cannot alter the row (the
  delivered closed Pydantic patch model rejects them);
- **5.3**: a seeded external row appears in the list with source attribution
  alongside a native row; the headers count both; the unassigned-PM 403
  fixture passes with no new policy.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import appointments, deps, repository
from project_management.config import BASE_PATH

START = "2027-02-10T09:00:00Z"
END = "2027-02-10T11:00:00Z"
NEW_START = "2027-02-12T09:00:00Z"
NEW_END = "2027-02-12T11:00:00Z"


def _patch(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="PATCH", path=path, headers=headers, body=body), None
    )


@pytest.fixture
def native_project(dsql: Any) -> dict[str, Any]:
    """A project of the assigned customer (c-1)."""

    def work(conn: Any) -> dict[str, Any]:
        return repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id="c-1",
            name="Acme rollout",
            description=None,
        )

    return db.transaction(work, provider=deps.get_provider())


def _seed_appointment(
    dsql: Any,
    project_id: str,
    *,
    source: str,
    system_id: str | None = None,
    external_ref: str | None = None,
    status: str = "initialized",
) -> dict[str, Any]:
    """Seed an appointment row directly (native or external)."""
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "customer_project_id": project_id,
        "site_id": None,
        "category": "siteSurvey",
        "description": None,
        "status": status,
        "valid_for_start": START,
        "valid_for_end": END,
        "related_party": [],
        "related_place": {},
        "related_entity": [],
        "transitions": [],
        "confirmed_at": None,
        "completed_at": None,
        "failed_at": None,
        "cancelled_at": None,
        "created_by": "user-admin",
        "source": source,
        "source_system_id": system_id,
        "source_external_ref": external_ref,
    }
    dsql.seed("project_appointment", [row])
    return row


# --------------------------------------------------------------------------
# 5.2 — the D8 guard
# --------------------------------------------------------------------------


def test_native_patch_on_an_external_record_is_refused_409(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, native_project: Any
) -> None:
    """The spec/test-hook leg: PATCH of an external record → 409
    StateConflict; the record is unchanged; zero events."""
    as_caller(PM)
    row = _seed_appointment(
        dsql,
        str(native_project["id"]),
        source="external",
        system_id="ext-sched",
        external_ref="ext-appt-1",
    )
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {"status": "confirmed"},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["code"] == "409"
    assert body["reason"] == "StateConflict"
    # The message names the external system + reference.
    assert "ext-sched" in body["message"]
    assert "ext-appt-1" in body["message"]
    # The record is unchanged; nothing published.
    stored = next(r for r in dsql.tables["project_appointment"] if r["id"] == row["id"])
    assert stored["status"] == "initialized"
    assert not publisher.published
    assert not dsql.tables.get("project_outbox", [])


def test_native_patch_on_a_native_record_is_unchanged(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, native_project: Any
) -> None:
    """The delivered native path is bit-for-bit unchanged: a native record
    patches normally (the delivered appointment suite proves the full set)."""
    as_caller(PM)
    row = _seed_appointment(dsql, str(native_project["id"]), source="native")
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {"status": "confirmed"},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["status"] == "confirmed"
    assert body["source"] == "native"


# --------------------------------------------------------------------------
# D8 requirement — "Native mutations of externally sourced appointments
# are refused": the three landed spec scenarios (add-appointment-flowback,
# project-management delta, 2026-12-26)
# --------------------------------------------------------------------------


def test_d8_external_confirmed_patch_window_is_refused_409(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, native_project: Any
) -> None:
    """Scenario "Native PATCH of an externally sourced appointment is
    refused": an external appointment in state ``confirmed`` patched with a
    new time window → 409 TMF Error (``code`` ``409``, ``reason``
    ``StateConflict``, message naming ``ext-sched`` and ``ext-appt-1``);
    the record's window, state and source attribution are unchanged and no
    appointment event is published."""
    as_caller(PM)
    row = _seed_appointment(
        dsql,
        str(native_project["id"]),
        source="external",
        system_id="ext-sched",
        external_ref="ext-appt-1",
        status="confirmed",
    )
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {"validFor": {"start": NEW_START, "end": NEW_END}},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["code"] == "409"
    assert body["reason"] == "StateConflict"
    assert "ext-sched" in body["message"]
    assert "ext-appt-1" in body["message"]
    stored = next(r for r in dsql.tables["project_appointment"] if r["id"] == row["id"])
    assert stored["valid_for_start"] == START
    assert stored["valid_for_end"] == END
    assert stored["status"] == "confirmed"
    assert stored["source"] == "external"
    assert stored["source_system_id"] == "ext-sched"
    assert stored["source_external_ref"] == "ext-appt-1"
    assert not publisher.published
    assert not dsql.tables.get("project_outbox", [])


def test_d8_external_confirmed_status_cancel_is_refused_409(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, native_project: Any
) -> None:
    """Scenario "Native cancellation of an externally sourced appointment
    is refused": patching the external ``confirmed`` appointment to state
    ``cancelled`` → 409 TMF Error (``code`` ``409``, ``reason``
    ``StateConflict``); the appointment remains ``confirmed`` with no
    cancellation timestamp and no appointment event is published."""
    as_caller(PM)
    row = _seed_appointment(
        dsql,
        str(native_project["id"]),
        source="external",
        system_id="ext-sched",
        external_ref="ext-appt-1",
        status="confirmed",
    )
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {"status": "cancelled"},
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["code"] == "409"
    assert body["reason"] == "StateConflict"
    stored = next(r for r in dsql.tables["project_appointment"] if r["id"] == row["id"])
    assert stored["status"] == "confirmed"
    assert stored["cancelled_at"] is None
    assert stored["source"] == "external"
    assert stored["source_system_id"] == "ext-sched"
    assert stored["source_external_ref"] == "ext-appt-1"
    assert not publisher.published
    assert not dsql.tables.get("project_outbox", [])


def test_d8_native_initialized_patch_window_succeeds_200(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, native_project: Any
) -> None:
    """Scenario "Same native mutation on a natively sourced appointment
    succeeds": a native appointment in state ``initialized`` patched with a
    new time window → 200 with the new window and state unchanged
    (``initialized``); a reschedule publishes no event."""
    as_caller(PM)
    row = _seed_appointment(dsql, str(native_project["id"]), source="native")
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {"validFor": {"start": NEW_START, "end": NEW_END}},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["status"] == "initialized"
    assert body["validFor"]["start"] == "2027-02-12T09:00:00+00:00"
    assert body["validFor"]["end"] == "2027-02-12T11:00:00+00:00"
    assert body["source"] == "native"
    stored = next(r for r in dsql.tables["project_appointment"] if r["id"] == row["id"])
    assert stored["status"] == "initialized"
    assert not publisher.published
    assert not dsql.tables.get("project_outbox", [])


# --------------------------------------------------------------------------
# tm-3 — the mass-assignment guard on a native record
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value",
    [
        ("source", "external"),
        ("sourceSystemId", "ext-sched"),
        ("sourceExternalRef", "ext-appt-1"),
    ],
)
def test_source_fields_cannot_be_set_via_merge_patch(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    native_project: Any,
    field: str,
    value: str,
) -> None:
    """tm-3: a merge-patch body carrying ``source`` / ``sourceSystemId`` /
    ``sourceExternalRef`` on a **native** record cannot alter the row — the
    delivered closed Pydantic patch model (``extra="forbid"`` + the closed
    patchable-key set) rejects them with a 400 naming the key."""
    as_caller(PM)
    row = _seed_appointment(dsql, str(native_project["id"]), source="native")
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{row['id']}",
        {field: value},
    )
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert field in body["message"]
    # The row is unchanged: still native, no attribution.
    stored = next(r for r in dsql.tables["project_appointment"] if r["id"] == row["id"])
    assert stored["source"] == "native"
    assert stored["source_system_id"] is None
    assert stored["source_external_ref"] is None
    assert not publisher.published


# --------------------------------------------------------------------------
# 5.3 — the additive read path
# --------------------------------------------------------------------------


def _list_appointments(project_id: str) -> dict[str, Any]:
    from project_management import reads

    return reads.list_appointment_handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/appointment",
            query_string=f"customerProjectId={project_id}",
        ),
        None,
    )


def test_external_row_appears_in_the_list_with_attribution(
    as_caller: Any, vp: Any, dsql: Any, native_project: Any
) -> None:
    """The spec's "Externally booked appointment appears in the project's
    appointment list" leg: the external row appears with source attribution
    alongside a native row; the headers count both."""
    as_caller(PM)
    project_id = str(native_project["id"])
    _seed_appointment(
        dsql,
        project_id,
        source="external",
        system_id="ext-sched",
        external_ref="ext-appt-1",
    )
    _seed_appointment(dsql, project_id, source="native")
    response = _list_appointments(project_id)
    assert response["statusCode"] == 200
    items = json.loads(response["body"])  # the collection is a bare array
    assert len(items) == 2
    external = next(i for i in items if i.get("sourceExternalRef") == "ext-appt-1")
    assert external["source"] == "external"
    assert external["sourceSystemId"] == "ext-sched"
    native = next(i for i in items if i.get("source") == "native")
    assert "sourceSystemId" not in native  # null omitted (platform convention)
    # The headers count both.
    headers = {k.lower(): v for k, v in response["headers"].items()}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"


def test_unassigned_pm_gets_403_with_no_data(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """The spec's "Unassigned project manager cannot see the external
    appointment" leg — the delivered Cedar fixture passes with **no new
    policy** (D11): a project of an unassigned customer refuses the PM."""

    def work(conn: Any) -> dict[str, Any]:
        return repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other customer project",
            description=None,
        )

    other_project = db.transaction(work, provider=deps.get_provider())
    as_caller(PM)
    project_id = str(other_project["id"])
    _seed_appointment(
        dsql,
        project_id,
        source="external",
        system_id="ext-sched",
        external_ref="ext-appt-1",
    )
    response = _list_appointments(project_id)
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # No item data is disclosed.
    assert "ext-appt-1" not in response["body"]
    assert not publisher.published
