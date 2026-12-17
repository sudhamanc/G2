"""The ``orchestration.sweeper`` Lambda — EventBridge Scheduler reconciliation
(rate 5 min, design › D6).

Three scans, each committed with its outbox row:

1. **Raise jeopardy** for in-flight items (running/waiting) whose due date has
   passed the risk threshold without a step timer — ``GALAXY_JEOPARDY_RISK_
   THRESHOLD`` (default 0.2): the threshold is ``due_date − fraction × window``
   (the window is ``due_date − created_at``); an item already in jeopardy is
   skipped (the raise is idempotent via the flag).
2. **Clear jeopardy** whose due date has passed (overdue is no longer "at risk"
   — it is late) and on recovery.
3. **Re-invoke unconfirmed starts** — items ``running`` with no confirmed
   execution (``execution_arn`` null; the D3 safety net). The execution name +
   the state guard make the re-invoke safe (a duplicate invoke is a benign
   ``DurableExecutionAlreadyStarted``).

Every raise/clear commits with its outbox row (``PlanJeopardyRaisedEvent`` /
``PlanJeopardyClearedEvent``); the re-invoke is a post-commit async invoke.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common import db
from galaxy_common.observability import new_correlation_id, setup_observability
from orchestration import audit, deps, events, repository

__all__ = ["DEFAULT_RISK_THRESHOLD", "handler"]

_observability = setup_observability()
_logger = _observability.logger

#: The default risk threshold: due date − 20% of the item's window.
DEFAULT_RISK_THRESHOLD = 0.2


def _risk_threshold() -> float:
    raw = os.environ.get("GALAXY_JEOPARDY_RISK_THRESHOLD", "")
    try:
        return float(raw) if raw else DEFAULT_RISK_THRESHOLD
    except ValueError:
        return DEFAULT_RISK_THRESHOLD


def _parse(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _raise_jeopardy(correlation_id: str) -> list[str]:
    """Raise jeopardy for in-flight items past the risk threshold (each with
    its outbox row, one transaction)."""
    fraction = _risk_threshold()
    now = datetime.now(UTC)

    def work(conn: Any) -> list[str]:
        raised: list[str] = []
        for item in repository.list_inflight_items(conn):
            if item.get("jeopardy"):
                continue  # already in jeopardy — the raise is idempotent
            due = _parse(item.get("due_date"))
            if due is None:
                continue
            created = _parse(item.get("created_at"))
            window = (due - created).total_seconds() if created else 0.0
            threshold = due - timedelta(seconds=max(0.0, fraction) * window)
            if now >= threshold:
                repository.set_item_jeopardy(
                    conn, str(item["id"]), jeopardy=True, raised_at=now
                )
                events.write_outbox(
                    conn,
                    events.jeopardy_raised_spec(item, reason="sweeper-threshold"),
                    correlation_id=correlation_id,
                )
                # add-entity-audit-trail (design › Workflows 5): the system-
                # raised jeopardy — actor = component/``system`` (no human
                # named), context = the timer context and risk threshold.
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=str(item["id"]),
                    action="jeopardyRaised",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=str(item["product_order_id"]),
                    old_values={"jeopardy": False},
                    new_values={"jeopardy": True},
                    context={
                        "reason": "sweeper-threshold",
                        "riskThreshold": fraction,
                        "dueDate": due.isoformat(),
                    },
                )
                raised.append(str(item["id"]))
        return raised

    return db.transaction(work, provider=deps.get_provider())


def _clear_jeopardy(correlation_id: str) -> list[str]:
    """Clear jeopardy whose due date has passed (overdue is no longer "at
    risk"), each with its outbox row, one transaction."""
    now = datetime.now(UTC)

    def work(conn: Any) -> list[str]:
        cleared: list[str] = []
        for item in repository.list_jeopardy_items(conn):
            due = _parse(item.get("due_date"))
            if due is not None and now > due:
                repository.set_item_jeopardy(
                    conn, str(item["id"]), jeopardy=False, raised_at=None
                )
                events.write_outbox(
                    conn,
                    events.jeopardy_cleared_spec(item, reason="due-date-arrived"),
                    correlation_id=correlation_id,
                )
                # add-entity-audit-trail (design › Workflows 5): the jeopardy
                # clear — actor = component/``system`` (no human named),
                # context = the recovery signal.
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=str(item["id"]),
                    action="jeopardyCleared",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=str(item["product_order_id"]),
                    old_values={"jeopardy": True},
                    new_values={"jeopardy": False},
                    context={"reason": "due-date-arrived"},
                )
                cleared.append(str(item["id"]))
        return cleared

    return db.transaction(work, provider=deps.get_provider())


def _reinvoke_unconfirmed() -> list[str]:
    """Re-invoke the running items with no confirmed execution (the D3 safety
    net). The execution name + the state guard make the re-invoke safe; a
    failure is absorbed (the next pass retries)."""

    def load(conn: Any) -> list[dict[str, Any]]:
        return repository.list_unconfirmed_running_items(conn)

    items = db.transaction(load, provider=deps.get_provider())
    arn = deps.plan_item_function_arn()
    reinvoke: list[str] = []
    for item in items:
        generation = int(item["execution_generation"])
        attempt = int(item["attempt"])
        execution_name = f"{item['id']}-g{generation}-a{attempt}"
        payload = json.dumps(
            {
                "planItemId": item["id"],
                "executionGeneration": generation,
                "attempt": attempt,
            }
        ).encode("utf-8")
        try:
            deps.get_lambda_client().invoke(
                FunctionName=arn,
                InvocationType="Event",
                DurableExecutionName=execution_name,
                Payload=payload,
            )
            reinvoke.append(str(item["id"]))
        except Exception as exc:  # noqa: BLE001 — a lost re-invoke is retried
            # by the next pass (the state guard + execution name make it safe).
            _logger.warning(
                "unconfirmed-start re-invoke failed; absorbed (next pass retries)",
                extra={"itemId": item["id"], "failure": type(exc).__name__},
            )
    return reinvoke


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The scheduled reconciliation entry (EventBridge Scheduler, rate 5 min)."""
    correlation_id = new_correlation_id()
    raised = _raise_jeopardy(correlation_id)
    cleared = _clear_jeopardy(correlation_id)
    reinvoke = _reinvoke_unconfirmed()
    _logger.info(
        "sweeper pass complete",
        extra={
            "raised": len(raised),
            "cleared": len(cleared),
            "reinvoked": len(reinvoke),
        },
    )
    return {"raised": raised, "cleared": cleared, "reinvoked": reinvoke}
