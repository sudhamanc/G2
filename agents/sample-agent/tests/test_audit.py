"""Unit tests for ``runtime/audit.py``.

Task 3.2 of ``add-agent-runtime-and-mcp-gateway``. Pins design › Audit record
schema, design › Data model and threat-model T-1 / T-3 / T-12 / R-1 / R-2 /
R-6 / I-6 / I-8: the append-only conditional ``PutItem`` writer on
``galaxy-agent-tool-audit``, the exact item schema, write-before-refuse and
the executed-outcome write-failure behaviour.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import boto3
import pytest
from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics.base import PowertoolsUserWarning
from botocore.exceptions import ClientError
from moto import mock_aws

from galaxy_sample_agent.runtime import audit
from galaxy_sample_agent.runtime.audit import (
    AUDIT_CONDITION_EXPRESSION,
    AUDIT_TTL_SECONDS,
    AUDIT_WRITE_FAILED,
    DEFAULT_AUDIT_TABLE_NAME,
    AuditRecord,
    AuditWriter,
    ExecutedAuditResult,
    RefusalAuditResult,
    build_audit_item,
    generate_ulid,
    record_executed,
    record_refusal,
)
from galaxy_sample_agent.testing import seams

RUNTIME_SOURCE_DIR = (
    Path(__file__).resolve().parents[1] / "src" / "galaxy_sample_agent" / "runtime"
)

TABLE_NAME = "galaxy-agent-tool-audit"
CORRELATION = "corr-1"
AGENT = "sample-agent"
TOOL = "updateProductSpecification"
COMPONENT = "product-catalog"
SUB = "u-2"
CONFIRMATION_ID = "0a1b2c3d-0000-4000-8000-000000000001"
ARGS_HASH = "5bdb7a49a253568b2de9b862251c7b661c63360a537c9ebf9b7c2a91e6ddabb4"
CONFIRMED_AT = "2026-01-01T00:00:00Z"
IDEMPOTENCY_KEY = "idem-77ab55978137cbdb7f586c090c767fd8"
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"

#: 2026-01-01T00:00:00.125Z; TTL = recordedAt + 7,776,000 s = 2026-04-01T00:00:00Z.
NOW = 1767225600.125
RECORDED_AT = "2026-01-01T00:00:00.125Z"
EXPIRES_AT = 1775001600

EXPECTED_RECORDED_AT_TOOL_ID = f"{RECORDED_AT}#{TOOL}#{ULID}"

RAISING_ERROR_TEXT = (
    "internal table endpoint arn:aws:dynamodb:us-east-2:123:table/secret"
)

ALLOWED_ITEM_FIELDS = frozenset(
    {
        "correlationId",
        "recordedAtToolId",
        "recordedAt",
        "agent",
        "tool",
        "component",
        "actingUser",
        "outcome",
        "reason",
        "confirmationId",
        "argsHash",
        "confirmedAt",
        "expiresAt",
        "idempotencyKey",
    }
)


class _LogCapture(logging.Handler):
    """Captures records emitted through the Powertools logger handler."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _RecordingMetrics:
    """Powertools Metrics stand-in recording ``add_metric`` calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, float]] = []
        self.flushes = 0
        self.clears = 0

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.calls.append((name, unit, value))

    def flush_metrics(self) -> None:
        self.flushes += 1

    def clear_metrics(self) -> None:
        self.clears += 1

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.calls if metric == name)


class _MemorySink:
    """In-memory sink implementing the audit writer seam."""

    def __init__(self) -> None:
        self.items: list[Mapping[str, Any]] = []

    def record(self, item: Mapping[str, Any]) -> None:
        self.items.append(item)


class _RaisingSink:
    """Sink whose append always fails (simulates the table rejecting a write)."""

    def __init__(self) -> None:
        self.calls = 0

    def record(self, item: Mapping[str, Any]) -> None:
        self.calls += 1
        raise RuntimeError(RAISING_ERROR_TEXT)


class _FakeDynamoClient:
    """DynamoDB client double recording every put_item call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> _RecordingMetrics:
    recorder = _RecordingMetrics()
    monkeypatch.setattr(audit, "_metrics", recorder)
    return recorder


