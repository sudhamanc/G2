"""The installed-base read module (add-installed-base-read-and-adopt —
design D1/D3, task 3.1).

The read surface resolves the type's source-of-truth assignment **per call**
(never cached — a read follows the assignment switch with no call to the
previous system), then invokes the registry entry's declared read operation
through the :class:`~inventory_sync.hub_adapter.HubSeam` and maps the result:

- **200** → the entries stamped with ``sourceSystem`` (the registry entry id)
  and ``readAt`` (the read timestamp), totals passthrough;
- **404** (by-id only) → the entry does not exist in the source of truth;
- **503 ``SourceSystemUnavailable``** naming the source system — timeout /
  5xx / unreachable / misconfigured operation. **Never** a locally-derived
  or empty substitute: there is no code path from any read to the local read
  model (design D3 — the local read model is never consulted).

The read operations are declared on the registry entry (design › Integration):
``get{Product,Service,Resource}InventoryById`` (``pathParams`` substitution,
ADR-0018 — the by-id path reuses the hub's ``_resolve_path_params`` verbatim)
and ``list{Product,Service,Resource}Inventory`` (``queryParams`` substitution,
ADR-0025 — ``offset``/``limit`` are always present in the invoke payload,
defaults 0/50; filters are omitted when the caller did not filter).

**Seam limitations (recorded):** the hub's ``InvokeResult`` carries no target
headers, so the source's ``X-Total-Count`` cannot pass through — the totals
are derived (an exact total when the page is short; a lower bound
``offset + limit`` when the page is full) and flagged on the board. The seam's
``ConnectorError`` collapses the target's 4xx band into ``target-4xx`` with
the status in the message — the by-id 404 is recovered by parsing that status
(the only signal the seam carries).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.db import Executor
from galaxy_common.observability import get_correlation

from inventory_sync import deps, repository
from inventory_sync.config import auth_config

__all__ = [
    "READ_OPERATION_BY_ID",
    "READ_OPERATION_LIST",
    "STATE_FIELD_BY_TYPE",
    "item_handler_for",
    "list_handler_for",
    "read_by_id",
    "read_collection",
    "resolve_assignment",
    "resolve_assignment_or_none",
]

#: The registry entry's declared read operations (design › Integration).
READ_OPERATION_BY_ID: dict[str, str] = {
    "product": "getProductInventoryById",
    "service": "getServiceInventoryById",
    "resource": "getResourceInventoryById",
}
READ_OPERATION_LIST: dict[str, str] = {
    "product": "listProductInventory",
    "service": "listServiceInventory",
    "resource": "listResourceInventory",
}

#: The state field each type's entries carry (the state filter matches it).
STATE_FIELD_BY_TYPE: dict[str, str] = {
    "product": "status",
    "service": "state",
    "resource": "usageState",
}

#: The ``fields=`` allow-list per type (contract › InstalledBase*Entry — the
#: schema's attributes plus the Galaxy stamps; an unknown attribute → 400).
_FIELDS_ALLOWLIST: dict[str, frozenset[str]] = {
    "product": frozenset(
        {
            "id",
            "href",
            "@type",
            "status",
            "productSpecification",
            "place",
            "productCharacteristic",
            "sourceSystem",
            "readAt",
        }
    ),
    "service": frozenset(
        {
            "id",
            "href",
            "@type",
            "state",
            "serviceSpecification",
            "place",
            "serviceCharacteristic",
            "sourceSystem",
            "readAt",
        }
    ),
    "resource": frozenset(
        {
            "id",
            "href",
            "@type",
            "administrativeState",
            "operationalState",
            "usageState",
            "resourceSpecification",
            "place",
            "resourceCharacteristic",
            "sourceSystem",
            "readAt",
        }
    ),
}

#: The contract's required attributes per type: a ``fields=`` selection keeps
#: them, so it can never produce a schema-violating body.
_REQUIRED_FIELDS: dict[str, frozenset[str]] = {
    "product": frozenset({"id", "@type", "status", "sourceSystem", "readAt"}),
    "service": frozenset({"id", "@type", "state", "sourceSystem", "readAt"}),
    "resource": frozenset({"id", "@type", "sourceSystem", "readAt"}),
}

#: The SR-TM-2 boundary bound: every filter/query parameter of the read
#: collection APIs carries ``maxLength: 256`` in the contract and this mirrored
#: Pydantic-free check — an over-length value is a TMF 400 InvalidInput **at
#: the inventory-sync boundary** and never reaches the hub query string.
FILTER_MAX_LENGTH = 256

#: The ``target responded <status>`` fragment the hub's classified error
#: message carries (the only status signal the seam's ConnectorError has).
_TARGET_STATUS_RE = re.compile(r"target responded (\d{3})")


# --------------------------------------------------------------------------
# Assignment resolution (per call — never cached)
# --------------------------------------------------------------------------


def resolve_assignment(inventory_type: str) -> str:
    """Resolve the type's assigned source of truth **per call** (never cached —
    a read follows the assignment switch). Unassigned → 400
    ``NoSourceOfTruthAssigned`` naming the type (the delivered submission
    behavior)."""
    system_id = resolve_assignment_or_none(inventory_type)
    if system_id is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="NoSourceOfTruthAssigned",
            message=(
                f"No source of truth is assigned for {inventory_type} inventory; "
                f"assign one via PUT /inventoryAssignment/{inventory_type}"
            ),
        )
    return system_id


def resolve_assignment_or_none(inventory_type: str) -> str | None:
    """The type's assigned registry entry, or ``None`` when unassigned (the
    adoption accept path rejects the entry naming the type instead of failing
    the whole batch — design D7)."""

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_assignment(conn, inventory_type)

    assignment = db.transaction(work, provider=deps.get_provider())
    system_id = assignment["system_id"] if assignment else None
    return str(system_id) if system_id else None


# --------------------------------------------------------------------------
# The read mapping (design D3 — no local-read-model fallback)
# --------------------------------------------------------------------------


def _unavailable(system_id: str, detail: str) -> TmfApiError:
    """The 503 for every read fault — names the source system; never a
    locally-derived or empty substitute."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="SourceSystemUnavailable",
        message=(
            f"Source system '{system_id}' is unavailable for the installed-base "
            f"read ({detail}); no locally-derived result is substituted"
        ),
    )


