"""The shared idempotent plan-building module (D1) — one module, one result.

Keyed on the service order id: reads the current service order (event is a
trigger, not a data source — ADR-0015) and — once — the current product order
(``creationDate`` as the acceptance anchor, ``requestedCompletionDate``,
``expectedCompletionDate``, the ``productOrderItemRelationship[]`` edges and
the item ids the plan items join on), resolves each item's published pattern
version (immutable; stamped on every item at build time), runs
``galaxy_fulfillment_dsl.expand()`` — the same pure expander the dry run
uses, so preview and real plan cannot drift — resolves and pins each
capability-target call step's routing at plan-item creation (design §5),
computes the four-date snapshot and the initial dates with
``galaxy_common.scheduling``, and persists plan + items + outbox
``OrchestrationPlanCreateEvent`` in one transaction. A duplicate trigger finds
the plan, returns the original and publishes nothing further. Called by both
the sync REST trigger and the coordinator's async branch.

**The build sequence (design › Plan coordinator › Transaction boundaries + §5):**

1. pre-check: ``load_plan_by_service_order`` — an existing plan is returned
   immediately (``created=False``) with no read, no resolution and no publish;
2. read the service order from service-ordering (404 when unknown);
3. read the product order **once** (add-four-date-model task 3.4): the plan's
   snapshot (``acceptance_date`` = ``creationDate``, ``lead_time_days`` from
   the scheduling-defaults reader — the only place it is captured — and the
   opaque ``product_dependencies`` edges) and each item's requested / committed
   / forecast dates, SLA basis + source and initial derived status, computed
   with ``galaxy_common.scheduling``; ``due_date`` is written as the
   requested-date alias and each item carries its ``product_order_item_id``
   (the service order item's ``productOrderItemId``);
4. per service order item: resolve the spec's **published** pattern version
   through service-catalog and expand it against the item's sites (the
   per-site fan-out sample) — all network I/O happens **before** the
   transaction;
5. capability-target call steps: capture one resolution instant, resolve each
   distinct ``(capability, context)`` pair through the hub and pin the routing
   columns — before the transaction too; an unregistered capability (400
   ``UnknownCapability``) or hub outage (503 ``DependencyUnavailable``) stops
   here, leaving no plan, no outbox row and no event;
6. Tx1: ``INSERT orchestration_plan`` (``UNIQUE (service_order_id)`` —
   m-1119) + the items (service order item ref, pattern id/version, step id,
   step name, site, dependencies — resolved in build order, PONR position,
   the four dates/basis/derived status, the build-time input fingerprint and the
   pinned routing columns for capability items) + the outbox ``OrchestrationPlanCreateEvent`` row + one
   ``PlanItemAtRiskRaisedEvent`` per item initially At-Risk (CR-3 — entering
   At-Risk at build is the transition);
7. a duplicate creation event or re-submitted sync trigger hits the unique
   constraint: the transaction rolls back (its outbox row with it — **no
   second event**), the original plan is loaded and returned;
8. post-commit: ``HubPublisher.publish`` with absorbed failure (the sweeper
   republishes anything unpublished).

The sync entry is additionally wrapped in the delivered
``IdempotencyGateway`` (``Idempotency-Key`` required; principal-scoped;
replay returns the original status+body) — the wrapping lives in
:mod:`orchestration.commands`; this module is the one idempotent result both
entries share.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import psycopg.errors

from galaxy_common import TmfApiError, TmfErrorKind, db
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.scheduling import (
    ItemFacts,
    PlanItemFacts,
    derive_plan_item,
    plan_item_forecasts,
)
from galaxy_common.scheduling_config import get_scheduling_defaults
from galaxy_fulfillment_dsl.expand import InvalidSampleError, PlanItem, Sample, expand
from orchestration import audit, config, deps, events, repository
from orchestration.hub_client import ResolutionOutcome

#: The relationship types that make one product a prerequisite of another
#: (design › Data model — the ``product_dependencies`` snapshot and the
#: product forecast graph).
_DEPENDENCY_RELATIONSHIP_TYPES = frozenset({"reliesOn", "dependsOn"})

__all__ = [
    "PlanBuildResult",
    "bind_item_site",
    "bound_site",
    "build_plan_for_service_order",
    "input_fingerprint",
    "input_values",
    "order_context",
    "pinned_routing",
    "resolve_capability_outcome",
    "site_of",
    "sites_of",
]

#: Resolution context attributes are non-empty strings of at most 256
#: characters (the hub capabilityResolution query validation). A value that
#: breaks the constraint is omitted from the context — consistent with the
#: "absent attribute is omitted" rule — so the query stays valid and the item
#: still resolves on the remaining context (threat-model F-3).
_MAX_CONTEXT_VALUE_LENGTH = 256


def _context_value(value: Any) -> str | None:
    """A valid resolution context value, or None when absent/invalid."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_CONTEXT_VALUE_LENGTH
    ):
        return None
    return value


