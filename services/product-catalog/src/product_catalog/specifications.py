"""The ``productSpecification`` resource handlers (design › Handlers).

Six operations under ``/productSpecification`` (TMF620 v5), dispatched by
:mod:`product_catalog.router`:

- ``list``   — ``GET /productSpecification`` (paginated, filterable);
- ``create`` — ``POST /productSpecification`` (``Idempotency-Key`` required);
- ``item``   — ``GET``/``PATCH``/``DELETE /productSpecification/{id}``;
- ``service_link`` — ``POST /productSpecification/{id}/serviceLink``
  (``Idempotency-Key`` required).

**Authentication** is required-by-default on every handler (``tmf_handler``
with ``auth=AuthConfig(...)``). **Authorization**: every mutation makes one
fail-closed :func:`galaxy_common.policy.authorize` decision
(``manageProductSpecification``) before any work — deny → 403, policy service
unavailable → 503 (never allow). Reads (list/get) make **no Cedar call**
(design › D8 — the catalog is global, no scoping dimension).

**TMF630 conventions**: ``id``/``href``/``@type`` identity, ``offset``/``limit``
paging with ``X-Total-Count``/``X-Result-Count``, ``fields=`` selection (a
post-query projection allow-list — it never reaches the SQL text), ``PATCH``
with ``application/merge-patch+json``, the TMF ``Error`` schema on failures.
"""

from __future__ import annotations

import uuid
from datetime import datetime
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
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_catalog import audit, deps, domain, events, repository
from product_catalog.config import API_BASE_PATH, auth_config

__all__ = [
    "create_handler",
    "item_handler",
    "list_handler",
    "service_link_handler",
]

_MANAGE_ACTION = "manageProductSpecification"
_MANAGE_RESOURCE = "ProductSpecification"

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")

#: Required (non-identity) properties of the ``ProductSpecification`` schema
#: (contract › ProductSpecification.required) — a ``fields=`` selection still
#: returns every one, so the projection can never produce a schema-violating
#: body.
_REQUIRED_FIELDS = (
    "name",
    "lifecycleStatus",
    "version",
    "familyName",
    "archetype",
    "modifiers",
)

#: Declaration fields (task 6.2 — Workflow D): content fields editable only
#: while draft/test and immutable once active/retired.
_DECLARATION_FIELDS = frozenset({"archetype", "modifiers"})
_CONTENT_FIELDS = domain.CONTENT_FIELDS | _DECLARATION_FIELDS

#: The ``fields=`` allow-list: every attribute of the ``ProductSpecification``
#: schema, including the nested ``characteristics`` and ``serviceLinks``
#: members. An unknown attribute is rejected with a TMF 400 (contract › Fields).
_ALLOWED_FIELDS = frozenset(
    {
        # top-level attributes
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "lifecycleStatus",
        "version",
        "familyName",
        "environment",
        "validFrom",
        "validTo",
        "characteristics",
        "serviceLinks",
        "archetype",
        "modifiers",
        "createdAt",
        "updatedAt",
        # nested characteristic members
        "valueType",
        "required",
        "cardinality",
        "constraints",
        "allowedValues",
        "minValue",
        "maxValue",
        "min",
        "max",
        # nested service-link members
        "role",
        "serviceSpecification",
    }
)

#: Contract paging bounds: offset minimum 0; limit minimum 1, maximum 1000.
_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000


# --------------------------------------------------------------------------
# Request helpers (TMF630 conventions)
# --------------------------------------------------------------------------


def path_id(request: TmfRequest, resource_name: str) -> str | None:
    """The ``{id}`` path segment following ``resource_name`` (None if absent)."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == resource_name and index + 1 < len(segments):
            return segments[index + 1]
    return None


def uuid_or_404(value: str | None) -> uuid.UUID:
    """Parse a uuid path id; a malformed id is a 404 (no such resource)."""
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract.

    A schema-violating value is **rejected** with a TMF 400 — there is no
    silent clamping. An **empty** value (``?offset=`` / ``?limit=``) is a
    schema violation (the contract types them as integers with minimums), not
    a silent coercion to the default (rc-4) — consistent with the empty
    ``name``-filter rejection.
    """
    offset_raw = request.query.get("offset")
    if offset_raw is None:
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    limit_raw = request.query.get("limit")
    if limit_raw is None:
        limit = 50
    else:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    if offset < _PAGING_OFFSET_MIN:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    if limit < _PAGING_LIMIT_MIN or limit > _PAGING_LIMIT_MAX:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return offset, limit


