"""The event-fed projection (design §3 — tasks 6.1–6.3).

Three idempotent work functions, each in **one DSQL transaction**, with the
outbox rows **returned by the work function** and published only after
commit (an aborted attempt's rows roll back with the transaction and are
never published twice — T9):

- :func:`ensure_project` (Flow 1) — the find-or-create: read the **current**
  order from product-ordering (the event is a trigger, not a data source —
  ADR-0015/T5), resolve the customer from the order's ``relatedParty``
  (role ``customer``) **through party-account** ``resolveReferenceByExternalId``
  (D12 — the relatedParty id is an unvalidated external reference; the
  resolved ``Customer``'s canonical ``externalId`` + ``name`` attribute the
  project; an unresolvable customer is transient → redelivery → DLQ, never a
  phantom project), find-or-create the customer's active ``orderFeed``
  project (D2), register the order's sites from ``place[]`` deduplicated by
  ``(project, site_code)`` (D6), link the order + one ``project_order_item``
  row per item with ``state`` mirroring the order state (D4), derive the
  milestone (``due_date = requestedCompletionDate``, D7) and append
  ``CustomerProjectCreateEvent`` / ``MilestoneStateChangeEvent`` **only for
  new rows**. A redelivered or out-of-order event observes the committed
  state and changes nothing.
- :func:`refresh_rollup` (Flow 2) — update the order state + its item rows,
  recompute each affected site's ``rolledUpStatus`` (cancelled items shown
  as cancelled and **excluded from the active roll-up**), re-evaluate the
  milestone (``achieved`` when all its order's items are in a final
  successful state — D7) and append ``MilestoneStateChangeEvent`` **only
  when the state actually changed**.
- :func:`apply_jeopardy` (Flow 3, the forward seam) — validate the pinned
  payload shape **before applying** (T6), set the order item's
  ``jeopardy``/``jeopardy_reason`` and **recompute the milestone's jeopardy
  from the projection rows** (any underlying item in jeopardy → milestone in
  jeopardy with the reason naming only the item id; all recovered → clears)
  — never trust a raw signal. Inert until orchestration (skeleton #6)
  publishes a real producer; the test suite seeds the signal directly (D5).

**Lost races** (23505 on the partial unique index / the unique constraints):
real DSQL aborts the transaction, so the violation propagates to the
transaction boundary, which rolls back and retries — bounded at 3 attempts
(:func:`run_transaction`); the retry's SELECT-first find-or-create observes
the committed winner (idempotent). Serialization conflicts (40001/OC000)
retry inside :func:`galaxy_common.db.transaction` itself.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
import psycopg.errors
from galaxy_common import db
from galaxy_common.audit import ActorType
from galaxy_common.db import ConnectionProvider, Executor, _rows_of
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.scheduling import (
    ProductFacts,
    ProjectDerivedStatus,
    ProjectFacts,
    ServiceFacts,
    aggregate_site_status,
    derive_project_status,
    product_forecasts,
    site_and_milestone_forecast,
    site_lead_time_days,
    sla_basis,
)
from galaxy_common.scheduling_config import (
    SHIPPED_DEFAULT_LEAD_TIME_DAYS,
    get_scheduling_defaults,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import audit, deps, domain, events, repository
from project_management.config import BASE_PATH
from project_management.domain import assignment as assignment_domain
from project_management.domain import checklists as checklists_domain

__all__ = [
    "DEFAULT_ROLLOUT_GROUP_NAME",
    "apply_jeopardy",
    "backfill_order_snapshot",
    "ensure_project",
    "recompute_order",
    "record_actual_date",
    "refresh_order_dates",
    "refresh_rollup",
    "run_transaction",
    "write_site",
]

logger = logging.getLogger(__name__)

#: Bounded lost-race retry (design §2 OCC table): the violation propagates to
#: the transaction boundary → rollback → retry re-reads the committed winner.
_LOST_RACE_MAX_ATTEMPTS = 3

#: The milestone name (one milestone per order — D7).
_MILESTONE_NAME = "Order completion"

#: The site columns the site-writer seam audits, mapped to the audit value-map
#: field names (camelCase — the projection's audit convention).
_SITE_AUDIT_FIELDS: dict[str, str] = {
    "site_code": "siteCode",
    "site_name": "siteName",
    "place_ref": "placeRef",
}

#: The order classifications product-ordering stamps at acceptance (contract ›
#: OrderClassification). Missing/unknown classification falls back to the
#: delivered order-feed behaviour (backward compatibility).
_UMBRELLA_CLASSIFICATIONS = frozenset({"umbrella", "umbrellaRevision"})
_CHILD_CLASSIFICATIONS = frozenset({"child", "childRevision"})
_TRANSACTIONAL_CLASSIFICATIONS = frozenset({"transactional", "transactionalRevision"})
_ORDER_CLASSIFICATIONS = (
    _UMBRELLA_CLASSIFICATIONS | _CHILD_CLASSIFICATIONS | _TRANSACTIONAL_CLASSIFICATIONS
)

#: The site release lifecycle states (contract › SiteReleaseState).
_RELEASED = "released"
_UNRELEASED = "unreleased"

#: The default rollout group the transactional intake path creates per project
#: (the design leaves the name unfixed; one group per project is reused).
DEFAULT_ROLLOUT_GROUP_NAME = "Default rollout group"

#: The mirror-item key separator. A child order's item is mirrored onto its
#: umbrella order's aggregate row as ``<child_order_id>::<item_id>`` so the
#: umbrella milestone is derived from the child orders' items — never the
#: umbrella's own — without a new table or column.
_MIRROR_SEP = domain.MIRROR_SEP


def _correlation_id() -> str:
    """The correlation id of the current context (the consumer sets it via
    ``use_correlation`` before the projection runs); empty when a unit test
    calls the projection directly with no context."""
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _audit_iso(value: Any) -> Any:
    """A JSON-safe rendering for an audit value map: a ``datetime`` (the
    timestamptz read shape) becomes its ISO string; anything else passes
    through (the audit writer ``json.dumps`` the maps)."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _norm_dt(value: Any) -> datetime | None:
    """Normalize a due-date value (an ISO string or a ``datetime``) to a
    tz-aware UTC ``datetime`` for a safe ``!=`` comparison; ``None`` when the
    value is neither."""
    parsed: datetime | None
    if isinstance(value, str):
        parsed = _parse_datetime(value)
    elif isinstance(value, datetime):
        parsed = value
    else:
        parsed = None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


# --------------------------------------------------------------------------
# add-four-date-model (task 4.4) — four dates, SLA basis, forecasts and
# derived status
# --------------------------------------------------------------------------


def _now() -> datetime:
    """The evaluation clock (injectable in tests — fixed UTC clocks)."""
    return datetime.now(UTC)


def _to_utc(value: Any) -> datetime | None:
    """Coerce an ISO string or ``datetime`` to a tz-aware UTC ``datetime``;
    ``None``/unparseable inputs yield ``None``. A naive value is treated as
    UTC (boundary validation refuses naive input before it reaches here)."""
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


def _same_dt(left: Any, right: Any) -> bool:
    """Whether two date values represent the same instant (both ``None``
    counts as equal)."""
    left_utc = _to_utc(left)
    right_utc = _to_utc(right)
    if left_utc is None or right_utc is None:
        return left_utc is None and right_utc is None
    return left_utc == right_utc


def _max_dt(values: Iterable[datetime | None]) -> datetime | None:
    """Latest of the non-``None`` datetimes, or ``None``."""
    result: datetime | None = None
    for value in values:
        if value is not None and (result is None or value > result):
            result = value
    return result


def _min_dt(values: Iterable[datetime | None]) -> datetime | None:
    """Earliest of the non-``None`` datetimes, or ``None``."""
    result: datetime | None = None
    for value in values:
        if value is not None and (result is None or value < result):
            result = value
    return result


def _product_dependencies(order_resource: dict[str, Any]) -> list[dict[str, str]]:
    """The order's product dependency edges from
    ``productOrderItem[].productOrderItemRelationship[]`` — only the
    ``reliesOn``/``dependsOn`` types (the scheduler's edges). The
    ``product_dependencies`` snapshot shape is
    ``{itemId, dependsOnItemId, relationshipType}`` (the dependent item first)."""
    edges: list[dict[str, str]] = []
    for item in order_resource.get("productOrderItem") or []:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            continue
        for relationship in item.get("productOrderItemRelationship") or []:
            if not isinstance(relationship, dict):
                continue
            relationship_type = relationship.get("relationshipType")
            related_id = relationship.get("id")
            if (
                relationship_type in ("reliesOn", "dependsOn")
                and isinstance(related_id, str)
                and related_id
            ):
                edges.append(
                    {
                        "itemId": item_id,
                        "dependsOnItemId": related_id,
                        "relationshipType": relationship_type,
                    }
                )
    return edges


def _dependency_map(dependencies: Any) -> dict[str, tuple[str, ...]]:
    """Map each product/item key to the keys it depends on from the opaque
    ``product_dependencies`` snapshot (``reliesOn``/``dependsOn`` only)."""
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


