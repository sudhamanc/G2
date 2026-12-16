"""Task 5.2 — the dispatcher's two entry shapes over one delivery path."""

from __future__ import annotations

import json
from typing import Any

from conftest import BODY, PROFILE, FakeOpener, FakeSQS

from fulfillment_core import deps
from fulfillment_core.accept import accept_work
from fulfillment_core.dispatch import build_dispatcher


def _config(store: Any, **overrides: Any) -> dict[str, Any]:
    return {**(store.get_config() or {}), **overrides}


def _accept(store: Any, key: str, delay_ms: int = 0) -> str:
    deps.set_url_validator(lambda url: None)
    store.update_config({"callbackUrl": "https://hub.example.com/callbacks/cosmos"})
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key=key,
        correlation_id=None,
        config=_config(store, callbackDelayMs=delay_ms),
        now_ms=1_700_000_000_000,
    )
    return outcome.body["workOrderId"]


def test_sqs_batch_event_shape(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id = _accept(store, "k-disp-1")
    work = store.get_work(work_id)
    assert work is not None
    dispatcher = build_dispatcher(PROFILE)
    event = {
        "Records": [
            {"body": json.dumps({"workId": work_id})},
            {"body": "not json"},  # malformed — skipped, never raises
        ]
    }
    # The delivery path runs through the real HTTP seam; stub it via the
    # module-level opener seam is not available — instead drive deliver at
    # due time through the dispatcher with a patched urllib opener.
    from unittest import mock

    opener = FakeOpener(status=200)
    with (
        mock.patch("urllib.request.build_opener", return_value=opener),
        mock.patch(
            "fulfillment_core.callback._registry_callback_secret", return_value="s"
        ),
    ):
        response = dispatcher(event, None)
    assert response == {"batchItemFailures": []}
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "delivered"


def test_scheduler_backstop_scan_shape(seeded_profile: Any) -> None:
    # A >15-min delay: no fast-lane message; the backstop delivers at the
    # next tick (empty payload → GSI2 scan).
    store = seeded_profile
    work_id = _accept(store, "k-disp-2", delay_ms=20 * 60 * 1000)
    work = store.get_work(work_id)
    assert work is not None
    due = int(work["outcomePlan"]["callbackDueAtMs"])
    dispatcher = build_dispatcher(PROFILE)
    from unittest import mock

    opener = FakeOpener(status=200)
    with (
        mock.patch("urllib.request.build_opener", return_value=opener),
        mock.patch(
            "fulfillment_core.callback._registry_callback_secret", return_value="s"
        ),
    ):
        # Before due: the backstop scan finds nothing (the clock is pinned —
        # the work was accepted at a fixed epoch).
        deps.set_clock(lambda: due - 1000)
        response = dispatcher({}, None)
        assert response == {"batchItemFailures": []}
        assert opener.requests == []
        # At due: the scan delivers (the GSI2 key condition is strictly
        # ``GSI2SK < now`` — the tick lands just past the due time).
        deps.set_clock(lambda: due + 1000)
        response = dispatcher({}, None)
        assert response == {"batchItemFailures": []}
        assert len(opener.requests) == 1
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "delivered"


def test_fast_lane_enqueue_at_accept(seeded_profile: Any, monkeypatch) -> None:
    # Accept enqueues {workId} with DelaySeconds when 0 < due - now <= 900 s.
    store = seeded_profile
    sqs = FakeSQS()
    deps.set_sqs(sqs)
    monkeypatch.setenv("SIM_CALLBACK_QUEUE_URL", "https://sqs.example.com/queue")
    _accept(store, "k-disp-3", delay_ms=500)
    assert len(sqs.sent) == 1
    message = sqs.sent[0]
    body = json.loads(message["MessageBody"])
    assert body["workId"].startswith("wo-")  # the message carries the id only
    assert 0 < message["DelaySeconds"] <= 900


def test_fast_lane_not_enqueued_beyond_900s(seeded_profile: Any, monkeypatch) -> None:
    store = seeded_profile
    sqs = FakeSQS()
    deps.set_sqs(sqs)
    monkeypatch.setenv("SIM_CALLBACK_QUEUE_URL", "https://sqs.example.com/queue")
    _accept(store, "k-disp-4", delay_ms=20 * 60 * 1000)
    assert sqs.sent == []  # the backstop owns it


def test_dispatcher_never_raises(seeded_profile: Any) -> None:
    # The delivery path records failures — the dispatcher never raises
    # (the DLQ is a defect channel, not a retry channel).
    dispatcher = build_dispatcher(PROFILE)
    event = {"Records": [{"body": json.dumps({"workId": "wo-does-not-exist"})}]}
    response = dispatcher(event, None)
    assert response == {"batchItemFailures": []}
