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
from typing import Any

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

from product_catalog import deps, domain, events, repository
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
_REQUIRED_FIELDS = ("name", "lifecycleStatus", "version", "familyName")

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
        "characteristics",
        "serviceLinks",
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
    }
    if spec.get("description") is not None:
        body["description"] = spec["description"]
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
    any key outside ``{name, description, familyName, version,
    characteristics, serviceLinks}`` — including ``lifecycleStatus`` — is
    rejected with a TMF 400 naming the key.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    description: str | None = None
    familyName: str | None = Field(default=None, min_length=1)
    version: int | None = Field(default=None, ge=1)
    characteristics: list[dict[str, Any]] = Field(default_factory=list)
    serviceLinks: list[dict[str, Any]] = Field(default_factory=list)


class ProductSpecificationUpdate(BaseModel):
    """The closed merge-patch payload (contract › ProductSpecificationUpdate).

    ``extra="forbid"`` against the mutable-field allowlist
    ``{name, description, characteristics, serviceLinks, lifecycleStatus}``:
    any other key — including the immutable-after-creation ``familyName``,
    ``version``, ``id``, ``href``, ``createdAt``, ``updatedAt`` — is rejected
    with a TMF 400 naming the key, in every lifecycle state.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1)
    description: str | None = None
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


def _authorize(resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per mutation (design › D8)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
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
    fields = parse_fields(request)
    total, specs = db.transaction(
        lambda conn: repository.list_specifications(
            conn,
            lifecycle_status=request.query.get("lifecycleStatus"),
            name=request.query.get("name"),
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
    """``POST /productSpecification`` — create a draft version (idempotent)."""
    _authorize()
    body_dict = _require_body(request)
    try:
        body = ProductSpecificationCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    domain.validate_characteristics(body.characteristics)
    domain.validate_service_links(body.serviceLinks)

    family_name = body.familyName if body.familyName is not None else body.name
    family_key = domain.derive_family_key(family_name)

    try:
        spec = db.transaction(
            lambda conn: repository.create_specification(
                conn,
                family_key=family_key,
                family_name=family_name,
                version=body.version,
                name=body.name,
                description=body.description,
                characteristics=body.characteristics,
                service_links=body.serviceLinks,
            ),
            provider=deps.get_provider(),
        )
    except psycopg.errors.UniqueViolation as exc:
        # UNIQUE(family_key, version_number): an explicit-version conflict or a
        # concurrent server-assigned collision. A failed command does not
        # consume its Idempotency-Key (the gateway clears the IN_PROGRESS
        # record), so the client can retry with a fresh max+1.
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
    """``PATCH /productSpecification/{id}`` — merge-patch (content + lifecycle).

    Validation order (design §3.5): load (404) → unknown-key check (400) →
    null-value check (400) → transition validity (409) → content-edit
    permission (409) → content payload validation (400) → apply. The
    unknown-key check runs **before** the state-based 409s.
    """
    # rc-1/sr-2: validate fields= BEFORE the mutation, so an invalid selection
    # is rejected with a 400 without the change being applied (the
    # get_specification pattern).
    fields = parse_fields(request)
    # sr-1: authorize BEFORE the load (the path id needs no DB read) — design
    # §4 "authorize before any work"; closes the enumeration-oracle path.
    _authorize(resource_id=path_id(request, "productSpecification"))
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

    # Transition validity (409) — before the content-edit permission check.
    new_status: str | None = None
    if "lifecycleStatus" in present:
        target = domain.validate_transition_target(body.lifecycleStatus)
        domain.validate_lifecycle_transition(spec["lifecycle_status"], target)
        new_status = target

    # Content-edit permission (409): content fields are editable only on
    # draft/test; on active/retired the version is immutable.
    content_present = present & domain.CONTENT_FIELDS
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

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> OutboxRow | None:
        outbox_row: OutboxRow | None = None
        if content_present:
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
            )
        if new_status is not None:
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
    # sr-1: authorize BEFORE the load (the path id needs no DB read).
    _authorize(resource_id=path_id(request, "productSpecification"))
    spec_id, _spec = _load_spec(request)
    db.transaction(
        lambda conn: repository.delete_specification(conn, spec_id),
        provider=deps.get_provider(),
    )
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
    # rc-1/sr-2: validate fields= BEFORE the mutation (get_specification
    # pattern); sr-1: authorize BEFORE the load (the path id needs no DB read).
    fields = parse_fields(request)
    _authorize(resource_id=path_id(request, "productSpecification"))
    spec_id, spec = _load_spec(request)

    if spec["lifecycle_status"] in ("active", "retired"):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Active versions are immutable; create a new draft version",
        )

    body_dict = _require_body(request)
    domain.validate_service_links([body_dict])

    db.transaction(
        lambda conn: repository.add_service_link(conn, spec_id, body_dict),
        provider=deps.get_provider(),
    )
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