def _not_found() -> TmfApiError:
    return TmfApiError(TmfErrorKind.NOT_FOUND)


def _entries_of(data: Any) -> list[dict[str, Any]] | None:
    """The entries of a collection read's ``data``: the hub wraps a non-object
    target body as ``{"value": [...]}`` (``_as_dict``); a bare list is accepted
    too. ``None`` when the shape is unusable (a malformed read → 503)."""
    if isinstance(data, list):
        return [entry for entry in data if isinstance(entry, dict)]
    if isinstance(data, dict):
        value = data.get("value")
        if isinstance(value, list):
            return [entry for entry in value if isinstance(entry, dict)]
    return None


def _stamp(entry: dict[str, Any], *, system_id: str, read_at: str) -> dict[str, Any]:
    """Stamp one entry with its source system and the read timestamp (the
    Galaxy extensions, contract › InstalledBase*Entry)."""
    return {**entry, "sourceSystem": system_id, "readAt": read_at}


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def read_by_id(inventory_type: str, entry_id: str) -> tuple[dict[str, Any], str]:
    """Read one entry by id from the assigned source of truth. Returns
    ``(stamped_entry, system_id)``; raises 404 (the entry does not exist) or
    503 ``SourceSystemUnavailable`` (every other fault)."""
    system_id = resolve_assignment(inventory_type)
    seam = deps.get_hub_seam()
    # A fresh key per call: reads are never replayed from the hub's
    # idempotency cache (design D3 — no cache; a retry re-reads live).
    result = seam.invoke(
        system_id=system_id,
        operation=READ_OPERATION_BY_ID[inventory_type],
        payload={"id": entry_id},
        idempotency_key=f"installed-base-read:{uuid.uuid4()}",
        correlation_id=_correlation_id(),
    )
    if result.status == "completed":
        data = result.data
        if not isinstance(data, dict) or not data:
            raise _unavailable(system_id, "the source returned no entry")
        read_at = datetime.now(UTC).isoformat()
        return _stamp(data, system_id=system_id, read_at=read_at), system_id
    # failed — map per the design's error model.
    error = result.error
    code = error.code if error else None
    message = error.message if error else ""
    if code == "target-4xx":
        match = _TARGET_STATUS_RE.search(message or "")
        if match and match.group(1) == "404":
            raise _not_found()
    raise _unavailable(system_id, f"the read failed ({code or 'unknown'})")


def read_collection(
    inventory_type: str,
    *,
    customer_id: str | None,
    site_id: str | None,
    specification_id: str | None,
    state: str | None,
    offset: int,
    limit: int,
) -> tuple[list[dict[str, Any]], int, str]:
    """Read the filtered collection from the assigned source of truth.
    Returns ``(stamped_entries, total, system_id)``.

    ``offset``/``limit`` are **always present** in the invoke payload (the
    falsy-zero pin — ``offset=0`` is appended, SR-TM-2); the filters are
    omitted when the caller did not filter (the ADR-0025 omission rule).
    """
    system_id = resolve_assignment(inventory_type)
    payload: dict[str, Any] = {"offset": offset, "limit": limit}
    if customer_id is not None:
        payload["customerId"] = customer_id
    if site_id is not None:
        payload["siteId"] = site_id
    if specification_id is not None:
        payload["specificationId"] = specification_id
    if state is not None:
        payload["state"] = state
    seam = deps.get_hub_seam()
    result = seam.invoke(
        system_id=system_id,
        operation=READ_OPERATION_LIST[inventory_type],
        payload=payload,
        idempotency_key=f"installed-base-read:{uuid.uuid4()}",
        correlation_id=_correlation_id(),
    )
    if result.status == "completed":
        entries = _entries_of(result.data)
        if entries is None:
            raise _unavailable(system_id, "the source returned no collection")
        read_at = datetime.now(UTC).isoformat()
        stamped = [
            _stamp(entry, system_id=system_id, read_at=read_at) for entry in entries
        ]
        # Totals: the seam carries no target headers, so the total is exact
        # when the page is short (the last page) and a lower bound
        # (offset + limit) when the page is full — flagged on the board.
        if len(entries) < limit:
            total = offset + len(entries)
        else:
            total = offset + limit
        return stamped, total, system_id
    error = result.error
    raise _unavailable(
        system_id, f"the read failed ({error.code if error else 'unknown'})"
    )


