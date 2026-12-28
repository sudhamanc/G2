"""The ``project_management.evaluator`` Lambda — the 5-minute scheduled
derived-date evaluation (add-four-date-model, task 4.6; design › Workflows ›
Project-management evaluator; ADR-0037).

EventBridge Scheduler invokes :func:`handler` every 5 minutes (timeout 60 s,
memory 512 MB — configured in the project-management stack). The handler
ignores the scheduler payload, reads the scheduling defaults once through the
cached shared reader (the snapshot lead time for lazy backfill; the live
at-risk window), generates one correlation id for the pass and walks the
non-final ``project_order`` rows in keyset order by ``id`` (page 100).

Each order is evaluated in **one order-scoped transaction**:

- lazy-backfill the order snapshot when NULL (``acceptance_date`` from
  ``created_at``, ``lead_time_days`` from the current default,
  ``product_dependencies`` ``[]``);
- recompute the site services, the site roll-up and the milestone with
  ``galaxy_common.scheduling`` through
  :func:`project_management.projection.recompute_order` — diff against the
  persisted columns, update only changed rows and write one
  ``SiteStateChangeEvent`` / ``MilestoneStateChangeEvent`` per transition;
- roll the milestone jeopardy up from its order items' rows.

The committed outbox rows are published post-commit. Time-driven transitions
only: the evaluation is a pure diff, so a repeated, overlapping or restarted
pass converges and publishes nothing when nothing changed. Complete, failed,
partial, cancelled and rejected orders are skipped (:data:`FINAL_ORDER_STATES`
— SV-ADV-2: they never transition further). A failing order is absorbed
(logged, counted) and the pass continues; the next pass converges.

Metrics (design › Workflows):

- ``ProjectEvaluatorOrders`` — one per order evaluated successfully;
- ``ProjectDerivedStatusTransitions`` — one per resource whose persisted
  derived status changed (site service, site or milestone);
- ``ProjectEvaluatorTransitions`` — one per transition event written;
- ``SchedulingConfigFallbacks`` — emitted by the shared scheduling-defaults
  reader on fallback (same metrics namespace).

Logs carry identifiers (order id, correlation id) and counts only — never a
payload body, reason or secret.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor, _rows_of
from galaxy_common.events import OutboxRow
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.scheduling_config import get_scheduling_defaults

from project_management import deps, domain, events, projection, repository

__all__ = [
    "ACTIVE_ORDER_STATES",
    "EVALUATOR_PAGE_SIZE",
    "FINAL_ORDER_STATES",
    "OrderEvaluation",
    "evaluate_order",
    "handler",
    "list_active_order_page",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: Keyset page size for the active-order walk (design › Workflows).
EVALUATOR_PAGE_SIZE = 100

#: The final TMF622 order states — excluded from the evaluation (SV-ADV-2).
FINAL_ORDER_STATES: frozenset[str] = frozenset(
    {"completed", "failed", "partial", "cancelled", "rejected"}
)

#: The non-final TMF622 order states — the equivalent of
#: ``order_state NOT IN ('completed','failed','partial','cancelled','rejected')``
#: under the closed order-state enum (the delivered
#: ``_NON_TERMINAL_APPOINTMENT_STATUSES`` whitelist precedent): parameter-bound
#: through ``= ANY(%s)``, never interpolated.
ACTIVE_ORDER_STATES: tuple[str, ...] = (
    "pending",
    "held",
    "acknowledged",
    "inProgress",
    "assessingCancellation",
    "pendingCancellation",
)

#: The envelope type of the milestone transition event (built from the
#: component's event names so the diff check can never drift).
_MILESTONE_STATE_CHANGE_ENVELOPE = (
    f"galaxy.{events.COMPONENT}.{events.MILESTONE_STATE_CHANGE}"
)

_SELECT_ACTIVE_ORDERS = (
    "SELECT id, order_id FROM project_order "
    "WHERE order_state = ANY(%s) ORDER BY id LIMIT %s"
)
_SELECT_ACTIVE_ORDERS_AFTER = (
    "SELECT id, order_id FROM project_order "
    "WHERE order_state = ANY(%s) AND id > %s ORDER BY id LIMIT %s"
)


@dataclass(frozen=True)
class OrderEvaluation:
    """The committed result of one order's evaluation transaction."""

    rows: tuple[OutboxRow, ...]
    derived_status_transitions: int


