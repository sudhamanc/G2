"""The PM forecast-override commands (add-four-date-model, task 4.7).

Four Galaxy extension routes (contracts/openapi/project-management.yaml 1.5.0):

- ``PUT /milestone/{id}/forecastOverride`` → :func:`set_milestone_forecast_override`
- ``DELETE /milestone/{id}/forecastOverride`` → :func:`clear_milestone_forecast_override`
- ``PUT /siteService/{id}/forecastOverride`` → :func:`set_site_service_forecast_override`
- ``DELETE /siteService/{id}/forecastOverride`` → :func:`clear_site_service_forecast_override`

Each route is wrapped in ``tmf_handler`` with ``IdempotencySpec(required=True)``
(missing key → 400 ``MissingIdempotencyKey``; a replay returns the original
status and body without re-running the command — one override, one audit
entry, one event; a failed command does not consume its key).

**Sequence (design › Detailed design › PM forecast override command):**
authenticate (401, handler-side) → load the target (unknown → 404) → resolve
the owning project's customer → ``manageProjectData`` on
``resource=ProjectRecord`` with ``resource_id`` the target and the item's
customer as ``target_customer`` (the shared helper adds ``assignedCustomers``;
deny → 403, policy outage → 503, fail closed — **decided before any write**)
→ closed ``ForecastOverrideSet`` payload validation (400) → **one DSQL
transaction**:

1. write ``forecast_override_date/reason/actor/at`` (``actor`` is the verified
   caller's subject, never the payload; a clear writes all four NULL);
2. write the audit trail: entity type ``projectSite``, action ``update``, one
   entry per site of the target's order (the delivered milestone-due-date
   precedent — the entity enum is unchanged) with ``context`` carrying
   ``targetType``, ``targetId``, ``field``, ``oldValue``, ``newValue``,
   ``reason`` and ``overrideAction`` (``set`` | ``clear``);
3. recompute the derived state with ``galaxy_common.scheduling``, diff against
   the stored values and persist only what changed;
4. write **exactly one** transition event: ``MilestoneStateChangeEvent`` for a
   milestone override (when the milestone's effective forecast or derived
   status changed), ``SiteStateChangeEvent`` for a site-service override (when
   the service/site effective forecast or derived status changed; a
   milestone-only change falls back to its milestone event) — published
   post-commit with absorbed failure.

The stored ``computed_forecast_date`` is never written from the override; the
override drives the effective forecast and the derived status until cleared,
and clearing restores the computed forecast. A clear with no active override
returns 200 unchanged, writes no audit entry and publishes nothing; a rejected
command stores nothing, audits nothing-as-change and publishes nothing.

**A-1 (accepted residual):** the target is loaded before authorization (the
delivered ``patchCustomerProject`` order), so an unassigned caller sees 404
for an unknown id and 403 for an existing one; the 403 body carries no item
data. **A-3:** the override ``reason`` is never logged and never placed in any
event body (the event builders read only the row's dates/flags)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.audit import ActorType
from galaxy_common.auth import current_caller
from galaxy_common.db import Executor, _rows_of, select_from
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize
from galaxy_common.scheduling import (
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
from pydantic import ValidationError

from project_management import (
    audit,
    deps,
    domain,
    events,
    projection,
    reads,
    repository,
)
from project_management.config import BASE_PATH, auth_config
from project_management.models import ForecastOverrideSet

__all__ = [
    "clear_milestone_forecast_override",
    "clear_milestone_forecast_override_handler",
    "clear_site_service_forecast_override",
    "clear_site_service_forecast_override_handler",
    "set_milestone_forecast_override",
    "set_milestone_forecast_override_handler",
    "set_site_service_forecast_override",
    "set_site_service_forecast_override_handler",
]

#: The Cedar action and resource type of the delivered PM write decision.
_MANAGE_ACTION = "manageProjectData"
_PROJECT_RECORD = "ProjectRecord"

#: The closed ``ForecastOverrideSet`` payload keys.
_FORECAST_OVERRIDE_KEYS = frozenset({"forecastDate", "reason"})

#: The site-service read by its ``project_order_item.id`` primary key (the
#: site service id in the contract) — the repository's own column list reused
#: so the row mapping stays identical to every other reader.
_ORDER_ITEM_COLUMNS = repository._ORDER_ITEM_COLUMNS
_SELECT_ORDER_ITEM_BY_ID = select_from(
    _ORDER_ITEM_COLUMNS, "project_order_item", where=("id = %s",)
)


# --------------------------------------------------------------------------
# Small helpers (clock, correlation, actor, validation, row reads)
# --------------------------------------------------------------------------


def _now() -> datetime:
    """The evaluation clock (injectable in tests — fixed UTC clocks)."""
    return datetime.now(UTC)


def _actor() -> str:
    """The verified caller's subject — fail closed (never ``"anonymous"``)."""
    caller = current_caller()
    if caller is None:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="MissingToken",
            message="An authenticated principal is required",
        )
    return caller.subject


