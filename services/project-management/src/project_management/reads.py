"""The list/get handlers for the resources (design §5 — task 4.2).

The five #6 resources (``customerProject`` / ``projectSite`` / ``milestone``
/ ``raItem`` / ``projectTask``) plus the add-project-reporting-and-
appointments reads: ``GET /appointment`` (+ ``GET /appointment/{id}``),
``GET /customerProject/{id}/jeopardySummary`` (the D4 read-time roll-up)
and ``GET /statusReport`` (+ ``GET /statusReport/{id}``).

TMF630 conventions: ``offset``/``limit`` paging with ``X-Total-Count``/
``X-Result-Count``, ``fields=`` as a **post-query projection** (unknown
attribute → 400; it never reaches the SQL text), filters per the contract.

Authorization (design §5, D8 — fail closed):

- **collection reads** — ONE ``readProjectData`` decision (``resource=
  ProjectCollection``, no target) then the PM **row-filter**: for a non-admin
  user principal the query is narrowed to the assigned customers (``WHERE
  customer_external_id = ANY(%s)`` on the project; the sub-resource
  collections inherit the scoping through their project's
  ``customer_external_id`` — the delivered ICA-09 pattern); a PM filtering by
  an **unassigned** customer is rejected with a TMF 403; admins and M2M
  clients see all;
- **direct-item reads** (the five ``get*``) — load the item, resolve its
  project's ``customer_external_id``, then a **per-item** ``readProjectData``
  decision (``resource=ProjectRecord``, ``resource_id=<id>``,
  ``target_customer=<the project's customer>``). An unassigned PM gets a 403
  with **no item data** (T1/T2).
"""

from __future__ import annotations

