"""TMF630 helpers: resource building, paging, ``fields=`` selection, path ids.

The delivered identity-access pattern, scoped to the event-hub resources
(``Hub``, ``DeadLetterMessage``) so the conventions (``id``/``href``/``@type``
identity, ``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, attribute selection) are implemented once, consistently.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from galaxy_common.handler import TmfRequest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from event_hub.config import API_BASE_PATH

__all__ = [
    "apply_fields",
    "apply_fields_one",
    "page_headers",
    "parse_paging",
    "path_id",
    "resource",
    "uuid_or_404",
    "validate_enum_param",
]

#: Identity fields always present under ``fields=`` selection.
_ALWAYS_KEPT = ("id", "href", "@type")

#: Required (non-identity) properties per resource ``@type``. TMF630: a
#: ``fields=`` selection must still return **every required property** of the
#: resource schema, so the selection can never produce a schema-violating body.
_REQUIRED_BY_TYPE: dict[str, tuple[str, ...]] = {
    "Hub": ("callback", "consumerId", "state", "createdAt"),
    "DeadLetterMessage": ("consumerId", "messageId", "body"),
}

#: Contract paging bounds (contracts/openapi/event-hub.yaml): offset minimum
#: 0; limit minimum 1, maximum 1000.
_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000

#: ``@type`` → deployed route segment. The contract's examples and the
#: deployed routes use the lower-camel-case resource segment
#: (``/hub/{id}``, ``/deadLetter/{id}``), **not** the PascalCase ``@type``.
_ROUTE_SEGMENT_BY_TYPE: dict[str, str] = {
    "Hub": "hub",
    "DeadLetterMessage": "deadLetter",
}


def resource(type_name: str, resource_id: str, **attributes: Any) -> dict[str, Any]:
    """Build a TMF resource body (``id``/``href``/``@type`` + attributes).

    The ``href`` uses the resource's **route segment** — never the PascalCase
    ``@type`` itself, which is not a route. ``None`` attribute values are
    dropped (the TMF serialization convention).
    """
    segment = _ROUTE_SEGMENT_BY_TYPE.get(type_name)
    if segment is None:
        # A resource type without a route segment is a programming error —
        # contained by the handler factory as a 500, never a dead href.
        raise ValueError(f"no route segment registered for @type {type_name!r}")
    body: dict[str, Any] = {
        "id": resource_id,
        "href": f"{API_BASE_PATH}/{segment}/{resource_id}",
        "@type": type_name,
    }
    body.update({key: value for key, value in attributes.items() if value is not None})
    return body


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

    The contract bounds ``offset`` (minimum 0) and ``limit`` (minimum 1,
    maximum 1000). A schema-violating value is **rejected** with a TMF 400 —
    there is no silent clamping.
    """
    try:
        offset = int(request.query.get("offset", "0") or 0)
    except ValueError:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    try:
        limit = int(request.query.get("limit", "50") or 50)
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


def validate_enum_param(
    query: dict[str, str], name: str, allowed: tuple[str, ...]
) -> None:
    """Reject a present enum query parameter whose value is not allowed (400).

    An **absent** parameter is not validated (it means "no filter").
    """
    if name in query and query[name] not in allowed:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


def apply_fields(
    items: list[dict[str, Any]], request: TmfRequest
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection.

    TMF630: a ``fields=`` selection still returns **every required property**
    of the resource schema (plus the ``id``/``href``/``@type`` identity), so
    the selection can never produce a schema-violating body.
    """
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return items
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    result: list[dict[str, Any]] = []
    for item in items:
        required = _REQUIRED_BY_TYPE.get(str(item.get("@type")), ())
        keep = set(_ALWAYS_KEPT) | selected | set(required)
        result.append({key: value for key, value in item.items() if key in keep})
    return result


def apply_fields_one(item: dict[str, Any], request: TmfRequest) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], request)[0]


def iso_or_none(value: Any) -> str | None:
    """Normalize a DB timestamp to an ISO-8601 string (None stays None)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