def _audit_actor() -> tuple[str, ActorType]:
    """The audit actor of the command — the verified caller."""
    return audit.actor_for(current_caller())


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _parse_override_payload(request: TmfRequest) -> tuple[datetime, str]:
    """Validate the closed ``ForecastOverrideSet`` payload (400 naming the
    offending field; never echoes the value)."""
    if request.json is None:
        raise domain.invalid_input("a ForecastOverrideSet body is required")
    for key in request.json:
        if key not in _FORECAST_OVERRIDE_KEYS:
            raise domain.invalid_input(
                f"field '{key}' is not allowed in ForecastOverrideSet"
            )
    try:
        payload = ForecastOverrideSet.model_validate(request.json)
    except ValidationError as exc:
        raise _validation_error(exc) from exc
    return payload.forecastDate, payload.reason


def _get_order_item_by_id(conn: Executor, item_id: str) -> dict[str, Any] | None:
    """One ``project_order_item`` row by its primary key (the site service
    id). Parameterized SQL only."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_ITEM_BY_ID, (item_id,)))
    if not rows:
        return None
    return dict(zip(_ORDER_ITEM_COLUMNS, rows[0], strict=True))


def _effective_forecast(override: Any, computed: Any) -> datetime | None:
    """The effective forecast: the override when active, else the computed."""
    override_dt = projection._to_utc(override)
    if override_dt is not None:
        return override_dt
    return projection._to_utc(computed)


def _item_complete(item: dict[str, Any]) -> bool:
    return (
        str(item.get("state") or "") == "completed"
        or projection._to_utc(item.get("actual_date")) is not None
    )


# --------------------------------------------------------------------------
# Authorization
# --------------------------------------------------------------------------


def _authorize_override(target_id: str, target_customer: str) -> None:
    """The per-target ``manageProjectData`` decision (deny → 403, policy
    unavailable → 503, fail closed) — decided before any write."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_PROJECT_RECORD,
        resource_id=target_id,
        target_customer=target_customer,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _load_milestone_target(milestone_id: str) -> str:
    """Load the milestone (unknown → 404) and return its project's customer."""

    def work(conn: Executor) -> str | None:
        row = repository.get_milestone_by_id(conn, milestone_id)
        if row is None:
            return None
        return reads._project_customer(conn, str(row["customer_project_id"]))

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:
        raise domain.not_found("milestone", milestone_id)
    return customer


def _load_site_service_target(item_id: str) -> str:
    """Load the site service by its ``project_order_item`` id (unknown → 404)
    and return its order's project's customer."""

    def work(conn: Executor) -> str | None:
        item = _get_order_item_by_id(conn, item_id)
        if item is None:
            return None
        order_id = repository.get_order_id_by_row(conn, str(item["order_project_id"]))
        if order_id is None:
            return None
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            return None
        return reads._project_customer(conn, str(order["customer_project_id"]))

    customer = db.transaction(work, provider=deps.get_provider())
    if customer is None:
        raise domain.not_found("site service", item_id)
    return customer


# --------------------------------------------------------------------------
# Response resources (contract › Milestone / SiteService)
# --------------------------------------------------------------------------


def _override_resource(row: dict[str, Any]) -> dict[str, Any] | None:
    """The ``ForecastOverride`` object of a row with an active override."""
    override_date = row.get("forecast_override_date")
    if override_date is None:
        return None
    return {
        "forecastDate": domain.iso(override_date),
        "reason": row.get("forecast_override_reason"),
        "actor": row.get("forecast_override_actor"),
        "overriddenAt": domain.iso(row.get("forecast_override_at")),
    }


