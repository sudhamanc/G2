"""Unit tests for the appointment command handlers (task 4.3) — the spec
scenarios "Appointment is booked against a project site", "Duplicate booking
is idempotent", "Appointment is rescheduled before confirmation",
"Rescheduling after confirmation is refused", "Appointment is confirmed and
completed", "Appointment is cancelled before completion", "Disallowed
lifecycle transition is rejected", "Invalid time window is rejected" and the
mass-assignment / policy legs (R2/R3/R4/R12)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import appointments, deps, repository
from project_management.config import BASE_PATH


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


@pytest.fixture
def project(dsql: Any) -> dict[str, Any]:
    """A project of the assigned customer (c-1) with one site."""

    def work(conn: Any) -> dict[str, Any]:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        site, _ = repository.find_or_create_site(
            conn,
            project_id=str(row["id"]),
            site_code="site-a",
            site_name="Site A",
            place_ref={"code": "site-a"},
        )
        return {"project": row, "site": site}

    return db.transaction(work, provider=deps.get_provider())


def _create_body(project_id: str, site_id: str | None = None) -> dict[str, Any]:
    return {
        "customerProjectId": project_id,
        "siteId": site_id,
        "category": "siteSurvey",
        "description": "Pre-installation site survey.",
        "validFor": {
            "start": "2027-02-10T09:00:00Z",
            "end": "2027-02-10T11:00:00Z",
        },
        "relatedParty": [
            {"id": "pm-1", "role": "project manager", "name": "Priya Manager"}
        ],
        "relatedPlace": {"id": "site-a", "name": "Site A"},
    }


def _appointments(conn: Any) -> list[dict[str, Any]]:
    return conn.tables.get("project_appointment", [])


# --------------------------------------------------------------------------
# Booking (create)
# --------------------------------------------------------------------------


def test_appointment_is_booked_against_a_project_site(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario: 201 ``initialized`` with participants, place,
    category and window; exactly one AppointmentCreateEvent."""
    as_caller(PM)
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(project["project"]["id"]), str(project["site"]["id"])),
    )
    assert response["statusCode"] == 201
    body = json.loads(response["body"])
    assert body["@type"] == "Appointment"
    assert body["status"] == "initialized"
    assert body["category"] == "siteSurvey"
    assert body["validFor"]["start"] == "2027-02-10T09:00:00+00:00"
    assert body["relatedParty"][0]["role"] == "project manager"
    assert body["relatedPlace"]["name"] == "Site A"
    assert "location" in {k.lower() for k in response["headers"]}
    # created_by is the verified JWT sub (R3) — never client input.
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert rows[0]["created_by"] == PM.subject
    # Exactly one create event, subject = the appointment id.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.project-management.AppointmentCreateEvent"
    assert envelope["subject"] == body["id"]
    assert "orderid" not in envelope


def test_duplicate_booking_is_idempotent(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario: the same Idempotency-Key returns the original
    result and creates no second appointment."""
    as_caller(PM)
    body = _create_body(str(project["project"]["id"]), str(project["site"]["id"]))
    first = _post(
        appointments.create_appointment_handler, f"{BASE_PATH}/appointment", body
    )
    assert first["statusCode"] == 201
    second = _post(
        appointments.create_appointment_handler, f"{BASE_PATH}/appointment", body
    )
    assert second["statusCode"] == 201
    assert second["body"] == first["body"]
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert len(publisher.published) == 1


def test_create_without_idempotency_key_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    as_caller(PM)
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(project["project"]["id"])),
        key=None,
    )
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["reason"] == "MissingIdempotencyKey"
    assert publisher.published == []


def test_invalid_time_window_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    as_caller(PM)
    body = _create_body(str(project["project"]["id"]))
    body["validFor"] = {"start": "2027-02-10T11:00:00Z", "end": "2027-02-10T09:00:00Z"}
    response = _post(
        appointments.create_appointment_handler, f"{BASE_PATH}/appointment", body
    )
    assert response["statusCode"] == 400
    assert "validFor" in json.loads(response["body"])["message"]
    assert publisher.published == []


def test_site_not_belonging_to_project_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    as_caller(PM)
    body = _create_body(str(project["project"]["id"]), str(uuid.uuid4()))
    response = _post(
        appointments.create_appointment_handler, f"{BASE_PATH}/appointment", body
    )
    assert response["statusCode"] == 400
    assert "siteId" in json.loads(response["body"])["message"]
    assert publisher.published == []


def test_create_for_unassigned_customer_is_refused(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """R2: the per-item manageProjectData decision on the project's customer
    — deny → 403, nothing written, no event."""
    # An existing project of the UNASSIGNED customer (seeded as admin).
    as_caller(ADMIN)
    other_project = db.transaction(
        lambda conn: repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        ),
        provider=deps.get_provider(),
    )
    as_caller(PM)
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(other_project["id"])),
    )
    assert response["statusCode"] == 403
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows == []
    assert publisher.published == []


def test_policy_unavailable_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """R2: VP unavailable → 503 PolicyServiceUnavailable, nothing written."""
    from conftest import FakePolicyClient

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    as_caller(PM)
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(project["project"]["id"])),
    )
    assert response["statusCode"] == 503
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows == []


# --------------------------------------------------------------------------
# Lifecycle (patch)
# --------------------------------------------------------------------------


def _book(as_caller: Any, project: Any, key: str = "k-book") -> str:
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(project["project"]["id"]), str(project["site"]["id"])),
        key=key,
    )
    assert response["statusCode"] == 201
    return str(json.loads(response["body"])["id"])


def test_appointment_is_rescheduled_before_confirmation(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario: 200 while ``initialized``, state unchanged, and no
    event (a reschedule is not a state change)."""
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    published_before = len(publisher.published)
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"validFor": {"start": "2027-02-12T09:00:00Z", "end": "2027-02-12T11:00:00Z"}},
        key="k-resched",
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["status"] == "initialized"
    assert body["validFor"]["start"] == "2027-02-12T09:00:00+00:00"
    assert len(publisher.published) == published_before  # no new event


