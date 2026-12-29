"""The ``modifier`` definition handlers (add-archetype-registry task 5.5).

Workflows A/B modifier side (design › Workflows; › Handlers; › Error model):
four operations under ``/modifier`` (Galaxy extension, TMF630-style),
dispatched by :mod:`service_catalog.router` (routes registered by task 5.7):

- ``list``   — ``GET /modifier`` (paginated; ``status``/``code`` filters,
  ``fields=`` projection);
- ``create`` — ``POST /modifier`` (``Idempotency-Key`` required; closed
  ``oneOf`` enumerated/integer payload; one audit row + one outbox
  ``ModifierStateChangeEvent``);
- ``get``    — ``GET /modifier/{id}``;
- ``patch``  — ``PATCH /modifier/{id}`` (merge-patch: content edits, value-domain
  edits and retirement; **no DELETE route exists** — retire-never-delete is
  structural, ADR-0034 decision 6).

**Authentication** is required-by-default on every handler (``tmf_handler``
with ``auth=auth_config()``). **Authorization**: every mutation makes one
fail-closed :func:`galaxy_common.policy.authorize` decision
(``manageArchetypeRegistry``, resource ``ArchetypeRegistryResource``) **before
any load or validation** — deny → 403, policy service unavailable → 503
``PolicyServiceUnavailable`` (never allow). Reads (list/get) make **no Cedar
call** (design › D7).

**Write-skew serialization (F-1).** Every write transaction first upserts the
shared ``service_catalog_registry_guard`` row
(:func:`registry_repository.upsert_registry_guard`, key
``archetype-registry``) inside the OCC-retried transaction body, then re-loads
fresh local state and re-validates the candidate there; a lost guard-row race
retries the whole body and returns the clean 400/409 naming the winner.

**Peer guard (D3/ADR-0035).** Content-only edits (``name``, ``description``,
``effect``) skip the product-catalog read. Value-domain edits
(``allowedValues``, ``minimum``, ``maximum``) and retirement call
``ProductCatalogClient.list_active_product_specs(archetype=None, ...)``
**outside** the write transaction, forwarding the caller's own bearer token and
correlation headers; any failure is a fail-closed ``503 UpstreamUnavailable``
naming product-catalog with nothing stored, audited or published.

**Validation order.** Patch: ``fields=`` → authorize → canonical UUID (404) →
null values → immutable ``code``/``valueType`` → closed allow-list → pre-flight
read-only transaction (404, candidate domain 400, status rules 409) → peer read
when triggered → single write transaction (guard upsert, fresh load, candidate,
local guards, candidate-vs-active-declarations 409, write + audit + optional
outbox).

**Governance integrity.** Definitions move only ``active → retired``; no
reactivation (409); content edits are audited with prior/new values; exactly one
``ModifierStateChangeEvent`` per create or retirement and zero on content edits
or rejections; there is **no DELETE statement** in this module.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, Protocol, cast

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
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import new_correlation_id
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from service_catalog import audit, deps, events, web
from service_catalog import registry_repository as reg
from service_catalog import registry_validation as reg_validation
from service_catalog.common import Doc, invalid_input, not_found
from service_catalog.config import auth_config
from service_catalog.product_catalog_client import ProductSpecView

__all__ = [
    "create_handler",
    "item_handler",
    "list_handler",
    "modifier_to_resource",
]

logger = logging.getLogger(__name__)

#: The fail-closed Cedar action and resource type for registry mutations (D7).
_MANAGE_ACTION = "manageArchetypeRegistry"
_MANAGE_RESOURCE = "ArchetypeRegistryResource"

#: The definition statuses (the DDL CHECK set; the contract enums mirror it).
_STATUSES: tuple[str, ...] = ("active", "retired")

#: Registry definitions are environment-less reference data; audit rows carry
#: ``environment = 'dev'`` (design › Data model).
_AUDIT_ENVIRONMENT = "dev"

#: Contract modifier ``code`` pattern (camelCase, immutable after creation).
_CODE_PATTERN = r"^[a-z][A-Za-z0-9]{0,63}$"
_CODE_MAX_LENGTH = 64

#: Domain bounds (contract › Modifier/ModifierCreate).
_MAX_ALLOWED_VALUES = 50
_ALLOWED_VALUE_MAX_LENGTH = 64

#: Optional description bound.
_DESCRIPTION_MAX_LENGTH = 2000

#: Required (non-identity) properties of the ``Modifier`` schema — a ``fields=``
#: selection always returns these (contract › ModifierFields). The conditional
#: value-domain members (``allowedValues`` for enumerated; ``minimum`` and
#: ``maximum`` for integer) are added per item so the projection can never
#: produce a schema-violating body.
_REQUIRED_FIELDS = ("code", "name", "effect", "valueType", "status")

#: The ``fields=`` allow-list (contract › ModifierFields): every top-level
#: attribute of the ``Modifier`` schema. Nested names are rejected (top-level
#: only) with a TMF 400.
_ALLOWED_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "description",
        "effect",
        "valueType",
        "allowedValues",
        "minimum",
        "maximum",
        "status",
        "createdAt",
        "updatedAt",
    }
)

#: The content-editable fields (skip the peer read).
_CONTENT_FIELDS = frozenset({"name", "description", "effect"})

#: The value-domain fields (trigger the peer read).
_DOMAIN_FIELDS = frozenset({"allowedValues", "minimum", "maximum"})

#: The patch allow-list (contract › ModifierUpdate, closed).
_PATCH_ALLOWED = (
    "name",
    "description",
    "effect",
    "allowedValues",
    "minimum",
    "maximum",
    "status",
)

#: Bound on one allowed value string (contract › ModifierUpdate.items).
AllowedValue = Annotated[
    str,
    Field(min_length=1, max_length=_ALLOWED_VALUE_MAX_LENGTH),
]


# --------------------------------------------------------------------------
# Closed Pydantic boundary models (threat-model T-1)
# --------------------------------------------------------------------------


class _ModifierCreateBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(min_length=1, max_length=_CODE_MAX_LENGTH, pattern=_CODE_PATTERN)
    name: str = Field(min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=_DESCRIPTION_MAX_LENGTH)
    effect: str = Field(min_length=1, max_length=2000)


class EnumeratedModifierCreate(_ModifierCreateBase):
    """Closed enumerated create payload (``additionalProperties: false``)."""

    valueType: Literal["enumerated"]
    allowedValues: list[AllowedValue]


class IntegerModifierCreate(_ModifierCreateBase):
    """Closed integer create payload (``additionalProperties: false``)."""

    valueType: Literal["integer"]
    minimum: int
    maximum: int


class ModifierUpdate(BaseModel):
    """Closed merge-patch allow-list (contract › ModifierUpdate).

    ``code`` and ``valueType`` are not in the allow-list (reported with the
    dedicated immutable message before this model validates); ``null`` values
    are rejected by the handler before this model. ``allowedValues`` replaces
    the list wholesale (enumerated only); ``minimum``/``maximum`` combine with
    the stored other bound (integer only).
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=_DESCRIPTION_MAX_LENGTH)
    effect: str | None = Field(default=None, min_length=1, max_length=2000)
    allowedValues: list[AllowedValue] | None = None
    minimum: int | None = None
    maximum: int | None = None
    status: str | None = None


