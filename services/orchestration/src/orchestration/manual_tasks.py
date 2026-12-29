"""Manual-task resource reads and the completion command (task 3.7).

``GET /manualTask`` (filterable by ``state`` / ``orderId`` / ``capability``,
TMF630 paging, ``fields=`` allow-list, order ``created_at DESC, id DESC``),
``GET /manualTask/{id}`` and ``POST /manualTask/{id}/completion`` under the
existing ``/tmf-api/processFlowManagement/v4`` base (add-capability-registry,
design §6/§8; contract orchestration.yaml 1.2.0).

The reads are ``tmf_handler`` reads gated by ``viewOrchestrationData`` against
the ``ManualTask`` resource type (fail closed — ``customerProjectManager`` is
denied); the completion command is gated by ``orchestrationCommand`` against
``ManualTask`` with ``resource_id = task_id`` (order operations; fail closed).

**Validation order (design §8.1):** authentication (401) → authorization
(403/503) → idempotency key (400 ``MissingIdempotencyKey``) → raw-body /
``Content-Length`` size pre-check (**F-4**, 400, before JSON parse) → JSON
parse → ``completionData`` validation (non-empty object, ≤ 100 keys, ≤ 64 KiB,
``extra="forbid"``, 400) → task id parse / load (404) → open-state check (409)
→ one OCC-guarded DSQL transaction.

The completion route is a thin Lambda handler built from the same library
primitives as :func:`galaxy_common.handler.tmf_handler` — Cognito JWT
``authenticate``, the principal-scoped ``IdempotencyGateway`` (replay returns
the original 200 without a second completion or event; the fail-closed secret
guard runs on the stored response body), correlation, the TMF error mapping
and response shaping — because the F-4 pre-check and the validation order
above require the raw body to be measured **before** it is JSON-parsed (the
stock ``tmf_handler`` parses the body before the core runs). Nothing else is
re-implemented.

The command owns the atomic transition: one OCC-guarded transaction completes
the task (``WHERE state='open'``) and the waiting item (``WHERE
state='waiting'``, writing ``completion_data`` on the item only), writes
state-only audit entries (``manualTask`` + ``planItem``; never the completion
data value), and writes exactly one ``PlanItemStateChangeEvent(completed)``
plus the delivered milestone and jeopardy-clear side effects. Post-commit:
publish (absorbed) then the data-free durable callback
``{"kind": "result", "source": "manualTask", "manualTaskId": ...}`` on the
``callback_id`` read from the item row (send failure absorbed). Rejections
write no outbox row, publish nothing and send no callback. ``completionData``
is confined to ``orchestration_plan_item.completion_data`` — it never appears
in logs, events, audit values, callback payloads or the ``ManualTask``
resource.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from galaxy_common import (
    IdempotencyGateway,
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    authorize,
    db,
    tmf_error_response,
    tmf_handler,
    use_caller,
    use_correlation,
)
from galaxy_common import handler as galaxy_handler
from galaxy_common.audit import ActorType
from galaxy_common.auth import Caller, current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.invocation import use_lambda_context
from galaxy_common.observability import (
    get_correlation,
    new_correlation_id,
    resolve_correlation_id,
    setup_observability,
)
from galaxy_common.tmf import map_exception
from orchestration import audit, config, deps, events, reads, repository
from orchestration.item_completion import record_completion

__all__ = [
    "ManualTaskCompletionPayload",
    "complete_manual_task_handler",
    "completion_request",
    "list_manual_task_handler",
    "list_manual_tasks",
    "manual_task_to_resource",
    "retrieve_manual_task",
    "retrieve_manual_task_handler",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The Cedar command action gating the completion command.
_COMMAND_ACTION = "orchestrationCommand"

#: The 64 KiB completion-body bound (contract › ManualTaskCompletion; design
#: §8.1) — applied early on the raw body / ``Content-Length`` before JSON
#: parsing (F-4) and to the serialized ``completionData`` value.
_MAX_COMPLETION_BYTES = 65536

#: Contract ``maxProperties`` on ``completionData`` (design §8.1).
_MAX_COMPLETION_KEYS = 100

#: The manual-task state enum (contract › listManualTask).
_MANUAL_TASK_STATES = frozenset({"open", "completed", "cancelled"})

#: The capability-name pattern (contract › ManualTask.capability).
_CAPABILITY_NAME_RE = re.compile(r"^[a-z][A-Za-z0-9]{0,63}$")

#: The data-free completion callback payload shape (design §8.3).
_RESULT_PAYLOAD_KIND = "result"
_RESULT_PAYLOAD_SOURCE = "manualTask"

#: The contract's ``fields=`` allow-list — every attribute of the
#: ``ManualTask`` schema. An unknown attribute is a TMF 400; the selection is
#: a post-query projection and never reaches the SQL text.
_MANUAL_TASK_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "state",
        "planItemId",
        "planId",
        "productOrderId",
        "serviceOrderId",
        "serviceOrderItemId",
        "siteId",
        "capability",
        "characteristics",
        "createdAt",
        "updatedAt",
        "completedAt",
        "completedBy",
    }
)

#: TMF630 identity fields + the schema's ``required`` attributes always
#: present under ``fields=`` selection (the projection can never produce a
#: schema-violating body — the m-0900 lesson).
_MANUAL_TASK_IDENTITY_FIELDS = (
    "id",
    "href",
    "@type",
    "state",
    "planItemId",
    "planId",
    "productOrderId",
    "serviceOrderId",
    "serviceOrderItemId",
    "capability",
    "characteristics",
    "createdAt",
    "updatedAt",
)


# --------------------------------------------------------------------------
# Closed completion payload (contract › ManualTaskCompletion)
# --------------------------------------------------------------------------


class ManualTaskCompletionPayload(BaseModel):
    """The closed ``POST /manualTask/{id}/completion`` body (``extra="forbid"``,
    ``completionData`` an object — the tight bounds are validated in
    :func:`_validate_completion_request`)."""

    model_config = ConfigDict(extra="forbid")

    completionData: dict[str, Any]


# --------------------------------------------------------------------------
# Resource mapping
# --------------------------------------------------------------------------


def manual_task_to_resource(task: dict[str, Any]) -> dict[str, Any]:
    """Map an ``orchestration_manual_task`` row to the contract's
    ``ManualTask`` shape. Completion data is deliberately absent — it lives
    only on ``orchestration_plan_item.completion_data`` and is returned only
    by authorized job reads (threat-model I-3/V-8)."""
    task_id = str(task["id"])
    body: dict[str, Any] = {
        "id": task_id,
        "href": f"{config.API_BASE_PATH}/manualTask/{task_id}",
        "@type": "ManualTask",
        "state": task["state"],
        "planItemId": task["plan_item_id"],
        "planId": task["plan_id"],
        "productOrderId": task["product_order_id"],
        "serviceOrderId": task["service_order_id"],
        "serviceOrderItemId": task["service_order_item_id"],
        "capability": task["capability"],
        "characteristics": list(task.get("characteristics") or []),
        "createdAt": task["created_at"],
        "updatedAt": task["updated_at"],
    }
    if task.get("site_id") is not None:
        body["siteId"] = task["site_id"]
    if task.get("completed_at") is not None:
        body["completedAt"] = task["completed_at"]
    if task.get("completed_by") is not None:
        body["completedBy"] = task["completed_by"]
    return body


# --------------------------------------------------------------------------
# Read handlers (gated by viewOrchestrationData on ManualTask)
# --------------------------------------------------------------------------


def _capability_filter(request: TmfRequest) -> str | None:
    """The ``capability`` query filter, validated against the capability-name
    pattern (an invalid or empty value is a schema violation → 400 naming the
    filter; the raw value is not echoed)."""
    if "capability" not in request.query:
        return None
    value = request.query["capability"]
    if _CAPABILITY_NAME_RE.fullmatch(value) is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="The capability filter must be a valid capability name",
        )
    return value


def list_manual_tasks(request: TmfRequest) -> TmfResponse:
    """``GET /manualTask`` — paginated, filterable collection
    (``state`` / ``orderId`` / ``capability``), newest first with ``id`` as
    the tie-breaker (``ORDER BY created_at DESC, id DESC``)."""
    reads._authorize_view("ManualTask")
    offset, limit = reads.parse_paging(request)
    state = reads._enum_filter(request, "state", _MANUAL_TASK_STATES)
    product_order_id = reads._text_filter(request, "orderId")
    capability = _capability_filter(request)
    fields = reads.parse_fields(request, _MANUAL_TASK_FIELDS)
    total, tasks = db.transaction(
        lambda conn: repository.list_manual_tasks(
            conn,
            state=state,
            product_order_id=product_order_id,
            capability=capability,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = reads.apply_fields(
        [manual_task_to_resource(task) for task in tasks],
        fields,
        _MANUAL_TASK_IDENTITY_FIELDS,
    )
    return TmfResponse(200, bodies, headers=reads.page_headers(total, len(bodies)))


def retrieve_manual_task(request: TmfRequest) -> TmfResponse:
    """``GET /manualTask/{id}`` — one manual task; unknown/malformed id →
    TMF-shaped 404."""
    raw_task_id = reads.path_id(request, "manualTask")
    reads._authorize_view("ManualTask", raw_task_id)
    task_id = reads.uuid_or_404(raw_task_id)
    fields = reads.parse_fields(request, _MANUAL_TASK_FIELDS)
    task = db.transaction(
        lambda conn: repository.load_manual_task(conn, task_id),
        provider=deps.get_provider(),
    )
    if task is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No manual task with id {task_id}."
        )
    return TmfResponse(
        200,
        reads.apply_fields_one(
            manual_task_to_resource(task), fields, _MANUAL_TASK_IDENTITY_FIELDS
        ),
    )


# --------------------------------------------------------------------------
# Completion command — authorization, validation, transaction, post-commit
# --------------------------------------------------------------------------


def _authorize_command(resource: str, resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision for the completion command:
    ``orchestrationCommand`` on ``ManualTask`` (VP unavailable → 503)."""
    authorize(
        action=_COMMAND_ACTION,
        resource=resource,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else new_correlation_id()


def _check_completion_body_size(request: TmfRequest) -> None:
    """F-4: the early raw-body / ``Content-Length`` size bound, run **before**
    the body is JSON-parsed or modelled. An oversized body is a 400 naming
    ``completionData`` (the whole request carries only that object)."""
    message = (
        f"completionData request body exceeds the {_MAX_COMPLETION_BYTES} "
        "byte size limit"
    )
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared.strip())
        except ValueError:
            length = None
        if length is not None and length > _MAX_COMPLETION_BYTES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION, reason="InvalidInput", message=message
            )
    raw = request.raw_body
    if raw is not None and len(raw.encode("utf-8")) > _MAX_COMPLETION_BYTES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidInput", message=message
        )


