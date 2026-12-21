"""The reconciliation sweeper (design §7, ADR-0012 — task 6.2).

**Trigger:** EventBridge Scheduler rule, ``rate(1 minute)``
(``sweeper_interval``), invoking the sweeper Lambda **by its function ARN
directly — no alias** (design §7; board m-0330; the stack wires the plain
function ARN). It is a **plain Lambda** (not a durable execution — ADR-0012).

**Scan:** one parameterized query per run: instructions whose single
reconciliation deadline has passed (``state IN ('accepted','sent') AND
confirm_by < now() ORDER BY confirm_by LIMIT <batch>``) — a bounded page;
the sweeper is idempotent and re-runs each interval.

**Per instruction** (each an independent guarded transaction; a failure on
one does not block the others):

- **``sent`` past ``confirm_by``** (the confirmation did not arrive):
  1. **poll first** (the polling fallback): ``HubSeam.poll_status`` by
     ``external_ref``. If ``confirmed`` → the shared guarded confirmation
     path — applied exactly once even if the callback also arrives;
  2. else if ``attempts < max_attempts`` → **re-dispatch with the same
     idempotency key** (the same dispatch path; the SoT applies exactly
     once);
  3. else → guarded ``sent → failed`` + fallout item + event.
- **``accepted`` past ``confirm_by``** (the dispatch never established):
  1. if ``attempts < max_attempts`` → **re-dispatch with the same key**
     (outcome transitions per §3.2);
  2. else → guarded ``accepted → failed`` + fallout item + event.

**Concurrency:** the sweeper is a second writer on the instruction table
(ADR-0012's accepted negative). The guarded transitions + py-common's bounded
OCC retry make a lost race (e.g. a callback confirming while the sweeper
polls) a clean no-op or 409, never a double projection change or double
event. The sweeper takes no locks; it relies on the state guard.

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

from inventory_sync import adoption, callback, config, deps, dispatch, repository
from inventory_sync.hub_adapter import apply_operation

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger

#: The bounded page size per run (design §7 — a bounded page over a small
#: table; the sweeper re-runs each interval).
SWEEPER_BATCH = 50


def _process_one(update: dict[str, Any], correlation_id: str) -> str:
    """Reconcile one due instruction; return the outcome label for the log."""
    policy = config.retry_config()
    state = str(update["state"])
    attempts = int(update["attempts"])

    if state == "sent":
        # 1. Poll first (the polling fallback): a late confirmation is
        #    retrievable without a callback (the `late-confirm` scenario).
        external_ref = update.get("external_ref")
        if external_ref:
            poll = deps.get_hub_seam().poll_status(
                system_id=str(update["assigned_system_id"]),
                operation=apply_operation(str(update["inventory_type"])),
                external_ref=str(external_ref),
                correlation_id=correlation_id,
            )
            if poll.status == "confirmed":
                confirmation_id = str(
                    (poll.data or {}).get("confirmationId") or external_ref
                )
                outcome = callback.apply_confirmation(
                    update,
                    confirmation_id=confirmation_id,
                    guard_state="sent",
                    correlation_id=correlation_id,
                )
                return (
                    "poll-confirmed" if outcome.applied else "poll-confirmed-duplicate"
                )
        # 2. Re-dispatch with the same key while attempts remain.
        if attempts < policy.max_attempts:
            result = dispatch.dispatch_update(update, correlation_id=correlation_id)
            return f"redispatch->{dispatch.apply_dispatch_result(update, result, correlation_id=correlation_id)}"
        # 3. Policy exhausted: failed + fallout + event.
        callback.mark_instruction_failed(
            update,
            last_error="Retry policy exhausted: the source of truth did not confirm within the configured policy",
            correlation_id=correlation_id,
        )
        return "exhausted->failed"

    # state == "accepted": the dispatch never established.
    if attempts < policy.max_attempts:
        result = dispatch.dispatch_update(update, correlation_id=correlation_id)
        return f"dispatch->{dispatch.apply_dispatch_result(update, result, correlation_id=correlation_id)}"
    callback.mark_instruction_failed(
        update,
        last_error="Retry policy exhausted: the dispatch never established",
        correlation_id=correlation_id,
    )
    return "exhausted->failed"


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Scheduled entry point: scan the due page; reconcile each instruction
    in its own guarded transaction (a failure on one does not block the
    others). Then the **adoption scans** (add-installed-base-read-and-adopt —
    the same handler, second scan; no second scheduled Lambda, one EventBridge
    Scheduler rule): the due-entry scan, the rollup scan and the stuck-
    ``accepted`` recovery scan (RC-IB-4)."""
    now = datetime.now(UTC)

    def work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_due(conn, now=now, batch=SWEEPER_BATCH)

    due = db.transaction(work, provider=deps.get_provider())
    processed = 0
    for update in due:
        correlation_id = new_correlation_id()
        with use_correlation(correlation_id, str(update.get("order_id") or "") or None):
            try:
                outcome = _process_one(update, correlation_id)
                processed += 1
                _logger.info(
                    "sweeper reconciled an instruction",
                    extra={
                        "instruction_id": update["id"],
                        "state": update["state"],
                        "outcome": outcome,
                    },
                )
            except Exception as exc:  # noqa: BLE001 — one instruction's
                # failure never blocks the others (design §7); the next run
                # re-scans (the sweeper is idempotent).
                _logger.warning(
                    "sweeper failed to reconcile an instruction (retried next run)",
                    extra={
                        "instruction_id": update["id"],
                        "state": update["state"],
                        "error_type": type(exc).__name__,
                    },
                )

    adoption_processed = _process_adoption_scans(now)
    return {
        "processed": processed,
        "due": len(due),
        "adoptionProcessed": adoption_processed,
    }


