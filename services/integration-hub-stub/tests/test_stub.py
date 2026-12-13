"""Stub target tests (task 6.1, design D15/§10).

Unit tests for each scenario control (reject → TMF 409, never-callback → no
callback, slow/flaky legs, idempotency dedupe) and a local end-to-end run:
invoke → 202 + external ref → the signed callback arrives at a fake receiver
and completes the wait.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from integration_hub_stub.handler import (
    CALLBACK_POST_ATTEMPTS,
    StubState,
    make_handler,
)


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
    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "stub-callback-secret")
    poster = RecordingPoster()
    state = StubState()
    handler = make_handler(state=state, poster=poster, sleep=_no_sleep)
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


class FlakyPoster:
    """Fails the first ``fail_times`` posts (with ``status``; 0 is what
    ``_default_poster`` returns on URLError/timeout), then accepts."""

    def __init__(self, fail_times: int = 1, status: int = 0) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []
        self.fail_times = fail_times
        self.status = status

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((url, body, headers))
        if len(self.calls) <= self.fail_times:
            return self.status
        return 200


def _flaky_stub(monkeypatch: pytest.MonkeyPatch, poster: Any) -> tuple[Any, StubState]:
    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "stub-callback-secret")
    state = StubState()
    handler = make_handler(state=state, poster=poster, sleep=_no_sleep)
    return handler, state


def test_failed_first_callback_post_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """m-1292 regression: a failed callback POST (the return code used to be
    ignored and a URLError/timeout mapped to a silent 0) is retried within
    the bounded loop — the second attempt delivers and the activation
    completes, so the hub's wait resolves."""
    poster = FlakyPoster(fail_times=1, status=0)
    handler, state = _flaky_stub(monkeypatch, poster)
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    # The failed first post was retried (the same signed payload).
    assert len(poster.calls) == 2
    assert poster.calls[0][:2] == poster.calls[1][:2]
    body = json.loads(response["body"])
    with state.lock:
        assert state.activations[body["activationId"]]["state"] == "completed"


def test_exhausted_callback_post_is_reported_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """m-1292: when every attempt fails the delivery is NOT silently
    swallowed — the attempts are made (bounded), the activation STAYS
    ``pending`` (the status endpoint tells the truth instead of lying
    completed) and the failure is logged at error level. The 202 still
    answers: the activation itself WAS accepted."""
    poster = FlakyPoster(fail_times=CALLBACK_POST_ATTEMPTS, status=503)
    handler, state = _flaky_stub(monkeypatch, poster)
    with caplog.at_level(logging.ERROR, logger="integration_hub_stub.handler"):
        response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    assert len(poster.calls) == CALLBACK_POST_ATTEMPTS
    body = json.loads(response["body"])
    with state.lock:
        assert state.activations[body["activationId"]]["state"] == "pending"
    status = handler(
        _event("GET", f"/services/activations/{body['activationId']}"), None
    )
    assert json.loads(status["body"])["state"] == "pending"
    assert any(
        record.levelname == "ERROR" and "callback post" in record.getMessage()
        for record in caplog.records
    )


def test_raising_poster_counts_as_a_failed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-1292: a poster that RAISES (a custom poster; the deployed
    ``_default_poster`` never raises) counts as a failed attempt — the post
    is retried and, once delivered, the activation completes."""

    class RaisingOnce:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
            self.calls += 1
            if self.calls == 1:
                raise ConnectionResetError("reset by peer")
            return 200

    poster = RaisingOnce()
    handler, state = _flaky_stub(monkeypatch, poster)
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    assert poster.calls == 2
    body = json.loads(response["body"])
    with state.lock:
        assert state.activations[body["activationId"]]["state"] == "completed"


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


# --------------------------------------------------------------------------
# CR-02 regression pins: the deployed env names (the stack sets GALAXY_*)
# and the CR-06 seed wiring.
# --------------------------------------------------------------------------


def test_callback_url_and_signature_come_from_the_galaxy_env_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler reads the GALAXY_* names the deployed stack sets
    (integration-hub-stub-stack.ts): GALAXY_HUB_CALLBACK_URL drives the
    delivery target and GALAXY_STUB_CALLBACK_SECRET (test-only inline)
    signs the callback. A STUB_* name would silently deliver nothing."""
    import hashlib
    import hmac

    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/deployed")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "deployed-secret")
    monkeypatch.delenv("GALAXY_STUB_CALLBACK_SECRET_ARN", raising=False)
    poster = RecordingPoster()
    handler = make_handler(state=StubState(), poster=poster, sleep=lambda _s: None)
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    assert len(poster.calls) == 1
    url, raw, headers = poster.calls[0]
    assert url == "https://hub.test/callbacks/deployed"
    timestamp = headers["X-Galaxy-Timestamp"]
    canonical = f"{timestamp}.{raw.decode('utf-8')}".encode()
    expected = hmac.new(b"deployed-secret", canonical, hashlib.sha256).hexdigest()
    assert headers["X-Galaxy-Signature"] == expected