def _validate_completion_request(request: TmfRequest) -> dict[str, Any]:
    """The body validation leg (400): F-4 size pre-check → JSON parse →
    closed Pydantic model → non-empty object, ≤ 100 keys, ≤ 64 KiB serialized.
    Never logs or echoes the completion-data value."""
    _check_completion_body_size(request)
    raw = request.raw_body
    if raw is None or not raw.strip():
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body carrying completionData is required",
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="The request body carrying completionData must be valid JSON",
        ) from exc
    if not isinstance(parsed, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="completionData must be carried in a JSON object body",
        )
    completion_data = parsed.get("completionData")
    if not isinstance(completion_data, dict) or not completion_data:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="completionData must be a non-empty JSON object",
        )
    try:
        payload = ManualTaskCompletionPayload.model_validate(parsed)
    except ValidationError as exc:
        errors = exc.errors()
        first: dict[str, Any] = dict(errors[0]) if errors else {}
        loc = ".".join(str(part) for part in first.get("loc", ())) or "body"
        if first.get("type") == "extra_forbidden":
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{loc}' is not allowed",
            ) from exc
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid completionData: {first.get('msg', 'invalid value')}",
        ) from exc
    data = payload.completionData
    if len(data) > _MAX_COMPLETION_KEYS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"completionData must have at most {_MAX_COMPLETION_KEYS} properties"
            ),
        )
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(serialized) > _MAX_COMPLETION_BYTES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"completionData exceeds the {_MAX_COMPLETION_BYTES} byte size limit",
        )
    return data


