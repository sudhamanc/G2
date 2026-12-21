"""The expiry sweep (add-catalog-effective-dates-and-promotion task 8.2,
design › Workflows A / ADR-0027).

A scheduled Lambda (EventBridge Scheduler, **IAM-only invocation — no JWT**):
the sweep's authority is its role, scoped to exactly the expired-retirement
writes. Each run is a bounded keyset-paginated query plus one small transaction
per candidate:

- **query-batch** — ``lifecycle_status = 'active' AND valid_to IS NOT NULL AND
  valid_to <= now()`` with an ``id`` keyset cursor, ``LIMIT 500``, loop until
  empty (via ``idx_sc_spec_expiry``);
- **reference-guard** *(service-catalog only)* — skip a candidate **if** an
  active decomposition rule version in the **same environment** targets it
  (mirrors the delivered retire-while-referenced rule; ADR-0027 §3); counted as
  ``ExpirySweepSkipped``;
- **retire-one** — a conditional ``active → retired`` UPDATE per candidate:
  **0 rows → skip** (a re-run, an overlapping run or a manual retirement in
  between is a no-op — *exactly one retirement, exactly one event*; correctness
  rests on the conditional update, not schedule timing); 1 row → an
  ``expiryRetired`` audit row (actor ``service-catalog-sweep``/``system``) plus
  an outbox row reusing the delivered ``ServiceSpecificationStateChangeEvent``
  (``retired``, subject = version id — no new retirement event type, D9);
- **publish** — after all commits, via the delivered hub publish boundary
  (failures logged + counted, never fail the run — the sweeper republishes).

Retirement never alters content (no child-row writes — in-flight orders and
decompositions stay on the exact version).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial
from typing import Any

from galaxy_common import db
from galaxy_common.audit import ActorType, resolve_actor
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import new_correlation_id, setup_observability

from service_catalog import audit, deps, events, repository

__all__ = ["SWEEP_ACTOR_ID", "handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The sweep's actor id — a component service identity (never anonymous, design
#: D8). The audit ``actor_type`` is ``system``.
SWEEP_ACTOR_ID = "service-catalog-sweep"

#: The bounded batch size (design › Workflows A: a bounded run per invocation).
_BATCH_SIZE = 500


def _retire_one(
    conn: Executor,
    spec: dict[str, Any],
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> OutboxRow | None:
    """One candidate's small transaction: the reference-guard check, the
    conditional ``active → retired`` retire + the ``expiryRetired`` audit row +
    the state-change outbox row.

    Returns the outbox row when the version was retired, or None when the
    candidate was skipped — either by the reference-guard (an active rule in the
    same environment targets it) or because the conditional update matched
    **0 rows** (a re-run, an overlapping run or a manual retirement in between —
    exactly one retirement, exactly one event). Retirement never alters content
    (no child-row writes)."""
    # reference-guard (design › Workflows A step 2): skip if an active
    # decomposition rule version in the SAME environment targets this spec.
    if repository.is_spec_guarded_by_active_rule(conn, spec["id"], spec["environment"]):
        return None
    if repository.retire_spec_version(conn, spec["id"]) == 0:
        return None
    audit.write(
        conn,
        entity_type="serviceSpecification",
        entity_id=spec["id"],
        action="expiryRetired",
        actor=actor,
        correlation_id=correlation_id,
        environment=spec["environment"],
        old_values={"lifecycleStatus": "active"},
        new_values={"lifecycleStatus": "retired"},
    )
    return events.write_spec_state_change_event(
        conn,
        {
            "id": spec["id"],
            "name": spec["name"],
            "version_number": spec["version"],
            "family_name": spec["family_name"],
            "service_role": spec["service_role"],
            "lifecycle_status": "retired",
        },
        correlation_id=correlation_id,
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The scheduled expiry-retirement sweep (IAM-only invocation, no JWT).

    Returns a small summary; a publish failure never fails the run (the hub
    outbox sweeper republishes the row — retry ownership is layered, AGENTS.md
    §2.4)."""
    correlation_id = new_correlation_id()
    actor = resolve_actor(None, component=events.COMPONENT, fallback=SWEEP_ACTOR_ID)

    total_retired = 0
    total_skipped = 0
    outbox_rows: list[OutboxRow] = []
    # None for the first batch (no keyset cursor — ``id`` is a uuid column);
    # afterwards the last row's id (keyset pagination).
    cursor: str | None = None

    def work_for(spec: dict[str, Any]) -> Callable[[Executor], OutboxRow | None]:
        def work(conn: Executor) -> OutboxRow | None:
            return _retire_one(conn, spec, actor, correlation_id)

        return work

    while True:
        batch = db.transaction(
            partial(repository.query_expired_batch, cursor=cursor, limit=_BATCH_SIZE),
            provider=deps.get_provider(),
        )
        _metrics.add_metric("ExpirySweepBatch", "Count", len(batch))
        if not batch:
            break
        for spec in batch:
            outbox_row = db.transaction(work_for(spec), provider=deps.get_provider())
            if outbox_row is None:
                total_skipped += 1
            else:
                total_retired += 1
                outbox_rows.append(outbox_row)
        cursor = batch[-1]["id"]
        if len(batch) < _BATCH_SIZE:
            break

    _metrics.add_metric("ExpiredRetirements", "Count", total_retired)
    _metrics.add_metric("ExpirySweepSkipped", "Count", total_skipped)
    _logger.info(
        "expiry sweep complete",
        extra={"retired": total_retired, "skipped": total_skipped},
    )

    # Publish after all commits (failures absorbed; the sweeper recovers).
    for outbox_row in outbox_rows:
        events.publish_outbox_row(outbox_row)

    return {
        "statusCode": 200,
        "body": json.dumps({"retired": total_retired, "skipped": total_skipped}),
    }
