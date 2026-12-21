"""Unit tests for ``sweeper.py`` (task 6.2): the poll-first leg (callback +
poll race → one projection change, one event), the same-key re-dispatch, the
exhaustion → failed + fallout path, and the ``accepted``-past-deadline
re-dispatch.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from inventory_sync import repository, sweeper
from inventory_sync.hub_adapter import ConnectorResult, PollResult

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
PAST = NOW - timedelta(minutes=1)


def _seed_update(
    db_conn: Any,
    *,
    state: str = "sent",
    attempts: int = 1,
    external_ref: str | None = "inv-1",
    confirm_by: datetime | None = PAST,
    inventory_type: str = "product",
) -> str:
    update_id = str(uuid.uuid4())
    db_conn.seed(
        "inventory_update",
        [
            {
                "id": update_id,
                "idempotency_key": "key-1",
                "inventory_type": inventory_type,
                "action": "activate",
                "order_id": "order-1",
                "order_item_id": "1",
                "site_id": "site-a",
                "inventory_item_id": None,
                "payload": {
                    "inventoryType": "product",
                    "action": "activate",
                    "orderId": "order-1",
                    "orderItemId": "1",
                    "siteId": "site-a",
                    "inventory": {
                        "@type": "ProductInventoryInput",
                        "productSpecification": {"id": "spec-1"},
                    },
                },
                "state": state,
                "attempts": attempts,
                "assigned_system_id": "inventory-simulator",
                "external_ref": external_ref,
                "last_error": None,
                "confirmation_id": None,
                "created_at": NOW,
                "updated_at": NOW,
                "sent_at": NOW if state in ("sent", "confirmed") else None,
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": confirm_by,
            }
        ],
    )
    return update_id


def _seed_projection(db_conn: Any, update_id: str) -> str:
    entry_id = str(uuid.uuid4())
    db_conn.seed(
        "inventory_projection",
        [
            {
                "id": entry_id,
                "order_id": "order-1",
                "order_item_id": "1",
                "site_id": "site-a",
                "inventory_type": "product",
                "state": "pending",
                "last_confirmed_at": None,
                "in_flight_update_id": update_id,
                "created_at": NOW,
                "updated_at": NOW,
            }
        ],
    )
    return entry_id


def _run_sweeper() -> dict[str, Any]:
    return sweeper.handler({}, None)


# ==========================================================================
# Poll-first leg
# ==========================================================================


def test_poll_first_confirms_late_confirmation(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """The `late-confirm` scenario: the sweeper's poll retrieves the
    confirmation — applied exactly once (one projection change, one pair of
    events)."""
    update_id = _seed_update(db_conn, state="sent")
    _seed_projection(db_conn, update_id)
    seam.poll_result = PollResult(
        status="confirmed",
        data={"confirmationId": "conf-poll"},
        confirmed_at=NOW.isoformat(),
    )
    result = _run_sweeper()
    assert result["processed"] == 1
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "confirmed"
    assert update["confirmation_id"] == "conf-poll"
    projection = db_conn.tables["inventory_projection"][0]
    assert projection["state"] == "active"
    assert projection["in_flight_update_id"] is None
    # Exactly one pair of events (instruction + type).
    assert len(publisher.published) == 2
    # The poll happened first (before any re-dispatch).
    assert seam.polls and not seam.invocations


def test_poll_and_callback_race_applies_once(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """A callback confirming while the sweeper polls: the guarded transition
    makes the loser a clean no-op — one projection change, one event pair."""
    from inventory_sync import callback

    update_id = _seed_update(db_conn, state="sent")
    _seed_projection(db_conn, update_id)
    seam.poll_result = PollResult(
        status="confirmed", data=None, confirmed_at=NOW.isoformat()
    )
    # The sweeper's poll confirms first.
    _run_sweeper()
    published_after_poll = len(publisher.published)
    # The callback then arrives (redelivery of the same fact).
    update = repository.load_update(db_conn, update_id)
    assert update is not None
    outcome = callback.apply_confirmation(
        update,
        confirmation_id="conf-late",
        guard_state="sent",
        correlation_id="corr-callback",
    )
    assert not outcome.applied  # the guard lost — a clean no-op
    assert len(publisher.published) == published_after_poll
    assert db_conn.tables["inventory_projection"][0]["state"] == "active"


def test_poll_pending_re_dispatches_same_key(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    _seed_update(db_conn, state="sent", attempts=1)
    seam.poll_result = PollResult(status="pending", data=None, confirmed_at=None)
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="inv-1", data=None, error=None
    )
    result = _run_sweeper()
    assert result["processed"] == 1
    # Re-dispatched with the SAME idempotency key.
    assert seam.invocations[0]["idempotency_key"] == "key-1"
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "sent"
    assert update["attempts"] == 2  # bumped; no event (state unchanged)
    assert publisher.published == []


# ==========================================================================
# D2 ruling (board m-2474) — the poll resolves the per-type apply operation
# ==========================================================================


def test_poll_selects_operation_by_inventory_type(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    """The sweeper's poll-first leg selects the apply operation by the
    instruction's ``inventory_type`` (the poll path resolves the operation by
    name — a product-name poll for a service entry would return
    unknown-operation)."""
    _seed_update(db_conn, state="sent", inventory_type="product")
    _seed_update(db_conn, state="sent", inventory_type="service")
    _seed_update(db_conn, state="sent", inventory_type="resource")
    seam.poll_result = PollResult(
        status="confirmed", data={"confirmationId": "conf-poll"}, confirmed_at=None
    )
    result = _run_sweeper()
    assert result["processed"] == 3
    operations = [poll["operation"] for poll in seam.polls]
    assert operations == [
        "applyInventoryUpdate",
        "applyServiceInventoryUpdate",
        "applyResourceInventoryUpdate",
    ]


# ==========================================================================
# Exhaustion → failed + fallout
# ==========================================================================


def test_exhausted_sent_marks_failed_with_fallout(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    from inventory_sync.config import retry_config

    policy = retry_config()
    _seed_update(db_conn, state="sent", attempts=policy.max_attempts)
    seam.poll_result = PollResult(status="pending", data=None, confirmed_at=None)
    result = _run_sweeper()
    assert result["processed"] == 1
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "failed"
    fallout = db_conn.tables.get("inventory_fallout", [])
    assert len(fallout) == 1
    assert fallout[0]["order_item_id"] == "1"
    assert fallout[0]["system_id"] == "inventory-simulator"
    # The failure event carries the reason.
    failed_events = [
        env
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
        and env["data"]["event"]["inventoryUpdate"]["state"] == "failed"
    ]
    assert len(failed_events) == 1
    assert failed_events[0]["data"]["event"]["inventoryUpdate"]["lastError"]


def test_exhausted_accepted_marks_failed(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    from inventory_sync.config import retry_config

    policy = retry_config()
    _seed_update(
        db_conn,
        state="accepted",
        attempts=policy.max_attempts,
        external_ref=None,
    )
    result = _run_sweeper()
    assert result["processed"] == 1
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "failed"
    assert len(db_conn.tables.get("inventory_fallout", [])) == 1


# ==========================================================================
# accepted-past-deadline re-dispatch
# ==========================================================================


def test_accepted_past_deadline_re_dispatches(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """The inline attempt failed retryably (or the accept Lambda crashed
    after commit): the sweeper re-dispatches with the same key."""
    _seed_update(db_conn, state="accepted", attempts=1, external_ref=None)
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="inv-1", data=None, error=None
    )
    result = _run_sweeper()
    assert result["processed"] == 1
    assert seam.invocations[0]["idempotency_key"] == "key-1"
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "sent"
    assert update["attempts"] == 2
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["sent"]


def test_accepted_re_dispatch_completed_confirms(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    _seed_update(db_conn, state="accepted", attempts=0, external_ref=None)
    _seed_projection(db_conn, db_conn.tables["inventory_update"][0]["id"])
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref="inv-1",
        data={"confirmationId": "conf-1"},
        error=None,
    )
    result = _run_sweeper()
    assert result["processed"] == 1
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "confirmed"
    assert db_conn.tables["inventory_projection"][0]["state"] == "active"


def test_one_failure_does_not_block_the_others(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """Each instruction is an independent guarded transaction."""
    _seed_update(db_conn, state="sent", attempts=1)
    # A second instruction with a distinct key (the fake's seed bypasses the
    # unique guard, but distinct keys keep the test honest).
    update_id_2 = str(uuid.uuid4())
    row = dict(db_conn.tables["inventory_update"][0])
    row["id"] = update_id_2
    row["idempotency_key"] = "key-2"
    db_conn.tables["inventory_update"].append(row)

    seam.poll_result = PollResult(status="pending", data=None, confirmed_at=None)
    original_invoke = seam.invoke

    def flaky_invoke(**kwargs: Any) -> ConnectorResult:
        if kwargs.get("idempotency_key") == "key-1":
            raise RuntimeError("hub down")
        return original_invoke(**kwargs)

    seam.invoke = flaky_invoke  # type: ignore[method-assign]
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="inv-2", data=None, error=None
    )
    result = _run_sweeper()
    # Both were attempted; the first's failure did not block the second.
    assert result["due"] == 2
    assert result["processed"] == 1
    states = {row["id"]: row["state"] for row in db_conn.tables["inventory_update"]}
    assert states[update_id_2] == "sent"  # re-dispatched, attempts bumped
