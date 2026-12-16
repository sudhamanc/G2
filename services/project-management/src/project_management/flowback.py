"""The flowback transition policy (add-appointment-flowback, design ›
Handlers › 3; D7) — a **pure** module: no I/O, no database, no clock.

``apply_notification(record_state, notification) -> outcome`` is the states ×
notification transition table the ingestion transaction runs against the row
as re-read at retry time (the OCC-retry interaction: ``db.transaction``
re-executes the whole function on ``40001``/``OC000``, so a concurrent
application of the same fact converges — the second run takes the no-op
branch — and a stale notification's rejection is re-derived from the
committed state: permanent, acked, never retried).

The table (design › Handlers › 3):

| Record state | Create notification | State signal | Reschedule fields |
|---|---|---|---|
| *(no record)* | **apply** — insert (initial state per the rule below) + ``AppointmentCreateEvent`` | a state signal for an unknown record is a create-with-state: ``initialized`` accepted, ``confirmed`` accepted when signalled, **any other initial state rejected** ``initial-state-not-allowed`` | n/a |
| ``initialized`` | no-op duplicate | forward-only transitions of the TMF646 machine (``confirmed``, ``cancelled``, ``completed``, ``failed``) → **apply** + ``AppointmentStateChangeEvent``; backward → **reject** ``state-transition-not-allowed``; same-state → **no-op** | **apply** (window end > start re-validated); publishes nothing (D9) |
| ``confirmed`` | no-op duplicate | ``completed`` / ``failed`` / ``cancelled`` → **apply** + event; ``initialized`` → **reject** ``state-transition-not-allowed`` (backward); ``confirmed`` → **no-op** | **apply** — the D7 bound: reschedules apply while ``initialized`` **or** ``confirmed`` |
| terminal (``completed``/``failed``/``cancelled``) | no-op duplicate | any state signal that would change the state → **reject** ``state-transition-not-allowed`` (no resurrection); same-state → **no-op** (idempotent re-application, not a rejection) | **reject** ``terminal-reschedule-not-allowed`` (D7's bounded reading) |

Pinned readings (design › Handlers › 3):

- **Create-notification initial state:** the default is ``initialized``; a
  create notification signalling ``confirmed`` is accepted (the external tool
  legitimately books confirmed visits); **any other initial state is
  rejected** ``initial-state-not-allowed`` (an appointment is never created
  in a terminal state).
- **No-op case:** a notification whose state equals the record's current
  state and whose reschedule fields are absent or equal to the committed
  values changes nothing, writes no transition entry, publishes nothing and
  is **not** a rejection (an idempotent re-application). A re-delivered
  create for an existing record takes this branch (match-first,
  create-else-update — D6).
- **State signal precedence:** a notification carrying a state signal takes
  the state path; reschedule fields ride only when no state is signalled
  (the design table's columns are independent; the bounded reading applies
  state changes alone when both are present).
- **Rejection reasons (closed set):** ``project-unresolvable``,
  ``site-unresolvable`` (resolved by the consumer before the policy),
  ``initial-state-not-allowed``, ``state-transition-not-allowed``,
  ``terminal-reschedule-not-allowed``, ``payload-invalid`` (the closed
  Pydantic model fails on the PM side — defense in depth, should never
  occur; also used for a reschedule whose window fails re-validation).
  Every rejection: record UNCHANGED, audit row appended in the same
  transaction as the (non-)change, structured log with ``correlation_id``,
  **no event published**.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

__all__ = [
    "FLOWBACK_STATUSES",
    "TERMINAL_FLOWBACK_STATUSES",
    "FlowbackNotification",
    "FlowbackOutcome",
    "RecordState",
    "apply_notification",
    "reason_project_unresolvable",
    "reason_site_unresolvable",
]

#: The TMF646 lifecycle statuses the flowback policy spans (the forward-only
#: machine; the native ADR-0018 rule stays untouched for native records).
FLOWBACK_STATUSES: tuple[str, ...] = (
    "initialized",
    "confirmed",
    "cancelled",
    "completed",
    "failed",
)

#: The terminal statuses (no resurrection; the delivered terminal-state
#: behavior).
TERMINAL_FLOWBACK_STATUSES = frozenset({"completed", "failed", "cancelled"})

#: The forward-only transition targets per state (the flowback machine — D7:
#: the external system owns its own calendar, so it may report a visit
#: completed even while the record is ``initialized``; backward transitions
#: are never allowed).
_FLOWBACK_TRANSITIONS: dict[str, frozenset[str]] = {
    "initialized": frozenset({"confirmed", "cancelled", "completed", "failed"}),
    "confirmed": frozenset({"completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

#: The initial states a create notification may carry (D7's create rule).
_ALLOWED_INITIAL_STATUSES = frozenset({"initialized", "confirmed"})

# The closed reason-code set (design › Handlers › 3).
_REASON_INITIAL_STATE = "initial-state-not-allowed"
_REASON_STATE_TRANSITION = "state-transition-not-allowed"
_REASON_TERMINAL_RESCHEDULE = "terminal-reschedule-not-allowed"
_REASON_PAYLOAD_INVALID = "payload-invalid"
REASON_PROJECT_UNRESOLVABLE = "project-unresolvable"
REASON_SITE_UNRESOLVABLE = "site-unresolvable"


def reason_project_unresolvable() -> str:
    """The closed reason code for an unresolvable ``projectRef`` (the
    consumer's resolution step — re-exported for the audit writers)."""
    return REASON_PROJECT_UNRESOLVABLE


def reason_site_unresolvable() -> str:
    """The closed reason code for a ``siteRef`` that does not belong to the
    project (the consumer's resolution step)."""
    return REASON_SITE_UNRESOLVABLE


@dataclass(frozen=True)
class FlowbackNotification:
    """The mapped notification the policy consumes (the hub event's
    ``data.event`` body, validated by the consumer's closed model)."""

    event_kind: str  # "create" | "update"
    external_ref: str
    notification_id: str
    project_ref: str
    site_ref: str | None
    category: str | None
    description: str | None
    valid_for_start: datetime | None
    valid_for_end: datetime | None
    state: str | None  # the TMF646 status when the notification signals one
    related_party: list[dict[str, Any]]
    related_place: dict[str, Any] | None


@dataclass(frozen=True)
class RecordState:
    """The committed record state the policy validates against (re-read at
    OCC-retry time — the policy never queries)."""

    status: str
    valid_for_start: datetime
    valid_for_end: datetime
    related_party: list[dict[str, Any]]
    related_place: dict[str, Any]


@dataclass(frozen=True)
class FlowbackOutcome:
    """The policy's decision. ``kind`` is one of ``apply-create``,
    ``apply-state-change``, ``apply-reschedule``, ``no-op``, ``reject``;
    ``reason_code``/``reason_message`` carry the TMF-``Error``-shaped outcome
    on a rejection (non-empty, the audit row's columns)."""

    kind: str
    reason_code: str | None = None
    reason_message: str | None = None
    #: The initial status for ``apply-create`` (D7's create rule).
    initial_status: str | None = None
    #: The target status for ``apply-state-change``.
    target_status: str | None = None


def _reject(reason_code: str, message: str) -> FlowbackOutcome:
    return FlowbackOutcome(
        kind="reject", reason_code=reason_code, reason_message=message
    )


def _reschedule_present(notification: FlowbackNotification) -> bool:
    return (
        notification.valid_for_start is not None
        or notification.valid_for_end is not None
        or notification.related_place is not None
        or bool(notification.related_party)
    )


def _reschedule_changed(
    record: RecordState, notification: FlowbackNotification
) -> bool:
    """True when at least one reschedule field differs from the committed
    values (the no-op case: absent or equal → nothing changes)."""
    window_changed = notification.valid_for_start is not None and (
        notification.valid_for_start != record.valid_for_start
        or notification.valid_for_end != record.valid_for_end
    )
    place_changed = (
        notification.related_place is not None
        and notification.related_place != record.related_place
    )
    party_changed = bool(
        notification.related_party
        and notification.related_party != record.related_party
    )
    return window_changed or place_changed or party_changed


def apply_notification(
    record_state: RecordState | None, notification: FlowbackNotification
) -> FlowbackOutcome:
    """The states × notification transition table (design › Handlers › 3).
    Pure — the caller runs it inside the ingestion transaction against the
    row as re-read at retry time."""
    # -- No record: a create (or a state signal for an unknown record is a
    # create-with-state). --------------------------------------------------
    if record_state is None:
        initial = notification.state or "initialized"
        if initial not in _ALLOWED_INITIAL_STATUSES:
            return _reject(
                _REASON_INITIAL_STATE,
                f"a create notification may not create the appointment in "
                f"state '{initial}' (only 'initialized' or 'confirmed')",
            )
        if notification.valid_for_start is None or notification.valid_for_end is None:
            # Defense in depth — the hub's closed model guarantees the window
            # on a create; a gap here is a payload-invalid rejection.
            return _reject(
                _REASON_PAYLOAD_INVALID,
                "a create notification requires the time window",
            )
        if notification.valid_for_start >= notification.valid_for_end:
            return _reject(
                _REASON_PAYLOAD_INVALID,
                "the notification's time window end is not after its start",
            )
        return FlowbackOutcome(kind="apply-create", initial_status=initial)

    current = record_state.status

    # -- State signal (takes precedence over reschedule fields). ----------
    if notification.state is not None:
        if notification.state == current:
            # Same state: an idempotent re-application — not a rejection
            # (including a terminal record: no resurrection, no double effect).
            return FlowbackOutcome(kind="no-op")
        if current in TERMINAL_FLOWBACK_STATUSES:
            return _reject(
                _REASON_STATE_TRANSITION,
                f"appointment is {current}; a terminal appointment accepts no "
                f"state change (no resurrection)",
            )
        if notification.state in _FLOWBACK_TRANSITIONS.get(current, frozenset()):
            return FlowbackOutcome(
                kind="apply-state-change", target_status=notification.state
            )
        return _reject(
            _REASON_STATE_TRANSITION,
            f"transition '{current}' → '{notification.state}' is not a "
            "forward-only TMF646 transition",
        )

    # -- A create notification for an existing record (match-first branch):
    # the no-op duplicate case (D6). A create always carries its window, so
    # this check precedes the reschedule path — the window of a re-delivered
    # create is not a reschedule. -------------------------------------------
    if notification.event_kind == "create":
        return FlowbackOutcome(kind="no-op")

    # -- Reschedule fields (D7: while initialized or confirmed). ----------
    if _reschedule_present(notification):
        if current in TERMINAL_FLOWBACK_STATUSES:
            return _reject(
                _REASON_TERMINAL_RESCHEDULE,
                f"appointment is {current}; a terminal appointment accepts no "
                "reschedule",
            )
        if (
            notification.valid_for_start is not None
            or notification.valid_for_end is not None
        ) and (
            notification.valid_for_start is None
            or notification.valid_for_end is None
            or notification.valid_for_start >= notification.valid_for_end
        ):
            return _reject(
                _REASON_PAYLOAD_INVALID,
                "the reschedule's time window end must be after its start",
            )
        if not _reschedule_changed(record_state, notification):
            # Absent or equal to the committed values: nothing changes.
            return FlowbackOutcome(kind="no-op")
        return FlowbackOutcome(kind="apply-reschedule")

    # -- An update notification without any change carrier: nothing to do. --
    return FlowbackOutcome(kind="no-op")