import uuid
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
from galaxy_common.audit import (
    ACTOR_TYPES,
    PROJECT_MANAGEMENT_ACTIONS,
    PROJECT_MANAGEMENT_ENTITY_TYPES,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import _rows_of
from galaxy_common.policy import authorize

from project_management import deps, domain, events, repository
from project_management.config import BASE_PATH, auth_config

__all__ = [
    "apply_fields",
    "apply_fields_one",
    "audit_to_resource",
    "authorize_item",
    "get_appointment_handler",
    "get_customer_project_handler",
    "get_jeopardy_summary_handler",
    "get_milestone_handler",
    "get_project_site_handler",
    "get_project_task_handler",
    "get_ra_item_handler",
    "get_status_report_handler",
    "list_appointment_handler",
    "list_customer_project_handler",
    "list_customer_projects",
    "list_milestone_handler",
    "list_milestones",
    "list_project_site_handler",
    "list_project_sites",
    "list_project_task_handler",
    "list_project_tasks",
    "list_ra_item_handler",
    "list_ra_items",
    "list_status_report_handler",
    "page_headers",
    "parse_fields",
    "parse_filter",
    "parse_paging",
    "path_id",
    "uuid_or_404",
]

_READ_ACTION = "readProjectData"
_PROJECT_COLLECTION = "ProjectCollection"
_PROJECT_RECORD = "ProjectRecord"

#: TMF630 identity fields always present under ``fields=`` selection. The
#: per-resource contract ``required`` attributes (``domain.*_REQUIRED``)
#: always survive too — the product-ordering convention (PM-DEFECT-1).
_IDENTITY_FIELDS = ("id", "href", "@type")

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
    """A path id as a UUID, or a TMF 404 (a malformed id addresses nothing —
    T4: the ``{id}`` is validated **before** any query)."""
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract
    (bounded — T4). A schema-violating value is **rejected** with a TMF 400 —
    there is no silent clamping."""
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
    naming it (T3). The selection is a **post-query projection** — it never
    reaches the SQL text.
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
    """A query filter value, validated against the contract.

    Every string filter parameter declares ``minLength: 1``; a present-but-
    empty value (``?name=``) violates the contract and is **rejected** with a
    TMF 400. Returns None when the parameter is absent.
    """
    value = request.query.get(name)
    if value is not None and not value:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Filter '{name}' must not be empty",
        )
    return value


def parse_bool_filter(request: TmfRequest, name: str) -> bool | None:
    """A boolean query filter (``jeopardy=true|false``), rejected on any
    other value."""
    value = request.query.get(name)
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"Filter '{name}' must be true or false",
    )


def apply_fields(
    items: list[dict[str, Any]],
    fields: set[str] | None,
    required: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query).

    The identity fields and the resource's contract ``required`` attributes
    (``required``) always survive, so a selection can never strip an
    attribute the response schema mandates (PM-DEFECT-1)."""
    if fields is None:
        return items
    keep = set(_IDENTITY_FIELDS) | set(required) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(
    item: dict[str, Any],
    fields: set[str] | None,
    required: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields, required)[0]


# --------------------------------------------------------------------------
# PM row-filter (the delivered ICA-09 pattern)
# --------------------------------------------------------------------------


def row_filter_applies() -> bool:
    """True for a non-admin **user** principal (a PM); admins and M2M see
    all."""
    caller = current_caller()
    if caller is None:
        return False
    if caller.kind != "user":
        return False
    return "admin" not in caller.roles


def assigned_customers(user_sub: str) -> list[str]:
    """The caller's assigned customer keys (the scoping source of truth —
    ``identity_customer_assignment``, read at decision time; ADR-0011)."""

    def work(conn: Any) -> list[str]:
        rows = _rows_of(
            conn.execute(
                "SELECT customer_key FROM identity_customer_assignment "
                "WHERE user_id = %s",
                (user_sub,),
            )
        )
        return [str(row[0]) for row in rows]

    return db.transaction(work, provider=deps.get_provider())


def _collection_row_filter() -> list[str] | None:
    """The row-filter for a collection read: the PM's assigned customer keys,
    or None (admins/M2M see all)."""
    if not row_filter_applies():
        return None
    caller = current_caller()
    return assigned_customers(caller.subject if caller else "")


def _assigned_project_ids(assigned: list[str]) -> list[str]:
    """The PM's assigned **project** ids (the sub-resource row-filter — the
    scoping inherits through the project's ``customer_external_id``)."""

    def work(conn: Any) -> list[str]:
        project_ids: list[str] = []
        for customer_key in assigned:
            project_ids.extend(
                repository.get_project_ids_by_customer(conn, customer_key)
            )
        return project_ids

    return db.transaction(work, provider=deps.get_provider())


def _reject_unassigned_filter(customer_filter: str | None, assigned: list[str]) -> None:
    """A PM filtering by an unassigned customer is rejected with a 403."""
    if customer_filter is not None and customer_filter not in assigned:
        raise domain.forbidden()


def _authorize_collection() -> None:
    """One collection decision (``resource=ProjectCollection``, no target)."""
    authorize(
        action=_READ_ACTION,
        resource=_PROJECT_COLLECTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def authorize_item(item_id: str, target_customer: str) -> None:
    """The per-item decision (``resource=ProjectRecord``, the item's
    customer)."""
    authorize(
        action=_READ_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=item_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _project_customer(conn: Any, project_id: str) -> str | None:
    """The project's ``customer_external_id`` (the per-item decision target
    for a sub-resource item)."""
    project = repository.get_project_by_id(conn, project_id)
    if project is None:
        return None
    return str(project["customer_external_id"])


def _subresource_project_ids(
    *, customer_project_filter: str | None
) -> tuple[str | None, list[str] | None]:
    """The ``(customer_project_id filter, project_ids row-filter)`` pair for
    a sub-resource collection read.

    A PM filtering by a ``customerProjectId`` whose project belongs to an
    **unassigned** customer is rejected with a 403 (no data); otherwise the
    query is narrowed to the PM's assigned project ids. Admins/M2M get
    ``(filter, None)`` — no row-filter.
    """
    if not row_filter_applies():
        return customer_project_filter, None
    assigned = _collection_row_filter() or []
    if customer_project_filter is not None:

        def work(conn: Any) -> str | None:
            return _project_customer(conn, customer_project_filter)

        customer = db.transaction(work, provider=deps.get_provider())
        if customer is None or customer not in assigned:
            # Unknown project or unassigned customer — both refuse with a 403
            # (an unassigned customer's project must not be confirmed to
            # exist; T1).
            raise domain.forbidden()
        return customer_project_filter, None
    return None, _assigned_project_ids(assigned)


# --------------------------------------------------------------------------
# Site services (the per-site roll-up view)
# --------------------------------------------------------------------------


def _site_services(conn: Any, site_id: str) -> list[dict[str, Any]]:
    """The ``SiteService[]`` entries of one site: the order items of the
    orders covering the site, with their rolled-up fulfillment status (the
    item state mirrors the order state — D4)."""
    services: list[dict[str, Any]] = []
    for order in repository.order_rows_for_site(conn, site_id):
        order_id = str(order["order_id"])
        for item in repository.get_order_items(conn, str(order["id"])):
            services.append(
                {
                    "orderItemId": str(item["order_item_id"]),
                    "orderId": order_id,
                    "fulfillmentStatus": str(item["state"]),
                }
            )
    return services


# --------------------------------------------------------------------------
# customerProject handlers
# --------------------------------------------------------------------------


def list_customer_projects(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/customerProject``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.CUSTOMER_PROJECT_FIELDS)
    customer_filter = parse_filter(request, "customerExternalId")
    state = parse_filter(request, "state")
    if state is not None and state not in ("active", "closed"):
        raise domain.invalid_input("state must be one of active, closed")
    _authorize_collection()
    assigned = _collection_row_filter()
    if assigned is not None:
        # The row-filter applies (a PM): filtering by an **unassigned**
        # customer is a 403 (the delivered ICA-09 pattern).
        _reject_unassigned_filter(customer_filter, assigned)
    total, rows = db.transaction(
        lambda conn: repository.list_projects(
            conn,
            offset=offset,
            limit=limit,
            customer_external_id=customer_filter,
            state=state,
            row_filter=assigned,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.project_to_resource(row, BASE_PATH) for row in rows],
        fields,
        domain.CUSTOMER_PROJECT_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_customer_project(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/customerProject/{id}``."""
    fields = parse_fields(request, domain.CUSTOMER_PROJECT_FIELDS)
    project_id = str(uuid_or_404(path_id(request, "customerProject")))
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("customer project", project_id)
    # Per-item decision: the project's own customer (T1).
    authorize_item(project_id, str(row["customer_external_id"]))
    resource = events.project_to_resource(row, BASE_PATH)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.CUSTOMER_PROJECT_REQUIRED)
    )


# --------------------------------------------------------------------------
# projectSite handlers (read-only)
# --------------------------------------------------------------------------


def list_project_sites(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/projectSite``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_SITE_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )

    def work(
        conn: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        total, rows = repository.list_sites(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            project_ids=project_ids,
        )
        services = {
            str(row["id"]): _site_services(conn, str(row["id"])) for row in rows
        }
        return total, rows, services

    total, rows, services = db.transaction(work, provider=deps.get_provider())
    items = apply_fields(
        [
            events.site_to_resource(row, BASE_PATH, services.get(str(row["id"]), []))
            for row in rows
        ],
        fields,
        domain.PROJECT_SITE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_site(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/projectSite/{id}``."""
    fields = parse_fields(request, domain.PROJECT_SITE_FIELDS)
    site_id = str(uuid_or_404(path_id(request, "projectSite")))

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
        row = repository.get_site_by_id(conn, site_id)
        if row is None:
            return None, None, []
        customer = _project_customer(conn, str(row["customer_project_id"]))
        return row, customer, _site_services(conn, site_id)

    row, customer, services = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("project site", site_id)
    authorize_item(site_id, customer)
    resource = events.site_to_resource(row, BASE_PATH, services)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.PROJECT_SITE_REQUIRED)
    )


# --------------------------------------------------------------------------
# milestone handlers (read-only)
# --------------------------------------------------------------------------


def _milestone_resource(conn: Any, row: dict[str, Any]) -> dict[str, Any]:
    order_id = repository.get_order_id_by_row(conn, str(row["order_project_id"]))
    return events.milestone_to_resource(row, BASE_PATH, order_id)


def list_milestones(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/milestone``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.MILESTONE_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    state = parse_filter(request, "state")
    if state is not None and state not in ("pending", "achieved"):
        raise domain.invalid_input("state must be one of pending, achieved")
    jeopardy = parse_bool_filter(request, "jeopardy")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )

    def work(conn: Any) -> tuple[int, list[dict[str, Any]]]:
        total, rows = repository.list_milestones(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            state=state,
            jeopardy=jeopardy,
            project_ids=project_ids,
        )
        return total, rows

    total, rows = db.transaction(work, provider=deps.get_provider())

    def with_order_ids(conn: Any) -> list[dict[str, Any]]:
        return [_milestone_resource(conn, row) for row in rows]

    items = apply_fields(
        db.transaction(with_order_ids, provider=deps.get_provider()),
        fields,
        domain.MILESTONE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_milestone(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/milestone/{id}``."""
    fields = parse_fields(request, domain.MILESTONE_FIELDS)
    milestone_id = str(uuid_or_404(path_id(request, "milestone")))

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
        row = repository.get_milestone_by_id(conn, milestone_id)
        if row is None:
            return None, None, None
        customer = _project_customer(conn, str(row["customer_project_id"]))
        return row, customer, _milestone_resource(conn, row)

    row, customer, resource = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None or resource is None:
        raise domain.not_found("milestone", milestone_id)
    authorize_item(milestone_id, customer)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.MILESTONE_REQUIRED)
    )


# --------------------------------------------------------------------------
# raItem handlers
# --------------------------------------------------------------------------


def list_ra_items(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/raItem``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.RA_ITEM_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    ra_type = parse_filter(request, "raType")
    if ra_type is not None and ra_type not in domain.RA_TYPES:
        raise domain.invalid_input(
            f"raType must be one of {', '.join(domain.RA_TYPES)}"
        )
    status = parse_filter(request, "status")
    if status is not None and status not in domain.RA_STATUSES:
        raise domain.invalid_input(
            f"status must be one of {', '.join(domain.RA_STATUSES)}"
        )
    site_id = parse_filter(request, "siteId")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )
    total, rows = db.transaction(
        lambda conn: repository.list_ra_items(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            ra_type=ra_type,
            status=status,
            site_id=site_id,
            project_ids=project_ids,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.ra_item_to_resource(row, BASE_PATH) for row in rows],
        fields,
        domain.RA_ITEM_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_ra_item(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/raItem/{id}``."""
    fields = parse_fields(request, domain.RA_ITEM_FIELDS)
    item_id = str(uuid_or_404(path_id(request, "raItem")))

    def work(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
        row = repository.get_ra_item_by_id(conn, item_id)
        if row is None:
            return None, None
        return row, _project_customer(conn, str(row["customer_project_id"]))

    row, customer = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("ra item", item_id)
    authorize_item(item_id, customer)
    resource = events.ra_item_to_resource(row, BASE_PATH)
    return TmfResponse(200, apply_fields_one(resource, fields, domain.RA_ITEM_REQUIRED))


# --------------------------------------------------------------------------
# projectTask handlers
# --------------------------------------------------------------------------


def list_project_tasks(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/projectTask``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.PROJECT_TASK_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    status = parse_filter(request, "status")
    if status is not None and status not in domain.TASK_STATUSES:
        raise domain.invalid_input(
            f"status must be one of {', '.join(domain.TASK_STATUSES)}"
        )
    site_id = parse_filter(request, "siteId")
    owner = parse_filter(request, "owner")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )
    total, rows = db.transaction(
        lambda conn: repository.list_tasks(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            status=status,
            site_id=site_id,
            owner=owner,
            project_ids=project_ids,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.task_to_resource(row, BASE_PATH) for row in rows],
        fields,
        domain.PROJECT_TASK_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_task(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/projectTask/{id}``."""
    fields = parse_fields(request, domain.PROJECT_TASK_FIELDS)
    item_id = str(uuid_or_404(path_id(request, "projectTask")))

    def work(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
        row = repository.get_task_by_id(conn, item_id)
        if row is None:
            return None, None
        return row, _project_customer(conn, str(row["customer_project_id"]))

    row, customer = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("project task", item_id)
    authorize_item(item_id, customer)
    resource = events.task_to_resource(row, BASE_PATH)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.PROJECT_TASK_REQUIRED)
    )


# --------------------------------------------------------------------------
# appointment handlers (add-project-reporting-and-appointments — design §5)
# --------------------------------------------------------------------------


def list_appointments(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/appointment`` — bounded paging,
    filters ``customerProjectId``/``siteId``/``status``, ``fields=``
    allow-list; PM collections row-filter to assigned customers (ICA-09)."""
    # Function-level import: reads ↔ appointments would otherwise form a
    # top-level import cycle (appointments imports reads for the path
    # helpers); both use each other's attributes at request time only.
    from project_management import appointments

    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.APPOINTMENT_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    site_id = parse_filter(request, "siteId")
    status = parse_filter(request, "status")
    if status is not None and status not in appointments.APPOINTMENT_STATUSES:
        raise domain.invalid_input(
            f"status must be one of {', '.join(appointments.APPOINTMENT_STATUSES)}"
        )
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )
    total, rows = db.transaction(
        lambda conn: repository.list_appointments(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            site_id=site_id,
            status=status,
            project_ids=project_ids,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.appointment_to_resource(row, BASE_PATH) for row in rows],
        fields,
        domain.APPOINTMENT_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_appointment(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/appointment/{id}`` — per-item
    ``readProjectData`` decision resolving the appointment's project
    customer; an unassigned PM gets a 403 with **no item data**."""
    fields = parse_fields(request, domain.APPOINTMENT_FIELDS)
    appointment_id = str(uuid_or_404(path_id(request, "appointment")))

    def work(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
        row = repository.get_appointment_by_id(conn, appointment_id)
        if row is None:
            return None, None
        return row, _project_customer(conn, str(row["customer_project_id"]))

    row, customer = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("appointment", appointment_id)
    authorize_item(appointment_id, customer)
    resource = events.appointment_to_resource(row, BASE_PATH)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.APPOINTMENT_REQUIRED)
    )


def get_jeopardy_summary(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/customerProject/{id}/jeopardySummary``
    — the D4 read-time roll-up behind the per-item Cedar decision: the
    scoping decision happens **before** any aggregation query (R8) and the
    queries are scoped to the requested project only."""
    project_id = str(uuid_or_404(path_id(request, "customerProject")))
    row = db.transaction(
        lambda conn: repository.get_project_by_id(conn, project_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("customer project", project_id)
    authorize_item(project_id, str(row["customer_external_id"]))

    def work(conn: Any) -> Any:
        # Function-level import: reads ↔ reports would otherwise form a
        # top-level import cycle (reports imports reads for the path
        # helpers); both use each other's attributes at request time only.
        from project_management import reports

        milestone_rows, order_site_rows, site_rows = repository.jeopardy_rollup_inputs(
            conn, project_id=project_id
        )
        return reports.aggregate_jeopardy(
            project_id=project_id,
            milestone_rows=milestone_rows,
            order_site_rows=order_site_rows,
            site_rows=site_rows,
        )

    summary = db.transaction(work, provider=deps.get_provider())
    return TmfResponse(200, summary.model_dump(mode="json"))


# --------------------------------------------------------------------------
# statusReport handlers (add-project-reporting-and-appointments — design §5)
# --------------------------------------------------------------------------


def list_status_reports(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/statusReport`` — filter
    ``customerProjectId``, **newest first** (the
    ``(customer_project_id, generated_at DESC)`` index); PM collections
    row-filter to assigned customers (ICA-09)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, domain.STATUS_REPORT_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )
    total, rows = db.transaction(
        lambda conn: repository.list_status_reports(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            project_ids=project_ids,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [events.status_report_to_resource(row, BASE_PATH) for row in rows],
        fields,
        domain.STATUS_REPORT_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_status_report(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/statusReport/{id}`` — per-item
    ``readProjectData`` decision via the report's project."""
    fields = parse_fields(request, domain.STATUS_REPORT_FIELDS)
    report_id = str(uuid_or_404(path_id(request, "statusReport")))

    def work(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
        row = repository.get_status_report_by_id(conn, report_id)
        if row is None:
            return None, None
        return row, _project_customer(conn, str(row["customer_project_id"]))

    row, customer = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None:
        raise domain.not_found("status report", report_id)
    authorize_item(report_id, customer)
    resource = events.status_report_to_resource(row, BASE_PATH)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.STATUS_REPORT_REQUIRED)
    )


# --------------------------------------------------------------------------
# Audit-history read surface (add-entity-audit-trail — design › Handlers)
# --------------------------------------------------------------------------
# The filter enums mirror the component's DDL CHECK vocabularies exactly (the
# shared ``galaxy_common.audit`` constants — cross-checked against the DDL in
# py-common's test_audit.py and the contract enums in the contract tests).

_AUDIT_ENTITY_TYPES: frozenset[str] = PROJECT_MANAGEMENT_ENTITY_TYPES
_AUDIT_ACTIONS: frozenset[str] = PROJECT_MANAGEMENT_ACTIONS
_AUDIT_ACTOR_TYPES: frozenset[str] = ACTOR_TYPES

#: The ``fields=`` allow-list — every attribute of the contract's AuditRecord
#: schema. An unknown attribute is a TMF 400; the selection is a post-query
#: projection and never reaches the SQL text.
_AUDIT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "entityType",
        "entityId",
        "orderId",
        "action",
        "actorId",
        "actorType",
        "correlationId",
        "oldValues",
        "newValues",
        "context",
        "recordedAt",
    }
)

#: The contract ``AuditRecord`` schema's ``required`` attributes — always
#: present under ``fields=`` selection (the projection can never produce a
#: schema-violating body — the m-0900 lesson; ``apply_fields`` also keeps the
#: TMF630 identity fields ``id``/``href``/``@type``).
_AUDIT_IDENTITY_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "entityType",
        "entityId",
        "action",
        "actorId",
        "actorType",
        "correlationId",
        "recordedAt",
    }
)


def _audit_enum_filter(
    request: TmfRequest, name: str, allowed: frozenset[str]
) -> str | None:
    """An enum query filter, validated against the contract enum (an invalid
    or empty value is a schema violation → 400)."""
    value = parse_filter(request, name)
    if value is not None and value not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} filter must be one of the {name} values",
        )
    return value


def _audit_datetime_filter(request: TmfRequest, name: str) -> datetime | None:
    """An RFC 3339 date-time query filter (``createdFrom``/``createdTo`` — the
    inclusive bounds of ``recordedAt``). A malformed value is a schema
    violation → 400 (design › Error model)."""
    value = parse_filter(request, name)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be an RFC 3339 date-time",
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def audit_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map a ``project_audit_record`` row to the contract's ``AuditRecord``
    shape (add-entity-audit-trail — the read-only, Galaxy-internal TMF630-style
    resource). ``orderId`` is present only when the entry carries one (always
    NULL for PM — PM entities are not order-keyed).

    ``href`` (RC-AUD-4, documented convention): the entry's canonical
    resource path ``/auditRecord/{id}``. The contract deliberately declares
    NO retrieve operation — the collection is the routed surface and a GET on
    the subpath answers 404 — so ``href`` names the entry's identity rather
    than a routable link (the contract examples pin this shape; pointing it
    at the collection URI instead is a contract-side decision, left to the
    contract owner)."""
    recorded_at = row["recorded_at"]
    body: dict[str, Any] = {
        "id": row["id"],
        "href": f"{BASE_PATH}/auditRecord/{row['id']}",
        "@type": "AuditRecord",
        "entityType": row["entity_type"],
        "entityId": row["entity_id"],
        "action": row["action"],
        "actorId": row["actor_id"],
        "actorType": row["actor_type"],
        "correlationId": row["correlation_id"],
        "oldValues": row["old_values"],
        "newValues": row["new_values"],
        "context": row["context"],
        "recordedAt": (
            recorded_at.isoformat()
            if isinstance(recorded_at, datetime)
            else recorded_at
        ),
    }
    if row.get("order_id") is not None:
        body["orderId"] = row["order_id"]
    return body


def list_audit_record(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/auditRecord`` — the read-only audit
    trail of sites, tasks and RAID items, ``recorded_at`` descending,
    filterable by ``entityId`` / ``entityType`` / ``action`` / ``actorId`` /
    ``actorType`` / ``createdFrom`` / ``createdTo``, TMF630 paging and
    ``fields=`` selection. **No ``orderId`` filter** (PM entities are not
    order-keyed).

    Authorization is inherited unchanged (ICA-09, ADR-0011): a read with
    ``entityId`` first makes the collection-level ``readProjectData``
    decision (a denied caller is refused 403 before any existence check —
    m-2107), then resolves the entity → parent project →
    ``customer_external_id`` and makes the per-item ``readProjectData``
    decision (unassigned caller →
    403 with **no entries disclosed**, unknown entity → 404); a collection read
    without ``entityId`` makes one collection decision and is **row-filtered to
    the assigned projects** (listing cannot leak other customers' entities).
    Validation order: ``fields=`` allow-list + filter validation (400) →
    authorize (403/503) → entity existence (404) → query (200)."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _AUDIT_FIELDS)
    entity_id = parse_filter(request, "entityId")
    entity_type = _audit_enum_filter(request, "entityType", _AUDIT_ENTITY_TYPES)
    action = _audit_enum_filter(request, "action", _AUDIT_ACTIONS)
    actor_id = parse_filter(request, "actorId")
    actor_type = _audit_enum_filter(request, "actorType", _AUDIT_ACTOR_TYPES)
    created_from = _audit_datetime_filter(request, "createdFrom")
    created_to = _audit_datetime_filter(request, "createdTo")

    entity_ids: list[str] | None = None
    if entity_id is not None:
        # Collection-level decision FIRST (TEST-AUD-2/m-2107): a caller the
        # policy denies is refused 403 before any existence check, so probing
        # an unknown entityId is not an existence oracle. Then per-item
        # ICA-09: resolve entity → project → customer (404 when unknown),
        # then the per-item readProjectData decision (403 unassigned).
        _authorize_collection()
        customer = db.transaction(
            lambda conn: repository.audit_entity_project_customer(
                conn, entity_id, entity_type
            ),
            provider=deps.get_provider(),
        )
        if customer is None:
            raise domain.not_found("audit entity", entity_id)
        authorize_item(entity_id, customer)
    else:
        # Collection: one collection decision + the assigned-project row-filter.
        _authorize_collection()
        assigned = _collection_row_filter()
        if assigned is not None:
            project_ids = _assigned_project_ids(assigned)
            entity_ids = db.transaction(
                lambda conn: repository.audit_entity_ids_under_projects(
                    conn, project_ids
                ),
                provider=deps.get_provider(),
            )

    total, rows = db.transaction(
        lambda conn: repository.list_audit_records(
            conn,
            entity_id=entity_id,
            entity_type=entity_type,
            action=action,
            actor_id=actor_id,
            actor_type=actor_type,
            created_from=created_from,
            created_to=created_to,
            entity_ids=entity_ids,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [audit_to_resource(row) for row in rows], fields, _AUDIT_IDENTITY_FIELDS
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; reads carry no gateway)
# --------------------------------------------------------------------------

list_customer_project_handler = tmf_handler(
    list_customer_projects, handler_name="customerProject.list", auth=auth_config()
)
get_customer_project_handler = tmf_handler(
    get_customer_project, handler_name="customerProject.get", auth=auth_config()
)
list_project_site_handler = tmf_handler(
    list_project_sites, handler_name="projectSite.list", auth=auth_config()
)
get_project_site_handler = tmf_handler(
    get_project_site, handler_name="projectSite.get", auth=auth_config()
)
list_milestone_handler = tmf_handler(
    list_milestones, handler_name="milestone.list", auth=auth_config()
)
get_milestone_handler = tmf_handler(
    get_milestone, handler_name="milestone.get", auth=auth_config()
)
list_ra_item_handler = tmf_handler(
    list_ra_items, handler_name="raItem.list", auth=auth_config()
)
get_ra_item_handler = tmf_handler(
    get_ra_item, handler_name="raItem.get", auth=auth_config()
)
list_project_task_handler = tmf_handler(
    list_project_tasks, handler_name="projectTask.list", auth=auth_config()
)
get_project_task_handler = tmf_handler(
    get_project_task, handler_name="projectTask.get", auth=auth_config()
)
list_appointment_handler = tmf_handler(
    list_appointments, handler_name="appointment.list", auth=auth_config()
)
get_appointment_handler = tmf_handler(
    get_appointment, handler_name="appointment.get", auth=auth_config()
)
get_jeopardy_summary_handler = tmf_handler(
    get_jeopardy_summary,
    handler_name="customerProject.jeopardySummary",
    auth=auth_config(),
)
list_status_report_handler = tmf_handler(
    list_status_reports, handler_name="statusReport.list", auth=auth_config()
)
get_status_report_handler = tmf_handler(
    get_status_report, handler_name="statusReport.get", auth=auth_config()
)
list_audit_record_handler = tmf_handler(
    list_audit_record, handler_name="auditRecord.list", auth=auth_config()
)
