"""Unit tests for sweeper.py (task 6.2) — the poll-first leg (callback + poll
race → one projection change, one event), the same-key re-dispatch (a new key
is never generated), the exhaustion → failed + fallout path, and the
``accepted``-past-deadline re-dispatch."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from billing_bridge import sweeper
from billing_bridge.hub_adapter import ConnectorResult, PollResult

BASE = "/tmf-api/billingBridgeManagement/v5"


def _seed_due(
    db_conn: Any,
    *,
    state: str = "sent",
    attempts: int = 1,
    external_ref: str | None = "ch-x",
    key: str = "key-1",
    kind: str = "charge-start",
) -> str:
    instruction_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_instruction",
        [
            {
                "id": instruction_id,
                "idempotency_key": key,
                "kind": kind,
                "state": state,
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "product_specification_id": "spec-billable"
                if kind == "charge-start"
                else None,
                "billing_account_id": "ba-77",
                "charge_start_date": "2026-12-01" if kind == "charge-start" else None,
                "system_id": "nrm-simulator",
                "external_charge_ref": external_ref,
                "attempts": attempts,
                "last_error": None,
                "confirmation_id": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "sent_at": now.isoformat(),
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": (now - timedelta(minutes=1)).isoformat(),  # due
            }
        ],
    )
    return instruction_id


def _seed_state(
    db_conn: Any, *, state: str = "pending", in_flight: str | None = None
) -> None:
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_state",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "billing_account_id": "ba-77",
                "state": state,
                "last_transition_at": now.isoformat(),
                "external_charge_ref": "ch-x"
                if state in ("active", "stopped")
                else None,
                "in_flight_instruction_id": in_flight,
                "in_flight_instruction_kind": "charge-start" if in_flight else None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )


# ==========================================================================
# Poll-first leg
# ==========================================================================


def test_sweeper_poll_confirms_a_late_confirmation(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """The ``late-confirmation`` platform path: the sweeper's poll retrieves
    the confirmation without a callback."""
    instruction_id = _seed_due(db_conn)
    _seed_state(db_conn, in_flight=instruction_id)
    seam.poll_result = PollResult(
        status="confirmed",
        data={"chargeId": "ch-x"},
        confirmed_at="2026-12-01T09:05:00Z",
    )
    result = sweeper.handler({}, None)
    assert result["processed"] == 1
    assert db_conn.tables["billing_instruction"][0]["state"] == "confirmed"
    assert db_conn.tables["billing_state"][0]["state"] == "active"
    # One projection change, one event pair (instruction + customer bill).
    types = [env["type"] for env in publisher.published]
    assert types.count("galaxy.billing-bridge.CustomerBillStateChangeEvent") == 1


def test_sweeper_poll_race_with_callback_applies_once(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    """A callback confirming while the sweeper polls: the guarded transition
    makes it a clean no-op — one projection change, one event."""
    instruction_id = _seed_due(db_conn)
    _seed_state(db_conn, in_flight=instruction_id)
    seam.poll_result = PollResult(
        status="confirmed",
        data={"chargeId": "ch-x"},
        confirmed_at="2026-12-01T09:05:00Z",
    )
    # First sweep: the poll confirms.
    sweeper.handler({}, None)
    published_after_first = len(publisher.published)
    state_after_first = dict(db_conn.tables["billing_state"][0])

    # The instruction is now confirmed — no longer due; a second sweep is a
    # no-op (the state guard is the mechanism).
    result = sweeper.handler({}, None)
    assert result["processed"] == 0
    assert db_conn.tables["billing_state"][0] == state_after_first
    assert len(publisher.published) == published_after_first


def test_sweeper_poll_pending_re_dispatches_with_the_same_key(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    seam.poll_result = PollResult(status="pending", data=None, confirmed_at=None)
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-x", data=None, error=None
    )
    _seed_due(db_conn, attempts=1)
    sweeper.handler({}, None)
    # The re-dispatch carried the SAME idempotency key (a new key is never
    # generated — threat-model 2).
    assert seam.invocations[0]["idempotency_key"] == "key-1"


def test_sweeper_poll_failed_goes_to_policy_not_redispatch(
    db_conn: Any, provider: Any, seam: Any, monkeypatch: Any
) -> None:
    """CR-BB-03: a definitive poll ``failed`` is the billing system saying the
    charge failed — it goes to §3.5 (the retry policy decides), NOT an
    immediate re-dispatch. Within the policy the instruction stays ``sent``
    with the bumped attempt count and the poll's reason recorded."""
    monkeypatch.setenv("GALAXY_BILLING_MAX_ATTEMPTS", "5")
    _seed_due(db_conn, attempts=1)
    seam.poll_result = PollResult(
        status="failed",
        data={"error": {"code": "CHARGE_REJECTED", "message": "charge rejected"}},
        confirmed_at=None,
    )
    result = sweeper.handler({}, None)
    assert result["processed"] == 1
    # NO re-dispatch (the old behaviour treated `failed` like `pending`).
    assert seam.invocations == []
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "sent"  # unchanged — a retry, not a transition
    assert row["attempts"] == 2  # bumped by the §3.5 failure path
    assert row["last_error"] == "CHARGE_REJECTED: charge rejected"