def test_callback_secret_arn_env_name_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GALAXY_STUB_CALLBACK_SECRET_ARN (the deployed name) is fetched from
    Secrets Manager and used for the signature — no inline value needed."""
    import hashlib
    import hmac
    import sys
    import types

    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/deployed")
    monkeypatch.setenv(
        "GALAXY_STUB_CALLBACK_SECRET_ARN",
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub-stub/callback-hmac-AbCdEf",
    )
    monkeypatch.delenv("GALAXY_STUB_CALLBACK_SECRET", raising=False)
    fetched: list[str] = []

    class _FakeSecretsClient:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            fetched.append(SecretId)
            return {"SecretString": "arn-fetched-secret"}

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda name: _FakeSecretsClient()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    poster = RecordingPoster()
    handler = make_handler(state=StubState(), poster=poster, sleep=lambda _s: None)
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    assert fetched == [
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub-stub/callback-hmac-AbCdEf"
    ]
    _, raw, headers = poster.calls[0]
    timestamp = headers["X-Galaxy-Timestamp"]
    canonical = f"{timestamp}.{raw.decode('utf-8')}".encode()
    expected = hmac.new(b"arn-fetched-secret", canonical, hashlib.sha256).hexdigest()
    assert headers["X-Galaxy-Signature"] == expected


def test_seed_env_activation_ids_do_not_collide_across_cold_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-1255/m-1273 regression: the seeded activation id is derived from the
    forwarded ``Idempotency-Key``, not a per-environment counter — so two
    fresh environments (the counter resets on every cold start) produce
    DIFFERENT, non-overlapping ids for distinct activations. They can never
    regenerate an id the hub's correlation store (7-day TTL) still holds,
    which caused the non-retryable duplicate-external-ref collision that fell
    items to fallout. (This inverts the old CR-06 reproducibility pin: the
    counter-based seed regenerated held ids across cold starts.)"""
    monkeypatch.setenv("GALAXY_STUB_SEED", "galaxy-integration-hub-stub")

    def _ids_for(keys: list[str]) -> list[str]:
        poster = RecordingPoster()
        handler = make_handler(state=StubState(), poster=poster, sleep=lambda _s: None)
        ids: list[str] = []
        for key in keys:
            response = handler(
                _event("POST", "/services/activations", {"Idempotency-Key": key}), None
            )
            ids.append(json.loads(response["body"])["activationId"])
        return ids

    first_env = _ids_for(["item-a-a1", "item-b-a1"])
    second_env = _ids_for(["item-c-a1", "item-d-a1"])
    assert not (set(first_env) & set(second_env)), (
        "a cold start must not regenerate an id the correlation store holds "
        "(m-1255/m-1273 duplicate-external-ref collision)"
    )
    assert len(set(first_env)) == 2, "ids must stay unique within one environment"
    assert len(set(second_env)) == 2
    assert all(i.startswith("act-") for i in first_env + second_env)