def _related_party_id(order: dict[str, Any], role: str) -> str | None:
    """The service order ``relatedParty`` id for ``role`` (non-empty string)."""
    for party in order.get("relatedParty") or []:
        if isinstance(party, dict) and party.get("role") == role:
            value = _context_value(party.get("id"))
            if value is not None:
                return value
    return None


def _characteristic_value(soi: dict[str, Any], name: str) -> Any:
    """The service order item ``serviceCharacteristic`` value named ``name``."""
    service = soi.get("service") or {}
    for entry in service.get("serviceCharacteristic") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry.get("value")
    return None


def _product_specification_id(
    product_order: dict[str, Any] | None, soi: dict[str, Any]
) -> str | None:
    """The product order item matching ``soi.productOrderItemId``'s
    ``product.productSpecification.id`` (None when absent/unmatched)."""
    if not isinstance(product_order, dict):
        return None
    item_ref = soi.get("productOrderItemId")
    if not item_ref:
        return None
    for item in product_order.get("productOrderItem") or []:
        if isinstance(item, dict) and str(item.get("id")) == str(item_ref):
            product = item.get("product") or {}
            specification = product.get("productSpecification") or {}
            return _context_value(specification.get("id"))
    return None


def order_context(
    order: dict[str, Any], product_order: dict[str, Any] | None, soi: dict[str, Any]
) -> dict[str, str]:
    """The capability resolution context for one service order item (design
    §5.1): ``customerId``, ``productSpecificationId``, ``region`` and
    ``vendor``. An absent attribute — and any invalid (empty, non-string or
    over 256-character) value — is omitted from the returned dict (never
    ``None``), so the hub query stays valid (threat-model F-3)."""
    context: dict[str, str] = {}
    customer_id = _related_party_id(order, config.CUSTOMER_RELATED_PARTY_ROLE)
    if customer_id is not None:
        context["customerId"] = customer_id
    specification_id = _product_specification_id(product_order, soi)
    if specification_id is not None:
        context["productSpecificationId"] = specification_id
    region = _context_value(_characteristic_value(soi, config.CHARACTERISTIC_COUNTRY))
    if region is not None:
        context["region"] = region
    vendor = _context_value(_characteristic_value(soi, config.CHARACTERISTIC_VENDOR))
    if vendor is not None:
        context["vendor"] = vendor
    return context


@dataclass(frozen=True)
class PlanBuildResult:
    """The one result both entries share: the plan row, its items and
    whether this call **created** the plan (a duplicate returns the original
    with ``created=False`` and publishes nothing further)."""

    plan: dict[str, Any]
    items: list[dict[str, Any]]
    created: bool


def site_of(soi: dict[str, Any]) -> str | None:
    """The service order item's site — ``place[].id`` **or** ``place[].code``
    (the m-0437 lesson: CPQ-shaped orders carry ``code``, not ``id``; a
    reader that takes only one shape silently drops sites)."""
    service = soi.get("service") or {}
    for entry in service.get("place") or []:
        if not isinstance(entry, dict):
            continue
        site = entry.get("id") or entry.get("code")
        if site:
            return str(site)
    return None


