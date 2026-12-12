"""Intake rule configuration APIs (tasks 2.2 + 4.1).

The TMF630-style ``intakeRoutingRule`` and ``contractedValueValidationRule``
resources (contract › product-ordering 1.1.0): ``GET|POST`` the collection and
``GET|PATCH /{id}`` for each.

- **Commands** (create/patch) authorize with the ``manageIntakeRules`` Cedar
  action (fail closed; deny → 403 + audit, VP error → 503 + audit); **reads**
  are auth-only (the delivered read posture).
- **Closed payloads** (T-6): create/patch are ``extra="forbid"`` against the
  contract allowlists — any other key, including the server-managed ``id``,
  ``href``, ``seeded``, ``conditionVersion``, ``createdBy/At`` and
  ``updatedBy/At``, is rejected with a TMF 400 naming the key.
- **Save-time validation** (task 2.2): a routing rule's condition is checked
  against the vocabulary (:mod:`product_ordering.routing` — unknown field, op
  outside the operator set, value type mismatched to field/operator) and its
  ``targetPath`` against ``{transactional, agreement}``; a validation rule's
  selector kinds, pairing, ``characteristicName`` and ``comparison`` are
  checked against the contract. Every violation is a TMF 400 ``InvalidInput``
  naming the field, and the existing rule set is unchanged (nothing is written
  until validation passes).
- **Idempotency**: creation requires ``Idempotency-Key`` (a duplicate returns
  the original result); the patch is state-idempotent by domain design (the
  header is optional).
- **TMF630 conventions**: ``offset``/``limit`` paging with ``X-Total-Count``/
  ``X-Result-Count``, ``fields=`` allow-lists (post-query projection — never
  reaches the SQL text), ``PATCH`` with ``application/merge-patch+json``.
"""

from __future__ import annotations

from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_ordering import deps, orders, repository, routing
from product_ordering.config import API_BASE_PATH, auth_config

__all__ = [
    "contracted_value_create_handler",
    "contracted_value_item_handler",
    "contracted_value_list_handler",
    "routing_create_handler",
    "routing_item_handler",
    "routing_list_handler",
]

#: The Cedar action for rule commands (design D7; threat-model T-1).
_MANAGE_ACTION = "manageIntakeRules"

#: The Cedar resource types (the reference schema's appliesTo).
ROUTING_RESOURCE = "IntakeRoutingRule"
CONTRACTED_VALUE_RESOURCE = "ContractedValueValidationRule"

ROUTING_BASE = f"{API_BASE_PATH}/intakeRoutingRule"
CONTRACTED_VALUE_BASE = f"{API_BASE_PATH}/contractedValueValidationRule"

#: TMF630 identity fields always present under ``fields=`` selection for the
#: rule resources (they carry no ``state``).
_RULE_IDENTITY_FIELDS = ("id", "href", "@type")

#: The ``fields=`` allow-lists (contract › IntakeRuleFields — every attribute
#: of the respective schema; an unknown attribute is rejected with a 400).
_ROUTING_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "condition",
        "targetPath",
        "enabled",
        "priority",
        "conditionVersion",
        "seeded",
        "createdAt",
        "updatedAt",
        "createdBy",
        "updatedBy",
    }
)
_CONTRACTED_VALUE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "orderedValue",
        "contractedValue",
        "comparison",
        "enabled",
        "priority",
        "seeded",
        "createdAt",
        "updatedAt",
        "createdBy",
        "updatedBy",
    }
)

