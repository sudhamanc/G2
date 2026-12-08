"""Pure domain logic: the TMF641 state machine, signal mapping, cancellation
plan, decomposition rules and the async classification (design §3).

No I/O, no AWS — fully unit-testable. Every failure raises a
:class:`~galaxy_common.tmf.TmfApiError` with the TMF kind the handler factory
maps to the response status, so the domain owns the *what* (which rule failed,
naming the offending item/characteristic/key/state) and the handler factory
owns the *how* (the TMF ``Error`` body).

Rule groups:

- **Service-order state machine** (§3.1): ``ALLOWED_TRANSITIONS`` over the
  full 11-state set; final states have no outgoing edges; **no aging/TTL/
  expiry exists anywhere** — the 12-month rule is structural (D8).
- **Status-signal mapping** (§3.2): ``SIGNAL_TRANSITIONS``; a report whose
  mapped transition is not allowed — including any state-changing report
  while ``held`` — is a 409. PONR facts are **per item**, orthogonal to the
  signal, monotonic ``true``-only and never move a state to ``cancelled`` by
  themselves.
- **Cancellation-state mapping** (§3.3): the service-order-state →
  cancellation-record/task-state mapping, including the immediate-cancel
  three-event case and the PONR-blocked row.
- **Decomposition rules** (§3.4/§3.6): the all-or-nothing ordering, the
  evaluation-outcome → failure-reason mapping, the revision-diff matching
  rule (source item + spec + site; pre/post PONR), the state gate (TM-SO-01)
  and the async classification predicate.
- **Boundary validation** (TM-SO-02): the ``productOrderId`` UUID validation
  used at every boundary.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "ALLOWED_TRANSITIONS",
    "DECOMPOSITION_BLOCKED_STATES",
    "FINAL_STATES",
    "PERMANENT_STATUSES",
    "PONR_BLOCKED",
    "SIGNAL_TRANSITIONS",
    "STATES",
    "CancellationPlan",
    "CurrentItem",
    "DesiredItem",
    "ItemAction",
    "PonrBlocked",
    "RevisionDiff",
    "cancellation_outcome",
    "canonical_product_order_id",
    "decomposition_blocked_message",
    "diff_revision",
    "failure_reason",
    "is_decomposition_blocked",
    "is_permanent",
    "map_signal",
    "plan_cancellation",
    "ponr_report_entry",
    "validate_ponr_item_ids",
    "validate_product_order_id",
    "validate_transition",
]

# --------------------------------------------------------------------------
# 3.1 Service-order state machine
# --------------------------------------------------------------------------

#: Galaxy's 11 states (identical to the published TMF641 v4.2
#: ``ServiceOrderStateType``). Service orders always start ``acknowledged``
#: (decomposition is the single creation path); ``pending`` and ``held`` are
#: never initial states.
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
#: nothing ages a service order out of a final state, D8).
FINAL_STATES: frozenset[str] = frozenset(
    {"partial", "completed", "failed", "rejected", "cancelled"}
)

#: The only allowed transitions (design §3.1). Final states have no outgoing
#: edges; ``acknowledged → cancelled`` is direct (the spec's "cancellation of
#: a service order with no fulfillment work completes immediately"); ``held``
#: keeps its outgoing cancellation edges (a hold freezes *reports*, not
#: cancellation); ``pending`` is reachable via ``informationRequired`` and
#: leaves via ``informationProvided`` (→ ``inProgress``), ``acknowledged`` or
#: ``rejected``.
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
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
    "pendingCancellation": {"cancelled", "assessingCancellation"},
    "partial": set(),  # final
    "completed": set(),  # final
    "failed": set(),  # final
    "rejected": set(),  # final
    "cancelled": set(),  # final
}


def validate_transition(current: str, target: str) -> None:
    """Raise a 409 ``StateConflict`` unless ``current → target`` is allowed.

    The message names ``current → target`` (the contract's 409 example). On
    the failure path the state is unchanged and **no event** is written (the
    caller never reaches the apply step).
    """
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Transition {current} -> {target} is not allowed",
        )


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
    """The service-order state a status report moves the order to, or raise.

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
                    "Service order is held; state-changing reports are "
                    "rejected until the hold is released"
                ),
            )
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Signal '{signal}' is not allowed from state '{current_state}'",
        )
    validate_transition(current_state, target)
    return target