def page_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging response headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def parse_fields(request: TmfRequest) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list.

    Returns None when absent. An unknown attribute is rejected with a TMF 400
    naming it (contract › Fields). The selection is a **post-query projection**
    — it never reaches the SQL text.
    """
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - _ALLOWED_FIELDS)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | set(_REQUIRED_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields)[0]


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def spec_to_resource(spec: dict[str, Any], *, include_children: bool) -> dict[str, Any]:
    """Map a repository spec dict to the TMF ``ProductSpecification`` body.

    The internal ``family_key`` slug is not exposed. ``characteristics`` and
    ``serviceLinks`` are included only when the children were loaded (get /
    mutation responses), never on the collection listing.
    """
    body: dict[str, Any] = {
        "id": spec["id"],
        "href": f"{API_BASE_PATH}/productSpecification/{spec['id']}",
        "@type": "ProductSpecification",
        "name": spec["name"],
        "lifecycleStatus": spec["lifecycle_status"],
        "version": spec["version"],
        "familyName": spec["family_name"],
        # environment is always present (defaults dev; immutable after creation).
        "environment": spec.get("environment") or "dev",
    }
    # The archetype/modifier declaration (task 6.2). A legacy row without a
    # declaration (VS-ADV-1) reads without these keys.
    archetype = spec.get("archetype")
    if archetype is not None:
        body["archetype"] = archetype
        body["modifiers"] = spec.get("modifiers", [])
    if spec.get("description") is not None:
        body["description"] = spec["description"]
    # Effective dates: absent = unbounded (omitted from the body when unset).
    valid_from = _iso(spec.get("valid_from"))
    valid_to = _iso(spec.get("valid_to"))
    if valid_from is not None:
        body["validFrom"] = valid_from
    if valid_to is not None:
        body["validTo"] = valid_to
    if include_children:
        body["characteristics"] = spec.get("characteristics", [])
        body["serviceLinks"] = spec.get("service_links", [])
    created_at = _iso(spec.get("created_at"))
    updated_at = _iso(spec.get("updated_at"))
    if created_at is not None:
        body["createdAt"] = created_at
    if updated_at is not None:
        body["updatedAt"] = updated_at
    return body


# --------------------------------------------------------------------------
# Pydantic boundary models (design §3.5 — closed payloads, TM-01)
# --------------------------------------------------------------------------


class ProductSpecificationCreate(BaseModel):
    """The closed create payload (contract › ProductSpecificationCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside ``{name, description, familyName, version, environment,
    validFrom, validTo, archetype, modifiers, characteristics, serviceLinks}``
    — including ``lifecycleStatus`` — is rejected with a TMF 400 naming the
    key.

    ``archetype`` and ``modifiers`` are required (task 6.2 — the declaration is
    validated against the registry after the delivered validation order).
    ``environment`` defaults to ``dev`` (direct authoring is dev-only; naming
    ``test``/``prod`` is a 403 via the dev-only Cedar forbid). ``validFrom``/
    ``validTo`` are the optional effective dates (absent = unbounded); a
    ``validTo`` at or before ``validFrom`` is a 400.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    archetype: str = Field(min_length=1)
    modifiers: list[dict[str, Any]] = Field(min_length=1, max_length=20)
    description: str | None = None
    familyName: str | None = Field(default=None, min_length=1)
    version: int | None = Field(default=None, ge=1)
    environment: Literal["dev", "test", "prod"] = "dev"
    validFrom: datetime | None = None
    validTo: datetime | None = None
    characteristics: list[dict[str, Any]] = Field(default_factory=list)
    serviceLinks: list[dict[str, Any]] = Field(default_factory=list)


class ProductSpecificationUpdate(BaseModel):
    """The closed merge-patch payload (contract › ProductSpecificationUpdate).

    ``extra="forbid"`` against the mutable-field allowlist
    ``{name, description, validFrom, validTo, archetype, modifiers,
    characteristics, serviceLinks, lifecycleStatus}``: any other key — including
    the immutable-after-creation ``familyName``, ``version``, ``environment``,
    ``id``, ``href``, ``createdAt``, ``updatedAt`` — is rejected with a TMF 400
    naming the key, in every lifecycle state. The effective dates and the
    declaration are editable only while the version is ``draft``/``test`` (a
    change on ``active``/``retired`` is a 409).
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1)
    archetype: str | None = Field(default=None, min_length=1)
    modifiers: list[dict[str, Any]] | None = Field(
        default=None, min_length=1, max_length=20
    )
    description: str | None = None
    validFrom: datetime | None = None
    validTo: datetime | None = None
    characteristics: list[dict[str, Any]] | None = None
    serviceLinks: list[dict[str, Any]] | None = None
    lifecycleStatus: str | None = None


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


def _require_body(request: TmfRequest) -> dict[str, Any]:
    """The JSON object body, or a 400 when absent."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    return request.json


def _authorize(resource_id: str | None = None, *, environment: str) -> None:
    """One fail-closed Cedar decision per mutation (design › D8).

    Every authoring evaluation carries ``context.environment`` — the create
    payload's environment, or the read-only pre-read of the stored version's
    environment for patch/serviceLink/delete — so the dev-only ``has``-guarded
    forbid can fire (TM-01). ``require_environment`` makes a call site that
    omits the key fail loudly with a 503 (defense-in-depth).
    """
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        extra_context={"environment": environment},
        require_environment=True,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _preread_environment(spec_id: str) -> str:
    """Read-only pre-read of the stored version's environment (Cedar context).

    An **unknown id returns ``"dev"``** so ``authorize`` passes and the
    transactional load returns 404 — the delivered validation order is
    preserved (the pre-read never reveals existence). Side-effect-free.
    """
    return db.transaction(
        lambda conn: repository.load_spec_environment(conn, spec_id),
        provider=deps.get_provider(),
    )


def _load_spec(request: TmfRequest) -> tuple[str, dict[str, Any]]:
    """Load the path's specification (404 when unknown)."""
    spec_id = str(uuid_or_404(path_id(request, "productSpecification")))
    spec = db.transaction(
        lambda conn: repository.load_specification(conn, spec_id),
        provider=deps.get_provider(),
    )
    if spec is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return spec_id, spec


def _registry_validate_declaration(
    request: TmfRequest,
    archetype: Any,
    modifiers: Any,
    *,
    stale_is_conflict: bool,
) -> list[dict[str, Any]]:
    """Validate a declaration against the registry (at most two bounded GETs).

    The caller's own bearer token, the effective correlation id and the
    ``traceparent`` header are forwarded to :func:`deps.get_service_catalog_client`
    (ADR-0035). The archetype code pattern is checked before any registry call,
    so a malformed code is a 400 naming ``archetype`` with no outbound request.
    Peer failures propagate as the client's fixed 503 ``UpstreamUnavailable``
    naming the archetype and modifier registry. Declaration problems are a 400
    ``InvalidInput`` on create/patch, or a 409 ``StaleDeclaration`` naming the
    item when ``stale_is_conflict`` is set (lifecycle transition revalidation).
    """
    try:
        domain.validate_archetype_code(archetype)
        assert isinstance(archetype, str)
        authorization = request.headers.get("authorization", "")
        correlation = get_correlation()
        correlation_id = correlation.correlation_id if correlation else ""
        traceparent = request.headers.get("traceparent")
        client = deps.get_service_catalog_client()
        archetype_definition = client.get_archetype(
            archetype,
            authorization=authorization,
            correlation_id=correlation_id,
            traceparent=traceparent,
        )
        modifier_definitions: tuple[Any, ...] = ()
        if archetype_definition is not None and archetype_definition.status == "active":
            modifier_definitions = client.list_active_modifiers(
                authorization=authorization,
                correlation_id=correlation_id,
                traceparent=traceparent,
            )
        return domain.validate_declaration(
            archetype,
            modifiers,
            archetype_definition=archetype_definition,
            modifier_definitions=modifier_definitions,
        )
    except TmfApiError as exc:
        if stale_is_conflict and exc.kind == TmfErrorKind.VALIDATION:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StaleDeclaration",
                message=exc.message or "declaration is stale",
            ) from None
        raise


