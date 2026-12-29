"""The ``referenceData`` resource handlers (add-reference-data-management).

Four operations under ``/referenceData`` (Galaxy extension, TMF630-style),
dispatched by :mod:`product_catalog.router`:

- ``list``   — ``GET /referenceData`` (paginated; ``type``/``status`` filters);
- ``create`` — ``POST /referenceData`` (``Idempotency-Key`` required);
- ``item``   — ``GET``/``PATCH /referenceData/{id}`` (merge-patch incl.
  retirement; **no DELETE route exists** — retire-never-delete is structural,
  ADR-0021 decision 2).

**Authentication** is required-by-default on every handler (``tmf_handler``
with ``auth=auth_config()``). **Authorization**: every mutation makes one
fail-closed :func:`galaxy_common.policy.authorize` decision
(``manageReferenceData``) **before any work** — deny → 403, policy service
unavailable → 503 (never allow). Reads (list/get) make **no Cedar call**
(design › D5 — there is no scoping dimension on catalog data).

**Validation order (pinned, design › Handlers).** Create: authorize → closed
Pydantic parse (unknown keys incl. ``status`` → 400 naming the key; F-2
bounds; F-3 code charset) → fixed-type check → catch-all validator on
``code`` then ``name`` (shared py-common module, threat-model F-1) → one DSQL
transaction (INSERT + outbox row; ``23505`` → 409 naming the existing entry).
Patch: authorize → ``null`` values → immutable ``type``/``code`` → closed
allow-list → catch-all ``name`` → load (404) → status rules (409) / guarded
retirement (``WHERE status = 'active'`` + outbox row, same transaction) /
content edit (no event). Payload validity precedes state evaluation.

**SQL**: every statement uses ``%s`` placeholders — values are parameters,
never interpolated (AGENTS.md §8.4). Statements that interpolate identifiers
compose through the validated ``galaxy_common.db`` helpers (``select_from`` /
``count_from``; design §E.1(a)/(b), ADR-0033), and the collection filters
(``type``/``status``) are fixed condition literals handed to the composers.
There is **no DELETE statement anywhere in this module** (threat-model T-4):
entries are retired, never deleted.
"""

from __future__ import annotations

import json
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
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor, count_from, select_from
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.policy import authorize
from galaxy_common.reference_data import (
    assert_entry_values_ok,
    assert_value_ok,
    next_status,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from product_catalog import deps, events
from product_catalog.config import API_BASE_PATH, auth_config
from product_catalog.specifications import (
    page_headers,
    parse_paging,
    path_id,
    uuid_or_404,
)

__all__ = [
    "REFERENCE_DATA_TYPES",
    "create_handler",
    "item_handler",
    "list_handler",
]

#: The component's fixed reference-data type set (design › D1 — adding a type
#: is a code change; entries within a type are pure data).
REFERENCE_DATA_TYPES: tuple[str, ...] = ("vendor", "accessProvider", "reasonCode")

#: The entry statuses (the DDL CHECK set; the contract enums mirror it).
_REFERENCE_STATUSES: tuple[str, ...] = ("active", "retired")

_MANAGE_ACTION = "manageReferenceData"
_MANAGE_RESOURCE = "ReferenceData"

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")

#: Required (non-identity) properties of the ``ReferenceData`` schema
#: (contract › ReferenceData.required) — a ``fields=`` selection still returns
#: every one, so the projection can never produce a schema-violating body.
_REQUIRED_FIELDS = ("type", "code", "name", "status")

#: The ``fields=`` allow-list (contract › ReferenceDataFields): every
#: top-level attribute of the ``ReferenceData`` schema. Nested member names
#: (e.g. ``attributes.country``) are rejected — the delivered top-level-only
#: rule. An unknown attribute is a TMF 400.
_ALLOWED_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "type",
        "code",
        "name",
        "description",
        "status",
        "attributes",
        "createdAt",
        "updatedAt",
    }
)

#: F-2 (threat-model): the serialized-``attributes`` cap, enforced at the
#: Pydantic boundary → TMF 400 naming the field.
_ATTRIBUTES_MAX_BYTES = 16384

