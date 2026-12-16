"""The dispatcher's two entry shapes over one idempotent delivery path
(design §5 — task 5.2).

- **SQS batch events**: ``{workId}`` messages (the message carries the id
  only — the dispatcher re-reads all state from DynamoDB);
- **the Scheduler backstop scan** (empty payload): ``Query GSI2PK="CALLBACKS"
  AND GSI2SK < now`` — every due-and-undelivered work of ANY delay size,
  including enqueue losses and redelivery exhaustion; process all matches
  per tick.

The fast-lane enqueue helper used by accept lives in :mod:`fulfillment_core.
accept` (``_enqueue_fast_lane`` — ``DelaySeconds = ceil((callbackDueAt - now)
/ 1000)``, only when ``<= 900 s``; enqueue failure absorbed).

The dispatcher **never raises on delivery failure** (the delivery path
records instead — the DLQ is a defect channel, not a retry channel; retry
ownership stays single-layered: the backstop lane retries delivery).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from fulfillment_core import deps
from fulfillment_core.callback import DEFAULT_MAX_DELIVERY_ATTEMPTS, deliver_work
from fulfillment_core.profile import VendorProfile

__all__ = ["build_dispatcher"]

_logger = logging.getLogger(__name__)


def build_dispatcher(
    profile: VendorProfile,
) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
    """Build the dispatcher handler for one simulator (SQS ESM + Scheduler)."""

    def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
        store = deps.get_store()
        max_attempts = int(
            _env_int("SIM_MAX_DELIVERY_ATTEMPTS", DEFAULT_MAX_DELIVERY_ATTEMPTS)
        )
        work_ids: list[str] = []

        records = event.get("Records") if isinstance(event, dict) else None
        if records:
            # The SQS fast lane: {workId} messages.
            for record in records:
                body = record.get("body") if isinstance(record, dict) else None
                if not body:
                    continue
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    _logger.warning("dispatcher: malformed SQS message body skipped")
                    continue
                work_id = parsed.get("workId")
                if isinstance(work_id, str) and work_id:
                    work_ids.append(work_id)
        else:
            # The Scheduler backstop (empty payload): scan due-and-undelivered.
            now = deps.get_clock()()
            due_works = store.query_callbacks_due(now)
            work_ids = [str(item["workId"]) for item in due_works if item.get("workId")]

        for work_id in work_ids:
            deliver_work(profile, store, work_id, max_attempts=max_attempts)

        # Never raises on delivery failure — the DLQ sees only genuine bugs.
        return {"batchItemFailures": []}

    return handler


def _env_int(name: str, default: int) -> int:
    import os

    raw = os.environ.get(name, "")
    try:
        return int(raw) if raw else default
    except ValueError:
        return default
