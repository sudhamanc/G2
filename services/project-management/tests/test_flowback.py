"""The flowback transition policy tests (add-appointment-flowback, task 5.1;
design › Handlers › 3). Every row of the states × notification transition
table and every closed reason code — with **no I/O** (the module is pure)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from project_management import flowback

START = datetime(2027, 2, 10, 9, 0, tzinfo=UTC)
END = datetime(2027, 2, 10, 11, 0, tzinfo=UTC)
NEW_START = datetime(2027, 2, 12, 9, 0, tzinfo=UTC)
NEW_END = datetime(2027, 2, 12, 11, 0, tzinfo=UTC)


def _notification(
    *,
    state: str | None = None,
    start: datetime | None = START,
    end: datetime | None = END,
    place: dict | None = None,
    party: list[dict] | None = None,
    event_kind: str = "create",
) -> flowback.FlowbackNotification:
    return flowback.FlowbackNotification(
        event_kind=event_kind,
        external_ref="ext-appt-1",
        notification_id="notif-1",
        project_ref="proj-1",
        site_ref="site-a",
        category="siteSurvey",
        description=None,
        valid_for_start=start,
        valid_for_end=end,
        state=state,
        related_party=party or [],
        related_place=place,
    )


def _record(status: str) -> flowback.RecordState:
    return flowback.RecordState(
        status=status,
        valid_for_start=START,
        valid_for_end=END,
        related_party=[{"id": "eng-1", "role": "field engineer"}],
        related_place={"id": "site-a", "name": "Site A"},
    )


# --------------------------------------------------------------------------
# No record — the create rule (D7)
# --------------------------------------------------------------------------


def test_create_without_record_applies_with_default_initial_state() -> None:
    outcome = flowback.apply_notification(None, _notification())
    assert outcome.kind == "apply-create"
    assert outcome.initial_status == "initialized"


def test_create_signalling_confirmed_is_accepted() -> None:
    """The external tool legitimately books confirmed visits."""
    outcome = flowback.apply_notification(None, _notification(state="confirmed"))
    assert outcome.kind == "apply-create"
    assert outcome.initial_status == "confirmed"


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_create_with_any_other_initial_state_is_rejected(state: str) -> None:
    """An appointment is never created in a terminal state."""
    outcome = flowback.apply_notification(None, _notification(state=state))
    assert outcome.kind == "reject"
    assert outcome.reason_code == "initial-state-not-allowed"
    assert outcome.reason_message  # non-empty (the audit row's column)


def test_create_without_a_window_is_payload_invalid() -> None:
    """Defense in depth — the hub's closed model guarantees the window; a
    gap here is the payload-invalid rejection."""
    outcome = flowback.apply_notification(None, _notification(start=None, end=None))
    assert outcome.kind == "reject"
    assert outcome.reason_code == "payload-invalid"


def test_create_with_an_inverted_window_is_payload_invalid() -> None:
    outcome = flowback.apply_notification(None, _notification(start=END, end=START))
    assert outcome.kind == "reject"
    assert outcome.reason_code == "payload-invalid"


# --------------------------------------------------------------------------
# initialized — forward-only transitions; reschedules apply
# --------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["confirmed", "cancelled", "completed", "failed"])
def test_initialized_forward_transitions_apply(target: str) -> None:
    """The design table's parenthetical: from ``initialized`` the four
    non-initialized states are forward-only transitions → apply."""
    outcome = flowback.apply_notification(
        _record("initialized"), _notification(state=target, start=None, end=None)
    )
    assert outcome.kind == "apply-state-change"
    assert outcome.target_status == target


def test_initialized_same_state_is_a_no_op() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"), _notification(state="initialized", start=None, end=None)
    )
    assert outcome.kind == "no-op"


def test_initialized_reschedule_applies() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"),
        _notification(start=NEW_START, end=NEW_END, event_kind="update"),
    )
    assert outcome.kind == "apply-reschedule"


def test_initialized_reschedule_equal_to_committed_is_a_no_op() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"), _notification(event_kind="update")
    )
    assert outcome.kind == "no-op"


def test_initialized_reschedule_with_an_inverted_window_is_payload_invalid() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"),
        _notification(start=END, end=START, event_kind="update"),
    )
    assert outcome.kind == "reject"
    assert outcome.reason_code == "payload-invalid"


def test_initialized_place_change_applies() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"),
        _notification(
            start=None,
            end=None,
            place={"id": "site-b", "name": "Site B"},
            event_kind="update",
        ),
    )
    assert outcome.kind == "apply-reschedule"


def test_initialized_participants_change_applies() -> None:
    outcome = flowback.apply_notification(
        _record("initialized"),
        _notification(
            start=None,
            end=None,
            party=[{"id": "eng-2", "role": "field engineer"}],
            event_kind="update",
        ),
    )
    assert outcome.kind == "apply-reschedule"


# --------------------------------------------------------------------------
# confirmed — the D7 bound: reschedules apply; backward is refused
# --------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["completed", "failed", "cancelled"])
def test_confirmed_forward_transitions_apply(target: str) -> None:
    outcome = flowback.apply_notification(
        _record("confirmed"), _notification(state=target, start=None, end=None)
    )
    assert outcome.kind == "apply-state-change"
    assert outcome.target_status == target


def test_confirmed_backward_transition_is_refused() -> None:
    """The spec's "Backward state transition is refused and recorded" leg
    (confirmed → initialized is backward)."""
    outcome = flowback.apply_notification(
        _record("confirmed"), _notification(state="initialized", start=None, end=None)
    )
    assert outcome.kind == "reject"
    assert outcome.reason_code == "state-transition-not-allowed"
    assert outcome.reason_message


def test_confirmed_same_state_is_a_no_op() -> None:
    outcome = flowback.apply_notification(
        _record("confirmed"), _notification(state="confirmed", start=None, end=None)
    )
    assert outcome.kind == "no-op"


def test_confirmed_reschedule_applies_the_d7_bound() -> None:
    """The spec's confirmed-reschedule scenario: the external system may
    reschedule a confirmed appointment (the native ADR-0018 rule stays
    untouched for native records)."""
    outcome = flowback.apply_notification(
        _record("confirmed"),
        _notification(start=NEW_START, end=NEW_END, event_kind="update"),
    )
    assert outcome.kind == "apply-reschedule"


# --------------------------------------------------------------------------
# terminal — no resurrection; terminal reschedules refused
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("target", ["initialized", "confirmed", "completed"])
def test_terminal_state_signals_are_refused_or_no_op(status: str, target: str) -> None:
    """Any state signal that would change a terminal record's state is
    refused (no resurrection); the same state is an idempotent re-application
    (no-op, not a rejection)."""
    outcome = flowback.apply_notification(
        _record(status), _notification(state=target, start=None, end=None)
    )
    if target == status:
        assert outcome.kind == "no-op"
    else:
        assert outcome.kind == "reject"
        assert outcome.reason_code == "state-transition-not-allowed"


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_reschedule_is_refused(status: str) -> None:
    """D7's bounded reading: a reschedule for a terminal record is refused
    (matches the native terminal-state behavior)."""
    outcome = flowback.apply_notification(
        _record(status),
        _notification(start=NEW_START, end=NEW_END, event_kind="update"),
    )
    assert outcome.kind == "reject"
    assert outcome.reason_code == "terminal-reschedule-not-allowed"
    assert outcome.reason_message


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_create_redelivery_is_a_no_op(status: str) -> None:
    """A re-delivered create for an existing (terminal) record takes the
    no-op branch (match-first, create-else-update — D6)."""
    outcome = flowback.apply_notification(_record(status), _notification())
    assert outcome.kind == "no-op"


# --------------------------------------------------------------------------
# The closed reason set + the consumer-side reasons
# --------------------------------------------------------------------------


def test_closed_reason_codes_are_exported() -> None:
    assert flowback.REASON_PROJECT_UNRESOLVABLE == "project-unresolvable"
    assert flowback.REASON_SITE_UNRESOLVABLE == "site-unresolvable"
    assert flowback.reason_project_unresolvable() == "project-unresolvable"
    assert flowback.reason_site_unresolvable() == "site-unresolvable"


def test_every_rejection_carries_a_non_empty_code_and_message() -> None:
    """The audit row's columns are non-empty on every rejection (D10's
    TMF-``Error``-shaped outcome)."""
    rejections = [
        flowback.apply_notification(None, _notification(state="completed")),
        flowback.apply_notification(None, _notification(start=None, end=None)),
        flowback.apply_notification(
            _record("confirmed"),
            _notification(state="initialized", start=None, end=None),
        ),
        flowback.apply_notification(
            _record("completed"),
            _notification(state="confirmed", start=None, end=None),
        ),
        flowback.apply_notification(
            _record("completed"),
            _notification(start=NEW_START, end=NEW_END, event_kind="update"),
        ),
    ]
    for outcome in rejections:
        assert outcome.kind == "reject"
        assert outcome.reason_code
        assert outcome.reason_message