def sites_of(soi: dict[str, Any]) -> list[str]:
    """The item's ordered sites (the fan-out sample), de-duplicated,
    preserving order."""
    service = soi.get("service") or {}
    sites: list[str] = []
    for entry in service.get("place") or []:
        if not isinstance(entry, dict):
            continue
        site = entry.get("id") or entry.get("code")
        if site and str(site) not in sites:
            sites.append(str(site))
    return sites


def bound_site(branch_site: str | None, soi: dict[str, Any]) -> str | None:
    """The site a plan item for ``soi`` records (ADR-0053 rule D1): the
    per-site fan-out branch site when the expanded item is a member of a
    branch (``branch_site is not None``), else the sole de-duplicated site of
    its service order item, else ``None`` — no site chosen among several and
    nothing invented.

    The caller MUST have expanded the item with ``Sample.of(sites_of(soi))``
    so ``validate_sample`` ran on the same site list (threat-model ADV-2);
    this helper trusts the validated sample and re-validates nothing."""
    if branch_site is not None:
        return branch_site
    sites = sites_of(soi)
    if len(sites) == 1:
        return sites[0]
    return None


def bind_item_site(item: PlanItem, soi: dict[str, Any]) -> PlanItem:
    """The frozen ``PlanItem`` with its site bound by :func:`bound_site`
    (``dataclasses.replace`` — returns a copy; never mutates the expander's
    item). Every field other than ``site_id`` is carried unchanged."""
    return replace(item, site_id=bound_site(item.site_id, soi))


def input_values(soi: dict[str, Any]) -> dict[str, Any]:
    """The item's build inputs, **field-wise** (specification, site,
    characteristics) — the payload ``input_fingerprint`` hashes, stored in
    ``orchestration_plan_item.input_values`` (add-entity-audit-trail, design ›
    Data model / Q1 resolution, m-1555 item 3) so the coordinator's revision
    transaction can compute the per-field old/new pairs for
    ``revisionAmended`` audit entries. Written with the SAME lifecycle as the
    fingerprint (the plan builder + the amendment expand-and-add path, and
    refreshed by the amend leg — ``item_execution._run_amend``). Never
    read-exposed by any API (threat-model §1)."""
    service = soi.get("service") or {}
    specification = service.get("serviceSpecification") or {}
    return {
        "specificationId": specification.get("id"),
        "siteId": site_of(soi),
        "characteristics": service.get("serviceCharacteristic") or [],
    }


def input_fingerprint(soi: dict[str, Any]) -> str:
    """The stable fingerprint of a service order item's build inputs
    (specification, site, characteristics) the amendment diff compares
    against (design › D8 — the diff engine's ``changed`` detection). The
    hash of :func:`input_values` — the two never drift (one payload)."""
    canonical = json.dumps(
        input_values(soi), sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _product_order_id(order: dict[str, Any], service_order_id: str) -> str:
    """The product order (root order) the plan rolls up to — the
    ``relatedEntity`` product-order link (always present on a delivered
    service order)."""
    for entity in order.get("relatedEntity") or []:
        if isinstance(entity, dict) and entity.get("role") == "productOrder":
            product_order_id = entity.get("id")
            if product_order_id:
                return str(product_order_id)
    raise TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        message=(
            f"service order '{service_order_id}' carries no product order "
            "reference; the plan cannot be built"
        ),
    )