def _snapshot_values(
    order: dict[str, Any],
    order_resource: dict[str, Any],
    default_lead_time_days: int,
) -> dict[str, Any]:
    """The order snapshot values derived from the current order resource and
    the stored row (lazy backfill).

    - ``acceptance_date`` comes from the resource's ``creationDate`` when
      carried, else the stored value, else ``created_at`` (the legacy
      backfill);
    - ``lead_time_days`` is preserved when already snapshotted (a later
      configuration change never alters an in-flight order), else the current
      platform default;
    - ``expected_completion_date`` comes from the resource's
      ``expectedCompletionDate`` when the key is carried, else the stored value;
    - ``product_dependencies`` comes from the resource's item relationships
      when the key is carried, else the stored snapshot (``[]`` when NULL).
    """
    acceptance: datetime | None = None
    if "creationDate" in order_resource:
        acceptance = _to_utc(order_resource.get("creationDate"))
    if acceptance is None:
        acceptance = _to_utc(order.get("acceptance_date")) or _to_utc(
            order.get("created_at")
        )
    stored_lead = order.get("lead_time_days")
    lead_time_days = (
        int(stored_lead) if stored_lead is not None else default_lead_time_days
    )
    expected = _to_utc(order.get("expected_completion_date"))
    if "expectedCompletionDate" in order_resource:
        expected = _to_utc(order_resource.get("expectedCompletionDate"))
    stored_dependencies = order.get("product_dependencies")
    dependencies: list[dict[str, Any]] = []
    if isinstance(stored_dependencies, list):
        dependencies = [edge for edge in stored_dependencies if isinstance(edge, dict)]
    if "productOrderItem" in order_resource:
        dependencies = list(_product_dependencies(order_resource))
    return {
        "acceptance_date": acceptance,
        "lead_time_days": lead_time_days,
        "expected_completion_date": expected,
        "product_dependencies": dependencies,
    }


