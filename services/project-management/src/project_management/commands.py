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
   original result and creates nothing twice — the record key is
   **entry-independent** (fixed ``key_prefix``, RC-1/m-0943), so this
   consumer and the REST router share one record per key);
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

**add-project-hierarchy-model (task 2.5 / TM-02).** The nine new
rolloutGroup/release commands register in the same ``_COMMAND_HANDLERS``
registry with their REST handler names (so a sync and an async submission of
one command share a principal-scoped record, and a key is never shared across
commands). Each envelope ``payload`` is validated by the **same** closed REST
body model the router uses; a path-addressed command carries the resource
``id`` alongside the body (the REST operation takes the id from the path, the
``patchAppointment`` convention). ``releaseRelease`` takes no body — only
``id``.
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
from pydantic import BaseModel, ValidationError

from project_management import appointments, hierarchy, reports
from project_management.config import BASE_PATH
from project_management.hierarchy import ReleaseCreate, ReleaseSiteCommand
from project_management.models import (
    CommandEnvelope,
    RolloutGroupCreate,
    RolloutGroupManagerCommand,
    RolloutGroupPatch,
    RolloutGroupSiteCommand,
)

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
#: names, and the gateway's record key carries a fixed ``key_prefix`` (the
#: Lambda function name is out of the key — RC-1/m-0943), so a sync and an
#: async submission of the same command share one principal-scoped
#: idempotency record on **every** entry (D6/R12).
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
    # add-project-hierarchy-model (task 2.5) — rolloutGroup commands.
    "createRolloutGroup": (
        "rolloutGroup.create",
        hierarchy.create_rollout_group,
        "POST",
    ),
    "updateRolloutGroup": (
        "rolloutGroup.update",
        hierarchy.update_rollout_group,
        "PATCH",
    ),
    "assignRolloutGroupManager": (
        "rolloutGroup.assignManager",
        hierarchy.assign_rollout_group_manager,
        "POST",
    ),
    "assignRolloutGroupSite": (
        "rolloutGroup.assignSite",
        hierarchy.assign_rollout_group_site,
        "POST",
    ),
    "removeRolloutGroupSite": (
        "rolloutGroup.removeSite",
        hierarchy.remove_rollout_group_site,
        "POST",
    ),
    # add-project-hierarchy-model (task 2.5) — release commands.
    "createRelease": (
        "release.create",
        hierarchy.create_release,
        "POST",
    ),
    "addReleaseSite": (
        "release.addSite",
        hierarchy.add_release_site,
        "POST",
    ),
    "removeReleaseSite": (
        "release.removeSite",
        hierarchy.remove_release_site,
        "POST",
    ),
    "releaseRelease": (
        "release.release",
        hierarchy.release_release,
        "POST",
    ),
}

#: The REST path template for each new hierarchy command (task 2.5). The
#: ``{id}`` placeholder is filled from the envelope payload's ``id`` field
#: (the REST operations address the resource by path id, like
#: ``patchAppointment``).
_HIERARCHY_PATHS: dict[str, str] = {
    "createRolloutGroup": f"{BASE_PATH}/rolloutGroup",
    "updateRolloutGroup": f"{BASE_PATH}/rolloutGroup/{{id}}",
    "assignRolloutGroupManager": f"{BASE_PATH}/rolloutGroup/{{id}}/assignManager",
    "assignRolloutGroupSite": f"{BASE_PATH}/rolloutGroup/{{id}}/assignSite",
    "removeRolloutGroupSite": f"{BASE_PATH}/rolloutGroup/{{id}}/removeSite",
    "createRelease": f"{BASE_PATH}/release",
    "addReleaseSite": f"{BASE_PATH}/release/{{id}}/addSite",
    "removeReleaseSite": f"{BASE_PATH}/release/{{id}}/removeSite",
    "releaseRelease": f"{BASE_PATH}/release/{{id}}/release",
}