def _completion_task_id(request: TmfRequest) -> str:
    """The ``{id}`` path segment after body validation; malformed/absent →
    TMF-shaped 404 (no data disclosed)."""
    raw = reads.path_id(request, "manualTask")
    if raw is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        uuid.UUID(raw)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc
    return raw


def _load_task_for_completion(task_id: str) -> dict[str, Any]:
    """The pre-transaction load (404 unknown) and open-state pre-check (409)."""
    task = db.transaction(
        lambda conn: repository.load_manual_task(conn, task_id),
        provider=deps.get_provider(),
    )
    if task is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No manual task with id {task_id}."
        )
    if task["state"] != "open":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"manual task is already {task['state']}",
        )
    return task


def _complete_manual_task_in_transaction(
    *,
    task_id: str,
    completion_data: dict[str, Any],
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> tuple[dict[str, Any], dict[str, Any], list[OutboxRow]]:
    """The one OCC-guarded transaction (design §8.2): guarded task and item
    updates, the four-date completion facts, state-only audits, exactly one
    completed event plus the date-change, milestone and at-risk/jeopardy-clear
    side effects. A rowcount-0 guard raises 409 and
    rolls the whole transaction back (nothing changed, nothing published)."""

    def work(conn: Any) -> tuple[dict[str, Any], dict[str, Any], list[OutboxRow]]:
        task = repository.load_manual_task(conn, task_id)
        if task is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND, message=f"No manual task with id {task_id}."
            )
        if not repository.complete_manual_task_row(
            conn, task_id, completed_by=actor[0]
        ):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=f"manual task is already {task['state']}",
            )
        item_id = str(task["plan_item_id"])
        before = repository.load_item(conn, item_id)
        if before is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if not repository.complete_item_from_manual(
            conn, item_id, completion_data=completion_data
        ):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"plan item {item_id} is not waiting; the completion does not apply"
                ),
            )
        # The same four-date facts as an automated completion: downstream
        # forecasts and the customer project read the recorded actual date.
        facts = record_completion(conn, before, now=datetime.now(UTC))
        updated_task = repository.load_manual_task(conn, task_id)
        updated_item = repository.load_item(conn, item_id)
        if updated_task is None or updated_item is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        order_id = str(task["product_order_id"])
        capability = str(task["capability"])

        # State-change audits only — no completion-data value anywhere.
        audit.write(
            conn,
            entity_type="manualTask",
            entity_id=task_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values={"state": "open"},
            new_values={"state": "completed"},
            context={
                "planItemId": item_id,
                "planId": str(task["plan_id"]),
                "capability": capability,
            },
        )
        audit.write(
            conn,
            entity_type="planItem",
            entity_id=item_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values={"state": "waiting"},
            new_values={"state": "completed"},
            context={"manualTaskId": task_id, "capability": capability},
        )

        outbox_rows: list[OutboxRow] = [
            events.write_outbox(
                conn,
                events.item_state_change_spec(
                    updated_item,
                    previous_state="waiting",
                    past_ponr=bool(updated_item.get("ponr")),
                ),
                correlation_id=correlation_id,
            )
        ]
        # D13/m-1104 milestone rule: a named step publishes one milestone event.
        for spec in events.milestone_specs_for_completion(updated_item):
            outbox_rows.append(
                events.write_outbox(conn, spec, correlation_id=correlation_id)
            )
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.item_date_change_spec(updated_item),
                correlation_id=correlation_id,
            )
        )
        if facts.was_at_risk:
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.item_at_risk_cleared_spec(updated_item, reason="completed"),
                    correlation_id=correlation_id,
                )
            )
        # Delivered completion side effect: clear jeopardy on recovery.
        if facts.was_in_jeopardy:
            reason = facts.jeopardy_clear_reason
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.jeopardy_cleared_spec(updated_item, reason=reason),
                    correlation_id=correlation_id,
                )
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="jeopardyCleared",
                actor=actor,
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"jeopardy": True},
                new_values={"jeopardy": False},
                context={"reason": reason},
            )
        return updated_task, updated_item, outbox_rows

    return db.transaction(work, provider=deps.get_provider())