#: F-3 pin (threat-model): the code charset, enforced at the Pydantic boundary
#: and pinned in the contract pattern.
_CODE_PATTERN = r"^[A-Za-z0-9._-]{1,128}$"

#: The content-editable fields (the merge-patch allow-list minus ``status``).
_CONTENT_FIELDS = frozenset({"name", "description", "attributes"})


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters — §8.4)
# --------------------------------------------------------------------------

_ENTRY_COLUMNS: tuple[str, ...] = (
    "id",
    "type",
    "code",
    "name",
    "description",
    "status",
    "attributes",
    "created_by",
    "created_at",
    "updated_at",
)

_SELECT_ENTRY_BY_ID = select_from(
    _ENTRY_COLUMNS, "product_catalog_reference_data", where=("id = %s",)
)

_SELECT_ENTRY_BY_TYPE_CODE = select_from(
    _ENTRY_COLUMNS,
    "product_catalog_reference_data",
    where=("type = %s", "code = %s"),
)

_INSERT_ENTRY = (
    "INSERT INTO product_catalog_reference_data "
    "(id, type, code, name, description, status, attributes, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)

#: The guarded retirement (design › Data model › State machine): the
#: ``WHERE status = 'active'`` guard makes a concurrent retire effect-free —
#: rowcount 0 means the other side already retired it (200 no-op, no second
#: event). There is deliberately **no UPDATE path back to ``active``**.
_RETIRE_ENTRY = (
    "UPDATE product_catalog_reference_data "
    "SET status = 'retired', updated_at = now() "
    "WHERE id = %s AND status = 'active'"
)

#: The content edit (name/description/attributes; absent fields keep their
#: loaded values — the caller passes the effective values). No event.
_UPDATE_CONTENT = (
    "UPDATE product_catalog_reference_data "
    "SET name = %s, description = %s, attributes = %s, updated_at = now() "
    "WHERE id = %s"
)

# Collection filters: fixed condition literals (values are parameters), joined
# with AND by the composers in a fixed evaluation order so the SQL shape is
# deterministic.
_LIST_CONDITIONS: dict[str, str] = {
    "type": "type = %s",
    "status": "status = %s",
}
_LIST_CONDITION_ORDER: tuple[str, ...] = ("type", "status")


# --------------------------------------------------------------------------
# Row → resource mapping
# --------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _entry_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "type": str(row[1]),
        "code": str(row[2]),
        "name": str(row[3]),
        "description": row[4],
        "status": str(row[5]),
        "attributes": row[6] if isinstance(row[6], dict) else {},
        "created_by": str(row[7]),
        "created_at": _iso(row[8]),
        "updated_at": _iso(row[9]),
    }


def entry_to_resource(entry: dict[str, Any]) -> dict[str, Any]:
    """Map an entry dict to the TMF ``ReferenceData`` body."""
    body: dict[str, Any] = {
        "id": entry["id"],
        "href": f"{API_BASE_PATH}/referenceData/{entry['id']}",
        "@type": "ReferenceData",
        "type": entry["type"],
        "code": entry["code"],
        "name": entry["name"],
        "status": entry["status"],
    }
    if entry.get("description") is not None:
        body["description"] = entry["description"]
    body["attributes"] = entry.get("attributes", {})
    created_at = _iso(entry.get("created_at"))
    updated_at = _iso(entry.get("updated_at"))
    if created_at is not None:
        body["createdAt"] = created_at
    if updated_at is not None:
        body["updatedAt"] = updated_at
    return body


# --------------------------------------------------------------------------
# Repository work functions (parameterized SQL; no DELETE exists — T-4)
# --------------------------------------------------------------------------


def load_entry(conn: Executor, entry_id: str) -> dict[str, Any] | None:
    """Load one entry by id, or None (the handler maps None → 404)."""
    rows = _rows_of(conn.execute(_SELECT_ENTRY_BY_ID, (entry_id,)))
    return _entry_from_row(rows[0]) if rows else None