# --------------------------------------------------------------------------
# Read handlers (design §4.2 — auth-only, no Cedar call)
# --------------------------------------------------------------------------


def list_specifications(request: TmfRequest) -> TmfResponse:
    """``GET /productSpecification`` — paginated, filterable collection."""
    offset, limit = parse_paging(request)
    # Contract validation: lifecycleStatus is an enum; an invalid/empty value is
    # a schema violation → 400.
    if "lifecycleStatus" in request.query:
        value = request.query["lifecycleStatus"]
        if value not in domain.LIFECYCLE_STATES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="lifecycleStatus filter must be one of draft, test, active, retired",
            )
    # Contract validation: the name filter declares minLength 1; an empty value
    # (?name=) is a schema violation → 400 (it would otherwise be treated as
    # "no filter" and return a 200 — test-2).
    if "name" in request.query and not request.query["name"]:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="name filter must be a non-empty string",
        )
    # Contract validation: environment is an enum; an invalid/empty value is a
    # schema violation → 400.
    environment = request.query.get("environment")
    if "environment" in request.query and environment not in domain.ENVIRONMENTS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="environment filter must be one of dev, test, prod",
        )
    # Contract validation: the archetype filter is a non-empty archetype code
    # matching the pinned pattern (a schema violation → 400 naming the parameter).
    archetype_filter = request.query.get("archetype")
    if "archetype" in request.query:
        domain.validate_archetype_code(archetype_filter)
    fields = parse_fields(request)
    total, specs = db.transaction(
        lambda conn: repository.list_specifications(
            conn,
            lifecycle_status=request.query.get("lifecycleStatus"),
            name=request.query.get("name"),
            environment=environment,
            archetype=archetype_filter,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [spec_to_resource(spec, include_children=False) for spec in specs], fields
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_specification(request: TmfRequest) -> TmfResponse:
    """``GET /productSpecification/{id}`` — one version with its children."""
    fields = parse_fields(request)
    _spec_id, spec = _load_spec(request)
    return TmfResponse(
        200, apply_fields_one(spec_to_resource(spec, include_children=True), fields)
    )


# --------------------------------------------------------------------------
# Create handler (design §3.2 / §4.3)
# --------------------------------------------------------------------------


def create_specification(request: TmfRequest) -> TmfResponse:
    """``POST /productSpecification`` — create a draft version (idempotent).

    Validation order: parse the closed payload (400) → authorize with the
    payload's ``environment`` (403/503 — the dev-only forbid rejects a non-dev
    environment) → effective-window check (400, stores nothing) → content
    validation (400) → insert.
    """
    body_dict = _require_body(request)
    try:
        body = ProductSpecificationCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    # The create evaluation carries the payload's environment (default dev).
    _authorize(environment=body.environment)

    # Effective-window check (400, stores nothing).
    domain.validate_effective_window(body.validFrom, body.validTo)

    domain.validate_characteristics(body.characteristics)
    domain.validate_service_links(body.serviceLinks)

    # Declaration validation (Workflow D): the registry peer read happens after
    # the delivered validation order and before the write transaction; any
    # problem is a 400 naming the item, any peer failure the fixed 503 naming
    # the archetype and modifier registry, storing nothing.
    normalised_modifiers = _registry_validate_declaration(
        request, body.archetype, body.modifiers, stale_is_conflict=False
    )

    family_name = body.familyName if body.familyName is not None else body.name
    family_key = domain.derive_family_key(family_name)

    actor = audit.actor_for(current_caller())
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> dict[str, Any]:
        spec = repository.create_specification(
            conn,
            family_key=family_key,
            family_name=family_name,
            version=body.version,
            name=body.name,
            description=body.description,
            characteristics=body.characteristics,
            service_links=body.serviceLinks,
            environment=body.environment,
            valid_from=body.validFrom,
            valid_to=body.validTo,
            archetype_code=body.archetype,
            modifiers=normalised_modifiers,
        )
        # Same-transaction audit row (design D8): a rejected/failed create
        # writes nothing — this runs only on the committing path.
        audit.write(
            conn,
            entity_type="productSpecification",
            entity_id=spec["id"],
            action="created",
            actor=actor,
            correlation_id=correlation_id,
            environment=spec["environment"],
            new_values={
                "name": spec["name"],
                "version": spec["version"],
                "environment": spec["environment"],
                "lifecycleStatus": spec["lifecycle_status"],
                "archetype": spec["archetype"],
                "modifiers": spec["modifiers"],
            },
        )
        return spec

    try:
        spec = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation as exc:
        # UNIQUE(family_key, environment, version_number): an explicit-version
        # conflict or a concurrent server-assigned collision. A failed command
        # does not consume its Idempotency-Key (the gateway clears the
        # IN_PROGRESS record), so the client can retry with a fresh max+1.
        version_desc = (
            f"Version {body.version}"
            if body.version is not None
            else "The next version"
        )
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="AlreadyProcessed",
            message=f"{version_desc} already exists for family '{family_key}'",
        ) from exc

    resource = spec_to_resource(spec, include_children=True)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


# --------------------------------------------------------------------------
# Item handlers: GET / PATCH / DELETE (design §3.5 / §3.4)
# --------------------------------------------------------------------------


def update_specification(request: TmfRequest) -> TmfResponse:
    """``PATCH /productSpecification/{id}`` — merge-patch (content + dates + lifecycle).

    Validation order (design › Handlers): **pre-read** (the stored version's
    environment, a read-only context fetch; an unknown id reads ``"dev"``) →
    ``fields=`` (400) → authorize (403/503) → transactional load/guard
    (404/409). The effective dates are editable only while the version is not
    ``active`` (a change on ``active``/``retired`` is a 409); the ``test →
    active`` transition re-checks ``valid_from`` (409 ``NotYetEffective`` naming
    the date, state unchanged, **no event**).
    """
    # Pre-read (context fetch): the stored version's environment for the Cedar
    # context. An unknown id reads "dev" so authorize passes and the load 404s.
    preread_id = str(uuid_or_404(path_id(request, "productSpecification")))
    environment = _preread_environment(preread_id)
    # rc-1/sr-2: validate fields= BEFORE the mutation (the get_specification
    # pattern); sr-1: authorize BEFORE the load (the path id needs no DB read).
    fields = parse_fields(request)
    _authorize(resource_id=preread_id, environment=environment)
    spec_id, spec = _load_spec(request)

    body_dict = _require_body(request)
    try:
        body = ProductSpecificationUpdate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    # Null values are rejected (no partial-delete semantics in this change).
    for key, value in body_dict.items():
        if value is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Field '{key}' cannot be null in a merge-patch",
            )

    present = body.model_fields_set

    # Effective-window check (400, stores nothing): the patch values over the
    # stored ones (an absent bound means unbounded).
    dates_present = present & domain.EFFECTIVE_DATE_FIELDS
    effective_from: datetime | None = spec.get("valid_from")
    effective_to: datetime | None = spec.get("valid_to")
    if dates_present:
        if "validFrom" in present:
            effective_from = body.validFrom
        if "validTo" in present:
            effective_to = body.validTo
        domain.validate_effective_window(effective_from, effective_to)

    # Transition validity (409) — before the content-edit permission check.
    new_status: str | None = None
    if "lifecycleStatus" in present:
        target = domain.validate_transition_target(body.lifecycleStatus)
        domain.validate_lifecycle_transition(spec["lifecycle_status"], target)
        new_status = target

    # Content/date-edit permission (409): content fields AND the effective dates
    # are editable only on draft/test; on active/retired the version is immutable.
    content_present = present & _CONTENT_FIELDS
    if content_present and spec["lifecycle_status"] in ("active", "retired"):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Active versions are immutable; create a new draft version",
        )

    # Content payload validation (400).
    if "characteristics" in present:
        domain.validate_characteristics(body.characteristics or [])
    if "serviceLinks" in present:
        domain.validate_service_links(body.serviceLinks or [])

    # Declaration validation (Workflow D): a patch touching the declaration is
    # validated against the effective declaration (stored + patch, array
    # replaced wholesale) via a registry peer read immediately before the write
    # transaction; a transition to test/active revalidates the stored declaration
    # (stale → 409 StaleDeclaration naming the item). Active/retired immutability
    # returned 409 above; a peer failure is the fixed 503 naming the registry.
    declaration_present = present & _DECLARATION_FIELDS
    validated_modifiers: list[dict[str, Any]] | None = None
    if declaration_present or new_status in ("test", "active"):
        if declaration_present:
            patch_archetype = body.archetype if "archetype" in present else None
            patch_modifiers = body.modifiers if "modifiers" in present else None
            candidate_archetype, candidate_modifiers = domain.apply_declaration_patch(
                stored_archetype=spec.get("archetype"),
                stored_modifiers=spec.get("modifiers", []),
                patch_archetype=patch_archetype,
                patch_modifiers=patch_modifiers,
            )
            validated_modifiers = _registry_validate_declaration(
                request,
                candidate_archetype,
                candidate_modifiers,
                stale_is_conflict=False,
            )
        else:
            validated_modifiers = _registry_validate_declaration(
                request,
                spec.get("archetype"),
                spec.get("modifiers", []),
                stale_is_conflict=True,
            )

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    # Audit diff (design D8): the merge-patch diff computed BEFORE the
    # transaction — top-level keys diffed, arrays compared wholesale. A
    # lifecycle transition records {lifecycleStatus: old/new}.
    audit_action = "lifecycleTransition" if new_status is not None else "updated"
    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}
    if "name" in present:
        old_values["name"] = spec["name"]
        new_values["name"] = body.name
    if "description" in present:
        old_values["description"] = spec.get("description")
        new_values["description"] = body.description
    if "validFrom" in present:
        old_values["validFrom"] = _iso(spec.get("valid_from"))
        new_values["validFrom"] = _iso(body.validFrom)
    if "validTo" in present:
        old_values["validTo"] = _iso(spec.get("valid_to"))
        new_values["validTo"] = _iso(body.validTo)
    if "characteristics" in present:
        old_values["characteristics"] = spec.get("characteristics", [])
        new_values["characteristics"] = body.characteristics
    if "serviceLinks" in present:
        old_values["serviceLinks"] = spec.get("service_links", [])
        new_values["serviceLinks"] = body.serviceLinks
    if "archetype" in present:
        old_values["archetype"] = spec.get("archetype")
        new_values["archetype"] = body.archetype
    if "modifiers" in present:
        old_values["modifiers"] = spec.get("modifiers", [])
        new_values["modifiers"] = validated_modifiers
    if new_status is not None:
        old_values["lifecycleStatus"] = spec["lifecycle_status"]
        new_values["lifecycleStatus"] = new_status
    actor = audit.actor_for(current_caller())

    def work(conn: Any) -> OutboxRow | None:
        outbox_row: OutboxRow | None = None
        if present & {
            "name",
            "description",
            "characteristics",
            "serviceLinks",
            "archetype",
            "modifiers",
        }:
            repository.update_specification_content(
                conn,
                spec_id,
                name=body.name if "name" in present else None,
                description=(body.description if "description" in present else None),
                characteristics=(
                    body.characteristics if "characteristics" in present else None
                ),
                service_links=(
                    body.serviceLinks if "serviceLinks" in present else None
                ),
                archetype_code=(body.archetype if "archetype" in present else None),
                modifiers=(validated_modifiers if "modifiers" in present else None),
            )
        if dates_present:
            repository.update_spec_effective_dates(
                conn, spec_id, effective_from, effective_to
            )
        if new_status is not None:
            # The activation gate (design D6): the test → active transition
            # re-checks valid_from (now() from the database). A future
            # valid_from → 409 NotYetEffective naming the date; state unchanged,
            # NO event (the raise aborts the transaction before any write).
            if new_status == "active":
                blocking = repository.check_activation_gate(conn, spec_id)
                if blocking is not None:
                    raise TmfApiError(
                        TmfErrorKind.STATE_CONFLICT,
                        reason="NotYetEffective",
                        message=(
                            f"Cannot activate: validFrom {blocking.isoformat()} "
                            "has not passed yet"
                        ),
                    )
            repository.update_lifecycle_status(conn, spec_id, new_status)
            # The event carries the post-patch name (a content edit in the same
            # patch wins); version/familyName are immutable. Nulls were already
            # rejected, so a present ``name`` is a non-empty string.
            effective_name = body.name if body.name is not None else str(spec["name"])
            outbox_row = events.write_state_change_event(
                conn,
                spec_id=spec_id,
                name=effective_name,
                version=spec["version"],
                family_name=spec["family_name"],
                new_status=new_status,
                correlation_id=correlation_id,
            )
        # Same-transaction audit row (design D8): a rejected transition raises
        # above (before any write) and writes nothing — this runs only on the
        # committing path.
        audit.write(
            conn,
            entity_type="productSpecification",
            entity_id=spec_id,
            action=audit_action,
            actor=actor,
            correlation_id=correlation_id,
            environment=spec["environment"],
            old_values=old_values,
            new_values=new_values,
        )
        return outbox_row

    outbox_row = db.transaction(work, provider=deps.get_provider())
    if outbox_row is not None:
        # After commit: publish (the 200 is unaffected by a publish failure —
        # the hub sweeper recovers the row).
        events.publish_state_change(outbox_row, provider=deps.get_provider())

    updated = db.transaction(
        lambda conn: repository.load_specification(conn, spec_id),
        provider=deps.get_provider(),
    )
    # rc-2: a concurrent delete between the commit and this reload makes the
    # reload return None — answer 404 rather than raising KeyError → a
    # contained 500 for a mutation that did commit.
    if updated is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200,
        apply_fields_one(spec_to_resource(updated, include_children=True), fields),
    )


