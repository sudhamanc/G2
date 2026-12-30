"""The shared idempotent decomposition handler (design §3.4, D1/D3/D5/D6 —
task 4.3).

**One** decomposition path feeds both entries:

- the **sync** entry (``decompose_handler`` below) wraps the core in the
  delivered :class:`~galaxy_common.idempotency.IdempotencyGateway`
  (principal-scoped key; hit → replay the original result; a failed command
  does not consume the key);
- the **async** entry (:func:`decompose_async`, run by
  :mod:`service_ordering.consumer`) skips the gateway — the
  ``decomposition_run UNIQUE(product_order_id)`` guard is the cross-entry,
  cross-principal redelivery guard.

The algorithm (design §3.4, as modified by add-project-hierarchy-model):
boundary validation (TM-SO-02) → read the current order (D3) → **umbrella
exclusion** (``orderClassification`` ``umbrella`` / ``umbrellaRevision`` →
permanent no-op on the async entry, TMF 409 ``DecompositionExcluded`` on the
sync entry; a missing classification decomposes) → **state gate** (TM-SO-01 —
a cancellation/final-state order is a permanent no-op) → branch (supplements →
revision) → evaluate every item via
the catalog's ``decompositionEvaluation`` seam + the fulfillability check
(**all before any write** — all-or-nothing, D6) → one ``db.transaction``
(success: service order + items + run ``succeeded`` + create-event outbox;
failure: run ``failed`` + failure report + ``DecompositionFailedEvent``
outbox) → post-commit hub publish (failure absorbed) → 201 + ``Location``
(create) / 200 (revision). A ``UniqueViolation`` on the run's product order id
rolls back, loads the original run and returns the original result — no second
set, no second event.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

import psycopg
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.order_scope import order_read_item_authorize
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from service_ordering import deps, domain, events, orders, repository
from service_ordering.config import API_BASE_PATH, auth_config

#: The order-read authorization action and resource types (design › Handlers
#: row 8, D2): the collection gate before any load and the record decision on
#: ``ServiceOrderDecomposition`` with the path product order id.
_READ_ACTION = "readServiceOrderData"
_COLLECTION_RESOURCE = "ServiceOrderCollection"
_DECOMPOSITION_RESOURCE = "ServiceOrderDecomposition"

__all__ = [
    "DECOMPOSITION_EXCLUDED_CLASSIFICATIONS",
    "DecomposeResult",
    "decompose_async",
    "decompose_handler",
    "decompose_sync",
    "decomposition_excluded_message",
    "decomposition_run_handler",
    "get_decomposition_run",
    "is_decomposition_excluded",
]

_logger = logging.getLogger(__name__)

#: The order classifications excluded from decomposition (spec › Umbrella
#: orders and their revisions are excluded from decomposition; design ›
#: Handlers and modules › service-ordering): an umbrella order and a revision
#: of an umbrella order are never decomposed. A missing classification is a
#: delivered (pre-hierarchy) order and decomposes normally.
DECOMPOSITION_EXCLUDED_CLASSIFICATIONS: frozenset[str] = frozenset(
    {"umbrella", "umbrellaRevision"}
)

#: The evaluation request bounds (the catalog's own contract limits — design ›
#: Security; service-ordering enforces the same bounds before calling).
_MAX_CHARACTERISTICS = 100
_MAX_SITES = 100
_MAX_STRING_VALUE = 256


# --------------------------------------------------------------------------
# Closed Pydantic trigger model (contract › DecompositionCommand; T-6)
# --------------------------------------------------------------------------


class DecompositionCommand(BaseModel):
    """The closed decomposition command payload.

    ``extra="forbid"`` mirrors the contract's ``additionalProperties:
    false``: any key outside ``{productOrderId}`` is rejected with a TMF 400
    naming the key. ``productOrderId`` is UUID-validated at this boundary
    (TM-SO-02).
    """

    model_config = ConfigDict(extra="forbid")

    productOrderId: str = Field(min_length=1)


# --------------------------------------------------------------------------
# The decomposition result
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DecomposeResult:
    """What one decomposition run produced.

    ``response`` is the 201/200-shaped sync response (None for the async
    no-op/exclusion); ``outcome`` is what the consumer logs (``created`` |
    ``revised`` | ``duplicate`` | ``no-op`` | ``excluded``).
    """

    response: TmfResponse | None
    outcome: str
    service_order_id: str | None
    product_order_id: str


def is_decomposition_excluded(order_classification: Any) -> bool:
    """True when the product order's ``orderClassification`` excludes it from
    decomposition (spec › Umbrella orders and their revisions are excluded
    from decomposition): ``umbrella`` and ``umbrellaRevision``.

    A missing classification (the delivered ``ProductOrderCreateEvent``) is a
    delivered order and decomposes — backward compatible.
    """
    return (
        isinstance(order_classification, str)
        and order_classification in DECOMPOSITION_EXCLUDED_CLASSIFICATIONS
    )


def decomposition_excluded_message(
    product_order_id: str, order_classification: str
) -> str:
    """The sync entry's 409 message: names the order, its classification and
    the reason (umbrella orders and their revisions are excluded)."""
    return (
        f"Product order '{product_order_id}' has classification "
        f"'{order_classification}'; umbrella orders and their revisions are "
        "excluded from decomposition"
    )


# --------------------------------------------------------------------------
# Phase 1 — read + evaluate (no writes)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _EvaluatedItem:
    """One evaluation result mapped to a service-order item row."""

    product_order_item_id: str
    service_specification_id: str
    service_role: str | None
    site_id: str | None
    rule_version_id: str
    rule_version_number: int
    characteristics: dict[str, Any]


@dataclass(frozen=True)
class _Evaluation:
    """Phase 1's outcome: either the evaluated items + the rule versions used,
    or a whole-order business failure (the offending item + reason)."""

    items: list[_EvaluatedItem]
    rule_versions_used: list[dict[str, Any]]
    failure_report: dict[str, Any] | None


def _bounded_sites(place: Any, *, product_order_id: str) -> list[dict[str, Any]]:
    """The order's ordered sites for the evaluation request (the contract's
    ``Site`` shape ``{id, name?}``; extra keys stripped — the catalog's
    ``parse_sites`` rejects them).

    The site id is the place entry's **``code``** — the canonical field per
    the product-ordering contract (``Place`` is a TMF622 v5 ``GeographicSite``
    carrying ``code``, e.g. ``site-a``; every CPQ-simulator order uses it and
    carries no ``id`` — board m-0437 / arbitration m-0440). A non-empty
    string ``id`` is an acceptable fallback for robustness; ``code`` wins
    when both are present.

    Malformed entries (not an object, or without a non-empty string ``code``
    or ``id``) are dropped — but **never silently** (CR-SO-03): every drop is
    logged as a warning naming the product order, so an upstream order
    carrying a malformed site is diagnosable instead of quietly
    under-decomposing.
    """
    if not isinstance(place, list):
        if place is not None:
            _logger.warning(
                "Product order %s carries a malformed 'place' (%s, not a "
                "list); no sites will be sent to the catalog evaluation",
                product_order_id,
                type(place).__name__,
            )
        return []
    sites: list[dict[str, Any]] = []
    for index, entry in enumerate(place):
        if not isinstance(entry, dict):
            _logger.warning(
                "Product order %s carries a malformed place entry at index "
                "%d (%s, not an object); the entry is dropped",
                product_order_id,
                index,
                type(entry).__name__,
            )
            continue
        # m-0437 / arbitration m-0440: the product-ordering contract's
        # ``Place`` (TMF622 v5 GeographicSite) carries ``code`` — every
        # CPQ-simulator order uses it and has no ``id``. ``code`` is the
        # canonical site id; ``id`` is a robustness fallback.
        site_id = entry.get("code")
        if not isinstance(site_id, str) or not site_id:
            site_id = entry.get("id")
        if not isinstance(site_id, str) or not site_id:
            _logger.warning(
                "Product order %s carries a place entry at index %d without "
                "a non-empty string 'code' (or 'id'); the entry is dropped",
                product_order_id,
                index,
            )
            continue
        site: dict[str, Any] = {"id": site_id}
        name = entry.get("name")
        if isinstance(name, str):
            site["name"] = name
        sites.append(site)
    return sites


def _item_characteristics(product: Any) -> dict[str, Any]:
    """The item's product characteristics as a name → value map (the
    evaluation request's ``characteristics``)."""
    characteristics: dict[str, Any] = {}
    if not isinstance(product, dict):
        return characteristics
    for entry in product.get("productCharacteristic") or []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            characteristics[entry["name"]] = entry.get("value")
    return characteristics


