"""The reconciliation sweeper (design §7, ADR-0012 — task 6.2).

**Trigger:** EventBridge Scheduler rule, ``rate(1 minute)``
(``sweeper_interval``), invoking the sweeper Lambda **by its function ARN
directly — no alias** (design §7; board m-0330; the stack wires the plain
function ARN). It is a **plain Lambda** (not a durable execution — ADR-0012).

**Scan:** one parameterized query per run: instructions whose single
reconciliation deadline has passed (``state IN ('accepted','sent') AND
confirm_by <= now() ORDER BY confirm_by LIMIT <batch>``) — a bounded page;
the sweeper is idempotent and re-runs each interval.

**Per instruction** (each an independent guarded transaction; a failure on
one does not block the others):

- **``sent`` past ``confirm_by``** (the confirmation did not arrive):
  1. **poll first** (the polling fallback, charge-start only — a stop has no
     status path): ``HubSeam.poll_status`` by ``external_ref``. If
     ``confirmed`` → the shared guarded confirmation path — applied exactly
     once even if the callback also arrives (the ``late-confirmation``
     platform path); if ``failed`` → §3.5 (the retry policy decides, not an
     immediate re-dispatch);
  2. else if ``attempts < max_attempts`` → **re-dispatch with the same
     idempotency key** (the same dispatch path; the billing system applies
     it at most once);
  3. else → guarded ``sent → failed`` + fallout item + event.
- **``accepted`` past ``confirm_by``** (the dispatch never established):
  1. if ``attempts < max_attempts`` → **re-dispatch with the same key**
     (outcome transitions per §3.2);
  2. else → guarded ``accepted → failed`` + fallout item + event.
- **``sent`` past the deadline with no external ref** (dispatch failed before
  the target accepted): re-dispatch or §3.5 per attempts.

**Concurrency:** the sweeper is a second writer on the instruction table
(ADR-0012's accepted negative). The guarded transitions + py-common's bounded
OCC retry make a lost race (e.g. a callback confirming while the sweeper
polls) a clean no-op or 409, never a double projection change or double
event. The sweeper takes no locks; it relies on the state guard. It never
creates or cancels instructions.

**Jeopardy/rollover:** none — the lifecycle is minutes-scale (ADR-0012);
the 1-year durable rollover guard is a plan-item concern and is deliberately
**absent** here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)

from billing_bridge import accept, callback, config, deps, repository
from billing_bridge.hub_adapter import START_CHARGE_OPERATION, PollResult

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger

#: The bounded page size per run (design §7 — a bounded page over a small
#: table; the sweeper re-runs each interval).
SWEEPER_BATCH = 50


def _poll_failure_message(poll: PollResult, external_ref: Any) -> str:
    """The ``last_error`` for a definitive poll ``failed`` (CR-BB-03): the
    target's detail when the poll carries one, else a generic reason."""
    data = poll.data or {}
    raw_error = data.get("error")
    error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
    raw_code = error.get("code")
    raw_message = error.get("message")
    code = raw_code if isinstance(raw_code, str) else None
    message = raw_message if isinstance(raw_message, str) else None
    if code and message:
        return f"{code}: {message}"
    if message:
        return message
    if code:
        return code
    return f"billing system reported the charge '{external_ref}' as failed"


def _process_one(instruction: dict[str, Any], correlation_id: str) -> str:
    """Reconcile one due instruction; return the outcome label for the log."""
    policy = config.retry_config()
    state = str(instruction["state"])
    attempts = int(instruction["attempts"])

    if state == "sent":
        # 1. Poll first (the polling fallback): a late confirmation is
        #    retrievable without a callback (the `late-confirmation` path).
        #    Charge-START only (CR-BB-03): the registry's stopCharge has no
        #    status path (design §4.2) and stops are sync-completion, so
        #    polling a stop's charge status through the start operation is
        #    meaningless — a stop re-dispatches or exhausts instead.
        external_ref = instruction.get("external_charge_ref")
        if external_ref and str(instruction["kind"]) == "charge-start":
            poll = deps.get_hub_seam().poll_status(
                system_id=str(instruction.get("system_id") or ""),
                operation=START_CHARGE_OPERATION,
                external_ref=str(external_ref),
                correlation_id=correlation_id,
            )
            if poll.status == "confirmed":
                confirmation_id = str(
                    (poll.data or {}).get("confirmationId") or external_ref
                )
                outcome = callback.apply_confirmation(
                    instruction,
                    confirmation_id=confirmation_id,
                    correlation_id=correlation_id,
                )
                return (
                    "poll-confirmed" if outcome.applied else "poll-confirmed-duplicate"
                )
            if poll.status == "failed":
                # A definitive poll failure is the billing system saying the
                # charge failed — it goes to §3.5 (the retry policy decides:
                # backoff while attempts remain, failed + fallout when
                # exhausted), NOT an immediate re-dispatch (CR-BB-03).
                callback.fail_instruction(
                    instruction,
                    last_error=_poll_failure_message(poll, external_ref),
                    correlation_id=correlation_id,
                )
                return "poll-failed->policy"
        # 2. Re-dispatch with the same key while attempts remain.
        if attempts < policy.max_attempts:
            result = accept.dispatch_instruction(
                instruction, correlation_id=correlation_id
            )
            return f"redispatch->{accept.apply_dispatch_result(instruction, result, correlation_id=correlation_id)}"
        # 3. Policy exhausted: failed + fallout + event.
        callback.fail_instruction(
            instruction,
            last_error="Retry policy exhausted: the billing system did not confirm within the configured policy",
            correlation_id=correlation_id,
        )
        return "exhausted->failed"

    # state == "accepted": the dispatch never established.
    if attempts < policy.max_attempts:
        result = accept.dispatch_instruction(instruction, correlation_id=correlation_id)
        return f"dispatch->{accept.apply_dispatch_result(instruction, result, correlation_id=correlation_id)}"
    callback.fail_instruction(
        instruction,
        last_error="Retry policy exhausted: the dispatch never established",
        correlation_id=correlation_id,
    )
    return "exhausted->failed"


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Scheduled entry point: scan the due page; reconcile each instruction
    in its own guarded transaction (a failure on one does not block the
    others)."""
    now = datetime.now(UTC)

    def work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_due(conn, now=now, batch=SWEEPER_BATCH)

    due = db.transaction(work, provider=deps.get_provider())
    processed = 0
    for instruction in due:
        correlation_id = new_correlation_id()
        with use_correlation(
            correlation_id, str(instruction.get("order_id") or "") or None
        ):
            try:
                outcome = _process_one(instruction, correlation_id)
                processed += 1
                _logger.info(
                    "sweeper reconciled an instruction",
                    extra={
                        "instruction_id": instruction["id"],
                        "state": instruction["state"],
                        "outcome": outcome,
                    },
                )
            except Exception as exc:  # noqa: BLE001 — one instruction's
                # failure never blocks the others (design §7); the next run
                # re-scans (the sweeper is idempotent).
                _logger.warning(
                    "sweeper failed to reconcile an instruction (retried next run)",
                    extra={
                        "instruction_id": instruction["id"],
                        "state": instruction["state"],
                        "error_type": type(exc).__name__,
                    },
                )
    return {"processed": processed, "due": len(due)}
