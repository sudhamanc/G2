"""The six TMF list/get handlers + the shared TMF630 helpers (design §1/§6 —
task 4.2).

TMF630 conventions: ``offset``/``limit`` paging with ``X-Total-Count``/
``X-Result-Count``, ``fields=`` as a **post-query projection** (unknown
attribute → 400; it never reaches the SQL text), filters ``externalId``/
``name``/``customerExternalId``.

Authorization (design §6):

- **collection reads** — ONE ``readPartyData`` decision (``resource=
  PartyCollection``) then the PM **row-filter**: for a non-admin user
  principal the query is narrowed to the caller's **effective customer
  coverage** (direct assignments ∪ group-covered customers; a ``programManager``
  also unions its supervised PMs' coverage — the one shared resolution in
  ``galaxy_common.directory.customer_scope``, add-user-groups design ›
  Call-site switches) (``WHERE external_id/customer_external_id =
  ANY(assigned)``, the delivered ICA-09 pattern); a PM filtering by an
  **unassigned** customer is rejected with a TMF 403; admins and M2M clients
  see all;
- **direct-item reads** (``getCustomer``/``getPartyRole``/``getAccount``) —
  load the item, then a **per-item** ``readPartyData`` decision
  (``resource=PartyRecord``, ``target_customer`` = the item's customer
  external id; for ``party_customer`` the item's own ``external_id``). An
  unassigned PM gets a 403 with **no item data** (TM-PA-01).

``resolveReferenceByExternalId`` (the same per-item gate) lives in
:mod:`party_account.resolution` per the design's module layout.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.audit import write_audit_entry
from galaxy_common.auth import current_caller
from galaxy_common.directory import customer_scope
from galaxy_common.policy import authorize

from party_account import deps, events, repository
from party_account.config import (
    ACCOUNT_BASE_PATH,
    CUSTOMER_BASE_PATH,
    PARTY_ROLE_BASE_PATH,
    auth_config,
)

__all__ = [
    "apply_fields",
    "apply_fields_one",
    "authorize_item",
    "get_account_handler",
    "get_customer_handler",
    "get_party_role_handler",
    "list_account_handler",
    "list_customer_handler",
    "list_party_role_handler",
    "page_headers",
    "parse_fields",
    "parse_filter",
    "parse_paging",
    "path_id",
    "uuid_or_404",
]

_logger = logging.getLogger(__name__)

_READ_ACTION = "readPartyData"
_PARTY_COLLECTION = "PartyCollection"
_PARTY_RECORD = "PartyRecord"

#: TMF630 identity fields always present under ``fields=`` selection.
_IDENTITY_FIELDS = ("id", "href", "@type")

#: The ``fields=`` allow-lists (contract › Customer / PartyRole / Account —
#: every attribute of each resource schema, including the ``externalId`` and
#: ``characteristic`` members). An unknown attribute is rejected with a 400.
_CUSTOMER_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "name",
        "description",
        "status",
        "lastSyncedAt",
    }
)
_PARTY_ROLE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "name",
        "description",
        "role",
        "customerExternalId",
        "characteristic",
        "status",
        "lastSyncedAt",
    }
)
_ACCOUNT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "name",
        "description",
        "accountType",
        "state",
        "customerExternalId",
        "lastSyncedAt",
    }
)

_PAGING_OFFSET_MIN = 0
_PAGING_LIMIT_MIN = 1
_PAGING_LIMIT_MAX = 1000


# --------------------------------------------------------------------------
# Shared TMF630 request helpers
# --------------------------------------------------------------------------


def path_id(request: TmfRequest, resource_name: str) -> str | None:
    """The ``{id}`` path segment following ``resource_name`` (None if absent)."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == resource_name and index + 1 < len(segments):
            return segments[index + 1]
    return None