def _as_utc(value: datetime) -> datetime:
    """Normalise a parsed instant to tz-aware UTC (a naive value is UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a date-time from an order read into a tz-aware UTC instant; a
    malformed or absent value is None (order reads are validated upstream; an
    offset timestamp is normalised to UTC, a bare date is not a date-time)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(parsed)


def _product_dependencies(product_order: dict[str, Any]) -> list[dict[str, str]]:
    """The order's product dependency edge snapshot (design › Data model):
    ``{itemId, dependsOnItemId, relationshipType}`` for every
    ``reliesOn``/``dependsOn`` ``productOrderItemRelationship`` between items
    present on the order. An edge referencing an item that is not on the order
    (deleted later) is excluded from the snapshot."""
    items = [
        item
        for item in product_order.get("productOrderItem") or []
        if isinstance(item, dict) and item.get("id")
    ]
    present = {str(item["id"]) for item in items}
    edges: list[dict[str, str]] = []
    for item in items:
        item_id = str(item["id"])
        for relationship in item.get("productOrderItemRelationship") or []:
            if not isinstance(relationship, dict):
                continue
            relationship_type = relationship.get("relationshipType")
            related_id = relationship.get("id")
            if (
                not isinstance(relationship_type, str)
                or relationship_type not in _DEPENDENCY_RELATIONSHIP_TYPES
                or related_id is None
            ):
                continue
            related = str(related_id)
            if not related or related not in present:
                continue
            edges.append(
                {
                    "itemId": item_id,
                    "dependsOnItemId": related,
                    "relationshipType": relationship_type,
                }
            )
    return edges


def _products(dependencies: list[dict[str, str]]) -> dict[str, tuple[str, ...]]:
    """Product-order-item id → its prerequisite item ids (the graph the shared
    forecast rules consume)."""
    products: dict[str, list[str]] = {}
    for edge in dependencies:
        products.setdefault(edge["itemId"], []).append(edge["dependsOnItemId"])
    return {item_id: tuple(prereqs) for item_id, prereqs in products.items()}


def _product_order_item_id(soi: dict[str, Any]) -> str | None:
    """The service order item's ``productOrderItemId`` — the join key to the
    product order item the plan item belongs to (design › D1)."""
    raw = soi.get("productOrderItemId")
    if raw is None:
        return None
    text = str(raw)
    return text or None


def _plan_item_key(soi_key: str, item_id: str) -> str:
    """A plan-wide unique key for one expanded item: the expander's item ids
    repeat across service order items, so they are qualified by the service
    order item id."""
    return f"{soi_key}:{item_id}"


def _product_key(soi_key: str, product_order_item_id: str | None) -> str:
    """The product key the forecast graph groups an item's work under: the
    product order item id when known, else a per-service-order-item key."""
    return product_order_item_id or f"service-order-item:{soi_key}"


@dataclass(frozen=True)
class _Expansion:
    """One service order item's expanded pattern (all I/O already done)."""

    soi: dict[str, Any]
    soi_key: str
    preview_items: list[PlanItem]
    step_names: dict[str, str | None]
    resolved: Any
    product_order_item_id: str | None


@dataclass(frozen=True)
class _PreparedItem:
    """One plan item ready to be persisted: identity, edges and the computed
    four dates / SLA basis / initial derived status."""

    soi_key: str
    item: PlanItem
    step_name: str | None
    pattern_id: str
    pattern_version: int
    product_order_item_id: str | None
    input_fingerprint: str
    input_values: dict[str, Any]
    requested_date: datetime | None
    committed_date: datetime | None
    forecast_date: datetime | None
    sla_basis_date: datetime | None
    sla_basis_source: str | None
    at_risk: bool
    overdue: bool
    derived_status: str | None


def _initial_at_risk_raise_reason(
    item: dict[str, Any], *, at_risk_window_days: int
) -> str:
    """The reason an item enters At-Risk at plan build: the forecast strictly
    past the SLA basis (``forecast-past-basis``), else — reachable only when
    the at-risk window is positive — within the window before it
    (``forecast-within-window``, asyncapi › PlanItemAtRiskEventBody)."""
    forecast = _parse_datetime(item.get("forecast_date"))
    basis = _parse_datetime(item.get("sla_basis_date"))
    if forecast is not None and basis is not None and forecast > basis:
        return "forecast-past-basis"
    if at_risk_window_days > 0:
        return "forecast-within-window"
    return "forecast-past-basis"