# --------------------------------------------------------------------------
# The adoption scans (add-installed-base-read-and-adopt — design › Adoption
# lifecycle: the delivered sweeper Lambda, second scan)
# --------------------------------------------------------------------------


def _process_one_entry(entry: dict[str, Any], correlation_id: str) -> str:
    """Reconcile one due adoption entry; return the outcome label for the
    log. Each entry is an independent guarded transaction (the callers'
    per-entry functions); one failure never blocks the others."""
    policy = config.retry_config()
    state = str(entry["state"])
    attempts = int(entry["attempts"])

    if state == "dispatched":
        # 1. Poll first (the polling fallback): a late confirmation is
        #    retrievable without a callback.
        external_ref = entry.get("external_ref")
        if external_ref:
            poll = deps.get_hub_seam().poll_status(
                system_id=str(entry["assigned_system_id"]),
                operation=apply_operation(str(entry["inventory_type"])),
                external_ref=str(external_ref),
                correlation_id=correlation_id,
            )
            if poll.status == "confirmed":
                confirmation_id = str(
                    (poll.data or {}).get("confirmationId") or external_ref
                )
                outcome = adoption.apply_adoption_confirmation(
                    entry,
                    confirmation_id=confirmation_id,
                    correlation_id=correlation_id,
                )
                return (
                    "poll-confirmed" if outcome.applied else "poll-confirmed-duplicate"
                )
        # 2. Re-dispatch with the same key while attempts remain.
        if attempts < policy.max_attempts:
            result = adoption.dispatch_adoption_entry(
                entry, correlation_id=correlation_id
            )
            return f"redispatch->{adoption.apply_entry_dispatch_result(entry, result, correlation_id=correlation_id)}"
        # 3. Policy exhausted: failed + fallout + rollup.
        adoption.mark_adoption_entry_failed_path(
            entry,
            last_error="Retry policy exhausted: the source of truth did not confirm within the configured policy",
            correlation_id=correlation_id,
        )
        return "exhausted->failed"

    # state == "pending": the dispatch never established (the inline loop ran
    # out of budget, or the dispatch never established).
    if attempts < policy.max_attempts:
        result = adoption.dispatch_adoption_entry(entry, correlation_id=correlation_id)
        return f"dispatch->{adoption.apply_entry_dispatch_result(entry, result, correlation_id=correlation_id)}"
    adoption.mark_adoption_entry_failed_path(
        entry,
        last_error="Retry policy exhausted: the dispatch never established",
        correlation_id=correlation_id,
    )
    return "exhausted->failed"


