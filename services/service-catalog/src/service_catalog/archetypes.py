"""The ``archetype`` resource handlers (add-archetype-registry task 5.4).

Workflows A and B (archetype side) of ``design.md`` › Detailed design ›
Workflows, dispatched by :mod:`service_catalog.router` in task 5.7:

- ``list_archetypes`` — ``GET /archetype`` (paging, ``status``/``code`` exact
  filters, ``fields=`` projection; auth-only, no Cedar call);
- ``create_archetype`` — ``POST /archetype`` (required ``Idempotency-Key``,
  fail-closed Cedar ``manageArchetypeRegistry``, closed ``ArchetypeCreate``,
  rules 4a-4g, one OCC-retried transaction writing the definition + variants +
  audit + outbox event);
- ``get_archetype`` / ``patch_archetype`` — ``GET``/``PATCH /archetype/{id}``
  (merge-patch content and retirement, guarded peer read for guarded fields
  and retirement, single OCC-retried transaction, audit and retirement event).

**Authorization.** Every mutation makes one fail-closed Cedar decision for
``manageArchetypeRegistry`` (resource type ``ArchetypeRegistryResource``)
before any load, parse or validation (deny → 403, policy service unavailable →
503 ``PolicyServiceUnavailable``). Reads are authentication-only.

**Write-skew serialization (F-1).** Every write transaction upserts the shared
``service_catalog_registry_guard`` row (key ``archetype-registry``) first and
re-validates the candidate against freshly loaded local state inside the
OCC-retried body. The peer read (active product specifications, all
environments) happens **outside** the write transaction, immediately before
it, and only when the patch touches a guarded field or retires; a peer failure
fails closed as 503 ``UpstreamUnavailable`` naming product-catalog with
nothing stored, audited or published. Content-only edits skip the peer read.

**Governance integrity.** ``active → retired`` only; no DELETE route or
statement; one event per create or retirement (outbox row in the same
transaction, published after commit with publish failures absorbed); zero
events and zero audit rows on content edits, no-ops and rejections. Audit rows
carry ``environment = 'dev'`` (definitions are environment-less).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol, cast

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
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import new_correlation_id
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from service_catalog import (
    audit,
    deps,
    events,
    registry_repository,
    registry_validation,
    repository,
    web,
)
from service_catalog.common import (
    canonical_uuid,
    invalid_input,
    not_found,
    state_conflict,
)
from service_catalog.config import API_BASE_PATH, auth_config
from service_catalog.product_catalog_client import ProductSpecView

__all__ = [
    "ArchetypeCreate",
    "ArchetypeUpdate",
    "archetype_to_resource",
    "create_handler",
    "item_handler",
    "list_handler",
]

logger = logging.getLogger(__name__)

_MANAGE_ACTION = "manageArchetypeRegistry"
_MANAGE_RESOURCE = "ArchetypeRegistryResource"
_STATUSES = ("active", "retired")
_CODE_PATTERN = r"^[a-z][a-z0-9-]{0,63}$"
_CODE_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")
_MODIFIER_CODE_PATTERN = r"^[a-z][A-Za-z0-9]{0,63}$"
_MODIFIER_CODE_RE = re.compile(r"[a-z][A-Za-z0-9]{0,63}")

#: Contract-required members kept by a ``fields=`` projection.
_REQUIRED_FIELDS = (
    "code",
    "name",
    "status",
    "pattern",
    "ponrMilestone",
    "applicableModifiers",
)

#: The ``fields=`` allow-list (contract › ArchetypeFields).
_ALLOWED_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "code",
        "name",
        "description",
        "status",
        "pattern",
        "ponrMilestone",
        "applicableModifiers",
        "patternVariants",
        "createdAt",
        "updatedAt",
    }
)

#: Patch fields that trigger the peer read and local revalidation.
_GUARDED_FIELDS = frozenset(
    {"applicableModifiers", "ponrMilestone", "pattern", "patternVariants"}
)


# --------------------------------------------------------------------------
# Closed Pydantic boundary models (threat-model T-1)
# --------------------------------------------------------------------------


class PatternRefInput(BaseModel):
    """Closed ``PatternRef`` reference (``id`` required; read-only members tolerated)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    href: str | None = Field(default=None, max_length=2048)
    type: Literal["FulfillmentPatternRef"] | None = Field(default=None, alias="@type")


