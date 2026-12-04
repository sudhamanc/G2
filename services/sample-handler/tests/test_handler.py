"""End-to-end tests for the sample handler (task 9.1).

Proves the conventions the library guarantees, with fakes/moto and no AWS:
correlation id in log records + echoed on the response, a TMF-shaped 400, a
contained 500, and a duplicate submission returning the original result with
exactly one side effect, one outbox row and one published envelope.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import boto3
import psycopg.errors
import pytest
from galaxy_common.observability import CorrelationFilter
from galaxy_common.testing import (
    FakeExecutor,
    InMemoryPublisher,
    make_api_event,
)
from moto import mock_aws

import galaxy_sample_handler.app as sample

TABLE = os.environ["IDEMPOTENCY_TABLE_NAME"]


class FakeLambdaContext:
    function_name = "sample-handler"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


class FakeProvider:
    """ConnectionProvider returning one fixed connection."""

    def __init__(self, conn: FakeExecutor) -> None:
        self.conn = conn

    def connect(self) -> FakeExecutor:
        return self.conn


class UniqueOrderExecutor(FakeExecutor):
    """FakeExecutor enforcing the sample_order(external_id) unique index.

    Raises psycopg ``UniqueViolation`` (SQLSTATE 23505) on a duplicate
    external_id — the natural-key backstop the factory maps to 409.
    """

    def __init__(self) -> None:
        super().__init__()
        self.external_ids: set[str] = set()

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if "INSERT INTO sample_order" in sql and params:
            external_id = str(params[1])
            if external_id in self.external_ids:
                raise psycopg.errors.UniqueViolation(
                    "duplicate key value violates unique constraint"
                )
            self.external_ids.add(external_id)
        return super().execute(sql, params)


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> Any:
    """moto DynamoDB + a fresh executor/publisher wired into the handler."""
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        executor = FakeExecutor()
        publisher = InMemoryPublisher()
        monkeypatch.setattr(sample, "_provider", FakeProvider(executor))
        monkeypatch.setattr(sample, "_publisher", publisher)
        yield executor, publisher


def _command(
    body: dict[str, Any], headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method="POST", path="/sample-orders", headers=headers, body=body
    )


# --------------------------------------------------------------------------
# correlation + TMF error shape + contained 500
# --------------------------------------------------------------------------


def test_correlation_in_logs_and_echoed(setup: Any) -> None:
    _executor, _publisher = setup
    # The handler's logger is built at import time, so capture log records
    # directly from the logger rather than via stdout capture.
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    capture = _Capture()
    capture.addFilter(CorrelationFilter())
    target = logging.getLogger(os.environ["POWERTOOLS_SERVICE_NAME"])
    target.addHandler(capture)
    try:
        event = _command(
            {"externalId": "ext-1", "name": "Order 1"},
            {"X-Correlation-Id": "corr-sample-1"},
        )
        response = sample.handler(event, FakeLambdaContext())

        assert response["statusCode"] == 201
        # ICA-14: one casing convention — response header keys are lower-cased.
        assert response["headers"]["x-correlation-id"] == "corr-sample-1"
        assert response["headers"]["content-type"] == "application/json"

        assert records, "expected log records"
        assert all(
            getattr(record, "correlation_id", None) == "corr-sample-1"
            for record in records
        )
    finally:
        target.removeHandler(capture)


def test_invalid_body_maps_to_400_tmf_shape(setup: Any) -> None:
    _executor, _publisher = setup
    # externalId present (so the idempotency key resolves) but name missing.
    event = _command({"externalId": "ext-1"})
    response = sample.handler(event, FakeLambdaContext())

    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["code"] == "400"
    assert body["reason"] == "InvalidInput"
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }


def test_force_boom_contained_500(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _executor, _publisher = setup
    monkeypatch.setenv("SAMPLE_FORCE_BOOM", "true")
    event = _command({"externalId": "ext-1", "name": "Order 1"})
    response = sample.handler(event, FakeLambdaContext())

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    # No internal detail leaks.
    assert "RuntimeError" not in response["body"]
    assert "Traceback" not in response["body"]


# --------------------------------------------------------------------------
# idempotent duplicate handling
# --------------------------------------------------------------------------


def test_duplicate_returns_original_result(setup: Any) -> None:
    executor, publisher = setup
    event = _command(
        {"externalId": "ext-1", "name": "Order 1"}, {"Idempotency-Key": "key-1"}
    )

    first = sample.handler(event, FakeLambdaContext())
    second = sample.handler(event, FakeLambdaContext())

    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])

    # Exactly one side effect: one sample_order INSERT committed.
    order_inserts = [
        sql for sql, _ in executor.committed if "INSERT INTO sample_order" in sql
    ]
    assert len(order_inserts) == 1
    # Exactly one outbox row.
    outbox_inserts = [
        sql for sql, _ in executor.committed if "INSERT INTO outbox" in sql
    ]
    assert len(outbox_inserts) == 1
    # One published envelope.
    assert len(publisher.published) == 1
    assert publisher.published[0]["type"] == "galaxy.sample.SampleOrderCreateEvent"


def test_duplicate_external_id_under_different_key_409(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unique-index backstop maps a duplicate natural key to 409."""
    executor = UniqueOrderExecutor()
    publisher = InMemoryPublisher()
    monkeypatch.setattr(sample, "_provider", FakeProvider(executor))
    monkeypatch.setattr(sample, "_publisher", publisher)

    first = sample.handler(
        _command(
            {"externalId": "ext-dup", "name": "Order"}, {"Idempotency-Key": "key-1"}
        ),
        FakeLambdaContext(),
    )
    assert first["statusCode"] == 201

    # Same externalId under a *different* idempotency key -> unique-index backstop.
    second = sample.handler(
        _command(
            {"externalId": "ext-dup", "name": "Order"}, {"Idempotency-Key": "key-2"}
        ),
        FakeLambdaContext(),
    )
    assert second["statusCode"] == 409
    body = json.loads(second["body"])
    assert body["reason"] == "AlreadyProcessed"


def test_scripted_occ_conflict_retried(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scripted serialization conflict is retried by db.transaction and succeeds."""
    executor = FakeExecutor()
    conflicts = {"n": 0}
    original_execute = executor.execute

    def flaky_execute(sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if "INSERT INTO sample_order" in sql and conflicts["n"] == 0:
            conflicts["n"] += 1
            raise psycopg.errors.SerializationFailure("serialization conflict")
        return original_execute(sql, params)

    executor.execute = flaky_execute  # type: ignore[method-assign]
    publisher = InMemoryPublisher()
    monkeypatch.setattr(sample, "_provider", FakeProvider(executor))
    monkeypatch.setattr(sample, "_publisher", publisher)

    response = sample.handler(
        _command(
            {"externalId": "ext-occ", "name": "Order"}, {"Idempotency-Key": "key-occ"}
        ),
        FakeLambdaContext(),
    )

    assert response["statusCode"] == 201
    assert conflicts["n"] == 1  # the conflict was raised once, then retried
