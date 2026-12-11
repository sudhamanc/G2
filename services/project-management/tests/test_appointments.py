"""Unit tests for the appointment domain logic (task 3.1 — design › §1 state
machine, D2/D3, ADR-0018; threat-model R3/R4).

Every allowed and every rejected transition, the reschedule-only-while-
``initialized`` rule, the terminal-state rejection, the window rule, the
site rule, the non-patchable-key 400s and the server-side provenance of the
``transitions`` entry / ``created_by`` (the verified JWT ``sub``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import ValidationError

from project_management import appointments
from project_management.models import AppointmentCreate, AppointmentPatch

START = datetime(2027, 2, 10, 9, 0, tzinfo=UTC)
END = datetime(2027, 2, 10, 11, 0, tzinfo=UTC)
AT = datetime(2027, 2, 11, 8, 0, tzinfo=UTC)


def _create(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "customerProjectId": "proj-1",
        "validFor": {"start": START.isoformat(), "end": END.isoformat()},
    }
    payload.update(overrides)
    return payload


def _patch(**fields: object) -> AppointmentPatch:
    return AppointmentPatch.model_validate(fields)


# --------------------------------------------------------------------------
# The TMF646 state machine — every allowed transition (D3)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("initialized", "confirmed"),
        ("confirmed", "completed"),
        ("confirmed", "failed"),
        ("initialized", "cancelled"),
        ("confirmed", "cancelled"),
    ],
)
def test_allowed_transitions(current: str, target: str) -> None:
    appointments.validate_appointment_transition(current=current, target=target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        # The spec's "Disallowed lifecycle transition is rejected": a direct
        # forward skip.
        ("initialized", "completed"),
        ("initialized", "failed"),
        # Backwards is never allowed.
        ("confirmed", "initialized"),
        ("completed", "initialized"),
        ("completed", "confirmed"),
        # Terminal states allow nothing (D3).
        ("completed", "cancelled"),
        ("failed", "cancelled"),
        ("cancelled", "confirmed"),
        # Unknown statuses allow nothing.
        ("bogus", "confirmed"),
        ("initialized", "bogus"),
    ],
)
def test_rejected_transitions_raise_409(current: str, target: str) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        appointments.validate_appointment_transition(current=current, target=target)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "StateConflict"
    assert exc_info.value.code == "409"


def test_same_status_is_a_no_op() -> None:
    """A same-status patch is not a transition (the caller emits no event)."""
    appointments.validate_appointment_transition(
        current="confirmed", target="confirmed"
    )
    appointments.validate_appointment_transition(
        current="initialized", target="initialized"
    )


def test_allowed_transitions_table() -> None:
    assert appointments.appointment_allowed_transitions("initialized") == frozenset(
        {"confirmed", "cancelled"}
    )
    assert appointments.appointment_allowed_transitions("confirmed") == frozenset(
        {"completed", "failed", "cancelled"}
    )
    for terminal in appointments.TERMINAL_APPOINTMENT_STATUSES:
        assert appointments.appointment_allowed_transitions(terminal) == frozenset()


# --------------------------------------------------------------------------
# Patch planning (D2/D3)
# --------------------------------------------------------------------------


def test_patch_reschedule_while_initialized_allowed() -> None:
    """The spec's "Appointment is rescheduled before confirmation": a window
    patch on an initialized appointment is accepted, state unchanged."""
    patch = _patch(validFor={"start": START.isoformat(), "end": END.isoformat()})
    assert (
        appointments.plan_appointment_patch(current_status="initialized", patch=patch)
        is None
    )


@pytest.mark.parametrize("field", ["validFor", "relatedPlace", "relatedParty"])
def test_patch_reschedule_after_confirmation_refused(field: str) -> None:
    """The spec's "Rescheduling after confirmation is refused" (ADR-0018):
    a reschedule-field patch on a confirmed appointment is a 409
    StateConflict — the appointment is unchanged."""
    if field == "validFor":
        patch = _patch(**{field: {"start": START.isoformat(), "end": END.isoformat()}})
    elif field == "relatedPlace":
        patch = _patch(**{field: {"name": "Site B"}})
    else:
        patch = _patch(**{field: [{"id": "pm-1", "role": "project manager"}]})
    with pytest.raises(TmfApiError) as exc_info:
        appointments.plan_appointment_patch(current_status="confirmed", patch=patch)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert exc_info.value.reason == "StateConflict"


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_patch_on_terminal_state_refused(terminal: str) -> None:
    """D3: terminal states reject ANY further patch with 409 — even a
    status-only patch, even a non-reschedule field."""
    for patch in (
        _patch(status=terminal),
        _patch(category="x"),
        _patch(),  # an empty patch is still a patch on a terminal state
    ):
        with pytest.raises(TmfApiError) as exc_info:
            appointments.plan_appointment_patch(current_status=terminal, patch=patch)
        assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_patch_status_transition_allowed() -> None:
    """The spec's "Appointment is confirmed and completed": the patch carries
    the target status; the plan returns it (the handler applies it in the
    transaction and appends the transitions entry)."""
    patch = _patch(status="confirmed")
    assert (
        appointments.plan_appointment_patch(current_status="initialized", patch=patch)
        == "confirmed"
    )
    patch = _patch(status="completed")
    assert (
        appointments.plan_appointment_patch(current_status="confirmed", patch=patch)
        == "completed"
    )


def test_patch_disallowed_transition_refused() -> None:
    """The spec's "Disallowed lifecycle transition is rejected": a patch
    moving initialized → completed directly is a 409."""
    patch = _patch(status="completed")
    with pytest.raises(TmfApiError) as exc_info:
        appointments.plan_appointment_patch(current_status="initialized", patch=patch)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_patch_non_reschedule_fields_allowed_on_confirmed() -> None:
    """Only the reschedule fields are gated: category/description/
    relatedEntity remain patchable on a confirmed appointment."""
    patch = _patch(category="siteSurvey", description="updated")
    assert (
        appointments.plan_appointment_patch(current_status="confirmed", patch=patch)
        is None
    )


def test_reschedule_gate_runs_before_transition_gate() -> None:
    """A confirmed appointment patched with BOTH a reschedule field and a
    status change is refused for the reschedule (the whole patch is
    rejected — nothing is applied)."""
    patch = _patch(
        validFor={"start": START.isoformat(), "end": END.isoformat()},
        status="completed",
    )
    with pytest.raises(TmfApiError) as exc_info:
        appointments.plan_appointment_patch(current_status="confirmed", patch=patch)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


# --------------------------------------------------------------------------
# Window rule (the spec's "Invalid time window is rejected")
# --------------------------------------------------------------------------


def test_window_end_after_start_ok() -> None:
    appointments.validate_window(START, END)


@pytest.mark.parametrize("delta_hours", [0, -1, -24])
def test_window_end_at_or_before_start_rejected(delta_hours: int) -> None:
    bad_end = START + timedelta(hours=delta_hours)
    with pytest.raises(TmfApiError) as exc_info:
        appointments.validate_window(START, bad_end)
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidInput"
    assert "validFor.end" in (exc_info.value.message or "")


def test_validate_create_checks_window() -> None:
    payload = AppointmentCreate.model_validate(_create())
    appointments.validate_create(payload)

    bad = AppointmentCreate.model_validate(
        _create(validFor={"start": END.isoformat(), "end": START.isoformat()})
    )
    with pytest.raises(TmfApiError) as exc_info:
        appointments.validate_create(bad)
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_status_not_settable_on_create() -> None:
    """The closed create model has no ``status`` field — an appointment is
    always created ``initialized`` (R3/D3)."""
    with pytest.raises(ValidationError):
        AppointmentCreate.model_validate(_create(status="confirmed"))


# --------------------------------------------------------------------------
# Site rule
# --------------------------------------------------------------------------


def test_site_must_belong_to_the_project() -> None:
    appointments.validate_site_for_project("site-a", {"site-a", "site-b"})
    appointments.validate_site_for_project(None, {"site-a"})  # no site is valid
    with pytest.raises(TmfApiError) as exc_info:
        appointments.validate_site_for_project("site-z", {"site-a", "site-b"})
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert "site-z" in (exc_info.value.message or "")


# --------------------------------------------------------------------------
# Closed patchable set (R3 — non-patchable keys are a 400 naming the key)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["customerProjectId", "siteId", "created_by", "id"])
def test_non_patchable_key_rejected_naming_the_key(key: str) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        appointments.validate_patch_keys({key: "x"})
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert key in (exc_info.value.message or "")


def test_patchable_keys_accepted() -> None:
    appointments.validate_patch_keys(
        {
            "category": "x",
            "description": "y",
            "validFor": {},
            "relatedParty": [],
            "relatedPlace": {},
            "relatedEntity": [],
            "status": "confirmed",
        }
    )


# --------------------------------------------------------------------------
# Server-side provenance (R3 — the verified JWT sub, never the payload)
# --------------------------------------------------------------------------


def test_transition_entry_built_from_verified_principal() -> None:
    entry = appointments.transition_entry(
        from_status="initialized", to_status="confirmed", at=AT, by="sub-123"
    )
    assert entry == {
        "from": "initialized",
        "to": "confirmed",
        "at": AT.isoformat(),
        "by": "sub-123",
    }


def test_creation_transition_entry_has_no_from() -> None:
    entry = appointments.transition_entry(
        from_status=None, to_status="initialized", at=AT, by="sub-123"
    )
    assert "from" not in entry
    assert entry["to"] == "initialized"


def test_created_by_is_the_verified_sub() -> None:
    """R3: ``created_by`` is derived from the verified JWT ``sub`` — the
    function takes the verified principal, never a payload value."""
    assert appointments.created_by("sub-123") == "sub-123"
