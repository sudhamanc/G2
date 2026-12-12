"""Completion delivery + sweeper tests (task 5.4, design §4.4/§4.5; TM-IH-19/28/22).

Delivery failure → the sweeper retries with the **same** ``confirmationId``;
the backoff cap → ``HubDeliveryExhausted`` metric + audit (the row is left
for audit); durable routing runs **only** for ``hub_caller.mode='durable'``
rows (an http-mode row never completes a durable wait — F-06).
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from typing import Any

import pytest

from integration_hub import delivery, deps
from integration_hub.correlation import CorrelationStore
from tests.conftest import FakeDSQL, seed_caller, seed_system

CALLER_URL = "https://inventory-sync.test/callbacks/inventory-sync"
RECEIVER_SECRET = "recv-secret"


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    seed_system(hub_env["db"])
    seed_caller(
        hub_env["db"],
        callback_url=CALLER_URL,
        receiver_secret_arn="galaxy/dev/inventory-sync/callback-hmac",
    )
    hub_env["secrets"].secrets["galaxy/dev/inventory-sync/callback-hmac"] = (
        RECEIVER_SECRET
    )
    return hub_env["db"]


def _completed_row(
    hub_env: dict[str, Any], *, mode: str = "http", callback_id: str | None = None
) -> dict[str, Any]:
    """Register + complete a correlation row; return the completed row."""
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode=mode,
        operation="activateService",
        callback_id=callback_id,
    )
    _, row = store.complete(
        system_id="cosmos", external_ref="act-456", result={"data": {"state": "active"}}
    )
    assert row is not None
    return row


def test_fast_path_signed_post(db: FakeDSQL, hub_env: dict[str, Any]) -> None:
    """The fast path signs the POST with the caller's receiver secret and
    marks the row delivered on a 2xx."""
    row = _completed_row(hub_env)
    delivered = delivery.route_completion(
        system_id="cosmos", external_ref="act-456", row=row
    )
    assert delivered is True
    posts = hub_env["poster"].posts
    assert len(posts) == 1
    url, body, headers = posts[0]
    assert url == CALLER_URL
    payload = json.loads(body)
    assert payload["externalRef"] == "act-456"
    assert payload["confirmationId"] == row["confirmationId"]
    # deploy-2 (m-1063): the delivered result carries the completion state —
    # callers (billing-bridge, inventory-sync) verify result.status.
    assert payload["result"]["status"] == "confirmed"
    assert payload["result"]["data"] == {"state": "active"}
    assert "X-Galaxy-Signature" in headers
    assert "X-Galaxy-Timestamp" in headers
    # The delivery timestamp is Unix epoch seconds (the callers' receivers
    # parse it as an integer epoch — deploy-2, m-1063).
    assert headers["X-Galaxy-Timestamp"].isdigit()
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    stored = store.get(system_id="cosmos", external_ref="act-456")
    assert stored is not None and stored["delivered"] is True


def test_delivery_failure_leaves_the_row_for_the_sweeper(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """A non-2xx caller response leaves ``delivered=false`` with a backoff
    cursor — the sweeper retries."""
    hub_env["poster"].status = 500
    row = _completed_row(hub_env)
    delivered = delivery.route_completion(
        system_id="cosmos", external_ref="act-456", row=row
    )
    assert delivered is False
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    stored = store.get(system_id="cosmos", external_ref="act-456")
    assert stored is not None
    assert stored["delivered"] is False
    assert "nextAttemptAt" in stored


def test_sweeper_retries_with_the_same_confirmation_id(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """The sweeper re-sends the **same** body (stable confirmationId); the
    caller dedupes on externalRef."""
    hub_env["poster"].status = 500
    row = _completed_row(hub_env)
    confirmation_id = row["confirmationId"]
    # First (failed) attempt records the backoff cursor.
    delivery.route_completion(system_id="cosmos", external_ref="act-456", row=row)
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    # Make the caller healthy and move the backoff cursor into the past.
    hub_env["poster"].status = 200
    hub_env["poster"].posts.clear()
    store.record_delivery_failure(
        system_id="cosmos", external_ref="act-456", attempts=1, next_attempt_at=0
    )
    result = delivery.delivery_sweeper_handler({}, None)
    assert result["retried"] == 1
    posts = hub_env["poster"].posts
    assert len(posts) == 1
    payload = json.loads(posts[0][1])
    # The confirmationId is stable across redeliveries.
    assert payload["confirmationId"] == confirmation_id
    stored_after = store.get(system_id="cosmos", external_ref="act-456")
    assert stored_after is not None and stored_after["delivered"] is True


def test_backoff_cap_emits_the_exhausted_metric(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the max attempts the sweeper stops retrying and emits
    ``HubDeliveryExhausted`` (the row is left for audit)."""
    hub_env["poster"].status = 500
    _completed_row(hub_env)
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    # At the cap: attempts already at the max, cursor due.
    store.record_delivery_failure(
        system_id="cosmos",
        external_ref="act-456",
        attempts=deps.get_config().delivery_max_attempts,
        next_attempt_at=0,
    )
    metrics: list[tuple[str, str, float]] = []
    monkeypatch.setattr(
        delivery._metrics,
        "add_metric",
        lambda name, unit, value: metrics.append((name, unit, value)),
    )
    result = delivery.delivery_sweeper_handler({}, None)
    assert result["exhausted"] == 1
    assert any(name == "HubDeliveryExhausted" for name, _, _ in metrics)


