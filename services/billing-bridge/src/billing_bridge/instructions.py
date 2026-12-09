"""Instruction list/get/cancel/retry handlers (design §3.2, §5 — task 4.4).

- ``GET /billingInstruction`` — ``offset``/``limit`` paging, totals headers,
  ``fields=`` allow-list as a **post-query projection** (unknown attribute →
  400, never in SQL text — threat-model 7), ``state``/``kind``/``orderId``/
  ``orderItemId``/``billingAccountId`` filters;
- ``GET /billingInstruction/{id}`` — unknown → 404;
- ``POST /{id}/cancel`` — guarded ``accepted → cancelled`` + outbox event,
  in-flight cleared, billing state unchanged, **no call to the billing
  system**; from ``sent``/``confirmed``/``failed`` → 409
  ``PastPointOfNoReturn``; from ``cancelled`` → no-op 200;
- ``POST /{id}/retry`` — **requires a user principal holding
  order-operations or admin** (handler-side ``cognito:groups`` check — a
  machine never retries a failed instruction; admin rides the gate per the
  ``adminFullAccess`` blanket-permit convention, BB-DEV-4); guarded
  ``failed → sent``, re-dispatch with the **same idempotency key**;
  non-``failed`` → 409 ``StateConflict``.

This module also owns the shared request helpers (path parameters, paging,
``fields=`` selection) and :func:`instruction_to_resource` — the TMF630
resource projection every instruction route returns.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize

from billing_bridge import accept, config, deps, domain, events, repository
from billing_bridge.config import API_BASE_PATH, auth_config

__all__ = [
    "ADMIN_GROUP",
    "MANAGE_ACTION",
    "MANAGE_RESOURCE",
    "ORDER_OPERATIONS_GROUPS",
    "cancel_handler",
    "instruction_to_resource",
    "item_handler",
    "list_handler",
    "paging",
    "parse_fields",
    "path_param",
    "query_filter",
    "retry_handler",
    "select_fields",
]

#: The manage command's Cedar action (design D10).
MANAGE_ACTION = "manageBillingInstruction"
MANAGE_RESOURCE = "BillingInstruction"

#: The operator groups the retry accepts (design D10 — a user principal
#: holding order-operations; a machine never retries a failed instruction).
#: The canonical Cognito group is camel ``orderOperations``
#: (infra/lib/identity-stack.ts); the kebab spelling is accepted too so a
#: group claim in either form matches (BB-DEV-4 — the kebab-only check never
#: matched the camel claim).
ORDER_OPERATIONS_GROUPS = frozenset({"orderOperations", "order-operations"})

#: The admin group — accepted on the retry gate alongside order-operations,
#: consistent with the delivered ``adminFullAccess`` Cedar blanket permit
#: (BB-DEV-4): admin is a human operator, and D10's intent is human-vs-machine,
#: not a single named group.
ADMIN_GROUP = "admin"

#: The ``fields=`` allow-list (contract › BillingInstruction — every attribute;
#: an unknown attribute is rejected with a TMF 400).
INSTRUCTION_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "kind",
        "state",
        "orderId",
        "orderItemId",
        "productSpecification",
        "billingAccount",
        "chargeStartDate",
        "externalChargeRef",
        "attempts",
        "lastError",
        "confirmationId",
        "createdAt",
        "updatedAt",
        "sentAt",
        "confirmedAt",
        "cancelledAt",
    }
)

#: The required properties (contract › BillingInstruction.required) — a
#: ``fields=`` selection always keeps them.
INSTRUCTION_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "kind",
    "state",
    "orderId",
    "orderItemId",
    "billingAccount",
    "attempts",
    "createdAt",
    "updatedAt",
)


# --------------------------------------------------------------------------
# Shared request helpers
# --------------------------------------------------------------------------


def path_param(request: TmfRequest, family: str, position: int = 1) -> str:
    """The path segment after the family segment (robust to the API base
    path — the product-ordering router's pattern)."""
    segments = [segment for segment in request.path.split("/") if segment]
    try:
        family_index = segments.index(family)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    try:
        return segments[family_index + position]
    except IndexError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None


def paging(request: TmfRequest) -> tuple[int, int]:
    """``offset``/``limit`` validation (TMF630 paging; contract bounds)."""
    raw_offset = request.query.get("offset", "0")
    raw_limit = request.query.get("limit", "50")
    try:
        offset = int(raw_offset)
        limit = int(raw_limit)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset and limit must be integers",
        ) from None
    if offset < 0:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset must be >= 0",
        )
    if limit < 1 or limit > 1000:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="limit must be between 1 and 1000",
        )
    return offset, limit