@dataclass(frozen=True)
class _CreateInput:
    code: str
    name: str
    description: str | None
    effect: str
    value_type: str
    allowed_values: tuple[str, ...]
    minimum: int | None
    maximum: int | None


# --------------------------------------------------------------------------
# Request helpers
# --------------------------------------------------------------------------


def _validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender."""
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


def _reject_nulls(body_dict: dict[str, Any], *, merge_patch: bool) -> None:
    suffix = " in a merge-patch" if merge_patch else ""
    for key, value in body_dict.items():
        if value is None:
            raise invalid_input(f"Field '{key}' cannot be null{suffix}")


def _assert_allowed_values(values: Sequence[str]) -> None:
    if not values:
        raise invalid_input("allowedValues must be a non-empty list of unique values")
    if len(values) > _MAX_ALLOWED_VALUES:
        raise invalid_input(
            f"allowedValues must contain at most {_MAX_ALLOWED_VALUES} unique values"
        )
    if len(set(values)) != len(values):
        raise invalid_input("allowedValues must be a non-empty list of unique values")


def _assert_bounds(code: str, minimum: int | None, maximum: int | None) -> None:
    if minimum is None or maximum is None:
        raise invalid_input(
            f"Modifier '{code}' requires both minimum and maximum for an integer domain"
        )
    if minimum > maximum:
        raise invalid_input(
            f"Modifier '{code}' bounds minimum {minimum} maximum {maximum} are "
            "invalid (minimum must not exceed maximum)"
        )


def _parse_create(body_dict: dict[str, Any]) -> _CreateInput:
    value_type = body_dict.get("valueType")
    if value_type == "enumerated":
        try:
            enum_model = EnumeratedModifierCreate.model_validate(body_dict)
        except ValidationError as exc:
            raise _validation_error(exc) from exc
        _assert_allowed_values(enum_model.allowedValues)
        return _CreateInput(
            code=enum_model.code,
            name=enum_model.name,
            description=enum_model.description,
            effect=enum_model.effect,
            value_type="enumerated",
            allowed_values=tuple(enum_model.allowedValues),
            minimum=None,
            maximum=None,
        )
    if value_type == "integer":
        try:
            int_model = IntegerModifierCreate.model_validate(body_dict)
        except ValidationError as exc:
            raise _validation_error(exc) from exc
        _assert_bounds(int_model.code, int_model.minimum, int_model.maximum)
        return _CreateInput(
            code=int_model.code,
            name=int_model.name,
            description=int_model.description,
            effect=int_model.effect,
            value_type="integer",
            allowed_values=(),
            minimum=int_model.minimum,
            maximum=int_model.maximum,
        )
    if value_type is None:
        raise invalid_input("Invalid value for 'valueType': Field required")
    raise invalid_input(
        "Invalid value for 'valueType': valueType must be 'enumerated' or 'integer'"
    )


def _text_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _candidate_modifier(stored: Doc, body: ModifierUpdate) -> Doc:
    """Apply the patch in memory to the loaded row; validate the effective domain.

    Runs in both the pre-flight read and the authoritative write transaction
    (design › Workflow B steps 2/4c). An enumerated definition only carries
    ``allowedValue``; an integer one combines the patched bound with the stored
    other bound. Domain shape mismatches and invalid bounds raise 400 naming the
    field (nothing stored).
    """
    present = body.model_fields_set
    code = str(stored["code"])
    value_type = str(stored["value_type"])
    candidate = dict(stored)
    candidate["name"] = (
        body.name
        if "name" in present and body.name is not None
        else str(stored["name"])
    )
    candidate["description"] = (
        body.description if "description" in present else stored.get("description")
    )
    candidate["effect"] = (
        body.effect
        if "effect" in present and body.effect is not None
        else str(stored["effect"])
    )

    if value_type == "enumerated":
        if "minimum" in present or "maximum" in present:
            field_name = "minimum" if "minimum" in present else "maximum"
            raise invalid_input(
                f"Modifier '{code}' is enumerated; '{field_name}' is not valid for it"
            )
        if "allowedValues" in present:
            assert body.allowedValues is not None
            allowed = list(body.allowedValues)
            _assert_allowed_values(allowed)
        else:
            allowed = _text_list(stored.get("allowed_values"))
        candidate["allowed_values"] = allowed
        candidate["minimum"] = None
        candidate["maximum"] = None
    elif value_type == "integer":
        if "allowedValues" in present:
            raise invalid_input(
                f"Modifier '{code}' is integer; 'allowedValues' is not valid for it"
            )
        stored_min = stored.get("minimum")
        stored_max = stored.get("maximum")
        minimum = body.minimum if "minimum" in present else stored_min
        maximum = body.maximum if "maximum" in present else stored_max
        if not isinstance(minimum, int) or isinstance(minimum, bool):
            minimum = None
        if not isinstance(maximum, int) or isinstance(maximum, bool):
            maximum = None
        _assert_bounds(code, minimum, maximum)
        candidate["minimum"] = minimum
        candidate["maximum"] = maximum
        candidate["allowed_values"] = []
    else:
        raise invalid_input(
            f"Modifier '{code}' has unsupported valueType '{value_type}'"
        )

    if "status" in present:
        assert body.status is not None
        candidate["status"] = body.status
    return candidate


# --------------------------------------------------------------------------
# Row → resource mapping and fields projection
# --------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def modifier_to_resource(modifier: Doc) -> Doc:
    """Map a stored modifier row to the TMF ``Modifier`` body."""
    body: Doc = {
        "id": modifier["id"],
        "code": modifier["code"],
        "name": modifier["name"],
        "effect": modifier["effect"],
        "valueType": modifier["value_type"],
        "status": modifier["status"],
    }
    if modifier.get("description") is not None:
        body["description"] = modifier["description"]
    if modifier["value_type"] == "enumerated":
        body["allowedValues"] = _text_list(modifier.get("allowed_values"))
    else:
        body["minimum"] = modifier.get("minimum")
        body["maximum"] = modifier.get("maximum")
    created_at = _iso(modifier.get("created_at"))
    updated_at = _iso(modifier.get("updated_at"))
    if created_at is not None:
        body["createdAt"] = created_at
    if updated_at is not None:
        body["updatedAt"] = updated_at
    return web.with_identity(body, "modifier", "Modifier")


def _required_for(item: Doc) -> tuple[str, ...]:
    if item.get("valueType") == "enumerated":
        return (*_REQUIRED_FIELDS, "allowedValues")
    return (*_REQUIRED_FIELDS, "minimum", "maximum")


def _project(items: list[Doc], fields: set[str] | None) -> list[Doc]:
    """``fields=`` projection (post-query; identity + required members kept)."""
    if fields is None:
        return items
    return [web.project([item], fields, _required_for(item))[0] for item in items]


def _audit_values(modifier: Doc) -> Doc:
    """The audited definition snapshot (camelCase, API-shaped)."""
    values: Doc = {
        "code": modifier["code"],
        "name": modifier["name"],
        "description": modifier.get("description"),
        "effect": modifier["effect"],
        "valueType": modifier["value_type"],
        "status": modifier["status"],
    }
    if modifier["value_type"] == "enumerated":
        values["allowedValues"] = _text_list(modifier.get("allowed_values"))
    else:
        values["minimum"] = modifier.get("minimum")
        values["maximum"] = modifier.get("maximum")
    return values


def _changed_fields(stored: Doc, candidate: Doc, retired_here: bool) -> tuple[Doc, Doc]:
    """Only the changed fields' prior/new values for the patch audit row."""
    old: Doc = {}
    new: Doc = {}
    for key in ("name", "description", "effect"):
        if stored.get(key) != candidate.get(key):
            old[key] = stored.get(key)
            new[key] = candidate.get(key)
    if stored.get("value_type") == "enumerated":
        stored_allowed = _text_list(stored.get("allowed_values"))
        candidate_allowed = _text_list(candidate.get("allowed_values"))
        if stored_allowed != candidate_allowed:
            old["allowedValues"] = stored_allowed
            new["allowedValues"] = candidate_allowed
    elif stored.get("value_type") == "integer":
        if stored.get("minimum") != candidate.get("minimum"):
            old["minimum"] = stored.get("minimum")
            new["minimum"] = candidate.get("minimum")
        if stored.get("maximum") != candidate.get("maximum"):
            old["maximum"] = stored.get("maximum")
            new["maximum"] = candidate.get("maximum")
    if retired_here:
        old["status"] = stored.get("status")
        new["status"] = "retired"
    return old, new