def test_rescheduling_after_confirmation_is_refused(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario (ADR-0018): 409 on a confirmed appointment, the
    window unchanged, and nothing published."""
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    confirmed = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "confirmed"},
        key="k-confirm",
    )
    assert confirmed["statusCode"] == 200
    published_after_confirm = len(publisher.published)

    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"validFor": {"start": "2027-03-01T09:00:00Z", "end": "2027-03-01T11:00:00Z"}},
        key="k-resched-late",
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["reason"] == "StateConflict"
    # The window is unchanged.
    rows = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    assert rows is not None
    assert str(rows["valid_for_start"]) == "2027-02-10 09:00:00+00:00"
    assert len(publisher.published) == published_after_confirm


def test_appointment_is_confirmed_and_completed(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario: both transitions recorded with timestamps."""
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    confirmed = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "confirmed"},
        key="k-confirm",
    )
    assert confirmed["statusCode"] == 200
    completed = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "completed"},
        key="k-complete",
    )
    assert completed["statusCode"] == 200
    body = json.loads(completed["body"])
    assert body["status"] == "completed"
    transitions = body["transitions"]
    assert [t["to"] for t in transitions] == ["initialized", "confirmed", "completed"]
    assert all(t["at"] for t in transitions)
    assert all(t["by"] == PM.subject for t in transitions)
    rows = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    assert rows is not None
    assert rows["confirmed_at"] is not None
    assert rows["completed_at"] is not None


def test_appointment_is_cancelled_before_completion(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "cancelled"},
        key="k-cancel",
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["status"] == "cancelled"
    rows = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    assert rows is not None
    assert rows["cancelled_at"] is not None


def test_disallowed_lifecycle_transition_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """The spec scenario: ``initialized → completed`` directly is a 409; the
    appointment is unchanged and nothing publishes."""
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    published_before = len(publisher.published)
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "completed"},
        key="k-skip",
    )
    assert response["statusCode"] == 409
    rows = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    assert rows is not None
    assert rows["status"] == "initialized"
    assert len(publisher.published) == published_before


def test_terminal_state_rejects_any_patch(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    for status, key in (("confirmed", "k-c"), ("completed", "k-d")):
        response = _patch(
            appointments.patch_appointment_handler,
            f"{BASE_PATH}/appointment/{appointment_id}",
            {"status": status},
            key=key,
        )
        assert response["statusCode"] == 200
    # Terminal now — any patch is a 409.
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"description": "too late"},
        key="k-late",
    )
    assert response["statusCode"] == 409


def test_mass_assignment_on_patch_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any, project: Any
) -> None:
    """R3: a PATCH carrying ``customerProjectId``/``siteId``/``created_by``
    is a 400 naming the key; the values are unchanged."""
    as_caller(PM)
    appointment_id = _book(as_caller, project)
    for key_name in ("customerProjectId", "siteId", "created_by"):
        response = _patch(
            appointments.patch_appointment_handler,
            f"{BASE_PATH}/appointment/{appointment_id}",
            {key_name: "evil"},
            key=f"k-ma-{key_name}",
        )
        assert response["statusCode"] == 400, key_name
        assert key_name in json.loads(response["body"])["message"]
    rows = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    assert rows is not None
    assert str(rows["customer_project_id"]) == str(project["project"]["id"])
    assert rows["created_by"] == PM.subject


def test_patch_for_unassigned_customer_is_refused(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    """R2: patching another customer's appointment is a 403 with no data."""
    # Book an appointment for the UNASSIGNED customer as an admin.
    as_caller(ADMIN)
    other_project = db.transaction(
        lambda conn: repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        ),
        provider=deps.get_provider(),
    )
    response = _post(
        appointments.create_appointment_handler,
        f"{BASE_PATH}/appointment",
        _create_body(str(other_project["id"])),
        key="k-other",
    )
    assert response["statusCode"] == 201
    appointment_id = json.loads(response["body"])["id"]

    as_caller(PM)
    patch_response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{appointment_id}",
        {"status": "confirmed"},
        key="k-patch-other",
    )
    assert patch_response["statusCode"] == 403
    assert appointment_id not in patch_response["body"]


def test_unknown_appointment_is_404(
    as_caller: Any, vp: Any, dsql: Any, publisher: Any
) -> None:
    as_caller(PM)
    response = _patch(
        appointments.patch_appointment_handler,
        f"{BASE_PATH}/appointment/{uuid.uuid4()}",
        {"status": "confirmed"},
    )
    assert response["statusCode"] == 404
