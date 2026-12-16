"""The pure status materialization (design §6 — task 3.2).

The **single implementation** the four readers all call (the status
endpoint, the listing, the dispatcher's delivery, the record read — they
always agree):

    if work.cancelledAt:            return "cancelled"   # wins any time pre-terminal
    if now_ms >= plan.terminalAtMs: return plan.finalOutcome
    current = "pending"
    for t in plan.transitions:      # ordered; terminal excluded from this loop
        if now_ms >= t.plannedAtMs: current = t.status
    return current

Properties by construction: plausible transitions only (the last reached
state of an ordered progression — a state is never skipped); completed work
remains retrievable (the plan persists); polling completes work whose
callback was late (no delivery machinery in the path).

Clock skew (design §6): the plan has exactly one writer (the accept
handler); every reader compares its own ``now`` against the **persisted**
``plannedAtMs`` values — a status read and a delivery agree because they
call this same pure function on the same plan.
"""

from __future__ import annotations

from typing import Any

__all__ = ["materialize"]


def materialize(work: dict[str, Any], now_ms: int) -> str:
    """The materialized status of ``work`` at ``now_ms`` (epoch millis).

    ``work`` is the stored ``WORK#`` item (or any dict carrying
    ``cancelledAt`` and ``outcomePlan``).
    """
    if work.get("cancelledAt") is not None:
        return "cancelled"  # cancellation wins, any time pre-terminal
    plan = work.get("outcomePlan") or {}
    transitions: list[dict[str, Any]] = plan.get("transitions") or []
    terminal_at = plan.get("terminalAtMs")
    if terminal_at is not None and now_ms >= int(terminal_at):
        return str(plan.get("finalOutcome") or "completed")
    current = "pending"
    for transition in transitions:
        if now_ms >= int(transition["plannedAtMs"]):
            current = str(transition["status"])
    return current
