"""Stub target tests (task 6.1, design D15/§10).

Unit tests for each scenario control (reject → TMF 409, never-callback → no
callback, slow/flaky legs, idempotency dedupe) and a local end-to-end run:
invoke → 202 + external ref → the signed callback arrives at a fake receiver
and completes the wait.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from integration_hub_stub.handler import StubState, make_handler


def _event(
    method: str, path: str, headers: dict[str, str] | None = None, body: Any = None
) -> dict[str, Any]:
    return {
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "body": json.dumps(body) if body is not None else None,
    }


class RecordingPoster:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((url, body, headers))
        return 200


def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, RecordingPoster, StubState]:
    monkeypatch.setenv("STUB_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("STUB_CALLBACK_SECRET", "stub-callback-secret")
    poster = RecordingPoster()
    state = StubState()
    handler = make_handler(
        state=state, poster=poster, sleep=_no_sleep, sync_callback=True
    )
    return handler, poster, state


def test_health(stub: tuple[Any, RecordingPoster, StubState]) -> None:
    handler, _, _ = stub
    response = handler(_event("GET", "/health"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["status"] == "UP"


def test_happy_accepts_and_calls_back(
    stub: tuple[Any, RecordingPoster, StubState],
) -> None:
    handler, poster, _ = stub
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    body = json.loads(response["body"])
    assert body["activationId"].startswith("act-")
    assert body["state"] == "pending"
    # The signed callback was delivered.
    assert len(poster.calls) == 1
    url, raw, headers = poster.calls[0]
    assert url == "https://hub.test/callbacks/stub"
    assert "X-Galaxy-Signature" in headers
    assert "X-Galaxy-Timestamp" in headers
    payload = json.loads(raw)
    assert payload["activationId"] == body["activationId"]
    assert payload["state"] == "completed"
    # The status flipped to completed.
    status = handler(
        _event("GET", f"/services/activations/{body['activationId']}"), None
    )
    assert json.loads(status["body"])["state"] == "completed"


def test_reject_scenario_returns_tmf_409(
    stub: tuple[Any, RecordingPoster, StubState],
) -> None:
    handler, poster, _ = stub
    response = handler(
        _event("POST", "/services/activations", {"X-Stub-Scenario": "reject"}), None
    )
    assert response["statusCode"] == 409
    body = json.loads(response["body"])
    assert body["reason"] == "StateConflict"
    assert not poster.calls  # no callback


def test_never_callback_scenario(stub: tuple[Any, RecordingPoster, StubState]) -> None:
    handler, poster, _ = stub
    response = handler(
        _event("POST", "/services/activations", {"X-Stub-Scenario": "never-callback"}),
        None,
    )
    assert response["statusCode"] == 202
    assert not poster.calls  # no callback
    activation_id = json.loads(response["body"])["activationId"]
    # The status stays pending (no callback flipped it).
    status = handler(_event("GET", f"/services/activations/{activation_id}"), None)
    assert json.loads(status["body"])["state"] == "pending"


def test_slow_scenario_applies_latency(
    stub: tuple[Any, RecordingPoster, StubState],
) -> None:
    _, _, _ = stub
    slept: list[float] = []
    # Rebuild with a sleep recorder.
    monkeypatch_poster = RecordingPoster()
    slow_handler = make_handler(
        state=StubState(),
        poster=monkeypatch_poster,
        sleep=slept.append,
        sync_callback=True,
    )
    response = slow_handler(
        _event(
            "POST",
            "/services/activations",
            {"X-Stub-Scenario": "slow", "X-Stub-Latency-Ms": "250"},
        ),
        None,
    )
    assert response["statusCode"] == 202
    assert 0.25 in slept  # the latency was applied


def test_flaky_scenario_fails_first_then_succeeds(
    stub: tuple[Any, RecordingPoster, StubState],
) -> None:
    handler, _, _ = stub
    headers = {"X-Stub-Scenario": "flaky", "Idempotency-Key": "k-flaky"}
    first = handler(_event("POST", "/services/activations", headers), None)
    assert first["statusCode"] == 503  # the first attempt fails
    second = handler(_event("POST", "/services/activations", headers), None)
    assert second["statusCode"] == 202  # the retry succeeds


def test_idempotency_dedupe(stub: tuple[Any, RecordingPoster, StubState]) -> None:
    handler, poster, _ = stub
    headers = {"Idempotency-Key": "k-dedupe"}
    first = handler(_event("POST", "/services/activations", headers), None)
    assert first["statusCode"] == 202
    first_id = json.loads(first["body"])["activationId"]
    second = handler(_event("POST", "/services/activations", headers), None)
    assert second["statusCode"] == 202
    # The same activation id — no second work, no second callback.
    assert json.loads(second["body"])["activationId"] == first_id
    assert len(poster.calls) == 1


def test_unknown_scenario_is_rejected(
    stub: tuple[Any, RecordingPoster, StubState],
) -> None:
    handler, _, _ = stub
    response = handler(
        _event("POST", "/services/activations", {"X-Stub-Scenario": "teleport"}), None
    )
    assert response["statusCode"] == 400