def _evaluate_order(order: dict[str, Any]) -> _Evaluation:
    """Evaluate every product order item (D4 — no writes).

    Returns the evaluated items + the rule versions used, or a whole-order
    business failure (``failure_report`` set). Any dependency 5xx/timeout
    raises 503 from the clients (nothing is stored — D6).
    """
    catalog = deps.get_service_catalog_client()
    sites = _bounded_sites(
        order.get("place"), product_order_id=str(order.get("id", ""))
    )
    if len(sites) > _MAX_SITES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"product order carries {len(sites)} sites; at most {_MAX_SITES} allowed",
        )

    items: list[_EvaluatedItem] = []
    rule_versions_used: list[dict[str, Any]] = []
    seen_rule_versions: set[str] = set()
    seen_specs: set[str] = set()

    for index, item in enumerate(order.get("productOrderItem") or []):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id", f"productOrderItem[{index}]"))
        product = item.get("product")
        spec_ref = (
            product.get("productSpecification") if isinstance(product, dict) else None
        )
        psv_id = str(spec_ref.get("id", "")) if isinstance(spec_ref, dict) else ""
        characteristics = _item_characteristics(product)
        if len(characteristics) > _MAX_CHARACTERISTICS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"product order item '{item_id}' carries "
                    f"{len(characteristics)} characteristics; at most "
                    f"{_MAX_CHARACTERISTICS} allowed"
                ),
            )

        evaluation = catalog.evaluate(
            product_specification_version_id=psv_id,
            characteristics=characteristics,
            sites=sites,
        )
        outcome = str(evaluation.get("outcome", ""))
        if outcome == "NO_ACTIVE_RULE":
            return _Evaluation(
                items=[],
                rule_versions_used=[],
                failure_report=_failure_report(
                    item_id=item_id,
                    reason_code="NO_ACTIVE_RULE",
                    psv_id=psv_id,
                ),
            )
        if outcome == "NO_APPLICABLE_RULE":
            return _Evaluation(
                items=[],
                rule_versions_used=[],
                failure_report=_failure_report(
                    item_id=item_id,
                    reason_code="NO_APPLICABLE_RULE",
                    psv_id=psv_id,
                ),
            )
        if outcome != "MATCHED":
            # An unknown outcome is a catalog contract violation — treat as
            # unavailable (the response carries no upstream detail).
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="DependencyUnavailable",
                message=(
                    "Service catalog returned an unknown evaluation outcome; "
                    "decomposition not run, retry the trigger"
                ),
            )

        rule_version_id = str(evaluation.get("ruleVersionId", ""))
        rule_version_number = int(evaluation.get("ruleVersionNumber", 0))
        if rule_version_id and rule_version_id not in seen_rule_versions:
            seen_rule_versions.add(rule_version_id)
            rule_versions_used.append(
                {
                    "productSpecificationVersionId": psv_id,
                    "ruleVersionId": rule_version_id,
                    "ruleVersionNumber": rule_version_number,
                }
            )

        for result in evaluation.get("results") or []:
            if not isinstance(result, dict):
                continue
            spec_id = str(result.get("serviceSpecificationId", ""))
            if spec_id and spec_id not in seen_specs:
                # Fulfillability check (D4): a non-fulfillable target fails
                # the whole order naming the spec.
                spec = catalog.get_specification(spec_id)
                if not bool(spec.get("fulfillable", False)):
                    return _Evaluation(
                        items=[],
                        rule_versions_used=[],
                        failure_report=_failure_report(
                            item_id=item_id,
                            reason_code="NOT_FULFILLABLE",
                            psv_id=psv_id,
                            spec_id=spec_id,
                        ),
                    )
                seen_specs.add(spec_id)
            items.append(
                _EvaluatedItem(
                    product_order_item_id=item_id,
                    service_specification_id=spec_id,
                    service_role=(
                        str(result["serviceRole"])
                        if result.get("serviceRole") is not None
                        else None
                    ),
                    site_id=(
                        str(result["siteId"])
                        if result.get("siteId") is not None
                        else None
                    ),
                    rule_version_id=rule_version_id,
                    rule_version_number=rule_version_number,
                    characteristics=(
                        dict(result["characteristics"])
                        if isinstance(result.get("characteristics"), dict)
                        else {}
                    ),
                )
            )

    return _Evaluation(
        items=items, rule_versions_used=rule_versions_used, failure_report=None
    )


def _failure_report(
    *,
    item_id: str,
    reason_code: str,
    psv_id: str,
    spec_id: str | None = None,
) -> dict[str, Any]:
    """The durable failure report (contract › DecompositionRun.failureReport)."""
    return {
        "productOrderItemId": item_id,
        "reasonCode": reason_code,
        "reason": domain.failure_reason(
            reason_code,
            product_specification_version_id=psv_id,
            service_specification_id=spec_id,
        ),
        "productSpecificationVersionId": psv_id,
    }


def _supplements_reference(order: dict[str, Any]) -> str | None:
    """The original product order id when the order carries an
    ``orderRelationship`` entry with ``relationshipType: "supplements"`` (the
    revision mechanism — D10), else None."""
    for relationship in order.get("orderRelationship") or []:
        if (
            isinstance(relationship, dict)
            and relationship.get("relationshipType") == "supplements"
        ):
            reference = relationship.get("id")
            if isinstance(reference, str) and reference:
                return domain.validate_product_order_id(
                    reference, field_name="orderRelationship.id"
                )
    return None


# --------------------------------------------------------------------------
# The shared decomposition core (design §3.4)
# --------------------------------------------------------------------------


def _decompose(
    product_order_id: str, *, correlation_id: str, entry: Literal["sync", "async"]
) -> DecomposeResult:
    """Steps 1–10 of the decomposition algorithm (design §3.4)."""
    # 1. Boundary validation (TM-SO-02): the id is a UUID at every boundary.
    canonical = domain.validate_product_order_id(product_order_id)

    # 2. Read the current order (D3/ADR-0015). The client maps unreachable/
    #    5xx/timeout/own-token-error → 503 (nothing stored) and 404 → 404.
    order = deps.get_product_order_client().get_order(canonical)

    # 2b. Umbrella exclusion (spec › Umbrella orders and their revisions are
    #     excluded from decomposition; design › Handlers and modules ›
    #     service-ordering): an umbrella order or a revision of one is never
    #     decomposed — no service order, no run, no failure report, no event
    #     (and therefore no orchestration plan). A missing classification is a
    #     delivered order and decomposes (backward compatible).
    order_classification = order.get("orderClassification")
    if is_decomposition_excluded(order_classification):
        classification_label = str(order_classification)
        if entry == "sync":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="DecompositionExcluded",
                message=decomposition_excluded_message(canonical, classification_label),
            )
        _logger.info(
            "decomposition skipped: umbrella orders and their revisions are "
            "excluded from decomposition",
            extra={
                "outcome": "excluded",
                "product_order_id": canonical,
                "order_classification": classification_label,
            },
        )
        return DecomposeResult(
            response=None,
            outcome="excluded",
            service_order_id=None,
            product_order_id=canonical,
        )

    # 3. State gate (TM-SO-01): a cancellation/final-state order is a
    #    permanent no-op — no run row, no service orders, no events.
    order_state = str(order.get("state", ""))
    if domain.is_decomposition_blocked(order_state):
        if entry == "sync":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=domain.decomposition_blocked_message(canonical, order_state),
            )
        _logger.info(
            "decomposition no-op: product order is in a cancellation/final state",
            extra={
                "outcome": "no-op",
                "product_order_id": canonical,
                "order_state": order_state,
            },
        )
        return DecomposeResult(
            response=None,
            outcome="no-op",
            service_order_id=None,
            product_order_id=canonical,
        )

    # 4. Branch: supplements → revision path; else create path.
    referenced = _supplements_reference(order)
    kind: Literal["create", "revision"] = "revision" if referenced else "create"

    # 5. Evaluate every item (D4/D6 — all before any write).
    evaluation = _evaluate_order(order)

    # 6. Business failure: the failure transaction (run failed + failure
    #    report + DecompositionFailedEvent outbox), then a 400 naming the
    #    item + reason. No service orders. Exactly one event.
    if evaluation.failure_report is not None:
        return _commit_failure(
            product_order_id=canonical,
            kind=kind,
            referenced=referenced,
            failure_report=evaluation.failure_report,
            correlation_id=correlation_id,
        )

    # 7/8. Success: the create or revision transaction.
    if kind == "create":
        return _commit_create(
            product_order_id=canonical,
            order=order,
            evaluation=evaluation,
            correlation_id=correlation_id,
        )
    assert referenced is not None
    return _commit_revision(
        product_order_id=canonical,
        referenced=referenced,
        evaluation=evaluation,
        correlation_id=correlation_id,
    )


def _commit_failure(
    *,
    product_order_id: str,
    kind: str,
    referenced: str | None,
    failure_report: dict[str, Any],
    correlation_id: str,
) -> DecomposeResult:
    """The failure transaction + the 400 (design §3.4 step 6)."""
    event_body = {**failure_report, "failedAt": _now_iso()}

    def work(conn: Any) -> OutboxRow:
        repository.insert_decomposition_run(
            conn,
            product_order_id=product_order_id,
            kind=kind,
            status="failed",
            referenced_product_order_id=referenced,
            service_order_id=None,
            failure_report=failure_report,
            rule_versions_used=[],
            correlation_id=correlation_id,
        )
        return events.write_decomposition_failed_event(
            conn,
            product_order_id=product_order_id,
            failure_report=event_body,
            correlation_id=correlation_id,
        )

    try:
        row = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # A run already exists for this product order — resolve to the
        # original result (no second event).
        return _resolve_duplicate(product_order_id)

    events.publish_rows([row], provider=deps.get_provider())
    # Respond 400 naming the item + reason (the committed failure result —
    # permanent on the async entry, §3.6).
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=(
            f"decomposition failed for product order '{product_order_id}': "
            f"item '{failure_report['productOrderItemId']}' — "
            f"{failure_report['reason']}"
        ),
    )


def _commit_create(
    *,
    product_order_id: str,
    order: dict[str, Any],
    evaluation: _Evaluation,
    correlation_id: str,
) -> DecomposeResult:
    """The success transaction for the create path (design §3.4 step 7)."""

    def work(conn: Any) -> tuple[str, OutboxRow, dict[str, Any]]:
        order_id = repository.insert_service_order(
            conn,
            product_order_id=product_order_id,
            order_payload=_order_payload(order),
            category=_as_optional_str(order.get("category")),
            description=_as_optional_str(order.get("description")),
            priority=_as_optional_str(order.get("priority")),
            requested_start_date=_as_optional_dt(order.get("requestedStartDate")),
            requested_completion_date=_as_optional_dt(
                order.get("requestedCompletionDate")
            ),
        )
        for item in evaluation.items:
            repository.insert_service_order_item(
                conn,
                order_id,
                product_order_item_id=item.product_order_item_id,
                service_specification_id=item.service_specification_id,
                service_role=item.service_role,
                site_id=item.site_id,
                rule_version_id=item.rule_version_id,
                rule_version_number=item.rule_version_number,
                characteristics=item.characteristics,
            )
        repository.insert_decomposition_run(
            conn,
            product_order_id=product_order_id,
            kind="create",
            status="succeeded",
            referenced_product_order_id=None,
            service_order_id=order_id,
            failure_report=None,
            rule_versions_used=evaluation.rule_versions_used,
            correlation_id=correlation_id,
        )
        created = repository.load_service_order(conn, order_id)
        assert created is not None
        resource = orders.service_order_to_resource(created)
        row = events.write_create_event(
            conn,
            service_order_id=order_id,
            product_order_id=product_order_id,
            resource=resource,
            correlation_id=correlation_id,
        )
        return order_id, row, resource

    try:
        order_id, row, resource = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The cross-entry idempotency collision (D5): rollback happened; load
        # the original run and return the original result — no second set, no
        # second event.
        return _resolve_duplicate(product_order_id)

    events.publish_rows([row], provider=deps.get_provider())
    return DecomposeResult(
        response=TmfResponse(201, resource, headers={"Location": resource["href"]}),
        outcome="created",
        service_order_id=order_id,
        product_order_id=product_order_id,
    )


def _commit_revision(
    *,
    product_order_id: str,
    referenced: str,
    evaluation: _Evaluation,
    correlation_id: str,
) -> DecomposeResult:
    """The revision path (design §3.4 step 8, D10): evaluate (done), diff
    against the current service order items, update pre-PONR work in place
    traceably, report post-PONR work without modifying it."""

    def work(conn: Any) -> tuple[str, dict[str, Any]]:
        current_orders = repository.load_service_orders_by_product_order(
            conn, referenced
        )
        if not current_orders:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=(
                    f"no service order exists for the referenced product order "
                    f"'{referenced}'"
                ),
            )
        # Walking skeleton: one service order per product order (D7).
        current_order = current_orders[0]
        current_items = [
            domain.CurrentItem(
                id=str(item["id"]),
                product_order_item_id=str(item["product_order_item_id"]),
                service_specification_id=str(item["service_specification_id"]),
                site_id=(str(item["site_id"]) if item["site_id"] is not None else None),
                characteristics=(
                    dict(item["characteristics"])
                    if isinstance(item["characteristics"], dict)
                    else {}
                ),
                past_ponr=bool(item["past_ponr"]),
            )
            for item in current_order["items"]
        ]
        desired = [
            domain.DesiredItem(
                product_order_item_id=item.product_order_item_id,
                service_specification_id=item.service_specification_id,
                service_role=item.service_role,
                site_id=item.site_id,
                rule_version_id=item.rule_version_id,
                rule_version_number=item.rule_version_number,
                characteristics=item.characteristics,
            )
            for item in evaluation.items
        ]
        diff = domain.diff_revision(current_items, desired, product_order_id)

        for action in diff.actions:
            if action.kind == "insert":
                repository.insert_service_order_item(
                    conn,
                    str(current_order["id"]),
                    product_order_item_id=action.desired.product_order_item_id,
                    service_specification_id=action.desired.service_specification_id,
                    service_role=action.desired.service_role,
                    site_id=action.desired.site_id,
                    rule_version_id=action.desired.rule_version_id,
                    rule_version_number=action.desired.rule_version_number,
                    characteristics=action.desired.characteristics,
                    action="add",
                )
            else:
                assert action.item_id is not None
                repository.update_service_order_item(
                    conn,
                    action.item_id,
                    action=action.action,
                    characteristics=action.desired.characteristics,
                    last_applied_revision_id=product_order_id,
                )
        repository.insert_revision(
            conn,
            service_order_id=str(current_order["id"]),
            revision_order_id=product_order_id,
            outcome=diff.outcome,
            details=diff.report,
        )
        repository.insert_decomposition_run(
            conn,
            product_order_id=product_order_id,
            kind="revision",
            status="succeeded",
            referenced_product_order_id=referenced,
            service_order_id=str(current_order["id"]),
            failure_report=None,
            rule_versions_used=evaluation.rule_versions_used,
            correlation_id=correlation_id,
        )
        updated = repository.load_service_order(conn, str(current_order["id"]))
        assert updated is not None
        return str(current_order["id"]), orders.service_order_to_resource(updated)

    try:
        order_id, resource = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        return _resolve_duplicate(product_order_id)

    # The revision path changes no service-order state (items only), so no
    # state-change event is published; the run record + revision report carry
    # the outcome.
    return DecomposeResult(
        response=TmfResponse(200, resource),  # no Location — the resource exists
        outcome="revised",
        service_order_id=order_id,
        product_order_id=product_order_id,
    )