def uuid_or_404(value: str | None) -> uuid.UUID:
    """A path id as a UUID, or a TMF 404 (a malformed id addresses nothing)."""
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract.

    A schema-violating value is **rejected** with a TMF 400 — there is no
    silent clamping.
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


def parse_fields(request: TmfRequest, allowed: frozenset[str]) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list.

    Returns None when absent. An unknown attribute is rejected with a TMF 400
    naming it. The selection is a **post-query projection** — it never reaches
    the SQL text.
    """
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - allowed)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def parse_filter(request: TmfRequest, name: str) -> str | None:
    """A query filter value, validated against the contract (test-2).

    Every string filter parameter declares ``minLength: 1``; a present-but-
    empty value (``?name=``) violates the contract and is **rejected** with a
    TMF 400 — a schema-violating request is never accepted (Schemathesis
    ST201). Returns None when the parameter is absent.
    """
    value = request.query.get(name)
    if value is not None and not value:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Filter '{name}' must not be empty",
        )
    return value


def apply_fields(
    items: list[dict[str, Any]], fields: set[str] | None
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(item: dict[str, Any], fields: set[str] | None) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields)[0]


# --------------------------------------------------------------------------
# PM row-filter (the delivered ICA-09 pattern)
# --------------------------------------------------------------------------


def row_filter_applies() -> bool:
    """True for a non-admin **user** principal (a PM); admins and M2M see all."""
    caller = current_caller()
    if caller is None:
        return False
    if caller.kind != "user":
        return False
    return "admin" not in caller.roles


def assigned_customers(user_sub: str, roles: Sequence[str]) -> list[str]:
    """The caller's decision-time customer scope: the shared **effective
    coverage** — direct customer assignments ∪ customers covered by the user
    groups the user is a member of (a ``programManager`` also unions its
    supervised PMs' effective coverage, ADR-0024) — resolved at decision time
    through ``galaxy_common.directory.customer_scope`` (one implementation, no
    cache; add-user-groups design › Call-site switches). Every directory
    failure propagates so the caller fails closed."""
    return customer_scope(user_sub, roles, provider=deps.get_provider())[0]


def _fail_closed(exc: BaseException | None = None) -> TmfApiError:
    """Record the ``request.unavailable`` audit row and return the 503 error.

    Mirrors the delivered ``galaxy_common.policy`` directory-failure path: the
    target is the collection resource (``PartyCollection``), the outcome is
    ``failed``, and an audit-write failure raises the contained 500
    (``RuntimeError``) while the request stays denied (TM-05).
    """
    _logger.warning(
        "identity directory read failed; failing closed",
        exc_info=exc,
        extra={"action": _READ_ACTION, "target": _PARTY_COLLECTION},
    )
    caller = current_caller()

    def work(conn: Any) -> None:
        write_audit_entry(
            conn,
            action="request.unavailable",
            target=_PARTY_COLLECTION,
            outcome="failed",
            caller=caller,
        )

    try:
        db.transaction(work, provider=deps.get_provider())
    except Exception as audit_exc:
        _logger.error(
            "authorization audit write failed; the request stays denied",
            exc_info=audit_exc,
            extra={
                "outcome": "failed",
                "action": "request.unavailable",
                "target": _PARTY_COLLECTION,
            },
        )
        raise RuntimeError(
            "authorization audit write failed; request stays denied"
        ) from audit_exc
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
    )


def _collection_scope() -> tuple[bool, tuple[list[str], list[str]] | None]:
    """The collection row-filter gate and the caller's resolved directory scope.

    Returns ``(applies, scope)``: ``applies`` is :func:`row_filter_applies`
    (True for a non-admin **user** principal) and ``scope`` is the decision-time
    directory scope ``(assigned_customers, supervised_pm_ids)`` — the shared
    effective coverage (direct assignments ∪ group-covered customers; a program
    manager's supervised union) — resolved **once** through
    ``galaxy_common.directory.customer_scope``. ``scope`` is ``None`` only when
    no row filter applies (admins/M2M see all); a coverage-read failure is
    never swallowed — it maps to TMF 503 ``PolicyServiceUnavailable`` with one
    ``request.unavailable`` audit row (TM-02; threat-model I-6 / E-12 / D-3), so
    a non-admin collection query can never fall back to the unfiltered
    ``row_filter=None`` sentinel."""
    if not row_filter_applies():
        return False, None
    caller = current_caller()
    try:
        scope = customer_scope(
            caller.subject if caller else "",
            caller.roles if caller else (),
            provider=deps.get_provider(),
        )
    except Exception as exc:  # fail closed: audited 503
        raise _fail_closed(exc) from exc
    return True, scope


def _reject_unassigned_filter(customer_filter: str | None, assigned: list[str]) -> None:
    """A PM filtering by an unassigned customer is rejected with a 403."""
    if customer_filter is not None and customer_filter not in assigned:
        raise TmfApiError(
            TmfErrorKind.AUTHORIZATION,
            message="Access denied by policy",
        )


def _authorize_collection(
    directory_scope: tuple[list[str], list[str]] | None = None,
) -> None:
    """One collection decision (``resource=PartyCollection``, no target).

    ``directory_scope`` is the caller's already-resolved directory scope
    (``(assigned_customers, supervised_pm_ids)``) so the Cedar context and the
    collection row-filter share one directory read. It is ``None`` only when no
    row filter applies (admins/M2M), which keeps the delivered decision; a
    row-filtered caller's resolution failure already failed closed (audited
    503) before this call."""
    authorize(
        action=_READ_ACTION,
        resource=_PARTY_COLLECTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
        directory_scope=directory_scope,
    )


def authorize_item(item_id: str, target_customer: str) -> None:
    """The per-item decision (``resource=PartyRecord``, the item's customer)."""
    authorize(
        action=_READ_ACTION,
        resource=_PARTY_RECORD,
        resource_id=item_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


# --------------------------------------------------------------------------
# Customer handlers (TMF629)
# --------------------------------------------------------------------------


def list_customers(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/customerManagement/v5/customer``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _CUSTOMER_FIELDS)
    external_id = parse_filter(request, "externalId")
    name = parse_filter(request, "name")
    applies, scope = _collection_scope()
    _authorize_collection(directory_scope=scope)
    if applies and scope is None:  # defensive: never an unfiltered PM query
        raise _fail_closed()
    assigned = scope[0] if applies and scope is not None else None
    if assigned is not None:
        # The row-filter applies (a PM): filtering by an **unassigned**
        # customer is a 403. The check lives INSIDE the row-filter branch
        # (the delivered ICA-09 pattern), so admins and M2M clients — for
        # whom no row-filter applies — may filter by any customer (test-3).
        _reject_unassigned_filter(external_id, assigned)
    total, rows = db.transaction(
        lambda conn: repository.list_customers(
            conn,
            offset=offset,
            limit=limit,
            external_id=external_id,
            name=name,
            row_filter=assigned,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.customer_to_resource(row, CUSTOMER_BASE_PATH) for row in rows],
        fields,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_customer(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/customerManagement/v5/customer/{id}``."""
    fields = parse_fields(request, _CUSTOMER_FIELDS)
    customer_id = str(uuid_or_404(path_id(request, "customer")))
    row = db.transaction(
        lambda conn: repository.get_customer_by_id(conn, customer_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No customer with id '{customer_id}'"
        )
    # Per-item decision: for a customer the item's customer key is its own
    # external_id (design §6).
    authorize_item(customer_id, str(row["external_id"]))
    resource = events.customer_to_resource(row, CUSTOMER_BASE_PATH)
    return TmfResponse(200, apply_fields_one(resource, fields))


# --------------------------------------------------------------------------
# PartyRole handlers (TMF632)
# --------------------------------------------------------------------------


def list_party_roles(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/partyManagement/v5/partyRole``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _PARTY_ROLE_FIELDS)
    external_id = parse_filter(request, "externalId")
    name = parse_filter(request, "name")
    customer_filter = parse_filter(request, "customerExternalId")
    applies, scope = _collection_scope()
    _authorize_collection(directory_scope=scope)
    if applies and scope is None:  # defensive: never an unfiltered PM query
        raise _fail_closed()
    assigned = scope[0] if applies and scope is not None else None
    if assigned is not None:
        # ICA-09: the unassigned-filter 403 applies to PMs only (test-3).
        _reject_unassigned_filter(customer_filter, assigned)
    total, rows = db.transaction(
        lambda conn: repository.list_party_roles(
            conn,
            offset=offset,
            limit=limit,
            external_id=external_id,
            name=name,
            customer_external_id=customer_filter,
            row_filter=assigned,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.party_role_to_resource(row, PARTY_ROLE_BASE_PATH) for row in rows],
        fields,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_party_role(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/partyManagement/v5/partyRole/{id}``."""
    fields = parse_fields(request, _PARTY_ROLE_FIELDS)
    role_id = str(uuid_or_404(path_id(request, "partyRole")))
    row = db.transaction(
        lambda conn: repository.get_party_role_by_id(conn, role_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No party role with id '{role_id}'"
        )
    authorize_item(role_id, str(row["customer_external_id"]))
    resource = events.party_role_to_resource(row, PARTY_ROLE_BASE_PATH)
    return TmfResponse(200, apply_fields_one(resource, fields))


# --------------------------------------------------------------------------
# Account handlers (TMF666)
# --------------------------------------------------------------------------


def list_accounts(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/accountManagement/v5/account``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _ACCOUNT_FIELDS)
    external_id = parse_filter(request, "externalId")
    name = parse_filter(request, "name")
    customer_filter = parse_filter(request, "customerExternalId")
    applies, scope = _collection_scope()
    _authorize_collection(directory_scope=scope)
    if applies and scope is None:  # defensive: never an unfiltered PM query
        raise _fail_closed()
    assigned = scope[0] if applies and scope is not None else None
    if assigned is not None:
        # ICA-09: the unassigned-filter 403 applies to PMs only (test-3).
        _reject_unassigned_filter(customer_filter, assigned)
    total, rows = db.transaction(
        lambda conn: repository.list_accounts(
            conn,
            offset=offset,
            limit=limit,
            external_id=external_id,
            name=name,
            customer_external_id=customer_filter,
            row_filter=assigned,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.account_to_resource(row, ACCOUNT_BASE_PATH) for row in rows],
        fields,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_account(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/accountManagement/v5/account/{id}``."""
    fields = parse_fields(request, _ACCOUNT_FIELDS)
    account_id = str(uuid_or_404(path_id(request, "account")))
    row = db.transaction(
        lambda conn: repository.get_account_by_id(conn, account_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No account with id '{account_id}'"
        )
    authorize_item(account_id, str(row["customer_external_id"]))
    resource = events.account_to_resource(row, ACCOUNT_BASE_PATH)
    return TmfResponse(200, apply_fields_one(resource, fields))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; reads carry no gateway)
# --------------------------------------------------------------------------

list_customer_handler = tmf_handler(
    list_customers, handler_name="customer.list", auth=auth_config()
)
get_customer_handler = tmf_handler(
    get_customer, handler_name="customer.get", auth=auth_config()
)
list_party_role_handler = tmf_handler(
    list_party_roles, handler_name="partyRole.list", auth=auth_config()
)
get_party_role_handler = tmf_handler(
    get_party_role, handler_name="partyRole.get", auth=auth_config()
)
list_account_handler = tmf_handler(
    list_accounts, handler_name="account.list", auth=auth_config()
)
get_account_handler = tmf_handler(
    get_account, handler_name="account.get", auth=auth_config()
)
