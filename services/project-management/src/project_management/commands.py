"""The async command entry (design › §4, D6 — task 6.1; threat-model R1/R9/R12).

The SQS command queue ``project-management-commands`` (+ DLQ,
``maxReceiveCount`` 5) is consumed by :mod:`project_management.command_consumer`,
which hands each message to this module. The consumer:

1. parses the **closed** Pydantic envelope (:class:`CommandEnvelope` —
   ``command``, ``payload``, ``idempotencyKey``, ``correlationId``,
   ``principal``);
2. **fails closed** (R1): an absent/malformed ``principal``, an unknown
   ``command`` or an invalid envelope is a **permanent reject** (logged +
   acked, never executed);
3. rebuilds the acting context from ``principal`` and runs the **same**
   command handlers the REST router uses — one domain service, one result —
   through the **shared** principal-scoped ``IdempotencyGateway`` on the
   envelope's key (R12: a redelivered or duplicated command returns the
   original result and creates nothing twice);
4. makes the **same Cedar decision the REST path makes on every message**
   (R9 — the handlers authorize internally; there is **no internal-command
   shortcut**).

There is **no response queue**: the result is observable through the
authorized API (the resource), and the consumer logs the structured outcome
(``outcome=processed|duplicate|rejected-permanent|failed-transient``).

**The trust invariant (R1 — stated here and pinned with a test):** the
envelope ``principal`` is an **assertion by a trusted producer**. Producer
write access is restricted in CDK — ``sqs:SendMessage`` on the command queue
and DLQ is granted only to trusted internal principals (task 7.1 queue
policy); no user-facing or cross-service write exists. Given that
restriction the consumer may rebuild the acting context from ``principal``;
without it the assertion would be an impersonation vector. The consumer
never trusts a principal it cannot trace to a trusted producer — and fails
closed on anything malformed.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
)
from aws_lambda_powertools.utilities.idempotency.exceptions import (
    IdempotencyItemNotFoundError,
)
from aws_lambda_powertools.utilities.idempotency.persistence.datarecord import (
    STATUS_CONSTANTS,
)
from galaxy_common import TmfRequest, TmfResponse
from galaxy_common.auth import Caller, use_caller
from galaxy_common.idempotency import (
    GALAXY_IDEMPOTENCY_KEY_FIELD,
    IdempotencyGateway,
    IdempotencySpec,
    build_effective_key,
)
from galaxy_common.observability import new_correlation_id, use_correlation
from galaxy_common.tmf import TmfApiError, TmfErrorKind, TmfResource
from pydantic import ValidationError

from project_management import appointments, reports
from project_management.config import BASE_PATH
from project_management.models import CommandEnvelope

__all__ = [
    "TRUST_INVARIANT",
    "execute_command",
    "parse_envelope",
]

#: The R1 trust invariant (pinned with a test — task 6.1 / 8.2b).
TRUST_INVARIANT = (
    "The envelope 'principal' is an assertion by a trusted producer: "
    "sqs:SendMessage on project-management-commands (+ DLQ) is restricted "
    "to trusted internal principals in CDK (task 7.1 queue policy). The "
    "consumer fails closed on an absent/malformed principal, an unknown "
    "command or an invalid envelope (permanent reject, logged + acked, "
    "never executed), and makes the same Cedar decision the REST path makes "
    "on every message — no internal-command shortcut."
)

#: The command → (idempotency handler name, core handler, REST method) table.
#: The handler names are the **same** as the REST router's ``tmf_handler``
#: names, so a sync and an async submission of the same command share one
#: principal-scoped idempotency record (D6/R12).
_COMMAND_HANDLERS: dict[str, tuple[str, Any, str]] = {
    "createAppointment": (
        "appointment.create",
        appointments.create_appointment,
        "POST",
    ),
    "patchAppointment": (
        "appointment.patch",
        appointments.patch_appointment,
        "PATCH",
    ),
    "generateStatusReport": (
        "statusReport.generate",
        reports.generate_status_report,
        "POST",
    ),
}


def _permanent(message: str) -> TmfApiError:
    """A 400-class permanent rejection (the consumer acks it — retrying
    cannot help)."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def parse_envelope(raw: Any) -> CommandEnvelope:
    """Parse one command envelope (closed model — R1).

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
    the gateway must not persist a failed command's key (ICA-03)."""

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
    gateway uses — D6/R12). Built per invocation (no module-level cache: the
    boto3 client must bind to the current environment) and **unconfigured** —
    :func:`execute_command` aligns it with the gateway's record key before
    the duplicate pre-check."""
    table_name = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    if not table_name:
        raise RuntimeError(
            "IDEMPOTENCY_TABLE_NAME is required for the async command entry; "
            "set it to the DynamoDB idempotency table name"
        )
    return DynamoDBPersistenceLayer(table_name=table_name)


def _gateway_config() -> IdempotencyConfig:
    """The ``IdempotencyConfig`` the delivered ``IdempotencyGateway`` builds
    for its decorated core (kept in step here so the duplicate pre-check
    reads the records the gateway writes)."""
    return IdempotencyConfig(
        event_key_jmespath=GALAXY_IDEMPOTENCY_KEY_FIELD,
        raise_on_no_idempotency_key=True,
        expires_after_seconds=86400,
    )


def _request_for(envelope: CommandEnvelope) -> TmfRequest:
    """The REST-equivalent :class:`TmfRequest` for one envelope — the same
    body the REST operation takes, with the envelope's idempotency key as
    the ``Idempotency-Key`` header.

    ``patchAppointment`` carries the appointment ``id`` in the payload (the
    REST operation takes it from the path); it is UUID-validated **here** —
    a crafted id is a permanent 400, never executed (R6)."""
    command = envelope.command
    if command not in _COMMAND_HANDLERS:
        # Defensive: the closed CommandName literal rejects unknown commands
        # at parse time; this backstop keeps the dispatch total.
        raise _permanent(f"unknown command '{command}'")
    payload = envelope.payload
    if command == "patchAppointment":
        raw_id = payload.get("id")
        if not isinstance(raw_id, str):
            raise _permanent("patchAppointment payload requires an 'id'")
        try:
            uuid.UUID(raw_id)
        except ValueError:
            raise _permanent("patchAppointment 'id' must be a UUID") from None
        body = {key: value for key, value in payload.items() if key != "id"}
        path = f"{BASE_PATH}/appointment/{raw_id}"
    else:
        body = payload
        path = (
            f"{BASE_PATH}/appointment"
            if command == "createAppointment"
            else f"{BASE_PATH}/statusReport"
        )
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
    replayed the original result — nothing created twice, R12). Raises the
    underlying exception for the consumer to classify: a 400/401/403/404/409
    ``TmfApiError`` is **permanent** (acked — including a stale command's
    rejected transition); everything else (DSQL/OCC exhaustion, policy
    service unavailable, S3 failure) is **transient** (redelivery → DLQ
    after 5).

    The acting context is rebuilt from the envelope's ``principal`` (the R1
    trust invariant) and the **same** Cedar decision the REST path makes runs
    inside the shared handler (R9 — no internal-command shortcut)."""
    correlation_id = envelope.correlationId or new_correlation_id()
    principal = envelope.principal
    caller = Caller(
        kind="user",
        subject=principal.sub,
        roles=tuple(principal.roles),
    )
    handler_name, core_fn, _ = _COMMAND_HANDLERS[envelope.command]
    request = _request_for(envelope)
    persistence = _persistence()
    gateway = IdempotencyGateway(
        handler_name,
        IdempotencySpec(required=True),
        _proxy_core(core_fn),
        persistence=persistence,
    )

    with use_correlation(correlation_id), use_caller(caller):
        # Align the persistence layer with the gateway's record key BEFORE
        # the pre-check: Powertools configures the layer with the decorated
        # core's ``module.qualname`` on first use, and the record key is
        # ``{function_name}#{hash(effective_key)}``. Configuring the layer
        # with the same name keeps the pre-check and the gateway on one
        # record (the gateway's later configure is a no-op — identical
        # settings).
        decorated = gateway._ensure_decorated()
        persistence.configure(
            config=_gateway_config(),
            function_name=f"{decorated.__module__}.{decorated.__qualname__}",
        )
        # The duplicate pre-check: a COMPLETE record for this principal-scoped
        # key means the command already ran — return the original result
        # without re-executing (R12). A race is harmless: the gateway still
        # guarantees at-most-once execution.
        effective = build_effective_key(
            handler_name, principal.sub, envelope.idempotencyKey
        )
        stamped = {GALAXY_IDEMPOTENCY_KEY_FIELD: effective}
        try:
            record = persistence.get_record(stamped)
        except IdempotencyItemNotFoundError:
            record = None
        if record is not None and record.status == STATUS_CONSTANTS["COMPLETED"]:
            stored = record.response_json_as_dict()
            if stored is not None:
                return "duplicate", correlation_id
        # The shared handler (the same domain service the router calls) runs
        # the Cedar decision internally and the transaction writes the
        # outbox row; a failed command does not consume its key.
        gateway.execute({}, None, request)
        return "processed", correlation_id
