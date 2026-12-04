"""Unit tests for galaxy_common.handler (task 8.1) and galaxy_common.testing (8.2).

DynamoDB is mocked with moto for the idempotency cases; no AWS needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
import warnings
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from galaxy_common.db import OccExhaustedError
from galaxy_common.handler import TmfResponse, tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.testing import make_api_event, parse_log_lines

TABLE = "galaxy-idempotency-handler-test"
ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"


class FakeLambdaContext:
    function_name = "test-func"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


@pytest.fixture
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-handler-test")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield TABLE


# --------------------------------------------------------------------------
# 8.1 — handler factory guarantees
# --------------------------------------------------------------------------


def test_unmapped_exception_contained_500(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unmapped exception is contained as a TMF-shaped 500 and logged with the
    request's correlation id; no stack trace or exception text in the body."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-contained-test")

    def business(request: Any) -> TmfResponse:
        raise RuntimeError("db connection string leaked: postgres://user:pass@host")

    handler = tmf_handler(business)
    event = make_api_event(
        method="POST", path="/test", headers={"X-Correlation-Id": "corr-123"}
    )
    response = handler(event, FakeLambdaContext())

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    assert body["code"] and body["reason"]
    assert body["reason"] == "InternalServerError"
    # RC-02: no stack trace, exception text, or config in the response body.
    assert "postgres" not in response["body"]
    assert "Traceback" not in response["body"]
    assert "leaked" not in response["body"]
    assert "RuntimeError" not in response["body"]

    # The failure is logged (with the correlation id) for diagnosis.
    logs = parse_log_lines(capsys.readouterr().out)
    assert any(
        record.get("correlation_id") == "corr-123" and record.get("level") == "ERROR"
        for record in logs
    )


def test_500_matches_tmf_error_shape() -> None:
    """The contained 500 body matches the declared TMF Error shape."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-shape-test"

    def business(request: Any) -> TmfResponse:
        raise RuntimeError("boom")

    handler = tmf_handler(business)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 500
    body = json.loads(response["body"])
    # Only TMF Error fields are present (the declared response set is intact).
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"


def test_credential_absent_from_error_body() -> None:
    """A credential in the exception text never reaches the response body."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-cred-test"

    def business(request: Any) -> TmfResponse:
        raise RuntimeError(f"upstream rejected key {ACCESS_KEY_ID}")

    handler = tmf_handler(business)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 500
    assert ACCESS_KEY_ID not in response["body"]


def test_mapped_downstream_exception_uses_mapped_status() -> None:
    """A recognised downstream failure (OCC exhaustion) maps to its TMF status,
    not the contained 500 (tmf.map_exception is used by the factory)."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-occ-test"

    def business(request: Any) -> TmfResponse:
        raise OccExhaustedError(attempts=5)

    handler = tmf_handler(business)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"


def test_correlation_inherited_and_echoed(capsys: pytest.CaptureFixture[str]) -> None:
    """A valid inbound correlation id is on every log record and echoed back."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-corr-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(201, {"id": "1"})

    handler = tmf_handler(business)
    event = make_api_event(
        method="POST", path="/test", headers={"X-Correlation-Id": "corr-echo"}
    )
    response = handler(event, FakeLambdaContext())

    assert response["headers"]["X-Correlation-Id"] == "corr-echo"
    assert response["headers"]["content-type"] == "application/json"
    logs = parse_log_lines(capsys.readouterr().out)
    assert logs
    assert all(record.get("correlation_id") == "corr-echo" for record in logs)


def test_missing_correlation_generated(capsys: pytest.CaptureFixture[str]) -> None:
    """Without a header a fresh id is generated, logged and echoed."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-gen-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(200, {"ok": True})

    handler = tmf_handler(business)
    response = handler(make_api_event(method="POST", path="/test"), FakeLambdaContext())

    echoed = response["headers"]["X-Correlation-Id"]
    assert echoed
    logs = parse_log_lines(capsys.readouterr().out)
    assert all(record.get("correlation_id") == echoed for record in logs)