@pytest.fixture
def log_capture() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    audit._logger.addHandler(capture)
    try:
        yield capture
    finally:
        audit._logger.removeHandler(capture)


@pytest.fixture(autouse=True)
def _clear_audit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_AUDIT_TABLE_NAME", raising=False)


def _refusal_record(**overrides: Any) -> AuditRecord:
    values: dict[str, Any] = {
        "correlation_id": CORRELATION,
        "agent": AGENT,
        "tool": TOOL,
        "component": COMPONENT,
        "outcome": "refused",
        "acting_user": SUB,
        "reason": "confirmation_missing",
        "confirmation_id": CONFIRMATION_ID,
        "args_hash": ARGS_HASH,
    }
    values.update(overrides)
    return AuditRecord(**values)


def _executed_record(**overrides: Any) -> AuditRecord:
    values: dict[str, Any] = {
        "correlation_id": CORRELATION,
        "agent": AGENT,
        "tool": TOOL,
        "component": COMPONENT,
        "outcome": "executed",
        "acting_user": SUB,
        "confirmation_id": CONFIRMATION_ID,
        "args_hash": ARGS_HASH,
        "confirmed_at": CONFIRMED_AT,
        "idempotency_key": IDEMPOTENCY_KEY,
    }
    values.update(overrides)
    return AuditRecord(**values)


# --- Audit item schema ----------------------------------------------------


def test_audit__build_audit_item__matches_data_model_for_confirmation_missing_refusal() -> (
    None
):
    item = build_audit_item(_refusal_record(), now=NOW, ulid=ULID)

    assert item == {
        "correlationId": CORRELATION,
        "recordedAtToolId": EXPECTED_RECORDED_AT_TOOL_ID,
        "recordedAt": RECORDED_AT,
        "agent": AGENT,
        "tool": TOOL,
        "component": COMPONENT,
        "actingUser": SUB,
        "outcome": "refused",
        "reason": "confirmation_missing",
        "confirmationId": CONFIRMATION_ID,
        "argsHash": ARGS_HASH,
        "expiresAt": EXPIRES_AT,
    }
    assert isinstance(item["expiresAt"], int)
    assert item["expiresAt"] == EXPIRES_AT == int(NOW) + AUDIT_TTL_SECONDS
    for key, value in item.items():
        if key != "expiresAt":
            assert isinstance(value, str), key


def test_audit__build_audit_item__executed_record_carries_confirmation_and_key() -> (
    None
):
    item = build_audit_item(_executed_record(), now=NOW, ulid=ULID)

    assert item["outcome"] == "executed"
    assert item["actingUser"] == SUB
    assert item["confirmationId"] == CONFIRMATION_ID
    assert item["confirmedAt"] == CONFIRMED_AT
    assert item["idempotencyKey"] == IDEMPOTENCY_KEY
    assert item["argsHash"] == ARGS_HASH
    assert "reason" not in item
    assert item["recordedAtToolId"] == EXPECTED_RECORDED_AT_TOOL_ID
    assert item["expiresAt"] == EXPIRES_AT


def test_audit__build_audit_item__no_acting_user_refusal_omits_acting_user() -> None:
    record = AuditRecord(
        correlation_id=CORRELATION,
        agent=AGENT,
        tool="listProductSpecification",
        component=COMPONENT,
        outcome="refused",
        reason="no_acting_user",
    )
    item = build_audit_item(record, now=NOW, ulid=ULID)

    assert item == {
        "correlationId": CORRELATION,
        "recordedAtToolId": f"{RECORDED_AT}#listProductSpecification#{ULID}",
        "recordedAt": RECORDED_AT,
        "agent": AGENT,
        "tool": "listProductSpecification",
        "component": COMPONENT,
        "outcome": "refused",
        "reason": "no_acting_user",
        "expiresAt": EXPIRES_AT,
    }
    assert "actingUser" not in item
    assert "argsHash" not in item


