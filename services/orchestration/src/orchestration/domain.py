"""Pure domain logic — no I/O (tasks 3.1-3.3).

The plan/item state machines (``pending → running → waiting → completed``
with the ``fallout``/``skipped``/``compensating``/``cancelled``/
``rolled_over`` branches), the ready-item computation (hold freezes, skip
makes dependents eligible), the plan/order roll-up, the upstream report
signal mapping table, the PONR-fact computation (monotonic, ancestor-
propagating), the control-callback validation rule table (TM-ORCH-02) and
the amendment diff engine / cancellation plan.

Nothing in this module performs I/O: every function is a pure function of
its arguments. Row-shaped dicts from :mod:`orchestration.repository`
convert into the frozen views below via ``from_row``; the callers
(coordinator, commands, item execution) own all persistence, transactions
and OCC.

Interpretation notes (raised on the board — see the change handoff):

* The item-state enum (m-1117) includes ``failed``, but the pinned design's
  transition list does not name an entry path into it. This module treats
  ``failed`` as a terminal state reachable only from ``fallout``
  (``fallout → failed`` — the failure is finalized when no further operator
  recovery is expected); every other entry is rejected.
* The control-callback rule table (task 3.2) follows the task text and the
  security-pinned rule (board m-1122): ``retry`` is accepted in
  ``wait-for-operator`` regardless of PONR position — PONR governs
  cancellation and amendment (spec: "PONR governs cancellation and
  amendment of plan items"), not operator retry. The design's table wording
  adds "at/past PONR" to retry's rejection list; that divergence is raised
  as a challenge to technical-designer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

__all__ = [
    "DEPENDENCY_SATISFIED_STATES",
    "ITEM_IN_FLIGHT_STATES",
    "ITEM_STATES",
    "ITEM_TERMINAL_STATES",
    "ITEM_TRANSITIONS",
    "PLAN_STATES",
    "PLAN_TRANSITIONS",
    "REASON_AT_PONR",
    "REASON_PAST_PONR",
    "REASON_PHASE_NOT_ELIGIBLE",
    "REASON_TERMINAL",
    "REASON_UNKNOWN_COMMAND",
    "REPORT_SIGNALS",
    "SIGNAL_ASSESSMENT_COMPLETE",
    "SIGNAL_CANCELLATION_CONFIRMED",
    "SIGNAL_FIRST_ACTIVITY",
    "SIGNAL_WORK_COMPLETE",
    "SIGNAL_WORK_FAILED",
    "SIGNAL_WORK_MUST_STOP",
    "SIGNAL_WORK_PARTIAL",
    "WAIT_FOR_COMPLETION",
    "WAIT_FOR_OPERATOR",
    "ControlCommand",
    "ControlDecision",
    "OrderStatusCounts",
    "PlanView",
    "PonrPosition",
    "can_transition_item",
    "can_transition_plan",
    "compute_order_status_counts",
    "compute_past_ponr",
    "compute_plan_jeopardy",
    "compute_plan_rollup",
    "compute_ponr_position",
    "compute_ready_items",
    "map_report_signals",
    "signal_assessment_complete",
    "signal_cancellation_confirmed",
    "signal_first_activity",
    "signal_work_complete",
    "signal_work_failed",
    "signal_work_must_stop",
    "signal_work_partial",
    "validate_control",
]

# --------------------------------------------------------------------------
# State sets (contract enums — m-1117; design › Data model)
# --------------------------------------------------------------------------

#: The eleven plan-item states (``job.state`` enum).
ITEM_STATES: Final[frozenset[str]] = frozenset(
    {
        "pending",
        "running",
        "waiting",
        "completed",
        "failed",
        "fallout",
        "skipped",
        "compensating",
        "compensated",
        "cancelled",
        "rolled_over",
    }
)
#: Terminal item states — no further transition leaves them. ``failed`` is
#: terminal (a finalized failure); see the module docstring's interpretation
#: note for its single entry path.
ITEM_TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {"completed", "failed", "skipped", "compensated", "cancelled"}
)
#: In-flight item states — the complement of the terminal states.
ITEM_IN_FLIGHT_STATES: Final[frozenset[str]] = ITEM_STATES - ITEM_TERMINAL_STATES

#: The seven plan states (``processFlow.state`` enum; ``partial``/``failed``/
#: ``cancelling`` are the additive Galaxy extensions, m-1117).
PLAN_STATES: Final[frozenset[str]] = frozenset(
    {"active", "hold", "completed", "partial", "failed", "cancelling", "cancelled"}
)

#: The dependency states that satisfy a dependent item — skip makes
#: dependents eligible (design › Ready-item computation).
DEPENDENCY_SATISFIED_STATES: Final[frozenset[str]] = frozenset({"completed", "skipped"})

# --------------------------------------------------------------------------
# State machines (task 3.1)
# --------------------------------------------------------------------------

#: The pinned item state machine (design › Plan coordinator › State
#: transitions; ADR-0020). Every edge and its trigger:
#:
#: - ``pending → running`` — the coordinator's conditional start (D3).
#: - ``pending → cancelled`` — cancellation before any item starts (in-Tx).
#: - ``running → waiting`` — the execution entered ``wait-for-completion``.
#: - ``running → completed`` — sync completion mode.
#: - ``running → fallout`` — step retries exhausted / non-retryable failure.
#: - ``running → compensating`` — cancel/compensate accepted pre-PONR (saga).
#: - ``running → cancelled`` — cancel pre-PONR with no compensations to run.
#: - ``running → rolled_over`` — the rollover guard fired (continuation).
#: - ``waiting → completed`` — the callback/poll resolved successfully.
#: - ``waiting → fallout`` — polling exhausted / step timeout.
#: - ``waiting → compensating`` / ``waiting → cancelled`` /
#:   ``waiting → skipped`` — control callbacks accepted pre-PONR.
#: - ``fallout → running`` — the operator's retry (new attempt).
#: - ``fallout → skipped`` — the operator's skip (dependents become
#:   eligible).
#: - ``fallout → compensating`` / ``fallout → cancelled`` — the operator's
#:   compensate/cancel pre-PONR.
#: - ``fallout → failed`` — the failure is finalized (interpretation note in
#:   the module docstring).
#: - ``compensating → compensated`` / ``compensating → cancelled`` — the
#:   saga ends.
#: - ``rolled_over → running`` — the ``g+1`` execution's ``load-context``
#:   continues from ``resume_state`` (no dependent start, no upstream
#:   report, no re-publish — D5).
ITEM_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "pending": frozenset({"running", "cancelled"}),
    "running": frozenset(
        {"waiting", "completed", "fallout", "compensating", "cancelled", "rolled_over"}
    ),
    "waiting": frozenset(
        {"completed", "fallout", "compensating", "cancelled", "skipped"}
    ),
    "fallout": frozenset({"running", "skipped", "compensating", "cancelled", "failed"}),
    "compensating": frozenset({"compensated", "cancelled"}),
    "rolled_over": frozenset({"running"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "skipped": frozenset(),
    "compensated": frozenset(),
    "cancelled": frozenset(),
}

#: The pinned plan state machine (design › State transitions):
#: ``active ↔ hold``, ``active → completed``, ``active → partial|failed``
#: (terminal-with-failures), ``active → cancelling → cancelled``. A hold
#: freezes progress; ``cancelling`` reaches ``cancelled`` only once every
#: item is terminal (D8).
PLAN_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "active": frozenset({"hold", "completed", "partial", "failed", "cancelling"}),
    "hold": frozenset({"active"}),
    "cancelling": frozenset({"cancelled"}),
    "completed": frozenset(),
    "partial": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


def can_transition_item(current: str, target: str) -> bool:
    """True when the item state machine allows ``current → target``. An
    unknown state allows nothing."""
    return target in ITEM_TRANSITIONS.get(current, frozenset())


def can_transition_plan(current: str, target: str) -> bool:
    """True when the plan state machine allows ``current → target``. An
    unknown state allows nothing."""
    return target in PLAN_TRANSITIONS.get(current, frozenset())


# --------------------------------------------------------------------------
# Views (the fields the domain functions read)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemView:
    """A plan item as the domain functions see it (built from a
    ``orchestration.repository`` row dict)."""

    id: str
    state: str
    depends_on: tuple[str, ...] = ()
    ponr: bool = False
    past_ponr: bool = False
    jeopardy: bool = False
    service_order_item_id: str = ""
    site_id: str | None = None
    step_id: str = ""
    #: The fingerprint of the service-order-item characteristics this item
    #: was built from (task 3.3 diff engine). ``None`` when the caller does
    #: not supply one — the diff then treats the item as unchanged.
    input_fingerprint: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ItemView:
        depends = row.get("depends_on") or []
        site_id = row.get("site_id")
        return cls(
            id=str(row["id"]),
            state=str(row["state"]),
            depends_on=tuple(str(dep) for dep in depends),
            ponr=bool(row.get("ponr", False)),
            past_ponr=bool(row.get("past_ponr", False)),
            jeopardy=bool(row.get("jeopardy", False)),
            service_order_item_id=str(row.get("service_order_item_id", "")),
            site_id=None if site_id is None else str(site_id),
            step_id=str(row.get("step_id", "")),
            input_fingerprint=None,
        )


@dataclass(frozen=True)
class PlanView:
    """A plan as the domain functions see it (built from a
    ``orchestration.repository`` row dict)."""

    id: str
    state: str
    generation: int
    jeopardy: bool = False
    hold_reason: str | None = None
    cancellation_ref: str | None = None
    last_applied_revision_ref: str | None = None
    service_order_id: str = ""
    product_order_id: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> PlanView:
        return cls(
            id=str(row["id"]),
            state=str(row["state"]),
            generation=int(row["generation"]),
            jeopardy=bool(row.get("jeopardy", False)),
            hold_reason=row.get("hold_reason"),
            cancellation_ref=row.get("cancellation_ref"),
            last_applied_revision_ref=row.get("last_applied_revision_ref"),
            service_order_id=str(row.get("service_order_id", "")),
            product_order_id=str(row.get("product_order_id", "")),
        )


# --------------------------------------------------------------------------
# Ready-item computation (task 3.1)
# --------------------------------------------------------------------------


def compute_ready_items(*, plan_state: str, items: Sequence[ItemView]) -> list[str]:
    """The ready-item computation (design › Plan coordinator › Ready-item
    computation).

    An item is ready when ``state == 'pending'`` **and** every id in
    ``depends_on`` is in ``{completed, skipped}`` (skip makes dependents
    eligible) **and** the plan is ``active`` — a hold freezes progress and a
    ``cancelling`` plan starts nothing. Dependency edges are resolved here in
    Python, never in SQL. A dangling dependency (an id with no row) is never
    satisfied. The result follows the input order (deterministic).
    """
    if plan_state != "active":
        return []
    by_id = {item.id: item for item in items}
    ready: list[str] = []
    for item in items:
        if item.state != "pending":
            continue
        satisfied = True
        for dep_id in item.depends_on:
            dep = by_id.get(dep_id)
            if dep is None or dep.state not in DEPENDENCY_SATISFIED_STATES:
                satisfied = False
                break
        if satisfied:
            ready.append(item.id)
    return ready


# --------------------------------------------------------------------------
# Plan / order roll-up (task 3.1)
# --------------------------------------------------------------------------


def compute_plan_jeopardy(*, items: Sequence[ItemView]) -> bool:
    """The plan's rolled-up jeopardy flag: any item in jeopardy (D6). The
    per-item flag clears on recovery or due-date arrival; the plan flag is
    always derived from the item rows, never accumulated."""
    return any(item.jeopardy for item in items)


@dataclass(frozen=True)
class OrderStatusCounts:
    """The ``orchestration_order_status`` counters, derived from the item
    rows (never accumulated — design › Data model)."""

    items_total: int
    items_completed: int
    items_running: int
    items_pending: int
    items_failed: int


def compute_order_status_counts(*, items: Sequence[ItemView]) -> OrderStatusCounts:
    """``items_running`` counts running **and** waiting items — both are
    in-progress work ("any running/waiting → inProgress-equivalent", task
    3.1); the table carries no separate waiting counter."""
    return OrderStatusCounts(
        items_total=len(items),
        items_completed=sum(1 for item in items if item.state == "completed"),
        items_running=sum(1 for item in items if item.state in {"running", "waiting"}),
        items_pending=sum(1 for item in items if item.state == "pending"),
        items_failed=sum(1 for item in items if item.state == "failed"),
    )


def compute_plan_rollup(*, plan_state: str, items: Sequence[ItemView]) -> str | None:
    """The plan state the item rows roll up to, or ``None`` when the items
    do not move the plan (design › State transitions; task 3.1).

    - every item ``completed`` → ``completed`` (from ``active``)
    - every item terminal, ≥1 completed, ≥1 failed/skipped → ``partial``
    - every item terminal, 0 completed, ≥1 failed → ``failed``
    - a ``cancelling`` plan with every item terminal → ``cancelled`` (the
      plan ends ``cancelled`` only once every item is terminal — D8)

    ``hold`` freezes the roll-up (no transition); terminal plan states are
    final; an empty item list never moves the plan. A terminal item set with
    no completed and no failed item (all skipped/compensated/cancelled)
    rolls up to ``partial`` — terminal-without-completions, the softer of
    the two terminal-with-failures states.
    """
    if not items:
        return None
    states = [item.state for item in items]
    if not all(state in ITEM_TERMINAL_STATES for state in states):
        return None
    if plan_state == "cancelling":
        return "cancelled"
    if plan_state != "active":
        return None
    completed = sum(1 for state in states if state == "completed")
    if completed == len(states):
        return "completed"
    if completed > 0:
        return "partial"
    if any(state == "failed" for state in states):
        return "failed"
    return "partial"


# --------------------------------------------------------------------------
# Upstream report signal mapping (task 3.1; design › Upstream reporting)
# --------------------------------------------------------------------------

SIGNAL_FIRST_ACTIVITY: Final = "firstActivity"
SIGNAL_WORK_COMPLETE: Final = "workComplete"
SIGNAL_WORK_PARTIAL: Final = "workPartial"
SIGNAL_WORK_FAILED: Final = "workFailed"
SIGNAL_WORK_MUST_STOP: Final = "workMustStop"
SIGNAL_ASSESSMENT_COMPLETE: Final = "assessmentComplete"
SIGNAL_CANCELLATION_CONFIRMED: Final = "cancellationConfirmed"

#: The seven mapped signals (design › Upstream reporting).
#: ``informationRequired`` / ``informationProvided`` (customer-info waits)
#: are reserved for a future step type and are never emitted today.
REPORT_SIGNALS: Final[tuple[str, ...]] = (
    SIGNAL_FIRST_ACTIVITY,
    SIGNAL_WORK_COMPLETE,
    SIGNAL_WORK_PARTIAL,
    SIGNAL_WORK_FAILED,
    SIGNAL_WORK_MUST_STOP,
    SIGNAL_ASSESSMENT_COMPLETE,
    SIGNAL_CANCELLATION_CONFIRMED,
)


def signal_first_activity(
    *, items: Sequence[ItemView], had_running_before: bool
) -> bool:
    """``firstActivity`` — the first item starts (nothing running before).
    The caller supplies ``had_running_before`` from the pre-transaction
    state (events are triggers, not data sources)."""
    if had_running_before:
        return False
    return any(item.state in {"running", "waiting"} for item in items)


def signal_work_complete(*, items: Sequence[ItemView]) -> bool:
    """``workComplete`` — all items ``completed``."""
    return bool(items) and all(item.state == "completed" for item in items)


def signal_work_partial(*, items: Sequence[ItemView]) -> bool:
    """``workPartial`` — all terminal, ≥1 completed, some failed/skipped,
    no work left."""
    if not items or not all(item.state in ITEM_TERMINAL_STATES for item in items):
        return False
    completed = sum(1 for item in items if item.state == "completed")
    partialish = sum(1 for item in items if item.state in {"failed", "skipped"})
    return completed >= 1 and partialish >= 1


def signal_work_failed(*, items: Sequence[ItemView]) -> bool:
    """``workFailed`` — all terminal, 0 completed, failures, no work left."""
    if not items or not all(item.state in ITEM_TERMINAL_STATES for item in items):
        return False
    completed = sum(1 for item in items if item.state == "completed")
    return completed == 0 and any(item.state == "failed" for item in items)


def signal_work_must_stop(*, items: Sequence[ItemView], plan_state: str) -> bool:
    """``workMustStop`` — cancellation accepted, running items exist."""
    if plan_state != "cancelling":
        return False
    return any(item.state in ITEM_IN_FLIGHT_STATES for item in items)


def signal_assessment_complete(*, items: Sequence[ItemView], plan_state: str) -> bool:
    """``assessmentComplete`` — all pre-PONR items compensated/cancelled,
    post-PONR reported. Cancellation accepted, every item terminal, and the
    per-item fates are consistent with PONR discipline: post-PONR items ran
    to a natural end (``completed``/``failed`` — never compensated or
    cancelled in place), pre-PONR items ended in any terminal state."""
    if plan_state not in {"cancelling", "cancelled"}:
        return False
    if not items or not all(item.state in ITEM_TERMINAL_STATES for item in items):
        return False
    for item in items:
        if item.past_ponr and item.state not in {"completed", "failed"}:
            return False
    return True


def signal_cancellation_confirmed(
    *, items: Sequence[ItemView], plan_state: str
) -> bool:
    """``cancellationConfirmed`` — the plan ``cancelled`` (every item
    terminal; the transition guard enforces it)."""
    return (
        plan_state == "cancelled"
        and bool(items)
        and all(item.state in ITEM_TERMINAL_STATES for item in items)
    )


def map_report_signals(
    *,
    items: Sequence[ItemView],
    plan_state: str,
    had_running_before: bool,
) -> list[str]:
    """The report signal mapping table (design › Upstream reporting) applied
    to one snapshot, in table order. The caller (coordinator) sends the
    mapped signals upstream with ``Idempotency-Key``
    ``<planId>-<signal>-<generation>``; a redelivered report replays the
    original result, and a 409 is retried via redelivery, never fatal (D9)."""
    signals: list[str] = []
    if signal_first_activity(items=items, had_running_before=had_running_before):
        signals.append(SIGNAL_FIRST_ACTIVITY)
    if signal_work_complete(items=items):
        signals.append(SIGNAL_WORK_COMPLETE)
    if signal_work_partial(items=items):
        signals.append(SIGNAL_WORK_PARTIAL)
    if signal_work_failed(items=items):
        signals.append(SIGNAL_WORK_FAILED)
    if signal_work_must_stop(items=items, plan_state=plan_state):
        signals.append(SIGNAL_WORK_MUST_STOP)
    if signal_assessment_complete(items=items, plan_state=plan_state):
        signals.append(SIGNAL_ASSESSMENT_COMPLETE)
    if signal_cancellation_confirmed(items=items, plan_state=plan_state):
        signals.append(SIGNAL_CANCELLATION_CONFIRMED)
    return signals


# --------------------------------------------------------------------------
# PONR-fact computation (task 3.1; design › Upstream reporting)
# --------------------------------------------------------------------------

PonrPosition = Literal["pre", "at", "past"]


def compute_past_ponr(
    *,
    item: ItemView,
    items: Sequence[ItemView],
    already_past_ponr: bool = False,
) -> bool:
    """The PONR-fact computation — **monotonic, true-only**.

    True when the fact already holds (``already_past_ponr`` or the row's
    ``past_ponr``), when the item's own PONR-flagged step completed, or when
    any transitive ``depends_on`` ancestor is PONR-flagged and completed
    (ancestor propagation). Cycle-safe: a visited set bounds the walk.
    """
    if already_past_ponr or item.past_ponr:
        return True
    if item.ponr and item.state == "completed":
        return True
    by_id = {candidate.id: candidate for candidate in items}
    seen: set[str] = set()
    stack = list(item.depends_on)
    while stack:
        dep_id = stack.pop()
        if dep_id in seen:
            continue
        seen.add(dep_id)
        ancestor = by_id.get(dep_id)
        if ancestor is None:
            continue
        if (ancestor.ponr and ancestor.state == "completed") or ancestor.past_ponr:
            return True
        stack.extend(ancestor.depends_on)
    return False


def compute_ponr_position(*, item: ItemView, items: Sequence[ItemView]) -> PonrPosition:
    """The PONR position the control-callback rule table (task 3.2) and the
    diff engine (task 3.3) classify against:

    - ``past`` — the monotonic fact holds (own PONR-flagged step completed,
      or a transitive ancestor PONR-flagged and completed);
    - ``at`` — the item's current step **is** the PONR-flagged step (the
      item is in flight on it — "at PONR" per the pinned rule);
    - ``pre`` — neither.
    """
    if compute_past_ponr(item=item, items=items):
        return "past"
    if item.ponr and item.state != "pending" and item.state in ITEM_IN_FLIGHT_STATES:
        return "at"
    return "pre"


# --------------------------------------------------------------------------
# Control-callback validation (task 3.2; TM-ORCH-02 — the PONR TOCTOU rule)
# --------------------------------------------------------------------------

#: The two wait phases a control callback can land in. Any other phase (the
#: execution's own phase name from ``load-context``) is never eligible.
WAIT_FOR_COMPLETION: Final = "wait-for-completion"
WAIT_FOR_OPERATOR: Final = "wait-for-operator"

#: The control commands (ADR-0020 decision 3: one active callback per wait
#: carries result **or** control).
ControlCommand = Literal["cancel", "compensate", "amend", "retry", "skip"]

# Stable rejection reason codes (audit-friendly; the caller logs them with
# the correlation id — design › Workflows › Control-callback validation).
REASON_TERMINAL: Final = "terminal"
REASON_AT_PONR: Final = "at-ponr"
REASON_PAST_PONR: Final = "past-ponr"
REASON_PHASE_NOT_ELIGIBLE: Final = "phase-not-eligible"
REASON_UNKNOWN_COMMAND: Final = "unknown-command"


@dataclass(frozen=True)
class ControlDecision:
    """The rule table's verdict: ``accept``, or ``reject(reason)`` with a
    stable reason code. A rejection is **no-op + audit, never a state
    change** — the caller re-enters the same wait with a fresh callback id
    (the rollover guard applies), so the item keeps waiting instead of dying
    on a mis-sequenced command."""

    accepted: bool
    reason: str | None = None


#: The pinned rule table (design › Workflows › Control-callback validation;
#: TM-ORCH-02; board m-1122). Command → (accepted phases, requires pre-PONR):
#:
#: | Command      | Accepted only in                                      |
#: |--------------|-------------------------------------------------------|
#: | ``cancel``   | ``wait-for-completion`` (pre-PONR) or ``wait-for-operator`` |
#: | ``compensate`` | ``wait-for-completion`` (pre-PONR) or ``wait-for-operator`` |
#: | ``amend``    | ``wait-for-completion`` (pre-PONR) only               |
#: | ``retry``    | ``wait-for-operator`` only (the item is in fallout)   |
#: | ``skip``     | ``wait-for-operator`` or a pre-PONR ``wait-for-completion`` |
#:
#: ``retry`` carries ``requires_pre_ponr=False`` per the task text and the
#: security-pinned rule (m-1122: "retry/skip accepted only in their
#: applicable wait phase") — PONR governs cancellation and amendment (spec:
#: "PONR governs cancellation and amendment of plan items"), not operator
#: retry; the design table's "at/past PONR" wording on retry is raised as a
#: challenge to technical-designer (see the module docstring).
_CONTROL_RULES: Final[dict[str, tuple[frozenset[str], bool]]] = {
    "cancel": (frozenset({WAIT_FOR_COMPLETION, WAIT_FOR_OPERATOR}), True),
    "compensate": (frozenset({WAIT_FOR_COMPLETION, WAIT_FOR_OPERATOR}), True),
    "amend": (frozenset({WAIT_FOR_COMPLETION}), True),
    "retry": (frozenset({WAIT_FOR_OPERATOR}), False),
    "skip": (frozenset({WAIT_FOR_COMPLETION, WAIT_FOR_OPERATOR}), True),
}


def validate_control(
    command: str,
    phase: str,
    ponr_position: PonrPosition,
    terminal: bool,
) -> ControlDecision:
    """The control-callback validation rule table as a pure function
    (TM-ORCH-02 — the pinned PONR TOCTOU rule).

    The execution is the authoritative state machine: on receipt of **any**
    ``{kind: "control"}`` callback it re-validates the command against its
    own current phase and PONR position **before** acting — the coordinator's
    pre-send state check is an optimization, not the guarantee, because
    between that check and the callback landing the item can complete and
    cross PONR.

    ``ponr_position`` comes from :func:`compute_ponr_position` (``load-context``
    knows the pattern's PONR-flagged step): ``"at"`` means the current step
    **is** the PONR-flagged step; ``"past"`` is the monotonic fact. Check
    order: terminal → PONR (for PONR-governed commands) → phase. An unknown
    command is rejected, never guessed.

    A rejection is **no-op + audit, never a state change**: the item state,
    ``past_ponr``, the plan and the outbox are untouched; the caller writes a
    structured audit entry (Powertools, correlation id, command, reason) and
    re-enters the same wait phase with a fresh callback id. This is what
    makes "items past PONR MUST NOT be changed in place" hold even when a
    cancel/amend control callback lands after the item crossed PONR — the
    saga simply never runs.
    """
    rule = _CONTROL_RULES.get(command)
    if rule is None:
        return ControlDecision(accepted=False, reason=REASON_UNKNOWN_COMMAND)
    allowed_phases, requires_pre_ponr = rule
    if terminal:
        return ControlDecision(accepted=False, reason=REASON_TERMINAL)
    if requires_pre_ponr:
        if ponr_position == "past":
            return ControlDecision(accepted=False, reason=REASON_PAST_PONR)
        if ponr_position == "at":
            return ControlDecision(accepted=False, reason=REASON_AT_PONR)
    if phase not in allowed_phases:
        return ControlDecision(accepted=False, reason=REASON_PHASE_NOT_ELIGIBLE)
    return ControlDecision(accepted=True)
