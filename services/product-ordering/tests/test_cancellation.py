"""Unit tests for the cancellation handlers (task 4.5).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: cancel an in-flight order (pendingCancellation → confirm →
cancelled), cancel a completed order rejected, immediate cancel of an
acknowledged order (three events), cancellation waits for confirmation, and
the work-past-PONR reporting.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS, PM

from product_ordering import deps, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL = f"{BASE}/cancelProductOrder"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    """Every command in these suites is idempotency-wrapped; give them all
    the moto-backed table."""
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order(dsql: Any, *, state: str) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": None,
                "state": state,
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return order_id


def _cancel(order_id: str, *, key: str = "key-1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=CANCEL,
            headers={"Idempotency-Key": key},
            body={
                "@type": "CancelProductOrder",
                "productOrder": {"@type": "ProductOrderRef", "id": order_id},
                "cancellationReason": "Customer withdrew the request",
            },
        ),
        None,
    )


def _report(
    order_id: str, payload: dict[str, Any], *, key: str = "key-r"
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
            headers={"Idempotency-Key": key},
            body=payload,
        ),
        None,
    )


# ==========================================================================
# Cancel an in-flight order
# ==========================================================================


def test_cancel_in_flight_order(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "acknowledged"
    assert body["productOrder"]["id"] == order_id
    assert result["headers"]["x-productorderstate"] == "pendingCancellation"
    assert result["headers"]["location"].endswith(body["id"])
    # The order moved to pendingCancellation.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}"), None
    )
    assert _body(get)["state"] == "pendingCancellation"
    # Three events in one transaction: create + cancellation state change +
    # order state change.
    types = [envelope["type"] for envelope in publisher.published]
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    # All order-scoped.
    for envelope in publisher.published:
        assert envelope["subject"] == order_id
        assert envelope["orderid"] == order_id


def test_cancellation_waits_for_confirmation_then_cancelled(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    publisher.published.clear()
    # The order remains pendingCancellation until downstream confirms.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}"), None
    )
    assert _body(get)["state"] == "pendingCancellation"
    # The confirmation report moves it to cancelled.
    result = _report(order_id, {"signal": "cancellationConfirmed"})
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelled"
    types = [envelope["type"] for envelope in publisher.published]
    assert "galaxy.product-ordering.ProductOrderStateChangeEvent" in types
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in types
    # The cancellation record is done with an effective date.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["state"] == "done"
    assert cancellation["effective_cancellation_date"] is not None


def test_work_must_stop_then_assessment_complete(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    result = _report(order_id, {"signal": "workMustStop"}, key="key-w")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "assessingCancellation"
    result = _report(order_id, {"signal": "assessmentComplete"}, key="key-a")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "pendingCancellation"


# ==========================================================================
# Guards
# ==========================================================================


def test_cancel_completed_order_is_rejected(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="completed")
    result = _cancel(order_id)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    # State unchanged, no event.
    assert dsql.tables["product_order"][0]["state"] == "completed"
    assert publisher.published == []


def test_cancel_with_active_cancellation_is_rejected(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    result = _cancel(order_id, key="key-2")
    assert result["statusCode"] == 409
    assert "active cancellation" in _body(result)["message"]


def test_cancel_unknown_order_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _cancel(str(uuid.uuid4()))
    assert result["statusCode"] == 404


# ==========================================================================
# Immediate cancel (no fulfillment work)
# ==========================================================================


def test_immediate_cancel_of_acknowledged_order(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert result["headers"]["x-productorderstate"] == "cancelled"
    # The order reached cancelled immediately.
    assert dsql.tables["product_order"][0]["state"] == "cancelled"
    # Three outbox rows in one transaction: create + done + order state change.
    types = [envelope["type"] for envelope in publisher.published]
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    cancel_state = publisher.published[1]["data"]["event"]["cancelProductOrder"]
    assert cancel_state["state"] == "done"
    # The cancellation record is done with an effective date.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["state"] == "done"
    assert cancellation["effective_cancellation_date"] is not None


# ==========================================================================
# Work past PONR — reported, not silently dropped
# ==========================================================================


def test_work_past_ponr_is_reported_not_dropped(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    publisher.published.clear()
    # A cancellationConfirmed report carrying pastPONR does NOT transition.
    result = _report(
        order_id,
        {
            "signal": "cancellationConfirmed",
            "pastPONR": True,
            "pastPonrDetails": {
                "reportedBy": "cosmos-simulator",
                "details": "crew dispatched",
            },
        },
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "pendingCancellation"
    # The fact is attached to the cancellation record and retrievable.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["ponr_report"]["pastPONR"] is True
    assert cancellation["ponr_report"]["reportedBy"] == "cosmos-simulator"
    cancel_id = cancellation["id"]
    get = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancel_id}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["pastPonrReport"]["pastPONR"] is True
    # No order state-change event (the order did not move).
    types = [envelope["type"] for envelope in publisher.published]
    assert "galaxy.product-ordering.ProductOrderStateChangeEvent" not in types


def test_past_ponr_without_active_cancellation_is_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _report(order_id, {"signal": "firstActivity", "pastPONR": True})
    assert result["statusCode"] == 409


# ==========================================================================
# GET /cancelProductOrder/{id}
# ==========================================================================


def test_get_cancellation_unknown_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    # The gate allowed; the unknown cancellation is resolved before the record
    # decision, so exactly one policy call was made.
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ProductOrderCollection"


def test_get_cancellation_returns_resource(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    created = _cancel(order_id)
    cancel_id = _body(created)["id"]
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancel_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "CancelProductOrder"
    assert body["productOrder"]["id"] == order_id
    assert body["cancellationReason"] == "Customer withdrew the request"


# ==========================================================================
# GET /cancelProductOrder/{id} — policy-decided customer scoping (task 3.3)
# ==========================================================================

#: The TMF ``Error`` body members (tmf.py ``TmfError``) — the only keys a
#: refusal body may carry.
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)


class _OrderReadPolicyClient:
    """Test stand-in evaluating the order-read permits (ADR-0050).

    Records every decision call and decides like the Cedar permits: a
    customer-scoped user (``customerProjectManager``/``programManager`` and
    none of ``admin``/``orderOperations``/``integrationEngineer``/
    ``internalReadOnly``) passes the collection gate and passes a record
    decision only when ``assignedCustomers`` intersects ``targetCustomers``;
    unrestricted users and Client principals always read.
    """

    _UNRESTRICTED = frozenset(
        {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
    )
    _SCOPED = frozenset({"customerProjectManager", "programManager"})

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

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
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if principal["entityType"] == "Client":
            return IsAuthorizedResult(decision="ALLOW")
        roles: set[str] = set()
        for entity in entities or []:
            if entity.get("identifier") == principal:
                role_set = entity.get("attributes", {}).get("roles", {}).get("set", [])
                roles = {entry["string"] for entry in role_set}
        if roles & self._UNRESTRICTED or not (roles & self._SCOPED):
            return IsAuthorizedResult(decision="ALLOW")
        resource_type = resource["entityType"]
        if resource_type == "ProductOrderCollection":
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ProductOrder":
            assigned = _cedar_strings(context.get("assignedCustomers"))
            targets = _cedar_strings(context.get("targetCustomers"))
            if assigned & targets:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


class _ScriptedPolicyClient:
    """Returns the scripted outcomes in call order and records each call."""

    def __init__(self, outcomes: list[IsAuthorizedResult | Exception]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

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
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _cedar_strings(value: Any) -> set[str]:
    if not isinstance(value, dict):
        return set()
    return {item["string"] for item in value.get("set", []) if isinstance(item, dict)}


def _install_policy(client: Any) -> Any:
    deps.set_vp_client(client)
    return client


def _seed_cancellation(
    dsql: Any, *, customers: tuple[str, ...] = ()
) -> tuple[str, str]:
    """Seed an order with effective customer rows and one cancellation."""
    order_id = _seed_order(dsql, state="inProgress")
    for customer_key in customers:
        dsql.seed_order_customer(order_id, customer_key)
    cancellation_id = str(uuid.uuid4())
    dsql.seed(
        "product_order_cancellation",
        [
            {
                "id": cancellation_id,
                "order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": "Customer withdrew the request",
                "requested_cancellation_date": None,
                "ponr_report": None,
                "effective_cancellation_date": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return order_id, cancellation_id


def _assert_refusal_body(result: dict[str, Any], *, forbidden: tuple[str, ...]) -> None:
    """Refusal integrity (T-16): TMF Error keys only, no data, no counts."""
    body = _body(result)
    assert isinstance(body, dict)
    assert set(body) <= _TMF_ERROR_KEYS
    assert body["code"] and body["reason"]
    raw = result["body"] or ""
    for token in forbidden:
        assert token not in raw
    headers = {key.lower() for key in result["headers"]}
    assert "x-total-count" not in headers
    assert "x-result-count" not in headers


def test_get_cancellation_of_assigned_customer_is_200(
    as_caller: Any, dsql: Any
) -> None:
    client = _install_policy(_OrderReadPolicyClient())
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql, customers=("customer-a",))
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "CancelProductOrder"
    assert body["productOrder"]["id"] == order_id
    assert body["cancellationReason"] == "Customer withdrew the request"
    # Two decisions: collection gate, then parent-order record decision.
    assert len(client.calls) == 2
    gate, item = client.calls
    assert gate["action"]["actionId"] == "readProductOrderData"
    assert gate["resource"]["entityType"] == "ProductOrderCollection"
    assert "targetCustomers" not in gate["context"]
    assert item["action"]["actionId"] == "readProductOrderData"
    assert item["resource"]["entityType"] == "ProductOrder"
    assert item["resource"]["entityId"] == order_id
    assert item["context"]["assignedCustomers"] == {"set": [{"string": "customer-a"}]}
    assert item["context"]["targetCustomers"] == {"set": [{"string": "customer-a"}]}


def test_get_cancellation_of_another_customers_order_is_403(
    as_caller: Any, dsql: Any
) -> None:
    client = _install_policy(_OrderReadPolicyClient())
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql, customers=("customer-b",))
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 403
    _assert_refusal_body(result, forbidden=(order_id, cancellation_id, "customer-b"))
    assert len(client.calls) == 2
    assert client.calls[1]["resource"]["entityType"] == "ProductOrder"
    assert client.calls[1]["resource"]["entityId"] == order_id
    assert client.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-b"}]
    }


def test_get_cancellation_of_no_customer_order_is_403(
    as_caller: Any, dsql: Any
) -> None:
    client = _install_policy(_OrderReadPolicyClient())
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql)
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 403
    _assert_refusal_body(result, forbidden=(order_id, cancellation_id))
    assert len(client.calls) == 2
    assert client.calls[1]["context"]["targetCustomers"] == {"set": []}


def test_get_cancellation_malformed_id_is_404_with_no_policy_call(
    as_caller: Any, dsql: Any
) -> None:
    client = _install_policy(_OrderReadPolicyClient())
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/not-a-uuid"), None
    )
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    assert client.calls == []
    assert dsql.executed == []


def test_get_cancellation_gate_deny_is_403_before_any_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    vp.decision = "EXPLICIT_DENY"
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql, customers=("customer-a",))
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 403
    _assert_refusal_body(result, forbidden=(order_id, cancellation_id, "customer-a"))
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert not dsql.sql_for("product_order_cancellation")
    assert not dsql.sql_for("product_order_customer")
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.denied"
    assert audit_rows[0]["outcome"] == "denied"
    assert audit_rows[0]["target"] == "ProductOrderCollection"


def test_get_cancellation_gate_policy_outage_is_503_before_any_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    vp.raises = RuntimeError("policy service unavailable")
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql, customers=("customer-a",))
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 503
    _assert_refusal_body(result, forbidden=(order_id, cancellation_id, "customer-a"))
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert not dsql.sql_for("product_order_cancellation")
    assert not dsql.sql_for("product_order_customer")
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.unavailable"
    assert audit_rows[0]["outcome"] == "failed"
    assert audit_rows[0]["target"] == "ProductOrderCollection"


def test_get_cancellation_item_decision_outage_is_503_without_data(
    as_caller: Any, dsql: Any
) -> None:
    client = _install_policy(
        _ScriptedPolicyClient(
            [
                IsAuthorizedResult(decision="ALLOW"),
                RuntimeError("policy service unavailable"),
            ]
        )
    )
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    as_caller(PM)
    order_id, cancellation_id = _seed_cancellation(dsql, customers=("customer-a",))
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancellation_id}"), None
    )
    assert result["statusCode"] == 503
    _assert_refusal_body(result, forbidden=(order_id, cancellation_id, "customer-a"))
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert len(client.calls) == 2
    assert client.calls[1]["resource"]["entityType"] == "ProductOrder"
    assert client.calls[1]["resource"]["entityId"] == order_id
    assert client.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-a"}]
    }


def test_cancel_post_command_path_is_unchanged(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert [call["action"]["actionId"] for call in vp.calls] == ["manageProductOrder"]
    assert [call["resource"]["entityType"] for call in vp.calls] == ["ProductOrder"]