# --------------------------------------------------------------------------
# The read handlers (task 4.1 — TMF630 conventions + the fail-closed Cedar
# gate; the 401 keeps the TMF Error body via the handler factory's auth)
# --------------------------------------------------------------------------

#: The read API's Cedar action (design D12 / LLD Security).
READ_ACTION = "readInstalledBase"
READ_RESOURCE = "InstalledBase"


def _bounded_param(request: TmfRequest, name: str) -> str | None:
    """A filter/query parameter with the contract's ``maxLength: 256`` mirror
    (SR-TM-2): an over-length value is a TMF 400 InvalidInput **at this
    boundary** and never reaches the hub query string."""
    raw = request.query.get(name)
    if raw is None:
        return None
    if len(raw) > FILTER_MAX_LENGTH:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"'{name}' must be at most {FILTER_MAX_LENGTH} characters",
        )
    return raw


def _paging(request: TmfRequest) -> tuple[int, int]:
    from inventory_sync.updates import paging  # local import: shared helper

    return paging(request)


def _select(request: TmfRequest, inventory_type: str) -> list[str]:
    from inventory_sync.updates import parse_fields

    # The contract's ``maxLength: 256`` mirror on the ``fields`` param too
    # (SR-TM-2 — the three ``fields`` params carry the bound).
    raw_fields = request.query.get("fields")
    if raw_fields is not None and len(raw_fields) > FILTER_MAX_LENGTH:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"'fields' must be at most {FILTER_MAX_LENGTH} characters",
        )
    fields = parse_fields(request)
    allowlist = _FIELDS_ALLOWLIST[inventory_type]
    for field in fields:
        if field not in allowlist:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    return fields


def _project(
    entry: dict[str, Any], fields: list[str], inventory_type: str
) -> dict[str, Any]:
    if not fields:
        return entry
    kept = _REQUIRED_FIELDS[inventory_type].union(fields)
    return {key: value for key, value in entry.items() if key in kept}


def _authorize_read() -> None:
    """The fail-closed Cedar gate (design D12): deny → 403 + audit; VP error →
    503 ``PolicyServiceUnavailable``, never access."""
    from galaxy_common.policy import authorize

    authorize(
        action=READ_ACTION,
        resource=READ_RESOURCE,
        resource_id=None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def list_handler_for(
    inventory_type: str,
) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
    """Build the ``GET /installedBase/{type}Inventory`` handler."""

    def core(request: TmfRequest) -> TmfResponse:
        _authorize_read()
        customer_id = _bounded_param(request, "customerId")
        site_id = _bounded_param(request, "siteId")
        specification_id = _bounded_param(request, "specificationId")
        state = _bounded_param(request, "state")
        offset, limit = _paging(request)
        # The ``fields=`` allow-list is validated BEFORE the read (an unknown
        # attribute is a 400 — never a hub call).
        selected_fields = _select(request, inventory_type)
        entries, total, _system_id = read_collection(
            inventory_type,
            customer_id=customer_id,
            site_id=site_id,
            specification_id=specification_id,
            state=state,
            offset=offset,
            limit=limit,
        )
        selected = [
            _project(entry, selected_fields, inventory_type) for entry in entries
        ]
        return TmfResponse(
            200,
            selected,
            headers={
                "X-Total-Count": str(total),
                "X-Result-Count": str(len(selected)),
            },
        )

    return tmf_handler(
        core, handler_name=f"installedBase.{inventory_type}.list", auth=auth_config()
    )


def item_handler_for(
    inventory_type: str,
) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
    """Build the ``GET /installedBase/{type}Inventory/{id}`` handler."""

    def core(request: TmfRequest) -> TmfResponse:
        _authorize_read()
        selected_fields = _select(request, inventory_type)
        segments = [segment for segment in request.path.split("/") if segment]
        try:
            family_index = segments.index("installedBase")
            entry_id = segments[family_index + 2]
        except (ValueError, IndexError):
            raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
        if not entry_id:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        entry, _system_id = read_by_id(inventory_type, entry_id)
        return TmfResponse(200, _project(entry, selected_fields, inventory_type))

    return tmf_handler(
        core, handler_name=f"installedBase.{inventory_type}.get", auth=auth_config()
    )