def test_activation_id_is_stable_for_the_same_key_across_cold_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dedupe intent of the id: a retry of the SAME logical activation
    carries the same ``Idempotency-Key``, so it resolves to the same id even
    when it lands on a different (cold) stub instance whose in-memory dedupe
    map was wiped — the hub sees one consistent external ref, not two."""
    monkeypatch.setenv("GALAXY_STUB_SEED", "galaxy-integration-hub-stub")

    def _id_for(key: str) -> str:
        handler = make_handler(
            state=StubState(), poster=RecordingPoster(), sleep=lambda _s: None
        )
        response = handler(
            _event("POST", "/services/activations", {"Idempotency-Key": key}), None
        )
        return str(json.loads(response["body"])["activationId"])

    assert _id_for("item-a-a1") == _id_for("item-a-a1")
    assert _id_for("item-a-a1") != _id_for("item-a-a2"), (
        "a distinct activation (new attempt) must get a distinct id"
    )


def test_activation_id_derivation_is_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seeded id is ``act-<sha256(seed:key)[:12]>`` and the keyless id is
    a per-invocation uuid4 nonce — the derivation itself is pinned so a
    future refactor cannot silently reintroduce a resetting counter."""
    import hashlib

    monkeypatch.setenv("GALAXY_STUB_SEED", "galaxy-integration-hub-stub")
    handler = make_handler(
        state=StubState(), poster=RecordingPoster(), sleep=lambda _s: None
    )
    response = handler(
        _event("POST", "/services/activations", {"Idempotency-Key": "item-z-a1"}), None
    )
    expected = (
        "act-"
        + hashlib.sha256(b"galaxy-integration-hub-stub:item-z-a1").hexdigest()[:12]
    )
    assert json.loads(response["body"])["activationId"] == expected


def test_without_seed_activation_ids_are_unique(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No seed (the local suites' path): uuid-based ids, unique per call."""
    monkeypatch.delenv("GALAXY_STUB_SEED", raising=False)
    poster = RecordingPoster()
    handler = make_handler(state=StubState(), poster=poster, sleep=lambda _s: None)
    ids = {
        json.loads(handler(_event("POST", "/services/activations"), None)["body"])[
            "activationId"
        ]
        for _ in range(5)
    }
    assert len(ids) == 5


# --------------------------------------------------------------------------
# IH-8.4-1 regression pins: the callback is delivered SYNCHRONOUSLY, before
# the 202 returns (Lambda freezes the environment after the response — the
# old daemon-thread POST was suspended and never completed on the deployed
# stub), and the configured callback delay is clamped to MAX_CALLBACK_DELAY_S.
# --------------------------------------------------------------------------


def test_default_handler_delivers_the_callback_before_returning_202(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployed wiring (make_handler() defaults) delivers the signed
    callback inline: when the POST returns its 202, the callback has already
    been posted and the activation flipped to completed — nothing is left
    for a frozen background thread to do."""
    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "stub-callback-secret")
    monkeypatch.delenv("GALAXY_STUB_CALLBACK_SECRET_ARN", raising=False)
    poster = RecordingPoster()
    # The deployed shape: make_handler() with only the poster injected
    # (state/sleep default) — delivery must still be inline.
    handler = make_handler(poster=poster)
    response = handler(_event("POST", "/services/activations"), None)
    assert response["statusCode"] == 202
    # Delivered BEFORE the response returned — no thread, no wait.
    assert len(poster.calls) == 1
    activation_id = json.loads(response["body"])["activationId"]
    status = handler(_event("GET", f"/services/activations/{activation_id}"), None)
    assert json.loads(status["body"])["state"] == "completed"


def test_callback_delay_is_clamped_to_the_bounded_maximum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured X-Stub-Callback-Delay-Ms beyond MAX_CALLBACK_DELAY_S is
    clamped — the synchronous delivery must stay inside the 30 s Lambda
    timeout (IH-8.4-1)."""
    from integration_hub_stub.handler import MAX_CALLBACK_DELAY_S

    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "stub-callback-secret")
    monkeypatch.delenv("GALAXY_STUB_CALLBACK_SECRET_ARN", raising=False)
    slept: list[float] = []
    handler = make_handler(
        state=StubState(), poster=RecordingPoster(), sleep=slept.append
    )
    response = handler(
        _event(
            "POST",
            "/services/activations",
            {"X-Stub-Callback-Delay-Ms": "600000"},
        ),
        None,
    )
    assert response["statusCode"] == 202
    assert slept == [MAX_CALLBACK_DELAY_S]