def _expand_item(
    soi: dict[str, Any], resolved: Any
) -> tuple[list[PlanItem], dict[str, str | None]]:
    """Expand one service order item's published pattern against the item's
    sites; returns the preview items (topological order) and the step-id →
    step-name map (the milestone declaration — D13/m-1104)."""
    sites = sites_of(soi)
    try:
        preview = expand(resolved.document, Sample.of(sites))
    except InvalidSampleError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidSample", message=str(exc)
        ) from exc
    step_names: dict[str, str | None] = {}
    for step in resolved.document.get("steps") or []:
        if isinstance(step, dict) and step.get("id"):
            name = step.get("name")
            step_names[str(step["id"])] = str(name) if name else None
    return list(preview.items), step_names


def _rfc3339_utc(instant: datetime) -> str:
    """RFC 3339 UTC with the ``Z`` suffix (the resolution query ``instant``)."""
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _context_cache_key(capability: str, context: dict[str, str]) -> tuple[str, str]:
    """The dedupe key: ``(capability, canonical context JSON)`` (design §5.2)."""
    return capability, json.dumps(context, sort_keys=True, separators=(",", ":"))


def resolve_capability_outcome(
    hub: Any,
    *,
    capability: str,
    context: dict[str, str],
    instant: str,
    cache: dict[tuple[str, str], ResolutionOutcome],
) -> ResolutionOutcome:
    """Resolve one ``(capability, context)`` pair at ``instant`` through the
    hub seam, deduping identical pairs within one build/amendment batch
    (design §5.2). An automated outcome without ``completion_mode`` is a
    permanent 400 ``UnknownReference`` (the adapter's bound operation is gone
    — design §5.3)."""
    key = _context_cache_key(capability, context)
    cached = cache.get(key)
    if cached is not None:
        return cached
    outcome: ResolutionOutcome = hub.resolve_capability(
        capability=capability, context=context, instant=instant
    )
    if outcome.adapter_kind == "automated" and outcome.completion_mode is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownReference",
            message=(
                f"automated adapter '{outcome.adapter_id}' on system "
                f"'{outcome.system_id}' no longer declares operation "
                f"'{outcome.operation}' (completionMode missing)"
            ),
        )
    cache[key] = outcome
    return outcome


def pinned_routing(
    outcome: ResolutionOutcome,
    capability: str,
    *,
    resolved_at: datetime,
) -> dict[str, Any]:
    """The pinned routing columns for one capability plan item (design §5.2):
    ``capability_name`` + ``adapter_kind`` (automated with adapter/rule/
    system/operation/completion mode; manual with the ids null) and
    ``resolved_at``. Fixed-system items carry no pinned columns (the insert
    omits them, so the nullable columns read NULL)."""
    if outcome.adapter_kind == "automated":
        return {
            "capability_name": capability,
            "adapter_kind": "automated",
            "adapter_id": outcome.adapter_id,
            "routing_rule_id": outcome.routing_rule_id,
            "resolved_system_id": outcome.system_id,
            "resolved_operation": outcome.operation,
            "resolved_completion_mode": outcome.completion_mode,
            "resolved_at": resolved_at,
        }
    return {
        "capability_name": capability,
        "adapter_kind": "manual",
        "adapter_id": None,
        "routing_rule_id": None,
        "resolved_system_id": None,
        "resolved_operation": None,
        "resolved_completion_mode": None,
        "resolved_at": resolved_at,
    }