# --------------------------------------------------------------------------
# PONR facts (per item — orthogonal to the signal, D9)
# --------------------------------------------------------------------------


def validate_ponr_item_ids(
    reported_item_ids: list[str], known_item_ids: set[str]
) -> None:
    """Every ``items[].itemId`` must be an item of this service order (else
    400 — the contract's 400 case)."""
    for item_id in reported_item_ids:
        if item_id not in known_item_ids:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"Status report item '{item_id}' is not an item of this "
                    "service order"
                ),
            )


def ponr_report_entry(
    *,
    reported_by: str | None,
    details: str | None,
    reported_at: str,
) -> dict[str, Any]:
    """The ``ponr_details`` stored on an item (the acting correlation id is
    recorded by the caller's logs; the entry carries who/what/when — T-19)."""
    entry: dict[str, Any] = {"reportedAt": reported_at}
    if reported_by is not None:
        entry["reportedBy"] = reported_by
    if details is not None:
        entry["details"] = details
    return entry


# --------------------------------------------------------------------------
# 3.3 Cancellation-state mapping
# --------------------------------------------------------------------------


class CancellationPlan:
    """What the cancel command does in one transaction (design §3.3).

    ``order_target`` is the service order's new state; ``record_state`` the
    cancellation record's task state after acceptance; ``immediate`` marks
    the immediate-cancel case (``acknowledged``/``pending`` — no fulfillment
    work): the record goes ``accepted`` → ``done`` (+ effective date) in the
    same transaction and the three outbox rows (create + cancellation state
    change + service-order state change) are written together.
    """

    def __init__(
        self, *, order_target: str, record_state: str, immediate: bool
    ) -> None:
        self.order_target = order_target
        self.record_state = record_state
        self.immediate = immediate


class PonrBlocked:
    """A cancellation **blocked** by work past PONR (design §3.3 last row):
    the service order is **not** cancelled (state unchanged); the
    cancellation record is written ``accepted`` with the ``ponr_report``
    attached and **no** events are published (the spec requires events for
    *accepted* cancellations; a blocked one is reported, not accepted). The
    singleton marker carries no data — the report is assembled by the caller
    from the order's items."""


#: The PONR-blocked marker (a singleton — :class:`PonrBlocked` carries no data).
PONR_BLOCKED = PonrBlocked()


def cancellation_outcome(
    current_state: str, *, any_item_past_ponr: bool
) -> CancellationPlan | PonrBlocked:
    """The cancellation outcome for a service order (design §3.3).

    **Any item past PONR** blocks the cancellation regardless of state: the
    caller writes the record with the ``ponr_report`` attached, changes no
    state and publishes no events. Otherwise the §3.3 state mapping applies
    (:func:`plan_cancellation`).
    """
    if any_item_past_ponr:
        return PONR_BLOCKED
    return plan_cancellation(current_state)


def plan_cancellation(current_state: str) -> CancellationPlan:
    """The cancellation plan for a service order in ``current_state``, or
    raise 409.

    - ``acknowledged`` / ``pending`` (no fulfillment work) → ``cancelled``
      immediately;
    - ``inProgress`` / ``held`` → ``pendingCancellation`` (the record moves
      to ``inProgress`` — the service order is in a cancellation state);
    - a **final state** → 409;
    - ``assessingCancellation`` / ``pendingCancellation``: an active
      cancellation record exists — the caller's active-cancellation check
      409s first; defensive fallback.
    """
    if current_state in FINAL_STATES:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Service order in state '{current_state}' cannot be cancelled",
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
    raise TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=(
            f"Service order in state '{current_state}' already has an active "
            "cancellation"
        ),
    )


# --------------------------------------------------------------------------
# 3.4 Decomposition rules
# --------------------------------------------------------------------------

#: TM-SO-01 (the stale-event guarantee): the product-order states in which
#: decomposition is a **permanent no-op** — cancellation states
#: (``assessingCancellation``, ``pendingCancellation``) and final states
#: (``completed``, ``failed``, ``partial``, ``rejected``, ``cancelled``).
#: A delayed or redelivered ``ProductOrderCreateEvent`` arriving after
#: cancellation finds the order in one of these states and creates nothing
#: (async: log + ack, no run row; sync: 409 ``StateConflict`` naming the
#: order state).
DECOMPOSITION_BLOCKED_STATES: frozenset[str] = FINAL_STATES | frozenset(
    {"assessingCancellation", "pendingCancellation"}
)


