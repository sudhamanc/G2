"""TMF630 helpers: resource building, paging, ``fields=`` selection, path ids.

Shared by every identity-access handler so the conventions (``id``/``href``/
``@type`` identity, ``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, attribute selection) are implemented once, consistently.
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common.handler import TmfRequest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from identity_access.config import API_BASE_PATH

__all__ = [
    "apply_fields",
    "apply_fields_one",
    "page_headers",
    "parse_paging",
    "path_id",
    "require_idempotency_key",
    "resource",
    "uuid_or_404",
]

#: Identity fields always present under ``fields=`` selection.
_ALWAYS_KEPT = ("id", "href", "@type")

#: HTTP methods that are commands (require an ``Idempotency-Key``).
_COMMAND_METHODS = frozenset({"POST", "PATCH", "DELETE"})


def resource(type_name: str, resource_id: str, **attributes: Any) -> dict[str, Any]:
    """Build a TMF resource body (``id``/``href``/``@type`` + attributes).

    ``None`` attribute values are dropped (the TMF serialization convention).
    """
    body: dict[str, Any] = {
        "id": resource_id,
        "href": f"{API_BASE_PATH}/{type_name}/{resource_id}",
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
    """``(offset, limit)`` from the query, clamped to the contract's bounds."""
    try:
        offset = int(request.query.get("offset", "0") or 0)
    except ValueError:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    try:
        limit = int(request.query.get("limit", "50") or 50)
    except ValueError:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    return max(0, offset), min(max(1, limit), 1000)


def page_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging response headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def require_idempotency_key(request: TmfRequest) -> None:
    """Commands require an ``Idempotency-Key`` (AGENTS.md §8.2 / contract).

    Reads (GET) carry no key and are unaffected. When a command's key is
    present the idempotency gateway has already resolved it; this guard only
    rejects a command submitted without one.
    """
    if request.method.upper() in _COMMAND_METHODS and not request.headers.get(
        "idempotency-key"
    ):
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")


def apply_fields(
    items: list[dict[str, Any]], request: TmfRequest
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (identity kept)."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return items
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    keep = set(_ALWAYS_KEPT) | selected
    return [
        {key: value for key, value in item.items() if key in keep} for item in items
    ]


def apply_fields_one(item: dict[str, Any], request: TmfRequest) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], request)[0]