#: The validation-rule selector enums and pairings (contract ›
#: createContractedValueValidationRule).
ORDERED_VALUE_KINDS = frozenset(
    {
        "itemQuantity",
        "itemCharacteristic",
        "requestedStartDate",
        "requestedCompletionDate",
    }
)
CONTRACTED_VALUE_KINDS = frozenset(
    {
        "agreementItemQuantity",
        "agreementItemCharacteristic",
        "agreementPeriodStart",
        "agreementPeriodEnd",
    }
)
#: orderedValue.kind → the only contractedValue.kind it may pair with.
SELECTOR_PAIRINGS: dict[str, str] = {
    "itemQuantity": "agreementItemQuantity",
    "itemCharacteristic": "agreementItemCharacteristic",
    "requestedStartDate": "agreementPeriodStart",
    "requestedCompletionDate": "agreementPeriodEnd",
}
#: The comparison enum (contract › ContractedValueValidationRule).
COMPARISONS = frozenset({"lte", "gte", "eq", "between", "in"})


# --------------------------------------------------------------------------
# Closed Pydantic payloads (contract › *Create / *Patch; T-6)
# --------------------------------------------------------------------------


class RoutingPredicatePayload(BaseModel):
    """One condition predicate (contract › RoutingPredicate — closed)."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    op: str
    value: Any = None


class IntakeRoutingRuleCreate(BaseModel):
    """The closed create payload (contract › IntakeRoutingRuleCreate):
    ``{name, description, condition, targetPath, enabled, priority}`` plus the
    optional identity field ``@type``."""

    model_config = ConfigDict(extra="forbid")

    type: str | None = Field(default=None, alias="@type")
    name: str = Field(min_length=1, max_length=120)
    description: str | None = None
    condition: list[RoutingPredicatePayload] = Field(min_length=1)
    targetPath: str
    enabled: bool = True
    priority: int | None = Field(default=None, ge=0)


class IntakeRoutingRulePatch(BaseModel):
    """The closed merge-patch payload (contract › IntakeRoutingRulePatch):
    the patchable allowlist ``{name, description, condition, targetPath,
    enabled, priority}``; any other key is rejected naming the key."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    condition: list[RoutingPredicatePayload] | None = Field(default=None, min_length=1)
    targetPath: str | None = None
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0)


class ValueSelectorPayload(BaseModel):
    """A selector (contract › OrderedValueSelector / ContractedValueSelector —
    closed)."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    characteristicName: str | None = Field(default=None, min_length=1)


class ContractedValueValidationRuleCreate(BaseModel):
    """The closed create payload (contract ›
    ContractedValueValidationRuleCreate)."""

    model_config = ConfigDict(extra="forbid")

    type: str | None = Field(default=None, alias="@type")
    name: str = Field(min_length=1, max_length=120)
    description: str | None = None
    orderedValue: ValueSelectorPayload
    contractedValue: ValueSelectorPayload
    comparison: str
    enabled: bool = True
    priority: int | None = Field(default=None, ge=0)


class ContractedValueValidationRulePatch(BaseModel):
    """The closed merge-patch payload (contract ›
    ContractedValueValidationRulePatch)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    orderedValue: ValueSelectorPayload | None = None
    contractedValue: ValueSelectorPayload | None = None
    comparison: str | None = None
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0)


# --------------------------------------------------------------------------
# Save-time validation (task 2.2 — every violation a 400 naming the field)
# --------------------------------------------------------------------------