def build_plan_for_service_order(
    service_order_id: str, *, correlation_id: str, now: datetime | None = None
) -> PlanBuildResult:
    """Build (or return the original of) the orchestration plan for a
    service order — the one idempotent result (D1).

    The plan builder is the only caller of capability resolution (design
    §5.2): a capability-target call step's target is resolved and pinned on
    the plan item at creation, with one resolution instant per build and one
    hub call per distinct ``(capability, context)``. An existing plan is
    returned immediately before any read or resolution (pre-check).

    ``now`` is the evaluation instant of the initial derived status; it
    defaults to the current UTC time and exists as a clock seam so tests run
    on a fixed clock (design › Test design hooks)."""

    # Pre-check (design §5.2 / D4): an existing plan is returned immediately —
    # no service-order read, no pattern read, no product-order read, no
    # resolution, no publish. The UNIQUE (service_order_id) backstop below
    # still covers a concurrent race.
    def load_existing(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        plan = repository.load_plan_by_service_order(conn, service_order_id)
        if plan is None:
            return None
        return plan, repository.load_items_for_plan(conn, plan["id"])

    existing = db.transaction(load_existing, provider=deps.get_provider())
    if existing is not None:
        plan, items = existing
        return PlanBuildResult(plan=plan, items=items, created=False)

    order = deps.get_upstream_client().get_service_order(service_order_id)
    product_order_id = _product_order_id(order, service_order_id)
    # Read the product order once (the order is the source of truth for the
    # FOC, requested date, acceptance anchor and dependency edges — ADR-0015).
    product_order: dict[str, Any] = (
        deps.get_product_ordering_client().get_product_order(product_order_id)
    )
    acceptance_date = _parse_datetime(product_order.get("creationDate"))
    requested_date = _parse_datetime(product_order.get("requestedCompletionDate"))
    committed_date = _parse_datetime(product_order.get("expectedCompletionDate"))
    product_dependencies = _product_dependencies(product_order)
    products = _products(product_dependencies)
    # The lead time is snapshotted here — the only place it is captured
    # (design › D3 / ADR-0039); the same read supplies the live window for
    # the initial derived status.
    defaults = get_scheduling_defaults()
    lead_time_days = defaults.default_lead_time_days
    at_risk_window_days = defaults.at_risk_window_days
    build_time = _as_utc(now) if now is not None else datetime.now(UTC)

    # Resolve + expand BEFORE the transaction (network I/O never runs inside
    # a DSQL transaction).
    expansions: list[_Expansion] = []
    item_facts: list[ItemFacts] = []
    dependencies: dict[str, list[str]] = {}
    for soi in order.get("serviceOrderItem") or []:
        if not isinstance(soi, dict):
            continue
        service = soi.get("service") or {}
        specification = service.get("serviceSpecification") or {}
        spec_id = specification.get("id")
        if not spec_id:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"service order item '{soi.get('id')}' carries no service "
                    "specification reference"
                ),
            )
        resolved = deps.get_catalog_client().resolve_published_pattern(str(spec_id))
        preview_items, step_names = _expand_item(soi, resolved)
        preview_items = [bind_item_site(item, soi) for item in preview_items]
        soi_key = str(soi["id"])
        product_order_item_id = _product_order_item_id(soi)
        product_key = _product_key(soi_key, product_order_item_id)
        expansions.append(
            _Expansion(
                soi=soi,
                soi_key=soi_key,
                preview_items=preview_items,
                step_names=step_names,
                resolved=resolved,
                product_order_item_id=product_order_item_id,
            )
        )
        item_keys = {
            plan_item.item_id: _plan_item_key(soi_key, plan_item.item_id)
            for plan_item in preview_items
        }
        for plan_item in preview_items:
            item_facts.append(
                ItemFacts(
                    key=item_keys[plan_item.item_id],
                    product_key=product_key,
                    state="pending",
                )
            )
        for plan_item in preview_items:
            dependencies[item_keys[plan_item.item_id]] = [
                item_keys[dep] for dep in plan_item.depends_on
            ]

    has_capability_step = any(
        "capability" in plan_item.attributes
        for expansion in expansions
        for plan_item in expansion.preview_items
    )

    # Resolution and pinning (design §5.2): the product order read above is
    # reused; one resolution instant, one hub call per distinct (capability,
    # canonical context). All network I/O happens before
    # the transaction, so an unregistered capability (400 UnknownCapability) or
    # a hub outage (503 DependencyUnavailable) leaves no plan, no outbox row
    # and no event.
    pinned_by_item: dict[str, dict[str, Any]] = {}
    if has_capability_step:
        resolution_instant = build_time
        instant_text = _rfc3339_utc(resolution_instant)
        hub = deps.get_hub_client()
        cache: dict[tuple[str, str], ResolutionOutcome] = {}
        for expansion in expansions:
            context = order_context(order, product_order, expansion.soi)
            for plan_item in expansion.preview_items:
                if "capability" not in plan_item.attributes:
                    continue
                capability = str(plan_item.attributes["capability"])
                outcome = resolve_capability_outcome(
                    hub,
                    capability=capability,
                    context=context,
                    instant=instant_text,
                    cache=cache,
                )
                key = _plan_item_key(expansion.soi_key, plan_item.item_id)
                pinned_by_item[key] = pinned_routing(
                    outcome, capability, resolved_at=resolution_instant
                )

    # The forecast graph is pure: product prerequisites (the order's
    # reliesOn/dependsOn edges) plus the plan-item dependency edges.
    forecasts = plan_item_forecasts(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        dependencies=dependencies,
        products=products,
        items=item_facts,
    )

    prepared: list[_PreparedItem] = []
    for expansion in expansions:
        fingerprint = input_fingerprint(expansion.soi)
        values = input_values(expansion.soi)
        for plan_item in expansion.preview_items:
            key = _plan_item_key(expansion.soi_key, plan_item.item_id)
            derived = derive_plan_item(
                facts=PlanItemFacts(
                    state="pending",
                    acceptance_date=acceptance_date,
                    lead_time_days=lead_time_days,
                    committed_date=committed_date,
                    forecast_date=forecasts.get(key),
                    actual_date=None,
                ),
                now=build_time,
                at_risk_window_days=at_risk_window_days,
            )
            prepared.append(
                _PreparedItem(
                    soi_key=expansion.soi_key,
                    item=plan_item,
                    step_name=expansion.step_names.get(plan_item.step_id),
                    pattern_id=expansion.resolved.pattern_id,
                    pattern_version=expansion.resolved.version,
                    product_order_item_id=expansion.product_order_item_id,
                    input_fingerprint=fingerprint,
                    input_values=values,
                    requested_date=requested_date,
                    committed_date=committed_date,
                    forecast_date=derived.effective_forecast_date,
                    sla_basis_date=derived.sla_basis_date,
                    sla_basis_source=(
                        derived.sla_basis_source.value
                        if derived.sla_basis_source is not None
                        else None
                    ),
                    at_risk=derived.at_risk,
                    overdue=derived.overdue,
                    derived_status=(
                        derived.derived_status.value
                        if derived.derived_status is not None
                        else None
                    ),
                )
            )

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[OutboxRow]]:
        # The one-plan-per-service-order backstop (m-1119): a duplicate
        # INSERT raises UniqueViolation, which propagates — the transaction
        # rolls back (its outbox row with it: **no second event**) and the
        # caller below loads the original plan.
        plan_id = repository.insert_plan(
            conn,
            service_order_id=service_order_id,
            product_order_id=product_order_id,
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            product_dependencies=product_dependencies,
        )
        # add-entity-audit-trail (design › Workflows 1 / hook table): the plan
        # build is the plan's first state transition — one ``stateChange``
        # entry with ``oldValues {}`` (no prior state), in this same
        # transaction. Actor: the verified caller on the sync trigger path, the
        # component/``system`` on the coordinator's async branch (no JWT).
        audit.write(
            conn,
            entity_type="plan",
            entity_id=plan_id,
            action="stateChange",
            actor=audit.actor_for(current_caller()),
            correlation_id=correlation_id,
            order_id=product_order_id,
            old_values={},
            new_values={"state": "active"},
        )
        # The expander returns items in topological order — every dependency
        # names an earlier item of the same service order item, so the row
        # ids resolve as we go (edges are never resolved in SQL).
        id_maps: dict[str, dict[str, str]] = {}
        for prepared_item in prepared:
            id_map = id_maps.setdefault(prepared_item.soi_key, {})
            # Fixed-system items pass no pinned columns (they read NULL);
            # capability items pass the routing resolved above.
            pinned = pinned_by_item.get(
                _plan_item_key(prepared_item.soi_key, prepared_item.item.item_id), {}
            )
            row_id = repository.insert_item(
                conn,
                plan_id=plan_id,
                service_order_id=service_order_id,
                product_order_id=product_order_id,
                service_order_item_id=prepared_item.soi_key,
                pattern_id=prepared_item.pattern_id,
                pattern_version=prepared_item.pattern_version,
                step_id=prepared_item.item.step_id,
                step_name=prepared_item.step_name,
                site_id=prepared_item.item.site_id,
                depends_on=[id_map[dep] for dep in prepared_item.item.depends_on],
                ponr=prepared_item.item.ponr,
                # due_date is retained as the requested-date alias, written in
                # lockstep with requested_date (design › D1).
                due_date=prepared_item.requested_date,
                requested_date=prepared_item.requested_date,
                committed_date=prepared_item.committed_date,
                forecast_date=prepared_item.forecast_date,
                actual_date=None,
                sla_basis_date=prepared_item.sla_basis_date,
                sla_basis_source=prepared_item.sla_basis_source,
                at_risk=prepared_item.at_risk,
                overdue=prepared_item.overdue,
                derived_status=prepared_item.derived_status,
                input_fingerprint=prepared_item.input_fingerprint,
                input_values=prepared_item.input_values,
                product_order_item_id=prepared_item.product_order_item_id,
                **pinned,
            )
            id_map[prepared_item.item.item_id] = row_id
        plan = repository.load_plan(conn, plan_id)
        assert plan is not None  # just inserted in this transaction
        items = repository.load_items_for_plan(conn, plan_id)
        outbox_rows: list[OutboxRow] = [
            events.write_outbox(
                conn, events.plan_create_spec(plan), correlation_id=correlation_id
            )
        ]
        # add-four-date-model (CR-3): an item that is already At-Risk when the
        # plan is built enters At-Risk at build. Publish its one
        # ``PlanItemAtRiskRaisedEvent`` in this same transaction — later
        # evaluations compare against the stored ``at_risk=True`` and see no
        # transition, so without this raise the at-risk rule never fires and a
        # later clear has no matching raise.
        for item in items:
            if not item["at_risk"]:
                continue
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.item_at_risk_raised_spec(
                        item,
                        reason=_initial_at_risk_raise_reason(
                            item, at_risk_window_days=at_risk_window_days
                        ),
                    ),
                    correlation_id=correlation_id,
                )
            )
        return plan, items, outbox_rows

    try:
        result = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The duplicate path: the transaction rolled back (no second plan,
        # no second event); load the original below.
        result = None

    if result is None:
        # Duplicate creation event / re-submitted sync trigger: return the
        # original plan and publish nothing further.
        def load_original(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            plan = repository.load_plan_by_service_order(conn, service_order_id)
            if plan is None:  # pragma: no cover — the constraint just fired
                raise TmfApiError(
                    TmfErrorKind.NOT_FOUND,
                    message=f"No plan exists for service order '{service_order_id}'.",
                )
            return plan, repository.load_items_for_plan(conn, plan["id"])

        plan, items = db.transaction(load_original, provider=deps.get_provider())
        return PlanBuildResult(plan=plan, items=items, created=False)

    plan, items, outbox_rows = result
    # Post-commit publication with absorbed failure (the sweeper republishes
    # anything unpublished — D12); each row is marked published on success.
    events.publish_rows(outbox_rows, provider=deps.get_provider())
    return PlanBuildResult(plan=plan, items=items, created=True)
