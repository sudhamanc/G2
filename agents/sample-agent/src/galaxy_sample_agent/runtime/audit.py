"""Append-only tool-call audit writer (design › Audit record schema, › Data model).

The runtime writes one conditional ``PutItem`` per gate decision to the
DynamoDB table ``galaxy-agent-tool-audit`` (PK ``correlationId``, SK
``recordedAtToolId`` = ``<recordedAt>#<tool>#<ulid>``, TTL ``expiresAt`` =
``recordedAt + 90 days``). There is no read, update or delete code in the
package: the table is append-only by IAM (``dynamodb:PutItem`` only).

Failure behaviour (threat-model R-1 / R-2):

- **Refusal:** the write happens before the refusal leaves the gate. If it
  raises, the call stays refused — a write failure never turns a refusal into
  an allow — and the returned :class:`RefusalAuditResult` carries the contained
  ``audit_write_failed`` tool-error category for the model.
- **Executed outcome:** the side effect has already happened; an append failure
  is logged and counted (EMF metric ``AgentAuditWriteFailed``) and the call
  still returns its result.

Audit items never carry a token, credential, raw argument payload or tool
result: only opaque ids, names, the canonical-arguments hash and timestamps.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

import boto3
from aws_lambda_powertools import Logger, Metrics
from boto3.dynamodb.types import TypeSerializer

__all__ = [
    "AUDIT_CONDITION_EXPRESSION",
    "AUDIT_TABLE_NAME_ENV",
    "AUDIT_TTL_SECONDS",
    "AUDIT_WRITE_FAILED",
    "AUDIT_WRITE_FAILED_METRIC",
    "DEFAULT_AUDIT_TABLE_NAME",
    "OUTCOME_EXECUTED",
    "OUTCOME_REFUSED",
    "REFUSAL_REASONS",
    "AuditRecord",
    "AuditSink",
    "AuditWriter",
    "ExecutedAuditResult",
    "RefusalAuditResult",
    "build_audit_item",
    "generate_ulid",
    "record_executed",
    "record_refusal",
]

#: Environment variable naming the audit table (design › Configuration).
AUDIT_TABLE_NAME_ENV: Final = "GALAXY_AUDIT_TABLE_NAME"

#: Fixed table name (ADR-0054 D4).
DEFAULT_AUDIT_TABLE_NAME: Final = "galaxy-agent-tool-audit"

#: Conditional PutItem: a duplicate key can never overwrite a record (T-12).
AUDIT_CONDITION_EXPRESSION: Final = (
    "attribute_not_exists(correlationId) AND attribute_not_exists(recordedAtToolId)"
)

#: TTL offset: 90 days in seconds.
AUDIT_TTL_SECONDS: Final = 7_776_000

OUTCOME_REFUSED: Final = "refused"
OUTCOME_EXECUTED: Final = "executed"

#: The exact refusal-reason vocabulary (design › Error model, audit ``reason``).
REFUSAL_REASONS: frozenset[str] = frozenset(
    {
        "permission_denied",
        "confirmation_missing",
        "permission_unavailable",
        "no_acting_user",
        "component_error",
    }
)

_REASON_NO_ACTING_USER: Final = "no_acting_user"
_REASON_CONFIRMATION_MISSING: Final = "confirmation_missing"

#: Contained tool-error category returned when a refusal audit write fails.
AUDIT_WRITE_FAILED: Final = "audit_write_failed"

#: EMF metric counted when an audit append fails.
AUDIT_WRITE_FAILED_METRIC: Final = "AgentAuditWriteFailed"

#: 26-character Crockford base32 ULID (no I, L, O, U).
_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_CROCKFORD32: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

_logger = Logger()
_metrics = Metrics(namespace="Galaxy", service="sample-agent")
_type_serializer = TypeSerializer()


@dataclass(frozen=True)
class AuditRecord:
    """One gate decision to append to ``galaxy-agent-tool-audit``.

    Presence rules follow the data-model table exactly and are validated by
    :func:`build_audit_item`: ``actingUser`` is absent for ``no_acting_user``;
    ``reason`` only on refusals; ``confirmationId`` on ``executed`` and
    ``confirmation_missing``; ``argsHash`` on every side-effecting record;
    ``confirmedAt`` and ``idempotencyKey`` on ``executed``. Raw arguments and
    tool results are never fields — only their hash.
    """

    correlation_id: str
    agent: str
    tool: str
    component: str
    outcome: str
    acting_user: str | None = None
    reason: str | None = None
    confirmation_id: str | None = None
    args_hash: str | None = None
    confirmed_at: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True)
class RefusalAuditResult:
    """Result of writing the audit row for a refused tool call.

    ``refused`` is always ``True``: a write failure keeps the call refused and
    ``tool_error`` carries the contained ``audit_write_failed`` category
    instead of an allow (threat-model R-1).
    """

    refused: bool
    audit_written: bool
    tool_error: str | None = None


@dataclass(frozen=True)
class ExecutedAuditResult:
    """Result of writing the audit row for an executed tool call."""

    audit_written: bool


@runtime_checkable
class AuditSink(Protocol):
    """Audit writer seam: the production :class:`AuditWriter` or an in-memory sink."""

    def record(self, item: Mapping[str, Any]) -> None: ...


class AuditWriter:
    """Conditional ``PutItem`` writer for ``galaxy-agent-tool-audit``.

    The boto3 ``dynamodb`` client is created lazily on the first write and
    reused for the life of the process (warm runtime container). The table name
    comes from ``GALAXY_AUDIT_TABLE_NAME`` and defaults to the fixed
    ``galaxy-agent-tool-audit``.
    """

    def __init__(
        self, *, table_name: str | None = None, client: Any | None = None
    ) -> None:
        resolved = (
            table_name
            if table_name is not None
            else os.environ.get(AUDIT_TABLE_NAME_ENV)
        )
        if resolved is None:
            resolved = DEFAULT_AUDIT_TABLE_NAME
        if not resolved.strip():
            raise ValueError("audit table name must be a non-empty string")
        self._table_name = resolved
        self._client: Any | None = client
        self._client_lock = threading.Lock()

    @property
    def table_name(self) -> str:
        """The table this writer appends to."""
        return self._table_name

    def _dynamodb(self) -> Any:
        """Return the lazily created boto3 dynamodb client."""
        with self._client_lock:
            if self._client is None:
                self._client = boto3.client("dynamodb")
            return self._client

    def record(self, item: Mapping[str, Any]) -> None:
        """Issue one conditional ``PutItem`` (no consumed-capacity return).

        The logical item (native strings and ints) is marshalled into
        DynamoDB attribute values with boto3's ``TypeSerializer`` — no
        hand-written type encoding.
        """
        serialized = {
            str(key): _type_serializer.serialize(value) for key, value in item.items()
        }
        self._dynamodb().put_item(
            TableName=self._table_name,
            Item=serialized,
            ConditionExpression=AUDIT_CONDITION_EXPRESSION,
            ReturnConsumedCapacity="NONE",
        )


def _require_text(value: str | None, name: str) -> None:
    if value is None or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _validate_record(record: AuditRecord, ulid: str) -> None:
    """Validate the record against the data-model presence rules (fail closed)."""
    _require_text(record.correlation_id, "correlation_id")
    _require_text(record.agent, "agent")
    _require_text(record.tool, "tool")
    _require_text(record.component, "component")
    if not _ULID_RE.fullmatch(ulid):
        raise ValueError("ulid must be a 26-character Crockford base32 value")

    if record.outcome == OUTCOME_REFUSED:
        if record.reason not in REFUSAL_REASONS:
            raise ValueError(f"reason {record.reason!r} is not a refusal reason")
        if record.confirmed_at is not None or record.idempotency_key is not None:
            raise ValueError(
                "a refused record carries no confirmedAt or idempotencyKey"
            )
        if record.reason == _REASON_NO_ACTING_USER:
            if record.acting_user is not None:
                raise ValueError("no_acting_user refusal carries no actingUser")
            if record.confirmation_id is not None:
                raise ValueError(
                    "confirmationId is only carried on executed and "
                    "confirmation_missing"
                )
            # argsHash is optional: a read-tool no_acting_user refusal has none.
            return
        _require_text(record.acting_user, "acting_user")
        _require_text(record.args_hash, "args_hash")
        if record.reason == _REASON_CONFIRMATION_MISSING:
            _require_text(record.confirmation_id, "confirmation_id")
        elif record.confirmation_id is not None:
            raise ValueError(
                "confirmationId is only carried on executed and confirmation_missing"
            )
        return

    if record.outcome == OUTCOME_EXECUTED:
        if record.reason is not None:
            raise ValueError("an executed record carries no reason")
        _require_text(record.acting_user, "acting_user")
        _require_text(record.args_hash, "args_hash")
        _require_text(record.confirmation_id, "confirmation_id")
        _require_text(record.confirmed_at, "confirmed_at")
        _require_text(record.idempotency_key, "idempotency_key")
        return

    raise ValueError(f"outcome {record.outcome!r} is not refused|executed")


def _rfc3339_millis(now: float) -> str:
    """Format an epoch-seconds instant as RFC 3339 UTC with milliseconds."""
    instant = datetime.fromtimestamp(now, tz=UTC)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_audit_item(record: AuditRecord, *, now: float, ulid: str) -> dict[str, Any]:
    """Return the exact DynamoDB item for one audit record.

    ``recordedAtToolId`` is ``<recordedAt>#<tool>#<ulid>`` and ``expiresAt`` is
    ``recordedAt + 7,776,000 s`` (TTL epoch seconds, int). The item holds no
    token, credential, raw argument payload or tool result.
    """
    _validate_record(record, ulid)
    recorded_at = _rfc3339_millis(now)
    expires_at = int(now) + AUDIT_TTL_SECONDS
    item: dict[str, Any] = {
        "correlationId": record.correlation_id,
        "recordedAtToolId": f"{recorded_at}#{record.tool}#{ulid}",
        "recordedAt": recorded_at,
        "agent": record.agent,
        "tool": record.tool,
        "component": record.component,
        "outcome": record.outcome,
        "expiresAt": expires_at,
    }
    if record.acting_user is not None:
        item["actingUser"] = record.acting_user
    if record.reason is not None:
        item["reason"] = record.reason
    if record.confirmation_id is not None:
        item["confirmationId"] = record.confirmation_id
    if record.args_hash is not None:
        item["argsHash"] = record.args_hash
    if record.confirmed_at is not None:
        item["confirmedAt"] = record.confirmed_at
    if record.idempotency_key is not None:
        item["idempotencyKey"] = record.idempotency_key
    return item


def _publish_metrics(*, metrics: Sequence[tuple[str, str, float]]) -> None:
    """Publish one EMF metric set and clear the provider state after it.

    Powertools writes EMF only on a flush; ``flush_metrics`` emits the set and
    clears the provider's state so nothing leaks into the next emission in a
    warm container. Metric emission is best-effort and never fails the audit
    path. The metrics object is a seam: the production Powertools provider
    implements the flush/clear contract, while an injected recording double
    that only records calls is tolerated.
    """
    flush_metrics = getattr(_metrics, "flush_metrics", None)
    clear_metrics = getattr(_metrics, "clear_metrics", None)
    try:
        for metric_name, unit, metric_value in metrics:
            _metrics.add_metric(metric_name, unit, metric_value)
        if callable(flush_metrics):
            flush_metrics()
    except Exception as exc:  # noqa: BLE001 — metrics never fail the audit path
        _logger.warning(
            "metric_emission_failed",
            extra={"metric_namespace": "Galaxy", "error_type": type(exc).__name__},
        )
    finally:
        if callable(clear_metrics):
            clear_metrics()


def _log_write_failure(record: AuditRecord, error: Exception) -> None:
    """Log and count an audit append failure without leaking internal detail."""
    _publish_metrics(metrics=[(AUDIT_WRITE_FAILED_METRIC, "Count", 1)])
    _logger.warning(
        "agent_audit_write_failed",
        extra={
            "correlation_id": record.correlation_id,
            "agent": record.agent,
            "tool": record.tool,
            "component": record.component,
            "outcome": record.outcome,
            "error_type": type(error).__name__,
        },
    )


def record_refusal(
    writer: AuditSink, record: AuditRecord, *, now: float, ulid: str
) -> RefusalAuditResult:
    """Write a refusal audit row before the refusal leaves the gate.

    Write-before-refuse: when the append raises, the call stays refused and
    :class:`RefusalAuditResult` carries the contained ``audit_write_failed``
    tool-error category — never an allow (threat-model R-1). The failure is
    logged (warning, correlation id) and counted (``AgentAuditWriteFailed``).
    """
    item = build_audit_item(record, now=now, ulid=ulid)
    try:
        writer.record(item)
    except Exception as error:  # noqa: BLE001 — failure must never allow the call
        _log_write_failure(record, error)
        return RefusalAuditResult(
            refused=True,
            audit_written=False,
            tool_error=AUDIT_WRITE_FAILED,
        )
    return RefusalAuditResult(refused=True, audit_written=True)


def record_executed(
    writer: AuditSink, record: AuditRecord, *, now: float, ulid: str
) -> ExecutedAuditResult:
    """Write the executed-outcome audit row after the side effect happened.

    An append failure is logged and counted (``AgentAuditWriteFailed``) and the
    tool result is still returned — the result is not withheld because the
    append failed (threat-model R-2).
    """
    item = build_audit_item(record, now=now, ulid=ulid)
    try:
        writer.record(item)
    except Exception as error:  # noqa: BLE001 — never withhold the executed result
        _log_write_failure(record, error)
        return ExecutedAuditResult(audit_written=False)
    return ExecutedAuditResult(audit_written=True)


def generate_ulid(now: float | None = None) -> str:
    """Generate a 26-character Crockford base32 ULID (48-bit ms + 80-bit random).

    ``now`` is epoch seconds; production callers pass the injected clock time,
    tests pass a fixed instant. The 80 random bits come from ``os.urandom``.
    """
    instant = time.time() if now is None else now
    timestamp_ms = int(instant * 1000)
    if not 0 <= timestamp_ms < 1 << 48:
        raise ValueError("timestamp out of ULID range")
    randomness = int.from_bytes(os.urandom(10), "big")
    value = (timestamp_ms << 80) | randomness
    chars = [""] * 26
    for index in range(25, -1, -1):
        chars[index] = _CROCKFORD32[value & 31]
        value >>= 5
    return "".join(chars)