def _invalid(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def _validate_routing_condition(condition: list[RoutingPredicatePayload]) -> None:
    """The condition vocabulary check (ADR-0019 point 4): unknown field, op
    outside the operator set, value type mismatched to field/operator."""
    try:
        routing.validate_condition(
            [{"field": p.field, "op": p.op, "value": p.value} for p in condition]
        )
    except routing.InvalidConditionError as exc:
        raise _invalid(str(exc)) from exc


def _validate_target_path(target_path: str) -> None:
    if target_path not in routing.TARGET_PATHS:
        raise _invalid(
            "Invalid value for 'targetPath': must be 'transactional' or 'agreement'"
        )


def _validate_selectors(
    ordered: ValueSelectorPayload, contracted: ValueSelectorPayload
) -> None:
    """The validation-rule selector checks: kinds outside their enums, an
    invalid pairing, and mismatched/missing ``characteristicName``."""
    if ordered.kind not in ORDERED_VALUE_KINDS:
        raise _invalid(
            f"Invalid value for 'orderedValue.kind': must be one of "
            f"{sorted(ORDERED_VALUE_KINDS)}"
        )
    if contracted.kind not in CONTRACTED_VALUE_KINDS:
        raise _invalid(
            f"Invalid value for 'contractedValue.kind': must be one of "
            f"{sorted(CONTRACTED_VALUE_KINDS)}"
        )
    expected = SELECTOR_PAIRINGS.get(ordered.kind)
    if expected != contracted.kind:
        raise _invalid(
            f"Invalid pairing: orderedValue.kind '{ordered.kind}' pairs with "
            f"contractedValue.kind '{expected}', not '{contracted.kind}'"
        )
    if ordered.kind == "itemCharacteristic":
        if not ordered.characteristicName or not contracted.characteristicName:
            raise _invalid(
                "'characteristicName' is required on both selectors when "
                "comparing item characteristics"
            )
        if ordered.characteristicName != contracted.characteristicName:
            raise _invalid(
                "'characteristicName' mismatch: orderedValue "
                f"'{ordered.characteristicName}' != contractedValue "
                f"'{contracted.characteristicName}'"
            )


def _validate_comparison(comparison: str) -> None:
    if comparison not in COMPARISONS:
        raise _invalid(
            f"Invalid value for 'comparison': must be one of {sorted(COMPARISONS)}"
        )


# --------------------------------------------------------------------------
# Resource mapping
# --------------------------------------------------------------------------


def routing_rule_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map a routing-rule row to its TMF ``IntakeRoutingRule`` body."""
    resource: dict[str, Any] = {
        "id": row["id"],
        "href": f"{ROUTING_BASE}/{row['id']}",
        "@type": ROUTING_RESOURCE,
        "name": row["name"],
        "condition": row["condition"],
        "targetPath": row["target_path"],
        "enabled": row["enabled"],
        "priority": row["priority"],
        "conditionVersion": row["condition_version"],
        "seeded": row["seeded"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if row["description"] is not None:
        resource["description"] = row["description"]
    if row["created_by"] is not None:
        resource["createdBy"] = row["created_by"]
    if row["updated_by"] is not None:
        resource["updatedBy"] = row["updated_by"]
    return resource


def contracted_value_rule_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map a contracted-value-rule row to its TMF
    ``ContractedValueValidationRule`` body."""
    resource: dict[str, Any] = {
        "id": row["id"],
        "href": f"{CONTRACTED_VALUE_BASE}/{row['id']}",
        "@type": CONTRACTED_VALUE_RESOURCE,
        "name": row["name"],
        "orderedValue": row["ordered_value"],
        "contractedValue": row["contracted_value"],
        "comparison": row["comparison"],
        "enabled": row["enabled"],
        "priority": row["priority"],
        "seeded": row["seeded"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if row["description"] is not None:
        resource["description"] = row["description"]
    if row["created_by"] is not None:
        resource["createdBy"] = row["created_by"]
    if row["updated_by"] is not None:
        resource["updatedBy"] = row["updated_by"]
    return resource


def _apply_rule_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a rule collection (post-query —
    the selection never reaches the SQL text)."""
    if fields is None:
        return items
    keep = set(_RULE_IDENTITY_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def _acting_identity() -> str | None:
    """The acting identity stamped on rule writes (repudiation, T-17)."""
    caller = current_caller()
    return caller.subject if caller is not None else None


def _authorize_rule_command(resource: str, resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per rule command (design D7)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=resource,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


# --------------------------------------------------------------------------
# Query filters
# --------------------------------------------------------------------------


def _parse_enabled_filter(request: TmfRequest) -> bool | None:
    """The ``enabled`` filter (exact match); an invalid/empty value is a
    schema violation → 400."""
    raw = request.query.get("enabled")
    if raw is None:
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise _invalid("The enabled filter must be 'true' or 'false'")


def _parse_target_path_filter(request: TmfRequest) -> str | None:
    """The ``targetPath`` filter (routing collection only); an invalid value
    is a schema violation → 400."""
    raw = request.query.get("targetPath")
    if raw is None:
        return None
    if raw not in routing.TARGET_PATHS:
        raise _invalid("The targetPath filter must be 'transactional' or 'agreement'")
    return raw


def _reject_nulls(request: TmfRequest) -> None:
    """A ``null`` in a merge-patch is rejected (no partial-delete semantics)."""
    for key, value in (request.json or {}).items():
        if value is None:
            raise _invalid(f"Field '{key}' cannot be null in a merge-patch")


# --------------------------------------------------------------------------
# Routing-rule handlers
# --------------------------------------------------------------------------


def list_routing_rules(request: TmfRequest) -> TmfResponse:
    """``GET /intakeRoutingRule`` — paginated, filterable, in stored
    evaluation order."""
    offset, limit = orders.parse_paging(request)
    enabled = _parse_enabled_filter(request)
    target_path = _parse_target_path_filter(request)
    fields = orders.parse_fields(request, _ROUTING_FIELDS)
    total, rows = db.transaction(
        lambda conn: repository.list_routing_rules(
            conn, enabled=enabled, target_path=target_path, offset=offset, limit=limit
        ),
        provider=deps.get_provider(),
    )
    items = _apply_rule_fields([routing_rule_to_resource(row) for row in rows], fields)
    return TmfResponse(200, items, headers=orders.page_headers(total, len(items)))


def create_routing_rule(request: TmfRequest) -> TmfResponse:
    """``POST /intakeRoutingRule`` — closed payload + save-time validation +
    ``manageIntakeRules``; ``Idempotency-Key`` required (the gateway)."""
    _authorize_rule_command(ROUTING_RESOURCE)
    if request.json is None:
        raise _invalid("A JSON request body is required")
    if request.json.get("@type") not in (None, ROUTING_RESOURCE):
        raise _invalid("Invalid value for '@type': must be 'IntakeRoutingRule'")
    try:
        body = IntakeRoutingRuleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc
    _validate_routing_condition(body.condition)
    _validate_target_path(body.targetPath)

    def work(conn: Any) -> str:
        priority = (
            body.priority
            if body.priority is not None
            else repository.max_routing_priority(conn) + 1
        )
        return repository.insert_routing_rule(
            conn,
            name=body.name,
            description=body.description,
            condition=[
                {"field": p.field, "op": p.op, "value": p.value} for p in body.condition
            ],
            target_path=body.targetPath,
            enabled=body.enabled,
            priority=priority,
            created_by=_acting_identity(),
        )

    rule_id = db.transaction(work, provider=deps.get_provider())
    row = db.transaction(
        lambda conn: repository.load_routing_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:  # pragma: no cover — the insert committed a row above
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    resource = routing_rule_to_resource(row)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


def get_routing_rule(request: TmfRequest) -> TmfResponse:
    """``GET /intakeRoutingRule/{id}`` — auth-only read."""
    fields = orders.parse_fields(request, _ROUTING_FIELDS)
    rule_id = str(orders.uuid_or_404(orders.path_id(request, "intakeRoutingRule")))
    row = db.transaction(
        lambda conn: repository.load_routing_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200, _apply_rule_fields([routing_rule_to_resource(row)], fields)[0]
    )


def update_routing_rule(request: TmfRequest) -> TmfResponse:
    """``PATCH /intakeRoutingRule/{id}`` — merge-patch on the closed
    allowlist; ``manageIntakeRules``; the same save-time validation as
    creation applies to ``condition`` and ``targetPath``."""
    fields = orders.parse_fields(request, _ROUTING_FIELDS)
    rule_id = str(orders.uuid_or_404(orders.path_id(request, "intakeRoutingRule")))
    _authorize_rule_command(ROUTING_RESOURCE, resource_id=rule_id)

    def work(conn: Any) -> None:
        row = repository.load_routing_rule(conn, rule_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if request.json is None:
            raise _invalid("A JSON request body is required")
        try:
            body = IntakeRoutingRulePatch.model_validate(request.json)
        except ValidationError as exc:
            raise orders.validation_error(exc) from exc
        _reject_nulls(request)
        present = body.model_fields_set
        if "condition" in present and body.condition is not None:
            _validate_routing_condition(body.condition)
        if "targetPath" in present and body.targetPath is not None:
            _validate_target_path(body.targetPath)
        typed: dict[str, Any] = {}
        if "name" in present:
            typed["name"] = body.name
        if "description" in present:
            typed["description"] = body.description
        if "condition" in present and body.condition is not None:
            typed["condition"] = [
                {"field": p.field, "op": p.op, "value": p.value} for p in body.condition
            ]
        if "targetPath" in present and body.targetPath is not None:
            typed["target_path"] = body.targetPath
        if "enabled" in present:
            typed["enabled"] = body.enabled
        if "priority" in present:
            typed["priority"] = body.priority
        repository.update_routing_rule(
            conn, rule_id, typed=typed, updated_by=_acting_identity()
        )

    db.transaction(work, provider=deps.get_provider())
    row = db.transaction(
        lambda conn: repository.load_routing_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:  # pragma: no cover — the transaction loaded it above
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200, _apply_rule_fields([routing_rule_to_resource(row)], fields)[0]
    )


def routing_item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/intakeRoutingRule/{id}`` request by method."""
    method = request.method.upper()
    if method == "GET":
        return get_routing_rule(request)
    if method == "PATCH":
        return update_routing_rule(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# Contracted-value validation rule handlers
# --------------------------------------------------------------------------


def list_contracted_value_rules(request: TmfRequest) -> TmfResponse:
    """``GET /contractedValueValidationRule`` — paginated, filterable, in
    stored evaluation order."""
    offset, limit = orders.parse_paging(request)
    enabled = _parse_enabled_filter(request)
    fields = orders.parse_fields(request, _CONTRACTED_VALUE_FIELDS)
    total, rows = db.transaction(
        lambda conn: repository.list_contracted_value_rules(
            conn, enabled=enabled, offset=offset, limit=limit
        ),
        provider=deps.get_provider(),
    )
    items = _apply_rule_fields(
        [contracted_value_rule_to_resource(row) for row in rows], fields
    )
    return TmfResponse(200, items, headers=orders.page_headers(total, len(items)))


def create_contracted_value_rule(request: TmfRequest) -> TmfResponse:
    """``POST /contractedValueValidationRule`` — closed payload + selector
    validation + ``manageIntakeRules``; ``Idempotency-Key`` required."""
    _authorize_rule_command(CONTRACTED_VALUE_RESOURCE)
    if request.json is None:
        raise _invalid("A JSON request body is required")
    if request.json.get("@type") not in (None, CONTRACTED_VALUE_RESOURCE):
        raise _invalid(
            "Invalid value for '@type': must be 'ContractedValueValidationRule'"
        )
    try:
        body = ContractedValueValidationRuleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc
    _validate_selectors(body.orderedValue, body.contractedValue)
    _validate_comparison(body.comparison)

    def work(conn: Any) -> str:
        priority = (
            body.priority
            if body.priority is not None
            else repository.max_contracted_value_priority(conn) + 1
        )
        return repository.insert_contracted_value_rule(
            conn,
            name=body.name,
            description=body.description,
            ordered_value=body.orderedValue.model_dump(exclude_none=True),
            contracted_value=body.contractedValue.model_dump(exclude_none=True),
            comparison=body.comparison,
            enabled=body.enabled,
            priority=priority,
            created_by=_acting_identity(),
        )

    rule_id = db.transaction(work, provider=deps.get_provider())
    row = db.transaction(
        lambda conn: repository.load_contracted_value_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:  # pragma: no cover
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    resource = contracted_value_rule_to_resource(row)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


def get_contracted_value_rule(request: TmfRequest) -> TmfResponse:
    """``GET /contractedValueValidationRule/{id}`` — auth-only read."""
    fields = orders.parse_fields(request, _CONTRACTED_VALUE_FIELDS)
    rule_id = str(
        orders.uuid_or_404(orders.path_id(request, "contractedValueValidationRule"))
    )
    row = db.transaction(
        lambda conn: repository.load_contracted_value_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200, _apply_rule_fields([contracted_value_rule_to_resource(row)], fields)[0]
    )


def update_contracted_value_rule(request: TmfRequest) -> TmfResponse:
    """``PATCH /contractedValueValidationRule/{id}`` — merge-patch on the
    closed allowlist; the same save-time validation as creation applies."""
    fields = orders.parse_fields(request, _CONTRACTED_VALUE_FIELDS)
    rule_id = str(
        orders.uuid_or_404(orders.path_id(request, "contractedValueValidationRule"))
    )
    _authorize_rule_command(CONTRACTED_VALUE_RESOURCE, resource_id=rule_id)

    def work(conn: Any) -> None:
        row = repository.load_contracted_value_rule(conn, rule_id)
        if row is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if request.json is None:
            raise _invalid("A JSON request body is required")
        try:
            body = ContractedValueValidationRulePatch.model_validate(request.json)
        except ValidationError as exc:
            raise orders.validation_error(exc) from exc
        _reject_nulls(request)
        present = body.model_fields_set
        ordered = body.orderedValue if "orderedValue" in present else None
        contracted = body.contractedValue if "contractedValue" in present else None
        if ordered is not None or contracted is not None:
            if ordered is None or contracted is None:
                raise _invalid(
                    "'orderedValue' and 'contractedValue' must be patched "
                    "together (a rule compares a pair)"
                )
            _validate_selectors(ordered, contracted)
        if "comparison" in present and body.comparison is not None:
            _validate_comparison(body.comparison)
        typed: dict[str, Any] = {}
        if "name" in present:
            typed["name"] = body.name
        if "description" in present:
            typed["description"] = body.description
        if ordered is not None:
            typed["ordered_value"] = ordered.model_dump(exclude_none=True)
        if contracted is not None:
            typed["contracted_value"] = contracted.model_dump(exclude_none=True)
        if "comparison" in present and body.comparison is not None:
            typed["comparison"] = body.comparison
        if "enabled" in present:
            typed["enabled"] = body.enabled
        if "priority" in present:
            typed["priority"] = body.priority
        repository.update_contracted_value_rule(
            conn, rule_id, typed=typed, updated_by=_acting_identity()
        )

    db.transaction(work, provider=deps.get_provider())
    row = db.transaction(
        lambda conn: repository.load_contracted_value_rule(conn, rule_id),
        provider=deps.get_provider(),
    )
    if row is None:  # pragma: no cover
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200, _apply_rule_fields([contracted_value_rule_to_resource(row)], fields)[0]
    )


def contracted_value_item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/contractedValueValidationRule/{id}`` request by
    method."""
    method = request.method.upper()
    if method == "GET":
        return get_contracted_value_rule(request)
    if method == "PATCH":
        return update_contracted_value_rule(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

routing_list_handler = tmf_handler(
    list_routing_rules,
    handler_name="intakeRoutingRule.list",
    auth=auth_config(),
)

routing_create_handler = tmf_handler(
    create_routing_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="intakeRoutingRule.create",
    auth=auth_config(),
)

routing_item_handler = tmf_handler(
    routing_item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="intakeRoutingRule.item",
    auth=auth_config(),
)

contracted_value_list_handler = tmf_handler(
    list_contracted_value_rules,
    handler_name="contractedValueValidationRule.list",
    auth=auth_config(),
)

contracted_value_create_handler = tmf_handler(
    create_contracted_value_rule,
    idempotency=IdempotencySpec(required=True),
    handler_name="contractedValueValidationRule.create",
    auth=auth_config(),
)

contracted_value_item_handler = tmf_handler(
    contracted_value_item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="contractedValueValidationRule.item",
    auth=auth_config(),
)
