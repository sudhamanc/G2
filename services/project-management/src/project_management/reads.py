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
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
from galaxy_common.scheduling import (
    Basis,
    ProductFacts,
    ProjectDerivedStatus,
    ProjectFacts,
    ServiceFacts,
    aggregate_site_status,
    derive_project_status,
    site_and_milestone_forecast,
    site_lead_time_days,
    sla_basis,
)
from galaxy_common.scheduling_config import get_scheduling_defaults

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

#: add-four-date-model (task 4.8): the ``fields=`` allow-lists extended with
#: the four dates, SLA basis + source, derived status, site lead time and the
#: forecast-override attributes (contract › ProjectSiteFields /
#: MilestoneFields). The delivered ``domain`` sets remain the base vocabulary.
_PROJECT_SITE_READ_FIELDS = domain.PROJECT_SITE_FIELDS | frozenset(
    {
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "siteLeadTimeDays",
        "derivedStatus",
    }
)
_MILESTONE_READ_FIELDS = domain.MILESTONE_FIELDS | frozenset(
    {
        "requestedDate",
        "committedDate",
        "forecastDate",
        "computedForecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "forecastOverridden",
        "forecastOverride",
    }
)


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
# add-four-date-model (task 4.8): read-time derivation helpers
# --------------------------------------------------------------------------


#: The read-time clock seam (tests freeze it; production uses UTC now).
def _now() -> datetime:
    return datetime.now(UTC)


def _to_utc(value: Any) -> datetime | None:
    """Coerce a stored ISO string or ``datetime`` to a tz-aware UTC instant;
    missing or unparseable values yield None."""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _max_dt(values: Iterable[datetime | None]) -> datetime | None:
    """Latest of the non-None datetimes, or None."""
    result: datetime | None = None
    for value in values:
        if value is not None and (result is None or value > result):
            result = value
    return result


def _min_dt(values: Iterable[datetime | None]) -> datetime | None:
    """Earliest of the non-None datetimes, or None."""
    result: datetime | None = None
    for value in values:
        if value is not None and (result is None or value < result):
            result = value
    return result


def _dependency_map(dependencies: Any) -> dict[str, tuple[str, ...]]:
    """Map each product/item key to its prerequisite keys from the opaque
    ``product_dependencies`` edge snapshot (``reliesOn``/``dependsOn`` only)."""
    mapped: dict[str, list[str]] = {}
    if isinstance(dependencies, list):
        for edge in dependencies:
            if not isinstance(edge, dict):
                continue
            item_id = edge.get("itemId")
            depends_on = edge.get("dependsOnItemId")
            relationship_type = edge.get("relationshipType")
            if relationship_type not in ("reliesOn", "dependsOn"):
                continue
            if not isinstance(item_id, str) or not isinstance(depends_on, str):
                continue
            mapped.setdefault(item_id, []).append(depends_on)
    return {key: tuple(values) for key, values in mapped.items()}


def _order_snapshot(
    order: dict[str, Any] | None, default_lead_time_days: int
) -> tuple[datetime | None, int, datetime | None, str]:
    """``(acceptance_date, lead_time_days, committed_date, order_state)`` from
    an order row (the snapshotted lead time falls back to the platform
    default for legacy rows)."""
    record = order or {}
    acceptance = _to_utc(record.get("acceptance_date"))
    lead_raw = record.get("lead_time_days")
    lead_time_days = int(lead_raw) if lead_raw is not None else default_lead_time_days
    committed = _to_utc(record.get("expected_completion_date"))
    state = str(record.get("order_state") or "")
    return acceptance, lead_time_days, committed, state


def _resolve_basis(
    *,
    acceptance_date: datetime | None,
    lead_time_days: int,
    committed_date: datetime | None,
    stored_basis_date: Any,
    stored_basis_source: Any,
) -> tuple[datetime | None, int, datetime | None, Basis]:
    """The SLA basis recomputed from the stored facts with the shared module.

    When the order snapshot lacks both the commitment and the acceptance
    anchor, the persisted basis columns (lazy-backfill / seeded facts) are
    used to reconstruct the facts so the read stays exact."""
    acceptance = acceptance_date
    committed = committed_date
    stored_date = _to_utc(stored_basis_date)
    if acceptance is None and committed is None and stored_date is not None:
        source = str(stored_basis_source or "")
        if source == "committed":
            committed = stored_date
        elif source == "leadTimeFallback":
            acceptance = stored_date - timedelta(days=lead_time_days)
    basis = sla_basis(
        acceptance_date=acceptance,
        lead_time_days=lead_time_days,
        committed_date=committed,
    )
    return acceptance, lead_time_days, committed, basis