def delete_specification(request: TmfRequest) -> TmfResponse:
    """``DELETE /productSpecification/{id}`` — guarded delete (204)."""
    # Pre-read (context fetch) → authorize BEFORE the load (the path id needs no
    # DB read); an unknown id reads "dev" so authorize passes and the load 404s.
    preread_id = str(uuid_or_404(path_id(request, "productSpecification")))
    environment = _preread_environment(preread_id)
    _authorize(resource_id=preread_id, environment=environment)
    spec_id, spec = _load_spec(request)
    actor = audit.actor_for(current_caller())
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> None:
        repository.delete_specification(conn, spec_id)
        # Same-transaction audit row (design D8): a guarded-delete rejection
        # raises above (before any write) and writes nothing.
        audit.write(
            conn,
            entity_type="productSpecification",
            entity_id=spec_id,
            action="deleted",
            actor=actor,
            correlation_id=correlation_id,
            environment=spec["environment"],
            old_values={
                "name": spec["name"],
                "version": spec["version"],
                "lifecycleStatus": spec["lifecycle_status"],
            },
        )

    db.transaction(work, provider=deps.get_provider())
    return TmfResponse(204)


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/productSpecification/{id}`` request by method."""
    method = request.method.upper()
    if method == "GET":
        return get_specification(request)
    if method == "PATCH":
        return update_specification(request)
    if method == "DELETE":
        return delete_specification(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# Service-link handler (design §3.5 / D5)
# --------------------------------------------------------------------------


def add_service_link(request: TmfRequest) -> TmfResponse:
    """``POST /productSpecification/{id}/serviceLink`` — add one link (200).

    Linking is a content edit: on an ``active`` or ``retired`` version it is
    rejected with a 409. Shape validation only in this change (existence
    checking arrives with the service catalog, change 2).
    """
    # Pre-read (context fetch) → fields= → authorize BEFORE the load; an unknown
    # id reads "dev" so authorize passes and the load 404s.
    preread_id = str(uuid_or_404(path_id(request, "productSpecification")))
    environment = _preread_environment(preread_id)
    # rc-1/sr-2: validate fields= BEFORE the mutation (get_specification
    # pattern); sr-1: authorize BEFORE the load (the path id needs no DB read).
    fields = parse_fields(request)
    _authorize(resource_id=preread_id, environment=environment)
    spec_id, spec = _load_spec(request)

    if spec["lifecycle_status"] in ("active", "retired"):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Active versions are immutable; create a new draft version",
        )

    body_dict = _require_body(request)
    domain.validate_service_links([body_dict])

    actor = audit.actor_for(current_caller())
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> None:
        repository.add_service_link(conn, spec_id, body_dict)
        # Same-transaction audit row (design D8): a rejected link (active/
        # retired version, invalid shape) raises above and writes nothing.
        audit.write(
            conn,
            entity_type="productSpecification",
            entity_id=spec_id,
            action="updated",
            actor=actor,
            correlation_id=correlation_id,
            environment=spec["environment"],
            new_values={"serviceLinks": [body_dict]},
            context={"operation": "serviceLinkAdded"},
        )

    db.transaction(work, provider=deps.get_provider())
    updated = db.transaction(
        lambda conn: repository.load_specification(conn, spec_id),
        provider=deps.get_provider(),
    )
    # rc-2: a concurrent delete between the commit and this reload makes the
    # reload return None — answer 404 rather than a KeyError → contained 500.
    if updated is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(
        200,
        apply_fields_one(spec_to_resource(updated, include_children=True), fields),
    )


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_specifications,
    handler_name="productSpecification.list",
    auth=auth_config(),
)

create_handler = tmf_handler(
    create_specification,
    idempotency=IdempotencySpec(required=True),
    handler_name="productSpecification.create",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="productSpecification.item",
    auth=auth_config(),
)

service_link_handler = tmf_handler(
    add_service_link,
    idempotency=IdempotencySpec(required=True),
    handler_name="productSpecification.serviceLink",
    auth=auth_config(),
)
