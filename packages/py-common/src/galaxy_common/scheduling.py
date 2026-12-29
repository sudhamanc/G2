"""Shared, pure four-date derivation rules (add-four-date-model, ADR-0040).

One implementation of the date and derived-status arithmetic used by both
``orchestration`` (plan items) and ``project-management`` (sites, site
services and milestones) so the two components can never disagree.

The module is side-effect free: no I/O, no ambient clock. Every function takes
its inputs and ``now`` explicitly. All arithmetic is on timezone-aware UTC
instants; the acceptance anchor is the UTC calendar date of the order's
``creationDate`` at ``00:00:00Z``; a lead time adds ``timedelta(days=N)`` and
comparisons are strict (``>``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

__all__ = [
    "CLASSIFIED_FINAL_PLAN_ITEM_STATES",
    "COMPLETED_STATES",
    "NOT_APPLICABLE_STATES",
    "Basis",
    "DateSource",
    "ItemFacts",
    "PlanDateStatus",
    "PlanItemDerived",
    "PlanItemFacts",
    "ProductFacts",
    "ProjectDerivedStatus",
    "ProjectFacts",
    "ServiceFacts",
    "aggregate_site_status",
    "derive_plan_item",
    "derive_project_status",
    "effective_completion",
    "plan_item_forecasts",
    "product_forecasts",
    "site_and_milestone_forecast",
    "site_lead_time_days",
    "sla_basis",
]


class DateSource(str, Enum):
    """Which date is the SLA basis: the commitment or the lead-time fallback."""

    committed = "committed"
    lead_time_fallback = "leadTimeFallback"


class PlanDateStatus(str, Enum):
    """Derived date status of an orchestration plan item."""

    on_track = "onTrack"
    at_risk = "atRisk"
    overdue = "overdue"
    complete = "complete"
    not_applicable = "notApplicable"


class ProjectDerivedStatus(str, Enum):
    """Derived status of a project site, site service or milestone."""

    complete = "complete"
    cancelled = "cancelled"
    rejected = "rejected"
    jeopardy_held = "jeopardyHeld"
    overdue = "overdue"
    at_risk = "atRisk"
    on_track = "onTrack"


#: Plan-item states excluded from At-Risk and Overdue (``rolled_over`` is not
#: final — it continues as in-flight; SV-ADV-3).
CLASSIFIED_FINAL_PLAN_ITEM_STATES: frozenset[str] = frozenset(
    {"completed", "failed", "skipped", "cancelled", "compensated"}
)
#: Plan-item states meaning the work is fulfilled.
COMPLETED_STATES: frozenset[str] = frozenset({"completed"})
#: Final non-completed plan-item states; they derive ``notApplicable``.
NOT_APPLICABLE_STATES: frozenset[str] = frozenset(
    {"failed", "skipped", "cancelled", "compensated"}
)


@dataclass(frozen=True)
class Basis:
    """The SLA basis date and where it came from."""

    basis_date: datetime | None
    source: DateSource | None


@dataclass(frozen=True)
class PlanItemFacts:
    """Inputs known about one plan item at evaluation time."""

    state: str | None
    acceptance_date: datetime | None
    lead_time_days: int
    committed_date: datetime | None = None
    forecast_date: datetime | None = None
    actual_date: datetime | None = None


@dataclass(frozen=True)
class PlanItemDerived:
    """Derived dates, flags and status for one plan item."""

    effective_forecast_date: datetime | None
    sla_basis_date: datetime | None
    sla_basis_source: DateSource | None
    at_risk: bool
    overdue: bool
    derived_status: PlanDateStatus | None


@dataclass(frozen=True)
class ProductFacts:
    """One product (or plan-item product node) for forecast/lead-time math.

    ``effective_completion`` is the product's effective completion already
    resolved from its own work: actual date when complete, else its forecast.
    """

    key: str
    depends_on: tuple[str, ...] = ()
    lead_time_days: int = 14
    effective_completion: datetime | None = None


@dataclass(frozen=True)
class ItemFacts:
    """One plan item for ``plan_item_forecasts``.

    ``product_key`` names the product the item belongs to (used with the
    ``products`` dependency mapping); ``forecast_date`` is the item's current
    forecast (which completed work replaces with ``actual_date``).
    """

    key: str
    product_key: str
    state: str | None = None
    forecast_date: datetime | None = None
    actual_date: datetime | None = None


@dataclass(frozen=True)
class ServiceFacts:
    """One site service for project-management forecast/status derivation."""

    key: str
    depends_on: tuple[str, ...] = ()
    computed_forecast_date: datetime | None = None
    forecast_override_date: datetime | None = None
    actual_date: datetime | None = None
    complete: bool = False


@dataclass(frozen=True)
class ProjectFacts:
    """Inputs known about a site service or milestone at evaluation time."""

    order_state: str
    acceptance_date: datetime | None
    lead_time_days: int
    committed_date: datetime | None = None
    complete: bool = False
    computed_forecast_date: datetime | None = None
    forecast_override_date: datetime | None = None


def _acceptance_anchor(acceptance_date: datetime | None) -> datetime | None:
    """The UTC calendar date of the acceptance instant at ``00:00:00Z``.

    A naive input is treated as UTC (boundary validation refuses naive input
    before it reaches the module).
    """
    if acceptance_date is None:
        return None
    utc = (
        acceptance_date.astimezone(UTC)
        if acceptance_date.tzinfo is not None
        else acceptance_date.replace(tzinfo=UTC)
    )
    return datetime(utc.year, utc.month, utc.day, tzinfo=UTC)


def sla_basis(
    *,
    acceptance_date: datetime | None,
    lead_time_days: int,
    committed_date: datetime | None,
) -> Basis:
    """The SLA basis: committed date when set, else acceptance + lead time."""
    if committed_date is not None:
        return Basis(basis_date=committed_date, source=DateSource.committed)
    anchor = _acceptance_anchor(acceptance_date)
    if anchor is None:
        return Basis(basis_date=None, source=None)
    return Basis(
        basis_date=anchor + timedelta(days=lead_time_days),
        source=DateSource.lead_time_fallback,
    )


def effective_completion(
    *,
    actual_date: datetime | None,
    effective_forecast_date: datetime | None,
) -> datetime | None:
    """The actual date when one exists, else the effective forecast date."""
    if actual_date is not None:
        return actual_date
    return effective_forecast_date


def derive_plan_item(
    *,
    facts: PlanItemFacts,
    now: datetime,
    at_risk_window_days: int,
) -> PlanItemDerived:
    """Derive an orchestration plan item's status, At-Risk and Overdue flags.

    Precedence: ``complete`` (state ``completed``), ``notApplicable`` (final
    non-completed state), ``overdue`` (state not final and ``now`` strictly
    past the SLA basis), ``atRisk`` (not complete, not final, not overdue,
    forecast strictly past the basis or past ``basis - window`` when the
    window is positive), else ``onTrack``. An Overdue item is never At-Risk.
    """
    basis = sla_basis(
        acceptance_date=facts.acceptance_date,
        lead_time_days=facts.lead_time_days,
        committed_date=facts.committed_date,
    )
    completed = facts.state in COMPLETED_STATES
    final = facts.state in CLASSIFIED_FINAL_PLAN_ITEM_STATES
    effective_forecast_date = effective_completion(
        actual_date=facts.actual_date if completed else None,
        effective_forecast_date=facts.forecast_date,
    )

    overdue = not final and basis.basis_date is not None and now > basis.basis_date

    at_risk = False
    if (
        not completed
        and not final
        and not overdue
        and basis.basis_date is not None
        and effective_forecast_date is not None
    ):
        threshold = (
            basis.basis_date - timedelta(days=at_risk_window_days)
            if at_risk_window_days > 0
            else basis.basis_date
        )
        at_risk = effective_forecast_date > threshold

    if completed:
        derived_status = PlanDateStatus.complete
    elif facts.state in NOT_APPLICABLE_STATES:
        derived_status = PlanDateStatus.not_applicable
    elif overdue:
        derived_status = PlanDateStatus.overdue
    elif at_risk:
        derived_status = PlanDateStatus.at_risk
    else:
        derived_status = PlanDateStatus.on_track

    return PlanItemDerived(
        effective_forecast_date=effective_forecast_date,
        sla_basis_date=basis.basis_date,
        sla_basis_source=basis.source,
        at_risk=at_risk,
        overdue=overdue,
        derived_status=derived_status,
    )


def _max_optional(values: Iterable[datetime | None]) -> datetime | None:
    """Latest of the non-``None`` datetimes, or ``None`` when there is none."""
    result: datetime | None = None
    for value in values:
        if value is not None and (result is None or value > result):
            result = value
    return result


def product_forecasts(
    *,
    acceptance_date: datetime | None,
    products: Sequence[ProductFacts],
    lead_time_days: int,
) -> dict[str, datetime | None]:
    """Forecast per product: acceptance/dependency floor plus lead time.

    ``product_forecast(P) = max(acceptance_date, max over prerequisite
    products Q of product_effective_completion(Q)) + lead_time_days``. A
    prerequisite without a resolved effective completion contributes its own
    product forecast. Cycles are broken safely (the cyclic edge contributes
    nothing).
    """
    anchor = _acceptance_anchor(acceptance_date)
    by_key: dict[str, ProductFacts] = {product.key: product for product in products}
    memo: dict[str, datetime | None] = {}

    def resolve(key: str, stack: frozenset[str]) -> datetime | None:
        if key in memo:
            return memo[key]
        if key in stack:
            return None
        product = by_key.get(key)
        if product is None:
            return None
        next_stack = stack | {key}
        base: datetime | None = anchor
        for prerequisite_key in product.depends_on:
            prerequisite = by_key.get(prerequisite_key)
            if prerequisite is None:
                continue
            contribution = prerequisite.effective_completion
            if contribution is None:
                contribution = resolve(prerequisite_key, next_stack)
            base = _max_optional((base, contribution))
        forecast = base + timedelta(days=lead_time_days) if base is not None else None
        memo[key] = forecast
        return forecast

    return {key: resolve(key, frozenset()) for key in by_key}


def site_lead_time_days(*, products: Sequence[ProductFacts]) -> int:
    """Longest-path sum of product lead times over ``reliesOn``/``dependsOn``.

    Independent products contribute the lead time once; a dependent product
    adds its lead time to the longest prerequisite path. Cycles are broken
    safely (the cyclic edge contributes nothing).
    """
    by_key: dict[str, ProductFacts] = {product.key: product for product in products}
    memo: dict[str, int] = {}

    def longest(key: str, stack: frozenset[str]) -> int:
        if key in memo:
            return memo[key]
        if key in stack:
            return 0
        product = by_key[key]
        next_stack = stack | {key}
        best_prerequisite = 0
        for prerequisite_key in product.depends_on:
            if prerequisite_key not in by_key:
                continue
            best_prerequisite = max(
                best_prerequisite,
                longest(prerequisite_key, next_stack),
            )
        result = product.lead_time_days + best_prerequisite
        memo[key] = result
        return result

    return max((longest(key, frozenset()) for key in by_key), default=0)


def plan_item_forecasts(
    *,
    acceptance_date: datetime | None,
    lead_time_days: int,
    dependencies: Mapping[str, Sequence[str]],
    products: Mapping[str, Sequence[str]],
    items: Sequence[ItemFacts],
) -> dict[str, datetime | None]:
    """Recompute every plan item's forecast from product and item dependencies.

    ``dependencies`` maps an item key to the item keys it depends on; ``products``
    maps a product key to its prerequisite product keys. A product's effective
    completion is the latest effective completion of its items (actual date
    when completed, else the item's computed forecast); a product forecast is
    ``max(acceptance_date, prerequisite effective completions) + lead_time_days``;
    an item forecast is ``max(product forecast, dependency effective
    completions)``; a completed item's forecast equals its actual date. Cycles
    are broken safely.
    """
    anchor = _acceptance_anchor(acceptance_date)
    items_by_key: dict[str, ItemFacts] = {item.key: item for item in items}
    item_keys_by_product: dict[str, list[str]] = {}
    for item in items:
        item_keys_by_product.setdefault(item.product_key, []).append(item.key)

    item_memo: dict[str, datetime | None] = {}
    effective_memo: dict[str, datetime | None] = {}
    product_memo: dict[str, datetime | None] = {}

    def item_forecast(key: str, stack: frozenset[str]) -> datetime | None:
        if key in item_memo:
            return item_memo[key]
        if f"i:{key}" in stack:
            return None
        item = items_by_key.get(key)
        if item is None:
            return None
        next_stack = stack | {f"i:{key}"}
        if item.state in COMPLETED_STATES:
            result = (
                item.actual_date if item.actual_date is not None else item.forecast_date
            )
            item_memo[key] = result
            return result
        base = product_forecast(item.product_key, next_stack)
        for dependency_key in dependencies.get(key, ()):
            contribution = item_effective_completion(dependency_key, next_stack)
            base = _max_optional((base, contribution))
        item_memo[key] = base
        return base

    def item_effective_completion(key: str, stack: frozenset[str]) -> datetime | None:
        if key in effective_memo:
            return effective_memo[key]
        if f"i:{key}" in stack:
            return None
        item = items_by_key.get(key)
        if item is None:
            return None
        if item.state in COMPLETED_STATES and item.actual_date is not None:
            effective_memo[key] = item.actual_date
            return item.actual_date
        result = item_forecast(key, stack)
        effective_memo[key] = result
        return result

    def product_effective_completion(
        product_key: str, stack: frozenset[str]
    ) -> datetime | None:
        return _max_optional(
            item_effective_completion(item_key, stack)
            for item_key in item_keys_by_product.get(product_key, ())
        )

    def product_forecast(product_key: str, stack: frozenset[str]) -> datetime | None:
        if product_key in product_memo:
            return product_memo[product_key]
        if f"p:{product_key}" in stack:
            return None
        next_stack = stack | {f"p:{product_key}"}
        base: datetime | None = anchor
        for prerequisite_key in products.get(product_key, ()):
            contribution = product_effective_completion(prerequisite_key, next_stack)
            if contribution is None:
                contribution = product_forecast(prerequisite_key, next_stack)
            base = _max_optional((base, contribution))
        result = base + timedelta(days=lead_time_days) if base is not None else None
        product_memo[product_key] = result
        return result

    return {item.key: item_forecast(item.key, frozenset()) for item in items}


def _service_effective_forecast(service: ServiceFacts) -> datetime | None:
    """Effective forecast of a service: the override when set, else computed."""
    if service.forecast_override_date is not None:
        return service.forecast_override_date
    return service.computed_forecast_date


def site_and_milestone_forecast(*, services: Sequence[ServiceFacts]) -> datetime | None:
    """Latest effective completion across a site's or milestone's services.

    A service's effective completion is its actual date when complete, else
    its effective forecast (override when set, otherwise the computed one).
    """
    return _max_optional(
        effective_completion(
            actual_date=service.actual_date if service.complete else None,
            effective_forecast_date=_service_effective_forecast(service),
        )
        for service in services
    )


def derive_project_status(
    *,
    facts: ProjectFacts,
    now: datetime,
    at_risk_window_days: int,
) -> ProjectDerivedStatus:
    """Derive a project site service or milestone status.

    Precedence: ``complete``, ``cancelled`` (order cancelled), ``rejected``
    (order rejected/failed), ``jeopardyHeld`` (order held), ``overdue``
    (``now`` strictly past the SLA basis), ``atRisk`` (effective forecast
    strictly past the basis, or past ``basis - window`` when the window is
    positive), else ``onTrack``. Cancelled, rejected and held items never
    derive overdue or at-risk.
    """
    if facts.complete:
        return ProjectDerivedStatus.complete
    if facts.order_state == "cancelled":
        return ProjectDerivedStatus.cancelled
    if facts.order_state in ("rejected", "failed"):
        return ProjectDerivedStatus.rejected
    if facts.order_state == "held":
        return ProjectDerivedStatus.jeopardy_held

    basis = sla_basis(
        acceptance_date=facts.acceptance_date,
        lead_time_days=facts.lead_time_days,
        committed_date=facts.committed_date,
    )
    effective_forecast_date = (
        facts.forecast_override_date
        if facts.forecast_override_date is not None
        else facts.computed_forecast_date
    )

    if basis.basis_date is not None and now > basis.basis_date:
        return ProjectDerivedStatus.overdue
    if basis.basis_date is not None and effective_forecast_date is not None:
        threshold = (
            basis.basis_date - timedelta(days=at_risk_window_days)
            if at_risk_window_days > 0
            else basis.basis_date
        )
        if effective_forecast_date > threshold:
            return ProjectDerivedStatus.at_risk
    return ProjectDerivedStatus.on_track


def aggregate_site_status(
    *, service_statuses: Sequence[ProjectDerivedStatus]
) -> ProjectDerivedStatus:
    """Roll up a site's derived status from its services' derived statuses.

    Precedence: ``complete`` when all services are complete, else
    ``cancelled`` when all are cancelled, else ``rejected`` if any is
    rejected, else ``jeopardyHeld`` if any is held, else ``overdue`` if any
    is overdue, else ``atRisk`` if any is at-risk, else ``onTrack``. A site
    with no services is ``onTrack``.
    """
    statuses = list(service_statuses)
    if not statuses:
        return ProjectDerivedStatus.on_track
    if all(status is ProjectDerivedStatus.complete for status in statuses):
        return ProjectDerivedStatus.complete
    if all(status is ProjectDerivedStatus.cancelled for status in statuses):
        return ProjectDerivedStatus.cancelled
    if any(status is ProjectDerivedStatus.rejected for status in statuses):
        return ProjectDerivedStatus.rejected
    if any(status is ProjectDerivedStatus.jeopardy_held for status in statuses):
        return ProjectDerivedStatus.jeopardy_held
    if any(status is ProjectDerivedStatus.overdue for status in statuses):
        return ProjectDerivedStatus.overdue
    if any(status is ProjectDerivedStatus.at_risk for status in statuses):
        return ProjectDerivedStatus.at_risk
    return ProjectDerivedStatus.on_track
