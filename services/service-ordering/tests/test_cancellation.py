"""Unit tests for the cancellation handlers + propagation (task 4.5).

Driven through the router (direct command) and ``propagate_cancellation``
(the event path) with the in-memory DSQL + moto idempotency — no AWS. Covers
the spec scenarios: cancellation propagates before PONR, cancellation of a
service order with no fulfillment work completes immediately, work past PONR
is reported not silently cancelled, and the final-state / active-cancellation
409s.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from principals import ORDER_OPERATIONS

from service_ordering import cancellation, deps, repository, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"
CORR = "corr-cancel-1"

#: Customer-scoped principals, projections and error-shape constants for the
#: policy-decided read flow (design › Handlers row 7).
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


class _OrderReadPolicyClient:
    """Test stand-in evaluating the order-read permits for these routes.

    Gate (``ServiceOrderCollection``) allows every authenticated caller; record
    decisions (``ServiceOrder``) allow Clients and unrestricted users, and
    scoped users only when ``assignedCustomers`` intersects a non-empty
    ``targetCustomers`` set.
    """

    def __init__(
        self, *, deny_gate: bool = False, fail_on_call: int | None = None
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.deny_gate = deny_gate
        self.fail_on_call = fail_on_call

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
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("VP timeout")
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
        if resource_type == "ServiceOrder":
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


def _install_policy(
    *, deny_gate: bool = False, fail_on_call: int | None = None
) -> _OrderReadPolicyClient:
    policy = _OrderReadPolicyClient(deny_gate=deny_gate, fail_on_call=fail_on_call)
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


def _seed_order(
    dsql: Any, *, state: str = "acknowledged", product_order_id: str = PO_ID
) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "service_order",
        [
            {
                "id": order_id,
                "product_order_id": product_order_id,
                "state": state,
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
    return order_id


def _seed_cancellation(dsql: Any, service_order_id: str) -> str:
    cancellation_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": cancellation_id,
                "service_order_id": service_order_id,
                "state": "accepted",
                "cancellation_reason": "withdrawn",
                "requested_cancellation_date": None,
                "effective_cancellation_date": None,
                "completion_message": None,
                "ponr_report": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return cancellation_id


def _seed_item(dsql: Any, order_id: str, *, past_ponr: bool = False) -> str:
    item_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_item",
        [
            {
                "id": item_id,
                "service_order_id": order_id,
                "action": "add",
                "state": "acknowledged",
                "product_order_item_id": "1",
                "service_specification_id": "ss-1",
                "service_role": "CFS",
                "site_id": "site-a",
                "rule_version_id": "rv-1",
                "rule_version_number": 1,
                "last_applied_revision_id": None,
                "past_ponr": past_ponr,
                "ponr_details": (
                    {
                        "reportedBy": "cosmos",
                        "details": "crew dispatched",
                        "reportedAt": "2026-12-06T18:00:00+00:00",
                    }
                    if past_ponr
                    else None
                ),
                "characteristics": {},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return item_id


def _cancel(order_id: str, *, key: str = "k1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/cancelServiceOrder",
            body={"serviceOrder": {"id": order_id}, "cancellationReason": "withdrawn"},
            headers={"Idempotency-Key": key},
        ),
        None,
    )


def _get_cancellation(cancellation_id: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/cancelServiceOrder/{cancellation_id}"
        ),
        None,
    )


# ==========================================================================
# Cancellation propagates before PONR (the event path, §3.5)
# ==========================================================================


def test_cancellation_propagates_before_ponr(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: an in-flight service order (all items before PONR)
    moves to pendingCancellation with a CancelServiceOrderCreateEvent and a
    CancelServiceOrderStateChangeEvent published for the transition."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    # The service order moved to pendingCancellation.
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"
    types = [env["type"] for env in publisher.published]
    assert "galaxy.service-ordering.CancelServiceOrderCreateEvent" in types
    assert "galaxy.service-ordering.CancelServiceOrderStateChangeEvent" in types
    assert "galaxy.service-ordering.ServiceOrderStateChangeEvent" in types
    # The cancellation record is inProgress (the order is in a cancellation
    # state).
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "inProgress"
    assert record["service_order_id"] == order_id


def test_cancellation_of_no_fulfillment_work_completes_immediately(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: an acknowledged service order with no fulfillment
    activity reaches cancelled immediately, with the cancellation events
    published (three outbox rows in one transaction)."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert dsql.tables["service_order"][0]["state"] == "cancelled"
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "done"
    assert record["effective_cancellation_date"] is not None
    types = [env["type"] for env in publisher.published]
    assert types.count("galaxy.service-ordering.CancelServiceOrderCreateEvent") == 1
    assert (
        types.count("galaxy.service-ordering.CancelServiceOrderStateChangeEvent") == 1
    )
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


def test_propagation_is_naturally_idempotent(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """A redelivered event finds terminal states and transitions nothing."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert len(publisher.published) == 3
    # Redelivery: the order is cancelled (final) → skipped, no new events.
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert len(publisher.published) == 3