def parse_fields(request: TmfRequest) -> list[str]:
    raw = request.query.get("fields", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def query_filter(request: TmfRequest, name: str) -> str | None:
    """A string collection filter (TMF630; contract ``minLength: 1``).

    Absent → ``None`` (no filtering). Present-but-empty (``?name=``) → 400:
    a schema-violating filter is rejected, not silently bound as a parameter
    that matches nothing and returns a misleading 200 empty page (BB-02)."""
    value = request.query.get(name)
    if value is None:
        return None
    if not value:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"'{name}' must be a non-empty string",
        )
    return value


def select_fields(
    item: dict[str, Any],
    fields: list[str],
    allowlist: frozenset[str],
    required: tuple[str, ...],
) -> dict[str, Any]:
    """Apply ``fields=`` selection; an unknown attribute → TMF 400. The
    schema's ``required`` fields are always kept (a projection can never
    produce a schema-violating body)."""
    if not fields:
        return item
    for field in fields:
        if field not in allowlist:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    selected = {key: value for key, value in item.items() if key in fields}
    for field in required:
        if field in item and field not in selected:
            selected[field] = item[field]
    return selected


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


# --------------------------------------------------------------------------
# The TMF630 resource projection
# --------------------------------------------------------------------------


def instruction_to_resource(instruction: dict[str, Any]) -> dict[str, Any]:
    """The ``BillingInstruction`` resource as returned by every instruction
    route (contract › BillingInstruction)."""
    resource: dict[str, Any] = {
        "id": instruction["id"],
        "href": f"{API_BASE_PATH}/billingInstruction/{instruction['id']}",
        "@type": "BillingInstruction",
        "kind": instruction["kind"],
        "state": instruction["state"],
        "orderId": instruction["order_id"],
        "orderItemId": instruction["order_item_id"],
        # m-0778: the submitted billingAccountId is recorded VERBATIM (never
        # invented, normalized or mutated) — the reference is surfaced as-is.
        "billingAccount": {
            "id": instruction["billing_account_id"],
            "@type": "BillingAccountRef",
        },
        "attempts": instruction["attempts"],
        "createdAt": instruction.get("created_at"),
        "updatedAt": instruction.get("updated_at"),
    }
    if instruction.get("product_specification_id"):
        resource["productSpecification"] = {
            "id": instruction["product_specification_id"],
            "@type": "ProductSpecificationRef",
        }
    optional = {
        "chargeStartDate": instruction.get("charge_start_date"),
        "externalChargeRef": instruction.get("external_charge_ref"),
        "lastError": instruction.get("last_error"),
        "confirmationId": instruction.get("confirmation_id"),
        "sentAt": instruction.get("sent_at"),
        "confirmedAt": instruction.get("confirmed_at"),
        "cancelledAt": instruction.get("cancelled_at"),
    }
    for key, value in optional.items():
        if value is not None:
            resource[key] = value
    return resource


def _load_or_404(instruction_id: str) -> dict[str, Any]:
    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_instruction(conn, instruction_id)

    instruction = db.transaction(work, provider=deps.get_provider())
    if instruction is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return instruction


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = paging(request)
    fields = parse_fields(request)
    for field in fields:
        if field not in INSTRUCTION_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    state = request.query.get("state")
    if state is not None and state not in domain.STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown state '{state}'",
        )
    kind = request.query.get("kind")
    if kind is not None and kind not in domain.KINDS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown kind '{kind}'",
        )
    # BB-02: the id filters are contract minLength-1 — a present-but-empty
    # value is a 400, not a silent 200 empty page.
    order_id = query_filter(request, "orderId")
    order_item_id = query_filter(request, "orderItemId")
    billing_account_id = query_filter(request, "billingAccountId")

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_instructions(
            conn,
            state=state,
            kind=kind,
            order_id=order_id,
            order_item_id=order_item_id,
            billing_account_id=billing_account_id,
            offset=offset,
            limit=limit,
        )

    total, instructions = db.transaction(work, provider=deps.get_provider())
    resources = [
        select_fields(
            instruction_to_resource(instruction),
            fields,
            INSTRUCTION_FIELDS_ALLOWLIST,
            INSTRUCTION_REQUIRED_FIELDS,
        )
        for instruction in instructions
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(resources)),
        },
    )


