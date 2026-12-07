"""The SQS event-source entry — the async command channel (design §5 — task
6.1).

The consumer Lambda (``party_account.consumer.handler``) reads the commands
queue + DLQ (``maxReceiveCount`` 5) with ``ReportBatchItemFailures`` (batch
size 10 — one bad message must not redeliver the whole batch).

**Message contract** (design §5): ``MessageBody`` = the command's JSON (the
same schema as the sync REST request body: ``PartyContextResolutionRequest``,
``PartyInteractionCreate`` or ``SyncRunTrigger``). ``MessageAttributes`` =
``command`` (**required** — the discriminator: ``resolvePartyContext`` |
``recordInteraction`` | ``triggerSync``), ``Idempotency-Key`` (**required**),
``X-Correlation-Id`` (optional; seeds the request correlation id via
``resolve_correlation_id``). A message missing the ``command`` attribute or
the ``Idempotency-Key``, or with a malformed body, is a **permanent** 400-class
rejection (logged + acked — retrying cannot help).

It runs the **same idempotent handlers** as the sync REST entries: each
command's business function is wrapped in an :class:`IdempotencyGateway` with
the **same handler name** as its REST entry, so the consumer **retains
``IDEMPOTENCY_TABLE_NAME``** and the gateway (TM-PA-03 — a replayed/DLQ-
redriven message cannot duplicate a side effect). On the queue path there is
no verified caller, so the delivered ``resolve_principal`` falls back to
``"anonymous"``: queue-path records are scoped to the queue's single IAM trust
domain. There is **no JWT/Cedar step** — the queue is the authorization
boundary (``SendMessage`` grants scoped, never wildcarded, T-12).

Per-message classification (design §5): **permanent** (400/401/403/404/409-
class ``TmfApiError``) → log + ack (not a batch failure); **transient** (503
source/policy/OCC, unexpected 500) → reported as a batch item failure → SQS
redelivery → DLQ after 5 attempts. Every message emits a structured outcome
log and an ``CommandOutcomes`` metric.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.handler import TmfRequest, TmfResponse
from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from party_account import interactions, resolution, sync_runs

__all__ = ["handler", "is_permanent"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The command discriminator values (contract: the ``command`` attribute).
_COMMANDS = frozenset({"resolvePartyContext", "recordInteraction", "triggerSync"})

#: The handler names the REST entries use (the queue path shares them, so the
#: idempotency records are keyed identically — TM-PA-03).
_HANDLER_NAMES = {
    "resolvePartyContext": "partyContext.resolve",
    "recordInteraction": "partyInteraction.create",
    "triggerSync": "syncRun.trigger",
}

#: The status classes that are **permanent** (retrying cannot help): the
#: delivered ``is_permanent``-style check on the TMF error's status.
_PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 409})


def is_permanent(exc: BaseException) -> bool:
    """True when the exception is a permanent (400-class) rejection.

    A ``TmfApiError`` whose status is 400/401/403/404/409 is permanent (log +
    ack); everything else — 503 source/policy/OCC, an unexpected 500, a
    connection error — is transient (batch item failure → redelivery → DLQ
    after 5).
    """
    if isinstance(exc, TmfApiError):
        return exc.kind.value in _PERMANENT_STATUSES
    return False


def _flatten_attributes(message: dict[str, Any]) -> dict[str, str]:
    """Flatten SQS ``messageAttributes`` to {name: string value}."""
    raw = message.get("messageAttributes") or {}
    flattened: dict[str, str] = {}
    for name, attr in raw.items():
        if not isinstance(attr, dict):
            continue
        value = attr.get("stringValue", attr.get("StringValue"))
        if value is not None:
            flattened[str(name)] = str(value)
    return flattened


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def _build_request(record: dict[str, Any], attributes: dict[str, str]) -> TmfRequest:
    """Build the :class:`TmfRequest` the shared business function receives.

    The message body becomes the request's JSON; the ``Idempotency-Key`` and
    ``X-Correlation-Id`` attributes become headers (the gateway and the
    correlation resolver read them exactly as they read the REST headers).
    """
    try:
        body: Any = json.loads(record.get("body", ""))
    except (json.JSONDecodeError, TypeError) as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body is not valid JSON",
        ) from exc
    if not isinstance(body, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body must be a JSON object",
        )
    headers = {
        "idempotency-key": attributes.get("Idempotency-Key", ""),
        "x-correlation-id": attributes.get("X-Correlation-Id", ""),
    }
    return TmfRequest(
        method="POST",
        path="/async",
        headers=headers,
        query={},
        json=body,
        raw_body=record.get("body"),
    )


#: The shared command handlers: command → (business core, handler name).
#: The cores carry **no Cedar gate** — the queue is the authorization boundary
#: (design §5, TM-PA-02: the async entries bypass ``recordPartyInteraction``
#: and ``triggerReferenceSync``). The handler names match the REST entries, so
#: the idempotency records are keyed identically (TM-PA-03).
_COMMAND_HANDLERS: dict[str, tuple[Callable[[TmfRequest], TmfResponse], str]] = {
    "resolvePartyContext": (resolution.resolve_party_context, "partyContext.resolve"),
    "recordInteraction": (interactions.record_interaction, "partyInteraction.create"),
    "triggerSync": (sync_runs.trigger_reference_sync, "syncRun.trigger"),
}

#: The gateways (one per command, lazily built; the same handler name as the
#: REST entry so the idempotency records are keyed identically — TM-PA-03).
_gateways: dict[str, IdempotencyGateway] = {}


def _gateway(command: str) -> IdempotencyGateway:
    cached = _gateways.get(command)
    if cached is not None:
        return cached
    business, handler_name = _COMMAND_HANDLERS[command]

    def core(request: TmfRequest) -> dict[str, Any]:
        response = business(request)
        body = response.body
        body_str = json.dumps(body) if body is not None else ""
        return {
            "statusCode": response.status,
            "body": body_str,
            "headers": dict(response.headers),
        }

    gateway = IdempotencyGateway(handler_name, IdempotencySpec(required=True), core)
    _gateways[command] = gateway
    return gateway


def _process(record: dict[str, Any]) -> tuple[str, str]:
    """Run one message through the shared command handler; return
    ``(command, correlation_id)``.

    Raises the underlying exception for the caller to classify (permanent →
    ack, transient → batch item failure).
    """
    attributes = _flatten_attributes(record)
    command = attributes.get("command", "")
    if command not in _COMMANDS:
        # Missing/unknown ``command`` attribute: permanent 400-class.
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message is missing the required 'command' attribute",
        )
    if not attributes.get("Idempotency-Key"):
        # Missing ``Idempotency-Key``: permanent 400-class.
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="MissingIdempotencyKey",
            message="Message is missing the required 'Idempotency-Key' attribute",
        )

    correlation_id = (
        resolve_correlation_id(
            {"x-correlation-id": attributes.get("X-Correlation-Id") or ""}
        )
        or new_correlation_id()
    )
    with use_correlation(correlation_id):
        request = _build_request(record, attributes)
        # The queue path has no verified caller: resolve_principal falls back
        # to "anonymous" (the queue's IAM trust domain — TM-PA-03). The
        # gateway runs the SAME idempotent handler as the sync REST entry.
        proxy = _gateway(command).execute(_synthetic_event(attributes), None, request)
    status = int(proxy.get("statusCode", 500))
    if status >= 400:
        # The handler returned an error status (the gateway stored it); raise
        # so the classification below treats it as permanent/transient.
        raise TmfApiError(
            TmfErrorKind.VALIDATION
            if status < 500
            else TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            code=str(status),
            reason="CommandFailed",
            message=f"command failed with status {status}",
        )
    return command, correlation_id


def _synthetic_event(attributes: dict[str, str]) -> dict[str, Any]:
    """A minimal API Gateway v2 event for the gateway's principal resolution.

    No ``requestContext.authorizer.jwt.claims`` — so ``resolve_principal``
    falls back to ``"anonymous"`` (the queue path has no verified caller).
    """
    return {"version": "2.0", "headers": {}, "requestContext": {}}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: run each record's command; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "async")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        command: str | None = None
        message_correlation = new_correlation_id()
        try:
            attributes = _flatten_attributes(record)
            command = attributes.get("command")
            message_correlation = (
                resolve_correlation_id(
                    {"x-correlation-id": attributes.get("X-Correlation-Id") or ""}
                )
                or new_correlation_id()
            )
            command, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if is_permanent(exc):
                _logger.warning(
                    "command message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "command": command,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("CommandOutcomes", "Count", 1)
                continue  # ack — retrying cannot help
            _logger.warning(
                "command message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async",
                    "command": command,
                    "correlation_id": message_correlation,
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
                "outcome": "processed",
                "entry": "async",
                "command": command,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", "processed")
        _metrics.add_metric("CommandOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
