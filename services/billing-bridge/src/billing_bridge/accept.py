"""The shared idempotent accept handler + inline dispatch (design §3.2,
D3/D4/D12 — task 4.3).

**One** accept path feeds both entries:

- the **sync** entry (``create_handler`` below) wraps the core in the
  delivered :class:`~galaxy_common.idempotency.IdempotencyGateway`
  (principal-scoped key; hit → replay the original result; a failed command
  does not consume the key);
- the **async** entry (:func:`accept_async`, run by
  :mod:`billing_bridge.consumer`) skips the gateway — the
  ``UNIQUE(idempotency_key)`` constraint is the complete cross-entry,
  cross-principal redelivery guard (D3), and the ``Idempotency-Key`` message
  attribute is **required** there (§6).

The acceptance algorithm (design §3.2): closed-payload validation →
registry resolution (**before any write** — zero live ``billing`` entries →
400 ``BillingSystemNotRegistered``, no instruction created; >1 → 400
``AmbiguousBillingSystem``; hub unreachable with no cache → 503) →
billability (charge-start only; non-billable → ``not-billable`` state, 200,
**no instruction**) → charge resolution (charge-stop only) → one
``db.transaction`` (instruction ``accepted`` + billing-state ``pending`` with
the in-flight ref + ``OutboxWriter`` row) → post-commit hub publish (failure
absorbed) → **inline dispatch** (bounded by the hub read timeout, never gates
the 201) with its three outcome transitions
(:func:`apply_dispatch_result`). A ``UNIQUE(idempotency_key)`` violation rolls
back, loads the original instruction and returns the original 201-shaped
result — no second instruction, no second event.

**Threat-model 2 (no double-charge):** every dispatch and re-dispatch carries
the instruction's **own** idempotency key — a new key is never generated.
**m-0778:** the submitted ``billingAccountId`` is recorded **verbatim** for
audit — never invented, normalized or mutated (the verify-vs-party-account
decision is deferred to the post-build threat model).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from billing_bridge import (
    callback,
    config,
    deps,
    domain,
    events,
    projection,
    repository,
)
from billing_bridge.config import auth_config, retry_config
from billing_bridge.hub_adapter import (
    START_CHARGE_OPERATION,
    STOP_CHARGE_OPERATION,
    CatalogUnavailableError,
    ConnectorError,
    ConnectorResult,
    RegistryUnavailableError,
)

__all__ = [
    "AcceptResult",
    "BillingAccountRef",
    "BillingInstructionCreate",
    "ProductSpecificationRef",
    "accept_async",
    "accept_billing_instruction",
    "apply_dispatch_result",
    "build_dispatch_payload",
    "create_handler",
    "dispatch_instruction",
    "validation_error",
]

#: The submitter command's Cedar action (design D10).
SUBMIT_ACTION = "submitBillingInstruction"
SUBMIT_RESOURCE = "BillingInstruction"


# --------------------------------------------------------------------------
# Closed Pydantic create models (contract › BillingInstructionCreate; T-5)
# --------------------------------------------------------------------------


class BillingAccountRef(BaseModel):
    """A TMF666 v5 account reference (contract › BillingAccountRef — closed).

    m-0778: the ``id`` is the submitted reference — recorded **verbatim**
    everywhere downstream (never invented, normalized or mutated).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    id: str = Field(min_length=1)
    href: str | None = None


