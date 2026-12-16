"""The SQS event-source entry for the async rule commands (task 6.5 — the
project-management command-consumer pattern verbatim).

The consumer Lambda (``notifications.command_consumer.handler``) reads the
command queue ``notifications-rule-commands`` + DLQ (``maxReceiveCount`` 5)
with ``ReportBatchItemFailures`` (batch size 10 — one bad message must not
redeliver the whole batch).

Per-message behaviour (design › Workflows 3 error classification):

- **invalid envelope** (absent/malformed ``principal``, unknown ``command``,
  malformed body): **permanent reject** — logged + acked, never executed;
- the handler rebuilds the acting context from ``principal`` and runs the
  **same** command handlers the REST router uses through the **shared**
  IdempotencyGateway and makes the **same Cedar decision** (no shortcut);
- **permanent** failures (400/403/404/409-class) ack;
- **transient** failures (DSQL/OCC exhaustion, policy service unavailable)
  raise → redelivery → DLQ after 5.

Every message emits a structured outcome log
(``outcome=processed|duplicate|rejected-permanent|failed-transient`` +
``command``/``correlation_id``/attempt) and a ``RuleCommandsProcessed``
metric. There is **no response queue** — the result is observable through
the authorized API (the rule resource).
"""

from __future__ import annotations

import json
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from notifications import commands, domain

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
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        command: str | None = None
        correlation_id = new_correlation_id()
        outcome = "processed"
        try:
            try:
                body: Any = json.loads(record.get("body", ""))
            except (json.JSONDecodeError, TypeError):
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message="Message body is not valid JSON",
                ) from None
            envelope = commands.parse_envelope(body)
            command = envelope.command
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
                _metrics.add_metric("RuleCommandsProcessed", "Count", 1)
                continue  # ack
            # Transient: report the batch item failure (redelivery → DLQ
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
            _metrics.add_metric("RuleCommandsProcessed", "Count", 1)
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
        _metrics.add_metric("RuleCommandsProcessed", "Count", 1)
    return {"batchItemFailures": failures}