def _item_core(request: TmfRequest) -> TmfResponse:
    instruction_id = path_param(request, "billingInstruction")
    try:
        uuid.UUID(instruction_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    instruction = _load_or_404(instruction_id)
    fields = parse_fields(request)
    resource = select_fields(
        instruction_to_resource(instruction),
        fields,
        INSTRUCTION_FIELDS_ALLOWLIST,
        INSTRUCTION_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


def _cancel_core(request: TmfRequest) -> TmfResponse:
    authorize(
        action=MANAGE_ACTION,
        resource=MANAGE_RESOURCE,
        resource_id=path_param(request, "billingInstruction"),
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    instruction_id = path_param(request, "billingInstruction")
    try:
        uuid.UUID(instruction_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    instruction = _load_or_404(instruction_id)
    correlation_id = _correlation_id()
    cancelled_at = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.cancel_accepted(
            conn, instruction_id, cancelled_at=cancelled_at
        )
        if not applied:
            return False, []
        # The billing state is UNCHANGED (the spec's scenario) — only the
        # in-flight reference is cleared.
        repository.clear_state_in_flight(conn, instruction_id)
        row = events.write_state_change_event(
            conn,
            instruction=instruction,
            state=domain.CANCELLED,
            correlation_id=correlation_id,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    outcome = domain.cancel_outcome(str(instruction["state"]), applied)
    if outcome is not None:
        raise outcome
    events.publish_rows(rows, provider=deps.get_provider())
    # No call is made to the billing system (the spec's scenario).
    fresh = _load_or_404(instruction_id)
    return TmfResponse(200, instruction_to_resource(fresh))


def _require_operator() -> None:
    """The retry's user-principal gate (design D10): a **user** principal
    holding order-operations (camel or kebab group claim) or admin — a system
    client is 403 (a machine never retries a failed instruction; the sweeper's
    in-policy retries are the machine path). Admin rides the gate per the
    ``adminFullAccess`` blanket-permit convention (BB-DEV-4)."""
    caller = current_caller()
    if caller is None or caller.kind != "user":
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message=(
                "Retry requires a user principal holding the order-operations "
                "or admin role"
            ),
        )
    roles = frozenset(caller.roles)
    if not (roles & ORDER_OPERATIONS_GROUPS) and ADMIN_GROUP not in roles:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            reason="Forbidden",
            message=(
                "Retry requires a user principal holding the order-operations "
                "or admin role"
            ),
        )


def _retry_core(request: TmfRequest) -> TmfResponse:
    authorize(
        action=MANAGE_ACTION,
        resource=MANAGE_RESOURCE,
        resource_id=path_param(request, "billingInstruction"),
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    _require_operator()
    instruction_id = path_param(request, "billingInstruction")
    try:
        uuid.UUID(instruction_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    instruction = _load_or_404(instruction_id)
    correlation_id = _correlation_id()
    policy = config.retry_config()
    now = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.retry_failed_to_sent(
            conn,
            instruction_id,
            sent_at=now,
            confirm_by=policy.confirmation_deadline(now),
        )
        if not applied:
            return False, []
        # The event is built from the COMMITTED row: the in-hand dict is the
        # pre-retry snapshot. Reload in-transaction.
        committed = repository.load_instruction(conn, instruction_id) or instruction
        row = events.write_state_change_event(
            conn,
            instruction=committed,
            state=domain.SENT,
            correlation_id=correlation_id,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    outcome = domain.retry_outcome(str(instruction["state"]), applied)
    if outcome is not None:
        raise outcome
    events.publish_rows(rows, provider=deps.get_provider())

    # The same inline dispatch path: re-sent with the SAME idempotency key —
    # the billing system applies it at most once, so a retry never
    # double-bills. On confirmation the open fallout item is resolved in the
    # confirmation transaction.
    fresh = _load_or_404(instruction_id)
    try:
        result = accept.dispatch_instruction(fresh, correlation_id=correlation_id)
    except Exception as exc:  # noqa: BLE001 — a seam failure is a retryable
        # dispatch failure (the sweeper re-dispatches); the retry itself
        # committed.
        from billing_bridge.hub_adapter import ConnectorError, ConnectorResult

        result = ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True,
                code="seam-error",
                message=f"hub seam call failed: {type(exc).__name__}",
            ),
        )
    accept.apply_dispatch_result(fresh, result, correlation_id=correlation_id)

    final = _load_or_404(instruction_id)
    return TmfResponse(200, instruction_to_resource(final))


list_handler = tmf_handler(
    _list_core, handler_name="billingInstruction.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="billingInstruction.get", auth=auth_config()
)
cancel_handler = tmf_handler(
    _cancel_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="billingInstruction.cancel",
    auth=auth_config(),
)
retry_handler = tmf_handler(
    _retry_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="billingInstruction.retry",
    auth=auth_config(),
)