def test_audit__build_audit_item__permission_denied_refusal_has_no_confirmation_id() -> (
    None
):
    record = _refusal_record(reason="permission_denied", confirmation_id=None)
    item = build_audit_item(record, now=NOW, ulid=ULID)

    assert item["reason"] == "permission_denied"
    assert "confirmationId" not in item
    assert item["actingUser"] == SUB
    assert item["argsHash"] == ARGS_HASH


@pytest.mark.parametrize(
    ("kind", "overrides"),
    [
        ("refused", {"outcome": "allowed"}),
        ("refused", {"reason": "unknown_reason"}),
        ("refused", {"confirmation_id": None}),
        ("refused", {"reason": "permission_denied", "acting_user": None}),
        ("refused", {"reason": "no_acting_user", "acting_user": SUB}),
        (
            "refused",
            {
                "reason": "no_acting_user",
                "acting_user": None,
                "confirmation_id": CONFIRMATION_ID,
            },
        ),
        ("refused", {"confirmed_at": CONFIRMED_AT}),
        ("refused", {"idempotency_key": IDEMPOTENCY_KEY}),
        (
            "refused",
            {"reason": "permission_denied", "confirmation_id": CONFIRMATION_ID},
        ),
        ("executed", {"confirmed_at": None}),
        ("executed", {"idempotency_key": None}),
        ("executed", {"confirmation_id": None}),
        ("executed", {"acting_user": None}),
        ("executed", {"args_hash": None}),
        ("executed", {"reason": "component_error"}),
        ("executed", {"outcome": "refused"}),
    ],
    ids=[
        "unknown-outcome",
        "unknown-refusal-reason",
        "confirmation-missing-without-id",
        "permission-denied-without-user",
        "no-acting-user-with-user",
        "no-acting-user-with-confirmation-id",
        "refused-with-confirmed-at",
        "refused-with-idempotency-key",
        "permission-denied-with-confirmation-id",
        "executed-without-confirmed-at",
        "executed-without-idempotency-key",
        "executed-without-confirmation-id",
        "executed-without-acting-user",
        "executed-without-args-hash",
        "executed-with-reason",
        "executed-with-refused-outcome",
    ],
)
def test_audit__build_audit_item__rejects_records_violating_the_schema(
    kind: str, overrides: dict[str, Any]
) -> None:
    record = (
        _refusal_record(**overrides)
        if kind == "refused"
        else _executed_record(**overrides)
    )
    with pytest.raises(ValueError):
        build_audit_item(record, now=NOW, ulid=ULID)


@pytest.mark.parametrize(
    "ulid", ["not-a-ulid", "01ARZ3NDEKTSV4RRFFQ69G5FA", "01arZ3ndektsv4rrffq69g5fav"]
)
def test_audit__build_audit_item__rejects_a_malformed_ulid(ulid: str) -> None:
    with pytest.raises(ValueError):
        build_audit_item(_refusal_record(), now=NOW, ulid=ulid)


def test_audit__build_audit_item__refuses_blank_identifiers() -> None:
    with pytest.raises(ValueError):
        build_audit_item(_refusal_record(correlation_id=""), now=NOW, ulid=ULID)
    with pytest.raises(ValueError):
        build_audit_item(_refusal_record(tool=""), now=NOW, ulid=ULID)


def test_audit__build_audit_item__contains_no_token_raw_arguments_or_result() -> None:
    item = build_audit_item(_refusal_record(), now=NOW, ulid=ULID)

    assert set(item) <= ALLOWED_ITEM_FIELDS
    # No raw argument payload: the only trace of the arguments is the hash.
    assert "ps-1" not in "".join(str(value) for value in item.values())
    assert "lifecycleStatus" not in "".join(str(value) for value in item.values())
    for forbidden in ("token", "credential", "authorization", "arguments", "result"):
        assert not any(forbidden in key.lower() for key in item)
    assert re.fullmatch(r"[0-9a-f]{64}", item["argsHash"])
    assert item["argsHash"] != '{"id":"ps-1","lifecycleStatus":"active"}'


# --- Refusal and executed write behaviour ---------------------------------