# --------------------------------------------------------------------------
# Authorization, correlation and peer read
# --------------------------------------------------------------------------


def _authorize(resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per mutation (D7; fail closed)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    return web.correlation_id() or new_correlation_id()


class _ActiveSpecReader(Protocol):
    def list_active_product_specs(
        self,
        *,
        archetype: str | None,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ProductSpecView, ...]: ...


def _product_catalog_unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="product-catalog is unavailable",
    )


def _fetch_active_specs(request: TmfRequest) -> tuple[ProductSpecView, ...]:
    """Read active product-specification declarations across every environment.

    Called **outside** the OCC-retried write transaction (one bounded paged
    collection read; the client raises a fail-closed 503 on any failure and
    never returns a partial list). The caller's own bearer token is forwarded
    verbatim and never logged.
    """
    reader = cast(_ActiveSpecReader, deps.get_catalog())
    try:
        return reader.list_active_product_specs(
            archetype=None,
            authorization=web.bearer(request),
            correlation_id=web.correlation_id(),
            traceparent=request.headers.get("traceparent"),
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE:
            raise
        logger.warning(
            "product-catalog guard read failed",
            extra={"error_type": type(exc).__name__},
        )
        raise _product_catalog_unavailable() from None
    except Exception as exc:  # noqa: BLE001 - any failure fails closed
        logger.warning(
            "product-catalog guard read failed",
            extra={"error_type": type(exc).__name__},
        )
        raise _product_catalog_unavailable() from None


def _load_declaration_context(
    conn: Executor, active_specs: Sequence[ProductSpecView]
) -> tuple[dict[str, Doc | None], dict[str, Doc | None]]:
    """Load the archetype/modifier definitions needed to evaluate declarations."""
    archetype_defs: dict[str, Doc | None] = {}
    modifier_codes: set[str] = set()
    for spec in active_specs:
        archetype_code = spec.archetype
        if not isinstance(archetype_code, str) or not archetype_code:
            continue
        if archetype_code not in archetype_defs:
            archetype_defs[archetype_code] = reg.load_archetype_by_code(
                conn, archetype_code
            )
        archetype = archetype_defs[archetype_code]
        if archetype is not None:
            for code in _text_list(archetype.get("applicable_modifiers")):
                modifier_codes.add(code)
        for declaration in spec.modifiers:
            modifier = declaration.modifier
            if isinstance(modifier, str) and modifier:
                modifier_codes.add(modifier)
    modifier_defs: dict[str, Doc | None] = {
        code: reg.load_modifier_by_code(conn, code) for code in sorted(modifier_codes)
    }
    return archetype_defs, modifier_defs


# --------------------------------------------------------------------------
# Read handlers (auth-only, no Cedar call — D7)
# --------------------------------------------------------------------------


def list_modifiers(request: TmfRequest) -> TmfResponse:
    """``GET /modifier`` — paginated, filterable collection."""
    offset, limit = web.parse_paging(request)
    status: str | None = None
    if "status" in request.query:
        status = request.query["status"]
        if status not in _STATUSES:
            raise invalid_input("status filter must be one of active, retired")
    code: str | None = None
    if "code" in request.query:
        code = request.query["code"]
        if not code or len(code) > _CODE_MAX_LENGTH:
            raise invalid_input(
                "code filter must be a non-empty string of at most 64 characters"
            )
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    total, rows = db.transaction(
        lambda conn: reg.list_modifiers(
            conn,
            status=status,
            code=code,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = _project([modifier_to_resource(row) for row in rows], fields)
    # X-Total-Count is the FILTERED total (contract › listModifier).
    return TmfResponse(200, items, headers=web.page_headers(total, len(items)))


def get_modifier(request: TmfRequest) -> TmfResponse:
    """``GET /modifier/{id}`` — one definition (retired definitions readable)."""
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    modifier_id = web.require_uuid_id(request, "modifier")
    modifier = db.transaction(
        lambda conn: reg.load_modifier(conn, modifier_id),
        provider=deps.get_provider(),
    )
    if modifier is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _project([modifier_to_resource(modifier)], fields)[0])


# --------------------------------------------------------------------------
# Create handler (Workflow A, modifier side)
# --------------------------------------------------------------------------


def create_modifier(request: TmfRequest) -> TmfResponse:
    """``POST /modifier`` — create a definition (idempotent, role-gated)."""
    # Authorize BEFORE any parse, load or validation (fail-closed Cedar).
    _authorize()
    body_dict = web.require_body(request)
    _reject_nulls(body_dict, merge_patch=False)
    create = _parse_create(body_dict)

    caller = current_caller()
    created_by = caller.subject if caller is not None else ""
    correlation_id = _correlation_id()
    modifier_id = str(uuid.uuid4())

    def work(conn: Executor) -> tuple[Doc, OutboxRow]:
        # The shared guard row is upserted FIRST inside the OCC-retried
        # transaction body (F-1 write-skew serializer).
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
        modifier = reg.insert_modifier(
            conn,
            modifier_id=modifier_id,
            code=create.code,
            name=create.name,
            description=create.description,
            effect=create.effect,
            value_type=create.value_type,
            minimum=create.minimum,
            maximum=create.maximum,
            allowed_values=create.allowed_values,
            created_by=created_by,
        )
        audit.write(
            conn,
            entity_type="modifier",
            entity_id=modifier_id,
            action="created",
            actor=audit.current_actor(),
            correlation_id=correlation_id,
            environment=_AUDIT_ENVIRONMENT,
            new_values=_audit_values(modifier),
        )
        outbox_row = events.write_modifier_state_change_event(
            conn,
            modifier_id=modifier_id,
            code=str(modifier["code"]),
            name=str(modifier["name"]),
            status="active",
            correlation_id=correlation_id,
        )
        return modifier, outbox_row

    modifier, outbox_row = db.transaction(work, provider=deps.get_provider())
    # Post-commit publish only on create; failures are absorbed by the helper
    # (the hub sweeper recovers the row and the 201 is unaffected).
    events.publish_modifier_state_change_event(outbox_row)
    resource = modifier_to_resource(modifier)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


# --------------------------------------------------------------------------
# Patch handler (Workflow B, modifier side)
# --------------------------------------------------------------------------


def _preload_work(conn: Executor, modifier_id: str, body: ModifierUpdate) -> bool:
    """Non-authoritative pre-flight read (re-derived inside the write txn).

    Loads the definition (404 if absent), validates the effective domain
    (payload-validity 400 precedes state rules) and evaluates the status
    transition — returning ``True`` only for ``active → retired``.
    """
    stored = reg.load_modifier(conn, modifier_id)
    if stored is None:
        raise not_found()
    _candidate_modifier(stored, body)
    requested = body.status if "status" in body.model_fields_set else None
    return reg_validation.evaluate_status_change(
        str(stored["status"]),
        requested,
        kind="Modifier",
        code=str(stored["code"]),
    )


def _patch_work(
    conn: Executor,
    modifier_id: str,
    body: ModifierUpdate,
    active_specs: tuple[ProductSpecView, ...],
    peer_triggered: bool,
    correlation_id: str,
) -> tuple[Doc, OutboxRow | None]:
    """The OCC-retried write transaction body (design › Workflow B step 4)."""
    # a. The shared guard row is upserted FIRST (F-1 serializer).
    reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
    # b. Fresh load + state re-check inside the transaction.
    stored = reg.load_modifier(conn, modifier_id)
    if stored is None:
        raise not_found()
    code = str(stored["code"])
    candidate = _candidate_modifier(stored, body)
    present = body.model_fields_set
    requested = body.status if "status" in present else None
    retired = reg_validation.evaluate_status_change(
        str(stored["status"]), requested, kind="Modifier", code=code
    )
    # d. Local guards (fresh local reads inside the transaction).
    if retired:
        reg_validation.validate_modifier_retirement(
            code, reg.active_archetypes_applying_modifier(conn, code)
        )
    if "allowedValues" in present and candidate.get("value_type") == "enumerated":
        reg_validation.validate_modifier_allowed_values_edit(
            code,
            _text_list(candidate.get("allowed_values")),
            reg.active_archetype_conditions_for_modifier(conn, code),
        )
    # e. Active product-specification declarations fetched before the
    # transaction (only when the peer read was triggered by a guarded change).
    domain_present = bool(present & _DOMAIN_FIELDS)
    if peer_triggered and (retired or domain_present) and active_specs:
        archetype_defs, modifier_defs = _load_declaration_context(conn, active_specs)
        reg_validation.validate_modifier_candidate_declarations(
            candidate,
            active_specs,
            archetype_definitions=archetype_defs,
            modifier_definitions=modifier_defs,
        )
    # f. Content/domain edit, guarded retirement, audit and optional outbox.
    if present & (_CONTENT_FIELDS | _DOMAIN_FIELDS):
        reg.update_modifier_content(
            conn,
            modifier_id,
            name=str(candidate["name"]),
            description=candidate.get("description"),
            effect=str(candidate["effect"]),
            minimum=candidate.get("minimum"),
            maximum=candidate.get("maximum"),
            allowed_values=_text_list(candidate.get("allowed_values")),
        )
    outbox_row: OutboxRow | None = None
    retired_here = False
    if retired:
        retired_here = reg.retire_modifier(conn, modifier_id) == 1
        if retired_here:
            outbox_row = events.write_modifier_state_change_event(
                conn,
                modifier_id=modifier_id,
                code=code,
                name=str(candidate["name"]),
                status="retired",
                correlation_id=correlation_id,
            )
    old_values, new_values = _changed_fields(stored, candidate, retired_here)
    if old_values or new_values:
        audit.write(
            conn,
            entity_type="modifier",
            entity_id=modifier_id,
            action="lifecycleTransition" if retired_here else "updated",
            actor=audit.current_actor(),
            correlation_id=correlation_id,
            environment=_AUDIT_ENVIRONMENT,
            old_values=old_values,
            new_values=new_values,
        )
    updated = reg.load_modifier(conn, modifier_id) or {}
    return updated, outbox_row


def patch_modifier(request: TmfRequest) -> TmfResponse:
    """``PATCH /modifier/{id}`` — merge-patch (content, domain, retirement)."""
    # rc-1: validate fields= before the mutation.
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    # sr-1: authorize before any load.
    _authorize(resource_id=web.path_id(request, "modifier"))
    modifier_id = web.require_uuid_id(request, "modifier")

    body_dict = web.require_body(request)
    # (1) null values (no partial-delete semantics) — names the key.
    _reject_nulls(body_dict, merge_patch=True)
    # (2) immutable fields — dedicated message naming the offending key(s).
    offending = [key for key in ("code", "valueType") if key in body_dict]
    if offending:
        quoted = ", ".join(f"'{key}'" for key in offending)
        raise invalid_input(
            f"Modifier field immutable: {quoted}; allowed patch keys: "
            + ", ".join(_PATCH_ALLOWED)
        )
    try:
        body = ModifierUpdate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    present = body.model_fields_set
    # Payload validity precedes state evaluation.
    if "status" in present:
        assert body.status is not None
        if body.status not in _STATUSES:
            raise invalid_input("Modifier status must be 'active' or 'retired'")
    if "allowedValues" in present:
        assert body.allowedValues is not None
        _assert_allowed_values(list(body.allowedValues))

    # Pre-flight read-only transaction (not authoritative): 404 + domain 400 +
    # state rules (retired → active 409; same-status no-op).
    retired = db.transaction(
        lambda conn: _preload_work(conn, modifier_id, body),
        provider=deps.get_provider(),
    )
    domain_present = bool(present & _DOMAIN_FIELDS)
    peer_triggered = retired or domain_present
    active_specs: tuple[ProductSpecView, ...] = ()
    if peer_triggered:
        # Peer read OUTSIDE the OCC-retried write transaction; any failure is a
        # fail-closed 503 naming product-catalog with nothing stored.
        active_specs = _fetch_active_specs(request)

    correlation_id = _correlation_id()
    updated, outbox_row = db.transaction(
        lambda conn: _patch_work(
            conn,
            modifier_id,
            body,
            active_specs,
            peer_triggered,
            correlation_id,
        ),
        provider=deps.get_provider(),
    )
    if outbox_row is not None:
        # Post-commit publish only for a retirement; failures are absorbed.
        events.publish_modifier_state_change_event(outbox_row)
    resource = modifier_to_resource(updated)
    return TmfResponse(200, _project([resource], fields)[0])


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/modifier/{id}`` request by method.

    Only GET and PATCH exist — **no DELETE route** (retire-never-delete is
    structural, ADR-0034 decision 6); any other method is the delivered TMF 404.
    """
    method = request.method.upper()
    if method == "GET":
        return get_modifier(request)
    if method == "PATCH":
        return patch_modifier(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_modifiers,
    handler_name="modifier.list",
    auth=auth_config(),
)

create_handler = tmf_handler(
    create_modifier,
    idempotency=IdempotencySpec(required=True),
    handler_name="modifier.create",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="modifier.item",
    auth=auth_config(),
)