class ModifierConditionInput(BaseModel):
    """One conjunctive ``modifier``/``value`` pair of a variant condition."""

    model_config = ConfigDict(extra="forbid")

    modifier: str = Field(pattern=_MODIFIER_CODE_PATTERN)
    value: str = Field(min_length=1, max_length=128)


class ArchetypeVariantInput(BaseModel):
    """One modifier-conditioned pattern variant."""

    model_config = ConfigDict(extra="forbid")

    condition: list[ModifierConditionInput] = Field(min_length=1, max_length=20)
    pattern: PatternRefInput
    ponrMilestone: str | None = Field(default=None, min_length=1, max_length=200)


def _check_modifier_codes(value: list[str]) -> None:
    if len(set(value)) != len(value):
        raise ValueError("applicableModifiers must contain unique modifier codes")
    for code in value:
        if _MODIFIER_CODE_RE.fullmatch(code) is None:
            raise ValueError(
                f"applicableModifiers code '{code}' must match {_MODIFIER_CODE_PATTERN}"
            )


class ArchetypeCreate(BaseModel):
    """Closed create payload (contract › ArchetypeCreate).

    ``extra="forbid"`` rejects every key outside the allow-list (including
    ``status``, ``id``, ``href``, ``created_by`` and timestamps) with a 400
    naming the key. Nulls are rejected by the handler before validation.
    """

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64, pattern=_CODE_PATTERN)
    name: str = Field(min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=2000)
    pattern: PatternRefInput
    ponrMilestone: str = Field(min_length=1, max_length=200)
    applicableModifiers: list[str] = Field(min_length=1, max_length=20)
    patternVariants: list[ArchetypeVariantInput] | None = None

    @field_validator("applicableModifiers")
    @classmethod
    def _validate_applicable(cls, value: list[str]) -> list[str]:
        _check_modifier_codes(value)
        return value

    @field_validator("patternVariants")
    @classmethod
    def _validate_variants(
        cls, value: list[ArchetypeVariantInput] | None
    ) -> list[ArchetypeVariantInput] | None:
        if value is not None and len(value) > 20:
            raise ValueError("patternVariants must contain at most 20 entries")
        return value


class ArchetypeUpdate(BaseModel):
    """Closed merge-patch payload (contract › ArchetypeUpdate).

    The allow-list is ``{name, description, pattern, ponrMilestone,
    applicableModifiers, patternVariants, status}``; ``code`` is checked by the
    handler before validation with the dedicated immutable-field message.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=2000)
    pattern: PatternRefInput | None = None
    ponrMilestone: str | None = Field(default=None, min_length=1, max_length=200)
    applicableModifiers: list[str] | None = None
    patternVariants: list[ArchetypeVariantInput] | None = None
    status: Literal["active", "retired"] | None = None

    @field_validator("applicableModifiers")
    @classmethod
    def _validate_applicable(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not 1 <= len(value) <= 20:
            raise ValueError(
                "applicableModifiers must contain between 1 and 20 modifier codes"
            )
        _check_modifier_codes(value)
        return value

    @field_validator("patternVariants")
    @classmethod
    def _validate_variants(
        cls, value: list[ArchetypeVariantInput] | None
    ) -> list[ArchetypeVariantInput] | None:
        if value is not None and len(value) > 20:
            raise ValueError("patternVariants must contain at most 20 entries")
        return value


# --------------------------------------------------------------------------
# Request helpers
# --------------------------------------------------------------------------


def _reject_nulls(value: Any, path: str = "") -> None:
    """Reject a JSON ``null`` anywhere in the payload, naming the field path."""
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            if item is None:
                raise invalid_input(f"Field '{child}' cannot be null")
            _reject_nulls(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = f"{path}[{index}]"
            if item is None:
                raise invalid_input(f"Field '{child}' cannot be null")
            _reject_nulls(item, child)


def _validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic error to a TMF 400 naming the offending key/field."""
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            return invalid_input(f"Unknown field '{loc[-1]}' is not allowed")
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