def test_audit__record_refusal__writes_the_row_and_keeps_the_call_refused(
    metrics: _RecordingMetrics, log_capture: _LogCapture
) -> None:
    sink = _MemorySink()
    record = _refusal_record()

    result = record_refusal(sink, record, now=NOW, ulid=ULID)

    assert isinstance(result, RefusalAuditResult)
    assert result.refused is True
    assert result.audit_written is True
    assert result.tool_error is None
    assert list(sink.items) == [build_audit_item(record, now=NOW, ulid=ULID)]
    assert metrics.calls == []
    assert log_capture.records == []


def test_audit__record_refusal__write_failure_keeps_refusal_with_contained_error(
    metrics: _RecordingMetrics, log_capture: _LogCapture
) -> None:
    sink = _RaisingSink()
    record = _refusal_record()

    result = record_refusal(sink, record, now=NOW, ulid=ULID)

    # Never an allow: the call stays refused and the model gets the contained
    # audit_write_failed tool error instead of an internal detail.
    assert isinstance(result, RefusalAuditResult)
    assert result.refused is True
    assert result.audit_written is False
    assert result.tool_error == AUDIT_WRITE_FAILED == "audit_write_failed"
    assert sink.calls == 1

    assert metrics.count("AgentAuditWriteFailed") == 1
    assert len(log_capture.records) == 1
    log_record = log_capture.records[0]
    assert log_record.levelname == "WARNING"
    assert log_record.getMessage() == "agent_audit_write_failed"
    logged = vars(log_record)
    assert logged["correlation_id"] == CORRELATION
    assert logged["outcome"] == "refused"
    assert logged["tool"] == TOOL
    assert logged["error_type"] == "RuntimeError"
    # No internal detail (endpoint/ARN text from the exception) is logged.
    rendered = f"{log_record.getMessage()} {logged}"
    assert "arn:aws" not in rendered
    assert RAISING_ERROR_TEXT not in rendered


def test_audit__record_executed__writes_the_outcome_row(
    metrics: _RecordingMetrics, log_capture: _LogCapture
) -> None:
    sink = _MemorySink()
    record = _executed_record()

    result = record_executed(sink, record, now=NOW, ulid=ULID)

    assert isinstance(result, ExecutedAuditResult)
    assert result.audit_written is True
    assert list(sink.items) == [build_audit_item(record, now=NOW, ulid=ULID)]
    assert metrics.calls == []
    assert log_capture.records == []


def test_audit__record_executed__write_failure_returns_the_result_and_records_it(
    metrics: _RecordingMetrics, log_capture: _LogCapture
) -> None:
    sink = _RaisingSink()
    record = _executed_record()

    result = record_executed(sink, record, now=NOW, ulid=ULID)

    # The side effect already happened: the append failure is logged and
    # counted, and the call still returns its result (it never raises).
    assert isinstance(result, ExecutedAuditResult)
    assert result.audit_written is False
    assert sink.calls == 1

    assert metrics.count("AgentAuditWriteFailed") == 1
    assert len(log_capture.records) == 1
    log_record = log_capture.records[0]
    assert log_record.levelname == "WARNING"
    logged = vars(log_record)
    assert logged["correlation_id"] == CORRELATION
    assert logged["outcome"] == "executed"
    rendered = f"{log_record.getMessage()} {logged}"
    assert "arn:aws" not in rendered
    assert RAISING_ERROR_TEXT not in rendered


# --- AuditWriter (conditional PutItem) ------------------------------------


def test_audit__audit_writer__put_item_is_conditional_and_returns_no_consumed_capacity() -> (
    None
):
    fake_client = _FakeDynamoClient()
    writer = AuditWriter(table_name=TABLE_NAME, client=fake_client)
    item = build_audit_item(_executed_record(), now=NOW, ulid=ULID)

    writer.record(item)

    assert len(fake_client.calls) == 1
    call = fake_client.calls[0]
    expected_typed_item = {
        key: ({"N": str(value)} if isinstance(value, int) else {"S": value})
        for key, value in item.items()
    }
    assert call == {
        "TableName": TABLE_NAME,
        "Item": expected_typed_item,
        "ConditionExpression": (
            "attribute_not_exists(correlationId) AND "
            "attribute_not_exists(recordedAtToolId)"
        ),
        "ReturnConsumedCapacity": "NONE",
    }
    assert call["Item"]["expiresAt"] == {"N": str(EXPIRES_AT)}
    assert call["Item"]["correlationId"] == {"S": CORRELATION}
    assert (
        call["ConditionExpression"]
        == AUDIT_CONDITION_EXPRESSION
        == "attribute_not_exists(correlationId) AND attribute_not_exists(recordedAtToolId)"
    )