def _publish_outbox_rows(rows: list[OutboxRow]) -> None:
    """Post-commit publication with absorbed failure (the outbox sweeper
    republishes anything unpublished)."""
    events.publish_rows(rows, provider=deps.get_provider())


def _signal_completion(item: dict[str, Any], task_id: str) -> None:
    """Signal the waiting durable execution through the item's ``callback_id``
    with the fixed data-free payload (design §8.3). The callback id comes
    from the item row — never the request. A send failure is absorbed: the
    committed row and event stay authoritative."""
    callback_id = item.get("callback_id")
    if not callback_id:
        _logger.warning(
            "manual-task completion callback skipped: the item carries no "
            "active callback id",
            extra={"manualTaskId": task_id},
        )
        return
    payload = json.dumps(
        {
            "kind": _RESULT_PAYLOAD_KIND,
            "source": _RESULT_PAYLOAD_SOURCE,
            "manualTaskId": task_id,
        }
    ).encode("utf-8")
    try:
        deps.get_lambda_client().send_durable_execution_callback_success(
            CallbackId=str(callback_id), Result=payload
        )
    except Exception as exc:  # noqa: BLE001 — a send failure is absorbed
        _logger.warning(
            "manual-task completion callback delivery failed; absorbed",
            extra={"manualTaskId": task_id, "failure": type(exc).__name__},
        )