def _authorize(resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per mutation (definitions are environment-less)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    return web.correlation_id() or new_correlation_id()


class _ActiveSpecsPort(Protocol):
    """The product-catalog guard read the handler needs from the peer seam."""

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


def _fetch_active_specs(
    request: TmfRequest, archetype_code: str
) -> tuple[ProductSpecView, ...]:
    """Peer read of active product specifications (all environments), bounded
    and fail closed; runs outside the write transaction."""
    client = cast(_ActiveSpecsPort, deps.get_catalog())
    try:
        return client.list_active_product_specs(
            archetype=archetype_code,
            authorization=web.bearer(request),
            correlation_id=_correlation_id(),
            traceparent=request.headers.get("traceparent"),
        )
    except TmfApiError as exc:
        if (
            exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
            and exc.reason == "UpstreamUnavailable"
        ):
            raise
        raise _product_catalog_unavailable() from None
    except Exception as exc:  # noqa: BLE001 - any peer failure fails closed
        logger.warning(
            "product-catalog guard read failed",
            extra={"failure": type(exc).__name__},
        )
        raise _product_catalog_unavailable() from None


# --------------------------------------------------------------------------
# Row → resource mapping
# --------------------------------------------------------------------------


def _pattern_ref(pattern_id: str) -> dict[str, Any]:
    return {
        "id": pattern_id,
        "href": f"{API_BASE_PATH}/fulfillmentPattern/{pattern_id}",
        "@type": "FulfillmentPatternRef",
    }


def _variant_resource(variant: Mapping[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "condition": [
            {"modifier": pair.get("modifier"), "value": pair.get("value")}
            for pair in (variant.get("condition") or [])
            if isinstance(pair, Mapping)
        ],
        "pattern": _pattern_ref(str(variant.get("pattern_id", ""))),
    }
    override = variant.get("ponr_milestone_override")
    if isinstance(override, str):
        body["ponrMilestone"] = override
    return body


def archetype_to_resource(archetype: Mapping[str, Any]) -> dict[str, Any]:
    """Map an internal archetype row to the TMF ``Archetype`` body."""
    body: dict[str, Any] = {
        "id": archetype["id"],
        "code": archetype["code"],
        "name": archetype["name"],
        "status": archetype["status"],
        "pattern": _pattern_ref(str(archetype["pattern_id"])),
        "ponrMilestone": archetype["ponr_milestone"],
        "applicableModifiers": list(archetype.get("applicable_modifiers") or []),
    }
    if archetype.get("description") is not None:
        body["description"] = archetype["description"]
    variants = archetype.get("variants") or []
    if variants:
        body["patternVariants"] = [
            _variant_resource(variant)
            for variant in variants
            if isinstance(variant, Mapping)
        ]
    for source, target in (("created_at", "createdAt"), ("updated_at", "updatedAt")):
        value = archetype.get(source)
        if value is not None:
            body[target] = str(value)
    return web.with_identity(body, "archetype", "Archetype")


# --------------------------------------------------------------------------
# Candidate helpers
# --------------------------------------------------------------------------


def _variant_rows_from_models(
    models: Sequence[ArchetypeVariantInput] | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for variant in models or []:
        raw_pattern_id = variant.pattern.id
        rows.append(
            {
                "pattern_id": canonical_uuid(raw_pattern_id) or raw_pattern_id,
                "ponr_milestone_override": variant.ponrMilestone,
                "condition": [
                    {"modifier": pair.modifier, "value": pair.value}
                    for pair in variant.condition
                ],
            }
        )
    return rows


def _stored_variant_rows(archetype: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for variant in archetype.get("variants") or []:
        if not isinstance(variant, Mapping):
            continue
        rows.append(
            {
                "pattern_id": str(variant.get("pattern_id", "")),
                "ponr_milestone_override": variant.get("ponr_milestone_override"),
                "condition": [
                    dict(pair)
                    for pair in (variant.get("condition") or [])
                    if isinstance(pair, Mapping)
                ],
            }
        )
    return rows


def _variant_signature(
    variants: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, str | None, tuple[tuple[str, str], ...]], ...]:
    return tuple(
        (
            str(variant.get("pattern_id", "")),
            variant.get("ponr_milestone_override")
            if isinstance(variant.get("ponr_milestone_override"), str)
            else None,
            tuple(
                (str(pair.get("modifier")), str(pair.get("value")))
                for pair in (variant.get("condition") or [])
                if isinstance(pair, Mapping)
            ),
        )
        for variant in variants
    )


def _variant_audit(variant: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "condition": [
            {"modifier": pair.get("modifier"), "value": pair.get("value")}
            for pair in (variant.get("condition") or [])
            if isinstance(pair, Mapping)
        ],
        "pattern": str(variant.get("pattern_id", "")),
    }
    override = variant.get("ponr_milestone_override")
    if isinstance(override, str):
        out["ponrMilestone"] = override
    return out


def _audit_definition(archetype: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "code": archetype["code"],
        "name": archetype["name"],
        "status": archetype["status"],
        "pattern": str(archetype["pattern_id"]),
        "ponrMilestone": archetype["ponr_milestone"],
        "applicableModifiers": list(archetype.get("applicable_modifiers") or []),
    }
    if archetype.get("description") is not None:
        values["description"] = archetype["description"]
    variants = _stored_variant_rows(archetype)
    if variants:
        values["patternVariants"] = [_variant_audit(v) for v in variants]
    return values


def _load_patterns_for_candidate(
    conn: Executor, candidate: Mapping[str, Any]
) -> dict[str, Any]:
    """Load the base and variant patterns referenced by a candidate.

    Non-UUID pattern ids map to ``None`` so validation rejects them with a 400
    naming the pattern without issuing a malformed UUID query.
    """
    patterns: dict[str, Any] = {}
    raw_ids = [str(candidate.get("pattern_id", ""))]
    raw_variants = candidate.get("variants")
    if isinstance(raw_variants, list):
        for variant in raw_variants:
            if isinstance(variant, Mapping):
                raw_ids.append(str(variant.get("pattern_id", "")))
    for raw in raw_ids:
        if raw in patterns:
            continue
        canonical = canonical_uuid(raw)
        patterns[raw] = (
            repository.load_pattern(conn, canonical) if canonical is not None else None
        )
    return patterns


def _load_modifiers(conn: Executor, codes: Sequence[str]) -> dict[str, Any]:
    return {
        str(code): registry_repository.load_modifier_by_code(conn, str(code))
        for code in codes
    }


# --------------------------------------------------------------------------
# List handler (auth-only read; no Cedar call)
# --------------------------------------------------------------------------


def list_archetypes(request: TmfRequest) -> TmfResponse:
    """``GET /archetype`` — paginated, filterable collection (retired readable)."""
    offset, limit = web.parse_paging(request)
    if "status" in request.query and request.query["status"] not in _STATUSES:
        raise invalid_input("status filter must be one of active, retired")
    code = request.query.get("code")
    if "code" in request.query:
        if not code:
            raise invalid_input("code filter must be a non-empty string")
        if len(code) > 64:
            raise invalid_input("code filter must be at most 64 characters")
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    total, items = db.transaction(
        lambda conn: registry_repository.list_archetypes(
            conn,
            status=request.query.get("status"),
            code=code,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = web.project(
        [archetype_to_resource(archetype) for archetype in items],
        fields,
        _REQUIRED_FIELDS,
    )
    return TmfResponse(200, bodies, headers=web.page_headers(total, len(bodies)))


# --------------------------------------------------------------------------
# Create handler (Workflow A)
# --------------------------------------------------------------------------


def create_archetype(request: TmfRequest) -> TmfResponse:
    """``POST /archetype`` — create an ``active`` archetype (idempotent, role-gated)."""
    # Fail-closed Cedar before any work.
    _authorize()
    body_dict = web.require_body(request)
    _reject_nulls(body_dict)
    try:
        body = ArchetypeCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    caller = current_caller()
    created_by = caller.subject if caller is not None else ""
    correlation_id = _correlation_id()
    archetype_id = str(uuid.uuid4())
    variant_rows = _variant_rows_from_models(body.patternVariants)
    base_pattern_id = canonical_uuid(body.pattern.id) or body.pattern.id
    candidate: dict[str, Any] = {
        "code": body.code,
        "status": "active",
        "pattern_id": base_pattern_id,
        "ponr_milestone": body.ponrMilestone,
        "applicable_modifiers": list(body.applicableModifiers),
        "variants": variant_rows,
    }

    def work(conn: Executor) -> tuple[dict[str, Any], OutboxRow]:
        # The shared guard upsert is the first statement of the OCC-retried
        # transaction body (F-1 write-skew serializer).
        registry_repository.upsert_registry_guard(
            conn, registry_repository.REGISTRY_GUARD_KEY
        )
        existing = registry_repository.load_archetype_by_code(conn, body.code)
        if existing is not None:
            raise state_conflict(
                f"Archetype with code '{body.code}' already exists (id {existing['id']})"
            )
        patterns_map = _load_patterns_for_candidate(conn, candidate)
        modifiers_map = _load_modifiers(conn, candidate["applicable_modifiers"])
        other_refs = registry_repository.active_archetype_pattern_refs(conn)
        registry_validation.validate_archetype_candidate(
            candidate,
            patterns=patterns_map,
            modifiers=modifiers_map,
            other_active_pattern_refs=other_refs,
        )
        created = registry_repository.insert_archetype(
            conn,
            archetype_id=archetype_id,
            code=body.code,
            name=body.name,
            description=body.description,
            pattern_id=base_pattern_id,
            ponr_milestone=body.ponrMilestone,
            applicable_modifiers=list(body.applicableModifiers),
            created_by=created_by,
            variants=variant_rows,
        )
        audit.write(
            conn,
            entity_type="archetype",
            entity_id=archetype_id,
            action="created",
            actor=audit.current_actor(),
            correlation_id=correlation_id,
            environment="dev",
            new_values=_audit_definition(created),
        )
        outbox = events.write_archetype_state_change_event(
            conn,
            archetype_id=archetype_id,
            code=body.code,
            status="active",
            correlation_id=correlation_id,
            name=body.name,
        )
        return created, outbox

    try:
        created, outbox_row = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The UNIQUE(code) constraint is the arbiter (repository maps it too).
        raise state_conflict(
            f"Archetype with code '{body.code}' already exists"
        ) from None

    # Post-commit publish; a publish failure is absorbed by the sweeper path.
    events.publish_archetype_state_change_event(outbox_row)
    resource = archetype_to_resource(created)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


# --------------------------------------------------------------------------
# Item handlers: GET / PATCH (no DELETE route exists)
# --------------------------------------------------------------------------


def get_archetype(request: TmfRequest) -> TmfResponse:
    """``GET /archetype/{id}`` — one definition (retired readable; auth-only)."""
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    archetype_id = web.require_uuid_id(request, "archetype")
    archetype = db.transaction(
        lambda conn: registry_repository.load_archetype(conn, archetype_id),
        provider=deps.get_provider(),
    )
    if archetype is None:
        raise not_found()
    return TmfResponse(
        200,
        web.project([archetype_to_resource(archetype)], fields, _REQUIRED_FIELDS)[0],
    )


def patch_archetype(request: TmfRequest) -> TmfResponse:
    """``PATCH /archetype/{id}`` — merge-patch content edits and retirement."""
    # Detection order (design › Workflow B): fields → Cedar → UUID → body.
    fields = web.parse_fields(request, _ALLOWED_FIELDS)
    _authorize(resource_id=web.path_id(request, "archetype"))
    archetype_id = web.require_uuid_id(request, "archetype")
    body_dict = web.require_body(request)
    _reject_nulls(body_dict)
    if "code" in body_dict:
        raise invalid_input(
            "Archetype field 'code' is immutable; allowed patch keys: "
            "name, description, pattern, ponrMilestone, applicableModifiers, "
            "patternVariants, status"
        )
    try:
        body = ArchetypeUpdate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    present = body.model_fields_set
    requested_status = body.status if "status" in present else None

    # Pre-flight read-only transaction (not authoritative; re-derived below).
    def preflight(conn: Executor) -> tuple[dict[str, Any], bool]:
        current = registry_repository.load_archetype(conn, archetype_id)
        if current is None:
            raise not_found()
        retiring = registry_validation.evaluate_status_change(
            str(current["status"]),
            requested_status,
            kind="Archetype",
            code=str(current["code"]),
        )
        return current, retiring

    current, retiring = db.transaction(preflight, provider=deps.get_provider())

    guarded_fields = present & _GUARDED_FIELDS
    active_specs: tuple[ProductSpecView, ...] = ()
    if retiring or guarded_fields:
        # Peer read strictly outside the write transaction, fail closed.
        active_specs = _fetch_active_specs(request, str(current["code"]))

    correlation_id = _correlation_id()

    def work(conn: Executor) -> tuple[dict[str, Any], OutboxRow | None]:
        registry_repository.upsert_registry_guard(
            conn, registry_repository.REGISTRY_GUARD_KEY
        )
        now = registry_repository.load_archetype(conn, archetype_id)
        if now is None:
            raise not_found()
        retiring_now = registry_validation.evaluate_status_change(
            str(now["status"]),
            requested_status,
            kind="Archetype",
            code=str(now["code"]),
        )

        eff_name = (
            str(body.name)
            if "name" in present and body.name is not None
            else str(now["name"])
        )
        eff_description = (
            body.description if "description" in present else now.get("description")
        )
        raw_pattern_id = (
            body.pattern.id
            if "pattern" in present and body.pattern is not None
            else str(now["pattern_id"])
        )
        eff_pattern_id = canonical_uuid(raw_pattern_id) or raw_pattern_id
        eff_milestone = (
            str(body.ponrMilestone)
            if "ponrMilestone" in present and body.ponrMilestone is not None
            else str(now["ponr_milestone"])
        )
        eff_modifiers = (
            list(body.applicableModifiers)
            if "applicableModifiers" in present and body.applicableModifiers is not None
            else list(now.get("applicable_modifiers") or [])
        )
        eff_variants = (
            _variant_rows_from_models(body.patternVariants)
            if "patternVariants" in present
            else _stored_variant_rows(now)
        )
        candidate: dict[str, Any] = {
            "code": str(now["code"]),
            "status": "retired" if retiring_now else str(now["status"]),
            "pattern_id": eff_pattern_id,
            "ponr_milestone": eff_milestone,
            "applicable_modifiers": eff_modifiers,
            "variants": eff_variants,
        }

        revalidate_local = bool(guarded_fields)
        modifiers_map: dict[str, Any] = {}
        if revalidate_local:
            patterns_map = _load_patterns_for_candidate(conn, candidate)
            modifiers_map = _load_modifiers(conn, eff_modifiers)
            other_refs = registry_repository.active_archetype_pattern_refs(
                conn, exclude_archetype_id=archetype_id
            )
            registry_validation.validate_archetype_candidate(
                candidate,
                patterns=patterns_map,
                modifiers=modifiers_map,
                other_active_pattern_refs=other_refs,
            )
        elif retiring_now and active_specs:
            modifiers_map = _load_modifiers(conn, eff_modifiers)
        if active_specs:
            registry_validation.validate_archetype_candidate_declarations(
                candidate, active_specs, modifier_definitions=modifiers_map
            )

        old_values: dict[str, Any] = {}
        new_values: dict[str, Any] = {}
        if eff_name != now["name"]:
            old_values["name"] = now["name"]
            new_values["name"] = eff_name
        if eff_description != now.get("description"):
            old_values["description"] = now.get("description")
            new_values["description"] = eff_description
        if eff_pattern_id != now["pattern_id"]:
            old_values["pattern"] = now["pattern_id"]
            new_values["pattern"] = eff_pattern_id
        if eff_milestone != now["ponr_milestone"]:
            old_values["ponrMilestone"] = now["ponr_milestone"]
            new_values["ponrMilestone"] = eff_milestone
        current_modifiers = list(now.get("applicable_modifiers") or [])
        if eff_modifiers != current_modifiers:
            old_values["applicableModifiers"] = current_modifiers
            new_values["applicableModifiers"] = eff_modifiers
        current_variants = _stored_variant_rows(now)
        variants_changed = "patternVariants" in present and _variant_signature(
            eff_variants
        ) != _variant_signature(current_variants)
        if variants_changed:
            old_values["patternVariants"] = [
                _variant_audit(variant) for variant in current_variants
            ]
            new_values["patternVariants"] = [
                _variant_audit(variant) for variant in eff_variants
            ]
        has_changes = bool(old_values or new_values)

        outbox_row: OutboxRow | None = None
        retired_here = False
        if has_changes or retiring_now:
            if has_changes:
                registry_repository.update_archetype_content(
                    conn,
                    archetype_id,
                    name=eff_name,
                    description=(
                        eff_description if isinstance(eff_description, str) else None
                    ),
                    pattern_id=eff_pattern_id,
                    ponr_milestone=eff_milestone,
                    applicable_modifiers=eff_modifiers,
                )
                if variants_changed:
                    registry_repository.replace_archetype_variants(
                        conn, archetype_id, eff_variants
                    )
            if retiring_now:
                retired_here = (
                    registry_repository.retire_archetype(conn, archetype_id) == 1
                )
            audit_old = dict(old_values)
            audit_new = dict(new_values)
            audit_action = "updated"
            if retired_here:
                audit_old["lifecycleStatus"] = now["status"]
                audit_new["lifecycleStatus"] = "retired"
                audit_action = "lifecycleTransition"
            if retired_here or has_changes:
                audit.write(
                    conn,
                    entity_type="archetype",
                    entity_id=archetype_id,
                    action=audit_action,
                    actor=audit.current_actor(),
                    correlation_id=correlation_id,
                    environment="dev",
                    old_values=audit_old,
                    new_values=audit_new,
                )
            if retired_here:
                outbox_row = events.write_archetype_state_change_event(
                    conn,
                    archetype_id=archetype_id,
                    code=str(now["code"]),
                    status="retired",
                    correlation_id=correlation_id,
                    name=eff_name,
                )
        updated = registry_repository.load_archetype(conn, archetype_id)
        if updated is None:
            raise not_found()
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    if outbox_row is not None:
        # Post-commit publish only on retirement; failures absorbed.
        events.publish_archetype_state_change_event(outbox_row)
    resource = archetype_to_resource(updated)
    return TmfResponse(200, web.project([resource], fields, _REQUIRED_FIELDS)[0])


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/archetype/{id}`` request by method (GET/PATCH only)."""
    method = request.method.upper()
    if method == "GET":
        return get_archetype(request)
    if method == "PATCH":
        return patch_archetype(request)
    raise not_found()


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_archetypes,
    handler_name="archetype.list",
    auth=auth_config(),
)

create_handler = tmf_handler(
    create_archetype,
    idempotency=IdempotencySpec(required=True),
    handler_name="archetype.create",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="archetype.item",
    auth=auth_config(),
)