#: The closed REST body model that validates each new hierarchy command's
#: envelope payload (the **same** model the router uses — one domain service,
#: one result). ``releaseRelease`` takes no body.
_HIERARCHY_BODY_MODELS: dict[str, type[BaseModel]] = {
    "createRolloutGroup": RolloutGroupCreate,
    "updateRolloutGroup": RolloutGroupPatch,
    "assignRolloutGroupManager": RolloutGroupManagerCommand,
    "assignRolloutGroupSite": RolloutGroupSiteCommand,
    "removeRolloutGroupSite": RolloutGroupSiteCommand,
    "createRelease": ReleaseCreate,
    "addReleaseSite": ReleaseSiteCommand,
    "removeReleaseSite": ReleaseSiteCommand,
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


def _payload_id(command: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extract and UUID-validate the resource ``id`` from a path-addressed
    command's envelope payload (the REST operation takes it from the path),
    returning ``(id, body)`` with ``id`` stripped from the body."""
    raw_id = payload.get("id")
    if not isinstance(raw_id, str):
        raise _permanent(f"{command} payload requires an 'id'")
    try:
        uuid.UUID(raw_id)
    except ValueError:
        raise _permanent(f"{command} 'id' must be a UUID") from None
    body = {key: value for key, value in payload.items() if key != "id"}
    return raw_id, body


def _validated_body(command: str, body: dict[str, Any]) -> dict[str, Any]:
    """Validate an envelope payload body through the **same** closed REST body
    model the router uses (add-project-hierarchy-model, task 2.5 / TM-02) — a
    violation is a permanent 400 rejected before any handler runs."""
    model = _HIERARCHY_BODY_MODELS.get(command)
    if model is None:
        # ``releaseRelease`` takes no REST body: only the path ``id`` is allowed.
        if body:
            raise _permanent(f"{command} payload takes no fields other than 'id'")
        return {}
    try:
        model.model_validate(body)
    except ValidationError as exc:
        errors = exc.errors()
        first: Any = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        raise _permanent(
            f"invalid {command} payload: {location or 'body'}: "
            f"{first.get('msg', 'invalid request')}"
        ) from exc
    return body


def _request_for(envelope: CommandEnvelope) -> TmfRequest:
    """The REST-equivalent :class:`TmfRequest` for one envelope — the same
    body the REST operation takes, with the envelope's idempotency key as
    the ``Idempotency-Key`` header.

    ``patchAppointment`` and the path-addressed rolloutGroup/release commands
    carry the resource ``id`` in the payload (the REST operation takes it from
    the path); it is UUID-validated **here** — a crafted id is a permanent 400,
    never executed (R6). The hierarchy payload body is validated by the **same**
    closed REST body models the router uses (task 2.5 / TM-02)."""
    command = envelope.command
    if command not in _COMMAND_HANDLERS:
        # Defensive: the closed CommandName literal rejects unknown commands
        # at parse time; this backstop keeps the dispatch total.
        raise _permanent(f"unknown command '{command}'")
    payload = envelope.payload
    if command == "patchAppointment":
        raw_id, body = _payload_id("patchAppointment", payload)
        path = f"{BASE_PATH}/appointment/{raw_id}"
    elif command in _HIERARCHY_PATHS:
        template = _HIERARCHY_PATHS[command]
        if "{id}" in template:
            raw_id, raw_body = _payload_id(command, payload)
            body = _validated_body(command, raw_body)
            path = template.format(id=raw_id)
        else:
            body = _validated_body(command, payload)
            path = template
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
    # TM-02 (RC-2/m-0944): the envelope's correlationId is a pass-through of
    # the end caller's header — the producer trust boundary does not extend
    # to its content. Validate + substitute exactly like the REST path's
    # inbound header; a malformed id never rides into logs or the outbox.
    correlation_id = resolve_correlation_value(envelope.correlationId)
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
        # The duplicate pre-check through the gateway's public seam (RC-4 /
        # m-0946): a COMPLETE record for this principal-scoped key means the
        # command already ran — return the original result without
        # re-executing (R12). The gateway aligns its own persistence layer
        # (fixed key_prefix — the record key is entry-independent, RC-1), so
        # the pre-check reads the same record the gateway writes, including
        # records the REST router's entry wrote. A race is harmless: the
        # gateway still guarantees at-most-once execution.
        if gateway.peek_duplicate(principal.sub, envelope.idempotencyKey) is not None:
            return "duplicate", correlation_id
        # The shared handler (the same domain service the router calls) runs
        # the Cedar decision internally and the transaction writes the
        # outbox row; a failed command does not consume its key.
        gateway.execute({}, None, request)
        return "processed", correlation_id
