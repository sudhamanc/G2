"""The shared idempotent plan-building module (D1) — one module, one result.

Keyed on the service order id: reads the current service order (event is a
trigger, not a data source — ADR-0015), resolves each item's published
pattern version (immutable; stamped on every item at build time), runs
``galaxy_fulfillment_dsl.expand()`` — the same pure expander the dry run
uses, so preview and real plan cannot drift — resolves and pins each
capability-target call step's routing at plan-item creation (design §5), and
persists plan + items + outbox ``OrchestrationPlanCreateEvent`` in one
transaction. A duplicate trigger finds the plan, returns the original and
publishes nothing further. Called by both the sync REST trigger and the
coordinator's async branch.

**The build sequence (design › Plan coordinator › Transaction boundaries + §5):**

1. pre-check: ``load_plan_by_service_order`` — an existing plan is returned
   immediately (``created=False``) with no read, no resolution and no publish;
2. read the service order from service-ordering (404 when unknown);
3. per service order item: resolve the spec's **published** pattern version
   through service-catalog and expand it against the item's sites (the
   per-site fan-out sample);
4. capability-target call steps: read the product order once, capture one
   resolution instant, resolve each distinct ``(capability, context)`` pair
   through the hub and pin the routing columns — all network I/O happens
   **before** the transaction; an unregistered capability (400
   ``UnknownCapability``) or hub outage (503 ``DependencyUnavailable``) stops
   here, leaving no plan, no outbox row and no event;
5. Tx1: ``INSERT orchestration_plan`` (``UNIQUE (service_order_id)`` —
   m-1119) + the items (service order item ref, pattern id/version, step id,
   step name, site, dependencies — resolved in build order, PONR position,
   due date, the build-time input fingerprint, and the pinned routing
   columns for capability items) + the outbox
   ``OrchestrationPlanCreateEvent`` row;
6. a duplicate creation event or re-submitted sync trigger hits the unique
   constraint: the transaction rolls back (its outbox row with it — **no
   second event**), the original plan is loaded and returned;
7. post-commit: ``HubPublisher.publish`` with absorbed failure (the sweeper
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
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg.errors

from galaxy_common import TmfApiError, TmfErrorKind, db
from galaxy_common.auth import current_caller
from galaxy_fulfillment_dsl.expand import InvalidSampleError, PlanItem, Sample, expand
from orchestration import audit, config, deps, events, repository
from orchestration.hub_client import ResolutionOutcome

__all__ = [
    "PlanBuildResult",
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


def _due_date(order: dict[str, Any]) -> datetime | None:
    """The item due date: the service order's requested completion date when
    present (the design's "due dates come from requested dates and pattern
    SLAs" — the requested date is the committed one; the pattern SLA refines
    it at jeopardy-evaluation time)."""
    raw = order.get("requestedCompletionDate")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed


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
    service_order_id: str, *, correlation_id: str
) -> PlanBuildResult:
    """Build (or return the original of) the orchestration plan for a
    service order — the one idempotent result (D1).

    The plan builder is the only caller of capability resolution (design
    §5.2): a capability-target call step's target is resolved and pinned on
    the plan item at creation, with one resolution instant per build and one
    hub call per distinct ``(capability, context)``. An existing plan is
    returned immediately before any read or resolution (pre-check)."""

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
    due_date = _due_date(order)

    # Resolve + expand BEFORE the transaction (network I/O never runs inside
    # a DSQL transaction).
    expansions: list[
        tuple[dict[str, Any], list[PlanItem], dict[str, str | None], Any]
    ] = []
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
        expansions.append((soi, preview_items, step_names, resolved))

    has_capability_step = any(
        "capability" in plan_item.attributes
        for _soi, preview_items, _step_names, _resolved in expansions
        for plan_item in preview_items
    )

    # Resolution and pinning (design §5.2): one product-order read (only when
    # a capability step exists), one resolution instant, one hub call per
    # distinct (capability, canonical context). All network I/O happens before
    # the transaction, so an unregistered capability (400 UnknownCapability) or
    # a hub outage (503 DependencyUnavailable) leaves no plan, no outbox row
    # and no event.
    pinned_by_item: dict[tuple[int, str], dict[str, Any]] = {}
    if has_capability_step:
        product_order = deps.get_product_ordering_client().get_product_order(
            product_order_id
        )
        resolution_instant = datetime.now(UTC)
        instant_text = _rfc3339_utc(resolution_instant)
        hub = deps.get_hub_client()
        cache: dict[tuple[str, str], ResolutionOutcome] = {}
        for soi_index, (soi, preview_items, _step_names, _resolved) in enumerate(
            expansions
        ):
            context = order_context(order, product_order, soi)
            for plan_item in preview_items:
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
                pinned_by_item[(soi_index, plan_item.item_id)] = pinned_routing(
                    outcome, capability, resolved_at=resolution_instant
                )

    def work(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]], Any]:
        # The one-plan-per-service-order backstop (m-1119): a duplicate
        # INSERT raises UniqueViolation, which propagates — the transaction
        # rolls back (its outbox row with it: **no second event**) and the
        # caller below loads the original plan.
        plan_id = repository.insert_plan(
            conn,
            service_order_id=service_order_id,
            product_order_id=product_order_id,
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
        for soi_index, (soi, preview_items, step_names, resolved) in enumerate(
            expansions
        ):
            fingerprint = input_fingerprint(soi)
            values = input_values(soi)
            id_map: dict[str, str] = {}
            # The expander returns items in topological order — every
            # dependency names an earlier item, so the row ids resolve as we
            # go (edges are never resolved in SQL).
            for plan_item in preview_items:
                # Fixed-system / non-capability steps pass no pinned columns
                # (the nullable columns read NULL — the delivered behavior is
                # unchanged); capability items pass the pinned routing kwargs
                # to insert_item (design §5.2).
                pinned = pinned_by_item.get((soi_index, plan_item.item_id)) or {}
                row_id = repository.insert_item(
                    conn,
                    plan_id=plan_id,
                    service_order_id=service_order_id,
                    product_order_id=product_order_id,
                    service_order_item_id=str(soi["id"]),
                    pattern_id=resolved.pattern_id,
                    pattern_version=resolved.version,
                    step_id=plan_item.step_id,
                    step_name=step_names.get(plan_item.step_id),
                    site_id=plan_item.site_id,
                    depends_on=[id_map[dep] for dep in plan_item.depends_on],
                    ponr=plan_item.ponr,
                    due_date=due_date,
                    input_fingerprint=fingerprint,
                    input_values=values,
                    **pinned,
                )
                id_map[plan_item.item_id] = row_id
        plan = repository.load_plan(conn, plan_id)
        assert plan is not None  # just inserted in this transaction
        items = repository.load_items_for_plan(conn, plan_id)
        outbox_row = events.write_outbox(
            conn, events.plan_create_spec(plan), correlation_id=correlation_id
        )
        return plan, items, outbox_row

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

    plan, items, outbox_row = result
    # Post-commit publication with absorbed failure (the sweeper republishes
    # anything unpublished — D12); the row is marked published on success.
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return PlanBuildResult(plan=plan, items=items, created=True)