def test_durable_routing_only_for_durable_rows(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """F-06: a durable-mode row completes the Durable Functions wait via the
    callbackId; an http-mode row never does."""
    calls: list[dict[str, Any]] = []

    class _FakeLambda:
        def send_durable_execution_callback_success(
            self, **kwargs: Any
        ) -> dict[str, Any]:
            calls.append(kwargs)
            return {}

    deps.set_lambda_client(_FakeLambda())
    row = _completed_row(hub_env, mode="durable", callback_id="durable-cb-1")
    delivered = delivery.route_completion(
        system_id="cosmos", external_ref="act-456", row=row
    )
    assert delivered is True
    assert len(calls) == 1
    assert calls[0]["CallbackId"] == "durable-cb-1"
    payload = json.loads(calls[0]["Result"])
    assert payload["kind"] == "result"
    assert payload["externalRef"] == "act-456"
    # No HTTP delivery happened for the durable row.
    assert not hub_env["poster"].posts


def test_delivery_body_with_decimal_numbers_is_json_safe(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """BB-DEV-5 sweep: the delivery body (fast path + sweeper) must serialize
    a stored result carrying **Decimal** numbers (DynamoDB's default
    deserializer). Two layers: the sweeper's rows are coerced at the
    correlation-store read boundary, and the delivery body's own ``json.dumps``
    carries a Decimal-safe ``default=`` encoder — pre-fix, ``json.dumps``
    raised ``TypeError`` and the delivery never reached the caller."""
    # A raw row exactly as DynamoDB reads it back (Decimal numbers).
    raw_row = {
        "pk": "cosmos#act-456",
        "state": "completed",
        "mode": "http",
        "caller": "inventory-sync",
        "confirmationId": "conf-1",
        "result": {"data": {"amount": Decimal("19.99"), "count": Decimal(3)}},
    }
    body = json.loads(delivery._delivery_body(raw_row))
    assert body["result"]["data"] == {"amount": 19.99, "count": 3}

    # The sweeper path: scan rows are coerced at the read boundary, and the
    # signed POST body serializes cleanly.
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-789",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    store.complete(
        system_id="cosmos",
        external_ref="act-789",
        result={"data": {"amount": 19.99, "count": 3}},
    )
    rows = store.scan_undelivered(now=time.time())
    assert len(rows) == 1
    delivered = delivery.route_completion(
        system_id="cosmos", external_ref="act-789", row=rows[0]
    )
    assert delivered is True
    payload = json.loads(hub_env["poster"].posts[0][1])
    assert payload["result"]["data"] == {"amount": 19.99, "count": 3}


def test_durable_callback_payload_with_decimal_numbers_is_json_safe(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """BB-DEV-5 sweep: the durable completion payload
    (``send_durable_execution_callback_success``) serializes a stored result
    carrying Decimal numbers — pre-fix ``json.dumps`` raised ``TypeError``."""
    calls: list[dict[str, Any]] = []

    class _FakeLambda:
        def send_durable_execution_callback_success(
            self, **kwargs: Any
        ) -> dict[str, Any]:
            calls.append(kwargs)
            return {}

    deps.set_lambda_client(_FakeLambda())
    raw_row = {
        "pk": "cosmos#act-456",
        "state": "completed",
        "mode": "durable",
        "caller": "billing-bridge",
        "callbackId": "durable-cb-1",
        "confirmationId": "conf-1",
        "result": {"data": {"amount": Decimal("19.99"), "count": Decimal(3)}},
    }
    delivered = delivery.route_completion(
        system_id="cosmos", external_ref="act-456", row=raw_row
    )
    assert delivered is True
    payload = json.loads(calls[0]["Result"])
    assert payload["data"] == {"amount": 19.99, "count": 3}


def test_http_mode_row_never_completes_a_durable_wait(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """F-06: an http-mode row routes to the signed POST, never to a durable
    wait — even if a callbackId somehow rode along."""
    calls: list[dict[str, Any]] = []

    class _FakeLambda:
        def send_durable_execution_callback_success(
            self, **kwargs: Any
        ) -> dict[str, Any]:
            calls.append(kwargs)
            return {}

    deps.set_lambda_client(_FakeLambda())
    row = _completed_row(hub_env, mode="http")
    row["callbackId"] = "should-be-ignored"
    delivery.route_completion(system_id="cosmos", external_ref="act-456", row=row)
    assert not calls  # no durable completion for an http-mode row
    assert hub_env["poster"].posts  # the signed POST went out instead


# --------------------------------------------------------------------------
# SR-03: the default completion poster — https-only, redirects never followed.
# --------------------------------------------------------------------------


def test_default_poster_rejects_non_https_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``http`` callback_url would send the HMAC-signed body in cleartext:
    the poster rejects it (``(0, b"")`` → the sweeper's bounded retry +
    HubDeliveryExhausted path) **before any connection is made**."""
    import http.client

    constructed: list[Any] = []

    class _Sentinel:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            constructed.append(args)
            raise AssertionError("must not connect for a non-https URL")

    monkeypatch.setattr(http.client, "HTTPSConnection", _Sentinel)
    for url in (
        "http://caller.test/callbacks/x",
        "ftp://caller.test/x",
        "not-a-url",
        "",
    ):
        assert deps._default_poster(url, b"{}", {}) == (0, b"")
    assert not constructed


def test_default_poster_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 3xx from the caller's endpoint is returned as-is — following it
    could re-send the signed completion body (307/308 preserve it; 301/302/303
    re-request via GET) to the redirect target."""
    import http.client

    events: list[Any] = []

    class _FakeResponse:
        status = 302

        def read(self) -> bytes:
            return b"redirecting"

    class _FakeConnection:
        def __init__(self, host: str, port: Any = None, timeout: Any = None) -> None:
            events.append(("connect", host, port))

        def request(self, method: str, path: str, **kwargs: Any) -> None:
            events.append(("request", method, path))

        def getresponse(self) -> _FakeResponse:
            return _FakeResponse()

        def close(self) -> None:
            events.append(("close",))

    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeConnection)
    status, body = deps._default_poster(
        "https://caller.test/callbacks/x", b"{}", {"Content-Type": "application/json"}
    )
    assert (status, body) == (302, b"redirecting")
    # Exactly one connection and one request — the 302 was returned, not
    # followed to a second target.
    assert events == [
        ("connect", "caller.test", None),
        ("request", "POST", "/callbacks/x"),
        ("close",),
    ]


def test_default_poster_returns_the_response_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The happy path: a 2xx response's status + body are returned."""
    import http.client

    class _FakeResponse:
        status = 200

        def read(self) -> bytes:
            return b'{"ok": true}'

    class _FakeConnection:
        def __init__(self, host: str, port: Any = None, timeout: Any = None) -> None:
            pass

        def request(self, method: str, path: str, **kwargs: Any) -> None:
            pass

        def getresponse(self) -> _FakeResponse:
            return _FakeResponse()

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeConnection)
    assert deps._default_poster(CALLER_URL, b"{}", {}) == (200, b'{"ok": true}')


def test_default_poster_connection_failure_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connect-phase failure returns ``(0, b"")`` (the sweeper retries)."""
    import http.client

    class _FailingConnection:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("connection refused")

    monkeypatch.setattr(http.client, "HTTPSConnection", _FailingConnection)
    assert deps._default_poster(CALLER_URL, b"{}", {}) == (0, b"")