def _milestone_resource(row: dict[str, Any], order_id: str | None) -> dict[str, Any]:
    """The updated ``Milestone`` resource (contract › ``Milestone``) with the
    four dates, effective/computed forecast, SLA basis, derived status and the
    active override."""
    resource_id = str(row["id"])
    override_date = row.get("forecast_override_date")
    computed = row.get("computed_forecast_date")
    effective = override_date if override_date is not None else computed
    requested = row.get("requested_date")
    if requested is None:
        requested = row.get("due_date")
    actual = row.get("actual_date")
    if actual is None:
        actual = row.get("achieved_at")
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{BASE_PATH}/milestone/{resource_id}",
            "@type": "Milestone",
            "customerProjectId": str(row["customer_project_id"]),
            "orderId": order_id,
            "name": row.get("name"),
            "dueDate": domain.iso(row.get("due_date")),
            "state": row["state"],
            "jeopardy": bool(row.get("jeopardy")),
            "jeopardyReason": row.get("jeopardy_reason"),
            "requestedDate": domain.iso(requested),
            "committedDate": domain.iso(row.get("committed_date")),
            "forecastDate": domain.iso(effective),
            "computedForecastDate": domain.iso(computed),
            "actualDate": domain.iso(actual),
            "slaBasisDate": domain.iso(row.get("sla_basis_date")),
            "slaBasisSource": row.get("sla_basis_source"),
            "derivedStatus": row.get("derived_status"),
            "forecastOverridden": override_date is not None,
            "forecastOverride": _override_resource(row),
            "achievedDate": domain.iso(row.get("achieved_at")),
            "createdDate": domain.iso(row.get("created_at")),
            "lastUpdated": domain.iso(row.get("updated_at")),
        }
    )
    return resource


def _site_service_resource(
    item: dict[str, Any], *, order_id: str, site_id: str | None
) -> dict[str, Any]:
    """The updated ``SiteService`` entry (contract › ``SiteService``) for the
    overridden ``project_order_item`` row."""
    resource_id = str(item["id"])
    override_date = item.get("forecast_override_date")
    computed = item.get("computed_forecast_date")
    effective = override_date if override_date is not None else computed
    resource = domain.without_none(
        {
            "id": resource_id,
            "href": f"{BASE_PATH}/siteService/{resource_id}",
            "orderItemId": str(item["order_item_id"]),
            "orderId": order_id,
            "siteId": site_id,
            "fulfillmentStatus": str(item["state"]),
            "requestedDate": domain.iso(item.get("requested_date")),
            "committedDate": domain.iso(item.get("committed_date")),
            "forecastDate": domain.iso(effective),
            "computedForecastDate": domain.iso(computed),
            "actualDate": domain.iso(item.get("actual_date")),
            "slaBasisDate": domain.iso(item.get("sla_basis_date")),
            "slaBasisSource": item.get("sla_basis_source"),
            "derivedStatus": item.get("derived_status"),
            "forecastOverridden": override_date is not None,
            "forecastOverride": _override_resource(item),
        }
    )
    return resource


# --------------------------------------------------------------------------
# Derived recomputation (shared module; mirrors projection.recompute_order)
# --------------------------------------------------------------------------


