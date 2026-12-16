"""Task 2.2 — the four conditional-write guards (design §2)."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import BODY, PROFILE

from fulfillment_core.accept import accept_work
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import idem_key, work_key


def _accept(store: Any, key: str = "k1", now: int = 1_700_000_000_000) -> Any:
    return accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key=key,
        correlation_id="corr-1",
        config=store.get_config() or default_config(),
        now_ms=now,
    )


def test_one_winner_per_key_under_concurrent_same_key_accepts(
    seeded_profile: Any,
) -> None:
    store = seeded_profile
    config = store.get_config() or default_config()
    now = 1_700_000_000_000
    first = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k1",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert first.status == 201
    # The conditional IDEM# put: a second write of the same key fails.
    with pytest.raises(ClientError) as excinfo:
        store.transact_accept(
            work_item={
                **work_key("wo-other"),
                "workId": "wo-other",
                "callbackState": "scheduled",
            },
            record_item={"pk": "RECORD#wo-other", "sk": "RECORD"},
            index_item={"pk": "WORKIDX#oi-1", "sk": "wo-other"},
            idem_item={
                **idem_key("k1"),
                "operation": "accept",
                "responseStatus": 201,
                "responseBody": {},
            },
        )
    # The transaction's conditional-put failure surfaces as
    # TransactionCanceledException (the CancellationReasons carry the
    # ConditionalCheckFailed) — the real DynamoDB shape.
    assert excinfo.value.response["Error"]["Code"] == "TransactionCanceledException"
    # The loser re-reads IDEM# and replays the stored original response.
    winner = store.get_idem("k1")
    assert winner is not None and winner["operation"] == "accept"
    replay = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k1",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert replay.status == 201
    assert replay.body == first.body  # the ORIGINAL — no second work created


def test_failed_accepts_never_consume_the_key(seeded_profile: Any) -> None:
    from fulfillment_core.errors import VendorApiError

    store = seeded_profile
    config = store.get_config() or default_config()
    # Unknown workType → 400, no IDEM# write.
    with pytest.raises(VendorApiError):
        accept_work(
            PROFILE,
            store,
            body={**BODY, "workType": "nope"},
            idempotency_key="k2",
            correlation_id=None,
            config=config,
            now_ms=1_700_000_000_000,
        )
    assert store.get_idem("k2") is None
    # The same key then proceeds (the key was not consumed).
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k2",
        correlation_id=None,
        config=config,
        now_ms=1_700_000_000_000,
    )
    assert outcome.status == 201


def test_delivery_mark_lane_overlap_one_winner(seeded_profile: Any) -> None:
    store = seeded_profile
    outcome = _accept(store)
    work_id = outcome.body["workOrderId"]
    now = 1_700_000_000_000
    # Fast-lane and backstop overlap: both may POST before either marks;
    # exactly one mark wins, the loser re-reads and no-ops.
    assert (
        store.mark_callback_state(
            work_id,
            "delivered",
            attempts=1,
            last_outcome="200",
            delivered=True,
            now_ms=now,
        )
        is True
    )
    assert (
        store.mark_callback_state(
            work_id,
            "delivered",
            attempts=1,
            last_outcome="200",
            delivered=True,
            now_ms=now,
        )
        is False
    )
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "delivered"
    # The GSI2 keys are gone — the work leaves the backstop scan.
    assert store.query_callbacks_due(now + 10_000_000) == []


def test_attempt_increment_bounded_and_conditional(seeded_profile: Any) -> None:
    store = seeded_profile
    outcome = _accept(store)
    work_id = outcome.body["workOrderId"]
    now = 1_700_000_000_000
    # Transient failure: attempts + 1, state stays scheduled.
    assert (
        store.mark_callback_state(
            work_id, "scheduled", attempts=1, last_outcome="500", now_ms=now
        )
        is True
    )
    work = store.get_work(work_id)
    assert (
        work is not None
        and work["callbackState"] == "scheduled"
        and work["callbackAttempts"] == 1
    )
    # Once settled, the condition fails — no further increments.
    store.mark_callback_state(
        work_id, "failed", attempts=5, last_outcome="500", now_ms=now
    )
    assert (
        store.mark_callback_state(work_id, "scheduled", attempts=6, now_ms=now) is False
    )


def test_cancel_race_one_winner_other_409(seeded_profile: Any) -> None:
    store = seeded_profile
    outcome = _accept(store)
    work_id = outcome.body["workOrderId"]
    now = 1_700_000_000_000
    assert store.cancel_work(work_id, now) is True
    # The lost concurrent cancel: the condition fails → the handler 409s.
    assert store.cancel_work(work_id, now) is False
    work = store.get_work(work_id)
    assert work is not None and work.get("cancelledAt") == now
    assert work["callbackState"] == "suppressed"
    # The GSI2 keys went — a delayed fast-lane message surfaces into a no-op.
    assert store.query_callbacks_due(now + 10_000_000) == []


def test_persist_before_hold_ordering(
    seeded_profile: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The timeout scenario: the transaction commits BEFORE the hold — a
    # same-key retry that lands mid-hold already sees the idempotency record.
    from fulfillment_core import deps

    store = seeded_profile
    store.update_config({"scenario": "timeout"})
    config = store.get_config() or default_config()
    holds: list[float] = []
    monkeypatch.setattr(deps, "_sleeper", lambda seconds: holds.append(seconds))
    now = 1_700_000_000_000
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k3",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert outcome.status == 201
    assert holds == [20.0]  # timeoutHoldMs default 20000
    # The work + IDEM# were persisted before the hold: the retry replays
    # immediately (no second hold).
    replay = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k3",
        correlation_id=None,
        config=config,
        now_ms=now + 1000,
    )
    assert replay.status == 201
    assert replay.body == outcome.body
    assert len(holds) == 1  # no hold on the replay path
