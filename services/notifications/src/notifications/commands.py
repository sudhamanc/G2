"""The async rule-command entry (task 6.5 — design › Workflows 3; the
project-management command-consumer pattern verbatim).

The SQS command queue ``notifications-rule-commands`` (+ DLQ,
``maxReceiveCount`` 5) is consumed by :mod:`notifications.command_consumer`,
which hands each message to this module. The consumer:

1. parses the **closed** Pydantic envelope (:class:`CommandEnvelope` —
   ``command``, ``payload``, ``idempotencyKey``, ``correlationId``,
   ``principal``);
2. **fails closed**: an absent/malformed ``principal``, an unknown
   ``command`` or an invalid envelope is a **permanent reject** (logged +
   acked, never executed);
3. rebuilds the acting context from ``principal`` (the envelope principal's
   token verified per the pm pattern — the R1 trust invariant:
   ``sqs:SendMessage`` on the queue + DLQ is restricted to trusted internal
   principals in CDK, task 8.1) and runs the **same** command handlers the
   REST router uses — one domain service, one result — through the **shared**
   principal-scoped ``IdempotencyGateway`` on the envelope's key (a
   redelivered or duplicated command returns the original result and creates
   nothing twice — the record key is entry-independent);
4. makes the **same Cedar decision the REST path makes on every message**
   (the handlers authorize internally — there is **no internal-command
   shortcut**).

There is **no response queue**: the result is observable through the
authorized API (the rule resource), and the consumer logs the structured
outcome (``outcome=processed|duplicate|rejected-permanent|failed-transient``).
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from aws_lambda_powertools.utilities.idempotency import DynamoDBPersistenceLayer
from galaxy_common import TmfRequest, TmfResponse
from galaxy_common.auth import Caller, use_caller
from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec
from galaxy_common.observability import resolve_correlation_value, use_correlation
from galaxy_common.tmf import TmfApiError, TmfErrorKind, TmfResource
from pydantic import ValidationError

from notifications import rules
from notifications.config import BASE_PATH
from notifications.models import CommandEnvelope

__all__ = [
    "TRUST_INVARIANT",
    "execute_command",
    "parse_envelope",
]

#: The R1 trust invariant (pinned with a test — task 6.5 / 8.1).
TRUST_INVARIANT = (
    "The envelope 'principal' is an assertion by a trusted producer: "
    "sqs:SendMessage on notifications-rule-commands (+ DLQ) is restricted "
    "to trusted internal principals in CDK (task 8.1 queue policy). The "
    "consumer fails closed on an absent/malformed principal, an unknown "
    "command or an invalid envelope (permanent reject, logged + acked, "
    "never executed), and makes the same Cedar decision the REST path makes "
    "on every message — no internal-command shortcut."
)


def _patch_rule_from_path(request: TmfRequest) -> TmfResponse:
    """The REST-equivalent core for ``updateNotificationRule`` — the rule id
    rides the path (``_request_for`` builds it from the payload's ``id``)."""
    return rules.patch_rule(request, request.path.rsplit("/", 1)[-1])


#: The command → (idempotency handler name, core handler, REST method) table.
#: The handler names are the **same** as the REST router's ``tmf_handler``
#: names, and the gateway's record key carries a fixed ``key_prefix`` (the
#: Lambda function name is out of the key), so a sync and an async
#: submission of the same command share one principal-scoped idempotency
#: record on **every** entry.
_COMMAND_HANDLERS: dict[str, tuple[str, Any, str]] = {
    "createNotificationRule": (
        "notificationRule.create",
        rules.create_rule,
        "POST",
    ),
    "updateNotificationRule": (
        "notificationRule.patch",
        _patch_rule_from_path,
        "PATCH",
    ),
}


def _permanent(message: str) -> TmfApiError:
    """A 400-class permanent rejection (the consumer acks it — retrying
    cannot help)."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def parse_envelope(raw: Any) -> CommandEnvelope:
    """Parse one command envelope (closed model).

    Raises a permanent 400-class :class:`TmfApiError` on an invalid envelope:
    a non-object body, an unknown ``command``, an absent/malformed
    ``principal`` or a missing ``idempotencyKey``. The consumer acks these
    permanently — they are **never executed**."""
    if not isinstance(raw, dict):
        raise _permanent("command envelope must be a JSON object")
    try:
        return CommandEnvelope.model_validate(raw)
    except ValidationError as exc:
        errors = exc.errors()
        first: Any = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        raise _permanent(
            f"invalid command envelope: {location or 'body'}: "
            f"{first.get('msg', 'invalid request')}"
        ) from exc


def _proxy_core(fn: Any) -> Any:
    """The gateway core for one command handler: call the **same** function
    the REST router's ``tmf_handler`` wraps, and serialize the response the
    same way (status + JSON body + headers). Every exception propagates —
    the gateway must not persist a failed command's key."""

    def core(request: TmfRequest) -> dict[str, Any]:
        response: TmfResponse = fn(request)
        body = response.body
        if isinstance(body, TmfResource):
            body = body.to_tmf_dict()
        return {
            "statusCode": response.status,
            "body": json.dumps(body) if body is not None else "",
            "headers": dict(response.headers),
        }

    return core


def _persistence() -> DynamoDBPersistenceLayer:
    """The shared idempotency persistence layer (the same table the REST
    gateway uses)."""
    table_name = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    if not table_name:
        raise RuntimeError(
            "IDEMPOTENCY_TABLE_NAME is required for the async command entry; "
            "set it to the DynamoDB idempotency table name"
        )
    return DynamoDBPersistenceLayer(table_name=table_name)


def _request_for(envelope: CommandEnvelope) -> TmfRequest:
    """The REST-equivalent :class:`TmfRequest` for one envelope — the same
    body the REST operation takes, with the envelope's idempotency key as
    the ``Idempotency-Key`` header.

    ``updateNotificationRule`` carries the rule ``id`` in the payload (the
    REST operation takes it from the path); it is UUID-validated **here** —
    a crafted id is a permanent 400, never executed."""
    command = envelope.command
    if command not in _COMMAND_HANDLERS:
        raise _permanent(f"unknown command '{command}'")
    payload = envelope.payload
    if command == "updateNotificationRule":
        raw_id = payload.get("id")
        if not isinstance(raw_id, str):
            raise _permanent("updateNotificationRule payload requires an 'id'")
        try:
            uuid.UUID(raw_id)
        except ValueError:
            raise _permanent("updateNotificationRule 'id' must be a UUID") from None
        body = {key: value for key, value in payload.items() if key != "id"}
        path = f"{BASE_PATH}/notificationRule/{raw_id}"
    else:
        body = payload
        path = f"{BASE_PATH}/notificationRule"
    _, _, method = _COMMAND_HANDLERS[command]
    return TmfRequest(
        method=method,
        path=path,
        headers={"idempotency-key": envelope.idempotencyKey},
        query={},
        json=body,
        raw_body=None,
    )


def execute_command(envelope: CommandEnvelope) -> tuple[str, str]:
    """Run one parsed envelope; return ``(outcome, correlation_id)``.

    The outcome is ``processed`` or ``duplicate`` (the idempotency gateway
    replayed the original result — nothing created twice). Raises the
    underlying exception for the consumer to classify: a 400/401/403/404/409
    ``TmfApiError`` is **permanent** (acked); everything else (DSQL/OCC
    exhaustion, policy service unavailable) is **transient** (redelivery →
    DLQ after 5).

    The acting context is rebuilt from the envelope's ``principal`` (the R1
    trust invariant) and the **same** Cedar decision the REST path makes runs
    inside the shared handler (no internal-command shortcut)."""
    correlation_id = resolve_correlation_value(envelope.correlationId)
    with use_correlation(correlation_id):
        request = _request_for(envelope)
        handler_name, core_fn, _ = _COMMAND_HANDLERS[envelope.command]
        gateway = IdempotencyGateway(
            handler_name,
            IdempotencySpec(required=True),
            _proxy_core(core_fn),
            persistence=_persistence(),
        )
        principal = envelope.principal
        caller = Caller(
            subject=principal.sub,
            kind="user",
            roles=tuple(principal.roles),
        )
        with use_caller(caller):
            proxy = gateway.execute({"requestContext": {}}, None, request)
        status = int(proxy.get("statusCode", 500))
        if status >= 400:
            # The core returned an error response — surface it as the
            # underlying TmfApiError class for the consumer's classification.
            body = proxy.get("body")
            reason = ""
            try:
                parsed = json.loads(body) if body else {}
                reason = str(parsed.get("reason", ""))
            except (json.JSONDecodeError, TypeError):
                pass
            kind = {
                400: TmfErrorKind.VALIDATION,
                401: TmfErrorKind.AUTHENTICATION,
                403: TmfErrorKind.AUTHORIZATION,
                404: TmfErrorKind.NOT_FOUND,
                409: TmfErrorKind.STATE_CONFLICT,
                503: TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            }.get(status, TmfErrorKind.VALIDATION)
            raise TmfApiError(kind, reason=reason or None, message="command rejected")
        return "processed", correlation_id