def completion_request(request: TmfRequest) -> TmfResponse:
    """The completion command's business function (runs inside the
    principal-scoped idempotency gateway, after authorization).

    Validation order: body (400) → task id parse / load (404) → open-state
    check (409) → one OCC transaction → post-commit publish → data-free
    callback → 200 ``ManualTask``."""
    correlation_id = _correlation_id()
    caller: Caller | None = current_caller()
    actor = audit.actor_for(caller)
    completion_data = _validate_completion_request(request)
    task_id = _completion_task_id(request)
    _load_task_for_completion(task_id)
    updated_task, updated_item, outbox_rows = _complete_manual_task_in_transaction(
        task_id=task_id,
        completion_data=completion_data,
        actor=actor,
        correlation_id=correlation_id,
    )
    _publish_outbox_rows(outbox_rows)
    _signal_completion(updated_item, task_id)
    return TmfResponse(200, manual_task_to_resource(updated_task))


# --------------------------------------------------------------------------
# The completion Lambda handler (thin; F-4 pre-parse size check; exact order)
# --------------------------------------------------------------------------


class _ParseError(Exception):
    """The inbound event envelope cannot be parsed (→ generic 400)."""


def _parse_completion_request(event: Any) -> TmfRequest:
    """Parse the API Gateway HTTP API v2.0 envelope **without** JSON-parsing
    the body (deferred to the core, after authorization, so F-4 can bound the
    raw body first)."""
    if not isinstance(event, dict):
        raise _ParseError("event must be an object")
    request_context = event.get("requestContext")
    http = (request_context or {}).get("http") or {}
    method = str(http.get("method", ""))
    path = str(http.get("path", ""))
    raw_headers = event.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise _ParseError("headers must be an object")
    headers = {str(key).lower(): str(value) for key, value in raw_headers.items()}
    raw_body: Any = event.get("body")
    if event.get("isBase64Encoded") and isinstance(raw_body, str):
        try:
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise _ParseError("body is not valid base64") from exc
    body: str | None = raw_body if isinstance(raw_body, str) else None
    return TmfRequest(
        method=method,
        path=path,
        headers=headers,
        query={},
        json=None,
        raw_body=body,
    )


def _tmf_error_body(
    code: str, reason: str, message: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "reason": reason}
    if message is not None:
        body["message"] = message
    return body


def _proxy_response(status: int, body: Any, headers: dict[str, str]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "body": json.dumps(body) if body is not None else "",
        "headers": dict(headers),
    }