def test_audit__audit_writer__table_name_comes_from_environment_or_fixed_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DEFAULT_AUDIT_TABLE_NAME == TABLE_NAME
    fake_client = _FakeDynamoClient()

    assert AuditWriter(client=fake_client).table_name == TABLE_NAME

    monkeypatch.setenv("GALAXY_AUDIT_TABLE_NAME", "galaxy-agent-tool-audit-test")
    assert AuditWriter(client=fake_client).table_name == "galaxy-agent-tool-audit-test"

    monkeypatch.setenv("GALAXY_AUDIT_TABLE_NAME", "   ")
    with pytest.raises(ValueError):
        AuditWriter(client=fake_client)


def test_audit__audit_writer__creates_the_boto3_dynamodb_client_lazily_and_reuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    fake_client = _FakeDynamoClient()

    def fake_client_factory(*args: Any, **kwargs: Any) -> Any:
        created.append((args, kwargs))
        return fake_client

    monkeypatch.setattr(audit.boto3, "client", fake_client_factory)

    writer = AuditWriter()
    assert created == [], "client must be created lazily, not at construction"

    item = build_audit_item(_refusal_record(), now=NOW, ulid=ULID)
    writer.record(item)
    writer.record(item)

    assert len(created) == 1
    assert created[0][0] == ("dynamodb",)
    assert len(fake_client.calls) == 2