class ProductSpecificationRef(BaseModel):
    """A TMF620 v5 product specification reference (contract ›
    ProductSpecificationRef — closed)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    id: str = Field(min_length=1)
    href: str | None = None


class BillingInstructionCreate(BaseModel):
    """The closed create payload (contract › BillingInstructionCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside the allowlist — including ``state``, ``id``, ``href`` and
    ``attempts`` — is rejected with a TMF 400 naming the key (T-5). An
    accepted instruction always starts in state ``accepted``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    kind: Literal["charge-start", "charge-stop"]
    orderId: str = Field(min_length=1)
    orderItemId: str = Field(min_length=1)
    productSpecification: ProductSpecificationRef | None = None
    billingAccount: BillingAccountRef | None = None
    chargeStartDate: str | None = None
    externalChargeRef: str | None = Field(default=None, min_length=1)


def validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender
    (the product-ordering pattern — the message names the key)."""
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            return TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{loc[0]}' is not allowed",
            )
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


# --------------------------------------------------------------------------
# The accept result
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AcceptResult:
    """What one accept run produced: the response (201 instruction or 200
    non-billable state) and the outcome the consumer logs
    (``accepted`` | ``duplicate-key`` | ``not-billable``)."""

    response: TmfResponse
    outcome: str
    instruction_id: str | None


# --------------------------------------------------------------------------
# Resolution steps (design §3.2 steps 2–4)
# --------------------------------------------------------------------------


def _resolve_billing_system() -> str:
    """Resolve the billing system **before any write** (D4): the live
    registry entry of kind ``billing``. Zero → 400 ``BillingSystemNotRegistered``
    (no instruction created); >1 → 400 ``AmbiguousBillingSystem``; hub
    unreachable with no cache → 503 (retryable, no instruction created)."""
    try:
        entries = deps.get_registry_resolver().resolve()
    except RegistryUnavailableError:
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="Integration hub registry unreachable; billing-system resolution failed",
        ) from None
    if len(entries) == 0:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="BillingSystemNotRegistered",
            message=(
                "No live integration-hub registry entry of kind 'billing' is "
                "registered; register one before submitting billing instructions"
            ),
        )
    if len(entries) > 1:
        ids = ", ".join(str(entry.get("id", "?")) for entry in entries)
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="AmbiguousBillingSystem",
            message=(
                f"More than one live integration-hub registry entry of kind "
                f"'billing' is registered ({ids}); exactly one is required"
            ),
        )
    system_id = entries[0].get("id")
    if not isinstance(system_id, str) or not system_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="BillingSystemNotRegistered",
            message="The resolved billing-system registry entry carries no id",
        )
    return system_id


def _check_billability(spec_id: str) -> None:
    """The billability check (D12, charge-start only): the product
    specification's ``billable`` characteristic decides. Unresolvable → 400
    ``UnresolvableProductSpecification``; catalog unreachable → 503."""
    try:
        spec = deps.get_catalog().get_product_specification(spec_id)
    except CatalogUnavailableError:
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ServiceUnavailable",
            message="Product catalog unreachable; billability resolution failed",
        ) from None
    if spec is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnresolvableProductSpecification",
            message=(
                f"Product specification '{spec_id}' cannot be resolved in the "
                "product catalog"
            ),
        )
    if not domain.is_billable(spec, domain.billable_characteristic_name()):
        raise _NonBillable()


class _NonBillable(Exception):
    """Internal signal: the charge-start's product is not billable (the
    caller records ``not-billable`` and returns 200 with the state — no
    instruction)."""


def _resolve_charge_stop(
    order_id: str, order_item_id: str, supplied_ref: str | None
) -> tuple[str, str]:
    """The charge-stop resolution (design §3.2 step 4): the active charge's
    external reference AND the recorded billing account from the order item's
    billing state. State ≠ ``active`` → 409 ``StateConflict`` (no active
    charge); a supplied ``externalChargeRef`` disagreeing with the recorded
    one → 409.

    Returns ``(external_charge_ref, recorded_billing_account_id)`` — the
    stop's billing account resolves from the recorded state when the payload
    omits it (CR-BB-01: a charge-stop always carries the recorded account,
    never an empty one — the resource schema requires it)."""

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_state_by_grain(
            conn, order_id=order_id, order_item_id=order_item_id
        )

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None or entry["state"] != "active":
        current = entry["state"] if entry else "none"
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Order item '{order_item_id}' has no active charge to stop "
                f"(billing state '{current}')"
            ),
        )
    recorded = entry.get("external_charge_ref")
    if not recorded:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Order item '{order_item_id}' has no external charge reference to stop"
            ),
        )
    if supplied_ref is not None and supplied_ref != recorded:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"The supplied externalChargeRef '{supplied_ref}' disagrees with "
                f"the recorded charge reference '{recorded}'"
            ),
        )
    return str(recorded), str(entry.get("billing_account_id") or "")


# --------------------------------------------------------------------------
# The shared accept core (design §3.2)
# --------------------------------------------------------------------------


def _accept(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AcceptResult:
    """Steps 1–7 of the acceptance algorithm (design §3.2)."""
    # 1. Boundary validation (closed models; T-5).
    if body_dict.get("@type") not in (None, "BillingInstruction"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Invalid value for '@type': must be 'BillingInstruction'",
        )
    try:
        body = BillingInstructionCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise validation_error(exc) from exc

    # Per-kind required-field rules (contract › BillingInstructionCreate).
    if body.kind == "charge-start":
        if body.billingAccount is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="billingAccount is required for a charge-start instruction",
            )
        if not body.chargeStartDate:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="chargeStartDate is required for a charge-start instruction",
            )
        if body.productSpecification is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    "productSpecification is required for a charge-start instruction"
                ),
            )
        if body.externalChargeRef is not None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="externalChargeRef is never accepted on a charge-start instruction",
            )
    else:  # charge-stop
        if body.billingAccount is not None and not body.billingAccount.id:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="billingAccount.id must be a non-empty string",
            )

    # 2. Registry resolution — BEFORE any write (the spec's scenario).
    system_id = _resolve_billing_system()

    # 3. Billability (charge-start only, D12).
    product_specification_id: str | None = None
    resolved_charge_ref: str | None = None
    billing_account_id: str
    if body.kind == "charge-start":
        assert body.productSpecification is not None  # validated above
        assert body.billingAccount is not None  # validated above
        product_specification_id = body.productSpecification.id
        # m-0778: the submitted billingAccountId is recorded VERBATIM —
        # never invented, normalized or mutated.
        billing_account_id = body.billingAccount.id
        try:
            _check_billability(product_specification_id)
        except _NonBillable:
            # Non-billable: record the state, return 200 with it, NO
            # instruction (the spec's scenario; nothing is published).
            def work_not_billable(conn: Any) -> str:
                return repository.upsert_not_billable(
                    conn,
                    order_id=body.orderId,
                    order_item_id=body.orderItemId,
                    # m-0778: recorded VERBATIM.
                    billing_account_id=body.billingAccount.id
                    if body.billingAccount
                    else "",
                    transitioned_at=datetime.now(UTC),
                )

            entry_id = db.transaction(work_not_billable, provider=deps.get_provider())

            def work_load(conn: Any) -> dict[str, Any] | None:
                return repository.load_state(conn, entry_id)

            entry = db.transaction(work_load, provider=deps.get_provider())
            assert entry is not None
            return AcceptResult(
                response=TmfResponse(200, projection.state_to_resource(entry)),
                outcome="not-billable",
                instruction_id=None,
            )
    else:
        # 4. Charge-stop resolution (design §3.2 step 4).
        resolved_charge_ref, recorded_account_id = _resolve_charge_stop(
            body.orderId, body.orderItemId, body.externalChargeRef
        )
        # CR-BB-01: the stop's billing account resolves from the recorded
        # state — a submitted reference is validated against it (a
        # disagreement is a 409), and an omitted one takes the recorded
        # value, so the resource never carries an empty billingAccount.
        if body.billingAccount is not None:
            if recorded_account_id and body.billingAccount.id != recorded_account_id:
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="StateConflict",
                    message=(
                        f"The supplied billingAccount '{body.billingAccount.id}' "
                        f"disagrees with the recorded billing account "
                        f"'{recorded_account_id}'"
                    ),
                )
            # m-0778: the submitted value is recorded VERBATIM.
            billing_account_id = body.billingAccount.id
        elif recorded_account_id:
            billing_account_id = recorded_account_id
        else:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"Order item '{body.orderItemId}' has no recorded billing "
                    "account to resolve for the charge-stop"
                ),
            )

    # 5–6. The accept transaction (one DSQL transaction).
    policy = retry_config()
    created_at = datetime.now(UTC)

    def work(conn: Any) -> tuple[str, OutboxRow, dict[str, Any]]:
        instruction_id = repository.insert_instruction(
            conn,
            idempotency_key=idempotency_key,
            kind=body.kind,
            order_id=body.orderId,
            order_item_id=body.orderItemId,
            product_specification_id=product_specification_id,
            # m-0778: recorded VERBATIM (the submitted reference for a
            # charge-start; for a charge-stop the submitted reference when
            # present, else the recorded account — CR-BB-01).
            billing_account_id=billing_account_id,
            charge_start_date=_parse_date(body.chargeStartDate),
            system_id=system_id,
            external_charge_ref=resolved_charge_ref,
            confirm_by=created_at + timedelta(seconds=policy.dispatch_grace_s),
        )
        repository.upsert_state_pending(
            conn,
            order_id=body.orderId,
            order_item_id=body.orderItemId,
            # m-0778: recorded VERBATIM (CR-BB-01: the resolved account).
            billing_account_id=billing_account_id,
            in_flight_instruction_id=instruction_id,
            in_flight_instruction_kind=body.kind,
            transitioned_at=created_at,
        )
        instruction = repository.load_instruction(conn, instruction_id)
        assert instruction is not None  # just inserted in this transaction
        row = events.write_state_change_event(
            conn,
            instruction=instruction,
            state="accepted",
            correlation_id=correlation_id,
        )
        return instruction_id, row, instruction

    try:
        instruction_id, outbox_row, instruction = db.transaction(
            work, provider=deps.get_provider()
        )
    except psycopg.errors.UniqueViolation:
        # The cross-entry collision (D3): rollback happened; load the original
        # and return the original result — no second instruction, no second
        # event (the outbox row rolled back with the transaction).
        original = db.transaction(
            lambda conn: repository.load_instruction_by_idempotency_key(
                conn, idempotency_key
            ),
            provider=deps.get_provider(),
        )
        if original is None:
            raise
        from billing_bridge.instructions import instruction_to_resource

        original_resource = instruction_to_resource(original)
        return AcceptResult(
            response=TmfResponse(
                201, original_resource, headers={"Location": original_resource["href"]}
            ),
            outcome="duplicate-key",
            instruction_id=str(original["id"]),
        )

    # 7. After commit: publish (failure absorbed — the sweeper recovers).
    events.publish_rows([outbox_row], provider=deps.get_provider())

    # The 201 always reports the creation state (`accepted`) — the inline
    # dispatch outcome is never reflected in the response and never gates it
    # (the HLD's NFR).
    from billing_bridge.instructions import instruction_to_resource

    resource = instruction_to_resource(instruction)
    response = TmfResponse(201, resource, headers={"Location": resource["href"]})

    # 8. The inline dispatch (after commit, same invocation, bounded by the
    #    hub read timeout). Its outcome transitions the instruction but never
    #    affects the 201 above. **Every dispatch carries the instruction's
    #    own idempotency key — a new key is never generated (threat-model 2).**
    try:
        result = dispatch_instruction(instruction, correlation_id=correlation_id)
    except Exception as exc:  # noqa: BLE001 — a seam failure is a retryable
        # dispatch failure (the sweeper re-dispatches); never gates the 201.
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
    apply_dispatch_result(instruction, result, correlation_id=correlation_id)

    return AcceptResult(
        response=response, outcome="accepted", instruction_id=instruction_id
    )


def _parse_date(value: str | None) -> Any:
    """Parse the ``chargeStartDate`` (contract ``format: date``) into a
    ``datetime.date`` for the DSQL ``date`` column; None when absent."""
    if not value:
        return None
    from datetime import date as _date

    return _date.fromisoformat(value)


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def accept_billing_instruction(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: authorize (fail-closed Cedar), then accept.

    The raw ``Idempotency-Key`` header is the instruction's natural key (the
    gateway's principal-scoped effective key is a separate fast path); it is
    required — the delivered gateway raises 400 ``MissingIdempotencyKey``
    before this core runs when it is absent.
    """
    authorize(
        action=SUBMIT_ACTION,
        resource=SUBMIT_RESOURCE,
        resource_id=None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _accept(
        request.json, idempotency_key=idempotency_key, correlation_id=correlation_id
    )
    return result.response


def accept_async(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AcceptResult:
    """The async entry: the **same** accept module, no gateway and no Cedar
    step (the queue policy is the authorization boundary — threat-model 10).

    The ``Idempotency-Key`` message attribute is required and authoritative
    (§6): absent → permanent 400-class rejection (the consumer classifies);
    the ``UNIQUE(idempotency_key)`` guard is the complete redelivery guard.
    """
    return _accept(
        body_dict, idempotency_key=idempotency_key, correlation_id=correlation_id
    )


create_handler = tmf_handler(
    accept_billing_instruction,
    idempotency=IdempotencySpec(required=True),
    handler_name="billingInstruction.create",
    auth=auth_config(),
)


# --------------------------------------------------------------------------
# The dispatch path (design §3.2 step 7 — shared with retry and sweeper)
# --------------------------------------------------------------------------


def build_dispatch_payload(instruction: dict[str, Any]) -> dict[str, Any]:
    """The **TMF-shaped** dispatch payload (design §4.3 — the hub's JSONata
    mappings do the TMF666/TMF678 ↔ vendor translation). The instruction's own
    idempotency key rides through the hub (never a new key — threat-model 2)."""
    kind = str(instruction["kind"])
    payload: dict[str, Any] = {
        "kind": kind,
        "orderId": instruction["order_id"],
        "orderItemId": instruction["order_item_id"],
        "billingAccount": {
            "id": instruction["billing_account_id"],
            "@type": "BillingAccountRef",
        },
    }
    if kind == "charge-start":
        if instruction.get("charge_start_date"):
            payload["chargeStartDate"] = instruction["charge_start_date"]
        if instruction.get("product_specification_id"):
            payload["productSpecification"] = {
                "id": instruction["product_specification_id"],
                "@type": "ProductSpecificationRef",
            }
    else:
        payload["externalChargeRef"] = instruction.get("external_charge_ref")
    return payload


def dispatch_instruction(
    instruction: dict[str, Any], *, correlation_id: str
) -> ConnectorResult:
    """One dispatch attempt through the hub seam: the TMF-shaped payload is
    sent with the instruction's **own** idempotency key (the billing system
    applies it at most once) to the instruction's resolved system (stamped at
    submission — a later registry switch does not redirect an in-flight
    instruction)."""
    kind = str(instruction["kind"])
    operation = (
        START_CHARGE_OPERATION if kind == "charge-start" else STOP_CHARGE_OPERATION
    )
    payload = build_dispatch_payload(instruction)
    seam = deps.get_hub_seam()
    return seam.invoke(
        system_id=str(instruction.get("system_id") or ""),
        operation=operation,
        payload=payload,
        idempotency_key=str(instruction["idempotency_key"]),
        correlation_id=correlation_id,
    )


def apply_dispatch_result(
    instruction: dict[str, Any], result: ConnectorResult, *, correlation_id: str
) -> str:
    """Apply one dispatch outcome to the instruction (the shared path used by
    the accept inline dispatch, the operator retry and the sweeper's
    re-dispatch). Returns the resulting state label for the caller's log:

    - ``completed`` (the sync charge stop) → the dispatch is recorded (PONR)
      and the guarded confirmation applies — one transaction (design §3.2
      step 7: "the ``sent`` transition is written first as part of the same
      guarded path");
    - ``accepted`` (the callback charge start) → guarded ``accepted → sent``,
      ``sent_at`` = now, ``confirm_by`` = the confirmation deadline, outbox
      row (the PONR moment); from ``sent``, the deadline extension (a
      re-dispatch re-established the wait — no event);
    - ``failed`` → :func:`billing_bridge.callback.fail_instruction` (§3.5 —
      the retry policy is owned by billing-bridge; both rejections and
      timeouts retry within policy, spec-literal; the hub's ``retryable``
      flag is recorded in ``last_error`` for operator context).
    """
    policy = config.retry_config()
    now = datetime.now(UTC)
    instruction_id = str(instruction["id"])
    current_state = str(instruction["state"])

    if result.status == "completed":
        data = result.data or {}
        confirmation_id = str(
            data.get("confirmationId")
            or result.external_ref
            or f"inline-{instruction_id}"
        )
        external_ref = result.external_ref or instruction.get("external_charge_ref")
        if current_state == domain.ACCEPTED:
            return _apply_inline_confirmation(
                instruction,
                external_ref=external_ref,
                confirmation_id=confirmation_id,
                correlation_id=correlation_id,
            )
        # From ``sent`` (the operator retry / sweeper path — the dispatch was
        # already recorded): the shared guarded confirmation applies directly.
        outcome = callback.apply_confirmation(
            instruction,
            confirmation_id=confirmation_id,
            correlation_id=correlation_id,
            external_ref=external_ref,
        )
        return domain.CONFIRMED if outcome.applied else current_state

    if result.status == "accepted":
        if not result.external_ref:
            # A 202 without an external reference is malformed — treat it as
            # a retryable failure (the sweeper re-dispatches).
            result = ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=True,
                    code="malformed-accepted",
                    message="accepted result carried no externalRef",
                ),
            )
        else:
            external_ref = str(result.external_ref)
            attempts = int(instruction["attempts"]) + 1

            def work(conn: Any) -> list[OutboxRow]:
                if current_state == domain.ACCEPTED:
                    applied = repository.mark_sent(
                        conn,
                        instruction_id,
                        external_ref=external_ref,
                        system_id=str(instruction.get("system_id") or ""),
                        sent_at=now,
                        confirm_by=policy.confirmation_deadline(now),
                        attempts=attempts,
                    )
                    if not applied:
                        return []
                    # The event is built from the COMMITTED row: the in-hand
                    # dict is the pre-transition snapshot — reload in-transaction.
                    committed = (
                        repository.load_instruction(conn, instruction_id) or instruction
                    )
                    row = events.write_state_change_event(
                        conn,
                        instruction=committed,
                        state=domain.SENT,
                        correlation_id=correlation_id,
                    )
                    return [row]
                # From `sent`: a re-dispatch re-established the wait — extend
                # the deadline, no event (the state does not change).
                repository.extend_deadline(
                    conn,
                    instruction_id,
                    attempts=attempts,
                    confirm_by=policy.confirmation_deadline(now),
                    expected_state=domain.SENT,
                    external_ref=external_ref,
                )
                return []

            rows = db.transaction(work, provider=deps.get_provider())
            events.publish_rows(rows, provider=deps.get_provider())
            return domain.SENT

    # failed — §3.5 (the retry policy is owned by billing-bridge; rejections
    # and timeouts alike retry within policy, spec-literal).
    error = result.error
    code = error.code if error is not None and error.code else None
    message = error.message if error is not None and error.message else None
    last_error = (
        f"{code}: {message}"
        if code and message
        else (message or code or "dispatch failed")
    )
    callback.fail_instruction(
        instruction, last_error=last_error, correlation_id=correlation_id
    )
    attempts_after = int(instruction["attempts"]) + 1
    if attempts_after >= policy.max_attempts:
        return domain.FAILED
    return current_state