# ==========================================================================
# CR-SO-01 — the apply transaction re-loads the order: a concurrent state
# change is never overwritten with a stale-state transition (design §2 OCC
# table, T-16)
# ==========================================================================


def test_propagation_does_not_overwrite_a_concurrent_state_change(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent transaction advances the order acknowledged → inProgress
    between the propagation's load and its apply transaction. The apply
    re-loads the order inside its own transaction and plans from the FRESH
    state: pendingCancellation (the inProgress mapping), never the stale
    acknowledged → cancelled immediate-cancel that would bypass
    pendingCancellation with a disallowed transition."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)

    original_load = repository.load_service_orders_by_product_order

    def racing_load(conn: Any, product_order_id: str) -> list[dict[str, Any]]:
        orders = original_load(conn, product_order_id)
        # The concurrent state change commits after the load transaction.
        dsql.tables["service_order"][0]["state"] = "inProgress"
        return orders

    monkeypatch.setattr(repository, "load_service_orders_by_product_order", racing_load)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    # The fresh state drove the plan — not the stale one.
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "inProgress"  # the cancellation-state mapping
    types = [env["type"] for env in publisher.published]
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


def test_propagation_noops_when_a_concurrent_change_reaches_a_final_state(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent transaction completes the order between the load and the
    apply: the apply re-loads, finds a final state and skips — no overwrite,
    no events."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)

    original_load = repository.load_service_orders_by_product_order

    def racing_load(conn: Any, product_order_id: str) -> list[dict[str, Any]]:
        orders = original_load(conn, product_order_id)
        dsql.tables["service_order"][0]["state"] = "completed"
        return orders

    monkeypatch.setattr(repository, "load_service_orders_by_product_order", racing_load)
    published = cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    assert dsql.tables["service_order"][0]["state"] == "completed"
    assert published == []
    assert publisher.published == []
    assert "service_order_cancellation" not in dsql.tables


def test_propagation_noops_on_a_lost_race_conflict(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense in depth: if the state still changes between the in-transaction
    reload and the conditional UPDATE (zero rows), the apply rolls back — no
    cancellation record, no events, the stored state untouched."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)

    stale = {
        "id": order_id,
        "state": "acknowledged",  # stale: the stored row is inProgress
        "product_order_id": PO_ID,
    }
    monkeypatch.setattr(
        repository,
        "load_service_order",
        lambda conn, _order_id: dict(stale),
    )
    published = cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    # The conditional UPDATE matched zero rows → conflict → rollback.
    assert dsql.tables["service_order"][0]["state"] == "inProgress"
    assert published == []
    assert publisher.published == []
    assert "service_order_cancellation" not in dsql.tables


# ==========================================================================
# Work past PONR is reported, not silently cancelled
# ==========================================================================


def test_work_past_ponr_is_reported_not_silently_cancelled(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a service order item past PONR is NOT silently
    cancelled — the situation is durably reported (the record carries the
    ponr_report), the state is unchanged and no events are published."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id, past_ponr=True)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    # The state is unchanged.
    assert dsql.tables["service_order"][0]["state"] == "inProgress"
    # No events (a blocked cancellation is reported, not accepted).
    assert publisher.published == []
    # The record carries the ponr_report.
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "accepted"
    assert record["ponr_report"]["pastPONR"] is True
    assert record["ponr_report"]["items"][0]["serviceOrderItemId"]


# ==========================================================================
# Direct command (POST /cancelServiceOrder)
# ==========================================================================


def test_direct_cancel_of_acknowledged_order_completes_immediately(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert (
        result["headers"]["location"]
        == f"{BASE}/cancelServiceOrder/{_body(result)['id']}"
    )
    assert result["headers"]["x-serviceorderstate"] == "cancelled"
    assert dsql.tables["service_order"][0]["state"] == "cancelled"


def test_direct_cancel_of_in_progress_order_moves_to_pending(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert result["headers"]["x-serviceorderstate"] == "pendingCancellation"
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"


@pytest.mark.parametrize(
    "state", ["completed", "failed", "partial", "cancelled", "rejected"]
)
def test_direct_cancel_of_a_final_state_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any, state: str
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state=state)
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"


def test_direct_cancel_with_an_active_cancellation_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": str(uuid.uuid4()),
                "service_order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": None,
                "requested_cancellation_date": None,
                "effective_cancellation_date": None,
                "completion_message": None,
                "ponr_report": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    result = _cancel(order_id)
    assert result["statusCode"] == 409


def test_direct_cancel_blocked_by_ponr_reports_not_cancels(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """Any item past PONR → blocked: record + ponr_report, no state change,
    no events; the report is retrievable via GET."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id, past_ponr=True)
    result = _cancel(order_id)
    assert result["statusCode"] == 201  # the record is created (a report)
    assert dsql.tables["service_order"][0]["state"] == "inProgress"  # unchanged
    assert publisher.published == []  # no events
    body = _body(result)
    assert body["pastPonrReport"]["pastPONR"] is True
    # The report is retrievable via GET /cancelServiceOrder/{id}.
    fetched = _get_cancellation(body["id"])
    assert fetched["statusCode"] == 200
    assert _body(fetched)["pastPonrReport"]["pastPONR"] is True


def test_direct_cancel_unknown_order_is_404(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _cancel(str(uuid.uuid4()))
    assert result["statusCode"] == 404


def test_direct_cancel_without_authorization_is_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    from principals import PM

    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    order_id = _seed_order(dsql)
    result = _cancel(order_id)
    assert result["statusCode"] == 403


def test_get_cancel_service_order_unknown_is_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _get_cancellation(str(uuid.uuid4()))
    assert result["statusCode"] == 404
    # Gate allowed; no record decision on an unknown cancellation; no audit.
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.tables.get("identity_audit_entry", []) == []


# ==========================================================================
# Policy-decided cancellation read flow (scope-order-reads, task 4.3)
# ==========================================================================


def test_cancellation_read_of_assigned_customers_order_is_200(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a pm reads the cancellation of their assigned
    customer's service order → 200 with the cancellation resource."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    order_id = _seed_order(dsql, product_order_id=PO_A)
    cancellation_id = _seed_cancellation(dsql, order_id)
    policy = _install_policy()

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == cancellation_id
    assert body["serviceOrder"]["id"] == order_id
    # Gate decision then record decision, in that order.
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"]["entityType"] == "ServiceOrderCollection"
    assert item["resource"]["entityType"] == "ServiceOrder"
    assert item["resource"]["entityId"] == order_id
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    # A success read writes no audit row.
    assert dsql.tables.get("identity_audit_entry", []) == []


def test_cancellation_read_of_other_customers_order_is_403_with_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a cancellation of another customer's order is 403
    with a TMF Error body and no cancellation data."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_B, CUSTOMER_B)
    order_id = _seed_order(dsql, product_order_id=PO_B)
    cancellation_id = _seed_cancellation(dsql, order_id)
    policy = _install_policy()

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= _TMF_ERROR_KEYS
    assert cancellation_id not in result["body"]
    assert order_id not in result["body"]
    assert CUSTOMER_B not in result["body"]
    assert len(policy.calls) == 2  # gate allowed, record decision denied
    item = policy.calls[1]
    assert item["resource"]["entityType"] == "ServiceOrder"
    assert item["resource"]["entityId"] == order_id
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_B}]}
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == f"ServiceOrder:{order_id}"


def test_cancellation_read_of_no_customer_order_is_403_with_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a cancellation of a service order whose product
    order has no customer reference is 403 (empty target set) with no data."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    order_id = _seed_order(dsql, product_order_id=PO_N)
    cancellation_id = _seed_cancellation(dsql, order_id)
    policy = _install_policy()

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert set(body) <= _TMF_ERROR_KEYS
    assert cancellation_id not in result["body"]
    assert order_id not in result["body"]
    assert len(policy.calls) == 2
    item = policy.calls[1]
    assert item["context"]["targetCustomers"] == {"set": []}
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["target"] == f"ServiceOrder:{order_id}"


def test_cancellation_read_malformed_id_is_404_with_zero_vp_calls(
    as_caller: Any, dsql: Any
) -> None:
    """Parse/validate first: a malformed cancellation id is 404 before any
    policy call or SQL."""
    as_caller(PM_A)
    policy = _install_policy()

    result = _get_cancellation("not-a-uuid")

    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    assert policy.calls == []
    assert dsql.executed == []


def test_cancellation_read_gate_deny_is_403_before_load(
    as_caller: Any, dsql: Any
) -> None:
    """A gate deny is 403 with an audit row and no cancellation/projection
    load SQL."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    order_id = _seed_order(dsql, product_order_id=PO_A)
    cancellation_id = _seed_cancellation(dsql, order_id)
    policy = _install_policy(deny_gate=True)

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 403
    assert set(_body(result)) <= _TMF_ERROR_KEYS
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.sql_for("service_order_cancellation") == []
    assert dsql.sql_for("product_order_customer") == []
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == "ServiceOrderCollection"


def test_cancellation_read_gate_outage_is_503_before_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """A gate outage fails closed: 503 PolicyServiceUnavailable with a
    ``request.unavailable`` audit row and no cancellation load SQL."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    order_id = _seed_order(dsql, product_order_id=PO_A)
    cancellation_id = _seed_cancellation(dsql, order_id)
    vp.raises = RuntimeError("VP timeout")

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert set(body) <= _TMF_ERROR_KEYS
    assert len(vp.calls) == 1
    assert dsql.sql_for("service_order_cancellation") == []
    assert dsql.sql_for("product_order_customer") == []
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.unavailable"
    assert audit[0]["outcome"] == "failed"
    assert audit[0]["target"] == "ServiceOrderCollection"


def test_cancellation_read_item_outage_is_503_with_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """A record-decision outage discards the loaded rows: 503 with no
    cancellation data and a ``request.unavailable`` audit row."""
    as_caller(PM_A)
    _seed_assignment(dsql, "pm-a", CUSTOMER_A)
    _seed_order_customer(dsql, PO_A, CUSTOMER_A)
    order_id = _seed_order(dsql, product_order_id=PO_A)
    cancellation_id = _seed_cancellation(dsql, order_id)
    policy = _install_policy(fail_on_call=2)

    result = _get_cancellation(cancellation_id)

    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert set(body) <= _TMF_ERROR_KEYS
    assert len(policy.calls) == 2
    assert cancellation_id not in result["body"]
    assert order_id not in result["body"]
    assert CUSTOMER_A not in result["body"]
    audit = dsql.tables["identity_audit_entry"]
    assert len(audit) == 1
    assert audit[0]["action"] == "request.unavailable"
    assert audit[0]["outcome"] == "failed"
    assert audit[0]["target"] == f"ServiceOrder:{order_id}"