def _recompute_milestone(
    conn: Executor,
    order: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
) -> dict[str, Any] | None:
    """Recompute one order's milestone roll-up and persist only changed values.

    Mirrors ``projection.recompute_order``'s milestone arithmetic with the same
    shared-module helpers; writes no events — the command writes its single
    transition event in the same transaction.
    """
    order_row_id = str(order["id"])
    order_state = str(order.get("order_state") or "")
    acceptance_date = projection._to_utc(order.get("acceptance_date"))
    lead_raw = order.get("lead_time_days")
    lead_time_days = int(lead_raw) if lead_raw is not None else default_lead_time_days
    requested = projection._to_utc(order.get("requested_completion_date"))
    committed = projection._to_utc(order.get("expected_completion_date"))
    dependency_map = projection._dependency_map(order.get("product_dependencies"))
    items = repository.get_order_items(conn, order_row_id)
    milestone = repository.get_milestone_by_order(conn, order_row_id)
    if milestone is None:
        return None
    order_item_ids = {str(item["order_item_id"]) for item in items}
    milestone_products = [
        ProductFacts(
            key=str(item["order_item_id"]),
            depends_on=tuple(
                dep
                for dep in dependency_map.get(str(item["order_item_id"]), ())
                if dep in order_item_ids
            ),
            lead_time_days=lead_time_days,
        )
        for item in items
    ]
    milestone_lead_time = site_lead_time_days(products=milestone_products)
    milestone_services = [
        ServiceFacts(
            key=str(item["id"]),
            computed_forecast_date=projection._to_utc(
                item.get("computed_forecast_date")
            ),
            forecast_override_date=projection._to_utc(
                item.get("forecast_override_date")
            ),
            actual_date=projection._to_utc(item.get("actual_date")),
            complete=_item_complete(item),
        )
        for item in items
    ]
    milestone_forecast = site_and_milestone_forecast(services=milestone_services)
    milestone_basis = sla_basis(
        acceptance_date=acceptance_date,
        lead_time_days=milestone_lead_time,
        committed_date=committed,
    )
    milestone_basis_source = (
        milestone_basis.source.value if milestone_basis.source is not None else None
    )
    achieved = str(milestone.get("state") or "") == "achieved"
    actual_date: datetime | None = None
    if achieved:
        actual_date = projection._to_utc(milestone.get("actual_date")) or (
            projection._to_utc(milestone.get("achieved_at"))
        )
    override = projection._to_utc(milestone.get("forecast_override_date"))
    milestone_status = derive_project_status(
        facts=ProjectFacts(
            order_state=order_state,
            acceptance_date=acceptance_date,
            lead_time_days=milestone_lead_time,
            committed_date=committed,
            complete=achieved,
            computed_forecast_date=milestone_forecast,
            forecast_override_date=override,
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    persisted_changed = (
        not projection._same_dt(milestone.get("requested_date"), requested)
        or not projection._same_dt(milestone.get("committed_date"), committed)
        or not projection._same_dt(
            milestone.get("computed_forecast_date"), milestone_forecast
        )
        or not projection._same_dt(milestone.get("actual_date"), actual_date)
        or not projection._same_dt(
            milestone.get("sla_basis_date"), milestone_basis.basis_date
        )
        or milestone.get("sla_basis_source") != milestone_basis_source
        or milestone.get("derived_status") != milestone_status.value
    )
    if not persisted_changed:
        return milestone
    repository.update_milestone_four_dates(
        conn,
        milestone_id=str(milestone["id"]),
        requested_date=requested,
        committed_date=committed,
        computed_forecast_date=milestone_forecast,
        actual_date=actual_date,
        sla_basis_date=milestone_basis.basis_date,
        sla_basis_source=milestone_basis_source,
        derived_status=milestone_status.value,
    )
    return repository.get_milestone_by_id(conn, str(milestone["id"]))


def _recompute_sites(
    conn: Executor,
    order: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
    computed: dict[str, projection._ComputedDates],
) -> None:
    """Recompute the sites of one order (over every order covering each site)
    and persist only changed values — the mirror of
    ``projection.recompute_order``'s site roll-up without event emission."""
    order_row_id = str(order["id"])
    for site_id in repository.site_ids_for_order(conn, order_row_id):
        site = repository.get_site_by_id(conn, site_id)
        if site is None:  # pragma: no cover — the site was just linked
            continue
        service_facts: list[ServiceFacts] = []
        statuses: list[ProjectDerivedStatus] = []
        requested_candidates: list[datetime | None] = []
        committed_candidates: list[datetime | None] = []
        actual_candidates: list[datetime | None] = []
        acceptance_candidates: list[datetime | None] = []
        lead_products: list[ProductFacts] = []
        service_count = 0
        all_complete = True

        for spanning_order in repository.order_rows_for_site(conn, site_id):
            spanning_row_id = str(spanning_order["id"])
            is_current = spanning_row_id == order_row_id
            active_order = order if is_current else spanning_order
            span_lead_raw = active_order.get("lead_time_days")
            span_lead = (
                int(span_lead_raw)
                if span_lead_raw is not None
                else default_lead_time_days
            )
            span_acceptance = projection._to_utc(
                active_order.get("acceptance_date")
            ) or (projection._to_utc(active_order.get("created_at")))
            if span_acceptance is not None:
                acceptance_candidates.append(span_acceptance)
            span_dependency_map = projection._dependency_map(
                active_order.get("product_dependencies")
            )
            span_items = repository.get_order_items(conn, spanning_row_id)
            span_item_ids = {str(entry["order_item_id"]) for entry in span_items}
            for item in span_items:
                item_row_id = str(item["id"])
                item_key = str(item["order_item_id"])
                lead_products.append(
                    ProductFacts(
                        key=f"{spanning_row_id}:{item_key}",
                        depends_on=tuple(
                            f"{spanning_row_id}:{dep}"
                            for dep in span_dependency_map.get(item_key, ())
                            if dep in span_item_ids
                        ),
                        lead_time_days=span_lead,
                    )
                )
                stored_override = projection._to_utc(item.get("forecast_override_date"))
                if is_current and item_row_id in computed:
                    values = computed[item_row_id]
                    service_facts.append(
                        ServiceFacts(
                            key=item_row_id,
                            computed_forecast_date=values.computed_forecast_date,
                            forecast_override_date=stored_override,
                            actual_date=values.actual_date,
                            complete=values.complete,
                        )
                    )
                    statuses.append(ProjectDerivedStatus(values.derived_status))
                    requested_candidates.append(values.requested_date)
                    committed_candidates.append(values.committed_date)
                    actual_candidates.append(values.actual_date)
                    if not values.complete:
                        all_complete = False
                else:
                    stored_actual = projection._to_utc(item.get("actual_date"))
                    complete = (
                        str(item.get("state") or "") == "completed"
                        or stored_actual is not None
                    )
                    service_facts.append(
                        ServiceFacts(
                            key=item_row_id,
                            computed_forecast_date=projection._to_utc(
                                item.get("computed_forecast_date")
                            ),
                            forecast_override_date=stored_override,
                            actual_date=stored_actual,
                            complete=complete,
                        )
                    )
                    statuses.append(
                        projection._stored_service_status(
                            order_row=active_order,
                            item=item,
                            default_lead_time_days=default_lead_time_days,
                            now=now,
                            at_risk_window_days=at_risk_window_days,
                        )
                    )
                    requested_candidates.append(
                        projection._to_utc(item.get("requested_date"))
                    )
                    committed_candidates.append(
                        projection._to_utc(item.get("committed_date"))
                    )
                    actual_candidates.append(stored_actual)
                    if not complete:
                        all_complete = False
                service_count += 1

        site_lead_time = site_lead_time_days(products=lead_products)
        site_lead_value = site_lead_time if site_lead_time > 0 else None
        site_requested = projection._max_dt(requested_candidates)
        site_committed = projection._max_dt(committed_candidates)
        site_forecast = site_and_milestone_forecast(services=service_facts)
        site_actual: datetime | None = None
        if (
            service_count > 0
            and all_complete
            and all(value is not None for value in actual_candidates)
        ):
            site_actual = projection._max_dt(actual_candidates)
        site_acceptance = projection._min_dt(acceptance_candidates)
        site_basis = sla_basis(
            acceptance_date=site_acceptance,
            lead_time_days=site_lead_time,
            committed_date=site_committed,
        )
        site_basis_source = (
            site_basis.source.value if site_basis.source is not None else None
        )
        site_status = aggregate_site_status(service_statuses=statuses)
        site_changed = (
            not projection._same_dt(site.get("requested_date"), site_requested)
            or not projection._same_dt(site.get("committed_date"), site_committed)
            or not projection._same_dt(
                site.get("computed_forecast_date"), site_forecast
            )
            or not projection._same_dt(site.get("actual_date"), site_actual)
            or not projection._same_dt(
                site.get("sla_basis_date"), site_basis.basis_date
            )
            or site.get("sla_basis_source") != site_basis_source
            or site.get("site_lead_time_days") != site_lead_value
            or site.get("derived_status") != site_status.value
        )
        if site_changed:
            repository.update_site_four_dates(
                conn,
                site_id=site_id,
                requested_date=site_requested,
                committed_date=site_committed,
                computed_forecast_date=site_forecast,
                actual_date=site_actual,
                sla_basis_date=site_basis.basis_date,
                sla_basis_source=site_basis_source,
                site_lead_time_days=site_lead_value,
                derived_status=site_status.value,
            )


def _recompute_order_derived(
    conn: Executor,
    order: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
) -> dict[str, Any]:
    """Recompute one order's services, sites and milestone and persist only
    changed rows (the mirror of ``projection.recompute_order`` without event
    emission). Returns the updated order row."""
    order = projection.backfill_order_snapshot(
        conn, order, default_lead_time_days=default_lead_time_days
    )
    order_row_id = str(order["id"])
    order_state = str(order.get("order_state") or "")
    acceptance_date = projection._to_utc(order.get("acceptance_date"))
    lead_raw = order.get("lead_time_days")
    lead_time_days = int(lead_raw) if lead_raw is not None else default_lead_time_days
    requested = projection._to_utc(order.get("requested_completion_date"))
    committed = projection._to_utc(order.get("expected_completion_date"))
    dependency_map = projection._dependency_map(order.get("product_dependencies"))

    items = repository.get_order_items(conn, order_row_id)
    computed = projection._compute_services(
        order_state=order_state,
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        requested=requested,
        committed=committed,
        dependency_map=dependency_map,
        items=items,
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    for item in items:
        values = computed[str(item["id"])]
        if projection._item_four_dates_changed(item, values):
            repository.update_order_item_four_dates(
                conn,
                item_id=str(item["id"]),
                requested_date=values.requested_date,
                committed_date=values.committed_date,
                computed_forecast_date=values.computed_forecast_date,
                actual_date=values.actual_date,
                sla_basis_date=values.sla_basis_date,
                sla_basis_source=values.sla_basis_source,
                derived_status=values.derived_status,
            )
    _recompute_milestone(
        conn,
        order,
        now=now,
        at_risk_window_days=at_risk_window_days,
        default_lead_time_days=default_lead_time_days,
    )
    _recompute_sites(
        conn,
        order,
        now=now,
        at_risk_window_days=at_risk_window_days,
        default_lead_time_days=default_lead_time_days,
        computed=computed,
    )
    return order


# --------------------------------------------------------------------------
# The override transactions
# --------------------------------------------------------------------------


def _write_override_audit(
    conn: Executor,
    *,
    entity_ids: list[str],
    target_type: str,
    target_id: str,
    order_id: str,
    old_effective: datetime | None,
    new_effective: datetime | None,
    reason: str | None,
    override_action: str,
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> None:
    """One ``projectSite`` ``update`` audit entry per site of the order (the
    delivered milestone-due-date precedent); the target refs, the old/new date,
    the reason and the action ride ``context``.

    For a ``clear`` there is no payload reason: ``reason`` carries the cleared
    override's stored reason so the entry records what was removed (the
    ``overrideAction`` is ``clear``)."""
    old_iso = domain.iso(old_effective)
    new_iso = domain.iso(new_effective)
    for entity_id in entity_ids:
        audit.write(
            conn,
            entity_type="projectSite",
            entity_id=entity_id,
            action="update",
            actor=actor,
            correlation_id=correlation_id,
            old_values={"forecastDate": old_iso},
            new_values={"forecastDate": new_iso},
            context={
                "targetType": target_type,
                "targetId": target_id,
                "orderId": order_id,
                "field": "forecastDate",
                "oldValue": old_iso,
                "newValue": new_iso,
                "reason": reason,
                "overrideAction": override_action,
            },
        )


def _apply_milestone_override(
    milestone_id: str, forecast_date: datetime | None, reason: str | None
) -> dict[str, Any]:
    """Set (``forecast_date`` not None) or clear the milestone's override in
    one transaction; returns the updated ``Milestone`` resource."""
    now = _now()
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    actor = _actor()
    audit_actor = _audit_actor()
    correlation_id = _correlation_id()
    override_action = "set" if forecast_date is not None else "clear"

    def work(conn: Executor) -> tuple[dict[str, Any], str | None, list[OutboxRow]]:
        current = repository.get_milestone_by_id(conn, milestone_id)
        if current is None:
            raise domain.not_found("milestone", milestone_id)
        order_row_id = str(current["order_project_id"])
        order_id = repository.get_order_id_by_row(conn, order_row_id)
        if order_id is None:
            raise domain.not_found("milestone", milestone_id)
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            raise domain.not_found("milestone", milestone_id)

        old_override = projection._to_utc(current.get("forecast_override_date"))
        if forecast_date is None and old_override is None:
            # Clearing with no active override: 200 unchanged; nothing is
            # audited (nothing changed) and nothing is published.
            return current, order_id, []

        old_computed = projection._to_utc(current.get("computed_forecast_date"))
        old_effective = old_override if old_override is not None else old_computed
        old_status = current.get("derived_status")
        old_reason = current.get("forecast_override_reason")

        repository.update_milestone_forecast_override(
            conn,
            milestone_id=milestone_id,
            forecast_override_date=forecast_date,
            forecast_override_reason=reason if forecast_date is not None else None,
            forecast_override_actor=actor if forecast_date is not None else None,
            forecast_override_at=now if forecast_date is not None else None,
        )
        updated = repository.get_milestone_by_id(conn, milestone_id)
        if updated is None:  # pragma: no cover — the row was just updated
            raise domain.not_found("milestone", milestone_id)

        # Recompute the milestone's effective forecast and derived status with
        # the shared module. A milestone override does not touch its services
        # (the site roll-up derives from them), so only the milestone is
        # recomputed and persisted here.
        order = projection.backfill_order_snapshot(
            conn, order, default_lead_time_days=default_lead
        )
        recomputed = _recompute_milestone(
            conn,
            order,
            now=now,
            at_risk_window_days=window,
            default_lead_time_days=default_lead,
        )
        if recomputed is not None:
            updated = recomputed

        new_effective = _effective_forecast(
            updated.get("forecast_override_date"),
            updated.get("computed_forecast_date"),
        )
        new_status = updated.get("derived_status")

        entity_ids = repository.site_ids_for_order(conn, order_row_id) or [milestone_id]
        _write_override_audit(
            conn,
            entity_ids=entity_ids,
            target_type="milestone",
            target_id=milestone_id,
            order_id=order_id,
            old_effective=old_effective,
            new_effective=new_effective,
            reason=reason if forecast_date is not None else old_reason,
            override_action=override_action,
            actor=audit_actor,
            correlation_id=correlation_id,
        )

        rows: list[OutboxRow] = []
        if (
            not projection._same_dt(old_effective, new_effective)
            or old_status != new_status
        ):
            rows.append(
                events.write_milestone_state_change_event(
                    conn, row=updated, order_id=order_id
                )
            )
        return updated, order_id, rows

    updated_row, order_id, outbox_rows = db.transaction(
        work, provider=deps.get_provider()
    )
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return _milestone_resource(updated_row, order_id)


def _apply_site_service_override(
    item_id: str, forecast_date: datetime | None, reason: str | None
) -> dict[str, Any]:
    """Set (``forecast_date`` not None) or clear a site service's override in
    one transaction; returns the updated ``SiteService`` resource."""
    now = _now()
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    actor = _actor()
    audit_actor = _audit_actor()
    correlation_id = _correlation_id()
    override_action = "set" if forecast_date is not None else "clear"

    def work(
        conn: Executor,
    ) -> tuple[dict[str, Any], str, str | None, list[OutboxRow]]:
        current_item = _get_order_item_by_id(conn, item_id)
        if current_item is None:
            raise domain.not_found("site service", item_id)
        order_row_id = str(current_item["order_project_id"])
        order_id = repository.get_order_id_by_row(conn, order_row_id)
        if order_id is None:
            raise domain.not_found("site service", item_id)
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            raise domain.not_found("site service", item_id)

        old_service_override = projection._to_utc(
            current_item.get("forecast_override_date")
        )
        site_ids = repository.site_ids_for_order(conn, order_row_id)
        site_id = site_ids[0] if site_ids else None
        if forecast_date is None and old_service_override is None:
            # Clearing with no active override: 200 unchanged; nothing is
            # audited (nothing changed) and nothing is published.
            return current_item, order_id, site_id, []

        old_service_computed = projection._to_utc(
            current_item.get("computed_forecast_date")
        )
        old_service_effective = (
            old_service_override
            if old_service_override is not None
            else old_service_computed
        )
        old_service_status = current_item.get("derived_status")
        old_service_reason = current_item.get("forecast_override_reason")

        old_site = repository.get_site_by_id(conn, site_id) if site_id else None
        old_site_effective = (
            projection._to_utc(old_site.get("computed_forecast_date"))
            if old_site is not None
            else None
        )
        old_site_status = (
            old_site.get("derived_status") if old_site is not None else None
        )
        old_milestone = repository.get_milestone_by_order(conn, order_row_id)
        old_milestone_effective = (
            _effective_forecast(
                old_milestone.get("forecast_override_date"),
                old_milestone.get("computed_forecast_date"),
            )
            if old_milestone is not None
            else None
        )
        old_milestone_status = (
            old_milestone.get("derived_status") if old_milestone is not None else None
        )

        repository.update_order_item_forecast_override(
            conn,
            item_id=item_id,
            forecast_override_date=forecast_date,
            forecast_override_reason=reason if forecast_date is not None else None,
            forecast_override_actor=actor if forecast_date is not None else None,
            forecast_override_at=now if forecast_date is not None else None,
        )

        # Recompute the order's services (a dependent service's forecast follows
        # the override's effective completion), the sites and the milestone with
        # the shared module; persist only changed rows.
        _recompute_order_derived(
            conn,
            order,
            now=now,
            at_risk_window_days=window,
            default_lead_time_days=default_lead,
        )

        new_item = _get_order_item_by_id(conn, item_id)
        if new_item is None:  # pragma: no cover — the row was just updated
            raise domain.not_found("site service", item_id)
        new_service_effective = _effective_forecast(
            new_item.get("forecast_override_date"),
            new_item.get("computed_forecast_date"),
        )
        new_service_status = new_item.get("derived_status")
        new_site = repository.get_site_by_id(conn, site_id) if site_id else None
        new_site_effective = (
            projection._to_utc(new_site.get("computed_forecast_date"))
            if new_site is not None
            else None
        )
        new_site_status = (
            new_site.get("derived_status") if new_site is not None else None
        )
        new_milestone = repository.get_milestone_by_order(conn, order_row_id)
        new_milestone_effective = (
            _effective_forecast(
                new_milestone.get("forecast_override_date"),
                new_milestone.get("computed_forecast_date"),
            )
            if new_milestone is not None
            else None
        )
        new_milestone_status = (
            new_milestone.get("derived_status") if new_milestone is not None else None
        )

        entity_ids = site_ids or [item_id]
        _write_override_audit(
            conn,
            entity_ids=entity_ids,
            target_type="siteService",
            target_id=item_id,
            order_id=order_id,
            old_effective=old_service_effective,
            new_effective=new_service_effective,
            reason=reason if forecast_date is not None else old_service_reason,
            override_action=override_action,
            actor=audit_actor,
            correlation_id=correlation_id,
        )

        # Exactly one transition event: the site event when the service or the
        # site roll-up changed (the site is the announcement surface of its
        # services); a milestone-only change falls back to the milestone event.
        rows: list[OutboxRow] = []
        service_changed = (
            not projection._same_dt(old_service_effective, new_service_effective)
            or old_service_status != new_service_status
        )
        site_changed = (
            not projection._same_dt(old_site_effective, new_site_effective)
            or old_site_status != new_site_status
        )
        milestone_changed = (
            not projection._same_dt(old_milestone_effective, new_milestone_effective)
            or old_milestone_status != new_milestone_status
        )
        if new_site is not None and (service_changed or site_changed):
            rows.append(
                events.write_site_state_change_event(
                    conn, row=new_site, order_id=order_id
                )
            )
        elif new_milestone is not None and milestone_changed:
            rows.append(
                events.write_milestone_state_change_event(
                    conn, row=new_milestone, order_id=order_id
                )
            )
        return new_item, order_id, site_id, rows

    item_row, order_id, site_id, outbox_rows = db.transaction(
        work, provider=deps.get_provider()
    )
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return _site_service_resource(item_row, order_id=order_id, site_id=site_id)


# --------------------------------------------------------------------------
# Business functions (thin: auth is the handler's, authorize/validate/apply)
# --------------------------------------------------------------------------


def set_milestone_forecast_override(request: TmfRequest) -> TmfResponse:
    """``PUT /tmf-api/projectManagement/v5/milestone/{id}/forecastOverride``."""
    milestone_id = str(reads.uuid_or_404(reads.path_id(request, "milestone")))
    customer = _load_milestone_target(milestone_id)
    _authorize_override(milestone_id, customer)
    forecast_date, reason = _parse_override_payload(request)
    return TmfResponse(
        200, _apply_milestone_override(milestone_id, forecast_date, reason)
    )


def clear_milestone_forecast_override(request: TmfRequest) -> TmfResponse:
    """``DELETE /tmf-api/projectManagement/v5/milestone/{id}/forecastOverride``."""
    milestone_id = str(reads.uuid_or_404(reads.path_id(request, "milestone")))
    customer = _load_milestone_target(milestone_id)
    _authorize_override(milestone_id, customer)
    return TmfResponse(200, _apply_milestone_override(milestone_id, None, None))


def set_site_service_forecast_override(request: TmfRequest) -> TmfResponse:
    """``PUT /tmf-api/projectManagement/v5/siteService/{id}/forecastOverride``."""
    item_id = str(reads.uuid_or_404(reads.path_id(request, "siteService")))
    customer = _load_site_service_target(item_id)
    _authorize_override(item_id, customer)
    forecast_date, reason = _parse_override_payload(request)
    return TmfResponse(
        200, _apply_site_service_override(item_id, forecast_date, reason)
    )


def clear_site_service_forecast_override(request: TmfRequest) -> TmfResponse:
    """``DELETE /tmf-api/projectManagement/v5/siteService/{id}/forecastOverride``."""
    item_id = str(reads.uuid_or_404(reads.path_id(request, "siteService")))
    customer = _load_site_service_target(item_id)
    _authorize_override(item_id, customer)
    return TmfResponse(200, _apply_site_service_override(item_id, None, None))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; Idempotency-Key required)
# --------------------------------------------------------------------------

set_milestone_forecast_override_handler = tmf_handler(
    set_milestone_forecast_override,
    idempotency=IdempotencySpec(required=True),
    handler_name="milestone.setForecastOverride",
    auth=auth_config(),
)
clear_milestone_forecast_override_handler = tmf_handler(
    clear_milestone_forecast_override,
    idempotency=IdempotencySpec(required=True),
    handler_name="milestone.clearForecastOverride",
    auth=auth_config(),
)
set_site_service_forecast_override_handler = tmf_handler(
    set_site_service_forecast_override,
    idempotency=IdempotencySpec(required=True),
    handler_name="siteService.setForecastOverride",
    auth=auth_config(),
)
clear_site_service_forecast_override_handler = tmf_handler(
    clear_site_service_forecast_override,
    idempotency=IdempotencySpec(required=True),
    handler_name="siteService.clearForecastOverride",
    auth=auth_config(),
)