def test_audit__audit_writer__moto_put_item_enforces_condition_and_attribute_types() -> (
    None
):
    item = build_audit_item(_refusal_record(), now=NOW, ulid=ULID)
    other_correlation = build_audit_item(
        _refusal_record(correlation_id="corr-2"), now=NOW + 1.0, ulid=ULID
    )

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        client.create_table(
            TableName=TABLE_NAME,
            KeySchema=[
                {"AttributeName": "correlationId", "KeyType": "HASH"},
                {"AttributeName": "recordedAtToolId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "correlationId", "AttributeType": "S"},
                {"AttributeName": "recordedAtToolId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        client.update_time_to_live(
            TableName=TABLE_NAME,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "expiresAt"},
        )
        writer = AuditWriter(table_name=TABLE_NAME, client=client)

        writer.record(item)

        key = {
            "correlationId": {"S": CORRELATION},
            "recordedAtToolId": {"S": EXPECTED_RECORDED_AT_TOOL_ID},
        }
        stored = client.get_item(TableName=TABLE_NAME, Key=key)["Item"]
        assert stored["correlationId"] == {"S": CORRELATION}
        assert stored["recordedAtToolId"] == {"S": EXPECTED_RECORDED_AT_TOOL_ID}
        assert stored["recordedAt"] == {"S": RECORDED_AT}
        assert stored["agent"] == {"S": AGENT}
        assert stored["tool"] == {"S": TOOL}
        assert stored["component"] == {"S": COMPONENT}
        assert stored["actingUser"] == {"S": SUB}
        assert stored["outcome"] == {"S": "refused"}
        assert stored["reason"] == {"S": "confirmation_missing"}
        assert stored["confirmationId"] == {"S": CONFIRMATION_ID}
        assert stored["argsHash"] == {"S": ARGS_HASH}
        assert stored["expiresAt"] == {"N": str(EXPIRES_AT)}

        # Conditional PutItem: the same key cannot be written twice (T-12).
        with pytest.raises(ClientError) as excinfo:
            writer.record(item)
        assert (
            excinfo.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
        )
        # The original row is untouched by the failed duplicate.
        stored_after = client.get_item(TableName=TABLE_NAME, Key=key)["Item"]
        assert stored_after == stored

        # A different correlation id (or a new sort-key ULID) is a new row and
        # never overwrites an existing record.
        writer.record(other_correlation)
        assert "Item" in client.get_item(
            TableName=TABLE_NAME,
            Key={
                "correlationId": {"S": "corr-2"},
                "recordedAtToolId": {"S": other_correlation["recordedAtToolId"]},
            },
        )


# --- Sink seam compatibility ---------------------------------------------


def test_audit__sink_seam__writer_and_in_memory_sink_satisfy_the_seam_protocol() -> (
    None
):
    writer = AuditWriter(client=_FakeDynamoClient())
    sink = _MemorySink()

    assert isinstance(writer, seams.AuditWriter)
    assert isinstance(sink, seams.AuditWriter)

    recorded: list[tuple[str, str, float]] = []
    metrics_recorder = _RecordingMetrics()
    item = build_audit_item(_refusal_record(), now=NOW, ulid=ULID)
    sink.record(item)
    assert list(sink.items) == [item]
    assert recorded == []
    assert metrics_recorder.calls == []


# --- ULID generator -------------------------------------------------------


def test_audit__generate_ulid__is_26_char_crockford_base32_with_timestamp_prefix() -> (
    None
):
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    ulid = generate_ulid(now=NOW)

    assert len(ulid) == 26
    assert all(char in alphabet for char in ulid)

    # The first 10 characters encode the 48-bit millisecond timestamp.
    timestamp_ms = int(NOW * 1000)
    decoded = 0
    for char in ulid[:10]:
        decoded = decoded * 32 + alphabet.index(char)
    assert decoded == timestamp_ms

    assert generate_ulid(now=NOW) != ulid


def test_audit__generate_ulid__rejects_a_timestamp_outside_the_48_bit_range() -> None:
    with pytest.raises(ValueError):
        generate_ulid(now=-1.0)


# --- Static: append-only runtime code ------------------------------------


def test_audit__runtime_modules__have_only_put_item_and_no_read_update_delete_calls() -> (
    None
):
    forbidden = {
        "get_item",
        "query",
        "scan",
        "update_item",
        "delete_item",
        "batch_write_item",
        "batch_get_item",
        "transact_write_items",
        "execute_statement",
    }
    put_item_sources: list[str] = []
    forbidden_hits: list[str] = []

    for path in sorted(RUNTIME_SOURCE_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "put_item":
                    put_item_sources.append(path.name)
                if node.func.attr in forbidden:
                    forbidden_hits.append(f"{path.name}:{node.lineno}:{node.func.attr}")
        assert "identity_audit_entry" not in text, path.name

    assert forbidden_hits == []
    assert put_item_sources == ["audit.py"], put_item_sources


def test_audit__module__imports_no_testing_package() -> None:
    source = RUNTIME_SOURCE_DIR / "audit.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")

    for name in imported:
        assert not name.startswith("galaxy_sample_agent.testing"), name


def _emf_documents(text: str) -> list[dict[str, Any]]:
    """Parse the EMF metric documents from captured stdout."""
    documents: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, dict) and "_aws" in payload:
            documents.append(payload)
    return documents


def test_audit__write_failure_metric_is_emitted_as_emf_and_dimensions_do_not_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    provider = Metrics(namespace="Galaxy", service="sample-agent")
    monkeypatch.setattr(audit, "_metrics", provider)
    sink = _RaisingSink()

    first = record_executed(sink, _executed_record(), now=NOW, ulid=ULID)
    assert first.audit_written is False

    documents = _emf_documents(capsys.readouterr().out)
    assert len(documents) == 1
    document = documents[0]
    metrics_definition = document["_aws"]["CloudWatchMetrics"][0]
    assert metrics_definition["Namespace"] == "Galaxy"
    assert [metric["Name"] for metric in metrics_definition["Metrics"]] == [
        "AgentAuditWriteFailed"
    ]
    assert document["AgentAuditWriteFailed"] == [1.0]
    assert provider.provider.metric_set == {}
    assert provider.provider.dimension_set == {}
    assert provider.provider.dimension_sets == []

    second = record_executed(sink, _executed_record(), now=NOW, ulid=ULID)
    assert second.audit_written is False

    again = _emf_documents(capsys.readouterr().out)
    assert len(again) == 1
    assert again[0]["AgentAuditWriteFailed"] == [1.0]
    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )
