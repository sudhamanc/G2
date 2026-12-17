"""The shared idempotent plan-building module (D1) — one module, one result.

Keyed on the service order id: reads the current service order (event is a
trigger, not a data source — ADR-0015), resolves each item's published
pattern version (immutable; stamped on every item at build time), runs
``galaxy_fulfillment_dsl.expand()`` — the same pure expander the dry run
uses, so preview and real plan cannot drift — and persists plan + items +
outbox ``OrchestrationPlanCreateEvent`` in one transaction. A duplicate
trigger finds the plan, returns the original and publishes nothing further.
Called by both the sync REST trigger and the coordinator's async branch.

**The build sequence (design › Plan coordinator › Transaction boundaries):**

1. read the service order from service-ordering (404 when unknown);
2. per service order item: resolve the spec's **published** pattern version
   through service-catalog and expand it against the item's sites (the
   per-site fan-out sample) — all network I/O happens **before** the
   transaction;
3. Tx1: ``INSERT orchestration_plan`` (``UNIQUE (service_order_id)`` —
   m-1119) + the items (service order item ref, pattern id/version, step id,
   step name, site, dependencies — resolved in build order, PONR position,
   due date, the build-time input fingerprint) + the outbox
   ``OrchestrationPlanCreateEvent`` row;
4. a duplicate creation event or re-submitted sync trigger hits the unique
   constraint: the transaction rolls back (its outbox row with it — **no
   second event**), the original plan is loaded and returned;
5. post-commit: ``HubPublisher.publish`` with absorbed failure (the sweeper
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
from datetime import datetime
from typing import Any

import psycopg.errors

from galaxy_common import TmfApiError, TmfErrorKind, db
from galaxy_common.auth import current_caller
from galaxy_fulfillment_dsl.expand import InvalidSampleError, PlanItem, Sample, expand
from orchestration import audit, deps, events, repository

__all__ = [
    "PlanBuildResult",
    "build_plan_for_service_order",
    "input_fingerprint",
    "input_values",
    "site_of",
    "sites_of",
]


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


def build_plan_for_service_order(
    service_order_id: str, *, correlation_id: str
) -> PlanBuildResult:
    """Build (or return the original of) the orchestration plan for a
    service order — the one idempotent result (D1)."""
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
        for soi, preview_items, step_names, resolved in expansions:
            fingerprint = input_fingerprint(soi)
            values = input_values(soi)
            id_map: dict[str, str] = {}
            # The expander returns items in topological order — every
            # dependency names an earlier item, so the row ids resolve as we
            # go (edges are never resolved in SQL).
            for plan_item in preview_items:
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
