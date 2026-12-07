"""Outbox sweeper — the scheduled recovery path (design › Outbox sweeper).

A plain scheduled Lambda (EventBridge Scheduler ``rate(1 minute)``, own IAM
role — **no** ``tmf_handler``, no HTTP surface). Per run, per table in
``GALAXY_OUTBOX_TABLES`` (comma-separated; each name validated against
``^[a-z_][a-z0-9_]*$`` **before** interpolation — identifiers cannot be
parameterized and the value is CDK-maintained, never user input, D9/T-7):

- eligibility: ``published_at IS NULL AND created_at < now() - <delay>``
  (bounded delay, ``GALAXY_OUTBOX_SWEEP_DELAY_SECONDS``, default 60), with
  the ``NOT EXISTS`` quarantined exclusion and ``LIMIT 100`` ordered by
  ``created_at``;
- per row: re-run the boundary validation (rules 0–6 incl. the secrets
  guard — RS-03, defense in depth) and ``publish_envelope(payload)`` (the
  shared publish path — validation + ``PutEvents``); on success the
  conditional
  ``UPDATE ... WHERE id = %s AND published_at IS NULL`` (OCC-safe by
  construction — a no-op simply means a concurrent publisher already marked
  it) and any ``event_sweep_state`` row is deleted (success clears the
  state);
- on failure: the row stays unpublished for the next sweep and
  ``event_sweep_state`` records the attempt (``attempts + 1``,
  ``first_failed_at``, ``last_failed_at``, truncated ``last_error`` — never
  the payload or a secret). After **5** consecutive failed attempts the row
  is ``quarantined`` and the eligibility ``NOT EXISTS`` stops re-attempting
  it — closing the LIMIT-100 starvation (TM-06); a CloudWatch alarm on the
  ``PublishFailures`` metric fires on the first persistent failure.

Double-publish (a publish succeeded but the ``published_at`` update was
delayed) is harmless: consumer dedupe on ``eventId`` makes it effect-free.

Per-TABLE containment (DEF-6.2-2): one table's failure — e.g. an
``UndefinedTable`` for a registered table that is not (yet) deployed — is
logged + metriced ``TableSweepFailures`` and the remaining tables, the queue
reclaim and the D3 reconciliation still run; the invocation never errors
because of one bad table.

Queue reclaim (DEF-6.2-1): unregistration deliberately leaves the hub-owned
queues in place (SQS's 60 s queue-name cooldown would block an immediate
re-registration), so this pass deletes the queues of registrations retired
longer than a grace period ago whose consumer has no active registration,
then claims the row. See ``_reclaim_retired_queues``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.db import _rows_of, transaction
from galaxy_common.observability import new_correlation_id, use_correlation

from event_hub import config, deps
from event_hub.provisioning import delete_hub_queues, reconcile_rules_once
from event_hub.publish import publish_envelope, validate_envelope

__all__ = ["TABLE_NAME_RE", "handler", "sweep_once"]

_logger = logging.getLogger(__name__)
_metrics = Metrics()

#: D9: outbox table names are interpolated into SQL (identifiers cannot be
#: parameterized) and validated against this regex — never user input (T-7).
TABLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

#: Quarantine after N consecutive failed attempts (TM-06).
_QUARANTINE_AFTER = 5

#: The eligibility query (design › Outbox sweeper). ``{table}`` is the
#: regex-validated table name (D9); the cutoff is parameterized.
_ELIGIBLE_SQL = (
    "SELECT id, payload FROM {table} "
    "WHERE published_at IS NULL AND created_at < %s "
    "AND NOT EXISTS (SELECT 1 FROM event_sweep_state s "
    "WHERE s.outbox_table = '{table}' AND s.row_id = {table}.id AND s.quarantined) "
    "ORDER BY created_at LIMIT 100"
)

#: The conditional published_at update — the condition is the guard, so there
#: is no OCC conflict to retry (a no-op means a concurrent publisher won).
_MARK_PUBLISHED_SQL = (
    "UPDATE {table} SET published_at = now() WHERE id = %s AND published_at IS NULL"
)

#: The sweep-state bookkeeping (hub-owned table; the outbox schema is
#: py-common's and consumed as-is — no attempt column can be added to it).
_SELECT_STATE = (
    "SELECT attempts FROM event_sweep_state WHERE outbox_table = %s AND row_id = %s"
)
_INSERT_STATE = (
    "INSERT INTO event_sweep_state "
    "(outbox_table, row_id, attempts, first_failed_at, last_failed_at, "
    "quarantined, last_error) "
    "VALUES (%s, %s, %s, now(), now(), %s, %s)"
)
_UPDATE_STATE = (
    "UPDATE event_sweep_state SET attempts = %s, last_failed_at = now(), "
    "last_error = %s, quarantined = %s "
    "WHERE outbox_table = %s AND row_id = %s"
)
_DELETE_STATE = "DELETE FROM event_sweep_state WHERE outbox_table = %s AND row_id = %s"

#: Queue reclaim (DEF-6.2-1): the grace period before a retired
#: registration's hub-owned queues are deleted. It MUST exceed SQS's 60 s
#: queue-name cooldown — the whole point is that a re-registration inside
#: the grace period finds the queue still present and reuses it
#: (``_ensure_queue`` is ensure-idempotent) instead of hitting the cooldown.
DEFAULT_QUEUE_RECLAIM_GRACE_S = 300

#: The reclaim candidate query: retired, hub-owned rows whose queues are
#: still recorded, retired longer than the grace period ago, and whose
#: consumer has NO active registration (a re-registered consumer's queue is
#: in use — never reclaimed). The cutoff is parameterized (the outbox
#: sweep's pattern); the table names are fixed literals, never interpolated.
_SELECT_RECLAIM_CANDIDATES = (
    "SELECT s.id, s.queue_name, s.dlq_name FROM event_subscription s "
    "WHERE s.state = 'retired' AND s.queue_hub_owned "
    "AND s.queue_name IS NOT NULL AND s.dlq_name IS NOT NULL "
    "AND s.retired_at < %s "
    "AND NOT EXISTS (SELECT 1 FROM event_subscription a "
    "WHERE a.consumer_id = s.consumer_id AND a.state = 'active') "
    "LIMIT 100"
)

#: The reclaim claim: clears the queue names so the row is not re-examined
#: on the next sweep. The queue names are deterministic per consumer
#: (``galaxy-eventhub-<consumerId>``), so clearing them loses no information.
_CLAIM_RECLAIMED = (
    "UPDATE event_subscription SET queue_name = NULL, dlq_name = NULL "
    "WHERE id = %s AND state = 'retired' AND queue_name IS NOT NULL"
)


def _queue_reclaim_grace_seconds() -> int:
    """The queue-reclaim grace period (``GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS``).

    The delivered int-guard style (an invalid value falls back to the
    default), clamped to at least 61 s: SQS enforces a 60 s cooldown on a
    deleted queue's NAME, and a grace period inside the cooldown would
    re-create the very problem the deferral fixes (DEF-6.2-1).
    """
    raw = os.environ.get("GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS", "")
    try:
        return max(int(raw), 61)
    except ValueError:
        return DEFAULT_QUEUE_RECLAIM_GRACE_S


def _sweep_delay_seconds() -> int:
    raw = os.environ.get("GALAXY_OUTBOX_SWEEP_DELAY_SECONDS", "60")
    try:
        return int(raw)
    except ValueError:
        return 60


def _outbox_tables() -> list[str]:
    """The registered outbox tables, each name regex-validated (D9/T-7).

    An invalid name is rejected (error-logged, skipped) — the sweeper keeps
    running on the valid ones.
    """
    raw = os.environ.get("GALAXY_OUTBOX_TABLES", "")
    tables: list[str] = []
    for name in (part.strip() for part in raw.split(",")):
        if not name:
            continue
        if not TABLE_NAME_RE.match(name):
            _logger.error(
                "rejecting invalid outbox table name (D9 validation)",
                extra={"table": name[:64]},
            )
            continue
        tables.append(name)
    return tables


def _record_failure(conn: Any, table: str, row_id: Any, error: str) -> tuple[int, bool]:
    """Upsert the sweep-state attempt; return ``(attempts, quarantined)``."""
    rows = _rows_of(conn.execute(_SELECT_STATE, (table, row_id)))
    attempts = (int(rows[0][0]) + 1) if rows else 1
    quarantined = attempts >= _QUARANTINE_AFTER
    if rows:
        conn.execute(_UPDATE_STATE, (attempts, error[:500], quarantined, table, row_id))
    else:
        conn.execute(_INSERT_STATE, (table, row_id, attempts, quarantined, error[:500]))
    return attempts, quarantined


def _sweep_table(table: str) -> tuple[int, int, int, int]:
    """Sweep one outbox table; return ``(swept, republished, failures, quarantined)``."""
    cutoff = datetime.now(UTC) - timedelta(seconds=_sweep_delay_seconds())
    sql = _ELIGIBLE_SQL.format(table=table)
    rows = _rows_of(
        transaction(
            lambda conn: conn.execute(sql, (cutoff,)),
            provider=deps.get_provider(),
        )
    )
    swept = len(rows)
    republished = 0
    failures = 0
    quarantined_count = 0

    for row in rows:
        row_id = row[0]
        payload = row[1]
        try:
            # RS-02: the payload parse is INSIDE the per-row try — a malformed
            # row is recorded as a failure and quarantined like any other,
            # never aborts the table sweep.
            if isinstance(payload, str):
                payload = json.loads(payload)
            # RS-03: re-run the full boundary validation (rules 0–6 incl. the
            # secrets guard) before the put — defense in depth, matching the
            # documented "validation + PutEvents" shared path.
            validate_envelope(payload)
            publish_envelope(
                payload, events=deps.get_events(), bus_name=config.event_bus_name()
            )
        except Exception as exc:  # noqa: BLE001 — the sweeper contains every
            # publish failure (validation rejections, downstream unavailability,
            # unexpected errors) so one bad row never stops the sweep.
            failures += 1
            _metrics.add_metric("PublishFailures", "Count", 1)
            error_text = f"{type(exc).__name__}: {exc}"
            # Warning log with the row identity; the truncated error never
            # carries the payload or a secret.
            _logger.warning(
                "outbox republish failed; the row stays unpublished for the next sweep",
                extra={
                    "table": table,
                    "row_id": str(row_id),
                    "error_type": type(exc).__name__,
                },
            )
            quarantined_now = False

            def record(
                conn: Any,
                _table: str = table,
                _row_id: Any = row_id,
                _error: str = error_text,
            ) -> None:
                nonlocal quarantined_now
                _attempts, quarantined = _record_failure(conn, _table, _row_id, _error)
                quarantined_now = quarantined
                if quarantined:
                    _metrics.add_metric("QuarantinedRows", "Count", 1)
                    _logger.error(
                        "outbox row quarantined after 5 failed attempts (TM-06)",
                        extra={"table": _table, "row_id": str(_row_id)},
                    )

            # rc-4: the bookkeeping transaction is contained per row too — a
            # DSQL error here must not abort the remaining rows or tables.
            try:
                transaction(record, provider=deps.get_provider())
                if quarantined_now:
                    quarantined_count += 1
            except Exception:
                _metrics.add_metric("SweepBookkeepingFailures", "Count", 1)
                _logger.exception(
                    "sweep-state bookkeeping failed; the row stays unpublished "
                    "for the next sweep"
                )
            continue

        # Success: conditional published_at update + clear any sweep state.
        def mark(conn: Any, _table: str = table, _row_id: Any = row_id) -> None:
            conn.execute(_MARK_PUBLISHED_SQL.format(table=_table), (_row_id,))
            conn.execute(_DELETE_STATE, (_table, _row_id))

        # rc-4: contained per row — a bookkeeping failure here leaves the row
        # unpublished for the next sweep (the conditional update makes a
        # retry harmless) and never aborts the run.
        try:
            transaction(mark, provider=deps.get_provider())
        except Exception:
            _metrics.add_metric("SweepBookkeepingFailures", "Count", 1)
            _logger.exception(
                "published_at mark failed; the row may be republished by the "
                "next sweep (consumer dedupe makes that effect-free)"
            )
            continue
        republished += 1

    return swept, republished, failures, quarantined_count


def _reclaim_retired_queues() -> dict[str, int]:
    """Reclaim the hub-owned queues of retired registrations (DEF-6.2-1).

    Unregistration deliberately leaves the queues in place so an immediate
    re-registration reuses them (SQS's 60 s queue-name cooldown would block
    a re-create). This pass deletes the queues of registrations retired
    longer than the grace period ago whose consumer has no active
    registration, then claims the row (queue names cleared) so the queues
    are not re-examined. Per-row containment: one row's failure is logged +
    metriced ``QueueReclaimFailures`` and never aborts the pass — the row
    is retried on the next sweep.

    Ordering: DELETE first, claim after — a claim whose deletion failed
    would strand the queues forever (no row points at them any more).
    ``delete_hub_queues`` tolerates queues that no longer exist.

    Residual race (documented, accepted): a re-registration landing between
    the candidate SELECT and the queue deletion could have its reused queue
    deleted. The window is milliseconds and requires the retirement to be
    older than the grace period; if it happens, the consumer's next
    registration attempt gets the retryable 503 backstop
    (``QueueNameInCooldown``) and converges after the cooldown.
    """
    cutoff = datetime.now(UTC) - timedelta(seconds=_queue_reclaim_grace_seconds())
    rows = _rows_of(
        transaction(
            lambda conn: conn.execute(_SELECT_RECLAIM_CANDIDATES, (cutoff,)),
            provider=deps.get_provider(),
        )
    )
    reclaimed = 0
    errors = 0
    for row in rows:
        sub_id, queue_name, dlq_name = row[0], row[1], row[2]
        try:
            delete_hub_queues(queue_name=str(queue_name), dlq_name=str(dlq_name))
        except Exception:
            errors += 1
            _metrics.add_metric("QueueReclaimFailures", "Count", 1)
            _logger.exception(
                "queue reclaim failed for one retired registration; "
                "the row is retried next sweep",
                extra={"subscription_id": str(sub_id)},
            )
            continue

        def claim(conn: Any, _id: Any = sub_id) -> None:
            conn.execute(_CLAIM_RECLAIMED, (_id,))

        try:
            transaction(claim, provider=deps.get_provider())
        except Exception:
            # The queues are gone but the claim failed — the next sweep
            # re-runs the (now no-op) deletion and re-claims. Harmless.
            _metrics.add_metric("QueueReclaimFailures", "Count", 1)
            _logger.exception(
                "queue reclaim claim failed; the queues are already gone and "
                "the next sweep re-claims the row"
            )
        reclaimed += 1
    return {"reclaimed": reclaimed, "errors": errors}


def sweep_once() -> dict[str, int]:
    """One sweep across every registered outbox table (testable core).

    After the outbox tables loop, the queue reclaim (DEF-6.2-1) and the
    orphaned-rule reconciliation pass (design › D3) each run in their OWN
    try/except: a failure logs + metrics and never affects the republish
    totals.
    """
    totals = {"swept": 0, "republished": 0, "failures": 0, "quarantined": 0}
    for table in _outbox_tables():
        # Per-TABLE containment (DEF-6.2-2): one table's failure — e.g. an
        # UndefinedTable for a registered table that is not (yet) deployed —
        # is logged + metriced and the remaining tables, the queue reclaim
        # and the D3 reconciliation still run. The invocation never errors
        # because of one bad table.
        try:
            swept, republished, failures, quarantined = _sweep_table(table)
        except Exception:
            _metrics.add_metric("TableSweepFailures", "Count", 1)
            _logger.exception(
                "outbox table sweep failed; the remaining tables are still swept",
                extra={"table": table},
            )
            continue
        totals["swept"] += swept
        totals["republished"] += republished
        totals["failures"] += failures
        totals["quarantined"] += quarantined
    _metrics.add_metric("SweptRows", "Count", totals["swept"])
    _metrics.add_metric("RepublishedRows", "Count", totals["republished"])

    # Queue reclaim (DEF-6.2-1): runs after the outbox sweep (the republish
    # path is the critical path); its own try/except — a failure never
    # affects the republish totals or the reconciliation.
    try:
        reclaim = _reclaim_retired_queues()
        totals["queues_reclaimed"] = int(reclaim["reclaimed"])
    except Exception:
        _metrics.add_metric("QueueReclaimFailures", "Count", 1)
        _logger.exception("queue reclaim failed; the outbox sweep is unaffected")
        totals["queues_reclaimed"] = 0

    # Reconciliation (design › D3): runs AFTER the outbox sweep — the
    # republish path is the critical path and must never be blocked by (or
    # affected by) reconciliation.
    rules_seen = 0
    orphans_deleted = 0
    try:
        reconciliation = reconcile_rules_once()
        rules_seen = int(reconciliation["rules_seen"])
        orphans_deleted = int(reconciliation["orphans_deleted"])
    except Exception:
        _metrics.add_metric("ReconcileErrors", "Count", 1)
        _logger.exception("rule reconciliation failed; the outbox sweep is unaffected")
    totals["rules_seen"] = rules_seen
    totals["orphans_deleted"] = orphans_deleted
    return totals


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The scheduled entry point (plain Lambda — no tmf_handler, no auth).

    Every run carries its own correlation id (structured logs); the totals
    (including the reconciliation's ``rules_seen``/``orphans_deleted``) are
    returned for the Scheduler's record.
    """
    correlation_id = new_correlation_id()
    with use_correlation(correlation_id):
        totals = sweep_once()
        _logger.info("outbox sweep completed", extra={"totals": totals})
        return {"status": "ok", **totals}