def _shape(proxy: dict[str, Any], correlation_id: str) -> dict[str, Any]:
    """Lower-case header keys and overwrite the canonical correlation id and
    content-type (the factory's ICA-14 convention)."""
    headers = {
        str(key).lower(): value for key, value in (proxy.get("headers") or {}).items()
    }
    headers.pop("x-correlation-id", None)
    headers["content-type"] = "application/json"
    headers["x-correlation-id"] = correlation_id
    return {**proxy, "headers": headers}


#: The delivered handler-side JWT authenticate symbol (resolved through the
#: ``galaxy_common.handler`` module at call time — the established auth seam).
_HANDLER_AUTHENTICATE = "authenticate"


def _authenticate(event: Any, auth_config: Any) -> Caller:
    """Run the delivered handler-side Cognito JWT ``authenticate``.

    Resolved lazily through the ``galaxy_common.handler`` module so the
    established handler-level auth seam (and its tests) is the one used.
    """
    authenticate = getattr(galaxy_handler, _HANDLER_AUTHENTICATE)
    return cast(Caller, authenticate(event, auth_config))


def _completion_execute(request: TmfRequest) -> dict[str, Any]:
    response = completion_request(request)
    return _proxy_response(response.status, response.body, dict(response.headers))


_completion_gateway = IdempotencyGateway(
    "manualTask.completion",
    IdempotencySpec(required=True),
    _completion_execute,
)


def _completion_proxy(
    event: dict[str, Any], context: Any, request: TmfRequest
) -> dict[str, Any]:
    """Authorize first (fail closed, 403/503), then run the command through
    the principal-scoped idempotency gateway (replay returns the original
    proxy result)."""
    task_id = reads.path_id(request, "manualTask")
    _authorize_command("ManualTask", resource_id=task_id)
    return _completion_gateway.execute(event, context, request)


def complete_manual_task_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point for ``POST /manualTask/{id}/completion``.

    Mirrors ``tmf_handler`` (correlation, JWT authentication, TMF error
    mapping, contained 500, correlation response header) while deferring the
    body JSON parse into the core so the F-4 pre-check runs before it."""
    raw_headers = event.get("headers") if isinstance(event, dict) else None
    lowered = (
        {str(key).lower(): str(value) for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    correlation_id = resolve_correlation_id(lowered) or new_correlation_id()
    with (
        use_correlation(correlation_id),
        use_caller(None),
        use_lambda_context(context),
    ):
        _metrics.add_metric("HandlerInvocation", "Count", 1)
        try:
            request = _parse_completion_request(event)
        except _ParseError:
            _logger.error("request parse failed")
            return _shape(
                _proxy_response(400, _tmf_error_body("400", "InvalidInput"), {}),
                correlation_id,
            )
        try:
            _authenticate(event, config.auth_config())
        except TmfApiError as exc:
            _logger.warning("authentication failed", extra={"reason": exc.reason})
            status, body = tmf_error_response(exc)
            return _shape(_proxy_response(status, body, {}), correlation_id)
        _logger.info(
            "request received",
            extra={"method": request.method, "path": request.path},
        )
        try:
            proxy = _completion_proxy(event, context, request)
        except TmfApiError as exc:
            status, body = tmf_error_response(exc)
            proxy = _proxy_response(status, body, {})
        except Exception as exc:
            mapped = map_exception(exc)
            if mapped is not None:
                _logger.warning(
                    "downstream failure mapped to a TMF error",
                    extra={"error_type": type(exc).__name__},
                )
                status, body = tmf_error_response(mapped)
                proxy = _proxy_response(status, body, {})
            else:
                _logger.error("unhandled exception", exc_info=exc)
                proxy = _proxy_response(
                    500,
                    _tmf_error_body(
                        "500", "InternalServerError", "Internal service error"
                    ),
                    {},
                )
        return _shape(proxy, correlation_id)


# --------------------------------------------------------------------------
# tmf_handler wiring for the reads (auth required-by-default; reads are never
# idempotency-wrapped — ICA-13)
# --------------------------------------------------------------------------

list_manual_task_handler = tmf_handler(
    list_manual_tasks,
    handler_name="manualTask.list",
    auth=config.auth_config(),
)

retrieve_manual_task_handler = tmf_handler(
    retrieve_manual_task,
    handler_name="manualTask.retrieve",
    auth=config.auth_config(),
)
