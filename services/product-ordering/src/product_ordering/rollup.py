"""The umbrella roll-up applier (design › Workflows › umbrella roll-up applier;
ADR-0034; task 3.1).

The roll-up is a pure function of the counting child states held in the same
DSQL database, applied **synchronously inside the triggering transaction**:

- :func:`apply_rollup` loads the umbrella row and its counting children
  (``order_classification = 'child'`` — child-order revisions are excluded;
  the composite ``product_order_parent_idx`` serves the children query), maps
  them with :func:`product_ordering.domain.map_rollup`, and — only when the
  mapped state differs — applies the transition through the internal-only
  roll-up transition set and writes the parent
  ``ProductOrderStateChangeEvent`` outbox row in the **same** transaction;
- :func:`apply_child_rollup` resolves the parent of a changed/accepted child
  order (``parent_order_id``) and delegates to :func:`apply_rollup`.

Guards: the umbrella's own-flow states (``pending``, ``held``, the
cancellation states, ``cancelled``, ``rejected``) and the final roll-up states
(``completed``, ``failed``, ``partial``) are never overwritten; an umbrella is
never moved back from ``inProgress`` to ``acknowledged``; zero children never
map to a completion outcome. A no-op returns ``None`` and writes nothing.

Every applied roll-up transition is also a state transition of the umbrella
order and writes one ``stateChange`` audit entry in the **same** transaction
(the delivered audit requirement: every state transition of an order appears in
the immutable trail with old/new values, actor, correlation id and order id —
F-04).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.audit import ActorType
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow

from product_ordering import audit, domain, events, repository

__all__ = ["apply_child_rollup", "apply_rollup"]

#: Load the umbrella's own state and classification (fixed literal, bound id).
_LOAD_UMBRELLA = (
    "SELECT state, order_classification, external_id FROM product_order WHERE id = %s"
)
#: Load the counting child states — one indexed query served by
#: ``product_order_parent_idx`` (``(parent_order_id, order_classification)``).
#: The classification is a bound parameter (``'child'``), never SQL text.
_LOAD_CHILD_STATES = (
    "SELECT state FROM product_order "
    "WHERE parent_order_id = %s AND order_classification = %s"
)
#: Resolve the parent of a child order (the roll-up key).
_LOAD_PARENT_ORDER_ID = "SELECT parent_order_id FROM product_order WHERE id = %s"


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def apply_rollup(
    conn: Executor,
    umbrella_id: str,
    *,
    correlation_id: str = "",
    actor: tuple[str, ActorType] | None = None,
) -> OutboxRow | None:
    """Re-evaluate an umbrella's roll-up and apply a changing state.

    Returns the parent ``ProductOrderStateChangeEvent`` outbox row when a
    transition was applied (written in the caller's transaction, together with
    exactly one ``stateChange`` audit entry for the umbrella); returns ``None``
    when nothing changed (own-flow/final guard, non-umbrella row, unchanged
    mapping, no back-move to ``acknowledged``, or zero children).

    ``actor`` is the triggering actor (the submitter of the child change or the
    async intake system); when omitted it is resolved from the request's
    verified caller, falling back to the component/``system`` actor for an
    internal step (never anonymous).
    """
    umbrella_rows = _rows_of(conn.execute(_LOAD_UMBRELLA, (umbrella_id,)))
    if not umbrella_rows:
        return None
    current_state = str(umbrella_rows[0][0])
    if umbrella_rows[0][1] != "umbrella":
        return None
    # Own-flow and final states are never overwritten by the roll-up.
    if current_state in domain.OWN_FLOW_STATES or current_state in domain.FINAL_STATES:
        return None

    child_rows = _rows_of(conn.execute(_LOAD_CHILD_STATES, (umbrella_id, "child")))
    mapped = domain.map_rollup(str(row[0]) for row in child_rows)
    if mapped == current_state:
        return None
    # Never move an in-progress umbrella back to acknowledged.
    if current_state == "inProgress" and mapped == "acknowledged":
        return None
    domain.validate_rollup_transition(current_state, mapped)
    repository.update_order_state(conn, umbrella_id, mapped)
    umbrella_external_id = (
        str(umbrella_rows[0][2]) if umbrella_rows[0][2] is not None else None
    )
    resolved_actor = actor if actor is not None else audit.actor_for(current_caller())
    audit.write(
        conn,
        entity_type="productOrder",
        entity_id=umbrella_external_id or umbrella_id,
        action="stateChange",
        actor=resolved_actor,
        correlation_id=correlation_id,
        order_id=umbrella_id,
        old_values={"state": current_state},
        new_values={"state": mapped},
    )
    return events.write_state_change_event(
        conn, order_id=umbrella_id, state=mapped, correlation_id=correlation_id
    )


def apply_child_rollup(
    conn: Executor,
    child_id: str,
    *,
    correlation_id: str = "",
    actor: tuple[str, ActorType] | None = None,
) -> OutboxRow | None:
    """Re-evaluate the parent umbrella of a changed/accepted child order.

    Returns the parent outbox row when the umbrella transitioned, else
    ``None`` (no parent linked, or no roll-up change).
    """
    rows = _rows_of(conn.execute(_LOAD_PARENT_ORDER_ID, (child_id,)))
    if not rows or rows[0][0] is None:
        return None
    return apply_rollup(
        conn, str(rows[0][0]), correlation_id=correlation_id, actor=actor
    )
