"""Unit tests for the deploy-time coordinator warm-up custom resource
(add-orchestration task 10.2; the m-1281 decision).

Proves, with a fake Lambda client (no AWS, no network):
- Create invokes the coordinator ONCE with the empty SQS batch
  ({"Records": []}) and reports "warmed";
- the invoke is best effort — a failure is logged and reported in Data, never
  raised (the deploy must not fail over a warm-up);
- a missing coordinator ARN skips the warm-up (no invoke);
- Delete is a no-op (no invoke).
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

import galaxy_orchestration_warmup.handler as handler_mod
from galaxy_orchestration_warmup.handler import lambda_handler


class FakeLambda:
    """Minimal lambda surface: records the invoke, returns a canned response."""

    def __init__(self, status_code: int = 200, raise_exc: Exception | None = None):
        self._status_code = status_code
        self._raise_exc = raise_exc
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._raise_exc is not None:
            raise self._raise_exc
        return {"StatusCode": self._status_code}


def create_event() -> dict[str, Any]:
    return {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Warmup",
        "ResourceProperties": {},
    }


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "GALAXY_COORDINATOR_FUNCTION_ARN",
        "arn:aws:lambda:us-east-2:123456789012:function:galaxy-dev-orchestration-coordinator",
    )


def test_create_invokes_the_coordinator_with_an_empty_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeLambda(status_code=200)
    monkeypatch.setattr(handler_mod, "_get_lambda", lambda: fake)

    response = lambda_handler(create_event(), None)

    assert response["PhysicalResourceId"] == "coordinator-warmup"
    assert response["Data"]["status"] == "warmed"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["FunctionName"] == (
        "arn:aws:lambda:us-east-2:123456789012:function:"
        "galaxy-dev-orchestration-coordinator"
    )
    assert call["InvocationType"] == "RequestResponse"
    # The empty SQS batch — the coordinator processes zero records (a no-op).
    import json

    assert json.loads(call["Payload"]) == {"Records": []}


def test_invoke_failure_is_best_effort_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeLambda(raise_exc=RuntimeError("throttling blip"))
    monkeypatch.setattr(handler_mod, "_get_lambda", lambda: fake)

    with caplog.at_level(logging.INFO):
        response = lambda_handler(create_event(), None)

    # The deploy must NOT fail over a warm-up — the outcome is reported, not raised.
    assert response["Data"]["status"] == "failed"
    assert "throttling blip" in response["Data"]["detail"]
    assert "throttling blip" in caplog.text


def test_missing_coordinator_arn_skips_the_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_COORDINATOR_FUNCTION_ARN")
    fake = FakeLambda()
    monkeypatch.setattr(handler_mod, "_get_lambda", lambda: fake)

    response = lambda_handler(create_event(), None)

    assert response["Data"]["status"] == "skipped"
    assert fake.calls == []


def test_delete_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLambda()
    monkeypatch.setattr(handler_mod, "_get_lambda", lambda: fake)

    response = lambda_handler(
        {"RequestType": "Delete", "PhysicalResourceId": "wu"}, None
    )

    assert response["PhysicalResourceId"] == "wu"
    assert fake.calls == []