def load_entry_by_type_code(
    conn: Executor, type_: str, code: str
) -> dict[str, Any] | None:
    """Load the entry of a ``(type, code)`` pair (the 409 message's source)."""
    rows = _rows_of(conn.execute(_SELECT_ENTRY_BY_TYPE_CODE, (type_, code)))
    return _entry_from_row(rows[0]) if rows else None


def list_entries(
    conn: Executor,
    *,
    type_: str | None,
    status: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection plus the **filtered** total count.

    The ``type``/``status`` filters use fixed condition literals (values are
    parameters), AND-combined; ``fields=`` is **not** applied here — it is a
    post-query projection in the handler and never reaches the SQL text.
    """
    values: dict[str, Any] = {}
    if type_:
        values["type"] = type_
    if status:
        values["status"] = status
    fragments: tuple[str, ...] = tuple(
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    )
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )

    count_rows = _rows_of(
        conn.execute(
            count_from("product_catalog_reference_data", where=fragments),
            params,
        )
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _ENTRY_COLUMNS,
                "product_catalog_reference_data",
                where=fragments,
                # ``created_at`` is the transaction-start time, so rows inserted in
                # one transaction share it; ``id`` breaks the tie so paging is
                # stable (RC-1).
                order_by=("created_at", "id"),
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_entry_from_row(row) for row in rows]


def create_entry(
    conn: Executor,
    *,
    entry_id: str,
    type_: str,
    code: str,
    name: str,
    description: str | None,
    attributes: dict[str, Any],
    created_by: str,
    correlation_id: str,
) -> tuple[dict[str, Any], OutboxRow]:
    """Insert the entry (status ``active``) **+ the outbox row, same
    transaction** (design › Outbox rows; ``assert_no_secrets`` runs inside
    :class:`~galaxy_common.events.OutboxWriter`, fail closed).

    Returns the loaded entry and the written outbox row (the handler publishes
    it after commit). A ``UNIQUE (type, code)`` violation (SQLSTATE ``23505``)
    raises ``psycopg.errors.UniqueViolation``, which the handler maps to a 409
    ``StateConflict`` naming the existing entry.
    """
    conn.execute(
        _INSERT_ENTRY,
        (
            entry_id,
            type_,
            code,
            name,
            description,
            "active",
            json.dumps(attributes),
            created_by,
        ),
    )
    outbox_row = events.write_reference_data_event(
        conn,
        entry_id=entry_id,
        type_=type_,
        code=code,
        name=name,
        status="active",
        correlation_id=correlation_id,
    )
    entry = load_entry(conn, entry_id)
    if entry is None:
        # The reload cannot miss in the same transaction; if it ever does,
        # fail loudly (contained 500) rather than returning an empty dict that
        # surfaces as a diagnostic-free KeyError.
        raise RuntimeError(f"reference data entry {entry_id} not found after INSERT")
    return entry, outbox_row


def retire_entry(conn: Executor, entry_id: str) -> int:
    """The guarded retirement update; returns the rowcount.

    Rowcount 1 → this call retired the entry (the caller writes the outbox
    row); rowcount 0 → a concurrent retirement already won (the caller answers
    200 no-op with no second event). No optimistic default: a result without
    ``rowcount`` raises (the transaction aborts) instead of assuming success.
    """
    result = conn.execute(_RETIRE_ENTRY, (entry_id,))
    return int(result.rowcount)


def update_entry_content(
    conn: Executor,
    entry_id: str,
    *,
    name: str,
    description: str | None,
    attributes: dict[str, Any],
) -> None:
    """Apply a content edit with the **effective** values (absent fields keep
    their loaded values — the caller passes them). No event."""
    conn.execute(
        _UPDATE_CONTENT,
        (name, description, json.dumps(attributes), entry_id),
    )


# --------------------------------------------------------------------------
# Pydantic boundary models (closed payloads — threat-model T-2)
# --------------------------------------------------------------------------


class ReferenceDataCreate(BaseModel):
    """The closed create payload (contract › ReferenceDataCreate).

    ``extra="forbid"`` mirrors the contract's ``additionalProperties: false``:
    any key outside ``{type, code, name, description, attributes}`` —
    including ``status`` (entries always start ``active``), ``id``, ``href``,
    timestamps — is rejected with a TMF 400 naming the key. F-2 bounds the
    ``description`` (≤ 2000) and the serialized ``attributes`` (≤ 16 KB);
    F-3 pins the ``code`` charset.
    """

    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1)
    code: str = Field(min_length=1, max_length=128, pattern=_CODE_PATTERN)
    name: str = Field(min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=2000)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("attributes")
    @classmethod
    def _attributes_within_cap(cls, value: dict[str, Any]) -> dict[str, Any]:
        # F-2: the serialized-size cap at the Pydantic boundary → TMF 400
        # naming the field (the error mapper reports the loc).
        if len(json.dumps(value).encode("utf-8")) > _ATTRIBUTES_MAX_BYTES:
            raise ValueError(
                f"attributes exceeds the {_ATTRIBUTES_MAX_BYTES}-byte serialized limit"
            )
        return value


class ReferenceDataUpdate(BaseModel):
    """The closed merge-patch payload (contract › ReferenceDataUpdate).

    ``extra="forbid"`` against the mutable-field allow-list
    ``{name, description, attributes, status}``: any other key — including
    the immutable ``type``/``code`` (the handler reports those with the
    dedicated immutable message first) — is rejected with a TMF 400 naming the
    key. ``null`` values are rejected by the handler (before this model, so
    the message names the key). F-2 bounds apply as on create.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=2000)
    attributes: dict[str, Any] | None = None
    status: str | None = None

    @field_validator("attributes")
    @classmethod
    def _attributes_within_cap(
        cls, value: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value).encode("utf-8")) > (
            _ATTRIBUTES_MAX_BYTES
        ):
            raise ValueError(
                f"attributes exceeds the {_ATTRIBUTES_MAX_BYTES}-byte serialized limit"
            )
        return value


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


