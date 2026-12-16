"""Task 5.1 — the delivery path: M-1 re-check, suppression, guard-abort,
classification, attempt bound and the conditional-mark dedupe (design §5)."""

from __future__ import annotations

import json
from typing import Any

from conftest import BODY, PROFILE, FakeOpener

from fulfillment_core import deps
from fulfillment_core.accept import accept_work
from fulfillment_core.callback import deliver_work

CALLBACK_URL = "https://hub.example.com/callbacks/cosmos"


def _config(store: Any, **overrides: Any) -> dict[str, Any]:
    return {**(store.get_config() or {}), **overrides}


def _accept_due(store: Any, key: str, delay_ms: int = 0) -> tuple[str, int]:
    """Accept a work whose callback is due at accept time + delay, with the
    callback endpoint pointed (the fail-safe default is null → suppressed)."""
    deps.set_url_validator(lambda url: None)
    store.update_config({"callbackUrl": CALLBACK_URL})
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key=key,
        correlation_id="corr-cb",
        config=_config(store, callbackDelayMs=delay_ms),
        now_ms=1_700_000_000_000,
    )
    work = store.get_work(outcome.body["workOrderId"])
    assert work is not None
    due = int(work["outcomePlan"]["callbackDueAtMs"])
    return outcome.body["workOrderId"], due


def test_m1_early_message_performs_no_post(seeded_profile: Any) -> None:
    # M-1 (threat-model T-5): a fast-lane message surfacing BEFORE
    # callbackDueAtMs delivers nothing — even if SQS delay semantics were
    # violated or a message were injected.
    store = seeded_profile
    work_id, due = _accept_due(store, "k-m1", delay_ms=500)
    opener = FakeOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due - 1,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "not-due"
    assert opener.requests == []  # no POST
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "scheduled"  # still pending


def test_m1_delivers_terminal_status_at_due(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id, due = _accept_due(store, "k-m1b", delay_ms=0)
    opener = FakeOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "delivered"
    assert len(opener.requests) == 1
    # The body is the vendor work resource verbatim — terminal status, the
    # external ref at the root, the correlation id echoed.
    request = opener.requests[0]
    body = json.loads(request.data.decode())
    assert body["workOrderId"] == work_id
    assert body["status"] == "completed"
    assert body["correlationId"] == "corr-cb"
    # Signed per the hub's canonical string (epoch seconds).
    assert request.get_header("X-galaxy-timestamp").isdigit()
    assert request.get_header("X-galaxy-signature")


def test_null_callback_url_suppresses(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id, due = _accept_due(store, "k-suppress")
    store.update_config({"callbackUrl": None})
    opener = FakeOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "suppressed"
    assert opener.requests == []
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "suppressed"
    # A later repoint does not resurrect suppressed callbacks.
    store.update_config({"callbackUrl": CALLBACK_URL})
    again = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert again.state == "noop"


def test_guard_abort_leaves_scheduled(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id, due = _accept_due(store, "k-guard")
    store.update_config({"callbackUrl": CALLBACK_URL})

    def _reject(url: str) -> None:
        raise ValueError("guard says no")

    opener = FakeOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=_reject,
    )
    assert result.state == "guard-aborted"
    assert opener.requests == []
    work = store.get_work(work_id)
    assert (
        work is not None and work["callbackState"] == "scheduled"
    )  # next tick retries


def test_classification_2xx_4xx_5xx(seeded_profile: Any) -> None:
    store = seeded_profile
    # 2xx → delivered.
    work_id, due = _accept_due(store, "k-2xx")
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=FakeOpener(status=200),
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "delivered"
    # 4xx → permanent failed with lastOutcome.
    work_id, due = _accept_due(store, "k-4xx")
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=FakeOpener(status=404),
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "failed" and result.outcome == "404"
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "failed"
    # 5xx → attempts + 1, state stays scheduled.
    work_id, due = _accept_due(store, "k-5xx")
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=FakeOpener(status=500),
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "scheduled"
    work = store.get_work(work_id)
    assert work is not None
    assert work["callbackState"] == "scheduled" and work["callbackAttempts"] == 1


def test_attempt_bound_after_five(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id, due = _accept_due(store, "k-bound")
    for attempt in range(5):
        result = deliver_work(
            PROFILE,
            store,
            work_id,
            now_ms=due,
            opener=FakeOpener(status=503),
            secret_provider=lambda: "s",
            url_validator=lambda url: None,
        )
    assert result.state == "failed"
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "failed"
    assert work["callbackAttempts"] == 5


def test_conditional_mark_dedupe(seeded_profile: Any) -> None:
    # Lane overlap: both lanes may POST before either marks; exactly one
    # terminal mark wins, the loser no-ops.
    store = seeded_profile
    work_id, due = _accept_due(store, "k-dedupe")
    opener = FakeOpener(status=200)
    first = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    second = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert first.state == "delivered"
    assert second.state == "noop"  # the dedupe guard — settled, no POST
    # A sequential second delivery never POSTs again; in a true race both
    # lanes may POST before either marks — the hub receiver's delivered
    # idempotency makes the duplicate a no-op and exactly one mark wins.
    assert len(opener.requests) == 1
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "delivered"


def test_delivery_never_raises_on_network_failure(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id, due = _accept_due(store, "k-net")
    import urllib.error

    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=FakeOpener(error=urllib.error.URLError("connection refused")),
        secret_provider=lambda: "s",
        url_validator=lambda url: None,
    )
    assert result.state == "scheduled"  # transient — next tick retries