def _process_adoption_scans(now: datetime) -> int:
    """The due-entry scan + the rollup scan + the stuck-``accepted`` recovery
    scan; returns how many entries/batches were processed. A failure on one
    entry/batch never blocks the others (the delivered posture)."""

    def due_work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_due_adoption_entries(conn, now=now, batch=SWEEPER_BATCH)

    due = db.transaction(due_work, provider=deps.get_provider())
    processed = 0
    for entry in due:
        correlation_id = new_correlation_id()
        with use_correlation(correlation_id):
            try:
                # The batch-state filter is in the due query (RC-IB-1 — the
                # design's SQL joins adoption_batch WHERE b.state =
                # 'inProgress'); this per-entry re-check is a race guard only
                # (the batch may be cancelled between the scan and here).
                batch_id = str(entry["batch_id"])

                def load_batch(conn: Executor, batch_id: str = batch_id) -> Any:
                    return repository.load_adoption_batch(conn, batch_id)

                batch = db.transaction(load_batch, provider=deps.get_provider())
                if batch is None or batch["state"] != "inProgress":
                    continue
                outcome = _process_one_entry(entry, correlation_id)
                processed += 1
                _logger.info(
                    "sweeper reconciled an adoption entry",
                    extra={
                        "adoption_entry_id": entry["id"],
                        "batch_id": entry["batch_id"],
                        "state": entry["state"],
                        "outcome": outcome,
                    },
                )
            except Exception as exc:  # noqa: BLE001 — one entry's failure
                # never blocks the others; the next run re-scans.
                _logger.warning(
                    "sweeper failed to reconcile an adoption entry (retried next run)",
                    extra={
                        "adoption_entry_id": entry["id"],
                        "state": entry["state"],
                        "error_type": type(exc).__name__,
                    },
                )

    # The rollup scan: inProgress batches whose entries are all resolved get
    # the guarded rollup + event (covers the case where the last entry
    # resolved inside a transaction that did not re-roll up).
    def batches_work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_in_progress_adoption_batches(conn, batch=SWEEPER_BATCH)

    batches = db.transaction(batches_work, provider=deps.get_provider())
    for batch in batches:
        correlation_id = new_correlation_id()
        with use_correlation(correlation_id):
            try:
                scan_batch_id = str(batch["id"])

                def load_entries(
                    conn: Executor, batch_id: str = scan_batch_id
                ) -> list[dict[str, Any]]:
                    return repository.list_adoption_entries_for_batch(conn, batch_id)

                entries = db.transaction(load_entries, provider=deps.get_provider())
                unresolved = [
                    entry
                    for entry in entries
                    if entry["state"] in ("pending", "dispatched")
                ]
                if unresolved:
                    continue
                rolled = adoption.rollup_adoption_batch_state(
                    str(batch["id"]), correlation_id=correlation_id
                )
                if rolled:
                    processed += 1
                    _logger.info(
                        "sweeper rolled up an adoption batch",
                        extra={"batch_id": batch["id"]},
                    )
            except Exception as exc:  # noqa: BLE001 — one batch's failure
                # never blocks the others.
                _logger.warning(
                    "sweeper failed to roll up an adoption batch (retried next run)",
                    extra={
                        "batch_id": batch["id"],
                        "error_type": type(exc).__name__,
                    },
                )

    # The stuck-``accepted`` recovery scan (RC-IB-4): a batch whose dispatch
    # gate transaction failed (OCC exhaustion / transient DSQL error — the
    # accept transaction has already committed by then) stays ``accepted``
    # with undispatchable ``pending`` entries, and both other scans require
    # ``inProgress`` — nothing else ever recovers it, and a same-key
    # resubmission returns the stuck batch via the duplicate-key path.
    # Recover the batches whose entries' grace period (``confirm_by``) has
    # passed: attempt the gate, then dispatch. A batch still inside its grace
    # period is the accept path's own in-flight gate — never touched.
    def accepted_work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_accepted_adoption_batches(conn, batch=SWEEPER_BATCH)

    accepted_batches = db.transaction(accepted_work, provider=deps.get_provider())
    for batch in accepted_batches:
        correlation_id = new_correlation_id()
        with use_correlation(correlation_id):
            try:
                stuck_batch_id = str(batch["id"])

                def load_stuck_entries(
                    conn: Executor, batch_id: str = stuck_batch_id
                ) -> list[dict[str, Any]]:
                    return repository.list_adoption_entries_for_batch(conn, batch_id)

                stuck_entries = db.transaction(
                    load_stuck_entries, provider=deps.get_provider()
                )
                stuck = any(
                    entry["state"] == "pending" and _confirm_by_passed(entry, now)
                    for entry in stuck_entries
                )
                if not stuck:
                    continue
                if adoption.promote_accepted_batch(
                    stuck_batch_id, fallback_batch=batch, correlation_id=correlation_id
                ):
                    adoption.dispatch_pending_entries(
                        stuck_batch_id, correlation_id=correlation_id
                    )
                    processed += 1
                    _logger.info(
                        "sweeper recovered a stuck accepted batch",
                        extra={"batch_id": stuck_batch_id},
                    )
            except Exception as exc:  # noqa: BLE001 — one batch's failure
                # never blocks the others; the next run re-scans.
                _logger.warning(
                    "sweeper failed to recover a stuck accepted batch "
                    "(retried next run)",
                    extra={
                        "batch_id": batch["id"],
                        "error_type": type(exc).__name__,
                    },
                )
    return processed


def _confirm_by_passed(entry: dict[str, Any], now: datetime) -> bool:
    """Whether one entry's confirmation deadline has passed (the stuck-
    ``accepted`` recovery's grace-period check; a missing deadline is never
    due)."""
    value = entry.get("confirm_by")
    if value is None:
        return False
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return False
    else:
        parsed = value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed < now