def _require_body(request: TmfRequest) -> dict[str, Any]:
    """The JSON object body, or a 400 when absent."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    return request.json


def _parse_fields(request: TmfRequest) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list.

    Returns None when absent. An unknown or nested attribute is rejected with
    a TMF 400 naming it (contract › ReferenceDataFields). The selection is a
    **post-query projection** — it never reaches the SQL text.
    """
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    if not selected:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="fields must name at least one attribute",
        )
    unknown = sorted(selected - _ALLOWED_FIELDS)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown or nested fields attribute '{unknown[0]}'",
        )
    return selected


def _apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | set(_REQUIRED_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def _apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return _apply_fields([item], fields)[0]


def _authorize(resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per mutation (design › D5)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_MANAGE_RESOURCE,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else new_correlation_id()


# --------------------------------------------------------------------------
# Read handlers (auth-only, no Cedar call — design › D5)
# --------------------------------------------------------------------------


def list_reference_data(request: TmfRequest) -> TmfResponse:
    """``GET /referenceData`` — paginated, filterable collection."""
    offset, limit = parse_paging(request)
    # Contract validation: type/status are enums; an invalid/empty value is a
    # schema violation → 400 (no silent "no filter").
    if "type" in request.query:
        value = request.query["type"]
        if value not in REFERENCE_DATA_TYPES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    "type filter must be one of " + ", ".join(REFERENCE_DATA_TYPES)
                ),
            )
    if "status" in request.query:
        value = request.query["status"]
        if value not in _REFERENCE_STATUSES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="status filter must be one of active, retired",
            )
    fields = _parse_fields(request)
    total, entries = db.transaction(
        lambda conn: list_entries(
            conn,
            type_=request.query.get("type"),
            status=request.query.get("status"),
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = _apply_fields([entry_to_resource(e) for e in entries], fields)
    # X-Total-Count is the FILTERED total (contract › listReferenceData).
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


def get_reference_data(request: TmfRequest) -> TmfResponse:
    """``GET /referenceData/{id}`` — one entry (retired entries readable)."""
    fields = _parse_fields(request)
    entry_id = str(uuid_or_404(path_id(request, "referenceData")))
    entry = db.transaction(
        lambda conn: load_entry(conn, entry_id),
        provider=deps.get_provider(),
    )
    if entry is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _apply_fields_one(entry_to_resource(entry), fields))


# --------------------------------------------------------------------------
# Create handler (pinned order — design › Handlers)
# --------------------------------------------------------------------------


def create_reference_data(request: TmfRequest) -> TmfResponse:
    """``POST /referenceData`` — create an entry (idempotent, role-gated)."""
    # Authorize BEFORE any work (the delivered sr-1 ordering).
    _authorize()
    body_dict = _require_body(request)
    try:
        body = ReferenceDataCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    # Fixed-type check: unknown OR missing → 400 naming the offending value.
    if body.type not in REFERENCE_DATA_TYPES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"Unknown reference data type '{body.type}'; allowed: "
                + ", ".join(REFERENCE_DATA_TYPES)
            ),
        )

    # Catch-all validator (OM-CAT-19, F-1): code then name.
    assert_entry_values_ok(body.code, body.name)

    caller = current_caller()
    created_by = caller.subject if caller is not None else ""
    correlation_id = _correlation_id()
    entry_id = str(uuid.uuid4())

    try:
        entry, outbox_row = db.transaction(
            lambda conn: create_entry(
                conn,
                entry_id=entry_id,
                type_=body.type,
                code=body.code,
                name=body.name,
                description=body.description,
                attributes=body.attributes,
                created_by=created_by,
                correlation_id=correlation_id,
            ),
            provider=deps.get_provider(),
        )
    except psycopg.errors.UniqueViolation:
        # UNIQUE (type, code) — the constraint is the arbiter (design › OCC
        # hot spots): one INSERT commits, this one maps to a 409 naming the
        # existing entry. A failed command does not consume its
        # Idempotency-Key (the gateway clears the IN_PROGRESS record).
        existing = db.transaction(
            lambda conn: load_entry_by_type_code(conn, body.type, body.code),
            provider=deps.get_provider(),
        )
        suffix = f" (id {existing['id']})" if existing is not None else ""
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Reference data entry of type '{body.type}' with code "
                f"'{body.code}' already exists{suffix}"
            ),
        ) from None

    # After commit: publish the create event (never raises — the hub sweeper
    # recovers the row; the 201 is unaffected by a publish failure).
    events.publish_state_change(outbox_row, provider=deps.get_provider())

    resource = entry_to_resource(entry)
    return TmfResponse(201, resource, headers={"Location": resource["href"]})


