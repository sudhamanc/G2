"""Completion delivery + sweeper tests (task 5.4, design §4.4/§4.5; TM-IH-19/28/22).

Delivery failure → the sweeper retries with the **same** ``confirmationId``;
the backoff cap → ``HubDeliveryExhausted`` metric + audit (the row is left
for audit); durable routing runs **only** for ``hub_caller.mode='durable'``
rows (an http-mode row never completes a durable wait — F-06).
"""

from __future__ import annotations

import json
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
    assert "X-Galaxy-Signature" in headers
    assert "X-Galaxy-Timestamp" in headers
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
