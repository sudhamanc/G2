"""The SQS event-source entry — the async command channel (design › §4, D6 —
task 6.1).

The consumer Lambda (``project_management.command_consumer.handler``) reads
the command queue ``project-management-commands`` + DLQ
(``maxReceiveCount`` 5) with ``ReportBatchItemFailures`` (batch size 10 — one
bad message must not redeliver the whole batch).

**Message contract** (design › §4): ``MessageBody`` = the closed command
envelope (:class:`~project_management.models.CommandEnvelope` — ``command``,
``payload``, ``idempotencyKey``, ``correlationId``, ``principal``). The
envelope's ``principal`` is an **assertion by a trusted producer** (the R1
trust invariant — stated in :mod:`project_management.commands` and pinned
with a test): ``sqs:SendMessage`` on the queue + DLQ is restricted to
trusted internal principals in CDK (task 7.1).

Per-message behaviour (design › §4 error classification, layered):

- **invalid envelope** (absent/malformed ``principal``, unknown ``command``,
  malformed body — R1): **permanent reject** — logged + acked, never
  executed;
- the handler then rebuilds the acting context from ``principal`` and runs
  the **same** command handlers the REST router uses through the **shared**
  principal-scoped ``IdempotencyGateway`` (R12 — a redelivered or duplicated
  command returns the original result and creates nothing twice), making the
  **same Cedar decision the REST path makes on every message** (R9 — no
  internal-command shortcut);
- **permanent** failures (400/403/404/409-class — including a stale
  command's rejected transition) → logged + acked, never retried into a
  double effect;
- **transient** failures (DSQL/OCC exhaustion, policy service unavailable,
  S3 failure) → raised → SQS redelivery → DLQ after 5 attempts.

Every message emits a structured outcome log
(``outcome=processed|duplicate|rejected-permanent|failed-transient`` +
``command``/``correlation_id``/attempt) and a ``CommandOutcomes`` metric.
There is **no response queue** — the result is observable through the
authorized API (the resource).
"""

from __future__ import annotations

import json
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_value,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import commands, domain

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: execute each command; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "async-command")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        command: str | None = None
        correlation_id = new_correlation_id()
        try:
            try:
                body: Any = json.loads(record.get("body", ""))
            except (json.JSONDecodeError, TypeError):
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message="Message body is not valid JSON",
                ) from None
            # R1: fail closed on an invalid envelope — a permanent reject,
            # never executed.
            envelope = commands.parse_envelope(body)
            command = envelope.command
            # TM-02 (RC-2/m-0944): validate the envelope's correlation id
            # before it enters the log context (same substitution the REST
            # path applies to the inbound header).
            correlation_id = resolve_correlation_value(envelope.correlationId)
            with use_correlation(correlation_id):
                outcome, correlation_id = commands.execute_command(envelope)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                # Permanent (invalid envelope, policy deny, unknown id, a
                # stale command's rejected transition): log + ack — retrying
                # cannot help and must never become a double effect.
                _logger.warning(
                    "command message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async-command",
                        "command": command,
                        "correlation_id": correlation_id,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("CommandOutcomes", "Count", 1)
                continue  # ack
            # Transient (DSQL/OCC exhaustion, policy service unavailable,
            # S3 failure): report the batch item failure (redelivery → DLQ
            # after 5).
            _logger.warning(
                "command message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async-command",
                    "command": command,
                    "correlation_id": correlation_id,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_dimension("outcome", "failed-transient")
            _metrics.add_metric("CommandOutcomes", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "command message processed",
            extra={
                "outcome": outcome,
                "entry": "async-command",
                "command": command,
                "correlation_id": correlation_id,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("CommandOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
