"""Unit tests for the shared idempotent decomposition handler (task 4.3).

Driven through the router (sync entry, moto idempotency) and
``decompose_async`` (async entry) with the in-memory DSQL and the fake
product-order / service-catalog clients — no AWS. Covers the spec scenarios:
traceable service orders, multi-site decomposition, mapped characteristics,
deterministic decomposition, the whole-order failure paths (NO_ACTIVE_RULE /
NO_APPLICABLE_RULE / NOT_FULFILLABLE), the revision paths (pre/post PONR),
the idempotency guard (unique violation → original result), the catalog-
unavailability 503-then-retry, the TM-SO-01 state gate and the TM-SO-02
traversal-shaped id rejection.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest
from conftest import (
    ACTIVE_PSV_ID,
    FULFILLABLE_SPEC_ID,
    NON_FULFILLABLE_SPEC_ID,
    RULELESS_PSV_ID,
    evaluation_result,
    matched_results,
    product_order,
)
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from principals import ORDER_OPERATIONS

from service_ordering import decomposition, deps, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"

#: Customer-scoped principals, projections and error-shape constants for the
#: policy-decided decomposition-run read flow (design › Handlers row 8).
PM_A = Caller(kind="user", subject="pm-a", roles=("customerProjectManager",))
CUSTOMER_A = "customer-a"
CUSTOMER_B = "customer-b"
PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "a1b2c3d4-0000-4000-8000-0000000000b2"
PO_N = "a1b2c3d4-0000-4000-8000-0000000000c3"
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _decompose_sync(order_id: str, *, key: str = "k1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": order_id},
            headers={"Idempotency-Key": key},
        ),
        None,
    )


def _setup(
    product_orders: Any,
    catalog: Any,
    *,
    order: dict[str, Any] | None = None,
    evaluation: dict[str, Any] | None = None,
    specifications: dict[str, Any] | None = None,
) -> str:
    """Register one order + its evaluation in the fakes; return the order id."""
    order_id = (order or product_order(PO_ID))["id"]
    product_orders.orders[order_id] = order or product_order(PO_ID)
    if evaluation is not None:
        catalog.evaluations[ACTIVE_PSV_ID] = evaluation
    if specifications is not None:
        catalog.specifications.update(specifications)
    return order_id


class _OrderReadPolicyClient:
    """Test stand-in evaluating the order-read permits for these routes.

    Gate (``ServiceOrderCollection``) allows every authenticated caller; record
    decisions (``ServiceOrderDecomposition``) allow Clients and unrestricted
    users, and scoped users only when ``assignedCustomers`` intersects a
    non-empty ``targetCustomers`` set.
    """

    def __init__(self, *, deny_gate: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.deny_gate = deny_gate

    def _roles(self, entities: list[dict[str, Any]] | None) -> set[str]:
        roles: set[str] = set()
        for entity in entities or []:
            attributes = entity.get("attributes") or {}
            role_value = attributes.get("roles") or {}
            for item in role_value.get("set") or []:
                name = item.get("string")
                if isinstance(name, str):
                    roles.add(name)
        return roles

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if action.get("actionId") != "readServiceOrderData":
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        resource_type = resource.get("entityType")
        if principal.get("entityType") == "Client":
            return IsAuthorizedResult(decision="ALLOW")
        roles = self._roles(entities)
        scoped = bool(roles & {"customerProjectManager", "programManager"}) and not (
            roles
            & {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
        )
        if not scoped:
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ServiceOrderCollection":
            if self.deny_gate:
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ServiceOrderDecomposition":
            assigned = {
                item["string"]
                for item in (context.get("assignedCustomers") or {}).get("set") or []
            }
            targets = {
                item["string"]
                for item in (context.get("targetCustomers") or {}).get("set") or []
            }
            if targets and assigned & targets:
                return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _install_policy(*, deny_gate: bool = False) -> _OrderReadPolicyClient:
    policy = _OrderReadPolicyClient(deny_gate=deny_gate)
    deps.set_vp_client(policy)
    return policy


def _seed_assignment(dsql: Any, user_id: str, customer_key: str) -> None:
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": user_id, "customer_key": customer_key}],
    )


def _seed_order_customer(dsql: Any, product_order_id: str, customer_key: str) -> None:
    dsql.seed(
        "product_order_customer",
        [
            {
                "product_order_id": product_order_id,
                "customer_key": customer_key,
                "inherited": False,
                "created_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _seed_run(
    dsql: Any,
    product_order_id: str,
    *,
    kind: str = "create",
    status: str = "succeeded",
    service_order_id: str | None = None,
    failure_report: dict[str, Any] | None = None,
) -> None:
    dsql.seed(
        "decomposition_run",
        [
            {
                "id": str(uuid.uuid4()),
                "product_order_id": product_order_id,
                "kind": kind,
                "status": status,
                "referenced_product_order_id": None,
                "service_order_id": service_order_id,
                "failure_report": failure_report,
                "rule_versions_used": [],
                "correlation_id": "corr-run-1",
                "completed_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _get_run(product_order_id: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(method="GET", path=f"{BASE}/decomposition/{product_order_id}"),
        None,
    )


# ==========================================================================
# Success paths
# ==========================================================================


def test_decomposition_produces_traceable_service_orders(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a ServiceOrder exists whose items reference the
    service specifications, and each item records the source product order
    item id and the rule version used."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "acknowledged"
    assert body["relatedEntity"][0]["id"] == PO_ID
    item = body["serviceOrderItem"][0]
    assert item["productOrderItemId"] == "1"  # the source product order item id
    assert item["decompositionRuleVersionId"]  # the rule version used
    assert item["decompositionRuleVersionNumber"] == 1
    assert item["service"]["serviceSpecification"]["id"] == FULFILLABLE_SPEC_ID
    # Exactly one ServiceOrderCreateEvent, subject = the service order id.
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.service-ordering.ServiceOrderCreateEvent"
    assert env["subject"] == body["id"]
    assert env["orderid"] == PO_ID


def test_multi_site_order_decomposes_per_site(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a per-site target expands to one item per site in
    site order; a per-item target produces exactly one."""
    as_caller(ORDER_OPERATIONS)
    order = product_order(
        PO_ID,
        places=[{"id": "site-a"}, {"id": "site-b"}, {"id": "site-c"}],
    )
    _setup(
        product_orders,
        catalog,
        order=order,
        evaluation=evaluation_result(
            "MATCHED",
            results=matched_results(
                FULFILLABLE_SPEC_ID,
                multiplicity="perSite",
                sites=["site-a", "site-b", "site-c"],
            ),
        ),
    )
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 201
    items = _body(result)["serviceOrderItem"]
    # Three per-site CFS items + one per-item RFS item would be four; here the
    # evaluation returns three per-site results.
    assert len(items) == 3
    sites = [item["service"]["place"][0]["id"] for item in items]
    assert sites == ["site-a", "site-b", "site-c"]  # site order, no merging


def test_cpq_shaped_order_place_code_fans_out_per_site(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """m-0437 regression (arbitration m-0440): a CPQ-shaped order — place
    entries carrying ``code`` and **no** ``id``, the product-ordering
    contract's GeographicSite shape (contracts/openapi/product-ordering.yaml
    and the CPQ simulator's seeded template) — must decompose to the three
    per-site CFS items + the one per-item RFS, not silently under-decompose
    to the RFS alone."""
    as_caller(ORDER_OPERATIONS)
    order = product_order(
        PO_ID,
        places=[
            {
                "@type": "GeographicSite",
                "name": "Site A",
                "code": "site-a",
                "status": "active",
            },
            {
                "@type": "GeographicSite",
                "name": "Site B",
                "code": "site-b",
                "status": "active",
            },
            {
                "@type": "GeographicSite",
                "name": "Site C",
                "code": "site-c",
                "status": "active",
            },
        ],
    )
    _setup(
        product_orders,
        catalog,
        order=order,
        evaluation=evaluation_result(
            "MATCHED",
            results=[
                *matched_results(
                    FULFILLABLE_SPEC_ID,
                    role="CFS",
                    multiplicity="perSite",
                    sites=["site-a", "site-b", "site-c"],
                ),
                *matched_results(
                    FULFILLABLE_SPEC_ID, role="RFS", multiplicity="perItem"
                ),
            ],
        ),
    )
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 201
    items = _body(result)["serviceOrderItem"]
    # The fan-out: three per-site CFS items + one per-item RFS item.
    assert len(items) == 4
    per_site = [item for item in items if "place" in item["service"]]
    per_item = [item for item in items if "place" not in item["service"]]
    assert len(per_site) == 3
    assert len(per_item) == 1
    assert [item["service"]["place"][0]["id"] for item in per_site] == [
        "site-a",
        "site-b",
        "site-c",
    ]
    # The sites sent to the catalog carry the place entry's ``code`` as the
    # site id (code is the canonical field; the extra keys are stripped).
    assert catalog.site_calls[-1] == [
        {"id": "site-a", "name": "Site A"},
        {"id": "site-b", "name": "Site B"},
        {"id": "site-c", "name": "Site C"},
    ]


def test_mapped_characteristics_are_carried_onto_items(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: the rule's mapping sends bandwidthMbps 500 to the
    service order item's characteristics."""
    as_caller(ORDER_OPERATIONS)
    _setup(
        product_orders,
        catalog,
        evaluation=evaluation_result(
            "MATCHED",
            results=matched_results(
                FULFILLABLE_SPEC_ID,
                multiplicity="perItem",
                characteristics={"bandwidthMbps": 500},
            ),
        ),
    )
    result = _decompose_sync(PO_ID)
    item = _body(result)["serviceOrderItem"][0]
    assert item["service"]["serviceCharacteristic"] == [
        {"name": "bandwidthMbps", "value": 500}
    ]


def test_same_order_data_decomposes_identically(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: two identical orders produce the same ordered list
    of service order items referencing the same specifications + rule
    version."""
    as_caller(ORDER_OPERATIONS)
    order_a = product_order("a1b2c3d4-0000-4000-8000-00000000000a")
    order_b = product_order("a1b2c3d4-0000-4000-8000-00000000000b")
    product_orders.orders[order_a["id"]] = order_a
    product_orders.orders[order_b["id"]] = order_b
    first = _decompose_sync(order_a["id"], key="ka")
    second = _decompose_sync(order_b["id"], key="kb")
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    items_a = _body(first)["serviceOrderItem"]
    items_b = _body(second)["serviceOrderItem"]
    # Same specifications + rule version (ids differ only by the order).
    assert [i["service"]["serviceSpecification"]["id"] for i in items_a] == [
        i["service"]["serviceSpecification"]["id"] for i in items_b
    ]
    assert [i["decompositionRuleVersionNumber"] for i in items_a] == [
        i["decompositionRuleVersionNumber"] for i in items_b
    ]


# ==========================================================================
# Idempotency guard
# ==========================================================================


def test_sync_trigger_returns_the_original_result(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a duplicate sync trigger returns the original
    result and creates no second set. The same ``Idempotency-Key`` replays the
    original result through the delivered gateway (no second decomposition)."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    first = _decompose_sync(PO_ID, key="same-key")
    assert first["statusCode"] == 201
    first_id = _body(first)["id"]
    # A duplicate sync trigger with the SAME Idempotency-Key → the gateway
    # replays the original result; no second set, no second event.
    second = _decompose_sync(PO_ID, key="same-key")
    assert second["statusCode"] == 201
    assert _body(second)["id"] == first_id
    # Exactly one set of service orders + one create event.
    assert len(dsql.tables["service_order"]) == 1
    assert len(publisher.published) == 1


def test_unique_violation_returns_original_no_second_event(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The unique-violation path: rollback, load the original run, return the
    original result — no second set, no second event."""

    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    first = _decompose_sync(PO_ID, key="k1")
    assert first["statusCode"] == 201
    # Force the next insert_decomposition_run to raise UniqueViolation (the
    # concurrent-trigger simulation).
    dsql._unique_violation_on = "INSERT INTO decomposition_run"
    second = _decompose_sync(PO_ID, key="k2")
    assert second["statusCode"] == 201
    assert _body(second)["id"] == _body(first)["id"]
    assert len(dsql.tables["service_order"]) == 1  # no second set
    assert len(publisher.published) == 1  # no second event


def test_async_duplicate_event_creates_no_duplicates(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any
) -> None:
    """The spec scenario: the same acceptance event delivered again leaves the
    set unchanged and publishes no further create event. The async entry has
    no gateway — the ``decomposition_run UNIQUE(product_order_id)`` guard is
    the redelivery guard (the fake DSQL does not enforce UNIQUE, so the
    violation the second trigger hits is forced)."""
    _setup(product_orders, catalog)
    first = decomposition.decompose_async(PO_ID, correlation_id="c1")
    assert first.outcome == "created"
    dsql._unique_violation_on = "INSERT INTO decomposition_run"
    try:
        second = decomposition.decompose_async(PO_ID, correlation_id="c2")
    finally:
        dsql._unique_violation_on = None
    assert second.outcome == "duplicate"
    assert len(dsql.tables["service_order"]) == 1
    assert len(publisher.published) == 1


# ==========================================================================
# Whole-order failure paths
# ==========================================================================


def test_missing_rule_fails_decomposition_visibly(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: NO_ACTIVE_RULE → 400 naming the item + reason, no
    service orders, a durable failure report, one DecompositionFailedEvent."""
    as_caller(ORDER_OPERATIONS)
    order = product_order(PO_ID)
    order["productOrderItem"][0]["product"]["productSpecification"]["id"] = (
        RULELESS_PSV_ID
    )
    _setup(product_orders, catalog, order=order)
    catalog.evaluations[RULELESS_PSV_ID] = evaluation_result(
        "NO_ACTIVE_RULE", psv_id=RULELESS_PSV_ID
    )
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "no applicable rule" in body["message"]
    assert "item '1'" in body["message"]
    # No service orders stored.
    assert dsql.tables.get("service_order", []) == []
    # A durable failure report is recorded.
    run = dsql.tables["decomposition_run"][0]
    assert run["status"] == "failed"
    assert run["failure_report"]["reasonCode"] == "NO_ACTIVE_RULE"
    # Exactly one DecompositionFailedEvent.
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.service-ordering.DecompositionFailedEvent"
    )
    assert publisher.published[0]["subject"] == PO_ID  # order-scoped (m-0326)


def test_condition_matching_no_item_fails_decomposition(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: NO_APPLICABLE_RULE → 400 naming the item + reason,
    no service orders."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    catalog.evaluations[ACTIVE_PSV_ID] = evaluation_result("NO_APPLICABLE_RULE")
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 400
    assert "no rule condition matched" in _body(result)["message"]
    assert dsql.tables.get("service_order", []) == []
    assert dsql.tables["decomposition_run"][0]["failure_report"]["reasonCode"] == (
        "NO_APPLICABLE_RULE"
    )


def test_non_fulfillable_target_fails_decomposition(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a non-fulfillable target fails the whole order
    naming the spec."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    catalog.evaluations[ACTIVE_PSV_ID] = evaluation_result(
        "MATCHED",
        results=matched_results(NON_FULFILLABLE_SPEC_ID, multiplicity="perItem"),
    )
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 400
    assert NON_FULFILLABLE_SPEC_ID in _body(result)["message"]
    assert "not fulfillable" in _body(result)["message"]
    assert dsql.tables.get("service_order", []) == []
    assert dsql.tables["decomposition_run"][0]["failure_report"]["reasonCode"] == (
        "NOT_FULFILLABLE"
    )


def test_failure_report_is_retrievable_per_product_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: GET /decomposition/{po} states the decomposition
    failed and names the item + reason."""
    as_caller(ORDER_OPERATIONS)
    order = product_order(PO_ID)
    order["productOrderItem"][0]["product"]["productSpecification"]["id"] = (
        RULELESS_PSV_ID
    )
    _setup(product_orders, catalog, order=order)
    catalog.evaluations[RULELESS_PSV_ID] = evaluation_result(
        "NO_ACTIVE_RULE", psv_id=RULELESS_PSV_ID
    )
    _decompose_sync(PO_ID)
    fetched = router.handler(
        make_api_event(method="GET", path=f"{BASE}/decomposition/{PO_ID}"), None
    )
    assert fetched["statusCode"] == 200
    body = _body(fetched)
    assert body["status"] == "failed"
    assert body["failureReport"]["productOrderItemId"] == "1"
    assert body["failureReport"]["reasonCode"] == "NO_ACTIVE_RULE"


# ==========================================================================
# Catalog unavailability (503-then-retry)
# ==========================================================================


def test_catalog_unavailable_fails_cleanly_and_retry_creates_one_set(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: the catalog cannot be read → 503, nothing stored; a
    retry after recovery creates exactly one set."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    failed = _decompose_sync(PO_ID, key="k1")
    assert failed["statusCode"] == 503
    # Nothing stored (no run row, no service orders).
    assert dsql.tables.get("decomposition_run", []) == []
    assert dsql.tables.get("service_order", []) == []
    # Retry after the catalog becomes readable again.
    catalog.raises = None
    retried = _decompose_sync(PO_ID, key="k2")
    assert retried["statusCode"] == 201
    assert len(dsql.tables["service_order"]) == 1  # exactly one set
    assert len(publisher.published) == 1


# ==========================================================================
# TM-SO-01 state gate
# ==========================================================================


@pytest.mark.parametrize(
    "state",
    [
        "assessingCancellation",
        "pendingCancellation",
        "completed",
        "failed",
        "partial",
        "rejected",
        "cancelled",
    ],
)
def test_state_gate_sync_is_409(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
    state: str,
) -> None:
    """TM-SO-01: a cancellation/final-state order → sync 409 naming the order
    state, nothing stored, no event."""
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog, order=product_order(PO_ID, state=state))
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert state in _body(result)["message"]
    assert dsql.tables.get("decomposition_run", []) == []  # no run row
    assert dsql.tables.get("service_order", []) == []
    assert publisher.published == []


@pytest.mark.parametrize(
    "state",
    ["assessingCancellation", "pendingCancellation", "completed", "cancelled"],
)
def test_state_gate_async_is_a_permanent_no_op(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, state: str
) -> None:
    """TM-SO-01: the async entry logs + acks with no run row (a redelivery
    re-reads and no-ops)."""
    _setup(product_orders, catalog, order=product_order(PO_ID, state=state))
    result = decomposition.decompose_async(PO_ID, correlation_id="c1")
    assert result.outcome == "no-op"
    assert result.response is None
    assert dsql.tables.get("decomposition_run", []) == []  # no run row
    assert dsql.tables.get("service_order", []) == []
    assert publisher.published == []


# ==========================================================================
# TM-SO-02 traversal-shaped productOrderId
# ==========================================================================


@pytest.mark.parametrize("value", ["../admin", "a/b", "..%2F", "not-a-uuid", ""])
def test_traversal_shaped_product_order_id_is_rejected_at_every_boundary(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
    value: str,
) -> None:
    """TM-SO-02: a non-UUID productOrderId is rejected at every boundary with
    no outbound call and nothing stored. The sync body and the collection
    filter reach the handler's UUID validation → 400 naming the field; the
    path parameter is rejected too — by the handler (400) for a non-UUID
    value that forms one segment, or by the router (404) for a structural
    traversal (``../``, ``a/b``, empty) that matches no route at all. Either
    way the value never reaches another route and nothing is stored."""
    as_caller(ORDER_OPERATIONS)
    # Sync command body → 400 (the value reaches the handler's validation).
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": value},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "productOrderId" in _body(result)["message"]
    # The collection filter → 400.
    filtered = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/serviceOrder",
            query_string=f"productOrderId={value}",
        ),
        None,
    )
    assert filtered["statusCode"] == 400
    # The decomposition-run path → rejected (400 from the handler, or 404
    # from the router for a structural traversal that matches no route).
    run = router.handler(
        make_api_event(method="GET", path=f"{BASE}/decomposition/{value}"), None
    )
    assert run["statusCode"] in (400, 404)
    # No outbound call was made and nothing is stored.
    assert product_orders.calls == []
    assert dsql.tables.get("decomposition_run", []) == []


def test_async_non_uuid_orderid_is_permanent(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any
) -> None:
    """TM-SO-02: a non-UUID orderid extension is permanent (the consumer
    acks; the message can never become valid by redelivery)."""
    with pytest.raises(TmfApiError) as exc_info:
        decomposition.decompose_async("../admin", correlation_id="c1")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert product_orders.calls == []


# ==========================================================================
# Revision paths (D10)
# ==========================================================================


def _seed_current_items(dsql: Any, order_id: str, *, past_ponr: bool = False) -> None:
    """Seed the original order's service order + one item (the revision
    target)."""
    dsql.seed(
        "service_order",
        [
            {
                "id": order_id,
                "product_order_id": PO_ID,
                "state": "acknowledged",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    dsql.seed(
        "service_order_item",
        [
            {
                "id": str(uuid.uuid4()),
                "service_order_id": order_id,
                "action": "add",
                "state": "acknowledged",
                "product_order_item_id": "1",
                "service_specification_id": FULFILLABLE_SPEC_ID,
                "service_role": "CFS",
                "site_id": "site-a",
                "rule_version_id": "rv-1",
                "rule_version_number": 1,
                "last_applied_revision_id": None,
                "past_ponr": past_ponr,
                "ponr_details": None,
                "characteristics": {"bandwidthMbps": 500},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def test_pre_ponr_revision_updates_service_orders(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a revision adding one site updates the affected
    items traceably to the revision id; the new per-site work is added."""
    as_caller(ORDER_OPERATIONS)
    original_so = str(uuid.uuid4())
    _seed_current_items(dsql, original_so)
    revision_id = "a1b2c3d4-0000-4000-8000-0000000000a1"
    revision = product_order(
        revision_id,
        places=[{"id": "site-a"}, {"id": "site-b"}],
        order_relationship=[{"id": PO_ID, "relationshipType": "supplements"}],
    )
    _setup(
        product_orders,
        catalog,
        order=revision,
        evaluation=evaluation_result(
            "MATCHED",
            results=matched_results(
                FULFILLABLE_SPEC_ID,
                multiplicity="perSite",
                sites=["site-a", "site-b"],
                characteristics={"bandwidthMbps": 500},
            ),
        ),
    )
    result = _decompose_sync(revision_id, key="kr")
    assert result["statusCode"] == 200  # revision path — no Location
    assert "location" not in result["headers"]
    # The revision run is recorded.
    run = dsql.tables["decomposition_run"][0]
    assert run["kind"] == "revision"
    assert run["referenced_product_order_id"] == PO_ID
    # The revision traceability row.
    rev = dsql.tables["service_order_revision"][0]
    assert rev["revision_order_id"] == revision_id
    assert rev["outcome"] == "updated"


def test_post_ponr_work_is_reported_not_silently_changed(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: a revision affecting a past-PONR item does not
    modify it — the situation is reported."""
    as_caller(ORDER_OPERATIONS)
    original_so = str(uuid.uuid4())
    _seed_current_items(dsql, original_so, past_ponr=True)
    revision_id = "a1b2c3d4-0000-4000-8000-0000000000b2"
    revision = product_order(
        revision_id,
        order_relationship=[{"id": PO_ID, "relationshipType": "supplements"}],
    )
    _setup(
        product_orders,
        catalog,
        order=revision,
        evaluation=evaluation_result(
            "MATCHED",
            results=matched_results(
                FULFILLABLE_SPEC_ID,
                multiplicity="perSite",
                sites=["site-a"],
                characteristics={"bandwidthMbps": 1000},  # changed
            ),
        ),
    )
    result = _decompose_sync(revision_id, key="kr")
    assert result["statusCode"] == 200
    # The item was NOT modified (characteristics unchanged).
    item = dsql.tables["service_order_item"][0]
    assert item["characteristics"] == {"bandwidthMbps": 500}
    assert item["last_applied_revision_id"] is None
    # The revision is reported (not updated).
    rev = dsql.tables["service_order_revision"][0]
    assert rev["outcome"] == "reported"


def test_revision_fully_past_ponr_is_reported_not_amendable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: an order whose items are all past PONR is reported
    as not amendable in place; nothing modified."""
    as_caller(ORDER_OPERATIONS)
    original_so = str(uuid.uuid4())
    _seed_current_items(dsql, original_so, past_ponr=True)
    revision_id = "a1b2c3d4-0000-4000-8000-0000000000c3"
    revision = product_order(
        revision_id,
        order_relationship=[{"id": PO_ID, "relationshipType": "supplements"}],
    )
    _setup(
        product_orders,
        catalog,
        order=revision,
        evaluation=evaluation_result(
            "MATCHED",
            results=matched_results(
                FULFILLABLE_SPEC_ID,
                multiplicity="perSite",
                sites=["site-a"],
                characteristics={"bandwidthMbps": 1000},
            ),
        ),
    )
    result = _decompose_sync(revision_id, key="kr")
    assert result["statusCode"] == 200
    rev = dsql.tables["service_order_revision"][0]
    assert rev["outcome"] == "reported"
    assert dsql.tables["service_order_item"][0]["characteristics"] == {
        "bandwidthMbps": 500
    }  # unchanged


def test_revision_of_an_unknown_original_is_404(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(ORDER_OPERATIONS)
    revision_id = "a1b2c3d4-0000-4000-8000-0000000000d4"
    revision = product_order(
        revision_id,
        order_relationship=[{"id": PO_ID, "relationshipType": "supplements"}],
    )
    _setup(product_orders, catalog, order=revision)
    result = _decompose_sync(revision_id, key="kr")
    assert result["statusCode"] == 404


# ==========================================================================
# Closed payload + authorization
# ==========================================================================


def test_decomposition_command_is_closed(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """T-6: a key outside {productOrderId} — including state/id/href — is a
    400 naming the key."""
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": PO_ID, "state": "completed"},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "state" in _body(result)["message"]


def test_decomposition_without_authorization_is_403(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    from principals import PM

    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    _setup(product_orders, catalog)
    result = _decompose_sync(PO_ID)
    assert result["statusCode"] == 403
    assert dsql.tables.get("service_order", []) == []


def test_decomposition_without_idempotency_key_is_400(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(ORDER_OPERATIONS)
    _setup(product_orders, catalog)
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/decomposition", body={"productOrderId": PO_ID}
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_bounded_sites_logs_dropped_malformed_entries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CR-SO-03: malformed place entries are dropped — but never silently.
    Each drop is logged as a warning naming the product order, so an
    upstream order carrying a malformed site is diagnosable instead of
    quietly under-decomposing."""
    with caplog.at_level(logging.WARNING, logger="service_ordering.decomposition"):
        sites = decomposition._bounded_sites(
            [{"id": "site-a"}, "not-an-object", {"name": "no id"}, {"id": ""}],
            product_order_id="po-1",
        )
    assert sites == [{"id": "site-a"}]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 3
    assert all("po-1" in message for message in warnings)


def test_bounded_sites_reads_code_canonically_with_id_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """m-0437 regression: the site id is the place entry's ``code`` (the
    product-ordering contract's GeographicSite shape — every CPQ-simulator
    order carries code and no id); ``id`` is a robustness fallback and
    ``code`` wins when both are present. An entry with neither is still
    dropped with a warning (CR-SO-03)."""
    with caplog.at_level(logging.WARNING, logger="service_ordering.decomposition"):
        sites = decomposition._bounded_sites(
            [
                {
                    "@type": "GeographicSite",
                    "name": "Site A",
                    "code": "site-a",
                    "status": "active",
                },
                {"id": "site-b", "name": "Site B"},
                {"code": "site-c", "id": "site-c-uuid"},
                {"name": "no code or id"},
            ],
            product_order_id="po-9",
        )
    assert sites == [
        {"id": "site-a", "name": "Site A"},
        {"id": "site-b", "name": "Site B"},
        {"id": "site-c"},  # code wins over id
    ]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "po-9" in warnings[0]
    assert "code" in warnings[0]


def test_bounded_sites_logs_a_non_list_place(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CR-SO-03: a ``place`` that is present but not a list is logged too;
    an absent (None) place stays silent (no sites is legitimate)."""
    with caplog.at_level(logging.WARNING, logger="service_ordering.decomposition"):
        assert decomposition._bounded_sites("not-a-list", product_order_id="po-2") == []
    assert decomposition._bounded_sites(None, product_order_id="po-3") == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "po-2" in warnings[0]


# ==========================================================================
# Policy-decided decomposition-run read flow (scope-order-reads, task 4.3)
# ==========================================================================


def test_decomposition_run_read_of_assigned_customers_order_is_200(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a pm reads the decomposition status of their
    assigned customer's product order → 200 with the run record."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    _seed_run(dsql, PO_A)
    policy = _install_policy()

    result = _get_run(PO_A)

    assert result["statusCode"] == 200
    body = _body(result)
    assert body["productOrderId"] == PO_A
    assert body["status"] == "succeeded"
    # Gate decision then record decision, in that order.
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"]["entityType"] == "ServiceOrderCollection"
    assert item["resource"]["entityType"] == "ServiceOrderDecomposition"
    assert item["resource"]["entityId"] == PO_A
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    # A success read writes no audit row.
    assert dsql.tables.get("identity_audit_entry", []) == []


def test_decomposition_run_read_of_other_customers_order_is_403_with_no_run_record(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a decomposition run of another customer's product
    order is 403 with a TMF Error body and no run record or failure report."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_B, CUSTOMER_B)
    _seed_run(
        dsql,
        PO_B,
        status="failed",
        failure_report={
            "productOrderItemId": "1",
            "reasonCode": "NO_ACTIVE_RULE",
            "reason": "no applicable rule",
        },
    )
    policy = _install_policy()

    result = _get_run(PO_B)

    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= _TMF_ERROR_KEYS
    assert PO_B not in result["body"]
    assert "failureReport" not in body
    assert "productOrderId" not in body
    assert CUSTOMER_B not in result["body"]
    assert len(policy.calls) == 2  # gate allowed, record decision denied
    item = policy.calls[1]
    assert item["resource"]["entityType"] == "ServiceOrderDecomposition"
    assert item["resource"]["entityId"] == PO_B
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_B}]}
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == f"ServiceOrderDecomposition:{PO_B}"


def test_decomposition_run_read_of_no_customer_order_is_403_with_no_run_record(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a decomposition run of a product order with no
    customer reference is 403 (empty target set) with no run record."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_run(dsql, PO_N)
    policy = _install_policy()

    result = _get_run(PO_N)

    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert set(body) <= _TMF_ERROR_KEYS
    assert PO_N not in result["body"]
    assert "productOrderId" not in body
    assert len(policy.calls) == 2
    item = policy.calls[1]
    assert item["context"]["targetCustomers"] == {"set": []}
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["target"] == f"ServiceOrderDecomposition:{PO_N}"


def test_decomposition_run_read_unknown_is_404(as_caller: Any, dsql: Any) -> None:
    """An unknown decomposition run is 404 after the gate decision only (no
    record decision, no audit row)."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    policy = _install_policy()

    result = _get_run("7f0c0f0e-0000-4000-8000-000000000000")

    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.tables.get("identity_audit_entry", []) == []


def test_decomposition_run_read_malformed_product_order_id_is_400_with_zero_vp_calls(
    as_caller: Any, dsql: Any
) -> None:
    """Parse/validate first: a non-UUID productOrderId path value is 400
    before any policy call or SQL."""
    as_caller(PM_A)
    policy = _install_policy()

    result = _get_run("not-a-uuid")

    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "productOrderId" in body["message"]
    assert policy.calls == []
    assert dsql.executed == []


def test_decomposition_run_read_gate_deny_is_403_before_load(
    as_caller: Any, dsql: Any
) -> None:
    """A gate deny is 403 with an audit row and no decomposition-run or
    projection load SQL."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    _seed_run(dsql, PO_A)
    policy = _install_policy(deny_gate=True)

    result = _get_run(PO_A)

    assert result["statusCode"] == 403
    assert set(_body(result)) <= _TMF_ERROR_KEYS
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.sql_for("decomposition_run") == []
    assert dsql.sql_for("product_order_customer") == []
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == "ServiceOrderCollection"


def test_decomposition_run_read_gate_outage_is_503_before_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """A gate outage fails closed: 503 PolicyServiceUnavailable with a
    ``request.unavailable`` audit row and no decomposition-run load SQL."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    _seed_run(dsql, PO_A)
    vp.raises = RuntimeError("VP timeout")

    result = _get_run(PO_A)

    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert set(body) <= _TMF_ERROR_KEYS
    assert len(vp.calls) == 1
    assert dsql.sql_for("decomposition_run") == []
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.unavailable"
    assert audit[0]["outcome"] == "failed"
    assert audit[0]["target"] == "ServiceOrderCollection"


def test_decomposition_run_read_returns_revision_report_when_allowed(
    as_caller: Any, dsql: Any
) -> None:
    """Allow → ``_run_to_resource`` with the unchanged revision row lookup for
    ``kind = revision``."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    _seed_run(dsql, PO_A, kind="revision", service_order_id=str(uuid.uuid4()))
    dsql.seed(
        "service_order_revision",
        [
            {
                "id": str(uuid.uuid4()),
                "service_order_id": "00000000-0000-4000-8000-000000000009",
                "revision_order_id": PO_A,
                "outcome": "updated",
                "details": [{"productOrderItemId": "1", "action": "updated"}],
                "created_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    policy = _install_policy()

    result = _get_run(PO_A)

    assert result["statusCode"] == 200
    body = _body(result)
    assert body["kind"] == "revision"
    assert body["revisionReport"]["outcome"] == "updated"
    assert body["revisionReport"]["items"] == [
        {"productOrderItemId": "1", "action": "updated"}
    ]
    assert len(policy.calls) == 2