def _apply_inline_confirmation(
    instruction: dict[str, Any],
    *,
    external_ref: str | None,
    confirmation_id: str,
    correlation_id: str,
) -> str:
    """The sync-completed confirmation (design §3.2 step 7): the dispatch is
    recorded (``accepted → sent`` — PONR recorded either way) and the guarded
    ``sent → confirmed`` confirmation applies — **one transaction** with the
    billing-state update, the fallout resolution and the two outbox rows."""
    instruction_id = str(instruction["id"])
    kind = str(instruction["kind"])
    policy = config.retry_config()
    now = datetime.now(UTC)
    attempts = int(instruction["attempts"]) + 1
    new_state = domain.target_billing_state(kind)

    def work(conn: Any) -> list[OutboxRow]:
        sent = repository.mark_sent(
            conn,
            instruction_id,
            external_ref=external_ref or "",
            system_id=str(instruction.get("system_id") or ""),
            sent_at=now,
            confirm_by=policy.confirmation_deadline(now),
            attempts=attempts,
        )
        if not sent:
            # A lost race (a callback confirmed concurrently): the guarded
            # confirmation path owns it — no-op here.
            return []
        confirmed = repository.confirm_from_sent(
            conn,
            instruction_id,
            confirmation_id=confirmation_id,
            confirmed_at=now,
            external_ref=external_ref,
        )
        if not confirmed:
            return []
        entry = repository.load_state_by_grain(
            conn,
            order_id=str(instruction["order_id"]),
            order_item_id=str(instruction["order_item_id"]),
        )
        previous_state = str(entry["state"]) if entry is not None else "pending"
        if entry is None:
            entry_id = repository.upsert_state_pending(
                conn,
                order_id=str(instruction["order_id"]),
                order_item_id=str(instruction["order_item_id"]),
                billing_account_id=str(instruction["billing_account_id"]),
                in_flight_instruction_id=instruction_id,
                in_flight_instruction_kind=kind,
                transitioned_at=now,
            )
        else:
            entry_id = str(entry["id"])
        repository.confirm_state(
            conn,
            order_id=str(instruction["order_id"]),
            order_item_id=str(instruction["order_item_id"]),
            state=new_state,
            transitioned_at=now,
            external_charge_ref=external_ref,
        )
        repository.resolve_open_fallout(conn, instruction_id)
        event_instruction = instruction
        if external_ref and not instruction.get("external_charge_ref"):
            event_instruction = {**instruction, "external_charge_ref": external_ref}
        return events.write_confirmation_events(
            conn,
            instruction=event_instruction,
            state_entry_id=entry_id,
            previous_state=previous_state,
            new_state=new_state,
            confirmed_at=now.isoformat(),
            external_charge_ref=external_ref,
            correlation_id=correlation_id,
        )

    rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return domain.CONFIRMED
