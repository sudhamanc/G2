"""The scheduled-sweep entry — a plain Lambda (design §7 — no ``tmf_handler``).

The EventBridge Scheduler sweep rule invokes ``party_account.sync_entry.handler``
(the event-hub outbox-sweeper pattern: a plain Lambda, no HTTP surface, no
``tmf_handler``, no JWT/Cedar env). It runs the shared sync routine for the
scheduled sweep (``trigger='scheduled'``, ``scope='all'``).

A source outage never fails the invocation: the sync routine records the failed
sync-run (``reason='SourceOfTruthUnavailable'``), leaves last-known-good
references intact, and the next schedule retries (design §3, failure isolation).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)

from party_account import deps, sync

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Run the scheduled sweep; return the sync-run outcome (for the logs)."""
    correlation_id = new_correlation_id()
    with use_correlation(correlation_id):
        result = sync.run_sync(
            deps.get_provider(),
            deps.get_source_client(),
            scope="all",
            trigger="scheduled",
            correlation_id=correlation_id,
        )
    _logger.info(
        "scheduled sweep finished",
        extra={
            "run_id": result.run_id,
            "status": result.status,
            "reason": result.reason,
            "counts": result.counts,
            "correlation_id": correlation_id,
        },
    )
    return {
        "runId": result.run_id,
        "status": result.status,
        "reason": result.reason,
        "counts": result.counts,
    }
