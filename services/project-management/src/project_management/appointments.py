"""The appointment domain logic (design › §1 state machine, D2/D3, ADR-0018 —
task 3.1): the TMF646 lifecycle and the validation rules as **pure**
functions — no I/O, no database, no clock.

The rules (design › §1 "The state machine"):

- **Transitions** (D3): ``initialized → confirmed``; ``confirmed → completed
  | failed``; ``initialized | confirmed → cancelled``. Terminal states
  (``completed`` / ``failed`` / ``cancelled``) reject **any** further patch
  with a 409 ``StateConflict`` — the appointment is unchanged.
- **Reschedule gate** (D2, ADR-0018): the reschedule fields — ``validFor``,
  ``relatedPlace``, ``relatedParty`` — are accepted **only while
  ``initialized``**; on ``confirmed`` a patch touching any of them is a 409
  ``StateConflict`` (cancel-and-rebook is the intended path).
- **Window rule**: ``validFor.end`` after ``validFor.start`` (400
  ``InvalidInput`` naming the offending field; the DDL CHECK constraint is
  the second line of defence).
- **Site rule**: ``siteId`` must belong to the project (400 naming the
  site) — the caller resolves the project's site ids **inside the
  transaction** and passes them in; this module never queries.
- **Closed patchable set** (R3): ``{category, description, validFor,
  relatedParty, relatedPlace, relatedEntity, status}``; a non-patchable key
  (``customerProjectId``, ``siteId``, ``created_by``, …) is a 400 naming
  the key. ``status`` is **not settable on create** — an appointment is
  always created ``initialized`` (the closed ``AppointmentCreate`` model
  enforces it; :func:`validate_create` re-asserts it).
- **Server-side provenance** (R3): the ``transitions`` entry ``{from, to,
  at, by}`` and ``created_by`` are built from the **verified JWT ``sub``**
  — never accepted from a payload (:func:`transition_entry` takes ``by``
  from the caller's verified principal).

The command handlers (task 4.3) call these **inside** the DSQL transaction,
so a whole-transaction OCC retry re-validates against the committed state:
a stale command observes the new state and its transition is rejected as a
permanent 409 outcome, never retried into a double effect.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from datetime import datetime
from typing import Any

from project_management import domain
from project_management.models import AppointmentCreate, AppointmentPatch

__all__ = [
    "APPOINTMENT_PATCHABLE",
    "APPOINTMENT_STATUSES",
    "RESCHEDULE_FIELDS",
    "TERMINAL_APPOINTMENT_STATUSES",
    "appointment_allowed_transitions",
    "created_by",
    "plan_appointment_patch",
    "transition_entry",
    "validate_appointment_transition",
    "validate_create",
    "validate_patch_keys",
    "validate_site_for_project",
    "validate_window",
]

#: The TMF646 lifecycle statuses (contract › Appointment.status).
APPOINTMENT_STATUSES: tuple[str, ...] = (
    "initialized",
    "confirmed",
    "cancelled",
    "completed",
    "failed",
)

#: The terminal statuses (D3 — no further patch of any kind).
TERMINAL_APPOINTMENT_STATUSES = frozenset({"completed", "failed", "cancelled"})

#: The allowed lifecycle transitions (D3): ``initialized → confirmed``;
#: ``confirmed → completed | failed``; ``initialized | confirmed →
#: cancelled``. Terminal states allow nothing.
_APPOINTMENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "initialized": frozenset({"confirmed", "cancelled"}),
    "confirmed": frozenset({"completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

#: The patchable set (design › §1 — closed; every other key, notably the
#: non-patchable scoping keys ``customerProjectId`` / ``siteId`` and
#: ``created_by``, is a 400 naming the key — R3).
APPOINTMENT_PATCHABLE = frozenset(
    {
        "category",
        "description",
        "validFor",
        "relatedParty",
        "relatedPlace",
        "relatedEntity",
        "status",
    }
)

#: The **reschedule** fields (D2/ADR-0018): accepted only while
#: ``initialized``; on ``confirmed`` a patch touching any of them is a 409.
RESCHEDULE_FIELDS = frozenset({"validFor", "relatedPlace", "relatedParty"})


# --------------------------------------------------------------------------
# State machine (D3)
# --------------------------------------------------------------------------


def appointment_allowed_transitions(status: str) -> frozenset[str]:
    """The statuses an appointment may move to from ``status`` (empty when
    the status is terminal or unknown)."""
    return _APPOINTMENT_TRANSITIONS.get(status, frozenset())


def validate_appointment_transition(*, current: str, target: str) -> None:
    """Raise a 409 ``StateConflict`` when ``current → target`` is not allowed
    by the TMF646 lifecycle (the appointment is unchanged — D3). A
    same-status patch is a no-op (not a transition; the caller emits no
    event)."""
    domain.validate_transition(
        current=current,
        target=target,
        machine=_APPOINTMENT_TRANSITIONS,
        resource="appointment",
    )


# --------------------------------------------------------------------------
# Patch planning (D2/D3 — the pure gate the handler runs in-transaction)
# --------------------------------------------------------------------------


def plan_appointment_patch(
    *, current_status: str, patch: AppointmentPatch
) -> str | None:
    """Validate a merge-patch against the appointment's **committed** state
    and return the target status (``None`` when the patch carries no status
    change). Raises:

    - 409 ``StateConflict`` — any patch on a terminal state (D3), or a
      reschedule-field patch on a ``confirmed`` appointment (D2, ADR-0018);
    - 409 ``StateConflict`` — a status transition the TMF646 lifecycle does
      not allow (e.g. ``initialized → completed`` directly).

    The reschedule gate runs **before** the transition gate: a confirmed
    appointment patched with both a reschedule field and a status change is
    refused for the reschedule (the whole patch is rejected — nothing is
    applied). The caller applies the patch **inside the same transaction**
    (a whole-transaction OCC retry re-validates against committed state).
    """
    touched = patch.model_fields_set

    # D3 — terminal states reject ANY further patch.
    if current_status in TERMINAL_APPOINTMENT_STATUSES:
        raise domain.state_conflict(
            f"appointment is {current_status}; a terminal appointment "
            "accepts no further patch"
        )

    # D2 / ADR-0018 — reschedule fields only while initialized.
    if touched & RESCHEDULE_FIELDS and current_status != "initialized":
        raise domain.state_conflict(
            "appointment is confirmed; the time window, place and "
            "participants can only be rescheduled while initialized "
            "(cancel and rebook to change them)"
        )

    # D3 — the status transition, when the patch carries one.
    target = patch.status
    if target is not None:
        validate_appointment_transition(current=current_status, target=target)
        return target
    return None


# --------------------------------------------------------------------------
# Validation rules (create / window / site / patchable keys)
# --------------------------------------------------------------------------


def validate_window(start: datetime, end: datetime) -> None:
    """400 ``InvalidInput`` when the window's end is at or before its start
    (the spec's "Invalid time window is rejected"; the DDL CHECK
    ``valid_for_end > valid_for_start`` is the second line of defence)."""
    if end <= start:
        raise domain.invalid_input(
            "field 'validFor.end' must be after 'validFor.start'"
        )


def validate_create(payload: AppointmentCreate) -> None:
    """The create-time rules: the window rule. ``status`` is **not settable**
    on create (the closed :class:`AppointmentCreate` model has no ``status``
    field — an appointment is always created ``initialized``; this
    re-asserts the invariant for defence in depth). The site rule needs the
    project's site ids — :func:`validate_site_for_project` (the caller
    resolves them inside the transaction)."""
    if "status" in payload.model_fields_set:  # pragma: no cover — closed model
        raise domain.invalid_input("field 'status' is not settable on create")
    validate_window(payload.validFor.start, payload.validFor.end)


def validate_site_for_project(
    site_id: str | None, project_site_ids: AbstractSet[str]
) -> None:
    """400 ``InvalidInput`` naming the site when ``siteId`` does not belong
    to the project (``None`` — no site — is valid). The caller resolves the
    project's site ids **inside the transaction** and passes them in; this
    module never queries (pure)."""
    if site_id is not None and site_id not in project_site_ids:
        raise domain.invalid_input(
            f"field 'siteId' '{site_id}' does not belong to the project"
        )


def validate_patch_keys(body: dict[str, Any]) -> None:
    """400 naming the key for a PATCH carrying a key outside the pinned
    patchable set (R3 — the closed :class:`AppointmentPatch` model rejects
    unknown keys; this names the offender deterministically, the #6
    ``validate_patch_keys`` pattern)."""
    domain.validate_patch_keys(body, APPOINTMENT_PATCHABLE)


# --------------------------------------------------------------------------
# Server-side provenance (R3)
# --------------------------------------------------------------------------


def transition_entry(
    *, from_status: str | None, to_status: str, at: datetime, by: str
) -> dict[str, Any]:
    """The server-side ``transitions`` entry ``{from, to, at, by}`` (D3) —
    ``by`` is the **verified JWT ``sub``** of the acting principal, never
    accepted from a payload (R3). The creation entry carries no ``from``."""
    return domain.transition_entry(
        from_status=from_status, to_status=to_status, at=at, by=by
    )


def created_by(verified_sub: str) -> str:
    """The ``created_by`` value for a new row: the **verified JWT ``sub``**
    of the acting principal — never read from the request body (R3)."""
    return verified_sub