def _snapshot_changed(order: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """Whether any snapshot column differs from the stored order row."""
    if not _same_dt(order.get("acceptance_date"), snapshot["acceptance_date"]):
        return True
    if order.get("lead_time_days") != snapshot["lead_time_days"]:
        return True
    if not _same_dt(
        order.get("expected_completion_date"), snapshot["expected_completion_date"]
    ):
        return True
    stored_dependencies = order.get("product_dependencies")
    if stored_dependencies is None:
        stored_dependencies = []
    return bool(stored_dependencies != snapshot["product_dependencies"])


def _apply_snapshot(
    conn: Executor, order: dict[str, Any], snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Write the order snapshot only when a value changed; returns the updated
    order row dict."""
    if not _snapshot_changed(order, snapshot):
        return order
    repository.update_order_snapshot(
        conn,
        order_project_id=str(order["id"]),
        acceptance_date=snapshot["acceptance_date"],
        lead_time_days=snapshot["lead_time_days"],
        expected_completion_date=snapshot["expected_completion_date"],
        product_dependencies=snapshot["product_dependencies"],
    )
    return {**order, **snapshot}


def backfill_order_snapshot(
    conn: Executor,
    order: dict[str, Any],
    *,
    default_lead_time_days: int = SHIPPED_DEFAULT_LEAD_TIME_DAYS,
) -> dict[str, Any]:
    """Lazy snapshot backfill for a legacy order row (add-four-date-model,
    design › Outbox, DynamoDB and consistency): ``acceptance_date`` from
    ``created_at``, ``lead_time_days`` from the current default,
    ``product_dependencies`` from NULL to ``[]``. Writes only changed values."""
    snapshot = _snapshot_values(order, {}, default_lead_time_days)
    return _apply_snapshot(conn, order, snapshot)


@dataclass(frozen=True)
class _ComputedDates:
    """One site service's freshly derived date/status set."""

    requested_date: datetime | None
    committed_date: datetime | None
    computed_forecast_date: datetime | None
    actual_date: datetime | None
    sla_basis_date: datetime | None
    sla_basis_source: str | None
    derived_status: str
    complete: bool


def _compute_services(
    *,
    order_state: str,
    acceptance_date: datetime | None,
    lead_time_days: int,
    requested: datetime | None,
    committed: datetime | None,
    dependency_map: dict[str, tuple[str, ...]],
    items: list[dict[str, Any]],
    now: datetime,
    at_risk_window_days: int,
) -> dict[str, _ComputedDates]:
    """Derive every site service of one order with ``galaxy_common.scheduling``.

    ``computed_forecast(service P) = max(acceptance_anchor, max over
    prerequisite services Q of effective_completion(Q)) + lead_time_days``; a
    completed service's forecast equals its actual date; the stored computed
    forecast is never replaced by an override (the override only drives the
    effective forecast, the derived status and dependents' recomputation).
    """
    basis = sla_basis(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        committed_date=committed,
    )
    basis_source = basis.source.value if basis.source is not None else None
    item_ids = {str(item["order_item_id"]) for item in items}

    item_facts: dict[str, tuple[bool, datetime | None, datetime | None]] = {}
    products: list[ProductFacts] = []
    for item in items:
        key = str(item["order_item_id"])
        state = str(item.get("state") or "")
        existing_actual = _to_utc(item.get("actual_date"))
        complete = state == "completed" or existing_actual is not None
        actual = existing_actual
        if state == "completed" and actual is None:
            # Completion records the actual date (the evaluation instant when
            # only the order-level completed state is known).
            actual = now
        override = _to_utc(item.get("forecast_override_date"))
        effective = actual if (complete and actual is not None) else override
        item_facts[key] = (complete, actual, override)
        products.append(
            ProductFacts(
                key=key,
                depends_on=tuple(
                    dep for dep in dependency_map.get(key, ()) if dep in item_ids
                ),
                lead_time_days=lead_time_days,
                effective_completion=effective,
            )
        )
    forecasts = product_forecasts(
        acceptance_date=acceptance_date,
        products=products,
        lead_time_days=lead_time_days,
    )

    computed: dict[str, _ComputedDates] = {}
    for item in items:
        key = str(item["order_item_id"])
        complete, actual, override = item_facts[key]
        computed_forecast: datetime | None
        if complete and actual is not None:
            computed_forecast = actual
        elif _MIRROR_SEP in key:
            # A mirrored child item: its forecast comes from the child order
            # (``_sync_umbrella_dates``), never from the umbrella's lead time.
            computed_forecast = _to_utc(item.get("computed_forecast_date"))
        else:
            computed_forecast = forecasts.get(key)
        status = derive_project_status(
            facts=ProjectFacts(
                order_state=order_state,
                acceptance_date=acceptance_date,
                lead_time_days=lead_time_days,
                committed_date=committed,
                complete=complete,
                computed_forecast_date=computed_forecast,
                forecast_override_date=override,
            ),
            now=now,
            at_risk_window_days=at_risk_window_days,
        )
        computed[str(item["id"])] = _ComputedDates(
            requested_date=requested,
            committed_date=committed,
            computed_forecast_date=computed_forecast,
            actual_date=actual,
            sla_basis_date=basis.basis_date,
            sla_basis_source=basis_source,
            derived_status=status.value,
            complete=complete,
        )
    return computed


def _item_four_dates_changed(item: dict[str, Any], computed: _ComputedDates) -> bool:
    """Whether any persisted four-date/derived-status column of an item
    differs from the computed value."""
    return (
        not _same_dt(item.get("requested_date"), computed.requested_date)
        or not _same_dt(item.get("committed_date"), computed.committed_date)
        or not _same_dt(
            item.get("computed_forecast_date"), computed.computed_forecast_date
        )
        or not _same_dt(item.get("actual_date"), computed.actual_date)
        or not _same_dt(item.get("sla_basis_date"), computed.sla_basis_date)
        or item.get("sla_basis_source") != computed.sla_basis_source
        or item.get("derived_status") != computed.derived_status
    )


def _stored_service_status(
    *,
    order_row: dict[str, Any],
    item: dict[str, Any],
    default_lead_time_days: int,
    now: datetime,
    at_risk_window_days: int,
) -> ProjectDerivedStatus:
    """Derive a service's status from its stored facts (the services of the
    other orders covering a shared site)."""
    state = str(item.get("state") or "")
    actual = _to_utc(item.get("actual_date"))
    complete = state == "completed" or actual is not None
    lead_raw = order_row.get("lead_time_days")
    lead_time_days = int(lead_raw) if lead_raw is not None else default_lead_time_days
    return derive_project_status(
        facts=ProjectFacts(
            order_state=str(order_row.get("order_state") or ""),
            acceptance_date=_to_utc(order_row.get("acceptance_date")),
            lead_time_days=lead_time_days,
            committed_date=_to_utc(order_row.get("expected_completion_date")),
            complete=complete,
            computed_forecast_date=_to_utc(item.get("computed_forecast_date")),
            forecast_override_date=_to_utc(item.get("forecast_override_date")),
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )


def recompute_order(
    conn: Executor,
    order: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int = SHIPPED_DEFAULT_LEAD_TIME_DAYS,
    new_site_ids: frozenset[str] = frozenset(),
) -> list[OutboxRow]:
    """Recompute one order's site services, sites and milestone with
    ``galaxy_common.scheduling`` inside the caller's transaction.

    Writes only values that changed, and writes one ``SiteStateChangeEvent`` /
    ``MilestoneStateChangeEvent`` per transition only (``new_site_ids`` are
    newly created sites whose initial population is not a transition). Returns
    the outbox rows written (published by the caller after commit).
    """
    order = backfill_order_snapshot(
        conn, order, default_lead_time_days=default_lead_time_days
    )
    order_row_id = str(order["id"])
    order_id = str(order["order_id"])
    order_state = str(order.get("order_state") or "")
    acceptance_date = _to_utc(order.get("acceptance_date"))
    lead_time_days_raw = order.get("lead_time_days")
    lead_time_days = (
        int(lead_time_days_raw)
        if lead_time_days_raw is not None
        else default_lead_time_days
    )
    requested = _to_utc(order.get("requested_completion_date"))
    committed = _to_utc(order.get("expected_completion_date"))
    dependency_map = _dependency_map(order.get("product_dependencies"))

    items = repository.get_order_items(conn, order_row_id)
    computed = _compute_services(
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
        if _item_four_dates_changed(item, values):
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

    rows: list[OutboxRow] = []

    # -- milestone ----------------------------------------------------------
    milestone = repository.get_milestone_by_order(conn, order_row_id)
    if milestone is not None:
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
        # An umbrella order has no items until its first child order exists:
        # its milestone then falls back to the order's own lead time.
        milestone_lead_time = (
            site_lead_time_days(products=milestone_products)
            if milestone_products
            else lead_time_days
        )
        milestone_services = [
            ServiceFacts(
                key=str(item["id"]),
                computed_forecast_date=computed[str(item["id"])].computed_forecast_date,
                forecast_override_date=_to_utc(item.get("forecast_override_date")),
                actual_date=computed[str(item["id"])].actual_date,
                complete=computed[str(item["id"])].complete,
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
        if achieved:
            actual_date = _to_utc(milestone.get("actual_date")) or _to_utc(
                milestone.get("achieved_at")
            )
        else:
            actual_date = None
        override = _to_utc(milestone.get("forecast_override_date"))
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
        new_values: dict[str, Any] = {
            "requested_date": requested,
            "committed_date": committed,
            "computed_forecast_date": milestone_forecast,
            "actual_date": actual_date,
            "sla_basis_date": milestone_basis.basis_date,
            "sla_basis_source": milestone_basis_source,
            "derived_status": milestone_status.value,
        }
        persisted_changed = (
            not _same_dt(milestone.get("requested_date"), requested)
            or not _same_dt(milestone.get("committed_date"), committed)
            or not _same_dt(milestone.get("computed_forecast_date"), milestone_forecast)
            or not _same_dt(milestone.get("actual_date"), actual_date)
            or not _same_dt(milestone.get("sla_basis_date"), milestone_basis.basis_date)
            or milestone.get("sla_basis_source") != milestone_basis_source
            or milestone.get("derived_status") != milestone_status.value
        )
        old_computed = _to_utc(milestone.get("computed_forecast_date"))
        old_effective = override if override is not None else old_computed
        new_effective = override if override is not None else milestone_forecast
        observable_changed = (
            not _same_dt(milestone.get("requested_date"), requested)
            or not _same_dt(milestone.get("committed_date"), committed)
            or not _same_dt(old_effective, new_effective)
            or not _same_dt(milestone.get("actual_date"), actual_date)
            or not _same_dt(milestone.get("sla_basis_date"), milestone_basis.basis_date)
            or milestone.get("sla_basis_source") != milestone_basis_source
            or milestone.get("derived_status") != milestone_status.value
        )
        if persisted_changed:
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
            if observable_changed:
                updated_milestone = {**milestone, **new_values}
                rows.append(
                    events.write_milestone_state_change_event(
                        conn, row=updated_milestone, order_id=order_id
                    )
                )

    # -- sites (the order's sites, aggregated over all services at the site) -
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
            span_acceptance = _to_utc(active_order.get("acceptance_date")) or _to_utc(
                active_order.get("created_at")
            )
            if span_acceptance is not None:
                acceptance_candidates.append(span_acceptance)
            span_dependency_map = _dependency_map(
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
                stored_override = _to_utc(item.get("forecast_override_date"))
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
                    stored_actual = _to_utc(item.get("actual_date"))
                    complete = (
                        str(item.get("state") or "") == "completed"
                        or stored_actual is not None
                    )
                    service_facts.append(
                        ServiceFacts(
                            key=item_row_id,
                            computed_forecast_date=_to_utc(
                                item.get("computed_forecast_date")
                            ),
                            forecast_override_date=stored_override,
                            actual_date=stored_actual,
                            complete=complete,
                        )
                    )
                    statuses.append(
                        _stored_service_status(
                            order_row=active_order,
                            item=item,
                            default_lead_time_days=default_lead_time_days,
                            now=now,
                            at_risk_window_days=at_risk_window_days,
                        )
                    )
                    requested_candidates.append(_to_utc(item.get("requested_date")))
                    committed_candidates.append(_to_utc(item.get("committed_date")))
                    actual_candidates.append(stored_actual)
                    if not complete:
                        all_complete = False
                service_count += 1

        site_lead_time = site_lead_time_days(products=lead_products)
        site_lead_value = site_lead_time if site_lead_time > 0 else None
        site_requested = _max_dt(requested_candidates)
        site_committed = _max_dt(committed_candidates)
        site_forecast = site_and_milestone_forecast(services=service_facts)
        site_actual: datetime | None = None
        if (
            service_count > 0
            and all_complete
            and all(value is not None for value in actual_candidates)
        ):
            site_actual = _max_dt(actual_candidates)
        site_acceptance = _min_dt(acceptance_candidates)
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
            not _same_dt(site.get("requested_date"), site_requested)
            or not _same_dt(site.get("committed_date"), site_committed)
            or not _same_dt(site.get("computed_forecast_date"), site_forecast)
            or not _same_dt(site.get("actual_date"), site_actual)
            or not _same_dt(site.get("sla_basis_date"), site_basis.basis_date)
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
            if site_id not in new_site_ids:
                updated_site = {
                    **site,
                    "requested_date": site_requested,
                    "committed_date": site_committed,
                    "computed_forecast_date": site_forecast,
                    "actual_date": site_actual,
                    "sla_basis_date": site_basis.basis_date,
                    "sla_basis_source": site_basis_source,
                    "site_lead_time_days": site_lead_value,
                    "derived_status": site_status.value,
                }
                rows.append(
                    events.write_site_state_change_event(
                        conn, row=updated_site, order_id=order_id
                    )
                )
    return rows


def run_transaction[T](
    work: Callable[[Executor], T], *, provider: ConnectionProvider | None = None
) -> T:
    """``db.transaction`` with the bounded **lost-race** retry on top.

    Serialization conflicts (40001/OC000) retry inside
    :func:`galaxy_common.db.transaction`; a ``UniqueViolation`` (23505) on
    the partial unique index / the unique constraints aborts the transaction
    and is retried here (bounded: 3 attempts) — the retry's SELECT-first
    find-or-create observes the committed winner (idempotent). Exhaustion
    propagates (the caller maps it: API → 503, consumer → redelivery).
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return db.transaction(work, provider=provider)
        except psycopg.errors.UniqueViolation:
            if attempt >= _LOST_RACE_MAX_ATTEMPTS:
                raise
            logger.info(
                "lost race on a unique constraint; retrying to join the winner",
                extra={"attempt": attempt},
            )


# --------------------------------------------------------------------------
# Order-resource parsing (the event is a trigger — the data is the read-back)
# --------------------------------------------------------------------------


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _customer_reference(order_resource: dict[str, Any]) -> str:
    """The customer external id the order carries in its ``relatedParty``
    (role ``customer`` → ``partyOrPartyRole.id``) — the reference to resolve
    through party-account (design §3 step 2, D12). The id itself is an
    **unvalidated external reference**; it is never used as the project's
    customer key without resolution. An order with no resolvable customer
    reference is a **transient** failure (raise → redelivery → DLQ); it never
    blocks order acceptance (the consumer is asynchronous)."""
    for entry in order_resource.get("relatedParty") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("role") != "customer":
            continue
        ref = entry.get("partyOrPartyRole")
        if not isinstance(ref, dict):
            continue
        external_id = ref.get("id")
        if isinstance(external_id, str) and external_id:
            return external_id
    raise TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="CustomerUnresolvable",
        message="the order carries no resolvable customer reference",
    )


def _order_state(order_resource: dict[str, Any]) -> str:
    state = order_resource.get("state")
    if not isinstance(state, str) or not state:
        # A malformed order read-back is permanent (redelivery cannot fix it).
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="the product order carries no state",
        )
    return state


def _site_entries(order_resource: dict[str, Any]) -> list[dict[str, Any]]:
    """The order's sites from ``place[]`` (D6): ``site_code`` is
    ``place[].code`` falling back to the place name; entries with neither are
    skipped (they name no site). ``place_ref`` is the opaque TMF place
    snapshot (jsonb, never filtered on)."""
    entries: list[dict[str, Any]] = []
    for place in order_resource.get("place") or []:
        if not isinstance(place, dict):
            continue
        code = place.get("code")
        name = place.get("name")
        site_code = code if isinstance(code, str) and code else None
        if site_code is None and isinstance(name, str) and name:
            site_code = name
        if site_code is None:
            continue
        site_name = name if isinstance(name, str) and name else site_code
        entries.append(
            {"site_code": site_code, "site_name": site_name, "place_ref": place}
        )
    return entries


def _order_item_ids(order_resource: dict[str, Any]) -> list[str]:
    """The order's item ids (``productOrderItem[].id``; entries without an id
    are skipped — they name no item)."""
    ids: list[str] = []
    for item in order_resource.get("productOrderItem") or []:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            ids.append(item_id)
    return ids


def _classification_of(*sources: Any) -> str | None:
    """The order's stamped classification, read from the order read-back
    first and the event payload as a fallback (the create event carries it);
    ``None`` when absent/unknown — the delivered behaviour."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = source.get("orderClassification")
        if isinstance(value, str) and value in _ORDER_CLASSIFICATIONS:
            return value
    return None


def _reference_id_of(sources: tuple[Any, ...], key: str) -> str | None:
    """The id of a Galaxy reference extension (``projectReference`` /
    ``parentOrderReference``) from the order read-back or the event payload."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        reference = source.get(key)
        if isinstance(reference, dict):
            reference_id = reference.get("id")
            if isinstance(reference_id, str) and reference_id:
                return reference_id
    return None


# --------------------------------------------------------------------------
# Intake-path SQL (parameterized; identifiers are fixed code constants)
# --------------------------------------------------------------------------

_SITE_RELEASE_STATE_COLUMNS = ("id", "release_state")
_SELECT_SITE_RELEASE_STATES = (
    "SELECT id, release_state FROM project_site WHERE id = ANY(%s)"
)
#: The batched site read of the transactional auto-release path (one query for
#: every site of the order; F-06) — carries the site code/name needed by the
#: release member-site event bodies.
_SITE_AUTO_RELEASE_COLUMNS = (
    "id",
    "site_code",
    "site_name",
    "release_state",
    "rollout_group_id",
)
_SELECT_SITES_AUTO_RELEASE = (
    "SELECT id, site_code, site_name, release_state, rollout_group_id "
    "FROM project_site WHERE id = ANY(%s)"
)
_SELECT_RELEASES_FOR_SITES = (
    "SELECT site_id, release_id FROM project_release_site WHERE site_id = ANY(%s)"
)
_UPDATE_SITE_RELEASE_STATE = (
    "UPDATE project_site SET release_state = %s, updated_at = now() WHERE id = %s"
)
_UPDATE_SITE_RELEASE = (
    "UPDATE project_site SET release_state = %s, rollout_group_id = %s, "
    "updated_at = now() WHERE id = %s"
)

_ROLLOUT_GROUP_COLUMNS = (
    "id",
    "customer_project_id",
    "customer_external_id",
    "name",
    "own_pm_user_id",
    "created_at",
    "updated_at",
)
_SELECT_ROLLOUT_GROUP_BY_NAME = (
    "SELECT id, customer_project_id, customer_external_id, name, "
    "own_pm_user_id, created_at, updated_at FROM project_rollout_group "
    "WHERE customer_project_id = %s AND name = %s"
)
_INSERT_ROLLOUT_GROUP = (
    "INSERT INTO project_rollout_group "
    "(id, customer_project_id, customer_external_id, name, own_pm_user_id, "
    "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
)

_INSERT_RELEASE = (
    "INSERT INTO project_release (id, rollout_group_id, customer_project_id, "
    "state, released_at, created_at, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_INSERT_RELEASE_SITE = (
    "INSERT INTO project_release_site (release_id, site_id, created_at) "
    "VALUES (%s, %s, %s)"
)

_UPDATE_ORDER_ITEM_STATE = (
    "UPDATE project_order_item SET state = %s, updated_at = now() "
    "WHERE order_project_id = %s AND order_item_id = %s"
)


def _select_rows(
    conn: Executor, sql: str, params: tuple[Any, ...], columns: tuple[str, ...]
) -> list[dict[str, Any]]:
    return [
        dict(zip(columns, row, strict=True))
        for row in _rows_of(conn.execute(sql, params))
    ]


def _find_or_create_default_group(
    conn: Executor, project: dict[str, Any], now: datetime
) -> tuple[dict[str, Any], bool]:
    """The project's default rollout group (find-or-create by name — a
    redelivered transactional event reuses it). Returns the group row and
    whether it was newly created (only a creation emits the group-create
    event)."""
    project_id = str(project["id"])
    rows = _select_rows(
        conn,
        _SELECT_ROLLOUT_GROUP_BY_NAME,
        (project_id, DEFAULT_ROLLOUT_GROUP_NAME),
        _ROLLOUT_GROUP_COLUMNS,
    )
    if rows:
        return rows[0], False
    group_id = str(uuid.uuid4())
    customer_external_id = str(project["customer_external_id"])
    conn.execute(
        _INSERT_ROLLOUT_GROUP,
        (
            group_id,
            project_id,
            customer_external_id,
            DEFAULT_ROLLOUT_GROUP_NAME,
            None,
            now,
            now,
        ),
    )
    return (
        {
            "id": group_id,
            "customer_project_id": project_id,
            "customer_external_id": customer_external_id,
            "name": DEFAULT_ROLLOUT_GROUP_NAME,
            "own_pm_user_id": None,
            "created_at": now,
            "updated_at": now,
        },
        True,
    )


def _auto_release_sites(
    conn: Executor,
    *,
    project: dict[str, Any],
    site_ids: list[str],
    now: datetime,
    actor: tuple[str, ActorType],
    correlation_id: str,
) -> list[OutboxRow]:
    """Transactional-path auto-release: every site of the order that is not
    already ``released`` (and not already in a release) is released in one
    release under the project's default rollout group — no manual release
    step. Idempotent: a redelivered event finds the sites released and creates
    nothing.

    Emits the required project-management events in the **same transaction**
    (spec › Rollout group, release and site release changes are announced as
    events; F-05): ``RolloutGroupCreateEvent`` for a newly created default
    group, ``ReleaseCreateEvent`` and ``ReleaseStateChangeEvent`` for the new
    released release, and one ``ProjectSiteStateChangeEvent`` per released
    site. Also writes one ``projectSite`` ``stateChange`` audit entry per
    auto-released site in the same transaction (spec › "A site's release
    state change is audited"; SEC-7 / threat-model R1) with the component/
    ``system`` actor and the correlation id. The site/release-membership reads
    are batched (one query each — F-06).
    """
    rows_out: list[OutboxRow] = []
    if not site_ids:
        return rows_out
    project_id = str(project["id"])
    site_rows = _select_rows(
        conn,
        _SELECT_SITES_AUTO_RELEASE,
        (list(site_ids),),
        _SITE_AUTO_RELEASE_COLUMNS,
    )
    info_by_id = {str(row["id"]): row for row in site_rows}
    membership_rows = _rows_of(
        conn.execute(_SELECT_RELEASES_FOR_SITES, (list(site_ids),))
    )
    in_release = {str(row[0]) for row in membership_rows}
    pending: list[dict[str, Any]] = []
    default_group_id: str | None = None
    for site_id in site_ids:
        info = info_by_id.get(site_id)
        if info is None:
            continue
        if info.get("release_state") == _RELEASED:
            continue
        if site_id in in_release:
            continue
        group_id = info.get("rollout_group_id")
        if group_id is None:
            if default_group_id is None:
                group_row, created = _find_or_create_default_group(conn, project, now)
                default_group_id = str(group_row["id"])
                if created:
                    rows_out.append(
                        events.write_rollout_group_create_event(
                            conn,
                            row=group_row,
                            member_site_rows=[],
                            base_path=BASE_PATH,
                        )
                    )
            group_id = default_group_id
        pending.append({**info, "rollout_group_id": str(group_id)})
    if not pending:
        return rows_out
    by_group: dict[str, list[dict[str, Any]]] = {}
    for info in pending:
        by_group.setdefault(str(info["rollout_group_id"]), []).append(info)
    for group_id, members in by_group.items():
        release_id = str(uuid.uuid4())
        conn.execute(
            _INSERT_RELEASE,
            (release_id, group_id, project_id, _RELEASED, now, now, now),
        )
        for info in members:
            site_id = str(info["id"])
            previous_state = str(info.get("release_state") or _UNRELEASED)
            conn.execute(_INSERT_RELEASE_SITE, (release_id, site_id, now))
            conn.execute(_UPDATE_SITE_RELEASE, (_RELEASED, group_id, site_id))
            audit.write_site_release_state_change(
                conn,
                site_id=site_id,
                previous_state=previous_state,
                new_state=_RELEASED,
                actor=actor,
                correlation_id=correlation_id,
            )
        member_rows = sorted(members, key=lambda row: str(row.get("site_code") or ""))
        release_row = {
            "id": release_id,
            "rollout_group_id": group_id,
            "customer_project_id": project_id,
            "state": _RELEASED,
            "released_at": now,
            "created_at": now,
            "updated_at": now,
        }
        rows_out.append(
            events.write_release_create_event(
                conn,
                row=release_row,
                member_site_rows=member_rows,
                base_path=BASE_PATH,
            )
        )
        rows_out.append(
            events.write_release_state_change_event(
                conn, row=release_row, member_site_rows=member_rows
            )
        )
        for info in member_rows:
            rows_out.append(
                events.write_project_site_state_change_event(
                    conn,
                    site_id=str(info["id"]),
                    release_state=_RELEASED,
                    previous_release_state=str(
                        info.get("release_state") or _UNRELEASED
                    ),
                )
            )
    return rows_out


def _mirror_key(order_id: str, item_id: str) -> str:
    return f"{order_id}{_MIRROR_SEP}{item_id}"


def _parent_order_id_of(order_resource: dict[str, Any] | None) -> str | None:
    """The umbrella order id of a counting child order, read from the order
    read-back's ``parentOrderReference.id`` (F-07 — no mirror-key scan across
    the project's orders). A child (including a legacy row without a stamped
    classification) resolves its umbrella this way; every other classification
    has none (a revision is excluded from every roll-up)."""
    if not isinstance(order_resource, dict):
        return None
    classification = _classification_of(order_resource)
    if classification is not None and classification != "child":
        return None
    return _reference_id_of((order_resource,), "parentOrderReference")


def _is_umbrella_order(order_resource: dict[str, Any] | None) -> bool:
    """Whether the order read-back is an umbrella order (its projected row is
    the umbrella aggregate that mirrors the child items)."""
    return _classification_of(order_resource) == "umbrella"


def _read_order_or_none(order_id: str) -> dict[str, Any] | None:
    """The order read-back (the event is a trigger, the data is the read-back —
    ADR-0015). A NOT_FOUND order is treated as absent (the jeopardy seam still
    raises ``OrderNotLinkedYet`` when the order is not projected); other
    failures propagate for redelivery."""
    try:
        order: dict[str, Any] | None = deps.get_order_client().get_order(order_id)
        return order
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.NOT_FOUND:
            return None
        raise


def _mirror_child_items(
    conn: Executor,
    *,
    umbrella_row_id: str,
    child_order_id: str,
    item_ids: list[str],
    state: str,
) -> None:
    for item_id in item_ids:
        repository.find_or_create_order_item(
            conn,
            order_project_id=umbrella_row_id,
            order_item_id=_mirror_key(child_order_id, item_id),
            state=state,
        )


def _sync_umbrella_items(
    conn: Executor, *, umbrella_row_id: str, child_order_id: str, state: str
) -> None:
    prefix = f"{child_order_id}{_MIRROR_SEP}"
    for item in repository.get_order_items(conn, umbrella_row_id):
        key = str(item["order_item_id"])
        if key.startswith(prefix):
            conn.execute(_UPDATE_ORDER_ITEM_STATE, (state, umbrella_row_id, key))


def _sync_umbrella_dates(
    conn: Executor,
    *,
    umbrella_row_id: str,
    child_order_id: str,
    child_row_id: str,
) -> None:
    """Carry a child order's item dates onto its mirrored umbrella items.

    The mirrors keep the child's effective forecast (override first) and actual
    date, so the umbrella milestone's forecast follows the child orders rather
    than the umbrella order's own acceptance date and lead time."""
    child_items = {
        _mirror_key(child_order_id, str(item["order_item_id"])): item
        for item in repository.get_order_items(conn, child_row_id)
    }
    for mirror in repository.get_order_items(conn, umbrella_row_id):
        child = child_items.get(str(mirror["order_item_id"]))
        if child is None:
            continue
        forecast = _to_utc(child.get("forecast_override_date")) or _to_utc(
            child.get("computed_forecast_date")
        )
        actual = _to_utc(child.get("actual_date"))
        if _same_dt(mirror.get("computed_forecast_date"), forecast) and _same_dt(
            mirror.get("actual_date"), actual
        ):
            continue
        source = mirror.get("sla_basis_source")
        derived = mirror.get("derived_status")
        repository.update_order_item_four_dates(
            conn,
            item_id=str(mirror["id"]),
            requested_date=_to_utc(mirror.get("requested_date")),
            committed_date=_to_utc(mirror.get("committed_date")),
            computed_forecast_date=forecast,
            actual_date=actual,
            sla_basis_date=_to_utc(mirror.get("sla_basis_date")),
            sla_basis_source=source if isinstance(source, str) else None,
            derived_status=derived if isinstance(derived, str) else None,
        )


def _recompute_umbrella_milestone(
    conn: Executor,
    umbrella_row: dict[str, Any],
    *,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
) -> list[OutboxRow]:
    """Re-derive an umbrella order's milestone from its child orders' items
    (the mirrored rows; the umbrella's own items are never projected): the
    achievement, the jeopardy roll-up and the four dates. Emits one
    ``MilestoneStateChangeEvent`` when anything observable changed."""
    umbrella_row_id = str(umbrella_row["id"])
    umbrella_order_id = str(umbrella_row["order_id"])
    milestone = repository.get_milestone_by_order(conn, umbrella_row_id)
    if milestone is None:
        return []
    milestone_id = str(milestone["id"])
    changed = False
    items = repository.get_order_items(conn, umbrella_row_id)
    if milestone["state"] != "achieved" and domain.milestone_achievable(
        [str(item["state"]) for item in items]
    ):
        repository.update_milestone_achieved(
            conn, milestone_id=milestone_id, achieved_at=now
        )
        changed = True
    jeopardy, reason = domain.milestone_jeopardy(items)
    if (
        milestone.get("jeopardy") != jeopardy
        or milestone.get("jeopardy_reason") != reason
    ):
        repository.update_milestone_jeopardy(
            conn, milestone_id=milestone_id, jeopardy=jeopardy, reason=reason
        )
        changed = True
    # The recompute announces the milestone when a date or its derived status
    # moved; otherwise the achievement/jeopardy transition is announced here.
    rows = recompute_order(
        conn,
        umbrella_row,
        now=now,
        at_risk_window_days=at_risk_window_days,
        default_lead_time_days=default_lead_time_days,
    )
    if changed and not rows:
        updated = repository.get_milestone_by_id(conn, milestone_id)
        if updated is not None:
            rows.append(
                events.write_milestone_state_change_event(
                    conn, row=updated, order_id=umbrella_order_id
                )
            )
    return rows


def _propagate_to_umbrella(
    conn: Executor,
    order_resource: dict[str, Any] | None,
    *,
    child_order_id: str,
    child_row_id: str,
    now: datetime,
    at_risk_window_days: int,
    default_lead_time_days: int,
    state: str | None = None,
) -> list[OutboxRow]:
    """Carry a child order's item facts to its umbrella and re-derive the
    umbrella milestone; ``[]`` for an order without a projected umbrella.

    The umbrella is resolved from the order read-back's parentOrderReference
    via one indexed read (F-07 — no project scan / item N+1)."""
    parent_order_id = _parent_order_id_of(order_resource)
    if parent_order_id is None:
        return []
    umbrella_row = repository.get_order_by_order_id(conn, parent_order_id)
    if umbrella_row is None:
        return []
    umbrella_row_id = str(umbrella_row["id"])
    if state is not None:
        _sync_umbrella_items(
            conn,
            umbrella_row_id=umbrella_row_id,
            child_order_id=child_order_id,
            state=state,
        )
    _sync_umbrella_dates(
        conn,
        umbrella_row_id=umbrella_row_id,
        child_order_id=child_order_id,
        child_row_id=child_row_id,
    )
    return _recompute_umbrella_milestone(
        conn,
        umbrella_row,
        now=now,
        at_risk_window_days=at_risk_window_days,
        default_lead_time_days=default_lead_time_days,
    )


# --------------------------------------------------------------------------
# Flow 1 — ensure_project (the idempotent find-or-create)
# --------------------------------------------------------------------------


def ensure_project(
    order_id: str, *, event_order: dict[str, Any] | None = None
) -> list[OutboxRow]:
    """The event-fed find-or-create (design §3 Flow 1; task 2.4 intake path).

    Returns the outbox rows written by the transaction (published post-commit;
    empty when the event observed the committed state and changed nothing).

    Follows the order's intake path in the same idempotent transaction:
    transactional → auto-release (default rollout group + one release holding
    the sites, sites ``released``); umbrella → sites ``unreleased``, no release
    and no own-item projection; child → join the project named by its
    ``projectReference`` and link to its existing released site. A missing
    classification keeps the delivered behaviour (backward compatibility)."""
    # The event is a trigger, not a data source (ADR-0015): read the CURRENT
    # order over M2M before any write (T5). A 404 is permanent (the order no
    # longer exists); a 5xx/timeout is transient (→ redelivery → DLQ).
    order_resource = deps.get_order_client().get_order(order_id)
    # The order's stamped classification and references: carried on the create
    # event and on the order read-back; missing/unknown → delivered behaviour.
    classification = _classification_of(order_resource, event_order)
    project_reference_id = _reference_id_of(
        (order_resource, event_order), "projectReference"
    )
    parent_order_id = _reference_id_of(
        (order_resource, event_order), "parentOrderReference"
    )
    # Resolve the customer through party-account (D12 — the authoritative
    # registry + the PM-assignment key) only when the intake path needs the
    # customer's order-feed project: a child order joins the project named by
    # its ``projectReference``, so its join does not depend on the resolution.
    customer_external_id: str | None = None
    customer_name: str | None = None
    if classification not in _CHILD_CLASSIFICATIONS or not project_reference_id:
        customer_reference = _customer_reference(order_resource)
        customer_external_id, customer_name = deps.get_party_client().resolve_customer(
            customer_reference
        )
    order_state = _order_state(order_resource)
    requested_completion = _parse_datetime(
        order_resource.get("requestedCompletionDate")
    )
    sites = _site_entries(order_resource)
    item_ids = _order_item_ids(order_resource)
    # The scheduling defaults are read once per invocation (ADR-0039): the
    # lead time is snapshotted at project ensure; the at-risk window is live.
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    now = _now()
    # The event-fed projection path has no JWT: the actor is the component
    # (``system``) and the correlation id is the consumer's (design ›
    # Workflows 7; threat-model T-5 — never anonymous).
    actor = audit.system_actor()
    correlation_id = _correlation_id()
    # add-pm-assignment-and-checklists (task 8.1): populated by ``work`` when
    # this call **created** the project — the checklist instantiation runs in
    # the creation transaction and the fail-safe rule evaluation runs after it
    # commits (creation is safe; assignment never blocks it).
    created: dict[str, Any] = {}

    def work(conn: Executor) -> list[OutboxRow]:
        existing_order = repository.get_order_by_order_id(conn, order_id)
        effective_classification = classification

        project: dict[str, Any]
        project_created = False
        if effective_classification in _CHILD_CLASSIFICATIONS and project_reference_id:
            # A child order joins the project named by its projectReference.
            referenced = repository.get_project_by_id(conn, project_reference_id)
            if referenced is None:
                raise TmfApiError(
                    TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                    reason="ProjectNotProjected",
                    message=(
                        f"customer project '{project_reference_id}' is not "
                        "projected yet"
                    ),
                )
            project = referenced
        elif (
            effective_classification in _UMBRELLA_CLASSIFICATIONS
            and existing_order is not None
        ):
            existing_project = repository.get_project_by_id(
                conn, str(existing_order["customer_project_id"])
            )
            if existing_project is None:  # pragma: no cover — FK guarantees it
                raise TmfApiError(
                    TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                    reason="ProjectNotProjected",
                    message="the umbrella order's project is not projected",
                )
            project = existing_project
        else:
            if customer_external_id is None:
                raise TmfApiError(
                    TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                    reason="CustomerUnresolvable",
                    message="the order carries no resolvable customer reference",
                )
            project_name = customer_name or f"Customer project {customer_external_id}"
            project, project_created = repository.find_or_create_orderfeed_project(
                conn, customer_external_id=customer_external_id, name=project_name
            )
        project_id = str(project["id"])
        if project_created:
            # Instantiate the handoff + closure checklists **in the creation
            # transaction** (default templates; the order-feed path has no
            # explicit selection). A redelivered event observes the committed
            # instance (idempotent — the unique index M17).
            created["project_id"] = project_id
            checklists_domain.instantiate_checklists(conn, project_id=project_id)

        site_ids: list[str] = []
        new_site_ids: list[str] = []
        auto_rows: list[OutboxRow] = []

        if effective_classification in _UMBRELLA_CLASSIFICATIONS:
            # Umbrella: register the sites ``unreleased``, held in no release.
            # The umbrella's items are planning scope — never projected onto
            # its sites and never counted by its milestone.
            for entry in sites:
                site, site_created = repository.find_or_create_site(
                    conn,
                    project_id=project_id,
                    site_code=entry["site_code"],
                    site_name=entry["site_name"],
                    place_ref=entry["place_ref"],
                )
                site_id = str(site["id"])
                site_ids.append(site_id)
                if site_created:
                    audit.write(
                        conn,
                        entity_type="projectSite",
                        entity_id=site_id,
                        action="create",
                        actor=actor,
                        correlation_id=correlation_id,
                        new_values={
                            "siteCode": entry["site_code"],
                            "siteName": entry["site_name"],
                            "rolledUpStatus": site.get("rolled_up_status"),
                        },
                    )
            # Unreleased registration: initialise any site whose release state
            # is still NULL in one batched read (F-06 — no per-site read).
            if site_ids:
                state_rows = _select_rows(
                    conn,
                    _SELECT_SITE_RELEASE_STATES,
                    (site_ids,),
                    _SITE_RELEASE_STATE_COLUMNS,
                )
                for state_row in state_rows:
                    if state_row.get("release_state") is None:
                        conn.execute(
                            _UPDATE_SITE_RELEASE_STATE,
                            (_UNRELEASED, str(state_row["id"])),
                        )
        elif effective_classification in _CHILD_CLASSIFICATIONS:
            # Child: join the referenced project and its existing released
            # site — no new site or release, release state unchanged.
            for entry in sites:
                child_site = repository.get_site_by_code(
                    conn,
                    customer_project_id=project_id,
                    site_code=entry["site_code"],
                )
                if child_site is None:
                    raise TmfApiError(
                        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                        reason="SiteNotProjected",
                        message=(
                            f"site '{entry['site_code']}' is not projected on "
                            f"project '{project_id}' yet"
                        ),
                    )
                site_ids.append(str(child_site["id"]))
        else:
            # Transactional path (and the delivered behaviour for a missing
            # classification): register the order's sites find-or-create by
            # (project, site_code).
            transactional = effective_classification in _TRANSACTIONAL_CLASSIFICATIONS
            for entry in sites:
                site, site_created = repository.find_or_create_site(
                    conn,
                    project_id=project_id,
                    site_code=entry["site_code"],
                    site_name=entry["site_name"],
                    place_ref=entry["place_ref"],
                )
                site_id = str(site["id"])
                site_ids.append(site_id)
                if site_created:
                    new_site_ids.append(site_id)
                    audit.write(
                        conn,
                        entity_type="projectSite",
                        entity_id=site_id,
                        action="create",
                        actor=actor,
                        correlation_id=correlation_id,
                        new_values={
                            "siteCode": entry["site_code"],
                            "siteName": entry["site_name"],
                            "rolledUpStatus": site.get("rolled_up_status"),
                        },
                    )
                    if not transactional:
                        # Backward compatibility: the delivered order feed had
                        # no release gate, so a site it registers starts
                        # released (in no release).
                        conn.execute(_UPDATE_SITE_RELEASE_STATE, (_RELEASED, site_id))
            if transactional:
                auto_rows = _auto_release_sites(
                    conn,
                    project=project,
                    site_ids=site_ids,
                    now=now,
                    actor=actor,
                    correlation_id=correlation_id,
                )

        order, order_created = repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=order_id,
            order_state=order_state,
            requested_completion_date=requested_completion,
        )
        order_row_id = str(order["id"])
        # Capture the order snapshot (add-four-date-model, task 4.4 — D9): the
        # acceptance date, the snapshotted lead time, the committed date and
        # the product dependency edges. A redelivered event writes nothing
        # (diff-only).
        order = _apply_snapshot(
            conn, order, _snapshot_values(order, order_resource, default_lead)
        )

        any_item_created = False
        if effective_classification not in _UMBRELLA_CLASSIFICATIONS:
            # Link the execution order to its sites, then keep one projection
            # row per order item, state mirroring the order state (D4), and
            # recompute the roll-up of every affected site.
            for site_id in site_ids:
                repository.link_order_site(
                    conn, order_project_id=order_row_id, site_id=site_id
                )
            for item_id in item_ids:
                _, item_created = repository.find_or_create_order_item(
                    conn,
                    order_project_id=order_row_id,
                    order_item_id=item_id,
                    state=order_state,
                )
                any_item_created = any_item_created or item_created
            for site_id in site_ids:
                states = repository.item_states_for_site(conn, site_id)
                repository.update_site_rollup(
                    conn,
                    site_id=site_id,
                    rolled_up_status=domain.rollup_site_status(states),
                )

        rows: list[OutboxRow] = list(auto_rows)
        if project_created:
            rows.append(
                events.write_project_create_event(
                    conn, row=project, base_path=BASE_PATH, order_id=order_id
                )
            )

        # Derive the milestone (D7): due_date = the order's requested
        # completion date. An order without one derives no milestone (the
        # contract's Milestone.dueDate is required — nothing is invented).
        milestone_created = False
        milestone_due_changed = False
        if requested_completion is not None:
            milestone, milestone_created = repository.find_or_create_milestone(
                conn,
                project_id=project_id,
                order_project_id=order_row_id,
                name=_MILESTONE_NAME,
                due_date=requested_completion,
            )
            if not milestone_created and _norm_dt(milestone["due_date"]) != _norm_dt(
                requested_completion
            ):
                # A revision moved the order's requested completion date: the
                # recompute below syncs the milestone's requested_date/due_date
                # and announces the transition once; the audit keeps **one
                # update entry per site the milestone's order is delivered to**
                # (the D7 entity enum stays unchanged — the entry rides the
                # ``projectSite`` entity with the milestone order refs in
                # ``context``; m-1555 item 4).
                milestone_due_changed = True
                old_due = milestone["due_date"]
                for site_id in repository.site_ids_for_order(conn, order_row_id):
                    audit.write(
                        conn,
                        entity_type="projectSite",
                        entity_id=site_id,
                        action="update",
                        actor=actor,
                        correlation_id=correlation_id,
                        old_values={"dueDate": _audit_iso(old_due)},
                        new_values={"dueDate": _audit_iso(requested_completion)},
                        context={
                            "milestoneId": str(milestone["id"]),
                            "orderId": order_id,
                            "field": "dueDate",
                            "oldValue": _audit_iso(old_due),
                            "newValue": _audit_iso(requested_completion),
                        },
                    )

        # Recompute the four dates, SLA basis, forecasts and derived statuses
        # with the shared module and announce transitions only. On a redelivered
        # or state-only ensure (nothing created or moved) this is skipped —
        # refresh_rollup evaluates the state transition.
        if (
            order_created
            or any_item_created
            or milestone_created
            or milestone_due_changed
        ):
            rows.extend(
                recompute_order(
                    conn,
                    order,
                    now=now,
                    at_risk_window_days=window,
                    default_lead_time_days=default_lead,
                    new_site_ids=frozenset(new_site_ids),
                )
            )

        # A child order's items feed its umbrella's milestone (child orders,
        # not the umbrella's own items). A child-order revision is excluded
        # from the roll-up and its milestone.
        if effective_classification == "child" and parent_order_id is not None:
            umbrella_row = repository.get_order_by_order_id(conn, parent_order_id)
            if umbrella_row is None:
                raise TmfApiError(
                    TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                    reason="OrderNotLinkedYet",
                    message=(
                        f"parent umbrella order '{parent_order_id}' is not linked yet"
                    ),
                )
            _mirror_child_items(
                conn,
                umbrella_row_id=str(umbrella_row["id"]),
                child_order_id=order_id,
                item_ids=item_ids,
                state=order_state,
            )
            _sync_umbrella_dates(
                conn,
                umbrella_row_id=str(umbrella_row["id"]),
                child_order_id=order_id,
                child_row_id=order_row_id,
            )
            rows.extend(
                _recompute_umbrella_milestone(
                    conn,
                    umbrella_row,
                    now=now,
                    at_risk_window_days=window,
                    default_lead_time_days=default_lead,
                )
            )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    # add-pm-assignment-and-checklists (task 8.1, D3): AFTER the creation
    # transaction commits, the fail-safe rule evaluation runs — any failure
    # leaves the project unassigned (the queue is the recovery path) and never
    # blocks or rolls back creation. Gated on this call having created the
    # project (a redelivered event that observed the committed state does not
    # re-evaluate).
    if created and customer_external_id is not None:
        assignment_domain.apply_assignment_rules(
            deps.get_provider(),
            project_id=created["project_id"],
            customer_external_id=customer_external_id,
            order_id=order_id,
        )
    return rows


# --------------------------------------------------------------------------
# The site-writer seam (design › Workflows 7 — add-entity-audit-trail 5.2)
# --------------------------------------------------------------------------


def write_site(
    conn: Executor,
    *,
    site_id: str,
    changes: dict[str, Any],
    actor: tuple[str, ActorType],
    correlation_id: str,
    order_id: str | None = None,
) -> None:
    """The site-writer seam: apply site attribute/state changes and audit them
    in the caller's transaction.

    Change #9's enrichment write will call this seam with the submitting
    system's **verified** principal; until then the readiness scenario is
    staged through any system-actor call (design › Workflows 7 — the scenario
    pins the audit behavior: a ``stateChange`` entry, the system actor and the
    old/new readiness states — not the #9 mechanism).

    ``changes`` keys are ``project_site`` columns (``site_name``,
    ``place_ref``, ``rolled_up_status``). A ``rolled_up_status`` change is a
    **state** transition (``stateChange``); any other attribute change is an
    ``update``. The write and the entry commit atomically (T-3).
    """
    old = repository.get_site_by_id(conn, site_id)
    if old is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"site '{site_id}' does not exist"
        )
    repository.update_site_fields(conn, site_id=site_id, **changes)
    new = repository.get_site_by_id(conn, site_id)
    if new is None:  # pragma: no cover — the row was just read
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message=f"site '{site_id}' vanished")
    if old["rolled_up_status"] != new["rolled_up_status"]:
        audit.write(
            conn,
            entity_type="projectSite",
            entity_id=site_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values={"rolledUpStatus": old["rolled_up_status"]},
            new_values={"rolledUpStatus": new["rolled_up_status"]},
        )
        return
    old_map: dict[str, Any] = {}
    new_map: dict[str, Any] = {}
    for column, field in _SITE_AUDIT_FIELDS.items():
        if column in changes:
            old_map[field] = _audit_iso(old.get(column))
            new_map[field] = _audit_iso(new.get(column))
    if old_map:
        audit.write(
            conn,
            entity_type="projectSite",
            entity_id=site_id,
            action="update",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values=old_map,
            new_values=new_map,
        )


# --------------------------------------------------------------------------
# Flow 2 — refresh_rollup (the per-site and milestone roll-up)
# --------------------------------------------------------------------------


def refresh_rollup(order_id: str) -> list[OutboxRow]:
    """The roll-up refresh (design §3 Flow 2; the umbrella milestone).

    Returns the outbox rows written by the transaction (empty when nothing
    changed). For an umbrella order the milestone is re-derived from its child
    orders' items (the mirrored rows), never from the umbrella's own state; a
    child order's state change re-derives its umbrella's milestone."""
    # Read the CURRENT order state over M2M (the event is a trigger — T5).
    order_resource = deps.get_order_client().get_order(order_id)
    order_state = _order_state(order_resource)
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    now = _now()

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            # The order was never linked to a project (an event arrived
            # before its create trigger) — nothing to roll up.
            return []
        order_row_id = str(order["id"])

        requested_completion = order.get("requested_completion_date")
        if "requestedCompletionDate" in order_resource:
            requested_completion = _to_utc(
                order_resource.get("requestedCompletionDate")
            )

        # Update the order state.
        repository.update_order_state(
            conn,
            order_project_id=order_row_id,
            order_state=order_state,
            requested_completion_date=requested_completion,
        )
        # Refresh the snapshot/committed date when the resource carries them
        # (diff-only — a redelivered event writes nothing).
        order = _apply_snapshot(
            conn, order, _snapshot_values(order, order_resource, default_lead)
        )
        if _is_umbrella_order(order_resource):
            # The umbrella order's items are the mirrored child items: never
            # overwrite them with the umbrella's own state; re-derive the
            # umbrella milestone from them.
            umbrella = repository.get_order_by_order_id(conn, order_id)
            return _recompute_umbrella_milestone(
                conn,
                umbrella or order,
                now=now,
                at_risk_window_days=window,
                default_lead_time_days=default_lead,
            )

        # Update the order's items (D4 — same transaction).
        repository.update_order_item_states(
            conn, order_project_id=order_row_id, state=order_state
        )

        # Recompute each affected site's roll-up (cancelled items excluded).
        for site_id in repository.site_ids_for_order(conn, order_row_id):
            states = repository.item_states_for_site(conn, site_id)
            repository.update_site_rollup(
                conn,
                site_id=site_id,
                rolled_up_status=domain.rollup_site_status(states),
            )

        # Re-evaluate the milestone: achieved when all its order's items are
        # in a final successful state (D7). Achievement is one-way (an
        # achieved milestone is never un-achieved). The recompute below writes
        # the achievement's dates/derived status and announces the single
        # transition event.
        milestone = repository.get_milestone_by_order(conn, order_row_id)
        if milestone is not None and milestone["state"] != "achieved":
            item_states = repository.item_states_for_order(conn, order_row_id)
            if domain.milestone_achievable(item_states):
                repository.update_milestone_achieved(
                    conn,
                    milestone_id=str(milestone["id"]),
                    achieved_at=now,
                )

        reloaded_order = repository.get_order_by_order_id(conn, order_id)
        if reloaded_order is None:  # pragma: no cover — the row was just read
            return []
        rows = recompute_order(
            conn,
            reloaded_order,
            now=now,
            at_risk_window_days=window,
            default_lead_time_days=default_lead,
        )
        # A child order's state change re-derives its umbrella's milestone.
        rows.extend(
            _propagate_to_umbrella(
                conn,
                order_resource,
                child_order_id=order_id,
                child_row_id=order_row_id,
                now=now,
                at_risk_window_days=window,
                default_lead_time_days=default_lead,
                state=order_state,
            )
        )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows


# --------------------------------------------------------------------------
# add-four-date-model (task 4.4) — order date refresh and item completion
# --------------------------------------------------------------------------


def refresh_order_dates(order_id: str) -> list[OutboxRow]:
    """Refresh the requested/committed dates and the order snapshot from the
    CURRENT product order read (the ``ProductOrderAttributeValueChangeEvent``
    branch — the event is a trigger, not a data source, ADR-0015), then
    recompute site services, sites and the milestone with the shared module.

    Writes only changed values and announces transitions only; an unchanged
    refresh (or a redelivered event) returns ``[]`` and publishes nothing.
    """
    order_resource = deps.get_order_client().get_order(order_id)
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days
    now = _now()

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            return []
        order_row_id = str(order["id"])
        snapshot = _snapshot_values(order, order_resource, default_lead)
        order = _apply_snapshot(conn, order, snapshot)
        if "requestedCompletionDate" in order_resource:
            requested = _to_utc(order_resource.get("requestedCompletionDate"))
            if not _same_dt(order.get("requested_completion_date"), requested):
                repository.update_order_dates(
                    conn,
                    order_project_id=order_row_id,
                    requested_completion_date=requested,
                    expected_completion_date=snapshot["expected_completion_date"],
                )
        reloaded_order = repository.get_order_by_order_id(conn, order_id)
        if reloaded_order is None:  # pragma: no cover — the row was just read
            return []
        rows = recompute_order(
            conn,
            reloaded_order,
            now=now,
            at_risk_window_days=window,
            default_lead_time_days=default_lead,
        )
        rows.extend(
            _propagate_to_umbrella(
                conn,
                order_resource,
                child_order_id=order_id,
                child_row_id=order_row_id,
                now=now,
                at_risk_window_days=window,
                default_lead_time_days=default_lead,
            )
        )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows


def record_actual_date(
    order_id: str,
    order_item_id: str,
    actual_date: datetime | None,
    *,
    now: datetime | None = None,
) -> list[OutboxRow]:
    """Record a site service's actual completion date (monotonic:
    ``max(existing, actual_date)``) and recompute the order's derived dates,
    forecasts and statuses with the shared module.

    The orchestration ``PlanItemDateChangeEvent`` branch calls this with the
    payload's ``actualDate``. An unlinked order is transient (redelivery — RC-3);
    an unknown order item is permanent (404 classification). Writes and
    announces transitions only.
    """
    fixed_now = now if now is not None else _now()
    order_resource = _read_order_or_none(order_id)
    defaults = get_scheduling_defaults()
    default_lead = defaults.default_lead_time_days
    window = defaults.at_risk_window_days

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, order_id)
        if order is None:
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="OrderNotLinkedYet",
                message=f"product order '{order_id}' is not linked to a project",
            )
        order_row_id = str(order["id"])
        order = backfill_order_snapshot(
            conn, order, default_lead_time_days=default_lead
        )
        item = repository.get_order_item(
            conn, order_project_id=order_row_id, order_item_id=order_item_id
        )
        if item is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"order item '{order_item_id}' is not projected",
            )
        existing_actual = _to_utc(item.get("actual_date"))
        new_actual = existing_actual
        if actual_date is not None:
            candidate = _to_utc(actual_date)
            if candidate is not None and (
                existing_actual is None or candidate > existing_actual
            ):
                new_actual = candidate
        if not _same_dt(existing_actual, new_actual):
            source = item.get("sla_basis_source")
            derived = item.get("derived_status")
            repository.update_order_item_four_dates(
                conn,
                item_id=str(item["id"]),
                requested_date=_to_utc(item.get("requested_date")),
                committed_date=_to_utc(item.get("committed_date")),
                computed_forecast_date=_to_utc(item.get("computed_forecast_date")),
                actual_date=new_actual,
                sla_basis_date=_to_utc(item.get("sla_basis_date")),
                sla_basis_source=source if isinstance(source, str) else None,
                derived_status=derived if isinstance(derived, str) else None,
            )
        rows = recompute_order(
            conn,
            order,
            now=fixed_now,
            at_risk_window_days=window,
            default_lead_time_days=default_lead,
        )
        rows.extend(
            _propagate_to_umbrella(
                conn,
                order_resource,
                child_order_id=order_id,
                child_row_id=order_row_id,
                now=fixed_now,
                at_risk_window_days=window,
                default_lead_time_days=default_lead,
            )
        )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows


# --------------------------------------------------------------------------
# Flow 3 — apply_jeopardy (the forward seam, D5/T6)
# --------------------------------------------------------------------------


def apply_jeopardy(signal: domain.JeopardySignal) -> list[OutboxRow]:
    """Apply one validated jeopardy signal (design §3 Flow 3). Returns the
    outbox rows written by the transaction (empty when nothing changed).

    The payload shape is validated by the caller **before** this runs (T6 —
    malformed → permanent ack, no partial write); the milestone's jeopardy is
    **recomputed from the projection rows**, never taken from the raw signal.
    The order read-back supplies the child's ``parentOrderReference`` (F-07 —
    the umbrella is resolved directly, never by scanning the project's orders).
    """
    order_resource = _read_order_or_none(signal.order_id)
    defaults = get_scheduling_defaults()
    now = _now()

    def work(conn: Executor) -> list[OutboxRow]:
        order = repository.get_order_by_order_id(conn, signal.order_id)
        if order is None:
            # The order is not linked to any project **yet** — an
            # out-of-order signal (its create event has not been processed)
            # is transient (RC-3): redelivery re-checks once the order is
            # linked; a genuinely dead order exhausts the redeliveries into
            # the DLQ (the designed operator-redrive path). "Not yet linked"
            # must not be conflated with "never linked" (permanent).
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="OrderNotLinkedYet",
                message=f"product order '{signal.order_id}' is not linked to a project",
            )
        order_row_id = str(order["id"])

        updated = repository.set_order_item_jeopardy(
            conn,
            order_project_id=order_row_id,
            order_item_id=signal.order_item_id,
            jeopardy=signal.jeopardy,
            reason=signal.reason,
        )
        if not updated:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"order item '{signal.order_item_id}' is not projected",
            )

        # Recompute the milestone's jeopardy from the projection rows (T6).
        rows: list[OutboxRow] = []
        milestone = repository.get_milestone_by_order(conn, order_row_id)
        if milestone is not None:
            items = repository.get_order_items(conn, order_row_id)
            jeopardy, reason = domain.milestone_jeopardy(items)
            if (
                milestone["jeopardy"] != jeopardy
                or milestone["jeopardy_reason"] != reason
            ):
                repository.update_milestone_jeopardy(
                    conn,
                    milestone_id=str(milestone["id"]),
                    jeopardy=jeopardy,
                    reason=reason,
                )
                updated_milestone = repository.get_milestone_by_id(
                    conn, str(milestone["id"])
                )
                if updated_milestone is not None:
                    rows.append(
                        events.write_milestone_state_change_event(
                            conn,
                            row=updated_milestone,
                            order_id=repository.get_order_id_by_row(conn, order_row_id),
                        )
                    )

        # A child item's jeopardy propagates to its umbrella order's milestone
        # (the child orders' items, not the umbrella's own). The umbrella is
        # resolved from the order read-back's parentOrderReference (F-07).
        parent_order_id = _parent_order_id_of(order_resource)
        umbrella_row = (
            repository.get_order_by_order_id(conn, parent_order_id)
            if parent_order_id is not None
            else None
        )
        if umbrella_row is not None:
            umbrella_row_id = str(umbrella_row["id"])
            mirror_key = _mirror_key(signal.order_id, signal.order_item_id)
            mirror = repository.get_order_item(
                conn, order_project_id=umbrella_row_id, order_item_id=mirror_key
            )
            if mirror is not None:
                repository.set_order_item_jeopardy(
                    conn,
                    order_project_id=umbrella_row_id,
                    order_item_id=mirror_key,
                    jeopardy=signal.jeopardy,
                    reason=signal.reason,
                )
                rows.extend(
                    _recompute_umbrella_milestone(
                        conn,
                        umbrella_row,
                        now=now,
                        at_risk_window_days=defaults.at_risk_window_days,
                        default_lead_time_days=defaults.default_lead_time_days,
                    )
                )
        return rows

    rows = run_transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return rows