def _resolve_duplicate(product_order_id: str) -> DecomposeResult:
    """Load the original run and return its result (design §3.4 step 7)."""
    run = db.transaction(
        lambda conn: repository.load_decomposition_run(conn, product_order_id),
        provider=deps.get_provider(),
    )
    if run is None:  # defensive — the unique violation implies a run exists
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if run["status"] == "succeeded" and run["service_order_id"] is not None:
        order = db.transaction(
            lambda conn: repository.load_service_order(
                conn, str(run["service_order_id"])
            ),
            provider=deps.get_provider(),
        )
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        resource = orders.service_order_to_resource(order)
        if run["kind"] == "revision":
            return DecomposeResult(
                response=TmfResponse(200, resource),
                outcome="duplicate",
                service_order_id=str(run["service_order_id"]),
                product_order_id=product_order_id,
            )
        return DecomposeResult(
            response=TmfResponse(201, resource, headers={"Location": resource["href"]}),
            outcome="duplicate",
            service_order_id=str(run["service_order_id"]),
            product_order_id=product_order_id,
        )
    # The original run failed — the original result was a 400 naming the item
    # + reason (permanent on the async entry, §3.6).
    report = run["failure_report"] or {}
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=(
            f"decomposition failed for product order '{product_order_id}': "
            f"item '{report.get('productOrderItemId')}' — {report.get('reason')}"
        ),
    )


# --------------------------------------------------------------------------
# Small mapping helpers
# --------------------------------------------------------------------------


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _as_optional_str(value: Any) -> str | None:
    return str(value) if isinstance(value, str) else None


def _as_optional_dt(value: Any) -> Any:
    """Parse an ISO-8601 date-time string to a datetime (psycopg binds it).

    Python 3.11+ ``datetime.fromisoformat`` parses the ``Z`` UTC suffix
    directly, so no normalisation is needed.
    """
    if not isinstance(value, str):
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _order_payload(order: dict[str, Any]) -> dict[str, Any]:
    """The order-level TMF fields kept as opaque jsonb (design §2 — the
    fields not promoted to typed columns: relatedParty, cancellationDate,
    cancellationReason)."""
    payload: dict[str, Any] = {}
    for key in ("relatedParty", "cancellationDate", "cancellationReason"):
        if order.get(key) is not None:
            payload[key] = order[key]
    return payload


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def decompose_sync(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: parse, authorize (fail-closed Cedar), then
    decompose."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = DecompositionCommand.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc
    # TM-SO-02: the productOrderId is UUID-validated at this boundary, before
    # any outbound call or storage.
    product_order_id = domain.validate_product_order_id(body.productOrderId)
    orders.authorize_command(resource_id=product_order_id)

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _decompose(product_order_id, correlation_id=correlation_id, entry="sync")
    assert result.response is not None  # the sync entry always has a response
    return result.response


def decompose_async(product_order_id: str, *, correlation_id: str) -> DecomposeResult:
    """The async entry: the **same** decomposition module, no gateway and no
    Cedar step (the queue policy is the authorization boundary — AR-1).

    The ``decomposition_run UNIQUE(product_order_id)`` guard is the complete
    redelivery guard on the queue path. A state-gate no-op returns
    ``outcome="no-op"`` (permanent — the consumer acks); a business failure
    raises a 400-class error (committed — permanent); a dependency outage
    raises 503 (transient — the consumer releases the claim and fails the
    batch item).
    """
    return _decompose(product_order_id, correlation_id=correlation_id, entry="async")


# --------------------------------------------------------------------------
# GET /decomposition/{productOrderId} — the durable run record (Galaxy ext.)
# --------------------------------------------------------------------------


def _run_to_resource(run: dict[str, Any]) -> dict[str, Any]:
    """Map a ``decomposition_run`` row to the contract's ``DecompositionRun``
    resource. The ``revisionReport`` is assembled from the
    ``service_order_revision`` row for the run's product order id (design §2).
    """
    body: dict[str, Any] = {
        "productOrderId": run["product_order_id"],
        "kind": run["kind"],
        "status": run["status"],
        "referencedProductOrderId": run["referenced_product_order_id"],
        "ruleVersionsUsed": run["rule_versions_used"],
        "correlationId": run["correlation_id"],
        "completedAt": run["completed_at"],
    }
    if run["service_order_id"] is not None:
        body["serviceOrder"] = {
            "id": run["service_order_id"],
            "href": f"{API_BASE_PATH}/serviceOrder/{run['service_order_id']}",
            "@type": "ServiceOrderRef",
        }
    if run["failure_report"] is not None:
        body["failureReport"] = run["failure_report"]
    if run["kind"] == "revision":
        revision = db.transaction(
            lambda conn: repository.load_revision_by_revision_order(
                conn, run["product_order_id"]
            ),
            provider=deps.get_provider(),
        )
        if revision is not None:
            body["revisionReport"] = {
                "outcome": revision["outcome"],
                "items": revision["details"] or [],
            }
    return body


def _authorize_read_gate() -> None:
    """The collection gate every order-read handler makes before any load."""
    authorize(
        action=_READ_ACTION,
        resource=_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def get_decomposition_run(request: TmfRequest) -> TmfResponse:
    """``GET /decomposition/{productOrderId}`` — the durable run record /
    failure report (policy-decided read, design › Handlers row 8).

    Parse/validate first (a non-UUID productOrderId is 400 with no policy
    call), collection gate before any load, then the run row and the product
    order's effective customer keys in one transaction (no run → 404), the
    record decision on ``ServiceOrderDecomposition`` with the path product
    order id and those keys (deny/no customer → 403 with no run record or
    failure report), then ``_run_to_resource`` (revision row lookup for
    ``kind = revision`` unchanged).
    """
    # TM-SO-02: the path parameter is UUID-validated at the boundary.
    segments = [segment for segment in request.path.split("/") if segment]
    product_order_id: str | None = None
    if "decomposition" in segments:
        index = segments.index("decomposition")
        if index + 1 < len(segments):
            product_order_id = segments[index + 1]
    if product_order_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    canonical = domain.validate_product_order_id(product_order_id)

    _authorize_read_gate()

    def load(conn: Any) -> tuple[dict[str, Any] | None, list[str]]:
        run = repository.load_decomposition_run(conn, canonical)
        customer_keys = repository.list_product_order_customers(conn, canonical)
        return run, customer_keys

    run, customer_keys = db.transaction(load, provider=deps.get_provider())
    if run is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    order_read_item_authorize(
        action=_READ_ACTION,
        resource=_DECOMPOSITION_RESOURCE,
        resource_id=canonical,
        target_customers=customer_keys,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, _run_to_resource(run))


decomposition_run_handler = tmf_handler(
    get_decomposition_run,
    handler_name="decomposition.run.read",
    auth=auth_config(),
)

decompose_handler = tmf_handler(
    decompose_sync,
    idempotency=IdempotencySpec(required=True),
    handler_name="decomposition.run",
    auth=auth_config(),
)