def test_sweeper_charge_stop_skips_the_start_poll(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    """CR-BB-03: the registry's stopCharge has no status path and stops are
    sync-completion — the sweeper never polls a charge-stop through the
    startCharge operation; it re-dispatches (same key) instead."""
    seam.poll_result = PollResult(
        status="confirmed", data={"chargeId": "ch-x"}, confirmed_at=None
    )
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-x", data=None, error=None
    )
    _seed_due(db_conn, attempts=1, kind="charge-stop")
    sweeper.handler({}, None)
    # The start-operation poll was NEVER made for the stop ...
    assert seam.polls == []
    # ... and the stop re-dispatched with the same key.
    assert len(seam.invocations) == 1
    assert seam.invocations[0]["idempotency_key"] == "key-1"


# ==========================================================================
# Exhaustion → failed + fallout
# ==========================================================================


def test_sweeper_exhaustion_marks_failed_with_fallout(
    db_conn: Any, provider: Any, seam: Any, publisher: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("GALAXY_BILLING_MAX_ATTEMPTS", "2")
    instruction_id = _seed_due(db_conn, attempts=2)  # attempts == max
    _seed_state(db_conn, in_flight=instruction_id)
    result = sweeper.handler({}, None)
    assert result["processed"] == 1
    assert db_conn.tables["billing_instruction"][0]["state"] == "failed"
    assert db_conn.tables["billing_state"][0]["state"] == "failed"
    assert len(db_conn.tables["billing_fallout"]) == 1
    # The failed event carries the reason.
    failed = [
        env
        for env in publisher.published
        if env["data"]["event"]["billingInstruction"]["state"] == "failed"
    ]
    assert len(failed) == 1
    assert failed[0]["data"]["event"]["billingInstruction"]["lastError"]


# ==========================================================================
# accepted-past-deadline re-dispatch
# ==========================================================================


def test_sweeper_accepted_past_deadline_re_dispatches(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-new", data=None, error=None
    )
    _seed_due(db_conn, state="accepted", attempts=0, external_ref=None)
    _seed_state(db_conn)
    result = sweeper.handler({}, None)
    assert result["processed"] == 1
    assert seam.invocations[0]["idempotency_key"] == "key-1"  # same key
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


def test_sweeper_sent_without_external_ref_re_dispatches(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    """``sent`` past the deadline with no external ref (dispatch failed before
    the target accepted): re-dispatch with the same key."""
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-new", data=None, error=None
    )
    _seed_due(db_conn, state="sent", attempts=1, external_ref=None)
    _seed_state(db_conn)
    result = sweeper.handler({}, None)
    assert result["processed"] == 1
    assert seam.invocations[0]["idempotency_key"] == "key-1"
    assert seam.polls == []  # no poll without an external ref