def is_decomposition_blocked(order_state: str) -> bool:
    """True when the read product order's state makes decomposition a
    permanent no-op (TM-SO-01 — design §3.4 step 3)."""
    return order_state in DECOMPOSITION_BLOCKED_STATES


def decomposition_blocked_message(product_order_id: str, order_state: str) -> str:
    """The sync entry's 409 message (the contract's example names the order
    state)."""
    return (
        f"Product order '{product_order_id}' is in state '{order_state}'; "
        "decomposition is not allowed"
    )


#: The evaluation-outcome → failure-reason mapping (D4; the spec's failure
#: reasons). The offending item and reason are named in the 400 message and
#: the failure report.
def failure_reason(
    reason_code: str,
    *,
    product_specification_version_id: str | None = None,
    service_specification_id: str | None = None,
) -> str:
    """The human-readable failure reason for a whole-order failure."""
    if reason_code == "NO_ACTIVE_RULE":
        return (
            "no applicable rule — product specification version "
            f"'{product_specification_version_id}' has no active decomposition "
            "rule"
        )
    if reason_code == "NO_APPLICABLE_RULE":
        return "no rule condition matched"
    if reason_code == "NOT_FULFILLABLE":
        return (
            f"target service specification '{service_specification_id}' is not "
            "fulfillable (no published fulfillment pattern)"
        )
    raise ValueError(f"unknown failure reason code: {reason_code}")


# --------------------------------------------------------------------------
# The revision-diff rule (D10 — source item + spec + site; pre/post PONR)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DesiredItem:
    """One evaluation result the revision wants (the desired state)."""

    product_order_item_id: str
    service_specification_id: str
    service_role: str | None
    site_id: str | None
    rule_version_id: str
    rule_version_number: int
    characteristics: dict[str, Any] = field(default_factory=dict)

    def match_key(self) -> tuple[str, str, str | None]:
        """The diff match key: source item + service specification + site
        (design D10 — prevents cross-item confusion, T-26)."""
        return (
            self.product_order_item_id,
            self.service_specification_id,
            self.site_id,
        )


@dataclass(frozen=True)
class CurrentItem:
    """One current service-order item (as stored)."""

    id: str
    product_order_item_id: str
    service_specification_id: str
    site_id: str | None
    characteristics: dict[str, Any]
    past_ponr: bool


@dataclass(frozen=True)
class ItemAction:
    """One in-place update or insertion the revision path applies.

    ``kind`` is ``update`` (an existing item — ``item_id`` set) or ``insert``
    (a new item). ``action`` is the TMF641 item action to store (``modify``
    for a changed item, ``delete`` for a removed one, ``add`` for a new one).
    Every update is stamped with the revision id (D10).
    """

    kind: str
    item_id: str | None
    action: str
    desired: DesiredItem


@dataclass(frozen=True)
class RevisionDiff:
    """The diff outcome: the overall outcome (``updated`` | ``reported``),
    the per-item report entries (the ``service_order_revision.details``
    jsonb) and the actions to apply."""

    outcome: str
    report: list[dict[str, Any]]
    actions: list[ItemAction]