# --------------------------------------------------------------------------
# Item handlers: GET / PATCH (no DELETE exists — T-4)
# --------------------------------------------------------------------------


def patch_reference_data(request: TmfRequest) -> TmfResponse:
    """``PATCH /referenceData/{id}`` — merge-patch (content + retirement).

    Detection order (pinned, design › Data model › State machine): (1) closed
    key allow-list / ``null`` values → 400; (2) immutable ``type``/``code`` →
    400 (a payload-validity fault in every state); (3) catch-all ``name`` →
    400; (4) entry lookup → 404; (5) ``status`` transition rules → 409.
    Payload validity therefore precedes state evaluation.
    """
    # rc-1: validate fields= BEFORE the mutation, so an invalid selection is
    # rejected with a 400 without the change being applied.
    fields = _parse_fields(request)
    # sr-1: authorize BEFORE any load (the path id needs no DB read).
    _authorize(resource_id=path_id(request, "referenceData"))
    entry_id = str(uuid_or_404(path_id(request, "referenceData")))

    body_dict = _require_body(request)

    # (1) null values are rejected (no partial-delete semantics) — the message
    # names the key.
    for key, value in body_dict.items():
        if value is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Field '{key}' cannot be null in a merge-patch",
            )
    # (2) immutable fields — the dedicated message names them (contract ›
    # ReferenceDataBadRequest.immutableKey); a payload-validity fault in
    # every state, so it precedes the state evaluation below.
    if "type" in body_dict or "code" in body_dict:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                "Reference data fields 'code' and 'type' are immutable; "
                "allowed patch keys: name, description, attributes, status"
            ),
        )
    try:
        body = ReferenceDataUpdate.model_validate(body_dict)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    # (3) catch-all check on the new name — before anything is stored.
    if "name" in body.model_fields_set and body.name is not None:
        assert_value_ok("name", body.name)

    outbox_row = db.transaction(
        lambda conn: _patch_work(conn, entry_id, body),
        provider=deps.get_provider(),
    )
    if outbox_row is not None:
        # After commit: publish (the 200 is unaffected by a publish failure —
        # the hub sweeper recovers the row).
        events.publish_state_change(outbox_row, provider=deps.get_provider())

    updated = db.transaction(
        lambda conn: load_entry(conn, entry_id),
        provider=deps.get_provider(),
    )
    # rc-2: a concurrent delete between the commit and this reload makes the
    # reload return None — answer 404 rather than a KeyError → contained 500.
    # (No delete exists for reference data; the guard keeps the pattern.)
    if updated is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _apply_fields_one(entry_to_resource(updated), fields))