def _now() -> datetime:
    """The evaluation clock (injectable in tests — fixed UTC instants)."""
    return datetime.now(UTC)


def list_active_order_page(
    conn: Executor,
    *,
    after_id: str | None = None,
    limit: int = EVALUATOR_PAGE_SIZE,
) -> list[dict[str, str]]:
    """One keyset page of non-final project orders ordered by ``id``.

    ``id > after_id`` keyset pagination avoids OFFSET drift as orders move
    into final states during the pass; the ordering column is the typed UUID
    primary key and every value is a bound parameter.
    """
    if after_id is None:
        result = conn.execute(_SELECT_ACTIVE_ORDERS, (list(ACTIVE_ORDER_STATES), limit))
    else:
        result = conn.execute(
            _SELECT_ACTIVE_ORDERS_AFTER,
            (list(ACTIVE_ORDER_STATES), after_id, limit),
        )
    return [{"id": str(row[0]), "order_id": str(row[1])} for row in _rows_of(result)]


def _status_value(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _derived_status_snapshot(
    conn: Executor, order_row_id: str
) -> dict[tuple[str, str], str | None]:
    """The persisted derived status of every resource of one order (the
    before/after inputs of the ``ProjectDerivedStatusTransitions`` counter)."""
    snapshot: dict[tuple[str, str], str | None] = {}
    for item in repository.get_order_items(conn, order_row_id):
        snapshot[("siteService", str(item["id"]))] = _status_value(
            item.get("derived_status")
        )
    milestone = repository.get_milestone_by_order(conn, order_row_id)
    if milestone is not None:
        snapshot[("milestone", str(milestone["id"]))] = _status_value(
            milestone.get("derived_status")
        )
    for site_id in repository.site_ids_for_order(conn, order_row_id):
        site = repository.get_site_by_id(conn, site_id)
        if site is not None:
            snapshot[("site", site_id)] = _status_value(site.get("derived_status"))
    return snapshot


def _envelope_type(row: OutboxRow) -> str:
    value = row.envelope.get("type")
    return value if isinstance(value, str) else ""


def _evaluate_order_rows(
    conn: Executor,
    order: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
) -> list[OutboxRow]:
    """Run the diff evaluation for one order inside the caller's transaction.

    The milestone jeopardy roll-up (the delivered ``domain.milestone_jeopardy``
    rule) runs first so a milestone event written by the recompute carries the
    rolled-up flag rather than a stale value; when only the jeopardy changed,
    the milestone transition event is written here (one per transition).
    """
    order_row_id = str(order["id"])
    order_id = str(order["order_id"])

    milestone = repository.get_milestone_by_order(conn, order_row_id)
    jeopardy_flipped = False
    if milestone is not None:
        items = repository.get_order_items(conn, order_row_id)
        jeopardy, reason = domain.milestone_jeopardy(items)
        if (
            milestone.get("jeopardy") != jeopardy
            or milestone.get("jeopardy_reason") != reason
        ):
            repository.update_milestone_jeopardy(
                conn,
                milestone_id=str(milestone["id"]),
                jeopardy=jeopardy,
                reason=reason,
            )
            milestone = {
                **milestone,
                "jeopardy": jeopardy,
                "jeopardy_reason": reason,
            }
            jeopardy_flipped = True

    rows = projection.recompute_order(
        conn,
        order,
        now=now,
        at_risk_window_days=at_risk_window_days,
        default_lead_time_days=default_lead_time_days,
    )

    if jeopardy_flipped and milestone is not None:
        milestone_id = str(milestone["id"])
        announced = any(
            _envelope_type(row) == _MILESTONE_STATE_CHANGE_ENVELOPE
            and row.envelope.get("subject") == milestone_id
            for row in rows
        )
        if not announced:
            updated = repository.get_milestone_by_id(conn, milestone_id) or milestone
            rows.append(
                events.write_milestone_state_change_event(
                    conn, row=updated, order_id=order_id
                )
            )
    return rows


def evaluate_order(
    order_id: str,
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
) -> OrderEvaluation:
    """Evaluate one order in one order-scoped transaction.

    A transaction failure propagates to the handler (which absorbs and logs
    it); the transaction rolls back, so the row changes and the outbox rows
    roll back together and no partial event set escapes.
    """

    def work(conn: Executor) -> OrderEvaluation:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            return OrderEvaluation(rows=(), derived_status_transitions=0)
        # A concurrent transition into a final state skips the order (it never
        # transitions further — SV-ADV-2).
        if str(order.get("order_state") or "") in FINAL_ORDER_STATES:
            return OrderEvaluation(rows=(), derived_status_transitions=0)
        order_row_id = str(order["id"])
        before = _derived_status_snapshot(conn, order_row_id)
        rows = _evaluate_order_rows(
            conn,
            order,
            now=now,
            at_risk_window_days=at_risk_window_days,
            default_lead_time_days=default_lead_time_days,
        )
        after = _derived_status_snapshot(conn, order_row_id)
        transitions = sum(1 for key, old in before.items() if after.get(key) != old)
        return OrderEvaluation(rows=tuple(rows), derived_status_transitions=transitions)

    return db.transaction(work, provider=deps.get_provider())


def _load_page(after_id: str | None) -> list[dict[str, str]]:
    """One keyset page of active orders in its own short read transaction."""

    def work(conn: Executor) -> list[dict[str, str]]:
        return list_active_order_page(
            conn, after_id=after_id, limit=EVALUATOR_PAGE_SIZE
        )

    return db.transaction(work, provider=deps.get_provider())


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The EventBridge Scheduler entry (rate 5 min).

    The scheduler payload is ignored: every pass evaluates every non-final
    order. One correlation id is generated for the pass and carried through
    every outbox row/event written (design › Handlers).
    """
    correlation_id = new_correlation_id()
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    now = _now()

    orders_evaluated = 0
    derived_status_transitions = 0
    transitions = 0
    failed_orders = 0
    after_id: str | None = None

    with use_correlation(correlation_id):
        while True:
            page = _load_page(after_id)
            if not page:
                break
            for entry in page:
                order_id = entry["order_id"]
                with use_correlation(correlation_id, order_id):
                    try:
                        evaluation = evaluate_order(
                            order_id,
                            now=now,
                            at_risk_window_days=window,
                            default_lead_time_days=default_lead,
                        )
                    except Exception as exc:  # noqa: BLE001 — absorb per order
                        failed_orders += 1
                        _logger.warning(
                            "order evaluation failed; absorbed (next pass converges)",
                            extra={
                                "orderId": order_id,
                                "correlation_id": correlation_id,
                                "error_type": type(exc).__name__,
                            },
                        )
                        continue

                    events.publish_rows(evaluation.rows, provider=deps.get_provider())
                    orders_evaluated += 1
                    _metrics.add_metric("ProjectEvaluatorOrders", "Count", 1)

                    if evaluation.derived_status_transitions:
                        derived_status_transitions += (
                            evaluation.derived_status_transitions
                        )
                        _metrics.add_metric(
                            "ProjectDerivedStatusTransitions",
                            "Count",
                            evaluation.derived_status_transitions,
                        )
                    if evaluation.rows:
                        transitions += len(evaluation.rows)
                        _metrics.add_metric(
                            "ProjectEvaluatorTransitions", "Count", len(evaluation.rows)
                        )

            after_id = page[-1]["id"]
            if len(page) < EVALUATOR_PAGE_SIZE:
                break

    _logger.info(
        "evaluator pass complete",
        extra={
            "orders_evaluated": orders_evaluated,
            "derived_status_transitions": derived_status_transitions,
            "transitions": transitions,
            "failed_orders": failed_orders,
        },
    )
    return {
        "ordersEvaluated": orders_evaluated,
        "derivedStatusTransitions": derived_status_transitions,
        "transitions": transitions,
        "failedOrders": failed_orders,
    }