def diff_revision(
    current: list[CurrentItem], desired: list[DesiredItem], revision_id: str
) -> RevisionDiff:
    """Diff the desired results against the current items (design D10).

    Matching is by ``product_order_item_id + service_specification_id +
    site_id``:

    - **unchanged** items untouched;
    - **new** items added (``added``);
    - **changed/removed** items **before PONR** updated in place, every
      update stamped with the revision id (``updated``);
    - items **past PONR** not modified — the situation is reported (
      ``reported``) for follow-on handling or amendment rejection.

    The overall outcome is ``updated`` when at least one item was changed or
    added; otherwise ``reported`` (an order whose items are all reported past
    PONR is reported as **not amendable in place**, nothing modified).
    """
    current_by_key: dict[tuple[str, str, str | None], CurrentItem] = {
        (
            item.product_order_item_id,
            item.service_specification_id,
            item.site_id,
        ): item
        for item in current
    }
    report: list[dict[str, Any]] = []
    actions: list[ItemAction] = []
    matched_current_keys: set[tuple[str, str, str | None]] = set()

    for want in desired:
        key = want.match_key()
        existing = current_by_key.get(key)
        if existing is None:
            # New work — added (new items carry no PONR fact).
            actions.append(
                ItemAction(kind="insert", item_id=None, action="add", desired=want)
            )
            report.append(
                {
                    "serviceOrderItemId": None,
                    "productOrderItemId": want.product_order_item_id,
                    "outcome": "added",
                }
            )
            continue
        matched_current_keys.add(key)
        if existing.characteristics == want.characteristics:
            report.append(
                {
                    "serviceOrderItemId": existing.id,
                    "productOrderItemId": existing.product_order_item_id,
                    "outcome": "unchanged",
                }
            )
            continue
        if existing.past_ponr:
            # Past PONR — NOT modified; reported for follow-on handling.
            report.append(
                {
                    "serviceOrderItemId": existing.id,
                    "productOrderItemId": existing.product_order_item_id,
                    "outcome": "reported",
                    "details": "item is past PONR; not modified by the revision",
                }
            )
            continue
        actions.append(
            ItemAction(
                kind="update",
                item_id=existing.id,
                action="modify",
                desired=want,
            )
        )
        report.append(
            {
                "serviceOrderItemId": existing.id,
                "productOrderItemId": existing.product_order_item_id,
                "outcome": "updated",
            }
        )

    # Current items the revision no longer wants: removed work.
    for key, existing in current_by_key.items():
        if key in matched_current_keys:
            continue
        if existing.past_ponr:
            report.append(
                {
                    "serviceOrderItemId": existing.id,
                    "productOrderItemId": existing.product_order_item_id,
                    "outcome": "reported",
                    "details": "item is past PONR; not modified by the revision",
                }
            )
            continue
        actions.append(
            ItemAction(
                kind="update",
                item_id=existing.id,
                action="delete",
                desired=DesiredItem(
                    product_order_item_id=existing.product_order_item_id,
                    service_specification_id=existing.service_specification_id,
                    service_role=None,
                    site_id=existing.site_id,
                    rule_version_id="",
                    rule_version_number=0,
                    characteristics=dict(existing.characteristics),
                ),
            )
        )
        report.append(
            {
                "serviceOrderItemId": existing.id,
                "productOrderItemId": existing.product_order_item_id,
                "outcome": "updated",
            }
        )

    outcome = "updated" if actions else "reported"
    return RevisionDiff(outcome=outcome, report=report, actions=actions)


# --------------------------------------------------------------------------
# TM-SO-02: productOrderId boundary validation
# --------------------------------------------------------------------------


def canonical_product_order_id(value: str) -> str | None:
    """The canonical UUID form of a ``productOrderId``, or None when the
    value is not a UUID (TM-SO-02 — product-ordering ids are server-assigned
    UUIDs, so anything outside UUID form — including ``/``, ``..`` or any
    other path-significant characters — is rejected at every boundary)."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def validate_product_order_id(value: str, *, field_name: str = "productOrderId") -> str:
    """Validate a ``productOrderId`` at a boundary; raise a TMF 400 naming
    the field when it is not a UUID (TM-SO-02). Returns the canonical form.

    Applied at **every** boundary carrying the id: the sync command body, the
    ``GET /decomposition/{productOrderId}`` path parameter, the
    ``productOrderId`` collection filter and the async ``orderid`` extension.
    """
    canonical = canonical_product_order_id(value) if isinstance(value, str) else None
    if canonical is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field_name} must be a UUID",
        )
    return canonical


# --------------------------------------------------------------------------
# 3.6 Async error-classification predicate
# --------------------------------------------------------------------------

#: Statuses for which retrying cannot help (design §3.6): the consumer logs
#: and acks — including a **committed business decomposition failure** (the
#: ``failed`` run row + ``DecompositionFailedEvent`` are durable, so
#: redelivery cannot help and would re-publish nothing). Everything else
#: (503 dependency/policy/OCC, unexpected 500) is transient: raise → SQS
#: redelivery → DLQ after maxReceiveCount 5.
PERMANENT_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404, 409})


def is_permanent(exc: BaseException) -> bool:
    """True when retrying cannot help: the consumer logs and acks.

    Two further permanent (ack) cases never reach this predicate as
    exceptions — the **state-gate no-op** (TM-SO-01: the handler returns a
    no-op result, no run row) and a **non-UUID ``orderid`` extension**
    (TM-SO-02: raised as a 400-class error before any outbound call) — both
    are covered by the classification unit tests.
    """
    return isinstance(exc, TmfApiError) and exc.kind.value in PERMANENT_STATUSES
