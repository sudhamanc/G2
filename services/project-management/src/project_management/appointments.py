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

The handlers themselves (``create_appointment`` / ``patch_appointment``)
live at the bottom of this module and are the **one domain service** both
entry paths use (design D6): the REST router wraps them in ``tmf_handler``
with ``IdempotencySpec(required=True)``, and the async command consumer
(:mod:`project_management.commands`) invokes the same functions through the
shared ``IdempotencyGateway``.
"""

from __future__ import annotations

import uuid
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.observability import setup_observability
from galaxy_common.policy import authorize
from pydantic import ValidationError

from project_management import deps, domain, events, reads, repository
from project_management.config import BASE_PATH, auth_config
from project_management.models import AppointmentCreate, AppointmentPatch

__all__ = [
    "APPOINTMENT_PATCHABLE",
    "APPOINTMENT_STATUSES",
    "RESCHEDULE_FIELDS",
    "TERMINAL_APPOINTMENT_STATUSES",
    "appointment_allowed_transitions",
    "create_appointment",
    "create_appointment_handler",
    "created_by",
    "patch_appointment",
    "patch_appointment_handler",
    "plan_appointment_patch",
    "transition_entry",
    "validate_appointment_transition",
    "validate_create",
    "validate_patch_keys",
    "validate_site_for_project",
    "validate_window",
]

_observability = setup_observability()
_logger = _observability.logger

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


# --------------------------------------------------------------------------
# Command handlers (task 4.3 — design §4 sync command path; D6 shared core)
# --------------------------------------------------------------------------

_MANAGE_ACTION = "manageProjectData"
_PROJECT_RECORD = "ProjectRecord"

#: The bounded-read limit for the create-path site resolution (showcase
#: scale — dozens of sites per project; R11).
_SITE_READ_LIMIT = 1000


def _validation_error(exc: ValidationError) -> TmfApiError:
    """The first Pydantic error as a 400 ``InvalidInput`` naming the field
    (the #6 ``writes._validation_error`` pattern)."""
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _actor() -> str:
    """The authenticated principal's verified ``sub`` — the ``created_by``
    and the ``transitions`` ``by`` (R3: built server-side from the verified
    JWT, never accepted from a payload). Fail closed: a missing principal is
    a 401, never a silent ``"anonymous"``."""
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _authorize_manage(item_id: str, target_customer: str) -> None:
    """The per-item ``manageProjectData`` decision (deny → 403 + audit,
    nothing written; VP unavailable → 503 fail closed — R2/R9)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=item_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _project_customer(project_id: str) -> str:
    """The project's ``customer_external_id`` — the per-item decision target
    for an appointment (one parameterized read)."""

    def work(conn: Any) -> str | None:
        return reads._project_customer(conn, project_id)

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:
        # The appointment's project vanished between the two reads — an
        # internal inconsistency, contained as a 500 (never a silent allow).
        raise RuntimeError(f"project {project_id} vanished for an existing appointment")
    return customer


def create_appointment(request: TmfRequest) -> TmfResponse:
    """``POST /tmf-api/projectManagement/v5/appointment`` — book an
    appointment (design Flow 1).

    The closed ``AppointmentCreate`` model rejects unknown keys and ``status``
    (an appointment is always created ``initialized`` — R3); the window rule
    and the site-belongs-to-project rule are validated **inside the
    transaction**; the outbox ``AppointmentCreateEvent`` row is written in
    the **same** transaction (D8), so a rejected create publishes nothing.
    """
    if request.json is None:
        raise domain.invalid_input("an appointment body is required")
    try:
        body = AppointmentCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # The window rule + the ``status``-not-settable invariant (pure).
    validate_create(body)
    site_id = body.siteId

    # Probe transaction: the project exists (404) and the site belongs to
    # the project (400) — then the per-item decision on the project's
    # customer (R2).
    def probe(conn: Any) -> dict[str, Any]:
        project = repository.get_project_by_id(conn, body.customerProjectId)
        if project is None:
            raise domain.not_found("customer project", body.customerProjectId)
        _, site_rows = repository.list_sites(
            conn, customer_project_id=body.customerProjectId, limit=_SITE_READ_LIMIT
        )
        validate_site_for_project(site_id, {str(row["id"]) for row in site_rows})
        return project

    project = db.transaction(probe, provider=deps.get_provider())
    _authorize_manage(str(project["id"]), str(project["customer_external_id"]))

    appointment_id = str(uuid.uuid4())
    actor = _actor()

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        # The creation transition entry (server-side; R3 — ``by`` is the
        # verified principal).
        transitions = [
            transition_entry(
                from_status=None,
                to_status="initialized",
                at=datetime.now(UTC),
                by=actor,
            )
        ]
        row = repository.insert_appointment(
            conn,
            appointment_id=appointment_id,
            project_id=body.customerProjectId,
            site_id=site_id,
            category=body.category,
            description=body.description,
            valid_for_start=body.validFor.start,
            valid_for_end=body.validFor.end,
            related_party=[
                participant.model_dump() for participant in body.relatedParty
            ],
            related_place=(
                body.relatedPlace.model_dump() if body.relatedPlace is not None else {}
            ),
            related_entity=[entity.model_dump() for entity in body.relatedEntity],
            transitions=transitions,
            created_by=actor,
        )
        # Booking publishes exactly one AppointmentCreateEvent (D8), in the
        # same transaction; no order tie → no orderid extension.
        outbox = events.write_appointment_create_event(
            conn, row=row, base_path=BASE_PATH
        )
        return row, [outbox]

    row, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(
        201,
        events.appointment_to_resource(row, BASE_PATH),
        headers={"Location": f"{BASE_PATH}/appointment/{appointment_id}"},
    )


def patch_appointment(request: TmfRequest) -> TmfResponse:
    """``PATCH /tmf-api/projectManagement/v5/appointment/{id}``
    (``application/merge-patch+json``; design Flow 2).

    The state machine (D2/D3, ADR-0018) is validated **inside the DSQL
    transaction** against the committed state (:func:`plan_appointment_patch`):
    a reschedule on a ``confirmed`` appointment, a disallowed transition or
    any patch on a terminal state is a 409 ``StateConflict`` — the
    appointment is unchanged and **nothing publishes** (the outbox row is
    written only inside the successful transaction). An accepted transition
    appends the server-side ``transitions`` entry and sets the timestamp
    column; a reschedule (no state change) records no transition and
    publishes no event.
    """
    appointment_id = str(reads.uuid_or_404(reads.path_id(request, "appointment")))
    if request.json is None:
        raise domain.invalid_input("a merge-patch body is required")
    # The non-patchable-key check names the offender deterministically (R3 —
    # ``customerProjectId``/``siteId``/``created_by`` are 400s).
    validate_patch_keys(request.json)
    try:
        body = AppointmentPatch.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    # RC-1: every patchable field is non-nullable in the contract — an
    # explicit null is a 400 (merge-patch semantics must not conflate
    # "absent" with "null").
    for field in body.model_fields_set:
        if getattr(body, field) is None:
            raise domain.invalid_input(f"{field} must not be null")
    # The window rule when the patch reschedules.
    if "validFor" in body.model_fields_set and body.validFor is not None:
        validate_window(body.validFor.start, body.validFor.end)

    row = db.transaction(
        lambda conn: repository.get_appointment_by_id(conn, appointment_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("appointment", appointment_id)
    _authorize_manage(
        appointment_id, _project_customer(str(row["customer_project_id"]))
    )
    # D8 (add-appointment-flowback): native-side mutation of an externally
    # sourced appointment is refused — the external system is authoritative
    # for its own appointments (accepting native edits would create two
    # writers on one record with divergent truth). The guard sits AFTER the
    # Cedar decision and BEFORE any transaction opens: the probe read is the
    # committed state and ``source`` is immutable for the row's lifetime
    # (created native or external, never flipped), so the probe-time check is
    # sound. Commits nothing, publishes no event; the native path is
    # bit-for-bit unchanged (every delivered scenario's row is ``native``).
    if str(row.get("source") or "native") == "external":
        _logger.warning(
            "native mutation of an externally sourced appointment refused",
            extra={
                "appointment_id": appointment_id,
                "source_system_id": row.get("source_system_id"),
                "source_external_ref": row.get("source_external_ref"),
            },
        )
        raise domain.state_conflict(
            "appointment is externally sourced (system "
            f"'{row.get('source_system_id')}', external reference "
            f"'{row.get('source_external_ref')}'); the external system is "
            "authoritative"
        )

    def work(conn: Any) -> tuple[dict[str, Any], list[Any]]:
        current = repository.get_appointment_by_id(conn, appointment_id)
        if current is None:  # pragma: no cover — loaded above
            raise domain.not_found("appointment", appointment_id)
        current_status = str(current["status"])
        # The state machine gate, against the committed state (D2/D3).
        plan_appointment_patch(current_status=current_status, patch=body)
        outbox: list[Any] = []
        updated = current
        # Merge-patch semantics: a field present in the payload is applied
        # (explicit nulls were already rejected above, so a present field
        # carries a non-None value); a field absent keeps the current value.
        if body.model_fields_set - {"status"}:
            new_category = (
                body.category if "category" in body.model_fields_set else None
            )
            new_description = (
                body.description if "description" in body.model_fields_set else None
            )
            new_party = None
            if (
                "relatedParty" in body.model_fields_set
                and body.relatedParty is not None
            ):
                new_party = [p.model_dump() for p in body.relatedParty]
            new_place = None
            if (
                "relatedPlace" in body.model_fields_set
                and body.relatedPlace is not None
            ):
                new_place = body.relatedPlace.model_dump()
            new_entity = None
            if (
                "relatedEntity" in body.model_fields_set
                and body.relatedEntity is not None
            ):
                new_entity = [e.model_dump() for e in body.relatedEntity]
            new_window = body.validFor if "validFor" in body.model_fields_set else None
            applied = repository.patch_appointment(
                conn,
                appointment_id=appointment_id,
                from_status=current_status,
                category=(
                    new_category
                    if new_category is not None
                    else current.get("category")
                ),
                description=(
                    new_description
                    if new_description is not None
                    else current.get("description")
                ),
                valid_for_start=(
                    new_window.start
                    if new_window is not None
                    else current["valid_for_start"]
                ),
                valid_for_end=(
                    new_window.end
                    if new_window is not None
                    else current["valid_for_end"]
                ),
                related_party=(
                    new_party
                    if new_party is not None
                    else (current.get("related_party") or [])
                ),
                related_place=(
                    new_place
                    if new_place is not None
                    else (current.get("related_place") or {})
                ),
                related_entity=(
                    new_entity
                    if new_entity is not None
                    else (current.get("related_entity") or [])
                ),
            )
            if not applied:
                # A concurrent transition moved the status first: re-validate
                # against the reloaded row (409 when it is now terminal or
                # the patch is no longer allowed).
                reloaded = repository.get_appointment_by_id(conn, appointment_id)
                if reloaded is None:  # pragma: no cover
                    raise domain.not_found("appointment", appointment_id)
                plan_appointment_patch(
                    current_status=str(reloaded["status"]), patch=body
                )
                raise domain.state_conflict(
                    f"appointment: the patch was applied concurrently "
                    f"(status '{reloaded['status']}'); re-submit"
                )
            updated = repository.get_appointment_by_id(conn, appointment_id) or updated
            current_status = str(updated["status"])
        if body.status is not None and body.status != current_status:
            # The accepted transition: append the server-side entry
            # (R3 — ``by`` is the verified principal) + set the timestamp
            # column, and write the outbox event in the SAME transaction.
            transitioned_at = datetime.now(UTC)
            entry = transition_entry(
                from_status=current_status,
                to_status=body.status,
                at=transitioned_at,
                by=_actor(),
            )
            applied = repository.transition_appointment(
                conn,
                appointment_id=appointment_id,
                from_status=current_status,
                to_status=body.status,
                transitions=list(current.get("transitions") or []) + [entry],
                transitioned_at=transitioned_at,
            )
            if not applied:
                reloaded = repository.get_appointment_by_id(conn, appointment_id)
                if reloaded is None:  # pragma: no cover
                    raise domain.not_found("appointment", appointment_id)
                validate_appointment_transition(
                    current=str(reloaded["status"]), target=body.status
                )
                raise domain.state_conflict(
                    f"appointment: transition '{reloaded['status']}' → "
                    f"'{body.status}' was applied concurrently; re-submit"
                )
            updated = repository.get_appointment_by_id(conn, appointment_id) or updated
            outbox.append(
                events.write_appointment_state_change_event(conn, row=updated)
            )
        return updated, outbox

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return TmfResponse(200, events.appointment_to_resource(updated, BASE_PATH))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; commands carry the gateway)
# --------------------------------------------------------------------------

create_appointment_handler = tmf_handler(
    create_appointment,
    idempotency=IdempotencySpec(required=True),
    handler_name="appointment.create",
    auth=auth_config(),
)
patch_appointment_handler = tmf_handler(
    patch_appointment,
    idempotency=IdempotencySpec(required=True),
    handler_name="appointment.patch",
    auth=auth_config(),
)
