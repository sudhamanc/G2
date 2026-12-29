"""Pure domain logic: the TMF622 state machine, signal mapping, cancellation
plan and the acceptance rules (design §3.1–§3.5).

No I/O, no AWS — fully unit-testable. Every failure raises a
:class:`~galaxy_common.tmf.TmfApiError` with the TMF kind the handler factory
maps to the response status, so the domain owns the *what* (which rule failed,
naming the offending item/characteristic/key) and the handler factory owns the
*how* (the TMF ``Error`` body).

Rule groups:

- **Order state machine** (§3.1): ``ALLOWED_TRANSITIONS`` over the full
  11-state set; final states have no outgoing edges; **no aging/TTL/expiry
  exists anywhere** — the 12-month rule is structural (D5).
- **Status-signal mapping** (§3.2): ``SIGNAL_TRANSITIONS``; a report whose
  mapped transition is not allowed — including any state-changing report
  while ``held`` — is a 409; ``pastPONR`` is orthogonal (requires an active
  cancellation; ``cancellationConfirmed`` + ``pastPONR`` does **not**
  transition).
- **Cancellation plan** (§3.3): the order-state → cancellation-record/task-
  state mapping, including the immediate-cancel three-event case.
- **Acceptance rules** (§3.4): natural-key extraction (incl. the async-entry
  ``externalId`` attribute rules — TM-PO-02), the revision guard and the
  catalog validation rules (each violation names the item and reason).
- **Async classification** (§3.5): ``is_permanent`` — the ack/retry decision.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "ALLOWED_ROLLUP_TRANSITIONS",
    "ALLOWED_TRANSITIONS",
    "FINAL_STATES",
    "OWN_FLOW_STATES",
    "PERMANENT_STATUSES",
    "SIGNAL_TRANSITIONS",
    "STATES",
    "CancellationPlan",
    "extract_external_id",
    "is_permanent",
    "map_rollup",
    "map_signal",
    "past_ponr_transitions",
    "plan_cancellation",
    "require_active_cancellation_for_past_ponr",
    "require_external_id_attribute",
    "validate_characteristics",
    "validate_item_version",
    "validate_revision_target",
    "validate_rollup_transition",
    "validate_transition",
]

# --------------------------------------------------------------------------
# 3.1 Order state machine
# --------------------------------------------------------------------------

#: Galaxy's 11 states (the published TMF622 v5 enum additionally lists
#: ``draft`` and ``inProgress.accepted``, which Galaxy does not use — orders
#: are always accepted in ``acknowledged``).
STATES: frozenset[str] = frozenset(
    {
        "pending",
        "held",
        "acknowledged",
        "inProgress",
        "assessingCancellation",
        "pendingCancellation",
        "partial",
        "completed",
        "failed",
        "rejected",
        "cancelled",
    }
)

#: Final states — no outgoing transitions (the 12-month rule is structural:
#: nothing ages an order out of a final state, D5).
FINAL_STATES: frozenset[str] = frozenset(
    {"partial", "completed", "failed", "rejected", "cancelled"}
)

#: The only allowed transitions. Final states have no outgoing edges;
#: ``acknowledged → cancelled`` is direct (the spec's "cancellation of an
#: order with no fulfillment work completes immediately"); ``held`` keeps its
#: outgoing cancellation edges (a hold freezes *reports*, not cancellation);
#: ``pending`` is reachable via ``informationRequired`` and leaves via
#: ``informationProvided`` (→ ``inProgress``), ``acknowledged`` or
#: ``rejected``. ``pending`` and ``held`` are never initial states.
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    # ``pending`` leaves via ``informationProvided`` (→ ``inProgress``),
    # ``acknowledged`` or ``rejected`` (design §3.1 rationale; board m-0285).
    "pending": {"acknowledged", "rejected", "cancelled", "inProgress"},
    "held": {"inProgress", "assessingCancellation", "pendingCancellation"},
    "acknowledged": {"inProgress", "pending", "held", "rejected", "cancelled"},
    "inProgress": {
        "completed",
        "failed",
        "partial",
        "held",
        "pending",
        "rejected",
        "assessingCancellation",
        "pendingCancellation",
    },
    "assessingCancellation": {"pendingCancellation", "cancelled"},
    # ``pendingCancellation → assessingCancellation`` is the ``workMustStop``
    # signal's target (design §3.2 + the contract's signal table — board
    # m-0285: the §3.1 map omitted this edge, making workMustStop
    # unreachable; the contract and the spec's cancellation flow require it).
    "pendingCancellation": {"cancelled", "assessingCancellation"},
    "partial": set(),  # final
    "completed": set(),  # final
    "failed": set(),  # final
    "rejected": set(),  # final
    "cancelled": set(),  # final
}


#: The **internal-only** roll-up transition set (ADR-0044 decision 2): the
#: command/report set plus the umbrella roll-up's two declared exceptions
#: (``acknowledged → failed`` and ``inProgress → cancelled``). Used only by the
#: roll-up applier; ``validate_transition`` (the command/report guard) keeps
#: rejecting both targets with a 409 ``StateConflict``.
ALLOWED_ROLLUP_TRANSITIONS: dict[str, set[str]] = {
    state: set(targets) for state, targets in ALLOWED_TRANSITIONS.items()
}
ALLOWED_ROLLUP_TRANSITIONS["acknowledged"].add("failed")
ALLOWED_ROLLUP_TRANSITIONS["inProgress"].add("cancelled")

#: The umbrella's own flow states that the roll-up MUST NOT overwrite (spec ›
#: "Umbrella orders expose a rolled-up status derived from their child
#: orders"): own-flow states plus the final states have no outgoing roll-up
#: edge (the roll-up mapping applies only while ``acknowledged`` or
#: ``inProgress``).
OWN_FLOW_STATES: frozenset[str] = frozenset(
    {
        "pending",
        "held",
        "assessingCancellation",
        "pendingCancellation",
        "cancelled",
        "rejected",
    }
)


def validate_transition(current: str, target: str) -> None:
    """Raise a 409 ``StateConflict`` unless ``current → target`` is allowed.

    The message names ``current → target`` (the contract's 409 example). On
    the failure path the state is unchanged and **no event** is written (the
    caller never reaches the apply step). This is the command/report guard —
    the two internal-only roll-up exceptions are rejected here.
    """
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Transition {current} -> {target} is not allowed",
        )


def validate_rollup_transition(current: str, target: str) -> None:
    """Raise a 409 ``StateConflict`` unless ``current → target`` is allowed in
    the roll-up transition set (the command set plus the two umbrella
    exceptions). Used only by :func:`product_ordering.rollup.apply_rollup`."""
    if target not in ALLOWED_ROLLUP_TRANSITIONS.get(current, set()):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Transition {current} -> {target} is not allowed",
        )


def map_rollup(children: Iterable[str]) -> str:
    """Map the counting child-order states to the umbrella's roll-up state.

    The fixed Galaxy mapping (spec › "Umbrella roll-up maps every final child
    order state"; TMF622 has no native parent roll-up):

    - zero children or every child ``acknowledged`` → ``acknowledged`` (the
      applier's guards keep an umbrella already ``inProgress`` from moving
      back and keep own-flow states untouched; zero children never map to a
      completion outcome);
    - any non-final child → ``inProgress``;
    - all final → ``completed`` (all ``completed``), ``cancelled`` (all
      ``cancelled``), ``failed`` (no ``completed``/``partial`` and at least one
      ``failed``/``rejected``), else ``partial``.
    """
    child_states = tuple(str(state) for state in children)
    if not child_states or all(state == "acknowledged" for state in child_states):
        return "acknowledged"
    if any(state not in FINAL_STATES for state in child_states):
        return "inProgress"
    if all(state == "completed" for state in child_states):
        return "completed"
    if all(state == "cancelled" for state in child_states):
        return "cancelled"
    if not any(state in ("completed", "partial") for state in child_states) and any(
        state in ("failed", "rejected") for state in child_states
    ):
        return "failed"
    return "partial"


# --------------------------------------------------------------------------
# 3.2 Status-signal → state mapping
# --------------------------------------------------------------------------

#: signal → (allowed source states, target). A report whose source state is
#: not in the signal's allowed set — including **any state-changing report
#: while ``held``** (no signal lists ``held``) — is a 409.
SIGNAL_TRANSITIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "firstActivity": (("acknowledged",), "inProgress"),
    "workComplete": (("inProgress",), "completed"),
    "workFailed": (("inProgress",), "failed"),
    "workPartial": (("inProgress",), "partial"),
    "informationRequired": (("acknowledged", "inProgress"), "pending"),
    "informationProvided": (("pending",), "inProgress"),
    "orderRejected": (("acknowledged", "inProgress"), "rejected"),
    "workMustStop": (("pendingCancellation",), "assessingCancellation"),
    "assessmentComplete": (("assessingCancellation",), "pendingCancellation"),
    "cancellationConfirmed": (("pendingCancellation",), "cancelled"),
}


def map_signal(signal: str, current_state: str) -> str:
    """The order state a status report moves the order to, or raise 409/400.

    - an unknown ``signal`` is a schema violation → 400;
    - a report whose source state is not in the signal's allowed set —
      including any state-changing report while ``held`` — is a 409
      ``StateConflict`` (the order is unchanged, no event);
    - the mapped transition is additionally validated against
      ``ALLOWED_TRANSITIONS`` (a report whose mapped transition is not
      allowed → 409).
    """
    if signal not in SIGNAL_TRANSITIONS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown signal '{signal}'",
        )
    allowed_sources, target = SIGNAL_TRANSITIONS[signal]
    if current_state not in allowed_sources:
        if current_state == "held":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    "Order is held; state-changing reports are rejected "
                    "until the hold is released"
                ),
            )
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(f"Signal '{signal}' is not allowed from state '{current_state}'"),
        )
    validate_transition(current_state, target)
    return target


# --------------------------------------------------------------------------
# 3.3 Cancellation-state mapping
# --------------------------------------------------------------------------


class CancellationPlan:
    """What the cancel command does in one transaction (design §3.3).

    ``order_target`` is the order's new state; ``record_state`` the
    cancellation record's task state after acceptance; ``immediate`` marks
    the immediate-cancel case (``acknowledged`` — no fulfillment work): the
    record goes ``acknowledged`` → ``done`` (+ effective date) in the same
    transaction and the three outbox rows (create + cancellation state change
    + order state change) are written together.
    """

    def __init__(
        self, *, order_target: str, record_state: str, immediate: bool
    ) -> None:
        self.order_target = order_target
        self.record_state = record_state
        self.immediate = immediate


def plan_cancellation(current_state: str) -> CancellationPlan:
    """The cancellation plan for an order in ``current_state``, or raise 409.

    - ``acknowledged`` (no fulfillment work) → ``cancelled`` immediately;
    - ``inProgress`` / ``held`` → ``pendingCancellation`` (the record moves
      to ``inProgress`` — the order is in a cancellation state);
    - ``pending`` → ``cancelled`` immediately (the map allows
      ``pending → cancelled``; no fulfillment work exists);
    - a **final state** → 409 (the caller checks the active cancellation
      first; the cancellation states themselves are unreachable here because
      an active cancellation record exists → 409).
    """
    if current_state in FINAL_STATES:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Order in state '{current_state}' cannot be cancelled",
        )
    if current_state in ("acknowledged", "pending"):
        return CancellationPlan(
            order_target="cancelled", record_state="done", immediate=True
        )
    if current_state in ("inProgress", "held"):
        return CancellationPlan(
            order_target="pendingCancellation",
            record_state="inProgress",
            immediate=False,
        )
    # assessingCancellation / pendingCancellation: an active cancellation
    # record exists — the caller's active-cancellation check 409s first;
    # defensive fallback.
    raise TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=(
            f"Order in state '{current_state}' already has an active cancellation"
        ),
    )


# --------------------------------------------------------------------------
# 3.4 Acceptance rules
# --------------------------------------------------------------------------


def extract_external_id(external_ids: Any) -> str | None:
    """The natural key of a create payload (design §3.4 step 2).

    The ``id`` of the ``externalId[]`` entry whose ``externalIdentifierType``
    is ``ProductOrder``, else the **first** entry's ``id``, else ``None``
    (a keyless order dedupes on the ``Idempotency-Key`` alone — sync entry
    only).
    """
    if not isinstance(external_ids, list) or not external_ids:
        return None
    for entry in external_ids:
        if (
            isinstance(entry, Mapping)
            and entry.get("externalIdentifierType") == "ProductOrder"
        ):
            identifier = entry.get("id")
            if isinstance(identifier, str) and identifier:
                return identifier
    first = external_ids[0]
    if isinstance(first, Mapping):
        identifier = first.get("id")
        if isinstance(identifier, str) and identifier:
            return identifier
    return None


def require_external_id_attribute(
    attribute: str | None, body_external_id: str | None
) -> str:
    """The async-entry ``externalId`` message-attribute rules (TM-PO-02).

    The attribute is **required and authoritative** on the async entry:

    - absent → permanent 400-class rejection (logged + acked — retrying
      cannot help, and a keyless async order has no dedupe on redelivery);
    - present but disagreeing with the body's natural key → 400 (mismatch
      rule).

    Returns the attribute value (the authoritative natural key).
    """
    if attribute is None or not attribute:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                "The externalId message attribute is required on the async "
                "entry (the natural key is the redelivery guard)"
            ),
        )
    if body_external_id is not None and attribute != body_external_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                "The externalId message attribute does not match the order "
                "body's externalId"
            ),
        )
    return attribute


def past_ponr_transitions(signal: str, past_ponr: bool) -> bool:
    """Whether a report carrying ``pastPONR`` still moves the order.

    ``pastPONR`` is **orthogonal** to the signal: when ``true``, an active
    cancellation record must exist (else 409 — the caller checks) and the
    fact is attached to it. A ``cancellationConfirmed`` signal carrying
    ``pastPONR: true`` does **not** transition the order — it stays
    ``pendingCancellation`` and the fact is reported for follow-on handling
    (change 6 decides); any other signal with ``pastPONR: true`` transitions
    normally **and** attaches the fact.
    """
    if not past_ponr:
        return True
    return signal != "cancellationConfirmed"


def require_active_cancellation_for_past_ponr(
    past_ponr: bool, active_cancellation_exists: bool
) -> None:
    """A ``pastPONR`` report without an active cancellation is a 409
    ``StateConflict`` (design §3.2 — the fact requires a cancellation record
    to attach to)."""
    if past_ponr and not active_cancellation_exists:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                "pastPONR requires an active cancellation on the order; none exists"
            ),
        )


def validate_revision_target(original_state: str) -> None:
    """The revision guard (design §3.4 step 3): a final-state original → 409.

    An unknown original is a 404 — raised by the caller after the load.
    """
    if original_state in FINAL_STATES:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Order is in state '{original_state}'; a revision can only "
                "reference an in-flight order"
            ),
        )


#: The item ``action`` values that are lifecycle actions against the installed
#: base — the only actions allowed to cite a ``retired`` version (the
#: action-aware version-state rule; design › Detailed design §1, change
#: allow-retired-versions-for-lifecycle-orders). The ``action`` is the
#: accepted item's already-validated closed TMF622 enum (``ItemCreate.action``
#: — Pydantic v2 at the boundary), so an unknown action never reaches this
#: predicate (threat model TM-2; R-1 accepted by the factory, m-1578 — the
#: installed-base validation of ``action`` is roadmap #11's scope).
_RETIRED_LIFECYCLE_ACTIONS: frozenset[str] = frozenset({"modify", "delete"})


def validate_item_version(
    *,
    item_label: str,
    spec_ref: Mapping[str, Any],
    version: Mapping[str, Any],
    action: str,
) -> None:
    """Validate one item's spec reference against the fetched version (§4).

    - the version exists (the catalog client maps a 404 to a 400 before this
      call — "does not exist in the published catalog");
    - the **action-aware** version-state rule: ``active`` passes for any
      action; ``retired`` passes **iff** ``action ∈ {modify, delete}`` (a
      lifecycle action against the installed base) — else 400 with the reason
      "retired versions are not available for new sales"; ``draft``/``test``
      (and any other non-``active``/non-``retired`` state) keep the delivered
      rejection verbatim for **every** action;
    - the reference's ``version`` string, when present, equals the fetched
      version's version number (else 400 — "at a version that does not
      exist"). The state/action rule fires **before** the version-string
      check: a retired reference with a mismatched string on an ``add`` item
      gets the new-sales rejection.
    """
    lifecycle = str(version.get("lifecycle_status", ""))
    if lifecycle != "active":
        if lifecycle == "retired" and action in _RETIRED_LIFECYCLE_ACTIONS:
            # A lifecycle action against the installed base: the state check
            # passes; the version-string check still applies below.
            pass
        elif lifecycle == "retired":
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"{item_label} references product specification version "
                    f"'{version.get('id')}' which is in state 'retired'; "
                    "retired versions are not available for new sales "
                    f"(item action '{action}')"
                ),
            )
        else:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"{item_label} references product specification version "
                    f"'{version.get('id')}' which is in state '{lifecycle}'; only "
                    "'active' versions may be referenced"
                ),
            )
    referenced = spec_ref.get("version")
    if referenced is not None and str(referenced) != str(version.get("version", "")):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"{item_label} references product specification version "
                f"'{version.get('id')}' at a version that does not exist"
            ),
        )


def _value_type_matches(value: Any, value_type: str) -> bool:
    if value_type == "string":
        return isinstance(value, str)
    if value_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if value_type == "decimal":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if value_type == "boolean":
        return isinstance(value, bool)
    return True  # an unknown valueType definition cannot be checked


def validate_characteristics(
    *,
    item_label: str,
    characteristics: list[Any],
    definitions: tuple[Mapping[str, Any], ...],
) -> None:
    """Validate an item's characteristics against the version's typed
    definitions (design §4): required present, ``valueType`` match,
    cardinality ``min ≤ count ≤ max``, value in ``allowedValues`` when set,
    ``minValue ≤ value ≤ maxValue`` when set. Each violation → 400 naming the
    item and the characteristic.
    """
    supplied = [c for c in characteristics if isinstance(c, Mapping)]
    by_name: dict[str, list[Any]] = {}
    for characteristic in supplied:
        name = characteristic.get("name")
        if isinstance(name, str):
            by_name.setdefault(name, []).append(characteristic.get("value"))

    for definition in definitions:
        name = str(definition.get("name", ""))
        values = by_name.get(name, [])
        cardinality = definition.get("cardinality") or {}
        min_card = int(cardinality.get("min", 0) or 0)
        max_card_raw = cardinality.get("max")
        max_card = None if max_card_raw is None else int(max_card_raw)

        if bool(definition.get("required", False)) and len(values) < max(min_card, 1):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"{item_label} is missing required characteristic '{name}'",
            )
        if len(values) < min_card:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"{item_label} characteristic '{name}' appears {len(values)} "
                    f"time(s); at least {min_card} required"
                ),
            )
        if max_card is not None and len(values) > max_card:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"{item_label} characteristic '{name}' appears {len(values)} "
                    f"time(s); at most {max_card} allowed"
                ),
            )

        value_type = str(definition.get("valueType", ""))
        constraints = definition.get("constraints") or {}
        allowed = constraints.get("allowedValues")
        min_value = constraints.get("minValue")
        max_value = constraints.get("maxValue")

        for index, value in enumerate(values):
            if value is None:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"{item_label}.productCharacteristic[{index}] '{name}' "
                        "has no value"
                    ),
                )
            if value_type and not _value_type_matches(value, value_type):
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"{item_label}.productCharacteristic[{index}] '{name}' "
                        f"value {value!r} does not match valueType '{value_type}'"
                    ),
                )
            if isinstance(allowed, list) and value not in allowed:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"{item_label}.productCharacteristic[{index}] '{name}' "
                        f"value {value!r} is not in the allowed values"
                    ),
                )
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if min_value is not None and value < float(min_value):
                    raise TmfApiError(
                        TmfErrorKind.VALIDATION,
                        reason="InvalidInput",
                        message=(
                            f"{item_label}.productCharacteristic[{index}] "
                            f"'{name}' value {value!r} is below the minimum "
                            f"{min_value!r}"
                        ),
                    )
                if max_value is not None and value > float(max_value):
                    raise TmfApiError(
                        TmfErrorKind.VALIDATION,
                        reason="InvalidInput",
                        message=(
                            f"{item_label}.productCharacteristic[{index}] "
                            f"'{name}' value {value!r} is outside the allowed "
                            f"range [{min_value!r}, {max_value!r}]"
                        ),
                    )


# --------------------------------------------------------------------------
# 3.5 Async error-classification predicate
# --------------------------------------------------------------------------

#: Statuses for which retrying cannot help (design §3.5): the consumer logs
#: and acks. Everything else (503 catalog/policy/OCC, unexpected 500) is
#: transient: raise → SQS redelivery → DLQ after maxReceiveCount 5.
PERMANENT_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404, 409})


def is_permanent(exc: BaseException) -> bool:
    """True when retrying cannot help: the consumer logs and acks."""
    return isinstance(exc, TmfApiError) and exc.kind.value in PERMANENT_STATUSES
