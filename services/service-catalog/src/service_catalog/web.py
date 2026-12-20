"""HTTP helpers shared by the resource handlers (TMF630 conventions, TM-SC-2).

Paging (``offset``/``limit`` with ``X-Total-Count``/``X-Result-Count``), top-level
``fields=`` allow-lists (post-query projection — never reaches SQL), the
fail-closed ``manageServiceCatalog`` decision, and body/path-id helpers.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from galaxy_common import TmfApiError, TmfErrorKind, TmfRequest
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize

from service_catalog import deps
from service_catalog.common import canonical_uuid, invalid_input
from service_catalog.config import API_BASE_PATH

__all__ = [
    "MANAGE_ACTION",
    "MANAGE_RESOURCE",
    "authorize_manage",
    "bearer",
    "correlation_id",
    "page_headers",
    "parse_fields",
    "parse_paging",
    "path_id",
    "project",
    "require_body",
    "require_uuid_id",
    "with_identity",
]

MANAGE_ACTION = "manageServiceCatalog"
MANAGE_RESOURCE = "ServiceCatalogResource"

_IDENTITY = ("id", "href", "@type")
_LIMIT_MAX = 1000
_LIMIT_DEFAULT = 50


def path_id(request: TmfRequest, resource: str) -> str | None:
    """The ``{id}`` segment following ``resource`` (``None`` when absent)."""
    segments = [s for s in request.path.split("/") if s]
    for index, segment in enumerate(segments):
        if segment == resource and index + 1 < len(segments):
            return segments[index + 1]
    return None


def require_uuid_id(request: TmfRequest, resource: str) -> str:
    """Canonical UUID path id; anything else (including none) is ``404``."""
    value = canonical_uuid(path_id(request, resource))
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return value


def _int_param(request: TmfRequest, name: str, default: int) -> int:
    raw = request.query.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise invalid_input(f"{name} must be an integer") from None


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)``; an empty or out-of-range value is ``400`` (rc-4)."""
    offset = _int_param(request, "offset", 0)
    limit = _int_param(request, "limit", _LIMIT_DEFAULT)
    if offset < 0 or not 1 <= limit <= _LIMIT_MAX:
        raise invalid_input(f"offset must be >= 0 and limit between 1 and {_LIMIT_MAX}")
    return offset, limit


def page_headers(total: int, returned: int) -> dict[str, str]:
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def parse_fields(request: TmfRequest, allowed: frozenset[str]) -> set[str] | None:
    """Top-level-only ``fields=`` selection; unknown or nested names are ``400``."""
    raw = request.query.get("fields")
    if raw is None:
        return None
    selected = {f.strip() for f in raw.split(",") if f.strip()}
    if not selected:
        raise invalid_input("fields must name at least one attribute")
    for name in sorted(selected):
        if name not in allowed:
            raise invalid_input(f"Unknown or nested fields attribute '{name}'")
    return selected


def project(
    items: Iterable[dict[str, Any]], fields: set[str] | None, required: Iterable[str]
) -> list[dict[str, Any]]:
    """Keep identity + the schema's required members + the selection."""
    if fields is None:
        return list(items)
    keep = set(_IDENTITY) | set(required) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def with_identity(
    body: dict[str, Any], resource: str, type_name: str
) -> dict[str, Any]:
    """Add the TMF630 ``href`` and ``@type`` members."""
    return {
        **body,
        "href": f"{API_BASE_PATH}/{resource}/{body['id']}",
        "@type": type_name,
    }


def require_body(request: TmfRequest) -> dict[str, Any]:
    if request.json is None:
        raise invalid_input("A JSON request body is required")
    return request.json


def authorize_manage(
    resource_id: str | None = None, *, environment: str | None = None
) -> None:
    """One fail-closed Cedar decision per mutation (deny → 403, VP error → 503).

    ``environment`` attaches the authoring evaluation's ``context.environment``
    so the dev-only ``has``-guarded forbid can fire (TM-01; TEST-CAT-4, board
    m-2410; board m-2423/m-2428). When given, the call also sets
    ``require_environment`` so a call site that omits the key fails loudly with
    a 503 (defense-in-depth) — mirroring product-catalog's ``_authorize``.

    Every authoring path now carries the key: create → the payload's
    environment (default ``dev``); spec/rule patch, link (``fulfillmentPatternRef``
    attach/detach) and delete → a read-only pre-read of the stored version's
    environment (``_preread_environment``; unknown id → ``"dev"``);
    fulfillmentPattern mutations → the ``"dev"`` constant (patterns are not
    environment-scoped — m-2433 decision, option (c)). ``None`` remains only
    for evaluations the forbid does not target.
    """
    authorize(
        action=MANAGE_ACTION,
        resource=MANAGE_RESOURCE,
        resource_id=resource_id,
        extra_context={"environment": environment} if environment is not None else None,
        require_environment=environment is not None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def bearer(request: TmfRequest) -> str:
    """The caller's ``Authorization`` header value (forwarded verbatim, never logged)."""
    return request.headers.get("authorization", "")


def correlation_id() -> str | None:
    ctx = get_correlation()
    return ctx.correlation_id if ctx else None