def test_invalid_body_maps_to_400() -> None:
    """A body that is not a JSON object is a generic 400 InvalidInput."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-400-test"

    def business(request: Any) -> TmfResponse:  # pragma: no cover - never reached
        return TmfResponse(200, {})

    handler = tmf_handler(business)
    event = make_api_event(method="POST", path="/test", body="[1,2,3]")  # not an object
    response = handler(event, FakeLambdaContext())

    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["code"] == "400"
    assert body["reason"] == "InvalidInput"


def test_failed_command_does_not_consume_key(moto_table: str) -> None:
    """An unmapped exception deletes the IN_PROGRESS record; a retry re-executes."""
    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        raise RuntimeError("boom")

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 500

    # The IN_PROGRESS record was deleted — the key was not consumed.
    items = boto3.client("dynamodb", region_name="us-east-2").scan(
        TableName=moto_table
    )["Items"]
    assert items == []

    # A retry with the same key re-executes the command.
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 500
    assert counter[0] == 2


def test_replay_carries_current_correlation_id(moto_table: str) -> None:
    """A duplicate replays the stored body but carries the current request's id."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-replay-test"

    def business(request: Any) -> TmfResponse:
        return TmfResponse(201, {"id": "order-1"})

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
    )
    event_first = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-first"},
        body={"externalId": "ext-1"},
    )
    event_replay = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-second"},
        body={"externalId": "ext-1"},
    )

    first = handler(event_first, FakeLambdaContext())
    replay = handler(event_replay, FakeLambdaContext())

    assert first["statusCode"] == 201
    assert replay["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(replay["body"])  # same stored body
    # R-3: the replay carries the *current* request's correlation id.
    assert first["headers"]["X-Correlation-Id"] == "corr-first"
    assert replay["headers"]["X-Correlation-Id"] == "corr-second"


def test_duplicate_returns_original_result(moto_table: str) -> None:
    """A sequential duplicate returns the original result with one side effect."""
    os.environ["POWERTOOLS_SERVICE_NAME"] = "galaxy-dup-test"
    counter = [0]

    def business(request: Any) -> TmfResponse:
        counter[0] += 1
        return TmfResponse(201, {"id": "order-1"})

    handler = tmf_handler(
        business,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
    )
    event = make_api_event(
        method="POST",
        path="/test",
        headers={"Idempotency-Key": "key-1"},
        body={"externalId": "ext-1"},
    )

    first = handler(event, FakeLambdaContext())
    second = handler(event, FakeLambdaContext())

    assert counter[0] == 1
    # Same status and body (the correlation-id header differs per request).
    assert first["statusCode"] == second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])


# --------------------------------------------------------------------------
# 8.2 — testing module TM-05 guards
# --------------------------------------------------------------------------


def test_testing_extra_declared_in_pyproject() -> None:
    """The [testing] optional-dependency extra is declared (TM-05 packaging guard)."""
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    optional = data["project"].get("optional-dependencies", {})
    assert "testing" in optional


def _run_import_subprocess(extra_env: dict[str, str], drop: tuple[str, ...]) -> str:
    env = {key: value for key, value in os.environ.items() if key not in drop}
    env.update(extra_env)
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "always::UserWarning",
            "-c",
            "import galaxy_common.testing",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout + proc.stderr


def test_import_warning_fires_outside_test_context() -> None:
    """Importing without PYTEST_CURRENT_TEST / override emits the UserWarning."""
    output = _run_import_subprocess(
        {}, drop=("PYTEST_CURRENT_TEST", "GALAXY_ALLOW_TESTING_IMPORT")
    )
    assert "TEST-ONLY" in output


def test_import_warning_suppressed_with_override() -> None:
    """GALAXY_ALLOW_TESTING_IMPORT=1 suppresses the warning (demo contexts)."""
    output = _run_import_subprocess(
        {"GALAXY_ALLOW_TESTING_IMPORT": "1"}, drop=("PYTEST_CURRENT_TEST",)
    )
    assert "TEST-ONLY" not in output


def test_no_warning_inside_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside pytest (PYTEST_CURRENT_TEST set) the check does not warn."""
    monkeypatch.delenv("GALAXY_ALLOW_TESTING_IMPORT", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_no_warning_inside_pytest (call)")
    testing_module = sys.modules["galaxy_common.testing"]  # already imported at top
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        testing_module._check_test_context()
    assert not any("TEST-ONLY" in str(w.message) for w in caught)