def _forecast_override_resource(
    row: dict[str, Any], override_date: datetime | None
) -> dict[str, Any] | None:
    """The active ``ForecastOverride`` object, or None when not overridden."""
    if override_date is None:
        return None
    return {
        "forecastDate": domain.iso(override_date),
        "reason": row.get("forecast_override_reason"),
        "actor": row.get("forecast_override_actor"),
        "overriddenAt": domain.iso(_to_utc(row.get("forecast_override_at"))),
    }


@dataclass(frozen=True)
class _ServiceRead:
    """One site service's read-time resource and derivation facts."""

    resource: dict[str, Any]
    facts: ServiceFacts
    status: ProjectDerivedStatus
    requested: datetime | None
    committed: datetime | None
    actual: datetime | None
    complete: bool


def _site_service_read(
    *,
    item: dict[str, Any],
    order: dict[str, Any],
    site_id: str,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
    base_path: str,
) -> _ServiceRead:
    """Build one ``SiteService`` read model and its derivation facts.

    The effective forecast is the active override when set, else the stored
    computed forecast; the derived status is recomputed exactly at read time
    with ``galaxy_common.scheduling`` and the live at-risk window."""
    order_state = str(order.get("order_state") or "")
    acceptance, lead_time_days, order_committed, _ = _order_snapshot(
        order, default_lead_time_days
    )
    requested = _to_utc(item.get("requested_date")) or _to_utc(
        order.get("requested_completion_date")
    )
    committed = _to_utc(item.get("committed_date")) or order_committed
    acceptance, lead_time_days, committed_resolved, basis = _resolve_basis(
        acceptance_date=acceptance,
        lead_time_days=lead_time_days,
        committed_date=committed,
        stored_basis_date=item.get("sla_basis_date"),
        stored_basis_source=item.get("sla_basis_source"),
    )
    if committed is None:
        committed = committed_resolved
    state = str(item.get("state") or "")
    actual = _to_utc(item.get("actual_date"))
    complete = state == "completed" or actual is not None
    override_date = _to_utc(item.get("forecast_override_date"))
    computed_forecast = _to_utc(item.get("computed_forecast_date"))
    if complete and actual is not None:
        computed_forecast = actual
    effective_forecast = (
        override_date if override_date is not None else computed_forecast
    )
    status = derive_project_status(
        facts=ProjectFacts(
            order_state=order_state,
            acceptance_date=acceptance,
            lead_time_days=lead_time_days,
            committed_date=committed,
            complete=complete,
            computed_forecast_date=computed_forecast,
            forecast_override_date=override_date,
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    item_id = str(item["id"])
    resource: dict[str, Any] = {
        "id": item_id,
        "href": f"{base_path}/siteService/{item_id}",
        "orderItemId": str(item["order_item_id"]),
        "orderId": str(order["order_id"]),
        "siteId": site_id,
        "fulfillmentStatus": state,
        "requestedDate": domain.iso(requested),
        "committedDate": domain.iso(committed),
        "forecastDate": domain.iso(effective_forecast),
        "computedForecastDate": domain.iso(computed_forecast),
        "actualDate": domain.iso(actual),
        "slaBasisDate": domain.iso(basis.basis_date),
        "slaBasisSource": basis.source.value if basis.source is not None else None,
        "derivedStatus": status.value,
        "forecastOverridden": override_date is not None,
    }
    override_resource = _forecast_override_resource(item, override_date)
    if override_resource is not None:
        resource["forecastOverride"] = override_resource
    return _ServiceRead(
        resource=resource,
        facts=ServiceFacts(
            key=item_id,
            computed_forecast_date=computed_forecast,
            forecast_override_date=override_date,
            actual_date=actual,
            complete=complete,
        ),
        status=status,
        requested=requested,
        committed=committed,
        actual=actual,
        complete=complete,
    )


@dataclass(frozen=True)
class _SiteView:
    """One project site's read-time services and aggregate dates/status."""

    services: list[dict[str, Any]]
    requested: datetime | None
    committed: datetime | None
    forecast: datetime | None
    actual: datetime | None
    basis: Basis
    lead_time_days: int | None
    derived_status: ProjectDerivedStatus


def _site_view(
    conn: Any,
    site_id: str,
    *,
    site_row: dict[str, Any] | None,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
    base_path: str,
) -> _SiteView:
    """Recompute a site's services and aggregate roll-up at read time.

    Mirrors the projection: site lead time is the longest-path sum over the
    site's products, the site forecast is the latest effective completion of
    its services, and the derived status aggregates the recomputed service
    statuses through ``galaxy_common.scheduling``."""
    stored = site_row or {}
    service_reads: list[_ServiceRead] = []
    lead_products: list[ProductFacts] = []
    requested_candidates: list[datetime | None] = []
    committed_candidates: list[datetime | None] = []
    actual_candidates: list[datetime | None] = []
    acceptance_candidates: list[datetime | None] = []
    for order in repository.order_rows_for_site(conn, site_id):
        order_row_id = str(order["id"])
        order_acceptance, span_lead, _, _ = _order_snapshot(
            order, default_lead_time_days
        )
        if order_acceptance is not None:
            acceptance_candidates.append(order_acceptance)
        dependency_map = _dependency_map(order.get("product_dependencies"))
        items = repository.get_order_items(conn, order_row_id)
        item_keys = {str(item["order_item_id"]) for item in items}
        for item in items:
            item_key = str(item["order_item_id"])
            lead_products.append(
                ProductFacts(
                    key=f"{order_row_id}:{item_key}",
                    depends_on=tuple(
                        f"{order_row_id}:{dep}"
                        for dep in dependency_map.get(item_key, ())
                        if dep in item_keys
                    ),
                    lead_time_days=span_lead,
                )
            )
            service = _site_service_read(
                item=item,
                order=order,
                site_id=site_id,
                now=now,
                at_risk_window_days=at_risk_window_days,
                default_lead_time_days=default_lead_time_days,
                base_path=base_path,
            )
            service_reads.append(service)
            requested_candidates.append(service.requested)
            committed_candidates.append(service.committed)
            actual_candidates.append(service.actual)
    services = [service.resource for service in service_reads]
    statuses = [service.status for service in service_reads]
    site_lead_time = site_lead_time_days(products=lead_products)
    site_lead_value: int | None = site_lead_time if site_lead_time > 0 else None
    requested = _max_dt(requested_candidates)
    committed = _max_dt(committed_candidates)
    forecast = site_and_milestone_forecast(
        services=[service.facts for service in service_reads]
    )
    actual: datetime | None = None
    if (
        service_reads
        and all(service.complete for service in service_reads)
        and all(service.actual is not None for service in service_reads)
    ):
        actual = _max_dt([service.actual for service in service_reads])
    if requested is None:
        requested = _to_utc(stored.get("requested_date"))
    stored_committed = _to_utc(stored.get("committed_date"))
    if committed is None:
        committed = stored_committed
    site_acceptance = _min_dt(acceptance_candidates)
    _, _, committed_resolved, basis = _resolve_basis(
        acceptance_date=site_acceptance,
        lead_time_days=site_lead_time,
        committed_date=committed,
        stored_basis_date=stored.get("sla_basis_date"),
        stored_basis_source=stored.get("sla_basis_source"),
    )
    if committed is None:
        committed = committed_resolved
    if forecast is None:
        forecast = _to_utc(stored.get("computed_forecast_date"))
    if actual is None:
        actual = _to_utc(stored.get("actual_date"))
    if site_lead_value is None:
        stored_lead = stored.get("site_lead_time_days")
        if stored_lead is not None:
            site_lead_value = int(stored_lead)
    if service_reads:
        derived_status = aggregate_site_status(service_statuses=statuses)
    else:
        stored_status = stored.get("derived_status")
        if (
            isinstance(stored_status, str)
            and stored_status in repository.PROJECT_DERIVED_STATUSES
        ):
            derived_status = ProjectDerivedStatus(stored_status)
        else:
            derived_status = ProjectDerivedStatus.on_track
    return _SiteView(
        services=services,
        requested=requested,
        committed=committed,
        forecast=forecast,
        actual=actual,
        basis=basis,
        lead_time_days=site_lead_value,
        derived_status=derived_status,
    )


def _site_resource(
    row: dict[str, Any], view: _SiteView, base_path: str
) -> dict[str, Any]:
    """The ``ProjectSite`` read model: the delivered resource plus the four
    dates, SLA basis + source, site lead time and derived status."""
    resource = events.site_to_resource(row, base_path, view.services)
    resource["requestedDate"] = domain.iso(view.requested)
    resource["committedDate"] = domain.iso(view.committed)
    resource["forecastDate"] = domain.iso(view.forecast)
    resource["actualDate"] = domain.iso(view.actual)
    resource["slaBasisDate"] = domain.iso(view.basis.basis_date)
    resource["slaBasisSource"] = (
        view.basis.source.value if view.basis.source is not None else None
    )
    resource["siteLeadTimeDays"] = view.lead_time_days
    resource["derivedStatus"] = view.derived_status.value
    return resource


def _load_order_for_row(
    conn: Any, order_project_id: str
) -> tuple[str | None, dict[str, Any] | None]:
    """The TMF order id and order row of a ``project_order`` link row."""
    order_id = repository.get_order_id_by_row(conn, order_project_id)
    if order_id is None:
        return None, None
    return order_id, repository.get_order_by_order_id(conn, order_id)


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
    fields = parse_fields(request, _PROJECT_SITE_READ_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    _authorize_collection()
    project_filter, project_ids = _subresource_project_ids(
        customer_project_filter=project_filter
    )
    defaults = get_scheduling_defaults()
    clock = _now()

    def work(
        conn: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, _SiteView]]:
        total, rows = repository.list_sites(
            conn,
            offset=offset,
            limit=limit,
            customer_project_id=project_filter,
            project_ids=project_ids,
        )
        views = {
            str(row["id"]): _site_view(
                conn,
                str(row["id"]),
                site_row=row,
                now=clock,
                at_risk_window_days=defaults.at_risk_window_days,
                default_lead_time_days=defaults.default_lead_time_days,
                base_path=BASE_PATH,
            )
            for row in rows
        }
        return total, rows, views

    total, rows, views = db.transaction(work, provider=deps.get_provider())
    items = apply_fields(
        [_site_resource(row, views[str(row["id"])], BASE_PATH) for row in rows],
        fields,
        domain.PROJECT_SITE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_project_site(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/projectSite/{id}``."""
    fields = parse_fields(request, _PROJECT_SITE_READ_FIELDS)
    site_id = str(uuid_or_404(path_id(request, "projectSite")))
    defaults = get_scheduling_defaults()
    clock = _now()

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, str | None, _SiteView | None]:
        row = repository.get_site_by_id(conn, site_id)
        if row is None:
            return None, None, None
        customer = _project_customer(conn, str(row["customer_project_id"]))
        view = _site_view(
            conn,
            site_id,
            site_row=row,
            now=clock,
            at_risk_window_days=defaults.at_risk_window_days,
            default_lead_time_days=defaults.default_lead_time_days,
            base_path=BASE_PATH,
        )
        return row, customer, view

    row, customer, view = db.transaction(work, provider=deps.get_provider())
    if row is None or customer is None or view is None:
        raise domain.not_found("project site", site_id)
    authorize_item(site_id, customer)
    resource = _site_resource(row, view, BASE_PATH)
    return TmfResponse(
        200, apply_fields_one(resource, fields, domain.PROJECT_SITE_REQUIRED)
    )


# --------------------------------------------------------------------------
# milestone handlers (read-only)
# --------------------------------------------------------------------------


def _milestone_resource(
    conn: Any,
    row: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
    base_path: str,
) -> dict[str, Any]:
    """The ``Milestone`` read model: the delivered resource plus the four
    dates, SLA basis + source, effective/computed forecast, override flag and
    object, and the derived status recomputed at read time."""
    order_project_id = str(row["order_project_id"])
    order_id, order = _load_order_for_row(conn, order_project_id)
    order_acceptance, order_lead, order_committed, order_state = _order_snapshot(
        order, default_lead_time_days
    )
    items = (
        repository.get_order_items(conn, order_project_id) if order is not None else []
    )
    if items:
        dependency_map = _dependency_map((order or {}).get("product_dependencies"))
        item_keys = {str(item["order_item_id"]) for item in items}
        lead_products = [
            ProductFacts(
                key=str(item["order_item_id"]),
                depends_on=tuple(
                    dep
                    for dep in dependency_map.get(str(item["order_item_id"]), ())
                    if dep in item_keys
                ),
                lead_time_days=order_lead,
            )
            for item in items
        ]
        milestone_lead = site_lead_time_days(products=lead_products)
        if milestone_lead <= 0:
            milestone_lead = order_lead
    else:
        milestone_lead = order_lead
    requested = _to_utc(row.get("requested_date")) or _to_utc(row.get("due_date"))
    committed = _to_utc(row.get("committed_date")) or order_committed
    acceptance, lead_time_days, committed_resolved, basis = _resolve_basis(
        acceptance_date=order_acceptance,
        lead_time_days=milestone_lead,
        committed_date=committed,
        stored_basis_date=row.get("sla_basis_date"),
        stored_basis_source=row.get("sla_basis_source"),
    )
    if committed is None:
        committed = committed_resolved
    override_date = _to_utc(row.get("forecast_override_date"))
    computed_forecast = _to_utc(row.get("computed_forecast_date"))
    actual = _to_utc(row.get("actual_date")) or _to_utc(row.get("achieved_at"))
    complete = str(row.get("state") or "") == "achieved" or actual is not None
    effective_forecast = (
        override_date if override_date is not None else computed_forecast
    )
    status = derive_project_status(
        facts=ProjectFacts(
            order_state=order_state,
            acceptance_date=acceptance,
            lead_time_days=lead_time_days,
            committed_date=committed,
            complete=complete,
            computed_forecast_date=computed_forecast,
            forecast_override_date=override_date,
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    resource = events.milestone_to_resource(row, base_path, order_id)
    resource["dueDate"] = domain.iso(requested)
    resource["requestedDate"] = domain.iso(requested)
    resource["committedDate"] = domain.iso(committed)
    resource["forecastDate"] = domain.iso(effective_forecast)
    resource["computedForecastDate"] = domain.iso(computed_forecast)
    resource["actualDate"] = domain.iso(actual)
    resource["slaBasisDate"] = domain.iso(basis.basis_date)
    resource["slaBasisSource"] = (
        basis.source.value if basis.source is not None else None
    )
    resource["derivedStatus"] = status.value
    resource["forecastOverridden"] = override_date is not None
    override_resource = _forecast_override_resource(row, override_date)
    if override_resource is not None:
        resource["forecastOverride"] = override_resource
    if actual is not None:
        resource["achievedDate"] = domain.iso(actual)
    return resource


def list_milestones(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/milestone``."""
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _MILESTONE_READ_FIELDS)
    project_filter = parse_filter(request, "customerProjectId")
    state = parse_filter(request, "state")
    if state is not None and state not in ("pending", "achieved"):
        raise domain.invalid_input("state must be one of pending, achieved")
    jeopardy = parse_bool_filter(request, "jeopardy")
    derived_status = parse_filter(request, "derivedStatus")
    if (
        derived_status is not None
        and derived_status not in repository.PROJECT_DERIVED_STATUSES
    ):
        raise domain.invalid_input(
            "derivedStatus must be one of "
            + ", ".join(sorted(repository.PROJECT_DERIVED_STATUSES))
        )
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
            derived_status=derived_status,
            project_ids=project_ids,
        )
        return total, rows

    total, rows = db.transaction(work, provider=deps.get_provider())
    defaults = get_scheduling_defaults()
    clock = _now()

    def with_resources(conn: Any) -> list[dict[str, Any]]:
        return [
            _milestone_resource(
                conn,
                row,
                now=clock,
                at_risk_window_days=defaults.at_risk_window_days,
                default_lead_time_days=defaults.default_lead_time_days,
                base_path=BASE_PATH,
            )
            for row in rows
        ]

    items = apply_fields(
        db.transaction(with_resources, provider=deps.get_provider()),
        fields,
        domain.MILESTONE_REQUIRED,
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def get_milestone(request: TmfRequest) -> TmfResponse:
    """``GET /tmf-api/projectManagement/v5/milestone/{id}``."""
    fields = parse_fields(request, _MILESTONE_READ_FIELDS)
    milestone_id = str(uuid_or_404(path_id(request, "milestone")))
    defaults = get_scheduling_defaults()
    clock = _now()

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
        row = repository.get_milestone_by_id(conn, milestone_id)
        if row is None:
            return None, None, None
        customer = _project_customer(conn, str(row["customer_project_id"]))
        resource = _milestone_resource(
            conn,
            row,
            now=clock,
            at_risk_window_days=defaults.at_risk_window_days,
            default_lead_time_days=defaults.default_lead_time_days,
            base_path=BASE_PATH,
        )
        return row, customer, resource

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