def _patch_work(
    conn: Executor, entry_id: str, body: ReferenceDataUpdate
) -> OutboxRow | None:
    """The patch's transaction body: (4) load → (5) status rules / content.

    Returns the outbox row when **this** call retired the entry (the guarded
    update won the race); None for content edits, no-ops and lost races.
    """
    entry = load_entry(conn, entry_id)
    if entry is None:
        # (4) entry lookup → 404.
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    present = body.model_fields_set
    outbox_row: OutboxRow | None = None

    # (5) status rules — the retirement is the guarded conditional update +
    # the outbox row in the SAME transaction.
    if "status" in present:
        target = next_status(entry["status"], str(body.status))
        retired_here = (
            target == "retired"
            and entry["status"] == "active"
            and retire_entry(conn, entry_id) == 1
        )
        if retired_here:
            outbox_row = events.write_reference_data_event(
                conn,
                entry_id=entry_id,
                type_=str(entry["type"]),
                code=str(entry["code"]),
                # The event carries the post-patch name (a content edit in
                # the same patch wins).
                name=(
                    body.name
                    if "name" in present and body.name is not None
                    else str(entry["name"])
                ),
                status="retired",
                correlation_id=_correlation_id(),
            )
        # rowcount 0 → a concurrent retirement already won: the reload
        # shows 'retired' → 200 no-op, no second event (design › State
        # machine). The reactivation case (retired → active) never gets
        # here: next_status raised the 409 before any update.

    # Content edit (name/description/attributes) — no event; absent fields
    # keep their loaded values (effective values passed to the UPDATE).
    if present & _CONTENT_FIELDS:
        update_entry_content(
            conn,
            entry_id,
            name=(
                body.name
                if "name" in present and body.name is not None
                else str(entry["name"])
            ),
            description=(
                body.description if "description" in present else entry["description"]
            ),
            attributes=(
                body.attributes
                if "attributes" in present and body.attributes is not None
                else (
                    entry["attributes"] if isinstance(entry["attributes"], dict) else {}
                )
            ),
        )
    return outbox_row


def item_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/referenceData/{id}`` request by method.

    Only GET and PATCH exist — **no DELETE route** (retire-never-delete is
    structural, ADR-0021 decision 2); any other method is the delivered TMF
    404 (threat-model T-4 / V-1).
    """
    method = request.method.upper()
    if method == "GET":
        return get_reference_data(request)
    if method == "PATCH":
        return patch_reference_data(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; per-route idempotency)
# --------------------------------------------------------------------------

list_handler = tmf_handler(
    list_reference_data,
    handler_name="referenceData.list",
    auth=auth_config(),
)

create_handler = tmf_handler(
    create_reference_data,
    idempotency=IdempotencySpec(required=True),
    handler_name="referenceData.create",
    auth=auth_config(),
)

item_handler = tmf_handler(
    item_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="referenceData.item",
    auth=auth_config(),
)
